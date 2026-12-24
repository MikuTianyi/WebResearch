"""Exercise the shipped worker with real routing and no external I/O."""

import io
import json
import runpy
import socket
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from web_research import DeepSeekFetch
from web_research.browser.native import NativeReader
from web_research.models import Page
from web_research.readers import HttpsReader

WORKER = Path(__file__).resolve().parents[1] / "worker.py"
URL = "https://example.org/doc?q=public"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("upstream API or live network used")

    monkeypatch.setattr(DeepSeekFetch, "__init__", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)


def invoke(monkeypatch, data):
    stream = io.BytesIO()
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(data)))
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(buffer=stream))
    runpy.run_path(str(WORKER), run_name="__main__")
    return json.loads(stream.getvalue())


@pytest.mark.parametrize(
    "first,second,expected",
    [
        (Page("<p>静态正文</p>"), None, ("static-v1", "静态正文", False)),
        (
            Page("<p>Loading...</p>"),
            Page("Dynamic", "text/plain", 200, extractor_version="native-dom-v1"),
            ("native-dom-v1", "Dynamic", False),
        ),
        (
            Page("<p>Partial</p>", render_omitted=True),
            Page(reason="browser_disabled"),
            ("static-v1", "Partial", True),
        ),
        (Page(reason="restricted"), None, None),
        (Page(reason="timeout"), Page(reason="browser_error"), None),
    ],
)
def test_order(monkeypatch, tmp_path, first, second, expected):
    monkeypatch.chdir(tmp_path)
    p1, p2 = Mock(return_value=first), Mock(return_value=second)
    monkeypatch.setattr(HttpsReader, "fetch", p1)
    monkeypatch.setattr(NativeReader, "fetch", p2)
    reply = invoke(monkeypatch, json.dumps({"url": URL, "budgetMs": 9000}).encode())
    assert p1.call_count == 1 and p1.call_args.args == (URL,)
    assert p1.call_args.kwargs["context"].ledger.limits.url_ms == 9000
    assert p2.call_count == int(second is not None)
    if second is not None:
        assert p2.call_args.args == (URL,)
    if expected:
        reader, content, truncated = expected
        assert reply == dict(ok=True, reader=reader, content=content, truncated=truncated)
    else:
        assert reply == {"ok": False}
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "data",
    [
        b"not JSON",
        b"x" * 65537,
        b'{"url":"file:///example","budgetMs":500}',
        b'{"url":"https://localhost/","budgetMs":500}',
        b'{"url":"https://example.org/","budgetMs":true}',
        b'{"url":"https://example.org/","budgetMs":500,"key":"ignored"}',
    ],
)
def test_invalid_request(monkeypatch, data):
    assert invoke(monkeypatch, data) == {"ok": False}


def test_direct_browser(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["worker.py", "--trace"])
    monkeypatch.setattr(HttpsReader, "fetch", Mock(side_effect=AssertionError))
    p2 = Mock(
        return_value=Page("Rendered article", "text/plain", 200, extractor_version="native-dom-v1")
    )
    monkeypatch.setattr(NativeReader, "fetch", p2)
    request = {"url": URL, "budgetMs": 9000, "route": "browser"}
    reply = invoke(monkeypatch, json.dumps(request).encode())
    assert reply["reader"] == "native-dom-v1"
    assert capsys.readouterr().err.splitlines() == ["p2:start", "p2:received"]
    request["route"] = "unknown"
    assert invoke(monkeypatch, json.dumps(request).encode()) == {"ok": False}
    assert p2.call_count == 1


def test_truncated_static_escalates_once(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["worker.py", "--trace"])
    p1 = Mock(return_value=Page("<p>Short</p>", render_omitted=True))
    p2 = Mock(
        return_value=Page("Full article", "text/plain", 200, extractor_version="native-dom-v1")
    )
    monkeypatch.setattr(HttpsReader, "fetch", p1)
    monkeypatch.setattr(NativeReader, "fetch", p2)
    request = {"url": URL, "budgetMs": 7000, "route": "cascade"}
    assert invoke(monkeypatch, json.dumps(request).encode())["reader"] == "native-dom-v1"
    assert capsys.readouterr().err.splitlines() == [
        "p1:start",
        "p1:received",
        "p2:start",
        "p2:received",
    ]


@pytest.mark.parametrize(
    "mode,expected", [("compat", True), ("standard", False), ("unknown", False)]
)
def test_p2_policy_comes_from_host(monkeypatch, mode, expected):
    monkeypatch.setenv("WEBRESEARCH_P2_MODE", mode)
    seen = []

    def browser(self, url, *, context):
        seen.append(self.compat)
        return Page("Browser article", "text/plain", 200, extractor_version="native-dom-v1")

    monkeypatch.setattr(NativeReader, "fetch", browser)
    request = {"url": URL, "budgetMs": 6000, "route": "browser"}
    assert invoke(monkeypatch, json.dumps(request).encode())["ok"]
    assert not invoke(monkeypatch, json.dumps(dict(request, compat=True)).encode())["ok"]
    assert seen == [expected]
