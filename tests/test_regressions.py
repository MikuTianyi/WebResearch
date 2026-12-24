import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from web_research import Goal, Limits, Profile, ReadRequest, ResearchError, Service
from web_research.demo import demo
from web_research.evidence import public_query
from web_research.readers import HttpsReader, Response

URL = "https://example.org/v31"


def test_import_offline(tmp_path):
    script = """
import os,socket,subprocess
def denied(*args,**kwargs):
    raise AssertionError("side effect on import")
socket.getaddrinfo=socket.socket.connect=subprocess.Popen=denied
from web_research.cli import parser
assert "import-snapshot" in parser().format_help()
"""
    env = dict(
        os.environ,
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
    )
    subprocess.run([sys.executable, "-c", script], cwd=tmp_path, env=env, check=True, timeout=20)
    assert not list(tmp_path.iterdir())


def test_wrong_report_after_reusing_task_name(tmp_path):
    service = Service()
    first = service.import_snapshot(b"first", task_id="test")
    service.forget("test")
    second = service.import_snapshot(b"second", task_id="test")
    with pytest.raises(ResearchError, match="report_mismatch"):
        service.save(first, tmp_path / "bad")
    service.save(second, tmp_path / "ok")


def test_repeat_does_not_poison_budget():
    service, _, goal = demo("release")
    req = ReadRequest("t", "r1", URL, goal)
    service.read(req)
    with pytest.raises(ResearchError, match="request_id_reused"):
        service.read(replace(req, limits=Limits(urls=0)))
    assert (
        service.read(replace(req, request_id="r2", url="https://example.org/v32")).stop_reason
        == "mismatch"
    )


class Clock:
    now = 0

    def monotonic(self):
        return self.now

    def time(self):
        return self.now


def test_expired_replay():
    service, _, goal = demo("release")
    service.clock = Clock()
    req = ReadRequest("t", "r1", URL, goal)
    service.read(req)
    service.clock.now += 86400 * 10
    with pytest.raises(ResearchError, match="expired"):
        service.read(req)
    with pytest.raises(ResearchError, match="expired"):
        service.recall("t", "s1", "b1")


def test_private_query_checks():
    public_query("https://example.org/")
    for query in ("NAS 10.0.0.5", "172.17.2.8", "Bearer ABC", "[::1]", "[fd00::123]"):
        with pytest.raises(ResearchError, match="private_query"):
            public_query(query)


def test_sensitive_page_filtered(tmp_path):
    service = Service()
    report = service.import_snapshot(b"<p>Authorization: Bearer fakevalue</p><p>valid</p>")
    assert [f["value"] for f in report.findings] == ["valid"]
    out = tmp_path / "run"
    service.save(report, out)
    assert all(b"fakevalue" not in p.read_bytes() for p in out.iterdir())


def test_failed_read_retains_safe_location_and_count(tmp_path):
    responses = iter([Response(404), Response(403)])
    service = Service(reader=HttpsReader(lambda *args, **kwargs: next(responses)))
    report = service.read_url(URL + "?key=value#view")
    assert report.sources[0]["url"] == URL
    assert report.stop_reason == "restricted"
    assert report.usage["fetch_attempts"] == 1
    service.save(report, tmp_path / "failed")
    events = [
        json.loads(line) for line in (tmp_path / "failed" / "events.jsonl").read_text().splitlines()
    ]
    assert [e["origin_status"] for e in events if e["route"] == "https"] == [403]


@pytest.mark.parametrize("pattern", ["unscoped", "(?P<value>"])
def test_reject_bad_patterns(pattern):
    with pytest.raises(ResearchError, match="invalid_profile"):
        Profile(patterns={"field": pattern})


def test_import_is_text_when_declared():
    service = Service()
    result = service.import_snapshot(
        b"<b>alpha</b>", content_type="text/plain", goal=Goal(query="alpha")
    )
    assert result.findings[0]["value"] == "<b>alpha</b>"
