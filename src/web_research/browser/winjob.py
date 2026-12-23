"""Single-use Windows worker lifetime. Never call this from the host process."""

import ctypes as ct
from ctypes.wintypes import BOOL, DWORD, HANDLE


class _Basic(ct.Structure):
    _fields_ = [
        ("process_time", ct.c_longlong),
        ("job_time", ct.c_longlong),
        ("flags", DWORD),
        ("min_working", ct.c_size_t),
        ("max_working", ct.c_size_t),
        ("processes", DWORD),
        ("affinity", ct.c_size_t),
        ("priority", DWORD),
        ("scheduling", DWORD),
    ]


class _Extended(ct.Structure):
    _fields_ = [
        ("basic", _Basic),
        ("io_counters", ct.c_ulonglong * 6),
        ("process_memory", ct.c_size_t),
        ("job_memory", ct.c_size_t),
        ("peak_process", ct.c_size_t),
        ("peak_job", ct.c_size_t),
    ]


def bind_worker():
    """Bind before launching Playwright. The worker owns the only job handle."""
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateJobObjectW
    create.restype = HANDLE
    create.argtypes = [ct.c_void_p, ct.c_wchar_p]
    configure = kernel.SetInformationJobObject
    configure.restype = BOOL
    configure.argtypes = [HANDLE, ct.c_int, ct.POINTER(_Extended), DWORD]
    assign = kernel.AssignProcessToJobObject
    assign.restype = BOOL
    assign.argtypes = [HANDLE, HANDLE]
    kernel.CloseHandle.argtypes = [HANDLE]

    job = create(None, None)
    if not job:
        raise ct.WinError(ct.get_last_error())
    limits = _Extended()
    # ACTIVE_PROCESS | JOB_MEMORY | KILL_ON_JOB_CLOSE. Do not allow breakaway.
    limits.basic.flags = 0x08 | 0x200 | 0x2000
    limits.basic.processes = 48
    limits.job_memory = 1536 * 1024**2
    if not configure(job, 9, ct.byref(limits), ct.sizeof(limits)) or not assign(job, HANDLE(-1)):
        code = ct.get_last_error()
        kernel.CloseHandle(job)
        raise ct.WinError(code)
    # Not inheritable. The OS closes it even when the supervisor kills this worker.
    return job
