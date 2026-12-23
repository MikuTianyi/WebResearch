"""Browser policy and degraded operation must work without installing Playwright."""

import json
import subprocess

import pytest

from web_research import Archive, ResearchError
from web_research.browser import SAMPLES, run_demo
from web_research.policy import Context


@pytest.mark.parametrize("case", ["https://example.org/", "file:///data", "../page", ""])
def test_browser_has_no_unregistered_target(case):
    with pytest.raises(ResearchError, match="browser_disabled"):
        run_demo(case)


@pytest.mark.parametrize("case", ["login", "denied", "static", "hidden"])
def test_no_automatic_visit_for_restricted_or_static(monkeypatch, case):
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: pytest.fail("unexpected worker"))
    report = run_demo(case)
    assert report.usage["browser_navigations"] == 0
    assert (report.status == "complete") == (case == "static")
    if case in {"login", "denied"}:
        assert run_demo(case, strategy="browser").usage["browser_navigations"] == 0


def test_static_control_never_loads_browser(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: pytest.fail("unexpected worker"))
    for name in SAMPLES:
        result = run_demo(name, strategy="static")
        assert result.mode == "demo" and not result.usage["browser_navigations"]
        assert not result.usage["network_calls"]
        assert bool(result.findings) == (name == "static")


def test_fixture_permit_is_single_use():
    ctx = Context()
    ctx.start_fixture_browser()
    with pytest.raises(ResearchError, match="browser_budget"):
        ctx.start_fixture_browser()
    with pytest.raises(ResearchError, match="unsupported_route"):
        ctx.dispatch("fixture_browser")


@pytest.mark.parametrize("fault", ["missing", "late", "invalid", "wrong_source"])
def test_worker_failures_keep_static_result(fault, monkeypatch):
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "not-for-browser")

    def fake(argv, **kwargs):
        assert "BRAVE_SEARCH_API_KEY" not in kwargs["env"]
        assert "PYTHONPATH" not in kwargs["env"]
        assert argv[1] == "-I" and argv[-2:] == ["dynamic", "chrome"]
        assert 0 < kwargs["timeout"] <= 12
        if fault == "missing":
            raise OSError()
        if fault == "late":
            raise subprocess.TimeoutExpired(argv, 12)
        output = b"{" if fault == "invalid" else b'{"reason":"rendered","served":["other"]}'
        return subprocess.CompletedProcess(argv, 0, output)

    monkeypatch.setattr(subprocess, "run", fake)
    result = run_demo("dynamic")
    assert result.status == "partial" and result.stop_reason == "dynamic_gap"
    assert not result.findings
    expected = "browser_timeout" if fault == "late" else "browser_disabled"
    assert result.usage["browser"]["reason"] == expected
    assert result.usage["browser_navigations"] is None


def test_dom_provenance_and_recall(monkeypatch, tmp_path):
    sample = SAMPLES["dynamic"]

    def fake(argv, **kwargs):
        info = dict(
            reason="rendered",
            served=[sample.url, sample.resource],
            navigations=1,
            actions=0,
            blocked=False,
            rows=[["发行", "盘轨", "编曲"], ["R7", "1-02", "示例乙"]],
            bytes=len(sample.html.encode()) + len(sample.data.encode()),
            version="123.4.5.6",
        )
        return subprocess.CompletedProcess(argv, 0, json.dumps(info).encode())

    monkeypatch.setattr(subprocess, "run", fake)
    out = tmp_path / "trial"
    result = run_demo("dynamic", out=out)
    assert result.usage["browser_navigations"] == 1
    assert result.usage["network_calls"] == 0
    snapshot = json.loads((out / "evidence.json").read_text("utf8"))["snapshots"][0]
    assert snapshot["extractor_version"] == "fixture-dom-v1"
    ref = result.findings[0]["refs"][0]
    block = Archive().recall(out, ref["snapshot_id"], ref["block_id"], task_id=result.task_id)
    assert block["cells"] == ["R7", "1-02", "示例乙"]
    assert ref["quote"] in block["text"]
    assert "fixture_browser" in (out / "events.jsonl").read_text("utf8")


def test_existing_output_rejected_before_launch(monkeypatch, tmp_path):
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: pytest.fail("unexpected worker"))
    with pytest.raises(ResearchError, match="output_exists"):
        run_demo("dynamic", out=tmp_path)


def test_cleanup_error_does_not_replace_timeout(monkeypatch, tmp_path):
    class BusyDirectory:
        name = str(tmp_path)

        def cleanup(self):
            raise PermissionError("temporary lock")

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("browser", 12)

    monkeypatch.setattr("web_research.browser.tempfile.TemporaryDirectory", BusyDirectory)
    monkeypatch.setattr("web_research.browser.time.sleep", lambda _: None)
    monkeypatch.setattr(subprocess, "run", timeout)
    result = run_demo("dynamic")
    assert result.usage["browser"]["reason"] == "browser_timeout"
    assert result.usage["browser"]["cleanup_failed"]
    assert not result.findings
