"""Runs only inside the locked Linux namespace. Input is read after the checks."""

import errno
import json
import os
import resource
import socket
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

_ORIGIN = "https://document.invalid/"
_CSP = (
    "default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'unsafe-inline'; "
    "connect-src 'none'; base-uri 'none'; form-action 'none'; frame-src 'none'; "
    "object-src 'none'; worker-src 'none'"
)
# Executed in an isolated JS world. Only strings and element kinds cross back.
_OBSERVE = r"""
(() => {
 const out = [];
 let length = 0, omitted = false;
 const shown = e => e && !e.closest('[hidden],[aria-hidden="true"],nav,footer,script,style,template,button,form,select,textarea,iframe,svg')
     && e.checkVisibility({opacityProperty:true,visibilityProperty:true});
 function add(kind,parts) {
    parts=parts.map(t=>t.replace(/[\s\u200e\u200f]+/gu,' ').trim());
    if(!parts.some(t=>t))return;
    const size=parts.reduce((n,t)=>n+t.length,0);
    if(parts.length>128 || parts.some(t=>t.length>16384 || /[\p{Cc}\p{Cf}\p{Cs}]/u.test(t)) ||
        length+size>250000 || out.length>=4096){
        omitted=true;
        return;
    }
    length+=size;
    out.push([kind,...parts]);
 }
 let active=null, parts=[];
 function flush() {
    if(!active)return;
    const tag=active.tagName.toLowerCase();
    add(/^h[1-6]$/.test(tag)?tag:'p',[parts.join('').replace(/\s+/gu,' ').trim()]);
    parts=[];
    active=null;
 }
 if(document.title)add('title',[document.title]);
 const seen = new Set();
 const layouts = new Set();
 for(const table of document.querySelectorAll('table table')){
    const row=table.closest('tr');
    if(row)layouts.add(row);
 }
 const walk=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT);
 while(walk.nextNode()){
    const n=walk.currentNode, e=n.parentElement;
    if(!shown(e))continue;
    const row=e.closest('tr');
    if(row && !layouts.has(row)){
       if(seen.has(row))continue;
       flush();seen.add(row);
       const cells=Array.from(row.cells);
       add(cells.every(c=>c.tagName==='TH')?'th':'td',
           cells.map(c=>shown(c)&&c.rowSpan===1&&c.colSpan===1
            &&!c.querySelector('[hidden],[aria-hidden="true"]')?c.innerText.trim():''));
       continue;
    }
    const b=e.closest('p,li,blockquote,pre,dt,dd,h1,h2,h3,h4,h5,h6,div,section,main,article,td,th,body');
    if(b!==active)flush();
    active=b;
    parts.push(n.nodeValue);
 }
 flush();
 return [out,omitted];
})()
"""


def check():
    marker, *ns, port4, port6 = sys.argv[2:]
    state = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())
    if (
        os.getuid() == 0
        or int(state["CapEff"], 16)
        or int(state["NoNewPrivs"]) != 1
        or int(state["Seccomp"]) != 2
        or len(ns) != 4
        or not os.statvfs("/").f_flag & os.ST_RDONLY
        or set(os.environ)
        - {"LANG", "PATH", "HOME", "LD_LIBRARY_PATH", "PLAYWRIGHT_BROWSERS_PATH", "PWD"}
        or any(Path(x).exists() for x in ("/home", "/mnt", "/root", "/init", "/run", "/var"))
        or {
            line.split(":")[0].strip()
            for line in Path("/proc/net/dev").read_text().splitlines()[2:]
        }
        != {"lo"}
    ):
        raise PermissionError
    for key, original in zip(("user", "pid", "net", "mnt"), ns, strict=True):
        if os.readlink("/proc/self/ns/" + key) == original:
            raise PermissionError
    for flags in (os.O_RDONLY, os.O_WRONLY):
        try:
            fd = os.open(marker, flags)
        except FileNotFoundError:
            continue
        os.close(fd)
        raise PermissionError
    for af, kind, address in [
        (socket.AF_INET, socket.SOCK_STREAM, ("127.0.0.1", int(port4))),
        (socket.AF_INET6, socket.SOCK_STREAM, ("::1", int(port6))),
        (socket.AF_VSOCK, socket.SOCK_STREAM, None),
        (socket.AF_INET, socket.SOCK_DGRAM, None),
        (socket.AF_INET6, socket.SOCK_DGRAM, None),
    ]:
        try:
            conn = socket.socket(af, kind)
        except OSError as e:
            if e.errno in (errno.EAFNOSUPPORT, errno.EPERM, errno.EACCES):
                continue
            raise
        with conn:
            if address:
                conn.settimeout(0.25)
                conn.connect_ex(address)
        raise PermissionError


