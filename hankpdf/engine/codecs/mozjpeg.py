"""mozjpeg encoder wrapper (optional).

The composer encodes its JPEG layers with mozjpeg's ``cjpeg`` when the
binary is installed, and with Pillow (libjpeg-turbo) when it is not. mozjpeg
is an OPTIONAL external binary: it is not a Python dependency and the Docker
image does not contain it. Its licence is BSD-style (IJG, BSD-3-Clause and
zlib terms).

What the encoder writes: a YCbCr JPEG with Huffman coding, optimized
Huffman tables and trellis quantization (the mozjpeg defaults). It writes a
baseline and a progressive stream and keeps the smaller one. It does not
write arithmetic coding or XYB. The chroma subsampling is the subsampling
of the caller.

The quality scale of mozjpeg is not the scale of Pillow: mozjpeg uses other
quantization tables. :func:`mozjpeg_quality` maps a Pillow quality to the
mozjpeg quality that gives the same SSIM. The map comes from a measurement
(``scripts/bench_encoders.py --calibrate``, see docs/KNOWLEDGE.md).

Safety: the engine writes the input file itself (a PGM or PPM file in a new
scratch directory of :mod:`hankpdf._scratch`) and runs the binary in that directory with relative
file names and a timeout. The output must be smaller than a bound and must
decode to an image of the input size and mode. Each failure raises
:class:`MozjpegError` (or the ``subprocess`` error), and the caller falls
back to Pillow. The output is deterministic for one version of the binary.
"""

from __future__ import annotations

import io
import subprocess
import sys
import warnings
from bisect import bisect_left
from collections.abc import Callable
from functools import cache, wraps
from pathlib import Path
from typing import Final

from PIL import Image

from hankpdf._binaries import child_env, find_binary, is_usable_file
from hankpdf._child import run_child
from hankpdf._scratch import scratch_dir

#: The Homebrew keg-only paths of mozjpeg's cjpeg, tried on macOS only and
#: before the PATH search. On another system they mean nothing (on Windows
#: they are relative to the current drive, where any local user can create
#: them). The ``cjpeg`` on PATH is usually libjpeg-turbo's, so a binary
#: counts only when its version banner names mozjpeg.
MOZJPEG_CANDIDATES: Final[tuple[str, ...]] = (
    "/opt/homebrew/opt/mozjpeg/bin/cjpeg",
    "/usr/local/opt/mozjpeg/bin/cjpeg",
)
_MOZJPEG_TIMEOUT_SECONDS: Final = 60
_VERSION_TIMEOUT_SECONDS: Final = 5
_VERSION_OUTPUT_CAP: Final = 4096
#: Pillow subsampling value -> cjpeg ``-sample`` factors of the luma component.
_SAMPLE: Final[dict[int, str]] = {0: "1x1", 1: "2x1", 2: "2x2"}
#: The output may not be larger than this many times the raw samples, plus
#: :data:`_OUTPUT_SLACK_BYTES` (headers and tables of a small image). A JPEG
#: is far below the raw size; a larger file means a broken binary.
_OUTPUT_RAW_FACTOR: Final = 2
_OUTPUT_SLACK_BYTES: Final = 64 * 1024

#: Pillow quality -> mozjpeg quality at the same SSIM, measured on real scan
#: layers (see the module docstring). Between two points the map is linear.
#:
#: Measured 2026-11-11 with mozjpeg 4.1.5: 285 layers of 12 sets (five
#: private scan sets and seven public federal documents), default standard
#: mode settings. Each point is the median over the layers of the mozjpeg
#: quality whose SSIM is nearest to the Pillow stream's SSIM; the quartiles
#: are about 2 quality steps either side (docs/KNOWLEDGE.md §3.6). The
#: composer checks each layer's SSIM, so a layer far from the median keeps
#: its Pillow stream.
QUALITY_MAP: Final[tuple[tuple[int, int], ...]] = (
    (1, 1),
    (25, 34),
    (40, 54),
    (55, 67),
    (70, 78),
    (85, 89),
    (95, 96),
    (100, 100),
)


class MozjpegError(Exception):
    """The mozjpeg binary wrote no usable JPEG."""


def _banner(binary: str) -> str | None:
    """Return the version banner of ``binary``, or None if it does not run."""
    # The probe runs in a new scratch directory of ours, never in the user's
    # current directory (a folder of untrusted files).
    try:
        with scratch_dir() as workdir:
            proc = run_child(
                [binary, "-version"],
                cwd=workdir,
                timeout=_VERSION_TIMEOUT_SECONDS,
                env=child_env(),
            )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    text = (proc.stdout + proc.stderr)[:_VERSION_OUTPUT_CAP].decode("utf-8", "replace").strip()
    return text.splitlines()[0] if text else None


