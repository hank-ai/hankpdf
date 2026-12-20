"""Ink colours: split the 1-bit mask into one mask per ink colour (issue 50).

The old engine painted the whole mask of a page in one ink colour. A red
stamp, a blue signature and a light grey pencil line came out in the
dominant colour of the page, usually black. This module gives each
connected component of the mask its own colour, groups the components by
colour, and returns one mask per group. The composer paints each mask in
its own colour.

Steps (constants at 300 DPI; sizes scale with the DPI):

1. Label the 8-connected components of the mask.
2. Estimate the colour of each component from the raster. A component
   with an interior (its pixels that survive a 3x3 erosion) of at least
   ``_MIN_INTERIOR_PX_300`` pixels takes the per-channel median of the
   interior. A thin stroke has no interior: every pixel is partly paper,
   because of the anti-aliased edge and the scan blur. It takes the mean of
   the darker half of its pixels (by grey level). The darker half is the
   core of the stroke; the lighter half is the edge, mixed with paper.
3. A component whose interior varies too much in colour is not one ink.
   When most of its interior is near the colours of other groups, it is
   two inks that touch (a stamp over text): each of its pixels goes to the
   nearest group. Otherwise it is a small picture or a gradient: it leaves
   the mask and the background layer keeps its pixels.
4. Group the colours with a tolerance in CIELAB, with the lightness weight
   halved (as in the CMC l:c = 2:1 formula). The lightness of a scanned
   stroke depends on its width; its hue does not. Near-black and dark grey
   text land in one group; a red stamp, a blue pen and a light grey pencil
   mark keep their own. The grouping is a leader clustering over a hash
   grid: linear in the number of components.
5. A group must pay for its own stream: see ``MIN_GROUP_PIXELS_300``. The
   largest group always stays. A group that does not pay leaves the mask,
   and the background layer keeps its pixels. Its colour is never moved to
   a far colour.
6. At most ``MAX_INK_GROUPS`` groups. Above it the smallest groups go to
   the background layer and the page gets a warning.

All steps are linear in the number of ink pixels, except one sort of the
ink pixels (n log n), and linear in the number of components.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import cv2
import numpy as np
import numpy.typing as npt
from PIL import Image

from hankpdf._pillow_hardening import ensure_capped

ensure_capped()

_REFERENCE_DPI = 300.0

# A component uses its eroded interior when the interior has at least this
# many pixels (at 300 DPI). Below it, the stroke is thin.
_MIN_INTERIOR_PX_300 = 8

# A component with fewer pixels than this (at 300 DPI) is a speck: it has
# no reliable colour of its own and joins the group nearest in hue.
_MIN_COLOUR_PX_300 = 9

# Group code of a speck that found no group of its hue.
_SPECK = -2

# A colour with a chroma (sqrt(a^2 + b^2)) below this is grey.
_MIN_CHROMA = 15.0

# Grouping tolerance in the weighted CIELAB space (lightness divided by
# _LIGHTNESS_WEIGHT). See KNOWLEDGE.md section 2.3 for the measurements.
GROUP_TOLERANCE = 18.0
_LIGHTNESS_WEIGHT = 2.0

# A component whose interior has a colour standard deviation above this
# (weighted CIELAB units) is not one ink.
_MAX_INK_STD = 12.0

# A high-variance component is touching inks (a stamp over text) when at
# least this share of its interior is within the group tolerance of at most
# _MAX_INKS_PER_COMPONENT group colours.
_MIN_EXPLAINED_SHARE = 0.85
_MAX_INKS_PER_COMPONENT = 3

# Which groups get their own stream (measured 2026-11-11, see
# KNOWLEDGE.md section 2.3). One more /ImageMask stream costs about 330
# bytes (dictionary, JBIG2 headers, paint operators) plus its payload, about
# 0.1 to 0.4 bytes per ink pixel for small marks. A grey group needs at
# least this many ink pixels (at 300 DPI): its payload then reaches the
# fixed cost. Smaller grey groups go to the background layer, which is grey
# anyway. A coloured group always gets a stream: in the background its
# colour would need an RGB background, which cost 2.3 to 2.8 KB more than a
# grey one per page on 12 pages of a 300 DPI office scan.
MIN_GROUP_PIXELS_300 = 2500

# The most ink-colour groups on one page. See KNOWLEDGE.md section 2.3.
MAX_INK_GROUPS = 16


@dataclass(frozen=True)
class InkLayer:
    """One ink colour: a 1-bit mask (raster size) and its fill colour (RGB)."""

    mask: npt.NDArray[np.bool_]
    color: tuple[int, int, int]
    pixels: int


@dataclass(frozen=True)
class InkSplit:
    """The output of :func:`split_ink`.

    ``layers`` are ordered for painting: lighter colours first, darker last.
    ``to_background`` marks the pixels that left the mask (not ink, or a
    group too small for its own stream). ``too_many_groups`` is True when
    the page had more than :data:`MAX_INK_GROUPS` groups. ``left_out``
    counts the pixels that left the mask, by reason: ``not_ink`` (a
    high-variance component), ``speck`` (a speck with no group of its hue),
    ``small_grey`` and ``small_colour`` (a group too small for its stream).
    """

    layers: tuple[InkLayer, ...]
    to_background: npt.NDArray[np.bool_]
    too_many_groups: bool
    left_out: dict[str, int] = field(default_factory=dict)

    @property
    def mask(self) -> npt.NDArray[np.bool_]:
        """Return the union of the layer masks."""
        if not self.layers:
            return np.zeros_like(self.to_background)
        out = self.layers[0].mask.copy()
        for layer in self.layers[1:]:
            out |= layer.mask
        return out


def _to_weighted_lab(rgb: npt.NDArray[np.float32]) -> npt.NDArray[np.float32]:
    """Return (L / weight, a, b) for RGB colours in 0-255, shape (n, 3)."""
    if rgb.size == 0:
        return np.zeros((0, 3), dtype=np.float32)
    lab = cv2.cvtColor((rgb / 255.0).reshape(-1, 1, 3), cv2.COLOR_RGB2LAB)
    out: npt.NDArray[np.float32] = np.asarray(lab, dtype=np.float32).reshape(-1, 3)
    out[:, 0] /= _LIGHTNESS_WEIGHT
    return out


def _component_colours(
    labels: npt.NDArray[np.int64],
    interior: npt.NDArray[np.bool_],
    rgb: npt.NDArray[np.uint8],
    grey: npt.NDArray[np.uint8],
    n: int,
    min_interior: int,
) -> tuple[npt.NDArray[np.float32], npt.NDArray[np.bool_]]:
    """Return the colour (n, 3) of each component and whether it used its interior.

    ``labels``, ``interior``, ``rgb`` and ``grey`` hold the ink pixels only.
    """
    colours = np.zeros((n, 3), dtype=np.float32)
    interior_count = np.bincount(labels[interior], minlength=n)
    use_interior = interior_count >= min_interior

    # Interior: per-channel median.
    sel = interior & use_interior[labels]
    if sel.any():
        lab_i = labels[sel]
        counts = np.bincount(lab_i, minlength=n)
        starts = np.cumsum(counts) - counts
        for ch in range(3):
            order = np.lexsort((rgb[sel, ch], lab_i))
            values = rgb[sel, ch][order]
            mid = starts + counts // 2
            has = counts > 0
            colours[has, ch] = values[mid[has]]

    # Thin strokes: mean of the darker half by grey level.
    sel = ~use_interior[labels]
    if sel.any():
        lab_t = labels[sel]
        order = np.lexsort((grey[sel], lab_t))
        counts = np.bincount(lab_t, minlength=n)
        starts = np.cumsum(counts) - counts
        half = np.maximum(1, (counts + 1) // 2)
        idx = np.flatnonzero(counts)
        ends = starts[idx] + half[idx]
        # Reuse one prefix-sum array across channels. Even a whole page of
        # white uint8 samples sums exactly in int64.
        prefix = np.empty(lab_t.size + 1, dtype=np.int64)
        prefix[0] = 0
        for ch in range(3):
            np.cumsum(rgb[sel, ch][order], dtype=np.int64, out=prefix[1:])
            totals = prefix[ends] - prefix[starts[idx]]
            colours[idx, ch] = totals / half[idx]
    return colours, use_interior


def _interior_std(
    labels: npt.NDArray[np.int64],
    interior: npt.NDArray[np.bool_],
    lab_px: npt.NDArray[np.float32],
    n: int,
) -> npt.NDArray[np.float64]:
    """Return the largest per-channel standard deviation of each interior (0 if none)."""
    lab_i = labels[interior]
    count = np.bincount(lab_i, minlength=n).astype(np.float64)
    out = np.zeros(n, dtype=np.float64)
    safe = np.maximum(count, 1.0)
    for ch in range(3):
        v = lab_px[interior, ch].astype(np.float64)
        s1 = np.bincount(lab_i, weights=v, minlength=n)
        s2 = np.bincount(lab_i, weights=v * v, minlength=n)
        var = np.maximum(s2 / safe - (s1 / safe) ** 2, 0.0)
        out = np.maximum(out, np.sqrt(var))
    out[count == 0] = 0.0
    return out


def _leader_groups(
    colours: npt.NDArray[np.float32], weights: npt.NDArray[np.int64]
) -> tuple[npt.NDArray[np.int64], npt.NDArray[np.float64]]:
    """Group colours within the tolerance; return each colour's group and the group colours.

    The colours are first binned on a grid of a third of the tolerance, so
    the Python loop runs over the occupied bins (a few thousand at most),
    not over the components. The bins are visited by weight, heaviest
    first; each bin joins the nearest group leader within the tolerance
    (found through a hash grid of the tolerance size) or starts a group.
    Group colours are the weight-averaged colours of their members.
    """
    if colours.shape[0] == 0:
        return np.zeros(0, dtype=np.int64), np.zeros((0, 3), dtype=np.float64)
    fine = GROUP_TOLERANCE / 3.0
    keys = np.floor(colours / fine).astype(np.int64)
    uniq, inverse = np.unique(keys, axis=0, return_inverse=True)
    inverse = inverse.reshape(-1)
    w = weights.astype(np.float64)
    u_weight = np.bincount(inverse, weights=w, minlength=uniq.shape[0])
    u_colour = (
        np.stack(
            [
                np.bincount(inverse, weights=colours[:, ch] * w, minlength=uniq.shape[0])
                for ch in range(3)
            ],
            axis=1,
        )
        / np.maximum(u_weight, 1e-9)[:, None]
    )

    cell = GROUP_TOLERANCE
    tol2 = GROUP_TOLERANCE * GROUP_TOLERANCE
    grid: dict[tuple[int, int, int], list[int]] = {}
    leaders: list[npt.NDArray[np.float64]] = []
    u_group = np.full(uniq.shape[0], -1, dtype=np.int64)
    for u in np.argsort(-u_weight, kind="stable"):
        c = u_colour[u]
        key = (int(c[0] // cell), int(c[1] // cell), int(c[2] // cell))
        best, best_d = -1, tol2
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for dz in (-1, 0, 1):
                    for g in grid.get((key[0] + dx, key[1] + dy, key[2] + dz), ()):
                        d = float(((leaders[g] - c) ** 2).sum())
                        if d <= best_d:
                            best, best_d = g, d
        if best < 0:
            best = len(leaders)
            leaders.append(c)
            grid.setdefault(key, []).append(best)
        u_group[u] = best
    return u_group[inverse], np.stack(leaders)


def _assign_mixed(
    mixed: npt.NDArray[np.bool_],
    labels: npt.NDArray[np.int64],
    interior: npt.NDArray[np.bool_],
    lab_px: npt.NDArray[np.float32],
    centres: npt.NDArray[np.float64],
    candidates: npt.NDArray[np.int64],
    pixel_group: npt.NDArray[np.int64],
) -> None:
    """Give the pixels of high-variance components to the nearest candidate group, in place.

    A component keeps its pixels in the mask only when at least
    ``_MIN_EXPLAINED_SHARE`` of its interior is within the tolerance of a
    candidate colour (two inks that touch). Otherwise its pixels get -1:
    not ink.
    """
    sel = mixed[labels]
    if not sel.any():
        return
    idx = np.flatnonzero(sel)
    if candidates.size == 0:
        pixel_group[idx] = -1
        return
    n = mixed.size
    cand_centres = centres[candidates].astype(np.float32)
    nearest = np.empty(idx.size, dtype=np.int64)
    near_ok = np.empty(idx.size, dtype=bool)
    step = 1 << 16
    for lo in range(0, idx.size, step):
        chunk = lab_px[idx[lo : lo + step]]
        d2 = ((chunk[:, None, :] - cand_centres[None, :, :]) ** 2).sum(-1)
        nearest[lo : lo + chunk.shape[0]] = candidates[d2.argmin(axis=1)]
        near_ok[lo : lo + chunk.shape[0]] = d2.min(axis=1) <= GROUP_TOLERANCE**2
    lab_sel = labels[idx]
    int_sel = interior[idx]
    int_count = np.bincount(lab_sel[int_sel], minlength=n)
    # Explained pixels: interior pixels within the tolerance of a candidate
    # colour, counted only for the (at most _MAX_INKS_PER_COMPONENT) groups
    # that hold the most of them. A logo of many colours is not explained.
    ok = int_sel & near_ok
    # Component and group both index the pixels of this bounded raster.
    # Packing the pair preserves their sort order with one int64 per pixel.
    group_count = centres.shape[0]
    pairs = lab_sel[ok] * group_count + nearest[ok]
    distinct, counts = np.unique(pairs, return_counts=True)
    explained = np.zeros(n, dtype=np.int64)
    if counts.size:
        components = distinct // group_count
        order = np.lexsort((-counts, components))
        components, counts = components[order], counts[order]
        first = np.concatenate(([0], np.flatnonzero(np.diff(components)) + 1))
        rank = np.arange(counts.size) - np.repeat(first, np.diff(np.append(first, counts.size)))
        top = rank < _MAX_INKS_PER_COMPONENT
        explained = np.bincount(components[top], weights=counts[top], minlength=n).astype(np.int64)
    two_inks = explained >= _MIN_EXPLAINED_SHARE * np.maximum(int_count, 1)
    pixel_group[idx] = np.where(two_inks[lab_sel], nearest, -1)


def _assign_by_hue(
    colours: npt.NDArray[np.float32],
    centres: npt.NDArray[np.float64],
    candidates: npt.NDArray[np.int64],
) -> npt.NDArray[np.int64]:
    """Return the candidate group nearest in hue (a, b only) to each colour, or -1.

    Lightness is left out: the lightness of a speck is mostly the paper
    around it. A speck farther than the tolerance from every candidate hue
    gets -1 (it leaves the mask; the background layer keeps it).
    """
    if colours.shape[0] == 0 or candidates.size == 0:
        return np.full(colours.shape[0], -1, dtype=np.int64)
    ab = centres[candidates][:, 1:].astype(np.float32)
    d2 = ((colours[:, None, 1:] - ab[None, :, :]) ** 2).sum(-1)
    nearest = candidates[d2.argmin(axis=1)]
    return np.where(d2.min(axis=1) <= GROUP_TOLERANCE**2, nearest, -1).astype(np.int64)


def _choose_groups(
    final_pixels: npt.NDArray[np.int64],
    candidates: npt.NDArray[np.int64],
    min_pixels: int,
    chromatic: npt.NDArray[np.bool_],
) -> tuple[npt.NDArray[np.bool_], bool]:
    """Return which groups keep a stream, and whether the page had too many.

    The largest group always keeps one. A coloured group always keeps one:
    in the background its colour would cost an RGB background (see
    :data:`MIN_GROUP_PIXELS_300`). A grey group keeps one when it has at
    least ``min_pixels`` pixels. At most ``MAX_INK_GROUPS`` groups, the
    largest first.
    """
    n_groups = final_pixels.size
    keep = np.zeros(n_groups, dtype=bool)
    if n_groups == 0 or not (final_pixels > 0).any():
        return keep, False
    largest = int(np.argmax(final_pixels))
    paying = (final_pixels >= min_pixels) | (chromatic & (final_pixels > 0))
    paying[largest] = True
    too_many = int(paying.sum()) > MAX_INK_GROUPS
    keep[candidates] = True
    keep &= paying & (final_pixels > 0)
    return keep, too_many


def _join_small_chromatic(
    pixel_group: npt.NDArray[np.int64],
    final_pixels: npt.NDArray[np.int64],
    keep: npt.NDArray[np.bool_],
    centres: npt.NDArray[np.float64],
) -> None:
    """Give a small chromatic group to a kept group of the same hue, in place.

    A coloured mark often splits into a main group and small lighter or
    darker pieces (the thin parts of a stamp, the edge of a pen stroke).
    A piece too small for its own stream joins a kept group when both have
    chroma (at least ``_MIN_CHROMA``), their hues (a, b) are within the
    group tolerance, and their whole colours are within twice the group
    tolerance. A grey piece never joins: a light grey pencil mark must not
    become black ink. Other small groups stay out of the mask.
    """
    kept = np.flatnonzero(keep)
    small = np.flatnonzero(~keep & (final_pixels > 0))
    if kept.size == 0 or small.size == 0:
        return
    chroma = np.hypot(centres[:, 1], centres[:, 2])
    kept = kept[chroma[kept] >= _MIN_CHROMA]
    small = small[chroma[small] >= _MIN_CHROMA]
    if kept.size == 0 or small.size == 0:
        return
    hue_d2 = ((centres[small, None, 1:] - centres[None, kept, 1:]) ** 2).sum(-1)
    full_d2 = ((centres[small, None, :] - centres[None, kept, :]) ** 2).sum(-1)
    ok = (hue_d2 <= GROUP_TOLERANCE**2) & (full_d2 <= (2 * GROUP_TOLERANCE) ** 2)
    target = np.where(ok.any(axis=1), kept[np.where(ok, hue_d2, np.inf).argmin(axis=1)], -1)
    remap = np.arange(centres.shape[0], dtype=np.int64)
    remap[small] = np.where(target >= 0, target, small)
    sel = pixel_group >= 0
    pixel_group[sel] = remap[pixel_group[sel]]


def _weighted_mean(
    group: npt.NDArray[np.int64],
    rgb: npt.NDArray[np.float64],
    weight: npt.NDArray[np.int64],
    n_groups: int,
) -> npt.NDArray[np.float64]:
    """Return the weight-averaged RGB colour of each group's entries."""
    w = weight.astype(np.float64)
    total = np.bincount(group, weights=w, minlength=n_groups)
    out = np.zeros((n_groups, 3), dtype=np.float64)
    for ch in range(3):
        out[:, ch] = np.bincount(group, weights=rgb[:, ch] * w, minlength=n_groups) / np.maximum(
            total, 1e-9
        )
    return out


