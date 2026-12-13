"""Find the external programs of HankPDF, and the environment that they get.

HankPDF runs four external programs: ``tesseract``, ``qpdf`` (version
probes only), ``jbig2`` (jbig2enc) and the optional ``cjpeg`` of mozjpeg.
Every module finds them with :func:`find_binary` and runs them by the
absolute path that it returns. ``tests/unit/test_binary_resolver_pin.py``
enforces this.

Why not :func:`shutil.which`
----------------------------
A user can run ``hankpdf`` in a folder of files that another person
supplied (an unpacked archive with ``scan.pdf`` and ``jbig2.exe``). A
program search that looks in the current directory runs that file as the
user.

* On Windows, ``shutil.which`` puts the current directory first in the
  search, also when the caller gives ``path=`` (CPython 3.12,
  ``_win_path_needs_curdir``). It also accepts every extension in
  ``PATHEXT``, so a ``cjpeg.bat`` or ``cjpeg.cmd`` counts.
* On every system, an empty or relative entry in ``PATH`` (``::``, ``.``,
  ``bin``) means a directory relative to the current directory.

The search rules
----------------
* Only absolute directories of ``PATH`` are searched, in their order. An
  empty or relative entry is skipped. The current directory is never
  searched.
* On Windows, an absolute directory has a drive and a root (``C:\\x``) or
  is a UNC path (``\\\\server\\share\\x``). ``\\x`` (relative to the
  current drive) and ``C:x`` (relative to the current directory of drive
  C) are skipped. Only ``<name>.exe`` is accepted.
* On other systems, ``<name>`` must be a regular file with execute
  permission.
* The name may not hold a directory part.
* The result is an absolute path or None. It is cached for the process.

The child environment
---------------------
:func:`child_env` returns the environment for a child: ``PATH`` (the
absolute directories only), the temporary-directory, locale and dynamic
loader variables, ``SYSTEMROOT`` on Windows, and the extra names that the caller gives. The
rest of the parent environment (``HANKPDF_PASSWORD`` too) does not reach
the child.
"""

from __future__ import annotations

import ntpath
import os
import stat
import sys
from functools import cache
from pathlib import Path
from typing import Final

#: The variables of the parent that every child gets as they are (when
#: they are set): the temporary directory and the locale.
CHILD_ENV_NAMES: Final[tuple[str, ...]] = ("TMPDIR", "TMP", "TEMP", "LANG", "LC_ALL")
#: The dynamic loader paths. A tesseract or jbig2 built in a private prefix
#: does not start without its library path (LD_LIBRARY_PATH on Linux;
#: DYLD_LIBRARY_PATH and DYLD_FALLBACK_LIBRARY_PATH on macOS). They pass
#: cleaned like PATH: an empty or relative entry is the current directory
#: to the loader, so a library in a folder of untrusted files would load
#: into the child. Only absolute directories pass; with none left, the
#: variable is left out.
CHILD_LOADER_NAMES: Final[tuple[str, ...]] = (
    "LD_LIBRARY_PATH",
    "DYLD_LIBRARY_PATH",
    "DYLD_FALLBACK_LIBRARY_PATH",
)
#: The variables that a Windows program needs to start.
_WINDOWS_ENV_NAMES: Final[tuple[str, ...]] = ("SYSTEMROOT",)


def _is_windows() -> bool:
    return sys.platform == "win32"


def _windows_absolute_rule(entry: str) -> bool:
    """Return True for a Windows directory that does not depend on a current directory.

    >>> _windows_absolute_rule("C:\\\\Tools"), _windows_absolute_rule("\\\\Tools")
    (True, False)
    """
    drive, rest = ntpath.splitdrive(entry)
    return bool(drive) and rest[:1] in {"\\", "/"}


def _windows_absolute(entry: str) -> bool:
    return _windows_absolute_rule(entry)


def _absolute_entries(raw: str) -> list[str]:
    """Return the absolute directories of a search-path value, in order, without repeats.

    Empty and relative entries are dropped: to a program search and to the
    dynamic loader they mean the current directory. On Windows the
    separator is ``;`` and surrounding double quotes are removed.
    """
    windows = _is_windows()
    sep = ";" if windows else ":"
    out: list[str] = []
    seen: set[str] = set()
    for part in raw.split(sep):
        entry = part.strip().strip('"') if windows else part
        if not entry:
            continue
        absolute = _windows_absolute(entry) if windows else entry.startswith("/")
        if not absolute:
            continue
        key = entry.lower() if windows else entry
        if key in seen:
            continue
        seen.add(key)
        out.append(entry)
    return out


def search_dirs() -> list[str]:
    """Return the absolute directories of ``PATH``, in order, without repeats.

    Empty and relative entries are dropped. On Windows the separator is
    ``;`` and surrounding double quotes are removed.
    """
    return _absolute_entries(os.environ.get("PATH", ""))


def _usable(candidate: str, *, windows: bool) -> bool:
    try:
        st = Path(candidate).stat()
    except (OSError, ValueError):
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    return windows or os.access(candidate, os.X_OK)


def is_usable_file(candidate: str) -> bool:
    """Return True when ``candidate`` is an absolute path of a program that can run.

    For a fixed path (such as a Homebrew keg path) that a caller tries
    before the ``PATH`` search. The same rules as :func:`find_binary`.
    """
    windows = _is_windows()
    absolute = _windows_absolute(candidate) if windows else candidate.startswith("/")
    if not absolute:
        return False
    if windows and not candidate.lower().endswith(".exe"):
        return False
    return _usable(candidate, windows=windows)


@cache
def find_binary(name: str) -> str | None:
    """Return the absolute path of the program ``name``, or None. Cached for the process.

    See the module docstring for the rules. ``find_binary.cache_clear()``
    drops the cache (tests).
    """
    if not name or "/" in name or "\\" in name or name in {".", ".."}:
        return None
    windows = _is_windows()
    filename = f"{name}.exe" if windows else name
    for directory in search_dirs():
        candidate = str(Path(directory) / filename)
        if _usable(candidate, windows=windows):
            return candidate
    return None


def child_env(extra: tuple[str, ...] = ()) -> dict[str, str]:
    """Return the environment for a child program: a short allow-list only.

    ``PATH`` holds the absolute directories of the parent's ``PATH``.
    ``extra`` names more variables that the child needs (for example
    ``TESSDATA_PREFIX`` for tesseract).
    """
    windows = _is_windows()
    sep = ";" if windows else ":"
    env: dict[str, str] = {"PATH": sep.join(search_dirs())}
    names = CHILD_ENV_NAMES + (_WINDOWS_ENV_NAMES if windows else ()) + tuple(extra)
    for var in names:
        value = os.environ.get(var)
        if value is not None:
            env[var] = value
    for var in CHILD_LOADER_NAMES:
        dirs = _absolute_entries(os.environ.get(var, ""))
        if dirs:
            env[var] = sep.join(dirs)
    return env


__all__ = [
    "CHILD_ENV_NAMES",
    "CHILD_LOADER_NAMES",
    "child_env",
    "find_binary",
    "is_usable_file",
    "search_dirs",
]
