"""Private resident bytes for an observed Windows process, with PID lifetime validation."""
import ctypes as c
from ctypes import wintypes as w
import os

QUERY_LIMITED_INFORMATION = 0x1000


class Counters(c.Structure):
    """PROCESS_MEMORY_COUNTERS_EX2 in Windows SDK field order."""
    _fields_ = [("cb", w.DWORD), ("faults", w.DWORD)] + [
        (name, c.c_size_t) for name in (
            "peak_working", "working", "peak_paged", "paged", "peak_nonpaged",
            "nonpaged", "pagefile", "peak_pagefile", "private", "private_working")
    ] + [("shared_commit", c.c_uint64)]


def read_private(process, api):
    if not process.file_time or process.working is None:
        return None
    handle = api.OpenProcess(QUERY_LIMITED_INFORMATION, False, process.pid)
    if not handle:
        return None
    try:
        times = (c.c_uint64 * 4)()
        if not api.GetProcessTimes(handle, *(c.byref(times, i * 8) for i in range(4))):
            return None
        # CIM rounds the file time down to microseconds.
        if times[0] // 10 != process.file_time // 10:
            return None
        stats = Counters()
        stats.cb = c.sizeof(stats)
        # Older systems may fill only the shorter structure.
        sentinel = c.c_size_t(-1).value
        stats.private_working = sentinel
        if not api.K32GetProcessMemoryInfo(handle, c.byref(stats), c.sizeof(stats)):
            return None
        if (stats.cb != c.sizeof(stats) or stats.private_working == sentinel
                or stats.private_working > stats.working):
            return None
        return stats.private_working
    finally:
        api.CloseHandle(handle)


def reader():
    """Return a counter reader. No elevation or process memory read permission."""
    if os.name != "nt":
        return lambda process: None
    api = c.WinDLL("kernel32")
    api.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    api.OpenProcess.restype = w.HANDLE
    api.GetProcessTimes.argtypes = [w.HANDLE] + [c.c_void_p] * 4
    api.GetProcessTimes.restype = w.BOOL
    api.K32GetProcessMemoryInfo.argtypes = [w.HANDLE, c.POINTER(Counters), w.DWORD]
    api.K32GetProcessMemoryInfo.restype = w.BOOL
    api.CloseHandle.argtypes = [w.HANDLE]
    api.CloseHandle.restype = w.BOOL
    return lambda process: read_private(process, api)
