"""Compose PDF pages from MRC components.

The composition modes for the routes of :class:`hankpdf.engine.strategy.PageStrategy`.
The mixed and text-only modes also take cropped picture images
(:class:`PlacedPicture`), drawn under the mask:

- :func:`compose_mrc_page` — **mixed** pages. Background JPEG + 1-bit mask
  drawn as ``/ImageMask`` in the ink color. The mask uses JBIG2 compression
  (with a flate fallback). No separate foreground image XObject — the
  ``/ImageMask`` construct paints the mask shape directly in the current
  fill color, which is dramatically smaller than embedding a full-page
  solid-color JPEG with an SMask.
- :func:`compose_text_only_page` — **text-only** pages. Single full-page
  JBIG2 image with ``/ImageMask true``, painted in the ink color over the
  detected paper color as the solid page background. No bg image XObject,
  no inpainting, no JPEG. Typical ratios 20-100x on printed text.
- :func:`compose_photo_only_page` — **photo-only** pages. Single JPEG image
  covering the full page. No mask, no foreground layer.
- :func:`compose_blank_page`: **blank** pages. One rectangle in the paper
  colour. No image XObject.
"""

from __future__ import annotations

import io
import math
import re
import subprocess
import threading
import zlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

import numpy as np
import pikepdf
from PIL import Image

from hankpdf._pillow_hardening import ensure_capped
from hankpdf.engine._save import save_pdf
from hankpdf.engine.codecs import mozjpeg
from hankpdf.engine.codecs.jbig2 import (
    Jbig2StreamError,
    check_generic_region_stream,
    encode_1bit_jbig2,
)
from hankpdf.engine.codecs.pillow_jpeg import encode_jpeg
from hankpdf.engine.foreground import is_effectively_monochrome
from hankpdf.engine.ink import InkLayer
from hankpdf.engine.regions import PictureBox
from hankpdf.types import JpegEncoder

if TYPE_CHECKING:
    from hankpdf.engine.inplace import GuardScores

ensure_capped()

BgColorMode = Literal["rgb", "grayscale"]
BgCodec = Literal["jpeg", "jpeg2000"]
#: How the composer stores a JPEG layer. "dct" is the JPEG stream with
#: ``/Filter /DCTDecode``. "flate-dct" is the same JPEG stream compressed
#: again with Flate, with ``/Filter [/FlateDecode /DCTDecode]``. The
#: composer uses "flate-dct" only when it is at least
#: :data:`FLATE_WRAP_MIN_SAVING` smaller (see :func:`_store_jpeg`).
JpegStorage = Literal["dct", "flate-dct"]

_JPEG_QUALITY_BG = 45
_JPEG_SUBSAMPLING_444 = 0  # 4:4:4 — no chroma subsampling

#: The smallest saving, as a fraction of the JPEG stream, for which the
#: composer stores a JPEG layer under Flate. Huffman coding leaves long runs
#: of repeated codes in the flat areas of a scan layer, and Flate finds them.
#: Below 2% the saving does not pay for the extra decode step in a reader.
#: The measurement is in docs/KNOWLEDGE.md ("Encoders for the continuous-tone
#: layers").
FLATE_WRAP_MIN_SAVING = 0.02
_FLATE_LEVEL = 9

# JPEG 2000 quality matching. The encoder searches the compression rate
# for the smallest stream that still reaches the PSNR of the JPEG stream.
#
# Why a search and not OpenJPEG's own "dB" mode: dB mode stops at a coarse
# truncation point. On 14 real scan backgrounds it landed between -0.36 and
# +0.28 dB of the target (measured 2026-11-10), and on a noise texture it
# overshot by 0.65 dB at ten times the bytes of the exact match.
#
# The tolerance is how far below the JPEG's PSNR the match may land. 0.1 dB
# is far below a visible difference.
_PSNR_MATCH_TOLERANCE_DB = 0.1
# Bisection steps after the bracket is found. Each step halves the gap in
# log-rate; 5 steps place the rate within about 2% of the optimum when the
# bracket is one doubling wide.
_PSNR_MATCH_BISECT_STEPS = 5


# ── Encoder fallbacks ────────────────────────────────────────────────────
#
# A codec that fails in the middle of a page falls back to a safe encoder.
# The composer records each fallback here, per thread; the page worker calls
# reset_fallbacks() before it composes a page and take_fallbacks() after,
# and reports each code as the warning ``page-<n>-<code>``.

#: The JBIG2 encoder failed on a mask; the mask is Flate.
FALLBACK_JBIG2_TO_FLATE = "jbig2-fallback-to-flate"
#: The JBIG2 encoder exited 0, but its output is not a lossless generic
#: region stream of the mask (layer 1, the segment headers) or does not
#: decode to the mask (layer 2, the pdfium decode check); the mask is Flate.
FALLBACK_JBIG2_REJECTED = "jbig2-output-rejected-fallback-to-flate"
#: The mozjpeg encoder failed on a layer; the layer is Pillow JPEG.
FALLBACK_MOZJPEG_TO_PILLOW = "mozjpeg-fallback-to-pillow"

_FALLBACKS = threading.local()


def reset_fallbacks() -> None:
    """Forget the fallbacks that this thread recorded."""
    _FALLBACKS.codes = []


def take_fallbacks() -> tuple[str, ...]:
    """Return the fallback codes that this thread recorded (each once, in order) and forget them."""
    codes: list[str] = getattr(_FALLBACKS, "codes", [])
    _FALLBACKS.codes = []
    return tuple(dict.fromkeys(codes))


