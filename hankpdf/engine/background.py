"""Background-layer extraction.

In MRC output the page is a low-resolution background image with a 1-bit
ink mask painted over it. The background only has to look right where the
mask does not paint. This module builds that background in three steps:

1. Grow the mask into a "don't care" region. The soft anti-aliased edge of
   each glyph lies outside the mask. If it stays in the background, it shows
   as a halo, and JPEG spends most of its bits on those halos.
2. Downsample with a mask-aware area average. Each target pixel is the mean
   of the source pixels that are outside the don't-care region.
3. Fill the target pixels that got no valid source pixel with a pull-push
   (normalized-convolution pyramid) fill. The fill is smooth and has no
   ringing.

The downsample runs before the fill, so the only full-resolution buffers
are the raster, the mask, one float32 weight plane and one float32 channel
plane. The pyramid runs at the target resolution only.
"""

from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np
import numpy.typing as npt
from PIL import Image

from hankpdf._pillow_hardening import ensure_capped

ensure_capped()

# A target pixel whose valid weight is at or below this value is a hole.
# The weight is the fraction of the pixel's source area that is valid
# (1.0 = fully valid). An area average of an all-invalid footprint is
# exactly 0.0, so this guard only absorbs float round-off.
_HOLE_WEIGHT = 1e-6


def background_dilation_radius_px(source_dpi: float) -> int:
    """Return the radius, in source pixels, that grows the mask into the don't-care region.

    The radius is 1 px per 150 DPI, and at least 1 px. At 300 DPI this gives
    2 px, a 5x5 structuring element. Measured on real 300 DPI office scans
    (2026-11): a 5x5 dilation before a smooth fill cut the background JPEG
    from 83 KB to 34 KB per page at the same DPI and quality, because the
    anti-aliased glyph edges no longer stay in the background as halos.
    """
    return max(1, round(source_dpi / 150))


def _dont_care_region(mask: npt.NDArray[np.bool_], radius_px: int) -> npt.NDArray[np.bool_]:
    """Grow ``mask`` by a square (2r+1)x(2r+1) structuring element."""
    if radius_px <= 0 or not mask.any():
        return mask.copy()
    side = 2 * radius_px + 1
    kernel = np.ones((side, side), dtype=np.uint8)
    grown = cv2.dilate(mask.astype(np.uint8), kernel)
    return grown.astype(bool)


def _reduce_2x2(arr: npt.NDArray[np.float32]) -> npt.NDArray[np.float32]:
    """Sum 2x2 blocks. Odd edges get a zero pad, which adds no weight."""
    h, w = arr.shape[:2]
    nh, nw = (h + 1) // 2, (w + 1) // 2
    pad = [(0, 2 * nh - h), (0, 2 * nw - w)] + [(0, 0)] * (arr.ndim - 2)
    padded = np.pad(arr, pad)
    shaped = padded.reshape(nh, 2, nw, 2, *arr.shape[2:])
    summed: npt.NDArray[np.float32] = shaped.sum(axis=(1, 3), dtype=np.float32)
    return summed


def _pull_push_fill(
    total: npt.NDArray[np.float32],
    weight: npt.NDArray[np.float32],
    fallback: npt.NDArray[np.float32],
) -> npt.NDArray[np.float32]:
    """Fill the holes of a weighted image with a pull-push pyramid.

    ``total`` is the weighted colour sum (H, W, 3) and ``weight`` is the sum
    of the weights (H, W). Pixels with weight keep ``total / weight``.

    Pull: halve (sum, weight) by 2x2 sums until every pixel has weight or the
    level is 1x1. Push: walk back up. At each level, a pixel with no weight
    takes the bilinear upsample of the coarser level. A 1x1 level with no
    weight takes ``fallback``. That only happens if no pixel has weight.
    """
    totals = [total]
    weights = [weight]
    while (weights[-1] <= _HOLE_WEIGHT).any() and weights[-1].shape != (1, 1):
        totals.append(_reduce_2x2(totals[-1]))
        weights.append(_reduce_2x2(weights[-1]))

    coarse: npt.NDArray[np.float32] | None = None
    for lvl_total, lvl_weight in zip(reversed(totals), reversed(weights), strict=True):
        has = lvl_weight > _HOLE_WEIGHT
        value = np.empty(lvl_total.shape, dtype=np.float32)
        np.divide(lvl_total, lvl_weight[..., None], out=value, where=has[..., None])
        if coarse is None:
            value[~has] = fallback
        else:
            h, w = lvl_weight.shape
            up = cv2.resize(coarse, (w, h), interpolation=cv2.INTER_LINEAR)
            value[~has] = up.reshape(h, w, -1)[~has]
        coarse = value
    if coarse is None:  # pragma: no cover - the loop always runs at least once
        msg = "pull-push fill produced no level"
        raise AssertionError(msg)
    return coarse