@cache
def resolve_mozjpeg_bin() -> str | None:
    """Return the absolute path of a mozjpeg ``cjpeg``, or None. Cached for the process.

    On macOS the Homebrew keg paths come first. Then the ``cjpeg`` that
    :func:`hankpdf._binaries.find_binary` finds on PATH (absolute
    directories only, never the current directory).
    """
    candidates: list[str] = []
    if sys.platform == "darwin":
        candidates.extend(c for c in MOZJPEG_CANDIDATES if is_usable_file(c))
    on_path = find_binary("cjpeg")
    if on_path is not None:
        candidates.append(on_path)
    for cand in candidates:
        banner = _banner(cand)
        if banner is not None and "mozjpeg" in banner.lower():
            return cand
    return None


@cache
def _version_of(binary: str) -> str | None:
    return _banner(binary)


def mozjpeg_version() -> str | None:
    """Return the version banner of the resolved binary, or None.

    The banner is cached by binary path, so it always belongs to the binary
    that :func:`resolve_mozjpeg_bin` returns now.
    """
    binary = resolve_mozjpeg_bin()
    return None if binary is None else _version_of(binary)


def mozjpeg_quality(pillow_quality: int) -> int:
    """Return the mozjpeg quality that matches ``pillow_quality`` in SSIM.

    >>> mozjpeg_quality(1), mozjpeg_quality(55), mozjpeg_quality(100)
    (1, 67, 100)
    """
    q = min(100, max(1, int(pillow_quality)))
    xs = [p for p, _ in QUALITY_MAP]
    k = bisect_left(xs, q)
    if xs[k] == q:
        return QUALITY_MAP[k][1]
    (x0, y0), (x1, y1) = QUALITY_MAP[k - 1], QUALITY_MAP[k]
    return round(y0 + (y1 - y0) * (q - x0) / (x1 - x0))


_EOI: Final = 0xD9
_SOS: Final = 0xDA
#: Markers without a length field: RST0 to RST7 and TEM.
_STANDALONE: Final = frozenset({*range(0xD0, 0xD8), 0x01})


def _skip_entropy_data(data: bytes, pos: int) -> int:
    """Return the position of the marker after the entropy-coded data that starts at ``pos``.

    In entropy-coded data, 0xFF is followed by 0x00 (a stuffed byte), by a
    restart marker or by fill bytes. Any other byte after 0xFF is a marker.
    Return -1 when no marker follows.
    """
    n = len(data)
    while True:
        pos = data.find(b"\xff", pos)
        if pos < 0 or pos + 1 >= n:
            return -1
        nxt = data[pos + 1]
        if nxt == 0x00 or 0xD0 <= nxt <= 0xD7:  # noqa: PLR2004 - stuffed byte, RSTn
            pos += 2
        elif nxt == 0xFF:  # noqa: PLR2004 - a fill byte
            pos += 1
        else:
            return pos


def _after_segment(data: bytes, pos: int) -> tuple[int, bool]:
    """Read the marker at ``pos``. Return (where the next marker starts, True for EOI).

    Fill bytes (0xFF) before a marker are skipped. After an SOS the
    entropy-coded data is skipped too. A position of -1 means that the
    bytes at ``pos`` are not a well-formed marker or segment.
    """
    n = len(data)
    if data[pos] != 0xFF:  # noqa: PLR2004
        return -1, False
    while pos < n and data[pos] == 0xFF:  # noqa: PLR2004 - fill bytes before a marker
        pos += 1
    if pos >= n or data[pos] == 0x00:
        return -1, False
    marker = data[pos]
    pos += 1
    if marker == _EOI or marker in _STANDALONE:
        return pos, marker == _EOI
    length = int.from_bytes(data[pos : pos + 2], "big") if pos + 2 <= n else 0
    if length < 2:  # noqa: PLR2004 - the length counts its own two bytes (0: cut)
        return -1, False
    pos += length
    return (_skip_entropy_data(data, pos) if marker == _SOS else pos), False


def _ends_at_first_eoi(data: bytes) -> bool:
    """Return True when ``data`` is SOI, marker segments and scans, and ends at its first EOI.

    The walk reads each marker segment by its length and skips the
    entropy-coded data after each SOS. Bytes after the first EOI (a second
    image, a payload) or a stream with no EOI return False.
    """
    n = len(data)
    if n < 4 or data[:2] != b"\xff\xd8":  # noqa: PLR2004 - SOI and one marker
        return False
    pos = 2
    while 0 <= pos < n:
        pos, eoi = _after_segment(data, pos)
        if eoi:
            return pos == n
    return False


