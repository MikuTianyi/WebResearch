"""Check the actual P2 sandbox, optionally provisioning a new user runtime."""

import argparse
import hashlib
import json
import os
import platform
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
SUPERVISOR = SCRIPTS.parent / "src/web_research/browser/_linux.py"
RUNTIME = Path(".local/share/web-research/p2")
LIBS = Path("deps/usr/lib/x86_64-linux-gnu")
PYTHON = "/usr/bin/python3"
PIP_URL = (
    "https://files.pythonhosted.org/packages/44/3c/d717024885424591d5376220b5e836c2d5293ce"
    "2011523c9de23ff7bf068/pip-25.3-py3-none-any.whl"
)
PIP_SHA256 = "9655943313a94722b7774661c21049070f6bbb0a1516bf02f7c8d5d9201514cd"


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def preflight():
    if sys.platform != "linux" or platform.machine() != "x86_64" or os.getuid() == 0:
        raise RuntimeError("Run as a non-root user on x86_64 Ubuntu, inside WSL2 on Windows.")
    if platform.freedesktop_os_release().get("ID") != "ubuntu":
        raise RuntimeError("This installer uses Ubuntu packages and requires Ubuntu.")
    if not (3, 12) <= sys.version_info[:2] <= (3, 14):
        raise RuntimeError("Use Ubuntu with /usr/bin/python3 version 3.12 through 3.14.")
    if not SUPERVISOR.is_file():
        raise RuntimeError("Use the scripts from a complete WebResearch source checkout.")
    for path in ("/usr/bin/bwrap", "/usr/lib64", "/usr/share/fonts", "/etc/fonts"):
        if not Path(path).exists():
            raise RuntimeError(f"Missing {path}. Install the Ubuntu prerequisites in README.md.")
    run(
        "/usr/bin/systemd-run",
        "--user",
        "--quiet",
        "--pipe",
        "--wait",
        "--collect",
        "--expand-environment=no",
        "/usr/bin/true",
        timeout=15,
    )


def check(home):
    base = home / RUNTIME
    for path in (base, base / "pylibs", base / "browsers", base / LIBS):
        if not path.is_dir() or path.resolve() != path or path.stat().st_uid != os.getuid():
            raise RuntimeError(f"Missing, linked or foreign-owned directory: {path}")
    # Exercise the same Linux supervisor, mount rules and isolation checks as P2.
    html = '<p id="test">waiting</p><script>document.getElementById("test").textContent="P2-OK"</script>'
    reply = run(
        PYTHON,
        "-I",
        "-S",
        "-B",
        SUPERVISOR,
        env={**os.environ, "HOME": str(home)},
        input=(json.dumps([html, None, None]) + "\n").encode(),
        stdout=subprocess.PIPE,
        timeout=25,
    )
    result = json.loads(reply.stdout)
    if ["p", "P2-OK"] not in result.get("blocks", []):
        raise RuntimeError(f"Chromium failed: {result.get('failure', 'missing DOM marker')}")
    print(f"P2 OK: Chromium {result['version']}, isolated JavaScript rendering passed.")


def install_libs(work, base):
    # On minimal Ubuntu images these libraries may be absent. Use a private
    # APT index and the Ubuntu archive keyring, without changing system packages.
    (base / LIBS).mkdir(parents=True)
    packages = [
        pkg
        for pkg, lib in (
            ("libnspr4", "libnspr4.so"),
            ("libnss3", "libnss3.so"),
            ("libasound2t64", "libasound.so.2"),
        )
        if not (Path("/usr/lib/x86_64-linux-gnu") / lib).exists()
    ]
    if not packages:
        return
    suite = platform.freedesktop_os_release().get("VERSION_CODENAME", "")
    if not suite.isalpha():
        raise RuntimeError("Unsupported Ubuntu release")
    sources = work / "sources.list"
    sources.write_text(
        "".join(
            "deb [signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg] "
            f"https://archive.ubuntu.com/ubuntu {suite}{suffix} main\n"
            for suffix in ("", "-updates", "-security")
        )
    )
    (work / "lists/partial").mkdir(parents=True)
    apt = [
        "apt-get",
        "-q",
        "-o",
        f"Dir::Etc::sourcelist={sources}",
        "-o",
        "Dir::Etc::sourceparts=-",
        "-o",
        f"Dir::State::lists={work}/lists",
        "-o",
        "Dir::Cache::pkgcache=",
        "-o",
        "Dir::Cache::srcpkgcache=",
        "-o",
        "Acquire::Languages=none",
        "-o",
        "APT::Update::Error-Mode=any",
    ]
    run(*apt, "update", cwd=work, timeout=240)
    run(*apt, "download", *packages, cwd=work, timeout=180)
    archives = list(work.glob("*.deb"))
    if len(archives) != len(packages):
        raise RuntimeError("Incomplete Ubuntu runtime download.")
    for archive in archives:
        run("dpkg-deb", "-x", archive, base / "deps")


def provision(work, base):
    install_libs(work, base)
    # Bootstrap pip as an uninstalled wheel, even on externally managed Python.
    with urllib.request.urlopen(PIP_URL, timeout=60) as response:
        wheel = response.read(4_000_000)
    if hashlib.sha256(wheel).hexdigest() != PIP_SHA256:
        raise RuntimeError("pip wheel checksum mismatch")
    pip = work / "pip.whl"
    pip.write_bytes(wheel)
    env = {**os.environ, "PYTHONPATH": str(pip), "PIP_CONFIG_FILE": os.devnull}
    run(
        PYTHON,
        "-P",
        "-S",
        "-B",
        "-m",
        "pip",
        "--isolated",
        "--disable-pip-version-check",
        "install",
        "--target",
        base / "pylibs",
        "--no-cache-dir",
        "--require-hashes",
        "--only-binary=:all:",
        "-r",
        SCRIPTS / "p2-requirements.txt",
        env=env,
        timeout=300,
    )
    env.update(
        PYTHONPATH=str(base / "pylibs"),
        PLAYWRIGHT_BROWSERS_PATH=str(base / "browsers"),
        LD_LIBRARY_PATH=str(base / LIBS),
    )
    run(
        PYTHON,
        "-P",
        "-S",
        "-B",
        "-m",
        "playwright",
        "install",
        "--only-shell",
        "chromium",
        env=env,
        timeout=600,
    )


def setup(home, install):
    dest = home / RUNTIME
    if not install or dest.exists() or dest.is_symlink():
        check(home)
        return
    parent = dest.parent
    if not parent.is_absolute() or parent.resolve() != parent:
        raise RuntimeError("P2 requires a real, absolute runtime path")
    parent.mkdir(parents=True, exist_ok=True)
    if parent.stat().st_uid != os.getuid() or parent.stat().st_mode & 0o022:
        raise RuntimeError(f"Expected a private user-owned parent: {parent}")
    with tempfile.TemporaryDirectory(dir=parent, prefix=".install-") as tmp:
        work = Path(tmp)
        stage = work / RUNTIME
        stage.mkdir(parents=True)
        provision(work, stage)
        check(work)
        run("mv", "-nT", stage, dest)
        if stage.exists():
            raise RuntimeError("Another installation appeared; kept it unchanged.")
    print(f"Installed P2 at {dest}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--install", action="store_true", help="Install only when absent")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        preflight()
        setup(Path.home(), args.install)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(f"P2 check failed: {exc}\nSee README.md for prerequisites and troubleshooting.")
