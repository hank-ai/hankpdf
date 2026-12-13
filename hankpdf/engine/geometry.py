"""Page geometry from the content stream.

This module walks the content stream of one page. It records where each
image is drawn and at which size, and it counts the operators that paint
visible marks that are not images. The engine uses the result to pick the
render resolution of a page from the page's own images (see
:mod:`hankpdf.engine.render_plan`). The benchmark harness
(``scripts/bench_corpus.py``) uses the same walk for its census.

The walk keeps a graphics-state stack. ``q`` saves the current
transformation matrix (CTM) and the text render mode. ``Q`` restores them.
``cm`` concatenates a matrix onto the CTM. ``Tr`` sets the text render
mode; mode 3 is invisible text. A Form XObject is walked with its
``/Matrix`` applied, with its own ``/Resources`` when it has them, to a
depth of :data:`FORM_DEPTH_LIMIT`.

The walk fails closed. pdfium draws the page, and the render plan trusts
this walk, so every construct that the walk cannot read exactly as pdfium
reads it makes the scan incomplete (``unclassified``): a ``cm`` that is not
six sane numbers, a ``Tr`` that is not one render mode, a ``Do`` or a
``gs`` that does not name an entry of the current resources, an XObject
whose ``/Subtype`` is not the name ``/Image`` or ``/Form``, an image or
form dictionary value that does not read, and an inline image whose
dictionary or data length is not exact. A soft mask set by ``gs`` counts
as a visible mark that is not an image: pdfium draws the content of its
group, which the image resolution does not bound. The security review of
2026-11-12 found three constructs that the old walk skipped and pdfium
drew; each one made a full scan come out as a blank page.

The walk is bounded. It decodes content streams itself, with a byte
budget enforced while it decodes, and it counts operators and Form XObject
invocations against budgets (:class:`ScanBudgets`). A stream it cannot
decode within these rules, or a budget that runs out, makes the scan
incomplete. An incomplete scan only removes the resolution optimisation:
the caller then renders the page at the fixed mode DPI.

The module uses pikepdf and the standard library only.
"""

from __future__ import annotations

import math
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Final, Literal, NamedTuple

import pikepdf
from pikepdf._core import StreamParser

from hankpdf.engine._numbers import MAX_DECIMAL_EXPONENT, bounded_int
from hankpdf.engine.sanitize import annotation_subtypes, resolve_inherited

# Form XObjects nest at most this deep. A deeper form is not walked, and
# the geometry sets ``depth_limit_hit`` so the caller does not trust it.
FORM_DEPTH_LIMIT: Final = 4

# Scan budgets. Each one bounds the work of one page scan, forms included.
# Measured 2026-11-12 on the 7 public corpus files and the 21 generated
# fixture pages (323 one-page slices, as the worker scans them): the
# largest page has 150,209 tokens (operands and operators) and 43,004
# operators (a USGS vector page); an image-only page has fewer than 6,000
# tokens. Each budget is more than 20 times the largest real page.
# Count operands and operators, including each traversal of a shared form.
MAX_SCAN_TOKENS: Final = 3_200_000
MAX_SCAN_OPERATORS: Final = 1_000_000
# The operands that one operator may take. No PDF operator takes more than
# 33 (SCN with 32 colorants and a pattern name); pdfium keeps the last 16;
# the largest count on the measured corpus is 6. The parser keeps at most
# this many, so pending operands cost bounded memory, and an operator with
# more is a construct the scan does not read.
MAX_OPERANDS: Final = 64
# A real page invokes a few forms. 10,000 stops a fan-out of forms that
# draw forms (200 x 200 x 200 = 8 million draws) long before it costs time.
MAX_FORM_INVOCATIONS: Final = 10_000
# Decoded content bytes per page, forms included. Real content streams of
# image-only pages are a few hundred bytes; 64 MiB stops a small Flate
# stream that decodes to gigabytes while it decodes.
MAX_DECODED_CONTENT_BYTES: Final = 64 * 1024 * 1024

_INVISIBLE_TEXT_MODE: Final = 3
_TEXT_RENDER_MODES: Final = range(8)  # PDF 32000-1 table 106: modes 0 to 7
_PT_PER_INCH: Final = 72.0
_MATRIX_OPERANDS: Final = 6
_BOX_NUMBERS: Final = 4
# pdfium computes matrices in 32-bit floats (largest finite value about
# 3.4e38). A CTM entry above this bound is outside the range in which the
# two computations agree, so the scan stops trusting the page.
_MAX_MATRIX_ENTRY: Final = 1e30
# pdfium's page box when the MediaBox is missing or empty: US Letter.
_DEFAULT_MEDIA_BOX: Final = (0.0, 0.0, 612.0, 792.0)
_IMAGE_BITS: Final = frozenset({1, 2, 4, 8, 16})
# PDF white-space characters (PDF 32000-1 table 1).
_PDF_WHITESPACE: Final = b"\x00\t\n\x0c\r "

_TEXT_SHOW_OPS: Final = frozenset({"Tj", "TJ", "'", '"'})
_PATH_PAINT_OPS: Final = frozenset({"S", "s", "f", "F", "f*", "B", "B*", "b", "b*"})
_SHADING_OP: Final = "sh"

# These errors mean the content stream or one of its objects is malformed.
# The scan then reports ``parse_failed`` and the caller uses the fixed DPI.
_PARSE_ERRORS: Final = (
    pikepdf.PdfError,
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    AttributeError,
    OverflowError,
    NotImplementedError,
    RecursionError,
    zlib.error,
)

_SIMPLE_COMPONENTS: Final[dict[str, int]] = {
    "/DeviceGray": 1,
    "/CalGray": 1,
    "/DeviceRGB": 3,
    "/CalRGB": 3,
    "/Lab": 3,
    "/DeviceCMYK": 4,
    "/Indexed": 1,  # one index sample per pixel
    "/Separation": 1,
    # Inline-image abbreviations (PDF 32000-1 table 94).
    "/G": 1,
    "/RGB": 3,
    "/CMYK": 4,
    "/I": 1,
}
# Inline-image dictionary keys: full name and abbreviation (PDF 32000-1 table 93).
_INLINE_KEYS: Final[dict[str, str]] = {
    "/W": "/Width",
    "/H": "/Height",
    "/BPC": "/BitsPerComponent",
    "/IM": "/ImageMask",
    "/CS": "/ColorSpace",
    "/F": "/Filter",
    "/D": "/Decode",
    "/DP": "/DecodeParms",
    "/I": "/Interpolate",
}
# The colour spaces an inline image can name without a resource, with the
# number of samples per pixel (PDF 32000-1 section 8.9.7). An /Indexed
# array has one sample per pixel.
_INLINE_COLOUR_SPACES: Final[dict[str, int]] = {
    "/G": 1,
    "/DeviceGray": 1,
    "/RGB": 3,
    "/DeviceRGB": 3,
    "/CMYK": 4,
    "/DeviceCMYK": 4,
}
_INLINE_INDEXED: Final = frozenset({"/I", "/Indexed"})

Matrix = tuple[float, float, float, float, float, float]
_IDENTITY: Final[Matrix] = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)

ImageRole = Literal["drawn", "smask", "mask"]


class _UnclassifiedError(Exception):
    """The walk met a construct that it cannot read exactly as pdfium reads it.

    ``cause`` is one code of :data:`INCOMPLETE_CAUSES`.
    """

    def __init__(self, cause: str = "unclassified-construct") -> None:
        super().__init__(cause)
        self.cause = cause


# ---------------------------------------------------------------------------
# The operator table
# ---------------------------------------------------------------------------

#: The causes of an incomplete scan, one code each (see
#: :attr:`PageGeometry.incomplete_causes`).
INCOMPLETE_CAUSES: Final = (
    "parse-failed",  # the content stream or an object of it is malformed
    "form-depth-limit",  # Form XObjects nest deeper than FORM_DEPTH_LIMIT
    "budget-exceeded",  # a ScanBudgets limit ran out
    "unsupported-stream",  # a content stream the scan does not decode
    "unclassified-construct",  # a value the scan cannot read exactly as pdfium reads it
    "unknown-operator",  # an operator that is not in OPERATOR_RULES
    "type3-glyph-operator",  # d0 or d1 outside a Type 3 glyph procedure
    "pattern-stencil",  # a stencil mask painted in a pattern colour
)

