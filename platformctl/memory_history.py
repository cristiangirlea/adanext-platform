"""Bounded local Windows memory observations. No background collector or file management."""
from collections import defaultdict
import ctypes as c
from ctypes import wintypes as w
from datetime import datetime, timezone
import json
import os
import sys
import time

from . import diagnose
from .common import Invalid


class Performance(c.Structure):
    """PERFORMANCE_INFORMATION in Windows SDK order. Memory counters are in pages."""
    _fields_ = [("cb", w.DWORD)] + [
        (name, c.c_size_t) for name in (
            "commit", "limit", "peak", "physical", "available", "cache",
            "kernel", "paged", "nonpaged", "page_size")
    ] + [(name, w.DWORD) for name in ("handles", "processes", "threads")]


def system_memory():
    if os.name != "nt":
        raise Invalid("memory-history requires Windows")
    info = Performance()
    info.cb = c.sizeof(info)
    try:
        read = c.WinDLL("kernel32").K32GetPerformanceInfo
        read.argtypes = [c.POINTER(Performance), w.DWORD]
        read.restype = w.BOOL
        if read(c.byref(info), info.cb) and info.page_size and info.physical and info.limit:
            return {key + "_mib": round(getattr(info, key) * info.page_size / diagnose.MIB, 3)
                    for key in ("commit", "limit", "peak", "physical", "available", "paged", "nonpaged")}
    except (AttributeError, OSError):
        pass
    raise Invalid("memory-history could not read Windows memory counters")


def sample(index):
    start = datetime.now(timezone.utc).isoformat()
    system = system_memory()
    rows = diagnose.snapshot()
    mcp = diagnose.report(rows, observer=os.getpid())
    buckets = defaultdict(list)
    for row in rows:
        buckets[row.category].append(row)
    categories = {}
    for category, items in buckets.items():
        known = [p for p in items if p.private is not None and p.working is not None and p.start]
        counters = diagnose.measured(known)
        if not known:
            counters.update(private_mib=None, working_mib=None)
        categories[category] = dict(missing=len(items) - len(known), **counters)
    return dict(schema=1, sample=index, utc=start, system=system,
                mcp=dict(partial=mcp["partial"], **mcp["totals"]), categories=categories)


def command(args):
    if not 1 <= args.samples <= 1440 or not 5 <= args.interval <= 60:
        raise Invalid("memory-history needs 1 to 1440 samples and an interval of 5 to 60 seconds")
    try:
        for index in range(1, args.samples + 1):
            if index > 1:
                time.sleep(args.interval)
            record = json.dumps(sample(index), sort_keys=True)
            try:
                print(record, flush=True)
            except OSError:
                # A failed buffered flush would otherwise be retried at interpreter exit.
                if sys.stdout is sys.__stdout__:
                    try:
                        sys.stdout.close()
                    except OSError:
                        pass
                raise Invalid("memory-history could not write the sample") from None
    except KeyboardInterrupt:
        return 130
    return 0
