"""Tests for hankpdf.engine.background — background layer extraction."""

from __future__ import annotations

import cv2
import numpy as np
from PIL import Image

from hankpdf.engine.background import extract_background


def _raster_with_dark_blob(width: int = 600, height: int = 600) -> Image.Image:
    """Mostly-cream raster with a black blob in the middle (the 'text')."""
    arr = np.full((height, width, 3), 235, dtype=np.uint8)  # cream paper
    arr[200:400, 200:400] = 20  # dark blob
    return Image.fromarray(arr)


def _mask_over_blob(width: int = 600, height: int = 600) -> Image.Image:
    arr = np.zeros((height, width), dtype=bool)
    arr[200:400, 200:400] = True
    return Image.fromarray(arr).convert("1")


def test_background_is_downsampled_to_target_dimensions() -> None:
    """If input is 600x600 at 300 DPI source and we target 150 bg DPI, output is 300x300."""
    raster = _raster_with_dark_blob()  # treat as rendered at 300 DPI
    mask = _mask_over_blob()
    bg = extract_background(raster, mask=mask, source_dpi=300, target_dpi=150)
    assert bg.size == (300, 300)


def test_target_dpi_equal_to_source_keeps_dimensions() -> None:
    raster = _raster_with_dark_blob(400, 400)
    mask = _mask_over_blob(400, 400)
    bg = extract_background(raster, mask=mask, source_dpi=300, target_dpi=300)
    assert bg.size == (400, 400)


def test_masked_region_is_inpainted_to_surrounding_color() -> None:
    """The dark text region should be replaced by the cream paper color."""
    raster = _raster_with_dark_blob()
    mask = _mask_over_blob()
    bg = extract_background(raster, mask=mask, source_dpi=300, target_dpi=300)
    arr = np.asarray(bg.convert("RGB"), dtype=np.int16)
    # At the downsampled center of where the blob was, pixels should be light
    # (>= 200), not near-black (<50).
    center = arr[300, 300]
    assert center.mean() > 180, f"inpaint failed — center still dark: {center}"


def test_background_mode_is_rgb() -> None:
    raster = _raster_with_dark_blob()
    mask = _mask_over_blob()
    bg = extract_background(raster, mask=mask, source_dpi=300, target_dpi=150)
    assert bg.mode == "RGB"


def test_empty_mask_just_downsamples() -> None:
    """When nothing needs inpainting, output should be the raster downsampled."""
    raster = _raster_with_dark_blob()
    empty_mask = Image.fromarray(np.zeros((600, 600), dtype=bool)).convert("1")
    bg = extract_background(raster, mask=empty_mask, source_dpi=300, target_dpi=150)
    # Dark blob is preserved (nothing was masked → nothing was inpainted) but
    # the image is half size.
    assert bg.size == (300, 300)
    arr = np.asarray(bg.convert("RGB"))
    # Should still have a dark region near the middle (it wasn't inpainted).
    assert arr[150, 150].mean() < 60


_PAPER = 235
_NOISE_AMP = 3  # the fixture paper varies uniformly in [PAPER-3, PAPER+3]
_HALO_GREY = 128
_INK = 20


def _haloed_page(seed: int = 7) -> tuple[np.ndarray, np.ndarray]:
    """Use a 300 DPI page with noisy paper, dark strokes and a 2 px grey halo.

    The returned mask covers only the dark core of each stroke. The grey
    anti-aliased ring lies outside the mask, as it does on real scans.
    """
    rng = np.random.default_rng(seed)
    h, w = 400, 600
    gray = rng.integers(_PAPER - _NOISE_AMP, _PAPER + _NOISE_AMP + 1, size=(h, w)).astype(np.uint8)
    core = np.zeros((h, w), dtype=bool)
    for y in range(40, 360, 40):  # horizontal strokes, 4 px thick
        core[y : y + 4, 60:540] = True
    for x in range(80, 540, 60):  # vertical strokes, 3 px thick
        core[60:340, x : x + 3] = True
    ring = cv2.dilate(core.astype(np.uint8), np.ones((5, 5), np.uint8)).astype(bool) & ~core
    gray[ring] = _HALO_GREY
    gray[core] = _INK
    rgb = np.repeat(gray[..., None], 3, axis=2)
    return rgb, core


def test_background_dilation_removes_glyph_halo() -> None:
    rgb, core = _haloed_page()
    bg = extract_background(
        Image.fromarray(rgb), mask=Image.fromarray(core), source_dpi=300, target_dpi=150
    )
    arr = np.asarray(bg, dtype=np.int16)
    deviation = np.abs(arr - _PAPER).max()
    # An area average of paper pixels stays inside the noise band; +1 covers
    # the final rounding to uint8.
    assert deviation <= _NOISE_AMP + 1, f"halo left in background: max deviation {deviation}"
