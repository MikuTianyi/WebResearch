"""Opt-in system test. All HTML is synthetic, no public sites or private files."""

import socket
from contextlib import ExitStack

from web_research.browser.isolated import _replay


def main():
    with ExitStack() as stack:
        addresses = []
        for family, host in [(socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")]:
            listener = stack.enter_context(socket.socket(family, socket.SOCK_STREAM))
            listener.bind((host, 0))
            listener.listen()
            listener.setblocking(False)
            addresses.append(listener)
        urls = [
            "http://127.0.0.1:" + str(addresses[0].getsockname()[1]),
            "http://[::1]:" + str(addresses[1].getsockname()[1]),
        ]
        document = """<p id="result">waiting</p><p hidden>hidden-canary</p>
            <p>text&nbsp;with&#x200e;marks</p><p>excluded&#x202e;canary</p>
            <table><tr><td><table><tr><td>nested</td></tr></table>
            <p>outer prose</p></td></tr></table>
            <script>
            localStorage.setItem('probe','prior-session');
            document.querySelector('#result').textContent='loaded';
            </script>"""
        for url in urls:
            document += f"""<iframe src="{url}"></iframe><img src="{url}">
                <script>fetch('{url}').catch(()=>{{}});</script>"""
        page, metrics = _replay(document)
        assert "loaded" in page.text and "hidden-canary" not in page.text
        assert "text with marks" in page.text and "excluded" not in page.text
        assert page.render_omitted and metrics["omitted"]
        assert page.text.count("nested") == 1 and "outer prose" in page.text
        print(
            "File canary, process and namespace checks, IPv4/IPv6 and DOM OK", metrics, flush=True
        )
        second, _ = _replay("""<p id="result"></p><script>
            setTimeout(()=>document.querySelector('#result').textContent=localStorage.getItem('probe')||'new-session',650);
            </script>""")
        assert "new-session" in second.text and "prior-session" not in second.text
        for sock in addresses:
            try:
                client, _ = sock.accept()
            except BlockingIOError:
                continue
            client.close()
            raise AssertionError("unexpected connection")
        print("Session separation OK. Zero listener connections.")


if __name__ == "__main__":
    main()
