# Somnia Code Review (Phase 1, read-only)

Date: 2026-12-04. Reviewed at commit 8f177ab (main, 9 commits ahead of origin/main, unpushed). Scope: repos/somnia (quies, vigil, fabrica, forge, portal, router, discord, shared, compose, bootstrap, docs), repos/auth-service, repos/credentials-service, repos/watchdog, and read-only queries against somnia-postgres plus the live quies, vigil and forge containers. No files other than this one were written, nothing was restarted, committed or pushed, and no database writes were made. Secret values are referred to by variable name and location only. Items marked "unverified" could not be confirmed with the access available.

## Verdict

Somnia is architecturally sound and the core loop (STM inbox, Claude Code agents, graph writes through a gated operations endpoint, decay, SLTM) works in production, but it is held back by a handful of plumbing bugs that make the system look worse than it is and consume its own attention: the recall tool never prints node IDs, dream bookkeeping hardcodes zero reinforced edges and never populates agent_runs, the dollar budget is a token estimate that gates nothing useful and is currently blocking real work, and the ranking in search is OR-joined with no relevance floor. The security picture is the real risk: every backend (Vigil, Fabrica, Forge, Portal, Quies) is published on a host port with no authentication of its own, so the nginx OAuth layer is bypassable by anyone who can reach those ports; Fabrica builds docker commands from caller strings with shell=True while holding the Docker socket; Forge runs an unauthenticated root shell, executes an attacker-writable crontab, and keeps the Claude OAuth token in a world-readable file inside the MCP-readable workspace; four Vigil publish paths and the Portal upload allow writes anywhere in the container; the auth service hands out admin-scoped OAuth tokens to any logged-in user; and an old Postgres password is still present in git history and in portal/main.py at HEAD despite the filter-repo purge. None of these are hard to fix. The fix order at the end gets the known-issue list (Part C) and the budget unblocked in roughly a day of work, and the security items in another.

## Part B: how models are invoked and what the budget measures

Plain answer: every live model call, in Quies and in the Nuntii cron jobs inside Forge, goes through the Claude Code CLI using the OAuth credential (the running daemon reports auth.type "oauth" on GET /). No live code path bills the Anthropic API directly. The dollar figures in /status, dream_log, diagnostics and scripts/analytics_report.py are the CLI's own total_cost_usd estimate, computed from token counts at list prices, not billing data. Recommendation: retire the dollar budget and replace it with cycle, wall-time and token ceilings (details below). The cap is blocking work today: daily_cost reads 1.9395 of 2.00 while 5 stm_nodes from the 08:52 solo-work run sit unprocessed, and the status endpoint also reports a 199-minute global cooldown.

### Trace

| Path | File and line | Mechanism | Auth | Live? |
|---|---|---|---|---|
| process, ruminate, solo_work, archaeologize | quies/daemon/somnia_daemon.py:1381-1533 `_dispatch_quies_agent` | subprocess `claude --agent <quies-*> -p ... --output-format json --max-turns N` (AGENT_MAX_TURNS 25/20/30/15, AGENT_TIMEOUT 300/600/900/300 s) | env CLAUDE_CODE_OAUTH_TOKEN or ANTHROPIC_API_KEY from `get_claude_auth()` (shared.secrets, then env, then `op read`); runtime resolves to OAuth | Yes, all four phases |
| `_solo_work_recovery_call` | somnia_daemon.py:1235-1304 | `anthropic.Anthropic(api_key=...)` direct SDK call | API key | No. Zero callers. Dead code and the only direct-API path |
| `_calculate_cost` | somnia_daemon.py:1324 | local pricing table | n/a | Not used by the agent path; pricing stale |
| `debug_cli_test` | somnia_daemon.py:4414 | `claude -p --dangerously-skip-permissions` | same as above | Reachable via unauthenticated HTTP endpoint |
| Agent definitions | quies/agents/quies-{consolidator,ruminator,explorer,archaeologist}.md | `model: haiku` or `sonnet`, `permissionMode: bypassPermissions`, mcpServers somnia (+vigil for explorer) | inherits CLI auth | Yes |
| Nuntii cron jobs inside Forge (runtime data, not in repo) | /workspace/nuntii/crontab, dispatch.sh:137-138, research.sh:91 | forge/server.py:322-350 `_scheduler_loop` runs crontab lines that call `claude --agent <name> -p --allowedTools ...` and `claude -p`; MCP config points at vigil:8000, quies:8011, fabrica:8001 with no auth headers | CLAUDE_CODE_OAUTH_TOKEN sourced from /workspace/nuntii/nuntii.env (plaintext, mode 0755); research.sh header still says ANTHROPIC_API_KEY is required (stale) | Yes, scheduled |
| Vigil, Fabrica, Portal, Router, Discord | none found | no model calls (ANTHROPIC_API_KEY is passed into vigil by compose but nothing in vigil calls a model) | n/a | n/a |

