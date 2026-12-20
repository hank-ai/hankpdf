"""The OCR text layer of a kept page: an invisible overlay.

With ``--ocr``, a page that keeps its content (the in-place path, or a page
that is in the output unchanged) and has no text layer that passes the
quality check gets an invisible OCR text layer, as a rebuilt page does. The
work is in two parts:

- The worker reads. It renders its one-page slice (the page as pdfium
  shows it: the visible box, ``/Rotate`` applied, annotations not drawn),
  runs Tesseract on the raster, and returns the words and their boxes as
  an :class:`OcrOverlay`: plain values that cross the process boundary.
- The parent writes. While it assembles the output
  (:func:`hankpdf.engine.assembly.assemble_output`) it adds the layer to
  the page with :func:`apply_overlay`. It renders nothing and runs no OCR.

The page shows exactly what it showed. The layer is one new content stream
that holds only ``q``, ``BT``, ``3 Tr`` (invisible), ``Tf``, ``Tm``,
``Tj``, ``ET`` and ``Q``
(:func:`hankpdf.engine.text_layer.build_text_ops`). It goes BEFORE the
page content: the new ``/Contents`` is ``[overlay, *existing]``. So the
overlay runs in the initial graphics state, and the page content runs
after it, unchanged, in the same initial state (``Q`` restores it). No
existing content stream changes. No object that something else can use
changes: the page gets a private copy of its ``/Resources`` and of its
``/Font`` dictionary (they can be shared with other pages, indirect, or
inherited from ``/Pages``), an existing ``/Contents`` array is replaced by
a new array, and the font goes in under a name that the page does not use.

The name of the font. A content stream that names a font the resources do
not have draws with a default font in pdfium. So a name that the page
content already uses, with no font behind it, would change what the page
draws. The name is ``/HankPDF-OCR-<16 hex digits of the SHA-256 of the
input document>``: a document cannot hold the digest of its own bytes, so
no content of the input names it. A name that the ``/Font`` dictionary of
the page already has is not used (a counter follows).

Coordinates. A word box is in pixels of the raster: origin at the top left
of the shown page, y down. The parent maps the shown page into the page
user space with :func:`hankpdf.engine.assembly.recompose_matrix` (the same
matrix that puts a rebuilt page in place), for every ``/Rotate`` value
(pdfium's reading, :func:`hankpdf.engine.page_size.quarter_turns`) and
every box origin. The text matrix of each word includes that matrix, so
the baseline of each word runs along the top edge of the shown page: a
reader extracts upright words. ``/UserUnit`` scales the whole page in a
reader that applies it, the text included; pdfium ignores it, as the
render did.
"""

from __future__ import annotations

import array
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Final

import pikepdf

from hankpdf.engine.assembly import recompose_matrix
from hankpdf.engine.ocr import WordBox
from hankpdf.engine.page_size import pdfium_page_box, pdfium_page_size, quarter_turns
from hankpdf.engine.sanitize import resolve_inherited
from hankpdf.engine.text_layer import (
    TextLayerFonts,
    build_text_ops,
    flate_stream,
    layout_words,
)

__all__ = [
    "OVERLAY_DOCUMENT_BYTES_MAX",
    "REFUSED_CONTENTS",
    "REFUSED_RESOURCES",
    "REFUSED_SIZE",
    "OcrOverlay",
    "OverlayStats",
    "apply_overlay",
    "make_overlay",
    "overlay_font_name",
]

#: The overlay payload that the parent holds for one run, in bytes
#: (:attr:`OcrOverlay.payload_bytes`: the UTF-8 text and 16 bytes of box per
#: word). Measured 2026-11-12 on the 7 public corpus files with ``--ocr``
#: (Tesseract 5, 300 DPI): about 19 bytes per word over the 4,662 words of
#: the 23 overlay pages, at most 934 words on one kept page, and 1,658 words
#: on the densest page of the corpus (govinfo-fr-1950-06-01 page 12), about
#: 31 KB. The parent also holds every rebuilt page (tens to hundreds of KB
#: each on the same corpus), so this bound is not tighter than what a
#: rebuilt page already costs: 256 MiB is about 8,600 pages as dense as the
#: densest corpus page. A page past the bound keeps no overlay and gets
#: ``page-N-ocr-text-not-added-page-kept-overlay-budget``.
OVERLAY_DOCUMENT_BYTES_MAX: Final = 256 * 1024 * 1024

# The four numbers of a word box, as 32-bit integers in machine order.
_BOX_FIELDS: Final = 4
_INT32: Final = "i"

#: The reasons :func:`apply_overlay` gives when it adds no layer.
REFUSED_RESOURCES: Final = "resources-unreadable"
REFUSED_CONTENTS: Final = "contents-unreadable"
REFUSED_SIZE: Final = "page-size-mismatch"


