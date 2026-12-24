"""P0 and P1 acceptance tests. All pages are synthetic and parsed in memory."""

import pytest

from web_research.extraction import extract
from web_research.models import Goal, Profile

MUSIC = Profile(columns={"arranger": "编曲", "composer": "作曲"})
TRACK = Goal(anchors=("R7", "1-02"), required=("composer", "arranger"))
HEADER = "<tr><th>发行</th><th>盘轨</th><th>标题</th><th>作曲</th><th>编曲</th></tr>"
ROW = "<tr><td>R7</td><td>1-02</td><td>夜航</td><td>丙</td><td>示例乙</td></tr>"


def music(rows):
    return extract("<table>" + HEADER + rows + "</table>", TRACK, MUSIC)


def values(result):
    return [(item.field, item.value) for item in result.observations]


def test_row_scope():
    result = music(ROW)
    assert values(result) == [("composer", "丙"), ("arranger", "示例乙")]
    assert not result.stop_reason
    row = result.blocks[-1]
    assert row.headers == ("发行", "盘轨", "标题", "作曲", "编曲")
    assert row.cells == ("R7", "1-02", "夜航", "丙", "示例乙")
    for item in result.observations:
        assert item.block_id == row.id and item.quote in row.text
    assert "编曲：示例乙" not in row.text


def test_jsonld_lead():
    result = extract(
        '<script type="application/ld+json">{"@graph":[{"creditText":"署名乙"}]}</script>'
        '<script type="application/ld+json">{"creditText":broken}</script>'
        "<script>let creditText = '假设';</script><p>R7</p>",
        TRACK,
        MUSIC,
    )
    assert values(result) == [("creditText", "署名乙")]
    lead = result.observations[0]
    assert lead.basis == "structured_lead"
    block = next(b for b in result.blocks if b.id == lead.block_id)
    assert block.kind == "jsonld" and block.visibility == "structured"
    assert "/@graph/0/creditText" in block.locator
    assert all("假设" not in b.text for b in result.blocks)


@pytest.mark.parametrize(
    "body,reason",
    [
        ("正在加载…", "dynamic_gap"),
        ("R7 1-02", "not_observed"),
    ],
)
def test_script_data_is_not_evidence(body, reason):
    result = extract(
        f"<main>{body}</main><script>fetch('/credits'); const credit = '隐藏字段';</script>",
        TRACK,
        MUSIC,
    )
    assert result.stop_reason == reason and not result.observations
    assert all("隐藏字段" not in b.text for b in result.blocks)


@pytest.mark.parametrize("attr", ["hidden", "aria-hidden=true", "style='DISPLAY: none !important'"])
def test_hidden_content(attr):
    result = music(ROW.replace("<td>示例乙", f"<td {attr}>示例乙"))
    assert ("arranger", "示例乙") not in values(result)
    assert any("示例乙" in b.text and b.visibility == "hidden" for b in result.blocks)
    assert not any("示例乙" in b.text and b.visibility == "visible" for b in result.blocks)


@pytest.mark.parametrize("alternate", ["R9", "R70", "XR7", "R7.1"])
def test_wrong_release_and_adjacent_row_do_not_supply_missing_field(alternate):
    other = ROW.replace("R7", alternate).replace("示例乙", "丁")
    target = ROW.replace("示例乙", "")
    adjacent = ROW.replace("1-02", "1-01")
    for rows in (adjacent + target + other, other + adjacent + target):
        assert values(music(rows)) == [("composer", "丙")]


@pytest.mark.parametrize(
    "page",
    [
        "<h1>请登录</h1><p>登录后查看内容</p>",
        "<form><input type=password><button>Sign in</button></form>",
    ],
)
def test_login_is_not_an_excerpt(page):
    result = extract(page, Goal(), Profile())
    assert result.stop_reason == "auth_required"
    assert not result.blocks and not result.observations


def test_merged_cells_and_row_header():
    result = music(
        '<tr><th rowspan="2">R7</th><td>1-01</td><td>序</td><td>甲</td><td>乙</td></tr>'
        + ROW.replace("<td>R7</td>", "")
    )
    row = result.blocks[-1]
    assert row.cells[0] == "R7" and "R7" not in row.text
    assert "rowspan" in row.locator
    assert values(result) == [("composer", "丙"), ("arranger", "示例乙")]


