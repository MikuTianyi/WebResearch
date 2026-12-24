"""Runs only inside a private network namespace. No unrestricted network interface."""

import json
import os
import re
import select
import socket
import socketserver
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit


def check():
    state = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())
    if (
        os.getuid() == 0
        or int(state["CapEff"], 16)
        or int(state["NoNewPrivs"]) != 1
        or int(state["Seccomp"]) != 2
        or not os.statvfs("/").f_flag & os.ST_RDONLY
        or any(Path(p).exists() for p in ("/home", "/mnt", "/run", "/root", "/init", "/var"))
        or {
            line.split(":")[0].strip()
            for line in Path("/proc/net/dev").read_text().splitlines()[2:]
        }
        != {"lo"}
        or len(sys.argv) != 5
    ):
        raise PermissionError
    for key, parent in zip(("user", "pid", "net", "mnt"), sys.argv[1:], strict=True):
        if os.readlink("/proc/self/ns/" + key) == parent:
            raise PermissionError


class Bridge(socketserver.BaseRequestHandler):
    def handle(self):
        client = self.request
        client.settimeout(6)
        data = b""
        try:
            while not data.endswith(b"\r\n\r\n") and len(data) < 8192:
                piece = client.recv(1024)
                if not piece:
                    return
                data += piece
            match = re.fullmatch(
                rb"CONNECT ([a-z0-9.-]{1,253}|\[[0-9a-f:]+\]):443 HTTP/1\.1",
                data.split(b"\r\n", 1)[0],
            )
            if not match or match[1] not in self.server.hosts:
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
                return
            with socket.socket(socket.AF_UNIX) as upstream:
                upstream.settimeout(6)
                upstream.connect("/uplink")
                upstream.sendall(bytes([len(match[1])]) + match[1])
                client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                while True:
                    ready = select.select([client, upstream], [], [], 10)[0]
                    if not ready:
                        return
                    for src in ready:
                        buf = src.recv(32768)
                        if not buf:
                            return
                        (upstream if src is client else client).sendall(buf)
        except OSError:
            return


