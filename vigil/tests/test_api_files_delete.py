"""DELETE /api/files/{path} must never remove the outputs root or escape it (REVIEW.md CR-2)."""

import json
from unittest.mock import patch

import pytest

from api import files as files_api
from tests._fake_mcp import FakeMCP, FakeRequest

pytestmark = pytest.mark.asyncio


@pytest.fixture
def delete(tmp_path):
    out = tmp_path / "outputs"
    out.mkdir()
    (out / "keep.txt").write_text("k")
    (out / "d").mkdir()
    (out / "d" / "inner.txt").write_text("i")
    (tmp_path / "secret.txt").write_text("s")
    with patch.object(files_api, "OUTPUTS_DIR", out):
        mcp = FakeMCP()
        files_api.register(mcp)
        fn = mcp.routes[("DELETE", "/api/files/{path:path}")]

        async def call(path):
            resp = await fn(FakeRequest({"path": path}))
            return resp.status_code, json.loads(resp.body)
        yield call, out, tmp_path


async def test_root_is_refused(delete):
    call, out, _ = delete
    for p in ("", ".", "..", "/", "./"):
        status, _body = await call(p)
        assert status in (400, 403), p
    assert out.exists() and (out / "keep.txt").exists()


async def test_traversal_is_refused(delete):
    call, _out, tmp = delete
    status, _ = await call("../secret.txt")
    assert status == 403
    assert (tmp / "secret.txt").exists()


async def test_file_deleted(delete):
    call, out, _ = delete
    status, body = await call("keep.txt")
    assert status == 200 and body["deleted"] == "keep.txt"
    assert not (out / "keep.txt").exists()


async def test_nonempty_dir_refused_then_empty_dir_removed(delete):
    call, out, _ = delete
    status, _ = await call("d")
    assert status == 409 and (out / "d" / "inner.txt").exists()
    await call("d/inner.txt")
    status, body = await call("d")
    assert status == 200 and body.get("type") == "directory"
    assert not (out / "d").exists()
