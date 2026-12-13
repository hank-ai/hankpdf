"""The page size that pdfium's ``get_size()`` gives, read from the page dictionary.

``compress()`` needs the display size of every page before the workers
start: the workers plan and render each page with it. It used to open the
whole input with pdfium for this. pdfium reads the catalog XMP stream when
it loads a document (to look for shared forms), so a small Flate stream
that inflates to gigabytes was decoded in the parent, which has no memory
cap: measured 2026-11-12, a document whose XMP inflates to 512 MiB gave
2,458 MiB of peak memory at the pdfium open. This module gives the same
size from the pikepdf page dictionary and decodes no stream.

The rules are those of pdfium (``CPDF_Page``, ``CPDF_Array::GetRect``,
``CFX_FloatRect``, ``FX_atonum``), checked against pdfium by experiment
(``tests/unit/engine/test_page_size.py``):

- A box is an array of exactly 4 entries; anything else is an empty box.
  An entry that is not a number reads as 0. The corners are normalised
  (the smaller value first). The arithmetic is 32-bit float, as in pdfium.
- An empty ``/MediaBox`` (no positive width or height) is
  ``[0 0 612 792]``.
- An empty ``/CropBox`` is the media box. Any other crop box is
  intersected with the media box; when they do not overlap, the box is
  ``[0 0 0 0]`` and the size is 0 x 0. A zero size is pdfium's own result:
  the render check refuses it later with its usual error.
- ``/Rotate`` reads as a 32-bit integer (a real is truncated toward zero
  and saturated; a value that is not a number is 0). The quarter turns are
  ``(rotate / 90) % 4`` with C division, plus 4 when negative. One or
  three quarter turns swap the width and the height. ``/UserUnit`` does not
  change the size.
- ``/MediaBox``, ``/CropBox`` and ``/Rotate`` are inherited from the
  ``/Pages`` nodes (bounded, cycle-safe).

The size is the one of the page that qpdf gives the rest of the engine.
qpdf rewrites some page dictionaries when it reads them, and the one-page
slices that the workers render are written by qpdf too. Three shapes come
out of qpdf different from the raw file, so pdfium on the raw file can
give another size (measured 2026-11-12, pypdfium2 5.7.1, libqpdf 12.3.2):

- A box with an entry that is not a number: qpdf replaces the whole box by
  ``[0 0 612 792]``.
- A null ``/Rotate`` (or box) on a page: qpdf puts the inherited value
  there.
- An integer from 2,147,483,648 to 4,294,967,295 written with a ``+`` sign:
  pdfium reads it as 0, but qpdf writes the digits with no sign, which
  pdfium reads as an unsigned value (a negative 32-bit value for
  ``/Rotate``).

In each case this module gives pdfium's size of the qpdf page, which is the
page that the workers plan, render and recompose.
"""

from __future__ import annotations

import io
import math
import struct
from decimal import Decimal
from typing import Final

import pikepdf

from hankpdf.engine._save import save_pdf
from hankpdf.engine.sanitize import resolve_inherited

Rect = tuple[float, float, float, float]

_DEFAULT_MEDIA: Final[Rect] = (0.0, 0.0, 612.0, 792.0)
_EMPTY: Final[Rect] = (0.0, 0.0, 0.0, 0.0)
_INT32_MIN: Final = -(2**31)
_INT32_MAX: Final = 2**31 - 1
_UINT32_MAX: Final = 2**32 - 1
#: A real above 10**39 is beyond the 32-bit float range (3.4e38).
_FLOAT32_MAX_EXPONENT: Final = 39
_QUARTER: Final = 90
_TURNS: Final = 4
_BOX_ENTRIES: Final = 4


def _f32(x: float) -> float:
    """Round ``x`` to a 32-bit float (infinity past its range)."""
    if math.isnan(x) or math.isinf(x):
        return x
    try:
        value: float = struct.unpack("f", struct.pack("f", x))[0]
    except OverflowError:
        return math.copysign(math.inf, x)
    return value


def _pdfium_int(value: int) -> int:
    """Return pdfium's signed 32-bit reading of a PDF integer written with no sign.

    ``FX_atonum`` reads the digits as an unsigned 32-bit value (0 on
    overflow); a negative value below -2**31 is 0. The signed reading of an
    unsigned value above 2**31 - 1 wraps to a negative value.
    """
    if value < 0:
        return value if value >= _INT32_MIN else 0
    if value > _UINT32_MAX:
        return 0
    return value - 2**32 if value > _INT32_MAX else value


