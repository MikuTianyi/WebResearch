"""Host-side policy tests never need a browser, WSL, or the network."""

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from web_research import Archive, Goal, ReadRequest, ResearchError, Service
from web_research.browser import isolated
from web_research.browser._linux import command
from web_research.browser.isolated import AdaptiveReader, FetchRecovery, IsolatedReader, ScriptPin
from web_research.cli import main
from web_research.models import Candidate, Page
from web_research.policy import Context
from web_research.readers import HttpsReader, Response

URL = "https://example.org/page"
GOAL = Goal(query="published")
SCRIPT = "document.title='title';"
PIN = ScriptPin("https://example.org/s.js", hashlib.sha256(SCRIPT.encode()).hexdigest())
DYNAMIC = Page("<main>Loading...</main>", origin_status=200)


def reply(**extra):
    template = dict(
        attempts=1,
        denied=0,
        peak_kib=10,
        version="100.0",
        script=False,
        served=0,
        actions=0,
        omitted=False,
        blocks=[["p", "Published in June"]],
    )
    return json.dumps({**template, **extra}).encode()


def fake_worker(monkeypatch, output):
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "test")
    monkeypatch.setenv("WSLENV", "BRAVE_SEARCH_API_KEY")
    monkeypatch.setattr(isolated, "_launcher", lambda: ["synthetic-test"])

    def worker(cmd, **kw):
        assert cmd == ["synthetic-test"]
        assert not {"BRAVE_SEARCH_API_KEY", "WSLENV", "PYTHONPATH"} & kw["env"].keys()
        assert kw["stderr"] == subprocess.DEVNULL and kw["timeout"] <= 25
        return subprocess.CompletedProcess(cmd, 0, output)

    monkeypatch.setattr(subprocess, "run", worker)


@pytest.mark.parametrize(
    "page",
    [
        Page(reason="robots_unknown"),
        Page(reason="robots_denied"),
        Page(reason="restricted"),
        Page(origin_status=302, redirect=URL),
        Page("Loading...", "text/plain", 200),
        Page("<h1>Access denied</h1>", origin_status=200),
        Page("<title>Just a moment...</title><p>Loading...</p>", origin_status=200),
        Page("<h1>Verify you are a human</h1>", origin_status=200),
        Page("<input type=password>", origin_status=200),
    ],
)
def test_access_gate_precedes_even_forced_render(monkeypatch, page):
    monkeypatch.setattr(isolated, "_replay", lambda *_a, **_k: pytest.fail("launched"))
    reader = IsolatedReader(URL, GOAL, strategy="browser", script=PIN)
    assert reader._select(page, Context()) is page


def test_automatic_budget_and_recall(monkeypatch, tmp_path):
    monkeypatch.setattr(HttpsReader, "fetch", lambda *_a, **_k: DYNAMIC)
    fake_worker(monkeypatch, reply())
    reader = IsolatedReader(URL, GOAL)
    with pytest.raises(ResearchError):
        reader.fetch("https://example.org/other", context=Context())
    service = Service(reader=reader)
    report = service.read_url(URL, goal=GOAL)
    assert report.usage["browser_navigations"] == 1
    assert report.usage["browser"]["channel"] == "isolated"
    out = tmp_path / "trial"
    service.save(report, out)
    ref = report.findings[0]["refs"][0]
    row = Archive().recall(out, ref["snapshot_id"], ref["block_id"], task_id=report.task_id)
    assert row["text"] == ref["quote"] == "Published in June"
    with pytest.raises(ResearchError):
        reader.fetch(URL, context=Context())
    ctx = Context()
    ctx.start_isolated_browser()
    with pytest.raises(ResearchError, match="browser_budget"):
        ctx.start_fixture_browser()


def test_omitted_render_blocks_preserve_remaining_evidence(monkeypatch):
    monkeypatch.setattr(HttpsReader, "fetch", lambda *_a, **_k: DYNAMIC)
    fake_worker(monkeypatch, reply(omitted=True))
    service = Service(reader=IsolatedReader(URL, GOAL))
    result = service.read(ReadRequest("trial", "read", URL, GOAL))
    assert (result.status, result.stop_reason) == ("partial", "truncated")
    assert result.snapshot.omitted == ("render_limit",)
    assert result.observations[0].quote == "Published in June"


