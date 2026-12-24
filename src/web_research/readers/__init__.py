"""Conservative anonymous HTTPS reader with task-local policy caching."""

from __future__ import annotations

import re
import urllib.robotparser as robots
from urllib.parse import urljoin, urlsplit

from ..models import Page, ResearchError
from .transport import MAX_BODY, MAX_POLICY, Response, exchange, validate_url

__all__ = ["HttpsReader", "Response", "validate_url"]

_AGENT = "WebResearch"
_TYPES = ("text/html", "application/xhtml+xml", "text/plain")
_CHARSETS = {
    "utf-8": "utf-8-sig",
    "utf8": "utf-8-sig",
    "us-ascii": "ascii",
    "iso-8859-1": "latin1",
    "windows-1252": "cp1252",
    "gb2312": "gb18030",
    "gbk": "gb18030",
    "gb18030": "gb18030",
    "shift_jis": "shift_jis",
    "big5": "big5",
}


def _status(status):
    if status == 200:
        return ""
    if status in (301, 302, 303, 307, 308):
        return "redirect_pending"
    if status in (404, 410):
        return "not_found"
    if status in (500, 502, 503, 504, 408):
        return "transient"
    return {401: "auth_required", 403: "restricted", 429: "rate_limited", 451: "restricted"}.get(
        status, "http_error"
    )


def _decode(res, *, policy, types=_TYPES):
    if len(res.body) > (MAX_POLICY if policy else MAX_BODY):
        raise ResearchError("too_large")
    if res.header("Content-Encoding").lower().strip() not in ("", "identity"):
        raise ResearchError("unsupported_encoding")
    header = res.header("Content-Type")
    media = header.partition(";")[0].strip().lower()
    if media not in (("text/plain",) if policy else types):
        raise ResearchError("unsupported_content")
    charset = re.search(r"""(?i);\s*charset\s*=\s*["']?([^;"'\s]+)""", header)
    label = charset[1].lower() if charset else "utf-8"
    if label not in _CHARSETS or (policy and label not in ("utf-8", "utf8", "us-ascii")):
        raise ResearchError("charset_error")
    try:
        text = res.body.decode(_CHARSETS[label])
    except UnicodeError:
        raise ResearchError("charset_error") from None
    if "\x00" in text:
        raise ResearchError("unsupported_content")
    return text, media


def _parse_policy(text):
    # Never call RobotFileParser.read(): the policy uses the same pinned request
    # as content. Older Python patch levels lack wildcard/longest-match rules.
    lines = text.splitlines()
    if any(len(line) > 4096 for line in lines) or len(lines) > 10000:
        raise ResearchError("robots_unknown")
    agent_seen = False
    legacy = not hasattr(robots, "normalize_uri")
    simple_rules = []
    other_lines = []
    for line in lines:
        line = line.partition("#")[0].strip()
        if not line:
            continue
        key, separator, value = line.partition(":")
        key, value = key.strip().lower(), value.strip()
        if not separator or not re.fullmatch(r"[-a-z0-9_]+", key):
            raise ResearchError("robots_unknown")
        if key == "user-agent":
            if not value or (legacy and agent_seen):
                raise ResearchError("robots_unknown")
            agent_seen = True
        if key in {"allow", "disallow"}:
            if not agent_seen or "$" in value[:-1]:
                raise ResearchError("robots_unknown")
            if legacy and ("*" in value or "$" in value or "%" in value):
                raise ResearchError("robots_unknown")
        if key == "crawl-delay" and not re.fullmatch(r"[0-9]{1,8}", value):
            raise ResearchError("robots_unknown")
        if key == "request-rate" and not re.fullmatch(r"[0-9]{1,8}/[0-9]{1,8}", value):
            raise ResearchError("robots_unknown")
        if legacy:
            if key in {"allow", "disallow"}:
                simple_rules.append((len(value.encode()), key == "allow", line))
            else:
                other_lines.append(line)
    if legacy:
        # Older parsers take the first match. Only simple single-group rules
        # can be evaluated reliably there, in descending path length order.
        lines = other_lines + [line for _, _, line in sorted(simple_rules, reverse=True)]
    parser = robots.RobotFileParser()
    try:
        parser.parse(lines)
    except (ValueError, OverflowError, RecursionError):
        raise ResearchError("robots_unknown") from None
    return parser


