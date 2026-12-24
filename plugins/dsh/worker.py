"""One local fallback per process. The host owns the upstream fetch and credentials."""

import json
import sys

from web_research import CascadeReader, Limits, ResearchError, Service


def recover(request):
    if not isinstance(request, dict) or set(request) != {"url", "budgetMs"}:
        raise ValueError
    budget = request["budgetMs"]
    if type(budget) is not int or not 1 <= budget <= 30_000:
        raise ValueError
    service = Service(
        reader=CascadeReader(),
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
