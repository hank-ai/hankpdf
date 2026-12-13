"""Per-mode background profile.

This module is the single place that knows the background DPI and the JPEG
chroma subsampling that each mode uses when the caller does not set them.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Final

from hankpdf.types import ChromaSubsampling, CompressOptions, Mode

# Mode defaults: (background DPI, background JPEG chroma subsampling).
#
# Where the values come from:
# - Internet Archive recode_pdf downsamples the MRC background by a factor
#   of 3. DjVu encodes the background at one third of the scan DPI. For a
#   300 DPI scan both give 100 DPI.
# - Ghostscript's /ebook preset uses 4:2:0 chroma for colour images.
# - Safe mode keeps the conservative values: 150 DPI and 4:4:4, which keep
#   thin colored strokes in the background sharp.
_MODE_BACKGROUND: Final[dict[Mode, tuple[int, ChromaSubsampling]]] = {
    "fast": (100, "4:2:0"),
    "standard": (100, "4:2:0"),
    "safe": (150, "4:4:4"),
}


@dataclass(frozen=True)
class InplaceProfile:
    """The in-place settings of one mode (hankpdf.engine.inplace)."""

    # Target resolution of a downsampled image; an image is downsampled
    # when its largest effective DPI is above 1.5 x this.
    target_dpi: int
    # The three floors of the guard (inplace.guard_scores) that a
    # re-encoded image must hold against its source at the output size:
    mean_floor: float  # the luma mean SSIM
    luma_tile_floor: float  # the luma worst 32 x 32 tile
    colour_tile_floor: float  # the worst 32 x 32 tile of the worst colour channel


# Mode defaults of the in-place path. The mean floors come from the public
# colour-photo scan (ARCHITECTURE.md section 4.3.6): the mean SSIM falls
# slowly from JPEG quality 55 to 35 and fast below 30; "safe" stays above
# that bend, "standard" sits at it, "fast" accepts about quality 25. The
# tile and colour floors come from generated images and a private
# page-level run (2026-11-11): luma tile 0.85 / 0.90 / 0.92, colour tile
# 0.60 / 0.60 / 0.75. Change a mode here; tests/unit/engine/test_profile.py
# pins the table.
_MODE_INPLACE: Final[dict[Mode, InplaceProfile]] = {
    "fast": InplaceProfile(
        target_dpi=200, mean_floor=0.975, luma_tile_floor=0.85, colour_tile_floor=0.60
    ),
    "standard": InplaceProfile(
        target_dpi=200, mean_floor=0.985, luma_tile_floor=0.90, colour_tile_floor=0.60
    ),
    "safe": InplaceProfile(
        target_dpi=200, mean_floor=0.99, luma_tile_floor=0.92, colour_tile_floor=0.75
    ),
}


def resolve_inplace_profile(options: CompressOptions) -> InplaceProfile:
    """Return the in-place profile for ``options``.

    An explicit ``inplace_target_dpi`` overrides the target DPI and an
    explicit ``inplace_ssim_floor`` overrides the mean floor; every other
    value is the default of ``options.mode``.
    """
    profile = _MODE_INPLACE[options.mode]
    if options.inplace_target_dpi is not None:
        profile = replace(profile, target_dpi=options.inplace_target_dpi)
    if options.inplace_ssim_floor is not None:
        profile = replace(profile, mean_floor=float(options.inplace_ssim_floor))
    return profile


def resolve_background_profile(options: CompressOptions) -> tuple[int, ChromaSubsampling]:
    """Return the (background DPI, chroma subsampling) for ``options``.

    An explicit ``target_bg_dpi`` or ``bg_chroma_subsampling`` always wins.
    A ``None`` value takes the default of ``options.mode``.
    """
    default_dpi, default_chroma = _MODE_BACKGROUND[options.mode]
    dpi = default_dpi if options.target_bg_dpi is None else options.target_bg_dpi
    chroma = (
        default_chroma if options.bg_chroma_subsampling is None else options.bg_chroma_subsampling
    )
    return dpi, chroma