def _resource(index):
    sys.stdout.buffer.write(b"?" + str(index).encode() + b"\n")
    sys.stdout.buffer.flush()
    data = sys.stdin.buffer.readline(3 * 2**20 + 1)
    if not data.endswith(b"\n"):
        raise ValueError
    return json.loads(data)


def _step(page, document, step):
    action, target, label, ready, count, fragment = step
    if (
        page.url != document
        or page.locator("input[type=password],iframe[src*='captcha' i], [id*='captcha' i]").count()
    ):
        raise ValueError
    if action == "click":
        control = page.locator(target).and_(page.get_by_text(label, exact=True))
        if (
            control.count() != 1
            or not control.is_visible()
            or control.inner_text().strip() != label
        ):
            raise ValueError
        if not control.evaluate("""el => !el.closest('form') && !el.hasAttribute('form')
            && !el.hasAttribute('download') && !el.hasAttribute('target')
            && (el.matches('button:not([type]),button[type=button]') ||
                el.matches('a[href="#"]'))"""):
            raise ValueError
        control.click(timeout=1200)
        if fragment:
            document = document.partition("#")[0] + "#" + fragment
    elif action == "scroll":
        page.mouse.wheel(0, 10000)
    elif action != "wait":
        raise ValueError
    region = page.locator(ready).nth(count - 1)
    region.wait_for(state="visible", timeout=11500)
    previous = ""
    for _ in range(5):
        if page.url != document:
            raise ValueError
        current = region.inner_text(timeout=800).strip()
        if current and previous == current and region.is_visible():
            return document
        previous = current
        page.wait_for_timeout(300)
    raise ValueError


