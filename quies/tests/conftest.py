"""Quies tests run against the daemon modules directly (no container, no DB)."""
import os
import sys
from pathlib import Path

DAEMON = Path(__file__).resolve().parents[1] / "daemon"
if str(DAEMON) not in sys.path:
    sys.path.insert(0, str(DAEMON))
os.environ.setdefault("SOMNIA_DATABASE_URL", "postgresql://test:test@localhost:1/test")
