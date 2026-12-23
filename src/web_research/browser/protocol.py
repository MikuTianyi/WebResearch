"""Validate the untrusted worker reply before creating local evidence or audit events."""

import html
import json
import re

_LIMIT = 64 * 1024
_REASONS = ("rendered", "browser_error", "browser_disabled", "browser_timeout", "browser_blocked")
_FIELDS = {"reason", "served", "bytes", "actions", "navigations", "blocked", "version", "rows"}


def _object(items):
    decoded = dict(items)
    if len(decoded) != len(items):
        raise ValueError
    return decoded


def _markup(rows):
    if not isinstance(rows, list) or not 1 <= len(rows) <= 32:
        raise ValueError
    result = ["<table>"]
    for i, row in enumerate(rows):
        if not isinstance(row, list) or not 1 <= len(row) <= 8:
            raise ValueError
        tag = "td" if i else "th"
        result.append("<tr>")
        for value in row:
            if not isinstance(value, str) or len(value) > 512 or not value.isprintable():
                raise ValueError
            result.append(f"<{tag}>{html.escape(value)}</{tag}>")
        result.append("</tr>")
    markup = "".join(result) + "</table>"
    if len(markup.encode("utf8")) > _LIMIT:
        raise ValueError
    return markup


def decode(payload, sample):
    if len(payload) > _LIMIT:
        raise ValueError
    info = json.loads(payload.decode("utf8"), object_pairs_hook=_object)
    if not isinstance(info, dict) or info.keys() - _FIELDS or info.get("reason") not in _REASONS:
        raise ValueError
    reason = info["reason"]
    count = info["navigations"]
    actions = info.get("actions", 0)
    served = info.get("served", [])
    blocked = info.get("blocked", False)
    version = info.get("version")
    if (
        type(count) is not int
        or count not in (0, 1)
        or type(actions) is not int
        or not 0 <= actions <= int(sample.expand) * count
        or type(blocked) is not bool
        or blocked != (reason == "browser_blocked")
        or not isinstance(served, list)
        or version is not None
        and (
            not isinstance(version, str)
            or not re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,6}){1,3}", version)
        )
    ):
        raise ValueError
    resources = [(sample.url, sample.html)]
    if sample.data:
        resources.append((sample.resource, sample.data))
    expected = [url for url, _ in resources]
    if served != expected[: len(served)] or (served and not count):
        raise ValueError
    size = sum(len(body.encode("utf8")) for _, body in resources[: len(served)])
    if type(info.get("bytes", 0)) is not int or info.get("bytes", 0) != size or size > _LIMIT:
        raise ValueError
    if reason == "rendered":
        if served != expected or actions != int(sample.expand) or not version:
            raise ValueError
        info["html"] = _markup(info.pop("rows"))
    elif "rows" in info:
        raise ValueError
    return info
