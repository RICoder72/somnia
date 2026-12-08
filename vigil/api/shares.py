"""
Public share route — serves files by UUID without authentication.

GET /p/{uuid}  →  stream the file if the share is active and not expired.

This is the missing piece: tools/shares.py creates the manifest entries
and generates /p/{uuid} URLs, but nothing was serving them.
"""

import json
from datetime import datetime, timezone
import logging
from pathlib import Path
from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse, FileResponse
from config import PUBLISH_DIR

SHARES_FILE = PUBLISH_DIR / "_shares.json"


def _load_shares() -> dict:
    if not SHARES_FILE.exists():
        return {}
    try:
        data = json.loads(SHARES_FILE.read_text())
        return data.get("shares", {})
    except Exception as e:
        # Read side: serve nothing rather than crash, but say so loudly.
        logging.getLogger(__name__).error(f"Share manifest unreadable: {e}")
        return {}


def register(mcp: FastMCP):
    """Register the public share download route."""

    @mcp.custom_route("/p/{uuid}", methods=["GET"])
    async def serve_share(request: Request) -> FileResponse | JSONResponse:
        """Serve a shared file by UUID. No auth required."""
        share_uuid = request.path_params["uuid"]
        shares = _load_shares()

        entry = shares.get(share_uuid)
        if not entry:
            return JSONResponse({"error": "not_found"}, status_code=404)

        # Check expiry
        try:
            expires = datetime.fromisoformat(entry["expires_at"])
            if expires < datetime.now(timezone.utc):
                return JSONResponse({"error": "expired"}, status_code=410)
        except (KeyError, ValueError):
            pass  # No expiry or bad date — serve anyway

        # Resolve file path
        rel_path = entry.get("path", "")
        file_path = PUBLISH_DIR / rel_path

        if not file_path.exists() or not file_path.is_file():
            return JSONResponse({"error": "file_missing"}, status_code=404)

        # Safety: ensure resolved path is within PUBLISH_DIR
        if not str(file_path.resolve()).startswith(str(PUBLISH_DIR.resolve())):
            return JSONResponse({"error": "path_traversal"}, status_code=403)

        content_type = entry.get("content_type", "application/octet-stream")
        download_name = entry.get("filename", file_path.name)

        return FileResponse(
            path=str(file_path),
            media_type=content_type,
            filename=download_name,
        )
