"""Synthetic corpora are part of the package, independent of the working directory."""

from .models import Candidate, Goal, Page, Profile, ResearchError
from .service import Service


class Fixture:
    def __init__(self, pages):
        self.pages = pages

    def discover(self, query, *, limit, locale, context):
        context.note("fixture_search")
        urls = list(self.pages)
        return tuple(
            Candidate(f"c{i}", url, f"示例 {i}", "fixture", i, queries=(1,))
            for i, url in enumerate((urls + urls[:1])[:limit], 1)
        )

    def fetch(self, url, *, context):
        context.note("fixture_read")
        return (
            Page(self.pages[url], origin_status=200)
            if url in self.pages
            else Page(reason="not_found")
        )


def demo(case):
    if case == "release":
        question = "工具甲 3.1 是否允许所有账号离线导出？"
        goal = Goal(("工具甲", "3.1"), ("offline_export",), "release")
        profile = Profile(
            patterns={"offline_export": r"离线导出(?P<value>[^。！？\n]+)"},
            scope_keys=("product", "version"),
            labels={"offline_export": "离线导出"},
        )
        fixture = Fixture(
            {
                "https://example.org/v31": "<p>工具甲 3.1 的离线导出仅面向测试账号。</p>",
                "https://example.org/v32": "<p>工具甲 3.2 的离线导出对所有账号开放。</p>",
            }
        )
    elif case == "music":
        question = "R7 发行的第 1-02 曲由谁作曲和编曲？"
        goal = Goal(("R7", "1-02"), ("composer", "arranger"), "music_credits_v1")
        profile = Profile(
            columns={"composer": "作曲", "arranger": "编曲"},
            scope_keys=("release", "track"),
            anchor_columns=("发行", "盘轨"),
        )
        fixture = Fixture(
            {
                "https://example.org/music": """<table>
        <tr><th>发行</th><th>盘轨</th><th>标题</th><th>作曲</th><th>编曲</th></tr>
        <tr><td>R7</td><td>1-01</td><td>序</td><td>甲</td><td>乙</td></tr>
        <tr><td>R7</td><td>1-02</td><td>夜航</td><td>丙</td><td></td></tr>
        <tr><td>R9</td><td>1-02</td><td>夜航</td><td>丙</td><td>丁</td></tr>
        </table>"""
            }
        )
    else:
        raise ResearchError("invalid_demo")
    return (
        Service(provider=fixture, reader=fixture, profiles={goal.profile: profile}, mode="demo"),
        question,
        goal,
    )
