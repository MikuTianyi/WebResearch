"""Synchronous task orchestration. Each Service is local to one trusted caller."""

import time
from dataclasses import dataclass, field, replace
from hashlib import sha256
from urllib.parse import urlsplit
from uuid import uuid4

from .discovery import rank_candidates
from .evidence import filtered, group, public_query, public_url, verified
from .extraction import extract
from .extraction.body import format_page
from .models import (
    MAX_BYTES,
    FetchResult,
    Goal,
    Limits,
    Options,
    Page,
    Profile,
    ReadRequest,
    ReadResult,
    Report,
    ResearchError,
    Snapshot,
    identifier,
    validate_text,
)
from .policy import Context, Ledger
from .readers import validate_url
from .storage import Archive


@dataclass
class _Task:
    ledger: Ledger
    requests: dict = field(default_factory=dict)
    cache: dict = field(default_factory=dict)
    snapshots: dict = field(default_factory=dict)
    report: Report | FetchResult | None = None


class Service:
    def __init__(
        self,
        *,
        provider=None,
        reader=None,
        profiles=None,
        limits=Limits(),
        clock=time,
        storage=None,
        mode="public",
    ):
        self.provider = provider
        self.reader = reader
        self.profiles = {"generic": Profile(), **(profiles or {})}
        for name, profile in self.profiles.items():
            identifier(name)
            if not isinstance(profile, Profile):
                raise ResearchError("invalid_profile")
        if mode not in ("public", "demo") or not isinstance(limits, Limits):
            raise ResearchError("invalid_config")
        self.limits = limits
        self.clock = clock
        self.storage = storage or Archive()
        self.mode = mode
        self._tasks = {}

    def _task(self, task_id, limits, *, new=False):
        identifier(task_id)
        if task_id not in self._tasks:
            self._tasks[task_id] = _Task(Ledger(self.limits.tighten(limits), self.clock))
        elif new or self._tasks[task_id].report is not None:
            raise ResearchError("task_id_reused")
        return self._tasks[task_id]

    def _profile(self, goal):
        if not isinstance(goal, Goal) or goal.profile not in self.profiles:
            raise ResearchError("unknown_profile")
        return self.profiles[goal.profile]

    def cancel(self, task_id):
        identifier(task_id)
        if task_id in self._tasks:
            self._tasks[task_id].ledger.cancelled.set()

    def recall(self, task_id, snapshot_id, block_id):
        for key in (task_id, snapshot_id, block_id):
            identifier(key)
        task = self._tasks.get(task_id)
        snapshot = task.snapshots.get(snapshot_id) if task else None
        if not snapshot or snapshot.task_id != task_id:
            raise ResearchError("not_available")
        if self.clock.time() >= snapshot.expires_at:
            raise ResearchError("expired")
        for block in snapshot.blocks:
            if block.id == block_id:
                return block
        raise ResearchError("not_available")

    def _discover(self, query, options, ledger):
        validate_text(query)
        public_query(query)
        if self.provider is None:
            raise ResearchError("provider_missing")
        ctx = Context(ledger)
        ctx.check()
        candidates = self.provider.discover(
            query, limit=options.limit, locale=options.locale, context=ctx
        )
        ctx.check()
        return candidates

    def discover(self, query, *, limit=5, locale="en-US"):
        options = Options(limit=limit, locale=locale)
        candidates = self._discover(query, options, Ledger(self.limits, self.clock))
        return rank_candidates(candidates, Goal(query=query))[:limit]

    def read(self, request):
        if not isinstance(request, ReadRequest):
            raise ResearchError("invalid_request")
        self._profile(request.goal)
        validate_url(request.url)
        task = self._task(request.task_id, request.limits)
        return self._read(task, request)

    def _read(self, task, req, *, supplied=None):
        ledger = task.ledger
        url = validate_url(req.url) if supplied is None else req.url
        key = (url, req.locale, req.policy)
        if req.request_id in task.requests:
            previous, result = task.requests[req.request_id]
            if previous != req:
                raise ResearchError("request_id_reused")
            if result is None:
                raise ResearchError("in_progress")
            if result.snapshot and self.clock.time() >= result.snapshot.expires_at:
                raise ResearchError("expired")
            Context(ledger).note("request_reused")
            return result
        ledger.limits = ledger.limits.tighten(req.limits)
        ctx = Context(ledger, url, goal=req.goal, profile=self._profile(req.goal))
        start = len(ledger.events)
        task.requests[req.request_id] = (req, None)
        snap = None
        observations = ()
        redirect = ""
        reason = ""
        status = "unavailable"
        try:
            ctx.check()
            if key not in ledger.views and len(ledger.views) >= ledger.limits.urls:
                raise ResearchError("url_budget")
            ledger.views.add(key)
            cached = task.cache.get(key)
            if cached:
                page, previous = cached
                if self.clock.time() >= previous.expires_at:
                    raise ResearchError("expired")
                ctx.note("reparse_cached")
            else:
                previous = None
                if supplied is not None:
                    ctx.note("user_supplied")
                    page = supplied
                elif self.reader is None:
                    raise ResearchError("reader_disabled")
                else:
                    ctx.note("candidate_selected")
                    page = self.reader.fetch(req.url, context=ctx)
            ctx.check()
            if page.reason:
                redirect = public_url(page.redirect)
                raise ResearchError(page.reason)
            if page.origin_status not in (200, None):
                raise ResearchError("unexpected_status")
            raw = page.text.encode("utf-8")
            if len(raw) > MAX_BYTES:
                raise ResearchError("too_large")
            parsed = filtered(
                extract(
                    page.text, req.goal, self._profile(req.goal), content_type=page.content_type
                )
            )
            ctx.check()
            if page.render_omitted:
                parsed = replace(parsed, omitted=parsed.omitted + ("render_limit",))
            reason = parsed.stop_reason
            if reason in {"restricted", "auth_required"}:
                if supplied is None:
                    origin = "https://" + urlsplit(validate_url(req.url)).netloc
                    ledger.state.setdefault("blocked_origins", {})[origin] = reason
                raise ResearchError(reason)
            if previous is None:
                index = len(task.snapshots) + 1
                now = self.clock.time()
                snap = Snapshot(
                    f"s{index}",
                    f"src{index}",
                    req.task_id,
                    public_url(req.url),
                    "user_supplied" if supplied is not None else self.mode,
                    now,
                    now + 7 * 86400,
                    parsed.blocks,
                    parsed.omitted,
                    sha256(raw).hexdigest(),
                    extractor_version=page.extractor_version,
                )
                task.snapshots[snap.id] = snap
                if "sensitive_content" not in parsed.omitted:
                    task.cache[key] = (page, snap)
            else:
                snap = previous
            blocks = {b.id: b for b in snap.blocks}
            observations = tuple(
                o for o in parsed.observations if verified(o, blocks.get(o.block_id))
            )
            if len(observations) != len(parsed.observations):
                reason = "invalid_quote"
            if parsed.omitted and not reason:
                reason = "truncated"
            status = "partial" if reason else "ready"
        except KeyboardInterrupt:
            ledger.cancelled.set()
            reason = "cancelled"
        except ResearchError as exc:
            reason = exc.reason
        except (ValueError, RecursionError, OverflowError):
            reason = "invalid_content"
        if ledger.cancelled.is_set():
            status = reason = "cancelled"
        fields = []
        for name in req.goal.required:
            matches = [o for o in observations if o.basis == "excerpt" and o.field == name]
            state = "observed" if matches else ("not_observed" if snap else "not_checked")
            if len({o.value for o in matches}) > 1:
                state = "conflict"
                if status != "cancelled":
                    status, reason = "partial", "conflict"
            fields.append(
                dict(name=name, state=state, block_ids=tuple(o.block_id for o in matches))
            )
        ctx.note(reason or "ready")
        result = ReadResult(
            req.task_id,
            req.request_id,
            status,
            reason or "ready",
            snap,
            tuple(fields),
            tuple(dict(e) for e in ledger.events[start:]),
            ledger.usage(),
            observations,
            redirect,
            public_url(req.url),
        )
        task.requests[req.request_id] = (req, result)
        return result

    def _report(self, task_id, goal, results, *, candidates=(), error="", minimum=1, mode=None):
        task = self._tasks[task_id]
        findings, gaps, conflicts, leads = group(task_id, results, goal, self._profile(goal))
        sources = []
        for i, r in enumerate(results):
            s = r.snapshot
            sources.append(
                dict(
                    source_id=s.source_id if s else f"attempt{i + 1}",
                    snapshot_id=s.id if s else None,
                    url=s.url if s else ("" if candidates else r.target),
                    events=[e["seq"] for e in r.attempts],
                    visibility=s.visibility if s else mode or self.mode,
                    status=r.status,
                    stop_reason=r.stop_reason,
                    redirect=r.redirect,
                    fields=r.fields,
                    **(
                        {"reader": s.extractor_version}
                        if s and s.extractor_version in ("deepseek-fetch-v1", "native-dom-v1")
                        else {}
                    ),
                )
            )
        reason = error or next((r.stop_reason for r in results if r.status != "ready"), "")
        if task.ledger.cancelled.is_set():
            status, reason = "cancelled", "cancelled"
        elif not results and not error:
            status, reason = "complete", "no_results"
        elif not any(r.snapshot for r in results):
            status = "failed"
        elif conflicts:
            status, reason = "partial", "conflict"
        elif gaps or not findings or error:
            status = "partial"
            reason = reason or "not_observed"
        elif (
            len(
                {
                    r.snapshot.digest
                    for r in results
                    if r.snapshot and any(o.basis == "excerpt" for o in r.observations)
                }
            )
            < minimum
        ):
            status, reason = "partial", "insufficient_sources"
        elif reason and (
            not goal.required
            or any(r.stop_reason in {"invalid_quote", "truncated"} for r in results)
        ):
            status = "partial"
        else:
            status, reason = "complete", "goal_met" if goal.required else "checked"
        Context(task.ledger).note(reason)
        task.cache.clear()
        # Search snippets are transient. Fetch excerpts carry their own reader label.
        kept = tuple(c for c in candidates if c.provider == "fixture" and self.mode == "demo")
        profile = self._profile(goal)
        task.report = Report(
            task_id,
            status,
            reason,
            kept,
            tuple(sources),
            findings,
            gaps,
            conflicts,
            task.ledger.usage(),
            leads,
            mode or self.mode,
            labels={"passage": "正文", **profile.columns, **profile.labels},
            subject=goal.query if self.mode == "demo" else "",
        )
        return task.report

    def research(self, question, *, goal=Goal(), options=Options()):
        if not isinstance(options, Options):
            raise ResearchError("invalid_options")
        self._profile(goal)
        validate_text(question)
        goal = replace(goal, query=goal.query or question)
        task_id = options.task_id or uuid4().hex
        task = self._task(task_id, options.limits, new=True)
        results = []
        candidates = ()
        error = ""
        try:
            candidates = rank_candidates(self._discover(question, options, task.ledger), goal)[
                : options.limit
            ]
            for i, candidate in enumerate(candidates, 1):
                if len(task.ledger.views) >= task.ledger.limits.urls:
                    error = "url_budget"
                    break
                req = ReadRequest(
                    task_id, f"read-{i}", candidate.url, goal, options.limits, locale=options.locale
                )
                results.append(self.read(req))
                if task.ledger.cancelled.is_set():
                    break
                if results[-1].stop_reason in {"network_budget", "fetch_budget"}:
                    error = results[-1].stop_reason
                    break
                Context(task.ledger).check()
                if goal.required:
                    _, gaps, conflicts, _ = group(task_id, results, goal, self._profile(goal))
                    if (
                        not gaps
                        and not conflicts
                        and len(
                            {
                                r.snapshot.digest
                                for r in results
                                if r.snapshot and any(o.basis == "excerpt" for o in r.observations)
                            }
                        )
                        >= options.min_sources
                    ):
                        break
        except KeyboardInterrupt:
            task.ledger.cancelled.set()
        except ResearchError as exc:
            error = exc.reason
        return self._report(
            task_id, goal, results, candidates=candidates, error=error, minimum=options.min_sources
        )

    def fetch_url(self, url, *, task_id=None):
        """Read one whole document. No query, ranking, or excerpt retention limits."""
        target = validate_url(url)
        task_id = task_id or uuid4().hex
        identifier(task_id)
        task = self._task(task_id, self.limits, new=True)
        ctx = Context(task.ledger, target, goal=Goal(), profile=Profile())
        try:
            ctx.check()
            if not self.limits.urls:
                raise ResearchError("url_budget")
            if self.reader is None:
                raise ResearchError("reader_disabled")
            fetch_body = getattr(self.reader, "fetch_body", None)
            if fetch_body is None:
                page = format_page(self.reader.fetch(target, context=ctx))
            else:
                page = fetch_body(target, context=ctx)
            ctx.check()
        except ResearchError as exc:
            page = Page(reason=exc.reason)
        except KeyboardInterrupt:
            task.ledger.cancelled.set()
            page = Page(reason="cancelled")
        except (ValueError, RecursionError, OverflowError):
            page = Page(reason="invalid_content")
        reason = page.reason or ("truncated" if page.render_omitted else "fetched")
        if page.reason:
            status = "cancelled" if reason == "cancelled" else "failed"
        else:
            status = "partial" if page.render_omitted else "complete"
        ctx.note(reason)
        task.report = FetchResult(
            task_id,
            public_url(target),
            page.title if not page.reason else "",
            page.text if not page.reason else "",
            page.extractor_version if not page.reason else "",
            status,
            reason,
            task.ledger.usage(),
        )
        return task.report

    def read_url(self, url, *, goal=Goal(), task_id=None, mode="search"):
        if mode == "fetch":
            return self.fetch_url(url, task_id=task_id)
        if mode != "search":
            raise ResearchError("invalid_mode")
        request = ReadRequest(task_id or uuid4().hex, "read-1", url, goal)
        if request.task_id in self._tasks:
            raise ResearchError("task_id_reused")
        result = self.read(request)
        return self._report(request.task_id, goal, [result])

    def import_snapshot(
        self, data, *, source="", goal=Goal(), content_type="text/html", task_id=None
    ):
        if not isinstance(data, bytes) or len(data) > MAX_BYTES or b"\0" in data:
            raise ResearchError("invalid_input")
        if content_type not in ("text/html", "text/plain"):
            raise ResearchError("unsupported_content")
        if source:
            validate_url(source)
        self._profile(goal)
        try:
            page = Page(data.decode("utf-8-sig"), content_type)
        except UnicodeError:
            raise ResearchError("charset_error") from None
        task_id = task_id or uuid4().hex
        task = self._task(task_id, Limits(), new=True)
        req = ReadRequest(task_id, "import-1", source or "user_supplied", goal)
        result = self._read(task, req, supplied=page)
        return self._report(task_id, goal, [result], mode="user_supplied")

    def save(self, report, path, *, reserved=False):
        task = self._tasks.get(report.task_id)
        if task is None or task.report is not report:
            raise ResearchError("report_mismatch")
        if any(self.clock.time() >= snap.expires_at for snap in task.snapshots.values()):
            raise ResearchError("expired")
        return self.storage.write(
            path, report, task.snapshots, task.ledger.events, reserved=reserved
        )

    def forget(self, task_id):
        self._tasks.pop(task_id, None)
