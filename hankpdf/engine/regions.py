"""Picture-region detection.

A scanned page can hold pictures (photographs, halftone prints, shaded
artwork) next to its text. A 1-bit mask damages a picture: it turns its
dark areas into solid ink and its mid-tones into noise. The router codes
each picture region as a cropped continuous-tone image instead
(ARCHITECTURE 4.3.1).

The method follows the picture detection that ScanTailor Advanced
describes. This module is a new implementation from that description. It
contains no ScanTailor code.

1. Make a grey image and stretch its grey range (1% tails) to 0-255. The
   stretch puts text and paper equally far from mid-grey, so large text
   does not look like a picture.
2. Take the 3x3 morphological gradient (dilation minus erosion). Text has
   a high gradient only along thin strokes. A textured picture (a halftone,
   a photograph with grain) has a high gradient everywhere.
3. Erode the gradient with a large square: 35x35 px at 300 DPI. Text does
   not survive, because each window holds some paper with no gradient.
   What survives is the marker.
4. Reconstruct by dilation of the marker under the gradient, fill the
   holes, and threshold at 48 of 255. (Here the threshold comes first:
   reconstruction and hole filling commute with a threshold, so the
   binary form gives the same result and is faster.)

Two changes adapt the method to the scans that hankpdf gets. Each is
measured on the public corpus (``tests/corpus/manifest.json``) and on the
generated fixtures:

- A tone cue. Steps 2 to 4 also run on the tone image (the paper grey
  level minus the grey level). A continuous-tone photograph has smooth
  areas with almost no gradient: on the 7 photograph pages among 12
  sampled pages of the public colour-photo report (NASA AFTI/F-111, 1991),
  the gradient cue found none of the photographs. The tone cue found all
  of them. Text and rules do not survive the erosion in the tone image
  either.
- A bounded reconstruction. The reconstruction keeps the part of the
  thresholded image that is within one structuring element of the
  marker. A full reconstruction follows any connected line, so a table
  rule that touches a photograph would carry the photograph into the
  whole table.

The grey stretch has a floor on its range (128 grey levels). Without the
floor, a page of white paper with one line of text has its 1% tails
inside the paper noise, the stretch multiplies that noise by about 20, and
the whole page reads as a picture (measured on the sparse-text and blank
fixtures: median gradient 102 to 127 of 255).

A detected area is a picture only when at least 40% of its pixels are
mid-tones (darker than the paper by at least the tone threshold, and
lighter than solid ink), or when at least 40% of it is textured and it
is at least 1 inch on its shorter side (a dark halftone photograph). This
keeps solid ink (a redaction bar, a black box) and barcodes in the 1-bit
mask, where they code best and stay lossless. A mid-tone area with an
almost flat tone (a grey table header) is not a picture either: the
background layer codes the shading and the text on it stays in the mask.

The holes of a picture are filled only when they are not larger than the
picture itself, so a dark border around a photographed sheet does not
cover the sheet.

Detection runs at 150 DPI or less. Every size constant is defined at
300 DPI and scales with the detection DPI.
"""

from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np
import numpy.typing as npt
from PIL import Image

from hankpdf._pillow_hardening import ensure_capped

ensure_capped()

# ── Constants (sizes in pixels at 300 DPI; they scale with the DPI) ──────

# Detection resolution. A higher render is reduced to this DPI first. On
# the fixtures and on 24 public pages, 150 DPI found the same pictures as
# 300 DPI in 1/60 of the time (0.03 s against 2 s per page).
_DETECT_DPI_MAX = 150.0
_REFERENCE_DPI = 300.0

# Grey stretch: the low and high tails that are clipped, and the smallest
# grey range that the stretch maps to 0-255 (the floor above).
_STRETCH_TAIL = 0.01
_STRETCH_MIN_RANGE = 128.0

# The side of the large square erosion at 300 DPI (ScanTailor Advanced).
_EROSION_SIDE_300 = 35