def _masked_downsample_fill(
    rgb: npt.NDArray[np.uint8],
    dont_care: npt.NDArray[np.bool_],
    size: tuple[int, int],
) -> tuple[npt.NDArray[np.uint8], npt.NDArray[np.float32]]:
    """Area-average ``rgb`` to ``size`` (w, h) over valid pixels, then fill holes.

    Valid pixels are the pixels outside ``dont_care``. The area average of
    the valid pixels is ``resize(rgb * valid) / resize(valid)``. Target pixels
    with no valid weight are filled by :func:`_pull_push_fill`.

    Returns the image and the valid weight of each target pixel (the share
    of its source area that is valid, 0.0 to 1.0).
    """
    if not dont_care.any():
        out = cv2.resize(rgb, size, interpolation=cv2.INTER_AREA).astype(np.uint8, copy=False)
        return out, np.ones((size[1], size[0]), dtype=np.float32)

    if dont_care.all():
        # The whole page is don't-care: nothing shows through the mask.
        # Return a uniform image at the mean colour of the raster. This is
        # finite for every input and is cheap to encode.
        mean = np.asarray(cv2.mean(rgb)[:3], dtype=np.float64)
        colour = np.clip(np.rint(mean), 0, 255).astype(np.uint8)
        uniform = np.broadcast_to(colour, (size[1], size[0], 3)).copy()
        return uniform, np.zeros((size[1], size[0]), dtype=np.float32)

    valid = np.logical_not(dont_care).astype(np.float32)
    weight = cv2.resize(valid, size, interpolation=cv2.INTER_AREA).astype(np.float32, copy=False)
    total = np.empty((size[1], size[0], 3), dtype=np.float32)
    # One channel at a time: this keeps one full-resolution float32 plane
    # alive, not three.
    for c in range(3):
        plane = rgb[..., c].astype(np.float32)
        plane *= valid
        total[..., c] = cv2.resize(plane, size, interpolation=cv2.INTER_AREA)
        del plane
    del valid

    fallback = np.asarray(cv2.mean(rgb)[:3], dtype=np.float32)
    filled = _pull_push_fill(total, weight, fallback)
    return np.clip(np.rint(filled), 0, 255).astype(np.uint8), weight


@dataclass(frozen=True)
class BackgroundLayer:
    """The output of :func:`build_background`.

    ``weight`` holds, for each background pixel, the share of its source
    area that is outside the don't-care region (0.0 to 1.0). A pixel with
    weight 0.0 is all fill.
    """

    image: Image.Image
    weight: npt.NDArray[np.float32]


def build_background(
    raster: Image.Image,
    *,
    mask: Image.Image,
    source_dpi: float,
    target_dpi: float,
    dont_care_boxes: npt.NDArray[np.bool_] | None = None,
) -> BackgroundLayer:
    """Produce the background layer at ``target_dpi``, with its valid weights.

    Pixels inside the dilated mask are replaced by a smooth fill from their
    surroundings. Pixels outside it keep their content, area-averaged to the
    target size. ``dont_care_boxes`` (a bool array of the raster size) adds
    more don't-care pixels: the picture regions, which a cropped image
    covers. Output size is ``max(1, round(dim * target_dpi / source_dpi))``
    per axis. When ``target_dpi == source_dpi`` the same code runs at scale 1.
    Both DPI values may be fractional; only the output size is rounded.
    """
    rgb = np.asarray(raster.convert("RGB"), dtype=np.uint8)
    mask_arr = np.asarray(mask.convert("1"), dtype=bool)
    dont_care = _dont_care_region(mask_arr, background_dilation_radius_px(source_dpi))
    del mask_arr
    if dont_care_boxes is not None:
        dont_care |= dont_care_boxes

    scale = target_dpi / source_dpi
    size = (
        max(1, round(raster.size[0] * scale)),
        max(1, round(raster.size[1] * scale)),
    )
    out, weight = _masked_downsample_fill(rgb, dont_care, size)
    return BackgroundLayer(image=Image.fromarray(out, mode="RGB"), weight=weight)