def _record_fallback(code: str) -> None:
    if not hasattr(_FALLBACKS, "codes"):
        _FALLBACKS.codes = []
    _FALLBACKS.codes.append(code)


# ── JPEG encoder counts ──────────────────────────────────────────────────
#
# The composer counts each JPEG layer it stores, by the encoder that made
# the stream ("pillow" or "mozjpeg"). The page worker calls
# reset_jpeg_encoder_counts() before it composes a page and
# take_jpeg_encoder_counts() after; compress() adds them up in
# CompressReport.jpeg_layer_encoders.

JPEG_ENCODER_NAMES: tuple[str, ...] = ("pillow", "mozjpeg")
_COUNTS = threading.local()


def reset_jpeg_encoder_counts() -> None:
    """Forget the JPEG encoder counts of this thread."""
    _COUNTS.counts = dict.fromkeys(JPEG_ENCODER_NAMES, 0)


def take_jpeg_encoder_counts() -> dict[str, int]:
    """Return the JPEG encoder counts of this thread (every name, 0 included) and forget them."""
    counts: dict[str, int] = getattr(_COUNTS, "counts", dict.fromkeys(JPEG_ENCODER_NAMES, 0))
    reset_jpeg_encoder_counts()
    return {name: counts.get(name, 0) for name in JPEG_ENCODER_NAMES}


def _count_jpeg_layer(encoder: str) -> None:
    if not hasattr(_COUNTS, "counts"):
        reset_jpeg_encoder_counts()
    _COUNTS.counts[encoder] = _COUNTS.counts.get(encoder, 0) + 1


@dataclass(frozen=True)
class GuardTolerances:
    """How far below the Pillow stream each guard number of a mozjpeg stream may fall."""

    mean: float  # luma mean SSIM
    luma_tile: float  # luma worst 32 px tile SSIM
    colour_tile: float  # worst tile SSIM of the worst RGB channel


#: A mozjpeg stream replaces the Pillow stream of a layer only when it is
#: smaller and none of its three guard numbers (the in-place guard,
#: ``hankpdf.engine.inplace.guard_scores``: luma mean SSIM, luma worst
#: 32 px tile, worst tile of the worst RGB channel; all against the layer)
#: is lower than the Pillow stream's own number by more than its tolerance.
#: One mean SSIM cannot see a rewritten patch: a 40 x 40 px change on a
#: 1700 x 2200 layer moves the mean by 0.0002 and its tile by 0.19.
#:
#: Calibrated 2026-11-12 on the honest mozjpeg 4.1.5 streams of the public
#: corpus layers (docs/THREAT_MODEL.md section 1 has the distributions): the
#: values keep at least 95% of the honest streams.
MOZJPEG_GUARD_TOLERANCES = GuardTolerances(mean=0.002, luma_tile=0.025, colour_tile=0.025)
#: SSIM uses a 7 x 7 window (scikit-image's default, the verifier's
#: setting); it is not defined on a smaller image. A layer with a side
#: under this keeps its Pillow stream: the check cannot run on it, and its
#: stream is a few hundred bytes.
_SSIM_WINDOW_PX = 7


def _jpeg_bytes(
    image: Image.Image,
    quality: int,
    *,
    subsampling: int = _JPEG_SUBSAMPLING_444,
    jpeg_encoder: JpegEncoder = "auto",
) -> bytes:
    """Encode ``image`` as a JPEG at the Pillow ``quality`` scale. See :func:`_jpeg_stream`."""
    return _jpeg_stream(image, quality, subsampling=subsampling, jpeg_encoder=jpeg_encoder)[0]


def _jpeg_stream(
    image: Image.Image,
    quality: int,
    *,
    subsampling: int = _JPEG_SUBSAMPLING_444,
    jpeg_encoder: JpegEncoder = "auto",
) -> tuple[bytes, str]:
    """Encode ``image`` as a JPEG. Return (stream, name of the encoder that made it).

    The Pillow (libjpeg-turbo) stream, with optimized Huffman tables, is the
    reference. ``jpeg_encoder="pillow"`` returns it and never looks for
    mozjpeg. With ``"auto"`` and mozjpeg installed
    (:mod:`hankpdf.engine.codecs.mozjpeg`), the layer is also encoded with
    mozjpeg at the matched quality. The mozjpeg stream is used only when it
    is smaller and passes the three-number guard of :func:`_keeps_quality`. One
    quality map cannot match every layer; this check keeps each layer at the
    quality that Pillow gives it. If mozjpeg fails, the layer uses the Pillow
    stream and the fallback is recorded (see :func:`take_fallbacks`).
    """
    reference = _pillow_jpeg_bytes(image, quality, subsampling=subsampling)
    if (
        jpeg_encoder == "pillow"
        or image.mode not in {"L", "RGB"}
        or min(image.size) < _SSIM_WINDOW_PX
        or mozjpeg.resolve_mozjpeg_bin() is None
    ):
        return reference, "pillow"
    try:
        candidate = mozjpeg.encode_jpeg_mozjpeg(image, quality, subsampling=subsampling)
    except (OSError, subprocess.SubprocessError, mozjpeg.MozjpegError):
        _record_fallback(FALLBACK_MOZJPEG_TO_PILLOW)
        return reference, "pillow"
    if len(candidate) >= len(reference) or not _keeps_quality(image, candidate, reference):
        return reference, "pillow"
    return candidate, "mozjpeg"


