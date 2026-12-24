"""Deterministic checks of the real order, transport boundaries and evidence path."""

import json
from unittest.mock import Mock

import pytest

from web_research import CascadeReader, DeepSeekFetch, Goal, Limits, Profile, ResearchError, Service
from web_research.browser import native
from web_research.cascade import Assessment
from web_research.cli import main
from web_research.models import Candidate, Page
from web_research.policy import Context
from web_research.readers import HttpsReader, Response
from web_research.readers.transport import exchange

URL = "https://example.org/article"
RULES = "https://example.org/robots.txt"
API = "https://api.deepseek.com/v1/tools/fetch"
KEY = "synthetic-fixture-only"
GOAL = Goal(query="blueberry")
HTML = Response(200, b"<p>blueberry jam</p>", {"Content-Type": "text/html"})
ALLOWED = Response(404)


def provider(content, url=URL):
    return Response(
        200,
        json.dumps(dict(url=url, content=content)).encode(),
        {"Content-Type": "application/json"},
    )


def rules(text):
    return Response(200, text.encode(), {"Content-Type": "text/plain"})


def run(monkeypatch, replies, *, limits=Limits(), search=False):
    calls = []

    def send(address, **kw):
        calls.append(address)
        if address == API:
            assert json.loads(kw["payload"]) == {"url": URL}
            assert kw["headers"]["Authorization"] == "Bearer " + KEY
        else:
            assert "payload" not in kw and "Authorization" not in kw["headers"]
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def browse(address, timeout):
        assert 0 < timeout <= 30
        calls.append("Chromium " + address)
        return dict(
            page_http=200, stop="ok", stage="observe", text="blueberry preserves", requests=3
        )

    monkeypatch.setattr(native, "_navigate", browse)
    reader = CascadeReader(
        DeepSeekFetch(key=KEY, transport=send), p1=HttpsReader(send, retry_transient=False)
    )
    discovery = Mock()
    discovery.discover.return_value = (Candidate("c1", URL, "Fruit", "fixture", 1),)
    service = Service(reader=reader, limits=limits, provider=discovery)
    report = service.research("blueberry") if search else service.read_url(URL, goal=GOAL)
    assert KEY not in repr(report)
    return calls, report


def test_fetch_hit_ends_both_network_paths(monkeypatch):
    calls, r = run(monkeypatch, [provider("blueberry pie")])
    assert calls == [API] and r.status == "complete"
    assert r.usage["policy_calls"] == r.usage["browser_navigations"] == 0
    assert r.sources[0]["reader"] == "deepseek-fetch-v1"


@pytest.mark.parametrize(
    "reply",
    [
        Response(404),
        Response(429),
        TimeoutError(),
        provider(""),
        provider("unrelated"),
        provider("blueberry", "https://other.example.org/"),
        provider(KEY),
        Response(200, b"broken"),
    ],
)
def test_p1_covers_provider_failures(monkeypatch, reply):
    calls, r = run(monkeypatch, [reply, ALLOWED, HTML])
    assert calls == [API, RULES, URL] and r.status == "complete"
    assert r.findings[0]["value"] == "blueberry jam"
    assert r.usage["fetch_attempts"] == 2


@pytest.mark.parametrize(
    "policy", [rules("User-agent: *\nDisallow: /"), rules("<html>"), Response(301), Response(403)]
)
def test_p1_policy_does_not_gate_native(monkeypatch, policy):
    calls, r = run(monkeypatch, [Response(404), policy], search=True)
    assert calls == [API, RULES, "Chromium " + URL]
    assert r.usage["policy_calls"] == 1 and r.usage["browser_navigations"] == 1
    assert r.status == "complete" and r.sources[0]["reader"] == "native-dom-v1"


@pytest.mark.parametrize(
    "page",
    [
        TimeoutError(),
        Response(503),
        Response(404),
        Response(200, b"<p>unrelated</p>", HTML.headers),
    ],
)
def test_native_follows_p1_without_dynamic_hint_or_retry(monkeypatch, page):
    calls, r = run(monkeypatch, [provider("unrelated"), ALLOWED, page])
    assert calls == [API, RULES, URL, "Chromium " + URL]
    assert r.status == "complete" and r.usage["fetch_attempts"] == 3


