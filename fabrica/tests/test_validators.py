"""Fabrica builds docker argv from caller strings; every name must be validated (REVIEW.md CR-1b)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server as s  # noqa: E402


@pytest.mark.parametrize("good", ["quies", "somnia-postgres", "forge_1", "a.b"])
def test_names_accepted(good):
    assert s._name(good) == good


@pytest.mark.parametrize("bad", ["x; rm -rf /", "", "../x", "a b", "-x", "`id`", "$(id)"])
def test_names_rejected(bad):
    with pytest.raises(ValueError):
        s._name(bad)


@pytest.mark.parametrize("good", ["forge", "ghcr.io/foo/bar:1.2", "bbernhard/signal-cli-rest-api:latest"])
def test_images_accepted(good):
    assert s._image(good) == good


@pytest.mark.parametrize("bad", ["forge; id", "Forge", "a..b", "image name"])
def test_images_rejected(bad):
    with pytest.raises(ValueError):
        s._image(bad)


def test_volumes():
    assert s._volume("/volume1/docker/somnia/repos:/data/repos:ro")
    for bad in ["/a:/b:ro; id", "a:/b", "/a/../x:/b", "/a:/b:rwx"]:
        with pytest.raises(ValueError):
            s._volume(bad)


def test_ports():
    for good in ["8010:8010", "8013:8080", "80/tcp", "8080"]:
        assert s._port(good) == good
    for bad in ["8010:8010; id", "-p", "abc"]:
        with pytest.raises(ValueError):
            s._port(bad)


def test_tools_refuse_bad_names_without_running_docker(monkeypatch):
    called = []
    monkeypatch.setattr(s, "_run", lambda *a, **k: called.append(a) or (True, ""))
    assert "Invalid container" in s.container_restart("x; id")
    assert "Invalid container" in s.container_logs("`id`")
    assert "Invalid backup name" in s.backup_restore("../etc")
    assert called == [], "no docker command may run for a rejected name"
