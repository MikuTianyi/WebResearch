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
from .broker import Broker, Recipe
from .protocol import _object


def _environment():
    keys = ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "LOCALAPPDATA", "USERPROFILE", "TEMP", "TMP")
    # Do not forward API tokens, WSLENV, Python overrides or proxy configuration.
    if sys.platform == "linux":
        keys = ("HOME", "LANG", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
    return {key: os.environ[key] for key in keys if key in os.environ}


def _launcher(*, native=False):
    path = Path(__file__).resolve().with_name("_native_linux.py" if native else "_linux.py")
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


def _replay(source, timeout=25, *, asset=None, broker=None):
    plan = broker.recipe.wire(broker.context.url) if broker else None
    payload = json.dumps([source, asset, plan], ensure_ascii=False).encode("utf8") + b"\n"
    if len(source.encode()) > MAX_BYTES or not source or timeout <= 0 or len(payload) > 3 * 2**20:
        raise ResearchError("browser_disabled")
    try:
        if broker:
            raw = broker.run(
                [*_launcher(), "broker"], payload, min(25, timeout), env=_environment()
            )
        else:
            raw = subprocess.run(
                _launcher(),
                input=payload,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=min(25, timeout),
                check=True,
                env=_environment(),
            ).stdout
        if len(raw) > 2**20:
            raise ValueError
        result = json.loads(raw.decode(), object_pairs_hook=_object)
        if (
            isinstance(result, dict)
            and set(result) == {"failure", "peak_kib"}
            and result["failure"] in ("browser_error", "browser_timeout")
        ):
            raise ResearchError(result["failure"])
        if (
            not isinstance(result, dict)
            or set(result)
            != {
                "attempts",
                "version",
                "blocks",
                "denied",
                "peak_kib",
                "script",
                "omitted",
                "served",
                "actions",
            }
            or type(result["omitted"]) is not bool
            or type(result["script"]) is not bool
            or type(result["served"]) is not int
            or result["served"] != (len(broker.used) if broker else 0)
            or type(result["actions"]) is not int
            or result["actions"]
            != (sum(s.action != "wait" for s in broker.recipe.steps) if broker else 0)
            or (result["script"] and not asset and not broker)
            or (
                broker
                and result["script"]
                != any(broker.recipe.resources[i].kind == "script" for i in broker.used)
            )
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
    except ResearchError:
        raise
    except subprocess.TimeoutExpired:
        raise ResearchError("browser_timeout") from None
    except (ValueError, OSError, subprocess.SubprocessError, KeyError, TypeError, RecursionError):
        raise ResearchError("browser_disabled") from None


class _ScriptReader(HttpsReader):
    _types = ("text/javascript", "application/javascript")
    _body_limit = 256 * 1024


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

    _retry_transient = True

    def __init__(self, url, goal, *, strategy="auto", script=None, recipe=None):
        self.url = validate_url(url)
        if (
            not isinstance(goal, Goal)
            or goal.required
            or goal.profile != "generic"
            or strategy not in ("browser", "auto")
        ):
            raise ResearchError("browser_disabled")
        self.goal = goal
        if recipe is not None:
            if script or not isinstance(recipe, Recipe):
                raise ResearchError("invalid_recipe")
            recipe.wire(self.url)
        self.recipe = recipe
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
        host = HttpsReader()
        host._retry_transient = self._retry_transient
        original = host.fetch(url, context=context)
        return self._select(original, context)

    def _select(self, original, context, *, cached_script=None, batch=False):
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
        planned_gap = self.recipe and (
            not self.goal.query or before.stop_reason in ("not_observed", "shell")
        )
        if self.strategy == "auto" and not (
            layout_gap or planned_gap or before.stop_reason == "dynamic_gap"
        ):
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
        broker = Broker(self.recipe, context) if self.recipe else None
        try:
            seq = context.start_isolated_browser(batch=batch)
        except ResearchError as exc:
            if exc.reason != "browser_budget":
                raise
            context.note("browser_budget")
            return original
        try:
            page, metrics = _replay(
                original.text, min(20, context.remaining()), asset=asset, broker=broker
            )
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
            served=metrics["served"],
            actions=metrics["actions"],
        )
        context.check()
        if self.strategy == "auto" and after.stop_reason not in {"auth_required", "restricted"}:
            visible = {b.text for b in after.blocks if b.visibility == "visible"}
            if any(
                o.basis == "excerpt" and not any(o.quote in t for t in visible)
                for o in before.observations
            ):
                context.note("static_evidence_preserved")
                return original
        if (
            self.strategy == "auto"
            and after.stop_reason
            and after.stop_reason not in {"auth_required", "restricted"}
            and not any(b.visibility == "visible" for b in after.blocks)
        ):
            context.note("empty_render")
            return original
        return page


class AdaptiveReader:
    """Opt-in for multi-URL tasks. The caller, never a candidate, selects recipes."""

    def __init__(self, *, recipes=()):
        self.recipes = {}
        for item in recipes:
            if not isinstance(item, Recipe) or item.document in self.recipes:
                raise ResearchError("invalid_recipe")
            item.wire(item.document)
            self.recipes[item.document] = item

    def fetch(self, url, *, context):
        url = validate_url(url)
        original = HttpsReader().fetch(url, context=context)
        goal = context.goal
        if not goal or goal.required or goal.profile != "generic":
            return original
        reader = IsolatedReader(url, goal, recipe=self.recipes.get(url))
        return reader._select(original, context, batch=True)


class FetchRecovery(IsolatedReader):
    """Only for classified provider failures, never an origin denial or ambiguous error."""

    _retry_transient = False

    def __init__(self, url, goal, *, failure, recipe=None):
        if failure not in ("provider_404", "provider_504", "provider_empty", "provider_incomplete"):
            raise ResearchError("recovery_not_allowed")
        super().__init__(url, goal, recipe=recipe)
        self.failure = failure

    def fetch(self, url, *, context):
        context.note(self.failure)
        return super().fetch(url, context=context)
