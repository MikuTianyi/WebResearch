"""Markdown is a rendering of the serializable report, never a second inference."""

import html
import re
from dataclasses import asdict


def escape(text):
    text = " ".join(str(text).splitlines())
    return re.sub(r"([\\\x60*{}\[\]()#+.!_|~>-])", r"\\\1", html.escape(text, quote=False))


def markdown(report):
    data = asdict(report)
    status = {
        "complete": "已完成",
        "partial": "部分完成",
        "failed": "未取得可用结果",
        "cancelled": "已取消",
    }
    mode = {
        "demo": "离线演示，材料均为虚构",
        "user_supplied": "用户导入，仅本地解析",
        "public": "公开网页",
    }
    reason = {
        "goal_met": "所需字段均有依据",
        "not_observed": "未找到全部所需字段",
        "no_results": "搜索未返回候选",
        "dynamic_gap": "静态内容尚不完整",
        "checked": "已检查可用材料",
        "mismatch": "对象或版本不匹配",
        "restricted": "站点拒绝访问",
        "auth_required": "需要登录",
        "conflict": "同一字段存在冲突",
    }

    def label(name):
        return escape(data["labels"].get(name, name))

    lines = [
        "# 网页证据报告",
        "",
        mode[data["mode"]],
        "",
        f"**{status[data['status']]}** · {escape(reason.get(report.stop_reason, report.stop_reason))}",
        "",
    ]
    if data["subject"]:
        lines.extend([escape(data["subject"]), ""])
    if browser := report.usage.get("browser"):
        visits = report.usage["browser_navigations"]
        count = str(visits) if visits is not None else "未确认"
        lines.extend(
            [
                f"受控浏览器 · {escape(browser['reason'])} · 导航次数 {count}",
                "",
            ]
        )
    lookup = {s["source_id"]: f"S{i}" for i, s in enumerate(data["sources"], 1)}

    def show(item):
        labels = " ".join(
            f"[{lookup[r['source_id']]}] {escape(r['snapshot_id'])}/{escape(r['block_id'])}"
            for r in item["refs"]
        )
        scope = " / ".join(escape(v) for v in item["scope"].get("anchors", item["scope"].values()))
        prefix = scope + " · " if scope else ""
        lines.append(f"- {prefix}**{label(item['field'])}**　{escape(item['value'])} · {labels}")
        for ref in item["refs"]:
            lines.append(f"  - 原文 {escape(ref['quote'])}")

    for key, title in (("findings", "可核对的内容"), ("leads", "结构化线索（待核）")):
        if data[key]:
            lines.extend([f"## {title}", ""])
            for item in data[key]:
                show(item)
            lines.append("")
    if data["gaps"]:
        lines.extend(["## 缺项", "", "、".join(map(label, data["gaps"])) + "未取得足够依据。", ""])
    if data["conflicts"]:
        lines.extend(["## 冲突（未裁决）", ""])
        for conflict in data["conflicts"]:
            for item in conflict["alternatives"]:
                show(item)
        lines.append("")
    lines.extend(["## 来源", ""])
    for source in data["sources"]:
        state = source["stop_reason"]
        detail = "已定位原文" if state == "ready" else reason.get(state, state)
        reader = {"deepseek-fetch-v1": "DeepSeek Fetch", "native-dom-v1": "Chromium"}.get(
            source.get("reader")
        )
        if reader:
            detail = reader + " · " + detail
        lines.append(
            f"- [{lookup[source['source_id']]}] {escape(source['url'] or source['visibility'])} "
            f"· {escape(detail)}"
        )
        if source.get("redirect"):
            lines.append("  - 待检查的跳转目标 " + escape(source["redirect"]))
    usage = data["usage"]
    lines.extend(
        [
            "",
            f"搜索 {usage['search_calls']} 次 · 网页获取 {usage['fetch_attempts']} 次 · "
            f"站点策略 {usage['policy_calls']} 次 · {usage['bytes']} 字节",
            "",
        ]
    )
    return "\n".join(lines)
