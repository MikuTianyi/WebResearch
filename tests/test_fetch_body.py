"""Query-independent output is separate from the legacy three-excerpt report."""

import json

import pytest

from web_research import CascadeReader, DeepSeekFetch, Goal, ResearchError, Service
from web_research.cli import main
from web_research.extraction.body import format_page
from web_research.models import Page
from web_research.readers import Response

URL = "https://example.org/public"
HTML = """<title>Sample &amp; co</title><nav>ignored menu</nav>
<h1>News</h1><p>First paragraph</p><p>Second</p><p>Third</p><p>Fourth</p>
<h2>Books</h2><ul><li>Published</li><li>June 2003</li></ul>
<table><tr><th>Author</th><th>Date</th></tr><tr><td>Lee</td><td>2003-06-06</td></tr></table>
<script>ignored script</script><p hidden>ignored secret</p><footer>ignored footer</footer>
<p>Last paragraph</p>"""


class Stub:
    def __init__(self, page):
        self.page = page
        self.calls = 0

    def fetch(self, url, *, context):
        self.calls += 1
        return self.page


def test_body_is_not_a_ranked_report(tmp_path):
    reader = Stub(Page(HTML, origin_status=200))
    service = Service(reader=reader)
    result = service.read_url(URL, mode="fetch", goal=Goal(query="unmatched"))
    assert result.title == "Sample & co"
    assert result.status == "complete"
    assert set(result.payload()) == {"title", "content"}
    for item in (
        "# News",
        "## Books",
        "First paragraph",
        "Fourth",
        "- Published",
        "- June 2003",
        "| Author | Date |",
        "| --- | --- |",
        "| Lee | 2003-06-06 |",
        "Last paragraph",
    ):
        assert item in result.content
    assert "ignored" not in result.content
    out = tmp_path / "document"
    saved = service.save(result, out)
    assert saved["content"] == (out / "content.md").read_text("utf8") == result.content
    assert not (out / "evidence.json").exists()
    report = service.read_url(URL, mode="search", goal=Goal(query="Last paragraph"))
    assert 1 <= len(report.findings) <= 3
    assert reader.calls == 2
    with pytest.raises(ResearchError):
        service.read_url(URL, mode="wrong")


def test_original_markdown_title_and_code_survive(tmp_path):
    content = (
        "# Guide\n\nAn explanation\n\n"
        + chr(96) * 3
        + "py\n    while True:\n        break\n"
        + chr(96) * 3
    )
    api = DeepSeekFetch(
        key="mock-secret",
        transport=lambda *a, **k: Response(
            200,
            json.dumps({"title": "Provider title", "content": content}).encode(),
            {"Content-Type": "application/json"},
        ),
    )
    p1 = Stub(Page("not reached"))

    def no_ranking(*args):
        raise AssertionError("called search")

    service = Service(reader=CascadeReader(api, p1=p1, evaluate=no_ranking))
    result = service.fetch_url(URL)
    assert result.payload() == {"title": "Provider title", "content": content}
    assert result.reader == "deepseek-fetch-v1" and not p1.calls


@pytest.mark.parametrize(
    "content", ["", "   ", "# Empty", "Loading...", "Please enable JavaScript to continue."]
)
def test_failed_fetch_then_shell_goes_to_browser(content):
    first = Stub(Page(content, "text/plain", extractor_version="deepseek-fetch-v1"))
    p1 = Stub(Page("<title>Empty</title><h1>Only header</h1><div>Loading...</div>"))
    p2 = Stub(
        Page(
            "Line one\nLine two",
            "text/plain",
            200,
            title="Browser",
            extractor_version="native-dom-v1",
        )
    )
    result = Service(reader=CascadeReader(first, p1=p1, p2=p2)).fetch_url(URL)
    assert result.title == "Browser" and result.content == "Line one\n\nLine two"
    assert first.calls == p1.calls == p2.calls == 1


def test_p1_direct_substitution_and_no_metadata_leaks():
    first = Stub(Page(reason="provider_error"))
    p1 = Stub(Page(HTML))
    p2 = Stub(Page("not reached"))
    r = Service(reader=CascadeReader(first, p1=p1, p2=p2)).fetch_url(URL + "?q=hidden")
    assert r.status == "complete" and r.url == URL
    assert r.reader == "static-v1" and not p2.calls and "Last paragraph" in r.content


