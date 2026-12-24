"""One-shot resource grants for an exact document. No worker-supplied URLs or headers."""

import hashlib
import json
import re
import subprocess
from dataclasses import dataclass
from threading import Timer
from urllib.parse import urlsplit

from ..models import ResearchError
from ..policy import Context
from ..readers import HttpsReader, validate_url
from .protocol import _object

_TYPES = {
    "script": ("application/javascript", "text/javascript"),
    "style": ("text/css",),
    "json": ("application/json",),
}
_LIMIT = 512 * 1024


@dataclass(frozen=True)
class Resource:
    url: str
    kind: str
    digest: str = ""
    fields: tuple[str, ...] = ()

    def check(self, document):
        if self.kind not in _TYPES or validate_url(self.url) != self.url:
            raise ResearchError("invalid_resource")
        target = urlsplit(self.url)
        if (
            target.fragment
            or self.url == document
            or len(self.url) > 512
            or not re.fullmatch(r"/[a-zA-Z0-9._/-]*", target.path)
            or not re.fullmatch(r"[a-zA-Z0-9_=&.-]*", target.query)
        ):
            raise ResearchError("invalid_resource")
        if self.kind == "json":
            if (
                target.netloc != urlsplit(document).netloc
                or self.digest
                or not isinstance(self.fields, tuple)
                or not 1 <= len(self.fields) <= 24
                or any(not re.fullmatch(r"[a-zA-Z0-9_.-]{1,96}", f) for f in self.fields)
            ):
                raise ResearchError("invalid_resource")
        elif self.fields or not re.fullmatch(r"[0-9a-f]{64}", self.digest):
            raise ResearchError("invalid_resource")

    def load(self, context):
        ctx = Context(context.ledger, self.url)
        ctx.deadline = min(ctx.deadline, context.deadline)
        reader = HttpsReader()
        reader._types = _TYPES[self.kind]
        reader._body_limit = _LIMIT
        page = reader.fetch(self.url, context=ctx)
        if page.reason or page.origin_status != 200:
            raise ResearchError(page.reason or "resource_unavailable")
        raw = page.text.encode()
        if not raw or len(raw) > _LIMIT:
            raise ResearchError("resource_size")
        if self.kind != "json":
            if hashlib.sha256(raw).hexdigest() != self.digest:
                raise ResearchError("resource_mismatch")
            return page.text
        try:
            data = json.loads(page.text, object_pairs_hook=_object)
            projected = _project(data, self.fields)
            return json.dumps(projected, ensure_ascii=False, allow_nan=False).encode().decode()
        except (ValueError, RecursionError):
            raise ResearchError("resource_schema") from None


def _project(value, paths, depth=0):
    """Drop all unknown JSON keys. A scalar grant cannot expose nested objects."""
    if depth > 10:
        raise ValueError
    if isinstance(value, list):
        if len(value) > 512:
            raise ValueError
        return [_project(item, paths, depth + 1) for item in value]
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            allowed = [p.partition(".")[2] for p in paths if p.partition(".")[0] == key]
            if allowed:
                out[key] = _project(item, allowed, depth + 1)
        if not out:
            raise ValueError
        return out
    if "" not in paths:
        raise ValueError
    return value


@dataclass(frozen=True)
class Step:
    """Wait for visible text in a reviewed region after a bounded read-only action."""

    ready: str
    action: str = "wait"
    target: str = ""
    label: str = ""
    count: int = 1
    fragment: str = ""

    def wire(self):
        if (
            self.action not in {"wait", "click", "scroll"}
            or type(self.count) is not int
            or not 1 <= self.count <= 100
            or not re.fullmatch(r"[a-zA-Z0-9#. _-]{1,80}", self.ready)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{0,40}", self.fragment)
        ):
            raise ResearchError("invalid_step")
        if self.action == "click":
            if (
                not re.fullmatch(r"[a-zA-Z0-9#. _-]{1,80}", self.target)
                or not self.label.strip()
                or not self.label.isprintable()
                or len(self.label) > 80
            ):
                raise ResearchError("invalid_step")
        elif self.target or self.label or self.fragment:
            raise ResearchError("invalid_step")
        return [self.action, self.target, self.label, self.ready, self.count, self.fragment]


@dataclass(frozen=True)
class Recipe:
    """Caller-reviewed configuration. Never infer authorization from markup."""

    document: str
    resources: tuple[Resource, ...]
    steps: tuple[Step, ...]

    def wire(self, url):
        if (
            validate_url(self.document) != url
            or self.document != url
            or urlsplit(url).fragment
            or not isinstance(self.resources, tuple)
            or len(self.resources) > 4
            or not isinstance(self.steps, tuple)
            or not 1 <= len(self.steps) <= 2
            or not all(isinstance(s, Step) for s in self.steps)
        ):
            raise ResearchError("invalid_recipe")
        grants = {}
        for item in self.resources:
            if not isinstance(item, Resource) or item.url in grants:
                raise ResearchError("invalid_resource")
            item.check(url)
            grants[item.url] = item.kind
        return dict(document=url, grants=grants, steps=[s.wire() for s in self.steps])


class Broker:
    def __init__(self, recipe, context):
        self.recipe = recipe
        self.context = context
        self.used = set()

    def respond(self, frame):
        if not re.fullmatch(rb"\?[0-3]\n", frame):
            raise ResearchError("browser_protocol")
        index = int(frame[1:2])
        if index >= len(self.recipe.resources) or index in self.used:
            raise ResearchError("browser_protocol")
        self.used.add(index)
        self.context.check()
        item = self.recipe.resources[index]
        data = item.load(self.context)
        self.context.note("served_" + item.kind)
        return json.dumps(data, ensure_ascii=False).encode() + b"\n"

    def run(self, command, payload, timeout, *, env):
        # Only a grant number crosses the worker-to-network boundary.
        with subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
        ) as proc:
            timer = Timer(timeout, proc.kill)
            timer.daemon = True
            timer.start()
            try:
                proc.stdin.write(payload)
                proc.stdin.flush()
                while True:
                    line = proc.stdout.readline(2**20 + 1)
                    if not line.startswith(b"?"):
                        break
                    proc.stdin.write(self.respond(line))
                    proc.stdin.flush()
                proc.stdin.close()
                if proc.wait(timeout=2) or not line:
                    raise ResearchError(
                        "browser_timeout" if not timer.is_alive() else "browser_disabled"
                    )
                return line
            finally:
                timer.cancel()
                if proc.poll() is None:
                    proc.kill()