def visit(browser, url, record, hosts=None):
    origin = "https://" + urlsplit(url).netloc
    if hosts is None:
        hosts = set()
    ua = browser.version
    record.update(version=ua, blocked=0, requests=0, scripts=0, data=0, redirects=0)
    deadline = time.monotonic() + 28
    stopped = False

    def context_for():
        ctx = browser.new_context(
            java_script_enabled=True,
            accept_downloads=False,
            service_workers="block",
            permissions=[],
        )
        page = ctx.new_page()
        ctx.on("page", lambda p: p.close())
        ctx.route_web_socket("**/*", lambda ws: ws.close())
        page.on("dialog", lambda d: d.dismiss())
        page.on("download", lambda d: d.cancel())
        session = ctx.new_cdp_session(page)
        frame = session.send("Page.getFrameTree")["frameTree"]["frame"]["id"]
        docs = 0
        restart = False
        settled = False
        last_document = None

        def allow(ev):
            nonlocal docs, restart, settled, last_document
            req = ev["request"]
            addr = req["url"]
            kind = ev["resourceType"]
            parsed = urlsplit(addr)
            external = not addr.startswith(origin + "/")
            if (
                stopped
                or time.monotonic() >= deadline
                or record["requests"] >= 55
                or req["method"] != "GET"
                or parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username is not None
                or parsed.port not in (443, None)
                or (external and kind not in ("Script", "Stylesheet", "Font", "XHR", "Fetch"))
                or (external and parsed.hostname.endswith((".local", ".localhost")))
                or ev.get("frameId") != frame
                or len(addr) > 4096
                or re.search(r"(?i)%(?:2e|2f|5c|00)|\\", addr)
            ):
                return False
            if docs and re.search(
                r"(?i)(?:^|[/&?=._-])(?:signout|logout|login|auth|delete|remove|reset|purchase|cart|checkout|submit|upload|download|track|analytics|beacon|collect|subscribe)(?:[/&?=._-]|$)",
                addr,
            ):
                return False
            # Chromium can restart an identical navigation after a synthetic
            # 307 without a CDP redirectedRequestId. Never grant a new URL.
            same_restart = restart and docs == 1 and addr == url and kind == "Document"
            if kind == "Document":
                if not docs and addr != url:
                    return False
                # A meta refresh or script can canonicalize the document after
                # a successful response without a server-side redirect.
                client_move = settled and addr != last_document and not restart
                if (
                    docs
                    and not same_restart
                    and (docs >= 4 or not (ev.get("redirectedRequestId") or client_move))
                ):
                    return False
                if docs and not same_restart:
                    record["redirects"] += 1
            else:
                if (
                    kind not in ("Script", "Stylesheet", "Font", "XHR", "Fetch", "Image")
                    or not docs
                ):
                    return False
                if ev.get("redirectedRequestId"):
                    return False
                if kind in ("XHR", "Fetch") and record["data"] >= 8:
                    return False
                if kind == "Image" and record.get("images", 0) >= 8:
                    return False
            host = parsed.netloc.removesuffix(":443").encode("ascii")
            if host not in hosts and len(hosts) >= 9:
                return False
            hosts.add(host)
            if kind == "Document":
                last_document = addr
                settled = False
                if same_restart:
                    record["page_restart"] = True
                restart = False
                docs += 1
            if kind == "Image":
                record["images"] = record.get("images", 0) + 1
            if kind == "Script":
                record["scripts"] += 1
            if kind in ("XHR", "Fetch"):
                record["data"] += 1
            record["requests"] += 1
            return True

        def route(ev):
            ok = False
            try:
                ok = allow(ev)
            except Exception:
                pass
            args = {"requestId": ev["requestId"]}
            if not ok:
                record["blocked"] += 1
                args["errorReason"] = "BlockedByClient"
            else:
                args["headers"] = [
                    dict(name=k, value=v)
                    for k, v in ev["request"]["headers"].items()
                    if k.lower()
                    not in ("cookie", "authorization", "proxy-authorization", "referer")
                ]
            try:
                session.send("Fetch.continueRequest" if ok else "Fetch.failRequest", args)
            except Exception:
                pass

        def response(res):
            nonlocal stopped, restart, settled
            if res.url.startswith(origin + "/") and res.status in (401, 403, 429, 451):
                stopped = True
                record["refusal"] = res.status
            if res.request.resource_type == "document":
                settled = res.status == 200 and res.url == last_document
                record["page_http"] = res.status
                restart = (
                    docs == 1
                    and res.status == 307
                    and res.url == url
                    and res.status_text.lower() == "internal redirect"
                    and res.headers.get("location") == url
                )

        page.on("response", response)
        session.on("Fetch.requestPaused", route)
        session.send("Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]})
        return ctx, page, session

    record["stage"] = "page"
    ctx, page, session = context_for()
    resp = page.goto(
        url,
        wait_until="commit",
        timeout=min(14500, max(1000, (deadline - time.monotonic()) * 1000)),
    )
    if not resp or resp.status != 200:
        return "http_error"
    if resp.headers.get("content-type", "").partition(";")[0].strip().lower() not in (
        "text/html",
        "application/xhtml+xml",
        "text/plain",
    ):
        return "not_html"
    record["stage"] = "observe"

    def evaluate(expr):
        frame = session.send("Page.getFrameTree")["frameTree"]["frame"]["id"]
        world = session.send("Page.createIsolatedWorld", {"frameId": frame, "worldName": "observe"})
        value = session.send(
            "Runtime.evaluate",
            dict(
                expression=expr,
                contextId=world["executionContextId"],
                returnByValue=True,
                timeout=1800,
            ),
        )
        return value["result"]["value"]

    def visible():
        return evaluate("""(()=>{const b=document.body;if(!b)return '';
            if(b.querySelector('input[type=password]') || /^(?:access denied|just a moment|verify you are human|checking your browser|403 forbidden)/i.test(document.title))return '!restricted';
            return b.innerText.slice(0,360000)})()""")

    text = ""
    started = time.monotonic()
    # Read the first visible DOM even while a slow resource blocks DOMContentLoaded.
    for n in range(32):
        page.wait_for_timeout(450)
        v = visible()
        if v == "!restricted" or re.match(
            r"(?i)^(verify (?:that )?you are (?:a )?human|access denied|checking your browser|just a moment\.\.)",
            v.strip(),
        ):
            return "challenge"
        if stopped:
            break
        if not evaluate("!!document.body"):
            continue
        if n >= 1 and "expanded" not in record:
            evaluate("window.scrollBy(0,Math.min(1500,document.body.scrollHeight))")
            record["expanded"] = (
                evaluate("""(()=>{const d=[...document.querySelectorAll('details:not([open])')]
                .find(e=>e.checkVisibility() && !e.closest('form') && !e.querySelector('form,input,button')
                && /^(?:show more|read more|details|more information|展開|詳細|展开)$/i.test(
                    e.querySelector('summary')?.innerText?.trim()||''));
                if(d)d.open=true;return !!d})()""")
            )
        loaded = evaluate("document.readyState !== 'loading'")
        if loaded and (n >= 12 or (n >= 3 and v == text and len(text) > 500)):
            break
        text = v
        if time.monotonic() > deadline:
            break
    if not page.url.startswith(origin + "/"):
        return "navigation_blocked"
    if stopped:
        return "resource_refused"
    record["text"] = v
    record["title"] = evaluate("document.title.slice(0, 1024)")
    # Only label unique visible lines. The original text remains available to search.
    record["outline"] = evaluate("""(() => {
        const index = new Map(), out = [];
        document.body.innerText.slice(0,360000).split('\\n').forEach((s,i) => {
            const key = s.trim();
            index.set(key, index.has(key) ? -1 : i);
        });
        const elements = document.querySelectorAll('h1,h2,h3,h4,h5,h6,li');
        for (let i=0; i<Math.min(elements.length,2048); i++) {
            const e=elements[i];
            if (!e.checkVisibility() || e.childElementCount > 8) continue;
            const at=index.get(e.innerText.trim());
            if (at>=0) out.push([at, e.localName]);
        }
        return out;
    })()""")
    record["loading"] = not evaluate("document.readyState !== 'loading'")
    record["wait_ms"] = round(1000 * (time.monotonic() - started))
    record["charset"] = evaluate("document.characterSet")
    record["changed"] = page.url != url
    if len(v) < 40000:
        nodes = session.send("Accessibility.getFullAXTree")["nodes"]
        record["ax_count"] = len(nodes)
        record["ax"] = "\n".join(
            str(x.get("name", {}).get("value", ""))[:500]
            for x in nodes
            if not x.get("ignored") and x.get("role", {}).get("value") == "StaticText"
        )[:80000]
    ctx.close()
    return "ok" if v.strip() else "blank"


def main():
    check()
    url = sys.stdin.buffer.read(8193).decode()
    sys.path.insert(0, "/runtime")
    from playwright.sync_api import sync_playwright

    rec = {"stage": "launch"}
    with (
        socketserver.ThreadingTCPServer(("127.0.0.1", 0), Bridge) as proxy,
        sync_playwright() as pw,
    ):
        proxy.daemon_threads = True
        proxy.hosts = {urlsplit(url).netloc.encode("ascii")}
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
        browser = pw.chromium.launch(
            chromium_sandbox=True,
            headless=True,
            timeout=5000,
            proxy={"server": "http://127.0.0.1:" + str(proxy.server_address[1])},
            args=["--disable-quic", "--disable-background-networking"],
        )
        try:
            rec["stop"] = visit(browser, url, rec, proxy.hosts)
        except Exception as exc:
            msg = re.search(r"net::(ERR_[A-Z_]+)", str(exc))
            rec.setdefault("stop", msg[1] if msg else type(exc).__name__)
            rec.pop("text", None)
        finally:
            browser.close()
            proxy.shutdown()
    sys.stdout.buffer.write(json.dumps(rec, ensure_ascii=False).encode("utf8", "replace"))


if __name__ == "__main__":
    main()
