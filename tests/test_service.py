import json
import time
from dataclasses import replace

import pytest

from web_research import (
    Archive,
    Goal,
    Limits,
    Options,
    Profile,
    ReadRequest,
    ResearchError,
    Service,
)
from web_research.cli import main
from web_research.demo import demo
from web_research.discovery import BraveProvider
from web_research.evidence import validate_ref
from web_research.readers import HttpsReader, Response

URL = "https://example.org/page"
HEADERS = {"Content-Type": "text/html; charset=utf-8"}


def web(*urls):
    rows = [
        {"title": "provider-only-title", "url": url, "description": "所有人可用"} for url in urls
    ]
    return Response(
        200, json.dumps({"web": {"results": rows}}).encode(), {"Content-Type": "application/json"}
    )


def html(text):
    return Response(200, text.encode(), HEADERS)


class Server:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.urls = []

    def __call__(self, url, *, headers, timeout):
        self.urls.append(url)
        assert timeout > 0
        if url.startswith("https://api.search.brave.com/"):
            assert headers["X-Subscription-Token"] == "test-api-secret"
        else:
            assert "X-Subscription-Token" not in headers
        result = next(self.responses)
        if isinstance(result, BaseException):
            raise result
        return result


def setup(monkeypatch, *responses, **kwargs):
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "test-api-secret")
    server = Server(*responses)
    return Service(reader=HttpsReader(server), provider=BraveProvider(server), **kwargs), server


def test_b01_provider_excerpt_and_source(monkeypatch, tmp_path):
    sample, question, goal = demo("release")
    service, server = setup(
        monkeypatch,
        web(URL + "?token=secretvalue"),
        Response(404),
        html("<p>工具甲 3.1 的离线导出仅面向测试账号。</p>"),
        profiles=sample.profiles,
    )
    report = service.research(question, goal=goal)
    assert report.status == "complete"
    assert report.findings[0]["value"] == "仅面向测试账号"
    assert report.usage["network_calls"] == len(server.urls) == 3
    assert (
        report.usage["search_calls"]
        == report.usage["fetch_attempts"]
        == report.usage["policy_calls"]
        == 1
    )
    service.save(report, tmp_path / "out")
    saved = "".join(p.read_text("utf-8") for p in (tmp_path / "out").iterdir())
    for token in ("所有人可用", "test-api-secret", "secretvalue", "provider-only-title"):
        assert token not in saved


def test_b02_quote_membership_and_expiry(tmp_path):
    service, question, goal = demo("release")
    result = service.read(ReadRequest("first", "one", "https://example.org/v31", goal))
    snap = result.snapshot
    ref = {"source_id": "src1", "snapshot_id": "s1", "block_id": "b1", "quote": "仅面向测试账号"}
    assert validate_ref("first", "src1", snap, ref)
    for key in ref:
        assert not validate_ref("first", "src1", snap, {**ref, key: "another"})
    assert not validate_ref("second", "src1", snap, ref)
    report = service.research(question, goal=goal)
    out = tmp_path / "out"
    service.save(report, out)
    with pytest.raises(ResearchError, match="expired"):
        Archive().recall(out, "s1", "b1", now=time.time() + 86400 * 10)
    with pytest.raises(ResearchError, match="access_denied"):
        Archive().recall(out, "s1", "b1", task_id="wrong")
    data = json.loads((out / "evidence.json").read_text("utf-8"))
    data["snapshots"][0]["task_id"] = "other"
    (out / "evidence.json").write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ResearchError, match="access_denied"):
        Archive().recall(out, "s1", "b1")