def _mixed_bins(
    mixed: npt.NDArray[np.bool_],
    labels: npt.NDArray[np.int64],
    interior: npt.NDArray[np.bool_],
    lab_px: npt.NDArray[np.float32],
    rgb_px: npt.NDArray[np.uint8],
) -> tuple[npt.NDArray[np.float32], npt.NDArray[np.float64], npt.NDArray[np.int64]]:
    """Return the colour bins of the interiors of the high-variance components.

    Each (component, bin) pair on a grid of a third of the tolerance is one
    entry: its mean weighted-Lab colour, its mean RGB colour and its pixel
    count. Linear in the number of interior pixels (plus one unique sort).
    """
    sel = interior & mixed[labels]
    if not sel.any():
        return (
            np.zeros((0, 3), dtype=np.float32),
            np.zeros((0, 3), dtype=np.float64),
            np.zeros(0, dtype=np.int64),
        )
    # Encode (component, L bin, a bin, b bin) as one integer per pixel.
    # Increasing each coordinate increases the key in the same lexical
    # order. A component label fits in int32, and each Lab axis has fewer
    # than 256 bins, so the combined key fits comfortably in int64.
    keys = labels[sel]
    for ch in range(3):
        bins = np.floor(lab_px[sel, ch] / (GROUP_TOLERANCE / 3.0)).astype(np.int64)
        bins -= bins.min()
        keys *= int(bins.max()) + 1
        keys += bins
    _, inverse, counts = np.unique(keys, return_inverse=True, return_counts=True)
    inverse = inverse.reshape(-1)
    m = counts.size
    lab = (
        np.stack(
            [np.bincount(inverse, weights=lab_px[sel, ch], minlength=m) for ch in range(3)], axis=1
        )
        / counts[:, None]
    )
    rgb = (
        np.stack(
            [
                np.bincount(inverse, weights=rgb_px[sel, ch].astype(np.float64), minlength=m)
                for ch in range(3)
            ],
            axis=1,
        )
        / counts[:, None]
    )
    return lab.astype(np.float32), rgb, counts.astype(np.int64)


