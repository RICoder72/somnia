"""
Fabrica — Somnia Infrastructure MCP

Container lifecycle, fleet management, and backups for the Somnia fleet.
Has docker.sock access. Filesystem and git operations live in Vigil.

Trust hierarchy: SSH → Fabrica → everything else.

Every docker invocation is an argv list (no shell), and every caller-supplied
name is validated against a strict pattern before it reaches docker
(REVIEW.md CR-1b). Fabrica holds the Docker socket, so a shell-injected
argument here is root on the host.
"""

from fastmcp import FastMCP
import json
import re
import shlex
import subprocess
from pathlib import Path
from datetime import datetime

# =============================================================================
# Config
# =============================================================================
DATA_ROOT = Path("/data")
REPOS_DIR = DATA_ROOT / "repos"
BACKUPS_DIR = DATA_ROOT / "backups"
OUTPUTS_DIR = DATA_ROOT / "outputs"
DOCKER_NETWORK = "mcp-net"

# Known Somnia services — monorepo with per-service subdirectories
SOMNIA_REPO = REPOS_DIR / "somnia"
SERVICE_PATHS = {
    "quies": SOMNIA_REPO / "quies",
    "vigil": SOMNIA_REPO / "vigil",
    "fabrica": SOMNIA_REPO / "fabrica",
}

# Fleet registry — full launch configs for container_start
FLEET_REGISTRY_PATH = DATA_ROOT / "config" / "fleet_registry.json"

# DB backup paths (for tool reporting)
DB_BACKUPS_DIR = BACKUPS_DIR / "db"
DB_BACKUP_LOG  = DB_BACKUPS_DIR / "backup.log"

# Docker object names: containers, images (with optional registry/tag), files.
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_IMAGE_RE = re.compile(r"^[a-z0-9][a-z0-9._/-]{0,127}(:[A-Za-z0-9_.-]{1,64})?$")
_RELPATH_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./-]{0,255}$")
_PORT_RE = re.compile(r"^(\d{1,5}:)?\d{1,5}(/(tcp|udp))?$")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _name(value: str, what: str = "name") -> str:
    if not isinstance(value, str) or not _NAME_RE.match(value):
        raise ValueError(f"Invalid {what}: {value!r}")
    return value


def _image(value: str) -> str:
    if not isinstance(value, str) or not _IMAGE_RE.match(value) or ".." in value:
        raise ValueError(f"Invalid image name: {value!r}")
    return value


def _relpath(value: str, what: str = "path") -> str:
    if not isinstance(value, str) or not _RELPATH_RE.match(value) or ".." in value.split("/"):
        raise ValueError(f"Invalid {what}: {value!r}")
    return value


def _volume(spec: str) -> str:
    """host:container[:opts]. Both sides absolute, no shell metacharacters."""
    if not isinstance(spec, str) or not re.match(r"^/[A-Za-z0-9_./-]+:/[A-Za-z0-9_./-]+(:(ro|rw|z|Z|ro,z|ro,Z|rw,z|rw,Z))?$", spec):
        raise ValueError(f"Invalid volume spec: {spec!r}")
    if ".." in spec.split("/"):
        raise ValueError(f"Invalid volume spec: {spec!r}")
    return spec


def _port(spec: str) -> str:
    if not isinstance(spec, str) or not _PORT_RE.match(spec):
        raise ValueError(f"Invalid port spec: {spec!r}")
    return spec


def _load_fleet_registry() -> dict:
    """Load fleet registry from JSON. Returns empty dict on failure."""
    if not FLEET_REGISTRY_PATH.exists():
        return {}
    try:
        return json.loads(FLEET_REGISTRY_PATH.read_text())
    except Exception:
        return {}


mcp = FastMCP("Fabrica")

