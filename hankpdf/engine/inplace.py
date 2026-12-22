"""In-place image recompression.

This module is the third page fate of the engine, beside MRC (rasterize the
page and rebuild it) and the verbatim copy. The page keeps its content
stream, its fonts, its marked content and its structure. Only the streams
of its image XObjects change.

The work has two halves:

1. The page worker (:func:`plan_inplace_page`) runs on the one-page slice
   of the source. It finds every image that the page draws, with the
   effective DPI of each placement (:mod:`hankpdf.engine.geometry`). An
   image is sized for the use that needs the most pixels (the smallest
   DPI), and it is downsampled only when every reference to it is known
   (:func:`_image_uses`). For each image it decides ``replace`` or
   ``keep`` and, for ``replace``, encodes the new stream and proves it on
   a pdfium render (:func:`_prove_identical`, :func:`_prove_floor`). It
   returns one :class:`ImageUpdate` record per image object. A record
   names the image by its resource path from the page, for example
   ``("Fm1", "Im3")``, never by an object number of the slice.
2. The parent applies the records to the SOURCE document. First
   :func:`veto_unaccepted` turns into ``keep`` every change that an
   output page that reaches the object did not accept. Then
   :func:`apply_image_updates` resolves the same path on the source page,
   with dictionary lookups only. An image that many pages share is one
   object; it is replaced once and stays shared. When pages disagree
   about one object, the parent keeps the original if any page said
   ``keep``. Otherwise it takes the replacement with the most pixels, so
   an image that one page places small and another page places large
   serves the large placement.

Every decode runs in the page worker. The worker reads ``/Width`` and
``/Height`` from the image dictionary and refuses an image over
:data:`hankpdf._limits.MAX_BOMB_PIXELS` before any decode. A failure on one
image keeps that image with a counted reason; it never fails the page.

Every image that is not replaced gets a reason code. The codes are a closed
set (:data:`KEEP_REASONS`); they hold no text from the input.
"""

from __future__ import annotations

import hashlib
import io
import math
import subprocess
import time
import warnings
import zlib
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from decimal import Decimal
from functools import cache, partial
from typing import Final, Literal

import numpy as np
import pikepdf
import pypdfium2 as pdfium
from PIL import Image

from hankpdf._limits import MAX_BOMB_PIXELS
from hankpdf._pillow_hardening import ensure_capped
from hankpdf.engine._numbers import MAX_DECIMAL_EXPONENT, bounded_int
from hankpdf.engine._pdfium import open_document
from hankpdf.engine._save import save_pdf
from hankpdf.engine.codecs.jbig2 import _resolve_jbig2_bin, encode_1bit_jbig2
from hankpdf.engine.codecs.pillow_jpeg import encode_jpeg
from hankpdf.engine.geometry import (
    FORM_DEPTH_LIMIT,
    PageGeometry,
    PlacedImage,
    scan_page_geometry,
)
from hankpdf.engine.proof_sampling import sample_proof_image
from hankpdf.engine.render_plan import MIN_RASTER_LONG_SIDE_PX
from hankpdf.engine.sanitize import resolve_inherited
from hankpdf.exceptions import TotalTimeoutError
from hankpdf.types import CompressOptions

ensure_capped()

# ---------------------------------------------------------------------------
# Reason codes (closed set, kebab-case, no input-derived text)
# ---------------------------------------------------------------------------

KEEP_JBIG2_INPUT: Final = "jbig2-input"
KEEP_JPX_INPUT: Final = "jpx-input"
KEEP_UNSUPPORTED_FILTER: Final = "unsupported-filter"
KEEP_UNSUPPORTED_CCITT: Final = "unsupported-ccitt-parameters"
KEEP_JPEG_COLOR_TRANSFORM: Final = "jpeg-color-transform-parameter"
KEEP_BIT_DEPTH: Final = "unsupported-bit-depth"
KEEP_INDEXED: Final = "indexed-colour-space"
KEEP_SEPARATION: Final = "separation-colour-space"
KEEP_LAB: Final = "lab-colour-space"
KEEP_COLOUR_SPACE: Final = "unsupported-colour-space"
KEEP_DECODE_ARRAY: Final = "non-default-decode"
KEEP_COLOUR_KEY_MASK: Final = "colour-key-mask"
KEEP_ATTACHED_MASK: Final = "attached-mask"
KEEP_INLINE: Final = "inline-image"
KEEP_OVER_PIXEL_LIMIT: Final = "over-pixel-limit"
KEEP_INVALID_DICTIONARY: Final = "invalid-image-dictionary"
KEEP_DECODED_SIZE: Final = "decoded-size-mismatch"
KEEP_DECODE_ERROR: Final = "decode-error"
# The JPEG encoder failed at every quality that the search tried.
KEEP_ENCODE_ERROR: Final = "encode-error"
KEEP_AT_TARGET_QUALITY: Final = "jpeg-at-target-quality"
KEEP_QUALITY_FLOOR: Final = "quality-floor-not-met"
KEEP_NOT_SMALLER: Final = "not-smaller"
KEEP_RENDER_CHECK: Final = "render-check-failed"
KEEP_JBIG2_UNAVAILABLE: Final = "jbig2-unavailable"
KEEP_JBIG2_FAILED: Final = "jbig2-encode-failed"
KEEP_SMASK_UNSUPPORTED: Final = "smask-unsupported"
KEEP_SMASK_SHARED: Final = "smask-shared"
KEEP_USED_AS_MASK: Final = "image-used-as-mask"
KEEP_SOURCE_MISMATCH: Final = "source-mismatch"
KEEP_PAGE_SCAN_LIMIT: Final = "resource-walk-limit"
KEEP_FILTER_CHAIN: Final = "unsupported-filter-chain"
KEEP_HEADER_SIZE: Final = "header-size-mismatch"
# The pdfium proof drew nothing: the render of the source image equals the
# empty page on a white and on a black backdrop, so it proves nothing.
KEEP_RENDER_EMPTY: Final = "render-proof-empty"
# The page that sent the record was refused by the last page check (or is
# not an in-place page in the output): its replacement is not applied.
KEEP_PAGE_REFUSED: Final = "page-check-refused"
# Another output page reaches the image object and did not accept the
# change (a verbatim page, a refused page, a page that shows the image
# through content that the scan does not walk, a rebuilt page whose kept
# keys still name it).
KEEP_SHARED_VETO: Final = "shared-with-unchanged-page"
# The parent could not compute which pages reach which image (the walk of
# hankpdf.engine.shared_bytes used up its budget): no shared change is safe.
KEEP_REACH_UNKNOWN: Final = "shared-reach-unknown"
# The page names more distinct image objects than PAGE_IMAGE_MAX_OBJECTS:
# none of them is decided (the page sends no vote for them).
KEEP_PAGE_IMAGE_LIMIT: Final = "page-image-limit"
# The parent holds at most DOCUMENT_RECORD_MAX records; the records of a
# page past that are not kept (the page sends no vote).
KEEP_RECORD_BUDGET: Final = "document-record-limit"

KEEP_REASONS: Final = frozenset(
    {
        KEEP_JBIG2_INPUT,
        KEEP_JPX_INPUT,
        KEEP_UNSUPPORTED_FILTER,
        KEEP_UNSUPPORTED_CCITT,
        KEEP_JPEG_COLOR_TRANSFORM,
        KEEP_BIT_DEPTH,
        KEEP_INDEXED,
        KEEP_SEPARATION,
        KEEP_LAB,
        KEEP_COLOUR_SPACE,
        KEEP_DECODE_ARRAY,
        KEEP_COLOUR_KEY_MASK,
        KEEP_ATTACHED_MASK,
        KEEP_INLINE,
        KEEP_OVER_PIXEL_LIMIT,
        KEEP_INVALID_DICTIONARY,
        KEEP_DECODED_SIZE,
        KEEP_DECODE_ERROR,
        KEEP_ENCODE_ERROR,
        KEEP_AT_TARGET_QUALITY,
        KEEP_QUALITY_FLOOR,
        KEEP_NOT_SMALLER,
        KEEP_RENDER_CHECK,
        KEEP_JBIG2_UNAVAILABLE,
        KEEP_JBIG2_FAILED,
        KEEP_SMASK_UNSUPPORTED,
        KEEP_SMASK_SHARED,
        KEEP_USED_AS_MASK,
        KEEP_SOURCE_MISMATCH,
        KEEP_PAGE_SCAN_LIMIT,
        KEEP_FILTER_CHAIN,
        KEEP_HEADER_SIZE,
        KEEP_RENDER_EMPTY,
        KEEP_PAGE_REFUSED,
        KEEP_SHARED_VETO,
        KEEP_REACH_UNKNOWN,
        KEEP_PAGE_IMAGE_LIMIT,
        KEEP_RECORD_BUDGET,
    }
)

# What a replacement did (recorded on ``replace`` records; not counted as skips).
REPLACE_JPEG_REQUANTISED: Final = "jpeg-requantised"
REPLACE_JPEG_DOWNSAMPLED: Final = "jpeg-downsampled"
REPLACE_LOSSLESS_TO_JPEG: Final = "lossless-to-jpeg"
REPLACE_LOSSLESS_REDEFLATED: Final = "lossless-redeflated"
REPLACE_JBIG2: Final = "bitonal-to-jbig2"
# A lossless image with at most 256 colours, written as an Indexed image
# (lossless; the indices map back to the source samples).
REPLACE_LOSSLESS_TO_INDEXED: Final = "lossless-to-indexed"
# A lossless image quantised to at most 256 colours under the guard,
# written as an Indexed image.
REPLACE_LOSSLESS_TO_QUANTISED: Final = "lossless-to-quantised-indexed"
# The replacements whose samples differ from the source samples.
LOSSY_REASONS: Final = frozenset(
    {
        REPLACE_JPEG_REQUANTISED,
        REPLACE_JPEG_DOWNSAMPLED,
        REPLACE_LOSSLESS_TO_JPEG,
        REPLACE_LOSSLESS_TO_QUANTISED,
    }
)

# ---------------------------------------------------------------------------
# Tunables
# ---------------------------------------------------------------------------

# Downsample when the largest effective DPI of an image is above this
# multiple of the target DPI. Below it the saving is small and every
# resample costs detail.
DOWNSAMPLE_TRIGGER: Final = 1.5
# A downsample never takes the long side of an image below
# render_plan.MIN_RASTER_LONG_SIDE_PX (512 px), and a page whose box long
# side at the target DPI is below it gets no downsample (see _target_size).
_PT_PER_INCH: Final = 72.0
# Re-quantise a JPEG without downsampling only when its estimated quality
# is at least this many points above the target quality. Closer than this,
# the size gain is small and a second JPEG generation still loses detail.
REQUANTISE_MARGIN: Final = 10
# A lossless image becomes JPEG only when the JPEG stream is at least this
# much smaller than the best lossless stream.
JPEG_MIN_GAIN: Final = 0.10
# A bitonal image becomes JBIG2 only when the stream is at least this much
# smaller than the source stream.
JBIG2_MIN_GAIN: Final = 0.05
# The quality range of the JPEG search. The SSIM floor of the mode decides
# where in the range the search stops. Below the minimum, block artefacts in
# flat areas grow faster than greyscale SSIM shows them.
JPEG_MIN_QUALITY: Final = 20
JPEG_MAX_QUALITY: Final = 95
# Standard mode can use a coarser chroma table while leaving all luminance
# coefficients at the quality that already passed. The colour tile guard
# still measures the decoded result of each candidate.
_MIN_CHROMA_QUALITY: Final = 15
# A new JPEG stream is also stored with an outer /FlateDecode when that
# saves at least this fraction of its bytes (the entropy coder of a JPEG
# leaves repeated byte runs in large flat areas). The Flate layer is
# lossless.
FLATE_OVER_JPEG_MIN_GAIN: Final = 0.02

# Candidate choice on an image-only page (hankpdf/__init__.py): when the
# MRC route is one continuous-tone image of the whole page, the in-place
# page still wins when it is at most this much larger. It re-encodes the
# source pixels once; the MRC route resamples them through a render first.
ONE_IMAGE_PAGE_ALLOWANCE: Final = 1.10

# The per-image quality floor and the target DPI of each mode are in
# hankpdf.engine.profile.resolve_inplace_profile (one place, pinned by a test).

# The continuous-tone test (see :func:`is_continuous_tone`).
CONTINUOUS_MIN_COLOURS: Final = 256
CONTINUOUS_MAX_FLAT_FRACTION: Final = 0.5
# The test reads at most this many pixels: rows are sampled evenly above it.
# This bounds the time of the test only; the image itself is never cut.
CONTINUOUS_SAMPLE_PIXELS: Final = 4_000_000

# The render check renders at most this many pixels at once. A larger
# image is rendered in native horizontal bands and reduced on a common grid.
RENDER_CHECK_MAX_PIXELS: Final = 16_000_000

# The resource walk that runs when the content scan is incomplete visits
# at most this many XObject entries. The walk then stops; the images that
# it did not reach stay as they are (counted as ``resource-walk-limit``).
RESOURCE_WALK_MAX_ENTRIES: Final = 10_000

# The reference-site walk of rule 2 (:func:`_image_uses`) reads at most
# this many dictionary and array entries of the page slice; past it no
# image of the page is downsampled. The same budget as the document walk
# of hankpdf.engine.shared_bytes (SHARED_WALK_MAX_ENTRIES), which reads the
# whole document once. Measured 2026-11-12 on the seven public corpus
# files (302 pages): the largest page slice needs 2,148 entries (18 ms), so
# the budget is more than 100 times a real page.
USE_WALK_MAX_ENTRIES: Final = 250_000

# A page whose content draws more distinct image objects than this decides
# none of them (``page-image-limit``): the records of one page cross the
# process boundary and the parent holds them. The same limit as the
# resource walk of an incomplete scan (RESOURCE_WALK_MAX_ENTRIES).
PAGE_IMAGE_MAX_OBJECTS: Final = RESOURCE_WALK_MAX_ENTRIES

# The parent keeps at most this many image records for the whole run
# (hankpdf/__init__.py). A record is about 400 bytes in the parent
# (measured), so the bound is about 100 MB. The
# records of a page past it are not kept: the page then votes for no
# change and the parent keeps every image it reaches
# (``document-record-limit``).
DOCUMENT_RECORD_MAX: Final = 250_000

_LOSSLESS_FILTERS: Final = frozenset(
    {"/FlateDecode", "/LZWDecode", "/RunLengthDecode", "/ASCII85Decode", "/ASCIIHexDecode"}
)
_DCT: Final = "/DCTDecode"
_CCITT: Final = "/CCITTFaxDecode"
_KNOWN_FILTERS: Final = _LOSSLESS_FILTERS | {_DCT, _CCITT}

# IJG standard luminance quantisation table (ITU-T T.81 annex K).
_IJG_LUMA: Final = (
    16, 11, 10, 16, 24, 40, 51, 61, 12, 12, 14, 19, 26, 58, 60, 55,
    14, 13, 16, 24, 40, 57, 69, 56, 14, 17, 22, 29, 51, 87, 80, 62,
    18, 22, 37, 56, 68, 109, 103, 77, 24, 35, 55, 64, 81, 104, 113, 92,
    49, 64, 78, 87, 103, 121, 120, 101, 72, 92, 95, 98, 112, 100, 103, 99,
)  # fmt: skip

Decision = Literal["replace", "keep"]
Role = Literal["image", "mask"]
EntryValue = int | float | bool | str | tuple[float, ...]


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StreamEdit:
    """The new content of one image stream.

    The records cross the process boundary, so they hold plain values only.
    A ``str`` value in ``set_keys`` that starts with ``/`` is a PDF name.
    """

    data: bytes
    # "/DCTDecode", "/FlateDecode", "/JBIG2Decode", a chain such as
    # ("/FlateDecode", "/DCTDecode"), or None for no filter.
    filter: str | tuple[str, ...] | None
    decode_parms: tuple[tuple[str, int], ...] | None = None
    set_keys: tuple[tuple[str, EntryValue], ...] = ()
    delete_keys: tuple[str, ...] = ()
    # (hival, lookup) of an Indexed result: the parent writes
    # [/Indexed <the image's own /ColorSpace object> hival <lookup>], so the
    # base colour space (an ICC profile stream too) stays the same object.
    indexed: tuple[int, bytes] | None = None
    # Uniform quality and subsampling of an accepted JPEG, for the optional
    # chroma search. This metadata is never written into the PDF dictionary.
    jpeg_parameters: tuple[int, int] | None = None

    @property
    def stored_length(self) -> int:
        """Return the bytes this edit writes: the stream data, plus an Indexed lookup string."""
        return len(self.data) + (len(self.indexed[1]) if self.indexed is not None else 0)


@dataclass(frozen=True)
class ImageUpdate:
    """What the worker decided about one image of its page."""

    path: tuple[str, ...]  # XObject names from the page /Resources; () for inline
    role: Role
    decision: Decision
    reason: str  # a KEEP_* code, or a REPLACE_* code
    pixels: int  # pixel count of the result (of the source for ``keep``)
    source_length: int = 0  # raw length of the source image stream
    source_digest: str = ""  # sha256 of the raw source stream, hex
    smask_source_length: int = 0
    image: StreamEdit | None = None
    smask: StreamEdit | None = None
    # True when the replacement has another pixel size than the source.
    resampled: bool = False

    @property
    def changes_pixels(self) -> bool:
        """Return True when the replacement does not decode to the source pixels.

        A lossy form (JPEG, a quantised palette) or a new pixel size. A
        Flate, exact Indexed or JBIG2 form at the source size decodes to the
        same samples (JBIG2 passes a render check that proves it).
        """
        return self.decision == "replace" and (self.reason in LOSSY_REASONS or self.resampled)

    @property
    def result_length(self) -> int:
        """Return the raw length of the new image stream plus its new soft mask."""
        total = self.image.stored_length if self.image is not None else self.source_length
        if self.smask is not None:
            total += self.smask.stored_length
        else:
            total += self.smask_source_length
        return total

    @property
    def bytes_saved(self) -> int:
        """Return the stream bytes that the replacement saves (0 for ``keep``)."""
        if self.decision != "replace":
            return 0
        return self.source_length + self.smask_source_length - self.result_length


