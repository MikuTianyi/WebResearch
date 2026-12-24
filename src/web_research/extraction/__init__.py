"""Static passage ranking and scoped extraction. Only registered profiles contain rules."""

import re
import unicodedata

from ..models import Block, Extraction, Goal, Observation, Profile
from .document import Document

_LOADING = re.compile(
    r"(?:(?:正在)?加载(?:中)?|loading(?:\s+data)?|読み込み中)[….\s]*", re.IGNORECASE
)
_EMPTY = re.compile(r"(?:[-—–?？]+|未知|待定|暂无|n/?a|null)", re.IGNORECASE)
_AUTH = re.compile(
    r"^(?:请先?登录|请登录|登录后(?:查看|继续)|登录以继续|(?:please )?(?:sign in|log in)(?: to\b|$))",
    re.IGNORECASE,
)
_DENIED = re.compile(
    r"^(?:拒绝访问|访问受限|请完成人机验证|access denied\b|verify you are human\b)", re.IGNORECASE
)
_SENTENCE = re.compile(r".+?(?:[。！？!?\n；;]|\.(?=\s)|$)")
_VERSION = re.compile(r"(?<![0-9.])\d+(?:\.\d+)+(?![\d.])")


def _key(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _anchor(text):
    # ASCII identifier boundaries still permit neighbouring CJK words.
    return re.compile(r"(?<![a-z0-9_])(?<!\d\.)" + re.escape(text) + r"(?![a-z0-9_]|[.-][a-z0-9])")


def _terms(text):
    for part in re.findall(
        r"[a-z0-9_]+(?:[.-][a-z0-9_]+)*|[\u3040-\u30ff\u3400-\u9fff]+|[^\W_]+", text
    ):
        if len(part) > 2 and "\u3040" <= part[0] <= "\u9fff":
            yield from (part[i : i + 2] for i in range(len(part) - 1))
        else:
            yield part


def _passages(blocks, query):
    phrase = _key(query)
    terms = set(_terms(phrase))
    ranked = []
    for block in blocks:
        body = _key(block.text)
        title = _key(" ".join(block.headings + block.headers))
        words = set(_terms(body))
        direct = bool(phrase and phrase in body)
        title_hit = bool(terms.intersection(_terms(title)))
        coverage = len(words & terms)
        if phrase and not (direct or title_hit or coverage):
            continue
        ranked.append(((direct, title_hit, coverage), body, block))

    seen = set()
    for _, body, block in sorted(ranked, key=lambda item: item[0], reverse=True):
        if body in seen:
            continue
        seen.add(body)
        yield Observation("passage", block.text, block.id, block.text)
        if len(seen) == 3:
            break


def _known(value):
    return value and not _LOADING.fullmatch(value) and not _EMPTY.fullmatch(value)


def _table_fields(block: Block, required, profile, inherited):
    headers = [_key(header) for header in block.headers]
    if len(headers) != len(block.cells):
        return
    for field in required:
        name = _key(profile.columns.get(field, ""))
        if name and headers.count(name) == 1:
            index = headers.index(name)
            value = block.cells[index]
            # Inherited values can locate rows but cannot be quoted as their own text.
            if index not in inherited and _known(value) and value in block.text:
                yield Observation(field, value, block.id, value)


def _scope(blocks, goal, profile):
    """Anchor by column when the profile defines keys, never by a nearby matching title."""
    keys = tuple(map(_key, goal.anchors))
    anchors = tuple(_anchor(key) for key in keys)
    columns = tuple(map(_key, profile.anchor_columns))
    if columns and (keys or goal.required) and len(columns) != len(keys):
        return
    for block in blocks:
        if not keys:
            yield block
        elif block.kind != "table_row":
            text = _key(block.text)
            if all(pattern.search(text) for pattern in anchors):
                yield block
        elif columns:
            headers = tuple(map(_key, block.headers))
            if len(headers) == len(block.cells) and all(
                headers.count(name) == 1 and _key(block.cells[headers.index(name)]) == key
                for name, key in zip(columns, keys)
            ):
                yield block
        elif set(keys).issubset(map(_key, block.cells)):
            yield block


def _scoped_fields(blocks, goal, profile, inherited):
    keys = tuple(map(_key, goal.anchors))
    versions = {key for key in keys if _VERSION.fullmatch(key)}
    patterns = {
        name: re.compile(profile.patterns[name])
        for name in goal.required
        if name in profile.patterns
    }
    anchors = tuple(_anchor(key) for key in keys)
    for block in blocks:
        if block.kind == "table_row":
            yield from _table_fields(block, goal.required, profile, inherited.get(block.id, ()))
        elif patterns:
            for sentence in _SENTENCE.finditer(block.text):
                quote = sentence[0].strip()
                normalized = _key(quote)
                if not all(a.search(normalized) for a in anchors):
                    continue
                if versions and set(_VERSION.findall(normalized)) - versions:
                    continue
                for field, pattern in patterns.items():
                    match = pattern.search(quote)
                    if match:
                        value = (match.group("value") or "").strip()
                        if _known(value):
                            yield Observation(field, value, block.id, quote)


def extract(
    text: str, goal: Goal, profile: Profile, *, content_type: str = "text/html"
) -> Extraction:
    """Keep locator-bearing originals separate from normalized matching and ranking."""
    doc = Document()
    doc.parse(text, content_type)
    visible = [b for b in doc.blocks if b.visibility == "visible" and b.kind != "table_header"]
    first = list(doc.headings.values())
    first.extend(b.text for b in visible[:2])
    if doc.password or any(_AUTH.match(line) for line in first):
        return Extraction((), (), "auth_required")
    if any(_DENIED.match(line) for line in first):
        return Extraction((), (), "restricted")

    dynamic = (
        doc.busy
        or any(_LOADING.fullmatch(s) for s in doc.headings.values())
        or any(_LOADING.fullmatch(s) for b in visible for s in (b.text, *b.cells))
    )
    eligible = [block for block in visible if not _LOADING.fullmatch(block.text)]
    scoped = list(_scope(eligible, goal, profile))
    matches = (
        _scoped_fields(scoped, goal, profile, doc.inherited)
        if goal.required
        else _passages(scoped, goal.query)
    )
    found = []
    for match in matches:
        if len(found) >= 256:
            doc.omitted.add("observation_limit")
            break
        found.append(match)
    reason = ""
    if not found or set(goal.required) - {item.field for item in found}:
        if dynamic:
            reason = "dynamic_gap"
        elif not visible and not doc.blocks:
            reason = "shell"
        elif eligible and not scoped:
            reason = "mismatch"
        else:
            reason = "not_observed"

    for block in doc.blocks:
        if block.kind == "jsonld":
            if len(found) >= 256:
                doc.omitted.add("observation_limit")
                break
            field = block.locator.rsplit("/", 1)[-1]
            found.append(Observation(field, block.text, block.id, block.text, "structured_lead"))
    return Extraction(tuple(doc.blocks), tuple(found), reason, tuple(sorted(doc.omitted)))
