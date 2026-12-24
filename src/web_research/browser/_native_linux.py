"""Linux supervisor for bounded public HTTPS connections. No HTTP body handling."""

import json
import os
import re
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
    """Pin one public endpoint per host for this visit, across all connections."""

    def __init__(self, host, endpoint, *, compat=False):
        self.max_hosts = 64 if compat else 8
        self.max_bytes = (64 if compat else 12) * 1024 * 1024
        self.max_connections = 160 if compat else 20
        self.endpoints = {host: endpoint}
        self.pending = {}
        self.host_lock = threading.Lock()
        self.lock = threading.Lock()
        self.total = 0
        self.n = 0
        self.limit = False
        self.done = threading.Event()

    def resolve(self, host):
        # Treat even the sandbox's routing prefix as untrusted input.
        if not re.fullmatch(r"[a-z0-9.-]{1,253}|\[[0-9a-f:]+\]", host):
            raise ValueError
        name = urlsplit(validate_url("https://" + host + "/")).hostname
        with self.host_lock:
            if name in self.endpoints:
                return self.endpoints[name]
            if name not in self.pending:
                if len(self.pending) >= self.max_hosts:
                    raise ValueError
                self.pending[name] = threading.Lock()
            guard = self.pending[name]
        with guard:
            with self.host_lock:
                if name in self.endpoints:
                    return self.endpoints[name]
            endpoint = _resolve(name, 4)
            with self.host_lock:
                self.endpoints[name] = endpoint
            return endpoint

    def relay(self, client):
        with client:
            try:
                client.settimeout(6)
                size = client.recv(1)
                if not size or not size[0]:
                    return
                host = bytearray()
                while len(host) < size[0]:
                    part = client.recv(size[0] - len(host))
                    if not part:
                        return
                    host.extend(part)
                endpoint = self.resolve(host.decode("ascii"))
                self.forward(client, endpoint)
            except (OSError, ValueError):
                return

    def forward(self, client, endpoint):
        with socket.socket(endpoint[0], socket.SOCK_STREAM) as remote:
            try:
                remote.settimeout(6)
                remote.connect((endpoint[1], 443))
                client.settimeout(6)
                while not self.done.is_set():
                    for src in select.select([remote, client], [], [], 0.4)[0]:
                        chunk = src.recv(32768)
                        if not chunk:
                            return
                        with self.lock:
                            if self.total + len(chunk) > self.max_bytes:
                                self.limit = True
                                self.done.set()
                                return
                            self.total += len(chunk)
                        (client if src is remote else remote).sendall(chunk)
            except OSError:
                return

    def accept(self, sock):
        sock.settimeout(0.25)
        while not self.done.is_set() and self.n < self.max_connections:
            try:
                client, _ = sock.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            self.n += 1
            threading.Thread(target=self.relay, args=(client,), daemon=True).start()


def sandbox(path, *, compat=False):
    cmd = command(Path.home() / ".local/share/web-research/p2", "native")
    # Keep bwrap's new network namespace. AF_INET is for the loopback bridge only.
    cmd[cmd.index("RestrictAddressFamilies=AF_UNIX AF_NETLINK")] += " AF_INET"
    cmd[cmd.index("RuntimeMaxSec=12")] = "RuntimeMaxSec=33"
    if compat:
        for key, value in (("MemoryMax", "3072M"), ("CPUQuota", "300%"), ("TasksMax", "192")):
            i = next(i for i, part in enumerate(cmd) if part.startswith(key + "="))
            cmd[i] = key + "=" + value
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
    if compat:
        cmd.append("--compat")
    return cmd


def run(url, *, compat=False):
    if sys.platform != "linux" or os.getuid() == 0:
        raise ValueError("requires non-root Linux")
    url = validate_url(url)
    parts = urlsplit(url)
    if parts.fragment or parts.port or not parts.hostname.isascii():
        raise ValueError("invalid target")
    gate = Gate(parts.hostname, _resolve(parts.hostname, 6), compat=compat)
    with tempfile.TemporaryDirectory() as tmp, socket.socket(socket.AF_UNIX) as sock:
        path = Path(tmp) / "bridge"
        sock.bind(str(path))
        sock.listen(8)
        thread = threading.Thread(target=gate.accept, args=(sock,), daemon=True)
        thread.start()
        try:
            proc = subprocess.run(
                sandbox(path, compat=compat),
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
    sys.stdout.buffer.write(
        json.dumps(run(target, compat=sys.argv[1:] == ["--compat"]), ensure_ascii=False).encode(
            "utf8"
        )
    )