def split_ink(raster: Image.Image, mask: Image.Image, *, dpi: float) -> InkSplit:
    """Split the 1-bit ``mask`` of ``raster`` into one mask per ink colour.

    ``dpi`` is the render DPI of ``raster``. See the module docstring.
    """
    mask_arr = np.asarray(mask.convert("1"), dtype=bool)
    shape = mask_arr.shape
    if not mask_arr.any():
        return InkSplit(layers=(), to_background=np.zeros(shape, dtype=bool), too_many_groups=False)

    n, label_img = cv2.connectedComponents(mask_arr.astype(np.uint8), connectivity=8)
    scale = dpi / _REFERENCE_DPI
    radius = max(1, round(scale))
    eroded = cv2.erode(mask_arr.astype(np.uint8), np.ones((2 * radius + 1,) * 2, np.uint8)) > 0
    positions = np.flatnonzero(mask_arr)
    del mask_arr
    labels = label_img.ravel()[positions].astype(np.int64)
    del label_img
    rgb = np.asarray(raster.convert("RGB"), dtype=np.uint8).reshape(-1, 3)[positions]
    grey = (rgb.astype(np.uint16) @ np.array([77, 150, 29], dtype=np.uint16) >> 8).astype(np.uint8)
    interior = eroded.ravel()[positions]
    del eroded

    min_interior = max(2, round(_MIN_INTERIOR_PX_300 * scale * scale))
    colours, use_interior = _component_colours(labels, interior, rgb, grey, n, min_interior)
    lab_px = _to_weighted_lab(rgb.astype(np.float32))
    rgb_px = rgb
    del grey
    std = _interior_std(labels, interior & use_interior[labels], lab_px, n)
    sizes = np.bincount(labels, minlength=n)

    # Components 1..n-1 are ink candidates (0 is the background label).
    is_comp = np.arange(n) > 0
    mixed = is_comp & (std > _MAX_INK_STD)
    # A speck has no reliable colour of its own (it is mostly anti-aliased
    # edge: the dot of an i, a fragment of a thin stroke). It joins a group
    # later, by hue only.
    tiny = is_comp & ~mixed & (sizes < max(1, round(_MIN_COLOUR_PX_300 * scale * scale)))
    uniform = np.flatnonzero(is_comp & ~mixed & ~tiny)
    # Entries for the grouping: each uniform component with its colour, and
    # each colour bin of the interior of each high-variance component (so
    # that two inks that touch, such as a stamp over text, still get their
    # groups).
    p_lab, p_rgb, p_weight = _mixed_bins(mixed, labels, interior, lab_px, rgb_px)
    entry_lab = np.concatenate([_to_weighted_lab(colours[uniform]), p_lab])
    entry_rgb = np.concatenate([colours[uniform].astype(np.float64), p_rgb])
    entry_w = np.concatenate([sizes[uniform], p_weight]).astype(np.int64)
    entry_group, centres = _leader_groups(entry_lab, entry_w)
    n_groups = centres.shape[0]
    comp_group = np.full(n, -1, dtype=np.int64)
    comp_group[uniform] = entry_group[: uniform.size]
    g_pixels = np.bincount(entry_group, weights=entry_w, minlength=n_groups)
    candidates = np.argsort(-g_pixels, kind="stable")[:MAX_INK_GROUPS]

    if n_groups == 0:
        return _build_split(
            shape,
            positions,
            np.full(labels.size, -1, dtype=np.int64),
            np.zeros(1, dtype=bool),
            np.zeros((1, 3)),
            too_many=False,
        )
    comp_group[tiny] = _assign_by_hue(_to_weighted_lab(colours[tiny]), centres, candidates)
    comp_group[tiny & (comp_group < 0)] = _SPECK
    pixel_group = comp_group[labels]
    _assign_mixed(mixed, labels, interior, lab_px, centres, candidates, pixel_group)
    in_group = pixel_group >= 0
    final_pixels = np.bincount(pixel_group[in_group], minlength=n_groups)
    min_pixels = max(1, round(MIN_GROUP_PIXELS_300 * scale * scale))
    keep, too_many = _choose_groups(
        final_pixels, candidates, min_pixels, np.hypot(centres[:, 1], centres[:, 2]) >= _MIN_CHROMA
    )
    _join_small_chromatic(pixel_group, final_pixels, keep, centres)
    g_colour = _weighted_mean(entry_group, entry_rgb, entry_w, n_groups)

    split = _build_split(shape, positions, pixel_group, keep, g_colour, too_many=too_many)
    split.left_out.update(_left_out(pixel_group, keep, centres))
    return split