def test_ambiguous_merge_across_roles_does_not_assign_either():
    assert not music(
        ROW.replace("<td>丙</td><td>示例乙</td>", '<td colspan="2">戊</td>')
    ).observations


def test_generic_columns_and_missing_field():
    result = extract(
        "<table><tr><th>开放日</th><th>闭馆</th><th>停止入场</th></tr>"
        "<tr><td>周日</td><td>19:00</td><td>18:30</td></tr></table>",
        Goal(anchors=("周日",), required=("last",)),
        Profile(columns={"last": "停止入场"}),
    )
    assert values(result) == [("last", "18:30")]


@pytest.mark.parametrize("wrong", ["1.40", "11.4", "1.4.1", "1.4-beta", "1.5", ""])
def test_other_versions_never_supply_a_fact(wrong):
    goal = Goal(anchors=("工具乙", "1.4"), required=("support",))
    profile = Profile(patterns={"support": r"发布对象为(?P<value>[^。]+)"})
    correct = "工具乙 1.4 的发布对象为学校。"
    result = extract(
        f"<p>{correct}工具乙 {wrong} 的发布对象为企业。</p>"
        f"<p>工具乙 1.4 现已发布。工具乙 {wrong} 的发布对象为个人。</p>",
        goal,
        profile,
    )
    assert values(result) == [("support", "学校")]
    assert result.observations[0].quote == correct
    assert result.observations[0].block_id == "b1"


def test_ranking_preserves_heading_order_and_allows_offline_recall():
    page = (
        "<nav>bird songs</nav><p>bird outside</p><p>bird outside</p>"
        "<h2>bird</h2><p>songs now</p><p>songs later</p><p>bird songs</p>"
        "<p>songs again</p><details><p>bird songs hidden</p></details>"
    )
    result = extract(page, Goal(query="bird songs"), Profile())
    assert [item.value for item in result.observations] == [
        "bird songs",
        "songs now",
        "songs later",
    ]
    assert any(b.text == "songs again" and b.headings == ("bird",) for b in result.blocks)
    assert all(
        not (b.text == "bird songs hidden" and b.visibility == "visible") for b in result.blocks
    )


def test_text_mode_and_large_input():
    result = extract("<p>text & symbols</p>", Goal(), Profile(), content_type="text/plain")
    assert values(result) == [("passage", "<p>text & symbols</p>")]
    very_long = extract("<p>" + "x" * 50000 + "</p><p>after</p>", Goal(), Profile())
    assert very_long.omitted and any(b.text == "after" for b in very_long.blocks)


def test_persist_original_while_normalizing_for_match():
    raw = "工具乙　１.４ 的发布对象为学校。"
    goal = Goal(anchors=("工具乙", "1.4"), required=("support",))
    profile = Profile(patterns={"support": r"发布对象为(?P<value>[^。]+)"})
    result = extract(f"<p>{raw}</p>", goal, profile)
    assert result.observations[0].quote == result.blocks[0].text == raw
    mixed = extract("<p>工具乙 1.4 和 1.5 的发布对象为学校。</p>", goal, profile)
    assert not mixed.observations


def test_inherited_value_cannot_use_a_different_cell_as_quote():
    result = music(
        '<tr><td>R7</td><td>1-01</td><td>序</td><td>甲</td><td rowspan="2">乙</td></tr>'
        "<tr><td>R7</td><td>1-02</td><td>乙</td><td>丙</td></tr>"
    )
    assert values(result) == [("composer", "丙")]


def test_placeholder_not_credit_and_hidden_rows_stay_private():
    result = music(ROW.replace("<tr>", "<tr hidden>") + ROW.replace("示例乙", "加载中…"))
    assert result.stop_reason == "dynamic_gap"
    assert values(result) == [("composer", "丙")]
    assert all("示例乙" not in b.text for b in result.blocks if b.visibility == "visible")