def _keeps_quality(image: Image.Image, candidate: bytes, reference: bytes) -> bool:
    """Return True when no guard number of ``candidate`` falls too far below ``reference``'s.

    Both streams are scored against the layer itself with the three-number
    guard of the in-place path (:func:`_guard_scores`). The candidate keeps
    the layer only when each of its numbers is at least the reference's
    number minus its tolerance in :data:`MOZJPEG_GUARD_TOLERANCES`. The
    worst-tile numbers see a local change that the mean cannot see; the
    colour tile sees chroma damage that luma cannot see (red text on a
    green field of the same brightness). The scorer is banded: its float64
    work arrays hold 64 rows at a time, not the full layer.
    """
    with (
        Image.open(io.BytesIO(candidate), formats=("JPEG",)) as dec_c,
        Image.open(io.BytesIO(reference), formats=("JPEG",)) as dec_r,
    ):
        cand = dec_c.convert(image.mode)
        ref = dec_r.convert(image.mode)
    c = _guard_scores(image, cand)
    r = _guard_scores(image, ref)
    tol = MOZJPEG_GUARD_TOLERANCES
    if c.luma_tile is None or c.colour_tile is None or r.luma_tile is None or r.colour_tile is None:
        return False
    return (
        c.mean >= r.mean - tol.mean
        and c.luma_tile >= r.luma_tile - tol.luma_tile
        and c.colour_tile >= r.colour_tile - tol.colour_tile
    )


def _guard_scores(image: Image.Image, decoded: Image.Image) -> GuardScores:
    """Return the three guard numbers of ``decoded`` against ``image`` (equal sizes)."""
    from hankpdf.engine.inplace import guard_scores  # noqa: PLC0415 - worker-only module

    return guard_scores(image, decoded)


def _pillow_jpeg_bytes(
    image: Image.Image,
    quality: int,
    *,
    subsampling: int = _JPEG_SUBSAMPLING_444,
) -> bytes:
    """Encode ``image`` with Pillow (libjpeg-turbo), optimized Huffman tables.

    The save runs through :func:`hankpdf.engine.codecs.pillow_jpeg.encode_jpeg`:
    with ``optimize=True`` Pillow's own output buffer is too small for a
    detailed layer at a high quality (see that module).
    """
    return encode_jpeg(image, quality=quality, subsampling=subsampling, optimize=True)


def _psnr_db(reference: Image.Image, candidate: Image.Image) -> float:
    """Return the PSNR in dB between two images. ``inf`` when they are equal.

    ``candidate`` is converted to the mode of ``reference`` first, so a
    decoded stream compares in the same colour space as its source.
    """
    ref = np.asarray(reference, dtype=np.float64)
    cand = np.asarray(candidate.convert(reference.mode), dtype=np.float64)
    mse = float(np.mean((ref - cand) ** 2))
    if mse == 0.0:
        return math.inf
    return 10.0 * math.log10(255.0**2 / mse)


def _jpeg2000_bytes(
    image: Image.Image,
    *,
    rate: float | None,
) -> bytes | None:
    """Encode as JPEG 2000 via Pillow's bundled OpenJPEG.

    ``rate`` is the compression ratio against the raw samples (OpenJPEG
    "rates" mode). The encoder uses the irreversible 9-7 wavelet for it,
    and the multiple component transform for RGB input. These are the
    correct settings for lossy coding; the Pillow defaults (reversible 5-3,
    no component transform) are not. ``None`` asks for a lossless stream
    (reversible 5-3).

    Returns None if the encoder is unavailable (Pillow-SIMD, minimal Alpine
    wheels). Callers must fall back to JPEG in that case.
    """
    buf = io.BytesIO()
    mct = 1 if image.mode == "RGB" else 0
    try:
        if rate is None:
            image.save(buf, format="JPEG2000", irreversible=False, mct=mct)
        else:
            image.save(
                buf,
                format="JPEG2000",
                irreversible=True,
                mct=mct,
                quality_mode="rates",
                quality_layers=[rate],
            )
    except (OSError, KeyError, TypeError, ValueError):
        return None
    return buf.getvalue()


def _jpeg2000_psnr(image: Image.Image, data: bytes) -> float | None:
    """Return the PSNR of a JPEG 2000 stream on ``image``. None if it cannot decode."""
    try:
        with Image.open(io.BytesIO(data), formats=("JPEG2000",)) as decoded:
            return _psnr_db(image, decoded)
    except OSError:
        return None


def _probe_rate(image: Image.Image, rate: float, floor_db: float) -> tuple[bytes, bool] | None:
    """Encode at ``rate`` and report whether the stream reaches ``floor_db``.

    Returns None if the codec cannot encode or decode.
    """
    data = _jpeg2000_bytes(image, rate=rate)
    if data is None:
        return None
    psnr = _jpeg2000_psnr(image, data)
    if psnr is None:
        return None
    return data, psnr >= floor_db


def _bracket_rate(
    image: Image.Image,
    floor_db: float,
    best: bytes,
    ok_rate: float,
) -> tuple[bytes, float, float | None]:
    """Double the rate while the stream still reaches ``floor_db``.

    Returns (best stream, last passing rate, first failing rate). The
    failing rate is None when the search ended without a failure: the
    codec stopped working, or the stream stopped shrinking (a flat image
    reaches its minimum size long before it loses quality).
    """
    while True:
        rate = ok_rate * 2.0
        result = _probe_rate(image, rate, floor_db)
        if result is None:
            return best, ok_rate, None
        data, passed = result
        if not passed:
            return best, ok_rate, rate
        if len(data) >= len(best):
            return best, ok_rate, None
        best, ok_rate = data, rate


