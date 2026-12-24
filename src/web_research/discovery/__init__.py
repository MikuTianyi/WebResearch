"""Explicit, environment-configured Brave search and deterministic candidate ranking."""

from __future__ import annotations

import json
import os
import re
from dataclasses import replace
from urllib.parse import urlencode, urlsplit

from ..models import Candidate, Goal, ResearchError, validate_text
from ..readers import validate_url
from ..readers.transport import MAX_BODY, exchange

_ENDPOINT = "https://api.search.brave.com/res/v1/web/search"


def _deduplicate(candidates):
    unique = {}
    for item in candidates:
        key = validate_url(item.url)
        if key in unique:
            old = unique[key]
            best = min((old, item), key=lambda c: c.rank)
            item = replace(best, queries=tuple(sorted(set(old.queries + item.queries))))
        unique[key] = item
    return tuple(unique.values())


def rank_candidates(candidates, goal: Goal) -> tuple[Candidate, ...]:
    """Exact identifiers first. Preserve provider ranks and all discovery paths."""
    words = set(re.findall(r"\w+", goal.query.casefold()))
    anchors = [
        re.compile(r"(?<![0-9a-z])" + re.escape(a.casefold()) + r"(?![0-9a-z])")
        for a in goal.anchors
    ]

    def score(item):
        text = (item.title + " " + item.url).casefold()
        exact = sum(bool(pattern.search(text)) for pattern in anchors)
        title_hits = sum(word in item.title.casefold() for word in words)
        return -exact, -title_hits, item.rank, item.url

    first, rest, hosts = [], [], set()
    for item in sorted(_deduplicate(candidates), key=score):
        host = urlsplit(validate_url(item.url)).hostname
        (rest if host in hosts else first).append(item)
        hosts.add(host)
    return tuple(first + rest)


def _candidates(data, limit, context):
    if not isinstance(data, dict) or not isinstance(data.get("web"), dict):
        raise ResearchError("provider_malformed")
    rows = data["web"].get("results")
    if not isinstance(rows, list):
        raise ResearchError("provider_malformed")
    items = []
    for rank, row in enumerate(rows[:limit], 1):
        if not isinstance(row, dict):
            context.note("invalid_candidate")
            continue
        url, title, snippet = row.get("url"), row.get("title"), row.get("description", "")
        try:
            validate_text(url, 4096)
            validate_url(url)
            validate_text(title, 512)
            if not isinstance(snippet, str):
                raise ResearchError("invalid_snippet")
        except ResearchError:
            context.note("invalid_candidate")
            continue
        query_id = context.state["brave_query"]
        items.append(
            Candidate(f"q{query_id}c{rank}", url, title, "brave", rank, snippet[:2000], (query_id,))
        )
    if rows and not items:
        raise ResearchError("provider_malformed")
    return _deduplicate(items)


def _params(query, locale, limit):
    validate_text(query, 600)
    if type(limit) is not int or not 1 <= limit <= 5 or len(query.split()) > 75:
        raise ResearchError("invalid_query")
    if not isinstance(locale, str) or not re.fullmatch(r"[a-zA-Z]{2,3}(?:-[a-zA-Z]{2,4})?", locale):
        raise ResearchError("invalid_locale")
    language = locale.lower().split("-")[0]
    if language == "zh":
        language = (
            "zh-hant" if locale.lower() in {"zh-tw", "zh-hk", "zh-mo", "zh-hant"} else "zh-hans"
        )
    return urlencode(
        {
            "q": query,
            "count": limit,
            "search_lang": language,
            "country": "ALL",
            "result_filter": "web",
            "text_decorations": "false",
            "spellcheck": "false",
        }
    )


class BraveProvider:
    def __init__(self, transport=None):
        self.transport = transport

    def discover(self, query: str, *, limit: int, locale: str, context) -> tuple[Candidate, ...]:
        context.check()
        if context.state.get("brave_paused"):
            raise ResearchError("provider_rate_limited")
        url = _ENDPOINT + "?" + _params(query, locale, limit)
        key = os.environ.get("BRAVE_SEARCH_API_KEY", "")
        if not key:
            raise ResearchError("missing_key")
        if not re.fullmatch(r"[!-~]{1,1024}", key):
            raise ResearchError("invalid_key")
        context.state["brave_query"] = context.state.get("brave_query", 0) + 1
        candidates = ()

        def classify(response):
            nonlocal candidates
            if response.status != 200:
                if response.status == 429:
                    context.state["brave_paused"] = True
                    return "provider_rate_limited"
                return "provider_auth" if response.status in (401, 403) else "provider_error"
            if (
                len(response.body) > MAX_BODY
                or response.header("Content-Encoding").strip().lower() not in ("", "identity")
                or response.header("Content-Type").partition(";")[0].lower().strip()
                != "application/json"
            ):
                return "provider_malformed"
            try:
                data = json.loads(response.body.decode("utf-8"))
                candidates = _candidates(data, limit, context)
            except (ValueError, RecursionError):
                return "provider_malformed"
            return ""

        try:
            _, reason = exchange(
                self.transport,
                url,
                context=context,
                route="search",
                accept="application/json",
                token=key,
                classify=classify,
            )
        except ResearchError as exc:
            if exc.reason not in {"dns_error", "dns_busy", "non_public_address", "timeout"}:
                raise
            reason = exc.reason
        if reason:
            if reason == "timeout":
                reason = "provider_timeout"
            raise ResearchError(reason if reason.startswith("provider_") else "provider_error")
        return candidates
