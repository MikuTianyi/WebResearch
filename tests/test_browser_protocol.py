"""The host alone supplies markup and vetting, including for failed navigations."""

import json
import subprocess

import pytest

from web_research.browser import SAMPLES, run_demo
from web_research.browser.protocol import decode


def message(**fields):
    sample = SAMPLES["dynamic"]
    reply = dict(
        reason="rendered",
        navigations=1,
        actions=0,
        blocked=False,
        version="123.4",
        served=[sample.url, sample.resource],
        bytes=len(sample.html.encode()) + len(sample.data.encode()),
        rows=[["标记"], ["<script>example</script>"]],
    )
    return json.dumps({**reply, **fields}).encode()


def test_host_builds_markup_from_text():
    result = decode(message(), SAMPLES["dynamic"])
    assert "<script>" not in result["html"]
    assert "&lt;script&gt;example&lt;/script&gt;" in result["html"]
    assert "rows" not in result


@pytest.mark.parametrize(
    "change",
    [
        {"rows": [["X"]] * 33},
        {"rows": [["X"] * 9]},
        {"rows": [["x" * 513]]},
        {"rows": [[None]]},
        {"rows": [["hidden\ntext"]]},
        {"rows": [["x" * 512] * 8] * 20},
        {"navigation": "file:///private"},
        {"version": "private"},
        {"blocked": True},
        {"actions": 1},
        {"navigations": True},
        {"bytes": 0},
        {"html": "<script>example</script>"},
        {"reason": "browser_error"},
        {"served": [SAMPLES["dynamic"].resource, SAMPLES["dynamic"].url]},
    ],
)
def test_reject_unexpected_data(change):
    with pytest.raises(ValueError):
        decode(message(**change), SAMPLES["dynamic"])


def test_malformed_or_duplicated_keys():
    with pytest.raises(ValueError):
        decode(
            b'{"reason":"rendered","reason":"browser_disabled","navigations":0}', SAMPLES["static"]
        )


def test_rejected_metadata_is_not_archived(monkeypatch, tmp_path):
    bad = dict(
        reason="browser_error", served=["https://fixture.invalid/?private-canary"], navigations=1
    )

    def fake(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, json.dumps(bad).encode())

    monkeypatch.setattr(subprocess, "run", fake)
    out = tmp_path / "archive"
    report = run_demo("dynamic", out=out)
    assert not report.findings
    assert report.usage["browser"]["reason"] == "browser_disabled"
    for path in out.iterdir():
        assert b"private-canary" not in path.read_bytes()