def observe(source, asset, plan):
    sys.path.insert(0, "/runtime")
    from playwright.sync_api import sync_playwright

    document = plan["document"] if plan else _ORIGIN
    grants = plan["grants"] if plan else {}
    served = set()
    csp = _CSP
    if plan:
        origins = {"https://" + urlsplit(u).netloc for u in grants if grants[u] == "script"}
        csp = (
            csp.replace("connect-src 'none'", "connect-src 'self'")
            .replace("style-src 'unsafe-inline'", "style-src 'self' 'unsafe-inline'")
            .replace("script-src 'self'", "script-src 'self' " + " ".join(sorted(origins)))
        )
    result = {"attempts": 0, "denied": 0, "script": False, "actions": 0, "served": 0}
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            chromium_sandbox=True,
            headless=True,
            timeout=4200,
            args=["--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND"],
        )
        try:
            result["version"] = browser.version
            context = browser.new_context(
                offline=True, service_workers="block", accept_downloads=False, permissions=[]
            )
            page = context.new_page()
            page.set_default_timeout(2500)

            def intercept(route):
                req = route.request
                if (
                    not result["attempts"]
                    and req.url == document
                    and req.method == "GET"
                    and req.resource_type == "document"
                    and req.frame == page.main_frame
                ):
                    result["attempts"] = 1
                    route.fulfill(
                        body=source,
                        content_type="text/html; charset=utf-8",
                        headers={"Content-Security-Policy": csp, "Cache-Control": "no-store"},
                    )
                elif (
                    asset
                    and result["attempts"] == 1
                    and not result["script"]
                    and req.url == _ORIGIN + asset[0].lstrip("/")
                    and req.resource_type == "script"
                    and req.method == "GET"
                    and req.frame == page.main_frame
                    and not req.redirected_from
                ):
                    result["script"] = True
                    route.fulfill(
                        body=asset[1],
                        content_type="application/javascript; charset=utf-8",
                        headers={"Cache-Control": "no-store"},
                    )
                elif (
                    result["attempts"] == 1
                    and req.url in grants
                    and req.url not in served
                    and req.method == "GET"
                    and req.frame == page.main_frame
                    and not req.redirected_from
                    and req.resource_type
                    in {"script": ("script",), "style": ("stylesheet",), "json": ("xhr", "fetch")}[
                        grants[req.url]
                    ]
                ):
                    served.add(req.url)
                    kind = grants[req.url]
                    body = _resource(list(grants).index(req.url))
                    result["served"] += 1
                    if kind == "script":
                        result["script"] = True
                    media = {
                        "script": "application/javascript",
                        "json": "application/json",
                        "style": "text/css",
                    }[kind]
                    route.fulfill(
                        body=body,
                        content_type=media + "; charset=utf-8",
                        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
                    )
                else:
                    result["denied"] += 1
                    route.abort()

            context.route("**/*", intercept)
            context.route_web_socket("**/*", lambda ws: ws.close())
            context.on("page", lambda other: other.close())
            page.on("dialog", lambda dialog: dialog.dismiss())
            page.on("download", lambda download: download.cancel())
            page.goto(document, wait_until="domcontentloaded", timeout=11500)
            if plan:
                for step in plan["steps"]:
                    document = _step(page, document, step)
                    result["actions"] += int(step[0] != "wait")
            # A CSP-blocked iframe can leave an inert frame entry. Observe only
            # the authorized main document, never follow or inspect subframes.
            if page.url != document or result["attempts"] != 1:
                raise ValueError
            session = context.new_cdp_session(page)
            frame = session.send("Page.getFrameTree")["frameTree"]["frame"]["id"]
            world = session.send(
                "Page.createIsolatedWorld", {"frameId": frame, "worldName": "extract"}
            )
            previous = None
            for _ in range(7):
                value = session.send(
                    "Runtime.evaluate",
                    {
                        "expression": _OBSERVE,
                        "contextId": world["executionContextId"],
                        "returnByValue": True,
                        "timeout": 1600,
                    },
                )
                if "exceptionDetails" in value or page.url != document:
                    raise ValueError
                blocks, omitted = value["result"]["value"]
                if plan or (
                    blocks == previous
                    and any(
                        b[0] != "title"
                        and b[1].lower().rstrip("….") not in ("loading", "加载中", "読み込み中")
                        for b in blocks
                    )
                ):
                    break
                previous = blocks
                page.wait_for_timeout(300)
            else:
                omitted = True
            result["blocks"], result["omitted"] = blocks, omitted
            if plan:
                # Some reviewed regions contain a heading as the entire answer.
                region = page.locator(plan["steps"][-1][3]).nth(plan["steps"][-1][4] - 1)
                label = region.inner_text(timeout=500).strip()
                for row in result["blocks"]:
                    if row[0] in ("h1", "h2", "h3", "h4", "h5", "h6") and row[1] == label:
                        row[0] = "p"
            context.close()
        finally:
            browser.close()
    return result


def main():
    check()
    if sys.argv[1] == "child-check":
        return
    if sys.argv[1] != "render":
        raise PermissionError
    subprocess.run(
        [sys.executable, "-I", "-S", "-B", __file__, "child-check", *sys.argv[2:]],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        check=True,
        timeout=2,
    )
    data = sys.stdin.buffer.readline(3 * 2**20 + 1)
    if len(data) > 3 * 2**20 or not data.endswith(b"\n"):
        raise ValueError
    source, asset, plan = json.loads(data.decode("utf8"))
    try:
        result = observe(source, asset, plan)
    except Exception as exc:
        # Never serialize page-controlled exception text, URLs, or call stacks.
        code = "browser_timeout" if type(exc).__name__ == "TimeoutError" else "browser_error"
        result = {"failure": code}
    result["peak_kib"] = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    payload = json.dumps(result, ensure_ascii=False).encode("utf8")
    if len(payload) > 2**20:
        raise ValueError
    sys.stdout.buffer.write(payload)


if __name__ == "__main__":
    main()