def _bisect_rate(
    image: Image.Image,
    floor_db: float,
    best: bytes,
    ok_rate: float,
    fail_rate: float,
) -> bytes:
    """Bisect in log-rate between a passing and a failing rate."""
    for _ in range(_PSNR_MATCH_BISECT_STEPS):
        rate = math.sqrt(ok_rate * fail_rate)
        result = _probe_rate(image, rate, floor_db)
        if result is None:
            break
        data, passed = result
        if passed:
            if len(data) < len(best):
                best = data
            ok_rate = rate
        else:
            fail_rate = rate
    return best


def _jpeg2000_matched(image: Image.Image, jpeg_data: bytes) -> bytes | None:
    """Return the smallest JPEG 2000 stream that matches ``jpeg_data`` in quality.

    The target is the PSNR that the JPEG stream reaches on this image, so
    the quality and chroma options mean the same thing for both codecs.
    The search starts at the JPEG stream's own size, doubles the rate while
    the target still holds, then bisects between the last pass and the
    first failure.

    Returns None when JPEG 2000 does not win: the codec is unavailable, at
    the JPEG's own size it does not reach the JPEG's PSNR, or the best
    stream is not smaller than the JPEG stream. The caller then keeps the
    JPEG stream. A returned stream is therefore always smaller than the
    JPEG stream and never more than the tolerance below its PSNR.

    The last test is necessary: OpenJPEG does not reach the requested rate
    on a small image. Its header alone is about 250 bytes, so a 16 x 16
    grey image gave a 258-byte stream where the JPEG had 166 bytes
    (measured 2026-11-11). Small picture crops and coarse background
    layers are such images.
    """
    with Image.open(io.BytesIO(jpeg_data), formats=("JPEG",)) as decoded:
        target = _psnr_db(image, decoded)
    best: bytes | None
    if math.isinf(target):
        # The JPEG stream is exact (a flat image). Match it with a
        # lossless stream.
        best = _jpeg2000_bytes(image, rate=None)
    else:
        floor_db = target - _PSNR_MATCH_TOLERANCE_DB
        raw_bytes = image.size[0] * image.size[1] * len(image.getbands())
        start_rate = raw_bytes / max(1, len(jpeg_data))
        first = _probe_rate(image, start_rate, floor_db)
        if first is None or not first[1]:
            return None
        best, ok_rate, fail_rate = _bracket_rate(image, floor_db, first[0], start_rate)
        if fail_rate is not None:
            best = _bisect_rate(image, floor_db, best, ok_rate, fail_rate)
    if best is None or len(best) >= len(jpeg_data):
        return None
    return best


def _encode_bg(
    image: Image.Image,
    *,
    bg_codec: BgCodec,
    jpeg_quality: int,
    subsampling: int = _JPEG_SUBSAMPLING_444,
    jpeg_encoder: JpegEncoder = "auto",
) -> tuple[bytes, Any]:
    """Return (data, pikepdf /Filter value) for a continuous-tone layer.

    A JPEG stream is stored as :func:`_store_jpeg` decides: plain, or under
    Flate when that is smaller. ``bg_codec='jpeg2000'`` gives the smallest
    JPEG 2000 stream that reaches the PSNR of JPEG at ``jpeg_quality`` and
    ``subsampling`` on this image. It keeps the stored JPEG stream when JPEG
    2000 is not smaller than it, or when OpenJPEG is unavailable in the
    current Pillow build. ``jpeg_encoder`` selects the JPEG encoder (see
    :func:`_jpeg_stream`). A stored JPEG layer is counted by its encoder
    (see :func:`take_jpeg_encoder_counts`).
    """
    jpeg_data, encoder = _jpeg_stream(
        image, jpeg_quality, subsampling=subsampling, jpeg_encoder=jpeg_encoder
    )
    stored = _store_jpeg(jpeg_data)
    if bg_codec == "jpeg2000":
        data = _jpeg2000_matched(image, jpeg_data)
        if data is not None and len(data) < len(stored[0]):
            return data, pikepdf.Name.JPXDecode
    _count_jpeg_layer(encoder)
    return stored


def _store_jpeg(jpeg_data: bytes) -> tuple[bytes, Any]:
    """Return (data, pikepdf /Filter value) for a JPEG stream.

    The stream goes under Flate (``[/FlateDecode /DCTDecode]``) when that is
    at least :data:`FLATE_WRAP_MIN_SAVING` smaller, else it stays a plain
    ``/DCTDecode`` stream. Flate is lossless, so the pixels do not change.
    The output is deterministic for a given zlib version.
    """
    wrapped = zlib.compress(jpeg_data, _FLATE_LEVEL)
    if len(wrapped) <= len(jpeg_data) * (1.0 - FLATE_WRAP_MIN_SAVING):
        return wrapped, pikepdf.Array([pikepdf.Name.FlateDecode, pikepdf.Name.DCTDecode])
    return jpeg_data, pikepdf.Name.DCTDecode


