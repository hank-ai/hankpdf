"""Tesseract: image -> word-level bounding boxes.

HankPDF starts the ``tesseract`` program itself, with no wrapper library.
One call of :func:`tesseract_word_boxes` does these steps:

1. It finds the program with :func:`hankpdf._binaries.find_binary` (an
   absolute path, never a file in the current directory). Once per process
   and per path, it reads ``tesseract --version`` and refuses a banner that
   it cannot read.
2. It makes a new scratch directory (:func:`hankpdf._scratch.scratch_dir`:
   mode 0700, with an owner marker) and writes the page raster there as
   ``input.png`` (mode 0600).
3. It runs this command, with no shell, in that directory::

       <tesseract> <dir>/input.png <dir>/out -l <language> -c tessedit_create_tsv=1 --psm 6

   The child gets: the scratch directory as its working directory, the
   null device as standard input and output, a file in the scratch
   directory as standard error, and the short environment of
   :func:`hankpdf._binaries.child_env` plus ``OMP_THREAD_LIMIT`` and
   ``OMP_NUM_THREADS``. ``TESSDATA_PREFIX`` passes only when it is an
   absolute path of an existing directory. On POSIX the child leads a new
   session; on Windows it gets a new process group and no window.
4. At the timeout it kills the process group of the child and raises
   :class:`OcrTimeoutError`. A non-zero exit raises a typed error that
   holds the exit code but no text from the child (see
   :func:`_exit_error`).
5. It reads ``<dir>/out.tsv`` (at most :data:`TSV_MAX_BYTES`) and parses it
   into :class:`WordBox` records. A byte of the text that is not UTF-8
   becomes U+FFFD and is counted (:class:`WordBoxes`); the run goes on.
   Then it removes the directory, also on every error path.

The command, the PNG input and the TSV parse give the same words as the
``pytesseract.image_to_data`` call that hankpdf used before 2026-11-12
(``tests/unit/engine/test_ocr_parity.py``).

Cross-host note: Tesseract's LSTM output is NOT bit-deterministic across
hosts (float32 BLAS ordering varies). Tests assert on content, not on exact
bounding-box pixel values. See ``docs/SPEC.md`` §12.
"""

from __future__ import annotations

import contextlib
import logging
import os
import signal
import stat
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Final

from PIL import Image

from hankpdf import _binaries
from hankpdf._binaries import child_env, find_binary
from hankpdf._child import kill_group, start_options
from hankpdf._environment import (
    _PROBE_STDOUT_CAP_BYTES,
    EnvFailure,
    _run_version,
    parse_tesseract_version,
)
from hankpdf._pillow_hardening import ensure_capped
from hankpdf._scratch import scratch_dir
from hankpdf.exceptions import CompressError, OcrTimeoutError
from hankpdf.exceptions import EnvironmentError as _EnvError

ensure_capped()

_log = logging.getLogger(__name__)

_BLOCK_OF_TEXT_PSM: Final = "6"  # assume a single uniform block of text
#: The variables that tesseract reads, on top of the child allow-list of
#: hankpdf._binaries.child_env. The OpenMP limits keep one tesseract on one
#: thread inside a page worker (the worker sets OMP_NUM_THREADS=1).
#: TESSDATA_PREFIX is added by _tesseract_env only when it is safe.
_TESSERACT_ENV: Final[tuple[str, ...]] = ("OMP_THREAD_LIMIT", "OMP_NUM_THREADS")

#: The largest TSV that a call reads. Measured 2026-11-12 with tesseract
#: 5.5.4 and ``--psm 6`` on generated full pages: a US Letter page at
#: 300 DPI filled with 6 pt text gives 165,094 bytes (3,688 rows); the same
#: page at 600 DPI gives 168,901 bytes; a page of random noise at 300 DPI
#: gives 179,166 bytes (4,309 rows), the largest. 16 MiB is about 94 times
#: that. A larger TSV is refused with a CompressError, not cut.
TSV_MAX_BYTES: Final = 16 * 1024 * 1024
#: The part of the child's standard error that is read to sort a failure.
#: The text itself never goes into a message or a log.
_STDERR_READ_BYTES: Final = 64 * 1024

