"""One task-wide budget shared by discovery, policy retrieval and page reads."""

import time
from dataclasses import dataclass, field
from threading import Event

from .models import Limits, ResearchError


@dataclass
class Ledger:
    limits: Limits = Limits()
    clock: object = time
    cancelled: Event = field(default_factory=Event)
    events: list = field(default_factory=list)
    state: dict = field(default_factory=dict)
    views: set = field(default_factory=set)
    counts: dict = field(default_factory=dict)

    def __post_init__(self):
        self.start = self.clock.monotonic()

    def usage(self):
        usage = dict(
            search_calls=self.counts.get("search", 0),
            fetch_attempts=self.counts.get("https", 0),
            policy_calls=self.counts.get("robots", 0),
            network_calls=sum(self.counts.values()),
            bytes=sum(e.get("bytes", 0) for e in self.events),
            elapsed_ms=int((self.clock.monotonic() - self.start) * 1000),
            browser_navigations=0,
            model_calls=0,
            cost=None,
        )
        for event in self.events:
            if event["route"] in {"fixture_browser", "isolated_browser"}:
                count = event.get("navigations")
                previous = usage["browser_navigations"]
                usage["browser_navigations"] = (
                    previous + count if count is not None and previous is not None else None
                )
                usage["browser"] = {
                    key: event.get(key)
                    for key in (
                        "reason",
                        "channel",
                        "version",
                        "actions",
                        "served",
                        "elapsed_ms",
                        "cleanup_failed",
                        "peak_kib",
                        "denied",
                        "script",
                    )
                }
                usage.setdefault("browser_runs", []).append(usage["browser"])
                if event.get("channel") == "native":
                    usage["browser"]["requests"] = event.get("requests")
                    usage["browser"]["compat"] = event.get("compat", False)
                    usage["browser"]["panels"] = event.get("panels", 0)
        return usage


class Context:
    def __init__(self, ledger=None, url="", *, goal=None, profile=None):
        self.ledger = ledger or Ledger()
        self.state = self.ledger.state
        self.url = url
        self.goal = goal
        self.profile = profile
        limits = self.ledger.limits
        self.deadline = self.ledger.start + limits.deadline_ms / 1000
        if url:
            self.deadline = min(self.deadline, self.now() + limits.url_ms / 1000)

    def now(self):
        return self.ledger.clock.monotonic()

    def remaining(self):
        return max(0.0, self.deadline - self.now())

    def check(self):
        if self.ledger.cancelled.is_set():
            raise ResearchError("cancelled")
        if self.remaining() <= 0:
            raise ResearchError("deadline")

    def wait(self, seconds):
        self.check()
        if seconds >= self.remaining():
            raise ResearchError("deadline")
        if self.ledger.clock is time:
            self.ledger.cancelled.wait(seconds)
        else:
            self.ledger.clock.sleep(seconds)
        self.check()

    def _event(self, route, reason):
        seq = len(self.ledger.events) + 1
        self.ledger.events.append(
            dict(
                seq=seq,
                route=route,
                reason=reason,
                at_ms=int((self.now() - self.ledger.start) * 1000),
                network_calls=sum(self.ledger.counts.values()),
            )
        )
        return seq

    def note(self, reason):
        self._event("decision", reason)

    def start_fixture_browser(self):
        """Offline fixture workers have a single-use budget and no network dispatch."""
        return self._start_browser("fixture_browser")

    def start_isolated_browser(self, *, batch=False):
        if not batch:
            return self._start_browser("isolated_browser")
        self.check()
        attempts = [
            e for e in self.ledger.events if e["route"] in ("fixture_browser", "isolated_browser")
        ]
        if (
            len(attempts) >= 2
            or any(e["route"] == "fixture_browser" for e in attempts)
            or self.url in self.state.get("rendered_urls", set())
        ):
            raise ResearchError("browser_budget")
        self.state.setdefault("rendered_urls", set()).add(self.url)
        return self._event("isolated_browser", "dispatched")

    def _start_browser(self, route):
        self.check()
        if any(
            event["route"] in {"fixture_browser", "isolated_browser"}
            for event in self.ledger.events
        ):
            raise ResearchError("browser_budget")
        return self._event(route, "dispatched")

    def preflight(self, route):
        self.check()
        ledger = self.ledger
        limits = ledger.limits
        counts = ledger.counts
        if route not in {"search", "robots", "https"}:
            raise ResearchError("unsupported_route")
        if sum(counts.values()) >= limits.network_calls:
            raise ResearchError("network_budget")
        if route == "search" and counts.get(route, 0) >= limits.search_calls:
            raise ResearchError("search_budget")
        if route == "https":
            if counts.get(route, 0) >= limits.fetch_attempts:
                raise ResearchError("fetch_budget")
            by_url = self.state.get("_attempts", {})
            if by_url.get(self.url, 0) >= limits.per_url:
                raise ResearchError("url_budget")

    def dispatch(self, route):
        self.preflight(route)
        counts = self.ledger.counts
        if route == "https":
            by_url = self.state.setdefault("_attempts", {})
            by_url[self.url] = by_url.get(self.url, 0) + 1
        counts[route] = counts.get(route, 0) + 1
        return self._event(route, "dispatched")

    def finish(self, event_id, *, reason="", origin_status=None, provider_status=None, size=0):
        e = self.ledger.events[event_id - 1]
        e.update(
            reason=reason or "ok",
            origin_status=origin_status,
            provider_status=provider_status,
            bytes=size,
            elapsed_ms=int((self.now() - self.ledger.start) * 1000) - e["at_ms"],
        )
