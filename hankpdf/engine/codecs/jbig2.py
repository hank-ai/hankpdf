"""JBIG2 encoder wrapper.

Shells out to the ``jbig2`` binary (jbig2enc). **Generic region coding
only** — no symbol mode, no refinement — per the safety decision in
SPEC.md §4.3.3 (avoids the Xerox 6/8 substitution risk and the Acrobat
refinement crash).

The ``-p`` flag makes jbig2enc emit PDF-ready bytes suitable for embedding
in a PDF stream with ``/Filter /JBIG2Decode``.
"""

from __future__ import annotations

from functools import cache
from pathlib import Path

from PIL import Image

from hankpdf._binaries import child_env, find_binary
from hankpdf._child import run_child
from hankpdf._scratch import scratch_dir

_JBIG2_BIN = "jbig2"
_JBIG2_TIMEOUT_SECONDS = 120

# ── What `jbig2 -p` writes (ISO/IEC 14492 section 7.2 to 7.4) ────────────
#
# Measured with jbig2enc 0.32 on 2026-11-12: `jbig2 -p mask.png` (no -s, no
# -r) writes exactly two segments and no file header (the PDF embedding
# form of Annex D.3):
#
#   1. page information (type 48): 4-byte segment number 0, flags 0x30,
#      no referred-to segments, 1-byte page association 1, data length 19;
#      the data holds the page width and height (4 bytes each, big endian),
#      two resolutions, one flags byte and the striping field.
#   2. immediate generic region (type 38): segment number 1, page 1; the
#      data starts with the region segment information field (width,
#      height, x, y: 4 bytes each; one combination-operator byte), then
#      the generic region flags and the arithmetic-coded bitmap.
#
# The check below walks every segment header. It accepts only the segment
# types of lossless generic region coding, and it requires the page and
# the region to be the size of the mask, at x = y = 0. A symbol
# dictionary, a text region, a refinement region, a pattern or halftone
# segment, an unknown type, a stream of unknown length or a byte after the
# last segment refuses the stream.
_SEG_PAGE_INFO = 48
_SEG_END_OF_PAGE = 49
_SEG_END_OF_STRIPE = 50
_SEG_END_OF_FILE = 51
#: Intermediate, immediate and immediate lossless generic region.
_SEG_GENERIC_REGIONS = frozenset({36, 38, 39})
_ALLOWED_SEGMENTS = frozenset(
    {_SEG_PAGE_INFO, _SEG_END_OF_PAGE, _SEG_END_OF_STRIPE, _SEG_END_OF_FILE} | _SEG_GENERIC_REGIONS
)
_PAGE_INFO_LENGTH = 19
_REGION_INFO_LENGTH = 17
_UNKNOWN_LENGTH = 0xFFFFFFFF


class Jbig2StreamError(ValueError):
    """The bytes from the jbig2 binary are not a generic region stream of the mask."""


def _u32(data: bytes, pos: int) -> int:
    return int.from_bytes(data[pos : pos + 4], "big")


def _segment_header(data: bytes, pos: int) -> tuple[int, int, int, int]:
    """Parse one segment header at ``pos``. Return (number, type, data start, data length)."""
    if pos + 6 > len(data):
        msg = "a segment header is cut"
        raise Jbig2StreamError(msg)
    number = _u32(data, pos)
    flags = data[pos + 4]
    seg_type = flags & 0x3F
    page_assoc_size = 4 if flags & 0x40 else 1
    pos += 5
    count = data[pos] >> 5
    if count == 7:  # noqa: PLR2004 - the long form of the referred-to count
        if pos + 4 > len(data):
            msg = "a segment header is cut"
            raise Jbig2StreamError(msg)
        count = _u32(data, pos) & 0x1FFFFFFF
        pos += 4 + (count + 8) // 8  # the retention bits: one bit per segment, plus one
    elif count > 4:  # noqa: PLR2004 - 5 and 6 are not allowed (7.2.4)
        msg = "a segment header has an invalid referred-to count"
        raise Jbig2StreamError(msg)
    else:
        pos += 1
    ref_size = 1 if number <= 256 else 2 if number <= 65536 else 4  # noqa: PLR2004 - 7.2.5
    pos += count * ref_size + page_assoc_size
    if pos + 4 > len(data):
        msg = "a segment header is cut"
        raise Jbig2StreamError(msg)
    length = _u32(data, pos)
    return number, seg_type, pos + 4, length


