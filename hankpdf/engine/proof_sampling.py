"""Reduce native PDFium pixels to the image edit's grid using bounded RGB bands."""

from __future__ import annotations

import math
from collections.abc import Callable

from PIL import Image

_Size = tuple[int, int]
_ReadRows = Callable[[int, int], Image.Image]
_BOX_RADIUS = 0.5


def _source_rows(row: int, scale: float, height: int) -> tuple[int, int]:
    """Return the source sample centres covered by this output row in Pillow's BOX filter."""
    centre = (row + 0.5) * scale
    radius = scale * 0.5
    first = max(0, int(centre - radius + 0.5))
    last = min(height, int(centre + radius + 0.5))
    # BOX includes centres in (-0.5, 0.5] in filter coordinates. Compute
    # these from the whole image. A fractional crop re-centres the filter,
    # which can move a half-pixel tie to the neighbouring row.
    inv_scale = 1.0 / scale
    if (first - centre + 0.5) * inv_scale <= -_BOX_RADIUS:
        first += 1
    if (last - 1 - centre + 0.5) * inv_scale > _BOX_RADIUS:
        last -= 1
    return first, last


def _box_rows(read: _ReadRows, source: _Size, target: _Size, top: int, bottom: int) -> Image.Image:
    """Read the bands needed for the target interval on the whole-image BOX grid."""
    if source == target:
        return read(top, bottom)
    scale = source[1] / target[1]
    spans = [_source_rows(row, scale, source[1]) for row in range(top, bottom)]
    first, last = spans[0][0], spans[-1][1]
    band = read(first, last)
    # Pillow 13 rounds to RGB8 between passes. Its whole-image resize
    # starts with the vertical pass when height loses more than twice
    # as many pixels as width (libImaging/Resample.c).
    horizontal_first = source[1] - target[1] <= 2 * (source[0] - target[0])
    if horizontal_first and band.width != target[0]:
        band = band.resize((target[0], band.height), Image.Resampling.BOX)
    if source[1] == target[1]:
        return band
    result = Image.new("RGB", (band.width, bottom - top))
    for row, (start, stop) in enumerate(spans):
        area = (0, start - first, band.width, stop - first)
        result.paste(band.resize((band.width, 1), Image.Resampling.BOX, box=area), (0, row))
    if result.width != target[0]:
        result = result.resize((target[0], result.height), Image.Resampling.BOX)
    return result


def sample_proof_image(
    read_native: _ReadRows, native: _Size, edited: _Size, max_pixels: int
) -> Image.Image:
    """BOX-reduce source to edit size, then apply the common proof pixel cap.

    The edit calls this with its own native size as both sizes. Thus both
    sides use the same final sampling grid, even when the edit exceeds the
    cap. Each native read spans rows of the PDFium page rendered at scale 1.
    """
    if native[0] * native[1] <= max_pixels:
        full = read_native(0, native[1])
        return full if native == edited else full.resize(edited, Image.Resampling.BOX)

    scale = min(1.0, math.sqrt(max_pixels / (edited[0] * edited[1])))
    proof = (max(1, int(edited[0] * scale)), max(1, int(edited[1] * scale)))

    def read_edited(top: int, bottom: int) -> Image.Image:
        return _box_rows(read_native, native, edited, top, bottom)

    # Both stages round their source bands outwards. Reserve room for
    # those edge rows before mapping the available rows to proof pixels.
    edge_rows = 2 * math.ceil(native[1] / edited[1]) + 2
    usable_rows = max_pixels // native[0] - edge_rows
    step = max(1, usable_rows * proof[1] // native[1])
    result = Image.new("RGB", proof)
    for top in range(0, proof[1], step):
        bottom = min(top + step, proof[1])
        result.paste(_box_rows(read_edited, edited, proof, top, bottom), (0, top))
    return result
