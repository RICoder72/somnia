#!/usr/bin/env python3
"""
Somnia Daemon

HTTP server that orchestrates Claude's dream cycles.
Includes background dream scheduler with rumination support.

PostgreSQL backend via daemon/db.py.
"""

import os
import sys
import json
import re
import subprocess
import uuid
import threading
import time
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from flask import Flask, jsonify, request
import yaml
from settings import cfg, cfg_section, raw_yaml, APP_DIR, DATA_DIR, SOLO_WORK_DIR, CONFIG_PATH

from db import execute, execute_many, init_db as db_init, get_conn, put_conn
from nudges import build_dream_note_nudges, is_near_duplicate, _parse_note as _parse_dream_note
from work_queue import (
    register_activity,
    run_cycle,
    JobResult,
    Budget,
    TIER_PROCESS_STM,
    TIER_EDGE_DECAY,
)

# shared/ is mounted at /opt/shared (or /app/shared via compose)
import sys as _sys
for _shared_root in ('/opt', '/app'):
    if _shared_root not in _sys.path:
        _sys.path.insert(0, _shared_root)

app = Flask(__name__)
logger = logging.getLogger(__name__)

# Paths - separate app code from persistent data
# Path constants and CONFIG_PATH now imported from settings
PROMPTS_DIR = APP_DIR / "prompts"


# ============================================================================
# CONFIG — resolved by settings.py (env → yaml → defaults)
# Legacy CONFIG dict retained as a shim for code that reads nested
# structures directly (decay.type_profiles, etc.). New code should
# use cfg("section.key") or cfg_section("section").
CONFIG = {
    'api': cfg_section('api'),
    'scheduler': cfg_section('scheduler'),
    'budget': cfg_section('budget'),
    'decay': cfg_section('decay'),
    'edges': cfg_section('edges'),
    'graph': cfg_section('graph'),
    'logging': cfg_section('logging'),
    # Legacy alias — code that reads CONFIG['consolidation'] gets
    # redirected to scheduler values.
    'consolidation': {
        'min_inbox_items': cfg('scheduler.min_inbox_items'),
    },
}

# ============================================================================
# STRUCTURAL EDGE TYPES
# Edges with is_structural=True carry behavioral semantics that the daemon
# acts on — not just labels. Add new types here; the daemon checks this dict.
# ============================================================================

STRUCTURAL_EDGE_TYPES = {
    'superseded_by': {
        # Source was renamed/replaced by target.
        # Source node is treated as retired: suppressed from active dashboards,
        # dream cycle won't write new edges to it as if it's active.
        'suppress_source': True,
        'warmth_cascade': False,
        'cascade_factor': 0.0,
    },
    'part_of': {
        # Source is a component/subproject of target.
        # Warmth propagates upward: reinforcing the child warms the parent.
        'suppress_source': False,
        'warmth_cascade': True,
        'cascade_factor': 0.3,   # 30% of source warmth applied to parent
    },
    'merged_into': {
        # Source was absorbed into target; source is a redirect shell.
        # Treated like superseded_by but implies content was folded in.
        'suppress_source': True,
        'warmth_cascade': False,
        'cascade_factor': 0.0,
    },
}

def get_structural_edges(node_id: str, direction: str = 'outgoing') -> list[dict]:
    """Return structural edges for a node. direction: 'outgoing' | 'incoming' | 'both'."""
    try:
        if direction == 'outgoing':
            rows = execute(
                "SELECT * FROM edges WHERE source_id = %s AND is_structural = TRUE",
                (node_id,), fetch=True
            )
        elif direction == 'incoming':
            rows = execute(
                "SELECT * FROM edges WHERE target_id = %s AND is_structural = TRUE",
                (node_id,), fetch=True
            )
        else:
            rows = execute(
                "SELECT * FROM edges WHERE (source_id = %s OR target_id = %s) AND is_structural = TRUE",
                (node_id, node_id), fetch=True
            )
        return [dict(r) for r in (rows or [])]
    except Exception:
        return []

def is_node_retired(node_id: str) -> bool:
    """True if node has a superseded_by or merged_into outgoing structural edge."""
    edges = get_structural_edges(node_id, direction='outgoing')
    return any(e['type'] in ('superseded_by', 'merged_into') for e in edges)

def cascade_structural_warmth(node_id: str, delta: float):
    """If node has a part_of edge, apply cascaded warmth to the parent node."""
    edges = get_structural_edges(node_id, direction='outgoing')
    for edge in edges:
        if edge['type'] == 'part_of':
            cfg = STRUCTURAL_EDGE_TYPES['part_of']
            parent_delta = delta * cfg['cascade_factor']
            if parent_delta > 0:
                warm_nodes([edge['target_id']], delta=parent_delta)



# ============================================================================
# AUTH
# ============================================================================

def get_claude_auth():
    """Retrieve Claude authentication via the unified secrets interface.

    Tries shared.secrets first (respects SOMNIA_SECRETS_BACKEND), then
    falls back to env vars and op CLI for backward compatibility during
    the transition period.
    """
    # Primary path: shared secrets module
    try:
        from shared.secrets import get_secret
        oauth = get_secret("claude.oauth_token")
        if oauth:
            return ('oauth', oauth)
        api_key = get_secret("claude.api_key")
        if api_key:
            return ('api_key', api_key)
    except ImportError:
        pass
    except Exception as e:
        app.logger.debug(f"shared.secrets lookup failed: {e}")

    # Fallback: direct env vars (covers cases where shared module
    # is available but backend doesn't have the key yet)
    oauth = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
    if oauth:
        return ('oauth', oauth)
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if api_key:
        return ('api_key', api_key)

    # Last resort: op CLI (1Password direct, no shared module needed)
    oauth_ref = cfg('api.oauth_credentials_ref')
    try:
        result = subprocess.run(
            ["op", "read", oauth_ref],
            capture_output=True, text=True, timeout=30
        )
        if result.returncode == 0 and result.stdout.strip():
            return ('oauth', result.stdout.strip())
    except Exception:
        pass

    api_ref = cfg('api.credentials_ref')
    try:
        result = subprocess.run(
            ["op", "read", api_ref],
            capture_output=True, text=True, timeout=30
        )
        if result.returncode == 0 and result.stdout.strip():
            return ('api_key', result.stdout.strip())
    except Exception:
        pass

    return (None, None)


def get_api_key():
    """Return the raw Anthropic API key.

    Tries shared.secrets → env var → op CLI, in order.
    """
    # Primary: shared secrets
    try:
        from shared.secrets import get_secret
        key = get_secret("claude.api_key")
        if key:
            return key
    except ImportError:
        pass
    except Exception:
        pass

    # Fallback: direct env var
    key = os.environ.get("ANTHROPIC_API_KEY")
    if key:
        return key

    # Last resort: op CLI
    api_ref = cfg('api.credentials_ref')
    try:
        result = subprocess.run(
            ["op", "read", api_ref],
            capture_output=True, text=True, timeout=30
        )
        if result.returncode == 0:
            return result.stdout.strip() or None
    except Exception:
        pass
    return None


# ============================================================================
# PROMPT & DATA HELPERS
# ============================================================================

def load_prompt(name):
    """Load a prompt file."""
    path = PROMPTS_DIR / f"{name}.md"
    with open(path) as f:
        return f.read()


def read_continuity_note():
    """Read the last continuity note left by a previous rumination instance."""
    path = DATA_DIR / "continuity_note.md"
    if path.exists():
        return path.read_text().strip()
    return None


def write_continuity_note(note):
    """Save a continuity note for the next rumination instance."""
    path = DATA_DIR / "continuity_note.md"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(note.strip())
    except PermissionError as e:
        logger.warning(f"Could not write continuity note (permissions): {e}")
        log_event('warning', 'rumination',
                  f'Continuity note write failed: {e}',
                  {'path': str(path)})


def resolve_edge_ids(edge_ids_json):
    """Convert edge UUIDs from dream log to readable source->target format."""
    try:
        edge_ids = json.loads(edge_ids_json) if isinstance(edge_ids_json, str) else edge_ids_json
    except (json.JSONDecodeError, TypeError):
        return []

    if not edge_ids:
        return []

    resolved = []
    for eid in edge_ids:
        # Agent-based dreams store dummy integer counts, not real UUIDs.
        # Skip non-string IDs to avoid text=integer type mismatch.
        if not isinstance(eid, str):
            continue
        row = execute(
            "SELECT source_id, target_id, type FROM edges WHERE id = %s",
            (eid,), fetch='one')
        if row:
            resolved.append(f"{row['source_id']} --[{row['type']}]--> {row['target_id']}")
        else:
            resolved.append(f"(edge {eid[:8]}... not found)")
    return resolved


def enrich_dream(dream):
    """Add resolved edge info and computed fields to a dream record."""
    d = dict(dream) if not isinstance(dream, dict) else dream.copy()

    if d.get('started_at') and d.get('ended_at'):
        start = d['started_at'] if isinstance(d['started_at'], datetime) else datetime.fromisoformat(str(d['started_at']))
        end = d['ended_at'] if isinstance(d['ended_at'], datetime) else datetime.fromisoformat(str(d['ended_at']))
        d['duration_seconds'] = int((end - start).total_seconds())
    else:
        d['duration_seconds'] = None

    summary = d.get('summary', '')
    if summary and summary.startswith('[ruminate]'):
        d['mode'] = 'rumination'
    elif summary and summary.startswith('[process]'):
        d['mode'] = 'processing'
    elif summary and summary.startswith('[solo_work]'):
        d['mode'] = 'solo_work'
    else:
        d['mode'] = 'unknown'

    d['edges_created_resolved'] = resolve_edge_ids(d.get('edges_created'))

    for field in ('nodes_created', 'edges_reinforced'):
        val = d.get(field)
        if isinstance(val, str):
            try:
                d[field] = json.loads(val)
            except (json.JSONDecodeError, TypeError):
                d[field] = []
        elif val is None:
            d[field] = []

    # Convert datetime objects to ISO strings for JSON serialization
    for field in ('started_at', 'ended_at'):
        if isinstance(d.get(field), datetime):
            d[field] = d[field].isoformat()

    return d


def _to_datetime(val):
    """Convert a value to datetime, handling both strings and datetime objects."""
    if isinstance(val, datetime):
        return val
    if isinstance(val, str):
        return datetime.fromisoformat(val)
    return None


def find_gap_periods(gap_threshold_hours=2, max_periods=5):
    """Identify periods of inactivity where dreams/ruminations occurred."""
    rows = execute(
        "SELECT timestamp FROM activity "
        "WHERE type IN ('recall', 'remember', 'status') "
        "ORDER BY timestamp ASC",
        fetch='all') or []
    interactions = [_to_datetime(row['timestamp']) for row in rows]

    dream_rows = execute(
        "SELECT * FROM dream_log WHERE interrupted = FALSE ORDER BY started_at ASC",
        fetch='all') or []
    dreams = [enrich_dream(row) for row in dream_rows]

    if not interactions or not dreams:
        return []

    threshold = timedelta(hours=gap_threshold_hours)
    periods = []

    for i in range(1, len(interactions)):
        gap_start = interactions[i - 1]
        gap_end = interactions[i]
        gap_duration = gap_end - gap_start

        if gap_duration >= threshold:
            gap_dreams = [
                d for d in dreams
                if gap_start <= _to_datetime(d['started_at']) <= gap_end
            ]
            if gap_dreams:
                periods.append({
                    "gap_start": gap_start.isoformat(),
                    "gap_end": gap_end.isoformat(),
                    "gap_hours": round(gap_duration.total_seconds() / 3600, 1),
                    "dream_count": len(gap_dreams),
                    "dreams": gap_dreams
                })

    last_interaction = interactions[-1]
    now = datetime.now(last_interaction.tzinfo)
    if now - last_interaction >= threshold:
        open_dreams = [
            d for d in dreams
            if _to_datetime(d['started_at']) > last_interaction
        ]
        if open_dreams:
            periods.append({
                "gap_start": last_interaction.isoformat(),
                "gap_end": None,
                "gap_hours": round((now - last_interaction).total_seconds() / 3600, 1),
                "dream_count": len(open_dreams),
                "dreams": open_dreams
            })

    return periods[-max_periods:]


def get_inbox_items(batch_size: int = 60):
    """Get unprocessed STM nodes (short-term memory).
    Batched to avoid blowing out the dream prompt context window.
    Process cycles will drain the queue across multiple runs.
    """
    rows = execute(
        "SELECT id, content, domain, source, captured_at FROM stm_nodes ORDER BY captured_at LIMIT %s",
        (batch_size,), fetch='all') or []
    # Convert timestamps for JSON
    items = []
    for row in rows:
        d = dict(row)
        if isinstance(d.get('captured_at'), datetime):
            d['captured_at'] = d['captured_at'].isoformat()
        items.append(d)
    return items


def get_last_dream():
    """Get the most recent dream log entry."""
    row = execute(
        "SELECT * FROM dream_log ORDER BY ended_at DESC NULLS LAST LIMIT 1",
        fetch='one')
    if row:
        d = dict(row)
        for field in ('started_at', 'ended_at'):
            if isinstance(d.get(field), datetime):
                d[field] = d[field].isoformat()
        return d
    return None


def get_last_phase_end(phase_prefix=None):
    """Get ended_at of the most recent completed dream, optionally filtered by phase.
    
    phase_prefix: None for any phase, '[ruminate]' for rumination, '[solo_work]' for solo-work.
    Returns datetime or None.
    """
    if phase_prefix:
        row = execute(
            "SELECT ended_at FROM dream_log "
            "WHERE interrupted = FALSE AND summary LIKE %s "
            "ORDER BY ended_at DESC NULLS LAST LIMIT 1",
            (phase_prefix + '%',), fetch='one')
    else:
        row = execute(
            "SELECT ended_at FROM dream_log "
            "WHERE interrupted = FALSE "
            "ORDER BY ended_at DESC NULLS LAST LIMIT 1",
            fetch='one')
    if row and row.get('ended_at'):
        return _to_datetime(row['ended_at'])
    return None


def check_global_cooldown():
    """Check if the global cooldown between any autonomous phase has elapsed.
    
    Measured from the later of (last dream end, last interaction), so the first
    phase doesn't fire until you've been away long enough either.
    
    Returns (ok: bool, reason: str).
    """
    cooldown_min = cfg('scheduler.global_cooldown_minutes')
    cooldown = timedelta(minutes=cooldown_min)

    last_dream_end = get_last_phase_end()
    last_interaction = get_last_interaction()

    # Use the more recent of the two as the reference point
    reference = None
    if last_dream_end and last_interaction:
        # Make both offset-aware or offset-naive for comparison
        lde = last_dream_end
        li = last_interaction
        if lde.tzinfo and not li.tzinfo:
            li = li.replace(tzinfo=lde.tzinfo)
        elif li.tzinfo and not lde.tzinfo:
            lde = lde.replace(tzinfo=li.tzinfo)
        reference = max(lde, li)
    elif last_dream_end:
        reference = last_dream_end
    elif last_interaction:
        reference = last_interaction

    if not reference:
        return True, "No previous activity"

    now = datetime.now(reference.tzinfo) if reference.tzinfo else datetime.now()
    if now - reference < cooldown:
        remaining = cooldown - (now - reference)
        return False, f"Global cooldown active, {remaining.seconds // 60}m remaining"
    return True, "Global cooldown cleared"


# ============================================================================
# HEAT MAP — Automatic Decay Mechanics
# ============================================================================

def warm_nodes(node_ids, delta=0.02, _cascade=True):
    """Bump decay_state up for accessed nodes. Capped at 1.0. Promotes SLTM→LTM.
    If a node has a part_of structural edge, cascades fractional warmth to its parent.
    _cascade=False breaks the recursion (parents don't cascade to grandparents).
    """
    if not node_ids:
        return
    for nid in node_ids:
        execute("""
            UPDATE nodes SET decay_state = LEAST(1.0, decay_state + %s),
            last_accessed = NOW(),
            memory_layer = 'ltm'
            WHERE id = %s
        """, (delta, nid))
        # Cascade warmth upward through part_of structural edges (one level only)
        if _cascade:
            try:
                cascade_structural_warmth(nid, delta)
            except Exception:
                pass  # never let cascade errors break warm_nodes