@dataclass(frozen=True)
class InplaceSettings:
    """The per-run settings of the in-place path."""

    target_dpi: float
    jpeg_quality: int
    chroma_subsampling: int  # Pillow value: 0 = 4:4:4, 1 = 4:2:2, 2 = 4:2:0
    ssim_floor: float  # the luma mean floor of the guard
    jbig2_available: bool
    luma_tile_floor: float = 0.0
    colour_tile_floor: float = 0.0
    # The chroma subsamplings an RGB JPEG search may use, first the mode's;
    # safe mode has 4:4:4 only.
    chroma_candidates: tuple[int, ...] = (0,)
    search_chroma_tables: bool = False
    try_chart_quantisers: bool = False

    @property
    def floors(self) -> GuardFloors:
        """Return the three guard floors."""
        return GuardFloors(
            mean=self.ssim_floor,
            luma_tile=self.luma_tile_floor,
            colour_tile=self.colour_tile_floor,
        )


@dataclass(frozen=True)
class InplacePageResult:
    """The records of one page, and whether the content scan was complete."""

    updates: tuple[ImageUpdate, ...]
    incomplete_causes: tuple[str, ...]

    @property
    def replaced(self) -> int:
        """Return the number of ``replace`` records."""
        return sum(1 for u in self.updates if u.decision == "replace")

    def bytes_saved(self) -> int:
        """Return the bytes saved on this page, each source image counted once."""
        # Both placement and resource walks emit one record per source
        # object. Distinct objects can hold identical bytes.
        return sum(update.bytes_saved for update in self.updates)


def meets_exclusive_ratio(
    page_bytes: int, shared_image_bytes: int, saved: int, min_ratio: float
) -> bool:
    """Can this page meet the requested ratio from its private streams alone?

    The worker knows the total saving. A shared image can save at most
    its full length. Exclude those lengths to get a lower bound on the
    private saving. Shared fonts and other resources save no image bytes.
    """
    exclusive_saved = max(0, saved - shared_image_bytes)
    return (
        min_ratio > 1.0
        and page_bytes > 0
        and page_bytes - exclusive_saved <= page_bytes / min_ratio
    )


def intern_edits(
    updates: tuple[ImageUpdate, ...], cache: dict[StreamEdit, StreamEdit]
) -> tuple[ImageUpdate, ...]:
    """Share identical encoded image and mask edits until the document vote."""
    return tuple(
        replace(
            update,
            image=cache.setdefault(update.image, update.image) if update.image else None,
            smask=cache.setdefault(update.smask, update.smask) if update.smask else None,
        )
        if update.decision == "replace"
        else update
        for update in updates
    )


@dataclass
class InplaceStats:
    """What the parent applied, for the report."""

    images_replaced: int = 0
    bytes_saved: int = 0
    skip_reasons: Counter[str] = field(default_factory=Counter)
    # Compare the edits applied at assembly with each worker's proposal.
    applied_by_page: Counter[int] = field(default_factory=Counter)
    substituted: set[int] = field(default_factory=set)


def settings_from_options(options: CompressOptions, *, chroma_subsampling: int) -> InplaceSettings:
    """Return the in-place settings of one run.

    The target DPI and the three guard floors come from
    :func:`hankpdf.engine.profile.resolve_inplace_profile` (the mode
    defaults; ``inplace_target_dpi`` and ``inplace_ssim_floor`` override the
    DPI and the mean floor). Safe mode searches 4:4:4 only; fast and
    standard search the mode's subsampling, then 4:4:4 when colour binds. ``chroma_subsampling`` is the Pillow
    value of the resolved background chroma (0 = 4:4:4, 1 = 4:2:2, 2 = 4:2:0).
    """
    from hankpdf.engine.profile import resolve_inplace_profile  # noqa: PLC0415

    profile = resolve_inplace_profile(options)
    if options.mode == "safe" or chroma_subsampling == 0:
        candidates: tuple[int, ...] = (0,)
    else:
        candidates = (int(chroma_subsampling), 0)  # int-ok: an option of ours
    return InplaceSettings(
        target_dpi=float(profile.target_dpi),
        jpeg_quality=int(options.target_color_quality),  # int-ok: an option of ours
        chroma_subsampling=int(chroma_subsampling),  # int-ok: an option of ours
        ssim_floor=float(profile.mean_floor),
        jbig2_available=_resolve_jbig2_bin() is not None,
        luma_tile_floor=float(profile.luma_tile_floor),
        colour_tile_floor=float(profile.colour_tile_floor),
        chroma_candidates=candidates,
        search_chroma_tables=options.mode == "standard",
        try_chart_quantisers=options.mode != "fast",
    )


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


class _KeepError(Exception):
    """Keep the image, with a reason code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _EncodeError(Exception):
    """The JPEG encoder failed on one quality (not a decode error).

    The search treats that quality as one that cannot win and goes on with
    the others; only when no quality encodes is the image kept, with the
    reason ``encode-error``.
    """


# The longest /Filter and /Decode arrays that this module reads. A real
# image has at most two filters and a /Decode of 2 x 4 numbers; a longer
# array is not read element by element (the image is kept).
_MAX_FILTERS: Final = 4
_MAX_DECODE_LENGTH: Final = 8


def _filter_names(obj: pikepdf.Object) -> list[str]:
    """Return the filter names; a chain longer than _MAX_FILTERS gives a marker name."""
    f = obj.get("/Filter")
    if f is None:
        return []
    if isinstance(f, pikepdf.Array):
        if len(f) > _MAX_FILTERS:
            return ["/TooManyFilters"]
        return [str(f[k]) for k in range(len(f))]
    return [str(f)]


def _is_null(value: object) -> bool:
    """Return True for an absent entry or a PDF null (pikepdf gives None for both)."""
    if value is None:
        return True
    return (
        isinstance(value, pikepdf.Object) and value._type_code == pikepdf.ObjectType.null  # noqa: SLF001 - the cheap type test
    )


def _filter_chain(obj: pikepdf.Object) -> list[tuple[str, pikepdf.Dictionary | None]]:  # noqa: C901, PLR0912 - one branch per shape
    """Return (filter name, its /DecodeParms or None) for each filter of a stream.

    Only the shapes that pdfium and qpdf read in the same way are accepted
    (measured with the bundled pypdfium2): no
    ``/Filter`` and no parameters; a name ``/Filter`` with no parameters or
    one dictionary; an array ``/Filter`` of n names with no parameters or an
    array of n entries, each a dictionary or null. pdfium ignores an array
    ``/DecodeParms`` under a name ``/Filter`` and a dictionary under an
    array ``/Filter``, while qpdf applies them. Every other shape raises
    keep (``unsupported-filter-chain``).
    """
    f = obj.get("/Filter")
    parms = obj.get("/DecodeParms")
    if _is_null(f):
        if not _is_null(parms):
            raise _KeepError(KEEP_FILTER_CHAIN)
        return []
    if isinstance(f, pikepdf.Name):
        if _is_null(parms):
            return [(str(f), None)]
        if isinstance(parms, pikepdf.Dictionary):
            return [(str(f), parms)]
        raise _KeepError(KEEP_FILTER_CHAIN)
    if not isinstance(f, pikepdf.Array) or len(f) > _MAX_FILTERS:
        raise _KeepError(KEEP_FILTER_CHAIN)
    names = [f[k] for k in range(len(f))]
    if not all(isinstance(n, pikepdf.Name) for n in names):
        raise _KeepError(KEEP_FILTER_CHAIN)
    if _is_null(parms):
        return [(str(n), None) for n in names]
    if not isinstance(parms, pikepdf.Array) or len(parms) != len(names):
        raise _KeepError(KEEP_FILTER_CHAIN)
    chain: list[tuple[str, pikepdf.Dictionary | None]] = []
    for k, name in enumerate(names):
        entry = parms[k]
        if _is_null(entry):
            chain.append((str(name), None))
        elif isinstance(entry, pikepdf.Dictionary):
            chain.append((str(name), entry))
        else:
            raise _KeepError(KEEP_FILTER_CHAIN)
    return chain


def _single_parms(obj: pikepdf.Object) -> pikepdf.Dictionary | None:
    """Return the decode parameters of a one-filter stream (a shape that pdfium reads alike).

    Raises keep (``unsupported-filter-chain``) for a shape that
    :func:`_filter_chain` refuses or a chain that is not one filter.
    """
    chain = _filter_chain(obj)
    if len(chain) != 1:
        raise _KeepError(KEEP_FILTER_CHAIN)
    return chain[0][1]


def _doc_int(value: object) -> int:
    """Return an integer that the document holds, or raise ValueError.

    ``int()`` on a real with a million digits costs about 20 s of CPU, so a
    value from the document is read with ``bounded_int``. A value that is
    not a usable integer raises ValueError, which every caller already
    treats as an image to keep.
    """
    number = bounded_int(value)
    if number is None:
        msg = "not a usable integer"
        raise ValueError(msg)
    return number


def _int_of(obj: pikepdf.Object, key: str, default: int) -> int:
    """Return ``obj[key]`` as an int, or ``default`` when the key is absent."""
    value = obj.get(key)
    return default if value is None else _doc_int(value)


def _bool_of(obj: pikepdf.Object, key: str) -> bool:
    """Return ``obj[key]`` as a bool, False when the key is absent."""
    value = obj.get(key)
    return False if value is None else bool(value)


def _positive_int(obj: pikepdf.Object, key: str) -> int:
    value = obj.get(key)
    if value is None:
        raise _KeepError(KEEP_INVALID_DICTIONARY)
    try:
        number = _doc_int(value)
    except (TypeError, ValueError) as e:
        raise _KeepError(KEEP_INVALID_DICTIONARY) from e
    if number <= 0:
        raise _KeepError(KEEP_INVALID_DICTIONARY)
    return number


def _colour_space(obj: pikepdf.Object) -> tuple[str, int]:
    """Return (family, component count) of an image colour space, or raise keep."""
    cs = obj.get("/ColorSpace")
    if cs is None:
        raise _KeepError(KEEP_INVALID_DICTIONARY)
    if isinstance(cs, pikepdf.Array):
        if len(cs) == 0:
            raise _KeepError(KEEP_INVALID_DICTIONARY)
        family = str(cs[0])
    else:
        family = str(cs)
    if family in _DEVICE_COMPONENTS:
        return family, _DEVICE_COMPONENTS[family]
    if family == "/ICCBased":
        return family, _icc_components(cs)
    raise _KeepError(_COLOUR_SPACE_REASONS.get(family, KEEP_COLOUR_SPACE))


_DEVICE_COMPONENTS: Final[dict[str, int]] = {"/DeviceGray": 1, "/DeviceRGB": 3, "/DeviceCMYK": 4}
_COLOUR_SPACE_REASONS: Final[dict[str, str]] = {
    "/Indexed": KEEP_INDEXED,
    "/Separation": KEEP_SEPARATION,
    "/DeviceN": KEEP_SEPARATION,
    "/Lab": KEEP_LAB,
}


def _icc_components(cs: object) -> int:
    """Return /N of an ``[/ICCBased stream]`` colour space: 1, 3 or 4, or raise keep."""
    try:
        profile = cs[1]  # type: ignore[index]
        n = _int_of(profile, "/N", 0)
    except (TypeError, ValueError, IndexError, AttributeError) as e:
        raise _KeepError(KEEP_COLOUR_SPACE) from e
    if n not in (1, 3, 4):
        raise _KeepError(KEEP_COLOUR_SPACE)
    return n


def _decode_array(obj: pikepdf.Object) -> tuple[float, ...] | None:
    value = obj.get("/Decode")
    if value is None:
        return None
    if not isinstance(value, pikepdf.Array) or len(value) > _MAX_DECODE_LENGTH:
        raise _KeepError(KEEP_INVALID_DICTIONARY)
    try:
        return tuple(float(value[k]) for k in range(len(value)))
    except (TypeError, ValueError) as e:
        raise _KeepError(KEEP_INVALID_DICTIONARY) from e


def _is_default_decode(decode: tuple[float, ...] | None, components: int) -> bool:
    return decode is None or decode == (0.0, 1.0) * components


def _digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _bounded_inflate(raw: bytes, bound: int) -> bytes | None:
    """Inflate ``raw`` and stop at ``bound`` bytes. None when it is larger, corrupt or cut.

    The output never holds more than ``bound + 1`` bytes, so a small stream
    that would expand to gigabytes costs ``bound`` bytes at most.
    """
    inflater = zlib.decompressobj()
    parts: list[bytes] = []
    total = 0
    try:
        out = inflater.decompress(raw, bound + 1)
        total += len(out)
        parts.append(out)
        while inflater.unconsumed_tail and total <= bound:
            out = inflater.decompress(inflater.unconsumed_tail, bound + 1 - total)
            if not out:
                break
            total += len(out)
            parts.append(out)
    except zlib.error:
        return None
    if total > bound or not inflater.eof:
        return None
    return b"".join(parts)


# The /DecodeParms keys of a Flate predictor that this module accepts.
_PREDICTOR_KEYS: Final = frozenset({"/Predictor", "/Colors", "/BitsPerComponent", "/Columns"})


def _predictor_ok(parms: pikepdf.Dictionary, *, width: int, components: int, bits: int) -> bool:
    """Return True when Flate /DecodeParms describe exactly this image.

    ``/Predictor`` must be 1, 2 (TIFF) or 10-15 (PNG); ``/Columns``,
    ``/Colors`` and ``/BitsPerComponent`` must equal the image width,
    component count and bit depth. An absent key takes the PDF default
    (Columns 1, Colors 1, BitsPerComponent 8) and must match too.
    """
    if len(parms.keys()) > len(_PREDICTOR_KEYS) or any(
        str(k) not in _PREDICTOR_KEYS for k in list(parms.keys())
    ):
        return False
    try:
        predictor = _int_of(parms, "/Predictor", 1)
        columns = _int_of(parms, "/Columns", 1)
        colors = _int_of(parms, "/Colors", 1)
        bpc = _int_of(parms, "/BitsPerComponent", 8)
    except (TypeError, ValueError):
        return False
    return predictor in _PREDICTORS and columns == width and colors == components and bpc == bits


_PREDICTORS: Final = frozenset({1, 2, 10, 11, 12, 13, 14, 15})


def _decoded_samples(
    obj: pikepdf.Stream,
    filters: list[str],
    *,
    width: int,
    rows: int,
    components: int,
    bits: int,
) -> bytes:
    """Return the decoded samples of a lossless image stream: exactly ``expected`` bytes.

    Only two filter chains are decoded, both with a bound known before the
    decode: no filter, and one ``/FlateDecode``. The Flate stream is
    inflated with a decoder that stops at ``expected`` plus one predictor
    byte per row. With a PNG or TIFF predictor, qpdf then removes the
    predictor from that known, bounded Flate output (a predictor never
    makes data larger). Every other chain (LZW, RunLength, the ASCII
    filters, two or more filters) is kept: ``unsupported-filter-chain``.
    A result that is not exactly ``expected`` bytes is kept:
    ``decoded-size-mismatch``. Nothing is padded or cut. ``/DecodeParms``
    that do not describe this image (see :func:`_predictor_ok`) are kept:
    ``unsupported-filter-chain``; qpdf never sees them.
    """
    expected = rows * ((width * components * bits + 7) // 8)
    chain = _filter_chain(obj)  # raises keep on a shape that pdfium reads otherwise
    if not filters:
        data = obj.read_raw_bytes()
    elif filters == ["/FlateDecode"]:
        parms = chain[0][1]
        if parms is not None and not _predictor_ok(
            parms, width=width, components=components, bits=bits
        ):
            raise _KeepError(KEEP_FILTER_CHAIN)
        inflated = _bounded_inflate(obj.read_raw_bytes(), expected + rows)
        if inflated is None:
            raise _KeepError(KEEP_DECODED_SIZE)
        if parms is None:
            data = inflated
        else:
            del inflated
            # Bounded: the Flate output was measured above; the predictor
            # output is not larger than its input.
            data = obj.read_bytes()
    else:
        raise _KeepError(KEEP_FILTER_CHAIN)
    if len(data) != expected:
        raise _KeepError(KEEP_DECODED_SIZE)
    return bytes(data)


# ---------------------------------------------------------------------------
# Image analysis
# ---------------------------------------------------------------------------


def estimate_jpeg_quality(image: Image.Image) -> int | None:
    """Return the IJG quality (1-100) that best matches the luminance table, or None.

    The estimate compares the sorted values of the first quantisation table
    with the IJG standard table scaled for each quality, and returns the
    closest quality. Sorting makes the comparison independent of the table
    order (natural or zig-zag).
    """
    tables = getattr(image, "quantization", None)
    if not tables:
        return None
    first = tables.get(0)
    if first is None or len(first) != 64:  # noqa: PLR2004 - an 8x8 table
        return None
    luma = sorted(int(v) for v in first)  # int-ok: 64 table bytes that Pillow parsed
    best_q, best_err = 0, math.inf
    for q in range(1, 101):
        scale = 5000 // q if q < 50 else 200 - 2 * q  # noqa: PLR2004 - IJG scaling
        table = sorted(min(255, max(1, (v * scale + 50) // 100)) for v in _IJG_LUMA)
        err = sum(abs(a - b) for a, b in zip(table, luma, strict=True))
        if err < best_err:
            best_q, best_err = q, err
    return best_q


def is_continuous_tone(arr: np.ndarray) -> bool:
    """Return True when an 8-bit image is continuous-tone (a photo or a scan).

    The test is structural. A continuous-tone image has (1) more than
    :data:`CONTINUOUS_MIN_COLOURS` distinct colours and (2) fewer than
    :data:`CONTINUOUS_MAX_FLAT_FRACTION` of its horizontally adjacent pixel
    pairs exactly equal. A chart, a screenshot or a logo fails one of the
    two: it has few colours, or large areas of one exact colour. Sensor and
    scan noise make equal neighbours rare in a photo.

    A flat-colour image far above the target resolution must pass the
    "edges allow" check before it is downsampled. It can also benefit
    from additional palette quantisers. Every 8-bit grey or RGB image is a
    JPEG candidate, subject to guard_scores and JPEG_MIN_GAIN.
    (A grey image has at most 256 values, so it never passes (1).)

    ``arr`` has the shape (height, width) or (height, width, components).
    """
    if arr.ndim == 2:  # noqa: PLR2004 - (height, width)
        arr = arr[:, :, None]
    height, width = arr.shape[0], arr.shape[1]
    if width < 2 or height < 1:  # noqa: PLR2004 - one pair needs two pixels
        return False
    step = max(1, math.ceil(height * width / CONTINUOUS_SAMPLE_PIXELS))
    sample = arr[::step]
    flat = np.all(sample[:, 1:, :] == sample[:, :-1, :], axis=2)
    if float(flat.mean()) >= CONTINUOUS_MAX_FLAT_FRACTION:
        return False
    packed = np.zeros(sample.shape[:2], dtype=np.uint32)
    for c in range(sample.shape[2]):
        packed = (packed << np.uint32(8)) | sample[:, :, c].astype(np.uint32)
    return int(np.unique(packed).size) > CONTINUOUS_MIN_COLOURS  # int-ok: an array size


# The Pillow plugins that may parse the bytes of a /DCTDecode stream. A
# JPEG with an MP (multi-picture) APP2 segment opens through the JPEG
# plugin as an MPO image (Pillow's jpeg_factory), so "JPEG" alone admits it;
# its first frame is the JPEG that a PDF reader decodes.
_DCT_FORMATS: Final = ("JPEG",)
_DCT_OPENED_AS: Final = frozenset({"JPEG", "MPO"})
# The TIFF header that this module writes in front of CCITT data.
_CCITT_FORMATS: Final = ("TIFF",)


def _open_header_checked(data: bytes, formats: tuple[str, ...]) -> Image.Image:
    """Open an image file lazily (Pillow reads the header only, no pixel decode).

    ``formats`` is the allow-list of Pillow plugins: the bytes come from the
    input PDF, and without the list Pillow sniffs them and hands them to any
    of its plugins (TIFF, GIF, BMP, JPEG 2000, EPS, ...). A stream that no
    plugin of the list accepts raises ``UnidentifiedImageError`` (an
    ``OSError``, in _IMAGE_ERRORS): the image is kept.

    The caller checked the dictionary size against MAX_BOMB_PIXELS, the same
    cap as Pillow's. So when Pillow refuses the header as a bomb, the header
    does not state the dictionary size: ``header-size-mismatch``.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        try:
            return Image.open(io.BytesIO(data), formats=formats)
        except (Image.DecompressionBombError, Image.DecompressionBombWarning) as e:
            raise _KeepError(KEEP_HEADER_SIZE) from e