def _redirect(url, res):
    target = res.header("Location")
    if not target:
        return ""
    try:
        return validate_url(urljoin(url, target))
    except ValueError:
        return ""


def _read(transport, url, context, *, policy=False, types=_TYPES, body_limit=MAX_BODY):
    result = None

    def classify(response):
        nonlocal result
        failure = _status(response.status)
        if failure:
            return failure
        if len(response.body) > body_limit:
            return "too_large"
        try:
            text, media = _decode(response, policy=policy, types=types)
            result = _parse_policy(text) if policy else Page(text, media, 200)
        except ResearchError as exc:
            return exc.reason
        return ""

    try:
        res, reason = exchange(
            transport,
            url,
            context=context,
            route="robots" if policy else "https",
            accept="text/plain" if policy else ", ".join(types),
            classify=classify,
            body_limit=body_limit,
        )
    except ResearchError as exc:
        if exc.reason in {"dns_error", "dns_busy", "non_public_address", "timeout"}:
            context.note(exc.reason)
            return None, Page(reason=exc.reason)
        raise
    if reason:
        return res, Page(
            origin_status=res.status if res else None,
            reason=reason,
            redirect=_redirect(url, res) if reason == "redirect_pending" else "",
        )
    return res, result


class HttpsReader:
    """Use a fresh TLS connection per dispatch. Inject transport only in trusted code."""

    _types = _TYPES
    _body_limit = MAX_BODY

    def __init__(self, transport=None, *, retry_transient=True):
        self.transport = transport
        self._retry_transient = retry_transient

    def _policy(self, origin, context):
        policies = context.state.setdefault("policies", {})
        last = context.state.setdefault("last_access", {})
        if origin in policies and context.now() - policies[origin][0] < 300:
            return policies[origin][1]
        _, result = _read(self.transport, origin + "/robots.txt", context, policy=True)
        last[origin] = context.now()
        if isinstance(result, Page):
            if result.reason == "not_found":
                result = _parse_policy("")
            elif result.reason in {
                "transient",
                "http_error",
                "redirect_pending",
                "charset_error",
                "unsupported_content",
                "unsupported_encoding",
            }:
                result = Page(reason="robots_unknown")
        policies[origin] = (context.now(), result)
        return result

    def fetch(self, url: str, *, context) -> Page:
        context.check()
        target = validate_url(url).partition("#")[0]
        origin = "https://" + urlsplit(target).netloc
        blocked = context.state.setdefault("blocked_origins", {})
        if origin in blocked:
            context.note("origin_paused")
            return Page(reason=blocked[origin])
        context.preflight("https")
        # RFC 9309 exempts the policy itself. Read it once as ordinary text.
        if target == origin + "/robots.txt":
            policy = _parse_policy("")
            context.state.setdefault("last_access", {})[origin] = context.now()
        else:
            policy = self._policy(origin, context)
        if isinstance(policy, Page):
            # A robots status is not the target document's HTTP status.
            return Page(reason=policy.reason, policy_only=True)
        if not policy.can_fetch(_AGENT, target):
            context.note("robots_denied")
            return Page(reason="robots_denied", policy_only=True)

        delay = policy.crawl_delay(_AGENT) or 0
        rate = policy.request_rate(_AGENT)
        if rate:
            if rate.requests <= 0:
                return Page(reason="robots_unknown")
            delay = max(delay, rate.seconds / rate.requests)
        last = context.state["last_access"]
        for attempt in range(2):
            wait = delay - (context.now() - last[origin])
            if wait > 0:
                context.wait(wait)
            res, page = _read(
                self.transport, target, context, types=self._types, body_limit=self._body_limit
            )
            last[origin] = context.now()
            if page.reason in {"rate_limited", "restricted", "auth_required"}:
                # Never issue another request to this origin during the task.
                blocked[origin] = page.reason
            if page.reason not in {"transient", "timeout"}:
                return page
            if res and res.header("Retry-After"):
                # Conservatively postpone until a new investigation.
                blocked[origin] = page.reason
                return page
            if not self._retry_transient or attempt or context.remaining() <= 0.25:
                return page
            context.wait(0.25)
        return page