def _bomb_warning_is_an_error(
    fn: Callable[[bytes, Image.Image], None],
) -> Callable[[bytes, Image.Image], None]:
    """Run ``fn`` with Pillow's DecompressionBombWarning raised as an error."""

    @wraps(fn)
    def wrapper(data: bytes, image: Image.Image) -> None:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            fn(data, image)

    return wrapper


@_bomb_warning_is_an_error
def _check_output(data: bytes, image: Image.Image) -> None:
    """Raise :class:`MozjpegError` unless ``data`` is a JPEG of ``image``'s size and mode.

    The stream must start with SOI and end at its first EOI (no byte after
    it). A header that Pillow refuses as a decompression bomb (the error,
    or the warning, which is raised as an error here) is a refusal: the
    caller then keeps the Pillow stream.
    """
    if not data.startswith(b"\xff\xd8"):
        msg = "output is not a JPEG stream"
        raise MozjpegError(msg)
    if not _ends_at_first_eoi(data):
        msg = "output does not end at its first end-of-image marker"
        raise MozjpegError(msg)
    try:
        with Image.open(io.BytesIO(data), formats=("JPEG",)) as decoded:
            if decoded.format != "JPEG" or decoded.size != image.size:
                msg = "output has the wrong format or size"
                raise MozjpegError(msg)
            if decoded.mode != image.mode:
                msg = "output has the wrong colour mode"
                raise MozjpegError(msg)
            decoded.load()
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as e:
        msg = "output header states too many pixels"
        raise MozjpegError(msg) from e
    except (OSError, SyntaxError, ValueError) as e:
        msg = f"output does not decode ({type(e).__name__})"
        raise MozjpegError(msg) from e


def _run_cjpeg(args: list[str], workdir: str, out_name: str, bound: int) -> bytes:
    """Run one cjpeg command in ``workdir`` and return its output file."""
    # Relative names in the temp dir: no path from the document reaches the
    # command line. The child gets a short environment
    # (hankpdf._binaries.child_env: no HANKPDF_PASSWORD) and no stdin. It
    # leads its own process group; a timeout kills the whole group.
    run_child(
        args,
        cwd=workdir,
        check=True,
        timeout=_MOZJPEG_TIMEOUT_SECONDS,
        env=child_env(),
    )
    out = Path(workdir) / out_name
    size = out.stat().st_size
    if size > bound:
        msg = f"output is {size} bytes, more than the bound of {bound}"
        raise MozjpegError(msg)
    return out.read_bytes()


def encode_jpeg_mozjpeg(image: Image.Image, pillow_quality: int, *, subsampling: int) -> bytes:
    """Encode ``image`` (mode L or RGB) with mozjpeg at the match of ``pillow_quality``.

    The encoder writes a baseline and a progressive stream with the same
    settings and returns the smaller one (the baseline one when they are
    equal). Progressive is smaller on a large layer and larger on a small
    crop (docs/KNOWLEDGE.md §3.6); both forms are standard YCbCr Huffman
    JPEG.

    Raises FileNotFoundError when no mozjpeg binary is installed,
    :class:`MozjpegError` when an output is not usable, and the
    ``subprocess`` errors when the binary fails or runs past the timeout.
    """
    if image.mode not in {"L", "RGB"}:
        msg = f"encode_jpeg_mozjpeg requires mode L or RGB; got {image.mode!r}"
        raise ValueError(msg)
    binary = resolve_mozjpeg_bin()
    if binary is None:
        msg = "mozjpeg cjpeg not found"
        raise FileNotFoundError(msg)
    in_name = "in.pgm" if image.mode == "L" else "in.ppm"
    common = [binary, "-quality", str(mozjpeg_quality(pillow_quality))]
    if image.mode == "RGB":
        common += ["-sample", _SAMPLE[subsampling]]
    raw = image.size[0] * image.size[1] * len(image.getbands())
    bound = raw * _OUTPUT_RAW_FACTOR + _OUTPUT_SLACK_BYTES
    # The layer is a page raster: it goes to a marked 0700 scratch directory
    # (hankpdf._scratch), which the next run's sweep removes after a SIGKILL.
    with scratch_dir() as td:
        image.save(Path(td) / in_name)
        baseline = _run_cjpeg(
            [*common, "-baseline", "-outfile", "base.jpg", in_name], td, "base.jpg", bound
        )
        progressive = _run_cjpeg(
            [*common, "-progressive", "-outfile", "prog.jpg", in_name], td, "prog.jpg", bound
        )
    _check_output(baseline, image)
    _check_output(progressive, image)
    return progressive if len(progressive) < len(baseline) else baseline
