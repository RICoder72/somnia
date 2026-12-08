"""Publishing tools — publish files for external access."""

import shutil
from fastmcp import FastMCP

from config import OUTPUTS_DIR, PUBLIC_BASE_URL
from core.paths import validate, safe_name, safe_slug, under


def register(mcp: FastMCP):

    @mcp.tool()
    def publish(
        source: str,
        dest_name: str = None,
        domain: str = None,
        category: str = None,
    ) -> str:
        """Publish a file to the outputs directory for external access.

        Args:
            source: Path to the file to publish
            dest_name: Optional filename override
            domain: Domain subdirectory (e.g. "myworkspace")
            category: Category within domain: "files" (ephemeral downloads),
                      "docs" (durable documents), "apps" (web pages/dashboards).
                      Defaults to "files" when domain is specified."""
        try:
            src = validate(source)
        except ValueError as e:
            return f"❌ {e}"
        if not src.exists():
            return f"❌ Source does not exist: {source}"
        if not src.is_file():
            return f"❌ Source is not a file: {source}"

        # Destination is always a bare filename under OUTPUTS_DIR (REVIEW.md CR-2:
        # dest_name="/app/server.py" used to overwrite code).
        try:
            filename = safe_name(dest_name or src.name)
            if domain:
                domain = safe_slug(domain, "domain")
                cat = category or "files"
                if cat not in ("files", "docs", "apps"):
                    return f"❌ Invalid category: {cat}. Use files, docs, or apps."
                dest = under(OUTPUTS_DIR, domain, cat, filename)
                url_path = f"{domain}/{cat}/{filename}"
            else:
                dest = under(OUTPUTS_DIR, filename)
                url_path = filename
        except ValueError as e:
            return f"❌ {e}"

        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)

        url = f"{PUBLIC_BASE_URL}/{url_path}"
        return f"✅ Published: {url_path}\n📎 {url}"
