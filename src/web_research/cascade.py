"""Ordered per-URL fallback. Discovery, adequacy checks and loaders are independent."""

from dataclasses import dataclass
from urllib.parse import urlsplit

from .browser.native import NativeReader
from .evidence import filtered, verified
from .extraction import extract
from .extraction.body import format_page
from .models import Goal, Page, Profile, ResearchError
from .readers import HttpsReader, validate_url

_STOP = {"auth_required", "restricted", "rate_limited"}
_LIMITS = {"network_budget", "fetch_budget", "url_budget", "browser_budget"}


@dataclass(frozen=True)
class Assessment:
    reason: str = ""
    fields: int = 0


def assess(page, goal, profile):
    """Reuse the same local extraction and evidence checks as the report."""
    if page.reason:
        return Assessment(page.reason)
    if page.origin_status not in (None, 200):
        return Assessment("unexpected_status")
    try:
        parsed = filtered(extract(page.text, goal, profile, content_type=page.content_type))
    except (ValueError, RecursionError, OverflowError):
        return Assessment("invalid_content")
    blocks = {b.id: b for b in parsed.blocks}
    fields = {
        o.field
        for o in parsed.observations
        if o.basis == "excerpt" and verified(o, blocks.get(o.block_id))
    }
    reason = parsed.stop_reason
    if not reason and (not fields or set(goal.required) - fields):
        reason = "not_observed"
    return Assessment(reason, len(fields))


class CascadeReader:
    """First adequate result wins. Preserve a partial result if later attempts fail."""

    def __init__(self, fetch=None, *, p1=None, p2=None, evaluate=assess):
        if p1 is None:
            p1 = HttpsReader(retry_transient=False)
        self.stages = ((("fetch", fetch),) if fetch is not None else ()) + (
            ("p1", p1),
            ("p2", p2 if p2 is not None else NativeReader()),
        )
        self.evaluate = evaluate

    def fetch(self, url, *, context):
        return self._run(url, context, full=False)

    def fetch_body(self, url, *, context):
        return self._run(url, context, full=True)

    def _run(self, url, context, *, full):
        target = validate_url(url).partition("#")[0]
        origin = "https://" + urlsplit(target).netloc
        paused = context.state.setdefault("blocked_origins", {})
        if origin in paused:
            context.note("origin_paused")
            return Page(reason=paused[origin])
        goal = context.goal or Goal()
        profile = context.profile or Profile()
        best = None
        score = 0
        for name, loader in self.stages:
            context.check()
            context.note(name + "_start")
            try:
                page = loader.fetch(target, context=context)
            except ResearchError as exc:
                if exc.reason in _LIMITS and best is not None:
                    context.note(exc.reason)
                    return best
                raise
            except OSError:
                page = Page(reason="transport_error")
            context.check()
            if full:
                page = format_page(page)
                context.check()
            # The optional evaluator only interprets documents, never transport failures.
            if page.reason:
                reason = page.reason
                if page.policy_only and reason != "rate_limited":
                    reason = "policy_" + reason
                result = Assessment(reason)
            elif full:
                result = Assessment("truncated" if page.render_omitted else "", len(page.text))
            else:
                result = self.evaluate(page, goal, profile)
            context.note(name + "_" + (result.reason or "accepted"))
            if not result.reason:
                return page
            if name != "fetch" and (origin in paused or result.reason in _STOP):
                paused[origin] = result.reason
                return best or Page(reason=result.reason, origin_status=page.origin_status)
            if result.fields > score:
                best, score = page, result.fields
        if best is not None:
            context.note("partial_preserved")
            return best
        return page
