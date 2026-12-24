"""Networked P2. Anonymous browsing via the public HTTPS gate."""

import json
import re
import subprocess

from ..models import MAX_BYTES, Page, ResearchError
from ..readers import validate_url
from .isolated import _environment, _launcher
from .protocol import _object


def _navigate(url, timeout, *, compat=False):
    try:
        raw = subprocess.run(
            _launcher(native=True) + (["--compat"] if compat else []),
            input=url.encode("utf8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=timeout,
            env=_environment(),
        ).stdout
        if len(raw) > 4 * 1024 * 1024:
            raise ValueError
        data = json.loads(raw.decode(), object_pairs_hook=_object)
        if not isinstance(data, dict):
            raise ValueError
        return data
    except subprocess.TimeoutExpired:
        raise ResearchError("browser_timeout") from None
    except (ValueError, OSError, subprocess.SubprocessError, KeyError, TypeError, RecursionError):
        raise ResearchError("browser_disabled") from None


def _page(data):
    status = data.get("page_http")
    if status is not None and (type(status) is not int or not 100 <= status < 600):
        raise ValueError
    refusal = data.get("refusal", status)
    if refusal in (401, 403, 429, 451) or data.get("stop") == "challenge":
        reason = {401: "auth_required", 429: "rate_limited"}.get(refusal, "restricted")
        return Page(reason=reason, origin_status=status)
    if data.get("stop") != "ok" or status != 200 or data.get("stage") != "observe":
        reason = {
            "TimeoutError": "browser_timeout",
            "transfer_limit": "too_large",
            "blank": "shell",
            "worker_failed": "browser_disabled",
        }.get(data.get("stop"), "browser_error")
        return Page(reason=reason, origin_status=status)
    text = data["text"]
    title = data.get("title", "")
    if not isinstance(title, str) or len(title) > 1024:
        raise ValueError
    if not isinstance(text, str) or not text.strip() or len(text.encode()) > MAX_BYTES:
        raise ValueError
    outline = data.get("outline", [])
    if (
        not isinstance(outline, list)
        or len(outline) > 2048
        or any(
            not isinstance(pair, list)
            or len(pair) != 2
            or type(pair[0]) is not int
            or not 0 <= pair[0] < 360000
            or pair[1] not in ("li", "h1", "h2", "h3", "h4", "h5", "h6")
            for pair in outline
        )
    ):
        raise ValueError
    return Page(
        text,
        "text/plain",
        200,
        extractor_version="native-dom-v1",
        title=title,
        outline=tuple((i, tag) for i, tag in outline),
        render_omitted=len(text) >= 360000 or data.get("loading") is True,
    )


class NativeReader:
    """Count a top-level read and separately record Chromium resource requests."""

    def __init__(self, *, compat=False):
        if type(compat) is not bool:
            raise ValueError("compat must be boolean")
        self.compat = compat

    def fetch(self, url, *, context):
        target = validate_url(url).partition("#")[0]
        context.preflight("https")
        seq = context.start_isolated_browser(batch=True)
        ev = context.ledger.events[seq - 1]
        ev.update(channel="native", navigations=None, compat=self.compat)
        attempt = context.dispatch("https")
        size = 0
        try:
            timeout = min(33, context.remaining())
            result = (
                _navigate(target, timeout, compat=True)
                if self.compat
                else _navigate(target, timeout)
            )
            for k, limit in (
                ("bytes", (64 if self.compat else 12) * 1024 * 1024),
                ("requests", 2**24 if self.compat else 55),
                ("blocked", 2**24),
                ("panels", 24),
            ):
                n = result.get(k, 0)
                if type(n) is not int or not 0 <= n <= limit:
                    raise ValueError
            version = result.get("version", "")
            if version and not re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,6}){1,3}", version):
                raise ValueError
            size = result.get("bytes", 0)
            page = _page(result)
            ev.update(
                navigations=int(bool(result.get("requests"))),
                version=version,
                requests=result.get("requests"),
                denied=result.get("blocked"),
                panels=result.get("panels", 0),
            )
        except ResearchError as exc:
            page = Page(reason=exc.reason)
        except (ValueError, KeyError, TypeError):
            page = Page(reason="browser_error")
        context.finish(attempt, reason=page.reason, origin_status=page.origin_status, size=size)
        context.finish(seq, reason=page.reason or "rendered")
        context.check()
        return page