def extract_background(
    raster: Image.Image,
    *,
    mask: Image.Image,
    source_dpi: float,
    target_dpi: float,
) -> Image.Image:
    """Produce the background layer at ``target_dpi`` (see :func:`build_background`)."""
    return build_background(raster, mask=mask, source_dpi=source_dpi, target_dpi=target_dpi).image


# ── Flat-paper test ──────────────────────────────────────────────────────
#
# A page whose background is plain paper needs no background image: one
# rectangle in the paper colour is enough. The test is structural: EVERY
# tested background pixel must be within the scanner noise of the paper
# colour. One pixel outside keeps the background layer. A coverage ratio is
# not used, because a single pale highlight or a light pencil line is a
# small share of the page and still carries meaning.
#
# Constants measured 2026-11-11 on all 105 pages of a 300 DPI colour office
# scan (metrics only), with the background at 100 DPI:
#
# - The noise of paper. The paper of that scan is white and clipped. Per
#   page, the 99.99th percentile of the deviation of tested pixels from the
#   paper colour had a median of 4.4 and a 90th percentile of 7.0 grey
#   levels. The tolerance is 8: just above the noise of 9 pages in 10. A
#   page with textured paper (a 1931 public scan: robust sigma 3.5) keeps
#   its background, which is the safe result.
# - The halo of printed ink. The scan blur and the JPEG ringing of the
#   source leave a halo around black glyphs that the 2 px don't-care growth
#   does not remove. Per page, the maximum deviation of all pixels more
#   than 2 px from the ink had a median of 110 grey levels; more than 8 px
#   from the ink, 23 (90th percentile 31); more than 16 px, 14. So the test
#   has three zones around strong ink (sizes at 300 DPI): within 8 px the
#   pixels are not tested; from 8 to 16 px the tolerance is 48; beyond
#   16 px it is 8. A pale yellow highlight differs from white paper by 60
#   to 120 levels in its blue channel, so the middle zone still sees it.
#   Known limit: a mark that lies completely within 8 px (0.7 mm) of black
#   ink is not tested.
# - Strong ink. Only mask pixels at least 64 grey levels darker than the
#   paper make halo zones. A faint mark that the mask catches in part (a
#   light pencil line) makes no halo zone, so the rest of the mark is still
#   tested and keeps the background layer. Coloured ink makes halo zones
#   too: each ink colour has its own mask and fill colour
#   (hankpdf.engine.ink), so its colour does not depend on the background.

FLAT_PAPER_TOLERANCE = 8
_HALO_TOLERANCE = 48
_HALO_INNER_PX_300 = 8
_HALO_PX_300 = 16
_STRONG_INK_CONTRAST = 64
# A background pixel is tested only when at least half of its area is valid.
_MIN_TEST_WEIGHT = 0.5
# With fewer tested pixels than this share of the background, the test
# cannot say that the paper is flat, and the background layer stays.
_MIN_TESTED_FRACTION = 0.02


def halo_radius_px(source_dpi: float, *, inner: bool = False) -> int:
    """Return a halo-zone radius around strong ink, in source pixels.

    ``inner=True`` gives the radius of the untested zone. Otherwise the
    radius of the outer edge of the zone with the halo tolerance.
    """
    px_300 = _HALO_INNER_PX_300 if inner else _HALO_PX_300
    return max(1, round(px_300 * source_dpi / 300.0))


def _touched(
    binary: npt.NDArray[np.uint8], radius_px: int, size: tuple[int, int]
) -> npt.NDArray[np.bool_]:
    """Grow ``binary`` by ``radius_px``; mark the target pixels (``size`` w, h) it touches."""
    if not binary.any():
        return np.zeros((size[1], size[0]), dtype=bool)
    side = 2 * radius_px + 1
    grown = cv2.dilate(binary, np.ones((side, side), np.uint8))
    out: npt.NDArray[np.bool_] = (
        cv2.resize(grown.astype(np.float32), size, interpolation=cv2.INTER_AREA) > 0
    )
    return out


