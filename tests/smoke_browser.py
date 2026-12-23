"""Opt-in real, offline browser checks. Use a Python with the browser extra installed."""

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from web_research import Archive
from web_research.browser import CHANNELS, SAMPLES, STRATEGIES, run_demo


def check(folder, case, strategy, channel):
    path = folder / (case + "-" + strategy)
    result = run_demo(case, strategy=strategy, channel=channel, out=path)
    browser = result.usage.get("browser", {})
    nav = result.usage["browser_navigations"]
    assert result.usage["network_calls"] == 0
    allowed = case not in {"denied", "login"}
    should_render = allowed and (
        strategy == "browser" or strategy == "auto" and case not in {"static", "hidden"}
    )
    expected = ""
    if case == "static" or (should_render and case in {"dynamic", "expand"}):
        expected = "示例乙"
    if case == "software" and should_render:
        expected = "测试账号"
    source = result.sources[0]
    assert nav == int(should_render), (case, strategy, browser)
    if should_render:
        assert not browser["cleanup_failed"]
        reason = {"unexpected": "browser_blocked", "pending": "browser_timeout"}.get(
            case, "rendered"
        )
        assert browser["reason"] == reason, (case, strategy, browser)
        assert browser["actions"] == int(case == "expand")
        assert browser["served"] == [SAMPLES[case].url] + (
            [SAMPLES[case].resource] if SAMPLES[case].data else []
        )
    if expected:
        assert result.status == "complete" and len(result.findings) == 1
        (finding,) = result.findings
        (ref,) = finding["refs"]
        row = Archive().recall(path, ref["snapshot_id"], ref["block_id"], task_id=result.task_id)
        assert row["cells"] == [*finding["scope"]["anchors"], expected]
        assert row["visibility"] == "visible" and ref["quote"] == expected == finding["value"]
    else:
        assert not result.findings and not result.leads and result.status != "complete"
    if case == "response-only":
        assert "示例乙" not in (path / "evidence.json").read_text("utf8")
    if case == "version" and should_render:
        assert source["stop_reason"] == "mismatch"
    if case in {"denied", "login"}:
        assert source["stop_reason"] == {"denied": "restricted", "login": "auth_required"}[case]
    print(
        json.dumps(
            dict(
                case=case,
                strategy=strategy,
                navigations=nav,
                fields=len(result.findings),
                status=result.status,
                reason=source["stop_reason"],
                browser=browser.get("reason"),
                version=browser.get("version"),
                elapsed_ms=result.usage["elapsed_ms"],
            )
        ),
        flush=True,
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--channel", choices=CHANNELS, default="chrome")
    args = parser.parse_args()
    with TemporaryDirectory() as tmp:
        for i, case in enumerate(SAMPLES):
            order = STRATEGIES[i % 3 :] + STRATEGIES[: i % 3]
            for strategy in order:
                check(Path(tmp), case, strategy, args.channel)


if __name__ == "__main__":
    main()
