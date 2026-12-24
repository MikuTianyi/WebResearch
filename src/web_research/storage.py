"""Owner-only run directories, with result.json as the commit marker."""

import json
import os
import time
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile

from .localio import read_local, reserve, verify_owner
from .models import FetchResult, ResearchError, identifier
from .report import markdown

_MAX_ARCHIVE = 32 * 1024 * 1024


def encode(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n"


def _write(path, text):
    if len(text.encode("utf-8")) > _MAX_ARCHIVE:
        raise ResearchError("archive_limit")
    with NamedTemporaryFile(
        "w", encoding="utf-8", newline="\n", dir=path.parent, delete=False
    ) as temp:
        temp.write(text)
        temp.flush()
        os.fsync(temp.fileno())
    os.replace(temp.name, path)


def _retained(snapshot, refs):
    # Keep the cited material first, then limited local context for offline recall.
    result = asdict(snapshot)
    blocks = result.pop("blocks")
    keep = set()
    remaining = 256 * 1024
    for block in sorted(blocks, key=lambda b: b["id"] not in refs):
        cited = block["id"] in refs
        if snapshot.visibility == "public" and not cited and block["visibility"] != "visible":
            continue
        size = len(encode(block).encode("utf-8"))
        if not cited and size > remaining:
            continue
        keep.add(block["id"])
        remaining -= size
    result["blocks"] = [b for b in blocks if b["id"] in keep]
    if len(keep) < len(blocks):
        result["omitted"] += ("retention_limit",)
    return result


class Archive:
    def write(self, path, report, snapshots, events, *, reserved=False):
        path = Path(path)
        if not reserved:
            reserve(path)
        verify_owner(path)
        if any(path.iterdir()):
            raise ResearchError("output_exists")
        if isinstance(report, FetchResult):
            result = asdict(report)
            if report.content:
                _write(path / "content.md", report.content)
            _write(path / "events.jsonl", "".join(map(encode, events)))
            _write(path / "result.json", encode(result))
            return result
        refs = {}
        items = list(report.findings) + list(report.leads)
        for conflict in report.conflicts:
            items.extend(conflict["alternatives"])
        for item in items:
            for ref in item["refs"]:
                refs.setdefault(ref["snapshot_id"], set()).add(ref["block_id"])
        saved = [_retained(s, refs.get(s.id, set())) for s in snapshots.values()]
        evidence = dict(task_id=report.task_id, schema_version=1, snapshots=saved)
        payload = encode(evidence)
        _write(path / "evidence.json", payload)
        _write(path / "events.jsonl", "".join(map(encode, events)))
        _write(path / "report.md", markdown(report))
        result = asdict(report)
        result["evidence_sha256"] = sha256(payload.encode("utf-8")).hexdigest()
        _write(path / "result.json", encode(result))
        return result

    def recall(self, path, snapshot_id, block_id, *, task_id=None, now=None):
        path = Path(path)
        verify_owner(path)
        identifier(snapshot_id)
        identifier(block_id)
        try:
            result = json.loads(read_local(path / "result.json", _MAX_ARCHIVE))
            payload = read_local(path / "evidence.json", _MAX_ARCHIVE)
            if sha256(payload).hexdigest() != result["evidence_sha256"]:
                raise ResearchError("access_denied")
            evidence = json.loads(payload)
            if result["schema_version"] != 1 or evidence["schema_version"] != 1:
                raise ResearchError("unsupported_version")
            expected = result["task_id"]
            identifier(expected)
            if expected != evidence["task_id"] or (task_id is not None and expected != task_id):
                raise ResearchError("access_denied")
            (snap,) = [s for s in evidence["snapshots"] if s["id"] == snapshot_id]
            (source,) = [s for s in result["sources"] if s["snapshot_id"] == snapshot_id]
            if (
                snap["task_id"] != expected
                or snap["source_id"] != source["source_id"]
                or snap["url"] != source["url"]
                or snap["visibility"] != source["visibility"]
                or snap["visibility"] != result["mode"]
            ):
                raise ResearchError("access_denied")
            if not (time.time() if now is None else now) < snap["expires_at"]:
                raise ResearchError("expired")
            (block,) = [b for b in snap["blocks"] if b["id"] == block_id]
            return block
        except ResearchError:
            raise
        except (ValueError, TypeError, KeyError, RecursionError, IndexError):
            raise ResearchError("not_available") from None
