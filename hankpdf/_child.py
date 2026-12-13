"""Start an external program in its own process group, and stop all of it.

Every external program that hankpdf starts (tesseract, jbig2, cjpeg, and
the ``--version`` probes) starts through this module. On Linux and macOS
the child leads a new process group, so the group holds the child and
everything that the child starts. On a timeout, or on any other error
while the caller waits, the whole group is killed, not only the direct
child. In a page worker, which leads its own session, the child also
stays in that session: the end of a pool kills every process of the
session (:func:`kill_sessions`), also a child that started late or lost
its worker.

``subprocess.run(timeout=...)`` kills the direct child only. A program
that is a wrapper script then leaves its own children alive, with no
parent that knows them. Measured 2026-11-12: a ``cjpeg`` stand-in that is
a shell script running ``sleep 30`` left the ``sleep`` alive after the
0.5 s timeout, with parent pid 1.

Windows: the child gets a new process group and no console window, and
only the direct child is killed (the standard library has no kill of a
group there). The Windows rules were not run on Windows.

This module does not find programs and does not build their environment:
see :mod:`hankpdf._binaries` (``find_binary``, ``child_env``). The callers
pass an absolute path from the resolver as ``argv[0]``.
"""

from __future__ import annotations

import contextlib
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final

import psutil

_log = logging.getLogger(__name__)

#: Time for the killed process group to go away.
GROUP_EXIT_WAIT_SECONDS: Final = 5.0
_POLL_SECONDS: Final = 0.02


def start_options() -> dict[str, Any]:
    """Return the Popen options that give the child its own process group.

    Linux and macOS: the child leads a new process group in the session of
    the caller (``process_group=0``). A page worker leads its own session
    (:func:`lead_own_session`), so every program that a worker starts, and
    every program that such a program starts, stays a member of the
    worker's session for its whole life, also after the worker is gone
    and the program has a new parent. The end of a pool finds them by the
    session id (:func:`kill_sessions`). Before 2026-11-12 each child led a
    new session of its own, so a child that a worker started after the
    parent read the worker's descendants, or whose worker was killed from
    outside, had no link to the run any more.
    """
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
    return {"process_group": 0}


def lead_own_session() -> bool:
    """Make this process the leader of a new session; return False when the OS refuses.

    Only a page worker calls this (``hankpdf._init_worker``), before its
    first job. A process that already leads a process group cannot start
    a session (``EPERM``); a worker of the pool never does. Windows has no
    sessions: False.
    """
    if sys.platform == "win32":
        return False
    try:
        os.setsid()
    except OSError:
        return False
    return True


def _session_ids(leaders: Sequence[psutil.Process]) -> set[int]:
    """Return the session ids of ``leaders`` whose session can still have members.

    A session id is the pid of the process that started the session. The
    OS does not give that pid to a new process while a process of the
    session lives (Linux keeps the pid in use as a session id; macOS and
    the BSDs skip a pid that is in use as a process group or a session
    id when they fork). So when the leader handle no longer runs (psutil
    compares the pid and the start time) and its pid belongs to another
    process, the session is empty, and the pid is not used as a session
    id here.
    """
    sids: set[int] = set()
    for leader in leaders:
        try:
            if leader.is_running() or not psutil.pid_exists(leader.pid):
                sids.add(leader.pid)
        except psutil.Error:
            sids.add(leader.pid)
    return sids


def session_members(leaders: Sequence[psutil.Process]) -> list[psutil.Process]:
    """Return the live processes (not zombies) in the sessions that ``leaders`` lead.

    This process is never in the list. Each handle is made before its
    session is read again, so the handle names a member: a pid that the
    OS gives to another process meanwhile fails the identity check of
    psutil when it is killed. Windows: always empty.
    """
    if sys.platform == "win32":
        return []
    sids = _session_ids(leaders)
    if not sids:
        return []
    me = os.getpid()
    members: list[psutil.Process] = []
    for pid in psutil.pids():
        # getsid(0) is the session of the caller, not of pid 0 (macOS lists
        # the kernel as pid 0): never a member.
        if pid <= 0 or pid == me:
            continue
        try:
            if os.getsid(pid) not in sids:
                continue
            proc = psutil.Process(pid)
            if os.getsid(pid) not in sids or proc.status() == psutil.STATUS_ZOMBIE:
                continue
        except (OSError, psutil.Error):
            continue
        members.append(proc)
    return members


#: How long one pass of :func:`kill_sessions` waits for the processes it killed.
_PASS_WAIT_SECONDS: Final = 0.2


def kill_sessions(
    leaders: Sequence[psutil.Process], *, timeout: float = GROUP_EXIT_WAIT_SECONDS
) -> list[int]:
    """SIGKILL every process in the sessions that ``leaders`` lead, until a pass finds none.

    A member can start a program while a pass kills the session; the new
    program is a member too, so the next pass finds it. A killed process
    starts nothing more, so the passes end. Each kill goes through a
    psutil handle, which checks the pid and the start time, never through
    a bare pid. Returns the pids that are still alive at ``timeout`` (a
    process in an uninterruptible kernel wait); the list is empty when
    every session is empty.
    """
    end = time.monotonic() + timeout
    while True:
        members = session_members(leaders)
        if not members:
            return []
        for proc in members:
            with contextlib.suppress(psutil.Error, ValueError):
                proc.kill()
        left = end - time.monotonic()
        if left <= 0:
            return [p.pid for p in session_members(leaders)]
        psutil.wait_procs(members, timeout=min(_PASS_WAIT_SECONDS, left))


