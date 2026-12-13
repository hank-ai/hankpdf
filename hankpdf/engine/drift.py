"""The last check of a changed page before the engine uses it.

The engine rebuilds an image-only page from a raster at a resolution that
the content-stream scan (:mod:`hankpdf.engine.geometry`) and the render
plan (:mod:`hankpdf.engine.render_plan`) chose, and the in-place path
re-encodes and downsamples images by the placements of the same scan. The
verifier is off by default, so without this module nothing compares a
changed page with its source page. The security review of 2026-11-12
showed pages that fooled the scan: the rebuilt page was blank and the run
reported success. The scan now fails closed for the ways that the review
found. This module is for the ways that nobody has found yet.

:func:`inplace_page_refusal` runs for every in-place page on which at
least one image changed its pixels (a lossy form or a new pixel size). It
runs the coarse comparison below. A refused in-place page stays verbatim.

:func:`rebuilt_page_refusal` runs for every rebuilt page that the engine
is about to use. It returns a page warning code when the page must not be
used, and an empty string when it can be used. A refused page is kept (in
place or verbatim), which is always correct. The checks, in this order:

1. The small-raster rule of the plan (``RenderPlan.raster_too_small``).
2. The renderer check. pdfium, which drew the source page, lists the
   objects of that page. When the plan rendered the page below the mode
   DPI, every image that pdfium places must have a resolution no higher
   than the plan's render DPI, and pdfium must find no visible text, no
   painted path, no shading and no object that the check cannot read.
   Otherwise the scan missed what pdfium draws. An object that the check
   cannot read is an object of a type it does not know, or a stencil mask
   (an ``/ImageMask`` image) whose fill colour pdfium does not report or
   reports as the colour that it gives to a pattern: grey 191 for a
   coloured tiling pattern, white for any other pattern (pdfium
   ``CPDF_ColorState::SetPattern``). pdfium lists such a stencil as a small
   image and does not list the pattern cell that it paints. The check
   cannot see an uncoloured tiling pattern this way (pdfium reports its
   underlying colour); the content-stream scan makes such a page
   incomplete. This check reads the object list only; it decodes no image.
3. The coarse comparison. The source page and the changed page are both
   rendered at one small size that does not depend on the plan (about
   :data:`COMPARE_LONG_SIDE_PX` on the long side), in grey. Two numbers
   come from the pair: the ink of each page (how far its pixels are below
   its own paper level, see :class:`DriftMeasure`), and the correlation of
   their darkness maps after a box filter. A changed page that lost most
   of its ink, or whose darkness map does not follow the source, is
   refused.

What the coarse comparison proves: the rebuilt page carries ink where the
source page carries it, in about the same amount, at about 23 DPI on a
letter page. What it does not prove: that small text is legible. A page
rebuilt at 50 DPI looks like its source at 23 DPI. The renderer check and
the plan floor cover the resolution; the verifier (``--verify``) covers
legibility.

The check never raises an ``Exception``. An error inside it refuses the
page with ``page-N-rebuilt-page-check-failed-kept`` (a rebuilt page) or
``page-N-in-place-page-check-failed-kept-verbatim`` (an in-place page).
"""

from __future__ import annotations

import ctypes
import math
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

import numpy as np
import pypdfium2.raw as pdfium_c

from hankpdf.engine._pdfium import open_document
from hankpdf.engine.rasterize import rasterize_page

if TYPE_CHECKING:
    from hankpdf.engine.render_plan import RenderPlan

_PT_PER_INCH: Final = 72.0

# The long side of the two comparison renders, in pixels. A US Letter page
# renders at 23.3 DPI (198 x 256 px).
COMPARE_LONG_SIDE_PX: Final = 256
# The comparison DPI is clamped to this range, so a huge page box does not
# render to nothing and a tiny one does not ask pdfium for an absurd scale.
MIN_COMPARE_DPI: Final = 1.0
MAX_COMPARE_DPI: Final = 2400.0
# A grey level below this is a dark pixel.
DARK_LEVEL: Final = 128
# The box filter of the darkness maps, in comparison pixels (8 px is about
# a third of an inch on a letter page: a few lines of body text).
BOX_PX: Final = 8

