"""Bounded static observations. Scripts, resource references and actions stay inert."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser

from ..models import Block

_VOID = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}
_SKIP = {
    "script",
    "style",
    "template",
    "noscript",
    "iframe",
    "canvas",
    "svg",
    "nav",
    "footer",
    "button",
    "select",
    "textarea",
}
_HEADING = {"h1", "h2", "h3", "h4", "h5", "h6"}
_ROW_GROUP = {"thead", "tbody", "tfoot"}
_BREAK = _HEADING | {
    "p",
    "article",
    "section",
    "aside",
    "main",
    "div",
    "li",
    "ul",
    "ol",
    "pre",
    "hr",
    "dd",
    "dt",
    "blockquote",
    "address",
    "figure",
    "figcaption",
    "title",
    "caption",
    "header",
    "table",
    "tr",
    "td",
    "th",
    "body",
    "form",
    "details",
    "summary",
}
_HIDDEN = re.compile(
    r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse))\b", re.IGNORECASE
)
_MAX_TEXT = 16384
_MAX_WIDTH = 128
_DATA_SOURCE = re.compile(
    r"\b(?:fetch|for|XMLHttpRequest|setTimeout|setInterval)\s*\(|\.(?:forEach|map|each|getJSON)\s*\("
)
_DOM_WRITE = re.compile(
    r"\.(?:append|appendChild|replaceChildren|insertAdjacentHTML|html)\s*\("
    r"|\bdocument\.write(?:ln)?\s*\(|\.(?:innerHTML|textContent|innerText)\s*=(?!=)"
)


class _Limit(Exception):
    """Stop processing without trying to recover a partly parsed block."""


def _span(attrs, key):
    value = attrs.get(key, "1")
    if not re.fullmatch(r"[0-9]{1,3}", value) or not 0 < int(value) <= _MAX_WIDTH:
        raise _Limit("invalid_span")
    return int(value)


@dataclass
class _Cell:
    header: bool
    rows: int
    cols: int
    parts: list[str] = field(default_factory=list)
    hidden: list[str] = field(default_factory=list)


class _Table:
    def __init__(self, index, depth):
        self.index = index
        self.depth = depth
        self.headers = ()
        self.caption = ""
        self.spanning = {}
        self.row = 0
        self.cells = []
        self.cell = None

    def start_cell(self, tag, attrs):
        if len(self.cells) >= _MAX_WIDTH:
            raise _Limit("table_width")
        self.cell = _Cell(tag == "th", _span(attrs, "rowspan"), _span(attrs, "colspan"))
        self.cells.append(self.cell)

    def finish_row(self, doc, hidden):
        if not self.cells:
            return
        self.row += 1
        loc = f"table {self.index}, row {self.row}"
        if self.caption:
            loc += " (" + self.caption + ")"
        # Keep inherited coordinates separate from the physical row used for quotes.
        grid = {i: value for i, (_, _, value) in self.spanning.items()}
        inherited = [f"{i + 1}←{origin}" for i, (_, origin, _) in self.spanning.items()]
        self.spanning = {i: entry for i, entry in self.spanning.items() if entry[0] > self.row}
        physical = []
        col = 0
        header = all(c.header for c in self.cells)
        inherited_columns = frozenset(grid)
        for cell in self.cells:
            while col in grid:
                col += 1
            if col + cell.cols > _MAX_WIDTH:
                raise _Limit("table_width")
            if cell.hidden:
                doc.add("table_cell", "".join(cell.hidden), f"{loc}, col {col + 1}", "hidden")
            value = "".join(cell.parts).strip()
            physical.append(value)
            # An unlabelled colspan cannot establish which one of several roles applies.
            assigned = value if cell.cols == 1 and not cell.hidden and not hidden else ""
            for i in range(col, col + cell.cols):
                if i in grid:
                    raise _Limit("overlapping_cells")
                grid[i] = assigned
                if cell.rows > 1:
                    self.spanning[i] = (self.row + cell.rows - 1, self.row, assigned)
            col += cell.cols
        if inherited:
            loc += ", rowspan " + ", ".join(inherited)
        cells = tuple(grid.get(i, "") for i in range(max(grid) + 1))
        if sum(map(len, cells)) > _MAX_TEXT:
            raise _Limit("large_row")
        if header and not hidden:
            self.headers = cells
        block_id = doc.add(
            "table_header" if header else "table_row",
            "\t".join(physical),
            loc,
            "hidden" if hidden else "visible",
            headers=self.headers,
            cells=cells,
        )
        if block_id and inherited_columns:
            doc.inherited[block_id] = inherited_columns
        self.cells.clear()
        self.cell = None


class Document(HTMLParser):
    def __init__(self, *, full=False):
        super().__init__(convert_charrefs=True)
        self.full = full
        self.blocks = []
        self.inherited = {}
        self.omitted = set()
        self.headings = {}
        self.stack = []
        self.parts = []
        self.tag = "text"
        self.table = None
        self.table_index = 0
        self.password = False
        self.busy = False
        self.renders_data = False
        self.inline_script = False
        self.json_parts = None
        self.json_index = 0
        self._retained = 0

    @property
    def hidden(self):
        return bool(self.stack and self.stack[-1][1])

    @property
    def skipping(self):
        return bool(self.stack and self.stack[-1][2])

    def add(self, kind, text, locator, visibility="visible", **kwargs):
        if not self.full or not kind.startswith("table_"):
            text = text.strip()
        if not text.strip():
            return
        if len(text) > _MAX_TEXT:
            self.omitted.add("large_block")
            return
        headings = () if self.full else tuple(self.headings.values())
        self._retained += len(text) + len(locator) + sum(map(len, headings))
        self._retained += sum(len(s) for values in kwargs.values() for s in values)
        if len(self.blocks) >= 4096 or self._retained > 2 * 1024 * 1024:
            raise _Limit("document_limit")
        self.blocks.append(
            Block(
                f"b{len(self.blocks) + 1}",
                kind,
                text,
                locator,
                visibility,
                headings,
                **kwargs,
            )
        )
        return self.blocks[-1].id

    def _flush(self):
        text = "".join(self.parts).strip()
        self.parts.clear()
        if not text:
            return
        if self.tag in _HEADING | {"title"} and not self.hidden:
            if self.full:
                self.add(self.tag, text, self.tag)
            level = 0 if self.tag == "title" else int(self.tag[-1])
            self.headings = {k: v for k, v in self.headings.items() if k < level}
            if len(text) <= 512:
                self.headings[level] = text
            else:
                self.omitted.add("large_heading")
        elif self.tag == "caption" and self.table and not self.hidden:
            self.table.caption = text[:256]
            if self.full:
                self.add("caption", text, "caption")
        else:
            self.add(
                "paragraph",
                text,
                f"{self.tag} {len(self.blocks) + 1}",
                "hidden" if self.hidden else "visible",
            )

    def handle_starttag(self, tag, attrs):
        attrs = {key: value or "" for key, value in attrs}
        if len(self.stack) >= 128:
            raise _Limit("deep_markup")
        # The closing tags of rows and cells are optional in HTML.
        if self.table and not self.skipping:
            if tag in _ROW_GROUP | {"tr"} and any(
                t == "tr" for t, _, _ in self.stack[self.table.depth :]
            ):
                self.handle_endtag("tr")
            elif tag in {"td", "th"} and self.table.cell:
                self.handle_endtag("th" if self.table.cell.header else "td")
            if tag in _ROW_GROUP:
                self.table.spanning.clear()
        navigation = attrs.get("role", "").lower() == "navigation"
        hidden = (
            self.hidden
            or "hidden" in attrs
            or attrs.get("aria-hidden", "").lower() == "true"
            or bool(_HIDDEN.search(attrs.get("style", "")))
            or navigation
            or tag == "details"
            and "open" not in attrs
        )
        skip = self.skipping or tag in _SKIP or (navigation and not self.table)
        if not self.skipping:
            if tag in _BREAK or skip or hidden != self.hidden:
                self._flush()
            if tag in _BREAK:
                self.tag = tag
            if not hidden:
                if tag == "input" and attrs.get("type", "").lower() == "password":
                    self.password = True
                if attrs.get("aria-busy") == "true":
                    self.busy = True
                if tag == "script":
                    media = attrs.get("type", "").split(";")[0].strip().lower()
                    if media == "application/ld+json":
                        self.json_parts = []
                    elif "src" not in attrs and media in {
                        "",
                        "module",
                        "text/javascript",
                        "application/javascript",
                    }:
                        self.inline_script = True
            if tag == "table" and not skip:
                if self.table:
                    raise _Limit("nested_table")
                self.table_index += 1
                self.table = _Table(self.table_index, len(self.stack))
            if tag in {"td", "th"} and self.table:
                self.table.start_cell(tag, attrs)
            if tag == "br":
                self.handle_data("\n")
        if tag not in _VOID:
            self.stack.append((tag, hidden, skip))

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                break
        else:
            return
        while len(self.stack) > index:
            name, hidden, skip = self.stack[-1]
            if name == "script":
                self.inline_script = False
            if name == "script" and self.json_parts is not None:
                self._jsonld("".join(self.json_parts))
                self.json_parts = None
            if not skip:
                parent_hidden = bool(len(self.stack) > 1 and self.stack[-2][1])
                if name in _BREAK or hidden != parent_hidden:
                    self._flush()
                if name in _BREAK:
                    self.tag = "text"
                if self.table:
                    if name in {"td", "th"}:
                        self.table.cell = None
                    if name in {"tr", "table"}:
                        self.table.finish_row(self, hidden)
                    if name in _ROW_GROUP:
                        self.table.spanning.clear()
                    if name == "table":
                        self.table = None
            self.stack.pop()

    def handle_data(self, data):
        if self.json_parts is not None:
            self.json_parts.append(data)
        elif self.inline_script:
            # A hint for incomplete results only. Never execute or retain script text.
            if _DATA_SOURCE.search(data) and _DOM_WRITE.search(data):
                self.renders_data = True
        elif self.skipping:
            return
        elif self.table and self.table.cell:
            cell = self.table.cell
            (cell.hidden if self.hidden else cell.parts).append(data)
        else:
            self.parts.append(data)

    def _jsonld(self, text):
        if self.full:
            return
        self.json_index += 1
        if len(text.encode("utf-8")) > 512 * 1024:
            self.omitted.add("large_jsonld")
            return
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):
            self.omitted.add("invalid_jsonld")
            return

        def visit(value, pointer, depth):
            if depth > 32:
                self.omitted.add("deep_jsonld")
                return
            if isinstance(value, list):
                for i, child in enumerate(value):
                    visit(child, f"{pointer}/{i}", depth + 1)
            elif isinstance(value, dict):
                for key, child in value.items():
                    if len(key) > 128 or not key.isprintable():
                        continue
                    path = pointer + "/" + key.replace("~", "~0").replace("/", "~1")
                    if key in {
                        "creditText",
                        "headline",
                        "datePublished",
                        "version",
                        "name",
                    } and isinstance(child, str):
                        if child.isprintable():
                            self.add("jsonld", child, path, "structured")
                    else:
                        visit(child, path, depth + 1)

        visit(data, f"jsonld {self.json_index}#", 0)

    def parse(self, text, content_type):
        try:
            if content_type.split(";")[0].strip().lower() == "text/plain":
                for i, line in enumerate(text.splitlines(), 1):
                    self.add("paragraph", line, f"line {i}")
            else:
                self.feed(text)
                self.close()
                if self.stack:
                    self.handle_endtag(self.stack[0][0])
                self._flush()
        except _Limit as exc:
            self.omitted.add(str(exc))
        except AssertionError:
            # html.parser rejects malformed declaration sections on older Python.
            self.omitted.add("invalid_markup")
