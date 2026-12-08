"""tools.context now only holds instructions_get / instructions_set."""

from unittest.mock import patch

from tools.context import register
from tests._fake_mcp import FakeMCP


def _tools(tmp_data_root):
    mcp = FakeMCP()
    register(mcp)
    return mcp.tools


def test_global_instructions_roundtrip(tmp_data_root):
    t = _tools(tmp_data_root)
    assert "No global instructions" in t["instructions_get"]("")
    assert "✅" in t["instructions_set"]("Be brief.", "")
    assert "Be brief." in t["instructions_get"]("")
    assert (tmp_data_root / "INSTRUCTIONS.md").exists()


def test_domain_instructions_live_under_workspaces(tmp_data_root):
    (tmp_data_root / "workspaces" / "demo").mkdir(parents=True)
    with patch("tools.context.WORKSPACES_DIR", tmp_data_root / "workspaces"):
        t = _tools(tmp_data_root)
        assert "does not exist" in t["instructions_set"]("x", "nope"), "unknown domains are not created"
        assert "✅" in t["instructions_set"]("Domain rules", "demo")
        assert (tmp_data_root / "workspaces" / "demo" / "INSTRUCTIONS.md").read_text().strip() == "Domain rules"
        assert "Domain rules" in t["instructions_get"]("demo")
