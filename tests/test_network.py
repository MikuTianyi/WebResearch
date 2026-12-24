"""Offline acceptance tests. Even DNS lookups here use synthetic addresses."""

import io
import json
import socket
import ssl
import urllib.robotparser
from urllib.parse import parse_qs, urlsplit

import pytest

from web_research.discovery import BraveProvider, rank_candidates
from web_research.models import Candidate, Goal, Limits, ResearchError
from web_research.policy import Context, Ledger
from web_research.readers import HttpsReader, Response, validate_url

ROOT = "https://example.org"
URL = ROOT + "/news?q=yes"
RULES = ROOT + "/robots.txt"
OK = Response(200, b"<p>OK</p>", {"Content-Type": "text/html; charset=utf-8"})
EMPTY = Response(404)


def rules(text):
    return Response(200, text.encode(), {"Content-Type": "text/plain"})


class Clock:
    def __init__(self):
        self.events, self.notes, self.state, self.t = [], [], {}, 0

    def check(self):
        if self.remaining() <= 0:
            raise ResearchError("deadline")

    def remaining(self):
        return 10 - self.t

    def wait(self, seconds):
        self.t += seconds
        self.check()

    def now(self):
        return self.t

    def dispatch(self, route):
        self.check()
        self.events.append({"route": route})
        return len(self.events) - 1

    def preflight(self, route):
        self.check()

    def finish(self, index, **values):
        self.events[index].update(values)

    def note(self, reason):
        self.notes.append(reason)


class Wire:
    def __init__(self, *replies):
        self.replies = iter(replies)
        self.calls = []

    def __call__(self, url, *, headers, timeout):
        self.calls.append((url, headers, timeout))
        reply = next(self.replies)
        if isinstance(reply, Exception):
            raise reply
        return reply

    @property
    def urls(self):
        return [call[0] for call in self.calls]


@pytest.mark.parametrize(
    "url",
    [
        "http://example.org",
        "https://bad@example.org",
        "https://@example.org",
        "https://example.org:4432",
        "https://example.org:",
        "https://exam\nple.org",
        "https://example.org/page%0D%0A",
        "https://example.org/page%00",
        "https://example.org\\foo",
        "https://x.test%00.org",
        "https://.example.org",
        "https://127.0.0.1",
        "https://127.1",
        "https://[::1]",
        "https://[::ffff:127.0.0.1]",
        "https://[ff02::1]",
        "https://169.254.169.254",
        "https://10.0.0.1",
        "https://localhost",
        "https://0x7f000001",
        "https://2130706433",
        "https://[::1",
        "https://[::1]bad",
    ],
)
def test_blocked_input(url):
    with pytest.raises(ResearchError):
        validate_url(url)


def test_mixed_dns_blocks_dispatch(monkeypatch):
    def resolve(*args, **kwargs):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))
            for ip in ("8.8.8.8", "192.168.1.1")
        ]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    ctx = Clock()
    assert HttpsReader().fetch(URL, context=ctx).reason == "non_public_address"
    assert not ctx.events


def test_transport_pins_public_dns_keeps_host_and_sni(monkeypatch):
    """Socket and TLS fakes, exercising actual stdlib HTTP serialization."""
    ips, names, payloads, hosts = [], [], [], []
    replies = iter(
        [
            b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n",
            b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 2\r\n\r\nOK",
        ]
    )

    class Socket:
        def __init__(self, *args):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def settimeout(self, seconds):
            assert 0 < seconds <= 6

        def connect(self, endpoint):
            ips.append(endpoint)

        def makefile(self, mode):
            return io.BytesIO(next(replies))

        def sendall(self, data):
            payloads.append(data)

        def close(self):
            pass

    class TLS:
        def __init__(self, protocol):
            assert protocol == ssl.PROTOCOL_TLS_CLIENT

        def load_default_certs(self):
            pass

        def wrap_socket(self, sock, server_hostname):
            names.append(server_hostname)
            return sock

    def resolve(host, port, *, type):
        hosts.append(host)
        return [(socket.AF_INET, type, 6, "", ("8.8.8.8", port))]

    monkeypatch.setattr(socket, "socket", Socket)
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(ssl, "SSLContext", TLS)
    monkeypatch.setenv("HTTPS_PROXY", "https://proxy.invalid")
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "simulated-value")
    ctx = Context()
    assert HttpsReader().fetch(URL + "#tab", context=ctx).text == "OK"
    assert ips == [("8.8.8.8", 443)] * 2
    assert names == hosts == ["example.org"] * 2
    assert payloads[-1].startswith(b"GET /news?q=yes HTTP/1.1")
    assert b"Host: example.org\r\n" in payloads[-1]
    assert not any(b"simulated-value" in request for request in payloads)
    assert ctx.ledger.usage()["bytes"] == 2