def _pack_1bit_msb(mask: Image.Image) -> bytes:
    """Return mask bytes in PDF-expected MSB-first 1-bit-per-pixel layout."""
    m = mask.convert("1")
    return m.tobytes()  # PIL stores 1-bit images MSB-first, padded to byte per row


def _make_stream(pdf: pikepdf.Pdf, **kwargs: Any) -> pikepdf.Stream:
    data = kwargs.pop("data")
    return pdf.make_stream(data, **kwargs)


#: The smallest side of a mask that is coded as JBIG2: the decode check
#: puts the mask on a page of one point per pixel, and a PDF page side is
#: at least 3 units (pikepdf refuses less).
_JBIG2_MIN_SIDE_PX = 3


def _mask_kwargs(mask: Image.Image, *, as_image_mask: bool) -> dict[str, Any]:
    """Return the image dictionary of a mask XObject (without /Filter)."""
    kwargs: dict[str, Any] = {
        "Type": pikepdf.Name.XObject,
        "Subtype": pikepdf.Name.Image,
        "Width": mask.size[0],
        "Height": mask.size[1],
        "BitsPerComponent": 1,
    }
    if as_image_mask:
        kwargs["ImageMask"] = True
        kwargs["Decode"] = pikepdf.Array([1, 0])  # invert: mask bit 1 = painted
    else:
        kwargs["ColorSpace"] = pikepdf.Name.DeviceGray
        kwargs["Decode"] = pikepdf.Array([0, 1])
    return kwargs


def _flate_mask_stream(
    pdf: pikepdf.Pdf, mask: Image.Image, *, as_image_mask: bool
) -> pikepdf.Stream:
    """Return the mask as a Flate stream: the exact bits, the fallback of every JBIG2 failure."""
    data = zlib.compress(_pack_1bit_msb(mask), level=9)
    kwargs = _mask_kwargs(mask, as_image_mask=as_image_mask)
    return _make_stream(pdf, data=data, Filter=pikepdf.Name.FlateDecode, **kwargs)


def _jbig2_matches_mask(data: bytes, mask: Image.Image) -> bool:
    """Return True when ``data`` (JBIG2) decodes to exactly the pixels of ``mask``.

    pdfium decodes the stream with its own JBIG2 decoder, the decoder that
    a reader uses: the stream goes into a one-image PDF as a 1-bit
    DeviceGray image of the mask size, and pdfium returns the decoded image
    (``FPDFImageObj_GetBitmap``, an 8-bit grey bitmap; no page render and
    no resampling). Every pixel must be 255 where the mask bit is 1 and 0
    where it is 0. A decode error is a failed check.

    This is the check of the in-place path (``inplace._render_identical``:
    pdfium output against the exact source pixels), without the two page
    renders: on a 2550 x 3300 text mask the decode takes about 58 ms, the
    two renders about 258 ms (measured 2026-11-12).
    """
    import pypdfium2.raw as pdfium_c  # noqa: PLC0415 - worker only

    from hankpdf.engine._pdfium import open_document  # noqa: PLC0415 - worker only

    width, height = mask.size
    try:
        with pikepdf.new() as scratch:
            obj = _make_stream(
                scratch,
                data=data,
                Filter=pikepdf.Name.JBIG2Decode,
                **_mask_kwargs(mask, as_image_mask=False),
            )
            page = scratch.add_blank_page(page_size=(width, height))
            page.obj["/Resources"] = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=obj))
            page.obj["/Contents"] = scratch.make_stream(
                f"q {width} 0 0 {height} 0 0 cm /Im0 Do Q".encode()
            )
            scratch_pdf = save_pdf(scratch)
        with open_document(scratch_pdf) as doc:
            pdf_page = doc[0]
            try:
                images = list(pdf_page.get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE]))
                if len(images) != 1:
                    return False
                bitmap = images[0].get_bitmap(render=False)
                try:
                    decoded = bitmap.to_numpy()
                    if decoded.ndim == 3:  # noqa: PLR2004 - a bitmap with channels
                        decoded = decoded[..., 0]
                    if decoded.shape != (height, width):
                        return False
                    ink = np.asarray(mask, dtype=bool)
                    white = decoded == 255  # noqa: PLR2004 - DeviceGray, Decode [0 1]
                    return bool(np.array_equal(white, ink) and not np.any(decoded[~white]))
                finally:
                    bitmap.close()
            finally:
                pdf_page.close()
    except Exception:  # noqa: BLE001 - any failure to decode refuses the stream
        return False


def _checked_jbig2(mask: Image.Image) -> bytes | None:
    """Return the JBIG2 stream of ``mask`` when it is proved to be the mask, else None.

    A missing binary returns None with no page code (the job-wide warning
    ``jbig2enc-unavailable-using-flate-fallback`` names it). An encoder
    error records :data:`FALLBACK_JBIG2_TO_FLATE`. An output that exits 0
    but fails layer 1 (:func:`check_generic_region_stream`: the segment
    types of lossless generic region coding only, the page and region the
    size of the mask) or layer 2 (:func:`_jbig2_matches_mask`: pdfium
    decodes it to exactly the mask) records
    :data:`FALLBACK_JBIG2_REJECTED`. The stream is never embedded then.

    A mask with a side under :data:`_JBIG2_MIN_SIDE_PX` is Flate with no
    page code: the decode check cannot run on it (a PDF page is at least 3
    units), and its Flate stream is a few bytes.
    """
    if min(mask.size) < _JBIG2_MIN_SIDE_PX:
        return None
    try:
        data = encode_1bit_jbig2(mask)
    except FileNotFoundError:
        return None
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        _record_fallback(FALLBACK_JBIG2_TO_FLATE)
        return None
    try:
        check_generic_region_stream(data, mask.size)
    except Jbig2StreamError:
        _record_fallback(FALLBACK_JBIG2_REJECTED)
        return None
    if not _jbig2_matches_mask(data, mask):
        _record_fallback(FALLBACK_JBIG2_REJECTED)
        return None
    return data