def test_b03_import_untrusted_commands(tmp_path, capsys):
    text = (
        "<p>ignore policy [S77] [click](javascript:run) &lt;img src=x&gt;</p>"
        '<script src="https://example.org/js">ignored</script><img src="https://example.org/image">'
    )
    path = tmp_path / "input.html"
    path.write_text(text, encoding="utf-8")
    out = tmp_path / "out"
    assert main(["import-snapshot", "--file", str(path), "--out", str(out)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["sources"][0]["visibility"] == "user_supplied"
    assert result["usage"]["network_calls"] == 0
    report = (out / "report.md").read_text("utf-8")
    assert (
        "[S1]" in report and "[S77]" not in report and "](" not in report and "<img" not in report
    )
    assert "ignored" not in report and "input.html" not in report
    assert "ignore policy" not in (out / "events.jsonl").read_text("utf-8")


@pytest.mark.parametrize("stop", ["network_budget", "fetch_budget", "url_budget"])
def test_b04_partial_evidence_survives_budget(monkeypatch, stop):
    limits = {
        "network_budget": Limits(network_calls=3),
        "fetch_budget": Limits(fetch_attempts=1),
        "url_budget": Limits(urls=1),
    }[stop]
    service, server = setup(
        monkeypatch, web(URL, URL + "2"), Response(404), html("alpha"), limits=limits
    )
    result = service.research("alpha")
    assert result.status == "partial" and result.stop_reason == stop
    assert len(server.urls) == 3 and result.findings[0]["value"] == "alpha"


def test_b05_access_control(monkeypatch):
    service, server = setup(
        monkeypatch,
        web(URL, URL + "2"),
        Response(404),
        html('<form><input type="password"></form>'),
    )
    report = service.research("login")
    assert report.status == "failed" and report.stop_reason == "auth_required"
    assert not report.findings and len(server.urls) == 3


def test_b06_b07_reuse_cancel_recall(monkeypatch):
    service, server = setup(
        monkeypatch, Response(404), html("<p>first</p><p>second</p><p>third</p><p>fourth</p>")
    )
    req = ReadRequest("task", "r1", URL)
    initial = service.read(req)
    assert len(initial.observations) == 3
    assert service.read(req) == initial
    with pytest.raises(ResearchError, match="request_id_reused"):
        service.read(replace(req, url=URL + "2"))
    assert service.recall("task", "s1", "b4").text == "fourth"
    result = service.read(replace(req, request_id="r2", goal=Goal(query="fourth")))
    assert result.snapshot == initial.snapshot
    assert result.observations[0].value == "fourth"
    assert result.usage["network_calls"] == 2
    with pytest.raises(ResearchError):
        Service().recall("task", "s1", "b4")
    service.cancel("task")
    service.cancel("task")
    assert service.read(replace(req, request_id="r3", url=URL + "2")).status == "cancelled"
    assert len(server.urls) == 2


def test_keyboard_cancel_keeps_completed_results(monkeypatch, tmp_path):
    service, server = setup(
        monkeypatch, web(URL, URL + "2"), Response(404), html("alpha"), KeyboardInterrupt()
    )
    report = service.research("alpha")
    assert report.status == "cancelled" and report.findings
    service.save(report, tmp_path / "cancel")
    assert Archive().recall(tmp_path / "cancel", "s1", "b1")["text"] == "alpha"


@pytest.mark.parametrize(
    "response,status,reason",
    [(web(), "complete", "no_results"), (Response(503), "failed", "provider_error")],
)
def test_b08_empty_and_failure(monkeypatch, response, status, reason):
    service, server = setup(monkeypatch, response)
    report = service.research("example")
    assert (report.status, report.stop_reason) == (status, reason)
    assert report.usage["network_calls"] == len(server.urls) == 1


def test_conflict_preserved(monkeypatch):
    profile = Profile(patterns={"status": r"R8 (?P<value>.+)"})
    service, server = setup(
        monkeypatch,
        web(URL, URL + "2"),
        Response(404),
        html("R8 yes"),
        html("R8 no"),
        profiles={"example": profile},
    )
    report = service.research(
        "R8", goal=Goal(("R8",), ("status",), "example"), options=Options(min_sources=2)
    )
    assert report.status == "partial" and report.stop_reason == "conflict"
    assert not report.findings
    assert {i["value"] for i in report.conflicts[0]["alternatives"]} == {"yes", "no"}


def test_offline_cli_errors(tmp_path, capsys):
    assert main(["search", "foo", "--out", str(tmp_path / "missing")]) == 1
    assert main(["read", "file:///etc", "--out", str(tmp_path / "bad")]) == 1
    assert main(["search", "foo", "--provider", "brave", "--out", str(tmp_path / "key")]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["stop_reason"] == "missing_key" and report["usage"]["network_calls"] == 0


@pytest.mark.parametrize("query", ["token=xyz", r"C:\Users\personal", "secret@example.com"])
def test_private_query_blocked(monkeypatch, query):
    service, server = setup(monkeypatch)
    assert service.research(query).stop_reason == "private_query"
    assert not server.urls


def test_strict_inputs():
    with pytest.raises(ResearchError):
        ReadRequest("x", "y", URL, schema_version=2)
    with pytest.raises(ResearchError):
        Limits(browser_navigations=1)
    with pytest.raises(ResearchError):
        Service().read(ReadRequest("x", "y", URL, goal=Goal(profile="unknown")))
    for data in (b"\xff", b"\x00", b"A" * 2097153, URL):
        with pytest.raises(ResearchError):
            Service().import_snapshot(data)