@pytest.mark.parametrize(
    "limits", [Limits(network_calls=0), Limits(fetch_attempts=0), Limits(per_url=0)]
)
def test_budget_denied_before_dns(limits):
    ctx = Context(Ledger(limits))
    with pytest.raises(ResearchError, match="budget"):
        HttpsReader().fetch(URL, context=ctx)
    assert not ctx.ledger.events


@pytest.mark.parametrize(
    "policy",
    [
        "User-agent: *\nDisallow: /news",
        "User-agent: *\nDisallow: /*?q=yes$",
        "User-agent: WebResearch\nDisallow: /n%65ws",
        "User-agent: *\nAllow: /\nDisallow: /news",
    ],
)
def test_robots_denied(policy):
    transport = Wire(rules(policy))
    result = HttpsReader(transport).fetch(URL, context=Clock())
    legacy = not hasattr(urllib.robotparser, "normalize_uri")
    uncertain = legacy and ("%" in policy or "$" in policy)
    assert result.reason == ("robots_unknown" if uncertain else "robots_denied")
    assert transport.urls == [RULES]


@pytest.mark.parametrize("status", [301, 403, 503])
def test_indeterminate_policy(status):
    transport = Wire(Response(status))
    assert HttpsReader(transport).fetch(URL, context=Clock()).reason
    assert transport.urls == [RULES]


@pytest.mark.parametrize(
    "policy",
    [
        "Bad Gateway",
        "Disallow: /news",
        "User-agent: *\nCrawl-Delay: 0.5",
        "User-agent: *\nRequest-rate: 1/" + "9" * 512,
        "User-agent: *\nDisallow /news",
        "User-agent: *\nDisallow: /news$bad",
    ],
)
def test_unknown_policy_fails_closed(policy):
    transport = Wire(rules(policy))
    assert HttpsReader(transport).fetch(URL, context=Clock()).reason == "robots_unknown"
    assert transport.urls == [RULES]


def test_explicit_robots_fetch_is_one_request():
    transport = Wire(rules("User-agent: *\nDisallow: /"))
    assert HttpsReader(transport).fetch(RULES, context=Clock()).text
    assert transport.urls == [RULES]


def test_robots_cache_and_fragment():
    transport = Wire(rules("User-agent: *\nDisallow: /\nAllow: /news\nCrawl-delay: 1"), OK, OK)
    ctx = Clock()
    reader = HttpsReader(transport)
    assert reader.fetch(URL + "#tab", context=ctx).text == "<p>OK</p>"
    assert reader.fetch(URL + "&v=2", context=ctx).text
    assert transport.urls == [RULES, URL, URL + "&v=2"]
    assert [event["route"] for event in ctx.events] == ["robots", "https", "https"]
    assert ctx.t >= 1


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        (Response(401), "auth_required"),
        (Response(403), "restricted"),
        (Response(404), "not_found"),
        (Response(429), "rate_limited"),
        (ssl.SSLCertVerificationError(), "tls_error"),
        (Response(200, b"", {"Content-Type": "image/jpeg"}), "unsupported_content"),
        (Response(200, b"", {"Content-Encoding": "gzip"}), "unsupported_encoding"),
        (Response(200, b"\xff", {"Content-Type": "text/plain; charset=utf-8"}), "charset_error"),
        (Response(200, b"x" * (2**21 + 1), OK.headers), "too_large"),
    ],
)
def test_denied_no_retry(reply, reason):
    transport = Wire(EMPTY, reply)
    ctx = Clock()
    page = HttpsReader(transport).fetch(URL, context=ctx)
    assert page.reason == reason and not page.text
    assert transport.urls == [RULES, URL]
    assert ctx.events[-1]["reason"] == reason


def test_cooldown():
    ctx, transport = Clock(), Wire(EMPTY, Response(429, headers={"Retry-After": "60"}))
    reader = HttpsReader(transport)
    assert reader.fetch(URL, context=ctx).reason == "rate_limited"
    assert reader.fetch(ROOT + "/second", context=ctx).reason == "rate_limited"
    assert transport.urls == [RULES, URL]


def test_redirect_policy():
    transport = Wire(EMPTY, Response(302, headers={"Location": "https://other.org/"}))
    page = HttpsReader(transport).fetch(URL, context=Clock())
    assert page.reason == "redirect_pending" and page.redirect == "https://other.org/"
    assert transport.urls == [RULES, URL]


