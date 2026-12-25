"""Offline tests for the installer lifecycle. Never touch the user's runtime."""

import importlib.util
import os
from pathlib import Path

import pytest


@pytest.fixture
def installer(monkeypatch):
    script = Path(__file__).resolve().parents[1] / "scripts/check-p2.py"
    spec = importlib.util.spec_from_file_location("p2_setup", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def unexpected(*args, **kwargs):
        pytest.fail("Unexpected external command or download")

    monkeypatch.setattr(module, "run", unexpected)
    monkeypatch.setattr(module, "provision", unexpected)
    return module


def test_check_only_never_installs(installer, tmp_path):
    with pytest.raises(RuntimeError, match="Missing"):
        installer.setup(tmp_path, False)
    assert not (tmp_path / installer.RUNTIME).exists()


def test_incomplete_runtime_is_preserved(installer, tmp_path, monkeypatch):
    monkeypatch.setattr(os, "getuid", lambda: tmp_path.stat().st_uid, raising=False)
    dest = tmp_path / installer.RUNTIME
    dest.mkdir(parents=True)
    marker = dest / "mine"
    marker.write_text("keep")
    with pytest.raises(RuntimeError, match="Missing"):
        installer.setup(tmp_path, True)
    assert list(dest.iterdir()) == [marker] and marker.read_text() == "keep"


@pytest.mark.skipif(os.name != "posix", reason="Linux runtime ownership")
def test_publish_only_after_render_check(installer, tmp_path, monkeypatch):
    dest = tmp_path / installer.RUNTIME
    dest.parent.mkdir(parents=True, mode=0o700)
    calls = []

    def provision(work, stage):
        calls.append("install")
        (stage / "marker").touch()

    def check(home):
        assert (home / installer.RUNTIME / "marker").is_file()
        calls.append("check")
        if len(calls) == 2:
            raise RuntimeError("render failed")

    def move(*args):
        assert args[:2] == ("mv", "-nT")
        args[2].rename(args[3])

    monkeypatch.setattr(installer, "provision", provision)
    monkeypatch.setattr(installer, "check", check)
    monkeypatch.setattr(installer, "run", move)
    with pytest.raises(RuntimeError, match="render failed"):
        installer.setup(tmp_path, True)
    assert not list(dest.parent.iterdir())
    installer.setup(tmp_path, True)
    installer.setup(tmp_path, True)
    assert calls == ["install", "check", "install", "check", "check"]