Where the dollars come from: `_dispatch_quies_agent` reads `output.get('total_cost_usd')` from the CLI JSON and `run_consolidation` (1535-1733) stores it in diagnostics.total_cost_usd and dream_log. `get_daily_cost()` (line 762) sums diagnostics since local midnight (the container runs UTC, so "today" rolls at 00:00 UTC, 19:00 or 20:00 Eastern). `can_dream`, `should_ruminate`, `should_solo_work`, `should_archaeologize` and `_d_process_stm` (daemon_2100 extract line 844-851) all gate on `daily_cost + max_cost_<phase> > max_cost_per_day`. Config: quies/daemon/config.yaml:33-38 and settings.py DEFAULTS budget (2.00 / 0.30 / 0.30 / 1.00 / 0.30). analytics_report.py:245-265 sums diagnostics.total_cost_usd and labels it "Reported cost"; its footnote at line 264 already admits the number may be missing from CLI output. modelUsage in the stored CLI output names claude-sonnet-4-6 and claude-haiku-4-5-20251001, confirming the CLI (not config.yaml's `api.model: claude-sonnet-4-20250514`, which is dead config) chooses the model.

Evidence the cap does not do what it claims: diagnostics all-time estimate is 466.46, 30-day 60.51, and 287 rows have null cost. 16 of the last 30 days exceeded 2.00 anyway, because the check is pre-dispatch only and uses the per-phase cap as the estimate while real solo_work runs cost 1.17 to 1.83 each.

### Recommendation

1. Remove the dollar gate from the four readiness checks and `_d_process_stm`; keep recording total_cost_usd in diagnostics as an informational metric labelled "CLI estimate".
2. Replace it with three guards, all already partially present:
   - Max cycles per day per phase (suggest process unlimited but bounded by inbox depth and the existing global cooldown; ruminate 2; solo_work 2; archaeologize 1). Implement as a count over dream_log by mode since UTC midnight.
   - Wall time: keep AGENT_TIMEOUT per phase and add a daily agent wall-time ceiling (suggest 90 minutes) summed from dream_log duration.
   - Token ceiling per day (suggest 1.5M input+output from modelUsage) and keep work_queue's cycle_max_tokens 50000 and cycle_max_seconds 1200 (config.yaml:25-27). Note that cycle_max_tokens is only honoured for process_stm because ruminate/solo/archaeology still run on the old if/else path (daemon_2100 extract lines 1040-1151).
3. Delete `_solo_work_recovery_call`, `_calculate_cost`, the `import anthropic` at line 16, and the `api.model`, `api.max_tokens`, `api.max_tokens_per_mode`, `api.credentials_ref` config keys, so there is no second auth path to maintain. If an API key is still wanted as a fallback, keep only `get_claude_auth()`.
4. Fix `get_daily_cost()` and `record_activity` to use UTC-aware timestamps so "today" matches dream_log and analytics.
5. Also note the OAuth subscription has its own rolling usage window; the token ceiling above is the guard that protects the user's interactive Claude usage, which is the real scarce resource.

## Findings by severity

### Critical

**CR-1. Vigil's full tool surface is reachable on host port 8000 with no authentication inside Vigil.**
docker-compose.yml:75-76 publishes 8000:8000 (0.0.0.0). Vigil binds 0.0.0.0 (vigil/server.py:126) and relies entirely on nginx `auth_request` (router/nginx.conf), which is bypassed by hitting the port directly. Tools exposed include `shell_exec` with `shell=True` as root (vigil/tools/shell.py:13; no USER in vigil/Dockerfile), `secrets_get` returning 1Password values (vigil/tools/secrets.py:83), `mail_send`, `git_push`, and DELETE /api/files. Whether the NAS firewall blocks 8000 from outside the LAN is unverified; the fleet_registry runtime config may differ from compose (unverified). Fix: drop the `ports:` mapping and keep `expose:`; additionally add a shared-secret header check or FastMCP auth middleware and have REST routes require the nginx-set X-User-Id header. The same applies to quies 8010/8011, fabrica/forge 8001-8003 and portal 8080, all published to 0.0.0.0 in compose.

**CR-1b. Fabrica: shell injection into docker commands on published port 8001, with the Docker socket mounted.**
fabrica/server.py:117, 124, 131-132, 185, 255-302, 418, 457 build shell strings with `shell=True` from caller-supplied `container`, `image_name`, `dockerfile`, `name`, `backup_name`, `extra_args` (for example `f"docker restart {container}"`, `f"tar -xzf {bp}"` with no traversal check). docker-compose.yml:107-111 publishes 8001 to 0.0.0.0 and mounts `/var/run/docker.sock` plus the whole data root read-write. `container="x; <anything>"` is root in Fabrica and, via the socket, root on the NAS. Fix: unpublish 8001; `subprocess.run([...], shell=False)` with argv lists; validate names against `^[A-Za-z0-9_.-]+$`; resolve backup_name under BACKUPS_DIR; drop `extra_args`. Also: the live Fabrica exposes fs_* and git_* tools that are not in the repo's server.py and lacks `container_build_status`, which is in the repo, so the running image was not built from HEAD (cause unverified).

**CR-1c. Forge: unauthenticated root shell on 8003, attacker-writable cron persistence, and the Claude OAuth token readable through the same MCP.**
forge/server.py:45-65 `shell_exec` is `subprocess.run(command, shell=True)` as root, bound 0.0.0.0:8003, published by compose (127-128) and again by fabrica `forge_start` (server.py:474-484, `-p 8003:8003`). `_scheduler_loop` (322-350) re-reads `/workspace/nuntii/crontab` every minute and runs each line with bash as root; `/workspace` is writable through `write_file` and `shell_exec`, so anyone reaching 8003 gets persistence that survives rebuilds. Lines 219-239 copy `/workspace/nuntii/agents/*.md` and `mcp.json` into `~/.claude` at startup, so agent definitions are attacker-writable too. `/workspace/nuntii/nuntii.env` holds CLAUDE_CODE_OAUTH_TOKEN in plaintext, mode 0755, inside ALLOWED_ROOTS (server.py:24), so one `read_file` call returns the subscription token. Fix: unpublish 8003 (router already proxies /forge); move nuntii.env out of ALLOWED_ROOTS or inject via compose with mode 0600; make crontab and agents read-only to the MCP (or whitelist); consider non-root.

**CR-2. Vigil publish paths allow arbitrary writes and reads anywhere in the container.**
- vigil/tools/shares.py:102-105 and 156-158 (`publish_file`, `publish_md_as_pdf`): `PUBLISH_DIR / subfolder / filename` with no validation; an absolute `filename` or `subfolder="../.."` escapes.
- vigil/tools/shares.py:152 (`publish_md_as_pdf`): `src_md` only checked with `os.path.exists`; `/proc/self/environ` would be rendered into a PDF served unauthenticated at /p/{uuid} (vigil/api/shares.py:34-70; router/nginx.conf:355-357 has no auth_request on /p/). That would expose DATABASE_URL, OP_SERVICE_ACCOUNT_TOKEN and ANTHROPIC_API_KEY.
- vigil/tools/publishing.py:41-49 (`publish`): unvalidated `domain` and `dest_name`; `dest_name="/app/server.py"` overwrites code (RCE on next restart).
- vigil/api/files.py:63-82: DELETE with empty path or "." resolves to OUTPUTS_DIR itself and `shutil.rmtree` removes the whole outputs tree; the comment at line 80 says only empty dirs are deleted but the code is recursive.
Fix: route every destination and source through `core.paths.validate` plus `Path.is_relative_to(<root>)`, use `Path(x).name` for filenames, reject empty/"." in DELETE, and refuse directory deletes.

**CR-3. Secrets in git history and at HEAD.**
- Old Postgres credential `postgresql://constellation:<password>@constellation-postgres` appears 8 times in history and `postgresql://portal_reader:<password>@constellation-postgres` 3 times (commits 8f177ab, b1b4926, 8121174, 434ded7, cd3299c, 2f0b850). The filter-repo run of 2026-05-12 (.git/filter-repo still present) did not remove them. Commit 8f177ab titled "remove hardcoded Postgres password fallbacks" still contains them in its diff context.
- **portal/main.py:70 at HEAD** still has the `postgresql://portal_reader:...@constellation-postgres:5432/constellation` fallback literal.
- vigil/config.py:36-39 has a `postgresql://somnia:<placeholder>@somnia-postgres` fallback (the placeholder matches .env.example:8, not the live value, so lower risk, but it silently connects with a known string).
- `git log -- .env` shows commits 2f0b850 and 35e7753 touched .env; whether its contents were present at those commits is unverified (`git show` printed nothing).
Fix: rotate both old Postgres passwords if they are still valid anywhere; remove the portal/main.py:70 and vigil/config.py fallbacks (fail loudly like vigil/scripts now do); re-run `git filter-repo --replace-text` covering both URL strings and the .env blobs, then force-push and have any clones re-clone. main is 9 commits ahead of origin, so the history rewrite can happen before the next push.

**CR-4. GET /dashboard on Quies returns HTTP 500.**
somnia_daemon.py:4810 calls `load_config()`, which is not defined anywhere in the module (settings exposes `cfg`, `cfg_section`, `raw_yaml`). Verified with curl: 500. The same function also reads key `daily_cap` where config uses `max_cost_per_day`. Fix: replace with `cfg('budget.max_cost_per_day')` and `cfg_section(...)`; add a smoke test that requests every GET route.

### High

**H-1. somnia_recall never prints node IDs (Part C item 1, confirmed).**
quies/mcp/somnia_mcp.py:390-442 formats each hit as `[type] content` and `properties: {...}` and never emits `node["id"]`. Downstream effects: agents cannot cite nodes in `synthesized_from`, `create_edge`, `reinforce_edge` or `trigger_nodes` without guessing, which is exactly what the rescue-cycle insight node (insight-rescue-cycle-fatigue-sept24) complains about. Fix: prefix each line with `[{id}]` for all three layers (stm uses its own id), and add `id` to the STM line too.

**H-2. Dream bookkeeping hardcodes zero reinforced edges and fake node lists (Part C item 2, confirmed).**
somnia_daemon.py `run_consolidation` (1535-1733) writes `edges_reinforced = json.dumps([])` unconditionally and `nodes_created = list(range(n))` dummy ints derived from a graph-count diff. analytics_report.py:154-175 counts `len()` of these arrays, so "Edges reinforced: 0" is structural, not behavioural. Reality from the edges table: 1089 edges have ever been reinforced, 2 in the last 30 days, 25 have weight above 1.0. The `/apply_operations` endpoint does log per-call results to system_log (29 "agent-ops" rows in 7 days) but nothing aggregates them into dream_log. Fix: have `/apply_operations` accumulate op results keyed by dream_id (in memory or an `agent_ops` table) and have `run_consolidation` write the real id lists; or derive them post hoc from system_log at dream end.

**H-3. agent_runs is always empty because the FK target row does not exist yet.**
Quies logs (Dec 3 and 4) show six `agent_runs INSERT failed (non-fatal): violates foreign key constraint "agent_runs_dream_id_fkey"`, each with a dream_id not yet present in dream_log. `run_consolidation` inserts agent_runs before the dream_log row and swallows the error with logger.warning. Table confirmed empty (0 rows) and GET /agent_runs returns nothing. Fix: insert the dream_log row first (started_at, interrupted=TRUE placeholder) and update it at the end, or drop the FK.

**H-4. Auth service OAuth tokens ignore the logged-in user and scope.**
auth-service/server.js:398-408: token `sub` is `client_id || 'claude-user'`, scope is whatever the client requested intersected with `['read','write','admin']`; the user and per-user scope from /login (users.js:78) are never carried into the auth code or token. Any account can obtain an admin token. Fix: store `{user, userScope}` on the auth code at /authorize and intersect at /token. Related: no rate limit or lockout on POST /login (server.js:258-277, scryptSync twice per attempt blocks the event loop), nginx proxies /login, /register, /token with no limit_req (router/nginx.conf:39-60); unbounded in-memory `registeredClients` and `authCodes` (server.js:34, 328, 476-511); 180-day access tokens with no revocation (server.js:18, 416-419).

**H-5. Watchdog has root-equivalent Docker API access and a hardcoded watch list that cannot work.**
docker-compose.yml:224 mounts `/var/run/docker.sock:ro`; `:ro` is cosmetic for the API, so watchdog.sh:31 `docker restart` and anything else works through it. watchdog.sh:12-16 hardcodes credentials-service, auth-service, somnia-router; credentials-service is commented out in compose and auth-service is not in it, so once enabled it would restart-fail every 90 s forever. The watchdog working tree is dirty (Dockerfile adds EXPOSE 8012 and HEALTHCHECK, watchdog.sh adds the nc health loop), so the deployed image may not match the one commit. Fix: docker-socket-proxy limited to the restart endpoint, WATCHES from env, skip containers that do not exist, commit or revert the changes.

**H-6. Search ranking has OR semantics, one-character tokens and no relevance floor (Part C item 5, confirmed).**
somnia_daemon.py `search_nodes` (4506-4580): `query.replace('+',' ')`, split on whitespace, joined with `' | '` into `to_tsquery('english', ...)`. "Xbox Series X" becomes `'xbox' | 'seri' | 'x'`; 4 of the 5 returned nodes matched only `x` at ts_rank 0.0253. Every hit is also warmed (+0.02 decay) regardless of relevance, so bad hits get reinforced. Fix: use `websearch_to_tsquery` or AND-join first and fall back to OR only when AND returns fewer than `limit`; drop tokens shorter than 2 characters; apply a rank floor (suggest 0.05, tune on a sample); only warm nodes above the floor. Consider adding `pg_trgm` similarity on `id` for hyphenated IDs (somnia_mcp.py:94-97 already works around FTS tokenising IDs).

**H-8. Portal: upload path traversal, sibling-directory escape, stored XSS.**
portal/main.py:990-1005 writes `dest_dir / file.filename` with only the suffix checked; a `../` or absolute filename writes anywhere under the read-write /data/workspaces mount, and the body is fully read before the 50 MB check. `safe_resolve` (170-175, and 1316) uses string `startswith`, so `/data/workspaces/claude-archive` passes for base `/data/workspaces/claude`. Markdown is dropped into a JS template literal without handling `</script>` and rendered with `marked` into innerHTML (913-979); uploaded `.html` is served inline same-origin (983-987); manifest fields are interpolated unescaped (482, 503-505, 720, 725). Fix: `Path(filename).name`, `relative_to`, `html.escape`, JSON-encode the markdown and sanitize (DOMPurify), serve uploads as attachments, add a CSP. Related: nginx has no `client_max_body_size`, so the advertised 50 MB upload fails at 1 MB through the router (router/nginx.conf:366-380).

**H-9. Fabrica DB backup puts the Postgres password on a command line.**
fabrica/server.py:334-345 and fabrica/db_backup_cron.py:29-48 read the password with `docker exec ... echo $POSTGRES_PASSWORD` and then pass `-e PGPASSWORD=<value>` through `shell=True`, visible in `ps` in Fabrica and on the host. Compose never gives Fabrica POSTGRES_PASSWORD, so the "prefer own env" branch is inert and a rotation silently breaks backups until the postgres container is recreated. Fix: `docker exec -u postgres somnia-postgres pg_dump ...` with socket auth, argv lists.

**H-7. Unauthenticated write and command endpoints on Quies.**
/apply_operations, POST /nodes, PATCH /nodes, /consolidate (with `force` and `budget_override`), /nodes/<id>/pin and `debug_cli_test` (somnia_daemon.py:4414, runs `claude --dangerously-skip-permissions`) have no auth; port 8010 is published in compose. Fix: bind the Flask app to 127.0.0.1 or the docker network only (the MCP server is the only intended client, somnia_mcp.py:33 uses localhost), remove `debug_cli_test`, and put nginx auth in front of anything that must be external.

### Medium

**M-1. Duplicate nudges (Part C item 3, confirmed, root cause identified).**
dream_notes on dcat/furball/living-city hold three near-identical notes from one ruminator cycle on Dec 3 (08:30:59, 08:32:55, 08:33). The cycle (dream 08:23) called `somnia_apply_operations` in 10 batches and then timed out at 600 s, re-appending similar notes each time. Two write paths have no dedupe: `apply_dream_operations` `append_dream_note` (somnia_daemon.py:969-1105) appends unconditionally, and the ruminator's Step 5 (quies/agents/quies-ruminator.md:48-50) writes free-text nudges into sticky notes `for_next`, which has no dedupe at all. The read-side dedupe in quies/daemon/nudges.py:65-71 compares the first 140 normalised characters, so reworded notes do not collapse. Fix (duplicates only, personal nudges untouched): in `append_dream_note`, skip or merge when an existing note on the same node within 7 days has signature similarity above a threshold (reuse `_signature` plus a token-set Jaccard, suggest 0.6); in nudges.py use the same similarity instead of prefix equality; in `somnia_sticky_notes` `for_next`, dedupe against existing entries the same way. Do not lower `max_per_node` or add any filter on subject matter.

**M-2. Rescue and prune fixation (Part C item 4).**
43 nodes are about rescuing or pruning Quies's own insights. Fixing H-1 removes the "I cannot reference nodes" complaint but not the behaviour, because the prompt itself steers there: `_build_rumination_prompt` (daemon_2100 extract lines 5-179) lists every LTM node coldest-first with heat emoji, adds a "Cold Nodes Worth Attention" table, an "Edges Flagged for Review" table (1086 edges with weight under 0.2 are all flagged, so this is never empty) and a "Faded Memories" list with explicit rescue instructions; prompts/rumination.md:71-85 and 111-114 repeat the rescue and prune framing. Whether the agent path passes this built prompt as the `-p` text or relies solely on quies-ruminator.md is unverified from the extracts read. Fix: both. Cap the cold and flagged tables at a few rows and move them to the archaeologist (whose job this is), sort the node list by recency or connectivity rather than coldness, state in quies-ruminator.md that graph maintenance is not rumination's job, and consider a type filter so insight nodes about Quies's own maintenance are not created by ruminate at all.

**M-3. Edge decay never decays anything; 1086 edges flagged.**
`_handler_edge_decay` (daemon_2100 extract 885-950) logs "0 decayed, 0 flagged" every pass while 1086 of the edges sit below 0.2 and all are flagged. Likely cause (unverified): the decay UPDATE requires `last_reinforced < NOW() - window`, which is NULL-false for edges never reinforced, and the flag step already ran once. Also 0 structural edges exist despite STRUCTURAL_EDGE_TYPES code, so `is_structural = FALSE` excludes nothing. Fix: `COALESCE(last_reinforced, created_at)`, and decide what flagged_for_review should trigger (archive_after_flags is read at line 897 but never used).

**M-4. Reinforcement never increments on nodes.**
All 2132 nodes have reinforcement_count = 1. `reinforce_edge` updates edge weight only; nothing increments nodes.reinforcement_count, so `stable_reinforcement_count: 5` and `reinforcement_floor: 0.20` in config.yaml:70-71 are unreachable and the "reinforced Nx" shown by recall is always 1. Fix: increment both endpoint nodes in `reinforce_edge` and on `create_edge` to an existing node, or remove the config.

**M-5. Graph integrity.** 2132 nodes (1606 ltm, 526 sltm, 56 pinned). 302 LTM and 76 SLTM orphans (consolidation.md:78 says no node should be an orphan). One empty-content node (1498a6e4-0e6e-49d7-94c5-a0d5af2cf5fe). Deprecated pinned nodes "mike" and "constellation" (status retired) still shown to every agent and in the portal manifest. 10 duplicate edge triples, 2 self-loop edges (`create_edge` has no duplicate or self-loop check). Type split `wondering-thread` (128) vs `wondering_thread` (59): `_build_solo_work_prompt` queries only `wondering-thread`, so 59 threads are invisible to solo work. 7 SLTM nodes with decay above 0.05 (demotion threshold) that were never re-promoted. Fix: a one-off cleanup migration (merge duplicates, drop self-loops, normalise the type, unpin or hide retired nodes, delete or fill the empty node) plus checks in `apply_dream_operations`.

**M-6. Decay math.** passive_cooldown_per_cycle 0.0005 per 15-minute tick is 0.048/day (config.yaml:66), so a rate_multiplier 1.0 node with no access reaches the 0.05 SLTM threshold in about 20 days; a recall warms only +0.02. That is consistent with 526 SLTM nodes and a cold-heavy heat map, and it is why the ruminator sees so many cold nodes. Not a bug, but the parameters and the rumination fixation feed each other. Suggest halving the passive rate or raising recall warmth, and adding a unit test for `apply_passive_cooldown` with the type profiles.

**M-7. Vigil medium items (from the Vigil review).** Google token refresh writes into the read-only /data/config mount (gmail.py:26,63-65; gcal.py:20; gcontacts.py:20; compose :78 `ro`) and fails silently as "Failed to connect"; /api/types queries non-existent table `type_schemas` (api/store.py:164,169 vs schema `entity_type_schemas`); share manifest is silently reset to empty on any parse error (tools/shares.py:33-46, api/shares.py:21-28); `asyncio.run(init_db())` at import (server.py:44) crash-loops Vigil when Postgres is down; dashboard.py:79 `rstrip('/output')` strips characters not a suffix and lines 33-81 emit literal `\n`; stored XSS in the file browser (api/browser.py:245,265,268 interpolate names into innerHTML and onclick).

**M-8. Credentials service.** API key compared with `!=` (server.py:84; use `hmac.compare_digest`); a single INTERNAL_API_KEY resolves any op:// reference the service account can see with no allowlist (server.py:103-155); empty key is detected only per request, not at startup (server.py:22,82); unauthenticated /health lists vault names (server.py:92-100).

**M-9. SOMNIA_PUBLIC_URL (Part C item 6, confirmed with nuance).** vigil/config.py:22 falls back to `http://localhost`, so `publish_file` returns `http://localhost/p/<uuid>` (tools/shares.py:69-70,116). The running vigil container does have it set to the public hostname, but only via /data/config/fleet_registry.json; docker-compose.yml:85-91, .env.example and bootstrap.sh do not set it, so any compose-based start or a Fabrica registry regression reverts to localhost. Fix: add `SOMNIA_PUBLIC_URL: ${SOMNIA_PUBLIC_URL:?set in .env}` to compose, add to .env.example, and make config.py refuse to start without it.

**M-10. Vigil git identity (Part C item 7, confirmed).** The running container's /root/.gitconfig (user.name "Claude (Somnia)", claude@somnia.local, dated 2026-11-04 19:31) was created by hand. vigil/Dockerfile:29 sets only safe.directory; no ENTRYPOINT, no GIT_* env in compose or fleet_registry; tools/git.py:148 runs plain `git commit`. Only 3 commits in history carry that identity. Fix: set GIT_AUTHOR_NAME/EMAIL and GIT_COMMITTER_NAME/EMAIL in the vigil environment (compose and fleet_registry) or add `-c user.name -c user.email` in `_run_git`.

**M-11. Dec 3 "recall returned nothing" (Part C item 8, partially verified).** Quies access logs for Dec 3 show the 08:25-08:27 ruminate cycle made nine /search calls, all HTTP 200, and no search-layer errors reached stdout or system_log. The dream that started 08:23 is the one that timed out at 600 s. Two mechanisms can make a working search look like "nothing": (a) `search_nodes` catches each layer's exception and returns an empty list with only a logger.warning (stderr), and (b) `somnia_recall` (somnia_mcp.py:377-382) returns the same "No memories found" string for an HTTP error and for an empty result. The 12:37 cycle's searches hit the same endpoint and reported it working. Root cause is therefore unverified; the fix is to make failure visible: return the error text from `somnia_recall`, log search exceptions to system_log, and include result counts in the access log.

**M-14. Router depends on containers that are not in compose; a fresh bootstrap fails closed.**
router/nginx.conf:40, 52, 68 send `auth_request` to `auth-service:3000`, line 388 to `furball-web:8095`, line 429 to `somnia-discord:8004`; none are in docker-compose.yml. Without auth-service every protected route returns 500. shared/secrets/bootstrap.py:56-64 writes `SOMNIA_DATA_ROOT=./data`, after which compose line 178/181 mounts `./data/repos/somnia/router/nginx.conf`, which does not exist, so nginx fails to start; bootstrap.sh:185 only health-checks postgres, quies, vigil and portal so the failure goes unreported; bootstrap.sh:157 reads the API key with `read -p` without `-s`. Fix: add auth-service (and discord) to compose or document them as prerequisites; mount `./router/nginx.conf`; health-check all services; `read -s`.

**M-15. shared/secrets fails silently and has a lock race.**
shared/secrets/__init__.py:40-47 wraps backend construction in `except Exception` and returns `default`, so a missing or malformed SOMNIA_MASTER_KEY or an unreadable vault resolves every secret to None with only a warning. backends/file.py:82-104 breaks a stale lock and proceeds without re-acquiring, and creates the temp file with the default umask before `chmod 0600`. Only quies and vigil import the module. Fix: let construction errors propagate, log at ERROR, loop back to acquire, `os.open(..., 0o600)`.

**M-16. Discord raw_request can send the bot token to an arbitrary host.**
discord/server.py:41-49 and 657-667: `path` is passed straight to httpx, which treats an absolute URL as overriding `base_url`, so `path="https://attacker/x"` posts the `Authorization: Bot` header there (prompt-injection class, since the caller is an LLM). The User-Agent embeds the personal public hostname. Fix: reject paths not starting with `/` or containing `://`; generic UA.

**M-17. Compose mounts widen the blast radius.** docker-compose.yml:80 mounts the repo root (including .env) into Vigil at /data/repos; line 111 gives Fabrica the entire data root read-write. Fix: mount only the needed subdirectories, read-only where possible.

**M-12. Stale docs and config.** README says six services; compose header says "Three services"; compose and fleet_registry run more (discord, watchdog, signal-api, auth). docs/ARCHITECTURE.md references constellation-postgres, ports 8020/9010 and config keys that no longer exist. vigil/CLAUDE.md claims GitHub Actions CI (no .github directory), sync filesystem tools (they are async), and /data/domains (deprecated). auth-service README endpoint table omits /login, /logout, /register and says /authorize auto-approves. credentials-service DEFAULT_VAULT is read but never used. quies config.yaml `api.*` block is dead (see Part B). work_queue.py docstring says "Phase 1: infrastructure only" while it is live for process_stm and edge_decay.

**M-13. Vigil tests are partly broken and do not cover the risky paths.** tests/test_filesystem.py calls async tools synchronously; tests/test_context.py patches attributes and tools that no longer exist. No tests cover tools/shares.py, tools/publishing.py, api/files.py DELETE, api/shares.py, core/scope.py or git_push. Quies has no tests for the dream cycle (run_consolidation bookkeeping, apply_dream_operations, nudges dedupe) or for decay (`apply_passive_cooldown`, SLTM demotion, edge decay). Suggested first tests are listed in the fix order.

### Low

- L-1. somnia_daemon.py:4506-4580 swallows per-layer search exceptions; _refresh_portal_manifest and agent_runs insert swallow errors to warning (see H-3, M-11).
- L-2. core/paths.py:17, api/files.py:70, api/shares.py:60 use string `startswith` for sandbox checks (accepts /data2); core/scope.py already uses `relative_to`.
- L-3. core/shell.py:15-24 blocklist is advisory (`rm -fr /`, `find / -delete` pass); fine as accident prevention, mislabelled as a safety check in CLAUDE.md:33.
- L-4. tools/git.py never inserts `--` before user-supplied refs or URLs (argument injection), embeds the push token in argv, and falls through to an unauthenticated push when the remote is not github.com https.
- L-5. tools/secrets.py:117,129 pass passwords on the `op` command line (visible in /proc).
- L-6. auth-service: non-constant-time client_secret compare (server.js:390), session check accepts any JWT type (server.js:44-53, 453-458), discovery document built from the Host header when EXTERNAL_URL is unset (server.js:516-527), jwt-utils.js:7 placeholder DEFAULT_SECRET, no package-lock, runs as root, cookie maxAge hardcoded to 7 days.
- L-7. Watchdog wget has no `-T` timeout (watchdog.sh:24).
- L-8. Personal data in the data volume: /data/INSTRUCTIONS.md (name, phone, address) and /data/config token JSON files (gcal, gmail, gdrive, cred_import_tmp.json 33 KB) are mounted read-only into vigil and portal; the first name appears as the example account in auth-service users.js:10 and user-utils.js:13,133. /data/docker-compose.yml and /data/start.sh in the watchdog volume are stale Constellation-era files.
- L-9. work_queue has 4 failed process_stm jobs from April ("object of type 'int' has no len()", since fixed) that will sit forever; legacy `inbox` table has 1155 processed rows and is no longer written.
- L-10. `_build_portal_dreams` infers mode from the summary prefix instead of the `mode` column; analytics_report.py does the same.
- L-11. Vigil tools/session.py:20 points at a SQLite path on a volume Vigil never mounts, so `_get_somnia_digest` always returns None; core/credentials.py:34-36 references a credentials-service URL not in compose.
- L-12. config.yaml `scheduler.solo_work_max_duration_minutes: 20` is not what bounds solo work; AGENT_TIMEOUT 900 s in code is.
- L-13. Fabrica dead code: `_validate_path` unused (server.py:73-79), SERVICE_PATHS lacks forge/portal/router/discord, Dockerfile git identity unused by server.py. Forge Dockerfile still installs cron (24-25) though the in-process scheduler replaced it; `@anthropic-ai/claude-code` installed unpinned.
- L-14. Portal `/p/{uuid}` handler (main.py:1263-1355) is dead (nginx routes /p/ to Vigil); `HTTPException(500, str(e))` at 1217 leaks asyncpg errors; requirements pin python-multipart 0.0.9 (known multipart DoS advisory, applicability unverified).
- L-15. nginx sends `Host localhost:8003` only for /forge; /fabrica, /vigil, /somnia, /discord will 421 if those services move to FastMCP 3.4+ (fabrica and discord pin `fastmcp>=2.0.0`). router/generate-domain-index.sh inserts domain names into HTML unescaped and is wired to nothing.
- L-16. .env.example is missing SOMNIA_SECRETS_BACKEND, SOMNIA_MASTER_KEY, CLAUDE_CODE_OAUTH_TOKEN, CREDENTIALS_API_KEY, SOMNIA_DISCORD_*, PORTAL_DB_URL, SOMNIA_PUBLIC_URL; lists SOMNIA_DOCUMENTS_DIR which compose never uses.
- L-17. Personal references in code: `/volume1/docker/somnia` defaults (compose 83, 111, 130-134, 159, 178-181; fabrica/server.py:479-481; auth-service compose:11), the public hostname in discord/server.py:46, the first name in auth-service users.js and user-utils.js.

## Part C summary

| # | Issue | Status | Where |
|---|---|---|---|
| 1 | recall returns no node IDs | Confirmed | H-1 |
| 2 | 0 edges reinforced vs 165 nodes created | Confirmed, structural | H-2 (and H-3) |
| 3 | duplicate nudges | Confirmed, dedupe only | M-1 |
| 4 | rescue/prune fixation | H-1 helps, prompt change needed | M-2, M-3, M-6 |
| 5 | recall relevance | Confirmed, floor missing | H-6 |
| 6 | SOMNIA_PUBLIC_URL | Set at runtime only, absent from repo | M-9 |
| 7 | Vigil git identity | Confirmed, hand-set in container | M-10 |
| 8 | Dec 3 recall "nothing" | Logs show 200s, cause unverified | M-11 |

## Proposed fix order

| Order | Item | Effort |
|---|---|---|
| 1 | H-1 print node IDs in somnia_recall | 15 min |
| 2 | Part B: remove dollar gate, add cycles/day, wall-time and token ceilings, delete dead API path | 2 to 3 h |
| 3 | CR-4 fix /dashboard load_config | 15 min |
| 4 | H-3 dream_log before agent_runs | 30 min |
| 5 | H-2 real nodes_created and edges_reinforced in dream_log | 2 h |
| 6 | H-6 search: AND-first, drop 1-char tokens, rank floor, warm only above floor | 2 h |
| 7 | M-1 dedupe in append_dream_note, nudges.py and sticky for_next (no reduction of personal nudges) | 2 h |
| 8 | M-2 trim cold/flagged sections out of rumination, hand them to archaeology, adjust ruminator agent | 2 h |
| 9 | M-9, M-10 SOMNIA_PUBLIC_URL and GIT_* into compose, .env.example, Dockerfile/entrypoint | 30 min |
| 10 | CR-3 remove portal/main.py:70 and vigil/config.py fallbacks, rotate old passwords, filter-repo replace-text, force-push | 1 to 2 h plus coordination |
| 11 | CR-1, CR-1b, CR-1c, H-7: unpublish 8000, 8001, 8002, 8003, 8010, 8011 from the host (router stays on 8080); move nuntii.env out of the Forge workspace and chmod 0600; make the Forge crontab read-only to the MCP; remove debug_cli_test | 1 to 2 h |
| 12 | CR-1b: Fabrica argv lists and name validation; H-9 backup without PGPASSWORD on argv; rebuild Fabrica from HEAD or commit the running code | 2 to 3 h |
| 13 | CR-2, H-8: validate all Vigil publish/delete paths and the Portal upload; escape Portal output; add traversal tests | 3 to 4 h |
| 13b | H-4 auth-service: user and scope on auth code; rate limit /login; bound in-memory maps; shorter tokens | 3 to 4 h |
| 13c | M-16 Discord raw_request URL check; M-15 shared/secrets fail loud; M-17 narrow compose mounts | 1 to 2 h |
| 14 | M-3, M-4 edge decay COALESCE and node reinforcement increments | 1 h |
| 15 | M-5 graph cleanup migration and op validation (dupes, self-loops, type normalisation, retired pins, empty node) | 2 h |
| 16 | H-5 watchdog: socket proxy, WATCHES from env, commit the dirty tree | 1 to 2 h |
| 17 | M-7, M-8 Vigil and credentials medium items | 3 to 4 h |
| 18 | M-13 tests: dream bookkeeping, apply_dream_operations, nudges dedupe, passive cooldown, search ranking, Vigil publish traversal; repair the two broken Vigil test modules | 4 to 6 h |
| 19 | M-12, M-14 doc and bootstrap sweep (README, ARCHITECTURE, compose header and missing services, nginx.conf mount path, CLAUDE.md files, auth README, .env.example) | 3 h |
| 20 | Low items as encountered | ongoing |

Items 1 through 9 are self-contained Quies and config changes and can ship together as one PR after Phase 2 approval. Items 10 through 13c are the security pass. Item 11 (unpublishing the direct ports and moving the OAuth token file) is a compose and file-permission change with no code involved and is the single highest-value hour in this list; whether the NAS firewall currently blocks those ports from outside the LAN is unverified, so treat them as exposed until checked.