# Thresholds on the stretched gradient and on the tone image (0-255).
# 48 is the ScanTailor Advanced value for the gradient. The tone cue uses
# the same value: a light grey shading (paper minus 20 to 30) stays in the
# background layer, where it costs little and keeps its text in the mask.
GRADIENT_THRESHOLD = 48
TONE_THRESHOLD = 48

# A grey level below this is solid ink. It matches the global dark pass
# of hankpdf.engine.mask.build_mask.
_SOLID_INK_GREY = 96

# A detected area is a picture when this share of its pixels is mid-tone
# (or when it is textured, below). Measured on the public corpus at
# 150 DPI: light and mid photographs 0.60 to 0.99, darker colour
# photographs 0.40 to 0.47, engravings and hatched figures 0.55, solid ink
# about 0. Pieces of large text that survive the erosion (0.45 to 0.49)
# are smaller than the minimum side below.
_MIN_MIDTONE_FRACTION = 0.4

# A mid-tone area whose shading has few distinct grey levels is flat
# shading: a grey table header (one, two or three tones) or a shaded form
# cell. It is not a picture. The background layer codes flat shading well,
# and the text on it stays in the 1-bit mask. The test counts the 4-level
# grey bins that hold 90% of the shading pixels; a picture needs at least
# this many. The shading pixels are the mid-tone pixels that are not near
# solid ink (see _INK_EDGE_PX_300): the anti-aliased edges of text are
# mid-tone too, and they made a shaded row with text read as a picture.
# Measured on the public corpus at 150 DPI: the photographs of a colour
# report and a photo map need 9 to 22 bins; flat colour bands need 1; the
# textured masthead letters of a 1950 newspaper need 4 to 7; a shaded
# relief map with labels needs 6 (it stays in the background layer).
_MIN_PICTURE_TONE_BINS = 8
_TONE_BIN = 4

# The tone count leaves out every pixel within this distance (pixels at 300 DPI;
# it scales with the detection DPI) of solid ink. 4 px at 300 DPI is the
# anti-aliased edge of a glyph plus the scan blur.
_INK_EDGE_PX_300 = 4

# When fewer than this share of an area's pixels remain for the count (a
# band that is mostly text), the area is not a picture.
_MIN_SHADING_SHARE = 0.1

# The most picture boxes that one page can have. Above it the page keeps
# no picture boxes (its pictures stay in the mask and the background
# layer) and gets the page warning page-N-too-many-picture-regions. This
# bounds the split and merge work on a hostile page. The largest count on
# a real page was 13 (a 1950 newspaper masthead, public corpus); 5 on the
# 105-page office scan.
MAX_PICTURE_BOXES = 256

# A picture region is at least this size (inches) on its shorter side.
# Smaller areas are glyph-sized and stay in the mask.
_MIN_SIDE_IN = 0.2

# An area that is a picture only because of its texture (it is not mostly
# mid-tone: a dark halftone photograph) must be at least this size (inches)
# on its shorter side. A barcode or a 2D code is textured too, but it is
# smaller and it is bilevel: it must stay in the lossless 1-bit mask.
# Measured on the public corpus at 150 DPI: the bars of a barcode label
# (mid-tone 0.27, textured 0.87 to 1.00) are 0.25 to 0.37 inch tall; the
# dark halftone photographs of a 1972 NASA report (mid-tone 0.16 to 0.26,
# textured 0.45 to 0.69) are 2.1 inches or more.
_MIN_TEXTURED_SIDE_IN = 1.0

# Padding (inches) around each picture box, so the soft edge of the
# picture is inside the crop.
_PAD_IN = 0.04

# A box is kept as one rectangle (and two near boxes merge) only when the
# picture pixels cover at least this share of it. A frame-shaped area
# (a dark border around a photographed sheet) splits into strips and does
# not become one box over the whole page.
_MIN_BOX_COVERAGE = 0.6

# Two boxes merge only when the gap between them is at most this (inches).
_MERGE_GAP_IN = 0.1

