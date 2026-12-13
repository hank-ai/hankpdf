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
failure the ``.partial`` sibling is removed and an :class:`OSError` is
raised; the final name is never touched, so a previous complete file at
that name survives.
"""

from __future__ import annotations

import contextlib
import errno
import os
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


def _write_partial_posix(tmp: Path, data: bytes) -> None:
    """Write every byte of ``data`` to ``tmp``, fsync it and check its size.

    ``O_NOFOLLOW`` refuses a pre-placed symlink at the partial path
    (defends a tenant-shared output dir against a swap attack).
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
    fd = os.open(str(tmp), flags, 0o644)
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


def _write_partial_windows(tmp: Path, data: bytes) -> None:
    """Handle-based write with the same guarantees as the POSIX branch.

    Windows has no ``O_NOFOLLOW`` equivalent without ctypes. A buffered
    file object writes every byte or raises; flush + fsync then push it to
    disk, and the size check proves the result.
    """
    with tmp.open("wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
        _check_size(fh.fileno(), tmp, len(data))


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


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` atomically and completely.

    Writes to ``path.with_suffix(path.suffix + PARTIAL_SUFFIX)`` first in a
    loop until every byte is written, fsyncs it, and compares the size on
    disk with ``len(data)``. Only then does it :meth:`Path.replace` into
    ``path``. After the rename, POSIX fsyncs the directory (best effort).

    On any failure the partial file is removed and an :class:`OSError`
    that names the cause is raised. The final name is never renamed over,
    so the caller can rely on: ``path`` either holds all of ``data`` or is
    unchanged.

    Caller must ensure ``path.parent`` exists. Kept as a private helper
    (underscore prefix) because the surface is tiny and should stay
    internal; the name is load-bearing for tests that assert we use it.
    """
    tmp = path.with_suffix(path.suffix + PARTIAL_SUFFIX)
    try:
        if _IS_WINDOWS:
            _write_partial_windows(tmp, data)
        else:
            _write_partial_posix(tmp, data)
        tmp.replace(path)
    except BaseException:
        # Never leave a truncated sibling behind. ``missing_ok`` covers an
        # O_NOFOLLOW refusal (the symlink is not ours to remove: unlink on
        # a symlink removes the link, not the target, which is safe) and a
        # failure before the file was created.
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise
    if not _IS_WINDOWS:
        _fsync_dir(path.parent)