def test_retry_consumes_budget():
    transport = Wire(EMPTY, Response(503), OK)
    ctx = Clock()
    assert HttpsReader(transport).fetch(URL, context=ctx).text
    assert transport.urls == [RULES, URL, URL]
    assert ctx.t > 0


def test_retry_after_on_final_attempt_blocks_new_requests():
    transport = Wire(EMPTY, Response(503), Response(503, headers={"Retry-After": "60"}))
    reader, ctx = HttpsReader(transport), Clock()
    assert reader.fetch(URL, context=ctx).reason == "transient"
    assert reader.fetch(URL + "2", context=ctx).reason == "transient"
    assert transport.urls == [RULES, URL, URL]


def test_deadline_total():
    ctx = Clock()
    transport = Wire(EMPTY, TimeoutError())

    def slow(*args, **kwargs):
        if len(transport.calls) == 1:
            ctx.t = 10
        return transport(*args, **kwargs)

    with pytest.raises(ResearchError, match="deadline"):
        HttpsReader(slow).fetch(URL, context=ctx)
    assert transport.urls == [RULES, URL]


def brave(results):
    return Response(
        200,
        json.dumps({"web": {"results": results}}).encode(),
        {"Content-Type": "application/json"},
    )


def discover(transport, ctx):
    return BraveProvider(transport).discover("工具甲 3.1", limit=5, locale="zh-CN", context=ctx)


def test_provider_mapping(monkeypatch):
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "simulated-value")
    ctx = Clock()
    transport = Wire(
        brave(
            [
                {"title": "First", "url": URL},
                {"title": "Repeat", "url": URL},
                {"title": "Second", "url": ROOT + "/item", "description": "hint"},
                {"title": "Missing"},
                {"title": "Invalid", "url": "file:///page"},
            ]
        )
    )
    items = discover(transport, ctx)
    assert [item.rank for item in items] == [1, 3]
    assert items[1].snippet == "hint" and items[1].provider == "brave"
    assert len(ctx.notes) >= 2
    url, headers, _ = transport.calls[0]
    assert url.startswith("https://api.search.brave.com/res/v1/web/search?")
    assert headers["X-Subscription-Token"] == "simulated-value"
    assert parse_qs(urlsplit(url).query)["q"] == ["工具甲 3.1"]
    assert "simulated-value" not in repr(ctx.events) + url
    assert discover(Wire(brave([])), Clock()) == ()


def test_candidate_paths_survive_two_discoveries(monkeypatch):
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "simulated-value")
    ctx = Clock()
    reply = brave([{"title": "First", "url": URL}])
    wire = Wire(reply, reply)
    items = rank_candidates(discover(wire, ctx) + discover(wire, ctx), Goal())
    assert len(items) == 1 and items[0].queries == (1, 2)


def test_malformed_candidates_are_not_valid_empty_search(monkeypatch):
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "simulated-value")
    with pytest.raises(ResearchError, match="provider_malformed"):
        discover(Wire(brave([{"title": "No address"}])), Clock())


def test_missing_key(monkeypatch):
    monkeypatch.delenv("BRAVE_SEARCH_API_KEY", raising=False)
    ctx = Clock()
    with pytest.raises(ResearchError, match="missing_key"):
        discover(Wire(), ctx)
    assert not ctx.events


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        (Response(403), "provider_auth"),
        (Response(429), "provider_rate_limited"),
        (Response(302, headers={"Location": URL}), "provider_error"),
        (Response(200, b"{", {"Content-Type": "application/json"}), "provider_malformed"),
        (TimeoutError(), "provider_timeout"),
    ],
)
def test_search_failure_is_not_origin_failure(monkeypatch, reply, reason):
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "simulated-value")
    ctx = Clock()
    with pytest.raises(ResearchError, match=reason):
        discover(Wire(reply), ctx)
    assert ctx.events[0].get("origin_status") is None
    assert ctx.events[0].get("provider_status") == getattr(reply, "status", None)


def test_rank_exact_identity_and_multiple_hosts():
    candidates = (
        Candidate("a", URL, "R7", "fixture", 3, queries=(1,)),
        Candidate("b", ROOT + "/archive", "R9", "fixture", 1),
        Candidate("c", URL, "R7", "fixture", 2, queries=(2,)),
        Candidate("d", "https://other.org/", "R9", "fixture", 4),
    )
    items = rank_candidates(candidates, Goal(anchors=("R7",)))
    assert [item.rank for item in items] == [2, 4, 1]
    assert set(items[0].queries) == {1, 2}