def test_recover_unreadable_layout_only(monkeypatch):
    page = Page("<table><tr><td><table><tr><td>Published</td></tr></table>", origin_status=200)
    fake_worker(monkeypatch, reply())
    reader = IsolatedReader(URL, GOAL)
    assert reader._select(page, Context()).extractor_version == "isolated-dom-v1"
    empty = Page("<html></html>", origin_status=200)
    assert reader._select(empty, Context()) is empty
    fake_worker(monkeypatch, reply(blocks=[["title", "Nothing"]]))
    assert reader._select(page, Context()) is page


def test_no_upgrade_when_static_visible(monkeypatch):
    monkeypatch.setattr(isolated, "_replay", lambda *_a, **_k: pytest.fail("launched"))
    page = Page("<p>Published in April</p>", origin_status=200)
    assert IsolatedReader(URL, GOAL, script=PIN)._select(page, Context()) is page


@pytest.mark.parametrize(
    "failure",
    [
        "origin_403",
        "origin_404",
        "captcha",
        "unknown",
        "timeout",
        "robots_denied",
        "provider_429",
        404,
    ],
)
def test_recovery_requires_unambiguous_provider_signal(failure):
    with pytest.raises(ResearchError, match="recovery_not_allowed"):
        FetchRecovery(URL, GOAL, failure=failure)


def test_recovery_still_obeys_origin(monkeypatch):
    monkeypatch.setattr(HttpsReader, "fetch", lambda *a, **k: Page(reason="restricted"))
    fake_worker(monkeypatch, b"")
    result = Service(reader=FetchRecovery(URL, GOAL, failure="provider_504")).read(
        ReadRequest("task", "row", URL, GOAL)
    )
    assert result.stop_reason == "restricted" and result.usage["browser_navigations"] == 0
    assert "provider_504" in [e["reason"] for e in result.attempts]


def test_recovery_does_not_multiply_attempts(monkeypatch):
    seen = []

    def peer(url, **kw):
        seen.append(url)
        return Response(404 if url.endswith("robots.txt") else 503)

    monkeypatch.setattr(HttpsReader, "__init__", lambda self: setattr(self, "transport", peer))
    report = Service(reader=FetchRecovery(URL, GOAL, failure="provider_404")).read_url(
        URL, goal=GOAL
    )
    assert report.usage["fetch_attempts"] == seen.count(URL) == 1


@pytest.mark.parametrize("failed", [True, False])
def test_search_browser_budget_and_following_static(monkeypatch, failed):
    class Search:
        def discover(self, q, **kwargs):
            return tuple(
                Candidate("c" + str(i), URL + str(i), "Published", "test", i) for i in range(1, 5)
            )

    def fetch(self, url, *, context):
        if url.endswith("4"):
            return Page("<p>Published in July</p>", origin_status=200)
        return Page(
            "<script>setTimeout(()=>document.body.textContent='Published',100)</script>",
            origin_status=200,
        )

    monkeypatch.setattr(HttpsReader, "fetch", fetch)
    fake_worker(monkeypatch, b"!" if failed else reply())
    service = Service(provider=Search(), reader=AdaptiveReader())
    report = service.research("published")
    assert len(report.usage["browser_runs"]) == 2
    assert report.usage["browser_navigations"] == (None if failed else 2)
    assert report.sources[2]["stop_reason"] == "dynamic_gap"
    assert report.sources[3]["stop_reason"] == "ready"
    assert any(ref["quote"] == "Published in July" for f in report.findings for ref in f["refs"])


def test_search_cli_uses_only_explicit_templates(tmp_path):
    out = tmp_path / "invalid"
    assert (
        main(["search", "question", "--provider", "brave", "--recipe", "films", "--out", str(out)])
        == 1
    )
    assert not out.exists()


@pytest.mark.parametrize(
    "url",
    [
        "https://other.org/s.js",
        "https://example.org:444/s.js",
        "https://example.org/s.js?track=y",
        "https://example.org/s.js#x",
        "https://example.org/a.exe",
        "https://user@example.org/s.js",
        "https://example.org/../s.js",
    ],
)
def test_script_pin_requires_same_origin_and_exact_path(url):
    with pytest.raises(ValueError):
        IsolatedReader(URL, GOAL, script=ScriptPin(url, PIN.digest))


