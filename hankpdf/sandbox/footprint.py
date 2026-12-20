"""Read the memory that a process costs the host, for the RSS watchdog.

On macOS the kernel refuses ``RLIMIT_AS``, so the parent-side watchdog is
the cap there. Resident size alone is the wrong measure on macOS: when the
system starts to compress and swap, the resident size of a growing process
falls while the memory it costs the host keeps growing. Measured
2026-11-12 on a 697 Mpx page: the worker read about 2.0 GB resident while
its process tree passed 4.2 GiB of footprint. The kernel's physical
footprint (``ri_phys_footprint``: resident plus compressed plus swapped)
counts what the host pays. ``scripts/run_capped.py`` reads the same field.

On other systems the resident size is returned: Linux has the kernel cap
(``RLIMIT_AS``) and Windows the Job Object, and the watchdog there is a
backstop only.
"""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.util
import sys

import psutil

# rusage_info_v2: a 16-byte uuid, then uint64 fields. ri_phys_footprint is
# the eighth field after the uuid (user_time, system_time, pkg_idle_wkups,
# interrupt_wkups, pageins, wired_size, resident_size, phys_footprint).
_RUSAGE_INFO_V2 = 2
_PHYS_FOOTPRINT_INDEX = 2 + 7
_RUSAGE_WORDS = 64  # larger than every rusage_info version


def _load_libproc() -> ctypes.CDLL | None:
    if sys.platform != "darwin":
        return None
    name = ctypes.util.find_library("proc")
    if not name:
        return None
    with contextlib.suppress(OSError):
        return ctypes.CDLL(name)
    return None


_LIBPROC = _load_libproc()


def footprint_bytes(pid: int) -> int:
    """Return the physical footprint of ``pid`` on macOS, else its resident size.

    0 when the process is gone or cannot be read.
    """
    if _LIBPROC is not None:
        buf = (ctypes.c_uint64 * _RUSAGE_WORDS)()
        if _LIBPROC.proc_pid_rusage(pid, _RUSAGE_INFO_V2, ctypes.byref(buf)) == 0:
            return int(buf[_PHYS_FOOTPRINT_INDEX])
    try:
        return int(psutil.Process(pid).memory_info().rss)
    except psutil.Error:
        return 0
