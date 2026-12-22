"""Atomic filesystem write helper.

Partial writes through plain ``Path.write_bytes`` leave truncated files at
the final name if interrupted mid-write (SIGINT, disk full, permission
flip). Downstream automation that globs ``{base}_*.pdf`` or
``page_*.jpg`` then silently ingests a partial file; the stale-chunk
regex can't detect truncation within the current chunk index range
(reviewers C + D).

:func:`_atomic_write_bytes` writes to a sibling ``<path>.partial`` first,
proves the partial file holds every byte (write loop, fsync, size check),
then uses ``Path.replace()`` (POSIX ``rename(2)``, atomic on a
same-filesystem boundary) to swing the final name into place. On any
failure after creation the partial file is removed and an :class:`OSError` is
raised; the final name is never touched, so a previous complete file at
that name survives.
"""

from __future__ import annotations

import contextlib
import errno
import os
import signal
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

PARTIAL_SUFFIX = ".partial"

_IS_WINDOWS = os.name == "nt"


def _check_size(fd: int, tmp: Path, expected: int) -> None:
    """Raise OSError when the file behind ``fd`` is not ``expected`` bytes."""
    actual = os.fstat(fd).st_size
    if actual != expected:
        msg = f"atomic write size check failed: {actual} bytes on disk, {expected} expected"
        # errno + filename: callers that log can drop the path and keep the cause.
        raise OSError(errno.EIO, msg, str(tmp))


def _write_partial(fd: int, tmp: Path, data: bytes) -> None:
    """Write and check the file that this invocation created."""
    try:
        view = memoryview(data)
        written = 0
        total = len(data)
        while written < total:
            # os.write may return a short count (RLIMIT_FSIZE, a disk or a
            # quota that fills inside the call, a single write above ~2 GiB
            # on Linux). Keep writing; a call that makes no progress is a
            # hard failure rather than an endless loop.
            n = os.write(fd, view[written:])
            if n <= 0:
                msg = f"atomic write made no progress: wrote {written} of {total} bytes"
                raise OSError(errno.EIO, msg, str(tmp))
            written += n
        os.fsync(fd)
        _check_size(fd, tmp, total)
    finally:
        os.close(fd)


def _fsync_dir(directory: Path) -> None:
    """Persist a rename on POSIX. Best effort: a failure here is ignored.

    Some filesystems (and macOS for some mounts) refuse fsync on a
    directory fd; the file itself is already fsynced and renamed.
    """
    try:
        dfd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        with contextlib.suppress(OSError):
            os.fsync(dfd)
    finally:
        os.close(dfd)


@contextlib.contextmanager
def _record_publication() -> Iterator[None]:
    """Finish the rename and record its result before handling a terminal interrupt."""
    if (
        threading.current_thread() is not threading.main_thread()
        or signal.getsignal(signal.SIGINT) is not signal.default_int_handler
    ):
        yield
        return
    interrupted = False

    def defer(_signum: int, _frame: object) -> None:
        nonlocal interrupted
        interrupted = True

    previous = signal.signal(signal.SIGINT, defer)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)
        if interrupted:
            raise KeyboardInterrupt


def _atomic_write_bytes(
    path: Path, data: bytes, on_publish: Callable[[], object] | None = None
) -> None:
    """Write ``data`` to ``path`` atomically and completely.

    Writes to ``path.with_suffix(path.suffix + PARTIAL_SUFFIX)`` first in a
    loop until every byte is written, fsyncs it, and compares the size on
    disk with ``len(data)``. Only then does it :meth:`Path.replace` into
    ``path``. Record publication before the directory sync so a cancelled
    run can still warn about a complete file that lost password protection.

    The caller must create the output directory. If the partial file
    already exists, the write stops. A failure before the rename leaves
    the previous complete file intact.
    """
    tmp = path.with_suffix(path.suffix + PARTIAL_SUFFIX)
    # Open outside the cleanup block. A partial from another run belongs
    # to that run, including when it is a regular file.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp, flags, 0o644)
    published = False
    try:
        _write_partial(fd, tmp, data)
        with _record_publication() if on_publish is not None else contextlib.nullcontext():
            tmp.replace(path)
            published = True
            if on_publish is not None:
                on_publish()
    except BaseException:
        if not published:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
        raise
    if not _IS_WINDOWS:
        _fsync_dir(path.parent)