_INPUT_NAME: Final = "input.png"
_OUTPUT_BASE: Final = "out"
_STDERR_NAME: Final = "stderr.log"
#: The TSV columns that the parse needs. ``text`` is the last column.
_TSV_COLUMNS: Final = ("left", "top", "width", "height", "conf", "text")
#: Bytes in standard error that tell that tesseract did not load its language data.
_LANGUAGE_DATA_MARKERS: Final = (
    b"Failed loading language",
    b"couldn't load any languages",
    b"Error opening data file",
)

_O_BINARY: Final = getattr(os, "O_BINARY", 0)
_O_NOFOLLOW: Final = getattr(os, "O_NOFOLLOW", 0)

# Default per-call timeout for Tesseract in seconds. Bounds a pathological
# Tesseract subprocess (wedged on a page that trips an LSTM edge case)
# from hanging the whole process indefinitely. Matches the upper end of
# CompressOptions.per_page_timeout_seconds (120s) — workers already cap
# at that number, so this is a belt-and-suspenders default for any
# direct caller that didn't thread the option through.
DEFAULT_OCR_TIMEOUT_SECONDS: float = 120.0


@dataclass(frozen=True)
class WordBox:
    """One word with its bounding box and confidence.

    The geometry/confidence fields are produced by both the OCR path
    (:func:`tesseract_word_boxes`) and the native-text path
    (:func:`hankpdf.engine.text_layer.extract_native_word_boxes`).

    The optional ``font_*``/``color``/``baseline_y`` fields carry the original
    glyph's style and are populated **only** by native-text extraction — a
    rasterized scan has no font metadata, so OCR always leaves them ``None``.
    They let a downstream consumer (e.g. a redactor drawing a replacement) match
    the original family, size, colour and baseline instead of guessing from the
    bounding box. Always read them defensively (``getattr``/``is not None``):
    older hankpdf builds, and any glyph pdfium can't describe, yield ``None``.
    """

    text: str
    x: int
    y: int
    width: int
    height: int
    confidence: float  # 0-100 per Tesseract's scale; -1 for skipped rows in TSV
    # --- Native-text style (None for OCR output / when pdfium can't supply it).
    font_name: str | None = None  # pdfium font face name, e.g. "Helvetica"
    font_flags: int | None = None  # PDF FontDescriptor flags (FixedPitch/Serif/Italic/...)
    font_size_pt: float | None = None  # nominal font size in points
    font_weight: int | None = None  # pdfium weight (400 normal, 700 bold); None if unknown
    color: tuple[int, int, int] | None = None  # text fill RGB, each 0-255
    baseline_y: float | None = None  # baseline, raster px, top-left origin (x/y's frame)


# -- Typed errors ------------------------------------------------------------


def _env_error(detail: str, *, reason: str) -> _EnvError:
    """Return the EnvironmentError for tesseract, with one EnvFailure record."""
    err = _EnvError(f"tesseract: {detail}")
    err.failures = (EnvFailure(component="tesseract", reason=reason, install_hint=None),)
    return err


def _missing_error() -> _EnvError:
    return _env_error(
        reason="missing",
        detail="the tesseract program is not in an absolute directory of PATH. "
        "Install Tesseract >= 5.0.0. Run `hankpdf --doctor`.",
    )


# -- The version check -----------------------------------------------------