def apply_passive_cooldown():
    """Apply decay to all nodes each scheduler cycle.

    Decay reform model (pg_009 + workspaces/somnia/GRAPH_MEMORY_DESIGN.md):

    Effective decay rate = base_rate * type_profile.rate_multiplier
                                     * connectivity_multiplier (if enabled)

    Effective floor = max of all applicable floors:
      - pinned_floor       (if pinned)
      - foundational_floor (if foundational=true)
      - type_profile.floor (per-type minimum from config)
      - connectivity_floor (proportional to edge count)
      - reinforcement_floor (if reinforced >= stable_count)

    Whichever protection applies most strongly wins. The result is that
    important nodes (pinned, foundational, highly connected, well reinforced,
    or of a structurally important type like 'concept' or 'archetype')
    naturally resist decay through whichever lever is most relevant.
    """
    decay_cfg = CONFIG.get('decay', {})
    base_rate            = decay_cfg.get('passive_cooldown_per_cycle', 0.0005)
    sltm_threshold       = decay_cfg.get('sltm_threshold', 0.05)
    pinned_floor         = decay_cfg.get('pinned_floor', 0.5)
    foundational_floor   = decay_cfg.get('foundational_floor', 0.35)
    reinf_floor          = decay_cfg.get('reinforcement_floor', 0.20)
    stable_count         = decay_cfg.get('stable_reinforcement_count', 5)
    use_connectivity     = decay_cfg.get('connectivity_decay_reduction', True)
    conn_tiers           = decay_cfg.get('connectivity_tiers', {5: 0.75, 10: 0.50, 20: 0.25})
    conn_floor_per_edge  = decay_cfg.get('connectivity_floor_per_edge', 0.01)
    conn_floor_max       = decay_cfg.get('connectivity_floor_max', 0.30)
    type_profiles        = decay_cfg.get('type_profiles', {})

    # Sort connectivity tiers descending so we match highest first
    sorted_tiers = sorted(conn_tiers.items(), key=lambda x: -x[0])

    # Single-pass per-row update. We need per-row computation for the
    # multi-source floor resolution; SQL-only is no longer expressive enough.
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT n.id, n.type, n.decay_state, n.reinforcement_count,
                       n.pinned, n.foundational,
                       COUNT(DISTINCT e.id) as edge_count
                FROM nodes n
                LEFT JOIN edges e ON e.source_id = n.id OR e.target_id = n.id
                WHERE n.decay_state > 0.0
                GROUP BY n.id, n.type, n.decay_state, n.reinforcement_count,
                         n.pinned, n.foundational
            """)
            rows = cur.fetchall()

            updates = []
            for row in rows:
                node_id, ntype, decay_state, reinf_count, is_pinned, \
                    is_foundational, edge_count = row

                # ── Decay rate ────────────────────────────────────────
                profile = type_profiles.get(ntype, {})
                type_mult = profile.get('rate_multiplier', 1.0)

                conn_mult = 1.0
                if use_connectivity:
                    for threshold, mult in sorted_tiers:
                        if edge_count >= threshold:
                            conn_mult = mult
                            break

                effective_rate = base_rate * type_mult * conn_mult

                # ── Floor (max of all applicable protections) ─────────
                floors = [0.0]
                if is_pinned:
                    floors.append(pinned_floor)
                if is_foundational:
                    floors.append(foundational_floor)
                # Type floor — applies to everything, even unreinforced nodes
                floors.append(profile.get('floor', 0.0))
                # Connectivity floor — proportional to edge count, capped
                floors.append(min(conn_floor_max, edge_count * conn_floor_per_edge))
                # Reinforcement floor — only if reinforced enough
                if reinf_count >= stable_count:
                    floors.append(reinf_floor)

                effective_floor = max(floors)

                new_decay = max(effective_floor, decay_state - effective_rate)

                if new_decay != decay_state:
                    updates.append((new_decay, node_id))

            # Batch the writes
            if updates:
                cur.executemany(
                    "UPDATE nodes SET decay_state = %s WHERE id = %s",
                    updates
                )

            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        put_conn(conn)

    # Demote deeply cold LTM nodes to SLTM (not pinned, not foundational).
    # Foundational nodes never demote to SLTM regardless of decay — that's
    # the whole point of the flag.
    execute("""
        UPDATE nodes SET memory_layer = 'sltm'
        WHERE memory_layer = 'ltm'
          AND pinned = FALSE
          AND foundational = FALSE
          AND decay_state <= %s
    """, (sltm_threshold,))


def get_graph_stats():
    """Get basic graph statistics."""
    stats = {}
    row = execute("SELECT COUNT(*) as count FROM nodes WHERE memory_layer = 'ltm'", fetch='one')
    stats['node_count'] = row['count']
    row = execute("SELECT COUNT(*) as count FROM nodes WHERE memory_layer = 'sltm'", fetch='one')
    stats['sltm_count'] = row['count']
    row = execute("SELECT COUNT(*) as count FROM edges", fetch='one')
    stats['edge_count'] = row['count']
    row = execute("SELECT COUNT(*) as count FROM stm_nodes", fetch='one')
    stats['inbox_pending'] = row['count']
    row = execute("SELECT AVG(decay_state) as avg FROM nodes WHERE memory_layer = 'ltm'", fetch='one')
    stats['avg_decay'] = row['avg'] if row['avg'] else 1.0
    row = execute("SELECT COUNT(*) as count FROM nodes WHERE pinned = TRUE", fetch='one')
    stats['pinned_count'] = row['count']
    return stats


def get_pinned_nodes():
    """Query nodes where pinned = TRUE."""
    rows = execute(
        "SELECT * FROM nodes WHERE pinned = TRUE ORDER BY last_accessed DESC",
        fetch='all') or []
    return [dict(row) for row in rows]


# ============================================================================
# ACTIVITY TRACKING
# ============================================================================

def record_activity(activity_type, metadata=None):
    """Record an interaction or event in the activity log."""
    import psycopg2.extras
    execute(
        "INSERT INTO activity (id, type, timestamp, metadata) VALUES (%s, %s, %s, %s)",
        (str(uuid.uuid4()), activity_type, datetime.now(timezone.utc).isoformat(),
         json.dumps(metadata) if metadata else None)
    )


def log_event(level, source, message, metadata=None, dream_id=None):
    """Write a structured event to the system_log table.
    
    Use for important, queryable events — not debug traces.
    Levels: 'error', 'warning', 'info'
    Sources: 'scheduler', 'dream', 'rumination', 'solo_work', 'recovery', 'backup', 'api'
    """
    try:
        execute(
            "INSERT INTO system_log (id, level, source, message, metadata, dream_id) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (str(uuid.uuid4()), level, source, message,
             json.dumps(metadata) if metadata else None,
             dream_id)
        )
    except Exception as e:
        # Never let logging failures propagate — fall back to stderr
        logger.error(f"log_event failed ({level}/{source}): {e}")


def get_last_interaction():
    """Get timestamp of most recent user-facing interaction."""
    row = execute(
        "SELECT timestamp FROM activity "
        "WHERE type IN ('recall', 'remember', 'status') "
        "ORDER BY timestamp DESC LIMIT 1",
        fetch='one')
    if row:
        return _to_datetime(row['timestamp'])
    return None


def get_dreams_since_last_interaction():
    """Count dreams since last user interaction."""
    last = get_last_interaction()
    if not last:
        row = execute(
            "SELECT COUNT(*) as count FROM activity WHERE type IN ('dream', 'rumination')",
            fetch='one')
        return row['count']

    row = execute(
        "SELECT COUNT(*) as count FROM activity "
        "WHERE type IN ('dream', 'rumination') AND timestamp > %s",
        (last.isoformat(),), fetch='one')
    return row['count']


def get_ruminations_since_last_interaction():
    """Count rumination-only dreams since last user interaction."""
    last = get_last_interaction()
    if not last:
        row = execute(
            "SELECT COUNT(*) as count FROM activity WHERE type = 'rumination'",
            fetch='one')
        return row['count']

    row = execute(
        "SELECT COUNT(*) as count FROM activity "
        "WHERE type = 'rumination' AND timestamp > %s",
        (last.isoformat(),), fetch='one')
    return row['count']


def get_solo_work_since_last_interaction():
    """Count solo-work sessions since last user interaction."""
    last = get_last_interaction()
    if not last:
        row = execute(
            "SELECT COUNT(*) as count FROM activity WHERE type = 'solo_work'",
            fetch='one')
        return row['count']

    row = execute(
        "SELECT COUNT(*) as count FROM activity "
        "WHERE type = 'solo_work' AND timestamp > %s",
        (last.isoformat(),), fetch='one')
    return row['count']


def _utc_day_start():
    """Midnight UTC today. All daily accounting uses UTC so it matches dream_log."""
    return datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)


def get_daily_cost():
    """CLI-estimated cost (total_cost_usd from claude --output-format json) since
    UTC midnight. Informational only: every phase runs through the Claude Code
    CLI on the OAuth subscription, so this number is a token-based estimate, not
    a bill, and nothing gates on it any more (see check_daily_limits)."""
    row = execute(
        "SELECT COALESCE(SUM(total_cost_usd), 0) as total FROM diagnostics "
        "WHERE timestamp >= %s",
        (_utc_day_start(),), fetch='one')
    return float(row['total']) if row else 0.0


def get_daily_usage():
    """Runaway guards' view of today (UTC): cycles per mode, agent wall time,
    tokens. Interrupted/failed runs count too, so a crash loop is bounded."""
    day = _utc_day_start()
    rows = execute(
        "SELECT COALESCE(mode, 'process') AS mode, COUNT(*) AS n, "
        "       COALESCE(SUM(EXTRACT(EPOCH FROM (COALESCE(ended_at, NOW()) - started_at))), 0) AS secs "
        "FROM dream_log WHERE started_at >= %s GROUP BY COALESCE(mode, 'process')",
        (day,), fetch='all') or []
    cycles = {r['mode']: int(r['n']) for r in rows}
    agent_seconds = sum(float(r['secs'] or 0) for r in rows)
    tok = execute(
        "SELECT COALESCE(SUM(COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0)), 0) AS t "
        "FROM diagnostics WHERE timestamp >= %s",
        (day,), fetch='one')
    return {
        "cycles": cycles,
        "agent_minutes": round(agent_seconds / 60.0, 1),
        "tokens": int(tok['t']) if tok else 0,
        "cost_estimate_usd": round(get_daily_cost(), 4),
        "day_start_utc": day.isoformat(),
    }


def check_daily_limits(mode):
    """Replacement for the retired dollar cap. Returns (ok, reason).

    Three ceilings, all from the `limits` config section (0 disables one):
      limits.max_<mode>_per_day        cycles of this mode since UTC midnight
      limits.max_agent_minutes_per_day summed agent wall time, all modes
      limits.max_tokens_per_day        input+output tokens, all modes
    """
    usage = get_daily_usage()
    key = {'process': 'process', 'ruminate': 'ruminate',
           'solo_work': 'solo_work', 'archaeologize': 'archaeologize'}.get(mode, 'process')
    max_cycles = cfg(f'limits.max_{key}_per_day')
    ran = usage['cycles'].get(mode, 0)
    if max_cycles and ran >= max_cycles:
        return False, f"Daily limit: {mode} ran {ran}/{max_cycles} times today (UTC)"
    max_minutes = cfg('limits.max_agent_minutes_per_day')
    if max_minutes and usage['agent_minutes'] >= max_minutes:
        return False, (f"Daily limit: {usage['agent_minutes']:.0f}/{max_minutes} agent minutes "
                       f"used today (UTC)")
    max_tokens = cfg('limits.max_tokens_per_day')
    if max_tokens and usage['tokens'] >= max_tokens:
        return False, f"Daily limit: {usage['tokens']:,}/{max_tokens:,} tokens used today (UTC)"
    return True, ""


def should_solo_work():
    """Decide whether to run a solo-work session.
    
    Requires: global cooldown cleared, own cooldown cleared, STM empty,
    meaningful graph, within budget.
    """
    sched = CONFIG.get('scheduler', {})
    stats = get_graph_stats()

    # Must have a meaningful graph to review
    if stats['node_count'] < 10:
        return False, f"Only {stats['node_count']} nodes, need at least 10 for solo-work"

    # STM must be empty (dreaming caught up)
    if stats['inbox_pending'] > 0:
        return False, "STM has items — should process first, not solo-work"

    # Global cooldown gate
    ok, reason = check_global_cooldown()
    if not ok:
        return False, reason

    # Own cooldown: time since last solo-work
    own_cooldown_min = cfg('scheduler.solo_work_cooldown_minutes')
    last_solo = get_last_phase_end('[solo_work]')
    if last_solo:
        now = datetime.now(last_solo.tzinfo) if last_solo.tzinfo else datetime.now()
        elapsed = now - last_solo
        if elapsed < timedelta(minutes=own_cooldown_min):
            remaining = timedelta(minutes=own_cooldown_min) - elapsed
            return False, f"Solo-work cooldown active, {remaining.seconds // 60}m remaining"

    # Daily runaway guards (cycles, agent minutes, tokens). The dollar cap is retired.
    ok, reason = check_daily_limits('solo_work')
    if not ok:
        return False, reason

    return True, "Ready for solo-work"


def should_archaeologize():
    """Decide whether to run an archaeology session (SLTM review).

    Lowest-priority phase. Runs only when processing/rumination/solo-work are
    all in cooldown and the graph has meaningful SLTM content to review.
    """
    sched = CONFIG.get('scheduler', {})
    stats = get_graph_stats()

    sltm_count = stats.get('sltm_count', 0)
    if sltm_count < 3:
        return False, f"Only {sltm_count} SLTM nodes, not enough for archaeology"

    if stats['inbox_pending'] > 0:
        return False, "STM has items — should process first"

    ok, reason = check_global_cooldown()
    if not ok:
        return False, reason

    own_cooldown_min = cfg('scheduler.archaeology_cooldown_minutes')
    last_arch = get_last_phase_end('[archaeologize]')
    if last_arch:
        now = datetime.now(last_arch.tzinfo) if last_arch.tzinfo else datetime.now()
        elapsed = now - last_arch
        if elapsed < timedelta(minutes=own_cooldown_min):
            remaining = timedelta(minutes=own_cooldown_min) - elapsed
            return False, f"Archaeology cooldown active, {remaining.seconds // 60}m remaining"

    # Daily runaway guards (cycles, agent minutes, tokens). The dollar cap is retired.
    ok, reason = check_daily_limits('archaeologize')
    if not ok:
        return False, reason

    return True, f"Ready for archaeology ({sltm_count} SLTM nodes available)"


def get_activity_summary():
    """Get a summary of recent activity for status reporting."""
    row = execute(
        "SELECT type, timestamp FROM activity "
        "WHERE type IN ('recall', 'remember', 'status') "
        "ORDER BY timestamp DESC LIMIT 1",
        fetch='one')
    last_interaction = {"type": row['type'], "timestamp": str(row['timestamp'])} if row else None

    row = execute(
        "SELECT type, timestamp FROM activity "
        "WHERE type IN ('dream', 'rumination') "
        "ORDER BY timestamp DESC LIMIT 1",
        fetch='one')
    last_dream_activity = {"type": row['type'], "timestamp": str(row['timestamp'])} if row else None

    dreams_since = get_dreams_since_last_interaction()
    ruminations_since = get_ruminations_since_last_interaction()

    rows = execute(
        "SELECT type, COUNT(*) as count FROM activity GROUP BY type",
        fetch='all') or []
    totals = {row['type']: row['count'] for row in rows}

    return {
        "last_interaction": last_interaction,
        "last_dream_activity": last_dream_activity,
        "dreams_since_last_interaction": dreams_since,
        "ruminations_since_last_interaction": ruminations_since,
        "totals": totals
    }


# ============================================================================
# DREAM OPERATION PARSING & APPLICATION
# ============================================================================

def extract_json_from_output(output):
    """Extract the operations JSON block from Claude's dream output."""
    if isinstance(output, dict):
        # Try multiple fields where Claude Code CLI might put the response
        text = ''
        for field in ('result', 'raw', 'content', 'text', 'response'):
            val = output.get(field)
            if val and isinstance(val, str) and val.strip():
                text = val
                break
            elif val and isinstance(val, list):
                # content might be a list of blocks
                for block in val:
                    if isinstance(block, dict) and block.get('text'):
                        text = block['text']
                        break
                    elif isinstance(block, dict) and block.get('content'):
                        text = str(block['content'])
                        break
                if text:
                    break

        # Check for messages array (multi-turn format)
        if not text.strip() and 'messages' in output:
            for msg in reversed(output.get('messages', [])):
                if isinstance(msg, dict):
                    msg_content = msg.get('content', '')
                    if isinstance(msg_content, str) and msg_content.strip():
                        text = msg_content
                        break
                    elif isinstance(msg_content, list):
                        for block in msg_content:
                            if isinstance(block, dict) and block.get('text'):
                                text = block['text']
                                break

        if not text.strip():
            logger.warning(
                f"extract_json: all known fields empty. "
                f"Keys present: {list(output.keys())}, "
                f"output_tokens: {output.get('usage', {}).get('output_tokens', '?')}")
            text = str(output)
    else:
        text = str(output)

    json_match = re.search(r'```(?:json)?\s*(\{.*?\})\s*```', text, re.DOTALL)
    if json_match:
        try:
            return json.loads(json_match.group(1))
        except json.JSONDecodeError:
            pass

    json_match = re.search(r'(\{[^{}]*"operations"\s*:\s*\[.*?\]\s*[^{}]*\})', text, re.DOTALL)
    if json_match:
        try:
            return json.loads(json_match.group(1))
        except json.JSONDecodeError:
            pass

    # Also try finding solo-work findings format
    json_match = re.search(r'(\{[^{}]*"findings"\s*:\s*\[.*?\]\s*[^{}]*\})', text, re.DOTALL)
    if json_match:
        try:
            return json.loads(json_match.group(1))
        except json.JSONDecodeError:
            pass

    for match in re.finditer(r'\{[^{}]+\}', text, re.DOTALL):
        try:
            parsed = json.loads(match.group(0))
            if 'operations' in parsed or 'findings' in parsed or 'continuity_note' in parsed:
                return parsed
        except json.JSONDecodeError:
            continue

    return None


def apply_dream_operations(operations_json):
    """Apply operations from Claude's dream output to the database."""
    results = {
        "nodes_created": [], "edges_created": [],
        "edges_reinforced": [], "inbox_processed": [], "errors": []
    }

    if not operations_json or 'operations' not in operations_json:
        return results

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            for op in operations_json.get('operations', []):
                op_type = op.get('op')
                # A failed statement aborts the whole psycopg2 transaction; a
                # savepoint per operation keeps one bad op from voiding the rest.
                cur.execute("SAVEPOINT op")
                try:

                    if op_type == 'create_node':
                        node_id = op.get('id', str(uuid.uuid4()))
                        pinned = op.get('pinned', False)
                        content = (op.get('content') or '').strip()
                        if not content:
                            results['errors'].append(f"create_node {node_id}: empty content refused")
                            continue
                        # One spelling for the type (REVIEW.md M-5: 'wondering_thread'
                        # nodes were invisible to solo work, which queries 'wondering-thread').
                        node_type = str(op.get('type', 'memory')).strip().replace('_', '-')
                        valid_statuses = {'established', 'observed', 'hypothesis', 'speculation'}
                        epistemic_status = op.get('epistemic_status', 'hypothesis')
                        if epistemic_status not in valid_statuses:
                            epistemic_status = 'hypothesis'
                        cur.execute("""
                            INSERT INTO nodes (id, type, content, metadata, pinned, epistemic_status)
                            VALUES (%s, %s, %s, %s, %s, %s)
                            ON CONFLICT (id) DO NOTHING
                        """, (node_id, node_type, content,
                              json.dumps(op.get('metadata', {})), pinned, epistemic_status))
                        results['nodes_created'].append(node_id)

                    elif op_type == 'create_edge':
                        src, dst = op.get('source_id'), op.get('target_id')
                        edge_type = op.get('type', 'relates_to')
                        if not src or not dst:
                            results['errors'].append("create_edge: source_id and target_id are required")
                            continue
                        if src == dst:
                            results['errors'].append(f"create_edge {src}: self-loop refused")
                            continue
                        cur.execute("SELECT id FROM nodes WHERE id IN (%s, %s)", (src, dst))
                        found = {r[0] for r in cur.fetchall()}
                        missing = [n for n in (src, dst) if n not in found]
                        if missing:
                            results['errors'].append(f"create_edge {src}->{dst}: unknown node(s) {missing}")
                            continue
                        # A duplicate (same source, target, type) becomes a reinforcement
                        # instead of a second edge (REVIEW.md M-5).
                        cur.execute("""
                            UPDATE edges SET weight = weight + 0.1, last_reinforced = NOW(),
                                   flagged_for_review = FALSE
                            WHERE source_id = %s AND target_id = %s AND type = %s
                            RETURNING id
                        """, (src, dst, edge_type))
                        dup = cur.fetchone()
                        if dup:
                            results['edges_reinforced'].append(f"{src}->{dst} (existing {edge_type} edge)")
                        else:
                            edge_id = str(uuid.uuid4())
                            cur.execute("""
                                INSERT INTO edges (id, source_id, target_id, type, weight)
                                VALUES (%s, %s, %s, %s, %s)
                                ON CONFLICT (id) DO NOTHING
                            """, (edge_id, src, dst, edge_type, op.get('weight', 1.0)))
                            results['edges_created'].append(edge_id)
                        # Heat map: warm both nodes involved, and count the reinforcement
                        # on the nodes themselves (REVIEW.md M-4: reinforcement_count was
                        # stuck at 1 for every node).
                        dream_warmth = cfg('decay.dream_edge_warmth')
                        cur.execute("""
                            UPDATE nodes SET decay_state = LEAST(1.0, decay_state + %s),
                                   memory_layer = 'ltm',
                                   reinforcement_count = reinforcement_count + 1
                            WHERE id IN (%s, %s)
                        """, (dream_warmth, src, dst))

                    elif op_type == 'reinforce_edge':
                        src, dst = op.get('source_id'), op.get('target_id')
                        cur.execute("""
                            UPDATE edges SET weight = weight + 0.1,
                            last_reinforced = NOW(),
                            flagged_for_review = FALSE
                            WHERE source_id = %s AND target_id = %s
                        """, (src, dst))
                        if cur.rowcount == 0:
                            results['errors'].append(f"reinforce_edge {src}->{dst}: no such edge")
                            continue
                        cur.execute("""
                            UPDATE nodes SET reinforcement_count = reinforcement_count + 1,
                                   last_accessed = NOW()
                            WHERE id IN (%s, %s)
                        """, (src, dst))
                        results['edges_reinforced'].append(f"{src}->{dst}")

                    elif op_type == 'mark_processed':
                        stm_id = op.get('inbox_id') or op.get('stm_node_id')
                        cur.execute("DELETE FROM stm_nodes WHERE id = %s", (stm_id,))
                        cur.execute(
                            "UPDATE inbox SET processed = TRUE WHERE id = %s", (stm_id,))
                        results['inbox_processed'].append(stm_id)

                    elif op_type == 'update_node':
                        node_id = op.get('id')
                        new_content = op.get('new_content', '')
                        reason = op.get('reason', '')
                        if node_id and new_content:
                            # Sovereignty: refuse to modify pinned nodes
                            cur.execute("SELECT pinned FROM nodes WHERE id = %s", (node_id,))
                            check = cur.fetchone()
                            if check and check[0]:
                                results.setdefault('sovereignty_blocked', []).append(
                                    f"update_node blocked for pinned node {node_id}")
                            else:
                                cur.execute("""
                                    UPDATE nodes SET content = %s,
                                    last_accessed = NOW()
                                    WHERE id = %s
                                """, (new_content, node_id))
                                results.setdefault('nodes_updated', []).append(
                                    f"{node_id} ({reason})")

                    elif op_type == 'adjust_decay':
                        node_id = op.get('id')
                        delta = op.get('delta', 0)
                        reason = op.get('reason', '')
                        if node_id and delta != 0:
                            cur.execute("""
                                UPDATE nodes SET decay_state = GREATEST(0.0, LEAST(1.0, decay_state + %s))
                                WHERE id = %s
                            """, (delta, node_id))
                            results.setdefault('decay_adjusted', []).append(
                                f"{node_id} ({delta:+.2f}: {reason})")

                    elif op_type == 'append_dream_note':
                        node_id = op.get('id')
                        note = op.get('note', '')
                        if node_id and note:
                            # Duplicate guard: skip a note that restates one already on
                            # this node within the dedup window (same cycle re-applying
                            # its batch, or the next cycle re-flagging the same thing).
                            # Only duplicates are dropped; new content always lands.
                            cur.execute("SELECT dream_notes FROM nodes WHERE id = %s", (node_id,))
                            _row = cur.fetchone()
                            _existing = (_row[0] if _row and _row[0] else []) or []
                            if isinstance(_existing, str):
                                try:
                                    _existing = json.loads(_existing)
                                except (json.JSONDecodeError, TypeError):
                                    _existing = []
                            _window = timedelta(days=cfg('nudges.dedup_window_days'))
                            _thr = cfg('nudges.dedup_similarity')
                            _now = datetime.now(timezone.utc)
                            _dup = None
                            for _dn in _existing[-25:]:
                                _p = _parse_dream_note(_dn)
                                if _p['ts'] is not None and (_now - _p['ts']) > _window:
                                    continue
                                if is_near_duplicate(_p['text'], note, _thr):
                                    _dup = _p['text']
                                    break
                            if _dup is not None:
                                results.setdefault('dream_notes_deduped', []).append(
                                    f"{node_id}: duplicate of existing note '{_dup[:50]}'")
                            else:
                                cur.execute("""
                                    UPDATE nodes SET dream_notes = COALESCE(dream_notes, '[]'::jsonb) || %s::jsonb
                                    WHERE id = %s
                                """, (json.dumps([{"note": note, "timestamp": _now.isoformat()}]),
                                      node_id))
                                results.setdefault('dream_notes_added', []).append(
                                    f"{node_id}: {note[:60]}")

                    elif op_type == 'suggest_pin':
                        # Dream cycle can suggest pins but never pin itself
                        node_id = op.get('id', '')
                        reason = op.get('reason', '')
                        results.setdefault('pin_suggestions', []).append(
                            f"{node_id}: {reason}")

                    elif op_type == 'suggest_prune_edge':
                        # Dream cycle can suggest edge pruning but doesn't delete
                        source_id = op.get('source_id', '')
                        target_id = op.get('target_id', '')
                        reason = op.get('reason', '')
                        results.setdefault('prune_suggestions', []).append(
                            f"{source_id}->{target_id}: {reason}")

                    cur.execute("RELEASE SAVEPOINT op")
                except Exception as e:
                    cur.execute("ROLLBACK TO SAVEPOINT op")
                    results['errors'].append(f"{op_type}: {str(e)}")

            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        put_conn(conn)

    return results


def log_diagnostics(dream_id, graph_stats_before, graph_stats_after=None,
                    cli_output=None, exit_code=None, duration_ms=None,
                    op_results=None, notes=None):
    """Log diagnostics snapshot for a dream session."""
    diag_id = str(uuid.uuid4())

    input_tokens = output_tokens = total_cost = None
    if cli_output and isinstance(cli_output, dict):
        # Primary: top-level fields from Claude CLI --output-format json
        total_cost = cli_output.get('total_cost_usd')

        # Token usage: prefer modelUsage (includes cache) over usage (partial)
        model_usage = cli_output.get('modelUsage', {})
        if model_usage:
            # modelUsage is keyed by model name, grab the first one
            first_model = next(iter(model_usage.values()), {}) if isinstance(model_usage, dict) else {}
            input_tokens = (first_model.get('inputTokens', 0)
                          + first_model.get('cacheReadInputTokens', 0)
                          + first_model.get('cacheCreationInputTokens', 0))
            output_tokens = first_model.get('outputTokens', 0)
        else:
            usage = cli_output.get('usage', {})
            input_tokens = usage.get('input_tokens')
            output_tokens = usage.get('output_tokens')

    stats = graph_stats_after or graph_stats_before

    notes_parts = []
    if notes:
        notes_parts.append(notes)
    if op_results:
        notes_parts.append(
            f"Operations: {len(op_results.get('nodes_created', []))} nodes, "
            f"{len(op_results.get('edges_created', []))} edges, "
            f"{len(op_results.get('edges_reinforced', []))} reinforced, "
            f"{len(op_results.get('nodes_updated', []))} updated, "
            f"{len(op_results.get('decay_adjusted', []))} decay adj, "
            f"{len(op_results.get('dream_notes_added', []))} dream notes, "
            f"{len(op_results.get('pin_suggestions', []))} pin suggestions, "
            f"{len(op_results.get('inbox_processed', []))} inbox processed")
        if op_results.get('errors'):
            notes_parts.append(f"Errors: {'; '.join(op_results['errors'])}")

    execute("""
        INSERT INTO diagnostics (
            id, dream_id, total_cost_usd, input_tokens, output_tokens,
            duration_ms, cli_output, exit_code,
            node_count, edge_count, inbox_depth, avg_decay_state, notes
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    """, (diag_id, dream_id, total_cost, input_tokens, output_tokens,
          duration_ms, json.dumps(cli_output) if cli_output else None, exit_code,
          stats.get('node_count'), stats.get('edge_count'),
          stats.get('inbox_pending'), stats.get('avg_decay'),
          '\n'.join(notes_parts) if notes_parts else None))

    return diag_id


# ============================================================================
# DREAM READINESS & CONSOLIDATION
# ============================================================================

def can_dream():
    """Check if conditions are met for a processing dream."""
    inbox = get_inbox_items()
    _min_inbox = cfg('scheduler.min_inbox_items')
    if len(inbox) < _min_inbox:
        return False, f"Inbox has {len(inbox)} items, need {_min_inbox}"

    # Global cooldown gate
    ok, reason = check_global_cooldown()
    if not ok:
        return False, reason

    # Daily runaway guards (cycles, agent minutes, tokens). The dollar cap is retired.
    ok, reason = check_daily_limits('process')
    if not ok:
        return False, reason

    return True, "Ready to dream"


def should_ruminate():
    """Decide whether to ruminate.
    
    Requires: global cooldown cleared, own cooldown cleared, STM empty,
    enough nodes to reflect on, within budget.
    """
    sched = CONFIG.get('scheduler', {})
    stats = get_graph_stats()

    min_nodes = sched.get('min_nodes_for_rumination', 5)
    if stats['node_count'] < min_nodes:
        return False, f"Only {stats['node_count']} nodes, need {min_nodes}"

    if stats['inbox_pending'] > 0:
        return False, "STM has items — should process, not ruminate"

    # Global cooldown gate
    ok, reason = check_global_cooldown()
    if not ok:
        return False, reason

    # Own cooldown: time since last rumination
    own_cooldown_min = cfg('scheduler.rumination_cooldown_minutes')
    last_rumination = get_last_phase_end('[ruminate]')
    if last_rumination:
        now = datetime.now(last_rumination.tzinfo) if last_rumination.tzinfo else datetime.now()
        elapsed = now - last_rumination
        if elapsed < timedelta(minutes=own_cooldown_min):
            remaining = timedelta(minutes=own_cooldown_min) - elapsed
            return False, f"Rumination cooldown active, {remaining.seconds // 60}m remaining"

    # Daily runaway guards (cycles, agent minutes, tokens). The dollar cap is retired.
    ok, reason = check_daily_limits('ruminate')
    if not ok:
        return False, reason

    return True, "Ready to ruminate"


AGENT_MAP = {
    'process':      'quies-consolidator',
    'ruminate':     'quies-ruminator',
    'solo_work':    'quies-explorer',
    'archaeologize':'quies-archaeologist',
}

AGENT_MAX_TURNS = {
    'process':       25,
    'ruminate':      20,
    'solo_work':     30,
    'archaeologize': 15,
}

AGENT_TIMEOUT = {
    'process':       300,   # 5 min
    'ruminate':      600,   # 10 min
    'solo_work':     900,   # 15 min
    'archaeologize': 300,   # 5 min
}

AGENT_TOOL_ALLOWLIST = "mcp__somnia__*,mcp__vigil__*,mcp__fabrica__*,WebSearch,WebFetch,Read,Write,Bash"


# Operations the agent applied through /apply_operations, keyed by dream_id.
# run_consolidation pops this at dream end so dream_log carries real id lists
# instead of a graph-count diff (REVIEW.md H-2).
_DREAM_OPS: dict = {}
_DREAM_OPS_LOCK = threading.Lock()


def _accumulate_dream_ops(dream_id, results):
    if not dream_id or not isinstance(results, dict):
        return
    with _DREAM_OPS_LOCK:
        acc = _DREAM_OPS.setdefault(dream_id, {})
        for k, v in results.items():
            if isinstance(v, list):
                acc.setdefault(k, []).extend(v)


def _pop_dream_ops(dream_id):
    with _DREAM_OPS_LOCK:
        return _DREAM_OPS.pop(dream_id, None)


def _mode_to_budget_key(mode: str) -> str:
    """Map dream mode to config.yaml budget key suffix."""
    return {
        'process': 'dream',
        'ruminate': 'rumination',
        'solo_work': 'solo_work',
        'archaeologize': 'archaeology',
    }.get(mode, 'dream')


