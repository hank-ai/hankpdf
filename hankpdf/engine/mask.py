"""Build a 1-bit foreground / background mask for MRC segmentation.

Algorithm (docs/KNOWLEDGE.md §2.3):

1. Grayscale the input raster.
2. Gaussian pre-blur scaled with the render DPI. It smooths the glyph
   edges and lowers the scanner noise. It does not join separate glyphs.
3. Adaptive threshold (OpenCV ``adaptiveThreshold`` with Gaussian weighting):
   finds dark pixels on a light background (thin text strokes, line art).
4. Global-dark threshold: catches solid ink blobs where adaptive
   thresholding fails (signatures, stamps, thick rules) because their
   interior has no local contrast.
5. Union the two.

**Word boxes from OCR are NOT used for mask construction** — they're for
positioning the invisible OCR text layer, not for deciding which pixels are
ink. Filling rectangles at word-box locations would include whitespace
between glyphs in the mask, which bloats the foreground layer and destroys
compression quality.

Returns a PIL image in ``"1"`` mode (1 bit per pixel).
"""

from __future__ import annotations

from collections.abc import Sequence

import cv2
import numpy as np
from PIL import Image

from hankpdf._pillow_hardening import ensure_capped
from hankpdf.engine.ocr import WordBox

ensure_capped()

_ADAPTIVE_BLOCK_SIZE = 25  # must be odd; OpenCV requirement
_ADAPTIVE_C = 15  # constant subtracted from the weighted mean
_GLOBAL_DARK_THRESHOLD = 96  # absolute darkness cutoff for solid-ink regions (0-255)

# Gaussian pre-blur before the thresholds, in pixels at 300 DPI. It scales
# with the render DPI. It replaces a 3x3 morphological close, which merged
# the strokes of neighbouring glyphs. The blur lowers the scanner noise and
# smooths the glyph edges. Measured 2026-11-11 with the benchmark harness
# on 12 sampled pages of a 300 DPI colour office scan (same routes for each
# variant; OCR digit agreement, mean SSIM, mask KB per page):
#   3x3 close (old):        0.825, 0.9633, 29.7
#   sigma 0.7, C 15:        0.863, 0.9645, 33.7   <- chosen
#   sigma 1.0, C 15:        0.863, 0.9608, 31.8
#   sigma 1.4, C 13:        0.837, 0.9544, 30.3
#   sigma 1.4, C 11:        0.842, 0.9519, 30.8
# A larger sigma also broke the thin strokes of digits on a 1950 public
# newsprint scan. The chosen blur costs about 13% more mask bytes than the
# close on the same pages and gives the best digits and SSIM.
_PRE_BLUR_SIGMA_300 = 0.7
_REFERENCE_DPI = 300.0


def pre_blur_sigma_px(dpi: float) -> float:
    """Return the pre-blur sigma, in pixels, for a render at ``dpi``."""
    return _PRE_BLUR_SIGMA_300 * dpi / _REFERENCE_DPI


def build_mask(
    image: Image.Image,
    *,
    word_boxes: Sequence[WordBox] = (),  # noqa: ARG001 — kept for API stability
    dpi: float = _REFERENCE_DPI,
    close_kernel_size: int = 1,
) -> Image.Image:
    """Return a 1-bit PIL mask where True = foreground (ink pixels).

    ``dpi`` is the render DPI of ``image``. It sets the pre-blur size.
    ``close_kernel_size`` above 1 adds a morphological close after the
    thresholds. The engine does not use it: a close merges glyphs.
    """
    gray = np.asarray(image.convert("L"), dtype=np.uint8)
    sigma = pre_blur_sigma_px(dpi)
    if sigma > 0:
        gray = np.asarray(cv2.GaussianBlur(gray, (0, 0), sigma), dtype=np.uint8)

    # Adaptive threshold: find thin edges where local contrast identifies text.
    adaptive = cv2.adaptiveThreshold(
        gray,
        maxValue=255,
        adaptiveMethod=cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
        thresholdType=cv2.THRESH_BINARY_INV,
        blockSize=_ADAPTIVE_BLOCK_SIZE,
        C=_ADAPTIVE_C,
    )
    # Global dark pass: catch solid-ink regions (signatures, stamps, thick
    # rules) where adaptive threshold fails because the interior has no local
    # contrast.
    global_dark = gray < _GLOBAL_DARK_THRESHOLD
    mask = (adaptive > 0) | global_dark

    # Optional morphological close (not used by the engine).
    if close_kernel_size > 1:
        kernel = cv2.getStructuringElement(
            cv2.MORPH_RECT,
            (close_kernel_size, close_kernel_size),
        )
        mask_u8: np.ndarray = mask.astype(np.uint8) * 255
        mask_u8 = cv2.morphologyEx(mask_u8, cv2.MORPH_CLOSE, kernel)
        mask = mask_u8 > 0

    return Image.fromarray(mask).convert("1")


# ── Small-print statistic ───────────────────────────────────────────────
# The rule that uses it, and its floor, are in hankpdf.engine.render_plan.

# A component this short or this small is a speck (noise, an i-dot), not a glyph.
_GLYPH_MIN_HEIGHT_PX = 4
_GLYPH_MIN_AREA_PX = 6
# A component taller or wider than this share of the page is a rule or a box.
_GLYPH_MAX_HEIGHT_FRACTION = 0.05
_GLYPH_MAX_WIDTH_FRACTION = 0.20
# Below this many glyph-like components the median says nothing.
_GLYPH_MIN_COUNT = 20


def median_glyph_height_px(mask: Image.Image) -> float | None:
    """Return the median pixel height of the glyph-like components of ``mask``.

    A glyph-like component is an 8-connected group of ink pixels that is at
    least 4 px tall, covers at least 6 px, is at most 5% of the mask height
    tall and at most 20% of the mask width wide. Specks, rules and boxes do
    not count. The result is None when fewer than 20 components qualify.
    """
    ink = np.asarray(mask.convert("1"), dtype=np.uint8)
    height, width = ink.shape
    n_labels, _, stats, _ = cv2.connectedComponentsWithStats(ink, connectivity=8)
    # Label 0 is the background.
    comp_w = stats[1:n_labels, cv2.CC_STAT_WIDTH]
    comp_h = stats[1:n_labels, cv2.CC_STAT_HEIGHT]
    comp_area = stats[1:n_labels, cv2.CC_STAT_AREA]
    keep = (
        (comp_h >= _GLYPH_MIN_HEIGHT_PX)
        & (comp_area >= _GLYPH_MIN_AREA_PX)
        & (comp_h <= _GLYPH_MAX_HEIGHT_FRACTION * height)
        & (comp_w <= _GLYPH_MAX_WIDTH_FRACTION * width)
    )
    heights = comp_h[keep]
    if heights.size < _GLYPH_MIN_COUNT:
        return None
    return float(np.median(heights))
