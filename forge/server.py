"""
Forge MCP — Constellation Workbench

Minimal MCP that gives Claude shell access to a rich toolchain:
Python/GIS/Node environment with persistent workspace and shared outputs.

Tools:
  ping          — health check
  shell_exec    — run any command in the forge environment
  read_file     — read from /workspace or /outputs
  write_file    — write to /workspace or /outputs
  list_files    — list directory contents
  env_info      — show installed packages and tools
"""

from fastmcp import FastMCP
import subprocess
from pathlib import Path

# ── Paths ──────────────────────────────────────────────────────────────────
WORKSPACE   = Path("/workspace")   # persistent scratch; survives restarts
OUTPUTS_DIR = Path("/outputs")     # shared with Vigil for publish
REPOS_DIR   = Path("/repos")       # NAS repos mount
ALLOWED_ROOTS = [WORKSPACE, OUTPUTS_DIR, REPOS_DIR, Path("/tmp")]

# Files the MCP file tools must never read or write (REVIEW.md CR-1c): the
# Nuntii env file holds the Claude OAuth token, and the crontab, agent
# definitions and MCP config are executed or loaded as code by this process.
# shell_exec is a root shell and cannot be fenced this way; the lasting fix is
# to keep nuntii.env outside the workspace mount (see REVIEW.md item 11).
_PROTECTED = [
    WORKSPACE / "nuntii" / "nuntii.env",
    WORKSPACE / "nuntii" / "crontab",
    WORKSPACE / "nuntii" / "mcp.json",
    WORKSPACE / "nuntii" / "agents",
]


def _is_protected(resolved: Path) -> bool:
    for p in _PROTECTED:
        try:
            resolved.relative_to(p.resolve())
            return True
        except ValueError:
            continue
    return False

mcp = FastMCP("Constellation Forge")

# ── Helpers ────────────────────────────────────────────────────────────────

def _safe_path(path_str: str) -> Path:
    """Resolve path and verify it's within an allowed root."""
    p = Path(path_str)
    if not p.is_absolute():
        p = WORKSPACE / p
    resolved = p.resolve()
    for root in ALLOWED_ROOTS:
        try:
            resolved.relative_to(root.resolve())
            return resolved
        except ValueError:
            continue
    raise ValueError(f"Path outside allowed directories: {path_str}")


def _run(command: str, cwd: str = "/workspace", timeout: int = 120) -> str:
    """Run a shell command. Returns combined stdout+stderr."""
    try:
        result = subprocess.run(
            command,
            shell=True,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=cwd,
        )
        out = result.stdout
        if result.stderr:
            out += ("\n" if out else "") + result.stderr
        if result.returncode != 0:
            out = f"[exit {result.returncode}]\n{out}"
        return out.strip() or "(no output)"
    except subprocess.TimeoutExpired:
        return f"[timeout after {timeout}s]"
    except Exception as e:
        return f"[error: {e}]"


# ── Tools ──────────────────────────────────────────────────────────────────

@mcp.tool()
def ping() -> str:
    """Health check."""
    return "pong from Forge 🔨"


@mcp.tool()
def shell_exec(command: str, workdir: str = "/workspace", timeout: int = 120) -> str:
    """
    Execute a shell command in the Forge environment.

    Full Python/GIS/Node.js toolchain available. Working directory
    defaults to /workspace (persistent across sessions). Outputs
    written to /outputs are accessible to Vigil for publishing.

    Args:
        command:  Shell command to run (bash)
        workdir:  Working directory (default: /workspace)
        timeout:  Seconds before timeout (default: 120)
    """
    return _run(command, cwd=workdir, timeout=timeout)


@mcp.tool()
def read_file(path: str) -> str:
    """
    Read a file from /workspace, /outputs, or /repos.

    Args:
        path: Absolute path or relative to /workspace
    """
    try:
        resolved = _safe_path(path)
        if _is_protected(resolved):
            return f"[refused: {path} is a protected Nuntii file]"
        if not resolved.exists():
            return f"[not found: {path}]"
        if not resolved.is_file():
            return f"[not a file: {path}]"
        content = resolved.read_text(errors="replace")
        size = len(content)
        if size > 200_000:
            return f"[file too large ({size:,} bytes) — use shell_exec to process it]"
        return content
    except ValueError as e:
        return f"[{e}]"
    except Exception as e:
        return f"[error: {e}]"


