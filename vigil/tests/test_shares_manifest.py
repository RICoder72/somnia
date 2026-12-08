"""A corrupt shares manifest is an error, not a silent reset (REVIEW.md H-9)."""

from unittest.mock import patch

import pytest

from tools import shares


def test_corrupt_manifest_raises(tmp_path):
    bad = tmp_path / "shares.json"
    bad.write_text("{not json")
    with patch.object(shares, "SHARES_FILE", bad):
        with pytest.raises(Exception):
            shares._load_shares()
    assert bad.read_text() == "{not json", "the manifest must not be overwritten"


def test_missing_manifest_is_empty(tmp_path):
    with patch.object(shares, "SHARES_FILE", tmp_path / "none.json"):
        assert shares._load_shares() == {"version": 1, "shares": {}}