#: The kinds of content that a page can draw and that the scan does not
#: walk (see :attr:`PageGeometry.unwalked_content`).
UNWALKED_CAUSES: Final = (
    "pattern-colour",  # a path, a text or a stencil painted in a pattern colour
    "type3-glyphs",  # visible text in a Type 3 font: its glyph procedures draw
    "soft-mask-group",  # a gs soft mask: pdfium draws its group
    "annotation-appearance",  # an annotation with an /AP appearance stream
)

OperatorDecision = Literal["modelled", "no-paint", "incomplete"]


@dataclass(frozen=True)
class OperatorRule:
    """The decision of the scan for one content-stream operator.

    - ``modelled``: the walk reads the operator and its effect on what
      pdfium paints.
    - ``no-paint``: the operator paints nothing, and it cannot change what a
      later operator paints in a way that the scan reads (resolution,
      placement, colour source, font kind).
    - ``incomplete``: the scan stops and is incomplete with ``cause``.
    """

    decision: OperatorDecision
    reason: str
    cause: str = ""


def _rules(decision: OperatorDecision, reason: str, *ops: str) -> dict[str, OperatorRule]:
    return dict.fromkeys(ops, OperatorRule(decision, reason))


_NO_PAINT_STROKE: Final = (
    "changes only how a later stroke is drawn; every stroke is a visible mark already"
)
_NO_PAINT_PATH: Final = "builds the current path; only a painting operator draws it"
_NO_PAINT_CLIP: Final = (
    "a clip removes paint and never adds it: the scan can then only see more than pdfium draws"
)
_NO_PAINT_TEXT: Final = (
    "text state or position; a text-showing operator draws, and it counts as a mark "
    "unless the render mode is 3"
)
_NO_PAINT_MARKED: Final = "marked content; optional content can hide paint and never adds it"

#: Every operator of ISO 32000-1 Table 51 (with the compatibility operators
#: of section 7.8.2), and the decision of the scan for it. An operator that
#: is not in this table makes the scan incomplete (``unknown-operator``).
OPERATOR_RULES: Final[dict[str, OperatorRule]] = {
    # General graphics state.
    **_rules("no-paint", _NO_PAINT_STROKE, "w", "J", "j", "M", "d"),
    **_rules("no-paint", "rendering intent and flatness change no geometry", "ri", "i"),
    **_rules(
        "modelled",
        "an ExtGState: /SMask is a mark and content not walked, /Font sets the font kind; "
        "pdfium reads no other key that adds paint",
        "gs",
    ),
    # Special graphics state.
    **_rules("modelled", "the graphics-state stack and the CTM", "q", "Q", "cm"),
    # Path construction.
    **_rules("no-paint", _NO_PAINT_PATH, "m", "l", "c", "v", "y", "h", "re"),
    # Path painting: a visible mark; a pattern colour is content not walked.
    **_rules(
        "modelled",
        "paints the path: a visible mark",
        "S",
        "s",
        "f",
        "F",
        "f*",
        "B",
        "B*",
        "b",
        "b*",
    ),
    **_rules("no-paint", "ends the path without painting it", "n"),
    # Clipping.
    **_rules("no-paint", _NO_PAINT_CLIP, "W", "W*"),
    # Text objects, state and positioning.
    **_rules("no-paint", _NO_PAINT_TEXT, "BT", "ET", "Tc", "Tw", "Tz", "TL", "Ts"),
    **_rules("no-paint", _NO_PAINT_TEXT, "Td", "TD", "Tm", "T*"),
    **_rules("modelled", "selects the font: the scan reads whether it is a Type 3 font", "Tf"),
    **_rules("modelled", "the text render mode: mode 3 paints nothing", "Tr"),
    **_rules("modelled", "shows text: a mark unless the render mode is 3", "Tj", "TJ", "'", '"'),
    # Type 3 fonts: only valid in a glyph procedure, which the scan does not walk.
    "d0": OperatorRule(
        "incomplete", "a glyph operator outside a Type 3 glyph", cause="type3-glyph-operator"
    ),
    "d1": OperatorRule(
        "incomplete", "a glyph operator outside a Type 3 glyph", cause="type3-glyph-operator"
    ),
    # Colour: the scan reads whether the fill and the stroke colour are a pattern.
    **_rules(
        "modelled",
        "sets the colour space or colour: the scan tracks a pattern colour",
        "CS",
        "cs",
        "SC",
        "SCN",
        "sc",
        "scn",
        "G",
        "g",
        "RG",
        "rg",
        "K",
        "k",
    ),
    # Shading.
    **_rules("modelled", "paints a shading: a visible mark", "sh"),
    # Inline images.
    **_rules("modelled", "an inline image: placed like an image XObject", "BI", "ID", "EI"),
    # XObjects.
    **_rules("modelled", "draws an image (placed) or a form (walked)", "Do"),
    # Marked content.
    **_rules("no-paint", _NO_PAINT_MARKED, "MP", "DP", "BMC", "BDC", "EMC"),
    # Compatibility sections.
    **_rules(
        "no-paint",
        "marks a compatibility section; an unknown operator inside it is still incomplete",
        "BX",
        "EX",
    ),
}

#: The operators that the walk handles itself (one branch each).
MODELLED_OPERATORS: Final = frozenset(
    op for op, rule in OPERATOR_RULES.items() if rule.decision == "modelled"
)
_NO_PAINT_OPERATORS: Final = frozenset(
    op for op, rule in OPERATOR_RULES.items() if rule.decision == "no-paint"
)

#: ExtGState keys (ISO 32000-1 Table 58, and PDF 2.0) with no effect that
#: the scan must read: they change line style, colour conversion, alpha or
#: blending of what the scan sees, and add no paint and no resolution.
#: pdfium does not read a key that is not in Table 58, so an unknown key
#: paints nothing either. /SMask and /Font are read (see _set_graphics_state).
EXTGSTATE_NO_PAINT_KEYS: Final = frozenset(
    {
        "/Type",
        "/LW",
        "/LC",
        "/LJ",
        "/ML",
        "/D",
        "/RI",
        "/OP",
        "/op",
        "/OPM",
        "/BG",
        "/BG2",
        "/UCR",
        "/UCR2",
        "/TR",
        "/TR2",
        "/HT",
        "/HTO",
        "/FL",
        "/SM",
        "/SA",
        "/BM",
        "/CA",
        "/ca",
        "/AIS",
        "/TK",
        "/UseBlackPtComp",
    }
)

_FILL_PAINT_OPS: Final = frozenset({"f", "F", "f*", "B", "B*", "b", "b*"})
_STROKE_PAINT_OPS: Final = frozenset({"S", "s", "B", "B*", "b", "b*"})
_DEVICE_SPACE_NAMES: Final = frozenset(
    {"/DeviceGray", "/DeviceRGB", "/DeviceCMYK", "/G", "/RGB", "/CMYK"}
)
# Colour space families that are not a pattern. pdfium may still fail to
# load one; it then keeps the colour space of before (see _colour_space_is_pattern).
_PLAIN_SPACE_FAMILIES: Final = frozenset(
    {
        "/ICCBased",
        "/Indexed",
        "/I",
        "/Separation",
        "/DeviceN",
        "/CalGray",
        "/CalRGB",
        "/Lab",
        *_DEVICE_SPACE_NAMES,
    }
)
_PATTERN_NAME: Final = "/Pattern"