# =============================================================================
# Helpers
# =============================================================================
def _run(argv: list[str], timeout: int = 120, cwd: str | None = None) -> tuple[bool, str]:
    """Run a command as an argv list (never a shell). Return (success, output)."""
    try:
        result = subprocess.run(
            argv, capture_output=True, text=True,
            timeout=timeout, cwd=cwd or str(DATA_ROOT),
        )
        out = result.stdout.strip()
        if result.stderr.strip():
            out += f"\n[stderr]\n{result.stderr.strip()}"
        return result.returncode == 0, out
    except subprocess.TimeoutExpired:
        return False, f"Timed out after {timeout}s"
    except Exception as e:
        return False, str(e)


def _validate_path(path: str) -> Path:
    """Resolve path within /data sandbox."""
    p = Path(path) if path.startswith("/") else DATA_ROOT / path
    resolved = p.resolve()
    if not resolved.is_relative_to(DATA_ROOT.resolve()):
        raise ValueError(f"Path outside sandbox: {path}")
    return resolved

# =============================================================================
# Health
# =============================================================================
@mcp.tool()
def ping() -> str:
    """Health check."""
    return "pong from Fabrica 🔧"

# =============================================================================
# Docker — Fleet Management
# =============================================================================
@mcp.tool()
def fleet_status() -> str:
    """Status of all Somnia containers on mcp-net, plus any legacy containers."""
    ok, out = _run(["docker", "ps", "--format", "{{.Names}}\t{{.Status}}\t{{.Ports}}"])
    if not ok:
        return f"❌ {out}"

    mcp_net_containers = set()
    ok2, net_out = _run(["docker", "network", "inspect", DOCKER_NETWORK,
                         "--format", "{{range .Containers}}{{.Name}} {{end}}"])
    if ok2:
        mcp_net_containers = set(net_out.strip().split())

    lines = ["🛰️  Somnia Fleet", "─" * 60]
    for line in sorted(l for l in out.strip().split("\n") if l):
        name = line.split("\t")[0]
        network_tag = " [mcp-net]" if name in mcp_net_containers else " [legacy]"
        lines.append(f"  {line}{network_tag}")
    return "\n".join(lines)


@mcp.tool()
def container_logs(container: str, lines: int = 50) -> str:
    """Get recent logs from any container."""
    try:
        container = _name(container, "container")
        lines = max(1, min(int(lines), 5000))
    except (ValueError, TypeError) as e:
        return f"❌ {e}"
    ok, out = _run(["docker", "logs", "--tail", str(lines), container])
    return out if ok else f"❌ {out}"


@mcp.tool()
def container_restart(container: str) -> str:
    """Restart a container without rebuilding."""
    try:
        container = _name(container, "container")
    except ValueError as e:
        return f"❌ {e}"
    # docker restart waits for the stop grace period, so allow more than the
    # default 10 s before reporting a timeout; the restart itself still happens.
    ok, out = _run(["docker", "restart", container], timeout=90)
    return f"✅ Restarted {container}" if ok else f"❌ {out}"


@mcp.tool()
def container_stop(container: str) -> str:
    """Stop and remove a container."""
    try:
        container = _name(container, "container")
    except ValueError as e:
        return f"❌ {e}"
    _run(["docker", "stop", container], timeout=60)
    ok, out = _run(["docker", "rm", container], timeout=10)
    return f"✅ Stopped {container}" if ok else f"⚠️ {out}"