def _left_out(
    pixel_group: npt.NDArray[np.int64],
    keep: npt.NDArray[np.bool_],
    centres: npt.NDArray[np.float64],
) -> dict[str, int]:
    """Count the pixels that leave the mask, by reason (see :class:`InkSplit`)."""
    chroma = np.hypot(centres[:, 1], centres[:, 2])
    safe = np.maximum(pixel_group, 0)
    small = (pixel_group >= 0) & ~keep[safe]
    colourful = chroma[safe] >= _MIN_CHROMA
    return {
        "not_ink": int((pixel_group == -1).sum()),
        "speck": int((pixel_group == _SPECK).sum()),
        "small_grey": int((small & ~colourful).sum()),
        "small_colour": int((small & colourful).sum()),
    }


def _build_split(
    shape: tuple[int, ...],
    positions: npt.NDArray[np.intp],
    pixel_group: npt.NDArray[np.int64],
    keep: npt.NDArray[np.bool_],
    g_colour: npt.NDArray[np.float64],
    *,
    too_many: bool,
) -> InkSplit:
    """Build the layer masks of the kept groups and the to-background mask."""
    in_group = pixel_group >= 0
    to_background = np.zeros(shape, dtype=bool)
    gone = ~in_group | ~keep[np.maximum(pixel_group, 0)]
    to_background.ravel()[positions[gone]] = True

    layers: list[InkLayer] = []
    for g in np.flatnonzero(keep):
        sel = pixel_group == g
        layer_mask = np.zeros(shape, dtype=bool)
        layer_mask.ravel()[positions[sel]] = True
        r, gg, b = (int(v) for v in np.clip(np.rint(g_colour[g]), 0, 255))
        layers.append(InkLayer(mask=layer_mask, color=(r, gg, b), pixels=int(sel.sum())))
    # Paint lighter inks first and darker inks last: where two inks touch,
    # the darker one is drawn over the anti-aliased edge of the lighter one,
    # as a darker ink covers a lighter one on paper.
    layers.sort(key=lambda layer: -_luma(layer.color))
    return InkSplit(layers=tuple(layers), to_background=to_background, too_many_groups=too_many)


def _luma(color: tuple[int, int, int]) -> float:
    return 0.299 * color[0] + 0.587 * color[1] + 0.114 * color[2]


def grey_layers(layers: tuple[InkLayer, ...]) -> tuple[InkLayer, ...]:
    """Return ``layers`` with each fill colour replaced by its grey level (BT.601 luma).

    Used with ``force_monochrome``: the tones of the inks stay apart (a
    light pencil line stays light), the colour goes.
    """
    out = []
    for layer in layers:
        y = round(_luma(layer.color))
        out.append(InkLayer(mask=layer.mask, color=(y, y, y), pixels=layer.pixels))
    return tuple(out)