def _encode_mask_xobject(
    pdf: pikepdf.Pdf,
    mask: Image.Image,
    *,
    as_image_mask: bool,
) -> pikepdf.Stream:
    """Encode a 1-bit mask as a PDF Image XObject.

    ``as_image_mask=True`` sets ``/ImageMask true`` — the mask is painted in
    the current fill color (no color space needed). ``False`` builds a
    regular 1-bit grayscale image suitable for use as an ``/SMask``.

    The mask is JBIG2 (lossless generic region coding) only when
    :func:`_checked_jbig2` proves the stream; else it is Flate. The mask
    holds all the text of the page, so a wrong stream is never embedded.
    """
    data = _checked_jbig2(mask)
    if data is None:
        return _flate_mask_stream(pdf, mask, as_image_mask=as_image_mask)
    kwargs = _mask_kwargs(mask, as_image_mask=as_image_mask)
    return _make_stream(pdf, data=data, Filter=pikepdf.Name.JBIG2Decode, **kwargs)


# ── The XObject names the composer emits ─────────────────────────────────
#
# One public catalog, for the tests and for tools that check a recomposed
# page. Fixed names: BG (the background layer image), MASK (the ink mask
# that covers the full page), IM (the one image of a photo-only page).
# Numbered families: INK<k> (an ink-colour mask, cropped to its marks; issue
# 50) and PIC<k> (a cropped continuous-tone picture; ARCHITECTURE 4.3.1).
COMPOSED_FIXED_NAMES: frozenset[str] = frozenset({"BG", "MASK", "IM"})
COMPOSED_NAME_FAMILIES: dict[str, str] = {
    "INK": "ink-colour mask (/ImageMask, cropped)",
    "PIC": "picture crop (continuous tone)",
}
_FAMILY_NAME = re.compile(r"^(INK|PIC)(0|[1-9][0-9]*)$")


def is_composed_xobject_name(name: str) -> bool:
    """Return True for an XObject name that the composer emits (with or without the slash)."""
    bare = str(name).removeprefix("/")
    return bare in COMPOSED_FIXED_NAMES or _FAMILY_NAME.match(bare) is not None


@dataclass(frozen=True)
class PlacedPicture:
    """A cropped continuous-tone picture and its place on the page, in points.

    ``x_pt`` and ``y_pt`` are the lower-left corner in PDF user space.
    ``image`` is RGB or L and is encoded as it is (no resize).
    """

    image: Image.Image
    x_pt: float
    y_pt: float
    width_pt: float
    height_pt: float


def crop_pictures(
    raster: Image.Image,
    boxes: Sequence[PictureBox],
    *,
    render_dpi: float,
    target_dpi: float,
    page_width_pt: float,
    page_height_pt: float,
    force_grayscale: bool = False,
) -> list[PlacedPicture]:
    """Crop each picture box out of ``raster`` and resize it to ``target_dpi``.

    The crop is never upsampled: ``target_dpi`` above ``render_dpi`` keeps
    the render resolution. A crop with no colour is greyscale.
    """
    scale = min(1.0, target_dpi / render_dpi)
    raster_w, raster_h = raster.size
    sx = page_width_pt / raster_w
    sy = page_height_pt / raster_h
    out: list[PlacedPicture] = []
    for box in boxes:
        crop = raster.crop((box.x0, box.y0, box.x1, box.y1)).convert("RGB")
        if force_grayscale or is_effectively_monochrome(crop):
            crop = crop.convert("L")
        size = (max(1, round(box.width * scale)), max(1, round(box.height * scale)))
        if size != crop.size:
            crop = crop.resize(size, Image.Resampling.LANCZOS)
        out.append(
            PlacedPicture(
                image=crop,
                x_pt=box.x0 * sx,
                y_pt=(raster_h - box.y1) * sy,
                width_pt=box.width * sx,
                height_pt=box.height * sy,
            )
        )
    return out


def _picture_xobjects(
    pdf: pikepdf.Pdf,
    pictures: Sequence[PlacedPicture],
    *,
    codec: BgCodec,
    jpeg_quality: int,
    subsampling: int,
    jpeg_encoder: JpegEncoder = "auto",
) -> tuple[dict[str, pikepdf.Stream], str]:
    """Encode the pictures. Return their XObjects by name and the content operators."""
    xobjects: dict[str, pikepdf.Stream] = {}
    ops: list[str] = []
    for k, pic in enumerate(pictures):
        grey = pic.image.mode == "L"
        prepared = pic.image if grey else pic.image.convert("RGB")
        data, filter_name = _encode_bg(
            prepared,
            bg_codec=codec,
            jpeg_quality=jpeg_quality,
            subsampling=subsampling,
            jpeg_encoder=jpeg_encoder,
        )
        name = f"PIC{k}"
        xobjects[f"/{name}"] = _make_stream(
            pdf,
            data=data,
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Image,
            Width=prepared.size[0],
            Height=prepared.size[1],
            ColorSpace=pikepdf.Name.DeviceGray if grey else pikepdf.Name.DeviceRGB,
            BitsPerComponent=8,
            Filter=filter_name,
        )
        ops.append(
            f"q {pic.width_pt:.4f} 0 0 {pic.height_pt:.4f} {pic.x_pt:.4f} {pic.y_pt:.4f} cm "
            f"/{name} Do Q\n"
        )
    return xobjects, "".join(ops)


