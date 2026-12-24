"""One local fallback per process. The host owns the upstream fetch and credentials."""

import json
import os
import sys

from web_research import CascadeReader, Limits, ResearchError, Service
from web_research.browser.native import NativeReader
from web_research.readers import HttpsReader


class Stage:
    def __init__(self, name, reader):
        self.name = name
        self.reader = reader

    def note(self, reason):
        if sys.argv[1:] == ["--trace"]:
            print(f"{self.name}:{reason}", file=sys.stderr, flush=True)

    def fetch(self, url, *, context):
        self.note("start")
        try:
            page = self.reader.fetch(url, context=context)
        except ResearchError as exc:
            self.note(exc.reason)
            raise
        except OSError:
            self.note("transport_error")
            raise
        self.note(page.reason or "received")
        return page


def recover(request):
    if not isinstance(request, dict) or set(request) - {"route"} != {"url", "budgetMs"}:
        raise ValueError
    budget = request["budgetMs"]
    if type(budget) is not int or not 1 <= budget <= 30_000:
        raise ValueError
    route = request.get("route", "cascade")
    if route not in ("cascade", "browser"):
        raise ValueError
    compat = os.environ.get("WEBRESEARCH_P2_MODE") == "compat"
    browser = Stage("p2", NativeReader(compat=True) if compat else NativeReader())
    static = Stage("p1", HttpsReader(retry_transient=False))
    if route == "browser":
        reader = browser
    else:
        reader = CascadeReader(p1=static, p2=browser)
    service = Service(
        reader=reader,
        limits=Limits(url_ms=budget, deadline_ms=budget),
    )
    result = service.fetch_url(request["url"])
    if result.status not in {"complete", "partial"} or not result.content.strip():
        return {"ok": False}
    return {
        "ok": True,
        "reader": result.reader,
        "content": result.content,
        "truncated": result.status == "partial",
    }


def main():
    try:
        data = sys.stdin.buffer.read(65537)
        if len(data) > 65536:
            raise ValueError
        reply = recover(json.loads(data.decode("utf-8")))
    except (ResearchError, ValueError, RecursionError, OSError):
        reply = {"ok": False}
    sys.stdout.buffer.write(json.dumps(reply, ensure_ascii=False).encode("utf-8"))


if __name__ == "__main__":
    main()
