"""Real isolation with synthetic documents and an in-memory host transport."""

import hashlib
from unittest.mock import patch

from web_research import Goal, ReadRequest, Service
from web_research.browser.broker import Recipe, Resource, Step
from web_research.browser.isolated import IsolatedReader
from web_research.models import Page
from web_research.policy import Context
from web_research.readers import HttpsReader, Response

URL = "https://example.org/demo/"
JS = """
document.querySelector('#more').onclick = async () =>{
  const data = await (await fetch('rows?page=1')).json();
  document.querySelector('#ready').textContent = data.name + (data.private || '');
  fetch('/untrusted').catch(()=>{});
};
"""
DOC = b"""<p>Loading...</p><button id=more type=button>More</button>
<div id=ready></div><script src="demo.js"></script>"""


def main():
    seen = []

    def transport(url, **kwargs):
        seen.append(url)
        if url.endswith("/robots.txt"):
            return Response(404)
        blob, media = {
            URL: (DOC, "text/html"),
            URL + "demo.js": (JS.encode(), "text/javascript"),
            URL + "rows?page=1": (
                b'{"name":"Apricot", "private":"do-not-copy"}',
                "application/json",
            ),
        }[url]
        return Response(200, blob, {"Content-Type": media})

    plan = Recipe(
        URL,
        (
            Resource(URL + "demo.js", "script", hashlib.sha256(JS.encode()).hexdigest()),
            Resource(URL + "rows?page=1", "json", fields=("name",)),
        ),
        (Step("#ready", "click", "#more", "More"),),
    )
    goal = Goal(query="Apricot")
    with patch.object(HttpsReader, "__init__", lambda self: setattr(self, "transport", transport)):
        svc = Service(reader=IsolatedReader(URL, goal, recipe=plan))
        res = svc.read(ReadRequest("task", "read", URL, goal))
    print(res.stop_reason, res.usage, seen, flush=True)
    assert seen == ["https://example.org/robots.txt", URL, URL + "demo.js", URL + "rows?page=1"]
    assert res.observations[0].quote == "Apricot"
    assert res.usage["browser"]["actions"] == 1
    assert res.usage["browser"]["served"] == 2
    assert res.usage["browser"]["denied"] >= 1
    print("Broker, read-only action, field projection and unlisted path denial OK")
    # A formerly valid control now submits a form. Refuse before firing the click.
    unsafe = Page(
        '<p>Loading...</p><form><button id="more">More</button></form><p id="ready">No</p>',
        origin_status=200,
    )
    ctx = Context(url=URL)
    with patch.object(HttpsReader, "fetch", side_effect=AssertionError("unexpected access")):
        assert IsolatedReader(URL, goal, recipe=plan)._select(unsafe, ctx) is unsafe
    assert ctx.ledger.usage()["browser"]["reason"] == "browser_error"
    print("Unexpected form rejected")


if __name__ == "__main__":
    main()