# When the picture boxes cover at least this share of the page, the page
# is one continuous-tone image (PageStrategy.PHOTO_ONLY). A full-bleed
# photograph on a letter page with 0.5 inch margins covers 0.80.
DOMINANT_PICTURE_FRACTION = 0.80


@dataclass(frozen=True)
class PictureBox:
    """A picture rectangle in raster pixels: ``x0 <= x < x1``, ``y0 <= y < y1``."""

    x0: int
    y0: int
    x1: int
    y1: int

    @property
    def width(self) -> int:
        """Return the width in pixels."""
        return self.x1 - self.x0

    @property
    def height(self) -> int:
        """Return the height in pixels."""
        return self.y1 - self.y0

    @property
    def area(self) -> int:
        """Return the area in pixels."""
        return self.width * self.height


@dataclass(frozen=True)
class PictureRegions:
    """The output of :func:`detect_picture_regions`.

    ``boxes`` are in the pixels of the raster that was given. ``picture_fraction``
    is the share of the page that the detected picture pixels cover.
    ``box_fraction`` is the share of the page that the union of the boxes
    covers. ``too_many`` is True when the page had more than
    :data:`MAX_PICTURE_BOXES` candidate boxes; then ``boxes`` is empty.
    """

    boxes: tuple[PictureBox, ...]
    picture_fraction: float
    box_fraction: float
    too_many: bool = False

    @property
    def dominant(self) -> bool:
        """Return True when the boxes cover most of the page (one image is better)."""
        return self.box_fraction >= DOMINANT_PICTURE_FRACTION


NO_PICTURES = PictureRegions(boxes=(), picture_fraction=0.0, box_fraction=0.0)
TOO_MANY_PICTURES = PictureRegions(boxes=(), picture_fraction=0.0, box_fraction=0.0, too_many=True)


def _scaled_odd(side_300: int, dpi: float) -> int:
    """Return an odd side, at least 3, for a size of ``side_300`` px at 300 DPI."""
    half = round((side_300 - 1) / 2 * dpi / _REFERENCE_DPI)
    return max(3, 2 * half + 1)


def _stretch(gray: npt.NDArray[np.uint8]) -> npt.NDArray[np.uint8]:
    """Stretch the grey range (1% tails) to 0-255, with the range floor."""
    lo, hi = np.percentile(gray, [_STRETCH_TAIL * 100, 100 - _STRETCH_TAIL * 100])
    span = max(float(hi - lo), _STRETCH_MIN_RANGE)
    lo = min(float(lo), float(hi) - span)
    out = (gray.astype(np.float32) - lo) * (255.0 / span)
    stretched: npt.NDArray[np.uint8] = np.clip(out, 0, 255).astype(np.uint8)
    return stretched