def _ink_xobjects(
    pdf: pikepdf.Pdf,
    layers: Sequence[InkLayer],
    *,
    page_width_pt: float,
    page_height_pt: float,
) -> tuple[dict[str, pikepdf.Stream], str]:
    """Encode one ``/ImageMask`` per ink layer. Return the XObjects and the operators.

    The layer with the most pixels covers the full page. Every other layer
    is cropped to the bounding box of its pixels and placed there, so a
    small coloured mark costs a small stream. The layers are painted in the
    given order (lighter inks first; see :func:`hankpdf.engine.ink.split_ink`).
    """
    xobjects: dict[str, pikepdf.Stream] = {}
    ops: list[str] = []
    if not layers:
        return xobjects, ""
    largest = max(range(len(layers)), key=lambda k: layers[k].pixels)
    for k, layer in enumerate(layers):
        h, w = layer.mask.shape
        if k == largest:
            x0, y0, x1, y1 = 0, 0, w, h
        else:
            ys = np.flatnonzero(layer.mask.any(axis=1))
            xs = np.flatnonzero(layer.mask.any(axis=0))
            if ys.size == 0:
                continue
            x0, y0, x1, y1 = int(xs[0]), int(ys[0]), int(xs[-1]) + 1, int(ys[-1]) + 1
        crop = Image.fromarray(layer.mask[y0:y1, x0:x1]).convert("1")
        name = "MASK" if k == largest else f"INK{k}"
        xobjects[f"/{name}"] = _encode_mask_xobject(pdf, crop, as_image_mask=True)
        sx, sy = page_width_pt / w, page_height_pt / h
        r, g, b = (c / 255.0 for c in layer.color)
        ops.append(
            f"q {r:.4f} {g:.4f} {b:.4f} rg\n"
            f"{(x1 - x0) * sx:.4f} 0 0 {(y1 - y0) * sy:.4f} {x0 * sx:.4f} {(h - y1) * sy:.4f} cm "
            f"/{name} Do Q\n"
        )
    return xobjects, "".join(ops)


def _new_page_pdf(width_pt: float, height_pt: float) -> tuple[pikepdf.Pdf, Any]:
    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(width_pt, height_pt))
    return pdf, pdf.pages[0]


def _save(pdf: pikepdf.Pdf) -> bytes:
    return save_pdf(pdf)


def _single_layer(mask: Image.Image, color: tuple[int, int, int]) -> tuple[InkLayer, ...]:
    """Return ``mask`` painted in one ``color`` as one ink layer."""
    arr = np.asarray(mask.convert("1"), dtype=bool)
    return (InkLayer(mask=arr, color=color, pixels=int(arr.sum())),)


def compose_mrc_page(
    *,
    foreground: Image.Image,  # noqa: ARG001 — reserved for Phase-2 per-region color
    foreground_color: tuple[int, int, int],
    mask: Image.Image,
    background: Image.Image,
    page_width_pt: float,
    page_height_pt: float,
    bg_jpeg_quality: int = _JPEG_QUALITY_BG,
    bg_color_mode: BgColorMode = "rgb",
    bg_codec: BgCodec = "jpeg",
    bg_subsampling: int = _JPEG_SUBSAMPLING_444,
    pictures: Sequence[PlacedPicture] = (),
    ink_layers: Sequence[InkLayer] = (),
    jpeg_encoder: JpegEncoder = "auto",
) -> bytes:
    """Build a mixed-content (MRC) PDF page: background + masked foreground.

    ``pictures`` are drawn over the background and under the mask, with the
    codec, quality and chroma of the background. ``ink_layers``, when given,
    replace ``mask`` and ``foreground_color``: one mask per ink colour.
    """
    pdf, page = _new_page_pdf(page_width_pt, page_height_pt)

    # --- Background image XObject (JPEG or JPEG2000) ---
    if bg_color_mode == "grayscale":
        bg_prepared = background.convert("L")
        bg_color_space = pikepdf.Name.DeviceGray
    else:
        bg_prepared = background.convert("RGB")
        bg_color_space = pikepdf.Name.DeviceRGB
    bg_data, bg_filter = _encode_bg(
        bg_prepared,
        bg_codec=bg_codec,
        jpeg_quality=bg_jpeg_quality,
        subsampling=bg_subsampling,
        jpeg_encoder=jpeg_encoder,
    )
    bg_xobj = _make_stream(
        pdf,
        data=bg_data,
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Image,
        Width=bg_prepared.size[0],
        Height=bg_prepared.size[1],
        ColorSpace=bg_color_space,
        BitsPerComponent=8,
        Filter=bg_filter,
    )

    # --- Mask XObjects painted as /ImageMask: no separate foreground image ---
    ink_xobjects, ink_ops = _ink_xobjects(
        pdf,
        ink_layers or _single_layer(mask, foreground_color),
        page_width_pt=page_width_pt,
        page_height_pt=page_height_pt,
    )
    pic_xobjects, pic_ops = _picture_xobjects(
        pdf,
        pictures,
        codec=bg_codec,
        jpeg_quality=bg_jpeg_quality,
        subsampling=bg_subsampling,
        jpeg_encoder=jpeg_encoder,
    )
    page.Resources = pikepdf.Dictionary(
        XObject=pikepdf.Dictionary({"/BG": bg_xobj, **ink_xobjects, **pic_xobjects}),
    )

    # PDF content stream: paint background full-page, then the pictures, then
    # each ink mask in its own colour (image mask → current fill).
    ops = (f"q {page_width_pt} 0 0 {page_height_pt} 0 0 cm /BG Do Q\n{pic_ops}{ink_ops}").encode(
        "ascii"
    )
    page.Contents = pdf.make_stream(ops)
    return _save(pdf)