@pytest.mark.parametrize("status", [401, 403, 429, 451])
def test_actual_site_refusal_stops(monkeypatch, status):
    calls, r = run(monkeypatch, [Response(404), ALLOWED, Response(status)])
    assert calls == [API, RULES, URL] and r.status == "failed"


def test_respect_budget(monkeypatch):
    calls, r = run(monkeypatch, [Response(404), ALLOWED, Response(404)], limits=Limits(per_url=2))
    assert calls == [API, RULES, URL] and r.stop_reason == "url_budget"
    assert r.usage["browser_navigations"] == 0


def test_site_rate_limit_remains_in_force(monkeypatch):
    calls, r = run(monkeypatch, [Response(404), Response(429)])
    assert calls == [API, RULES] and r.stop_reason == "rate_limited"


def test_deadline_prevents_late_escalation():
    ctx = Context(url=URL)
    first = Mock()

    def late(url, *, context):
        context.deadline = context.now() - 1
        return Page(reason="timeout")

    first.fetch.side_effect = late
    p1, p2 = Mock(), Mock()
    with pytest.raises(ResearchError, match="deadline"):
        CascadeReader(first, p1=p1, p2=p2).fetch(URL, context=ctx)
    p1.fetch.assert_not_called()
    p2.fetch.assert_not_called()


def test_temporary_evaluator_is_replaceable():
    first = Mock()
    first.fetch.return_value = Page("<p>anything</p>")
    other = Mock()
    other.fetch.return_value = Page("<p>blueberry</p>")
    decide = Mock(side_effect=[Assessment("missing"), Assessment()])
    chain = CascadeReader(first, p1=other, p2=Mock(), evaluate=decide)
    assert chain.fetch(URL, context=Context(url=URL)) == other.fetch.return_value
    assert decide.call_count == 2


def test_partial_fields_not_lost():
    first, second, last = Mock(), Mock(), Mock()
    first.fetch.return_value = Page("Year 1991", "text/plain")
    second.fetch.return_value = Page(reason="not_found")
    last.fetch.return_value = Page(reason="browser_timeout")
    profile = Profile(patterns={"year": r"Year (?P<value>\d+)", "name": r"Name (?P<value>\w+)"})
    service = Service(reader=CascadeReader(first, p1=second, p2=last), profiles={"dates": profile})
    report = service.read_url(URL, goal=Goal(required=("year", "name"), profile="dates"))
    assert report.status == "partial" and report.findings[0]["value"] == "1991"


def test_post_never_goes_to_other_origin():
    with pytest.raises(ResearchError, match="invalid_endpoint"):
        exchange(
            None,
            URL,
            route="https",
            context=Context(url=URL),
            accept="application/json",
            token=KEY,
            payload=b"{}",
            classify=lambda _: "",
        )


def test_no_key_or_conflicting_options(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    path = tmp_path / "missing"
    cmd = ["read", URL, "--out", str(path), "--fetch-first", "deepseek"]
    assert main(cmd) == 1
    assert main(cmd + ["--isolated", "auto"]) == 1
    assert not path.exists()


def test_cli_key_file_and_events(tmp_path, monkeypatch):
    key = tmp_path / "secret"
    key.write_text(KEY, encoding="utf8")
    out = tmp_path / "result"
    monkeypatch.setattr("web_research.readers.transport._resolve", lambda *_: None)

    def request(url, headers, *args, payload=None):
        assert url == API and headers["Authorization"] == "Bearer " + KEY
        return provider("blueberry pie")

    monkeypatch.setattr("web_research.readers.transport._request", request)
    assert (
        main(
            [
                "read",
                URL,
                "--fetch-first",
                "deepseek",
                "--fetch-key-file",
                str(key),
                "--out",
                str(out),
            ]
        )
        == 0
    )
    events = (out / "events.jsonl").read_text(encoding="utf8")
    assert "fetch_accepted" in events
    assert all(KEY.encode() not in p.read_bytes() for p in out.rglob("*") if p.is_file())