def _concat(m: Matrix, n: Matrix) -> Matrix:
    """Return ``m x n`` in the PDF row-vector convention (``m`` applies first)."""
    a1, b1, c1, d1, e1, f1 = m
    a2, b2, c2, d2, e2, f2 = n
    return (
        a1 * a2 + b1 * c2,
        a1 * b2 + b1 * d2,
        c1 * a2 + d1 * c2,
        c1 * b2 + d1 * d2,
        e1 * a2 + f1 * c2 + e2,
        e1 * b2 + f1 * d2 + f2,
    )


def _number(value: object) -> float | None:
    """Return a PDF number as a float, or None when it is not a sane number.

    An integer or a real below ``10**18`` in size reads. A boolean, a
    name, a string, null, an array and a real of 18 digits or more before
    the point do not. The size test reads the exponent only, so a real
    with a million digits costs no more than a short one.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return float(value) if abs(value) < 10**MAX_DECIMAL_EXPONENT else None
    if isinstance(value, Decimal):
        if not value.is_finite() or value.adjusted() >= MAX_DECIMAL_EXPONENT:
            return None
        return float(value)
    return None


def _sane(m: Matrix) -> bool:
    return all(math.isfinite(v) and abs(v) <= _MAX_MATRIX_ENTRY for v in m)


def _matrix(values: object) -> Matrix:
    """Return six sane floats from a list of operands or a pikepdf array.

    Raises _UnclassifiedError for any other count, for a value that is not
    a sane number (see :func:`_number`), and for a non-finite result.
    """
    if isinstance(values, pikepdf.Array):
        items: list[object] = [values[k] for k in range(len(values))]
    elif isinstance(values, list):
        items = values
    else:
        raise _UnclassifiedError
    if len(items) != _MATRIX_OPERANDS:
        raise _UnclassifiedError
    nums: list[float] = []
    for v in items:
        n = _number(v)
        if n is None:
            raise _UnclassifiedError
        nums.append(n)
    m: Matrix = (nums[0], nums[1], nums[2], nums[3], nums[4], nums[5])
    if not _sane(m):
        raise _UnclassifiedError
    return m


@dataclass(frozen=True)
class ScanBudgets:
    """The work limits of one page scan. The defaults are the engine limits."""

    max_operators: int = MAX_SCAN_OPERATORS
    max_form_invocations: int = MAX_FORM_INVOCATIONS
    max_decoded_bytes: int = MAX_DECODED_CONTENT_BYTES
    max_tokens: int = MAX_SCAN_TOKENS


@dataclass(frozen=True)
class PlacedImage:
    """One placement of an image on a page.

    An image that the page draws twice gives two entries. An ``/SMask`` or
    ``/Mask`` image attached to a drawn image is placed with it and gives
    its own entry with ``role`` set to ``"smask"`` or ``"mask"``.
    """

    object_id: tuple[int, int] | None  # (object number, generation); None for inline images
    width_px: int
    height_px: int
    bits_per_component: int
    components: int | None  # 1, 3 or 4 from the colour space; None when unknown or a mask
    filters: tuple[str, ...]  # filter names without the slash; empty for raw data
    is_mask: bool  # /ImageMask true, or 1 bit per component
    placed_width_pt: float  # length of the image x axis on the page
    placed_height_pt: float  # length of the image y axis on the page
    placed_area_pt2: float  # absolute determinant of the placement matrix
    form_depth: int  # 0 on the page itself, 1 inside a form, and so on
    role: ImageRole = "drawn"
    # The XObject names from the page /Resources to the image, through the
    # forms that draw it, for example ("Fm1", "Im3"). An attached /SMask or
    # /Mask has the path of the image that it is attached to. Empty for an
    # inline image.
    resource_path: tuple[str, ...] = ()
    # /ImageMask true: a stencil mask, which paints the current fill colour.
    is_stencil: bool = False

    @property
    def effective_dpi(self) -> float:
        """Return the larger of the horizontal and vertical pixel densities.

        A degenerate placement (zero width or height) shows no pixels and
        gives 0.0.
        """
        if self.placed_width_pt <= 0 or self.placed_height_pt <= 0:
            return 0.0
        return max(
            self.width_px / (self.placed_width_pt / _PT_PER_INCH),
            self.height_px / (self.placed_height_pt / _PT_PER_INCH),
        )

    @property
    def filter(self) -> str:
        """Return the filter names joined with ``+``, or ``raw``."""
        return "+".join(self.filters) or "raw"


@dataclass(frozen=True)
class PageGeometry:
    """What the content-stream walk found on one page.

    The incomplete states: ``parse_failed`` (malformed content),
    ``depth_limit_hit`` (forms nested deeper than the limit),
    ``budget_exceeded`` (a :class:`ScanBudgets` limit ran out),
    ``unsupported_stream`` (a content stream the scan does not decode) and
    ``unclassified`` (a construct the scan cannot read exactly as pdfium
    reads it; see the module docstring). ``stopped_at_mark`` is not an
    incomplete state: the caller asked the walk to stop at the first
    visible mark that is not an image.

    ``width_pt`` and ``height_pt`` are the page box as pdfium takes it:
    the CropBox cut to the MediaBox, both read with inheritance from the
    page tree, and US Letter when the MediaBox is missing or empty. The
    page rotation does not swap them.

    ``incomplete_causes`` names each incomplete state with one code of
    :data:`INCOMPLETE_CAUSES`, so a warning can name it.

    ``unwalked_content`` lists, with the codes of :data:`UNWALKED_CAUSES`,
    the content that the page draws and that this scan did not walk: the
    cell of a pattern that a paint reaches (``pattern-colour``), the glyph
    procedures of visible Type 3 text (``type3-glyphs``), the group of a
    soft mask (``soft-mask-group``), and annotation appearance streams
    (``annotation-appearance``). Such content can draw an image of the
    page at another size than the scan placed it, or an image that the
    scan did not place. In plan mode (``stop_at_non_image_mark=True``) the
    list holds only what the walk saw before it stopped; read the full scan
    for this field.

    CONTRACT for the in-place path: when ``downsampling_allowed`` is False
    (the scan is incomplete, or ``unwalked_content`` is not empty), no image
    of the page may be downsampled, because the scan does not know every
    place where pdfium draws it.

    ``user_unit`` is the page ``/UserUnit`` (ISO 32000-1 Table 30): the size
    of one user-space unit in multiples of 1/72 inch. It is 1.0 when the key
    is absent or is not a positive finite number. pdfium does not read it:
    it renders and places in user-space units (measured 2026-11-12). A
    reader that reads it shows the page ``user_unit`` times larger, so a
    resolution on paper is the resolution in user space divided by
    ``user_unit``. The value is not inherited from the page tree.
    """

    width_pt: float
    height_pt: float
    images: tuple[PlacedImage, ...] = ()
    visible_text_ops: int = 0
    path_paint_ops: int = 0
    shading_ops: int = 0
    # gs operators that set a soft mask (an ExtGState /SMask other than /None).
    soft_mask_ops: int = 0
    # /Subtype of each /Annots entry, read from the page dictionary only.
    annotation_subtypes: tuple[str, ...] = ()
    parse_failed: bool = False
    depth_limit_hit: bool = False
    budget_exceeded: bool = False
    unsupported_stream: bool = False
    unclassified: bool = False
    stopped_at_mark: bool = False
    # The code of the unclassified state (one of INCOMPLETE_CAUSES).
    unclassified_cause: str = ""
    unwalked_content: tuple[str, ...] = ()
    user_unit: float = 1.0

    @property
    def incomplete_causes(self) -> tuple[str, ...]:
        """Return one code of INCOMPLETE_CAUSES for each incomplete state, or ()."""
        causes: list[str] = []
        if self.parse_failed:
            causes.append("parse-failed")
        if self.depth_limit_hit:
            causes.append("form-depth-limit")
        if self.budget_exceeded:
            causes.append("budget-exceeded")
        if self.unsupported_stream:
            causes.append("unsupported-stream")
        if self.unclassified:
            causes.append(self.unclassified_cause or "unclassified-construct")
        return tuple(causes)

    @property
    def downsampling_allowed(self) -> bool:
        """Return False when no image of the page may be downsampled (see the class docstring)."""
        return not self.incomplete and not self.unwalked_content

    def has_visible_non_image_mark(self) -> bool:
        """Return True when the page paints anything that is not an image.

        Visible text (render mode other than 3), any path-painting operator,
        any shading operator (``sh``) and any soft mask set by ``gs``
        count. One mark is enough.
        """
        return (
            self.stopped_at_mark
            or self.visible_text_ops > 0
            or self.path_paint_ops > 0
            or self.shading_ops > 0
            or self.soft_mask_ops > 0
        )

    def native_dpi(self) -> float | None:
        """Return the highest effective DPI of any placed image, or None.

        Masks and continuous-tone images both count. None means the page
        places no image with a non-zero size.
        """
        dpis = [img.effective_dpi for img in self.images if img.effective_dpi > 0]
        return max(dpis) if dpis else None

    @property
    def incomplete(self) -> bool:
        """Return True when the walk did not see the whole page."""
        return (
            self.parse_failed
            or self.depth_limit_hit
            or self.budget_exceeded
            or self.unsupported_stream
            or self.unclassified
        )


ImageCallback = Callable[[PlacedImage, pikepdf.Stream | None], None]


class _BudgetExceededError(Exception):
    """A scan budget ran out."""


class _UnsupportedStreamError(Exception):
    """A content stream uses a filter chain that the scan does not decode."""


class _StopAtMarkError(Exception):
    """The walk saw a visible non-image mark and the caller asked it to stop."""


def _filters(obj: pikepdf.Object) -> tuple[str, ...]:
    f = obj.get("/Filter")
    if f is None:
        return ()
    if isinstance(f, pikepdf.Array):
        return tuple(str(f[k]).lstrip("/") for k in range(len(f)))
    return (str(f).lstrip("/"),)


def _positive_int(value: object) -> int:
    """Return a pixel count from a document value, or raise _UnclassifiedError.

    pdfium reads ``/Width`` and ``/Height`` as integers (a real is cut
    toward zero, as :func:`hankpdf.engine._numbers.bounded_int` cuts it)
    and does not draw an image whose size is not positive.
    """
    n = bounded_int(value)
    if n is None or n <= 0:
        raise _UnclassifiedError
    return n


def _image_mask_flag(value: object) -> bool:
    """Return ``/ImageMask``: absent is False, a boolean is itself, any other value fails."""
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    raise _UnclassifiedError


def _bits(value: object, *, image_mask: bool) -> int:
    """Return ``/BitsPerComponent``: 1, 2, 4, 8 or 16, with the PDF default when absent.

    A stencil mask (``/ImageMask true``) has 1 bit per sample; any other
    stated value for it does not read.
    """
    if value is None:
        return 1 if image_mask else 8
    n = bounded_int(value)
    if n is None or n not in _IMAGE_BITS or (image_mask and n != 1):
        raise _UnclassifiedError
    return n


def _components_of(cs: object) -> int | None:
    """Return 1, 3 or 4 from a colour space value, or None when it is not known.

    The value is metadata for the benchmark census; it does not change the
    render plan, so an odd colour space gives None and not a failure.
    """
    if cs is None:
        return None
    is_array = isinstance(cs, pikepdf.Array)
    name = str(cs[0]) if is_array and len(cs) > 0 else str(cs)  # type: ignore[index, arg-type]
    if name in _SIMPLE_COMPONENTS:
        return _SIMPLE_COMPONENTS[name]
    if not is_array or len(cs) < 2:  # type: ignore[arg-type]  # noqa: PLR2004 - family and parameter
        return None
    param = cs[1]  # type: ignore[index]
    if name == "/ICCBased":
        return bounded_int(param.get("/N")) if isinstance(param, pikepdf.Stream) else None
    if name == "/DeviceN":
        return len(param) if isinstance(param, pikepdf.Array) else None
    return None


def _placement_size(ctm: Matrix) -> tuple[float, float, float]:
    """Return (width_pt, height_pt, area_pt2) of the unit square under ``ctm``."""
    a, b, c, d, _, _ = ctm
    return math.hypot(a, b), math.hypot(c, d), abs(a * d - b * c)


def _xobject_image(obj: pikepdf.Stream, ctm: Matrix, depth: int, role: ImageRole) -> PlacedImage:
    image_mask = _image_mask_flag(obj.get("/ImageMask"))
    bits = _bits(obj.get("/BitsPerComponent"), image_mask=image_mask)
    w_pt, h_pt, area = _placement_size(ctm)
    return PlacedImage(
        object_id=obj.objgen if obj.objgen != (0, 0) else None,
        width_px=_positive_int(obj.get("/Width")),
        height_px=_positive_int(obj.get("/Height")),
        bits_per_component=bits,
        components=None if image_mask else _components_of(obj.get("/ColorSpace")),
        filters=_filters(obj),
        is_mask=image_mask or bits == 1,
        placed_width_pt=w_pt,
        placed_height_pt=h_pt,
        placed_area_pt2=area,
        form_depth=depth,
        role=role,
        is_stencil=image_mask,
    )


def _inline_entries(operands: list[object]) -> dict[str, object]:
    """Return the dictionary between ``BI`` and ``ID``, with the full key names.

    Raises _UnclassifiedError when the operands are not name/value pairs.
    """
    if len(operands) % 2:
        raise _UnclassifiedError
    entries: dict[str, object] = {}
    for k in range(0, len(operands), 2):
        key = operands[k]
        if not isinstance(key, pikepdf.Name):
            raise _UnclassifiedError
        entries[_INLINE_KEYS.get(str(key), str(key))] = operands[k + 1]
    return entries


def _inline_samples(cs: object) -> int:
    """Return the samples per pixel of an inline image colour space, or fail."""
    if isinstance(cs, pikepdf.Name) and str(cs) in _INLINE_COLOUR_SPACES:
        return _INLINE_COLOUR_SPACES[str(cs)]
    if isinstance(cs, pikepdf.Array) and len(cs) > 0 and str(cs[0]) in _INLINE_INDEXED:
        return 1
    # A name of the page's /ColorSpace resources, or no colour space: the
    # scan does not resolve it, so it cannot know the data length.
    raise _UnclassifiedError


_ASCII_HEX_NAMES: Final = frozenset({"/AHx", "/ASCIIHexDecode"})
_HEX_OR_WHITESPACE: Final = b"0123456789abcdefABCDEF" + _PDF_WHITESPACE


def _is_ascii_hex(filt: object) -> bool:
    """Return True for an inline filter that is exactly one ASCIIHex decode."""
    if isinstance(filt, pikepdf.Array):
        return len(filt) == 1 and str(filt[0]) in _ASCII_HEX_NAMES
    return isinstance(filt, pikepdf.Name) and str(filt) in _ASCII_HEX_NAMES


def _ascii_hex_ends_where_pdfium_ends(data: bytes) -> bool:
    """Return True when hex data holds only hex digits and white space before one final ``>``.

    ASCIIHex data ends at its ``>`` marker. pdfium's decoder stops there;
    qpdf stops at the next ``EI``. With nothing but hex digits and white
    space before the marker and white space after it, both end in the same
    place (an ``I`` is not a hex digit, so the data cannot hold ``EI``).
    """
    body = data.rstrip(_PDF_WHITESPACE)
    return body.endswith(b">") and not body[:-1].translate(None, _HEX_OR_WHITESPACE)


def _is_inline_data(obj: object) -> bool:
    return bool(getattr(obj, "_type_code", None) == pikepdf.ObjectType.inlineimage)


def _inline_image(
    entries: dict[str, object], operands: list[object], ctm: Matrix, depth: int
) -> PlacedImage:
    """Build a placement from an inline image, or raise _UnclassifiedError.

    qpdf finds the end of the image data by looking for ``EI``; pdfium
    reads exactly the bytes that the dictionary describes and then skips
    tokens to the next ``EI``. The two agree only when the data that qpdf
    found is exactly that length, plus white space. An image with a
    filter has a length that only its decoder knows, so it does not read;
    the one exception is a single ASCIIHex filter, whose data ends at a
    marker that both readers find (:func:`_ascii_hex_ends_where_pdfium_ends`).
    """
    filt = entries.get("/Filter")
    if filt is not None and not _is_ascii_hex(filt):
        raise _UnclassifiedError
    if len(operands) != 1 or not _is_inline_data(operands[0]):
        raise _UnclassifiedError
    image_mask = _image_mask_flag(entries.get("/ImageMask"))
    bits = _bits(entries.get("/BitsPerComponent"), image_mask=image_mask)
    width = _positive_int(entries.get("/Width"))
    height = _positive_int(entries.get("/Height"))
    samples = 1 if image_mask else _inline_samples(entries.get("/ColorSpace"))
    expected = ((width * samples * bits + 7) // 8) * height
    data: bytes = operands[0]._inline_image_raw_bytes()  # type: ignore[attr-defined]  # noqa: SLF001
    if filt is not None:
        if not _ascii_hex_ends_where_pdfium_ends(data):
            raise _UnclassifiedError
    elif len(data) < expected or data[expected:].strip(_PDF_WHITESPACE):
        raise _UnclassifiedError
    w_pt, h_pt, area = _placement_size(ctm)
    return PlacedImage(
        object_id=None,
        width_px=width,
        height_px=height,
        bits_per_component=bits,
        components=None if image_mask else samples,
        filters=()
        if filt is None
        else (str(filt[0] if isinstance(filt, pikepdf.Array) else filt).lstrip("/"),),
        is_mask=image_mask or bits == 1,
        placed_width_pt=w_pt,
        placed_height_pt=h_pt,
        placed_area_pt2=area,
        form_depth=depth,
        is_stencil=image_mask,
    )


def _is_single_flate(filt: object) -> bool:
    if isinstance(filt, pikepdf.Array):
        return len(filt) == 1 and filt[0] == pikepdf.Name.FlateDecode
    return filt == pikepdf.Name.FlateDecode


class _OperatorFeed(StreamParser):
    """Group parser tokens into (operator, operands) and pass them on.

    ``on_token`` runs for every token, operands included, so a budget sees
    a stream of numbers that never reaches an operator. At most
    :data:`MAX_OPERANDS` operands are kept for one operator; an operator
    that had more gets the sentinel None in place of its operand list.
    """

    def __init__(
        self,
        on_token: Callable[[], None],
        on_operator: Callable[[str, list[object] | None], None],
    ) -> None:
        super().__init__()
        self._on_token = on_token
        self._on_operator = on_operator
        self._operands: list[object] = []
        self._overflow = False

    def handle_object(self, obj: object, offset: int, length: int) -> None:  # noqa: ARG002
        self._on_token()
        if isinstance(obj, pikepdf.Operator):
            operands, self._operands = self._operands, []
            overflow, self._overflow = self._overflow, False
            self._on_operator(str(obj), None if overflow else operands)
        elif len(self._operands) < MAX_OPERANDS:
            self._operands.append(obj)
        else:
            self._overflow = True

    def handle_eof(self) -> None:
        self._operands = []
        self._overflow = False


@dataclass
class _Walk:
    """Mutable state of one page walk."""

    budgets: ScanBudgets
    scratch: pikepdf.Pdf
    stop_at_mark: bool
    on_image: ImageCallback | None = None
    images: list[PlacedImage] = field(default_factory=list)
    visible_text_ops: int = 0
    path_paint_ops: int = 0
    shading_ops: int = 0
    operators: int = 0
    parsed_operators: int = 0
    parsed_tokens: int = 0
    walked_tokens: int = 0
    form_invocations: int = 0
    decoded_bytes: int = 0
    depth_limit_hit: bool = False
    # Parsed instructions of each Form XObject, so a form drawn many times
    # is decoded and parsed once.
    form_cache: dict[tuple[int, int], list[tuple[str, list[object], int]]] = field(
        default_factory=dict
    )
    # Per-object facts that do not depend on the placement. A form drawn
    # thousands of times then costs dictionary reads once.
    image_cache: dict[tuple[tuple[int, int], str], PlacedImage] = field(default_factory=dict)
    attached_cache: dict[tuple[int, int], list[tuple[pikepdf.Stream, ImageRole]]] = field(
        default_factory=dict
    )
    # XObject name lookups of forms that have their own /Resources. A form
    # without /Resources takes the resources of whatever draws it, so its
    # names are resolved again for each draw and never cached.
    lookup_cache: dict[tuple[object, str], pikepdf.Stream] = field(default_factory=dict)
    soft_mask_ops: int = 0
    # The page /Resources. pdfium looks a font or a colour space up there
    # when the current resources have no dictionary of that category.
    page_resources: object = None
    unwalked: set[str] = field(default_factory=set)

    def add(self, img: PlacedImage, stream: pikepdf.Stream | None) -> None:
        self.images.append(img)
        if self.on_image is not None:
            self.on_image(img, stream)

    def mark(self) -> None:
        """Record that a visible non-image mark was seen."""
        if self.stop_at_mark:
            raise _StopAtMarkError

    def decode(self, stream: pikepdf.Object) -> bytes:
        """Return the decoded bytes of one content stream, within the byte budget.

        Only a stream with no filter, or with exactly one ``/FlateDecode``
        and no ``/DecodeParms``, is decoded. The Flate decoder stops at the
        budget, so a small stream that expands to gigabytes never does.
        """
        if not isinstance(stream, pikepdf.Stream):
            raise _UnsupportedStreamError
        filt = stream.get("/Filter")
        if stream.get("/DecodeParms") is not None:
            raise _UnsupportedStreamError
        remaining = self.budgets.max_decoded_bytes - self.decoded_bytes
        raw = stream.read_raw_bytes()
        if filt is None:
            data = raw
        elif _is_single_flate(filt):
            inflater = zlib.decompressobj()
            data = inflater.decompress(raw, max(0, remaining) + 1)
            if len(data) <= remaining and not inflater.eof:
                # The stream is truncated or corrupt: qpdf would repair it.
                raise _UnsupportedStreamError
        else:
            raise _UnsupportedStreamError
        if len(data) > remaining:
            raise _BudgetExceededError
        self.decoded_bytes += len(data)
        return data

    def contents_bytes(self, page: pikepdf.Page) -> bytes:
        """Decode ``/Contents``: one stream, or an array whose members all qualify."""
        contents = page.obj.get("/Contents")
        if isinstance(contents, pikepdf.Array):
            return b"\n".join(self.decode(contents[k]) for k in range(len(contents)))
        return self.decode(contents)  # type: ignore[arg-type]


# (operator, operands, operand count). The operands are kept only for the
# operators whose operands the walk reads; the count is kept for all, so
# the walk budget still sees every token.
Instruction = tuple[str, list[object], int]
_OPERANDS_READ: Final = frozenset(
    {"cm", "Tr", "gs", "Do", "ID", "EI", "Tf", "cs", "CS", "scn", "SCN"}
)
_NO_OPERANDS: Final[list[object]] = []


def _parse(state: _Walk, data: bytes) -> list[Instruction]:
    """Parse decoded content bytes into instructions, within the token and operator budgets."""
    instructions: list[Instruction] = []

    def count() -> None:
        state.parsed_tokens += 1
        if state.parsed_tokens > state.budgets.max_tokens:
            raise _BudgetExceededError

    def collect(op: str, operands: list[object] | None) -> None:
        if operands is None:
            raise _UnclassifiedError  # more operands than MAX_OPERANDS
        state.parsed_operators += 1
        if state.parsed_operators > state.budgets.max_operators:
            raise _BudgetExceededError
        kept = operands if op in _OPERANDS_READ else _NO_OPERANDS
        instructions.append((op, kept, len(operands)))

    # pikepdf's token-callback parser: unlike parse_content_stream it does not
    # build the whole instruction list first, so a budget stops it early.
    pikepdf.Object._parse_stream(  # noqa: SLF001 - no public streaming parser
        state.scratch.make_stream(data), _OperatorFeed(count, collect)
    )
    return instructions


def _text_render_mode(operands: list[object]) -> int:
    """Return the operand of ``Tr``: one integer render mode 0 to 7, or fail.

    An integral real (``3.0``) reads; ``3.5`` does not, because readers
    round it in different ways.
    """
    if len(operands) != 1:
        raise _UnclassifiedError
    value = operands[0]
    mode = bounded_int(value)
    if mode is None or mode not in _TEXT_RENDER_MODES:
        raise _UnclassifiedError
    if isinstance(value, Decimal) and value != mode:
        raise _UnclassifiedError
    return mode


def _resource(resources: object, category: str, operands: list[object]) -> pikepdf.Object:
    """Return the entry that one name operand selects in ``resources[category]``.

    Raises _UnclassifiedError when there is not exactly one name operand,
    when the resources or the category are not dictionaries, or when the
    name is not in the category. pdfium falls back to the page resources
    in some of these cases and not in others; the scan does not guess.
    """
    if len(operands) != 1 or not isinstance(operands[0], pikepdf.Name):
        raise _UnclassifiedError
    if not isinstance(resources, pikepdf.Dictionary):
        raise _UnclassifiedError
    group = resources.get(category)
    if not isinstance(group, pikepdf.Dictionary):
        raise _UnclassifiedError
    name = str(operands[0])
    if name not in group:
        raise _UnclassifiedError
    return group[name]


class _GState(NamedTuple):
    """The part of the graphics state that the walk reads (saved by q, inherited by forms)."""

    ctm: Matrix
    text_render_mode: int = 0
    fill_pattern: bool = False  # the fill colour may be a pattern
    stroke_pattern: bool = False  # the stroke colour may be a pattern
    type3_font: bool = False  # the current font is a Type 3 font


def _find_like_pdfium(
    state: _Walk, resources: object, category: str, name: str
) -> pikepdf.Object | None:
    """Return the resource that pdfium finds for a font or a colour space name, or None.

    pdfium (``CPDF_StreamContentParser::FindResourceObj``) looks in the
    current resources; when they have no dictionary of the category, it
    looks in the page resources. A missing name gives None.
    """
    for where in (resources, state.page_resources):
        if not isinstance(where, pikepdf.Dictionary):
            continue
        group = where.get(category)
        if isinstance(group, pikepdf.Dictionary):
            return group.get(name)
    return None


def _operand_name(value: object) -> str | None:
    """Return a name operand as ``/Name``; pdfium also takes a string as the name."""
    if isinstance(value, pikepdf.Name):
        return str(value)
    if isinstance(value, pikepdf.String):
        return "/" + bytes(value).decode("latin-1")
    return None


def _is_type3_font(font: object) -> bool:
    """Return True for a font dictionary whose /Subtype is /Type3.

    pdfium draws a missing or unreadable font with its stock Helvetica,
    which has no glyph procedures.
    """
    return isinstance(font, pikepdf.Dictionary) and font.get("/Subtype") == pikepdf.Name.Type3


def _space_kind(value: object) -> Literal["pattern", "plain", "maybe-plain"]:
    """Return what one colour space value is.

    ``plain``: a device colour space, which pdfium always loads.
    ``maybe-plain``: a family that is not a pattern but that pdfium can fail
    to load; pdfium then keeps the colour space of before. ``pattern``: a
    pattern colour space, or a value the scan does not know (it fails
    closed and counts it as a pattern).
    """
    if isinstance(value, pikepdf.Name):
        if str(value) in _DEVICE_SPACE_NAMES:
            return "plain"
        return "pattern"  # /Pattern, or a name the scan does not resolve further
    if isinstance(value, pikepdf.Array):
        family = str(value[0]) if len(value) > 0 else ""
        if family in _PLAIN_SPACE_FAMILIES:
            return "maybe-plain"
        return "pattern"
    # pdfium does not load another type of value and keeps the colour space of before.
    return "maybe-plain"


_DEFAULT_SPACE_OF: Final = {
    "/DeviceGray": "/DefaultGray",
    "/DeviceRGB": "/DefaultRGB",
    "/DeviceCMYK": "/DefaultCMYK",
}


def _colour_space_is_pattern(
    state: _Walk, resources: object, operands: list[object], *, before: bool
) -> bool:
    """Return whether the colour can be a pattern after ``cs`` or ``CS``.

    This follows ``CPDF_StreamContentParser::FindColorSpace``: the last
    operand is the name; ``/Pattern`` is a pattern; a device name takes the
    ``/DefaultGray``, ``/DefaultRGB`` or ``/DefaultCMYK`` resource when one
    exists; any other name is a ``/ColorSpace`` resource. A name that pdfium
    does not find, or a space it does not load, leaves the colour space of
    before (``before``).
    """
    name = _operand_name(operands[-1]) if operands else None
    if name is None:
        return before
    if name == _PATTERN_NAME:
        return True
    default = _DEFAULT_SPACE_OF.get(name)
    if default is not None:
        value = _find_like_pdfium(state, resources, "/ColorSpace", default)
        if value is None:
            return False
    else:
        value = _find_like_pdfium(state, resources, "/ColorSpace", name)
        if value is None:
            return before
    kind = _space_kind(value)
    if kind == "maybe-plain":
        return before
    return kind == "pattern"


def _font_is_type3(state: _Walk, resources: object, operands: list[object]) -> bool:
    """Return whether ``Tf`` selects a Type 3 font (``CPDF_StreamContentParser::FindFont``)."""
    if len(operands) < 2:  # noqa: PLR2004 - name and size
        return False  # pdfium reads no name and uses its stock Helvetica
    name = _operand_name(operands[-2])
    if name is None:
        return False
    return _is_type3_font(_find_like_pdfium(state, resources, "/Font", name))


def _set_graphics_state(
    state: _Walk, resources: object, operands: list[object], gstate: _GState
) -> _GState:
    """Read a ``gs`` and return the new graphics state.

    ``/Font`` sets the font kind. A soft mask is a visible mark and content
    that the scan does not walk: pdfium draws the group of the soft mask and
    takes its luminosity or alpha as the alpha of what follows, a picture
    that the scan does not place and whose resolution no image of the page
    bounds. pdfium reads no other key that adds paint
    (:data:`EXTGSTATE_NO_PAINT_KEYS`).
    """
    entry = _resource(resources, "/ExtGState", operands)
    if not isinstance(entry, pikepdf.Dictionary):
        raise _UnclassifiedError
    font = entry.get("/Font")
    if isinstance(font, pikepdf.Array) and len(font) > 0:
        gstate = gstate._replace(type3_font=_is_type3_font(font[0]))
    smask = entry.get("/SMask")
    if smask is None or smask == pikepdf.Name("/None"):
        return gstate
    state.soft_mask_ops += 1
    state.unwalked.add("soft-mask-group")
    state.mark()
    return gstate


def _paint_path(state: _Walk, op: str, gstate: _GState) -> None:
    if (op in _FILL_PAINT_OPS and gstate.fill_pattern) or (
        op in _STROKE_PAINT_OPS and gstate.stroke_pattern
    ):
        state.unwalked.add("pattern-colour")
    state.path_paint_ops += 1
    state.mark()


def _show_text(state: _Walk, gstate: _GState) -> None:
    """Count a text-showing operator.

    Render mode 3 paints nothing, in a Type 3 font too (measured with
    pdfium 2026-11-12). Any other mode is a visible mark (mode 7 included:
    pdfium fills Type 3 glyphs in mode 7).
    """
    if gstate.text_render_mode == _INVISIBLE_TEXT_MODE:
        return
    if gstate.type3_font:
        state.unwalked.add("type3-glyphs")
    if gstate.fill_pattern or gstate.stroke_pattern:
        state.unwalked.add("pattern-colour")
    state.visible_text_ops += 1
    state.mark()


def _check_stencil(img: PlacedImage, gstate: _GState) -> None:
    """Fail when a stencil mask paints a pattern: pdfium shows the pattern cell through it."""
    if img.is_stencil and gstate.fill_pattern:
        cause = "pattern-stencil"
        raise _UnclassifiedError(cause)


def _incomplete_operator(op: str) -> _UnclassifiedError:
    rule = OPERATOR_RULES.get(op)
    if rule is not None and rule.decision == "incomplete":
        return _UnclassifiedError(rule.cause)
    return _UnclassifiedError("unknown-operator")


def _set_colour(  # noqa: PLR0911 - one return per colour operator family
    op: str, operands: list[object], gs: _GState, ctx: tuple[_Walk, object]
) -> _GState:
    """Return the graphics state after one colour operator."""
    state, resources = ctx
    if op == "cs":
        return gs._replace(
            fill_pattern=_colour_space_is_pattern(
                state, resources, operands, before=gs.fill_pattern
            )
        )
    if op == "CS":
        return gs._replace(
            stroke_pattern=_colour_space_is_pattern(
                state, resources, operands, before=gs.stroke_pattern
            )
        )
    # pdfium sets the pattern of a name operand in any colour space.
    named = bool(operands) and isinstance(operands[-1], pikepdf.Name)
    if op == "scn":
        return gs._replace(fill_pattern=True) if named else gs
    if op == "SCN":
        return gs._replace(stroke_pattern=True) if named else gs
    if op in _FILL_DEVICE_COLOUR_OPS:
        return gs._replace(fill_pattern=False)
    if op in _STROKE_DEVICE_COLOUR_OPS:
        return gs._replace(stroke_pattern=False)
    return gs  # sc, SC: a colour in the current colour space; a pattern space stays one


_COLOUR_OPS: Final = frozenset(
    {"CS", "cs", "SC", "SCN", "sc", "scn", "G", "g", "RG", "rg", "K", "k"}
)
_FILL_DEVICE_COLOUR_OPS: Final = frozenset({"g", "rg", "k"})
_STROKE_DEVICE_COLOUR_OPS: Final = frozenset({"G", "RG", "K"})


def _walk_ops(  # noqa: C901, PLR0912 - one branch per modelled operator family
    state: _Walk,
    instructions: list[Instruction],
    resources: pikepdf.Object | None,
    gstate: _GState,
    depth: int,
    *,
    owner: object = None,
    path: tuple[str, ...] = (),
) -> None:
    """Walk parsed instructions with their own graphics-state stack.

    Each operator takes its decision from :data:`OPERATOR_RULES`. An
    operator that is not in the table, or whose decision is
    ``incomplete``, stops the walk with its cause.

    ``owner`` identifies the form whose content this is (its object id),
    when the form has its own ``/Resources``, so XObject names resolve
    once per form. None means no cache (the page, or a form that inherits
    the resources of whatever draws it). ``path`` holds the XObject names
    of the forms that lead to this content.
    """
    stack: list[_GState] = []
    gs = gstate
    inline: dict[str, object] = {}
    for op, operands, n_operands in instructions:
        state.operators += 1
        state.walked_tokens += 1 + n_operands
        if (
            state.operators > state.budgets.max_operators
            or state.walked_tokens > state.budgets.max_tokens
        ):
            raise _BudgetExceededError
        if op in _NO_PAINT_OPERATORS:
            continue
        if op == "q":
            stack.append(gs)
        elif op == "Q":
            if stack:
                gs = stack.pop()
        elif op == "cm":
            cur = _concat(_matrix(operands), gs.ctm)
            if not _sane(cur):
                raise _UnclassifiedError
            gs = gs._replace(ctm=cur)
        elif op in _COLOUR_OPS:
            gs = _set_colour(op, operands, gs, (state, resources))
        elif op == "Tr":
            gs = gs._replace(text_render_mode=_text_render_mode(operands))
        elif op == "Tf":
            gs = gs._replace(type3_font=_font_is_type3(state, resources, operands))
        elif op in _TEXT_SHOW_OPS:
            _show_text(state, gs)
        elif op in _PATH_PAINT_OPS:
            _paint_path(state, op, gs)
        elif op == _SHADING_OP:
            state.shading_ops += 1
            state.mark()
        elif op == "gs":
            gs = _set_graphics_state(state, resources, operands, gs)
        elif op == "BI":
            inline = {}
        elif op == "ID":
            inline = _inline_entries(operands)
        elif op == "EI":
            img = _inline_image(inline, operands, gs.ctm, depth)
            _check_stencil(img, gs)
            state.add(img, None)
            inline = {}
        elif op == "Do":
            obj = _lookup(state, resources, operands, owner)
            name = str(operands[0])
            _do_xobject(state, obj, resources, gs, depth, (*path, name.lstrip("/")))
        else:
            raise _incomplete_operator(op)


def _lookup(
    state: _Walk, resources: pikepdf.Object | None, operands: list[object], owner: object
) -> pikepdf.Stream:
    """Resolve the XObject that ``Do`` names, or raise _UnclassifiedError.

    The result is cached per (owning form, name) when the owner is known.
    """
    if len(operands) != 1 or not isinstance(operands[0], pikepdf.Name):
        raise _UnclassifiedError
    key = (owner, str(operands[0]))
    if owner is not None:
        cached = state.lookup_cache.get(key)
        if cached is not None:
            return cached
    obj = _resource(resources, "/XObject", operands)
    if not isinstance(obj, pikepdf.Stream):
        raise _UnclassifiedError
    if owner is not None:
        state.lookup_cache[key] = obj
    return obj


def _form_instructions(state: _Walk, form: pikepdf.Stream) -> list[Instruction]:
    key = form.objgen
    if key != (0, 0) and key in state.form_cache:
        return state.form_cache[key]
    instructions = _parse(state, state.decode(form))
    if key != (0, 0):
        state.form_cache[key] = instructions
    return instructions


def _placed(
    state: _Walk,
    obj: pikepdf.Stream,
    ctm: Matrix,
    depth: int,
    role: ImageRole,
    path: tuple[str, ...] = (),
) -> PlacedImage:
    """Return the placement of ``obj``, reading its dictionary once per object."""
    og = obj.objgen
    if og == (0, 0):
        return replace(_xobject_image(obj, ctm, depth, role), resource_path=path)
    template = state.image_cache.get((og, role))
    if template is None:
        template = _xobject_image(obj, _IDENTITY, 0, role)
        state.image_cache[(og, role)] = template
    w_pt, h_pt, area = _placement_size(ctm)
    return replace(
        template,
        placed_width_pt=w_pt,
        placed_height_pt=h_pt,
        placed_area_pt2=area,
        form_depth=depth,
        resource_path=path,
    )


def _attached(state: _Walk, obj: pikepdf.Stream) -> list[tuple[pikepdf.Stream, ImageRole]]:
    og = obj.objgen
    cached = state.attached_cache.get(og) if og != (0, 0) else None
    if cached is not None:
        return cached
    found: list[tuple[pikepdf.Stream, ImageRole]] = []
    for key, role in (("/SMask", "smask"), ("/Mask", "mask")):
        attached = obj.get(key)
        if isinstance(attached, pikepdf.Stream):
            found.append((attached, role))  # type: ignore[arg-type]
    if og != (0, 0):
        state.attached_cache[og] = found
    return found


def _do_xobject(
    state: _Walk,
    obj: pikepdf.Stream,
    resources: pikepdf.Object | None,
    gstate: _GState,
    depth: int,
    path: tuple[str, ...],
) -> None:
    subtype = obj.get("/Subtype")
    # Only the names themselves: pdfium also draws a /Subtype that is the
    # string (Image), and an XObject of another or no subtype is not
    # something the scan can place.
    if not isinstance(subtype, pikepdf.Name):
        raise _UnclassifiedError
    ctm = gstate.ctm
    if subtype == pikepdf.Name.Image:
        drawn = _placed(state, obj, ctm, depth, "drawn", path)
        _check_stencil(drawn, gstate)
        state.add(drawn, obj)
        for attached, role in _attached(state, obj):
            state.add(_placed(state, attached, ctm, depth, role, path), attached)
    elif subtype == pikepdf.Name.Form:
        state.form_invocations += 1
        if state.form_invocations > state.budgets.max_form_invocations:
            raise _BudgetExceededError
        if depth >= FORM_DEPTH_LIMIT:
            state.depth_limit_hit = True
            return
        m = obj.get("/Matrix")
        form_ctm = _concat(_matrix(m), ctm) if m is not None else ctm
        if not _sane(form_ctm):
            raise _UnclassifiedError
        own = obj.get("/Resources")
        if own is not None and not isinstance(own, pikepdf.Dictionary):
            raise _UnclassifiedError
        # The form inherits the graphics state of the Do: its colour, its
        # font and its text render mode.
        _walk_ops(
            state,
            _form_instructions(state, obj),
            own if own is not None else resources,
            gstate._replace(ctm=form_ctm),
            depth + 1,
            owner=obj.objgen if own is not None and obj.objgen != (0, 0) else None,
            path=path,
        )
    else:
        raise _UnclassifiedError


def _rect(value: object) -> tuple[float, float, float, float] | None:
    """Return a box as (left, bottom, right, top), or None when the value is absent.

    Raises _UnclassifiedError for a value that is not four sane numbers.
    """
    if value is None:
        return None
    if not isinstance(value, pikepdf.Array) or len(value) != _BOX_NUMBERS:
        raise _UnclassifiedError
    nums: list[float] = []
    for k in range(_BOX_NUMBERS):
        n = _number(value[k])
        if n is None:
            raise _UnclassifiedError
        nums.append(n)
    x0, y0, x1, y1 = nums
    return min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)


def _empty(r: tuple[float, float, float, float]) -> bool:
    return r[2] <= r[0] or r[3] <= r[1]


def _page_box(page: pikepdf.Page) -> tuple[float, float]:
    """Return (width_pt, height_pt) of the page box that pdfium uses.

    pdfium takes the MediaBox (US Letter when it is missing or empty) and
    the CropBox cut to it (the MediaBox when the CropBox is missing or
    empty). Both keys inherit from the page tree.
    """
    media = _rect(resolve_inherited(page, "/MediaBox"))
    if media is None or _empty(media):
        media = _DEFAULT_MEDIA_BOX
    crop = _rect(resolve_inherited(page, "/CropBox"))
    if crop is None or _empty(crop):
        box = media
    else:
        box = (
            max(crop[0], media[0]),
            max(crop[1], media[1]),
            min(crop[2], media[2]),
            min(crop[3], media[3]),
        )
    return max(0.0, box[2] - box[0]), max(0.0, box[3] - box[1])


def page_user_unit(page: pikepdf.Page) -> float:
    """Return the page ``/UserUnit``, or 1.0 when it is absent or not a positive finite number.

    The key is read from the page dictionary only: ISO 32000-1 Table 30
    does not make it inheritable. A reader treats a value that is not a
    positive number as the default, 1.0. pdfium ignores the key for every
    value (measured 2026-11-12, see the PageGeometry docstring).
    """
    n = _number(page.obj.get("/UserUnit"))
    if n is None or not math.isfinite(n) or n <= 0:
        return 1.0
    return n


def _annotation_appearances(page: pikepdf.Page) -> bool:
    """Return True when an /Annots entry of the page has an /AP entry.

    pdfium draws the appearance stream of an annotation, which the scan
    does not walk. An image that a page draws and that an appearance stream
    draws too is one object: a downsample of it changes the annotation.
    """
    annots = page.obj.get("/Annots")
    if not isinstance(annots, pikepdf.Array):
        return False
    for k in range(len(annots)):
        annot = annots[k]
        if isinstance(annot, pikepdf.Dictionary) and annot.get("/AP") is not None:
            return True
    return False


def scan_page_geometry(  # noqa: PLR0911 - one return per incomplete state
    page: pikepdf.Page,
    *,
    on_image: ImageCallback | None = None,
    stop_at_non_image_mark: bool = False,
    budgets: ScanBudgets | None = None,
) -> PageGeometry:
    """Walk one page's content stream and its Form XObjects, within budgets.

    ``stop_at_non_image_mark=True`` is the plan mode: the walk stops at the
    first visible mark that is not an image (text, a path paint, a shading)
    and sets ``stopped_at_mark``. The counts and ``unwalked_content`` are
    then partial. The full mode (the default) walks the whole page; the
    benchmark harness and the in-place path use it.

    ``on_image`` is called once for each placement, with the image stream
    (None for an inline image). The benchmark harness uses it to read
    stream sizes.

    This function does not raise for a malformed or hostile page. A page
    it cannot read, or one that exceeds ``budgets``, gives a geometry with
    no images and one of the incomplete flags set (see
    :class:`PageGeometry`).
    """
    limits = budgets if budgets is not None else ScanBudgets()
    try:
        width_pt, height_pt = _page_box(page)
        annotations = annotation_subtypes(page)
        resources = resolve_inherited(page, "/Resources")
        user_unit = page_user_unit(page)
        appearances = _annotation_appearances(page)
    except _UnclassifiedError as exc:
        return PageGeometry(
            width_pt=0.0, height_pt=0.0, unclassified=True, unclassified_cause=exc.cause
        )
    except _PARSE_ERRORS:
        return PageGeometry(width_pt=0.0, height_pt=0.0, parse_failed=True)
    base = PageGeometry(
        width_pt=width_pt,
        height_pt=height_pt,
        annotation_subtypes=annotations,
        unwalked_content=("annotation-appearance",) if appearances else (),
        user_unit=user_unit,
    )
    if "/Contents" not in page.obj:
        return base
    # A private scratch Pdf holds the decoded bytes for the parser. qpdf
    # logs a syntax error it recovers from as a warning on that Pdf; the
    # rest of the stream is then lost, so a warning makes the scan fail.
    with pikepdf.new() as scratch:
        state = _Walk(
            budgets=limits,
            scratch=scratch,
            stop_at_mark=stop_at_non_image_mark,
            on_image=on_image,
            page_resources=resources,
            unwalked=set(base.unwalked_content),
        )
        stopped = False
        try:
            page_ops = _parse(state, state.contents_bytes(page))
            _walk_ops(state, page_ops, resources, _GState(ctm=_IDENTITY), 0)
        except _StopAtMarkError:
            stopped = True
        except _BudgetExceededError:
            return _incomplete(base, state, budget_exceeded=True)
        except _UnsupportedStreamError:
            return _incomplete(base, state, unsupported_stream=True)
        except _UnclassifiedError as exc:
            return _incomplete(base, state, unclassified=True, cause=exc.cause)
        except _PARSE_ERRORS:
            return _incomplete(base, state, parse_failed=True)
        if scratch.get_warnings():
            return _incomplete(base, state, parse_failed=True)
    return replace(
        base,
        images=tuple(state.images),
        visible_text_ops=state.visible_text_ops,
        path_paint_ops=state.path_paint_ops,
        shading_ops=state.shading_ops,
        soft_mask_ops=state.soft_mask_ops,
        depth_limit_hit=state.depth_limit_hit,
        stopped_at_mark=stopped,
        unwalked_content=_ordered_causes(state.unwalked),
    )


def _ordered_causes(found: set[str]) -> tuple[str, ...]:
    return tuple(cause for cause in UNWALKED_CAUSES if cause in found)


def _incomplete(
    base: PageGeometry,
    state: _Walk,
    *,
    parse_failed: bool = False,
    budget_exceeded: bool = False,
    unsupported_stream: bool = False,
    unclassified: bool = False,
    cause: str = "",
) -> PageGeometry:
    return replace(
        base,
        parse_failed=parse_failed,
        budget_exceeded=budget_exceeded,
        unsupported_stream=unsupported_stream,
        unclassified=unclassified,
        unclassified_cause=cause if unclassified else "",
        unwalked_content=_ordered_causes(state.unwalked),
    )