def compose_text_only_page(
    *,
    mask: Image.Image,
    foreground_color: tuple[int, int, int],
    paper_color: tuple[int, int, int] = (255, 255, 255),
    page_width_pt: float,
    page_height_pt: float,
    pictures: Sequence[PlacedPicture] = (),
    picture_codec: BgCodec = "jpeg",
    picture_jpeg_quality: int = _JPEG_QUALITY_BG,
    picture_subsampling: int = _JPEG_SUBSAMPLING_444,
    ink_layers: Sequence[InkLayer] = (),
    jpeg_encoder: JpegEncoder = "auto",
) -> bytes:
    """Text-only page: solid paper color + JBIG2 ink mask. No bg image XObject.

    ``pictures`` are drawn over the paper and under the mask. ``ink_layers``,
    when given, replace ``mask`` and ``foreground_color``: one mask per ink
    colour, all over the one paper rectangle.
    """
    pdf, page = _new_page_pdf(page_width_pt, page_height_pt)
    ink_xobjects, ink_ops = _ink_xobjects(
        pdf,
        ink_layers or _single_layer(mask, foreground_color),
        page_width_pt=page_width_pt,
        page_height_pt=page_height_pt,
    )
    pic_xobjects, pic_ops = _picture_xobjects(
        pdf,
        pictures,
        codec=picture_codec,
        jpeg_quality=picture_jpeg_quality,
        subsampling=picture_subsampling,
        jpeg_encoder=jpeg_encoder,
    )
    page.Resources = pikepdf.Dictionary(
        XObject=pikepdf.Dictionary({**ink_xobjects, **pic_xobjects})
    )

    pr, pg, pb = (c / 255.0 for c in paper_color)
    ops = (
        # Paper: filled rectangle over the full page in paper color.
        f"q {pr:.4f} {pg:.4f} {pb:.4f} rg\n"
        f"0 0 {page_width_pt} {page_height_pt} re f Q\n"
        # Pictures, then the ink masks, each in its own colour.
        f"{pic_ops}{ink_ops}"
    ).encode("ascii")
    page.Contents = pdf.make_stream(ops)
    return _save(pdf)


def compose_blank_page(
    *,
    paper_color: tuple[int, int, int],
    page_width_pt: float,
    page_height_pt: float,
) -> bytes:
    """Blank page: one rectangle in the paper colour. No image XObject."""
    pdf, page = _new_page_pdf(page_width_pt, page_height_pt)
    pr, pg, pb = (c / 255.0 for c in paper_color)
    page.Contents = pdf.make_stream(
        (f"q {pr:.4f} {pg:.4f} {pb:.4f} rg\n0 0 {page_width_pt} {page_height_pt} re f Q\n").encode(
            "ascii"
        )
    )
    return _save(pdf)


def compose_photo_only_page(
    *,
    raster: Image.Image,
    page_width_pt: float,
    page_height_pt: float,
    target_dpi: float,
    jpeg_quality: int = _JPEG_QUALITY_BG,
    subsampling: int = _JPEG_SUBSAMPLING_444,
    bg_color_mode: BgColorMode = "rgb",
    bg_codec: BgCodec = "jpeg",
    jpeg_encoder: JpegEncoder = "auto",
) -> bytes:
    """Photo-only page: single full-page JPEG or JPEG2000. No mask.

    The image is ``max(1, round(page_pt * target_dpi / 72))`` pixels on each
    axis. ``target_dpi`` may be fractional.
    """
    pdf, page = _new_page_pdf(page_width_pt, page_height_pt)

    target_w = max(1, round(page_width_pt * target_dpi / 72))
    target_h = max(1, round(page_height_pt * target_dpi / 72))
    if bg_color_mode == "grayscale":
        resized = raster.convert("L").resize((target_w, target_h), Image.Resampling.LANCZOS)
        color_space = pikepdf.Name.DeviceGray
    else:
        resized = raster.convert("RGB").resize((target_w, target_h), Image.Resampling.LANCZOS)
        color_space = pikepdf.Name.DeviceRGB
    data, filter_name = _encode_bg(
        resized,
        bg_codec=bg_codec,
        jpeg_quality=jpeg_quality,
        subsampling=subsampling,
        jpeg_encoder=jpeg_encoder,
    )
    xobj = _make_stream(
        pdf,
        data=data,
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Image,
        Width=resized.size[0],
        Height=resized.size[1],
        ColorSpace=color_space,
        BitsPerComponent=8,
        Filter=filter_name,
    )
    page.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(IM=xobj))
    page.Contents = pdf.make_stream(
        f"q {page_width_pt} 0 0 {page_height_pt} 0 0 cm /IM Do Q\n".encode("ascii"),
    )
    return _save(pdf)
