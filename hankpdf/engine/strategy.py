"""Per-page route selector (ARCHITECTURE 4.3.1).

The router looks at three things on each page: the picture regions
(:mod:`hankpdf.engine.regions`), the ink in the 1-bit mask, and whether the
background is flat paper (:func:`hankpdf.engine.background.flat_paper_color`).
It does not use an ink-coverage ratio: a normal page of text has 1% to 5%
ink, and a coverage rule sent such pages to a full-page JPEG.

Routes, in the order the router tests them:

- ALREADY_OPTIMIZED: pass-through. Triage and the per-page gate decide it,
  not this module.
- PHOTO_ONLY: one continuous-tone image of the page. The picture regions
  cover most of the page, or the mask-resolution rule kept the page
  continuous-tone (the worker decides that case).
- BLANK: no ink, no picture, flat paper. One rectangle in the paper colour.
- TEXT_ONLY: ink over flat paper. The mask over one paper-colour rectangle.
- TEXT_AND_PICTURES: as TEXT_ONLY, plus one cropped continuous-tone image
  for each picture region.
- MIXED: ink over a background that is not flat. The mask over a
  low-resolution background image.
- MIXED_AND_PICTURES: as MIXED, plus the cropped picture images.

The mask holds no ink inside a picture region. The background under a
picture region is "don't care": the picture image covers it. The mask is
split into one mask per ink colour (:mod:`hankpdf.engine.ink`); the routes
that have a mask paint each of them in its own colour.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

import numpy as np
from PIL import Image

from hankpdf._pillow_hardening import ensure_capped
from hankpdf.engine.background import (
    BackgroundLayer,
    background_needs_colour,
    build_background,
    coarsen_background,
    flat_paper_color,
)
from hankpdf.engine.ink import InkSplit, split_ink
from hankpdf.engine.regions import PictureRegions, boxes_mask, detect_picture_regions

ensure_capped()

LIGHT_PIXEL_VALUE = 230  # public: shared with foreground.detect_paper_color


class PageStrategy(Enum):
    """Per-page codec route."""

    ALREADY_OPTIMIZED = "already_optimized"
    TEXT_ONLY = "text_only"
    PHOTO_ONLY = "photo_only"
    MIXED = "mixed"
    BLANK = "blank"
    TEXT_AND_PICTURES = "text_and_pictures"
    MIXED_AND_PICTURES = "mixed_and_pictures"


#: Routes that paint the 1-bit mask over a background layer image.
BACKGROUND_ROUTES = frozenset({PageStrategy.MIXED, PageStrategy.MIXED_AND_PICTURES})
#: Routes that paint the 1-bit mask over one flat paper rectangle.
FLAT_PAPER_ROUTES = frozenset({PageStrategy.TEXT_ONLY, PageStrategy.TEXT_AND_PICTURES})


def classify_page(
    *,
    pictures_dominate: bool,
    has_pictures: bool,
    has_ink: bool,
    flat_paper: bool,
) -> PageStrategy:
    """Return the route for a page from its measured properties."""
    if pictures_dominate:
        return PageStrategy.PHOTO_ONLY
    if flat_paper:
        if has_pictures:
            return PageStrategy.TEXT_AND_PICTURES
        return PageStrategy.TEXT_ONLY if has_ink else PageStrategy.BLANK
    return PageStrategy.MIXED_AND_PICTURES if has_pictures else PageStrategy.MIXED


@dataclass(frozen=True)
class PageRoute:
    """The route of one page and the layers the router built for it.

    ``mask`` has no ink inside a picture region. ``background`` is set for
    the routes in :data:`BACKGROUND_ROUTES`. ``paper_color`` is set for
    BLANK and the routes in :data:`FLAT_PAPER_ROUTES`. ``ink`` holds one
    mask per ink colour. ``background_rgb`` is False when the background
    has no colour of its own (the ink colours are in the masks).
    ``background_divisor`` is 2 or 3 when the background layer passed the
    coarse-background check at 1/2 or 1/3 of ``bg_dpi`` (only with
    ``adaptive_background``), else 1.
    """

    strategy: PageStrategy
    mask: Image.Image
    regions: PictureRegions
    background: BackgroundLayer | None
    paper_color: tuple[int, int, int] | None
    ink: InkSplit | None = None
    background_rgb: bool = True
    background_divisor: int = 1


def route_page(
    raster: Image.Image,
    *,
    mask: Image.Image,
    render_dpi: float,
    bg_dpi: float,
    adaptive_background: bool = False,
) -> PageRoute:
    """Detect the picture regions of ``raster`` and choose the route of the page.

    ``mask`` is the 1-bit ink mask of ``raster``. ``render_dpi`` is the DPI
    of ``raster`` and ``bg_dpi`` the DPI of the background layer.
    """
    regions = detect_picture_regions(raster, dpi=render_dpi)
    if regions.dominant:
        return PageRoute(
            strategy=PageStrategy.PHOTO_ONLY,
            mask=mask,
            regions=regions,
            background=None,
            paper_color=None,
        )
    in_boxes = boxes_mask(raster.size, regions.boxes) if regions.boxes else None
    mask_arr = np.asarray(mask.convert("1"), dtype=bool)
    if in_boxes is not None:
        mask_arr = mask_arr & ~in_boxes
    # One mask per ink colour. Components that are not ink, or whose colour
    # group is too small for its own stream, leave the mask: the background
    # layer keeps their pixels.
    ink = split_ink(raster, Image.fromarray(mask_arr).convert("1"), dpi=render_dpi)
    mask_arr = ink.mask
    mask = Image.fromarray(mask_arr).convert("1")
    has_ink = bool(mask_arr.any())
    del mask_arr

    background = build_background(
        raster,
        mask=mask,
        source_dpi=render_dpi,
        target_dpi=bg_dpi,
        dont_care_boxes=in_boxes,
    )
    paper = flat_paper_color(
        raster,
        mask=mask,
        background=background,
        source_dpi=render_dpi,
        dont_care_boxes=in_boxes,
        marks=ink.to_background,
    )
    strategy = classify_page(
        pictures_dominate=False,
        has_pictures=bool(regions.boxes),
        has_ink=has_ink,
        flat_paper=paper is not None,
    )
    rgb = strategy in BACKGROUND_ROUTES and background_needs_colour(
        raster,
        background=background,
        ink_mask=ink.mask,
        marks=ink.to_background,
        source_dpi=render_dpi,
        dont_care_boxes=in_boxes,
    )
    divisor = 1
    if adaptive_background and strategy in BACKGROUND_ROUTES:
        background, divisor = coarsen_background(
            raster,
            mask=mask,
            background=background,
            source_dpi=render_dpi,
            target_dpi=bg_dpi,
            dont_care_boxes=in_boxes,
        )
    return PageRoute(
        strategy=strategy,
        mask=mask,
        regions=regions,
        background=background if strategy in BACKGROUND_ROUTES else None,
        paper_color=paper if strategy not in BACKGROUND_ROUTES else None,
        ink=ink,
        background_rgb=rgb,
        background_divisor=divisor,
    )