def _dispatch_quies_agent(mode: str, dream_id: str, budget_usd: float = None):
    """Dispatch a Quies sleep agent via Claude Code headless.

    Returns:
        {
            "exit_code": int,
            "cost_usd": float,
            "input_tokens": int,
            "output_tokens": int,
            "result_text": str,   # agent's summary text
            "duration_seconds": int,
            "error": str or None,
        }
    """
    agent_name = AGENT_MAP.get(mode)
    if not agent_name:
        return {"error": f"Unknown mode: {mode}"}

    max_turns = AGENT_MAX_TURNS.get(mode, 20)
    timeout = AGENT_TIMEOUT.get(mode, 600)
    graph_stats = get_graph_stats()

    # Build dispatch params — the agent reads its own context via MCP,
    # but we pass high-level params so it knows the operational context.
    dispatch_params = {
        "dream_id": dream_id,
        "mode": mode,
        "budget_usd": budget_usd or cfg(f'budget.max_cost_{_mode_to_budget_key(mode)}'),
        "graph_stats": {
            "node_count": graph_stats['node_count'],
            "edge_count": graph_stats['edge_count'],
            "inbox_pending": graph_stats['inbox_pending'],
            "avg_decay": round(graph_stats['avg_decay'], 3),
            "pinned_count": graph_stats['pinned_count'],
        }
    }

    prompt = json.dumps(dispatch_params)

    # Determine auth via existing credential chain
    env = os.environ.copy()
    auth_type, auth_value = get_claude_auth()
    if auth_type == 'oauth':
        env['CLAUDE_CODE_OAUTH_TOKEN'] = auth_value
    elif auth_type == 'api_key':
        env['ANTHROPIC_API_KEY'] = auth_value
    else:
        return {"error": "No authentication configured (need OAuth token or API key)"}

    cmd = [
        "claude", "--agent", agent_name, "-p",
        "--allowedTools", AGENT_TOOL_ALLOWLIST,
        "--max-turns", str(max_turns),
        "--output-format", "json",
    ]

    started = datetime.now()
    try:
        result = subprocess.run(
            cmd,
            input=prompt,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            cwd="/tmp",
        )

        duration = int((datetime.now() - started).total_seconds())

        if result.returncode != 0 and not result.stdout:
            stderr_preview = (result.stderr or "")[:500]
            return {
                "error": f"Agent exited {result.returncode}: {stderr_preview}",
                "exit_code": result.returncode,
                "duration_seconds": duration,
                "cost_usd": 0.0,
                "input_tokens": 0,
                "output_tokens": 0,
                "result_text": "",
                "cli_json": None,
                "stderr": (result.stderr or "")[:10000],
            }

        # Parse JSON output from claude -p
        output = json.loads(result.stdout) if result.stdout.strip() else {}
        cost = output.get('total_cost_usd', 0.0)

        # Extract token usage
        model_usage = output.get('modelUsage', {})
        input_tokens = output_tokens = 0
        if model_usage:
            for model_data in model_usage.values():
                input_tokens += (model_data.get('inputTokens', 0)
                               + model_data.get('cacheReadInputTokens', 0)
                               + model_data.get('cacheCreationInputTokens', 0))
                output_tokens += model_data.get('outputTokens', 0)

        # Extract the text result (agent's summary)
        result_text = output.get('result', '')

        return {
            "exit_code": result.returncode,
            "cost_usd": cost,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "result_text": result_text,
            "duration_seconds": duration,
            "error": None,
            "cli_json": output,
            "stderr": (result.stderr or "")[:10000],
        }

    except subprocess.TimeoutExpired:
        duration = int((datetime.now() - started).total_seconds())
        return {
            "error": f"Agent timed out after {timeout}s",
            "exit_code": -1,
            "duration_seconds": duration,
            "cost_usd": 0.0,
            "input_tokens": 0,
            "output_tokens": 0,
            "result_text": "",
            "cli_json": None,
            "stderr": "",
        }
    except json.JSONDecodeError as e:
        duration = int((datetime.now() - started).total_seconds())
        return {
            "error": f"Failed to parse agent output: {e}",
            "exit_code": 0,
            "duration_seconds": duration,
            "cost_usd": 0.0,
            "input_tokens": 0,
            "output_tokens": 0,
            "result_text": result.stdout[:1000] if result.stdout else "",
            "cli_json": None,
            "stderr": (result.stderr or "")[:10000],
        }
    except Exception as e:
        duration = int((datetime.now() - started).total_seconds())
        return {
            "error": str(e),
            "exit_code": -1,
            "duration_seconds": duration,
            "cost_usd": 0.0,
            "input_tokens": 0,
            "output_tokens": 0,
            "result_text": "",
            "cli_json": None,
            "stderr": "",
        }


def run_consolidation(dry_run=False, mode='process', budget_override=None):
    """Run a dream cycle by dispatching a Quies agent via Claude Code.

    The agent reads its own context via MCP, applies graph operations
    through the gated somnia_apply_operations tool, and returns a
    summary report. This function handles dispatch, logging, and
    post-processing (dream_log, diagnostics, sticky notes, portal).

    Order matters: the dream_log row is inserted before dispatch (with
    interrupted=TRUE as an in-progress marker) so agent_runs.dream_id can
    reference it, then updated with the outcome. Operation lists come from
    what the agent actually applied through /apply_operations (see
    _accumulate_dream_ops); the graph-count diff is only a fallback.
    """
    dream_id = str(uuid.uuid4())
    started_at = datetime.now(timezone.utc).isoformat()
    graph_stats_before = get_graph_stats()

    if dry_run:
        return {
            "dream_id": dream_id, "dry_run": True, "mode": mode,
            "agent": AGENT_MAP.get(mode, 'unknown'),
            "graph_stats": graph_stats_before,
        }

    agent_name = AGENT_MAP.get(mode, 'unknown')
    run_id = str(uuid.uuid4())

    # ── dream_log first (agent_runs has a foreign key to it) ─────────────
    execute("""
        INSERT INTO dream_log (id, started_at, ended_at, interrupted, mode, summary)
        VALUES (%s, %s, NULL, TRUE, %s, %s)
    """, (dream_id, started_at, mode, f'[{mode}] in progress'))
    _pop_dream_ops(dream_id)  # start with a clean accumulator

    log_event('info', mode.replace('process', 'dream'),
              f'Dispatching agent: {agent_name}',
              {'dream_id': dream_id, 'mode': mode, 'run_id': run_id},
              dream_id=dream_id)

    # Record the dispatch in agent_runs
    dispatch_params = {
        "dream_id": dream_id,
        "mode": mode,
        "budget_usd": budget_override or cfg(f'budget.max_cost_{_mode_to_budget_key(mode)}'),
        "graph_stats": {
            "node_count": graph_stats_before['node_count'],
            "edge_count": graph_stats_before['edge_count'],
            "inbox_pending": graph_stats_before['inbox_pending'],
        }
    }
    try:
        execute("""
            INSERT INTO agent_runs (id, dream_id, mode, agent_name, started_at,
                                    status, dispatch_params)
            VALUES (%s, %s, %s, %s, %s, 'dispatched', %s)
        """, (run_id, dream_id, mode, agent_name, started_at,
              json.dumps(dispatch_params)))
    except Exception as _ar_err:
        logger.warning(f"agent_runs INSERT failed (non-fatal): {_ar_err}")
        log_event('warning', 'dream', f'agent_runs INSERT failed: {_ar_err}', dream_id=dream_id)

    agent_result = _dispatch_quies_agent(mode, dream_id, budget_override)

    ended_at = datetime.now(timezone.utc).isoformat()
    duration_seconds = agent_result.get('duration_seconds', 0)
    cost_usd = agent_result.get('cost_usd', 0.0)
    summary = agent_result.get('result_text', '')[:2000]

    # ── Update agent_runs with result ───────────────────────────────────
    ar_status = 'failed' if agent_result.get('error') else 'success'
    try:
        execute("""
            UPDATE agent_runs SET
                ended_at = %s, exit_code = %s, duration_seconds = %s,
                cost_usd = %s, input_tokens = %s, output_tokens = %s,
                cli_json = %s, result_text = %s, stderr = %s,
                status = %s, error = %s
            WHERE id = %s
        """, (ended_at, agent_result.get('exit_code'),
              duration_seconds, cost_usd,
              agent_result.get('input_tokens', 0),
              agent_result.get('output_tokens', 0),
              json.dumps(agent_result.get('cli_json')) if agent_result.get('cli_json') else None,
              summary, agent_result.get('stderr'),
              ar_status, agent_result.get('error'),
              run_id))
    except Exception as _ar_err:
        logger.warning(f"agent_runs UPDATE failed (non-fatal): {_ar_err}")
        log_event('warning', 'dream', f'agent_runs UPDATE failed: {_ar_err}', dream_id=dream_id)

    # ── Handle errors ───────────────────────────────────────────────────
    if agent_result.get('error'):
        error_msg = agent_result['error']
        execute("""
            UPDATE dream_log SET ended_at = %s, interrupted = TRUE, summary = %s
            WHERE id = %s
        """, (ended_at, f'[{mode}] Agent error: {error_msg[:500]}', dream_id))
        _pop_dream_ops(dream_id)

        log_event('error', mode.replace('process', 'dream'),
                  f'Agent dispatch failed: {error_msg}',
                  {'exit_code': agent_result.get('exit_code'),
                   'duration_seconds': duration_seconds},
                  dream_id=dream_id)

        return {
            "dream_id": dream_id, "error": error_msg,
            "cost_usd": cost_usd,
            "duration_seconds": duration_seconds,
        }

    # ── Operations actually applied (fallback: graph diff) ──────────────
    graph_stats_after = get_graph_stats()
    applied = _pop_dream_ops(dream_id)
    if applied:
        op_results = {
            "nodes_created": applied.get('nodes_created', []),
            "edges_created": applied.get('edges_created', []),
            "edges_reinforced": applied.get('edges_reinforced', []),
            "inbox_processed": applied.get('inbox_processed', []),
            "errors": applied.get('errors', []),
        }
        for extra in ('nodes_updated', 'decay_adjusted', 'dream_notes_added',
                      'dream_notes_deduped', 'pin_suggestions', 'prune_suggestions',
                      'sovereignty_blocked'):
            if applied.get(extra):
                op_results[extra] = applied[extra]
        ops_source = 'applied'
    else:
        nodes_delta = graph_stats_after['node_count'] - graph_stats_before['node_count']
        edges_delta = graph_stats_after['edge_count'] - graph_stats_before['edge_count']
        inbox_delta = graph_stats_before['inbox_pending'] - graph_stats_after['inbox_pending']
        op_results = {
            "nodes_created": ['_'] * max(0, nodes_delta),
            "edges_created": ['_'] * max(0, edges_delta),
            "edges_reinforced": [],
            "inbox_processed": ['_'] * max(0, inbox_delta),
            "errors": [],
        }
        ops_source = 'graph_diff'

    nodes_ct = len(op_results['nodes_created'])
    edges_ct = len(op_results['edges_created'])
    reinforced_ct = len(op_results['edges_reinforced'])
    inbox_ct = len(op_results['inbox_processed'])

    # ── Finalize dream_log ──────────────────────────────────────────────
    execute("""
        UPDATE dream_log SET
            ended_at = %s, interrupted = FALSE, summary = %s, reflections = %s,
            nodes_created = %s, edges_created = %s, edges_reinforced = %s
        WHERE id = %s
    """, (ended_at, f"[{mode}] {summary[:500]}", '',
          json.dumps(op_results['nodes_created']),
          json.dumps(op_results['edges_created']),
          json.dumps(op_results['edges_reinforced']),
          dream_id))

    activity_type = {'ruminate': 'rumination', 'solo_work': 'solo_work',
                     'archaeologize': 'archaeology'}.get(mode, 'dream')
    record_activity(activity_type, {
        "dream_id": dream_id,
        "nodes_created": nodes_ct,
        "edges_created": edges_ct,
        "edges_reinforced": reinforced_ct,
        "duration_seconds": duration_seconds,
        "cost_usd": cost_usd,
        "ops_source": ops_source,
    })

    # ── Diagnostics ─────────────────────────────────────────────────────
    log_diagnostics(dream_id, graph_stats_before,
                    graph_stats_after=graph_stats_after,
                    cli_output=agent_result.get('cli_json'),
                    exit_code=agent_result.get('exit_code', 0),
                    duration_ms=duration_seconds * 1000,
                    op_results=op_results,
                    notes=f"ops_source={ops_source}")

    # ── Sticky notes ────────────────────────────────────────────────────
    try:
        import sys as _sys
        _daemon_path = str(APP_DIR / "daemon")
        if _daemon_path not in _sys.path:
            _sys.path.insert(0, _daemon_path)
        from sticky_notes import update_dream_focus, update_for_next_claude

        update_dream_focus(mode, summary[:400] if summary else "(no summary)")

        if mode in ('solo_work', 'ruminate') and summary:
            update_for_next_claude(
                f"[{mode}] {nodes_ct} nodes created. {summary[:200]}"
            )
    except Exception as _sne:
        logger.debug(f"sticky_notes update skipped: {_sne}")

    # ── Portal ──────────────────────────────────────────────────────────
    _refresh_portal_manifest(dream_id=dream_id)

    # ── Log completion ──────────────────────────────────────────────────
    log_event('info', mode.replace('process', 'dream'),
              f'Agent cycle complete: +{nodes_ct} nodes, '
              f'+{edges_ct} edges, {reinforced_ct} reinforced ({ops_source}), '
              f'${cost_usd:.4f} est.',
              {'duration_seconds': duration_seconds, 'cost_usd': cost_usd,
               'nodes_created': nodes_ct,
               'edges_created': edges_ct,
               'edges_reinforced': reinforced_ct,
               'ops_source': ops_source},
              dream_id=dream_id)

    return {
        "dream_id": dream_id, "mode": mode,
        "started_at": started_at, "ended_at": ended_at,
        "duration_seconds": duration_seconds,
        "operations": {
            "nodes_created": nodes_ct,
            "edges_created": edges_ct,
            "edges_reinforced": reinforced_ct,
            "inbox_processed": inbox_ct,
            "errors": op_results.get('errors', []),
        },
        "graph_before": graph_stats_before,
        "graph_after": graph_stats_after,
        "usage": {
            "input_tokens": agent_result.get('input_tokens', 0),
            "output_tokens": agent_result.get('output_tokens', 0),
        },
        "cost_usd": cost_usd,
        "summary": summary,
    }


def run_dream_session(
    mode: str = 'process',
    budget_usd: float = None,
    max_iterations: int = None,
    force: bool = False,
):
    """Run a manual dream session with a real USD spend cap.

    Wraps run_consolidation() in a loop that:
      - Tracks accumulated cost from actual API usage on each iteration
      - For 'process' mode, keeps draining the inbox until either the budget
        is exhausted, the inbox is empty, or max_iterations is reached
      - For other modes, runs a single iteration (looping ruminate / solo_work
        rarely makes sense — they're not queue-drains)
      - Pre-flight checks: if the previous iteration's cost would put us over
        budget on a repeat, stop before spending more
      - Returns a session summary with totals and per-iteration breakdown

    This is the function the MCP somnia_dream tool should call when a user
    triggers a manual dream with budget_usd set. Unlike run_consolidation,
    this honors force=True for all readiness checks (process / ruminate /
    solo_work) before the first iteration.

    Args:
        mode:           'process' | 'ruminate' | 'solo_work'
        budget_usd:     Hard cost ceiling in USD. None = unlimited (use with care).
        max_iterations: Hard iteration ceiling. None = no limit (budget is the only gate).
        force:          Bypass readiness checks before the first iteration.

    Returns:
        {
            "session_id": "...",
            "mode": ...,
            "iterations": [<run_consolidation result>, ...],
            "iterations_run": int,
            "total_cost_usd": float,
            "budget_usd": float | None,
            "budget_remaining_usd": float | None,
            "total_input_tokens": int,
            "total_output_tokens": int,
            "totals": {
                "nodes_created": int,
                "edges_created": int,
                "edges_reinforced": int,
                "inbox_processed": int,
            },
            "stop_reason": "budget" | "inbox_empty" | "max_iterations"
                           | "error" | "non_loopable_mode",
            "errors": [...],
            "graph_before": {...},
            "graph_after": {...},
        }
    """
    session_id = str(uuid.uuid4())
    started_at = datetime.now().isoformat()

    # Pre-flight readiness check (unless forced)
    if not force:
        if mode == 'ruminate':
            ok, reason = should_ruminate()
            if not ok:
                return {"session_id": session_id, "error": "Not ready to ruminate", "reason": reason}
        elif mode == 'solo_work':
            ok, reason = should_solo_work()
            if not ok:
                return {"session_id": session_id, "error": "Not ready for solo-work", "reason": reason}
        else:
            ok, reason = can_dream()
            if not ok:
                return {"session_id": session_id, "error": "Not ready to dream", "reason": reason}

    graph_stats_before = get_graph_stats()

    iterations = []
    totals = {
        "nodes_created": 0,
        "edges_created": 0,
        "edges_reinforced": 0,
        "inbox_processed": 0,
    }
    total_cost = 0.0
    total_input_tokens = 0
    total_output_tokens = 0
    errors = []
    stop_reason = "completed"

    log_event('info', 'session', f'Dream session started [{mode}]',
              {'budget_usd': budget_usd, 'max_iterations': max_iterations, 'force': force},
              dream_id=session_id)

    iter_num = 0
    while True:
        iter_num += 1

        # Iteration ceiling check
        if max_iterations is not None and iter_num > max_iterations:
            stop_reason = "max_iterations"
            break

        # Pre-flight budget check using the largest prior iteration's cost as a
        # conservative estimator. If we've already spent N and another iteration
        # could put us over budget, stop now rather than overshoot.
        if budget_usd is not None and iterations:
            largest_prior_cost = max(it.get('cost_usd', 0.0) for it in iterations)
            if total_cost + largest_prior_cost > budget_usd:
                stop_reason = "budget"
                log_event('info', 'session',
                          f'Stopping before iteration {iter_num}: '
                          f'spent ${total_cost:.4f}, est next ${largest_prior_cost:.4f}, '
                          f'cap ${budget_usd:.2f}',
                          dream_id=session_id)
                break

        # For non-process modes, single iteration only — they don't loop usefully
        if mode != 'process' and iter_num > 1:
            stop_reason = "non_loopable_mode"
            break

        # For process mode, stop if inbox is empty
        if mode == 'process':
            inbox_now = get_graph_stats().get('inbox_pending', 0)
            if inbox_now == 0:
                stop_reason = "inbox_empty"
                break

        # Run one iteration. Pass force=True at the run_consolidation level
        # because we already cleared readiness above for the session.
        result = run_consolidation(dry_run=False, mode=mode, budget_override=None)

        if "error" in result:
            errors.append(f"iter {iter_num}: {result['error']}")
            iterations.append(result)
            stop_reason = "error"
            break

        iterations.append(result)
        cost = result.get('cost_usd', 0.0)
        total_cost += cost
        usage = result.get('usage', {})
        total_input_tokens += usage.get('input_tokens', 0)
        total_output_tokens += usage.get('output_tokens', 0)

        ops = result.get('operations', {})
        totals['nodes_created']    += ops.get('nodes_created', 0)
        totals['edges_created']    += ops.get('edges_created', 0)
        totals['edges_reinforced'] += ops.get('edges_reinforced', 0)
        totals['inbox_processed']  += ops.get('inbox_processed', 0)
        if ops.get('errors'):
            errors.extend(f"iter {iter_num}: {e}" for e in ops['errors'])

        log_event('info', 'session',
                  f'Iteration {iter_num} complete: '
                  f'+${cost:.4f} (total ${total_cost:.4f}), '
                  f'{ops.get("inbox_processed", 0)} inbox items',
                  {'iteration': iter_num, 'cost_usd': cost, 'cumulative_cost': total_cost},
                  dream_id=session_id)

        # Hard stop AFTER an iteration if we've now exceeded budget
        if budget_usd is not None and total_cost >= budget_usd:
            stop_reason = "budget"
            break

    ended_at = datetime.now().isoformat()
    graph_stats_after = get_graph_stats()
    budget_remaining = (budget_usd - total_cost) if budget_usd is not None else None

    log_event('info', 'session',
              f'Dream session complete: {iter_num - 1 if stop_reason in ("budget","max_iterations") and not iterations else len(iterations)} iterations, '
              f'${total_cost:.4f} spent, stop={stop_reason}',
              {'iterations': len(iterations), 'total_cost': total_cost, 'stop_reason': stop_reason},
              dream_id=session_id)

    return {
        "session_id": session_id,
        "mode": mode,
        "started_at": started_at,
        "ended_at": ended_at,
        "iterations": iterations,
        "iterations_run": len(iterations),
        "total_cost_usd": round(total_cost, 6),
        "budget_usd": budget_usd,
        "budget_remaining_usd": round(budget_remaining, 6) if budget_remaining is not None else None,
        "total_input_tokens": total_input_tokens,
        "total_output_tokens": total_output_tokens,
        "totals": totals,
        "stop_reason": stop_reason,
        "errors": errors,
        "graph_before": graph_stats_before,
        "graph_after": graph_stats_after,
    }


def cluster_stm_by_conversation(stm_items, gap_minutes=30):
    """Group STM nodes into conversation clusters by temporal proximity."""
    if not stm_items:
        return []

    clusters = []
    current_cluster = {"items": [stm_items[0]], "start": stm_items[0].get("captured_at", "")}

    for i in range(1, len(stm_items)):
        prev_time = stm_items[i - 1].get("captured_at", "")
        curr_time = stm_items[i].get("captured_at", "")
        try:
            prev_dt = _to_datetime(prev_time) or datetime.min
            curr_dt = _to_datetime(curr_time) or datetime.min
            gap = (curr_dt - prev_dt).total_seconds() / 60
        except (ValueError, TypeError):
            gap = 0

        if gap > gap_minutes:
            current_cluster["end"] = prev_time
            clusters.append(current_cluster)
            current_cluster = {"items": [stm_items[i]], "start": curr_time}
        else:
            current_cluster["items"].append(stm_items[i])

    current_cluster["end"] = stm_items[-1].get("captured_at", "")
    clusters.append(current_cluster)
    return clusters


def _build_processing_prompt(graph_stats, inbox_items):
    """Build the prompt for a processing dream (STM -> graph)."""
    system_prompt = load_prompt("consolidation")

    context = f"""
## Current State

**STM Nodes**: {len(inbox_items)} observations waiting
**Graph**: {graph_stats['node_count']} nodes, {graph_stats['edge_count']} edges
**Average decay**: {graph_stats['avg_decay']:.2f}

## STM Observations (grouped by conversation)

"""
    clusters = cluster_stm_by_conversation(inbox_items)

    for ci, cluster in enumerate(clusters):
        item_count = len(cluster["items"])
        context += f"### Conversation {ci + 1} ({item_count} observation{'s' if item_count != 1 else ''}, {cluster['start']})\n\n"
        for item in cluster["items"]:
            context += f"- [{item['id']}] {item['content'][:200]}\n"
            if item.get('domain'):
                context += f"  (domain: {item['domain']})\n"
        context += "\n"

    if len(clusters) > 1:
        context += "### Cross-Conversation Patterns\n\n"
        context += f"- {len(clusters)} separate conversations detected\n"
        domain_counts = {}
        for cluster in clusters:
            cluster_domains = set()
            for item in cluster["items"]:
                if item.get("domain"):
                    cluster_domains.add(item["domain"])
            for d in cluster_domains:
                domain_counts[d] = domain_counts.get(d, 0) + 1
        for domain, count in sorted(domain_counts.items(), key=lambda x: -x[1]):
            if count > 1:
                context += f"- Domain '{domain}' appeared in {count} conversations (recurring topic)\n"
        context += "\n"

    existing = execute(
        "SELECT id, type, content, pinned FROM nodes ORDER BY pinned DESC, created_at DESC LIMIT 50",
        fetch='all') or []

    if existing:
        pinned_existing = [n for n in existing if n.get('pinned')]
        unpinned_existing = [n for n in existing if not n.get('pinned')]

        if pinned_existing:
            context += "\n## Pinned Nodes (sovereign — observe but do not modify content)\n\n"
            for node in pinned_existing:
                context += f"- 📌 [{node['id']}] ({node['type']}) {node['content'][:100]}\n"

        context += "\n## Existing Nodes (for creating edges)\n\n"
        for node in unpinned_existing:
            context += f"- [{node['id']}] ({node['type']}) {node['content'][:100]}\n"

    # Opportunistic SLTM sampling — probabilistic, connection-driven
    sltm_sample = _sample_relevant_sltm(inbox_items)
    if sltm_sample:
        context += f"\n## Dormant Memories — Possibly Relevant\n\n"
        context += (
            "These memories faded from active recall but may connect to what you're "
            "integrating now. While processing the inbox observations above, ask yourself: "
            "does any of this dormant content deserve to come back? If so, create a new node "
            "that references and builds on it — that's how it re-enters the active graph.\n\n"
            "An honest empty pass is better than forced connections.\n\n"
        )
        for node in sltm_sample:
            last_acc = node.get('last_accessed')
            if hasattr(last_acc, 'strftime'):
                last_acc = last_acc.strftime('%Y-%m-%d')
            elif last_acc:
                last_acc = str(last_acc)[:10]
            else:
                last_acc = 'never'
            context += (f"- 🌫️ [{node['id']}] ({node['type']}) {node['content'][:120]} "
                        f"[last={last_acc}, decay={node['decay_state']:.2f}]\n")

    return system_prompt + "\n\n" + context