def paper_grey_level(gray: npt.NDArray[np.uint8]) -> int:
    """Return the paper grey level: the histogram peak at or above the median."""
    hist = np.bincount(gray.ravel(), minlength=256)
    median = int(np.searchsorted(np.cumsum(hist), (gray.size + 1) // 2))
    return median + int(np.argmax(hist[median:]))


def _bounded_reconstruction(binary: npt.NDArray[np.uint8], side: int) -> npt.NDArray[np.uint8]:
    """Erode ``binary`` with a ``side`` square, then grow it back inside ``binary``.

    The marker grows by one structuring element only, so the result does
    not follow a thin line away from the area (see the module docstring).
    """
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (side, side))
    marker = np.asarray(
        cv2.erode(binary, kernel, borderType=cv2.BORDER_CONSTANT, borderValue=0), dtype=np.uint8
    )
    if not marker.any():
        return marker
    grown = cv2.dilate(marker, cv2.getStructuringElement(cv2.MORPH_RECT, (2 * side + 1,) * 2))
    return np.asarray(cv2.bitwise_and(grown, binary), dtype=np.uint8)


def _fill_holes(binary: npt.NDArray[np.uint8]) -> npt.NDArray[np.uint8]:
    """Set every 0-pixel that the page border cannot reach to 1."""
    h, w = binary.shape
    framed = np.zeros((h + 2, w + 2), np.uint8)
    framed[1:-1, 1:-1] = binary
    flood_mask = np.zeros((h + 4, w + 4), np.uint8)
    cv2.floodFill(framed, flood_mask, (0, 0), 1)
    holes = framed[1:-1, 1:-1] == 0
    out: npt.NDArray[np.uint8] = (binary.astype(bool) | holes).astype(np.uint8)
    return out


def picture_candidates(
    gray: npt.NDArray[np.uint8], dpi: float
) -> tuple[npt.NDArray[np.uint8], npt.NDArray[np.uint8]]:
    """Return the 0/1 candidate picture mask of a grey page image at ``dpi``.

    The second array marks the candidate pixels that the gradient cue found
    (the textured part). The holes are not filled yet: :func:`_keep_pictures`
    fills them after it has chosen the pictures.
    """
    side = _scaled_odd(_EROSION_SIDE_300, dpi)
    kernel3 = np.ones((3, 3), np.uint8)
    stretched = _stretch(gray)
    gradient = cv2.subtract(cv2.dilate(stretched, kernel3), cv2.erode(stretched, kernel3))
    by_gradient = _bounded_reconstruction((gradient >= GRADIENT_THRESHOLD).astype(np.uint8), side)
    paper = paper_grey_level(gray)
    smooth = cv2.blur(gray, (3, 3)).astype(np.int16)
    tone = np.clip(paper - smooth, 0, 255).astype(np.uint8)
    by_tone = _bounded_reconstruction((tone >= TONE_THRESHOLD).astype(np.uint8), side)
    both = np.asarray(cv2.bitwise_or(by_gradient, by_tone), dtype=np.uint8)
    return both, by_gradient


class _Coverage:
    """Count the set pixels of a 0/1 image in any rectangle, in O(1)."""

    def __init__(self, binary: npt.NDArray[np.uint8]) -> None:
        self._sum = cv2.integral(binary)

    def count(self, x0: int, y0: int, x1: int, y1: int) -> int:
        s = self._sum
        return int(s[y1, x1] - s[y0, x1] - s[y1, x0] + s[y0, x0])

    def fraction(self, box: tuple[int, int, int, int]) -> float:
        x0, y0, x1, y1 = box
        area = (x1 - x0) * (y1 - y0)
        return self.count(x0, y0, x1, y1) / area if area > 0 else 0.0


def _tight(
    binary: npt.NDArray[np.uint8], box: tuple[int, int, int, int]
) -> tuple[int, int, int, int] | None:
    """Shrink ``box`` to the set pixels inside it. None when it holds none."""
    x0, y0, x1, y1 = box
    sub = binary[y0:y1, x0:x1]
    ys = np.flatnonzero(sub.any(axis=1))
    if ys.size == 0:
        return None
    xs = np.flatnonzero(sub.any(axis=0))
    return (x0 + int(xs[0]), y0 + int(ys[0]), x0 + int(xs[-1]) + 1, y0 + int(ys[-1]) + 1)


def _split(
    binary: npt.NDArray[np.uint8],
    cov: _Coverage,
    box: tuple[int, int, int, int],
    min_side: int,
    limit: int,
) -> list[tuple[int, int, int, int]]:
    """Split ``box`` in halves until each part is covered well enough.

    Stops when the output holds more than ``limit`` boxes (the caller then
    gives up on picture boxes for the page).
    """
    out: list[tuple[int, int, int, int]] = []
    todo = [box]
    while todo and len(out) <= limit:
        x0, y0, x1, y1 = cur = todo.pop()
        w, h = x1 - x0, y1 - y0
        if cov.fraction(cur) >= _MIN_BOX_COVERAGE or max(w, h) < 2 * min_side:
            out.append(cur)
            continue
        if w >= h:
            mid = x0 + w // 2
            halves = [(x0, y0, mid, y1), (mid, y0, x1, y1)]
        else:
            mid = y0 + h // 2
            halves = [(x0, y0, x1, mid), (x0, mid, x1, y1)]
        for half in reversed(halves):
            tight = _tight(binary, half)
            if tight is not None:
                todo.append(tight)
    return out


def _union(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    return (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))


def _gap(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> int:
    dx = max(0, max(a[0], b[0]) - min(a[2], b[2]))
    dy = max(0, max(a[1], b[1]) - min(a[3], b[3]))
    return max(dx, dy)


def _merge(
    boxes: list[tuple[int, int, int, int]], cov: _Coverage, max_gap: int
) -> list[tuple[int, int, int, int]]:
    """Merge near boxes while the merged box stays covered well enough.

    A work list: each box is compared with the boxes already placed. A
    merge removes one placed box and puts the union back on the work list.
    Each merge lowers the box count by one, so there are at most n merges
    and at most 2n passes over at most n placed boxes: O(n^2) coverage
    tests in total.
    """
    work = sorted(boxes, reverse=True)
    placed: list[tuple[int, int, int, int]] = []
    while work:
        box = work.pop()
        for k, other in enumerate(placed):
            if _gap(box, other) > max_gap:
                continue
            union = _union(box, other)
            if cov.fraction(union) >= _MIN_BOX_COVERAGE:
                del placed[k]
                work.append(union)
                break
        else:
            placed.append(box)
    return placed


def _tone_bins(values: npt.NDArray[np.uint8]) -> int:
    """Return how many 4-level grey bins hold 90% of ``values``."""
    counts = np.sort(np.bincount(values // _TONE_BIN, minlength=256 // _TONE_BIN))[::-1]
    return int(np.searchsorted(np.cumsum(counts), 0.9 * values.size)) + 1


def _keep_pictures(
    candidates: npt.NDArray[np.uint8],
    textured: npt.NDArray[np.uint8],
    gray: npt.NDArray[np.uint8],
    dpi: float,
) -> npt.NDArray[np.uint8]:
    """Keep the candidate areas that are large enough and mostly mid-tone or textured.

    Then fill the holes of each kept area, but only a hole set that is not
    larger than the area itself. A photograph with a light patch inside
    gets its patch; a dark border around a photographed sheet does not
    swallow the sheet.
    """
    min_side = max(1, round(_MIN_SIDE_IN * dpi))
    min_textured_side = max(1, round(_MIN_TEXTURED_SIDE_IN * dpi))
    paper = paper_grey_level(gray)
    midtone = ((gray >= _SOLID_INK_GREY) & (gray <= paper - TONE_THRESHOLD)).astype(np.uint8)
    edge = max(1, round(_INK_EDGE_PX_300 * dpi / _REFERENCE_DPI))
    near_ink = cv2.dilate(
        (gray < _SOLID_INK_GREY).astype(np.uint8), np.ones((2 * edge + 1, 2 * edge + 1), np.uint8)
    )
    shading = midtone & (near_ink == 0)
    n, labels, stats, _ = cv2.connectedComponentsWithStats(candidates, connectivity=8)
    kept: npt.NDArray[np.uint8] = np.zeros(candidates.shape, dtype=np.uint8)
    if n <= 1:
        return kept
    flat_labels = labels.ravel()
    mid_counts = np.bincount(flat_labels, weights=midtone.ravel(), minlength=n)
    tex_counts = np.bincount(flat_labels, weights=textured.ravel(), minlength=n)
    w = stats[:, cv2.CC_STAT_WIDTH]
    h = stats[:, cv2.CC_STAT_HEIGHT]
    area = stats[:, cv2.CC_STAT_AREA]
    floor = _MIN_MIDTONE_FRACTION * np.maximum(area, 1)
    short = np.minimum(w, h)
    keep = ((short >= min_side) & (mid_counts >= floor)) | (
        (short >= min_textured_side) & (tex_counts >= floor)
    )
    keep[0] = False
    by_tone_only = keep & ~((short >= min_textured_side) & (tex_counts >= floor))
    for c in np.flatnonzero(keep):
        x, y, bw, bh = (int(v) for v in stats[c, :4])
        own = (labels[y : y + bh, x : x + bw] == c).astype(np.uint8)
        if by_tone_only[c]:
            sel = (own > 0) & (shading[y : y + bh, x : x + bw] > 0)
            if int(sel.sum()) < _MIN_SHADING_SHARE * int(area[c]):
                continue  # mostly text and its edges: not a picture
            if _tone_bins(gray[y : y + bh, x : x + bw][sel]) < _MIN_PICTURE_TONE_BINS:
                continue  # flat shading
        filled = _fill_holes(own)
        part = filled if int(filled.sum()) - int(area[c]) <= int(area[c]) else own
        np.bitwise_or(kept[y : y + bh, x : x + bw], part, out=kept[y : y + bh, x : x + bw])
    return kept


def detect_picture_regions(raster: Image.Image, *, dpi: float) -> PictureRegions:
    """Return the picture regions of a page raster rendered at ``dpi``.

    The boxes are padded, merged and clipped to the raster. A page with no
    picture gets :data:`NO_PICTURES`.
    """
    full_w, full_h = raster.size
    gray_full = np.asarray(raster.convert("L"), dtype=np.uint8)
    work_dpi = min(float(dpi), _DETECT_DPI_MAX)
    scale = work_dpi / float(dpi)
    if scale < 1.0:
        size = (max(1, round(full_w * scale)), max(1, round(full_h * scale)))
        gray = np.asarray(cv2.resize(gray_full, size, interpolation=cv2.INTER_AREA), dtype=np.uint8)
    else:
        gray = gray_full
    del gray_full

    candidates, textured = picture_candidates(gray, work_dpi)
    kept = _keep_pictures(candidates, textured, gray, work_dpi)
    if not kept.any():
        return NO_PICTURES
    picture_fraction = float(kept.mean())

    cov = _Coverage(kept)
    min_side = max(1, round(_MIN_SIDE_IN * work_dpi))
    n, _, stats, _ = cv2.connectedComponentsWithStats(kept, connectivity=8)
    if n - 1 > MAX_PICTURE_BOXES:
        return TOO_MANY_PICTURES
    boxes: list[tuple[int, int, int, int]] = []
    for c in range(1, n):
        x, y, w, h = (int(v) for v in stats[c, :4])
        boxes.extend(
            _split(kept, cov, (x, y, x + w, y + h), min_side, MAX_PICTURE_BOXES - len(boxes))
        )
        if len(boxes) > MAX_PICTURE_BOXES:
            return TOO_MANY_PICTURES
    boxes = _merge(boxes, cov, max(1, round(_MERGE_GAP_IN * work_dpi)))

    pad = round(_PAD_IN * dpi)
    out: list[PictureBox] = []
    union = np.zeros((full_h, full_w), dtype=bool)
    for x0, y0, x1, y1 in boxes:
        box = PictureBox(
            x0=max(0, int(x0 / scale) - pad),
            y0=max(0, int(y0 / scale) - pad),
            x1=min(full_w, int(np.ceil(x1 / scale)) + pad),
            y1=min(full_h, int(np.ceil(y1 / scale)) + pad),
        )
        if box.area > 0:
            out.append(box)
            union[box.y0 : box.y1, box.x0 : box.x1] = True
    out.sort(key=lambda b: (b.y0, b.x0))
    return PictureRegions(
        boxes=tuple(out),
        picture_fraction=picture_fraction,
        box_fraction=float(union.mean()),
    )


def boxes_mask(size: tuple[int, int], boxes: tuple[PictureBox, ...]) -> npt.NDArray[np.bool_]:
    """Return a bool array of ``size`` (w, h) that is True inside any box."""
    w, h = size
    out = np.zeros((h, w), dtype=bool)
    for b in boxes:
        out[b.y0 : b.y1, b.x0 : b.x1] = True
    return out