# The limits. Calibrated 2026-11-12 on every page that the engine rebuilds
# or changes in place from the 7 public corpus files in standard and fast
# mode (docs/ARCHITECTURE.md section 4.3, "The last check").
#: The paper level of a render is this percentile of its grey levels.
PAPER_PERCENTILE: Final = 95
#: The source must hold at least this much ink (mean grey levels below its
#: paper level) for the ink ratio to count. Below it, a page has too little
#: ink to measure.
MIN_SOURCE_INK: Final = 1.0
#: A changed page whose ink is below this fraction of the source's ink
#: lost most of its ink.
MIN_INK_RATIO: Final = 0.3
#: The darkness map of the source must vary by at least this much
#: (standard deviation of the box-filtered map, grey levels) for the
#: correlation to count. Below it, the page is flat: nothing to follow.
MIN_SOURCE_STRUCTURE: Final = 2.0
#: A rebuilt page whose darkness map correlates with the source's less
#: than this does not follow the source.
MIN_SIMILARITY: Final = 0.5

#: The renderer check allows this relative excess of pdfium's image
#: resolution over the plan's render DPI (float rounding: pdfium computes
#: matrices in 32-bit floats).
RENDERER_DPI_TOLERANCE: Final = 1.02
#: The renderer check lists at most this many page objects. An image-only
#: page with more is not one the check can vouch for.
MAX_RENDERER_OBJECTS: Final = 20_000
#: Form XObjects nested deeper than this are not listed (pypdfium2 default).
RENDERER_FORM_DEPTH: Final = 15

Matrix = tuple[float, float, float, float, float, float]
_IDENTITY: Final[Matrix] = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


@dataclass(frozen=True)
class DriftMeasure:
    """The coarse comparison of a source page and its changed page.

    ``source_dark`` and ``rebuilt_dark`` are the shares of dark pixels
    (grey below :data:`DARK_LEVEL`); they are reported, not judged.
    ``source_ink`` and ``rebuilt_ink`` are the ink of each render: the mean,
    over all pixels, of how far a pixel is below that render's own paper
    level (:data:`PAPER_PERCENTILE`), in grey levels. ``ink_ratio`` is
    ``rebuilt_ink / source_ink``, or None when the source has less than
    :data:`MIN_SOURCE_INK`. ``similarity`` is the Pearson correlation of the
    box-filtered darkness maps, or None when the source map varies by less
    than :data:`MIN_SOURCE_STRUCTURE`; a flat changed map under a varied
    source gives 0.0.

    Why the ink and not the share of dark pixels: at about 23 DPI a glyph
    stroke is thinner than a pixel. pdfium draws a vector glyph darker than
    the same glyph from an image, so on an honest fast-mode page rebuilt
    from vector text the share of dark pixels fell to 0.13 of the source's,
    while the ink fell to 0.60 at worst (2026-11-12, public corpus).
    """

    source_dark: float
    rebuilt_dark: float
    source_ink: float
    rebuilt_ink: float
    ink_ratio: float | None
    similarity: float | None
    source_structure: float
    compare_dpi: float

    @property
    def differs(self) -> bool:
        """Return True when the rebuilt page lost its ink or does not follow the source."""
        lost_ink = self.ink_ratio is not None and self.ink_ratio < MIN_INK_RATIO
        unlike = self.similarity is not None and self.similarity < MIN_SIMILARITY
        return lost_ink or unlike


def compare_dpi(page_size: tuple[float, float]) -> float:
    """Return the DPI that renders the page about COMPARE_LONG_SIDE_PX on its long side."""
    long_pt = max(page_size)
    if not math.isfinite(long_pt) or long_pt <= 0:
        msg = "page size is not positive"
        raise ValueError(msg)
    dpi = COMPARE_LONG_SIDE_PX * _PT_PER_INCH / long_pt
    return min(MAX_COMPARE_DPI, max(MIN_COMPARE_DPI, dpi))


