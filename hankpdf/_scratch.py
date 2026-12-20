"""Scratch directories for the encoder children, and the sweep of stale ones.

The JBIG2 and mozjpeg wrappers write a page raster (``mask.png``,
``in.pgm``/``in.ppm``) to disk for their child program. These are pixels of
a medical or legal page. The wrappers remove the directory on the normal,
error and timeout paths, but not after a SIGKILL of the worker or of the
parent. So:

* :func:`scratch_dir` makes every such directory the same way: the name
  ``hankpdf-tmp-<pid>-<random>`` in the temporary directory, mode 0700,
  and a marker file ``.hankpdf-owner`` that records the PID and stays
  locked while the owner uses the directory.
* :func:`make_marked_dir` makes the directory of one ``compress()`` run the
  same way; the workers put their scratch directories inside it.
* :func:`sweep_stale_scratch_dirs` runs once per ``compress()`` run, in the
  parent, before the page jobs start. It removes a directory only when ALL
  of these hold: the name matches; it is a real directory (not a symlink);
  its owner is the current user; the marker exists, is a regular file and
  parses; the owner has released its lock (or the PID in a legacy
  marker is gone); and the directory is older than :data:`STALE_AFTER_SECONDS`. It never follows a
  symlink, never removes anything else, and never raises.

On Windows the sweep removes nothing: the owner check needs the security
descriptor, which the standard library does not read. The temporary
directory on Windows is per user (``%LOCALAPPDATA%\\Temp``).
"""

from __future__ import annotations

import contextlib
import errno
import json
import logging
import os
import re
import shutil
import stat
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Final

import psutil

if sys.platform != "win32":
    import fcntl

_log = logging.getLogger(__name__)

SCRATCH_PREFIX: Final = "hankpdf-tmp-"
MARKER_NAME: Final = ".hankpdf-owner"
#: A directory younger than this is never removed: a live run can still use it.
STALE_AFTER_SECONDS: Final = 600
#: ``tempfile.mkdtemp`` adds 8 characters of this set after the prefix.
NAME_RE: Final = re.compile(r"\Ahankpdf-tmp-([1-9][0-9]{0,9})-[a-z0-9_]{8}\Z")
# Descriptors of the owner markers locked by this process, until directory removal.
_owner_locks: dict[str, int] = {}
#: A marker is a few dozen bytes; a larger file is not a marker.
_MARKER_MAX_BYTES: Final = 4096
_LOCKED_MARKER_VERSION: Final = 2


def _close_inherited_locks() -> None:
    """A forked child must not keep its parent's scratch directory alive."""
    for fd in _owner_locks.values():
        os.close(fd)
    _owner_locks.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_close_inherited_locks)


def _write_marker(directory: str) -> None:
    pid = os.getpid()
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(Path(directory) / MARKER_NAME), flags, 0o600)
    try:
        locked = False
        if sys.platform != "win32":
            # Lock before publishing the marker. The kernel releases the lock
            # when the owner dies, regardless of PID reuse or wall-clock steps.
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno not in (errno.ENOLCK, errno.EOPNOTSUPP, errno.ENOSYS):
                    raise
            else:
                locked = True
        # On filesystems without advisory locks keep the legacy marker. Its
        # cleanup waits until the recorded PID no longer exists.
        marker = (
            {"pid": pid, "version": _LOCKED_MARKER_VERSION}
            if locked
            else {"pid": pid, "create_time": psutil.Process(pid).create_time()}
        )
        os.write(fd, json.dumps(marker).encode())
        if locked:
            _owner_locks[directory] = fd
            fd = -1
    finally:
        if fd >= 0:
            os.close(fd)


def remove_marked_dir(directory: str) -> None:
    """Remove an owned directory and release its POSIX marker lock."""
    try:
        shutil.rmtree(directory, ignore_errors=True)
    finally:
        fd = _owner_locks.pop(directory, None)
        if fd is not None:
            os.close(fd)


def make_marked_dir() -> str:
    """Make a marked directory (mode 0700) and return its path. The caller removes it.

    The directory is in :func:`tempfile.gettempdir` (``tempfile.tempdir``
    when a caller sets it). Its name and its marker file are the ones that
    :func:`sweep_stale_scratch_dirs` reads, so when the process that made
    it dies without removing it, a later run removes it. The directory of
    one run of ``compress()`` (which holds the scratch directories of its
    workers) is made with this function.
    """
    path = tempfile.mkdtemp(prefix=f"{SCRATCH_PREFIX}{os.getpid()}-")
    try:
        _write_marker(path)
    except BaseException:
        remove_marked_dir(path)
        raise
    return path


@contextlib.contextmanager
def scratch_dir() -> Iterator[str]:
    """Make a marked scratch directory (mode 0700); remove it on exit."""
    path = make_marked_dir()
    try:
        yield path
    finally:
        remove_marked_dir(path)


def _current_uid() -> int:
    return os.geteuid()


def _owner_gone(directory: str, name_pid: int) -> bool:
    """A valid marker with no live owner. The caller already verified the directory."""
    marker = str(Path(directory) / MARKER_NAME)
    fd = os.open(marker, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MARKER_MAX_BYTES:
            return False
        data = json.loads(os.read(fd, _MARKER_MAX_BYTES + 1))
        if (
            not isinstance(data, dict)
            or type(data.get("pid")) is not int
            or data["pid"] != name_pid
        ):
            return False
        if data.get("version") == _LOCKED_MARKER_VERSION:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True
        # Legacy marker. Different processes may have observed different
        # wall clocks, so keep it while any process has the recorded PID.
        created = data.get("create_time")
        return (
            "version" not in data
            and type(created) in (float, int)
            and not psutil.pid_exists(name_pid)
        )
    finally:
        os.close(fd)


def _is_stale(path: str, name_pid: int, now: float, min_age: float) -> bool:
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode):  # a symlink or a file: never
        return False
    if st.st_uid != _current_uid():
        return False
    if now - st.st_mtime < min_age:
        return False
    return _owner_gone(path, name_pid)


def sweep_stale_scratch_dirs(
    *, tmpdir: str | None = None, min_age_seconds: float = STALE_AFTER_SECONDS
) -> int:
    """Remove the scratch directories of dead runs. Return how many were removed.

    See the module docstring for the rules. ``tmpdir`` defaults to
    :func:`tempfile.gettempdir`. Never raises.
    """
    if sys.platform == "win32":
        return 0
    removed = 0
    try:
        base = tmpdir if tmpdir is not None else tempfile.gettempdir()
        now = time.time()
        with os.scandir(base) as entries:
            candidates = [(e.path, e.name) for e in entries]
        for path, name in candidates:
            match = NAME_RE.match(name)
            if match is None:
                continue
            try:
                if not _is_stale(path, int(match.group(1)), now, min_age_seconds):
                    continue
                # rmtree refuses a symlink and, where the platform allows it,
                # works through directory descriptors, so it does not follow a
                # symlink that replaces the directory during the removal.
                shutil.rmtree(path)
                removed += 1
            except Exception:  # noqa: BLE001 - one bad entry never stops the run
                _log.debug("scratch sweep: kept one entry", exc_info=True)
    except Exception:  # noqa: BLE001 - the sweep never raises into the run
        _log.debug("scratch sweep: stopped", exc_info=True)
    return removed


__all__ = [
    "MARKER_NAME",
    "NAME_RE",
    "SCRATCH_PREFIX",
    "STALE_AFTER_SECONDS",
    "make_marked_dir",
    "remove_marked_dir",
    "scratch_dir",
    "sweep_stale_scratch_dirs",
]
