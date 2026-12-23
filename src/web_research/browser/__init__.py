"""Explicit P2 experiments. No public URL, supplied HTML, or user script input."""

import os
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from ..extraction import extract
from ..localio import reserve
from ..models import Goal, Page, Profile, ResearchError
from ..service import Service
from .protocol import decode
from .samples import SAMPLES

CHANNELS = ("chrome", "msedge", "chromium")
STRATEGIES = ("static", "auto", "browser")


@contextmanager
def _workspace():
    folder = tempfile.TemporaryDirectory()
    try:
        yield folder.name
    finally:
        original = sys.exc_info()[1]
        # Windows may hold a browser file briefly after the worker exits.
        # A cleanup error must not hide a timeout or cancellation.
        for attempt in range(4):
            try:
                folder.cleanup()
                break
            except OSError as exc:
                if attempt < 3:
                    time.sleep(0.1)
                elif original is None:
                    exc.add_note("browser_cleanup_failed")
                    raise
                else:
                    original.add_note("browser_cleanup_failed")


def _render(sample, channel, seconds):
    # Only pass process essentials. Avoid forwarding search keys, proxies, and project paths.
    keys = {
        "SYSTEMROOT",
        "WINDIR",
        "SYSTEMDRIVE",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PROGRAMW6432",
        "LOCALAPPDATA",
        # Windows Chrome needs the real OS profile root to distinguish the
        # disposable Playwright data directory from its default profile.
        "USERPROFILE",
        "LANG",
    }
    env = {k: v for k, v in os.environ.items() if k.upper() in keys}
    if os.name == "nt":
        root = Path(os.environ["SYSTEMROOT"])
        env["PATH"] = os.pathsep.join(map(str, (root / "System32", root)))
    else:
        env["PATH"] = os.defpath
    if channel == "chromium" and os.name != "nt":
        cache = Path.home() / ("Library/Caches" if sys.platform == "darwin" else ".cache")
        env["PLAYWRIGHT_BROWSERS_PATH"] = str(cache / "ms-playwright")
    worker = Path(__file__).with_name("worker.py").resolve()
    try:
        with _workspace() as folder:
            env.update(TEMP=folder, TMP=folder, TMPDIR=folder, HOME=folder)
            run = subprocess.run(
                [sys.executable, "-I", "-B", str(worker), sample.name, channel],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env,
                cwd=folder,
                check=True,
                timeout=seconds,
            )
            return decode(run.stdout, sample)
    except subprocess.TimeoutExpired as exc:
        # A killed worker cannot confirm whether the navigation went out.
        return {
            "reason": "browser_timeout",
            "navigations": None,
            "cleanup_failed": "browser_cleanup_failed" in getattr(exc, "__notes__", ()),
        }
    except OSError as exc:
        return {
            "reason": "browser_disabled",
            "cleanup_failed": "browser_cleanup_failed" in getattr(exc, "__notes__", ()),
        }
    except (subprocess.SubprocessError, ValueError, KeyError, TypeError, RecursionError):
        return {"reason": "browser_disabled"}


class _DemoReader:
    def __init__(self, sample, strategy, channel, goal, profile):
        self.sample = sample
        self.strategy = strategy
        self.channel = channel
        self.goal = goal
        self.profile = profile
        self.used = False

    def fetch(self, url, *, context):
        sample = self.sample
        context.check()
        if url != sample.url or self.used:
            raise ResearchError("browser_disabled")
        self.used = True
        if sample.denied:
            return Page(reason="restricted")
        static = Page(sample.html, origin_status=200)
        parsed = extract(sample.html, self.goal, self.profile)
        reason = parsed.stop_reason
        context.note("static_" + (reason or "ready"))
        if self.strategy == "static" or reason in {"auth_required", "restricted"}:
            return static
        if self.strategy == "auto" and not (reason == "dynamic_gap" or (reason and sample.expand)):
            return static
        context.check()
        seq = context.start_fixture_browser()
        info = _render(sample, self.channel, min(12, context.remaining()))
        context.finish(seq, reason=info["reason"], size=info.get("bytes", 0))
        context.ledger.events[seq - 1].update(
            channel=self.channel,
            version=info.get("version"),
            actions=info.get("actions", 0),
            served=info.get("served", []),
            navigations=info.get("navigations"),
            cleanup_failed=info.get("cleanup_failed", False),
        )
        context.check()
        if info["reason"] != "rendered":
            context.note("static_fallback")
            return static
        return Page(info["html"], origin_status=200, extractor_version="fixture-dom-v1")


def run_demo(case, *, strategy="auto", channel="chrome", out=None):
    """Run one fixed synthetic case with a dedicated one-navigation permit."""
    if (
        not isinstance(case, str)
        or case not in SAMPLES
        or strategy not in STRATEGIES
        or channel not in CHANNELS
    ):
        raise ResearchError("browser_disabled")
    sample = SAMPLES[case]
    if case == "software":
        goal = Goal(("工具甲", "3.1"), ("availability",))
        profile = Profile(columns={"availability": "可用范围"}, anchor_columns=("工具", "版本"))
    else:
        goal = Goal(("R7", "1-02"), ("arranger",))
        profile = Profile(columns={"arranger": "编曲"}, anchor_columns=("发行", "盘轨"))
    service = Service(
        mode="demo",
        profiles={"generic": profile},
        reader=_DemoReader(sample, strategy, channel, goal, profile),
    )
    if out is not None:
        reserve(out)
    report = service.read_url(sample.url, goal=goal)
    if out is not None:
        service.save(report, out, reserved=True)
    return report
