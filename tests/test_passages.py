"""Open questions: improve recall without manufacturing new quotes."""

import pytest

from web_research import Goal, Profile
from web_research.extraction import extract


def excerpts(html, question):
    result = extract(html, Goal(query=question), Profile())
    blocks = {b.id: b for b in result.blocks}
    assert len(result.observations) <= 3
    for obs in result.observations:
        assert obs.quote == blocks[obs.block_id].text
    return [obs.quote for obs in result.observations]


def test_definition_expands_initials_without_inserting_them_in_quote():
    html = "<title>Python 术语表</title>" + "".join(f"<p>GIL 的相关讨论 {i}</p>" for i in range(5))
    label = "global interpreter lock -- 全局解释器锁"
    page = html + f"<dl><dt>{label}</dt><dd>其他内容</dd></dl>"
    assert excerpts(page, "Python 里的 GIL 中文叫什么？")[0] == label
    assert not excerpts("<p>global interpreter lock</p>", "GIL")


def test_keep_alternate_editions_ahead_of_navigation_and_unrelated_credits():
    html = "<title>North River deluxe edition</title>" + "".join(
        f"<p>North River deluxe edition catalogue {i}</p>" for i in range(6)
    )
    html += "<p>Lanterns (2004 Remaster)</p><p>Lanterns (Take 2)</p>"
    result = excerpts(html, "North River Lanterns deluxe edition remastered and Lanterns Take 2")
    assert {"Lanterns (2004 Remaster)", "Lanterns (Take 2)"} <= set(result)


def test_dated_passage_and_context_win_over_repeated_heading():
    html = "<h1>Harbour festival 1972</h1>" + "".join(
        f"<p>Harbour festival record, 1972, volume {i}</p>" for i in range(6)
    )
    event = "Am 25. Juli 1972 fand das Konzert in Harbour statt."
    assert event in excerpts(html + f"<p>{event}</p>", "Harbour festival 1972 dates")


def test_repeated_subject_with_two_qualifiers_wins_over_related_titles():
    html = "<title>North River</title><p>North River deluxe edition catalogue and listings</p>"
    html += "".join(f"<p>Other title {i} (Take 2)</p>" for i in range(4))
    html += "".join(f"<p>Other title {i} (Remaster)</p>" for i in range(4))
    html += "<p>Lanterns (Take 2)</p><p>Lanterns (2004 Remaster)</p>"
    result = excerpts(html, "North River Lanterns deluxe edition remastered and Lanterns Take 2")
    assert {"Lanterns (2004 Remaster)", "Lanterns (Take 2)"} <= set(result)


@pytest.mark.parametrize(
    "write", ["list.append(item)", "document.write(row)", "box.appendChild(node)"]
)
def test_dynamic_list_with_irrelevant_static_chrome(write):
    html = (
        "<main><p>All rights reserved</p></main>"
        "<script>const items = [{name:'unseen'}];"
        f"for (const row of items) {{ {write}; }}</script>"
    )
    result = extract(html, Goal(query="by"), Profile())
    assert result.stop_reason == "dynamic_gap"
    assert not result.observations
    assert [b.text for b in result.blocks] == ["All rights reserved"]


@pytest.mark.parametrize(
    "script",
    [
        "<script src='/stats.js'></script>",
        "<script>fetch('/telemetry');</script>",
        "<script>document.title = 'News';</script>",
        "<script type='application/json'>for (x of rows) list.append(item)</script>",
        "<template><script>for (x of rows) list.append(item)</script></template>",
        "<script>const labels=['demo']; labels.forEach(x => console.log(x))</script>",
    ],
)
def test_script_presence_alone_does_not_signal_a_gap(script):
    result = extract("<p>Static page</p>" + script, Goal(query="absent"), Profile())
    assert result.stop_reason == "not_observed"


def test_dynamic_signal_never_overrides_evidence_or_login():
    script = "<script>fetch('/data').then(v => {box.innerHTML = v})</script>"
    for text, reason in (("normal", "dynamic_gap"), ("by A", ""), ("Sign in", "auth_required")):
        result = extract(f"<p>{text}</p>" + script, Goal(query="by"), Profile())
        assert result.stop_reason == reason
