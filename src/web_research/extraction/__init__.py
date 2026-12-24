"""Static passage ranking and scoped extraction. Only registered profiles contain rules."""

import re
import unicodedata
from collections import Counter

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
    r"^(?:拒绝访问|访问受限|请完成人机验证|access denied\b|verify (?:that )?you are (?:a )?human\b|"
    r"403 forbidden\b|checking your browser\b|just a moment\.{2,}|security verification\b|"
    r"please (?:complete|solve) (?:the )?captcha\b)",
    re.IGNORECASE,
)
_SENTENCE = re.compile(r".+?(?:[。！？!?\n；;]|\.(?=\s)|$)")
_VERSION = re.compile(r"(?<![0-9.])\d+(?:\.\d+)+(?![\d.])")
_DATE = re.compile(
    r"\b\d{4}[-年/.]\s*(?:[（(][^）)\n]{1,16}[）)])?\d{1,2}[-月/.]\d{1,2}"
    r"|\b\d{1,2}(?:st|nd|rd|th)?\.?\s+[^\W\d_]{3,12},?\s+\d{4}\b"
    r"|\b[^\W\d_]{3,12}\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4}\b"
)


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
    counts = Counter(_terms(phrase))
    terms = set(counts)
    focus = {t for t, n in counts.items() if n > 1 and len(t) > 2}
    wants_date = bool(terms & {"when", "date", "dates", "日期", "何时", "いつ", "発売"})
    # Match a base label against a past participle in the question, e.g. remastered.
    terms.update(t[:-2] for t in tuple(terms) if len(t) >= 7 and t.endswith("ed"))
    initials = {t.casefold() for t in re.findall(r"\b[A-Z]{2,8}\b", query)}
    candidates = []
    frequency = Counter()
    for block in blocks:
        body = _key(block.text)
        title = _key(" ".join(block.headings + block.headers))
        hits = terms.intersection(_terms(body))
        context = terms.intersection(_terms(title))
        # Only a definition label can supply an inferred abbreviation for ranking.
        # Neither the stored text nor the set of confirmed fields is expanded.
        definition = block.locator.startswith("dt ")
        if initials and definition:
            words = re.findall(r"[a-z]+", body.split(" -- ", 1)[0])
            short = "".join(w[0] for w in words)
            if short in initials:
                hits.add(short)
        direct = bool(phrase and phrase in body)
        if phrase and not (direct or context or hits):
            continue
        frequency.update(hits)
        candidates.append((direct, definition, hits, context, body, block))

    ranked = []
    for direct, definition, hits, context, body, block in candidates:
        # Repeated page furniture should not outrank a distinctive line. Count
        # a heading once and prefer terms that also occur in the passage.
        score = len(hits | context) + sum(1 / frequency[t] for t in sorted(hits))
        if hits & focus:
            score += 2
        if wants_date and hits and _DATE.search(body):
            score += 3
        if definition and hits:
            score += 1
        ranked.append(((direct, score, len(hits), bool(context)), body, block))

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
        or doc.renders_data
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
