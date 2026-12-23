from __future__ import annotations

import ctypes
from ctypes import wintypes as W
import os
from typing import Any


class _Memory(ctypes.Structure):
    _fields_ = [("cb", W.DWORD), ("PageFaultCount", W.DWORD)] + [
        (name, ctypes.c_size_t) for name in (
            "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
            "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage",
            "PagefileUsage", "PeakPagefileUsage", "PrivateUsage",
        )
    ]


def uptime_clocks() -> dict[str, int]:
    """Compare sleep-inclusive uptime with Windows working-state interrupt time."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetTickCount64.restype = ctypes.c_ulonglong
    awake = ctypes.c_ulonglong()
    kernel.QueryUnbiasedInterruptTime.argtypes = (ctypes.POINTER(ctypes.c_ulonglong),)
    if not kernel.QueryUnbiasedInterruptTime(ctypes.byref(awake)):
        raise OSError(ctypes.get_last_error(), "QueryUnbiasedInterruptTime")
    return {"uptime_ns": kernel.GetTickCount64() * 1_000_000, "awake_ns": awake.value * 100}


def process_sample(pid: int) -> dict[str, Any]:
    """Windows process CPU time and working set; no dependency on psutil."""
    if os.name != "nt":
        raise RuntimeError("This measured sampler is Windows-only")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = W.HANDLE
    kernel.OpenProcess.argtypes = (W.DWORD, W.BOOL, W.DWORD)
    kernel.CloseHandle.argtypes = (W.HANDLE,)
    handle = kernel.OpenProcess(0x0400 | 0x0010, False, pid)
    if not handle:
        return {"pid": pid, "error": f"OpenProcess:{ctypes.get_last_error()}"}
    try:
        created, exited, system, user = (W.FILETIME() for _ in range(4))
        kernel.GetProcessTimes.argtypes = (W.HANDLE,) + (ctypes.POINTER(W.FILETIME),) * 4
        if not kernel.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                      ctypes.byref(system), ctypes.byref(user)):
            raise OSError(ctypes.get_last_error(), "GetProcessTimes")
        memory = _Memory()
        memory.cb = ctypes.sizeof(memory)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        psapi.GetProcessMemoryInfo.argtypes = (W.HANDLE, ctypes.POINTER(_Memory), W.DWORD)
        if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(memory), memory.cb):
            raise OSError(ctypes.get_last_error(), "GetProcessMemoryInfo")
        def ticks(value: W.FILETIME) -> int:
            return (value.dwHighDateTime << 32) | value.dwLowDateTime
        return {"pid": pid, "created_filetime": ticks(created),
                "exit_filetime": ticks(exited),
                "cpu_ns": (ticks(system) + ticks(user)) * 100,
                "working_set_bytes": memory.WorkingSetSize,
                "peak_working_set_bytes": memory.PeakWorkingSetSize,
                "private_bytes": memory.PrivateUsage}
    finally:
        kernel.CloseHandle(handle)

