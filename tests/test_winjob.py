"""Only the disposable test worker is bound or terminated, never pytest itself."""

import ctypes as ct
import subprocess
import sys
from pathlib import Path

import pytest

from web_research.browser import winjob

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Objects")


def test_worker_limits_and_forced_exit():
    # Hold an actual process handle so PID reuse cannot produce a false success.
    script = """
import ctypes as ct, subprocess, sys, time
sys.path.insert(0, sys.argv[1])
import winjob
job = winjob.bind_worker()
limits = winjob._Extended()
query = ct.WinDLL("kernel32").QueryInformationJobObject
assert query(ct.c_void_p(job),9,ct.byref(limits),ct.sizeof(limits),None)
assert limits.basic.flags & 0x2208 == 0x2208
assert limits.basic.processes == 48 and limits.job_memory == 1536 * 1024**2
child = subprocess.Popen([sys.executable,'-I','-c','import time; time.sleep(30)'],
    stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
print(child.pid,flush=True)
time.sleep(30)
"""
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ct.c_void_p
    with subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", script, str(Path(winjob.__file__).parent)],
        stdout=subprocess.PIPE,
        text=True,
    ) as worker:
        try:
            child = ct.c_void_p(kernel.OpenProcess(0x100000, False, int(worker.stdout.readline())))
            assert child.value
            try:
                assert kernel.WaitForSingleObject(child, 0) == 258
                worker.kill()
                worker.wait(timeout=5)
                assert kernel.WaitForSingleObject(child, 5000) == 0
            finally:
                kernel.CloseHandle(child)
        finally:
            if worker.poll() is None:
                worker.kill()