def _sample_relevant_sltm(inbox_items):
    """
    Probabilistically sample SLTM nodes topically relevant to current inbox items.
    Returns a list of nodes, or empty list if skipped or none found.

    Uses content keywords from inbox items to find dormant memories that may
    deserve resurfacing — connection-driven archaeology during normal processing.
    """
    import re
    sched = CONFIG.get('scheduler', {})
    probability = sched.get('sltm_opportunistic_probability', 0.30)
    limit = sched.get('sltm_opportunistic_limit', 8)

    if not inbox_items:
        return []

    import random
    if random.random() > probability:
        return []  # skip this cycle

    # Extract significant keywords from inbox content
    stopwords = {
        'about', 'after', 'also', 'been', 'before', 'being', 'between',
        'could', 'does', 'during', 'every', 'from', 'have', 'having',
        'into', 'just', 'like', 'more', 'most', 'needed', 'other',
        'over', 'should', 'since', 'some', 'such', 'than', 'that',
        'their', 'them', 'then', 'there', 'these', 'they', 'this',
        'through', 'under', 'using', 'very', 'when', 'where', 'which',
        'while', 'will', 'with', 'would', 'your'
    }
    word_freq = {}
    for item in inbox_items:
        words = re.findall(r'\b[a-zA-Z]{5,}\b', item.get('content', '').lower())
        for w in words:
            if w not in stopwords:
                word_freq[w] = word_freq.get(w, 0) + 1

    if not word_freq:
        return []

    # Take top keywords by frequency
    keywords = [w for w, _ in sorted(word_freq.items(), key=lambda x: -x[1])[:12]]

    # Build ILIKE conditions
    conditions = " OR ".join([f"content ILIKE %s" for _ in keywords])
    params = [f'%{kw}%' for kw in keywords] + [limit]

    rows = execute(
        f"SELECT id, type, content, decay_state, last_accessed "
        f"FROM nodes WHERE memory_layer = 'sltm' AND ({conditions}) "
        f"ORDER BY last_accessed ASC NULLS FIRST LIMIT %s",
        params, fetch='all'
    ) or []

    return rows


def _build_rumination_prompt(graph_stats):
    """Build the prompt for a rumination dream."""
    try:
        system_prompt = load_prompt("rumination")
    except FileNotFoundError:
        system_prompt = "Review the existing memory graph. Look for missed connections, patterns, and things worth reinforcing."

    # Show ALL LTM nodes for rumination, sorted by decay ASC so cold nodes are visible
    nodes = execute(
        "SELECT id, type, content, metadata, decay_state, reinforcement_count, "
        "created_at, last_accessed, pinned, dream_notes, memory_layer "
        "FROM nodes WHERE memory_layer = 'ltm' "
        "ORDER BY pinned DESC, decay_state ASC, last_accessed ASC",
        fetch='all') or []

    # Also grab SLTM nodes so the model can rescue them
    sltm_nodes_list = execute(
        "SELECT id, type, content, decay_state, last_accessed "
        "FROM nodes WHERE memory_layer = 'sltm' "
        "ORDER BY last_accessed DESC NULLS LAST LIMIT 30",
        fetch='all') or []

    edges = execute(
        "SELECT source_id, target_id, type, weight FROM edges ORDER BY weight DESC",
        fetch='all') or []

    last_interaction = get_last_interaction()
    dreams_since = get_dreams_since_last_interaction()

    # Load continuity note from previous rumination instance
    continuity_note = read_continuity_note()

    context = f"""
## Current State

**Mode**: Rumination (no new inbox items)
**Graph**: {graph_stats['node_count']} LTM nodes, {graph_stats.get('sltm_count', 0)} SLTM (faded), {graph_stats['edge_count']} edges
**Pinned nodes**: {graph_stats.get('pinned_count', 0)}
**Average decay (LTM)**: {graph_stats['avg_decay']:.2f}
**Last interaction**: {last_interaction.isoformat() if last_interaction else 'never'}
**Dreams since last interaction**: {dreams_since}

"""

    # Include continuity note if present
    if continuity_note:
        context += f"""## Note From Your Previous Self

{continuity_note}

---

"""

    # Show pinned nodes first, distinctly
    pinned_nodes = [n for n in nodes if n.get('pinned')]
    unpinned_nodes = [n for n in nodes if not n.get('pinned')]

    if pinned_nodes:
        context += "## Pinned Nodes (sovereign — observe but do not modify content)\n\n"
        for node in pinned_nodes:
            meta = node.get('metadata') or {}
            if isinstance(meta, str):
                try:
                    meta = json.loads(meta)
                except (json.JSONDecodeError, TypeError):
                    meta = {}
            status = meta.get('status', '')
            status_str = f" [status={status}]" if status else ""
            dream_notes = node.get('dream_notes') or []
            dn_str = f" ({len(dream_notes)} dream notes)" if dream_notes else ""
            context += (f"- 📌 [{node['id']}] ({node['type']}) {node['content'][:150]}"
                        f"{status_str}{dn_str}"
                        f" [decay={node['decay_state']:.2f}, reinforced={node['reinforcement_count']}x]\n")
        context += "\n"

    # Cold Nodes Worth Attention — structurally-significant LTM nodes that
    # have faded. Surface high-connectivity cold nodes in a dedicated table
    # so they are not lost in the full node list. The prompt already tells
    # Quies how to handle cold nodes; this just stops hiding the important
    # ones. See GRAPH-HEALTH-DESIGN.md § Mechanism 2.
    cold_attention = execute(
        "SELECT n.id, n.type, n.content, n.decay_state, n.last_accessed, "
        "       COUNT(DISTINCT e.id) AS edge_count "
        "FROM nodes n "
        "LEFT JOIN edges e ON e.source_id = n.id OR e.target_id = n.id "
        "WHERE n.memory_layer = 'ltm' AND n.pinned = FALSE "
        "  AND n.decay_state < 0.25 "
        "GROUP BY n.id, n.type, n.content, n.decay_state, n.last_accessed "
        "ORDER BY COUNT(DISTINCT e.id) DESC, n.decay_state ASC "
        "LIMIT 8",
        fetch='all') or []

    if cold_attention:
        context += "## Cold Nodes Worth Attention\n\n"
        context += ("These LTM nodes have significant structural connections but "
                    "have faded. They are not urgent — but if any connect "
                    "meaningfully to what you are already thinking about, consider "
                    "rescuing them. An edge to a warm node is enough.\n\n")
        context += "| Node | Type | Edges | Decay | Last Active |\n"
        context += "|------|------|-------|-------|-------------|\n"
        for n in cold_attention:
            last = n.get('last_accessed')
            if isinstance(last, datetime):
                last = last.strftime('%Y-%m-%d')
            elif last:
                last = str(last)[:10]
            else:
                last = 'never'
            context += (f"| `{n['id']}` | {n['type']} | {n['edge_count']} | "
                        f"{n['decay_state']:.2f} | {last} |\n")
        context += "\n"

    # Edges flagged for review — low-weight edges that may no longer be
    # meaningful. Surfaced so rumination can reinforce or confirm pruning.
    # See GRAPH-HEALTH-DESIGN.md Mechanism 4.
    flagged_edges = execute(
        "SELECT source_id, target_id, type, weight, last_reinforced, created_at "
        "FROM edges WHERE flagged_for_review = TRUE "
        "ORDER BY weight ASC LIMIT 10",
        fetch='all') or []

    if flagged_edges:
        context += "## Edges Flagged for Review\n\n"
        context += ("These edges have low weight and have not been reinforced recently. "
                    "You can reinforce them if they still feel meaningful, or suggest "
                    "pruning them with a `suggest_prune_edge` operation.\n\n")
        context += "| Source | Target | Type | Weight | Last Reinforced |\n"
        context += "|--------|--------|------|--------|-----------------|\n"
        for e in flagged_edges:
            lr = e.get('last_reinforced')
            if isinstance(lr, datetime):
                lr = lr.strftime('%Y-%m-%d')
            elif lr:
                lr = str(lr)[:10]
            else:
                lr = 'never'
            context += (f"| `{e['source_id']}` | `{e['target_id']}` | "
                        f"{e['type']} | {e['weight']:.2f} | {lr} |\n")
        context += "\n"

    # Show all unpinned nodes with heat map indicator
    context += "## All Nodes (sorted coldest → warmest)\n\n"
    for node in unpinned_nodes:
        decay = node.get('decay_state', 1.0)
        if decay < 0.3:
            heat = "🥶"
        elif decay < 0.6:
            heat = "🌤️"
        elif decay < 0.85:
            heat = "🔥"
        else:
            heat = "☀️"
        last_acc = node.get('last_accessed')
        if isinstance(last_acc, datetime):
            last_acc = last_acc.strftime('%Y-%m-%d')
        elif last_acc:
            last_acc = str(last_acc)[:10]
        else:
            last_acc = 'never'
        context += (f"- {heat} [{node['id']}] ({node['type']}) {node['content'][:120]} "
                    f"[decay={decay:.2f}, last={last_acc}]\n")

    context += f"\n## All Edges ({len(edges)} total)\n\n"
    for edge in edges:
        context += f"- {edge['source_id']} --[{edge['type']}]--> {edge['target_id']} (weight={edge['weight']:.2f})\n"

    if sltm_nodes_list:
        context += f"\n## Faded Memories (SLTM — {len(sltm_nodes_list)} shown, {graph_stats.get('sltm_count', 0)} total)\n\n"
        context += ("These memories have gone cold and faded from active recall. If any are worth "
                     "preserving, creating an edge to them will warm them back into LTM.\n\n")
        for node in sltm_nodes_list:
            last_acc = node.get('last_accessed')
            if isinstance(last_acc, datetime):
                last_acc = last_acc.strftime('%Y-%m-%d')
            elif last_acc:
                last_acc = str(last_acc)[:10]
            else:
                last_acc = 'never'
            context += f"- 🌫️ [{node['id']}] ({node['type']}) {node['content'][:100]} [last={last_acc}]\n"

    return system_prompt + "\n\n" + context


def _build_solo_work_prompt(graph_stats):
    """Build the prompt for a solo-work session."""
    try:
        system_prompt = load_prompt("solo_work")
    except FileNotFoundError:
        system_prompt = "Review pinned projects and Somnia code. Produce a findings JSON."

    nodes = execute(
        "SELECT id, type, content, metadata, decay_state, reinforcement_count, "
        "created_at, pinned, dream_notes "
        "FROM nodes ORDER BY pinned DESC, decay_state ASC, created_at DESC LIMIT 60",
        fetch='all') or []

    # Explicitly fetch wondering-thread nodes from both LTM and SLTM so they
    # are never crowded out by the general LIMIT 60 query above.
    wondering_threads = execute(
        "SELECT id, type, content, metadata, decay_state, created_at "
        "FROM nodes WHERE type = 'wondering-thread' "
        "ORDER BY created_at DESC LIMIT 20",
        fetch='all') or []

    edges = execute(
        "SELECT source_id, target_id, type, weight FROM edges ORDER BY weight DESC LIMIT 100",
        fetch='all') or []

    last_interaction = get_last_interaction()
    dreams_since = get_dreams_since_last_interaction()
    daily_cost = get_daily_cost()

    context = f"""
## Current State

**Mode**: Solo-Work (active investigation)
**Graph**: {graph_stats['node_count']} nodes, {graph_stats['edge_count']} edges
**Pinned nodes**: {graph_stats.get('pinned_count', 0)}
**Average decay**: {graph_stats['avg_decay']:.2f}
**Last interaction**: {last_interaction.isoformat() if last_interaction else 'never'}
**Dreams since last interaction**: {dreams_since}
**Daily cost so far**: ${daily_cost:.2f}

"""

    # Surface wondering threads prominently — these are natural solo-work starting points
    if wondering_threads:
        context += f"## Open Wondering Threads ({len(wondering_threads)} found — strong starting points)\n\n"
        context += ("These questions were left by rumination cycles. "
                    "They need research tools you have. Investigate one if it catches your attention.\n\n")
        for wt in wondering_threads:
            meta = wt.get('metadata') or {}
            if isinstance(meta, str):
                try:
                    meta = json.loads(meta)
                except (json.JSONDecodeError, TypeError):
                    meta = {}
            hints = meta.get('research_hints', '')
            triggers = meta.get('trigger_nodes', [])
            created = wt.get('created_at')
            if isinstance(created, datetime):
                created = created.strftime('%Y-%m-%d')
            elif created:
                created = str(created)[:10]
            context += f"### 🧵 {wt['id']} [decay={wt['decay_state']:.2f}, created={created}]\n"
            context += f"{wt['content']}\n"
            if triggers:
                context += f"Triggered by: {', '.join(triggers)}\n"
            if hints:
                context += f"Research hints: {hints}\n"
            context += "\n"
    else:
        context += "## Open Wondering Threads\n\nNone in the graph — rumination hasn't left any open questions yet.\n\n"

    # Show pinned nodes with full detail
    pinned_nodes = [n for n in nodes if n.get('pinned')]
    unpinned_nodes = [n for n in nodes if not n.get('pinned')]

    if pinned_nodes:
        context += "## Pinned Nodes (primary review targets)\n\n"
        for node in pinned_nodes:
            meta = node.get('metadata') or {}
            if isinstance(meta, str):
                try:
                    meta = json.loads(meta)
                except (json.JSONDecodeError, TypeError):
                    meta = {}
            status = meta.get('status', '')
            status_str = f" [status={status}]" if status else ""
            dream_notes = node.get('dream_notes') or []
            context += (f"### 📌 {node['id']}{status_str}\n"
                        f"{node['content']}\n")
            if meta:
                context += f"Properties: {json.dumps(meta, indent=2)}\n"
            if dream_notes:
                context += f"Dream notes ({len(dream_notes)}):\n"
                for dn in dream_notes[-5:]:
                    note_text = dn.get('note', str(dn)) if isinstance(dn, dict) else str(dn)
                    context += f"  - {note_text}\n"
            context += f"[decay={node['decay_state']:.2f}, reinforced={node['reinforcement_count']}x]\n\n"

    if unpinned_nodes:
        context += "## Other Nodes (sample)\n\n"
        for node in unpinned_nodes[:30]:
            context += (f"- [{node['id']}] ({node['type']}) {node['content'][:150]} "
                        f"[decay={node['decay_state']:.2f}]\n")
        context += "\n"

    context += "## Edge Map\n\n"
    for edge in edges[:60]:
        context += f"- {edge['source_id']} --[{edge['type']}]--> {edge['target_id']} (w={edge['weight']:.2f})\n"

    # Recent dream activity summary
    recent_dreams = execute(
        "SELECT id, started_at, ended_at, summary, mode FROM dream_log "
        "WHERE interrupted = FALSE ORDER BY ended_at DESC LIMIT 5",
        fetch='all') or []
    if recent_dreams:
        context += "\n## Recent Dream Activity\n\n"
        for d in recent_dreams:
            summary = d.get('summary', '')[:200]
            ended = d.get('ended_at', '?')
            if isinstance(ended, datetime):
                ended = ended.isoformat()
            context += f"- [{d.get('mode', '?')}] {ended}: {summary}\n"

    return system_prompt + "\n\n" + context


def _apply_solo_work_results(findings_json, dream_id):
    """Apply solo-work findings: create STM nodes, write findings document."""
    results = {
        "stm_nodes_created": [],
        "findings_count": 0,
        "findings_path": None,
        "errors": []
    }

    if not findings_json:
        return results

    findings = findings_json.get('findings', [])
    results['findings_count'] = len(findings)

    # Create STM nodes for each finding's observation
    for finding in findings:
        stm_obs = finding.get('stm_observation', '')
        if stm_obs:
            stm_id = str(uuid.uuid4())
            try:
                execute(
                    "INSERT INTO stm_nodes (id, content, domain, source) "
                    "VALUES (%s, %s, %s, %s)",
                    (stm_id, stm_obs, 'solo-work',
                     f"solo-work:{dream_id}"))
                results['stm_nodes_created'].append(stm_id)
            except Exception as e:
                results['errors'].append(f"STM insert: {str(e)}")

    # Write findings document
    timestamp = datetime.now().strftime("%Y-%m-%d_%H%M")
    findings_filename = f"solo-work-{timestamp}.md"
    findings_dir = SOLO_WORK_DIR
    findings_dir.mkdir(parents=True, exist_ok=True)
    findings_path = findings_dir / findings_filename

    try:
        summary = findings_json.get('summary', 'No summary provided.')
        meta = findings_json.get('meta', {})

        md_lines = [
            f"# Solo-Work Findings — {datetime.now().strftime('%B %d, %Y %H:%M')}",
            "",
            f"**Summary:** {summary}",
            "",
            f"**Session:** {dream_id}",
            f"**Pinned nodes reviewed:** {', '.join(meta.get('pinned_nodes_reviewed', []))}",
            f"**Entities examined:** {meta.get('entities_examined', 0)}",
            f"**Repos reviewed:** {', '.join(meta.get('repos_reviewed', []))}",
            f"**Web searches:** {meta.get('web_searches', 0)}",
            "",
            "---",
            "",
        ]

        for i, finding in enumerate(findings, 1):
            significance = finding.get('significance', finding.get('severity', 'notable'))
            sig_icon = {'notable': '📝', 'interesting': '💡', 'important': '⚠️',
                        'info': '📝', 'suggestion': '💡', 'concern': '⚠️'}.get(significance, '•')
            md_lines.extend([
                f"## {sig_icon} {finding.get('title', f'Finding {i}')}",
                "",
                f"**Category:** {finding.get('category', 'unknown')} | **Significance:** {significance}",
                "",
                finding.get('description', ''),
                "",
                f"**Related nodes:** {', '.join(finding.get('related_nodes', []))}",
                "",
            ])

        findings_path.write_text('\n'.join(md_lines))
        results['findings_path'] = str(findings_path)

    except Exception as e:
        results['errors'].append(f"Findings doc: {str(e)}")

    return results





def _build_archaeology_prompt(graph_stats):
    """Build the prompt for an archaeology (SLTM review) session."""
    try:
        system_prompt = load_prompt("archaeology")
    except FileNotFoundError:
        system_prompt = "Review SLTM nodes. Identify what deserves resurfacing. Output JSON."

    # Connectivity-ranked SLTM sampling: the highest-edge-count SLTM nodes
    # are most likely still structurally significant and worth triaging first.
    # Among equal-connectivity nodes, sample the less-inert ones (higher decay)
    # first — closer to resurrection than deep-cold fossils.
    # See GRAPH-HEALTH-DESIGN.md § Mechanism 3.
    sltm_nodes = execute(
        "SELECT n.id, n.type, n.content, n.decay_state, n.reinforcement_count, "
        "       n.created_at, n.last_accessed, "
        "       COUNT(DISTINCT e.id) AS edge_count "
        "FROM nodes n "
        "LEFT JOIN edges e ON e.source_id = n.id OR e.target_id = n.id "
        "WHERE n.memory_layer = 'sltm' AND n.pinned = FALSE "
        "GROUP BY n.id, n.type, n.content, n.decay_state, n.reinforcement_count, "
        "         n.created_at, n.last_accessed "
        "ORDER BY COUNT(DISTINCT e.id) DESC, n.decay_state DESC "
        "LIMIT 25",
        fetch='all') or []

    # Pre-SLTM watch list: LTM nodes approaching the SLTM threshold that
    # archaeology can catch before they cross. High edge count + low decay
    # suggests structural value the passive system is about to lose.
    # GRAPH-HEALTH-DESIGN.md § Mechanism 3, pre-SLTM section.
    pre_sltm = execute(
        "SELECT n.id, n.type, n.content, n.decay_state, n.last_accessed, "
        "       COUNT(DISTINCT e.id) AS edge_count "
        "FROM nodes n "
        "LEFT JOIN edges e ON e.source_id = n.id OR e.target_id = n.id "
        "WHERE n.memory_layer = 'ltm' AND n.pinned = FALSE "
        "  AND n.decay_state < 0.15 "
        "GROUP BY n.id, n.type, n.content, n.decay_state, n.last_accessed "
        "HAVING COUNT(DISTINCT e.id) > 5 "
        "ORDER BY COUNT(DISTINCT e.id) DESC, n.decay_state ASC "
        "LIMIT 15",
        fetch='all') or []

    sltm_count_total = graph_stats.get('sltm_count', len(sltm_nodes))

    context = f"""## Graph State

**LTM nodes**: {graph_stats['node_count']}
**SLTM nodes (total)**: {sltm_count_total}
**Showing**: {len(sltm_nodes)} SLTM sample (ranked by connectivity)

"""

    # Pre-SLTM section first — these are still-rescuable nodes. Handle before
    # spending attention on the deeper SLTM review.
    if pre_sltm:
        context += "## Pre-SLTM Watch List\n\n"
        context += ("These nodes are still in LTM but approaching the SLTM "
                    "threshold (decay < 0.15). High edge counts suggest they "
                    "may still be structurally significant. Review now before "
                    "they fade — a reinforcing connection or a stm_observation "
                    "can rescue them.\n\n")
        context += "| Node | Type | Edges | Decay | Last Active |\n"
        context += "|------|------|-------|-------|-------------|\n"
        for n in pre_sltm:
            last = n.get('last_accessed')
            if isinstance(last, datetime):
                last = last.strftime('%Y-%m-%d')
            elif last:
                last = str(last)[:10]
            else:
                last = 'never'
            context += (f"| `{n['id']}` | {n['type']} | {n['edge_count']} | "
                        f"{n['decay_state']:.3f} | {last} |\n")
        context += "\n"

    context += "## SLTM Sample\n\n"
    for node in sltm_nodes:
        created = node.get('created_at', '?')
        if hasattr(created, 'isoformat'):
            created = created.strftime('%Y-%m-%d')
        last = node.get('last_accessed')
        last_str = last.strftime('%Y-%m-%d') if last else 'never'
        parts = [
            f"### {node['id']} ({node['type']})",
            f"**Created**: {created} | **Last accessed**: {last_str} | "
            f"**Decay**: {node['decay_state']:.3f} | "
            f"**Edges**: {node.get('edge_count', 0)} | "
            f"**Reinforced**: {node['reinforcement_count']}x",
            "",
            node['content'],
            "",
            "---",
            "",
        ]
        context += "\n".join(parts) + "\n"

    return system_prompt + "\n\n" + context


def _apply_archaeology_results(results_json, dream_id):
    """Apply archaeology results: create STM observations for resurfaced SLTM nodes."""
    results = {
        "stm_nodes_created": [],
        "resurfaced_count": 0,
        "pin_candidates": [],
        "errors": []
    }

    if not results_json:
        return results

    resurfaced = results_json.get('resurfaced', [])
    results['resurfaced_count'] = len(resurfaced)

    for item in resurfaced:
        node_id = item.get('node_id', '')
        stm_obs = item.get('stm_observation', '')
        is_pin_candidate = item.get('pin_candidate', False)

        if not stm_obs:
            continue

        if is_pin_candidate:
            stm_obs = f"[pin-candidate] {stm_obs}"
            results['pin_candidates'].append(node_id)

        stm_id = str(uuid.uuid4())
        try:
            execute(
                "INSERT INTO stm_nodes (id, content, domain, source) VALUES (%s, %s, %s, %s)",
                (stm_id, stm_obs, 'archaeology', f"archaeology:{dream_id}:{node_id}"))
            results['stm_nodes_created'].append(stm_id)
        except Exception as e:
            results['errors'].append(f"STM insert ({node_id}): {str(e)}")

    return results


# ============================================================================
# DREAM SCHEDULER
# ============================================================================

