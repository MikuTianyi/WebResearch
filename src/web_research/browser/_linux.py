"""Trusted Linux supervisor. No page data in commands, files or the environment."""

import os
import socket
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path


def command(base, marker, *, broker=False):
    # User systemd owns the whole control group, even if the Windows caller goes away.
    props = (
        "RuntimeMaxSec=19" if broker else "RuntimeMaxSec=12",
        "TimeoutStopSec=1",
        "KillMode=control-group",
        "TasksMax=96",
        "MemoryMax=1536M",
        "MemorySwapMax=0",
        "CPUQuota=150%",
        "NoNewPrivileges=yes",
        "SystemCallArchitectures=native",
        "SystemCallErrorNumber=EPERM",
        "SystemCallFilter=~io_uring_setup io_uring_enter io_uring_register",
        "RestrictAddressFamilies=AF_UNIX AF_NETLINK",
    )
    cmd = [
        "/usr/bin/systemd-run",
        "--user",
        "--quiet",
        "--pipe",
        "--wait",
        "--collect",
        "--expand-environment=no",
        "--working-directory=/",
    ]
    for prop in props:
        cmd.extend(["-p", prop])
    cmd.extend(
        [
            "/usr/bin/bwrap",
            "--unshare-all",
            "--unshare-user",
            "--new-session",
            "--die-with-parent",
            "--cap-drop",
            "ALL",
            "--clearenv",
        ]
    )
    for path in (
        "/usr/lib/x86_64-linux-gnu",
        "/usr/lib64",
        f"/usr/lib/python3.{sys.version_info.minor}",
        "/usr/bin/python3",
        "/usr/share/fonts",
        "/etc/fonts",
    ):
        cmd.extend(["--ro-bind", path, path])
    for name, target in (
        ("pylibs", "/runtime"),
        ("browsers", "/browsers"),
        ("deps/usr/lib/x86_64-linux-gnu", "/deps"),
    ):
        source = base / name
        if source.resolve(strict=True) != source or source.stat().st_uid != os.getuid():
            raise ValueError
        cmd.extend(["--ro-bind", str(source), target])
    script = Path(__file__).resolve().with_name("_offline.py")
    cmd.extend(
        [
            "--ro-bind",
            str(script),
            "/offline.py",
            "--symlink",
            "usr/lib",
            "/lib",
            "--symlink",
            "usr/lib64",
            "/lib64",
            "--symlink",
            "usr/bin",
            "/bin",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--size",
            "268435456",
            "--tmpfs",
            "/tmp",
            "--chdir",
            "/tmp",
            "--setenv",
            "LANG",
            "C.UTF-8",
            "--setenv",
            "PATH",
            "/usr/bin",
            "--setenv",
            "HOME",
            "/tmp",
            "--setenv",
            "LD_LIBRARY_PATH",
            "/deps",
            "--setenv",
            "PLAYWRIGHT_BROWSERS_PATH",
            "/browsers",
            "--remount-ro",
            "/",
            "--",
            "/usr/bin/python3",
            "-I",
            "-S",
            "-B",
            "/offline.py",
            "render",
            marker,
            *(os.readlink("/proc/self/ns/" + n) for n in ("user", "pid", "net", "mnt")),
        ]
    )
    return cmd


def main():
    if os.getuid() == 0 or sys.platform != "linux":
        return 1
    base = Path.home() / ".local/share/web-research/p2"
    with ExitStack() as stack:
        marker = stack.enter_context(tempfile.NamedTemporaryFile(dir="/tmp"))
        marker.write(os.urandom(32))
        marker.flush()
        cmd = command(base, marker.name, broker=sys.argv[1:] == ["broker"])
        listeners = []
        for af, host in [(socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")]:
            sock = stack.enter_context(socket.socket(af, socket.SOCK_STREAM))
            sock.bind((host, 0))
            sock.listen()
            sock.setblocking(False)
            listeners.append(sock)
            cmd.append(str(sock.getsockname()[1]))
        # Forward stdin untouched. Never read an untrusted page into the supervisor.
        with subprocess.Popen(cmd, stdout=subprocess.PIPE) as proc:
            # Relay only single-use capability indices, never an arbitrary URL.
            seen = set()
            while True:
                payload = proc.stdout.readline(2**20 + 1)
                if not payload.startswith(b"?"):
                    break
                if payload not in (b"?0\n", b"?1\n", b"?2\n", b"?3\n") or payload in seen:
                    proc.kill()
                    return 1
                seen.add(payload)
                sys.stdout.buffer.write(payload)
                sys.stdout.buffer.flush()
            if len(payload) > 2**20:
                proc.kill()
                return 1
            proc.wait(timeout=2)
        for sock in listeners:
            try:
                connection, _ = sock.accept()
            except BlockingIOError:
                continue
            connection.close()
            return 1
        if proc.returncode or not payload:
            return 1
        sys.stdout.buffer.write(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
