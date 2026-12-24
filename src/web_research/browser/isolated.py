"""Opt-in, single-document replay. Only the host HTTPS reader can use the network."""

import html
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

from ..extraction import extract
from ..models import MAX_BYTES, Goal, Page, Profile, ResearchError
from ..policy import Context
from ..readers import HttpsReader, validate_url
from .protocol import _object


def _launcher():
    path = Path(__file__).resolve().with_name("_linux.py")
    if os.name == "nt":
        if not re.fullmatch("[A-Za-z]:", path.drive):
            raise ValueError
        wsl = Path(os.environ["SYSTEMROOT"]) / "System32" / "wsl.exe"
        script = "/mnt/" + path.drive[0].lower() + path.as_posix()[2:]
        return [
            str(wsl),
            "-d",
            "Ubuntu",
            "--cd",
            "/",
            "--exec",
            "/usr/bin/python3",
            "-I",
            "-B",
            "-S",
            script,
        ]
    if sys.platform == "linux":
        return ["/usr/bin/python3", "-I", "-B", "-S", str(path)]
    raise ValueError


def _document(blocks):
    if not isinstance(blocks, list) or not 1 <= len(blocks) <= 4096:
        raise ValueError
    fragments = []
    for row in blocks:
        if not isinstance(row, list) or not 2 <= len(row) <= 129:
            raise ValueError
        tag, *parts = row
        if any(not isinstance(v, str) or len(v) > 16384 or not v.isprintable() for v in parts):
            raise ValueError
        if tag in ("p", "title", "h1", "h2", "h3", "h4", "h5", "h6") and len(parts) == 1:
            fragments.append(f"<{tag}>{html.escape(parts[0])}</{tag}>")
        elif tag in ("td", "th"):
            # A row is an excerpt only. Never infer a column association across tables.
            fragments.append("<p>" + html.escape(" ".join(parts)) + "</p>")
        else:
            raise ValueError
    markup = "".join(fragments)
    if len(markup.encode()) > MAX_BYTES:
        raise ValueError
    return markup


def _replay(source, timeout=25, *, asset=None):
    payload = json.dumps([source, asset], ensure_ascii=False).encode("utf8")
    if len(source.encode()) > MAX_BYTES or not source or timeout <= 0 or len(payload) > 3 * 2**20:
        raise ResearchError("browser_disabled")
    try:
        proc = subprocess.run(
            _launcher(),
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=min(25, timeout),
            check=True,
        )
        if len(proc.stdout) > 2**20:
            raise ValueError
        result = json.loads(proc.stdout.decode(), object_pairs_hook=_object)
        if (
            not isinstance(result, dict)
            or set(result)
            != {"attempts", "version", "blocks", "denied", "peak_kib", "script", "omitted"}
            or type(result["omitted"]) is not bool
            or type(result["script"]) is not bool
            or (result["script"] and not asset)
            or type(result["attempts"]) is not int
            or result["attempts"] != 1
            or any(
                type(result[k]) is not int or not 0 <= result[k] <= 2**24
                for k in ("denied", "peak_kib")
            )
            or not re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,6}){1,3}", result["version"])
        ):
            raise ValueError
        return Page(
            _document(result.pop("blocks")),
            origin_status=200,
            extractor_version="isolated-dom-v1",
            render_omitted=result["omitted"],
        ), result
    except subprocess.TimeoutExpired:
        raise ResearchError("browser_timeout") from None
    except (ValueError, OSError, subprocess.SubprocessError, KeyError, TypeError, RecursionError):
        raise ResearchError("browser_disabled") from None


class _ScriptReader(HttpsReader):
    _types = ("text/javascript", "application/javascript")


@dataclass(frozen=True)
class ScriptPin:
    """One explicitly authorized same-origin script and its decoded UTF-8 digest."""

    url: str
    digest: str

    def validate(self, document):
        target = urlsplit(validate_url(self.url))
        if (
            target.netloc != urlsplit(document).netloc
            or target.query
            or target.fragment
            or not re.fullmatch(r"/[a-zA-Z0-9_./-]+\.js", target.path)
            or not re.fullmatch("[0-9a-f]{64}", self.digest)
        ):
            raise ResearchError("invalid_script_pin")
        return target.path

    def verify(self, document, script):
        path = self.validate(document)
        data = script.encode("utf8")
        if not data or len(data) > 256 * 1024 or sha256(data).hexdigest() != self.digest:
            raise ResearchError("script_mismatch")
        return path, script

    def fetch(self, document, context):
        self.validate(document)
        resource = Context(context.ledger, self.url)
        resource.deadline = min(resource.deadline, context.deadline)
        response = _ScriptReader().fetch(self.url, context=resource)
        if response.reason or response.origin_status != 200:
            raise ResearchError(response.reason or "script_unavailable")
        return self.verify(document, response.text)


class IsolatedReader:
    """One explicit URL + open question. No implicit public browser in Service defaults."""

    def __init__(self, url, goal, *, strategy="auto", script=None):
        self.url = validate_url(url)
        if (
            not isinstance(goal, Goal)
            or goal.required
            or goal.profile != "generic"
            or strategy not in ("browser", "auto")
        ):
            raise ResearchError("browser_disabled")
        self.goal = goal
        if script is not None:
            if not isinstance(script, ScriptPin):
                raise ResearchError("invalid_script_pin")
            script.validate(self.url)
        self.script = script
        self.strategy = strategy
        self.used = False

    def fetch(self, url, *, context):
        if self.used or self.url != validate_url(url):
            raise ResearchError("browser_disabled")
        self.used = True
        original = HttpsReader().fetch(url, context=context)
        return self._select(original, context)

    def _select(self, original, context, *, cached_script=None):
        if (
            original.reason
            or original.origin_status != 200
            or original.redirect
            or original.content_type.split(";")[0].lower() != "text/html"
        ):
            return original
        before = extract(original.text, self.goal, Profile())
        if before.stop_reason in {"auth_required", "restricted"}:
            return original
        # Layout tables can stop the static parser before it reaches any prose.
        # Reconstruct only visible text, never infer a cross-table field mapping.
        layout_gap = before.stop_reason == "shell" and "nested_table" in before.omitted
        if self.strategy == "auto" and not layout_gap and before.stop_reason != "dynamic_gap":
            return original
        context.check()
        asset = None
        if self.script:
            try:
                asset = (
                    self.script.fetch(self.url, context)
                    if cached_script is None
                    else self.script.verify(self.url, cached_script)
                )
            except ResearchError as exc:
                context.note(exc.reason)
                return original
        seq = context.start_isolated_browser()
        try:
            page, metrics = _replay(original.text, min(20, context.remaining()), asset=asset)
        except ResearchError as exc:
            context.finish(seq, reason=exc.reason)
            context.note("static_fallback")
            return original
        after = extract(page.text, self.goal, Profile())
        context.finish(seq, reason="rendered")
        context.ledger.events[seq - 1].update(
            navigations=1,
            channel="isolated",
            version=metrics["version"],
            peak_kib=metrics["peak_kib"],
            denied=metrics["denied"],
            script=metrics["script"],
        )
        context.check()
        if (
            self.strategy == "auto"
            and after.stop_reason
            and after.stop_reason not in {"auth_required", "restricted"}
            and not any(b.visibility == "visible" for b in after.blocks)
        ):
            context.note("empty_render")
            return original
        return page
