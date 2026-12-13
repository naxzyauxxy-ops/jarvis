"""Return freed memory to the OS (used after large transient allocations)."""

from __future__ import annotations

import ctypes
import gc
import sys


def trim() -> None:
    gc.collect()
    try:
        if sys.platform == "win32":
            kernel32 = ctypes.windll.kernel32
            psapi = ctypes.windll.psapi
            psapi.EmptyWorkingSet(kernel32.GetCurrentProcess())
        elif sys.platform.startswith("linux"):
            ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):
        pass


def set_low_priority(pid: int | None = None) -> None:
    try:
        import psutil

        p = psutil.Process(pid)
        if sys.platform == "win32":
            p.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
        else:
            p.nice(5)
    except Exception:  # noqa: BLE001
        pass
