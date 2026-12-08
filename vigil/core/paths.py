"""
Path validation — ensure all file operations stay within the sandbox.
"""

import re
from pathlib import Path

from config import DATA_ROOT


def validate(path: str) -> Path:
    """Resolve path and ensure it's within DATA_ROOT. Raises ValueError if not."""
    if path.startswith("/"):
        resolved = Path(path).resolve()
    else:
        resolved = (DATA_ROOT / path).resolve()

    # is_relative_to rather than a string prefix check: "/data2/x" must not pass.
    if not resolved.is_relative_to(DATA_ROOT.resolve()):
        raise ValueError(f"Path outside sandbox: {path}")
    return resolved


def safe_name(name: str) -> str:
    """Return a bare filename: no directory parts, no empty or dot names."""
    if name is None:
        raise ValueError("Filename is required")
    bare = Path(str(name)).name
    if not bare or bare in (".", "..") or bare != str(name).strip():
        raise ValueError(f"Invalid filename: {name!r}")
    return bare


_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def safe_slug(value: str, what: str = "name") -> str:
    """Validate a single path component used as a folder or domain name."""
    if not isinstance(value, str) or not _SLUG_RE.match(value) or ".." in value:
        raise ValueError(f"Invalid {what}: {value!r} (letters, digits, '_', '-', '.' only)")
    return value


def under(root: Path, *parts: str) -> Path:
    """Join parts under root and refuse any result that escapes root."""
    target = root.joinpath(*parts).resolve()
    if not target.is_relative_to(root.resolve()):
        raise ValueError("Path escapes its root")
    return target
