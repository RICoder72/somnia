"""
Tests for tools.filesystem: the fs_* tools are async and take a Context used
only for workspace scope; with no active workspace, relative paths resolve
under DATA_ROOT and everything stays sandboxed there.
"""

import pytest
from pathlib import Path
from unittest.mock import patch

from tools.filesystem import register
from tests._fake_mcp import FakeMCP

pytestmark = pytest.mark.asyncio


@pytest.fixture
def fs(tmp_data_root):
    mcp = FakeMCP()
    register(mcp)
    with patch("core.scope.get_active_workspace", return_value=None):
        yield mcp.tools


async def test_list_empty_dir(fs, tmp_data_root):
    (tmp_data_root / "emptydir").mkdir()
    assert "(empty)" in await fs["fs_list"](None, path="emptydir")


async def test_list_with_files(fs, tmp_data_root):
    (tmp_data_root / "stuff").mkdir()
    (tmp_data_root / "stuff" / "a.txt").write_text("aaa")
    assert "a.txt" in await fs["fs_list"](None, path="stuff")


async def test_read_and_write_roundtrip(fs, tmp_data_root):
    assert "✅" in await fs["fs_write"](None, path="notes/x.txt", content="hello")
    assert (tmp_data_root / "notes" / "x.txt").read_text() == "hello"
    assert await fs["fs_read"](None, path="notes/x.txt") == "hello"


async def test_append(fs, tmp_data_root):
    await fs["fs_write"](None, path="a.txt", content="one\n")
    await fs["fs_append"](None, path="a.txt", content="two\n")
    assert (tmp_data_root / "a.txt").read_text() == "one\ntwo\n"


async def test_read_missing(fs):
    assert "❌" in await fs["fs_read"](None, path="nope.txt")


@pytest.mark.parametrize("bad", ["../etc/passwd", "/etc/passwd", "a/../../x"])
async def test_traversal_rejected_everywhere(fs, tmp_data_root, bad):
    (tmp_data_root / "x").mkdir(exist_ok=True)
    for tool, kwargs in [
        ("fs_read", dict(path=bad)),
        ("fs_write", dict(path=bad, content="x")),
        ("fs_delete", dict(path=bad)),
        ("fs_list", dict(path=bad)),
        ("fs_move", dict(source="x", destination=bad)),
        ("fs_copy", dict(source="x", destination=bad)),
    ]:
        # core.paths.validate raises, which FastMCP reports to the caller as a
        # tool error; a tool that caught it would return a ❌ line instead.
        try:
            out = await fs[tool](None, **kwargs)
        except ValueError as e:
            assert "outside sandbox" in str(e)
        else:
            assert "❌" in out, (tool, bad, out)
    assert not Path("/etc/passwd.bak").exists()


async def test_delete_and_mkdir_rmdir(fs, tmp_data_root):
    await fs["fs_write"](None, path="d/f.txt", content="x")
    assert "❌" in await fs["fs_rmdir"](None, path="d"), "non-empty dir needs force"
    assert "✅" in await fs["fs_delete"](None, path="d/f.txt")
    assert "✅" in await fs["fs_rmdir"](None, path="d")
    assert "✅" in await fs["fs_mkdir"](None, path="d2/e")
    assert (tmp_data_root / "d2" / "e").is_dir()


async def test_move_and_copy(fs, tmp_data_root):
    await fs["fs_write"](None, path="src.txt", content="payload")
    assert "✅" in await fs["fs_copy"](None, source="src.txt", destination="copy.txt")
    assert "✅" in await fs["fs_move"](None, source="src.txt", destination="moved.txt")
    assert not (tmp_data_root / "src.txt").exists()
    assert (tmp_data_root / "moved.txt").read_text() == "payload"
    assert (tmp_data_root / "copy.txt").read_text() == "payload"


async def test_replace(fs, tmp_data_root):
    await fs["fs_write"](None, path="r.txt", content="alpha beta")
    assert "✅" in await fs["fs_replace"](None, path="r.txt", old="beta", new="gamma")
    assert (tmp_data_root / "r.txt").read_text() == "alpha gamma"
    assert "❌" in await fs["fs_replace"](None, path="r.txt", old="zzz", new="y")