def _probe_version(binary: str) -> str:
    """Return the version that ``<binary> --version`` prints, or raise EnvironmentError.

    The probe is the one of :mod:`hankpdf._environment` (a scratch
    directory as the working directory, the short environment, a timeout,
    bounded output), run on the path that the OCR call uses.
    """
    try:
        with scratch_dir() as workdir:
            output = _run_version(binary, "tesseract", workdir)
    except OSError as exc:
        msg = "the version check of the tesseract program did not start. Run `hankpdf --doctor`."
        raise _env_error(reason="probe-failed", detail=msg) from exc
    if output is None:
        msg = "the version check of the tesseract program did not finish. Run `hankpdf --doctor`."
        raise _env_error(reason="probe-failed", detail=msg)
    stdout_b, stderr_b = output
    raw = (stdout_b[:_PROBE_STDOUT_CAP_BYTES] or stderr_b[:_PROBE_STDOUT_CAP_BYTES]).decode(
        "utf-8", errors="replace"
    )
    version = parse_tesseract_version(raw)
    if version is None:
        msg = (
            "could not read the version of the tesseract program. "
            "Run `hankpdf --doctor`. Install a released tesseract build."
        )
        raise _env_error(reason="unparseable", detail=msg)
    return version


@cache
def _checked_version(binary: str) -> str:
    """Run :func:`_probe_version` once per process and per path. A failure is not cached."""
    return _probe_version(binary)


# -- The child environment ---------------------------------------------------


def _absolute_dir(value: str) -> bool:
    """Return True when ``value`` is an absolute path of an existing directory."""
    if not value:
        return False
    if _binaries._is_windows():  # noqa: SLF001 - one rule for the whole package
        absolute = _binaries._windows_absolute(value)  # noqa: SLF001
    else:
        absolute = value.startswith("/")
    return absolute and Path(value).is_dir()


@cache
def _log_dropped_tessdata_prefix() -> None:
    _log.warning(
        "TESSDATA_PREFIX is not an absolute path of an existing directory; "
        "tesseract does not get it and uses its built-in data directory"
    )


def _tesseract_env() -> dict[str, str]:
    """Return the environment for tesseract.

    It is made again at each call, so a variable that the worker sets
    later (OMP_NUM_THREADS) is in it. A relative ``TESSDATA_PREFIX`` would
    point tesseract at a directory relative to its working directory, so it
    does not pass; neither does one that does not exist.
    """
    env = child_env(extra=_TESSERACT_ENV)
    prefix = os.environ.get("TESSDATA_PREFIX")
    if prefix is not None:
        if _absolute_dir(prefix):
            env["TESSDATA_PREFIX"] = prefix
        else:
            _log_dropped_tessdata_prefix()
    return env


# -- Running the child -------------------------------------------------------