@dataclass(frozen=True)
class OcrOverlay:
    """The words of a kept page, found by OCR in the worker.

    ``text`` holds the words joined by ``"\\n"`` (a Tesseract word holds no
    line break), ``boxes`` four 32-bit integers per word (x, y, width,
    height, in pixels of the raster; machine byte order: the worker and the
    parent are on one machine). ``width_px`` x ``height_px`` is the raster,
    made at ``dpi``.
    """

    width_px: int
    height_px: int
    dpi: float
    text: str
    boxes: bytes

    @property
    def payload_bytes(self) -> int:
        """Return the bytes of the payload: the UTF-8 text and the boxes."""
        return len(self.text.encode("utf-8", "surrogatepass")) + len(self.boxes)

    def word_boxes(self) -> list[WordBox]:
        """Return the words as :class:`WordBox` records; [] when the payload is inconsistent."""
        words = self.text.split("\n") if self.text else []
        values = array.array(_INT32)
        if len(self.boxes) % values.itemsize:
            return []
        values.frombytes(self.boxes)
        if len(values) != _BOX_FIELDS * len(words):
            return []
        return [
            WordBox(
                text=word,
                x=values[4 * k],
                y=values[4 * k + 1],
                width=values[4 * k + 2],
                height=values[4 * k + 3],
                confidence=-1.0,
            )
            for k, word in enumerate(words)
        ]


def make_overlay(words: Sequence[WordBox], size: tuple[int, int], dpi: float) -> OcrOverlay | None:
    """Return the overlay of ``words`` found on a raster of ``size`` at ``dpi``; None for no word.

    A word with no visible character, no area or a line break is not kept
    (the text layer would skip the first two; Tesseract writes no line
    break in a word).
    """
    kept = [
        w for w in words if w.text.strip() and w.width > 0 and w.height > 0 and "\n" not in w.text
    ]
    if not kept:
        return None
    values = array.array(_INT32)
    for w in kept:
        values.extend((w.x, w.y, w.width, w.height))
    return OcrOverlay(
        width_px=size[0],
        height_px=size[1],
        dpi=dpi,
        text="\n".join(w.text for w in kept),
        boxes=values.tobytes(),
    )


@dataclass
class OverlayStats:
    """What :func:`hankpdf.engine.assembly.assemble_output` did with the overlays."""

    pages_with_overlay: int = 0
    words: int = 0
    # Source page index -> the REFUSED_* reason.
    refused: dict[int, str] = field(default_factory=dict)


def overlay_font_name(seed: str, used: set[str], k: int) -> str:
    """Return the name of overlay font ``k`` (0-based): a name that is not in ``used``."""
    base = f"/HankPDF-OCR-{seed}" if k == 0 else f"/HankPDF-OCR-{seed}-{k + 1}"
    name = base
    n = 0
    while name in used:
        n += 1
        name = f"{base}-{n}"
    return name


def _private_dict(value: pikepdf.Object | None) -> pikepdf.Dictionary | None:
    """Return a new direct dictionary with the entries of ``value`` (the values are shared).

    None for a value that is not a dictionary. An absent value gives an
    empty dictionary.
    """
    if value is None:
        return pikepdf.Dictionary()
    if not isinstance(value, pikepdf.Dictionary) or isinstance(value, pikepdf.Stream):
        return None
    return pikepdf.Dictionary({key: value[key] for key in sorted(value.keys())})


def apply_overlay(
    out: pikepdf.Pdf,
    index: int,
    overlay: OcrOverlay,
    fonts: TextLayerFonts,
    seed: str,
) -> tuple[str, int]:
    """Add the invisible text of ``overlay`` to ``out.pages[index]``.

    Return ("", number of words) when the layer is on the page, or (a
    ``REFUSED_*`` reason, 0) when the page is not changed: its resources
    or its ``/Font`` dictionary are not a dictionary, its ``/Contents`` is
    not a stream or an array, or the page does not have the size of the
    raster (the page dictionary changed after the worker read it).
    """
    page = out.pages[index]
    width_pt, height_pt = pdfium_page_size(page)
    expected = (round(width_pt * overlay.dpi / 72.0), round(height_pt * overlay.dpi / 72.0))
    if expected != (overlay.width_px, overlay.height_px) or width_pt <= 0 or height_pt <= 0:
        return REFUSED_SIZE, 0
    resources = _private_dict(resolve_inherited(page, "/Resources"))
    if resources is None:
        return REFUSED_RESOURCES, 0
    font_dict = _private_dict(resources.get("/Font"))
    if font_dict is None:
        return REFUSED_RESOURCES, 0
    contents = page.obj.get("/Contents")
    if contents is not None and not isinstance(contents, (pikepdf.Stream, pikepdf.Array)):
        return REFUSED_CONTENTS, 0
    words, codes = layout_words(overlay.word_boxes())
    if not words:
        return "", 0
    used = {str(k) for k in font_dict.keys()}  # noqa: SIM118 - a pikepdf dictionary
    names: list[str] = []
    for k in range(codes.font_count):
        names.append(overlay_font_name(seed, used, k))
        used.add(names[-1])
    matrix = recompose_matrix(
        quarter_turns(page) * 90, pdfium_page_box(page), (width_pt, height_pt)
    )
    ops = build_text_ops(
        words,
        codes,
        font_name=names.__getitem__,
        raster_width_px=overlay.width_px,
        raster_height_px=overlay.height_px,
        page_width_pt=width_pt,
        page_height_pt=height_pt,
        page_matrix=matrix,
    )
    for name, font in zip(names, fonts.fonts_for(codes), strict=True):
        font_dict[name] = font
    resources["/Font"] = font_dict
    page.obj["/Resources"] = resources
    layer = flate_stream(out, ops)
    if contents is None:
        page.obj["/Contents"] = pikepdf.Array([layer])
    elif isinstance(contents, pikepdf.Array):
        page.obj["/Contents"] = pikepdf.Array([layer, *(contents[k] for k in range(len(contents)))])
    else:
        page.obj["/Contents"] = pikepdf.Array([layer, contents])
    return "", len(words)
