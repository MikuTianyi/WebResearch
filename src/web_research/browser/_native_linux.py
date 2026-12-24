"""Linux supervisor for a single Chromium origin. No HTTP body handling."""

import json
import os
import select
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
if __name__ == "__main__":
    sys.path.insert(0, str(HERE.parents[1]))
from web_research.browser._linux import command  # noqa: E402
from web_research.readers.transport import _resolve, validate_url  # noqa: E402


class Gate:
    """Forward opaque Chromium TLS only to one prevalidated public IP on port 443."""

    def __init__(self, endpoint):
        self.endpoint = endpoint
        self.lock = threading.Lock()
        self.total = 0
        self.n = 0
        self.limit = False
        self.done = threading.Event()

    def relay(self, client):
        with client, socket.socket(self.endpoint[0], socket.SOCK_STREAM) as remote:
            try:
                remote.settimeout(6)
                remote.connect((self.endpoint[1], 443))
                client.settimeout(6)
                while not self.done.is_set():
                    for src in select.select([remote, client], [], [], 0.4)[0]:
                        chunk = src.recv(32768)
                        if not chunk:
                            return
                        with self.lock:
                            if self.total + len(chunk) > 12 * 1024 * 1024:
                                self.limit = True
                                self.done.set()
                                return
                            self.total += len(chunk)
                        (client if src is remote else remote).sendall(chunk)
            except OSError:
                return

    def accept(self, sock):
        sock.settimeout(0.25)
        while not self.done.is_set() and self.n < 20:
            try:
                client, _ = sock.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            self.n += 1
            threading.Thread(target=self.relay, args=(client,), daemon=True).start()


def sandbox(path):
    cmd = command(Path.home() / ".local/share/web-research/p2", "native")
    # Keep bwrap's new network namespace. AF_INET is for the loopback bridge only.
    cmd[cmd.index("RestrictAddressFamilies=AF_UNIX AF_NETLINK")] += " AF_INET"
    cmd[cmd.index("RuntimeMaxSec=12")] = "RuntimeMaxSec=33"
    i = cmd.index("--remount-ro")
    mounts = [
        "--ro-bind",
        str(path),
        "/uplink",
        "--ro-bind",
        str(HERE / "_native_worker.py"),
        "/worker.py",
    ]
    cmd[i:i] = mounts
    start = cmd.index("--")
    cmd[start + 1 :] = [
        "/usr/bin/python3",
        "-I",
        "-S",
        "-B",
        "/worker.py",
        *(os.readlink("/proc/self/ns/" + k) for k in ("user", "pid", "net", "mnt")),
    ]
    return cmd


def run(url):
    if sys.platform != "linux" or os.getuid() == 0:
        raise ValueError("requires non-root Linux")
    url = validate_url(url)
    parts = urlsplit(url)
    if parts.fragment or parts.port or not parts.hostname.isascii():
        raise ValueError("invalid target")
    gate = Gate(_resolve(parts.hostname, 6))
    with tempfile.TemporaryDirectory() as tmp, socket.socket(socket.AF_UNIX) as sock:
        path = Path(tmp) / "bridge"
        sock.bind(str(path))
        sock.listen(8)
        thread = threading.Thread(target=gate.accept, args=(sock,), daemon=True)
        thread.start()
        try:
            proc = subprocess.run(
                sandbox(path),
                input=url.encode(),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=38,
            )
        finally:
            gate.done.set()
            thread.join(1)
        if proc.returncode or not proc.stdout or len(proc.stdout) > 4 * 1024 * 1024:
            return dict(
                stop="worker_failed", code=proc.returncode, connections=gate.n, bytes=gate.total
            )
        data = json.loads(proc.stdout)
        if gate.limit:
            return dict(stop="transfer_limit", bytes=gate.total)
        return dict(data, bytes=gate.total, connections=gate.n)


if __name__ == "__main__":
    target = sys.stdin.buffer.read(8193).decode("utf8")
    sys.stdout.buffer.write(json.dumps(run(target), ensure_ascii=False).encode("utf8"))