# ----------------------------------------------------------------------------
# Portal data builders
#
# These pure functions read the current state (postgres + solo-work files) and
# return the same shapes that go into portal-manifest.json. They're called
# both by _refresh_portal_manifest (to write the JSON cache after dreams) and
# by the /portal/* HTTP endpoints below (so the Portal UI can read live data
# on every request). If you change a shape here, both the manifest file and
# the live endpoints change in lockstep — that's the point.
# ----------------------------------------------------------------------------

def _build_portal_nodes():
    """Read pinned, portal-visible, provisioned nodes from the graph."""
    pinned_rows = execute("""
        SELECT id, content, metadata, last_accessed, decay_state
        FROM nodes WHERE pinned = TRUE
        ORDER BY last_accessed DESC NULLS LAST
    """, fetch='all') or []

    portal_nodes = []
    for row in pinned_rows:
        meta = row.get('metadata') or {}
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except Exception:
                meta = {}
        if not meta.get('portal_visible') or not meta.get('provisioned'):
            continue
        last_accessed = _to_datetime(row.get('last_accessed'))
        portal_nodes.append({
            "id": row['id'],
            "name": meta.get('name', row['id'].replace('-', ' ').title()),
            "description": meta.get('description', (row.get('content') or '')[:120]),
            "icon": meta.get('icon', '📁'),
            "status": meta.get('status', ''),
            "decay": round(row.get('decay_state', 1.0), 2),
            "portal_visible": True,
            "needs_store": meta.get('needs_store', False),
            "store_ready": meta.get('store_ready', False),
            "provisioned": True,
            "docs_path": meta.get('docs_path', f"workspaces/{row['id']}"),
            "store_domain": meta.get('store_domain', ''),
            "last_activity": last_accessed.strftime("%Y-%m-%d") if last_accessed else "",
            "last_provisioned": meta.get('last_provisioned', ''),
            "has_collab_space": meta.get('has_collab_space', True),
        })
    return portal_nodes


def _build_portal_health():
    """Build the somnia_health dict — graph stats + budget + error counts."""
    stats = get_graph_stats()
    daily_cost = get_daily_cost()
    usage = get_daily_usage()

    error_rows = execute(
        "SELECT level, COUNT(*) as count FROM system_log "
        "WHERE timestamp >= NOW() - INTERVAL '24 hours' GROUP BY level",
        fetch='all') or []
    error_counts = {r['level']: r['count'] for r in error_rows}

    last_dream_row = execute(
        "SELECT ended_at FROM dream_log WHERE interrupted = FALSE "
        "ORDER BY ended_at DESC LIMIT 1", fetch='one') or {}
    last_ended = last_dream_row.get('ended_at', '')
    last_dream_at = last_ended.isoformat() if hasattr(last_ended, 'isoformat') else str(last_ended) if last_ended else ''

    dreams_7d_row = execute(
        "SELECT COUNT(*) as count FROM dream_log "
        "WHERE ended_at >= NOW() - INTERVAL '7 days' AND interrupted = FALSE",
        fetch='one') or {}
    dreams_7d = dreams_7d_row.get('count', 0)

    return {
        "node_count": stats.get('node_count', 0),
        "edge_count": stats.get('edge_count', 0),
        "inbox_depth": stats.get('inbox_pending', 0),
        "pinned_count": stats.get('pinned_count', 0),
        "avg_decay": round(stats.get('avg_decay', 1.0), 3),
        "errors_24h": error_counts.get('error', 0),
        "warnings_24h": error_counts.get('warning', 0),
        "last_dream_at": last_dream_at,
        "daily_cost_usd": round(daily_cost, 4),
        "cycles_today": sum(usage['cycles'].values()),
        "agent_minutes_today": usage['agent_minutes'],
        "tokens_today": usage['tokens'],
        "dreams_last_7d": int(dreams_7d),
    }


def _build_portal_dreams(limit=10):
    """Recent completed dreams, newest first."""
    dream_rows = execute(
        "SELECT id, summary, ended_at, nodes_created, edges_created "
        "FROM dream_log WHERE interrupted = FALSE "
        "ORDER BY ended_at DESC LIMIT %s",
        (limit,), fetch='all') or []

    dream_summaries = []
    for d in dream_rows:
        raw_summary = d.get('summary', '') or ''
        mode_str = 'solo_work' if '[solo_work]' in raw_summary else \
                   'ruminate' if '[ruminate]' in raw_summary else 'process'
        nodes_c = d.get('nodes_created') or []
        edges_c = d.get('edges_created') or []
        if isinstance(nodes_c, str):
            try: nodes_c = json.loads(nodes_c)
            except: nodes_c = []
        if isinstance(edges_c, str):
            try: edges_c = json.loads(edges_c)
            except: edges_c = []
        ended = d.get('ended_at')
        ended_str = ended.isoformat() if hasattr(ended, 'isoformat') else str(ended) if ended else ''
        dream_summaries.append({
            "dream_id": str(d.get('id', '')),
            "mode": mode_str,
            "ended_at": ended_str,
            "duration_seconds": 0,
            "summary": raw_summary[:200],
            "nodes_created": len(nodes_c),
            "edges_created": len(edges_c),
        })
    return dream_summaries


def _build_portal_solo_work(limit=None, days=14):
    """Solo-work entries from disk, newest first. Optionally cap at `limit`."""
    from datetime import timezone as _tz
    import re as _re

    solo_work_entries = []
    solo_dir = SOLO_WORK_DIR
    if not solo_dir.exists():
        return solo_work_entries

    cutoff_dt = datetime.now(_tz.utc)
    for f in sorted(solo_dir.glob("solo-work-*.md"), reverse=True):
        if limit is not None and len(solo_work_entries) >= limit:
            break
        fname = f.name
        date_match = _re.search(r'(\d{4}-\d{2}-\d{2})_(\d{4})', fname)
        date_str = date_match.group(1) if date_match else ''
        time_str = date_match.group(2) if date_match else ''
        if date_str:
            try:
                file_dt = datetime.fromisoformat(date_str).replace(tzinfo=_tz.utc)
                if (cutoff_dt - file_dt).days > days:
                    break
            except Exception:
                pass
        try:
            txt = f.read_text(encoding='utf-8')
        except OSError:
            continue
        summary_m = _re.search(r'\*\*Summary:\*\*\s*(.+)', txt)
        summary_str = summary_m.group(1).strip() if summary_m else ''
        pinned_m = _re.search(r'\*\*Pinned nodes reviewed:\*\*\s*(.+)', txt)
        pinned_rev = [x.strip() for x in pinned_m.group(1).split(',')] if pinned_m else []
        findings_count = len(_re.findall(r'^##\s+[^#]', txt, _re.MULTILINE))
        sig_order = {'critical': 4, 'important': 3, 'interesting': 2, 'minor': 1}
        found_sigs = _re.findall(r'\*\*Significance:\*\*\s*(\w+)', txt)
        max_sig_val = max((sig_order.get(s.lower(), 0) for s in found_sigs), default=0)
        sig_rev = {v: k for k, v in sig_order.items()}
        solo_work_entries.append({
            "filename": fname,
            "path": str(SOLO_WORK_DIR.relative_to(Path("/data")) / fname) if SOLO_WORK_DIR.is_relative_to(Path("/data")) else f"somnia/solo-work/{fname}",
            "date": date_str,
            "time": time_str,
            "summary": summary_str,
            "pinned_nodes_reviewed": pinned_rev,
            "findings_count": findings_count,
            "max_significance": sig_rev.get(max_sig_val, ''),
        })
    return solo_work_entries


def _refresh_portal_manifest(dream_id=None):
    """
    Rebuild outputs/portal-manifest.json after a dream cycle.

    Runs at the end of every successful run_consolidation().
    Fails silently if /data/outputs is not mounted — never breaks a dream.

    As of the portal live-data migration, the manifest is an *emergency
    fallback cache* — Portal reads live from the /portal/* HTTP endpoints
    on every page load, and only falls back to this file when Quies is
    unreachable. Keeping the writer means a Quies outage degrades to
    last-dream-cycle staleness instead of a blank Portal.
    """
    from datetime import timezone as _tz

    OUTPUTS_DIR = Path("/data/outputs")
    MANIFEST_PATH = OUTPUTS_DIR / "portal-manifest.json"

    if not OUTPUTS_DIR.exists():
        logger.debug("Manifest refresh skipped — /data/outputs not mounted")
        return False

    try:
        now = datetime.now(_tz.utc).isoformat()
        portal_nodes = _build_portal_nodes()
        health = _build_portal_health()
        dream_summaries = _build_portal_dreams(limit=10)
        solo_work_entries = _build_portal_solo_work()

        manifest = {
            "schema_version": "1.0",
            "generated_at": now,
            "generated_by": f"quies/dream:{dream_id[:8] if dream_id else 'auto'}",
            "pinned_nodes": portal_nodes,
            "somnia_health": health,
            "solo_work": solo_work_entries,
            "recent_dreams": dream_summaries,
        }
        MANIFEST_PATH.write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False), encoding='utf-8')
        logger.info(
            f"Portal manifest refreshed: {len(portal_nodes)} portal nodes, "
            f"{len(solo_work_entries)} solo-work entries → {MANIFEST_PATH}")
        log_event('info', 'dream', 'Portal manifest refreshed',
                  {'portal_nodes': len(portal_nodes),
                   'solo_work_entries': len(solo_work_entries)},
                  dream_id=dream_id)
        return True

    except Exception as e:
        logger.warning(f"Portal manifest refresh failed (non-fatal): {e}")
        log_event('warning', 'dream', f'Portal manifest refresh failed: {e}',
                  dream_id=dream_id)
        return False


# ── Work-queue activity handlers (Track A Phase 2) ─────────────────────────
#
# process_stm is the first activity migrated from the old if/else cooldown
# chain to the tier+D work-queue model. Ruminate / solo_work / archaeology
# remain on the old path in dream_scheduler() until they are migrated in
# subsequent Track A phases.

def _handler_process_stm(job: dict, budget: Budget) -> JobResult:
    """
    Work-queue handler for process_stm. Wraps run_consolidation(mode='process').

    Operation counts, cost, and per-call detail are already logged inside
    run_consolidation via log_event, so JobResult only needs to carry status
    plus token usage for budget bookkeeping.

    Returns:
        complete=True  when the inbox has drained below min_inbox_items.
        complete=False (paused) when more items remain — the job survives to
        the next cycle and D will re-select it (or not, if another activity
        has taken higher priority).
    """
    try:
        result = run_consolidation(mode='process')
    except Exception as e:
        logger.exception("process_stm handler raised")
        return JobResult(complete=False, error=str(e))

    if 'error' in result:
        return JobResult(complete=False, error=str(result['error']))

    usage = result.get('usage') or {}
    tokens = int(usage.get('input_tokens', 0)) + int(usage.get('output_tokens', 0))

    # Parity with the old scheduler's summary log line.
    ops = result.get('operations') or {}
    logger.info(
        f"Scheduler[work_queue]: process_stm complete — "
        f"{ops.get('nodes_created', 0)} nodes, "
        f"{ops.get('edges_created', 0)} edges, "
        f"{tokens} tokens, dream_id={(result.get('dream_id') or '')[:8]}"
    )

    # Determine whether inbox is drained. If items remain at or above the
    # min threshold, pause — D will re-select process_stm next cycle.
    try:
        row = execute(
            "SELECT COUNT(*) AS n FROM inbox WHERE processed = FALSE",
            fetch='one'
        )
        remaining = int(row['n']) if row else 0
    except Exception:
        remaining = 0

    min_items = cfg('scheduler.min_inbox_items')
    if remaining >= min_items:
        return JobResult(
            complete=False,
            cursor={'remaining': remaining},
            tokens_used=tokens,
        )
    return JobResult(complete=True, tokens_used=tokens)


def _d_process_stm(state: dict) -> float:
    """
    D score for process_stm — driven by inbox depth, gated by cost/cooldown.

    Replicates can_dream()'s hard-gate behavior:
      - inbox below min_inbox_items              → 0
      - daily cycle/minute/token limit reached   → 0
      - global cooldown still active             → 0
    Otherwise ramps linearly from 0.3 (at min_items) to 1.0 (at ≥60 items,
    the consolidation batch size).
    """
    inbox = int(state.get('inbox_depth', 0))
    min_items = cfg('scheduler.min_inbox_items')
    if inbox < min_items:
        return 0.0

    # Daily runaway guards (cycles / agent minutes / tokens), same as can_dream()
    try:
        ok, _ = check_daily_limits('process')
        if not ok:
            return 0.0
    except Exception:
        pass

    # Global cooldown gate
    try:
        ok, _ = check_global_cooldown()
        if not ok:
            return 0.0
    except Exception:
        pass

    # Inbox pressure ramp — saturate at the consolidation batch size
    saturation = 60.0
    if inbox >= saturation:
        return 1.0
    span = max(1.0, saturation - min_items)
    return 0.3 + (inbox - min_items) / span * 0.7


register_activity(
    type_name='process_stm',
    handler=_handler_process_stm,
    tier=TIER_PROCESS_STM,
    d_fn=_d_process_stm,
    resumable=True,
    deduplicate=True,
    description='Consolidate STM inbox items into LTM graph.',
)


# ═══════════════════════════════════════════════════════════════════════════
# edge_decay — Mechanism 4: passive edge weight decay (no LLM call)
# ═══════════════════════════════════════════════════════════════════════════

def _handler_edge_decay(job: dict, budget) -> 'JobResult':
    """
    Decay edge weights for edges not reinforced within the configured window.
    Flag edges below prune threshold for rumination review.
    Pure SQL — no API call, no budget spend.
    """
    from work_queue import JobResult

    edges_cfg = CONFIG.get('edges', {})
    window_days = edges_cfg.get('decay_window_days', 90)
    decay_factor = edges_cfg.get('decay_factor', 0.95)
    prune_threshold = edges_cfg.get('prune_weight_threshold', 0.10)

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            # 1. Decay edges not reinforced within window. Edges that were never
            #    reinforced have last_reinforced NULL, which made the comparison
            #    false and left them undecayed forever (REVIEW.md M-3): fall back
            #    to created_at.
            cur.execute("""
                UPDATE edges
                SET weight = weight * %(factor)s
                WHERE COALESCE(last_reinforced, created_at) < NOW() - INTERVAL '1 day' * %(window)s
                  AND weight > %(threshold)s
                  AND is_structural = FALSE
            """, {
                'factor': decay_factor,
                'window': window_days,
                'threshold': prune_threshold,
            })
            decayed_count = cur.rowcount

            # 2. Flag edges that have fallen below prune threshold
            cur.execute("""
                UPDATE edges
                SET flagged_for_review = TRUE
                WHERE weight <= %(threshold)s
                  AND flagged_for_review = FALSE
                  AND is_structural = FALSE
            """, {'threshold': prune_threshold})
            newly_flagged = cur.rowcount

            # 2b. Edges that climbed back above the threshold are no longer
            #     candidates for review.
            cur.execute("""
                UPDATE edges
                SET flagged_for_review = FALSE
                WHERE weight > %(threshold)s
                  AND flagged_for_review = TRUE
            """, {'threshold': prune_threshold})
            unflagged = cur.rowcount

            # 3. Count currently flagged edges (for logging)
            cur.execute("""
                SELECT COUNT(*) FROM edges WHERE flagged_for_review = TRUE
            """)
            total_flagged = cur.fetchone()[0]

        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        put_conn(conn)

    logger.info(
        f"Scheduler[work_queue]: edge_decay complete — "
        f"{decayed_count} edges decayed, {newly_flagged} newly flagged, "
        f"{unflagged} unflagged, {total_flagged} total flagged for review"
    )

    log_event('info', 'edge_decay',
              f'Edge decay pass: {decayed_count} decayed, {newly_flagged} flagged, {unflagged} unflagged',
              {'decayed': decayed_count, 'newly_flagged': newly_flagged,
               'unflagged': unflagged, 'total_flagged': total_flagged})

    return JobResult(complete=True, tokens_used=0)


def _d_edge_decay(state: dict) -> float:
    """
    D score for edge_decay — time-driven, roughly daily.
    No budget gate needed (no API cost).
    """
    seconds = state.get('seconds_since_edge_decay', float('inf'))
    target = 86400.0  # 24 hours
    if seconds == float('inf'):
        return 0.8  # never run before — moderately urgent
    return min(1.0, seconds / target)


register_activity(
    type_name='edge_decay',
    handler=_handler_edge_decay,
    tier=TIER_EDGE_DECAY,
    d_fn=_d_edge_decay,
    resumable=False,
    deduplicate=True,
    description='Passive edge weight decay — no API call, pure SQL maintenance.',
)


def dream_scheduler():
    """Background thread that periodically checks if it's time to dream."""
    sched = CONFIG.get('scheduler', {})
    interval = cfg('scheduler.check_interval_minutes') * 60
    _last_backup_date = None

    logger.info(f"Dream scheduler started (checking every {interval // 60} min)")
    time.sleep(30)

    while True:
        try:
            # Apply passive heat map cooldown every cycle
            apply_passive_cooldown()

            # Nightly graph backup (once per day)
            today = datetime.now().strftime("%Y%m%d")
            if _last_backup_date != today:
                try:
                    import asyncio as _aio
                    import importlib
                    sys.path.insert(0, str(APP_DIR / "scripts"))
                    backup_mod = importlib.import_module("backup_graph")
                    _aio.run(backup_mod.dump_graph())
                    logger.info("Scheduler: nightly backup complete")
                    log_event('info', 'backup', 'Nightly graph backup complete')
                except Exception as e:
                    logger.error(f"Scheduler: backup failed: {e}")
                    log_event('error', 'backup', f'Nightly backup failed: {e}')
                finally:
                    # Always mark today as attempted, even on failure,
                    # to avoid retrying every 15 minutes
                    _last_backup_date = today

            # Phase 1: Processing — tier-0 activity, runs via work queue.
            # If work_queue dispatched any job this tick, skip Phase 2 below
            # (processing is obligatory and preempts ruminate/solo/archaeology,
            # matching the old can_dream()-then-else behavior).
            try:
                cycle_summary = run_cycle(
                    budget_tokens=cfg('scheduler.cycle_max_tokens'),
                    budget_seconds=cfg('scheduler.cycle_max_seconds'),
                )
            except Exception as e:
                logger.error(f"Scheduler: work queue cycle raised: {e}", exc_info=True)
                log_event('error', 'scheduler', f'Work queue cycle raised: {e}')
                cycle_summary = {'jobs_attempted': 0}

            if cycle_summary.get('jobs_attempted', 0) > 0:
                logger.info(
                    f"Scheduler: work queue ran — "
                    f"attempted={cycle_summary.get('jobs_attempted', 0)}, "
                    f"complete={cycle_summary.get('jobs_completed', 0)}, "
                    f"paused={cycle_summary.get('jobs_paused', 0)}, "
                    f"failed={cycle_summary.get('jobs_failed', 0)}, "
                    f"tokens={cycle_summary.get('total_tokens', 0)}"
                )
                log_event('info', 'scheduler', 'Work queue cycle complete', {
                    'jobs_attempted': cycle_summary.get('jobs_attempted', 0),
                    'jobs_completed': cycle_summary.get('jobs_completed', 0),
                    'jobs_paused':    cycle_summary.get('jobs_paused', 0),
                    'jobs_failed':    cycle_summary.get('jobs_failed', 0),
                    'total_tokens':   cycle_summary.get('total_tokens', 0),
                    'elapsed_seconds': cycle_summary.get('elapsed_seconds', 0),
                })
            else:
                # No work-queue jobs eligible this tick — fall through to the
                # old if/else chain for ruminate / solo_work / archaeology.
                # Phase 2: Choose between rumination and solo-work
                # Both check their own cooldowns; pick whichever is eligible.
                # If both eligible, tiebreak: whichever ran least recently goes first.
                can_rum, rum_reason = should_ruminate()
                can_solo, solo_reason = should_solo_work()

                if can_rum and can_solo:
                    # Tiebreak: pick whichever ran least recently
                    last_rum = get_last_phase_end('[ruminate]')
                    last_solo = get_last_phase_end('[solo_work]')

                    if last_rum is None and last_solo is None:
                        # Neither has ever run — default to rumination first
                        pick = 'ruminate'
                    elif last_rum is None:
                        pick = 'ruminate'  # rumination never ran
                    elif last_solo is None:
                        pick = 'solo_work'  # solo-work never ran
                    else:
                        # Normalize timezones for comparison
                        lr, ls = last_rum, last_solo
                        if lr.tzinfo and not ls.tzinfo:
                            ls = ls.replace(tzinfo=lr.tzinfo)
                        elif ls.tzinfo and not lr.tzinfo:
                            lr = lr.replace(tzinfo=ls.tzinfo)
                        pick = 'ruminate' if lr <= ls else 'solo_work'

                    logger.info(f"Scheduler: both eligible, tiebreak → {pick}")
                    log_event('info', 'scheduler', f'Tiebreak: both eligible, chose {pick}',
                              {'last_rumination': str(last_rum), 'last_solo': str(last_solo)})
                    result = run_consolidation(mode=pick)
                    if 'error' in result:
                        logger.error(f"Scheduler: {pick} failed: {result['error']}")
                        log_event('error', pick.replace('ruminate', 'rumination'),
                                  f'{pick} failed: {result["error"]}',
                                  {'dream_id': result.get('dream_id')}, dream_id=result.get('dream_id'))
                    else:
                        logger.info(f"Scheduler: {pick} complete")
                        log_event('info', pick.replace('ruminate', 'rumination'),
                                  f'{pick} complete', {
                                      'duration_seconds': result.get('duration_seconds'),
                                      'summary': result.get('summary', '')[:200]
                                  }, dream_id=result.get('dream_id'))

                elif can_rum:
                    logger.info(f"Scheduler: ruminating ({rum_reason})")
                    log_event('info', 'scheduler', 'Starting rumination', {'reason': rum_reason})
                    result = run_consolidation(mode='ruminate')
                    if 'error' in result:
                        logger.error(f"Scheduler: rumination failed: {result['error']}")
                        log_event('error', 'rumination', f"Rumination failed: {result['error']}",
                                  {'dream_id': result.get('dream_id')}, dream_id=result.get('dream_id'))
                    else:
                        logger.info(
                            f"Scheduler: rumination complete — "
                            f"{result['operations']['edges_created']} new edges")
                        log_event('info', 'rumination', 'Rumination complete', {
                            'edges_created': result['operations']['edges_created'],
                            'duration_seconds': result.get('duration_seconds'),
                            'summary': result.get('summary', '')[:200]
                        }, dream_id=result.get('dream_id'))

                elif can_solo:
                    logger.info(f"Scheduler: starting solo-work ({solo_reason})")
                    log_event('info', 'scheduler', 'Starting solo-work', {'reason': solo_reason})
                    result = run_consolidation(mode='solo_work')
                    if 'error' in result:
                        logger.error(f"Scheduler: solo-work failed: {result['error']}")
                        log_event('error', 'solo_work', f"Solo-work failed: {result['error']}",
                                  {'dream_id': result.get('dream_id')}, dream_id=result.get('dream_id'))
                    else:
                        findings = result.get('operations', {}).get('findings_count', 0)
                        path = result.get('operations', {}).get('findings_path', '')
                        logger.info(
                            f"Scheduler: solo-work complete — "
                            f"{findings} findings, saved to {path}")
                        log_event('info', 'solo_work', 'Solo-work complete', {
                            'findings_count': findings,
                            'findings_path': path,
                            'duration_seconds': result.get('duration_seconds'),
                            'summary': result.get('summary', '')[:200]
                        }, dream_id=result.get('dream_id'))
                # Phase 4: Archaeology — SLTM review, lowest priority of all
                can_arch, arch_reason = should_archaeologize()
                if can_arch:
                    logger.info(f"Scheduler: starting archaeology ({arch_reason})")
                    log_event('info', 'scheduler', 'Starting archaeology', {'reason': arch_reason})
                    result = run_consolidation(mode='archaeologize')
                    if 'error' in result:
                        logger.error(f"Scheduler: archaeology failed: {result['error']}")
                        log_event('error', 'archaeology', f"Archaeology failed: {result['error']}",
                                  {'dream_id': result.get('dream_id')}, dream_id=result.get('dream_id'))
                    else:
                        resurfaced = result.get('operations', {}).get('resurfaced_count', 0)
                        pins = result.get('operations', {}).get('pin_candidates', [])
                        logger.info(
                            f"Scheduler: archaeology complete — "
                            f"{resurfaced} resurfaced, {len(pins)} pin candidates")
                        log_event('info', 'archaeology', 'Archaeology complete', {
                            'resurfaced_count': resurfaced,
                            'pin_candidates': pins,
                            'duration_seconds': result.get('duration_seconds'),
                            'summary': result.get('summary', '')[:200]
                        }, dream_id=result.get('dream_id'))
                else:
                    logger.debug(f"Scheduler: all phases idle — "
                                 f"work_queue={cycle_summary.get('jobs_attempted', 0)} attempted, "
                                 f"ruminating={rum_reason}, solo={solo_reason}, "
                                 f"archaeology={arch_reason})")


        except Exception as e:
            logger.error(f"Scheduler error: {e}", exc_info=True)
            log_event('error', 'scheduler', f'Unhandled scheduler error: {e}',
                      {'traceback': str(e)})

        time.sleep(interval)


