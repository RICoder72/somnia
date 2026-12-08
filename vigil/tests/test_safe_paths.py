"""core.paths helpers added for REVIEW.md CR-2 / H-1: the one place every
user-supplied filename, folder name and destination goes through."""

from pathlib import Path

import pytest

from core.paths import safe_name, safe_slug, under


@pytest.mark.parametrize("good", ["report.pdf", "a b.txt", "x", ".hidden"])
def test_safe_name_accepts_bare_names(good):
    assert safe_name(good) == good


@pytest.mark.parametrize("bad", ["", ".", "..", "../x", "dir/file", "/abs", " padded ", None])
def test_safe_name_rejects(bad):
    with pytest.raises(ValueError):
        safe_name(bad)


@pytest.mark.parametrize("good", ["demo", "my-domain_2", "v1.2"])
def test_safe_slug_accepts(good):
    assert safe_slug(good) == good


@pytest.mark.parametrize("bad", ["", "../x", "a/b", "..", "-lead", "a b", "x" * 65, 5])
def test_safe_slug_rejects(bad):
    with pytest.raises(ValueError):
        safe_slug(bad)


def test_under_stays_inside_root(tmp_path):
    root = tmp_path / "pub"
    root.mkdir()
    assert under(root, "sub", "f.txt") == (root / "sub" / "f.txt").resolve()
    for parts in (("..", "x"), ("sub", "..", "..", "x"), ("/etc/passwd",)):
        with pytest.raises(ValueError):
            under(root, *parts)