def flat_paper_color(
    raster: Image.Image,
    *,
    mask: Image.Image,
    background: BackgroundLayer,
    source_dpi: float,
    dont_care_boxes: npt.NDArray[np.bool_] | None = None,
    marks: npt.NDArray[np.bool_] | None = None,
) -> tuple[int, int, int] | None:
    """Return the paper colour when the background is flat paper, else None.

    See the comment block above for the rule and its measured constants.
    ``marks`` (raster size) are pixels that left the ink mask and live in
    the background layer (hankpdf.engine.ink). The background pixels that
    hold them are always tested, with the paper tolerance, also in the halo
    zones: a light pencil line next to text must not be smoothed away.
    """
    bg = np.asarray(background.image, dtype=np.int16)
    h, w = bg.shape[:2]
    candidates = background.weight >= _MIN_TEST_WEIGHT
    if not candidates.any():
        return None
    paper = np.median(bg[candidates], axis=0)
    paper_grey = float(paper @ np.array([0.299, 0.587, 0.114]))

    gray = np.asarray(raster.convert("L"), dtype=np.uint8)
    mask_arr = np.asarray(mask.convert("1"), dtype=bool)
    strong = (mask_arr & (gray <= paper_grey - _STRONG_INK_CONTRAST)).astype(np.uint8)
    del gray, mask_arr
    near = _touched(strong, halo_radius_px(source_dpi, inner=True), (w, h))
    halo = _touched(strong, halo_radius_px(source_dpi), (w, h))
    del strong
    if dont_care_boxes is not None:
        boxes_low = cv2.resize(
            dont_care_boxes.astype(np.float32), (w, h), interpolation=cv2.INTER_AREA
        )
        near |= boxes_low > 0

    tested = candidates & ~near
    if tested.sum() < _MIN_TESTED_FRACTION * tested.size:
        return None
    deviation = np.abs(bg - paper).max(axis=-1)
    tolerance = np.where(halo, _HALO_TOLERANCE, FLAT_PAPER_TOLERANCE)
    if marks is not None and marks.any():
        held = cv2.resize(marks.astype(np.float32), (w, h), interpolation=cv2.INTER_AREA) > 0
        tested |= held
        tolerance = np.where(held, FLAT_PAPER_TOLERANCE, tolerance)
    if bool((deviation[tested] > tolerance[tested]).any()):
        return None
    r, g, b = (int(v) for v in np.clip(np.rint(paper), 0, 255))
    return (r, g, b)


# ── Grey or RGB background ───────────────────────────────────────────────
#
# Each ink colour has its own mask (hankpdf.engine.ink), so the colour of
# the ink does not need the background. The background is RGB only when it
# holds colour of its own, measured after the ink is out of it:
# - marks that left the mask with colour (at least _COLOUR_MARK_PX_300
#   coloured pixels at 300 DPI), or
# - a coloured region (channel spread above 15, the verifier's colour
#   tolerance) more than _COLOUR_FRINGE_PX_300 from the ink and outside the
#   picture boxes, of at least the verifier's smallest coloured region
#   (200 px at 300 DPI, scaled to the background DPI), or coloured pixels on
#   more than 0.1% of the background (the verifier's colour share).
# Near the ink the scanner and the 4:2:0 chroma of JPEG sources leave colour
# fringes up to one 16 px chroma block from black text; they are not
# content. Measured 2026-11-11 on 12 pages of a 300 DPI colour office scan:
# with a 16 px fringe zone, the remaining coloured regions were the marks
# that had left the mask; an RGB background cost 2.3 to 2.8 KB more than a
# grey one per page.

_COLOUR_SPREAD = 15
_COLOUR_FRINGE_PX_300 = 16
_COLOUR_REGION_PX_300 = 200
_COLOUR_MARK_PX_300 = 200
_COLOUR_SHARE = 0.001