def test_hash_mismatch_fails_closed_without_disclosing_script(monkeypatch):
    reader = IsolatedReader(URL, GOAL, script=PIN)
    monkeypatch.setattr(isolated, "_replay", lambda *_a, **_k: pytest.fail("launched"))
    ctx = Context()
    assert reader._select(DYNAMIC, ctx, cached_script="private-canary") is DYNAMIC
    assert ctx.ledger.events[-1]["reason"] == "script_mismatch"
    assert "private-canary" not in str(ctx.ledger.events)


def test_network_types_and_script_url_policy():
    seen = []

    def transport(url, **kwargs):
        seen.append(url)
        if url.endswith("/robots.txt"):
            return Response(200, b"User-agent: *\nDisallow: /s.js", {"Content-Type": "text/plain"})
        pytest.fail("script fetch after disallow")

    assert (
        isolated._ScriptReader(transport).fetch(PIN.url, context=Context()).reason
        == "robots_denied"
    )
    assert len(seen) == 1

    def allowed(url, **kwargs):
        if url.endswith("/robots.txt"):
            return Response(404)
        return Response(200, SCRIPT.encode(), {"Content-Type": "application/javascript"})

    assert HttpsReader(allowed).fetch(PIN.url, context=Context()).reason == "unsupported_content"
    assert isolated._ScriptReader(allowed).fetch(PIN.url, context=Context()).text == SCRIPT


@pytest.mark.parametrize(
    "payload",
    [
        b"x" * 1048577,
        b'{"blocked":1,"blocked":0}',
        reply(blocks=[["script", "alert()"]]),
        reply(blocks=[["p", "X" * 16385]]),
        reply(attempts=2),
        reply(script=True),
        reply(unexpected="secret"),
        reply(version="secret"),
        reply(denied=True),
    ],
)
def test_untrusted_reply_keeps_original(monkeypatch, payload):
    fake_worker(monkeypatch, payload)
    ctx = Context()
    assert IsolatedReader(URL, GOAL)._select(DYNAMIC, ctx) is DYNAMIC
    assert ctx.ledger.usage()["browser"]["reason"] == "browser_disabled"
    assert "secret" not in str(ctx.ledger.events)


def test_text_cannot_form_own_markup():
    assert (
        isolated._document([["p", "<script>Hello</script>"]])
        == "<p>&lt;script&gt;Hello&lt;/script&gt;</p>"
    )


def test_cli_rejects_partial_pin_before_network_or_directory(tmp_path):
    out = tmp_path / "not-created"
    assert main(["read", URL, "--script-url", PIN.url, "--out", str(out)]) == 1
    assert not out.exists()


def test_missing_launcher_keeps_static_result(monkeypatch):
    monkeypatch.setattr(isolated, "_launcher", lambda: (_ for _ in ()).throw(FileNotFoundError()))
    ctx = Context()
    assert IsolatedReader(URL, GOAL)._select(DYNAMIC, ctx) is DYNAMIC
    assert ctx.ledger.usage()["browser"]["reason"] == "browser_disabled"


def test_boundary_configuration_uses_no_host_mounts(tmp_path, monkeypatch):
    for name in ["pylibs", "browsers", "deps/usr/lib/x86_64-linux-gnu"]:
        (tmp_path / name).mkdir(parents=True)
    monkeypatch.setattr(isolated.os, "getuid", lambda: tmp_path.stat().st_uid, raising=False)
    original = isolated.os.readlink

    def ns(link, *args, **kwargs):
        return "ns" if str(link).startswith("/proc/self/ns/") else original(link, *args, **kwargs)

    monkeypatch.setattr(isolated.os, "readlink", ns)
    args = command(tmp_path, "marker")
    assert all(
        x in args
        for x in (
            "--unshare-all",
            "--unshare-user",
            "--clearenv",
            "--die-with-parent",
            "NoNewPrivileges=yes",
            "RestrictAddressFamilies=AF_UNIX AF_NETLINK",
            "MemoryMax=1536M",
            "TasksMax=96",
        )
    )
    assert not {"--share-net", "--bind", "--bind-try", "--dev-bind"} & set(args)
    for i, arg in enumerate(args):
        if arg == "--ro-bind":
            assert args[i + 1] not in {"/", "/mnt", "/home", str(Path.home()), str(Path.cwd())}
