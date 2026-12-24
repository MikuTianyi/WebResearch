"""All transport tests inject a deterministic HTTPS peer. No browser installation required."""

import hashlib
import json

import pytest

from web_research import Goal, ResearchError
from web_research.browser.broker import Broker, Recipe, Resource, Step
from web_research.browser.isolated import IsolatedReader, ScriptPin
from web_research.browser.recipes import RECIPES
from web_research.cli import main
from web_research.models import Limits, Page
from web_research.policy import Context, Ledger
from web_research.readers import HttpsReader, Response

URL = "https://example.org/demo/"
DATA = Resource(URL + "rows?year=2015", "json", fields=("rows.name", "rows.credit.name"))
JS = Resource(URL + "app.js", "script", hashlib.sha256(b"expected").hexdigest())
STEP = Step(".row", "click", "#more", "More")
PLAN = Recipe(URL, (JS, DATA), (STEP,))


def peer(monkeypatch, body=b"{}", media="application/json", status=200, robots=None):
    seen = []

    def transport(url, *, headers, timeout):
        assert not set(headers) & {"Cookie", "Authorization", "Referer"}
        seen.append(url)
        if url.endswith("/robots.txt"):
            return (
                Response(404)
                if robots is None
                else Response(200, robots, {"Content-Type": "text/plain"})
            )
        return Response(status, body, {"Content-Type": media, "Location": URL + "other"})

    monkeypatch.setattr(HttpsReader, "__init__", lambda self: setattr(self, "transport", transport))
    return seen


def test_bound_templates(tmp_path):
    for name, plan in RECIPES.items():
        assert len(plan.wire(plan.document)["grants"]) <= 4
        with pytest.raises(ResearchError):
            IsolatedReader(URL, Goal(), recipe=plan)
        out = tmp_path / name
        assert main(["read", URL, "--isolated", "auto", "--recipe", name, "--out", str(out)]) == 1
        assert not out.exists()
    with pytest.raises(ResearchError):
        IsolatedReader(URL, Goal(), script=ScriptPin(JS.url, JS.digest), recipe=PLAN)


@pytest.mark.parametrize(
    "item",
    [
        Resource("https://elsewhere.org/data", "json", fields=("name",)),
        Resource(URL + "app.js", "script"),
        Resource(URL + "app.css", "style", "wrong"),
        Resource(URL + "app.js", "post"),
        Resource(URL + "rows", "json"),
        Resource(URL + "rows#view", "json", fields=("name",)),
        Resource(URL + "../data", "json", fields=("name",)),
        Resource(URL + "p", "json", fields=("*",)),
    ],
)
def test_invalid_grants(item):
    with pytest.raises(ResearchError):
        Recipe(URL, (item,), (STEP,)).wire(URL)


@pytest.mark.parametrize(
    "steps",
    [
        (),
        (STEP,) * 3,
        (Step(".row", "submit"),),
        (Step(".row", "click", "a", ""),),
        (Step(".row", count=0),),
        (Step(".row", fragment="x"),),
        (Step("x;alert(1)"),),
    ],
)
def test_reviewed_actions_only(steps):
    with pytest.raises(ResearchError):
        Recipe(URL, (JS,), steps).wire(URL)


@pytest.mark.parametrize(
    "frame", [b"?2\n", b"?-1\n", b"?0?1\n", b"?0\n\n", b"?http://localhost\n", b"?01\n", b"?1"]
)
def test_invalid_frames_dispatch_nothing(monkeypatch, frame):
    seen = peer(monkeypatch)
    with pytest.raises(ResearchError, match="browser_protocol"):
        Broker(PLAN, Context(url=URL)).respond(frame)
    assert not seen


def test_only_named_json_fields_and_one_use(monkeypatch):
    seen = peer(
        monkeypatch,
        b'{"rows":[{"name":"Release","private":"no","credit":{"name":"A","id":8}}],"debug":true}',
    )
    ctx = Context(url=URL)
    broker = Broker(PLAN, ctx)
    data = json.loads(json.loads(broker.respond(b"?1\n")))
    assert data == {"rows": [{"name": "Release", "credit": {"name": "A"}}]}
    with pytest.raises(ResearchError):
        broker.respond(b"?1\n")
    assert seen == ["https://example.org/robots.txt", DATA.url]
    assert ctx.ledger.usage()["network_calls"] == 2
    assert "year=" not in str(ctx.ledger.events)


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (b'{"rows":[],"rows":[]}', "resource_schema"),
        (b'{"rows":[{"name":{"password":"secret"}}]}', "resource_schema"),
        (b'{"rows":[{"unrelated":1}]}', "resource_schema"),
        (b"[" * 6000, "resource_schema"),
        (b"x" * (512 * 1024 + 1), "too_large"),
    ],
)
def test_resource_shape_and_size(monkeypatch, body, reason):
    peer(monkeypatch, body)
    with pytest.raises(ResearchError, match=reason):
        DATA.load(Context(url=URL))


@pytest.mark.parametrize(
    ("status", "reason"),
    [(403, "restricted"), (302, "redirect_pending"), (401, "auth_required"), (429, "rate_limited")],
)
def test_no_retries_around_refusals(monkeypatch, status, reason):
    seen = peer(monkeypatch, status=status)
    ctx = Context(url=URL)
    with pytest.raises(ResearchError, match=reason):
        DATA.load(ctx)
    assert len(seen) == 2
    if status != 302:
        with pytest.raises(ResearchError, match=reason):
            JS.load(ctx)
        assert len(seen) == 2


def test_resources_share_policy_and_budget(monkeypatch):
    seen = peer(monkeypatch, robots=b"User-agent: *\nDisallow: /demo/")
    with pytest.raises(ResearchError, match="robots_denied"):
        JS.load(Context(url=URL))
    assert len(seen) == 1
    with pytest.raises(ResearchError, match="network_budget"):
        DATA.load(Context(Ledger(Limits(network_calls=0)), URL))
    assert len(seen) == 1


def test_script_pin_is_mandatory_even_for_requested_resource(monkeypatch):
    peer(monkeypatch, b"changed", "text/javascript")
    with pytest.raises(ResearchError, match="resource_mismatch"):
        JS.load(Context(url=URL))


def test_recipe_cannot_override_initial_gate(monkeypatch):
    from web_research.browser import isolated

    monkeypatch.setattr(isolated, "_replay", lambda *_a, **_k: pytest.fail("launched"))
    for page in (
        Page("Access denied", origin_status=200),
        Page(reason="robots_denied"),
        Page(origin_status=403),
    ):
        assert (
            IsolatedReader(URL, Goal(), recipe=PLAN, strategy="browser")._select(
                page, Context(url=URL)
            )
            is page
        )