def _check_segment_body(seg_type: int, body: bytes, size: tuple[int, int]) -> int:
    """Check the data of one segment against the mask size. Return 1 for a generic region."""
    width, height = size
    if seg_type == _SEG_PAGE_INFO:
        if len(body) != _PAGE_INFO_LENGTH or (_u32(body, 0), _u32(body, 4)) != (width, height):
            msg = "the page size is not the size of the mask"
            raise Jbig2StreamError(msg)
        return 0
    if seg_type not in _SEG_GENERIC_REGIONS:
        return 0
    if len(body) < _REGION_INFO_LENGTH + 1:
        msg = "a generic region segment is cut"
        raise Jbig2StreamError(msg)
    region = (_u32(body, 0), _u32(body, 4), _u32(body, 8), _u32(body, 12))
    if region != (width, height, 0, 0):
        msg = "the region is not the whole mask"
        raise Jbig2StreamError(msg)
    return 1


def check_generic_region_stream(data: bytes, size: tuple[int, int]) -> None:
    """Raise :class:`Jbig2StreamError` unless ``data`` is what ``jbig2 -p`` writes for ``size``.

    ``data`` is the embedded form (no file header). The first segment must
    be the page information segment of a ``size`` page; every segment must
    be one of the lossless generic region coding types; every generic
    region must cover the whole page at (0, 0); the segments must use up
    the stream exactly. This check is structural: it does not decode the
    bitmap (the composer's render check does).
    """
    if not data:
        msg = "the stream is empty"
        raise Jbig2StreamError(msg)
    pos = 0
    first = True
    regions = 0
    while pos < len(data):
        _number, seg_type, start, length = _segment_header(data, pos)
        if seg_type not in _ALLOWED_SEGMENTS:
            msg = f"segment type {seg_type} is not lossless generic region coding"
            raise Jbig2StreamError(msg)
        if first and seg_type != _SEG_PAGE_INFO:
            msg = "the first segment is not the page information"
            raise Jbig2StreamError(msg)
        if not first and seg_type == _SEG_PAGE_INFO:
            msg = "a second page information segment"
            raise Jbig2StreamError(msg)
        if length == _UNKNOWN_LENGTH or start + length > len(data):
            msg = "a segment runs past the end of the stream"
            raise Jbig2StreamError(msg)
        regions += _check_segment_body(seg_type, data[start : start + length], size)
        first = False
        pos = start + length
    if regions == 0:
        msg = "the stream has no generic region"
        raise Jbig2StreamError(msg)


@cache
def _resolve_jbig2_bin() -> str | None:
    """Resolve the jbig2 binary's absolute path once. ``None`` if not on PATH.

    The search is :func:`hankpdf._binaries.find_binary`: absolute PATH
    directories only, never the current directory, ``.exe`` only on
    Windows. Cached so subsequent subprocess calls skip the re-walk; cache
    is process-lifetime (installing jbig2enc mid-process is not a supported
    scenario).
    """
    return find_binary(_JBIG2_BIN)


def encode_1bit_jbig2(mask: Image.Image) -> bytes:
    """Encode a 1-bit PIL image to JBIG2 bytes suitable for /JBIG2Decode embedding.

    Parameters
    ----------
    mask:
        PIL image in ``"1"`` mode. RGB or grayscale will be rejected with
        ``ValueError`` — callers must convert explicitly.

    Returns
    -------
    bytes
        JBIG2-encoded stream, generic region coding, PDF-ready.
    """
    if mask.mode != "1":
        msg = f"encode_1bit_jbig2 requires 1-bit image; got mode {mask.mode!r}"
        raise ValueError(msg)

    # The mask is a page raster: it goes to a marked 0700 scratch directory
    # (hankpdf._scratch), which the next run's sweep removes after a SIGKILL.
    with scratch_dir() as td:
        png_name = "mask.png"
        # Save as PNG. jbig2enc accepts PNG, PBM and TIFF.
        mask.save(Path(td) / png_name, format="PNG")

        binary = _resolve_jbig2_bin()
        if binary is None:
            msg = "jbig2 not found on PATH; install jbig2enc"
            raise FileNotFoundError(msg)
        # `jbig2 -p <file>` prints one PDF-ready page stream to stdout.
        # Without -s it uses generic region coding.
        #
        # Run it INSIDE the temp dir and pass a relative file name.
        # Leptonica on macOS rewrites an absolute path that starts with
        # /tmp to the per-user temp dir, then cannot find the file, and
        # jbig2 exits 1. A relative name is never rewritten.
        #
        # The child gets a short environment (hankpdf._binaries.child_env:
        # no HANKPDF_PASSWORD, nothing outside an allow-list) and no stdin.
        # It leads its own process group; a timeout kills the whole group
        # (hankpdf._child.run_child).
        result = run_child(
            [binary, "-p", png_name],
            cwd=td,
            check=True,
            timeout=_JBIG2_TIMEOUT_SECONDS,
            env=child_env(),
        )
        return result.stdout