def test_header_spans_and_omitted_closing_tags():
    result = extract(
        "<table><caption>周末开放安排</caption>"
        "<tr><th rowspan=2>开放日<th colspan=2>时间<tr><th>闭馆<th>停止入场"
        "<tr><td>周日<td>19:00<td>18:30</table>",
        Goal(anchors=("周日",), required=("last",)),
        Profile(columns={"last": "停止入场"}),
    )
    assert values(result) == [("last", "18:30")]
    assert result.blocks[-1].headers == ("开放日", "闭馆", "停止入场")
    assert "周末开放安排" in result.blocks[-1].locator


def test_oversize_cells_do_not_expand_without_bound():
    result = music(ROW.replace("<td>示例乙", "<td colspan='9999999'>示例乙"))
    assert result.omitted == ("invalid_span",) and not result.observations
    deep = extract("<span>" * 1000 + "later", Goal(), Profile())
    assert deep.omitted == ("deep_markup",)


def test_text_import_never_parses_structured_scripts_or_login_markup():
    text = '<input type="password"><script type="application/ld+json">{"name":"T"}</script>'
    result = extract(text, Goal(), Profile(), content_type="text/plain")
    assert values(result) == [("passage", text)]


def test_anchor_columns_require_unique_headers_and_matching_cells():
    profile = Profile(columns=MUSIC.columns, anchor_columns=("发行", "盘轨"))
    wrong = ROW.replace("R7", "R9").replace("夜航", "R7")
    for header, row in (
        (HEADER, wrong),
        (HEADER.replace("标题", "发行"), ROW),
        (HEADER.replace("发行", "厂牌"), ROW),
    ):
        result = extract(f"<table>{header}{row}</table>", TRACK, profile)
        assert result.stop_reason == "mismatch"
        assert not result.observations

    swapped = HEADER.replace("<th>发行</th><th>盘轨</th>", "<th>盘轨</th><th>发行</th>")
    row = ROW.replace("<td>R7</td><td>1-02</td>", "<td>1-02</td><td>R7</td>")
    ok = extract(f"<table>{swapped}{row}</table>", TRACK, profile)
    assert values(ok) == [("composer", "丙"), ("arranger", "示例乙")]
    partial_goal = Goal(anchors=("R7",), required=TRACK.required)
    result = extract(f"<table>{HEADER}{ROW}</table>", partial_goal, profile)
    assert not result.observations


def test_nonmatching_open_query_has_no_manufactured_excerpt():
    result = extract("<p>Totally irrelevant</p>", Goal(query="鸟语花香"), Profile())
    assert result.stop_reason == "not_observed"
    assert not result.observations


def test_duplicate_or_missing_table_cells_are_not_repaired_by_guessing():
    incomplete = ROW.replace("<td>夜航</td>", "")
    assert not music(incomplete).observations
    duplicated = HEADER.replace("作曲", "编曲")
    assert not extract(f"<table>{duplicated}{ROW}</table>", TRACK, MUSIC).observations


def test_rowspan_cannot_extend_across_body_groups():
    previous = "<tbody><tr><td rowspan=2>R7</td><td>1-01</td><td>序</td><td>甲</td><td>甲</td></tr></tbody>"
    other = "<tbody>" + ROW.replace("<td>R7</td>", "") + "</tbody>"
    assert not music(previous + other).observations


def test_navigation_table_and_scripts_cannot_poison_following_content():
    nav = '<table role="navigation"><tr><td>nav</td></tr></table>'
    result = extract(nav + "<table>" + HEADER + ROW + "</table>", TRACK, MUSIC)
    assert not result.omitted
    assert values(result) == [("composer", "丙"), ("arranger", "示例乙")]


def test_heading_only_loading_and_challenge_classification():
    pending = extract("<h1>正在加载...</h1>", TRACK, MUSIC)
    assert pending.stop_reason == "dynamic_gap" and not pending.observations
    challenge = extract("<h1>Verify you are human</h1>", Goal(), Profile())
    assert challenge.stop_reason == "restricted" and not challenge.observations


def test_stray_row_does_not_close_inner_table():
    result = extract("<tr><table><tbody>" + HEADER + ROW + "</tbody></table>", TRACK, MUSIC)
    assert values(result) == [("composer", "丙"), ("arranger", "示例乙")]
