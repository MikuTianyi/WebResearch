"""One disposable, offline Playwright session. Accept only a built-in sample ID."""

import html
import json
import sys
from pathlib import Path

if __package__:
    from .samples import SAMPLES
else:
    # The isolated worker starts outside the checkout and imports only built-in samples.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from samples import SAMPLES

_CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-src 'none'"
)
# Read only the visible cells of our own table. Hidden columns retain an empty
# coordinate. Never export scripts, response objects or unfiltered page markup.
_CELLS = """
table => {
  const shown = el => el.checkVisibility({opacityProperty:true, visibilityProperty:true})
    && !el.closest('[hidden], [aria-hidden="true"]') && el.getClientRects().length;
  if (!shown(table) || table.rows.length > 32) return [];
  return Array.from(table.rows).filter(shown).map(row =>
    Array.from(row.cells).map(td => shown(td) ? td.innerText : ''));
}
"""


def markup(rows):
    if not rows or any(len(row) > 8 or any(len(v) > 512 for v in row) for row in rows):
        raise ValueError
    result = ["<table>"]
    for i, row in enumerate(rows):
        cell = "td" if i else "th"
        result.append("<tr>")
        result.extend(f"<{cell}>{html.escape(text)}</{cell}>" for text in row)
        result.append("</tr>")
    return "".join(result) + "</table>"


def visit(context, sample, record):
    page = context.new_page()
    page.set_default_timeout(1800)
    allowed = {sample.url: ("document", "text/html", sample.html)}
    if sample.data:
        allowed[sample.resource] = ("fetch", "application/json", sample.data)

    def intercept(route):
        request = route.request
        item = allowed.pop(request.url, None)
        if (
            not item
            or request.method != "GET"
            or request.resource_type != item[0]
            or request.frame != page.main_frame
            or request.redirected_from
        ):
            record["blocked"] = True
            route.abort()
            return
        _, mime, body = item
        record["bytes"] += len(body.encode("utf8"))
        if record["bytes"] > 64 * 1024:
            record["blocked"] = True
            route.abort()
            return
        record["served"].append(request.url)
        route.fulfill(
            body=body,
            content_type=mime + "; charset=utf-8",
            headers={"Content-Security-Policy": _CSP, "Cache-Control": "no-store"},
        )

    def reject(*_):
        record["blocked"] = True

    context.route("**/*", intercept)
    context.route_web_socket("**/*", lambda ws: (reject(), ws.close()))
    context.on("page", lambda other: (reject(), other.close()))
    page.on("download", lambda download: (reject(), download.cancel()))
    page.on("filechooser", reject)
    page.on("dialog", lambda dialog: (reject(), dialog.dismiss()))
    record["navigations"] = 1
    page.goto(sample.url, wait_until="domcontentloaded")
    if record["blocked"]:
        return
    if sample.expand:
        button = page.locator('button#expand[type="button"][aria-controls="result"]')
        button.click()
        record["actions"] = 1
        page.locator('#result[data-expanded="yes"]').wait_for()
    grid = page.locator('table#result[data-ready="yes"]:not([aria-busy="true"])')
    grid.wait_for(state="visible")
    if page.url != sample.url or len(page.frames) != 1 or allowed:
        reject()
        return
    record["html"] = markup(grid.evaluate(_CELLS))
    record["reason"] = "rendered"


def run(name, channel):
    record = dict(
        reason="browser_disabled", served=[], bytes=0, actions=0, navigations=0, blocked=False
    )
    sample = SAMPLES.get(name)
    if (
        not sample
        or sample.denied
        or name == "login"
        or channel not in {"chrome", "msedge", "chromium"}
    ):
        return record
    try:
        from playwright.sync_api import Error, TimeoutError, sync_playwright
    except ImportError:
        return record
    try:
        with sync_playwright() as api:
            browser = api.chromium.launch(
                headless=True,
                channel=channel,
                chromium_sandbox=True,
                timeout=5000,
                args=["--host-resolver-rules=MAP * ~NOTFOUND", "--disable-background-networking"],
            )
            try:
                record["version"] = browser.version
                context = browser.new_context(
                    offline=True, service_workers="block", accept_downloads=False, permissions=[]
                )
                try:
                    visit(context, sample, record)
                finally:
                    context.close()
            finally:
                browser.close()
    except TimeoutError:
        record["reason"] = "browser_timeout"
    except (Error, OSError, ValueError):
        record["reason"] = "browser_error" if record["navigations"] else "browser_disabled"
    if record["blocked"]:
        record["reason"] = "browser_blocked"
    if record["reason"] != "rendered":
        record.pop("html", None)
    return record


if __name__ == "__main__":
    if sys.platform == "win32":
        from winjob import bind_worker

        try:
            _job = bind_worker()
        except OSError:
            print(json.dumps({"reason": "browser_disabled", "navigations": 0}))
            raise SystemExit(0)
    print(json.dumps(run(*sys.argv[1:]), ensure_ascii=True))
