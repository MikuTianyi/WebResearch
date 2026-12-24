import json

import pytest

from web_research.cli import main
from web_research.demo import demo


@pytest.mark.parametrize("case,code", [("release", 0), ("music", 2)])
def test_demo(tmp_path, capsys, case, code):
    out = tmp_path / case
    assert main(["demo", "--case", case, "--out", str(out)]) == code
    result = json.loads((out / "result.json").read_text("utf-8"))
    assert json.loads(capsys.readouterr().out) == result
    assert (out / "report.md").is_file() and (out / "events.jsonl").is_file()
    assert result["usage"]["browser_navigations"] == result["usage"]["model_calls"] == 0
    assert result["usage"]["search_calls"] == 0
    assert result["usage"]["fetch_attempts"] == 0
    if case == "release":
        assert len(result["candidates"]) == 2
        (finding,) = result["findings"]
        assert finding["scope"]["version"] == "3.1"
        assert finding["value"] == "仅面向测试账号"
        assert finding["refs"] == [
            dict(
                source_id="src1",
                snapshot_id="s1",
                block_id="b1",
                quote="工具甲 3.1 的离线导出仅面向测试账号。",
            )
        ]
        assert main(["recall", "--run", str(out), "--snapshot", "s1", "--block", "b1"]) == 0
        assert json.loads(capsys.readouterr().out)["text"] == finding["refs"][0]["quote"]
    else:
        assert result["gaps"] == ["arranger"]
        assert [f["value"] for f in result["findings"]] == ["丙"]
    assert main(["demo", "--case", case, "--out", str(out)]) == 1


def test_no_cross_version():
    service, question, goal = demo("release")
    service.reader.pages["https://example.org/v31"] = "<main>正在加载</main>"
    result = service.research(question, goal=goal)
    assert result.gaps == ("offline_export",)
    assert not result.findings