@mcp.tool()
def container_rebuild(container: str, repo_path: str = "", dockerfile: str = "") -> str:
    """
    Rebuild a container: stop → build image → start.
    Uses the container's known repo path, or specify repo_path manually.
    Checks fleet_registry.json for dockerfile path and build_context.
    Returns build output. Container must be started separately with container_start.
    """
    try:
        container = _name(container, "container")
    except ValueError as e:
        return f"❌ {e}"

    # Check registry for build config
    registry = _load_fleet_registry()
    reg = registry.get(container, {})

    # Resolve repo path: explicit arg > registry > known service paths
    try:
        if repo_path:
            repo = _validate_path(repo_path)
        elif reg.get("repo_path"):
            repo = _validate_path(reg["repo_path"])
        else:
            repo = SERVICE_PATHS.get(container)
    except ValueError as e:
        return f"❌ {e}"

    if not repo or not repo.exists():
        return f"❌ Unknown container or missing repo: {container}. Provide repo_path."

    # Build context: subdirectory within repo (for monorepo layout)
    build_ctx = reg.get("build_context", "")
    if build_ctx in (".", "./"):
        build_ctx = ""
    if build_ctx:
        try:
            build_dir = (repo / _relpath(build_ctx, "build_context")).resolve()
        except ValueError as e:
            return f"❌ {e}"
        if not build_dir.is_relative_to(repo.resolve()) or not build_dir.exists():
            return f"❌ Build context not found: {build_dir}"
    else:
        build_dir = repo

    try:
        df = _relpath(dockerfile or reg.get("dockerfile", "Dockerfile"), "dockerfile")
        image_name = _image(reg.get("image", container))
    except ValueError as e:
        return f"❌ {e}"

    # Build DETACHED. Heavy images (Forge: GIS/GDAL + `npm i -g claude-code`) take
    # 10-15 min — far past any blocking subprocess timeout. We spawn the build in
    # its own session, stream to a log under /data/outputs/builds/<container>-build.log
    # (readable via Vigil fs_read), and return immediately. The old container keeps
    # running during the build (zero downtime); adopt the new image afterward with
    # container_stop + container_start. Poll progress with container_build_status().
    build_log_dir = OUTPUTS_DIR / "builds"
    build_log_dir.mkdir(parents=True, exist_ok=True)
    log_path = build_log_dir / f"{container}-build.log"
    start_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    # The only shell here is a fixed template; every variable piece is quoted.
    shell_cmd = (
        f"echo '=== BUILD START {start_ts} ({shlex.quote(image_name)}) ===' > {shlex.quote(str(log_path))}; "
        f"docker build -t {shlex.quote(image_name)} -f {shlex.quote(df)} . >> {shlex.quote(str(log_path))} 2>&1; "
        f"echo \"=== BUILD EXIT=$? $(date '+%Y-%m-%d %H:%M:%S') ===\" >> {shlex.quote(str(log_path))}"
    )
    subprocess.Popen(
        ["/bin/sh", "-c", shell_cmd], cwd=str(build_dir),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    return (
        f"🔨 Detached build started for '{container}' → image '{image_name}'.\n"
        f"   Log: outputs/builds/{container}-build.log (fs_read to monitor)\n"
        f"   Old container keeps running until you adopt the new image.\n"
        f"   Poll container_build_status('{container}'); when it shows EXIT=0, run "
        f"container_stop then container_start to adopt."
    )


@mcp.tool()
def container_build_status(container: str) -> str:
    """
    Check the status of a detached build started by container_rebuild.

    Reads outputs/builds/<container>-build.log and reports RUNNING / SUCCEEDED /
    FAILED plus the log tail. When SUCCEEDED, adopt the new image with
    container_stop then container_start.
    """
    try:
        container = _name(container, "container")
    except ValueError as e:
        return f"❌ {e}"
    log_path = OUTPUTS_DIR / "builds" / f"{container}-build.log"
    if not log_path.exists():
        return f"❓ No build log for '{container}' at outputs/builds/{container}-build.log"
    text = log_path.read_text()
    tail = "\n".join(text.strip().splitlines()[-25:])
    if "BUILD EXIT=0 " in text:
        status = "✅ SUCCEEDED"
    elif "BUILD EXIT=" in text:
        status = "❌ FAILED (nonzero exit)"
    else:
        status = "⏳ RUNNING (no exit marker yet)"
    return f"{status} — '{container}' build\n{'─' * 40}\n…{tail}"


@mcp.tool()
def container_start(
    container: str,
    image: str = "",
    env_file: str = "",
    volumes: str = "",
    ports: str = "",
) -> str:
    """
    Start a container on mcp-net.

    If no args are provided beyond container name, checks fleet_registry.json
    for saved launch config. Explicit args override registry values.

    Args:
        container: Container name
        image: Docker image (default: same as container name)
        env_file: Path to .env file (inside /data)
        volumes: Comma-separated volume mounts (e.g. "/host/path:/container/path:ro")
        ports: Port mapping (e.g. "8081:8080")

    The former extra_args parameter (free-form docker run arguments) was removed:
    it was a shell-injection path into a process that holds the Docker socket.
    """
    try:
        container = _name(container, "container")
        registry = _load_fleet_registry()
        reg = registry.get(container, {})

        img = _image(image or reg.get("image", container.replace("somnia-", "")))
        restart_policy = reg.get("restart", "unless-stopped")
        if restart_policy not in ("no", "always", "unless-stopped", "on-failure"):
            raise ValueError(f"Invalid restart policy in registry: {restart_policy!r}")

        argv = ["docker", "run", "-d", "--name", container,
                "--restart", restart_policy, "--network", DOCKER_NETWORK]

        # Env file: explicit arg wins, then registry
        ef = env_file or reg.get("env_file", "")
        if ef:
            argv += ["--env-file", str(_validate_path(ef))]

        # Environment variables from registry
        for k, v in reg.get("environment", {}).items():
            if not _ENV_KEY_RE.match(str(k)):
                raise ValueError(f"Invalid environment key in registry: {k!r}")
            argv += ["-e", f"{k}={v}"]

        # Secrets from env files (read specific vars from files). Values go to
        # docker as argv entries, never through a shell.
        for var_name, source_file in reg.get("env_from_secrets", {}).items():
            if not _ENV_KEY_RE.match(str(var_name)):
                raise ValueError(f"Invalid env_from_secrets key in registry: {var_name!r}")
            source_path = _validate_path(source_file)
            if source_path.exists():
                for line in source_path.read_text().splitlines():
                    line = line.strip()
                    if line.startswith("export "):
                        line = line[len("export "):].lstrip()
                    if line.startswith(f"{var_name}="):
                        value = line.split("=", 1)[1].strip()
                        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                            value = value[1:-1]
                        argv += ["-e", f"{var_name}={value}"]
                        break

        # Volumes: explicit arg wins, then registry
        if volumes:
            vol_list = [v.strip() for v in volumes.split(",") if v.strip()]
        else:
            vol_list = reg.get("volumes", []) or []
        for v in vol_list:
            argv += ["-v", _volume(v)]

        # Ports: explicit arg wins, then registry
        port_list = [ports] if ports else (reg.get("ports", []) or [])
        for p in port_list:
            argv += ["-p", _port(p)]

        argv.append(img)
    except ValueError as e:
        return f"❌ {e}"

    ok, out = _run(argv)
    source = "registry" if reg and not (image or volumes or ports) else "manual"
    return f"✅ Started {container} ({source})" if ok else f"❌ {out}"


# =============================================================================
# Backup & Restore
# =============================================================================

def _run_db_backup() -> str:
    """
    Internal: pg_dump somnia-postgres → /data/backups/db/
    Runs pg_dump over the container's local socket as the postgres OS user, so
    no password is needed and none appears on a command line (REVIEW.md H-9).
    Safe to call from tool or cron.
    """
    DB_BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    dump_file = DB_BACKUPS_DIR / f"somnia_{ts}.dump"
    log_lines = []

    def _log(msg: str):
        entry = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
        log_lines.append(entry)
        try:
            with open(DB_BACKUP_LOG, "a") as f:
                f.write(entry + "\n")
        except Exception:
            pass

    _log("=== DB backup starting ===")

    try:
        result = subprocess.run(
            ["docker", "exec", "-u", "postgres", "somnia-postgres",
             "pg_dump", "-U", "somnia", "-d", "somnia", "-Fc"],
            capture_output=True, timeout=120,
        )
        if result.returncode != 0:
            _log(f"  FAILED: {result.stderr.decode()[:300]}")
            return "\n".join(log_lines)
        dump_file.write_bytes(result.stdout)
        mb = dump_file.stat().st_size / 1048576
        _log(f"  OK — {dump_file.name} ({mb:.2f} MB)")
    except Exception as e:
        _log(f"  EXCEPTION: {e}")
        return "\n".join(log_lines)

    # Prune dumps older than 14 days
    cutoff = datetime.now().timestamp() - (14 * 86400)
    pruned = sum(1 for f in DB_BACKUPS_DIR.glob("somnia_*.dump")
                 if f.stat().st_mtime < cutoff and f.unlink() is None)
    remaining = len(list(DB_BACKUPS_DIR.glob("somnia_*.dump")))
    _log(f"  Pruned {pruned} old dump(s) — {remaining} retained")
    _log("=== Backup complete ===")
    return "\n".join(log_lines)


@mcp.tool()
def db_backup() -> str:
    """
    Dump somnia-postgres to /data/backups/db/.
    Retains 14 days of dumps. Safe to call anytime — also runs nightly automatically.
    """
    return _run_db_backup()


@mcp.tool()
def db_backup_status() -> str:
    """Show recent DB backup history and cron schedule."""
    lines = ["📦 DB Backup Status", "─" * 40]

    if DB_BACKUPS_DIR.exists():
        dumps = sorted(DB_BACKUPS_DIR.glob("somnia_*.dump"), reverse=True)[:5]
        if dumps:
            lines.append("Recent dumps:")
            for d in dumps:
                mb = d.stat().st_size / 1048576
                mtime = datetime.fromtimestamp(d.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
                lines.append(f"  {d.name} ({mb:.2f} MB) — {mtime}")
        else:
            lines.append("  No dumps found yet")
    else:
        lines.append("  Backup directory not yet created")

    if DB_BACKUP_LOG.exists():
        log_lines = DB_BACKUP_LOG.read_text().strip().split("\n")
        lines.append("\nLast log entries:")
        for l in log_lines[-6:]:
            lines.append(f"  {l}")

    lines.append("\nSchedule: cron 02:00 daily (via /etc/cron.d/somnia-backup)")
    return "\n".join(lines)


@mcp.tool()
def backup(name: str = "") -> str:
    """
    Full backup: filesystem (domains/config/documents) + postgres dump.
    Creates timestamped tar.gz archive plus a fresh DB dump.
    """
    try:
        suffix = f"_{_name(name, 'backup name')}" if name else ""
    except ValueError as e:
        return f"❌ {e}"
    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    fname = f"backup_{ts}{suffix}.tar.gz"
    fpath = BACKUPS_DIR / fname

    results = []

    # Filesystem archive (only the directories that exist)
    members = [d for d in ("domains", "config", "documents") if (DATA_ROOT / d).exists()]
    if not members:
        results.append("❌ Filesystem backup failed: none of domains/, config/, documents/ exist under /data")
    else:
        ok, out = _run(["tar", "-czf", str(fpath)] + members, timeout=600)
        if ok and fpath.exists():
            mb = fpath.stat().st_size / 1048576
            results.append(f"✅ {fname} ({mb:.2f} MB)")
        else:
            results.append(f"❌ Filesystem backup failed:\n{out}")

    # Postgres dump
    db_result = _run_db_backup()
    last_line = [l for l in db_result.split("\n") if l.strip()][-1] if db_result else ""
    if "OK" in last_line or "Backup complete" in last_line:
        results.append("✅ DB dump complete")
    else:
        results.append("⚠️  DB dump issue — check db_backup_status()")

    return "\n".join(results)


@mcp.tool()
def backup_list() -> str:
    """List available backups."""
    if not BACKUPS_DIR.exists():
        return "📁 No backups yet"
    backups = sorted(BACKUPS_DIR.glob("backup_*.tar.gz"), reverse=True)
    if not backups:
        return "📁 No backups found"
    lines = ["📁 Backups", "─" * 40]
    for b in backups[:20]:
        mb = b.stat().st_size / 1048576
        lines.append(f"  {b.name} ({mb:.2f} MB)")
    return "\n".join(lines)


@mcp.tool()
def backup_restore(backup_name: str) -> str:
    """
    Unpack a backup archive into a staging directory for inspection.

    Extracts to /data/backups/restore_<timestamp>/ rather than over the live
    data tree. Copy what you need from there (or move the directories into
    place by hand) so a restore is a deliberate step, not a tool side effect.
    """
    try:
        backup_name = _name(backup_name, "backup name")
    except ValueError as e:
        return f"❌ {e}"
    if not backup_name.startswith("backup_") or not backup_name.endswith(".tar.gz"):
        return f"❌ Not a backup archive name: {backup_name}"
    bp = (BACKUPS_DIR / backup_name).resolve()
    if not bp.is_relative_to(BACKUPS_DIR.resolve()) or not bp.is_file():
        return f"❌ Not found: {backup_name}"
    stage = BACKUPS_DIR / f"restore_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    stage.mkdir(parents=True, exist_ok=False)
    # Fixed destination; GNU tar strips leading "/" and refuses ".." members by default.
    ok, out = _run(["tar", "-xzf", str(bp), "-C", str(stage), "--no-same-owner"], timeout=600)
    if not ok:
        return f"❌ {out}"
    return (f"✅ Unpacked {backup_name} into {stage}\n"
            f"   Review it, then move the directories you want into /data by hand.")


# =============================================================================
# Forge — workbench lifecycle
# =============================================================================

@mcp.tool()
def forge_start() -> str:
    """
    Start the Forge workbench container.

    Forge provides a full Python/GIS/Node.js environment with persistent
    /workspace and shared /outputs. Use when you need to run map rendering,
    GIS processing, data analysis, or any heavy workbench task.

    Launch config comes from fleet_registry.json when present; this fallback
    does not publish a host port (the router proxies /forge).
    """
    registry = _load_fleet_registry()
    if "forge" in registry:
        return container_start("forge")
    ok, out = _run([
        "docker", "run", "-d",
        "--name", "forge",
        "--network", DOCKER_NETWORK,
        "-v", "/volume1/docker/somnia/forge/workspace:/workspace",
        "-v", "/volume1/docker/somnia/outputs:/outputs",
        "-v", "/volume1/docker/somnia/repos:/repos",
        "--restart", "unless-stopped",
        "forge",
    ])
    if ok:
        return "✅ Forge started — connect via your configured SOMNIA_PUBLIC_URL/forge"
    # May already be running
    if "already in use" in out:
        return "ℹ️  Forge is already running"
    return f"❌ Failed to start Forge:\n{out}"


@mcp.tool()
def forge_stop() -> str:
    """
    Stop the Forge workbench container.

    /workspace data persists on disk. Safe to stop when not in use.
    """
    _run(["docker", "stop", "forge"], timeout=60)
    ok, out = _run(["docker", "rm", "forge"])
    if ok or "No such container" in out:
        return "✅ Forge stopped and removed"
    return f"⚠️  {out}"


@mcp.tool()
def forge_status() -> str:
    """Check whether Forge is running and healthy."""
    ok, out = _run(["docker", "inspect", "--format",
                    "{{.State.Status}} | {{.State.Health.Status}}", "forge"])
    if not ok or not out.strip():
        return "🔴 Forge is not running"
    return f"🔨 Forge: {out.strip()}"


# =============================================================================
# Main
# =============================================================================
if __name__ == "__main__":
    mcp.run(transport="http", host="0.0.0.0", port=8001, path="/fabrica")
