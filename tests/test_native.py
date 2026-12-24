"""Offline tests for the experiment; no network access or browser dependency."""

import socket
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from web_research.browser import _native_linux as run
from web_research.browser import _native_worker as worker
from web_research.browser.native import NativeReader
from web_research.policy import Context


class NavigationChecks(unittest.TestCase):
    def test_alternate_panels_preserve_offsets_and_deduplicate(self):
        visible = "Title\nFirst example"
        text, count = worker.merge_panels(
            visible,
            [
                {"title": "First", "text": "First   example"},
                {"title": "Second", "text": "Second example"},
                {"title": "Duplicate", "text": "Second\nexample"},
            ],
        )
        self.assertEqual(count, 1)
        self.assertEqual(text, visible + "\n\n[Tab: Second]\nSecond example")
        text, count = worker.merge_panels("x" * 359999, [{"title": "More", "text": "Extra"}])
        self.assertEqual(len(text), 360000)

    def test_native_result(self):
        url = "https://example.org/page"
        ctx = Context(url=url)
        data = dict(
            stop="ok",
            stage="observe",
            page_http=200,
            requests=3,
            panels=2,
            bytes=420,
            text="A visible paragraph",
            loading=True,
        )
        with patch("web_research.browser.native._navigate", return_value=data) as call:
            page = NativeReader().fetch(url, context=ctx)
            self.assertEqual(call.call_args.args[0], url)
            self.assertTrue(page.render_omitted)
            self.assertEqual(page.extractor_version, "native-dom-v1")
            stats = ctx.ledger.usage()
            self.assertEqual(stats["browser"]["requests"], 3)
            self.assertEqual(stats["browser"]["panels"], 2)
            self.assertEqual(stats["policy_calls"], 0)
            self.assertEqual(stats["bytes"], 420)
            for change, reason in [
                ({"refusal": 429}, "rate_limited"),
                ({"page_http": 403}, "restricted"),
                ({"requests": 56}, "browser_error"),
                ({"panels": 25}, "browser_error"),
                ({"stop": "challenge"}, "restricted"),
            ]:
                call.return_value = data | change
                page = NativeReader().fetch(url, context=Context(url=url))
                self.assertFalse(page.text)
                self.assertEqual(page.reason, reason)

    def test_compat_mode_is_opt_in_and_bounded(self):
        url = "https://example.org/doc"
        with self.assertRaises(ValueError):
            NativeReader(compat="false")
        ctx = Context(url=url)
        data = dict(
            stop="ok",
            stage="observe",
            page_http=200,
            requests=137,
            bytes=15 * 1024 * 1024,
            text="More resources",
        )
        with patch("web_research.browser.native._navigate", return_value=data) as call:
            self.assertEqual(
                NativeReader().fetch(url, context=Context(url=url)).reason, "browser_error"
            )
            page = NativeReader(compat=True).fetch(url, context=ctx)
            self.assertEqual(page.text, data["text"])
            self.assertEqual(call.call_args.kwargs, {"compat": True})
            self.assertTrue(ctx.ledger.usage()["browser"]["compat"])
            call.return_value = data | {"bytes": 65 * 1024 * 1024}
            self.assertEqual(
                NativeReader(compat=True).fetch(url, context=Context(url=url)).reason,
                "browser_error",
            )

    def test_compat_gate_keeps_dns_checks(self):
        gate = run.Gate("example.org", (socket.AF_INET, "1.1.1.1"), compat=True)
        self.assertEqual(gate.max_connections, 160)
        for host in (
            "localhost",
            "127.0.0.1",
            "[::1]",
            "169.254.169.254",
            "192.168.1.1",
            "example.org:80",
        ):
            with self.assertRaises(ValueError):
                gate.resolve(host)
        with patch.object(
            socket,
            "getaddrinfo",
            return_value=[
                (socket.AF_INET, 1, 0, "", ("1.1.1.1", 443)),
                (socket.AF_INET, 1, 0, "", ("10.0.0.2", 443)),
            ],
        ):
            with self.assertRaisesRegex(ValueError, "non_public_address"):
                gate.resolve("mixed.example.org")

    def test_compat_browser_uses_native_networking(self):
        browser = MagicMock(version="100")
        ctx = browser.new_context.return_value
        ctx.new_cdp_session.return_value.send.return_value = {
            "frameTree": {"frame": {"id": "main"}}
        }
        ctx.new_page.return_value.goto.return_value.status = 500
        self.assertEqual(
            worker.visit(browser, "https://example.org/", {}, compat=True), "http_error"
        )
        self.assertEqual(browser.new_context.call_args.kwargs["service_workers"], "allow")
        self.assertFalse(browser.new_context.call_args.kwargs["accept_downloads"])
        ctx.route_web_socket.assert_not_called()
        self.assertNotIn(
            "Fetch.enable",
            [c.args[0] for c in ctx.new_cdp_session.return_value.send.call_args_list],
        )

    def test_limit(self):
        gate = run.Gate("example.org", (socket.AF_INET, "192.0.2.1"))
        gate.total = 12 * 1024 * 1024
        client = MagicMock()
        client.recv.side_effect = [bytes([11]), b"example.org", b"data"]
        with (
            patch.object(run.socket, "socket") as mock,
            patch.object(run.select, "select", return_value=([client], [], [])),
        ):
            gate.relay(client)
            remote = mock.return_value.__enter__.return_value
            remote.connect.assert_called_once_with(("192.0.2.1", 443))
            remote.sendall.assert_not_called()
        self.assertTrue(gate.limit and gate.done.is_set())

    def test_proxy_rejects_unlisted_or_plain_request_before_connect(self):
        for req in [
            b"CONNECT other.invalid:443 HTTP/1.1",
            b"CONNECT example.org:80 HTTP/1.1",
            b"GET / HTTP/1.1",
        ]:
            server = MagicMock(hosts={b"example.org"})
            client = MagicMock()
            client.recv.return_value = req + b"\r\n\r\n"
            with patch.object(worker.socket, "socket") as remote:
                worker.Bridge(client, ("127.0.0.1", 1), server)
                remote.assert_not_called()
            self.assertIn(b"403", client.sendall.call_args.args[0])

    def test_private_and_mixed_answers(self):
        for host in ("127.0.0.1", "::1", "169.254.169.254", "192.168.1.2", "10.0.0.1"):
            with patch.object(
                socket,
                "getaddrinfo",
                return_value=[
                    (socket.AF_INET, 1, 0, "", ("1.1.1.1", 443)),
                    (socket.AF_INET, 1, 0, "", (host, 443)),
                ],
            ):
                with self.assertRaisesRegex(ValueError, "non_public_address"):
                    run._resolve("example.org", 1)

    def test_resource_pinning(self):
        gate = run.Gate("example.org", (socket.AF_INET, "1.1.1.1"))
        with patch.object(run, "_resolve", return_value=(socket.AF_INET, "8.8.8.8")) as lookup:
            for invalid in ("127.0.0.1", "host.local", "a.test:80", "a.test/path", "[::1]"):
                with self.assertRaises(ValueError):
                    gate.resolve(invalid)
            for _ in range(2):
                self.assertEqual(gate.resolve("assets.example.org")[1], "8.8.8.8")
            lookup.assert_called_once_with("assets.example.org", 4)
            for i in range(7):
                gate.resolve(f"cdn{i}.example.org")
            with self.assertRaises(ValueError):
                gate.resolve("extra.example.org")

    def test_mounts(self):
        base = [
            "RuntimeMaxSec=12",
            "RestrictAddressFamilies=AF_UNIX AF_NETLINK",
            "--unshare-all",
            "--remount-ro",
            "/",
            "--",
            "original",
        ]
        with (
            patch.object(run, "command", return_value=base),
            patch.object(run.os, "readlink", return_value="ns"),
        ):
            args = run.sandbox(Path("/tmp/sock"))
        self.assertIn("--unshare-all", args)
        self.assertNotIn("--share-net", args)
        self.assertIn("RuntimeMaxSec=33", args)
        self.assertIn("RestrictAddressFamilies=AF_UNIX AF_NETLINK AF_INET", args)
        self.assertNotIn("original", args)

    def test_internal_restart(self):
        browser = MagicMock(version="100.0")
        url = "https://example.org/item"
        target = browser.new_context.return_value
        target.new_cdp_session.return_value.send.return_value = {
            "frameTree": {"frame": {"id": "main"}}
        }
        target.new_page.return_value.goto.return_value.status = 500
        record = {}
        self.assertEqual(worker.visit(browser, url, record), "http_error")
        addr = url
        cdp = target.new_cdp_session.return_value
        handler = cdp.on.call_args.args[1]
        event = target.new_page.return_value.on.call_args.args[1]

        def dispatch(destination):
            handler(
                dict(
                    requestId="x",
                    request=dict(url=destination, method="GET", headers={}),
                    resourceType="Document",
                    frameId="main",
                )
            )
            return cdp.send.call_args.args[0] == "Fetch.continueRequest"

        res = MagicMock(url=addr, status=307, headers={"location": addr})
        res.request.resource_type = "document"
        self.assertTrue(dispatch(addr))
        self.assertFalse(dispatch(addr))
        res.status_text = "Temporary Redirect"
        event(res)
        self.assertFalse(dispatch(addr))
        res.status_text = "Internal Redirect"
        res.headers = {"location": url + "/other"}
        event(res)
        self.assertFalse(dispatch(addr))
        res.headers = {"location": addr}
        event(res)
        self.assertFalse(dispatch(addr + "?more"))
        self.assertFalse(dispatch("https://other.invalid/robots.txt"))
        self.assertTrue(dispatch(addr))
        self.assertTrue(record["page_restart"])
        event(res)
        self.assertFalse(dispatch(addr))
        self.assertEqual(record["requests"], 2)
        self.assertEqual(record["redirects"], 0)

    def test_requests(self):
        browser = MagicMock(version="100.0")
        page_ctx = browser.new_context.return_value
        page_ctx.new_page.return_value.goto.return_value.status = 500
        page_ctx.new_cdp_session.return_value.send.return_value = {
            "frameTree": {"frame": {"id": "main"}}
        }
        url = "https://example.org/"
        self.assertEqual(worker.visit(browser, url, {}), "http_error")
        browser.new_context.assert_called_once()
        self.assertNotIn("user_agent", browser.new_context.call_args.kwargs)
        goto = page_ctx.new_page.return_value.goto
        goto.assert_called_once()
        self.assertEqual(goto.call_args.args[0], url)
        cdp = page_ctx.new_cdp_session.return_value
        handler = cdp.on.call_args.args[1]

        def dispatch(target, kind="Script", method="GET", frame="main", **kwargs):
            handler(
                dict(
                    requestId="test",
                    request=dict(
                        url=target,
                        method=method,
                        headers={
                            "Cookie": "removed",
                            "Authorization": "removed",
                            "Accept": "text/html",
                        },
                    ),
                    resourceType=kind,
                    frameId=frame,
                    **kwargs,
                )
            )
            return cdp.send.call_args.args[0]

        yes = "Fetch.continueRequest"
        no = "Fetch.failRequest"
        self.assertEqual(dispatch(url, "Document"), yes)
        self.assertEqual(
            cdp.send.call_args.args[1]["headers"], [dict(name="Accept", value="text/html")]
        )
        self.assertEqual(dispatch(url + "app.js"), yes)
        self.assertEqual(dispatch("https://assets.example.org/app.js"), yes)
        self.assertEqual(dispatch("https://data.example.org/index", "XHR"), yes)
        self.assertEqual(dispatch("https://user@assets.example.org/x"), no)
        self.assertEqual(dispatch("http://assets.example.org/x"), no)
        self.assertEqual(dispatch("https://assets.example.org:444/x"), no)
        self.assertEqual(dispatch("https://assets.example.org/img", "Image"), no)
        self.assertEqual(dispatch(url + "private"), yes)
        self.assertEqual(dispatch(url + "a", "Fetch", "POST"), no)
        self.assertEqual(dispatch(url + "a", frame="sub"), no)
        self.assertEqual(dispatch(url + "logout"), no)
        self.assertEqual(
            dispatch("https://other.invalid/", "Document", redirectedRequestId="first"), no
        )
        self.assertEqual(dispatch(url + "next", "Document", redirectedRequestId="first"), yes)
        self.assertEqual(dispatch(url + "other", "Document"), no)
        self.assertEqual(dispatch(url + "file", "Media"), no)
        response = MagicMock(url=url + "next", status=200, headers={})
        response.request.resource_type = "document"
        page_ctx.new_page.return_value.on.call_args.args[1](response)
        self.assertEqual(dispatch(url + "logout", "Document"), no)
        self.assertEqual(dispatch("https://assets.example.org/new", "Document"), no)
        self.assertEqual(dispatch(url + "canonical", "Document"), yes)


if __name__ == "__main__":
    unittest.main()