def _open_new(path: Path) -> int:
    """Open a new private file for writing (mode 0600; never an existing file or a symlink)."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_BINARY
    return os.open(path, flags, 0o600)


def _write_input(image: Image.Image, path: Path) -> None:
    """Write the page raster as PNG, as pytesseract did.

    An image with an alpha band is put on a white RGB background first.
    Every other mode is saved as it is.
    """
    if "A" in image.getbands():
        background = Image.new("RGB", image.size, (255, 255, 255))
        background.paste(image, (0, 0), image.getchannel("A"))
        image = background
    with os.fdopen(_open_new(path), "wb") as fh:
        image.save(fh, format="PNG")


def _read_head(path: Path, limit: int) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | _O_NOFOLLOW | _O_BINARY)
    except OSError:
        return b""
    with os.fdopen(fd, "rb") as fh:
        return fh.read(limit)


def _exit_error(returncode: int, stderr_path: Path, size: tuple[int, int]) -> CompressError:
    """Return the typed error for a non-zero exit of tesseract.

    The message holds the exit code (and the signal name for a negative
    code) and one fixed sentence. It holds no text from the child: the
    standard error of tesseract can name a path outside our scratch
    directory (``Error opening data file /usr/share/tessdata/...``), and
    nothing proves that it never holds page text. The standard error is
    read only to sort the failure.
    """
    code = f"exit code {returncode}"
    if returncode < 0:
        with contextlib.suppress(ValueError):
            code += f" (signal {signal.Signals(-returncode).name})"
    head = _read_head(stderr_path, _STDERR_READ_BYTES)
    if any(marker in head for marker in _LANGUAGE_DATA_MARKERS):
        detail = (
            f"tesseract failed with {code}: it could not load the language data. "
            "Check the OCR language option and the installed language files "
            "(`tesseract --list-langs`)."
        )
        return _env_error(reason="language-data", detail=detail)
    return CompressError(f"tesseract failed with {code} on a {size[0]}x{size[1]} image")


def _run(argv: list[str], workdir: Path, stderr_path: Path, timeout: float | None) -> int:
    """Run ``argv`` in ``workdir``; return its exit code. Kill the group on timeout."""
    with os.fdopen(_open_new(stderr_path), "wb") as err_fh:
        try:
            proc = subprocess.Popen(  # noqa: S603 - absolute path from the resolver, no shell
                argv,
                cwd=workdir,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=err_fh,
                env=_tesseract_env(),
                close_fds=True,
                **start_options(),
            )
        except OSError as exc:
            msg = f"the tesseract program did not start ({type(exc).__name__}). Run `hankpdf --doctor`."
            raise _env_error(reason="start-failed", detail=msg) from exc
    try:
        return proc.wait(timeout=timeout)
    except BaseException:
        kill_group(proc, label="tesseract")
        raise


# -- The TSV -----------------------------------------------------------------


def _tsv_error(detail: str) -> CompressError:
    return CompressError(f"tesseract wrote a TSV that does not parse: {detail}")


class WordBoxes(list[WordBox]):
    """The words of one OCR call: a list of :class:`WordBox`, plus a report.

    ``replaced_bytes`` is the number of bytes in the text cells of the TSV
    that were not valid UTF-8. Each invalid sequence is one U+FFFD in the
    word (as ``bytes.decode("utf-8", errors="replace")``). The list
    compares equal to a plain list with the same words.
    """

    replaced_bytes: int = 0


#: The page warning code for an OCR result with replaced bytes. The caller
#: reports it as ``page-<n>-ocr-text-invalid-utf8-replaced``
#: (:func:`ocr_warning_codes`, :func:`add_ocr_warnings`).
OCR_TEXT_BYTES_REPLACED: Final = "ocr-text-invalid-utf8-replaced"


def ocr_warning_codes(*results: Iterable[WordBox] | None) -> tuple[str, ...]:
    """Return the page warning codes for these OCR results (each code once).

    A result that is not a :class:`WordBoxes` (native text, None) adds no code.
    """
    if any(getattr(r, "replaced_bytes", 0) > 0 for r in results):
        return (OCR_TEXT_BYTES_REPLACED,)
    return ()


def add_ocr_warnings(
    warnings: list[str], page_number: int, *results: Iterable[WordBox] | None
) -> None:
    """Append ``page-<page_number>-<code>`` to ``warnings`` for each code that is not there yet."""
    for code in ocr_warning_codes(*results):
        warning = f"page-{page_number}-{code}"
        if warning not in warnings:
            warnings.append(warning)


def _strict_text(cell: bytes, column: str, row: int) -> str:
    """Decode a header or number cell. A cell that is not UTF-8 is a typed error."""
    try:
        return cell.decode("utf-8")
    except UnicodeDecodeError:
        msg = f"row {row}, column {column!r} is not UTF-8"
        raise _tsv_error(msg) from None


def _replaced_text(cell: bytes) -> tuple[str, int]:
    """Decode a text cell with U+FFFD for each invalid sequence; return the text and the bad bytes.

    The result is the one of ``cell.decode("utf-8", errors="replace")``.
    Each pass decodes up to the next error only, so the work is linear in
    the length of the cell.
    """
    view = memoryview(cell)
    parts: list[str] = []
    replaced = 0
    pos = 0
    while True:
        try:
            parts.append(str(view[pos:], "utf-8"))
        except UnicodeDecodeError as exc:
            parts.append(str(view[pos : pos + exc.start], "utf-8"))
            parts.append("\ufffd")
            replaced += exc.end - exc.start
            pos += exc.end
        else:
            return "".join(parts), replaced


def _tsv_int(cell: bytes, column: str, row: int) -> int:
    """``int(float(cell))``, as pytesseract converts a number cell."""
    text = _strict_text(cell, column, row)
    try:
        return int(float(text))
    except (ValueError, OverflowError):
        msg = f"row {row}, column {column!r} is not a number"
        raise _tsv_error(msg) from None


def parse_tsv_words(lines: Iterable[bytes]) -> WordBoxes:
    """Parse the TSV of ``tesseract ... -c tessedit_create_tsv=1`` into WordBox records.

    ``lines`` are the raw lines of the file. The result is the one of
    ``pytesseract.image_to_data(..., output_type=Output.DICT)`` plus the
    old hankpdf WordBox loop:

    * The first line is the header. ``text`` is its last column; the other
      columns are found by name.
    * A row gives a WordBox only when its text has a character that is not
      white space. The text is kept as it is.
    * ``left``, ``top``, ``width``, ``height`` and ``conf`` are read as
      ``int(float(cell))``, so the confidence is a whole number, then put
      in the range 0 to 100.
    * A row with no text cell (the TSV ends in a row with an empty text)
      has an empty text.

    Bytes that are not UTF-8: in a text cell, each invalid sequence becomes
    U+FFFD and the bytes are counted in ``replaced_bytes`` of the result.
    pytesseract (and this function before 2026-11-12) refused the whole
    file, so one bad byte stopped the run. In the header or in a number
    cell of a word row, an invalid byte is a :class:`CompressError`.

    Two more differences, for input that tesseract does not write: a text
    that holds a tab keeps all its parts (pytesseract kept the first part),
    and a confidence that is not a finite number is 0 (pytesseract gave 100
    for ``nan`` and failed for ``inf``). A row with fewer cells, an
    unknown header, or a geometry cell that is not a number raises
    :class:`CompressError` (pytesseract moved the cells of later rows to
    the wrong words, or the old loop raised ValueError).
    """
    it = iter(lines)
    header_line = next(it, None)
    if header_line is None:
        msg = "the file is empty"
        raise _tsv_error(msg)
    header = _strict_text(header_line.rstrip(b"\r\n"), "header", 1).split("\t")
    if header[-1] != "text" or not all(name in header for name in _TSV_COLUMNS):
        msg = "the header has unknown columns"
        raise _tsv_error(msg)
    index = {name: header.index(name) for name in _TSV_COLUMNS[:-1]}
    width = len(header)
    boxes = WordBoxes()
    for row_no, line in enumerate(it, start=2):
        cells = line.rstrip(b"\r\n").split(b"\t")
        if cells == [b""]:
            continue  # a blank line
        if len(cells) < width - 1:
            msg = f"row {row_no} has {len(cells)} cells, the header has {width}"
            raise _tsv_error(msg)
        text, replaced = _replaced_text(b"\t".join(cells[width - 1 :]))
        boxes.replaced_bytes += replaced
        if not text.strip():
            continue
        conf_cell = _strict_text(cells[index["conf"]], "conf", row_no)
        try:
            conf = float(int(float(conf_cell)))
        except (ValueError, OverflowError):
            conf = -1.0
        boxes.append(
            WordBox(
                text=text,
                x=_tsv_int(cells[index["left"]], "left", row_no),
                y=_tsv_int(cells[index["top"]], "top", row_no),
                width=_tsv_int(cells[index["width"]], "width", row_no),
                height=_tsv_int(cells[index["height"]], "height", row_no),
                confidence=max(0.0, min(100.0, conf)),
            )
        )
    return boxes


def _read_tsv(path: Path) -> WordBoxes:
    """Read and parse ``path``: a regular file of at most :data:`TSV_MAX_BYTES`."""
    try:
        fd = os.open(path, os.O_RDONLY | _O_NOFOLLOW | _O_BINARY)
    except FileNotFoundError:
        msg = "tesseract exited with code 0 but wrote no TSV output"
        raise CompressError(msg) from None
    except OSError as exc:
        msg = f"tesseract wrote a TSV that cannot be opened ({type(exc).__name__})"
        raise CompressError(msg) from None
    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode):
            msg = "tesseract output is not a regular file"
            raise CompressError(msg)
        if st.st_size > TSV_MAX_BYTES:
            msg = (
                f"tesseract wrote a TSV of {st.st_size} bytes; "
                f"the limit is {TSV_MAX_BYTES} bytes. The page is refused."
            )
            raise CompressError(msg)
        return parse_tsv_words(fh)


# -- The public call -----------------------------------------------------------


def tesseract_word_boxes(
    image: Image.Image,
    *,
    language: str = "eng",
    timeout_seconds: float = DEFAULT_OCR_TIMEOUT_SECONDS,
) -> WordBoxes:
    """Run Tesseract on ``image`` and return one :class:`WordBox` per recognized word.

    Parameters
    ----------
    image:
        Input PIL image. Any mode that PNG can hold; an alpha band is put
        on a white background.
    language:
        Tesseract language code (e.g. ``"eng"``, ``"eng+spa"``).
    timeout_seconds:
        Hard per-call timeout. At the timeout the tesseract process group
        is killed and :class:`OcrTimeoutError` (subclass of
        :class:`CompressError`) is raised, so callers can tell a timeout
        from a crash. ``0`` means no timeout. Default
        :data:`DEFAULT_OCR_TIMEOUT_SECONDS`.

    Returns
    -------
    WordBoxes
        A list of :class:`WordBox`; empty if nothing recognized. Its
        ``replaced_bytes`` counts the bytes of the recognized text that
        were not UTF-8 (each invalid sequence is U+FFFD in the word). Give
        the result to :func:`add_ocr_warnings` to report them as a page
        warning.

    Raises
    ------
    OcrTimeoutError
        If Tesseract exceeded ``timeout_seconds``.
    hankpdf.exceptions.EnvironmentError
        If tesseract is not found, does not start, has a version banner that
        cannot be read, or cannot load the language data.
    CompressError
        If tesseract exits with another non-zero code, or writes no TSV, a
        TSV larger than :data:`TSV_MAX_BYTES`, or a TSV that does not parse
        (an invalid byte in the header or in a number cell included).
    """
    if not isinstance(image, Image.Image):
        msg = "Unsupported image object"
        raise TypeError(msg)
    binary = find_binary("tesseract")
    if binary is None:
        raise _missing_error()
    _checked_version(binary)
    with scratch_dir() as directory:
        workdir = Path(directory)
        input_path = workdir / _INPUT_NAME
        _write_input(image, input_path)
        argv = [
            binary,
            str(input_path),
            str(workdir / _OUTPUT_BASE),
            "-l",
            language,
            "-c",
            "tessedit_create_tsv=1",
            "--psm",
            _BLOCK_OF_TEXT_PSM,
        ]
        stderr_path = workdir / _STDERR_NAME
        try:
            returncode = _run(argv, workdir, stderr_path, timeout_seconds or None)
        except subprocess.TimeoutExpired as exc:
            msg = (
                f"Tesseract OCR exceeded {timeout_seconds}s timeout on "
                f"{image.size[0]}x{image.size[1]} image"
            )
            raise OcrTimeoutError(msg) from exc
        if returncode != 0:
            raise _exit_error(returncode, stderr_path, image.size)
        return _read_tsv(workdir / f"{_OUTPUT_BASE}.tsv")


__all__ = [
    "DEFAULT_OCR_TIMEOUT_SECONDS",
    "OCR_TEXT_BYTES_REPLACED",
    "TSV_MAX_BYTES",
    "WordBox",
    "WordBoxes",
    "add_ocr_warnings",
    "ocr_warning_codes",
    "parse_tsv_words",
    "tesseract_word_boxes",
]
