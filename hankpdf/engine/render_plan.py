"""Per-page render plan: the resolutions one page is rendered and encoded at.

The engine used to render every page at a fixed DPI (300, or 200 in fast
mode). A page that holds one low-resolution photo was then upsampled: a
1080x1920 px phone photo placed at 72 DPI became a 4500x8000 px raster,
and the output carried more pixels than the input. The plan sizes the
work from the page's own images instead.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Final, Literal

from hankpdf.engine.geometry import PageGeometry
from hankpdf.engine.sanitize import KEPT_ANNOTATION_SUBTYPES

_PT_PER_INCH: Final = 72.0

# The floor of an image-only plan. The scan reports the native resolution
# of the page's images; a value below this floor is not used, and the page
# takes the fixed plan (the mode DPI). Measured 2026-11-12 on the image-only
# pages of the 7 public corpus files and the 21 generated fixture pages
# (213 pages, the one-page slices the worker scans): native DPI min 72
# (the generated 1080 x 1920 phone photo), p5 300, median 300, max 400; the
# public corpus alone: min 300. The floor is one third of the smallest
# honest value. The decoy of the 2026-11-12 review (a 1 x 1 image over a
# letter page) has 0.118 DPI.
MIN_NATIVE_DPI: Final = 24.0

# The smallest raster, in pixels on its long side, that the engine rebuilds
# a page from when the page holds anything (an image, a visible mark, or a
# scan it could not read). A smaller rebuilt page is not used: the page is
# kept (in place or verbatim). Measured 2026-11-12 on the same 213 image-only
# pages: the plan's raster long side is min 1,600 px (standard and fast),
# p5 2,647 (standard) and 1,765 (fast), median 2,992 and 2,000. A business
# card at 300 DPI is 1,050 px. Finding 12 of the review: a 6.12 x 7.92 pt
# page that holds a 1700 x 2200 scan gave a 25 x 33 px raster, and the
# output page was blank.
MIN_RASTER_LONG_SIDE_PX: Final = 512.0

# The smallest median glyph height (in mask pixels) at which a 1-bit mask
# keeps the quality of the old engine (300 DPI masks). Measured on the real
# corpus 2026-11-11, SSIM and OCR digit agreement against the old engine:
# 25 px (300 DPI office scans) matched; 20 px did not (a 200 DPI book scan
# masked at native size: SSIM -0.02, digit agreement 0.977 to 0.937); 16 px
# did not (phone photos masked at 2x: SSIM -0.044). It replaces the 12 px
# floor that ARCHITECTURE 4.3.3 step 2 first named.
MASK_GLYPH_FLOOR_PX = 24

SmallPrintAction = Literal["keep", "escalate", "continuous_tone"]


def has_form_fields(annotation_subtypes: tuple[str, ...]) -> bool:
    """Return True when the page has a ``/Widget`` annotation (a form field).

    The engine's render has no form environment, so it does not draw a form
    field. A page with a form field is not rebuilt; it keeps its live fields.
    """
    return "/Widget" in annotation_subtypes


def annotations_stay_annotations(annotation_subtypes: tuple[str, ...]) -> bool:
    """Return True when every annotation stays an annotation and none is rasterized.

    False for a page with a subtype that the sanitizer removes. No subtype is
    drawn into the raster: a form field (``/Widget``) also stays a live
    annotation (on the rare rebuilt page with form fields, under
    ``accept_drift``).
    """
    return all(subtype in KEPT_ANNOTATION_SUBTYPES for subtype in annotation_subtypes)


@dataclass(frozen=True)
class RenderPlan:
    """The resolutions for one page.

    ``render_dpi`` is the first render. ``bg_dpi`` is the background layer.
    ``escalated_dpi`` is the second render that the small-print rule may
    ask for; None means no higher render is possible. ``native_dpi`` is the
    page's own image resolution, or None. ``image_only`` is True when the
    plan comes from the page's images (and the small-print rule applies).

    ``raster_long_side_px`` is the long side of the page box at
    ``render_dpi``. ``raster_too_small`` is True when that is below
    :data:`MIN_RASTER_LONG_SIDE_PX` and the page holds anything (see
    :func:`plan_page_render`): the rebuilt page is then not used.

    The DPI values are render DPI: pixels per 72 units of the page user
    space, the DPI that pdfium (``rasterize_page``) takes. ``user_unit`` is
    the page ``/UserUnit`` (:attr:`PageGeometry.user_unit`). pdfium does not
    read it and shows the page at its user-space size; a reader that reads
    it shows the page ``user_unit`` times larger. The plan satisfies both
    readers: ``/UserUnit`` can only raise the resolution. The mode
    resolution in render DPI is ``mode_dpi * resolution_scale``
    (:meth:`mode_render_dpi`), where ``resolution_scale`` is
    ``max(1, user_unit)``.
    """

    render_dpi: float
    bg_dpi: float
    escalated_dpi: float | None
    native_dpi: float | None
    image_only: bool
    raster_long_side_px: float = math.inf
    raster_too_small: bool = False
    user_unit: float = 1.0

    @property
    def resolution_scale(self) -> float:
        """Return ``max(1, user_unit)``: /UserUnit raises the resolution and never lowers it."""
        return resolution_scale(self.user_unit)

    def mode_render_dpi(self, mode_dpi: float) -> float:
        """Return the render DPI of the mode resolution for this page.

        It is ``mode_dpi`` in user-space units (what pdfium shows) and, when
        ``/UserUnit`` is above 1, ``mode_dpi`` on paper (what a reader that
        reads ``/UserUnit`` shows). It is never below ``mode_dpi``.
        """
        return float(mode_dpi) * self.resolution_scale

    @property
    def max_raster_dpi(self) -> float:
        """Return the highest DPI the worker can render this page at."""
        return self.escalated_dpi if self.escalated_dpi is not None else self.render_dpi


def resolution_scale(user_unit: float) -> float:
    """Return the factor that /UserUnit applies to the mode, background and floor DPI.

    ``max(1, user_unit)``. pdfium does not read /UserUnit and shows the page
    at its user-space size, so a /UserUnit below 1 (a hostile 0.1 would give
    30 DPI) must not lower the plan. A value that is not finite and positive
    gives 1.
    """
    if not math.isfinite(user_unit) or user_unit <= 1:
        return 1.0
    return user_unit


def plan_page_render(
    geometry: PageGeometry,
    *,
    mode_dpi: int,
    profile_bg_dpi: int,
    is_safe: bool,
) -> RenderPlan:
    """Return the render plan for one page.

    These pages keep the fixed plan (``render_dpi = mode_dpi`` and
    ``bg_dpi = min(profile_bg_dpi, mode_dpi)``):

    - a page with any visible mark that is not an image: visible text, one
      path-painting operator, one shading operator. pdfium draws these, so
      a render at the image resolution would blur them;
    - a page with an annotation whose subtype the sanitizer removes.
      Annotations on the keep list (form fields too) stay annotations and
      are not rasterized, so they do not block the image-only plan;
    - a page with no image, and a page whose scan is incomplete;
    - a page whose native resolution is not finite or is below
      :data:`MIN_NATIVE_DPI` (the floor). The scan saw only images too
      coarse to be the page's real content, or the numbers are not sane.

    An image-only page renders at ``base = min(mode_dpi, native_dpi)``. A
    render above the native resolution adds no image detail. The mode DPI
    still caps it (the ceiling).

    The background of an image-only page goes to ``min(profile_bg_dpi,
    base / 2)`` in standard and fast mode. The sharp content lives in the
    1-bit mask, so the background never needs more than half the native
    resolution. Measured: a phone-photo PDF keeps its SSIM with the
    background at half the native resolution. Safe mode keeps the full
    native background up to its cap: ``min(profile_bg_dpi, base)``.

    ``escalated_dpi = min(mode_dpi, 2 * base)`` when that is above
    ``base``, else None. The small-print rule renders at it when the glyphs
    are too small for a 1-bit mask at ``base``.

    No value is above ``mode_dpi``, and ``bg_dpi`` is never above
    ``render_dpi``.

    The small-raster rule (``raster_too_small``): the raster long side is
    the long side of the page box at ``render_dpi``. When it is below
    :data:`MIN_RASTER_LONG_SIDE_PX` and the page holds anything (an image,
    a visible mark, or a scan that is incomplete), the rebuilt page is not
    used and the page is kept. A raster that small cannot show the page;
    a page that small costs few bytes to keep. Only a page with nothing
    on it is rebuilt from a smaller raster.

    ``/UserUnit`` (finding 6 of the second review wave, 2026-11-12). pdfium
    renders in user-space units and does not read ``/UserUnit``; a reader
    that reads it shows the page ``/UserUnit`` times larger. Without this
    rule a page with ``/UserUnit 3`` was rebuilt at 100 DPI on paper. The
    plan satisfies both readers: it multiplies the mode DPI, the profile
    background DPI and the native-DPI floor by
    :func:`resolution_scale` (``max(1, /UserUnit)``). A ``/UserUnit`` below
    1 does not lower the plan. In the text above, ``mode_dpi``,
    ``profile_bg_dpi`` and the floor mean these scaled values. The
    small-raster rule counts pixels, which both readers show the same, so
    it does not scale.
    """
    unit = geometry.user_unit if math.isfinite(geometry.user_unit) else 1.0
    scale = resolution_scale(unit)
    mode_render = float(mode_dpi) * scale
    bg_render = float(profile_bg_dpi) * scale
    native = None if geometry.incomplete else geometry.native_dpi()
    if (
        native is not None
        and math.isfinite(native)
        and native >= MIN_NATIVE_DPI * scale
        and not geometry.has_visible_non_image_mark()
        and annotations_stay_annotations(geometry.annotation_subtypes)
    ):
        base = min(mode_render, native)
        bg_cap = base if is_safe else base / 2
        escalated = min(mode_render, 2 * base)
        long_side, too_small = _raster_size(geometry, base)
        return RenderPlan(
            render_dpi=base,
            bg_dpi=min(bg_render, bg_cap),
            escalated_dpi=escalated if escalated > base else None,
            native_dpi=native,
            image_only=True,
            raster_long_side_px=long_side,
            raster_too_small=too_small,
            user_unit=unit,
        )
    long_side, too_small = _raster_size(geometry, mode_render)
    return RenderPlan(
        render_dpi=mode_render,
        bg_dpi=min(bg_render, mode_render),
        escalated_dpi=None,
        native_dpi=native,
        image_only=False,
        raster_long_side_px=long_side,
        raster_too_small=too_small,
        user_unit=unit,
    )


def _raster_size(geometry: PageGeometry, render_dpi: float) -> tuple[float, bool]:
    """Return (raster long side in pixels, raster_too_small) for a plan at ``render_dpi``."""
    long_side = max(geometry.width_pt, geometry.height_pt) * render_dpi / _PT_PER_INCH
    holds_something = (
        geometry.incomplete or geometry.has_visible_non_image_mark() or bool(geometry.images)
    )
    return long_side, long_side < MIN_RASTER_LONG_SIDE_PX and holds_something


def small_print_rule_applies(plan: RenderPlan, *, mode_dpi: float) -> bool:
    """Return True when the mask-resolution rule may change this page.

    Only an image-only page rendered BELOW the mode DPI (on paper: the
    comparison uses :meth:`RenderPlan.mode_render_dpi`). A page rendered at
    the mode DPI keeps the old engine's resolution and is never changed.
    """
    return (
        plan.image_only
        and plan.render_dpi < plan.mode_render_dpi(mode_dpi)
        and plan.escalated_dpi is not None
    )


def small_print_action(glyph_height_px: float | None, *, can_escalate: bool) -> SmallPrintAction:
    """Return what the mask-resolution rule does (ARCHITECTURE 4.3.3 step 2).

    ``glyph_height_px`` is the median glyph height of the page mask, from
    :func:`hankpdf.engine.mask.median_glyph_height_px`. None means the
    statistic is undefined (too few glyphs); the rule then does nothing.

    - ``"keep"``: the glyphs are at least :data:`MASK_GLYPH_FLOOR_PX` tall,
      or the statistic is undefined. Use the mask as it is.
    - ``"escalate"``: the glyphs are too small at the base render. Render
      again at the plan's ``escalated_dpi``. When that render is at the
      mode DPI, keep it without a second check (it is the old resolution).
      Otherwise measure again with ``can_escalate=False``.
    - ``"continuous_tone"``: the glyphs are still too small after the
      escalated render. A 1-bit mask would lose quality, so the page is one
      continuous-tone image at the base (native) resolution, composed from
      the base raster.

    The caller checks :func:`small_print_rule_applies` first.
    """
    if glyph_height_px is None or glyph_height_px >= MASK_GLYPH_FLOOR_PX:
        return "keep"
    return "escalate" if can_escalate else "continuous_tone"