def _grey(pdf_bytes: bytes, dpi: float, *, draw_annotations: bool) -> np.ndarray:
    image = rasterize_page(pdf_bytes, page_index=0, dpi=dpi, draw_annotations=draw_annotations)
    return np.asarray(image.convert("L"), dtype=np.float32)


def _box_mean(darkness: np.ndarray) -> np.ndarray:
    """Return the mean of each BOX_PX x BOX_PX block (the edge blocks may be smaller)."""
    h, w = darkness.shape
    rows = -(-h // BOX_PX)
    cols = -(-w // BOX_PX)
    padded = np.full((rows * BOX_PX, cols * BOX_PX), np.nan, dtype=np.float32)
    padded[:h, :w] = darkness
    blocks = padded.reshape(rows, BOX_PX, cols, BOX_PX)
    return np.asarray(np.nanmean(blocks, axis=(1, 3)), dtype=np.float64)


def _ink(grey: np.ndarray) -> float:
    """Return the mean grey levels below the render's own paper level."""
    paper = float(np.percentile(grey, PAPER_PERCENTILE))
    return float(np.clip(paper - grey, 0.0, None).mean())


def measure_grey(source: np.ndarray, rebuilt: np.ndarray, *, dpi: float = 0.0) -> DriftMeasure:
    """Return the coarse comparison of two grey renders of the same size."""
    if source.shape != rebuilt.shape:
        msg = f"render sizes differ: {source.shape} and {rebuilt.shape}"
        raise ValueError(msg)
    source_dark = float((source < DARK_LEVEL).mean())
    rebuilt_dark = float((rebuilt < DARK_LEVEL).mean())
    source_ink = _ink(source)
    rebuilt_ink = _ink(rebuilt)
    ink_ratio = rebuilt_ink / source_ink if source_ink >= MIN_SOURCE_INK else None
    src_map = _box_mean(255.0 - source)
    out_map = _box_mean(255.0 - rebuilt)
    structure = float(src_map.std())
    similarity: float | None
    if structure < MIN_SOURCE_STRUCTURE:
        similarity = None
    elif float(out_map.std()) < MIN_SOURCE_STRUCTURE / 100:
        similarity = 0.0
    else:
        similarity = float(np.corrcoef(src_map.ravel(), out_map.ravel())[0, 1])
    return DriftMeasure(
        source_dark=source_dark,
        rebuilt_dark=rebuilt_dark,
        source_ink=source_ink,
        rebuilt_ink=rebuilt_ink,
        ink_ratio=ink_ratio,
        similarity=similarity,
        source_structure=structure,
        compare_dpi=dpi,
    )


def measure_pages(
    source_pdf: bytes,
    rebuilt_pdf: bytes,
    *,
    page_size: tuple[float, float],
    draw_annotations: bool,
) -> DriftMeasure:
    """Render both one-page PDFs at the comparison size and compare them."""
    dpi = compare_dpi(page_size)
    source = _grey(source_pdf, dpi, draw_annotations=draw_annotations)
    rebuilt = _grey(rebuilt_pdf, dpi, draw_annotations=False)
    return measure_grey(source, rebuilt, dpi=dpi)


def _concat(m: Matrix, n: Matrix) -> Matrix:
    a1, b1, c1, d1, e1, f1 = m
    a2, b2, c2, d2, e2, f2 = n
    return (
        a1 * a2 + b1 * c2,
        a1 * b2 + b1 * d2,
        c1 * a2 + d1 * c2,
        c1 * b2 + d1 * d2,
        e1 * a2 + f1 * c2 + e2,
        e1 * b2 + f1 * d2 + f2,
    )


@dataclass(frozen=True)
class RendererView:
    """What pdfium lists on a page: its highest image resolution and its marks.

    ``image_dpi`` is the highest effective DPI of an image object (the
    larger of the two axes, as :attr:`PlacedImage.effective_dpi` computes
    it), or None when pdfium lists no image. ``visible_marks`` counts text
    objects that are not invisible (render mode 3), painted paths and
    shadings. ``too_many_objects`` is True when the list was cut at
    :data:`MAX_RENDERER_OBJECTS`. ``unknown_objects`` counts the objects
    that the check cannot read (see the module docstring, check 2).
    """

    image_dpi: float | None
    visible_marks: int
    too_many_objects: bool
    unknown_objects: int = 0


def _objects(page: Any) -> Iterator[Any]:  # pypdfium2 page objects are untyped
    yield from page.get_objects(max_depth=RENDERER_FORM_DEPTH)


def _path_is_painted(obj: object) -> bool:
    fill = ctypes.c_int(0)
    stroke = ctypes.c_int(0)
    if not pdfium_c.FPDFPath_GetDrawMode(obj, ctypes.byref(fill), ctypes.byref(stroke)):
        return True  # unknown: count it
    return fill.value != pdfium_c.FPDF_FILLMODE_NONE or bool(stroke.value)


_KNOWN_OBJECT_TYPES: Final = frozenset(
    {
        pdfium_c.FPDF_PAGEOBJ_TEXT,
        pdfium_c.FPDF_PAGEOBJ_PATH,
        pdfium_c.FPDF_PAGEOBJ_IMAGE,
        pdfium_c.FPDF_PAGEOBJ_SHADING,
        pdfium_c.FPDF_PAGEOBJ_FORM,
    }
)
#: The fill colours that pdfium gives a pattern (``CPDF_ColorState::SetPattern``):
#: 0x00BFBFBF for a coloured tiling pattern, 0xFFFFFFFF for any other pattern.
PATTERN_FILL_COLOURS: Final = frozenset({(191, 191, 191), (255, 255, 255)})


def _stencil_fill_is_unknown(obj: Any, meta: Any) -> bool:  # pypdfium2 objects are untyped
    """Return True for a stencil mask whose fill colour may be a pattern.

    pdfium gives a stencil mask (``/ImageMask true``) no colour space and
    1 bit per pixel (measured 2026-11-12; a 1-bit /DeviceGray image has a
    colour space). The stencil paints its fill colour.
    """
    if meta.colorspace != pdfium_c.FPDF_COLORSPACE_UNKNOWN or meta.bits_per_pixel != 1:
        return False
    rgba = [ctypes.c_uint(0) for _ in range(4)]
    if not pdfium_c.FPDFPageObj_GetFillColor(obj.raw, *(ctypes.byref(v) for v in rgba)):
        return True
    return (rgba[0].value, rgba[1].value, rgba[2].value) in PATTERN_FILL_COLOURS


def _text_is_visible(obj: object) -> bool:
    mode = pdfium_c.FPDFTextObj_GetTextRenderMode(obj)
    return bool(mode != pdfium_c.FPDF_TEXTRENDERMODE_INVISIBLE)


def renderer_view(page_pdf: bytes) -> RendererView:
    """Return what pdfium lists on page 1 of ``page_pdf`` (no image is decoded)."""
    best: float | None = None
    marks = 0
    unknown = 0
    count = 0
    with open_document(page_pdf) as doc:
        page = doc[0]
        stack: list[Matrix] = []
        for obj in _objects(page):
            count += 1
            if count > MAX_RENDERER_OBJECTS:
                return RendererView(
                    image_dpi=best,
                    visible_marks=marks,
                    too_many_objects=True,
                    unknown_objects=unknown,
                )
            level: int = obj.level
            del stack[level:]
            parent = stack[level - 1] if level > 0 and len(stack) >= level else _IDENTITY
            m = obj.get_matrix().get()
            placed = _concat((m[0], m[1], m[2], m[3], m[4], m[5]), parent)
            kind: int = obj.type
            if kind not in _KNOWN_OBJECT_TYPES:
                unknown += 1
            elif kind == pdfium_c.FPDF_PAGEOBJ_FORM:
                stack.append(placed)
            elif kind == pdfium_c.FPDF_PAGEOBJ_IMAGE:
                meta = obj.get_metadata()
                if _stencil_fill_is_unknown(obj, meta):
                    unknown += 1
                a, b, c, d, _, _ = placed
                w_in = math.hypot(a, b) / _PT_PER_INCH
                h_in = math.hypot(c, d) / _PT_PER_INCH
                if w_in > 0 and h_in > 0 and meta.width > 0 and meta.height > 0:
                    dpi = max(meta.width / w_in, meta.height / h_in)
                    best = dpi if best is None else max(best, dpi)
            elif (
                (kind == pdfium_c.FPDF_PAGEOBJ_TEXT and _text_is_visible(obj))
                or (kind == pdfium_c.FPDF_PAGEOBJ_PATH and _path_is_painted(obj))
                or kind == pdfium_c.FPDF_PAGEOBJ_SHADING
            ):
                marks += 1
    return RendererView(
        image_dpi=best, visible_marks=marks, too_many_objects=False, unknown_objects=unknown
    )


def renderer_disagrees(view: RendererView, plan: RenderPlan, *, mode_dpi: float) -> bool:
    """Return True when pdfium's objects need more than the plan rendered.

    Only a plan below the mode DPI can be wrong this way: a page rendered
    at the mode DPI has the resolution of the old engine. ``mode_dpi`` is
    the resolution on paper; the comparison is in render DPI
    (:meth:`RenderPlan.mode_render_dpi`), as pdfium's matrices are.
    """
    mode_render = plan.mode_render_dpi(mode_dpi)
    if plan.render_dpi >= mode_render:
        return False
    if view.too_many_objects or view.visible_marks > 0 or view.unknown_objects > 0:
        return True
    if view.image_dpi is None:
        return False
    needed = min(mode_render, view.image_dpi)
    return needed > plan.render_dpi * RENDERER_DPI_TOLERANCE


def rebuilt_page_refusal(
    *,
    page_number: int,
    plan: RenderPlan,
    source_pdf: bytes,
    rebuilt_pdf: bytes,
    page_size: tuple[float, float],
    mode_dpi: float,
    draw_annotations: bool,
) -> str:
    """Return the page warning that refuses the rebuilt page, or "" to use it.

    ``page_number`` is 1-indexed. ``source_pdf`` is the one-page slice of
    the source page, ``rebuilt_pdf`` the one-page rebuilt PDF. Never raises
    (see the module docstring).
    """
    if plan.raster_too_small:
        return f"page-{page_number}-raster-too-small-kept"
    try:
        if plan.render_dpi < plan.mode_render_dpi(mode_dpi) and renderer_disagrees(
            renderer_view(source_pdf), plan, mode_dpi=mode_dpi
        ):
            return f"page-{page_number}-plan-below-renderer-kept"
        measure = measure_pages(
            source_pdf, rebuilt_pdf, page_size=page_size, draw_annotations=draw_annotations
        )
    except Exception:  # noqa: BLE001 - the check must never fail the run; the page is kept
        return f"page-{page_number}-rebuilt-page-check-failed-kept"
    if measure.differs:
        return f"page-{page_number}-rebuilt-page-differs-kept"
    return ""


def inplace_page_refusal(
    *,
    page_number: int,
    source_pdf: bytes,
    inplace_pdf: bytes,
    page_size: tuple[float, float],
) -> str:
    """Return the page warning that refuses an in-place page, or "" to use it.

    The caller runs this only when an image of the page was replaced by a
    form whose pixels differ from the source (a lossy form, or a new pixel
    size: ``ImageUpdate.changes_pixels``). ``inplace_pdf`` is the one-page
    slice with the in-place records applied. The content stream and the
    annotations do not change, so both pages render without annotations.
    A refused page stays verbatim. Never raises an ``Exception``.
    """
    try:
        measure = measure_pages(
            source_pdf, inplace_pdf, page_size=page_size, draw_annotations=False
        )
    except Exception:  # noqa: BLE001 - the check must never fail the run; the page is kept
        return f"page-{page_number}-in-place-page-check-failed-kept-verbatim"
    if measure.differs:
        return f"page-{page_number}-in-place-page-differs-kept-verbatim"
    return ""