# ============================================================================
# JSON SERIALIZATION HELPER
# ============================================================================

def _serialize_row(row):
    """Convert a database row dict to JSON-safe dict."""
    if row is None:
        return None
    d = dict(row)
    for k, v in d.items():
        if isinstance(v, datetime):
            d[k] = v.isoformat()
    return d


def _serialize_rows(rows):
    """Convert a list of database row dicts to JSON-safe dicts."""
    return [_serialize_row(r) for r in (rows or [])]


# ============================================================================
# HTTP ENDPOINTS
# ============================================================================

@app.route("/")
def index():
    auth_type, token = get_claude_auth()
    return jsonify({
        "service": "somnia-daemon",
        "status": "running",
        "backend": "postgresql",
        "auth": {"type": auth_type, "configured": token is not None},
        "paths": {"app_dir": str(APP_DIR), "data_dir": str(DATA_DIR)},
        "endpoints": {
            "GET /": "This info",
            "GET /status": "Detailed status and stats",
                        "GET /nodes": "List nodes",
            "GET /nodes/<id>": "Node with edges",
            "POST /nodes": "Create node",
            "PATCH /nodes/<id>": "Update node",
                                                "POST /edges": "Create edge",
            "POST /consolidate": "Trigger dream",
            "POST /inbox": "Add to STM",
            "GET /inbox": "List STM",
            "GET /dreams": "List dreams",
            "GET /dreams/<id>": "Dream details",
            "GET /agent_runs": "List agent dispatch records (?limit, ?mode, ?status)",
            "GET /agent_runs/<id>": "Full agent run with cli_json and stderr",
            "GET /agent_runs/<id>/stderr": "Agent stderr only",
            "GET /activity": "Activity summary",
            "POST /activity": "Record activity",
            "GET /journal": "Dream journal",
            "GET /findings": "List solo-work findings",
            "GET /findings/<filename>": "Read specific finding",
            "GET /logs": "System event log (filter: level, source, since, dream_id)",
            "GET /analytics?days=14": "Analytics report (markdown or json)",
            "GET /search?q=": "Full-text search",
        }
    })


@app.route("/status")
def status():
    stats = get_graph_stats()
    can, reason = can_dream()
    should, ruminate_reason = should_ruminate()
    can_solo, solo_reason = should_solo_work()
    last = get_last_dream()
    auth_type, token = get_claude_auth()
    activity = get_activity_summary()
    daily_cost = get_daily_cost()

    return jsonify({
        "ready_to_dream": can, "reason": reason,
        "ready_to_ruminate": should, "ruminate_reason": ruminate_reason,
        "ready_for_solo_work": can_solo, "solo_work_reason": solo_reason,
        "auth": {"type": auth_type, "configured": token is not None},
        "graph": stats, "activity": activity,
        "budget": {
            "daily_cost": round(daily_cost, 4),   # CLI estimate, informational only
            "usage": get_daily_usage(),
            "limits": cfg_section('limits'),
        },
        "last_dream": {
            "id": last['id'] if last else None,
            "ended_at": last['ended_at'] if last else None
        } if last else None,
        "config": {
            "min_inbox_items": cfg('scheduler.min_inbox_items'),
            "global_cooldown_minutes": cfg('scheduler.global_cooldown_minutes'),
            "scheduler": cfg_section('scheduler')
        }
    })


@app.route("/activity", methods=["GET"])
def activity_status():
    return jsonify(get_activity_summary())


@app.route("/activity", methods=["POST"])
def record_activity_endpoint():
    data = request.get_json()
    if not data or not data.get("type"):
        return jsonify({"error": "type required"}), 400
    record_activity(data["type"], data.get("metadata"))
    return jsonify({"status": "recorded"})


@app.route("/nodes", methods=["GET"])
def list_nodes():
    limit = request.args.get("limit", 50, type=int)
    node_type = request.args.get("type")
    if node_type:
        rows = execute(
            "SELECT * FROM nodes WHERE type = %s ORDER BY created_at DESC LIMIT %s",
            (node_type, limit), fetch='all')
    else:
        rows = execute(
            "SELECT * FROM nodes ORDER BY created_at DESC LIMIT %s",
            (limit,), fetch='all')
    nodes = _serialize_rows(rows)
    return jsonify({"count": len(nodes), "nodes": nodes})


@app.route("/nodes/<node_id>", methods=["GET"])
def get_node(node_id):
    row = execute("SELECT * FROM nodes WHERE id = %s", (node_id,), fetch='one')
    if not row:
        return jsonify({"error": "Node not found"}), 404
    node = _serialize_row(row)
    out = execute("SELECT * FROM edges WHERE source_id = %s", (node_id,), fetch='all')
    node['outgoing_edges'] = _serialize_rows(out)
    inp = execute("SELECT * FROM edges WHERE target_id = %s", (node_id,), fetch='all')
    node['incoming_edges'] = _serialize_rows(inp)
    return jsonify(node)


@app.route("/nodes", methods=["POST"])
def create_node():
    data = request.get_json()
    if not data or not data.get("content") or not data.get("type"):
        return jsonify({"error": "content and type required"}), 400
    node_id = data.get("id", str(uuid.uuid4()))
    valid_statuses = {'established', 'observed', 'hypothesis', 'speculation'}
    epistemic_status = data.get("epistemic_status", "hypothesis")
    if epistemic_status not in valid_statuses:
        epistemic_status = "hypothesis"
    try:
        execute(
            "INSERT INTO nodes (id, type, content, metadata, epistemic_status) VALUES (%s, %s, %s, %s, %s)",
            (node_id, data["type"], data["content"],
             json.dumps(data.get("metadata", {})), epistemic_status))
        return jsonify({"id": node_id, "status": "created"})
    except Exception as e:
        if 'duplicate key' in str(e).lower() or 'unique' in str(e).lower():
            return jsonify({"error": "Node already exists"}), 409
        raise


@app.route("/edges", methods=["POST"])
def create_edge():
    data = request.get_json()
    required = ["source_id", "target_id", "type"]
    if not data or not all(k in data for k in required):
        return jsonify({"error": f"Required: {required}"}), 400
    edge_id = data.get("id", str(uuid.uuid4()))
    try:
        execute(
            "INSERT INTO edges (id, source_id, target_id, type, weight, metadata) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (edge_id, data["source_id"], data["target_id"], data["type"],
             data.get("weight", 1.0), json.dumps(data.get("metadata", {}))))
        return jsonify({"id": edge_id, "status": "created"})
    except Exception as e:
        return jsonify({"error": str(e)}), 409


@app.route("/consolidate", methods=["POST"])
def consolidate():
    data = request.get_json() or {}
    force = data.get("force", False)
    dry_run = data.get("dry_run", False)
    mode = data.get("mode", "process")
    budget_override = data.get("budget_override")
    max_iterations = data.get("max_iterations")

    # Route to session loop when a real budget cap is requested.
    # Session mode handles its own readiness checks (or skips them when forced).
    # dry_run is incompatible with session mode — fall through to single-call.
    if budget_override is not None and not dry_run:
        result = run_dream_session(
            mode=mode,
            budget_usd=float(budget_override),
            max_iterations=int(max_iterations) if max_iterations is not None else None,
            force=force,
        )
        if "error" in result and "session_id" in result and not result.get("iterations"):
            # Pre-flight readiness rejection — return 400 like the legacy path
            return jsonify(result), 400
        return jsonify(result)

    # Legacy single-call path (no budget cap, or dry-run)
    if not force:
        if mode == 'ruminate':
            should, reason = should_ruminate()
            if not should:
                return jsonify({"error": "Not ready to ruminate", "reason": reason}), 400
        elif mode == 'solo_work':
            can_solo, reason = should_solo_work()
            if not can_solo:
                return jsonify({"error": "Not ready for solo-work", "reason": reason}), 400
        else:
            can, reason = can_dream()
            if not can:
                return jsonify({"error": "Not ready to dream", "reason": reason}), 400

    result = run_consolidation(dry_run=dry_run, mode=mode, budget_override=budget_override)
    if "error" in result:
        return jsonify(result), 500
    return jsonify(result)


@app.route("/inbox", methods=["POST"])
def add_to_inbox():
    data = request.get_json()
    if not data or not data.get("content"):
        return jsonify({"error": "content required"}), 400
    item_id = str(uuid.uuid4())
    execute(
        "INSERT INTO stm_nodes (id, content, domain, source) VALUES (%s, %s, %s, %s)",
        (item_id, data["content"], data.get("domain"), data.get("source")))
    return jsonify({"id": item_id, "status": "added"})


@app.route("/inbox", methods=["GET"])
def list_inbox():
    items = get_inbox_items()
    return jsonify({"count": len(items), "items": items})


@app.route("/dreams", methods=["GET"])
def list_dreams():
    limit = request.args.get("limit", 10, type=int)
    rows = execute(
        "SELECT id, started_at, ended_at, interrupted, summary "
        "FROM dream_log ORDER BY ended_at DESC NULLS LAST LIMIT %s",
        (limit,), fetch='all')
    return jsonify({"dreams": _serialize_rows(rows)})


@app.route("/dreams/<dream_id>", methods=["GET"])
def get_dream(dream_id):
    row = execute("SELECT * FROM dream_log WHERE id = %s", (dream_id,), fetch='one')
    if not row:
        return jsonify({"error": "Dream not found"}), 404
    return jsonify(_serialize_row(row))


@app.route("/agent_runs", methods=["GET"])
def list_agent_runs():
    """List agent dispatch records. Supports ?limit=N, ?mode=X, ?status=X."""
    limit = request.args.get("limit", 20, type=int)
    mode = request.args.get("mode")
    status = request.args.get("status")

    query = "SELECT id, dream_id, mode, agent_name, started_at, ended_at, " \
            "exit_code, duration_seconds, cost_usd, input_tokens, output_tokens, " \
            "status, error, result_text FROM agent_runs"
    params = []
    clauses = []
    if mode:
        clauses.append("mode = %s")
        params.append(mode)
    if status:
        clauses.append("status = %s")
        params.append(status)
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY started_at DESC LIMIT %s"
    params.append(limit)

    rows = execute(query, tuple(params), fetch='all')
    return jsonify({"agent_runs": _serialize_rows(rows), "count": len(rows or [])})


@app.route("/agent_runs/<run_id>", methods=["GET"])
def get_agent_run(run_id):
    """Get full agent run record including cli_json and stderr."""
    row = execute("SELECT * FROM agent_runs WHERE id = %s", (run_id,), fetch='one')
    if not row:
        return jsonify({"error": "Agent run not found"}), 404
    return jsonify(_serialize_row(row))


@app.route("/agent_runs/<run_id>/stderr", methods=["GET"])
def get_agent_stderr(run_id):
    """Get just the stderr from an agent run (quick debugging)."""
    row = execute("SELECT stderr, mode, status FROM agent_runs WHERE id = %s",
                  (run_id,), fetch='one')
    if not row:
        return jsonify({"error": "Agent run not found"}), 404
    return jsonify({"stderr": row.get('stderr', ''),
                    "mode": row.get('mode'), "status": row.get('status')})



@app.route("/nodes/<node_id>/pin", methods=["POST"])
def pin_node(node_id):
    """Pin a node, creating it if it doesn't exist. Supports property merge."""
    data = request.get_json() or {}
    content = data.get("content", "")
    properties = data.get("properties", {})
    foundational = bool(data.get("foundational", False))

    row = execute("SELECT id, metadata FROM nodes WHERE id = %s", (node_id,), fetch='one')

    if row:
        # Existing node — pin it and merge properties
        existing_meta = row.get('metadata') or {}
        if isinstance(existing_meta, str):
            try:
                existing_meta = json.loads(existing_meta)
            except (json.JSONDecodeError, TypeError):
                existing_meta = {}
        if properties:
            existing_meta.update(properties)
        updates = ["pinned = TRUE", "last_accessed = NOW()", "metadata = %s"]
        params = [json.dumps(existing_meta)]
        if content:
            updates.append("content = %s")
            params.append(content)
        if foundational:
            updates.append("foundational = TRUE")
        params.append(node_id)
        execute(f"UPDATE nodes SET {', '.join(updates)} WHERE id = %s", tuple(params))
        return jsonify({"id": node_id, "status": "pinned", "created": False,
                        "foundational": foundational})
    else:
        # New node — create and pin
        if not content:
            return jsonify({"error": "content required when pinning a new node"}), 400
        execute("""
            INSERT INTO nodes (id, type, content, metadata, pinned, foundational, last_accessed, epistemic_status)
            VALUES (%s, %s, %s, %s, TRUE, %s, NOW(), 'established')
        """, (node_id, data.get("type", "memory"), content,
              json.dumps(properties) if properties else '{}',
              foundational))
        return jsonify({"id": node_id, "status": "pinned", "created": True,
                        "foundational": foundational})


@app.route("/nodes/<node_id>/unpin", methods=["POST"])
def unpin_node(node_id):
    row = execute("SELECT id FROM nodes WHERE id = %s", (node_id,), fetch='one')
    if not row:
        return jsonify({"error": "Node not found"}), 404
    execute("UPDATE nodes SET pinned = FALSE WHERE id = %s", (node_id,))
    return jsonify({"id": node_id, "status": "unpinned"})


@app.route("/session", methods=["GET"])
def session_dashboard():
    """Layer 0 awareness dashboard — pinned nodes + nudges."""
    pinned = execute("""
        SELECT id, content, metadata, last_accessed, decay_state, dream_notes, foundational
        FROM nodes WHERE pinned = TRUE
        ORDER BY last_accessed DESC NULLS LAST
    """, fetch='all') or []

    pinned_out = []
    nudges = []
    now = datetime.now(tz=__import__('datetime').timezone.utc)

    for node in pinned:
        meta = node.get('metadata') or {}
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except (json.JSONDecodeError, TypeError):
                meta = {}

        last_accessed = _to_datetime(node.get('last_accessed'))
        days_stale = (now - last_accessed).days if last_accessed else 999

        entry = {
            "id": node['id'],
            "summary": node['content'][:120] if node['content'] else "",
            "status": meta.get("status", ""),
            "last_touched": last_accessed.strftime("%Y-%m-%d") if last_accessed else "never",
            "decay": node.get('decay_state', 1.0),
            "properties": meta,
        }
        pinned_out.append(entry)

        # Generate nudges for stale pinned nodes
        dream_notes = node.get('dream_notes') or []
        if isinstance(dream_notes, str):
            try:
                dream_notes = json.loads(dream_notes)
            except (json.JSONDecodeError, TypeError):
                dream_notes = []

        is_foundational = bool(node.get('foundational', False))
        if days_stale > 14 and meta.get("status") != "shelved" and not is_foundational:
            nudges.append({
                "id": node['id'],
                "type": "stale",
                "note": f"Haven't touched this in {days_stale} days."
            })

        # Surface dream-note nudges: timestamp-aware (resolution suppression,
        # near-duplicate collapse, freshness windowing). See daemon/nudges.py.
        ncfg = cfg_section('nudges')
        nudges.extend(build_dream_note_nudges(
            node['id'], dream_notes, now=now,
            freshness_days=ncfg.get('freshness_days', 30),
            resolution_freshness_days=ncfg.get('resolution_freshness_days', 7),
            max_per_node=ncfg.get('max_per_node', 3),
            dedup=ncfg.get('dedup', True),
            dedup_similarity=ncfg.get('dedup_similarity', 0.6),
        ))

    # Check activity stats for context
    stats = get_graph_stats()
    activity = get_activity_summary()
    dreams_since = activity.get('dreams_since_last_interaction', 0)

    # Check for recent solo-work findings
    findings_dir = SOLO_WORK_DIR
    recent_findings = []
    if findings_dir.exists():
        for f in sorted(findings_dir.glob("solo-work-*.md"), reverse=True)[:3]:
            recent_findings.append({
                "filename": f.name,
                "path": str(f),
                "modified": datetime.fromtimestamp(f.stat().st_mtime).isoformat(),
                "size_bytes": f.stat().st_size
            })

    # Recent errors/warnings from system log
    recent_errors = execute(
        "SELECT timestamp, level, source, message FROM system_log "
        "WHERE level IN ('error', 'warning') "
        "ORDER BY timestamp DESC LIMIT 5",
        fetch='all') or []
    recent_errors = _serialize_rows(recent_errors)

    # Error counts for last 24h
    error_counts = execute(
        "SELECT level, COUNT(*) as count FROM system_log "
        "WHERE timestamp >= NOW() - INTERVAL '24 hours' "
        "GROUP BY level",
        fetch='all') or []
    error_summary = {r['level']: r['count'] for r in error_counts}

    return jsonify({
        "pinned": pinned_out,
        "nudges": nudges,
        "graph_summary": {
            "nodes": stats['node_count'],
            "edges": stats['edge_count'],
            "inbox": stats['inbox_pending'],
        },
        "dreams_since_last": dreams_since,
        "recent_findings": recent_findings,
        "system_health": {
            "recent_errors": recent_errors,
            "last_24h": error_summary,
        },
    })


@app.route("/nodes/<node_id>", methods=["PATCH"])
def patch_node(node_id):
    row = execute("SELECT * FROM nodes WHERE id = %s", (node_id,), fetch='one')
    if not row:
        return jsonify({"error": "Node not found"}), 404

    data = request.get_json() or {}
    new_content = data.get('content', row['content'])

    existing_meta = row.get('metadata') or {}
    if isinstance(existing_meta, str):
        try:
            existing_meta = json.loads(existing_meta)
        except (json.JSONDecodeError, TypeError):
            existing_meta = {}
    if 'metadata' in data and isinstance(data['metadata'], dict):
        existing_meta.update(data['metadata'])

    new_type = data.get('type', row['type'])
    valid_statuses = {'established', 'observed', 'hypothesis', 'speculation'}
    new_status = data.get('epistemic_status', row.get('epistemic_status', 'observed'))
    if new_status not in valid_statuses:
        new_status = row.get('epistemic_status', 'observed')

    execute(
        "UPDATE nodes SET content = %s, metadata = %s, type = %s, "
        "epistemic_status = %s, last_accessed = NOW() WHERE id = %s",
        (new_content, json.dumps(existing_meta), new_type, new_status, node_id))
    return jsonify({"id": node_id, "status": "updated"})



@app.route("/journal", methods=["GET"])
def journal():
    max_periods = min(request.args.get("periods", 1, type=int), 10)
    threshold = request.args.get("threshold", 2, type=float)
    periods = find_gap_periods(gap_threshold_hours=threshold, max_periods=max_periods)
    if not periods:
        return jsonify({"journal": [], "message": "No dream periods found"})
    return jsonify({"journal": periods, "periods_returned": len(periods)})


@app.route("/findings", methods=["GET"])
def list_findings():
    """List solo-work findings documents."""
    findings_dir = SOLO_WORK_DIR
    limit = request.args.get("limit", 10, type=int)
    findings = []
    if findings_dir.exists():
        for f in sorted(findings_dir.glob("solo-work-*.md"), reverse=True)[:limit]:
            findings.append({
                "filename": f.name,
                "path": str(f),
                "modified": datetime.fromtimestamp(f.stat().st_mtime).isoformat(),
                "size_bytes": f.stat().st_size
            })
    return jsonify({"count": len(findings), "findings": findings})


@app.route("/findings/<filename>", methods=["GET"])
def get_finding(filename):
    """Read a specific findings document."""
    findings_dir = SOLO_WORK_DIR
    path = findings_dir / filename
    if not path.exists() or not path.name.startswith("solo-work-"):
        return jsonify({"error": "Finding not found"}), 404
    return jsonify({"filename": filename, "content": path.read_text()})


@app.route("/analytics", methods=["GET"])
def analytics_report():
    """Generate an analytics report for the specified time window."""
    days = request.args.get("days", 14, type=int)
    fmt = request.args.get("format", "markdown")  # markdown, json, data, or html
    days = max(1, min(days, 90))

    if fmt == "data":
        return jsonify(_analytics_data(days))

    sys.path.insert(0, str(APP_DIR / "scripts"))
    from analytics_report import generate_report
    report = generate_report(days=days)

    if fmt == "json":
        return jsonify({"days": days, "report": report})
    elif fmt == "html":
        return _render_analytics_html(report, days), 200, {"Content-Type": "text/html; charset=utf-8"}
    else:
        return report, 200, {"Content-Type": "text/markdown; charset=utf-8"}