def background_needs_colour(
    raster: Image.Image,
    *,
    background: BackgroundLayer,
    ink_mask: npt.NDArray[np.bool_],
    marks: npt.NDArray[np.bool_],
    source_dpi: float,
    dont_care_boxes: npt.NDArray[np.bool_] | None = None,
) -> bool:
    """Return True when the background layer holds colour of its own (see above)."""
    scale = source_dpi / 300.0
    if marks.any():
        rgb = np.asarray(raster.convert("RGB"), dtype=np.int16)[marks]
        coloured = int(((rgb.max(axis=-1) - rgb.min(axis=-1)) > _COLOUR_SPREAD).sum())
        if coloured >= max(1, round(_COLOUR_MARK_PX_300 * scale * scale)):
            return True
    bg = np.asarray(background.image, dtype=np.int16)
    h, w = bg.shape[:2]
    coloured_bg = ((bg.max(axis=-1) - bg.min(axis=-1)) > _COLOUR_SPREAD) & (
        background.weight >= _MIN_TEST_WEIGHT
    )
    if not coloured_bg.any():
        return False
    fringe = _touched(
        ink_mask.astype(np.uint8), max(1, round(_COLOUR_FRINGE_PX_300 * scale)), (w, h)
    )
    if dont_care_boxes is not None:
        fringe |= (
            cv2.resize(dont_care_boxes.astype(np.float32), (w, h), interpolation=cv2.INTER_AREA) > 0
        )
    far = coloured_bg & ~fringe
    if far.mean() > _COLOUR_SHARE:
        return True
    n, _, stats, _ = cv2.connectedComponentsWithStats(far.astype(np.uint8), connectivity=8)
    bg_dpi = source_dpi * w / raster.size[0]
    min_region = max(1, round(_COLOUR_REGION_PX_300 * (bg_dpi / 300.0) ** 2))
    return bool(n > 1 and int(stats[1:, cv2.CC_STAT_AREA].max()) >= min_region)


# ── Adaptive background resolution ───────────────────────────────────────
#
# A background that holds nothing fine (clean paper, a smooth tint) does not
# need the planned DPI. After the full background is built, a coarser one
# is built with the same masked method, at 1/2 of the planned DPI and, when
# that passes, at 1/3. A coarser layer is accepted only when it reproduces
# the full layer everywhere that counts: scaled back to the full grid with
# nearest-neighbour and with bilinear interpolation (the two ways a viewer
# draws an image), the largest absolute deviation per channel over every
# pixel that is not don't-care stays within FLAT_PAPER_TOLERANCE. One pixel
# outside keeps the finer layer: a faint mark, the edge of a stain, a
# shaded band or a highlight fails the check. The rule is structural, not
# a ratio.

COARSE_BACKGROUND_DIVISORS = (2, 3)


def _within_tolerance(
    full: npt.NDArray[np.int16], coarse: Image.Image, valid: npt.NDArray[np.bool_]
) -> bool:
    """Return True when ``coarse`` scaled back to ``full`` stays within the tolerance on ``valid``."""
    h, w = full.shape[:2]
    small = np.asarray(coarse, dtype=np.uint8)
    for interpolation in (cv2.INTER_NEAREST, cv2.INTER_LINEAR):
        up = cv2.resize(small, (w, h), interpolation=interpolation).astype(np.int16)
        if int(np.abs(up - full)[valid].max(initial=0)) > FLAT_PAPER_TOLERANCE:
            return False
    return True


def coarsen_background(
    raster: Image.Image,
    *,
    mask: Image.Image,
    background: BackgroundLayer,
    source_dpi: float,
    target_dpi: float,
    dont_care_boxes: npt.NDArray[np.bool_] | None = None,
) -> tuple[BackgroundLayer, int]:
    """Return the coarsest background that passes the check above, and its divisor.

    The divisor is 1 when the full layer stays.
    """
    full = np.asarray(background.image, dtype=np.int16)
    valid = background.weight > 0
    if not valid.any():
        return background, 1
    best, best_divisor = background, 1
    for divisor in COARSE_BACKGROUND_DIVISORS:
        coarse = build_background(
            raster,
            mask=mask,
            source_dpi=source_dpi,
            target_dpi=target_dpi / divisor,
            dont_care_boxes=dont_care_boxes,
        )
        if not _within_tolerance(full, coarse.image, valid):
            break
        best, best_divisor = coarse, divisor
    return best, best_divisor
