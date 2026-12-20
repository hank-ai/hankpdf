#!/usr/bin/env python3
"""Run a command with a ceiling on the memory of its whole process tree.

Usage::

    python scripts/run_capped.py --max-gb 8 -- uv run python scripts/bench_corpus.py ...

The command runs in its own session. This script adds up the memory
footprint of every process in that session once at the start and then once
each interval (1 s by default). When the sum passes the ceiling, it sends
SIGKILL to each of those processes (and to nothing else), checks that each
one is gone, prints one ``CAPPED`` line and exits 137. The line names each
pid that is still alive. Otherwise it exits with the command's own exit code
and prints the peak.

The peak is a sample, so a short spike between two samples does not show.
The script also reads the largest resident size of a reaped child
(``RUSAGE_CHILDREN``) and prints the larger of the two values.

When this script gets SIGTERM or SIGHUP (a job runner timeout, a closed
terminal, ``timeout(1)``), it sends SIGTERM to each process of the session,
then SIGKILL to each one that is still alive, and exits with 128 plus the
signal number. The command never runs on without a ceiling.

"Footprint" on macOS is the kernel's physical footprint: resident plus
compressed plus swapped memory. Resident size alone falls when the system
starts to compress and swap, so it hides exactly the growth that matters.
On other systems the unique set size is used (resident size if that is not
available).
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import ctypes.util
import os
import resource
import signal
import subprocess
import sys
import time

import psutil

_GIB = 1024**3
_MIB = 1024**2
_EXIT_CAPPED = 137
# A signal that stops this script also stops the command (exit 128 + signal).
_STOP_SIGNALS = (signal.SIGTERM, signal.SIGHUP)
_TERM_GRACE_S = 2.0  # time between SIGTERM and SIGKILL
_KILL_WAIT_S = 2.0  # time for SIGKILL to take effect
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
    return ctypes.CDLL(name) if name else None


_LIBPROC = _load_libproc()


def footprint_bytes(pid: int) -> int:
    """Return the memory footprint of one process, or 0 when it is gone."""
    if _LIBPROC is not None:
        buf = (ctypes.c_uint64 * _RUSAGE_WORDS)()
        if _LIBPROC.proc_pid_rusage(pid, _RUSAGE_INFO_V2, ctypes.byref(buf)) == 0:
            return int(buf[_PHYS_FOOTPRINT_INDEX])
    try:
        proc = psutil.Process(pid)
        try:
            return int(proc.memory_full_info().uss)
        except (psutil.AccessDenied, AttributeError):
            return int(proc.memory_info().rss)
    except psutil.Error:
        return 0


def session_pids(leader_pid: int) -> list[int]:
    """Return the processes in the session that ``leader_pid`` leads, and its descendants."""
    pids = {leader_pid}
    with contextlib.suppress(psutil.Error):
        pids.update(p.pid for p in psutil.Process(leader_pid).children(recursive=True))
    for proc in psutil.process_iter(["pid"]):
        with contextlib.suppress(OSError):
            if os.getsid(proc.info["pid"]) == leader_pid:
                pids.add(proc.info["pid"])
    return sorted(pids)


def tree_footprint_bytes(leader_pid: int) -> int:
    return sum(footprint_bytes(pid) for pid in session_pids(leader_pid))


def children_max_rss_bytes() -> int:
    """Return the largest resident size of a reaped child, in bytes.

    ``ru_maxrss`` is in bytes on macOS and in kilobytes on Linux and the BSDs.
    """
    maxrss = int(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss)
    return maxrss if sys.platform == "darwin" else maxrss * 1024


def _is_gone(proc: psutil.Process) -> bool:
    try:
        return not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE
    except psutil.Error:
        return True


def _signal_all(procs: list[psutil.Process], sig: int) -> None:
    for proc in procs:
        # send_signal checks the creation time, so a reused pid gets no signal.
        with contextlib.suppress(psutil.Error):
            proc.send_signal(sig)


def _wait_all(procs: list[psutil.Process], timeout_s: float) -> list[psutil.Process]:
    """Wait until each process is gone or the time ends. Return the processes that live."""
    end = time.monotonic() + timeout_s
    alive = list(procs)
    while True:
        alive = [proc for proc in alive if not _is_gone(proc)]
        if not alive or time.monotonic() >= end:
            return alive
        time.sleep(0.02)


def kill_pids(pids: list[int], *, first: int, grace_s: float) -> list[int]:
    """Send ``first`` to each pid, then SIGKILL once to each that lives. Return the survivors."""
    procs: list[psutil.Process] = []
    for pid in pids:
        with contextlib.suppress(psutil.Error):
            procs.append(psutil.Process(pid))
    _signal_all(procs, first)
    alive = _wait_all(procs, grace_s)
    if alive:
        _signal_all(alive, signal.SIGKILL)
        alive = _wait_all(alive, _KILL_WAIT_S)
    return sorted(proc.pid for proc in alive)


def kill_report(survivors: list[int]) -> str:
    if survivors:
        return "pids still alive after SIGKILL: " + " ".join(str(pid) for pid in survivors)
    return "the command and its children were killed"


def _kill_session(child: subprocess.Popen[bytes], *, first: int, grace_s: float) -> list[int]:
    """Kill every process that the ceiling measures. Return the pids that survive."""
    # Take the set before the first signal: a descendant that leaves the
    # session's tree when its parent dies is still in this list.
    pids = session_pids(child.pid)
    with contextlib.suppress(OSError):
        os.killpg(child.pid, first)
    survivors = kill_pids(pids, first=first, grace_s=grace_s)
    # A process that started during the kill: one more pass, then reap the leader.
    late = [pid for pid in session_pids(child.pid) if pid not in pids]
    survivors += kill_pids(late, first=signal.SIGKILL, grace_s=_KILL_WAIT_S)
    with contextlib.suppress(subprocess.TimeoutExpired):
        child.wait(timeout=_KILL_WAIT_S)
    return sorted(set(survivors))


class _Stop(Exception):  # noqa: N818 - a signal, not an error
    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


def _peak_line(peak: int, interval_s: float) -> str:
    rate = "1 Hz sample" if interval_s == 1.0 else f"sample every {interval_s:g} s"
    return (
        f"run_capped: peak footprint {peak / _GIB:.2f} GiB ({peak / _MIB:.1f} MiB; "
        f"{rate}, or the largest resident size of a reaped child if that is larger)"
    )


class _SignalGuard:
    """Turn SIGTERM and SIGHUP into ``_Stop`` while the command runs."""

    def __init__(self) -> None:
        self.pending: list[int] = []
        self.armed = False

    def handle(self, signum: int, _frame: object) -> None:
        self.pending.append(signum)
        if self.armed:
            raise _Stop(signum)

    def arm(self) -> None:
        """Start to raise. A signal that came before this call raises now."""
        self.armed = True
        if self.pending:
            raise _Stop(self.pending[0])


def _warn_if_left(leader_pid: int) -> None:
    left = [pid for pid in session_pids(leader_pid) if pid != leader_pid]
    if left:
        print(
            "run_capped: WARNING: the command exited, but these pids of its session "
            "still run without a ceiling: " + " ".join(str(pid) for pid in left),
            file=sys.stderr,
        )


def _watch(
    child: subprocess.Popen[bytes], guard: _SignalGuard, *, max_bytes: int, interval_s: float
) -> int:
    # One sample at the start: a short command ends before the first interval.
    peak = tree_footprint_bytes(child.pid)
    while True:
        try:
            code = child.wait(timeout=interval_s)
        except subprocess.TimeoutExpired:
            code = None
        total = tree_footprint_bytes(child.pid)
        peak = max(peak, total)
        if code is not None:
            peak = max(peak, children_max_rss_bytes())
            print(_peak_line(peak, interval_s), file=sys.stderr)
            _warn_if_left(child.pid)
            return code
        if total > max_bytes:
            guard.armed = False
            survivors = _kill_session(child, first=signal.SIGKILL, grace_s=_KILL_WAIT_S)
            print(
                f"CAPPED: footprint {total / _GIB:.2f} GiB passed the ceiling of "
                f"{max_bytes / _GIB:.2f} GiB; {kill_report(survivors)}",
                file=sys.stderr,
            )
            return _EXIT_CAPPED


def run(command: list[str], *, max_bytes: int, interval_s: float) -> int:
    guard = _SignalGuard()
    previous = {sig: signal.signal(sig, guard.handle) for sig in _STOP_SIGNALS}
    try:
        child = subprocess.Popen(command, start_new_session=True)
        try:
            guard.arm()
            return _watch(child, guard, max_bytes=max_bytes, interval_s=interval_s)
        except _Stop as stop:
            guard.armed = False
            survivors = _kill_session(child, first=signal.SIGTERM, grace_s=_TERM_GRACE_S)
            print(
                f"run_capped: got {signal.Signals(stop.signum).name}; {kill_report(survivors)}",
                file=sys.stderr,
            )
            return 128 + stop.signum
        except KeyboardInterrupt:
            guard.armed = False
            _kill_session(child, first=signal.SIGTERM, grace_s=_TERM_GRACE_S)
            raise
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--max-gb", type=float, required=True, help="ceiling in GiB")
    parser.add_argument("--interval", type=float, default=1.0, help="seconds between checks")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="-- command and its arguments")
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("give a command after --")
    if args.max_gb <= 0 or args.interval <= 0:
        parser.error("--max-gb and --interval must be above zero")
    return run(command, max_bytes=int(args.max_gb * _GIB), interval_s=args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