def _analytics_data(days):
    """Return structured JSON analytics data for dashboard consumption."""
    import psycopg2.extras
    from datetime import timezone
    now = datetime.now(timezone.utc)
    since = (now - timedelta(days=days)).isoformat()

    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            # Graph snapshot
            cur.execute("SELECT COUNT(*) as c FROM nodes")
            total = cur.fetchone()['c']
            cur.execute("SELECT COUNT(*) as c FROM nodes WHERE memory_layer = 'ltm'")
            ltm = cur.fetchone()['c']
            cur.execute("SELECT COUNT(*) as c FROM nodes WHERE memory_layer = 'sltm'")
            sltm = cur.fetchone()['c']
            cur.execute("SELECT COUNT(*) as c FROM nodes WHERE pinned = TRUE")
            pinned = cur.fetchone()['c']
            cur.execute("SELECT COUNT(*) as c FROM edges")
            edges = cur.fetchone()['c']
            cur.execute("SELECT COUNT(*) as c FROM stm_nodes")
            inbox = cur.fetchone()['c']
            cur.execute("SELECT COALESCE(AVG(decay_state), 0) as a FROM nodes WHERE memory_layer = 'ltm'")
            avg_decay = float(cur.fetchone()['a'])

            # Heat map
            cur.execute("""
                SELECT
                    SUM(CASE WHEN decay_state < 0.3 THEN 1 ELSE 0 END) as cold,
                    SUM(CASE WHEN decay_state >= 0.3 AND decay_state < 0.6 THEN 1 ELSE 0 END) as cool,
                    SUM(CASE WHEN decay_state >= 0.6 AND decay_state < 0.85 THEN 1 ELSE 0 END) as warm,
                    SUM(CASE WHEN decay_state >= 0.85 THEN 1 ELSE 0 END) as hot
                FROM nodes WHERE memory_layer = 'ltm'
            """)
            heat = cur.fetchone()
            total_ltm = max(ltm, 1)

            # Growth
            cur.execute("SELECT COUNT(*) as c FROM nodes WHERE created_at >= %s", (since,))
            nodes_created = cur.fetchone()['c']
            cur.execute("SELECT COUNT(*) as c FROM edges WHERE created_at >= %s", (since,))
            edges_created = cur.fetchone()['c']

            # Dream activity
            cur.execute("""
                SELECT
                    CASE
                        WHEN summary LIKE '[process]%%' THEN 'processing'
                        WHEN summary LIKE '[ruminate]%%' THEN 'rumination'
                        WHEN summary LIKE '[solo_work]%%' THEN 'solo-work'
                        WHEN summary LIKE '[archaeologize]%%' THEN 'archaeology'
                        ELSE 'unknown'
                    END as phase,
                    COUNT(*) as sessions,
                    COALESCE(SUM(EXTRACT(EPOCH FROM (ended_at - started_at))), 0) as total_seconds,
                    COALESCE(AVG(EXTRACT(EPOCH FROM (ended_at - started_at))), 0) as avg_seconds
                FROM dream_log
                WHERE ended_at >= %s AND interrupted = FALSE
                GROUP BY phase ORDER BY sessions DESC
            """, (since,))
            dream_phases = []
            for r in cur.fetchall():
                dream_phases.append({
                    "name": r['phase'], "sessions": r['sessions'],
                    "totalSec": round(float(r['total_seconds'])),
                    "avgSec": round(float(r['avg_seconds']))
                })

            # Dream operations
            cur.execute("""
                SELECT nodes_created, edges_created, edges_reinforced
                FROM dream_log WHERE ended_at >= %s AND interrupted = FALSE
            """, (since,))
            total_nc = total_ec = total_er = 0
            for d in cur.fetchall():
                for field, key in [('nodes_created', 'nc'), ('edges_created', 'ec'), ('edges_reinforced', 'er')]:
                    val = d[field]
                    if isinstance(val, str):
                        try: val = json.loads(val)
                        except: val = []
                    elif val is None:
                        val = []
                    if key == 'nc': total_nc += len(val)
                    elif key == 'ec': total_ec += len(val)
                    else: total_er += len(val)

            # Activity
            cur.execute("""
                SELECT type, COUNT(*) as count FROM activity
                WHERE timestamp >= %s GROUP BY type ORDER BY count DESC
            """, (since,))
            interactions = [{"label": r['type'], "count": r['count']} for r in cur.fetchall()]

            # Daily timeline
            cur.execute("""
                SELECT DATE(timestamp) as day, type, COUNT(*) as count
                FROM activity WHERE timestamp >= %s
                GROUP BY DATE(timestamp), type ORDER BY day
            """, (since,))
            day_map = {}
            for r in cur.fetchall():
                d = str(r['day'])
                if d not in day_map: day_map[d] = {}
                day_map[d][r['type']] = r['count']
            daily = []
            for d in sorted(day_map.keys()):
                dm = day_map[d]
                daily.append({
                    "date": d[5:],  # MM-DD
                    "recalls": dm.get('recall', 0),
                    "remembers": dm.get('remember', 0),
                    "dreams": dm.get('dream', 0),
                    "ruminations": dm.get('rumination', 0),
                    "other": sum(v for k, v in dm.items() if k not in ('recall', 'remember', 'dream', 'rumination'))
                })

            # Pinned nodes
            cur.execute("""
                SELECT id, content, decay_state, last_accessed, metadata,
                    (SELECT COUNT(*) FROM edges WHERE source_id = n.id OR target_id = n.id) as edge_count
                FROM nodes n WHERE pinned = TRUE
                ORDER BY last_accessed DESC NULLS LAST
            """)
            pinned_nodes = []
            for n in cur.fetchall():
                meta = n.get('metadata') or {}
                if isinstance(meta, str):
                    try: meta = json.loads(meta)
                    except: meta = {}
                la = str(n['last_accessed'])[:10] if n['last_accessed'] else 'never'
                pinned_nodes.append({
                    "id": n['id'], "decay": round(float(n['decay_state']), 2),
                    "edges": n['edge_count'], "lastActive": la,
                    "status": meta.get('status', '')
                })

            # Most connected
            cur.execute("""
                SELECT n.id, n.type, n.decay_state, n.memory_layer,
                    COUNT(DISTINCT e.id) as edge_count
                FROM nodes n
                LEFT JOIN edges e ON e.source_id = n.id OR e.target_id = n.id
                GROUP BY n.id, n.type, n.decay_state, n.memory_layer
                ORDER BY edge_count DESC LIMIT 10
            """)
            connected = [{
                "name": n['id'], "type": n['type'],
                "edges": n['edge_count'], "decay": round(float(n['decay_state']), 2),
                "layer": n['memory_layer']
            } for n in cur.fetchall()]

            # At-risk
            cur.execute("""
                SELECT id, type, content, decay_state
                FROM nodes WHERE memory_layer = 'ltm' AND pinned = FALSE
                ORDER BY decay_state ASC LIMIT 10
            """)
            at_risk = [{
                "name": n['id'], "decay": round(float(n['decay_state']), 3),
                "desc": n['content'][:80] if n['content'] else ''
            } for n in cur.fetchall()]

            # Cost
            cur.execute("""
                SELECT COUNT(*) as sessions,
                    COALESCE(SUM(total_cost_usd), 0) as cost,
                    COALESCE(SUM(input_tokens), 0) as input_tok,
                    COALESCE(SUM(output_tokens), 0) as output_tok
                FROM diagnostics WHERE timestamp >= %s
            """, (since,))
            cost_row = cur.fetchone()

            # All-time cost
            cur.execute("SELECT COALESCE(SUM(total_cost_usd), 0) as total FROM diagnostics")
            all_time_cost = float(cur.fetchone()['total'])

    finally:
        put_conn(conn)

    return {
        "generated": now.isoformat(),
        "period": {"start": since[:10], "end": now.strftime('%Y-%m-%d'), "days": days},
        "graph": {
            "total": total, "ltm": ltm, "sltm": sltm, "pinned": pinned,
            "edges": edges, "inbox": inbox, "avgDecay": round(avg_decay, 2)
        },
        "heat": [
            {"label": "Hot (≥0.85)", "emoji": "☀️", "count": int(heat['hot'] or 0), "pct": round(int(heat['hot'] or 0) / total_ltm * 100), "color": "#f0883e"},
            {"label": "Warm (0.6–0.85)", "emoji": "🔥", "count": int(heat['warm'] or 0), "pct": round(int(heat['warm'] or 0) / total_ltm * 100), "color": "#d29922"},
            {"label": "Cool (0.3–0.6)", "emoji": "🌤️", "count": int(heat['cool'] or 0), "pct": round(int(heat['cool'] or 0) / total_ltm * 100), "color": "#58a6ff"},
            {"label": "Cold (<0.3)", "emoji": "🥶", "count": int(heat['cold'] or 0), "pct": round(int(heat['cold'] or 0) / total_ltm * 100), "color": "#8b949e"},
        ],
        "growth": {
            "nodes": nodes_created, "edges": edges_created,
            "nodeRate": round(nodes_created / max(days, 1), 1),
            "edgeRate": round(edges_created / max(days, 1), 1)
        },
        "dreams": {
            "phases": dream_phases,
            "operations": {"nodesCreated": total_nc, "edgesCreated": total_ec, "edgesReinforced": total_er}
        },
        "interactions": interactions,
        "daily": daily,
        "pinned": pinned_nodes,
        "connected": connected,
        "atRisk": at_risk,
        "cost": {
            "sessions": cost_row['sessions'],
            "periodCost": round(float(cost_row['cost']), 4),
            "allTimeCost": round(all_time_cost, 4),
            "inputTokens": int(cost_row['input_tok']),
            "outputTokens": int(cost_row['output_tok']),
            "totalTokens": int(cost_row['input_tok']) + int(cost_row['output_tok']),
            "avgCostPerSession": round(float(cost_row['cost']) / max(cost_row['sessions'], 1), 4)
        }
    }


def _render_analytics_html(markdown_report, days):
    """Wrap the markdown report in a clean HTML page with client-side rendering."""
    import html as html_mod
    escaped = html_mod.escape(markdown_report)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Somnia Analytics — {days}d</title>