def kill_group(proc: subprocess.Popen[bytes], *, label: str = "child") -> None:
    """Kill ``proc`` and its process group, reap it, and wait until the group is empty.

    ``proc`` must come from ``Popen(..., **start_options())``: it leads its
    own session, so its pid is the group id. The kill goes out before the
    leader is reaped, so the group id cannot belong to a new process yet.
    ``label`` names the program in the log line (never a path or an
    argument).
    """
    if sys.platform == "win32":
        with contextlib.suppress(OSError):
            proc.kill()
        proc.wait()
        return
    pgid = proc.pid
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGKILL)
    proc.wait()
    end = time.monotonic() + GROUP_EXIT_WAIT_SECONDS
    while time.monotonic() < end:
        try:
            os.killpg(pgid, 0)
        except (ProcessLookupError, PermissionError):
            return
        time.sleep(_POLL_SECONDS)
    _log.warning("%s: a process of the killed group is still alive", label)


def _close_pipes(proc: subprocess.Popen[bytes]) -> None:
    for pipe in (proc.stdout, proc.stderr):
        if pipe is not None:
            with contextlib.suppress(OSError):
                pipe.close()


def _read_bounded(pipe: Any, cap: int, out: list[bytes], over: threading.Event) -> None:
    """Read at most ``cap + 1`` bytes of ``pipe`` into ``out``; set ``over`` past ``cap``."""
    chunks: list[bytes] = []
    got = 0
    with contextlib.suppress(OSError, ValueError):
        while got <= cap:
            chunk = pipe.read1(min(cap + 1 - got, 65536))
            if not chunk:
                break
            chunks.append(chunk)
            got += len(chunk)
    if got > cap:
        over.set()
    out.append(b"".join(chunks))


def _communicate_bounded(
    proc: subprocess.Popen[bytes], timeout: float, cap: int
) -> tuple[bytes, bytes]:
    """Return at most ``cap`` bytes of each output of ``proc``; kill its group past the cap.

    Two reader threads read each pipe up to ``cap + 1`` bytes. When one
    passes the cap, the group is killed at once: the program would block
    on a full pipe otherwise, and nothing past the cap is read into
    memory. Raises ``subprocess.TimeoutExpired`` at the timeout.
    """
    end = time.monotonic() + timeout
    over = threading.Event()
    results: dict[str, list[bytes]] = {"out": [], "err": []}
    readers = [
        threading.Thread(target=_read_bounded, args=(pipe, cap, results[name], over), daemon=True)
        for name, pipe in (("out", proc.stdout), ("err", proc.stderr))
    ]
    for reader in readers:
        reader.start()
    killed = False
    while any(r.is_alive() for r in readers):
        if over.is_set() and not killed:
            args = proc.args if isinstance(proc.args, list) else [proc.args]
            kill_group(proc, label=Path(str(args[0])).name)
            killed = True
        left = end - time.monotonic()
        if left <= 0:
            raise subprocess.TimeoutExpired(proc.args, timeout)
        over.wait(min(_POLL_SECONDS, left))
        for reader in readers:
            reader.join(0)
    stdout = results["out"][0] if results["out"] else b""
    stderr = results["err"][0] if results["err"] else b""
    if over.is_set() and not killed:
        args = proc.args if isinstance(proc.args, list) else [proc.args]
        kill_group(proc, label=Path(str(args[0])).name)
    else:
        proc.wait(max(0.0, end - time.monotonic()))
    return stdout[:cap], stderr[:cap]


def run_child(
    argv: Sequence[str],
    *,
    cwd: str | os.PathLike[str],
    timeout: float,
    env: Mapping[str, str],
    check: bool = False,
    max_output_bytes: int | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Run ``argv`` to its end and return its exit code, standard output and standard error.

    The result and the errors are those of ``subprocess.run(argv,
    capture_output=True, stdin=subprocess.DEVNULL, ...)``:
    ``subprocess.TimeoutExpired`` at the timeout,
    ``subprocess.CalledProcessError`` for a non-zero exit when ``check`` is
    True, ``OSError`` when the program does not start. The difference: the
    child starts in its own process group (:func:`start_options`), and on a
    timeout or any other error while this call waits, the whole group is
    killed (:func:`kill_group`) before the error goes on.

    After the kill the pipes are closed and not read again: a process that
    left the group could hold them open with no end.

    ``max_output_bytes`` bounds what is read of each output: at most that
    many bytes are kept, nothing past ``max_output_bytes + 1`` is read into
    memory, and a program that writes more is killed (its group). The
    exit code is then that of the killed program.
    """
    args = list(argv)
    proc = subprocess.Popen(  # noqa: S603 - the callers pass an absolute path, no shell
        args,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=dict(env),
        close_fds=True,
        **start_options(),
    )
    try:
        if max_output_bytes is None:
            stdout, stderr = proc.communicate(timeout=timeout)
        else:
            stdout, stderr = _communicate_bounded(proc, timeout, max_output_bytes)
    except BaseException:
        kill_group(proc, label=Path(args[0]).name)
        _close_pipes(proc)
        raise
    result = subprocess.CompletedProcess(args, proc.returncode, stdout, stderr)
    if check:
        result.check_returncode()
    return result


__all__ = [
    "GROUP_EXIT_WAIT_SECONDS",
    "kill_group",
    "kill_sessions",
    "lead_own_session",
    "run_child",
    "session_members",
    "start_options",
]
