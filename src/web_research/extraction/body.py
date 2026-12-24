"""Produce a query-independent document instead of ranking excerpt candidates."""

import html
import re
from dataclasses import replace

from ..evidence import _SENSITIVE
from ..models import MAX_BYTES, Page
from . import _AUTH, _DENIED, _LOADING
from .document import Document

_PLACEHOLDER = re.compile(
    r"(?i)^(?:(?:please|you (?:need to|must))\s+)?(?:enable|turn on) javascript\b"
    r"|^javascript (?:is )?(?:required|disabled)\b|^请(?:开启|启用)\s*javascript"
)
_HEADING = re.compile(r"^#{1,6}\s+")
_TABLE = re.compile(r"^table (\d+),")


def _plain(text):
    return " ".join(text.split())


def _literal(text):
    # Generated Markdown must not turn text from a DOM node into active HTML or images.
    return html.escape(_plain(text), quote=False).replace("[", r"\[")


def _markup(document):
    table = None
    for block in document.blocks:
        if block.visibility != "visible" or block.kind == "title":
            continue
        if _SENSITIVE.search(block.text):
            document.omitted.add("sensitive_content")
            continue
        if block.kind.startswith("table_"):
            group = _TABLE.match(block.locator)
            key = group[1] if group else block.id
            cells = [_literal(c).replace("|", r"\|") for c in block.text.split("\t")]
            row = "| " + " | ".join(cells) + " |"
            if table != key:
                table = key
                if block.kind == "table_header":
                    yield "\n" + row
                    row = "| " + " | ".join("---" for _ in cells) + " |"
                else:
                    yield "\n| " + " | ".join("" for _ in cells) + " |"
                    yield "| " + " | ".join("---" for _ in cells) + " |"
            yield row
            continue
        table = None
        tag = block.locator.split()[0]
        text = _literal(block.text)
        if re.fullmatch("h[1-6]", block.kind):
            yield "\n" + "#" * int(block.kind[1]) + " " + text
        elif tag == "li":
            yield "- " + text
        elif tag == "pre":
            yield "\n" + "\n".join("    " + line for line in block.text.splitlines())
        else:
            yield "\n" + text


def _text(page, dropped):
    markdown = page.extractor_version == "deepseek-fetch-v1"
    outline = dict(page.outline)
    for i, line in enumerate(page.text.split("\n")):
        if _SENSITIVE.search(line):
            dropped.add("sensitive_content")
            continue
        if markdown:
            yield line.rstrip("\r")
        elif line.strip():
            tag = outline.get(i, "")
            if tag == "li":
                yield "- " + _literal(line)
            elif re.fullmatch("h[1-6]", tag):
                yield "\n" + "#" * int(tag[1]) + " " + _literal(line)
            else:
                yield "\n" + _literal(line)


def _meaning(lines, title):
    seen = 0
    for line in lines:
        s = _HEADING.sub("", line.strip()).strip("*_ \t")
        if not s or not any(c.isalnum() for c in s):
            continue
        seen += 1
        if seen <= 3:
            if _AUTH.match(s):
                return "auth_required"
            if _DENIED.match(s):
                return "restricted"
        if (
            _HEADING.match(line.strip())
            or s == title
            or _LOADING.fullmatch(s)
            or _PLACEHOLDER.match(s)
        ):
            continue
        return ""
    return "shell"


def format_page(page):
    """Keep all visible sections within the reader limits. Never promote a denial to body text."""
    if page.reason:
        return page
    if page.origin_status not in (200, None):
        return Page(reason="unexpected_status", origin_status=page.origin_status)
    if len(page.text.encode("utf8")) > MAX_BYTES:
        return Page(reason="too_large")
    title = page.title
    dropped = set()
    if page.content_type.split(";")[0].strip().lower() == "text/plain":
        lines = list(_text(page, dropped))
    else:
        doc = Document(full=True)
        doc.parse(page.text, page.content_type)
        if doc.password:
            return Page(reason="auth_required")
        title = next((b.text for b in doc.blocks if b.kind == "title"), title)
        lines = list(_markup(doc))
        dropped.update(doc.omitted)
    if not title:
        title = next((line.strip()[2:] for line in lines if line.strip().startswith("# ")), "")
    title = _plain(title)
    if _SENSITIVE.search(title):
        title = ""
        dropped.add("sensitive_title")
    if _DENIED.match(title) or _AUTH.match(title):
        return Page(reason="restricted" if _DENIED.match(title) else "auth_required")
    reason = _meaning(lines, title)
    if reason:
        return Page(reason=reason)
    content = "\n".join(lines).strip("\n")
    if len(content.encode()) > MAX_BYTES:
        content = content.encode()[:MAX_BYTES].decode("utf8", "ignore")
        dropped.add("output_limit")
    return replace(
        page,
        title=title,
        text=content,
        content_type="text/markdown",
        render_omitted=page.render_omitted or bool(dropped),
    )