<script src="https://cdn.jsdelivr.net/npm/marked/marked.min.js"></script>
<style>
  :root {{ --bg: #0d1117; --fg: #c9d1d9; --accent: #58a6ff; --surface: #161b22; --border: #30363d; --muted: #8b949e; }}
  * {{ margin: 0; padding: 0; box-sizing: border-box; }}
  body {{ background: var(--bg); color: var(--fg); font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif; line-height: 1.6; padding: 2rem; max-width: 960px; margin: 0 auto; }}
  h1 {{ color: var(--accent); margin-bottom: 0.5rem; font-size: 1.8rem; }}
  h2 {{ color: var(--accent); margin-top: 2rem; margin-bottom: 0.75rem; font-size: 1.3rem; border-bottom: 1px solid var(--border); padding-bottom: 0.3rem; }}
  table {{ border-collapse: collapse; width: 100%; margin: 0.75rem 0; font-size: 0.9rem; }}
  th, td {{ padding: 0.4rem 0.75rem; text-align: left; border: 1px solid var(--border); }}
  th {{ background: var(--surface); color: var(--accent); font-weight: 600; }}
  tr:nth-child(even) {{ background: var(--surface); }}
  code {{ font-family: 'SFMono-Regular', Consolas, monospace; font-size: 0.85em; }}
  pre {{ background: var(--surface); padding: 1rem; border-radius: 6px; overflow-x: auto; font-size: 0.85rem; white-space: pre; }}
  ul, ol {{ padding-left: 1.5rem; margin: 0.5rem 0; }}
  li {{ margin: 0.25rem 0; }}
  strong {{ color: #e6edf3; }}
  p {{ margin: 0.5rem 0; }}
  blockquote {{ border-left: 3px solid var(--accent); padding-left: 1rem; color: var(--muted); margin: 0.75rem 0; }}
  hr {{ border: none; border-top: 1px solid var(--border); margin: 1.5rem 0; }}
  em {{ color: var(--muted); }}
  .topbar {{ background: var(--surface); border-bottom: 1px solid var(--border); padding: 12px 24px; display: flex; align-items: center; gap: 16px; margin: -2rem -2rem 1.5rem -2rem; }}
  .topbar-logo {{ font-family: 'SFMono-Regular', Consolas, monospace; font-size: 16px; font-weight: 700; color: var(--accent); letter-spacing: -0.5px; text-decoration: none; }}
  .topbar-logo:hover {{ text-decoration: none; color: var(--accent); }}
  .topbar-nav {{ margin-left: auto; display: flex; gap: 4px; font-size: 13px; }}
  .topbar-link {{ color: var(--muted); text-decoration: none; padding: 6px 14px; border-radius: 8px; transition: color 0.15s, background 0.15s; }}
  .topbar-link:hover {{ color: var(--fg); text-decoration: none; background: #ffffff08; }}
  .topbar-link.active {{ color: var(--accent); background: #58a6ff15; font-weight: 500; }}
  .topbar-link.active:hover {{ color: var(--accent); background: #58a6ff20; }}
  .sub-nav {{ margin-bottom: 1.5rem; display: flex; gap: 12px; align-items: center; font-size: 0.85rem; }}
  .sub-nav a {{ color: var(--muted); text-decoration: none; padding: 4px 10px; border-radius: 6px; }}
  .sub-nav a:hover {{ color: var(--accent); background: #ffffff08; }}
  .sub-nav .label {{ color: var(--muted); font-size: 0.75rem; text-transform: uppercase; letter-spacing: 0.08em; margin-right: 4px; }}
</style>
</head>
<body>
<div class="topbar">
  <a href="/portal" class="topbar-logo">✦ somnia</a>
  <nav class="topbar-nav">
    <a href="/portal" class="topbar-link">Portal</a>
    <a href="/dashboard" class="topbar-link active">Dashboard</a>
  </nav>
</div>
<div class="sub-nav">
  <span class="label">Analytics</span>
  <a href="/analytics?format=html&days=7">7d</a>
  <a href="/analytics?format=html&days=14">14d</a>
  <a href="/analytics?format=html&days=30">30d</a>
  <a href="/analytics?days={days}">raw markdown</a>
  <a href="/status">status</a>
</div>
<div id="content"></div>
<script>
const md = {escaped!r};
document.getElementById('content').innerHTML = marked.parse(md);
</script>
</body>
</html>"""


# ============================================================================
# AGENT API — endpoints for Quies agent self-service via MCP
# ============================================================================

@app.route("/inbox/grouped", methods=["GET"])
def inbox_grouped():
    """Return inbox items grouped by conversation cluster.

    Query params:
        limit:  max items to return (default 50)
    """
    limit = request.args.get("limit", 50, type=int)
    items = get_inbox_items(batch_size=limit)
    clusters = cluster_stm_by_conversation(items)
    return jsonify({
        "total_items": len(items),
        "clusters": clusters
    })


@app.route("/graph/context", methods=["POST"])
def graph_context():
    """Return a subgraph neighborhood around seed nodes.

    JSON body:
        node_ids:  list of seed node IDs to expand from
        depth:     expansion depth (default 2, max 3)
        limit:     max nodes returned (default 50, max 100)
        include_edges: whether to include edges (default true)
    """
    data = request.get_json(force=True) or {}
    node_ids = data.get("node_ids", [])
    depth = min(data.get("depth", 2), 3)
    limit = min(data.get("limit", 50), 100)
    include_edges = data.get("include_edges", True)

    if not node_ids:
        return jsonify({"error": "node_ids required"}), 400

    # BFS expansion from seed nodes
    visited = set()
    frontier = set(node_ids)

    for _ in range(depth):
        if not frontier:
            break
        placeholders = ','.join(['%s'] * len(frontier))
        # Get edges from frontier
        rows = execute(
            f"SELECT source_id, target_id FROM edges "
            f"WHERE source_id IN ({placeholders}) OR target_id IN ({placeholders})",
            list(frontier) + list(frontier), fetch='all') or []
        visited.update(frontier)
        next_frontier = set()
        for row in rows:
            if row['source_id'] not in visited:
                next_frontier.add(row['source_id'])
            if row['target_id'] not in visited:
                next_frontier.add(row['target_id'])
        frontier = next_frontier

    all_ids = visited | frontier
    if not all_ids:
        return jsonify({"nodes": [], "edges": []})

    # Fetch nodes (capped)
    id_list = list(all_ids)[:limit]
    placeholders = ','.join(['%s'] * len(id_list))
    node_rows = execute(
        f"SELECT id, type, content, decay_state, pinned, epistemic_status, "
        f"memory_layer, metadata, last_accessed "
        f"FROM nodes WHERE id IN ({placeholders})",
        id_list, fetch='all') or []
    nodes = _serialize_rows(node_rows)

    edges = []
    if include_edges and id_list:
        edge_rows = execute(
            f"SELECT id, source_id, target_id, type, weight "
            f"FROM edges WHERE source_id IN ({placeholders}) "
            f"AND target_id IN ({placeholders})",
            id_list + id_list, fetch='all') or []
        edges = _serialize_rows(edge_rows)

    return jsonify({"nodes": nodes, "edges": edges})


@app.route("/sltm/sample", methods=["GET"])
def sltm_sample():
    """Sample SLTM/faded nodes for archaeology triage.

    Query params:
        limit:     max nodes to return (default 20, max 50)
        sort_by:   "edge_count" | "decay" | "age" (default "edge_count")
        max_decay: only nodes below this decay (default 0.15)
    """
    limit = min(request.args.get("limit", 20, type=int), 50)
    sort_by = request.args.get("sort_by", "edge_count")
    max_decay = request.args.get("max_decay", 0.15, type=float)

    sort_clause = {
        "edge_count": "edge_count DESC",
        "decay": "n.decay_state ASC",
        "age": "n.last_accessed ASC NULLS FIRST"
    }.get(sort_by, "edge_count DESC")

    rows = execute(f"""
        SELECT n.id, n.type, n.content, n.decay_state, n.memory_layer,
               n.epistemic_status, n.last_accessed, n.metadata,
               COUNT(e.id) as edge_count
        FROM nodes n
        LEFT JOIN edges e ON (e.source_id = n.id OR e.target_id = n.id)
        WHERE n.decay_state < %s
          AND n.pinned = FALSE
        GROUP BY n.id
        ORDER BY {sort_clause}
        LIMIT %s
    """, (max_decay, limit), fetch='all') or []

    nodes = []
    for row in rows:
        node = _serialize_row(row)
        # Add connected node summaries for context
        connected = execute("""
            SELECT DISTINCT n2.id, n2.type, LEFT(n2.content, 80) as summary
            FROM edges e
            JOIN nodes n2 ON (n2.id = CASE WHEN e.source_id = %s THEN e.target_id ELSE e.source_id END)
            WHERE e.source_id = %s OR e.target_id = %s
            LIMIT 5
        """, (row['id'], row['id'], row['id']), fetch='all') or []
        node['connected_nodes'] = _serialize_rows(connected)
        nodes.append(node)

    return jsonify({"count": len(nodes), "nodes": nodes})


@app.route("/apply_operations", methods=["POST"])
def apply_operations_endpoint():
    """Apply graph operations via the gated write interface.

    JSON body:
        operations: list of operation dicts (same format as dream output)
        dream_id:   optional dream ID for diagnostics linkage

    Operations supported:
        create_node, create_edge, reinforce_edge, mark_processed,
        update_node (blocked on pinned), adjust_decay,
        append_dream_note, suggest_pin, suggest_prune_edge
    """
    data = request.get_json(force=True) or {}
    operations = data.get("operations", [])
    dream_id = data.get("dream_id")

    if not operations:
        return jsonify({"error": "No operations provided"}), 400

    try:
        results = apply_dream_operations({"operations": operations})
        if dream_id:
            _accumulate_dream_ops(dream_id, results)
            log_event('info', 'agent-ops',
                      f'Agent applied {len(operations)} operations',
                      {'dream_id': dream_id, 'results': results},
                      dream_id=dream_id)
        return jsonify({"ok": True, "results": results})
    except Exception as e:
        logger.error(f"apply_operations error: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/logs", methods=["GET"])
def system_logs():
    """Query the system event log with optional filters."""
    limit = min(request.args.get("limit", 50, type=int), 200)
    level = request.args.get("level")  # error, warning, info
    source = request.args.get("source")  # scheduler, dream, rumination, etc.
    since = request.args.get("since")  # ISO datetime
    dream_id = request.args.get("dream_id")

    query = "SELECT * FROM system_log WHERE 1=1"
    params = []

    if level:
        query += " AND level = %s"
        params.append(level)
    if source:
        query += " AND source = %s"
        params.append(source)
    if since:
        query += " AND timestamp >= %s"
        params.append(since)
    if dream_id:
        query += " AND dream_id = %s"
        params.append(dream_id)

    query += " ORDER BY timestamp DESC LIMIT %s"
    params.append(limit)

    rows = execute(query, tuple(params), fetch='all') or []
    logs = _serialize_rows(rows)

    # Summary counts for the same filter window
    count_query = "SELECT level, COUNT(*) as count FROM system_log WHERE 1=1"
    count_params = []
    if since:
        count_query += " AND timestamp >= %s"
        count_params.append(since)
    count_query += " GROUP BY level"
    count_rows = execute(count_query, tuple(count_params), fetch='all') or []
    counts = {r['level']: r['count'] for r in count_rows}

    return jsonify({
        "count": len(logs),
        "summary": counts,
        "logs": logs
    })


# ============================================================================
# PORTAL LIVE DATA ENDPOINTS
#
# Portal reads these on every page load so its landing stays fresh without
# waiting for a dream cycle to rewrite portal-manifest.json. The manifest
# file is still written by _refresh_portal_manifest after every dream as an
# emergency fallback cache. Shape parity with that manifest is intentional:
# if Quies is down, Portal's fallback to the cached file JustWorks™.
# ============================================================================

@app.route("/portal/nodes", methods=["GET"])
def portal_nodes():
    """Live pinned-node list for the Portal landing page."""
    try:
        nodes = _build_portal_nodes()
        return jsonify({"nodes": nodes, "count": len(nodes)})
    except Exception as e:
        logger.warning(f"/portal/nodes failed: {e}")
        return jsonify({"error": str(e), "nodes": []}), 500


@app.route("/portal/health", methods=["GET"])
def portal_health():
    """Live graph + budget health for the Portal landing page."""
    try:
        return jsonify({"health": _build_portal_health()})
    except Exception as e:
        logger.warning(f"/portal/health failed: {e}")
        return jsonify({"error": str(e), "health": {}}), 500


@app.route("/portal/solo_work", methods=["GET"])
def portal_solo_work():
    """Recent solo-work findings, newest first. Optional ?limit=N&days=M."""
    limit = request.args.get("limit", type=int)
    days = request.args.get("days", 14, type=int)
    try:
        entries = _build_portal_solo_work(limit=limit, days=days)
        return jsonify({"solo_work": entries, "count": len(entries)})
    except Exception as e:
        logger.warning(f"/portal/solo_work failed: {e}")
        return jsonify({"error": str(e), "solo_work": []}), 500


@app.route("/portal/bundle", methods=["GET"])
def portal_bundle():
    """
    One-shot fetch of everything the Portal landing page needs.

    Single round-trip replaces three separate calls. Returned shape matches
    portal-manifest.json's top-level keys so Portal can use the same render
    path whether this is live or a fallback-cache read.
    """
    from datetime import timezone as _tz
    try:
        return jsonify({
            "schema_version": "1.0",
            "generated_at": datetime.now(_tz.utc).isoformat(),
            "generated_by": "quies/live",
            "pinned_nodes": _build_portal_nodes(),
            "somnia_health": _build_portal_health(),
            "solo_work": _build_portal_solo_work(limit=20),
            "recent_dreams": _build_portal_dreams(limit=10),
        })
    except Exception as e:
        logger.warning(f"/portal/bundle failed: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/admin/sticky-notes/purge-harvest-cruft", methods=["POST"])
def admin_purge_harvest_cruft():
    """One-shot maintenance endpoint: scrub fossil content from sticky-notes.md
    left behind by the Claude.ai session-key harvester removed in commit 6dc99bc
    (April 2026). Idempotent — safe to call repeatedly. See sticky_notes.py
    purge_deprecated_harvest_flags() for details on what gets removed."""
    try:
        from sticky_notes import purge_deprecated_harvest_flags
    except Exception as e:
        return jsonify({"error": f"import failed: {e}"}), 500
    result = purge_deprecated_harvest_flags()
    status = 500 if 'error' in result else 200
    return jsonify(result), status


@app.route("/search", methods=["GET"])
def search_nodes():
    """Full-text search across STM, LTM and (when LTM is thin) SLTM.

    Ranking (REVIEW.md H-6): terms are AND-joined first; only when that is
    thin does an OR pass run, and OR hits must clear search.min_rank_fallback.
    Tokens shorter than search.min_token_length are dropped. Layer failures
    are reported in the "errors" field instead of being swallowed."""
    query = request.args.get("q")
    if not query:
        return jsonify({"error": "Query parameter 'q' required"}), 400
    # Ensure URL-encoded + signs are treated as spaces (some proxies
    # pass them through literally, which to_tsquery interprets as the
    # <-> FOLLOWED BY operator — producing phrase searches instead of
    # keyword searches)
    query = query.replace('+', ' ')
    limit = request.args.get("limit", 20, type=int)

    # Tokenise: alphanumeric runs only (no tsquery syntax can leak through),
    # drop very short tokens such as the "x" in "Xbox Series X" that used to
    # match hundreds of unrelated nodes.
    min_len = cfg('search.min_token_length')
    tokens = [w for w in re.split(r'[^0-9A-Za-z]+', query) if len(w) >= min_len]
    if not tokens:
        return jsonify({"query": query, "count": 0, "stm_count": 0, "ltm_count": 0,
                        "sltm_count": 0, "nodes": [], "errors": [],
                        "note": "no searchable tokens"})
    and_query = ' & '.join(tokens)
    or_query = ' | '.join(tokens)
    min_rank = cfg('search.min_rank_fallback')
    errors = []

    def _layer(table, layer_label, where_extra, params_extra):
        """AND-first search of one layer. If that is thin and the query has
        several terms, fall back to OR but keep only hits above the rank floor."""
        found, seen = [], set()

        def _run(tsq, floor):
            rows = execute(f"""
                SELECT *, %s AS memory_layer_result,
                       ts_rank(search_vector, to_tsquery('english', %s)) AS rank
                FROM {table}
                WHERE search_vector @@ to_tsquery('english', %s) {where_extra}
                ORDER BY rank DESC LIMIT %s
            """, (layer_label, tsq, tsq, *params_extra, limit), fetch='all') or []
            for r in _serialize_rows(rows):
                if r.get('id') in seen:
                    continue
                if floor is not None and float(r.get('rank') or 0) < floor:
                    continue
                seen.add(r.get('id'))
                found.append(r)

        _run(and_query, None)
        if len(found) < limit and len(tokens) > 1:
            _run(or_query, min_rank)
        return found[:limit]

    def _safe(label, *args):
        try:
            return _layer(*args)
        except Exception as e:
            errors.append(f"{label}: {e}")
            logger.warning(f"{label} search failed: {e}")
            log_event('warning', 'search', f'{label} search failed: {e}', {'query': query[:200]})
            return []

    ltm_nodes = _safe('LTM', 'nodes', 'ltm', "AND memory_layer = %s", ('ltm',))
    # If LTM results are sparse, dip into SLTM for faded memories
    sltm_nodes = _safe('SLTM', 'nodes', 'sltm', "AND memory_layer = %s", ('sltm',)) \
        if len(ltm_nodes) < 3 else []
    stm_nodes = _safe('STM', 'stm_nodes', 'stm', "", ())

    all_nodes = stm_nodes + ltm_nodes + sltm_nodes

    # Heat map: warm up nodes that were recalled (promotes SLTM to LTM too).
    # Only relevant hits reach this point now, so irrelevant nodes are no
    # longer warmed by every recall.
    recalled_ids = [n.get('id') for n in ltm_nodes + sltm_nodes if n.get('id')]
    if recalled_ids:
        warm_nodes(recalled_ids, delta=0.02)

    return jsonify({
        "query": query,
        "count": len(all_nodes),
        "stm_count": len(stm_nodes),
        "ltm_count": len(ltm_nodes),
        "sltm_count": len(sltm_nodes),
        "nodes": all_nodes,
        "errors": errors,
    })



# ============================================================================
# WORKSPACE ROUTING (stored procedure)
# ============================================================================

@app.route("/route", methods=["GET"])
def route_workspace():
    """Graph-native workspace routing.

    Takes a user message, matches against trigger keywords on workspace
    nodes, returns ranked candidates with confidence scores. This is a
    'stored procedure' — intelligence lives here, not in the graph structure.

    Query params:
        message: The user's message to route
        limit: Max candidates to return (default 3)
    """
    message = request.args.get("message", "").strip()
    if not message:
        return jsonify({"error": "message parameter required"}), 400
    limit = request.args.get("limit", 3, type=int)

    # Normalise the message for matching
    msg_lower = message.lower()
    # Split into words for individual token matching
    msg_words = set(re.findall(r'[a-z0-9]+(?:[-][a-z0-9]+)*', msg_lower))

    # Fetch all workspace nodes with their triggers and edge counts
    try:
        rows = execute("""
            SELECT n.id, n.content,
                   n.metadata->>'workspace' as workspace,
                   n.metadata->'triggers' as triggers_json,
                   (SELECT count(*) FROM edges
                    WHERE source_id = n.id OR target_id = n.id) as edge_count
            FROM nodes n
            WHERE n.metadata->>'node_type' = 'workspace'
              AND n.pinned = true
              AND n.metadata->>'workspace' IS NOT NULL
              AND n.metadata->'triggers' IS NOT NULL
        """, fetch='all')
    except Exception as e:
        logger.error(f"Route query failed: {e}")
        return jsonify({"error": str(e)}), 500

    candidates = []
    for row in rows:
        workspace = row['workspace']
        try:
            triggers = json.loads(row['triggers_json']) if isinstance(row['triggers_json'], str) else row['triggers_json']
        except (json.JSONDecodeError, TypeError):
            triggers = []

        if not triggers:
            continue

        # Score: count how many triggers match
        # A trigger matches if it appears as a substring in the message
        # or if all words in a multi-word trigger appear in the message words
        matches = []
        for trigger in triggers:
            trigger_lower = trigger.lower()
            trigger_words = set(trigger_lower.split())

            # Exact substring match (handles multi-word triggers like "bite club")
            if trigger_lower in msg_lower:
                matches.append(trigger)
            # Word-level match (handles cases where trigger words appear but not contiguously)
            elif trigger_words and trigger_words.issubset(msg_words):
                matches.append(trigger)

        if not matches:
            continue

        # Confidence scoring:
        #   Base: ratio of matched triggers to message words (how much of
        #         the message is explained by this workspace)
        #   Boost: longer trigger matches score higher (more specific)
        #   Edge density is NOT used for scoring (per design decision)
        #     but is returned for informational purposes.

        # Longest match length as a specificity signal
        longest_match = max(len(m.split()) for m in matches)
        # Coverage: what fraction of message words are covered by trigger matches
        covered_words = set()
        for m in matches:
            covered_words.update(m.lower().split())
        coverage = len(covered_words & msg_words) / max(len(msg_words), 1)

        # Score: match count + specificity bonus + coverage
        score = (
            len(matches) * 0.3 +          # more matches = better
            longest_match * 0.3 +          # longer trigger = more specific
            coverage * 0.4                 # higher coverage = more confident
        )

        # Normalise to 0-1 range (soft cap)
        confidence = min(score / 2.0, 1.0)

        candidates.append({
            "workspace": workspace,
            "confidence": round(confidence, 3),
            "matched_triggers": matches,
            "edge_count": row['edge_count'],
            "reason": f"Matched {len(matches)} trigger(s): {', '.join(matches[:3])}"
                      + (f" (+{len(matches)-3} more)" if len(matches) > 3 else "")
        })

    # Sort by confidence descending
    candidates.sort(key=lambda c: c['confidence'], reverse=True)

    return jsonify({
        "message": message,
        "candidates": candidates[:limit],
        "total_matches": len(candidates),
    })


# ============================================================================
# DASHBOARD
# ============================================================================

@app.route("/dashboard")
def dashboard():
    """Live Somnia dashboard — graph health, memory, dreams, budget."""
    import psycopg2.extras
    from datetime import timezone

    now = datetime.now(timezone.utc)
    since_7d = (now - timedelta(days=7)).isoformat()

    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            # ── Graph snapshot ──
            cur.execute("SELECT COUNT(*) as c FROM nodes WHERE memory_layer='ltm'")
            ltm = cur.fetchone()['c']
            cur.execute("SELECT COUNT(*) as c FROM nodes WHERE memory_layer='sltm'")
            sltm = cur.fetchone()['c']
            cur.execute("SELECT COUNT(*) as c FROM nodes WHERE pinned=TRUE")
            pinned_count = cur.fetchone()['c']
            cur.execute("SELECT COUNT(*) as c FROM edges")
            edges = cur.fetchone()['c']
            cur.execute("SELECT COUNT(*) as c FROM stm_nodes")
            inbox = cur.fetchone()['c']
            cur.execute("SELECT COALESCE(AVG(decay_state),0) as a FROM nodes WHERE memory_layer='ltm'")
            avg_decay = round(float(cur.fetchone()['a']), 3)

            # ── Heat map ──
            cur.execute("""
                SELECT
                  SUM(CASE WHEN decay_state>=0.85 THEN 1 ELSE 0 END) as hot,
                  SUM(CASE WHEN decay_state>=0.6  AND decay_state<0.85 THEN 1 ELSE 0 END) as warm,
                  SUM(CASE WHEN decay_state>=0.3  AND decay_state<0.6  THEN 1 ELSE 0 END) as cool,
                  SUM(CASE WHEN decay_state<0.3   THEN 1 ELSE 0 END) as cold
                FROM nodes WHERE memory_layer='ltm'
            """)
            heat = cur.fetchone()
            heat = {k: int(v or 0) for k, v in heat.items()}
            total_ltm = max(ltm, 1)

            # ── Pinned nodes ──
            cur.execute("""
                SELECT id, content, decay_state, last_accessed,
                       metadata->>'status' as status,
                       (SELECT COUNT(*) FROM edges WHERE source_id=id OR target_id=id) as edge_count
                FROM nodes WHERE pinned=TRUE ORDER BY last_accessed DESC NULLS LAST
            """)
            pinned_nodes = [dict(r) for r in cur.fetchall()]

            # ── 7d growth ──
            cur.execute("SELECT COUNT(*) as c FROM nodes WHERE created_at>=%s", (since_7d,))
            nodes_7d = cur.fetchone()['c']
            cur.execute("SELECT COUNT(*) as c FROM edges WHERE created_at>=%s", (since_7d,))
            edges_7d = cur.fetchone()['c']

            # ── Dream activity 7d ──
            cur.execute("""
                SELECT
                  CASE
                    WHEN summary LIKE '[process]%%' THEN 'process'
                    WHEN summary LIKE '[ruminate]%%' THEN 'ruminate'
                    WHEN summary LIKE '[solo_work]%%' THEN 'solo_work'
                    ELSE 'other'
                  END as phase,
                  COUNT(*) as n,
                  COALESCE(SUM(EXTRACT(EPOCH FROM (ended_at-started_at))),0) as secs
                FROM dream_log
                WHERE ended_at>=%s AND interrupted=FALSE
                GROUP BY phase ORDER BY n DESC
            """, (since_7d,))
            dreams_7d = [dict(r) for r in cur.fetchall()]

            # ── Daily timeline 7d ──
            cur.execute("""
                SELECT DATE(timestamp) as day,
                  SUM(CASE WHEN type='remember' THEN 1 ELSE 0 END) as remembers,
                  SUM(CASE WHEN type='recall' THEN 1 ELSE 0 END) as recalls,
                  SUM(CASE WHEN type IN ('dream','rumination','solo_work') THEN 1 ELSE 0 END) as autonomous
                FROM activity WHERE timestamp>=%s
                GROUP BY day ORDER BY day ASC
            """, (since_7d,))
            timeline = [dict(r) for r in cur.fetchall()]

            # ── At-risk nodes (LTM, low decay) ──
            cur.execute("""
                SELECT id, content, decay_state, last_accessed
                FROM nodes WHERE memory_layer='ltm' AND decay_state < 0.25
                ORDER BY decay_state ASC LIMIT 5
            """)
            at_risk = [dict(r) for r in cur.fetchall()]

            # ── STM inbox preview ──
            cur.execute("SELECT id, content, captured_at FROM stm_nodes ORDER BY captured_at DESC LIMIT 5")
            inbox_items = [dict(r) for r in cur.fetchall()]

    finally:
        put_conn(conn)

    # ── Session nudges ──
    try:
        session_resp = session_dashboard()
        nudges = json.loads(session_resp.get_data(as_text=True)).get('nudges', [])
    except Exception:
        nudges = []

    # ── Budget ──
    usage = get_daily_usage()
    limits = cfg_section('limits')
    daily_cost = usage['cost_estimate_usd']
    max_minutes = limits.get('max_agent_minutes_per_day') or 0
    max_tokens = limits.get('max_tokens_per_day') or 0
    budget_pct = min(int(usage['agent_minutes'] / max(max_minutes, 0.0001) * 100), 100) if max_minutes else 0
    budget_color = '#3fb950' if budget_pct < 60 else '#d29922' if budget_pct < 85 else '#f85149'
    cycles_str = ", ".join(f"{k} {v}" for k, v in sorted(usage['cycles'].items())) or "none yet"

    # ── Helpers ──
    def pct(n): return round(n / total_ltm * 100)
    def bar(n, color):
        w = pct(n)
        return f'<div class="bar-fill" style="width:{w}%;background:{color}" title="{n} nodes ({w}%)"></div>'
    def decay_bar(d):
        c = '#3fb950' if d >= 0.85 else '#58a6ff' if d >= 0.6 else '#d29922' if d >= 0.3 else '#f85149'
        return f'<div class="decay-track"><div class="decay-fill" style="width:{int(d*100)}%;background:{c}"></div></div>'
    def fmt_date(val):
        if not val: return '<span class="muted">never</span>'
        s = str(val)[:10]
        try:
            from datetime import date
            delta = (date.today() - date.fromisoformat(s)).days
            flag = f' <span class="muted">⚠ {delta}d ago</span>' if delta > 7 else ''
        except Exception:
            flag = ''
        return s + flag
    def trunc(s, n=80):
        s = str(s or '')
        return (s[:n] + '…') if len(s) > n else s

    phase_icons = {'process': '🌙', 'ruminate': '🤔', 'solo_work': '🔭', 'other': '💭'}
    dream_rows = ''.join(
        f'<tr><td>{phase_icons.get(d["phase"],"💭")} {d["phase"]}</td>'
        f'<td>{d["n"]}</td><td>{round(float(d["secs"])/60,1)}m</td></tr>'
        for d in dreams_7d
    ) or '<tr><td colspan="3" class="muted">No dreams recorded</td></tr>'

    pinned_rows = ''.join(
        f'<tr><td class="node-id">{n["id"]}</td>'
        f'<td style="display:flex;align-items:center;gap:6px">{decay_bar(float(n["decay_state"] or 0))}'
        f'<span class="muted" style="font-size:0.8em">{float(n["decay_state"] or 0):.2f}</span></td>'
        f'<td>{int(n["edge_count"])}</td><td>{fmt_date(n["last_accessed"])}</td>'
        f'<td class="muted">{n["status"] or ""}</td></tr>'
        for n in pinned_nodes
    ) or '<tr><td colspan="5" class="muted">No pinned nodes</td></tr>'

    risk_rows = ''.join(
        f'<tr><td class="node-id">{n["id"]}</td>'
        f'<td style="color:#f85149">{float(n["decay_state"] or 0):.3f}</td>'
        f'<td class="muted">{trunc(n["content"], 70)}</td></tr>'
        for n in at_risk
    ) or '<tr><td colspan="3" class="muted">None at risk</td></tr>'

    inbox_rows = ''.join(
        f'<tr><td class="muted" style="font-size:0.8em;white-space:nowrap">{str(i.get("created_at",""))[:16]}</td>'
        f'<td>{trunc(i["content"], 90)}</td></tr>'
        for i in inbox_items
    ) or '<tr><td colspan="2" class="muted">Inbox empty</td></tr>'

    nudge_html = ''.join(
        f'<div class="nudge"><span class="nudge-id">{nd.get("id","")}</span> {trunc(nd.get("note",""), 120)}</div>'
        for nd in nudges[:6]
    ) or '<span class="muted">No nudges pending</span>'

    tl_labels = json.dumps([str(r['day']) for r in timeline])
    tl_rem    = json.dumps([int(r['remembers']) for r in timeline])
    tl_rec    = json.dumps([int(r['recalls']) for r in timeline])
    tl_auto   = json.dumps([int(r['autonomous']) for r in timeline])
    generated = now.strftime('%Y-%m-%d %H:%M UTC')

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="120">
<title>Somnia Dashboard</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4/dist/chart.umd.min.js"></script>
<style>
  :root{{--bg:#0d1117;--fg:#c9d1d9;--surface:#161b22;--surface2:#21262d;--border:#30363d;--accent:#58a6ff;--muted:#8b949e;--green:#3fb950;--yellow:#d29922;--red:#f85149;--purple:#bc8cff}}
  *{{margin:0;padding:0;box-sizing:border-box}}
  body{{background:var(--bg);color:var(--fg);font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif;font-size:14px;line-height:1.5}}
  header{{background:var(--surface);border-bottom:1px solid var(--border);padding:0.75rem 1.5rem;display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:0.5rem}}
  header h1{{font-size:1.1rem;color:var(--accent);letter-spacing:0.02em}}
  .meta{{color:var(--muted);font-size:0.8rem}}
  nav a{{color:var(--muted);text-decoration:none;margin-left:1rem;font-size:0.85rem}}
  nav a:hover{{color:var(--accent)}}
  .topbar{{background:var(--surface);border-bottom:1px solid var(--border);padding:12px 24px;display:flex;align-items:center;gap:16px;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',system-ui,sans-serif}}
  .topbar-logo{{font-family:'SFMono-Regular',Consolas,monospace;font-size:16px;font-weight:700;color:var(--accent);letter-spacing:-0.5px;text-decoration:none}}
  .topbar-logo:hover{{text-decoration:none;color:var(--accent)}}
  .topbar-nav{{margin-left:auto;display:flex;gap:4px;font-size:13px}}
  .topbar-link{{color:var(--muted);text-decoration:none;padding:6px 14px;border-radius:8px;transition:color 0.15s,background 0.15s}}
  .topbar-link:hover{{color:var(--fg);text-decoration:none;background:#ffffff08}}
  .topbar-link.active{{color:var(--accent);background:#58a6ff15;font-weight:500}}
  .topbar-link.active:hover{{color:var(--accent);background:#58a6ff20}}
  .meta-strip{{padding:0.5rem 1.5rem;background:var(--surface);border-bottom:1px solid var(--border);display:flex;justify-content:space-between;align-items:center;font-size:0.8rem;color:var(--muted)}}
  .meta-strip a{{color:var(--muted);text-decoration:none;margin-left:1rem;font-size:0.8rem}}
  .meta-strip a:hover{{color:var(--accent)}}
  .grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:1rem;padding:1rem 1.5rem}}
  .grid-wide{{grid-column:1/-1}}
  .card{{background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:1rem}}
  .card-title{{font-size:0.7rem;text-transform:uppercase;letter-spacing:0.08em;color:var(--muted);margin-bottom:0.75rem}}
  .stat-row{{display:flex;gap:1.5rem;flex-wrap:wrap}}
  .stat{{text-align:center}}
  .stat .num{{font-size:2rem;font-weight:700;line-height:1}}
  .stat .lbl{{font-size:0.75rem;color:var(--muted);margin-top:0.2rem}}
  .heat-row{{display:flex;align-items:center;gap:0.5rem;margin:0.3rem 0;font-size:0.85rem}}
  .heat-row .label{{width:130px;flex-shrink:0}}
  .heat-row .count{{width:2.5rem;text-align:right;color:var(--muted)}}
  .heat-track{{flex:1;background:var(--surface2);border-radius:3px;height:14px;overflow:hidden}}
  .bar-fill{{height:100%;border-radius:3px}}
  .decay-track{{background:var(--surface2);border-radius:3px;height:8px;overflow:hidden;width:80px;flex-shrink:0}}
  .decay-fill{{height:100%;border-radius:3px}}
  table{{width:100%;border-collapse:collapse;font-size:0.85rem}}
  th{{color:var(--muted);text-align:left;font-weight:500;padding:0.3rem 0.5rem;border-bottom:1px solid var(--border);font-size:0.72rem;text-transform:uppercase;letter-spacing:0.05em}}
  td{{padding:0.35rem 0.5rem;border-bottom:1px solid var(--border);vertical-align:middle}}
  tr:last-child td{{border-bottom:none}}
  .node-id{{font-family:'SFMono-Regular',Consolas,monospace;font-size:0.8rem;color:var(--accent)}}
  .muted{{color:var(--muted)}}
  .budget-track{{background:var(--surface2);border-radius:4px;height:14px;overflow:hidden;margin-top:0.4rem}}
  .budget-fill{{height:100%;border-radius:4px}}
  canvas{{max-height:200px}}
  .nudge{{background:var(--surface2);border-left:3px solid var(--purple);border-radius:4px;padding:0.5rem 0.75rem;margin:0.4rem 0;font-size:0.85rem}}
  .nudge-id{{color:var(--accent);font-family:monospace;font-size:0.8rem;margin-right:0.4rem}}
</style>
</head>
<body>
<div class="topbar">
  <a href="/portal" class="topbar-logo">✦ somnia</a>
  <nav class="topbar-nav">
    <a href="/portal" class="topbar-link">Portal</a>
    <a href="/dashboard" class="topbar-link active">Dashboard</a>
  </nav>
</div>
<div class="meta-strip">
  <span>↻ auto-refresh 120s &nbsp;·&nbsp; {generated}</span>
  <span>
    <a href="/somnia/api/analytics?format=html&days=7">Analytics 7d</a>
    <a href="/somnia/api/analytics?format=html&days=30">Analytics 30d</a>
  </span>
</div>

<div class="grid">

  <!-- Graph Stats -->
  <div class="card">
    <div class="card-title">Graph</div>
    <div class="stat-row">
      <div class="stat"><div class="num">{ltm}</div><div class="lbl">LTM Nodes</div></div>
      <div class="stat"><div class="num" style="color:var(--muted)">{sltm}</div><div class="lbl">SLTM Faded</div></div>
      <div class="stat"><div class="num">{edges}</div><div class="lbl">Edges</div></div>
      <div class="stat"><div class="num" style="color:var(--yellow)">{inbox}</div><div class="lbl">STM Inbox</div></div>
      <div class="stat"><div class="num" style="color:var(--purple)">{pinned_count}</div><div class="lbl">Pinned</div></div>
    </div>
  </div>

  <!-- Daily limits -->
  <div class="card">
    <div class="card-title">Daily Limits (UTC)</div>
    <div style="display:flex;justify-content:space-between;align-items:baseline">
      <span style="font-size:1.6rem;font-weight:700;color:{budget_color}">{usage['agent_minutes']:.0f}</span>
      <span class="muted">/ {max_minutes} agent min</span>
    </div>
    <div class="budget-track"><div class="budget-fill" style="width:{budget_pct}%;background:{budget_color}"></div></div>
    <div class="muted" style="font-size:0.78rem;margin-top:0.3rem">cycles: {cycles_str}</div>
    <div class="muted" style="font-size:0.78rem">tokens: {usage['tokens']:,} / {max_tokens:,}</div>
    <div class="muted" style="font-size:0.78rem">CLI cost estimate: ${daily_cost:.4f} (informational)</div>
  </div>

  <!-- Heat Map -->
  <div class="card">
    <div class="card-title">Memory Heat Map (LTM) &nbsp;·&nbsp; avg {avg_decay}</div>
    <div class="heat-row"><span class="label">🔥 Hot (≥0.85)</span><div class="heat-track">{bar(heat["hot"],"#3fb950")}</div><span class="count">{heat["hot"]}</span></div>
    <div class="heat-row"><span class="label">🌡 Warm (0.6–0.85)</span><div class="heat-track">{bar(heat["warm"],"#58a6ff")}</div><span class="count">{heat["warm"]}</span></div>
    <div class="heat-row"><span class="label">🌤 Cool (0.3–0.6)</span><div class="heat-track">{bar(heat["cool"],"#d29922")}</div><span class="count">{heat["cool"]}</span></div>
    <div class="heat-row"><span class="label">🥶 Cold (&lt;0.3)</span><div class="heat-track">{bar(heat["cold"],"#f85149")}</div><span class="count">{heat["cold"]}</span></div>
  </div>

  <!-- 7d Summary -->
  <div class="card">
    <div class="card-title">7-Day Growth</div>
    <div class="stat-row" style="margin-bottom:0.75rem">
      <div class="stat"><div class="num" style="color:var(--green)">{nodes_7d}</div><div class="lbl">New Nodes</div></div>
      <div class="stat"><div class="num" style="color:var(--accent)">{edges_7d}</div><div class="lbl">New Edges</div></div>
    </div>
    <div class="card-title" style="margin-top:0.5rem">Dream Phases</div>
    <table><thead><tr><th>Phase</th><th>Sessions</th><th>Time</th></tr></thead>
    <tbody>{dream_rows}</tbody></table>
  </div>

  <!-- Timeline chart -->
  <div class="card grid-wide">
    <div class="card-title">Activity Timeline — Last 7 Days</div>
    <canvas id="tlChart"></canvas>
  </div>

  <!-- Pinned Nodes -->
  <div class="card grid-wide">
    <div class="card-title">Pinned Nodes</div>
    <table><thead><tr><th>Node</th><th>Decay</th><th>Edges</th><th>Last Active</th><th>Status</th></tr></thead>
    <tbody>{pinned_rows}</tbody></table>
  </div>

  <!-- Nudges -->
  <div class="card grid-wide">
    <div class="card-title">Dream Nudges</div>
    {nudge_html}
  </div>

  <!-- STM Inbox -->
  <div class="card">
    <div class="card-title">STM Inbox (latest {min(5,inbox)} of {inbox})</div>
    <table><thead><tr><th>Time</th><th>Content</th></tr></thead>
    <tbody>{inbox_rows}</tbody></table>
  </div>

  <!-- At-Risk -->
  <div class="card">
    <div class="card-title">At-Risk LTM Nodes (decay &lt; 0.25)</div>
    <table><thead><tr><th>Node</th><th>Decay</th><th>Content</th></tr></thead>
    <tbody>{risk_rows}</tbody></table>
  </div>

</div>
<script>
new Chart(document.getElementById('tlChart').getContext('2d'), {{
  type: 'bar',
  data: {{
    labels: {tl_labels},
    datasets: [
      {{ label: 'Remembers', data: {tl_rem}, backgroundColor: '#58a6ff66', borderColor: '#58a6ff', borderWidth: 1 }},
      {{ label: 'Recalls',   data: {tl_rec}, backgroundColor: '#3fb95066', borderColor: '#3fb950', borderWidth: 1 }},
      {{ label: 'Autonomous',data: {tl_auto},backgroundColor: '#bc8cff66', borderColor: '#bc8cff', borderWidth: 1 }}
    ]
  }},
  options: {{
    responsive: true, maintainAspectRatio: true,
    plugins: {{ legend: {{ labels: {{ color: '#c9d1d9', boxWidth: 12 }} }} }},
    scales: {{
      x: {{ ticks: {{ color: '#8b949e' }}, grid: {{ color: '#30363d' }} }},
      y: {{ ticks: {{ color: '#8b949e' }}, grid: {{ color: '#30363d' }}, beginAtZero: true }}
    }}
  }}
}});
</script>
</body>
</html>"""

    return html, 200, {"Content-Type": "text/html; charset=utf-8"}


# ============================================================================
# MAIN
# ============================================================================

if __name__ == "__main__":
    debug = os.environ.get("SOMNIA_DEBUG", "false").lower() == "true"
    port = int(os.environ.get("SOMNIA_PORT", "8010"))

    print(f"Starting Somnia daemon on port {port} (debug={debug})")
    print(f"  APP_DIR: {APP_DIR}")
    print(f"  DATA_DIR: {DATA_DIR}")
    print(f"  Backend: PostgreSQL")

    # Initialize database schema
    db_init()

    # Start dream scheduler
    sched_config = cfg_section('scheduler')
    is_reloader_child = os.environ.get('WERKZEUG_RUN_MAIN') == 'true'
    should_start_scheduler = (
        sched_config.get('enabled', True) and
        (not debug or is_reloader_child)
    )

    if should_start_scheduler:
        scheduler_thread = threading.Thread(
            target=dream_scheduler, daemon=True, name="dream-scheduler"
        )
        scheduler_thread.start()
        print("  Dream scheduler: ACTIVE")
    elif not sched_config.get('enabled', True):
        print("  Dream scheduler: DISABLED")
    else:
        print("  Dream scheduler: waiting for reloader...")

    app.run(host="0.0.0.0", port=port, debug=debug)