@mcp.tool()
def write_file(path: str, content: str) -> str:
    """
    Write content to a file in /workspace or /outputs.

    Creates parent directories as needed.

    Args:
        path:    Absolute path or relative to /workspace
        content: Text content to write
    """
    try:
        resolved = _safe_path(path)
        if _is_protected(resolved):
            return f"[refused: {path} is a protected Nuntii file]"
        # Must be in workspace or outputs (not repos — those are git-managed)
        for writable in [WORKSPACE, OUTPUTS_DIR, Path("/tmp")]:
            try:
                resolved.relative_to(writable.resolve())
                resolved.parent.mkdir(parents=True, exist_ok=True)
                resolved.write_text(content)
                return f"[wrote {len(content):,} bytes → {resolved}]"
            except ValueError:
                continue
        return f"[path is not in a writable directory: {path}]"
    except ValueError as e:
        return f"[{e}]"
    except Exception as e:
        return f"[error: {e}]"


@mcp.tool()
def list_files(path: str = "/workspace") -> str:
    """
    List directory contents.

    Args:
        path: Directory to list (default: /workspace)
    """
    try:
        resolved = _safe_path(path)
        if not resolved.exists():
            return f"[not found: {path}]"
        if not resolved.is_dir():
            return f"[not a directory: {path}]"

        items = sorted(resolved.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        lines = [f"📂 {resolved}", "─" * 50]
        for item in items:
            if item.is_dir():
                lines.append(f"  📁 {item.name}/")
            else:
                sz = item.stat().st_size
                sz_str = f"{sz}B" if sz < 1024 else (f"{sz/1024:.1f}KB" if sz < 1048576 else f"{sz/1048576:.1f}MB")
                lines.append(f"  📄 {item.name}  ({sz_str})")
        if len(lines) == 2:
            lines.append("  (empty)")
        return "\n".join(lines)
    except ValueError as e:
        return f"[{e}]"
    except Exception as e:
        return f"[error: {e}]"


@mcp.tool()
def env_info() -> str:
    """
    Show installed Python packages, Node version, and key CLI tools.
    Use this to know what's available before writing code.
    """
    sections = []

    # Python key packages
    py_check = _run(
        "python3 -c \""
        "import importlib, sys; "
        "pkgs = ['numpy','scipy','pandas','matplotlib','geopandas','shapely',"
        "'pyproj','fiona','rasterio','contextily','osmnx','osmium',"
        "'reportlab','openpyxl','requests','PIL']; "
        "[print(f'{p}: {importlib.import_module(p).__version__}') "
        "if hasattr(importlib.import_module(p), '__version__') "
        "else print(f'{p}: ok') "
        "for p in pkgs if __import__(sys.modules.get(p,p) and p or p, fromlist=[p])]"
        "\" 2>&1 || pip list 2>/dev/null | grep -E 'numpy|pandas|matplotlib|geopandas|shapely|scipy|rasterio|osmnx|contextily|reportlab'"
    )
    sections.append("Python packages:\n" + py_check)

    # Node
    node_v = _run("node --version 2>/dev/null && npm --version 2>/dev/null || echo 'node: not available'")
    sections.append("Node.js:\n" + node_v)

    # CLI tools
    cli = _run("for t in python3 gdal_info osmium pandoc git curl; do echo \"$t: $(which $t 2>/dev/null && $t --version 2>/dev/null | head -1 || echo 'not found')\"; done")
    sections.append("CLI tools:\n" + cli)

    # Disk
    disk = _run("df -h /workspace /outputs 2>/dev/null | tail -2")
    sections.append("Storage:\n" + disk)

    return "\n\n".join(sections)



# ── Nuntii Bootstrap ───────────────────────────────────────────────────────
import os, shutil
_nuntii_dir = Path('/workspace/nuntii')
_crontab = _nuntii_dir / 'crontab'
_agents_src = _nuntii_dir / 'agents'
_mcp_src = _nuntii_dir / 'mcp.json'
_claude_dir = Path.home() / '.claude'

# Restore agent definitions from persistent storage
if _agents_src.is_dir():
    _agents_dst = _claude_dir / 'agents'
    _agents_dst.mkdir(parents=True, exist_ok=True)
    for md in _agents_src.glob('*.md'):
        shutil.copy2(md, _agents_dst / md.name)
    print(f'📋 Nuntii agents restored: {", ".join(f.stem for f in _agents_src.glob("*.md"))}')

# Restore MCP config
if _mcp_src.exists():
    _claude_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(_mcp_src, _claude_dir / '.mcp.json')
    print('🔌 MCP config restored')

# ── Nuntii in-process scheduler ─────────────────────────────────────────────
# Replaces the external cron daemon. cron was never reliably present in the image
# and did not survive container rebuilds, so scheduled dispatches silently stopped.
# This background thread is PID 1's own scheduler: it re-reads the crontab file each
# minute (so edits take effect live, no restart needed) and dispatches matching jobs.
# The crontab lives in the persistent /workspace volume, so it survives rebuilds;
# this scheduler is just the executor. All times are UTC, matching the crontab's
# documented convention. Each job command already contains its own redirection to
# /outputs/nuntii-reports/cron.log, so we run the command line verbatim via bash.
import threading, time
from datetime import datetime, timezone

_CRON_LOG = Path('/outputs/nuntii-reports/cron.log')


def _cron_field_matches(field: str, value: int, lo_bound: int, hi_bound: int) -> bool:
    """Match one cron field. Supports '*', '*/n', 'a-b', 'a-b/n', and comma lists."""
    for part in field.split(','):
        part = part.strip()
        step = 1
        rng = part
        if '/' in part:
            rng, step_s = part.split('/', 1)
            step = int(step_s)
        if rng == '*':
            lo, hi = lo_bound, hi_bound
        elif '-' in rng:
            lo_s, hi_s = rng.split('-', 1)
            lo, hi = int(lo_s), int(hi_s)
        else:
            lo = hi = int(rng)
        if lo <= value <= hi and (value - lo) % step == 0:
            return True
    return False


def _cron_matches(fields, now) -> bool:
    """Standard 5-field cron match for a given UTC datetime."""
    minute, hour, dom, mon, dow = fields
    # cron DOW: 0 and 7 are both Sunday. Python weekday(): Mon=0..Sun=6 -> Sun=0..Sat=6.
    py_dow = (now.weekday() + 1) % 7
    dow_norm = '0' if dow.strip() == '7' else dow
    ok_minute = _cron_field_matches(minute, now.minute, 0, 59)
    ok_hour   = _cron_field_matches(hour, now.hour, 0, 23)
    ok_month  = _cron_field_matches(mon, now.month, 1, 12)
    dom_restricted = dom.strip() != '*'
    dow_restricted = dow.strip() != '*'
    ok_dom = _cron_field_matches(dom, now.day, 1, 31)
    ok_dow = _cron_field_matches(dow_norm, py_dow, 0, 6)
    # When both day-of-month and day-of-week are restricted, cron matches on EITHER.
    ok_day = (ok_dom or ok_dow) if (dom_restricted and dow_restricted) else (ok_dom and ok_dow)
    return ok_minute and ok_hour and ok_month and ok_day


def _parse_crontab(path: Path):
    """Return [(fields, command)] from a crontab file, skipping comments/blanks."""
    jobs = []
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        parts = line.split(None, 5)
        if len(parts) < 6:
            continue
        jobs.append((parts[:5], parts[5]))
    return jobs


def _run_job(command: str):
    """Dispatch a single job. The command carries its own log redirection."""
    try:
        subprocess.run(command, shell=True, cwd='/workspace', executable='/bin/bash')
    except Exception as e:
        try:
            _CRON_LOG.parent.mkdir(parents=True, exist_ok=True)
            with _CRON_LOG.open('a') as f:
                f.write(f"\n[scheduler] job error: {e}\n")
        except Exception:
            pass


def _scheduler_loop():
    print('🕐 Nuntii in-process scheduler started (UTC, minute granularity)')
    last_fired = {}
    while True:
        # Sleep to the top of the next minute, then evaluate jobs for that minute.
        now = datetime.now(timezone.utc)
        time.sleep(max(1, 60 - now.second))
        now = datetime.now(timezone.utc)
        minute_key = now.strftime('%Y-%m-%d %H:%M')
        try:
            jobs = _parse_crontab(_crontab) if _crontab.exists() else []
        except Exception as e:
            print(f'[scheduler] crontab parse error: {e}')
            jobs = []
        for idx, (fields, command) in enumerate(jobs):
            try:
                if not _cron_matches(fields, now):
                    continue
                job_id = f'{idx}:{command[:40]}'
                if last_fired.get(job_id) == minute_key:
                    continue  # already fired this minute
                last_fired[job_id] = minute_key
                threading.Thread(target=_run_job, args=(command,), daemon=True).start()
            except Exception as e:
                print(f'[scheduler] match error on line {idx}: {e}')


# Start the scheduler thread (daemon so it never blocks shutdown)
threading.Thread(target=_scheduler_loop, daemon=True).start()

# ── Entry point ────────────────────────────────────────────────────────────

if __name__ == "__main__":
    mcp.run(transport="http", host="0.0.0.0", port=8003, path="/forge")