def _open_dct(data: bytes) -> Image.Image:
    """Open the bytes of a /DCTDecode stream with the JPEG plugin only (header only).

    A result that is not a JPEG (or an MPO, a JPEG with more pictures) is a
    keep: a reader does not decode other formats in a /DCTDecode stream, so
    the output must not show them either.
    """
    image = _open_header_checked(data, _DCT_FORMATS)
    if image.format not in _DCT_OPENED_AS:
        image.close()
        raise _KeepError(KEEP_DECODE_ERROR)
    return image


# Rows per band of the banded SSIM. A band of 64 rows of a 2,550 px wide
# image holds about 0.16 Mpx. Measured on two 2512 x 3280 images: the peak
# grows by 97 MiB at 32 rows, 142 at 128, 257 at 512, and 460 unbanded.
# It is a multiple of the guard tile, so every tile lies in one band.
_SSIM_BAND_ROWS: Final = 64
# scikit-image's default SSIM window (7 x 7) needs 3 rows of context.
_SSIM_PAD: Final = 3
# The guard tile: 32 x 32 px of the SSIM map; its value is the mean of the
# map over the tile. Partial edge tiles are left out; an image smaller than
# one tile in either direction is one tile.
GUARD_TILE: Final = 32


@dataclass(frozen=True)
class GuardFloors:
    """The three floors that a re-encoded image must hold (see guard_scores)."""

    mean: float  # luma mean SSIM
    luma_tile: float  # luma worst-tile SSIM
    colour_tile: float  # worst-tile SSIM of the worst colour channel


@dataclass(frozen=True)
class GuardScores:
    """The scores of a candidate against its reference at the output size.

    A score that was not computed (the scoring stopped at a failed floor) is
    ``None``.
    """

    mean: float
    luma_tile: float | None
    colour_tile: float | None

    def holds(self, floors: GuardFloors) -> bool:
        """Return True when every score is computed and at or above its floor."""
        return (
            self.mean >= floors.mean
            and self.luma_tile is not None
            and self.luma_tile >= floors.luma_tile
            and self.colour_tile is not None
            and self.colour_tile >= floors.colour_tile
        )

    def luma_holds(self, floors: GuardFloors) -> bool:
        """Return True when both luma floors hold."""
        return (
            self.mean >= floors.mean
            and self.luma_tile is not None
            and self.luma_tile >= floors.luma_tile
        )


def _ssim_map_rows(a: np.ndarray, b: np.ndarray, top: int, bottom: int) -> np.ndarray:
    """Return rows [top, bottom) of the full-image SSIM map of two 2-D uint8 arrays.

    The band is computed with 3 rows of context on each side (clipped at the
    image edges), so its rows equal those of the full-image map: inside the
    image the 7 x 7 window sees the same pixels, and at the image edges the
    reflect padding is the same.
    """
    from skimage.metrics import structural_similarity  # noqa: PLC0415 - worker only

    height = a.shape[0]
    hi = min(height, bottom + _SSIM_PAD)
    # At least 7 rows (the window): a last band of 1 to 3 rows takes more
    # context rows from above, which does not change its own rows.
    lo = max(0, min(top - _SSIM_PAD, hi - 7))
    _, s_map = structural_similarity(  # type: ignore[no-untyped-call]
        a[lo:hi].astype(np.float64),
        b[lo:hi].astype(np.float64),
        data_range=255.0,
        full=True,
    )
    return np.asarray(s_map[top - lo : top - lo + (bottom - top)])