@pytest.mark.parametrize(
    "s",
    [
        "<title>Access denied</title><p>no</p>",
        '<input type="password"><p>login</p>',
        "<p>Verify you are human</p>",
    ],
)
def test_restriction_not_a_body(s, tmp_path):
    p2 = Stub(Page("not reached"))
    svc = Service(reader=CascadeReader(p1=Stub(Page(s)), p2=p2))
    r = svc.fetch_url(URL)
    svc.save(r, tmp_path / "fail")
    assert r.status == "failed" and r.content == "" and not p2.calls
    assert not (tmp_path / "fail" / "content.md").exists()


def test_partial_fallback_and_privacy():
    p1 = Stub(Page("<p>Good paragraph</p><p>secret=invalid</p><p>More text</p>"))
    p2 = Stub(Page(reason="browser_timeout"))
    result = Service(reader=CascadeReader(p1=p1, p2=p2)).fetch_url(URL)
    assert "Good paragraph" in result.content and "invalid" not in result.content
    assert result.status == "partial" and p2.calls == 1


def test_native_outline_and_table_positions():
    from web_research.browser.native import _page

    record = dict(
        stage="observe",
        stop="ok",
        page_http=200,
        text="First\nMiddle\nLast",
        title="Doc",
        outline=[[0, "h2"], [2, "li"]],
    )
    assert format_page(_page(record)).text == "## First\n\nMiddle\n- Last"
    with pytest.raises(ValueError):
        _page(record | {"outline": [[0, "script"]]})
    table = format_page(Page("<table><tr><td></td><td>middle</td><td></td></tr></table>"))
    assert "|  | middle |  |" in table.text


def test_real_provider_failure_contract():
    fetch = DeepSeekFetch(key="dummy", transport=lambda *a, **k: Response(404))
    service = Service(reader=CascadeReader(fetch, p1=Stub(Page(HTML))))
    res = service.fetch_url(URL)
    assert res.title == "Sample & co" and "Last paragraph" in res.content
    assert res.reader == "static-v1" and res.status == "complete"


def test_long_form_not_cut_to_archive_context():
    sample = "<title>Reference</title>" + "".join(
        f"<p>{i} " + ("a" * 500) + "</p>" for i in range(700)
    )
    r = format_page(Page(sample + "<p>last sentence</p>"))
    assert len(r.text) > 256 * 1024 and "last sentence" in r.text and not r.render_omitted


def test_cli_equivalence_and_keyword_mode(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr("web_research.readers.HttpsReader.fetch", lambda *a, **kw: Page(HTML))
    for i, command in enumerate([["fetch", URL], ["read", URL, "--mode", "fetch"]]):
        out = tmp_path / str(i)
        assert main(command + ["--out", str(out)]) == 0
        r = json.loads(capsys.readouterr().out)
        assert set(r) == {"title", "content"} and "2003-06-06" in r["content"]
    assert (
        main(
            ["read", URL, "--mode", "search", "--query", "First", "--out", str(tmp_path / "search")]
        )
        == 0
    )
    assert "findings" in json.loads(capsys.readouterr().out)
    assert (
        main(["read", URL, "--mode", "fetch", "--query", "bad", "--out", str(tmp_path / "bad")])
        == 1
    )
    assert not (tmp_path / "bad").exists()


def test_cli_independent_readers(tmp_path, monkeypatch, capsys):
    seen = []

    def fake(self, url, *, context):
        seen.append(self.compat)
        return Page(HTML)

    monkeypatch.setattr("web_research.browser.native.NativeReader.fetch", fake)
    monkeypatch.setattr("web_research.readers.HttpsReader.fetch", lambda *a, **kw: Page(HTML))
    for i, flags in enumerate(
        [["--reader", "p1"], ["--reader", "p2"], ["--reader", "p2", "--p2-mode", "compat"]]
    ):
        assert main(["fetch", URL, "--out", str(tmp_path / str(i)), *flags]) == 0
        assert json.loads(capsys.readouterr().out)["content"]
    assert seen == [False, True]
    assert (
        main(
            ["fetch", URL, "--out", str(tmp_path / "bad"), "--reader", "p1", "--p2-mode", "compat"]
        )
        == 1
    )
