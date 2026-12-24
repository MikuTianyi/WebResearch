"""Validate and group evidence without combining text from different observations."""

import ipaddress
import re
from dataclasses import replace
from urllib.parse import urlsplit, urlunsplit

from .models import ResearchError


def public_url(url):
    """Do not persist query strings, view tokens or embedded credentials."""
    try:
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname or parts.username is not None:
            return ""
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    except ValueError:
        return ""


_SENSITIVE = re.compile(
    r"(?i)(?:\b[A-Z]:[\\/]|\\\\|(?:^|\s)/(?:home|users|var|etc|root|mnt|tmp)/|"
    r"\b(?:password|(?:access[_-]?)?token|api[_-]?key|authorization|secret|cookie)\s*[:=]|"
    r"\bbearer\s+\S+|\bsk-[a-z0-9_-]{16,}|https://[^\s/]+@)"
)


def public_query(text):
    if _SENSITIVE.search(text) or re.search(
        r"(?i)(?:(?:^|\s)/\S+|[\w.+-]+@[\w.-]+|\blocalhost\b|\b[\w-]+\.local\b|"
        r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})",
        text,
    ):
        raise ResearchError("private_query")
    for literal in re.findall(
        r"(?i)(?:\d{1,3}\.){3}\d{1,3}|[a-f0-9:]*::[a-f0-9:]*|(?:[a-f0-9]{1,4}:){7}[a-f0-9]{1,4}",
        text,
    ):
        try:
            address = ipaddress.ip_address(literal)
        except ValueError:
            continue
        if not address.is_global:
            raise ResearchError("private_query")


def filtered(parsed):
    """Omit entire sensitive blocks so an edited string never becomes a quote."""
    safe = tuple(
        b
        for b in parsed.blocks
        if not any(
            _SENSITIVE.search(item)
            for item in (b.text, b.locator, *b.cells, *b.headers, *b.headings)
        )
    )
    if len(safe) == len(parsed.blocks):
        return parsed
    ids = {b.id for b in safe}
    return replace(
        parsed,
        blocks=safe,
        omitted=parsed.omitted + ("sensitive_content",),
        observations=tuple(o for o in parsed.observations if o.block_id in ids),
    )


def verified(observation, block):
    if not block or not observation.quote.strip() or observation.quote not in block.text:
        return False
    if observation.block_id != block.id or not observation.value.strip():
        return False
    if observation.basis == "excerpt":
        return block.visibility == "visible" and observation.value in observation.quote
    return observation.basis == "structured_lead" and block.visibility == "structured"


def validate_ref(task_id, source_id, snapshot, ref):
    return (
        snapshot.task_id == task_id
        and snapshot.source_id == source_id == ref.get("source_id")
        and snapshot.id == ref.get("snapshot_id")
        and bool(ref.get("quote", "").strip())
        and any(
            block.id == ref["block_id"] and ref["quote"] in block.text for block in snapshot.blocks
        )
    )


def group(task_id, results, goal, profile):
    scope = {"anchors": goal.anchors}
    if profile.scope_keys and len(profile.scope_keys) == len(goal.anchors):
        scope = dict(zip(profile.scope_keys, goal.anchors))
    groups = {}
    leads = []
    for r in results:
        snap = r.snapshot
        if not snap or snap.task_id != task_id:
            continue
        blocks = {b.id: b for b in snap.blocks}
        for obs in r.observations:
            ref = dict(
                source_id=snap.source_id,
                snapshot_id=snap.id,
                block_id=obs.block_id,
                quote=obs.quote,
            )
            if not verified(obs, blocks.get(obs.block_id)) or not validate_ref(
                task_id, snap.source_id, snap, ref
            ):
                continue
            finding = dict(
                field=obs.field, value=obs.value, scope=scope, basis=obs.basis, refs=[ref]
            )
            if obs.basis == "structured_lead":
                leads.append({**finding, "scope": {}})
                continue
            values = groups.setdefault(obs.field, {})
            if obs.value in values:
                if ref not in values[obs.value]["refs"]:
                    values[obs.value]["refs"].append(ref)
            else:
                values[obs.value] = finding
    findings = []
    conflicts = []
    for name, values in groups.items():
        if name in goal.required and len(values) > 1:
            conflicts.append(dict(field=name, alternatives=list(values.values())))
        else:
            findings.extend(values.values())
    gaps = tuple(name for name in goal.required if name not in groups)
    return tuple(findings), gaps, tuple(conflicts), tuple(leads)