def _banded_ssim(a: np.ndarray, b: np.ndarray, *, tiles: bool) -> tuple[float, float | None]:
    """Return (mean SSIM, worst-tile SSIM or None) of two equal 2-D uint8 arrays.

    The mean is ``verifier.ssim_score``'s: the 3-pixel border of the map is
    left out. The work arrays hold one band of _SSIM_BAND_ROWS rows at a
    time. An image smaller than the 7 x 7 window is scored with a smaller
    odd window (one pixel: 1.0 when equal, else 0.0).
    """
    height, width = a.shape
    pad = _SSIM_PAD
    if min(height, width) < 7:  # noqa: PLR2004 - the default SSIM window
        score = _tiny_ssim(a, b)
        return score, (score if tiles else None)
    total = 0.0
    count = 0
    whole_sum = 0.0
    worst: float | None = None
    one_tile = height < GUARD_TILE or width < GUARD_TILE
    tile_w = (width // GUARD_TILE) * GUARD_TILE
    for top in range(0, height, _SSIM_BAND_ROWS):
        bottom = min(height, top + _SSIM_BAND_ROWS)
        rows = _ssim_map_rows(a, b, top, bottom)
        inner_top = max(top, pad)
        inner_bottom = min(bottom, height - pad)
        if inner_bottom > inner_top:
            inner = rows[inner_top - top : inner_bottom - top, pad:-pad]
            total += float(inner.sum(dtype=np.float64))
            count += inner.size
        if tiles:
            if one_tile:
                whole_sum += float(rows.sum(dtype=np.float64))
            else:
                # Bands start at multiples of the tile, so the full tile rows
                # of the image are the full tile rows of each band.
                full_rows = ((bottom - top) // GUARD_TILE) * GUARD_TILE
                if full_rows > 0:
                    block = rows[:full_rows, :tile_w]
                    means = block.reshape(
                        full_rows // GUARD_TILE, GUARD_TILE, tile_w // GUARD_TILE, GUARD_TILE
                    ).mean(axis=(1, 3))
                    band_worst = float(means.min())
                    worst = band_worst if worst is None else min(worst, band_worst)
        del rows
    mean = total / count if count else 1.0
    if not tiles:
        return mean, None
    if one_tile:
        return mean, whole_sum / (height * width)
    return mean, worst


def _tiny_ssim(a: np.ndarray, b: np.ndarray) -> float:
    """SSIM of an image smaller than the default window (an odd window that fits)."""
    from skimage.metrics import structural_similarity  # noqa: PLC0415

    side = min(a.shape)
    win = side if side % 2 == 1 else side - 1
    if win < 3:  # noqa: PLR2004 - one pixel wide: no window
        return 1.0 if np.array_equal(a, b) else 0.0
    return float(
        structural_similarity(  # type: ignore[no-untyped-call]
            a.astype(np.float64), b.astype(np.float64), data_range=255.0, win_size=win
        )
    )


def _luma_scores(reference: Image.Image, candidate: Image.Image) -> tuple[float, float]:
    """Return (luma mean SSIM, luma worst-tile SSIM) of two equal-size images."""
    a = np.asarray(reference.convert("L"))
    b = np.asarray(candidate.convert("L"))
    if a.shape != b.shape:
        msg = "the guard needs equal sizes"
        raise ValueError(msg)
    mean, tile = _banded_ssim(a, b, tiles=True)
    return mean, (mean if tile is None else tile)


def _colour_tile(
    reference: Image.Image, candidate: Image.Image, floor: float | None = None
) -> float:
    """Return the worst-tile SSIM of the worst RGB channel, each channel scored alone.

    With ``floor``, the scoring stops at the first channel below it.
    """
    worst: float | None = None
    rgb = candidate if candidate.mode == "RGB" else candidate.convert("RGB")
    for channel in range(3):
        ra = np.asarray(reference.getchannel(channel))
        cb = np.asarray(rgb.getchannel(channel))
        _, tile = _banded_ssim(ra, cb, tiles=True)
        del ra, cb
        value = 1.0 if tile is None else tile
        worst = value if worst is None else min(worst, value)
        if floor is not None and worst < floor:
            break
    return 1.0 if worst is None else worst


def guard_scores(
    reference: Image.Image, candidate: Image.Image, floors: GuardFloors | None = None
) -> GuardScores:
    """Score ``candidate`` against ``reference`` (equal sizes, the output size).

    Returns (1) the luma mean SSIM, (2) the luma worst-tile SSIM and (3) the
    worst-tile SSIM of the worst colour channel: each RGB channel scored
    alone; for a grey image it equals (2). Luma alone cannot see colour
    damage: red text on a green field at JPEG 4:2:0 keeps a luma mean of
    0.986 while its red channel's worst tile falls to 0.115.

    With ``floors``, the scoring stops at the first floor that fails: the
    colour channels are scored only for a candidate that holds both luma
    floors (the colour score is otherwise ``None``).
    """
    mean, luma_tile = _luma_scores(reference, candidate)
    if floors is not None and (mean < floors.mean or luma_tile < floors.luma_tile):
        return GuardScores(mean=mean, luma_tile=luma_tile, colour_tile=None)
    if reference.mode != "RGB":
        return GuardScores(mean=mean, luma_tile=luma_tile, colour_tile=luma_tile)
    colour = _colour_tile(reference, candidate, None if floors is None else floors.colour_tile)
    return GuardScores(mean=mean, luma_tile=luma_tile, colour_tile=colour)


def _ssim(reference: Image.Image, candidate: Image.Image) -> float:
    """Return the greyscale SSIM of two equal-size images, as ``verifier.ssim_score``.

    The value is the same as ``ssim_score`` (scikit-image, 7 x 7 window,
    data range 255, the border of 3 pixels left out of the mean), but it is
    computed in bands of rows with 3 rows of context, so the float64 work
    arrays hold one band at a time. On a 300 DPI page image the unbanded
    form held about 460 MiB, above the planner's page need.
    """
    a = np.asarray(reference.convert("L"))
    b = np.asarray(candidate.convert("L"))
    if a.shape != b.shape:
        msg = "banded SSIM needs equal sizes"
        raise ValueError(msg)
    mean, _ = _banded_ssim(a, b, tiles=False)
    return mean


# ---------------------------------------------------------------------------
# Encoders
# ---------------------------------------------------------------------------


def _jpeg(
    image: Image.Image,
    quality: int | tuple[int, int],
    subsampling: int,
    *,
    progressive: bool = False,
) -> bytes:
    """Encode ``image`` as JPEG with optimized Huffman tables.

    A baseline and a progressive stream of the same quality hold the same
    DCT coefficients, so they decode to the same pixels; only the entropy
    coding differs.
    """
    # Grey has no chroma. CMYK keeps every channel at full resolution:
    # Pillow would subsample the M and Y channels.
    chroma = subsampling if image.mode == "RGB" else 0
    try:
        return encode_jpeg(
            image, quality=quality, subsampling=chroma, optimize=True, progressive=progressive
        )
    except OSError as e:
        raise _EncodeError(str(e)) from e


def _png_idat(image: Image.Image) -> bytes | None:
    """Return the zlib stream of a PNG encoding of ``image`` (PNG predictors), or None.

    The PDF predictor uses the same byte groups as the PNG row filters.
    Check that the encoder kept the expected number of 8-bit samples.
    """
    buf = io.BytesIO()
    image.save(buf, format="PNG", optimize=True)
    png = buf.getvalue()
    pos, idat, header = 8, bytearray(), b""
    while pos + 8 <= len(png):
        length = int.from_bytes(png[pos : pos + 4], "big")
        kind = png[pos + 4 : pos + 8]
        body = png[pos + 8 : pos + 8 + length]
        if kind == b"IHDR":
            header = body
        elif kind == b"IDAT":
            idat += body
        pos += 12 + length
    expected_type = {"L": 0, "RGB": 2, "RGBA": 6}.get(image.mode)
    if len(header) < 13 or expected_type is None:  # noqa: PLR2004 - IHDR size
        return None
    if header[8] != 8 or header[9] != expected_type or header[12] != 0:  # noqa: PLR2004
        return None
    return bytes(idat)


def _lossless_edit(image: Image.Image, components: int, *, downsampled: bool = False) -> StreamEdit:
    """Return the smallest eligible lossless Flate stream of ``image``."""
    raw = image.tobytes()
    best = StreamEdit(data=zlib.compress(raw, 9), filter="/FlateDecode")
    # Keep the existing size test for a reduced CMYK image. A better
    # predictor must not make a lossy resize of the inks or mask eligible.
    if image.mode == "CMYK" and downsampled:
        return best
    if image.mode in ("L", "RGB", "CMYK"):
        if image.mode == "CMYK":
            # Supply four bytes per pixel to the row filter. No colour
            # conversion or alpha processing. Only the IDAT bytes go into
            # the PDF, which keeps the source colour space and soft mask.
            with Image.frombuffer("RGBA", image.size, raw, "raw", "RGBA", 0, 1) as samples:
                idat = _png_idat(samples)
        else:
            idat = _png_idat(image)
        if idat is not None and len(idat) < len(best.data):
            parms = (
                ("/Predictor", 15),
                ("/Colors", components),
                ("/BitsPerComponent", 8),
                ("/Columns", image.size[0]),
            )
            best = StreamEdit(data=idat, filter="/FlateDecode", decode_parms=parms)
    return best


# ---------------------------------------------------------------------------
# Indexed (palette) forms
# ---------------------------------------------------------------------------

# An Indexed image holds at most 256 colours (PDF 32000-1, 8.6.6.3).
INDEXED_MAX_COLOURS: Final = 256
# The distinct-colour count reads the image in chunks of this many pixels,
# so its work arrays stay small on a large image (the image itself is
# below MAX_BOMB_PIXELS); it stops at the first chunk past 256 colours.
_COLOUR_COUNT_CHUNK: Final = 1 << 20
# The colour counts of the quantised search, largest first. The search
# stops at the first count that fails the raw guard or is not smaller.
# Larger candidates are rebuilt only if the reader rejects the cheapest.
QUANTISE_COLOURS: Final = (256, 128, 64, 32, 16)


def _colour_codes(chunk: np.ndarray) -> np.ndarray:
    """Return one uint32 code per pixel of a grey (2-D) or RGB (H x W x 3) chunk."""
    if chunk.ndim == 2:  # noqa: PLR2004 - grey
        return chunk.reshape(-1).astype(np.uint32)
    # One uint32 plane at a time, combined in place: the peak is two planes
    # (8 bytes a pixel). A uint32 copy of all three channels and the two
    # shifted temporaries held 20 bytes a pixel.
    code = chunk[..., 0].astype(np.uint32)
    code <<= 16
    green = chunk[..., 1].astype(np.uint32)
    green <<= 8
    code |= green
    del green
    code |= chunk[..., 2]
    return code.reshape(-1)


def _row_chunks(arr: np.ndarray) -> Iterator[np.ndarray]:
    rows = max(1, _COLOUR_COUNT_CHUNK // max(1, arr.shape[1]))
    for top in range(0, arr.shape[0], rows):
        yield arr[top : top + rows]


def _palette_codes(arr: np.ndarray) -> np.ndarray | None:
    """Return the sorted distinct colour codes of ``arr``, or None above 256 colours."""
    palette = np.empty(0, dtype=np.uint32)
    for chunk in _row_chunks(arr):
        palette = np.union1d(palette, np.unique(_colour_codes(chunk)))
        if palette.size > INDEXED_MAX_COLOURS:
            return None
    return palette


def _indices_of(arr: np.ndarray, palette: np.ndarray) -> np.ndarray:
    """Return the palette index of each pixel (uint8, the shape of the image rows)."""
    out = np.empty(arr.shape[:2], dtype=np.uint8)
    rows = max(1, _COLOUR_COUNT_CHUNK // max(1, arr.shape[1]))
    for top in range(0, arr.shape[0], rows):
        chunk = arr[top : top + rows]
        idx = np.searchsorted(palette, _colour_codes(chunk))
        out[top : top + chunk.shape[0]] = idx.reshape(chunk.shape[:2]).astype(np.uint8)
    return out


def _lookup_of(palette: np.ndarray, components: int) -> bytes:
    """Return the lookup string: ``components`` bytes per palette entry."""
    if components == 1:
        return palette.astype(np.uint8).tobytes()
    table = np.stack(
        [(palette >> 16) & 0xFF, (palette >> 8) & 0xFF, palette & 0xFF], axis=1
    ).astype(np.uint8)
    return table.tobytes()


def _index_bits(colours: int) -> int:
    """Return the smallest PDF bit depth (1, 2, 4 or 8) that holds ``colours`` indices."""
    for bits in (1, 2, 4):
        if colours <= 1 << bits:
            return bits
    return 8


def _pack_indices(indices: np.ndarray, bits: int) -> bytes:
    """Pack rows of indices at ``bits`` per sample; each row ends on a byte boundary."""
    if bits == 8:  # noqa: PLR2004
        return indices.tobytes()
    per_byte = 8 // bits
    height, width = indices.shape
    padded = -(-width // per_byte) * per_byte
    rows = np.zeros((height, padded), dtype=np.uint8)
    rows[:, :width] = indices
    groups = rows.reshape(height, padded // per_byte, per_byte)
    packed = np.zeros((height, padded // per_byte), dtype=np.uint8)
    for k in range(per_byte):
        packed |= groups[:, :, k] << (8 - bits * (k + 1))
    return packed.tobytes()


def _unpack_indices(data: bytes, width: int, height: int, bits: int) -> np.ndarray:
    """Return the indices that :func:`_pack_indices` packed (the inverse)."""
    per_byte = 8 // bits
    row_bytes = -(-width // per_byte)
    packed = np.frombuffer(data, dtype=np.uint8)
    if packed.size != row_bytes * height:
        msg = "packed index data has the wrong length"
        raise ValueError(msg)
    if bits == 8:  # noqa: PLR2004
        return packed.reshape(height, width)
    packed = packed.reshape(height, row_bytes)
    mask = (1 << bits) - 1
    groups = np.stack([(packed >> (8 - bits * (k + 1))) & mask for k in range(per_byte)], axis=2)
    return groups.reshape(height, row_bytes * per_byte)[:, :width]


def _png_palette_idat(indices: np.ndarray, bits: int) -> bytes | None:
    """Return the zlib stream of a palette PNG of ``indices`` (PNG predictors), or None.

    The IDAT data is a valid PDF Flate stream with ``/Predictor 15``. None
    when Pillow did not write the bit depth asked for, or when the PNG does
    not decode to the same indices.
    """
    height, width = indices.shape
    image = Image.frombytes("P", (width, height), indices.tobytes())
    image.putpalette(bytes(range(256)) * 3)  # the PNG palette is not read
    buf = io.BytesIO()
    image.save(buf, format="PNG", optimize=True, bits=bits)
    png = buf.getvalue()
    pos, idat, header = 8, bytearray(), b""
    while pos + 8 <= len(png):
        length = int.from_bytes(png[pos : pos + 4], "big")
        kind = png[pos + 4 : pos + 8]
        body = png[pos + 8 : pos + 8 + length]
        if kind == b"IHDR":
            header = body
        elif kind == b"IDAT":
            idat += body
        pos += 12 + length
    if len(header) < 13 or header[8] != bits or header[9] != 3 or header[12] != 0:  # noqa: PLR2004
        return None
    with Image.open(io.BytesIO(png), formats=("PNG",)) as check:
        check.load()
        if check.mode != "P" or not np.array_equal(np.asarray(check), indices):
            return None
    return bytes(idat)


def _indexed_edit(
    indices: np.ndarray, lookup: bytes, colours: int, size: tuple[int, int]
) -> StreamEdit:
    """Return the smallest stored Indexed form of ``indices`` (Flate, with or without PNG predictors).

    The plain form is checked: its data inflates and unpacks to ``indices``.
    """
    bits = _index_bits(colours)
    packed = _pack_indices(indices, bits)
    plain = zlib.compress(packed, 9)
    if not np.array_equal(_unpack_indices(zlib.decompress(plain), size[0], size[1], bits), indices):
        msg = "the packed indices do not unpack to the same indices"
        raise ValueError(msg)
    data, parms = plain, None
    idat = _png_palette_idat(indices, bits)
    if idat is not None and len(idat) < len(plain):
        data = idat
        parms = (
            ("/Predictor", 15),
            ("/Colors", 1),
            ("/BitsPerComponent", bits),
            ("/Columns", size[0]),
        )
    return StreamEdit(
        data=data,
        filter="/FlateDecode",
        decode_parms=parms,
        set_keys=(("/Width", size[0]), ("/Height", size[1]), ("/BitsPerComponent", bits)),
        delete_keys=("/DL", "/Decode"),
        indexed=(colours - 1, lookup),
    )


def _exact_indexed(
    reference: Image.Image, components: int, size: tuple[int, int]
) -> StreamEdit | None:
    """Return the exact Indexed form of ``reference`` (at most 256 colours), or None.

    Lossless: before the record is made, the lookup of every index is
    compared with the source sample (a mismatch raises, the image is kept).
    """
    arr = np.asarray(reference)
    palette = _palette_codes(arr)
    if palette is None:
        return None
    indices = _indices_of(arr, palette)
    for top_chunk, idx_chunk in zip(_row_chunks(arr), _row_chunks(indices), strict=True):
        if not np.array_equal(palette[idx_chunk.reshape(-1)], _colour_codes(top_chunk)):
            msg = "the palette does not map back to the samples"
            raise ValueError(msg)
    colours = int(palette.size)  # int-ok: an array size
    return _indexed_edit(indices, _lookup_of(palette, components), colours, size)


def _quantise(
    reference: Image.Image, colours: int, method: Image.Quantize, *, dither: bool
) -> Image.Image:
    """Return ``reference`` (RGB) quantised to at most ``colours`` colours (mode P)."""
    quantised = reference.quantize(colors=colours, method=method)
    if not dither:
        return quantised
    return reference.quantize(palette=quantised, dither=Image.Dither.FLOYDSTEINBERG)


# The default quantiser is Pillow's median cut, without dither. Measured 2026-11-12
# on generated images (standard floors; the public corpus has no lossless
# 8-bit image): on an anti-aliased screenshot (lossless 190,242 bytes, JPEG
# 62,484) median cut holds the guard down to 16 colours (13,020 bytes),
# fast octree to 64 (21,318), max coverage to 128 (22,944); on a blurred
# chart (lossless 4,371, JPEG 2,088) median cut gives 1,221 at 16 colours,
# max coverage 1,257, fast octree 2,225 at 32. Floyd-Steinberg dither made
# every stream larger and failed the guard at most counts (the SSIM tiles
# read dither noise as damage). A photo, a smooth gradient and red text on
# green fail the guard at 256 colours with every method: they stay JPEG.
QUANTISE_METHOD: Final = Image.Quantize.MEDIANCUT


@dataclass(frozen=True)
class _PaletteChoice:
    length: int
    colours: int
    method: Image.Quantize


def _guarded_palette(
    reference: Image.Image,
    floors: GuardFloors,
    size: tuple[int, int],
    colours: int,
    method: Image.Quantize,
) -> StreamEdit | None:
    from hankpdf import check_abort  # noqa: PLC0415 - the worker owns the cancellation event

    check_abort()
    with _quantise(reference, colours, method, dither=False) as quantised:
        indices, lookup, used = _palette_parts(quantised)
        decoded = quantised.convert("RGB")
    with decoded:
        if not guard_scores(reference, decoded, floors).holds(floors):
            return None
    return _indexed_edit(indices, lookup, used, size)


def _search_quantised(
    reference: Image.Image,
    floors: GuardFloors,
    size: tuple[int, int],
    size_limit: int,
    alternatives: list[_PaletteChoice],
    *,
    try_chart_quantisers: bool,
) -> StreamEdit | None:
    """Find the cheapest guarded palette, keeping just a recipe for each alternative."""
    best: StreamEdit | None = None
    # Charts can use fewer bytes with a different partition of the same colours.
    # Continuous-tone inputs and fast mode keep their one quantiser.
    methods = (
        (QUANTISE_METHOD,)
        if not try_chart_quantisers
        else (
            QUANTISE_METHOD,
            Image.Quantize.FASTOCTREE,
            Image.Quantize.MAXCOVERAGE,
        )
    )
    for method in methods:
        previous_length: int | None = None
        for colours in QUANTISE_COLOURS:
            edit = _guarded_palette(reference, floors, size, colours, method)
            if edit is None or (
                previous_length is not None and edit.stored_length >= previous_length
            ):
                break
            previous_length = edit.stored_length
            if edit.stored_length <= size_limit:
                alternatives.append(_PaletteChoice(edit.stored_length, colours, method))
                if best is None or edit.stored_length < best.stored_length:
                    best = edit
    if best is not None:
        alternatives.sort(key=lambda recipe: recipe.length)
        alternatives.pop(0)  # the cheapest form is already encoded
    return best


def _retry_rendered_palette(
    reference: Image.Image,
    floors: GuardFloors,
    alternatives: list[_PaletteChoice],
    prove: Callable[[StreamEdit], None],
    max_bytes: int,
) -> StreamEdit | None:
    # Recreate only the eligible palettes, cheapest first, after a reader rejection.
    for recipe in alternatives:
        if recipe.length > max_bytes:
            break
        edit = _guarded_palette(reference, floors, reference.size, recipe.colours, recipe.method)
        if edit is None or edit.stored_length > max_bytes:
            continue
        try:
            prove(edit)
        except _KeepError as error:
            if error.reason != KEEP_RENDER_CHECK:
                raise
            continue
        return edit
    return None


def _palette_parts(quantised: Image.Image) -> tuple[np.ndarray, bytes, int]:
    """Return (indices, lookup, colours) of a quantised image; unused entries are dropped."""
    indices = np.asarray(quantised)
    used = int(indices.max()) + 1 if indices.size else 1  # int-ok: a uint8 of our array
    raw_palette = quantised.getpalette() or []
    lookup = bytes(raw_palette[: 3 * used]).ljust(3 * used, b"\x00")
    return indices, lookup, used


@dataclass(frozen=True)
class _FoundJpeg:
    data: bytes  # the optimized baseline stream
    quality: int
    subsampling: int  # Pillow value of the chroma subsampling it was made with


def _decode_jpeg(data: bytes) -> Image.Image:
    """Decode our own JPEG stream (in memory: no file handle to close; no copy)."""
    decoded = Image.open(io.BytesIO(data), formats=("JPEG",))
    decoded.load()
    return decoded


def _bisect_quality(low: int, high: int, passes: Callable[[int], bool]) -> int | None:
    """Return the lowest quality in [low, high] for which ``passes`` holds, or None.

    A bisection: it assumes that ``passes`` holds for every quality above a
    quality where it holds.
    """
    found: int | None = None
    lo, hi = low, high
    while lo <= hi:
        q = (lo + hi) // 2
        if passes(q):
            found, hi = q, q - 1
        else:
            lo = q + 1
    return found


def _search_jpeg(  # noqa: C901, PLR0915 - two bisections, their probes, encoder fallbacks
    reference: Image.Image,
    *,
    low: int,
    high: int,
    floors: GuardFloors,
    subsampling: int,
    tiles: bool = True,
    size_limit: int | None = None,
) -> tuple[_FoundJpeg | None, bool]:
    """Return (the lowest quality that holds the guard, whether colour bound).

    Two bisections over the integer qualities; both assume that the scores
    rise with the quality. The first scores luma only (mean and worst
    tile) and finds the lowest quality that holds both luma floors. The
    colour channels are then scored at that quality; when they hold, it is
    the answer (no lower quality holds luma). When they do not, a second
    bisection above it scores the full guard. So the colour channels are
    scored once per image unless colour binds. The second value is True
    when the colour floor rejected a candidate that held both luma floors:
    only then can a 4:4:4 search win over a 4:2:0 one.

    ``tiles=False`` (CMYK) holds the mean floor only, as before the guard;
    the CMYK render check holds its own floor.

    Cheap exits before any SSIM. ``size_limit`` is the largest stored size
    that can still win (a smaller stream than the source, or JPEG_MIN_GAIN
    below the best lossless form). The stream shrinks as the quality falls,
    so a bisection on the encoded size alone (no decode, no SSIM) finds the
    highest quality that fits, and the guard is searched only below it;
    when even the lowest quality does not fit, nothing is scored. Then the
    highest remaining quality is scored first: when it fails the luma
    floors, no lower quality can hold them, and the search stops.
    """
    streams: dict[int, bytes] = {}
    # Qualities at which the encoder failed (_EncodeError). Such a quality
    # cannot win: the size probes read it as too big and the guard probes
    # as failed, and the search goes on with the other qualities.
    failed: set[int] = set()
    encoded_once = False

    def encoded(q: int) -> bytes:
        nonlocal encoded_once
        if q in failed:
            msg = f"the JPEG encoder failed at quality {q}"
            raise _EncodeError(msg)
        if q not in streams:
            try:
                data = _jpeg(reference, q, subsampling)
            except _EncodeError:
                failed.add(q)
                raise
            encoded_once = True
            streams.clear()  # keep one stream at a time
            streams[q] = data
        return streams[q]

    def encodes(q: int) -> bool:
        try:
            encoded(q)
        except _EncodeError:
            return False
        return True

    def luma_passes(q: int) -> bool:
        try:
            decoded = _decode_jpeg(encoded(q))
        except _EncodeError:
            return False
        if not tiles:
            return _ssim(reference, decoded) >= floors.mean
        mean, tile = _luma_scores(reference, decoded)
        return mean >= floors.mean and tile >= floors.luma_tile

    if size_limit is not None:

        def too_big_plain(q: int) -> bool:
            try:
                plain = encoded(q)
            except _EncodeError:
                return True
            return min(len(plain), len(zlib.compress(plain, 9))) > size_limit

        def too_big(q: int) -> bool:
            # The smallest stored form _jpeg_edit can make at this quality:
            # baseline or progressive, plain or under an outer Flate layer.
            if not too_big_plain(q):
                return False
            try:
                prog = _jpeg(reference, q, subsampling, progressive=True)
            except _EncodeError:
                return True
            return min(len(prog), len(zlib.compress(prog, 9))) > size_limit

        if too_big(low):
            if not encoded_once:
                msg = "the JPEG encoder failed at the lowest quality"
                raise _EncodeError(msg)
            return None, False
        # Bisect on the cheap forms (one encode per probe), then step up over
        # the few qualities that only a progressive form makes small enough.
        q_big = _bisect_quality(low, high, too_big_plain)
        if q_big is not None:
            cap = q_big - 1
            while cap + 1 <= high and not too_big(cap + 1):
                cap += 1
            high = cap
    # An encoder failure at the top of the range moves the top down: a
    # failed quality cannot win, a lower one can. Only when no quality in
    # the range encodes is the image kept (encode-error).
    while high >= low and not encodes(high):
        high -= 1
    if high < low:
        msg = "the JPEG encoder failed at every quality of the range"
        raise _EncodeError(msg)
    if not luma_passes(high):
        return None, False
    q1 = _bisect_quality(low, high - 1, luma_passes)
    q1 = high if q1 is None else q1
    if not tiles or reference.mode != "RGB":
        return _FoundJpeg(data=encoded(q1), quality=q1, subsampling=subsampling), False

    def colour_passes(q: int) -> bool:
        try:
            decoded = _decode_jpeg(encoded(q))
        except _EncodeError:
            return False
        return _colour_tile(reference, decoded, floors.colour_tile) >= floors.colour_tile

    if colour_passes(q1):
        return _FoundJpeg(data=encoded(q1), quality=q1, subsampling=subsampling), False

    def full_passes(q: int) -> bool:
        try:
            decoded = _decode_jpeg(encoded(q))
        except _EncodeError:
            return False
        return guard_scores(reference, decoded, floors).holds(floors)

    q2 = _bisect_quality(q1 + 1, high, full_passes)
    if q2 is None:
        return None, True
    return _FoundJpeg(data=encoded(q2), quality=q2, subsampling=subsampling), True


def _search_best_jpeg(
    reference: Image.Image,
    *,
    low: int,
    high: int,
    settings: InplaceSettings,
    size_limit: int | None = None,
) -> _FoundJpeg | None:
    """Return the smallest JPEG that holds the guard, choosing the chroma subsampling.

    An RGB image is searched with the first subsampling of
    ``settings.chroma_candidates`` (the mode's); a 4:4:4 search runs only
    when the colour floor rejected a candidate of the first search that
    held both luma floors (when colour never binds, the subsampled stream is
    the smaller one at any quality). The smaller stream that holds the guard
    wins. A grey image has no chroma: one search. CMYK keeps its old rule
    (mean floor only, every channel at full resolution).
    """
    floors = settings.floors
    if reference.mode == "CMYK":
        found, _ = _search_jpeg(
            reference,
            low=low,
            high=high,
            floors=floors,
            subsampling=0,
            tiles=False,
            size_limit=size_limit,
        )
        return found
    order = settings.chroma_candidates if reference.mode == "RGB" else (0,)
    try:
        found, colour_bound = _search_jpeg(
            reference,
            low=low,
            high=high,
            floors=floors,
            subsampling=order[0],
            size_limit=size_limit,
        )
    except _EncodeError:
        if len(order) == 1:
            raise
        # The other subsampling may still encode: try it before keeping.
        found, colour_bound = None, True
    if len(order) > 1 and colour_bound:
        limit = size_limit if found is None else min(size_limit or len(found.data), len(found.data))
        try:
            second, _ = _search_jpeg(
                reference,
                low=low,
                high=high,
                floors=floors,
                subsampling=order[1],
                size_limit=limit,
            )
        except _EncodeError:
            if found is None:
                raise
            second = None  # the first search's answer stands
        if second is not None and (found is None or len(second.data) < len(found.data)):
            found = second
    return found


# ---------------------------------------------------------------------------
# Render check
# ---------------------------------------------------------------------------


def apply_stream_edit(obj: pikepdf.Stream, edit: StreamEdit) -> None:
    """Write ``edit`` into ``obj`` in place. Other dictionary keys stay."""
    if edit.filter is None:
        obj.write(edit.data)
        for key in ("/Filter", "/DecodeParms"):
            if key in obj:
                del obj[key]
    else:
        parms = (
            pikepdf.Dictionary(dict(edit.decode_parms)) if edit.decode_parms is not None else None
        )
        names = (edit.filter,) if isinstance(edit.filter, str) else edit.filter
        filt: pikepdf.Name | pikepdf.Array = (
            pikepdf.Name(names[0])
            if len(names) == 1
            else pikepdf.Array([pikepdf.Name(n) for n in names])
        )
        obj.write(edit.data, filter=filt, decode_parms=parms)
        if parms is None and "/DecodeParms" in obj:
            del obj["/DecodeParms"]
    for key, value in edit.set_keys:
        obj[key] = _pdf_value(value)
    for key in edit.delete_keys:
        if key in obj:
            del obj[key]
    if edit.indexed is not None:
        hival, lookup = edit.indexed
        base = obj.get("/ColorSpace")
        if base is None:
            msg = "an Indexed result needs the base /ColorSpace of its image"
            raise ValueError(msg)
        obj["/ColorSpace"] = pikepdf.Array(
            [pikepdf.Name.Indexed, base, hival, pikepdf.String(lookup)]
        )


def _pdf_value(value: EntryValue) -> object:
    if isinstance(value, str) and value.startswith("/"):
        return pikepdf.Name(value)
    if isinstance(value, tuple):
        return pikepdf.Array(list(value))
    return value


def _strip_visibility(obj: pikepdf.Stream) -> None:
    """Remove /OC from an image copy, its soft mask and its /Mask stream.

    The proof document has no /OCProperties, so an optional-content
    membership there does not mean what it means in the source document
    (an /OCMD with /AnyOff over a group that the
    document sets OFF is shown in the source and hidden in a new document).
    The proof must compare the pixels, whatever the document shows.
    """
    for target in (obj, obj.get("/SMask"), obj.get("/Mask")):
        if isinstance(target, pikepdf.Stream) and "/OC" in target:
            del target["/OC"]


def _one_image_pdf(
    source: pikepdf.Stream,
    image: StreamEdit | None,
    smask: StreamEdit | None,
    *,
    own_size: bool = False,
) -> tuple[bytes, int, int]:
    """Return a one-page PDF that draws ``source`` (edited) as a page uses it.

    The page is the source pixel size in points, so at scale 1 one render
    pixel is one source pixel; an edit with another pixel size is drawn
    over the same area. With ``own_size`` the page is the pixel size of the
    edited image instead, so at scale 1 one render pixel is one pixel of
    the edit (pdfium then decodes it without a resample, which a scale
    rounded to whole pixels would add). The copy keeps every key that changes how pdfium
    decodes or composites the image (see :data:`IMAGE_KEY_DECISIONS`): the
    ``/SMask`` with its ``/Matte``, the ``/Mask``, ``/Decode``,
    ``/ImageMask``, ``/Intent``, ``/Interpolate`` and the colour space. Only
    ``/OC`` is removed (:func:`_strip_visibility`). A stencil mask
    (``/ImageMask``) is filled with black, as a page with the default fill
    colour does.
    """
    with pikepdf.new() as pdf:
        obj = pdf.copy_foreign(source)
        if not isinstance(obj, pikepdf.Stream):
            msg = "copied image is not a stream"
            raise TypeError(msg)
        _strip_visibility(obj)
        width, height = _doc_int(obj["/Width"]), _doc_int(obj["/Height"])
        if image is not None:
            apply_stream_edit(obj, image)
        smask_obj = obj.get("/SMask")
        if smask is not None and isinstance(smask_obj, pikepdf.Stream):
            apply_stream_edit(smask_obj, smask)
        if own_size:
            width, height = _doc_int(obj["/Width"]), _doc_int(obj["/Height"])
        page = pdf.add_blank_page(page_size=(width, height))
        page.obj["/Resources"] = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=obj))
        page.obj["/Contents"] = pdf.make_stream(
            f"q 0 g {width} 0 0 {height} 0 0 cm /Im0 Do Q".encode()
        )
        return save_pdf(pdf), width, height


@contextmanager
def _one_page(pdf_bytes: bytes) -> Iterator[pdfium.PdfPage]:
    """Open the one-image page of :func:`_one_image_pdf` once; release it on exit."""
    with open_document(pdf_bytes) as doc:
        page = doc[0]
        try:
            yield page
        finally:
            page.close()


def _bands(width: int, height: int, scale: float) -> list[tuple[float, float]]:
    """Return (top, bottom) in points of render bands of at most RENDER_CHECK_MAX_PIXELS."""
    band = max(1, RENDER_CHECK_MAX_PIXELS // max(1, round(width * scale)))
    band_pt = band / scale
    edges: list[tuple[float, float]] = []
    top = 0.0
    while top < height:
        bottom = min(float(height), top + band_pt)
        edges.append((top, bottom))
        top = bottom
    return edges


_WHITE: Final = (255, 255, 255, 255)
_BLACK: Final = (0, 0, 0, 255)


def _render_band(
    page: pdfium.PdfPage,
    height: int,
    scale: float,
    band: tuple[float, float],
    fill: tuple[int, int, int, int] = _WHITE,
) -> np.ndarray:
    """Render one horizontal band of ``page`` as an RGB array (a copy; the bitmap is closed)."""
    top, bottom = band
    # crop: (left, bottom, right, top) amounts cut from each side, in points.
    bitmap = page.render(scale=scale, crop=(0, height - bottom, 0, top), fill_color=fill)
    try:
        return np.array(bitmap.to_pil().convert("RGB"))
    finally:
        bitmap.close()


def _sample_proof_page(
    page: pdfium.PdfPage, native: tuple[int, int], edited: tuple[int, int]
) -> Image.Image:
    def read(top: int, bottom: int) -> Image.Image:
        if native[0] * (bottom - top) > RENDER_CHECK_MAX_PIXELS:
            raise _KeepError(KEEP_RENDER_CHECK)
        return Image.fromarray(_render_band(page, native[1], 1.0, (top, bottom)))

    return sample_proof_image(read, native, edited, RENDER_CHECK_MAX_PIXELS)


def _draws_nothing(page: pdfium.PdfPage, width: int, height: int, scale: float) -> bool:
    """Return True when ``page`` renders as the empty page on a black backdrop.

    The caller has seen the render on white equal the empty page. An image
    that pdfium draws changes at least one pixel on one of the two
    backdrops: an opaque white image is white on black.
    """
    for band in _bands(width, height, scale):
        if np.any(_render_band(page, height, scale, band, _BLACK)):
            return False
    return True


def _prove_identical(source: pikepdf.Stream, edit: StreamEdit, smask: StreamEdit | None) -> None:
    """Prove a lossless replacement: pdfium renders both one-image pages to the same pixels.

    The pages are rendered at one pixel per source pixel, band by band
    (two bands in memory at a time). Raises keep: ``render-check-failed``
    when one pixel differs, ``render-proof-empty`` when pdfium drew
    nothing (both renders are the empty page: nothing is proved).
    """
    before, width, height = _one_image_pdf(source, None, None)
    after, _, _ = _one_image_pdf(source, edit, smask)
    blank = True
    with _one_page(before) as page_a, _one_page(after) as page_b:
        for band in _bands(width, height, 1.0):
            a = _render_band(page_a, height, 1.0, band)
            b = _render_band(page_b, height, 1.0, band)
            if a.shape != b.shape or not np.array_equal(a, b):
                raise _KeepError(KEEP_RENDER_CHECK)
            blank = blank and bool(np.all(a == 255))  # noqa: PLR2004 - white
            del a, b
        if blank and _draws_nothing(page_a, width, height, 1.0):
            raise _KeepError(KEEP_RENDER_EMPTY)


def _source_render(source: pikepdf.Stream, size: tuple[int, int]) -> tuple[Image.Image, np.ndarray]:
    """Render the reference at the candidate's edit size on its common proof grid."""
    before, width, height = _one_image_pdf(source, None, None)
    with _one_page(before) as page:
        image = _sample_proof_page(page, (width, height), size)
        if np.all(np.asarray(image) == 255) and _draws_nothing(page, width, height, 1.0):  # noqa: PLR2004
            raise _KeepError(KEEP_RENDER_EMPTY)
    return image, np.asarray(image).mean(axis=(0, 1))


def _prove_floor(
    source: pikepdf.Stream,
    edit: StreamEdit,
    smask: StreamEdit | None,
    floors: GuardFloors,
    *,
    source_render: Callable[[tuple[int, int]], tuple[Image.Image, np.ndarray]],
    mean_only: bool,
    grey: bool,
) -> None:
    """Prove a lossy replacement on pdfium's renders: the floor of its rule must hold.

    Render both images natively in bounded bands. Reduce the source to
    the edit's own resolution with the area filter that made the edit.
    If the edit exceeds the proof budget, reduce both rasters from that
    same grid before scoring them.

    The floor: the three guard floors (``mean_only``: the mean floor only,
    the CMYK rule), and no RGB channel mean moves by more than
    :data:`_RENDER_MAX_MEAN_SHIFT` (a wrong colour transform). Raises keep:
    ``render-check-failed`` or ``render-proof-empty``.
    """
    after, aw, ah = _one_image_pdf(source, edit, smask, own_size=True)
    with _one_page(after) as page_b:
        cand = _sample_proof_page(page_b, (aw, ah), (aw, ah))
    ref, source_mean = source_render((aw, ah))
    shift = float(np.abs(source_mean - np.asarray(cand).mean(axis=(0, 1))).max())
    if shift > _RENDER_MAX_MEAN_SHIFT:
        raise _KeepError(KEEP_RENDER_CHECK)
    if grey:
        ref, cand = ref.convert("L"), cand.convert("L")
    if mean_only:
        holds = _ssim(ref, cand) >= floors.mean
    else:
        holds = guard_scores(ref, cand, floors).holds(floors)
    if not holds:
        raise _KeepError(KEEP_RENDER_CHECK)


# The largest change of the mean value of one RGB channel (0-255) that a
# lossy proof accepts. A correct re-encode moves a channel mean by well
# under one level; an inverted channel or a wrong colour transform moves it
# by tens.
_RENDER_MAX_MEAN_SHIFT: Final = 4.0


# ---------------------------------------------------------------------------
# Decisions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Source:
    obj: pikepdf.Stream
    raw: bytes
    width: int
    height: int
    filters: list[str]


def _keep(path: tuple[str, ...], reason: str, raw: bytes, pixels: int) -> ImageUpdate:
    return ImageUpdate(
        path=path,
        role="image",
        decision="keep",
        reason=reason,
        pixels=pixels,
        source_length=len(raw),
        source_digest=_digest(raw) if raw else "",
    )


def _bitonal_image(src: _Source) -> Image.Image:
    """Return a ``"1"`` image whose pixel values are the decoded samples (before /Decode)."""
    w, h = src.width, src.height
    if src.filters == [_CCITT]:
        return _ccitt_samples(src)
    if any(f not in _LOSSLESS_FILTERS for f in src.filters):
        raise _KeepError(KEEP_UNSUPPORTED_FILTER)
    data = _decoded_samples(src.obj, src.filters, width=w, rows=h, components=1, bits=1)
    return Image.frombytes("1", (w, h), data)


def _ccitt_samples(src: _Source) -> Image.Image:
    """Decode a CCITT stream through Pillow's libtiff and return the filter output samples."""
    from pikepdf.models import _transcoding  # noqa: PLC0415 - pikepdf CCITT header

    parms = _single_parms(src.obj)
    if parms is None:
        raise _KeepError(KEEP_UNSUPPORTED_CCITT)
    if _bool_of(parms, "/EncodedByteAlign"):
        raise _KeepError(KEEP_UNSUPPORTED_CCITT)
    columns = _int_of(parms, "/Columns", 1728)
    rows = parms.get("/Rows")
    if columns != src.width or (rows is not None and _doc_int(rows) != src.height):
        raise _KeepError(KEEP_UNSUPPORTED_CCITT)
    k = _int_of(parms, "/K", 0)
    if k < 0:
        group, t4 = 4, None
    elif k > 0:
        group, t4 = 3, 1
    else:
        group, t4 = 3, None
    black_is_1 = _bool_of(parms, "/BlackIs1")
    # Photometric 0 (WhiteIsZero): Pillow gives 0 for a CCITT black pixel
    # and 1 for a white one. The filter output is the same when BlackIs1 is
    # false (black is 0) and its inverse when BlackIs1 is true.
    header = _transcoding.generate_ccitt_header(
        (src.width, src.height),
        data_length=len(src.raw),
        ccitt_group=group,
        t4_options=t4,
        photometry=0,
        icc=b"",
    )
    with _open_header_checked(header + src.raw, _CCITT_FORMATS) as tif:
        if tif.size != (src.width, src.height):
            raise _KeepError(KEEP_HEADER_SIZE)
        tif.load()
        image = tif.convert("1")
    if black_is_1:
        arr = np.asarray(image, dtype=bool)
        image = Image.fromarray(~arr)
    return image


def _decide_bitonal(
    path: tuple[str, ...], src: _Source, settings: InplaceSettings, *, image_mask: bool
) -> ImageUpdate:
    obj = src.obj
    if not image_mask:
        family, components = _colour_space(obj)
        if components != 1:
            raise _KeepError(KEEP_COLOUR_SPACE)
        del family
    if isinstance(obj.get("/Mask"), pikepdf.Array):
        raise _KeepError(KEEP_COLOUR_KEY_MASK)
    if obj.get("/SMask") is not None:
        raise _KeepError(KEEP_SMASK_UNSUPPORTED)
    decode = _decode_array(obj)
    if decode is not None and decode not in ((0.0, 1.0), (1.0, 0.0)):
        raise _KeepError(KEEP_DECODE_ARRAY)
    if not settings.jbig2_available:
        raise _KeepError(KEEP_JBIG2_UNAVAILABLE)
    samples = _bitonal_image(src)
    try:
        data = encode_1bit_jbig2(samples)
    except (FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        raise _KeepError(KEEP_JBIG2_FAILED) from e
    if not data or len(data) > (1.0 - JBIG2_MIN_GAIN) * len(src.raw):
        raise _KeepError(KEEP_NOT_SMALLER)
    edit = StreamEdit(
        data=data,
        filter="/JBIG2Decode",
        set_keys=() if image_mask else (("/BitsPerComponent", 1),),
        delete_keys=("/DL",),
    )
    _prove_identical(obj, edit, None)
    return ImageUpdate(
        path=path,
        role="image",
        decision="replace",
        reason=REPLACE_JBIG2,
        pixels=src.width * src.height,
        source_length=len(src.raw),
        source_digest=_digest(src.raw),
        image=edit,
    )


@dataclass(frozen=True)
class _SoftMask:
    stream: pikepdf.Stream | None
    length: int
    resample_ok: bool
    # /Matte: the image samples are premultiplied with the matte colour, one
    # number per component of the image's colour space. The image must keep
    # its colour space (no Indexed form).
    matte: bool


def _check_smask(obj: pikepdf.Stream, size: tuple[int, int]) -> _SoftMask:
    """Return the soft mask of an image: its raw length, whether it can be resampled, /Matte.

    The soft mask never blocks a re-encode of the image at its own pixel
    size: the mask then stays as it is. It can be resampled with the image
    only when it has the image's pixel size (so both keep matching sizes),
    8 bits, the default /Decode, no /Matte, and a filter this module decodes.
    A ``/Filter`` and ``/DecodeParms`` shape that pdfium reads otherwise
    keeps the image (``unsupported-filter-chain``), as for the image.
    """
    smask = obj.get("/SMask")
    if smask is None:
        return _SoftMask(None, 0, resample_ok=False, matte=False)
    if not isinstance(smask, pikepdf.Stream):
        raise _KeepError(KEEP_SMASK_UNSUPPORTED)
    length = len(smask.read_raw_bytes())
    filters = _filter_names(smask)
    _filter_chain(smask)
    try:
        dims = (_positive_int(smask, "/Width"), _positive_int(smask, "/Height"))
        decode = _decode_array(smask)
    except _KeepError as e:
        # The render check (CMYK) draws the soft mask too: an unreadable
        # soft-mask dictionary keeps the image.
        raise _KeepError(KEEP_SMASK_UNSUPPORTED) from e
    # pdfium decodes the soft mask in the CMYK render check: the same
    # dictionary pixel cap as the image applies before that.
    if dims[0] * dims[1] > MAX_BOMB_PIXELS:
        raise _KeepError(KEEP_OVER_PIXEL_LIMIT)
    matte = smask.get("/Matte") is not None
    resample_ok = (
        dims == size
        and filters in ([], ["/FlateDecode"], [_DCT])
        and _int_of(smask, "/BitsPerComponent", 0) == 8  # noqa: PLR2004 - 8-bit masks only
        and not matte
        and _is_default_decode(decode, 1)
    )
    return _SoftMask(smask, length, resample_ok=resample_ok, matte=matte)


def _smask_edit(smask: pikepdf.Stream, size: tuple[int, int]) -> StreamEdit:
    """Return the soft mask resampled to ``size``, lossless."""
    w, h = _doc_int(smask["/Width"]), _doc_int(smask["/Height"])
    filters = _filter_names(smask)
    if filters == [_DCT]:
        with _open_dct(smask.read_raw_bytes()) as im:
            if im.size != (w, h):
                raise _KeepError(KEEP_HEADER_SIZE)
            im.load()
            grey = im.convert("L")
    else:
        grey = Image.frombytes(
            "L", (w, h), _decoded_samples(smask, filters, width=w, rows=h, components=1, bits=8)
        )
    resized = grey.resize(size, _DOWNSAMPLE_FILTER)
    lossless = _lossless_edit(resized, 1)
    return StreamEdit(
        data=lossless.data,
        filter=lossless.filter,
        decode_parms=lossless.decode_parms,
        set_keys=(("/Width", size[0]), ("/Height", size[1]), ("/BitsPerComponent", 8)),
        delete_keys=("/DL",),
    )


def _target_size(
    src: _Source, dpi: float | None, settings: InplaceSettings, page_long_side_pt: float
) -> tuple[int, int]:
    """Return the pixel size that an image is stored at.

    A downsample to ``settings.target_dpi`` takes the page to be seen at its
    physical size. Two rules bound it (security review 2026-11-12, finding
    12: a 1700 x 2200 scan on a 6.12 x 7.92 pt page became 17 x 22 px):

    - A small page gets no downsample. When the page box long side at the
      target DPI is below :data:`MIN_RASTER_LONG_SIDE_PX`, a viewer fits
      the page to its window, and the physical size says nothing about the
      pixels that the reader sees. Every image of the page keeps its pixel
      size (the quality search may still re-encode it at that size).
    - On every page, a downsample never takes the long side of an image
      below :data:`MIN_RASTER_LONG_SIDE_PX`. An image that is already
      smaller keeps its size. Nothing is upsampled.

    ``dpi`` is the effective DPI of the use of the image that needs the
    most pixels: the SMALLEST effective DPI over all its placements (review
    wave 2, finding 0: the largest DPI sized a full-page scan for its
    1 pt thumbnail). None means no downsample: the uses are not all known.

    ``page_long_side_pt`` is the long side of the page box that pdfium shows
    (the CropBox cut to the MediaBox; a rotation does not change it).
    ``settings.target_dpi`` is in the units of the scan (user space): the
    caller scales it by the page /UserUnit (see :func:`plan_inplace_page`).
    """
    if dpi is None or dpi <= DOWNSAMPLE_TRIGGER * settings.target_dpi:
        return src.width, src.height
    if page_long_side_pt * settings.target_dpi / _PT_PER_INCH < MIN_RASTER_LONG_SIDE_PX:
        return src.width, src.height
    longest = max(src.width, src.height)
    if longest <= MIN_RASTER_LONG_SIDE_PX:
        return src.width, src.height
    scale = max(settings.target_dpi / dpi, MIN_RASTER_LONG_SIDE_PX / longest)
    return max(1, round(src.width * scale)), max(1, round(src.height * scale))


#: Every stream-dictionary key that changes how pdfium decodes or composites
#: an image, with its decision for each use. "modelled": the
#: code reads the key and every replacement keeps its meaning; "kept": an
#: image with the key in the stated form is kept, with the reason code;
#: "proved": the key stays in the dictionary, and the pdfium proof of rule 3
#: (the one-image page carries the key) decides. Every replacement is also
#: proved; the proof is the backstop, the table is the reason. A key that
#: is not in the table does not change what pdfium draws, and it stays.
IMAGE_KEY_DECISIONS: Final[dict[str, str]] = {
    "/Filter": "modelled: no filter, one /FlateDecode, /DCTDecode, /CCITTFaxDecode are "
    "decoded; JBIG2 and JPX input are kept; every other filter or chain is kept "
    "(unsupported-filter, unsupported-filter-chain)",
    "/DecodeParms": "modelled: only the shapes that pdfium and qpdf read alike "
    "(_filter_chain), else kept (unsupported-filter-chain); Flate /Predictor, /Colors, "
    "/BitsPerComponent and /Columns must describe the image; CCITT /K, /Columns, /Rows, "
    "/BlackIs1 and /EncodedByteAlign are read, the other CCITT keys are proved",
    "/ColorTransform": "kept: jpeg-color-transform-parameter; any other DCT parameter "
    "is kept (unsupported-filter-chain)",
    "/Decode": "modelled: the default for a grey or RGB image, [0 1] or [1 0] for a 1-bit "
    "image; a CMYK JPEG keeps its /Decode and is proved; any other is kept "
    "(non-default-decode)",
    "/Mask": "kept: a colour-key array (colour-key-mask); a stencil /Mask stream stays "
    "as it is (attached-mask) and the image is proved with it",
    "/SMask": "modelled: resampled with the image only when it has the image's pixel "
    "size, 8 bits, the default /Decode, no /Matte, and this image's /SMask key is its "
    "only reference; else it stays as it is; proved with the image",
    "/Matte": "modelled: no Indexed form and no resample (the matte has one number per "
    "component of the image's colour space); proved",
    "/SMaskInData": "proved: pdfium reads it for JPX only, and JPX input is kept",
    "/Interpolate": "proved: the key stays",
    "/Intent": "proved: the key stays",
    "/BitsPerComponent": "modelled: 1 (grey or a stencil) and 8; any other depth is kept "
    "(unsupported-bit-depth)",
    "/ColorSpace": "modelled: DeviceGray, DeviceRGB, DeviceCMYK and ICCBased; Indexed, "
    "Separation, DeviceN and Lab are kept; the object stays the same object",
    "/N": "modelled: an ICCBased /N of 1, 3 or 4 (the sample count); any other is kept "
    "(unsupported-colour-space); the profile itself is proved",
    "/Alternate": "proved: the colour space object stays",
    "/ImageMask": "modelled: the 1-bit path, filled with black in the proof; proved",
    "/OC": "proved without it: the proof removes /OC (the proof document has no "
    "/OCProperties); the key stays in the output",
    "/Width": "modelled: a positive integer, under MAX_BOMB_PIXELS with /Height",
    "/Height": "modelled: a positive integer, under MAX_BOMB_PIXELS with /Width",
}


_PIL_MODES: Final[dict[int, str]] = {1: "L", 3: "RGB", 4: "CMYK"}

# The downsample filter: an area average (box). The quality floor of a
# downsampled image is measured at the target size, against this same
# area-reduced source ("what the reader sees at the target resolution"),
# so the floor judges the JPEG loss and not the downsample itself.
_DOWNSAMPLE_FILTER: Final = Image.Resampling.BOX


def _jpeg_edit(
    jpeg: bytes,
    image: Image.Image,
    quality: int | tuple[int, int],
    subsampling: int,
    size: tuple[int, int],
) -> StreamEdit:
    """Return the smallest stored form of the chosen JPEG (same quality, same pixels).

    The forms: the optimized baseline stream ``jpeg`` and a progressive
    stream, each stored plain, or with an outer Flate layer when that saves
    at least :data:`FLATE_OVER_JPEG_MIN_GAIN` of its bytes. Measured on the
    public colour scan (30 images, 2026-11-11): at quality 30 to 55 the
    progressive form is within 0.5% of the optimized baseline, and the
    Flate layer still saves 7% to 14% on top of either, because large flat
    areas leave repeated byte runs that Huffman coding cannot remove.
    """
    plains = [jpeg]
    with suppress(_EncodeError):  # the baseline stream is a complete answer
        plains.append(_jpeg(image, quality, subsampling, progressive=True))
    forms: list[StreamEdit] = []
    for plain in plains:
        wrapped = zlib.compress(plain, 9)
        if len(wrapped) <= (1.0 - FLATE_OVER_JPEG_MIN_GAIN) * len(plain):
            forms.append(StreamEdit(data=wrapped, filter=("/FlateDecode", _DCT)))
        else:
            forms.append(StreamEdit(data=plain, filter=_DCT))
    best = min(forms, key=lambda form: len(form.data))
    edit = _sized_edit(best, size)
    if isinstance(quality, int):
        edit = replace(edit, jpeg_parameters=(quality, subsampling))
    return edit


def _sized_edit(edit: StreamEdit, size: tuple[int, int]) -> StreamEdit:
    """Return ``edit`` with the pixel size and 8 bits per component set."""
    return StreamEdit(
        data=edit.data,
        filter=edit.filter,
        decode_parms=edit.decode_parms,
        set_keys=(("/Width", size[0]), ("/Height", size[1]), ("/BitsPerComponent", 8)),
        delete_keys=("/DL",),
    )


def _lossless_branch_forms(
    reference: Image.Image,
    components: int,
    size: tuple[int, int],
    flate: StreamEdit,
    settings: InplaceSettings,
    *,
    palette_alternatives: list[_PaletteChoice],
    continuous: bool,
    indexed_ok: bool = True,
) -> list[tuple[StreamEdit, str]]:
    """Return the stored forms of a grey or RGB image that hold their rule, best first.

    The forms:
    - lossless: the Flate form ``flate``, and the exact Indexed form when
      the image has at most 256 colours (it only has to be smaller);
    - lossy: the quantised Indexed form (RGB with more than 256 colours,
      under the guard) and JPEG (under the guard). A lossy form must be at
      least JPEG_MIN_GAIN smaller than the best lossless form.

    The lossy forms come first, smallest first, then the lossless forms,
    smallest first. The caller uses the first form that its pdfium proof
    accepts. Without ``indexed_ok`` (a soft mask with ``/Matte``: the
    matte has one number per component of the image's colour space) no
    Indexed form is made.
    """
    lossless: list[tuple[StreamEdit, str]] = [(flate, REPLACE_LOSSLESS_REDEFLATED)]
    exact = _exact_indexed(reference, components, size) if indexed_ok else None
    if exact is not None and exact.stored_length < flate.stored_length:
        lossless.insert(0, (exact, REPLACE_LOSSLESS_TO_INDEXED))
    best = lossless[0][0]
    lossy_limit = int((1.0 - JPEG_MIN_GAIN) * best.stored_length)  # int-ok: a byte count of ours
    lossy: list[tuple[StreamEdit, str]] = []
    if indexed_ok and exact is None and reference.mode == "RGB":
        quantised = _search_quantised(
            reference,
            settings.floors,
            size,
            lossy_limit,
            palette_alternatives,
            try_chart_quantisers=settings.try_chart_quantisers and not continuous,
        )
        if quantised is not None:
            lossy.append((quantised, REPLACE_LOSSLESS_TO_QUANTISED))
    # Every 8-bit grey or RGB image is a JPEG candidate: the guard and
    # JPEG_MIN_GAIN against the best lossless form decide. (The
    # continuous-tone test does not exclude any JPEG candidate.)
    try:
        found = _search_best_jpeg(
            reference,
            low=JPEG_MIN_QUALITY,
            high=JPEG_MAX_QUALITY,
            settings=settings,
            size_limit=lossy_limit,
        )
    except _EncodeError:
        found = None  # a lossless or quantised form is still a valid answer
    if found is not None:
        jpeg_edit = _jpeg_edit(found.data, reference, found.quality, found.subsampling, size)
        if jpeg_edit.stored_length <= lossy_limit:
            lossy.append((jpeg_edit, REPLACE_LOSSLESS_TO_JPEG))
    lossy.sort(key=lambda pair: pair[0].stored_length)
    return lossy + lossless


# The replacements that must decode to the source samples: their proof is
# an identical pdfium render (at the source pixel size).
_LOSSLESS_REPLACE: Final = frozenset(
    {REPLACE_LOSSLESS_REDEFLATED, REPLACE_LOSSLESS_TO_INDEXED, REPLACE_JBIG2}
)


def _retry_rendered_jpeg(
    reference: Image.Image,
    settings: InplaceSettings,
    prove: Callable[[StreamEdit], None],
    *,
    max_bytes: int,
    high: int,
    low: int = JPEG_MIN_QUALITY,
) -> StreamEdit | None:
    """Search for a smaller JPEG that meets both the sample and PDFium floors.

    The first JPEG passed on Pillow samples, but a PDF reader can round a
    decoded sample differently. Try the mode's allowed chroma choices.
    For each, the bisection stops at
    either a passing quality or the byte limit. Only a proved edit wins.
    """
    from hankpdf import check_abort  # noqa: PLC0415 - the worker owns the cancellation event

    best: StreamEdit | None = None
    floors = settings.floors
    choices = settings.chroma_candidates if reference.mode == "RGB" else (0,)

    def enough(quality: int, sampling: int) -> bool:
        nonlocal best
        check_abort()

        try:
            jpeg = _jpeg(reference, quality, sampling)
            edit = _jpeg_edit(jpeg, reference, quality, sampling, reference.size)
        except _EncodeError:
            return True
        if edit.stored_length > max_bytes or (best and edit.stored_length >= best.stored_length):
            return True
        with _decode_jpeg(jpeg) as decoded:
            if reference.mode == "CMYK":
                if _ssim(reference, decoded) < floors.mean:
                    return False
            elif not guard_scores(reference, decoded, floors).holds(floors):
                return False
        try:
            prove(edit)
        except _KeepError:
            return False
        best = edit
        return True

    for sampling in choices:
        _bisect_quality(min(low, high), high, partial(enough, sampling=sampling))
    return best


def _try_chroma_tables(
    reference: Image.Image,
    best: StreamEdit,
    floors: GuardFloors,
    prove: Callable[[StreamEdit], None],
) -> StreamEdit:
    """Keep luma and subsampling fixed while testing two cheaper chroma tables."""
    from hankpdf import check_abort  # noqa: PLC0415

    if best.jpeg_parameters is None or reference.mode != "RGB":
        return best
    quality, sampling = best.jpeg_parameters
    # Probe a coarse chroma table first and a moderate one for sharper colour
    # boundaries. They can coincide at the lower limit.
    for chroma in dict.fromkeys(max(_MIN_CHROMA_QUALITY, quality - delta) for delta in (45, 12)):
        if chroma >= quality:
            continue
        check_abort()
        pair = (quality, chroma)
        try:
            jpeg = _jpeg(reference, pair, sampling)
            candidate = _jpeg_edit(jpeg, reference, pair, sampling, reference.size)
            if candidate.stored_length >= best.stored_length:
                continue
            with _decode_jpeg(jpeg) as decoded:
                if not guard_scores(reference, decoded, floors).holds(floors):
                    continue
            prove(candidate)
        except (_EncodeError, _KeepError):
            continue
        except _IMAGE_ERRORS:
            # An optional decoder or renderer failure cannot discard the
            # already qualified stream. Stop spending resources on this image.
            return best
        best = candidate
    return best


def _decide_continuous(  # noqa: C901, PLR0912, PLR0915 - one branch per input kind
    path: tuple[str, ...],
    src: _Source,
    dpi: float | None,
    settings: InplaceSettings,
    page_long_side_pt: float,
) -> ImageUpdate:
    obj = src.obj
    family, components = _colour_space(obj)
    del family
    mask = obj.get("/Mask")
    if isinstance(mask, pikepdf.Array):
        raise _KeepError(KEEP_COLOUR_KEY_MASK)
    is_cmyk = components == 4  # noqa: PLR2004 - CMYK
    decode = _decode_array(obj)
    if not _is_default_decode(decode, components) and not is_cmyk:
        raise _KeepError(KEEP_DECODE_ARRAY)
    is_dct = src.filters == [_DCT]
    if not is_dct and any(f not in _LOSSLESS_FILTERS for f in src.filters):
        raise _KeepError(KEEP_UNSUPPORTED_FILTER)
    if is_cmyk and not is_dct and not _is_default_decode(decode, components):
        raise _KeepError(KEEP_DECODE_ARRAY)
    soft = _check_smask(obj, (src.width, src.height))
    smask, smask_len = soft.stream, soft.length
    size = _target_size(src, dpi, settings, page_long_side_pt)
    if smask is not None and not soft.resample_ok:
        # Downsample both or neither: a soft mask that cannot be resampled
        # with the image (another pixel size, or a format this module does
        # not decode) keeps the image at its own pixel size too.
        size = (src.width, src.height)
    downsample = size != (src.width, src.height)
    mode = _PIL_MODES[components]

    high = JPEG_MAX_QUALITY
    palette_alternatives: list[_PaletteChoice] = []
    forms: list[tuple[StreamEdit, str]]
    if is_dct:
        parms = _single_parms(obj)
        if parms is not None and "/ColorTransform" in parms:
            raise _KeepError(KEEP_JPEG_COLOR_TRANSFORM)
        if parms is not None and len(parms.keys()) > 0:
            # /ColorTransform is the one DCT parameter (PDF 32000-1, table 13);
            # any other key is not modelled.
            raise _KeepError(KEEP_FILTER_CHAIN)
        # Not a "with" block: closing a Pillow image frees its pixels, and the
        # decoded image is used below. The source is in memory (BytesIO), so
        # there is no file handle to leak. Keeping this image (no copy) saves
        # one decoded image of memory.
        jpeg = _open_dct(src.raw)
        # The JPEG header must state the pixel size of the dictionary
        # (checked before the decode, which runs at jpeg.load()).
        if jpeg.size != (src.width, src.height):
            raise _KeepError(KEEP_HEADER_SIZE)
        if jpeg.mode != mode:
            raise _KeepError(KEEP_DECODE_ERROR)
        source_q = estimate_jpeg_quality(jpeg)
        if source_q is None:
            raise _KeepError(KEEP_DECODE_ERROR)
        if not downsample and source_q < settings.jpeg_quality + REQUANTISE_MARGIN:
            raise _KeepError(KEEP_AT_TARGET_QUALITY)
        jpeg.load()
        reference = jpeg.resize(size, _DOWNSAMPLE_FILTER) if downsample else jpeg
        if downsample:
            jpeg.close()  # the full-size pixels are not needed any more
        # A re-quantised JPEG stays below its source quality. A downsampled
        # image is a new image: it may need a higher quality than the source
        # to keep the floor at the target size (a 400 DPI scan at quality 45
        # reduced to 200 DPI does); the result must still be smaller.
        high = JPEG_MAX_QUALITY if downsample else min(JPEG_MAX_QUALITY, source_q - 1)
        found = _search_best_jpeg(
            reference,
            low=min(JPEG_MIN_QUALITY, high),
            high=high,
            settings=settings,
            # It must be smaller than the source (with an unchanged soft mask).
            size_limit=len(src.raw) + smask_len - 1,
        )
        if found is None:
            raise _KeepError(KEEP_QUALITY_FLOOR)
        edit = _jpeg_edit(found.data, reference, found.quality, found.subsampling, size)
        forms = [(edit, REPLACE_JPEG_DOWNSAMPLED if downsample else REPLACE_JPEG_REQUANTISED)]
    else:
        samples = _decoded_samples(
            obj, src.filters, width=src.width, rows=src.height, components=components, bits=8
        )
        decoded = Image.frombytes(mode, (src.width, src.height), samples)
        continuous = is_continuous_tone(np.asarray(decoded))
        if downsample and not continuous:
            # A flat-colour image is downsampled only when its edges allow
            # it: the downsampled image, scaled back up, keeps the floor.
            small = decoded.resize(size, _DOWNSAMPLE_FILTER)
            back = small.resize(decoded.size, Image.Resampling.LANCZOS)
            if _ssim(decoded, back) < settings.ssim_floor:
                size, downsample = (src.width, src.height), False
        reference = decoded.resize(size, _DOWNSAMPLE_FILTER) if downsample else decoded
        flate = _sized_edit(_lossless_edit(reference, components, downsampled=downsample), size)
        if is_cmyk:
            forms = [(flate, REPLACE_LOSSLESS_REDEFLATED)]
        else:
            forms = _lossless_branch_forms(
                reference,
                components,
                size,
                flate,
                settings,
                palette_alternatives=palette_alternatives,
                continuous=continuous,
                indexed_ok=not soft.matte,
            )

    smask_edit = _smask_edit(smask, size) if (smask is not None and downsample) else None
    smask_total = smask_edit.stored_length if smask_edit else smask_len
    smaller = [f for f in forms if f[0].stored_length + smask_total < len(src.raw) + smask_len]
    if not smaller:
        raise _KeepError(KEEP_NOT_SMALLER)

    # Use a smaller form only after its rendered output passes the guard.
    @cache
    def source_render(size: tuple[int, int]) -> tuple[Image.Image, np.ndarray]:
        return _source_render(obj, size)

    def prove(edit: StreamEdit) -> None:
        _prove_floor(
            obj,
            edit,
            smask_edit,
            settings.floors,
            source_render=source_render,
            mean_only=is_cmyk,
            grey=components == 1,
        )

    refusal = KEEP_RENDER_CHECK
    winner: tuple[StreamEdit, str] | None = None
    for candidate, reason in smaller:
        if winner is not None and candidate.stored_length >= winner[0].stored_length:
            continue
        edit = candidate
        try:
            if reason in _LOSSLESS_REPLACE and not downsample:
                _prove_identical(obj, edit, smask_edit)
            else:
                prove(edit)
        except _KeepError as k:
            refusal = k.reason
            if refusal == KEEP_RENDER_EMPTY:
                break
            if refusal != KEEP_RENDER_CHECK or reason not in {
                REPLACE_JPEG_DOWNSAMPLED,
                REPLACE_JPEG_REQUANTISED,
                REPLACE_LOSSLESS_TO_JPEG,
                REPLACE_LOSSLESS_TO_QUANTISED,
            }:
                continue
            limit = len(src.raw) + smask_len - smask_total - 1
            # A quantised palette can fail its reader proof too. Only an
            # accepted alternative constrains the retry, in addition to
            # the normal minimum saving against the best lossless form.
            if winner is not None:
                limit = min(limit, winner[0].stored_length - 1)
            for other, other_reason in forms:
                if other_reason in _LOSSLESS_REPLACE:
                    limit = min(limit, int((1.0 - JPEG_MIN_GAIN) * other.stored_length))
            if reason == REPLACE_LOSSLESS_TO_QUANTISED:
                retry = _retry_rendered_palette(
                    reference, settings.floors, palette_alternatives, prove, limit
                )
            else:
                retry = _retry_rendered_jpeg(reference, settings, prove, max_bytes=limit, high=high)
            if retry is None and reason == REPLACE_LOSSLESS_TO_JPEG:
                # Near-lossless JPEG can still beat a large lossless source.
                # JPEG sources always retain their original quality ceiling.
                retry = _retry_rendered_jpeg(
                    reference, settings, prove, max_bytes=limit, low=JPEG_MAX_QUALITY + 1, high=100
                )
            if retry is None:
                continue
            edit = retry
        winner = edit, reason
    if winner is not None:
        edit, reason = winner
        if settings.search_chroma_tables and not downsample and smask is None and mask is None:
            edit = _try_chroma_tables(reference, edit, settings.floors, prove)
        return ImageUpdate(
            path=path,
            role="image",
            decision="replace",
            reason=reason,
            pixels=size[0] * size[1],
            source_length=len(src.raw),
            source_digest=_digest(src.raw),
            smask_source_length=smask_len,
            image=edit,
            smask=smask_edit,
            resampled=downsample,
        )
    raise _KeepError(refusal)


def _decide(
    path: tuple[str, ...],
    src: _Source,
    dpi: float | None,
    settings: InplaceSettings,
    page_long_side_pt: float,
) -> ImageUpdate:
    """Decide one image whose dictionary passed the size reads. Raises keep."""
    # The pixel guard reads the dictionary only, before any decode.
    if src.width * src.height > MAX_BOMB_PIXELS:
        raise _KeepError(KEEP_OVER_PIXEL_LIMIT)
    if "/JBIG2Decode" in src.filters:
        raise _KeepError(KEEP_JBIG2_INPUT)
    if "/JPXDecode" in src.filters:
        raise _KeepError(KEEP_JPX_INPUT)
    if any(f not in _KNOWN_FILTERS for f in src.filters):
        raise _KeepError(KEEP_UNSUPPORTED_FILTER)
    _filter_chain(src.obj)  # a /DecodeParms shape that pdfium reads otherwise keeps the image
    image_mask = _bool_of(src.obj, "/ImageMask")
    bits = 1 if image_mask else _int_of(src.obj, "/BitsPerComponent", 0)
    if image_mask or bits == 1:
        return _decide_bitonal(path, src, settings, image_mask=image_mask)
    if bits != 8:  # noqa: PLR2004 - 8-bit continuous-tone only
        raise _KeepError(KEEP_BIT_DEPTH)
    if _CCITT in src.filters:
        raise _KeepError(KEEP_UNSUPPORTED_FILTER)
    return _decide_continuous(path, src, dpi, settings, page_long_side_pt)


# The errors that a decoder or a malformed dictionary can raise on one image.
_IMAGE_ERRORS: Final = (
    Image.DecompressionBombError,
    MemoryError,
    OSError,
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    AttributeError,
    RuntimeError,
    OverflowError,
    SyntaxError,
    pikepdf.PdfError,
    zlib.error,
)


def decide_image(
    path: tuple[str, ...],
    obj: pikepdf.Stream,
    dpi: float | None,
    settings: InplaceSettings,
    *,
    page_long_side_pt: float,
) -> ImageUpdate:
    """Decide one image XObject and return its record. Never raises for a bad image.

    ``dpi`` is the smallest effective DPI over every use of the image (the
    use that needs the most pixels), or None when not every use is known
    (then the image is not downsampled; it can still be re-encoded at its
    pixel size). ``page_long_side_pt`` is the long side of the page box,
    read once per page (see :func:`_target_size`).
    """
    try:
        raw = obj.read_raw_bytes()
    except _IMAGE_ERRORS:
        return _keep(path, KEEP_DECODE_ERROR, b"", 0)
    try:
        width, height = _positive_int(obj, "/Width"), _positive_int(obj, "/Height")
    except _KeepError as k:
        return _keep(path, k.reason, raw, 0)
    src = _Source(obj=obj, raw=raw, width=width, height=height, filters=_filter_names(obj))
    try:
        return _decide(path, src, dpi, settings, page_long_side_pt)
    except _KeepError as k:
        return _keep(path, k.reason, raw, width * height)
    except _EncodeError:
        # The encoder failed at every quality it tried; no decode failed.
        return _keep(path, KEEP_ENCODE_ERROR, raw, width * height)
    except _IMAGE_ERRORS:
        # A decoder error on one image keeps that image; the page goes on.
        return _keep(path, KEEP_DECODE_ERROR, raw, width * height)


# ---------------------------------------------------------------------------
# Worker entry
# ---------------------------------------------------------------------------


def _resolve_path(  # noqa: PLR0911 - one return per lookup that can fail
    resources: object, path: tuple[str, ...]
) -> pikepdf.Stream | None:
    """Return the XObject at ``path`` from ``resources``, with dictionary lookups only.

    A form without its own ``/Resources`` uses the resources of the content
    that draws it, the same rule as the geometry walk.
    """
    if not path or len(path) > FORM_DEPTH_LIMIT + 1:
        return None
    res = resources
    obj: object = None
    for k, name in enumerate(path):
        if not isinstance(res, pikepdf.Dictionary):
            return None
        xobjects = res.get("/XObject")
        if not isinstance(xobjects, pikepdf.Dictionary):
            return None
        obj = xobjects.get("/" + name)
        if not isinstance(obj, pikepdf.Stream):
            return None
        if k < len(path) - 1:
            if obj.get("/Subtype") != "/Form":
                return None
            res = obj.get("/Resources", res)
    if not isinstance(obj, pikepdf.Stream) or obj.get("/Subtype") != "/Image":
        return None
    return obj


def _walk_resource_images(
    resources: object,
) -> tuple[list[tuple[tuple[str, ...], pikepdf.Stream]], bool]:
    """Return the images reachable from ``resources`` through forms, and a limit flag.

    The walk is used only when the content scan is incomplete, so the
    placements are not known. It is bounded by :data:`FORM_DEPTH_LIMIT` and
    :data:`RESOURCE_WALK_MAX_ENTRIES`, and it visits each form once.
    """
    found: list[tuple[tuple[str, ...], pikepdf.Stream]] = []
    seen_forms: set[tuple[int, int]] = set()
    seen_images: set[tuple[int, int]] = set()
    stack: list[tuple[object, tuple[str, ...]]] = [(resources, ())]
    entries = 0
    while stack:
        res, prefix = stack.pop()
        if not isinstance(res, pikepdf.Dictionary):
            continue
        xobjects = res.get("/XObject")
        if not isinstance(xobjects, pikepdf.Dictionary):
            continue
        for key in list(xobjects.keys()):
            entries += 1
            if entries > RESOURCE_WALK_MAX_ENTRIES:
                return found, True
            obj = xobjects.get(key)
            if not isinstance(obj, pikepdf.Stream):
                continue
            name = str(key).lstrip("/")
            subtype = obj.get("/Subtype")
            if subtype == "/Image" and obj.objgen not in seen_images:
                seen_images.add(obj.objgen)
                found.append(((*prefix, name), obj))
            elif (
                subtype == "/Form"
                and obj.objgen not in seen_forms
                and len(prefix) < FORM_DEPTH_LIMIT
            ):
                seen_forms.add(obj.objgen)
                stack.append((obj.get("/Resources", res), (*prefix, name)))
    return found, False


def _records_without_placements(
    page: pikepdf.Page, settings: InplaceSettings, page_long_side_pt: float
) -> list[ImageUpdate]:
    """Return the records of a page whose content scan is incomplete."""
    images, limited = _walk_resource_images(resolve_inherited(page, "/Resources"))
    updates = [
        decide_image(path, obj, None, settings, page_long_side_pt=page_long_side_pt)
        for path, obj in images
    ]
    if limited:
        updates.append(_keep((), KEEP_PAGE_SCAN_LIMIT, b"", 0))
    return updates


def _records_from_placements(  # noqa: C901 - one branch per use rule
    page: pikepdf.Page,
    geometry: PageGeometry,
    settings: InplaceSettings,
    page_long_side_pt: float,
) -> list[ImageUpdate]:
    """Return one record per image object that the content scan found on ``page``.

    An image is sized for the use that needs the
    most pixels, the SMALLEST effective DPI over all its placements and
    paths. Rule 2: it is downsampled only when every use of it is known
    (:func:`_downsample_allowed`); else it keeps its pixel size and can
    still be re-encoded at that size.

    One record per object: a page that names one object by many paths
    sends one record (the parent resolves one path). A page that names
    more than :data:`PAGE_IMAGE_MAX_OBJECTS` image objects decides none of
    them and sends one path-less ``page-image-limit`` record: it then votes
    for no change, so the parent keeps every image that it reaches.
    """
    updates: list[ImageUpdate] = []
    by_path: dict[tuple[str, ...], list[PlacedImage]] = {}
    for placed in geometry.images:
        if placed.object_id is None:
            updates.append(_keep((), KEEP_INLINE, b"", 0))
        elif placed.role == "drawn":
            by_path.setdefault(placed.resource_path, []).append(placed)
    resources = resolve_inherited(page, "/Resources")
    # The smallest positive DPI of each image object over all its paths. A
    # degenerate placement (zero width or height) shows no pixels.
    min_dpi: dict[tuple[int, int], float] = {}
    first_path: dict[tuple[int, int], tuple[str, ...]] = {}
    objects: dict[tuple[int, int], pikepdf.Stream] = {}
    for path, placements in by_path.items():
        obj = _resolve_path(resources, path)
        if obj is None:
            continue
        og = obj.objgen
        objects.setdefault(og, obj)
        first_path.setdefault(og, path)
        for p in placements:
            d = p.effective_dpi
            if d > 0:
                min_dpi[og] = min(min_dpi.get(og, math.inf), d)
        if len(objects) > PAGE_IMAGE_MAX_OBJECTS:
            return [_keep((), KEEP_PAGE_IMAGE_LIMIT, b"", 0)]
    uses = _image_uses(page) if objects else None
    scan_ok = _scan_allows_resample(geometry)
    masks_seen: set[tuple[int, int]] = set()
    for og, obj in objects.items():
        path = first_path[og]
        mask = obj.get("/Mask")
        if isinstance(mask, pikepdf.Stream) and mask.objgen not in masks_seen:
            masks_seen.add(mask.objgen)
            updates.append(_mask_keep(path, mask))
        dpi = min_dpi.get(og)
        if dpi is not None and not (scan_ok and _downsample_allowed(uses, og, obj)):
            dpi = None
        updates.append(decide_image(path, obj, dpi, settings, page_long_side_pt=page_long_side_pt))
    return updates


def _scan_allows_resample(geometry: PageGeometry) -> bool:
    """Return True when the content scan lets the page downsample any image.

    The geometry
    scan says whether it walked every content of the page that can draw an
    image. Today that is "the scan is complete". The scan fixer adds
    ``PageGeometry.downsampling_allowed`` (False also when the page has
    content that the scan does not walk: a pattern colour, Type 3 glyphs,
    a soft-mask group, an annotation appearance); it is used when present.
    The reference-site walk (:func:`_image_uses`) is a second, independent
    condition.
    """
    return bool(getattr(geometry, "downsampling_allowed", not geometry.incomplete))


# ---------------------------------------------------------------------------
# Rule 2: every use of an image object is accounted for
# ---------------------------------------------------------------------------

ObjGen = tuple[int, int]
# Where an indirect object is named: the indirect object that holds the
# reference (the page itself for its direct entries) and the keys from it.
_Site = tuple[ObjGen, tuple[str | int, ...]]
_CONTAINER_TYPES: Final = (
    pikepdf.ObjectType.dictionary,
    pikepdf.ObjectType.array,
    pikepdf.ObjectType.stream,
)
_PAGE_TYPES: Final = frozenset({"/Page", "/Pages"})


@dataclass(frozen=True)
class _ImageUses:
    """The reference sites of every indirect object that a page reaches."""

    sites: dict[ObjGen, list[_Site]]
    # The image objects that only XObject entries of the content chain
    # name: the page /Resources, its /XObject dictionary, the Form XObjects
    # in it, their /Resources and /XObject dictionaries, and so on.
    accounted: frozenset[ObjGen]


def _container_items(obj: pikepdf.Object) -> Iterator[tuple[str | int, object]]:
    kind = obj._type_code  # noqa: SLF001 - the cheap type test of pikepdf
    if kind == pikepdf.ObjectType.stream:
        yield from obj.stream_dict.items()
    elif kind == pikepdf.ObjectType.dictionary:
        yield from obj.items()
    elif kind == pikepdf.ObjectType.array:
        for k in range(len(obj)):
            yield k, obj[k]


def _reference_sites(
    page: pikepdf.Page,
) -> tuple[dict[ObjGen, list[_Site]], dict[ObjGen, pikepdf.Object]] | None:
    """Return (sites of each indirect object, the objects) that the page reaches, or None.

    The walk reads dictionaries, arrays and stream dictionaries only (it
    never decodes a stream). It visits each indirect object once (a cycle
    ends), does not enter another page or page-tree node, and reads at most
    :data:`USE_WALK_MAX_ENTRIES` entries: past that it returns None.
    """
    root_obj = page.obj
    root = root_obj.objgen
    sites: dict[ObjGen, list[_Site]] = {}
    objects: dict[ObjGen, pikepdf.Object] = {root: root_obj}
    left = USE_WALK_MAX_ENTRIES
    stack: list[tuple[pikepdf.Object, ObjGen, tuple[str | int, ...]]] = [(root_obj, root, ())]
    while stack:
        container, holder, keys = stack.pop()
        for key, value in _container_items(container):
            left -= 1
            if left < 0:
                return None
            if not isinstance(value, pikepdf.Object):
                continue
            if value._type_code not in _CONTAINER_TYPES:  # noqa: SLF001
                continue
            here = (*keys, str(key) if isinstance(key, pikepdf.Name) else key)
            if not value.is_indirect:
                stack.append((value, holder, here))
                continue
            if value._type_code == pikepdf.ObjectType.dictionary:  # noqa: SLF001
                kind = value.get("/Type")
                if kind is not None and str(kind) in _PAGE_TYPES:
                    continue  # another page, the page tree, or this page again
            og = value.objgen
            sites.setdefault(og, []).append((holder, here))
            if og not in objects:
                objects[og] = value
                stack.append((value, og, ()))
    return sites, objects


def _chain_position(holder_role: str, keys: tuple[str | int, ...]) -> str | None:  # noqa: PLR0911 - one return per position
    """Return what a reference at ``keys`` under a holder of ``holder_role`` is on the chain."""
    entry = len(keys) >= 1 and isinstance(keys[-1], str)
    if holder_role == "content":
        if keys == ("/Resources",):
            return "resources"
        if keys == ("/Resources", "/XObject"):
            return "xobjects"
        if len(keys) == 3 and keys[:2] == ("/Resources", "/XObject") and entry:  # noqa: PLR2004
            return "entry"
    elif holder_role == "resources":
        if keys == ("/XObject",):
            return "xobjects"
        if len(keys) == 2 and keys[0] == "/XObject" and entry:  # noqa: PLR2004
            return "entry"
    elif holder_role == "xobjects" and len(keys) == 1 and entry:
        return "entry"
    return None


def _image_uses(page: pikepdf.Page) -> _ImageUses | None:  # noqa: C901 - the walk and the fixpoint
    """Return the reference sites of the page's objects and the accounted images, or None.

    An image object is accounted when every reference to it is an entry of
    an /XObject dictionary of the content chain, and every object of that
    chain (a resources dictionary, an /XObject dictionary, a Form XObject)
    is itself named only from the chain. The content scan walks that
    chain: so when the scan is complete, every ``Do`` that draws an
    accounted image is a placement that the scan saw. Any other site (a
    pattern's, a Type 3 font's or an annotation appearance's resources, a
    soft-mask group, the /SMask or /Mask key of another image, a page
    /Thumb) leaves the image unaccounted. The chain is computed as a least
    fixpoint from the page, so a cycle is never accounted. None when the
    walk used up its budget.
    """
    found = _reference_sites(page)
    if found is None:
        return None
    sites, objects = found
    root = page.obj.objgen
    held: dict[ObjGen, set[ObjGen]] = {}
    for og, refs in sites.items():
        for holder, _keys in refs:
            held.setdefault(holder, set()).add(og)
    role: dict[ObjGen, str] = {root: "content"}

    def classify(og: ObjGen) -> str | None:  # noqa: PLR0911 - one return per role
        positions: set[str] = set()
        for holder, keys in sites.get(og, ()):
            holder_role = role.get(holder)
            if holder_role is None:
                return None
            position = _chain_position(holder_role, keys)
            if position is None:
                return None
            positions.add(position)
        if len(positions) != 1:
            return None
        position = positions.pop()
        obj = objects[og]
        kind = obj._type_code  # noqa: SLF001
        if position in ("resources", "xobjects"):
            return position if kind == pikepdf.ObjectType.dictionary else None
        if kind != pikepdf.ObjectType.stream:
            return None
        subtype = obj.stream_dict.get("/Subtype")
        if subtype == "/Image":
            return "image"
        if subtype == "/Form":
            return "content"
        return None

    queue = [root]
    while queue:
        holder = queue.pop()
        for og in held.get(holder, ()):
            if og in role:
                continue
            found_role = classify(og)
            if found_role is not None:
                role[og] = found_role
                queue.append(og)
    accounted = frozenset(og for og, r in role.items() if r == "image")
    return _ImageUses(sites=sites, accounted=accounted)


def _downsample_allowed(uses: _ImageUses | None, og: ObjGen, obj: pikepdf.Stream) -> bool:
    """Return True when every use of the image (and of its soft mask) is accounted for.

    The image must be accounted (:func:`_image_uses`). A downsample also
    resamples its ``/SMask``, so the soft mask must be named once, by this
    image's /SMask key: a soft mask that the page also draws, or that
    another image shares, keeps its pixels, and so does the image.
    """
    if uses is None or og not in uses.accounted:
        return False
    smask = obj.get("/SMask")
    if isinstance(smask, pikepdf.Stream):
        return uses.sites.get(smask.objgen, []) == [(og, ("/SMask",))]
    return True


def _user_unit(page: pikepdf.Page, geometry: PageGeometry) -> float:
    """Return the page /UserUnit: 1.0 when absent or not a positive finite number.

    The scan fixer adds ``PageGeometry.user_unit``; it is used when present.
    """
    value = getattr(geometry, "user_unit", None)
    if value is None:
        raw = page.obj.get("/UserUnit")
        if isinstance(raw, bool) or not isinstance(raw, int | Decimal):
            return 1.0
        if isinstance(raw, Decimal) and (
            not raw.is_finite() or raw.adjusted() >= MAX_DECIMAL_EXPONENT
        ):
            return 1.0
        value = float(raw)
    unit = float(value)
    return unit if math.isfinite(unit) and unit > 0 else 1.0


def plan_inplace_page(page_pdf: bytes, settings: InplaceSettings) -> InplacePageResult:
    """Decide every image of a one-page PDF and return the records. Worker only.

    The content scan (the full scan, not the plan mode that stops at the
    first mark) finds each placement and its effective DPI. An image placed
    several times takes its SMALLEST DPI, the use that needs the most
    pixels. It is downsampled only when every use of it is known (rule 2,
    :func:`_records_from_placements`). When the scan is incomplete, a
    bounded resource walk finds the images instead; they are not
    downsampled, because their placements are not known.

    The page box comes from the same scan (the box that pdfium shows), once
    for the page; :func:`_target_size` gives no downsample on a small page.
    The target DPI is physical: with a /UserUnit above 1 one unit is more
    than 1/72 in, so the target in the scan's units (user space) is the
    target times the unit. A unit below 1 does not lower the target: pdfium
    ignores /UserUnit and shows the page at one unit per point.
    """
    with pikepdf.open(io.BytesIO(page_pdf)) as pdf:
        page = pdf.pages[0]
        geometry = scan_page_geometry(page)
        page_long_side_pt = max(geometry.width_pt, geometry.height_pt)
        unit = max(1.0, _user_unit(page, geometry))
        page_settings = (
            settings if unit == 1.0 else replace(settings, target_dpi=settings.target_dpi * unit)
        )
        if geometry.incomplete:
            updates = _records_without_placements(page, page_settings, page_long_side_pt)
        else:
            updates = _records_from_placements(page, geometry, page_settings, page_long_side_pt)
    return InplacePageResult(updates=tuple(updates), incomplete_causes=geometry.incomplete_causes)


def _mask_keep(path: tuple[str, ...], mask: pikepdf.Stream) -> ImageUpdate:
    raw = mask.read_raw_bytes()
    w = _int_of(mask, "/Width", 0)
    h = _int_of(mask, "/Height", 0)
    return ImageUpdate(
        path=path,
        role="mask",
        decision="keep",
        reason=KEEP_ATTACHED_MASK,
        pixels=max(0, w) * max(0, h),
        source_length=len(raw),
        source_digest=_digest(raw),
    )


def _with_path(update: ImageUpdate, path: tuple[str, ...]) -> ImageUpdate:
    if update.path == path:
        return update
    return replace(update, path=path)


# ---------------------------------------------------------------------------
# Parent: apply to the source document
# ---------------------------------------------------------------------------


@dataclass
class _Target:
    obj: pikepdf.Stream
    updates: list[tuple[int, ImageUpdate]]


class _SourceDigests:
    """The raw length and SHA-256 of each source object, read once per document.

    All resource names for the same source stream share one digest.
    """

    def __init__(self) -> None:
        self._known: dict[ObjGen, tuple[int, str] | None] = {}

    def matches(self, obj: pikepdf.Stream, update: ImageUpdate) -> bool:
        og = obj.objgen
        if og not in self._known:
            try:
                raw = obj.read_raw_bytes()
            except (pikepdf.PdfError, ValueError, RuntimeError):
                self._known[og] = None
            else:
                self._known[og] = (len(raw), _digest(raw))
                del raw
        known = self._known[og]
        return (
            known is not None
            and known[0] == update.source_length
            and known[1] == update.source_digest
        )


def _resolve_update(
    resources: object, update: ImageUpdate, digests: _SourceDigests
) -> pikepdf.Stream | None:
    """Return the source object of a record, or None (not found, or not the bytes it saw)."""
    obj = _resolve_path(resources, update.path)
    if obj is not None and update.role == "mask":
        mask = obj.get("/Mask")
        obj = mask if isinstance(mask, pikepdf.Stream) else None
    if obj is None or not digests.matches(obj, update):
        return None
    return obj


def _check_update_deadline(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() >= deadline:
        msg = "total_timeout_seconds ran out while applying image updates"
        raise TotalTimeoutError(msg)


def _collect_targets(
    pdf: pikepdf.Pdf,
    updates_by_page: Mapping[int, Sequence[ImageUpdate]],
    out: InplaceStats,
    deadline: float | None,
) -> dict[tuple[int, int], _Target]:
    """Resolve every record on the source and group the records by source object."""
    targets: dict[tuple[int, int], _Target] = {}
    digests = _SourceDigests()
    for index in sorted(updates_by_page):
        if index < 0 or index >= len(pdf.pages):
            continue
        resources = resolve_inherited(pdf.pages[index], "/Resources")
        for update in updates_by_page[index]:
            _check_update_deadline(deadline)
            if not update.path:
                out.skip_reasons[update.reason] += 1
                continue
            obj = _resolve_update(resources, update, digests)
            if obj is None:
                out.skip_reasons[KEEP_SOURCE_MISMATCH] += 1
                continue
            target = targets.setdefault(obj.objgen, _Target(obj=obj, updates=[]))
            target.updates.append((index, update))
    return targets


def _mask_links(
    targets: Mapping[tuple[int, int], _Target],
    deadline: float | None,
) -> tuple[Counter[tuple[int, int]], set[tuple[int, int]]]:
    """Return (users of each soft mask, every object attached as a mask) among the targets."""
    smask_users: Counter[tuple[int, int]] = Counter()
    attached_ids: set[tuple[int, int]] = set()
    for target in targets.values():
        _check_update_deadline(deadline)
        for key in ("/SMask", "/Mask"):
            attached = target.obj.get(key)
            if isinstance(attached, pikepdf.Stream):
                attached_ids.add(attached.objgen)
                if key == "/SMask":
                    smask_users[attached.objgen] += 1
    return smask_users, attached_ids


def _as_keep(update: ImageUpdate, reason: str) -> ImageUpdate:
    """Return a replace record as a keep record (the same path, size and digest)."""
    return replace(update, decision="keep", reason=reason, image=None, smask=None, resampled=False)


def refused_records(updates: Sequence[ImageUpdate]) -> tuple[ImageUpdate, ...]:
    """Return the records of a page whose in-place result was refused: every replace becomes keep.

    The page is in the output unchanged, so it must vote against every
    change of an image that it draws (a refused
    page sent no record, and another page's record changed the image that
    the refused page draws). The keep records count in
    ``image_skip_reasons`` as ``page-check-refused``.
    """
    return tuple(_as_keep(u, KEEP_PAGE_REFUSED) if u.decision == "replace" else u for u in updates)


def _vetoed_objects(
    votes: Mapping[ObjGen, set[int]],
    smask_of: Mapping[ObjGen, set[ObjGen]],
    reachers: Callable[[ObjGen], set[int]] | None,
    *,
    single: bool,
    deadline: float | None = None,
) -> dict[ObjGen, str]:
    """Return {object: keep reason} for every voted object that some reaching page did not accept.

    The work is one ``reachers`` call per voted object and per soft mask of
    a voted record: the index entries of those objects, never a scan of
    every page for every object (that cost pages x objects
    in the parent).
    """
    vetoed: dict[ObjGen, str] = {}
    for og, voters in votes.items():
        _check_update_deadline(deadline)
        if reachers is None:
            if not single:
                vetoed[og] = KEEP_REACH_UNKNOWN
            continue
        needed = reachers(og)
        for smask_og in smask_of.get(og, ()):
            needed |= reachers(smask_og)
        if not needed <= voters:
            vetoed[og] = KEEP_SHARED_VETO
    return vetoed


def veto_unaccepted(  # noqa: C901 - votes and the rewrite
    pdf: pikepdf.Pdf,
    updates_by_page: Mapping[int, Sequence[ImageUpdate]],
    *,
    accepted: set[int] | frozenset[int],
    reachers: Callable[[ObjGen], set[int]] | None,
    output_pages: Sequence[int],
    deadline: float | None = None,
) -> tuple[dict[int, tuple[ImageUpdate, ...]], dict[int, int]]:
    """Return the records with every change that some output page did not accept turned to keep.

    A shared image object is changed only when
    every output page that reaches it accepted the change. ``accepted``
    are the pages whose in-place result is used (strategy ``in_place``):
    only their replace records are votes. ``reachers(og)`` returns the
    output pages that still reach image ``og`` in the output
    (:meth:`hankpdf.engine.shared_bytes.PageReach.pages_reaching`, an index
    from object to pages): for a page that keeps its content, everything
    it reaches; for a rebuilt page, what its kept keys (its annotations,
    say) still reach. The work is the records plus the index entries of
    the voted objects, never pages x objects. A page that reaches an object
    and sent no replace record for it (a verbatim page, a refused page, a
    page that shows the image only through content that its scan does
    not walk, a page whose records were not kept) vetoes every replace
    record of that object. A record whose soft-mask edit changes the
    image's /SMask counts as a vote for the soft mask too, and every page
    that reaches the soft mask must vote for the image.

    ``reachers`` None means unknown: with more than one page in
    ``output_pages`` every replace record becomes keep
    (``shared-reach-unknown``); with one page no other page can reach the
    object.

    Returns (the records by page, the vetoed replace records by page).
    """
    digests = _SourceDigests()
    votes: dict[ObjGen, set[int]] = {}
    smask_of: dict[ObjGen, set[ObjGen]] = {}
    resolved: dict[tuple[int, int], ObjGen] = {}  # (page, record index) -> object
    for index in sorted(updates_by_page):
        if index < 0 or index >= len(pdf.pages):
            continue
        resources = resolve_inherited(pdf.pages[index], "/Resources")
        for k, update in enumerate(updates_by_page[index]):
            _check_update_deadline(deadline)
            if update.decision != "replace" or index not in accepted or not update.path:
                continue
            obj = _resolve_update(resources, update, digests)
            if obj is None:
                continue  # apply_image_updates counts it as source-mismatch
            og = obj.objgen
            resolved[(index, k)] = og
            votes.setdefault(og, set()).add(index)
            smask = obj.get("/SMask")
            if update.smask is not None and isinstance(smask, pikepdf.Stream):
                smask_of.setdefault(og, set()).add(smask.objgen)
    vetoed_objects = _vetoed_objects(
        votes, smask_of, reachers, single=len(set(output_pages)) <= 1, deadline=deadline
    )
    out: dict[int, tuple[ImageUpdate, ...]] = {}
    vetoed: dict[int, int] = {}
    for index, updates in updates_by_page.items():
        records: list[ImageUpdate] = []
        for k, update in enumerate(updates):
            _check_update_deadline(deadline)
            if update.decision == "replace" and index not in accepted:
                records.append(_as_keep(update, KEEP_PAGE_REFUSED))
                vetoed[index] = vetoed.get(index, 0) + 1
                continue
            target_og = resolved.get((index, k))
            if (
                update.decision == "replace"
                and target_og is not None
                and target_og in vetoed_objects
            ):
                records.append(_as_keep(update, vetoed_objects[target_og]))
                vetoed[index] = vetoed.get(index, 0) + 1
                continue
            records.append(update)
        out[index] = tuple(records)
    return out, vetoed


def apply_image_updates(
    pdf: pikepdf.Pdf,
    updates_by_page: Mapping[int, Sequence[ImageUpdate]],
    stats: InplaceStats | None = None,
    *,
    deadline: float | None = None,
) -> InplaceStats:
    """Apply the worker records to ``pdf`` (the source document) in place.

    Each record is resolved on its page with dictionary lookups only. A
    record whose path does not lead to a stream with the same raw bytes as
    the worker saw is not applied (``source-mismatch``); each source object
    is read and hashed once. Records for the same source object are merged:
    ``keep`` wins; otherwise the replacement with the most pixels is
    applied, once. compress() first turns every change that an output page
    did not accept into keep (:func:`veto_unaccepted`).
    """
    out = stats if stats is not None else InplaceStats()
    _check_update_deadline(deadline)
    targets = _collect_targets(pdf, updates_by_page, out, deadline)
    smask_users, attached_ids = _mask_links(targets, deadline)
    for og, target in targets.items():
        _check_update_deadline(deadline)
        keeps = [u for _, u in target.updates if u.decision == "keep"]
        if keeps:
            out.skip_reasons[keeps[0].reason] += 1
            continue
        if og in attached_ids:
            out.skip_reasons[KEEP_USED_AS_MASK] += 1
            continue
        _, chosen = max(target.updates, key=lambda pair: pair[1].pixels)
        smask = target.obj.get("/SMask")
        if chosen.smask is not None:
            if not isinstance(smask, pikepdf.Stream) or smask_users[smask.objgen] > 1:
                out.skip_reasons[KEEP_SMASK_SHARED] += 1
                continue
            if smask.objgen in targets:
                # The soft mask is itself drawn: its own use needs its pixels.
                out.skip_reasons[KEEP_USED_AS_MASK] += 1
                continue
            apply_stream_edit(smask, chosen.smask)
        if chosen.image is not None:
            apply_stream_edit(target.obj, chosen.image)
        for index, proposal in target.updates:
            out.applied_by_page[index] += 1
            if proposal.image != chosen.image or proposal.smask != chosen.smask:
                out.substituted.add(index)
        out.images_replaced += 1
        out.bytes_saved += chosen.bytes_saved
    return out