def _real(value: Decimal) -> float:
    """Return pdfium's 32-bit float reading of a PDF real (infinity past the range)."""
    if not value.is_finite() or value.is_zero() or value.adjusted() < -_FLOAT32_MAX_EXPONENT - 10:
        return 0.0
    if value.adjusted() >= _FLOAT32_MAX_EXPONENT:
        return math.inf if value > 0 else -math.inf
    return _f32(float(value))


def _number(value: object) -> float:
    """Return pdfium's float reading of a box entry: a number, or 0."""
    if isinstance(value, Decimal):
        return _real(value)
    if not isinstance(value, int) or isinstance(value, bool):
        return 0.0
    if value < _INT32_MIN or value > _UINT32_MAX:
        return 0.0  # FX_atonum overflow
    return _f32(float(value))  # an unsigned value stays positive as a float


def _rect(value: object) -> Rect:
    """Return ``CPDF_Array::GetRect`` of ``value``, normalised; empty for a non-box."""
    if not isinstance(value, pikepdf.Array) or len(value) != _BOX_ENTRIES:
        return _EMPTY
    left, bottom, right, top = (_number(value[k]) for k in range(_BOX_ENTRIES))
    if left > right:
        left, right = right, left
    if bottom > top:
        bottom, top = top, bottom
    return left, bottom, right, top


def _is_empty(r: Rect) -> bool:
    return r[0] >= r[2] or r[1] >= r[3]


def _intersect(a: Rect, b: Rect) -> Rect:
    left, bottom = max(a[0], b[0]), max(a[1], b[1])
    right, top = min(a[2], b[2]), min(a[3], b[3])
    if left > right or bottom > top:
        return _EMPTY
    return left, bottom, right, top


def _rotation_int(value: object) -> int:
    """Return the signed 32-bit integer that pdfium reads from ``/Rotate``."""
    if isinstance(value, Decimal):
        f = _real(value)
        if math.isinf(f):
            return _INT32_MAX if f > 0 else _INT32_MIN
        # int() truncates toward zero, as pdfium does.
        whole = int(f)  # int-ok: a finite float (the infinite case returned above), not a Decimal
        return max(_INT32_MIN, min(_INT32_MAX, whole))
    if isinstance(value, int) and not isinstance(value, bool):
        return _pdfium_int(value)
    return 0


def quarter_turns(page: pikepdf.Page) -> int:
    """Return pdfium's page rotation in quarter turns, 0 to 3."""
    rotate = _rotation_int(resolve_inherited(page, "/Rotate"))
    quotient = abs(rotate) // _QUARTER * (1 if rotate >= 0 else -1)  # C division
    turns = abs(quotient) % _TURNS * (1 if quotient >= 0 else -1)  # C remainder
    return turns + _TURNS if turns < 0 else turns


def pdfium_page_box(page: pikepdf.Page) -> Rect:
    """Return the box that pdfium shows: the crop box cut to the media box (module docstring)."""
    media = _rect(resolve_inherited(page, "/MediaBox"))
    if _is_empty(media):
        media = _DEFAULT_MEDIA
    crop = _rect(resolve_inherited(page, "/CropBox"))
    return media if _is_empty(crop) else _intersect(crop, media)


def pdfium_page_size(page: pikepdf.Page) -> tuple[float, float]:
    """Return (width, height) in points as pdfium's ``get_size()`` gives them.

    It is the size of the page as qpdf reads it (module docstring).
    """
    box = pdfium_page_box(page)
    width = _f32(box[2] - box[0])
    height = _f32(box[3] - box[1])
    if quarter_turns(page) % 2:
        return height, width
    return width, height


def xmp_free_view(data: bytes, *, password: str | None = None) -> bytes:
    """Return ``data`` saved without the catalog ``/Metadata``, as input for pdfium.

    pdfium decodes the catalog XMP stream when it loads a document, with no
    bound. The view is one pikepdf pass through the save helper: no stream
    is decoded, and only that key is removed. The view is not encrypted.
    """
    with pikepdf.open(io.BytesIO(data), password=password or "") as copy:
        root = copy.trailer.get("/Root")
        if isinstance(root, pikepdf.Dictionary) and "/Metadata" in root:
            del root["/Metadata"]
        return save_pdf(copy)


def document_page_sizes(pdf: pikepdf.Pdf) -> list[tuple[float, float]]:
    """Return pdfium's ``get_size()`` of every page of ``pdf``, from the page dictionaries."""
    return [pdfium_page_size(page) for page in pdf.pages]
