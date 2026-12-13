"""Add an invisible OCR text layer to a PDF page.

The text is painted with rendering mode 3 (invisible): it is searchable and
selectable, and it has no visual effect.

The font is a Type 0 font with the ``/Identity-H`` encoding. Its descendant
is a CIDFontType2 font, and its font program is the TrueType of
:mod:`hankpdf.engine.glyphless_font`. Each text string holds 16-bit codes.

One font per document. The code of a character of the Basic Multilingual
Plane (BMP) is its UTF-16 code unit, so the ``/ToUnicode`` CMap of this
font is one fixed identity map (:data:`IDENTITY_TO_UNICODE`), the same
bytes on every page of every document. Assembly
(:mod:`hankpdf.engine.assembly`) gives every page of the output the same
font object: the font program, the descriptor, the CMap and the
``/CIDToGIDMap`` are in the output once.

The identity map leaves out the surrogate codes (U+D800 to U+DFFF), and a
character outside the BMP is not two codes of that font. Measured
2026-11-12: with surrogate codes mapped to themselves, pdf.js 6.5.438 gave
a wrong character for each pair (it joins each surrogate destination with
the next two bytes of the same destination). Without them, macOS Quartz
(PDFKit) gave nothing for the pair. So a page with a character outside the
BMP also gets a small font of its own for those characters only: its codes
are given one per distinct character, from 1, in code-point order, and its
CMap maps each code to the UTF-16BE pair of its character. The three
readers give every character back with both fonts (see
``tests/unit/engine/test_text_layer_unicode.py``). One such font holds
65,535 codes; a page with more distinct characters outside the BMP gets a
second one, and so on. All fonts share one font program and one descriptor.

The ``/CIDToGIDMap`` is a stream that maps every code to glyph 1, the one
glyph with an outline. ``/CIDToGIDMap /Identity`` would map code N to glyph
N, which the font does not have: pdfium then measures the character as
empty, and drops a word of one character (measured, see
:mod:`hankpdf.engine.glyphless_font`).

The characters of each word are written in visual order
(:func:`hankpdf.engine.bidi_visual.visual_order`): a reader reverses a
right-to-left run, so a Hebrew or Arabic word comes back in logical order.

The advance of every glyph is half of the font size (``/DW 500``). The text
matrix stretches each word to the width of its box.

Coordinates: OCR word boxes are in *raster pixels* (top-left origin, Y
down) of the page as pdfium shows it (the visible box, ``/Rotate``
applied). The text matrix maps them to the page user space through
``page_matrix`` (:func:`hankpdf.engine.assembly.recompose_matrix`); for a
rebuilt page that matrix is the identity.

Source of word boxes:

- :func:`hankpdf.engine.ocr.tesseract_word_boxes`: OCR of the raster by
  Tesseract. Used for true scans (no upstream text layer).
- :func:`extract_native_word_boxes` (this module): the text and boxes of
  the existing text layer of the input page, read by pdfium. Faithful and
  free of Tesseract for an input that already has a searchable text layer.
"""

from __future__ import annotations

import ctypes
import io
import unicodedata
import zlib
from collections.abc import Callable, Iterable, Sequence
from typing import Any, Final

import pikepdf
import pypdfium2.raw as pdfium_c

from hankpdf.engine._pdfium import open_document
from hankpdf.engine._save import save_pdf
from hankpdf.engine.bidi_visual import visual_order
from hankpdf.engine.glyphless_font import (
    ADVANCE_WIDTH,
    ASCENT,
    DESCENT,
    DESCRIPTOR_DESCENT,
    FONT_NAME,
    GLYPHLESS_TRUETYPE,
    TEXT_GLYPH,
    UNITS_PER_EM,
)
from hankpdf.engine.ocr import WordBox

#: The resource name of the shared text-layer font on a rebuilt page. A
#: rebuilt page with characters outside the BMP also gets
#: ``/F-HankPDF-Invisible-2`` and so on. (A kept page gets names that its
#: resources do not use yet: :mod:`hankpdf.engine.text_overlay`.)
FONT_RESOURCE_NAME: Final = "/F-HankPDF-Invisible"

#: The codes of one font for characters outside the BMP: 2-byte codes, and
#: code 0 is ``.notdef``. This is the limit of the 2-byte ``/Identity-H``
#: encoding, not a choice.
CODES_PER_FONT: Final = 0xFFFF

#: A text-layer matrix: (a, b, c, d, e, f), as for the ``cm`` operator.
Matrix = tuple[float, float, float, float, float, float]
IDENTITY_MATRIX: Final[Matrix] = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)

# A bfchar or bfrange block of a CMap holds at most 100 entries (Adobe
# technical note 5014, "beginbfchar": "No more than 100 mappings may appear
# in a block").
_BFCHAR_BLOCK: Final = 100

# The advance of one glyph as a share of the font size.
_ADVANCE_EM: Final = ADVANCE_WIDTH / UNITS_PER_EM

_LAST_BMP: Final = 0xFFFF
_SURROGATE_FIRST: Final = 0xD800
_SURROGATE_LAST: Final = 0xDFFF
_REPLACEMENT: Final = 0xFFFD

# pdfium's per-glyph style probes are a best-effort fidelity nicety, never a
# correctness requirement: any glyph the font/matrix APIs can't describe (and
# any older pdfium build missing a symbol) must degrade to ``None``, not raise
# and abort extraction. These are the failures we tolerate per probe.
_STYLE_PROBE_ERRORS = (ctypes.ArgumentError, AttributeError, OSError, ValueError, TypeError)


def _cmap_text(ranges: Sequence[str], singles: Sequence[str]) -> bytes:
    """Return a ToUnicode CMap with these bfrange and bfchar lines, 100 to a block."""
    lines = [
        "/CIDInit /ProcSet findresource begin",
        "12 dict begin",
        "begincmap",
        "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def",
        "/CMapName /Adobe-Identity-UCS def",
        "/CMapType 2 def",
        "1 begincodespacerange",
        "<0000> <FFFF>",
        "endcodespacerange",
    ]
    for entries, kind in ((ranges, "bfrange"), (singles, "bfchar")):
        for start in range(0, len(entries), _BFCHAR_BLOCK):
            block = entries[start : start + _BFCHAR_BLOCK]
            lines.append(f"{len(block)} begin{kind}")
            lines.extend(block)
            lines.append(f"end{kind}")
    lines.extend(("endcmap", "CMapName currentdict /CMap defineresource pop", "end", "end"))
    return ("\n".join(lines) + "\n").encode("ascii")


def build_identity_to_unicode_cmap() -> bytes:
    """Return the ToUnicode CMap of the shared font: code N is U+N, for every BMP code point.

    A bfrange line keeps the first byte of its codes (Adobe technical note
    5014), so the map is 248 lines of 256 codes each: the 256 blocks less
    the 8 blocks of surrogate codes (module docstring). Measured: 5,591
    bytes, 1,668 bytes with Flate.
    """
    ranges = [
        f"<{hi:02X}00> <{hi:02X}FF> <{hi:02X}00>"
        for hi in range(256)
        if not _SURROGATE_FIRST >> 8 <= hi <= _SURROGATE_LAST >> 8
    ]
    return _cmap_text(ranges, ())


#: The ToUnicode CMap of the shared font (:func:`build_identity_to_unicode_cmap`).
IDENTITY_TO_UNICODE: Final = build_identity_to_unicode_cmap()

#: The ``/CIDToGIDMap`` of the shared font: code 0 to glyph 0 (``.notdef``),
#: every other code to the text glyph. 131,072 bytes; 151 bytes with Flate.
SHARED_CID_TO_GID: Final = b"\0\0" + TEXT_GLYPH.to_bytes(2, "big") * _LAST_BMP


def _is_wide(word: str) -> bool:
    """Return True when ``word`` has a character outside the BMP."""
    return any(ord(c) > _LAST_BMP for c in word)


class _CodeMap:
    """The codes of the text layer of one page.

    Font 0 is the shared font: the code of a BMP character is its code
    point. Fonts 1, 2, ... are the fonts of the page for the words with a
    character outside the BMP ("wide" words): one code per distinct
    character of those words. A wide word is all in the wide fonts, its
    BMP characters too: a font change inside a word made pdfium split the
    word on a rotated page (measured 2026-11-12: ``x😀y`` came back as
    three words at /Rotate 90 and 270).
    """

    def __init__(self) -> None:
        self._codes: dict[str, tuple[int, int]] = {}
        # One list per wide font: its characters in code order (code =
        # index + 1). Font index k + 1 is self.fonts[k].
        self.fonts: list[list[str]] = []

    def assign(self, words: Iterable[str]) -> None:
        """Give each new character of the wide words a code, in code-point order."""
        chars = {c for word in words if _is_wide(word) for c in word}
        for char in sorted(chars - self._codes.keys()):
            if not self.fonts or len(self.fonts[-1]) >= CODES_PER_FONT:
                self.fonts.append([])
            self.fonts[-1].append(char)
            self._codes[char] = (len(self.fonts), len(self.fonts[-1]))

    @property
    def font_count(self) -> int:
        """Return the number of fonts that the codes use: the shared font and the others."""
        return 1 + len(self.fonts)

    def word_codes(self, word: str) -> list[tuple[int, int]]:
        """Return (font index, code) of each character of ``word``, which :meth:`assign` has seen.

        A lone surrogate (a broken source text layer can hold one) is not a
        character: in the shared font it is U+FFFD, and the CMap of a wide
        font maps it to U+FFFD.
        """
        if _is_wide(word):
            return [self._codes[c] for c in word]
        return [
            (0, _REPLACEMENT if _SURROGATE_FIRST <= ord(c) <= _SURROGATE_LAST else ord(c))
            for c in word
        ]


def _literal(codes: Sequence[int]) -> bytes:
    """Return a PDF literal string of 2-byte codes, with the bytes that need it escaped.

    A raw CR or LF byte in a literal string reads as LF, so both are escaped.
    """
    raw = b"".join(code.to_bytes(2, "big") for code in codes)
    for byte, escaped in ((b"\\", b"\\\\"), (b"(", b"\\("), (b")", b"\\)")):
        raw = raw.replace(byte, escaped)
    return b"(" + raw.replace(b"\r", b"\\r").replace(b"\n", b"\\n") + b")"


def _word_runs(visual: str, codes: _CodeMap) -> list[tuple[int, bytes]]:
    """Return one word (in visual order) as runs of (font index, literal string of codes)."""
    runs: list[tuple[int, list[int]]] = []
    for font_index, code in codes.word_codes(visual):
        if not runs or runs[-1][0] != font_index:
            runs.append((font_index, []))
        runs[-1][1].append(code)
    return [(font_index, _literal(run)) for font_index, run in runs]


def _num(value: float, places: int) -> str:
    """Return ``value`` with at most ``places`` decimals, no trailing zeros, never ``-0``."""
    text = f"{value:.{places}f}".rstrip("0").rstrip(".")
    return "0" if text in {"", "-0"} else text


def _multiply(m: Matrix, n: Matrix) -> Matrix:
    """Return the matrix product ``m x n`` (``m`` applies first), as PDF writes it."""
    a, b, c, d, e, f = m
    p, q, r, s, t, u = n
    return (
        a * p + b * r,
        a * q + b * s,
        c * p + d * r,
        c * q + d * s,
        e * p + f * r + t,
        e * q + f * s + u,
    )


def layout_words(word_boxes: Sequence[WordBox]) -> tuple[list[tuple[WordBox, str]], _CodeMap]:
    """Return the words that the layer writes (each with its visual order) and their codes."""
    words = [
        (box, visual_order(box.text))
        for box in word_boxes
        if box.text.strip() and box.width > 0 and box.height > 0
    ]
    codes = _CodeMap()
    codes.assign(visual for _, visual in words)
    return words, codes


def build_text_ops(
    words: Sequence[tuple[WordBox, str]],
    codes: _CodeMap,
    *,
    font_name: Callable[[int], str],
    raster_width_px: int,
    raster_height_px: int,
    page_width_pt: float,
    page_height_pt: float,
    page_matrix: Matrix = IDENTITY_MATRIX,
) -> bytes:
    """Return a content stream that paints the words as invisible text.

    The stream holds only ``q``, ``BT``, ``3 Tr``, ``Tf``, ``Tm``, ``Tj``,
    ``ET`` and ``Q``: it sets no other state and leaves none. The words are
    placed in the shown page (``page_width_pt`` x ``page_height_pt``,
    origin at the bottom left); ``page_matrix`` maps that space into the
    page user space. ``font_name`` gives the resource name of font index k
    of ``codes``.
    """
    if not words:
        return b""
    sx = page_width_pt / raster_width_px  # px -> pt for X
    sy = page_height_pt / raster_height_px  # px -> pt for Y (absolute value)
    parts: list[bytes] = [b"q", b"BT", b"3 Tr"]  # rendering mode 3: invisible
    for box, visual in words:
        # The baseline is the bottom of the word box. Raster y = 0 is the
        # top of the shown page; PDF y = page_height_pt is.
        x_pt = box.x * sx
        y_pt = page_height_pt - (box.y + box.height) * sy
        # The font size makes the glyph box (baseline to one em) the height
        # of the word box.
        font_size_pt = box.height * sy
        # A horizontal scale in the text matrix stretches the advances so
        # that the word covers the width of its box. Each character is one
        # code, and each code advances _ADVANCE_EM of the font size.
        approx_text_width_pt = max(_ADVANCE_EM * len(visual) * font_size_pt, 1e-3)
        hscale = box.width * sx / approx_text_width_pt
        tm = _multiply((hscale, 0.0, 0.0, 1.0, x_pt, y_pt), page_matrix)
        runs = _word_runs(visual, codes)
        size = _num(font_size_pt, 3)
        parts.append(f"{font_name(runs[0][0])} {size} Tf".encode("ascii"))
        parts.append(
            (
                " ".join(_num(v, 5) for v in tm[:4])
                + " "
                + " ".join(_num(v, 3) for v in tm[4:])
                + " Tm"
            ).encode("ascii")
        )
        for k, (font_index, literal) in enumerate(runs):
            if k:
                # The word continues in another font of the page.
                parts.append(f"{font_name(font_index)} {size} Tf".encode("ascii"))
            parts.append(literal + b" Tj")
    parts.extend((b"ET", b"Q"))
    return b"\n".join(parts) + b"\n"


def _utf16(char: str) -> int:
    """Return the UTF-16BE form of one character as an integer (2 or 4 bytes).

    A character outside the BMP gives a surrogate pair. A lone surrogate (a
    broken source text layer can hold one) is not a character and has no
    UTF-16 form: it maps to U+FFFD.
    """
    if unicodedata.category(char) == "Cs":
        char = "\ufffd"
    return int.from_bytes(char.encode("utf-16-be"), "big")


def _cmap_entries(chars: Sequence[str]) -> tuple[list[str], list[str]]:
    """Return the (bfrange, bfchar) lines that map code ``k + 1`` to ``chars[k]``.

    A run of codes whose characters are consecutive BMP code points is one
    bfrange line. A range keeps the first byte of its codes, and the last
    byte of its destination does not pass 0xFF (Adobe technical note 5014).
    """
    ranges: list[str] = []
    singles: list[str] = []
    k = 0
    while k < len(chars):
        code, dest = k + 1, _utf16(chars[k])
        end = k
        while (
            end + 1 < len(chars)
            and dest <= _LAST_BMP
            and _utf16(chars[end + 1]) == dest + (end + 1 - k)
            and (code + end + 1 - k) >> 8 == code >> 8
            and (dest & 0xFF) + (end + 1 - k) <= 0xFF  # noqa: PLR2004 - one byte
        ):
            end += 1
        hex_dest = f"{dest:08X}" if dest > _LAST_BMP else f"{dest:04X}"
        if end > k:
            ranges.append(f"<{code:04X}> <{end + 1:04X}> <{hex_dest}>")
        else:
            singles.append(f"<{code:04X}> <{hex_dest}>")
        k = end + 1
    return ranges, singles


def build_to_unicode_cmap(chars: Sequence[str]) -> bytes:
    """Return a ToUnicode CMap that maps code ``k + 1`` to ``chars[k]``."""
    return _cmap_text(*_cmap_entries(chars))


def flate_stream(pdf: pikepdf.Pdf, data: bytes, **keys: object) -> pikepdf.Stream:
    """Return a new stream of ``data`` with Flate (level 9).

    The save compresses a new stream only when no stream of the document
    stops it (:func:`hankpdf.engine._save.save_pdf`), so the text-layer
    streams are compressed here.
    """
    stream: pikepdf.Stream = pdf.make_stream(
        zlib.compress(data, 9), Filter=pikepdf.Name.FlateDecode, **keys
    )
    return stream


def _descriptor_dict(font_file: pikepdf.Object) -> pikepdf.Dictionary:
    return pikepdf.Dictionary(
        Type=pikepdf.Name.FontDescriptor,
        FontName=pikepdf.Name("/" + FONT_NAME),
        Flags=4,  # symbolic: the glyphs are not the standard Latin set
        FontBBox=pikepdf.Array([0, DESCENT, ADVANCE_WIDTH, ASCENT]),
        ItalicAngle=0,
        Ascent=ASCENT,
        Descent=DESCRIPTOR_DESCENT,
        CapHeight=700,
        StemV=80,
        FontFile2=font_file,
    )


def _type0_font(
    pdf: pikepdf.Pdf, descriptor: pikepdf.Object, cid_to_gid: bytes, to_unicode: bytes
) -> pikepdf.Object:
    base_font = pikepdf.Name("/" + FONT_NAME)
    cid_font = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Font,
            Subtype=pikepdf.Name.CIDFontType2,
            BaseFont=base_font,
            CIDSystemInfo=pikepdf.Dictionary(
                Registry=pikepdf.String("Adobe"),
                Ordering=pikepdf.String("Identity"),
                Supplement=0,
            ),
            FontDescriptor=descriptor,
            DW=ADVANCE_WIDTH,
            CIDToGIDMap=flate_stream(pdf, cid_to_gid),
        )
    )
    return pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Font,
            Subtype=pikepdf.Name.Type0,
            BaseFont=base_font,
            Encoding=pikepdf.Name("/Identity-H"),
            DescendantFonts=pikepdf.Array([cid_font]),
            ToUnicode=flate_stream(pdf, to_unicode),
        )
    )


class TextLayerFonts:
    """The text-layer font objects of one PDF, each made once, when first needed.

    One font program, one descriptor and one shared font (the BMP font) per
    PDF. Each call of :meth:`wide_font` makes a new font for characters
    outside the BMP, with the same descriptor.
    """

    def __init__(self, pdf: pikepdf.Pdf) -> None:
        self._pdf = pdf
        self._descriptor: pikepdf.Object | None = None
        self._shared: pikepdf.Object | None = None

    def descriptor(self) -> pikepdf.Object:
        """Return the font descriptor (with the font program) of this PDF."""
        if self._descriptor is None:
            font_file = flate_stream(self._pdf, GLYPHLESS_TRUETYPE, Length1=len(GLYPHLESS_TRUETYPE))
            self._descriptor = self._pdf.make_indirect(_descriptor_dict(font_file))
        return self._descriptor

    def shared_font(self) -> pikepdf.Object:
        """Return the shared font of this PDF: code N is the BMP character U+N."""
        if self._shared is None:
            self._shared = _type0_font(
                self._pdf, self.descriptor(), SHARED_CID_TO_GID, IDENTITY_TO_UNICODE
            )
        return self._shared

    def wide_font(self, chars: Sequence[str]) -> pikepdf.Object:
        """Return a new font whose code ``k + 1`` is ``chars[k]`` (characters outside the BMP)."""
        cid_to_gid = b"\0\0" + TEXT_GLYPH.to_bytes(2, "big") * len(chars)
        return _type0_font(self._pdf, self.descriptor(), cid_to_gid, build_to_unicode_cmap(chars))

    def fonts_for(self, codes: _CodeMap) -> list[pikepdf.Object]:
        """Return the font objects of ``codes``, by font index."""
        return [self.shared_font(), *(self.wide_font(chars) for chars in codes.fonts)]


def _font_resource_name(font_index: int) -> str:
    """Return the resource name of text-layer font ``font_index`` (0-based) on a rebuilt page."""
    return FONT_RESOURCE_NAME if font_index == 0 else f"{FONT_RESOURCE_NAME}-{font_index + 1}"


# -- Structural identification of our fonts (assembly shares them) ----------

# A stream of the text-layer font is read only when its encoded data is at
# most this many bytes. The largest one is SHARED_CID_TO_GID (131,072 bytes
# raw); a stream that holds more is not ours.
_OWN_STREAM_MAX_RAW: Final = 2 * len(SHARED_CID_TO_GID)


def _own_data(obj: object) -> bytes | None:
    """Return the data of ``obj`` when it is a stream of at most the bound; None otherwise."""
    if not isinstance(obj, pikepdf.Stream):
        return None
    try:
        if len(obj.read_raw_bytes()) > _OWN_STREAM_MAX_RAW:
            return None
        return bytes(obj.read_bytes())
    except (pikepdf.PdfError, ValueError):
        return None


def _keys(obj: pikepdf.Object) -> set[str]:
    return {str(k) for k in obj.keys()}  # noqa: SIM118 - a pikepdf dictionary


def is_text_layer_descriptor(obj: object) -> bool:
    """Return True when ``obj`` is exactly the descriptor that this module writes."""
    if not isinstance(obj, pikepdf.Dictionary) or isinstance(obj, pikepdf.Stream):
        return False
    want = _descriptor_dict(pikepdf.Name.Null)
    if _keys(obj) != _keys(want):
        return False
    for key in want.keys():  # noqa: SIM118 - a pikepdf dictionary
        if key != "/FontFile2" and repr(obj[key]) != repr(want[key]):
            return False
    font_file = obj.get("/FontFile2")
    return (
        isinstance(font_file, pikepdf.Stream)
        and font_file.get("/Length1") == len(GLYPHLESS_TRUETYPE)
        and _own_data(font_file) == GLYPHLESS_TRUETYPE
    )


def _cid_font_ok(obj: object, cid_to_gid: Callable[[bytes], bool]) -> bool:
    if not isinstance(obj, pikepdf.Dictionary) or isinstance(obj, pikepdf.Stream):
        return False
    expected = {
        "/Type",
        "/Subtype",
        "/BaseFont",
        "/CIDSystemInfo",
        "/FontDescriptor",
        "/DW",
        "/CIDToGIDMap",
    }
    if _keys(obj) != expected:
        return False
    info = obj.get("/CIDSystemInfo")
    if not (
        obj.get("/Type") == pikepdf.Name.Font
        and obj.get("/Subtype") == pikepdf.Name.CIDFontType2
        and obj.get("/BaseFont") == pikepdf.Name("/" + FONT_NAME)
        and obj.get("/DW") == ADVANCE_WIDTH
        and isinstance(info, pikepdf.Dictionary)
        and _keys(info) == {"/Registry", "/Ordering", "/Supplement"}
        and str(info.get("/Registry")) == "Adobe"
        and str(info.get("/Ordering")) == "Identity"
        and info.get("/Supplement") == 0
        and is_text_layer_descriptor(obj.get("/FontDescriptor"))
    ):
        return False
    data = _own_data(obj.get("/CIDToGIDMap"))
    return data is not None and cid_to_gid(data)


def _type0_ok(obj: object) -> pikepdf.Object | None:
    """Return the CID font of ``obj`` when ``obj`` has the Type 0 shape that this module writes."""
    if not isinstance(obj, pikepdf.Dictionary) or isinstance(obj, pikepdf.Stream):
        return None
    if _keys(obj) != {
        "/Type",
        "/Subtype",
        "/BaseFont",
        "/Encoding",
        "/DescendantFonts",
        "/ToUnicode",
    }:
        return None
    descendants = obj.get("/DescendantFonts")
    if not (
        obj.get("/Type") == pikepdf.Name.Font
        and obj.get("/Subtype") == pikepdf.Name.Type0
        and obj.get("/BaseFont") == pikepdf.Name("/" + FONT_NAME)
        and obj.get("/Encoding") == pikepdf.Name("/Identity-H")
        and isinstance(descendants, pikepdf.Array)
        and len(descendants) == 1
    ):
        return None
    cid: pikepdf.Object = descendants[0]
    return cid


def is_shared_text_font(obj: object) -> bool:
    """Return True when ``obj`` is exactly the shared font that this module writes.

    The check reads every key and every stream of the font (the font
    program, the CMap, the ``/CIDToGIDMap``), never a name: a hostile input
    can use our names, not our bytes and our structure together, and such
    a font draws the same as ours.
    """
    cid = _type0_ok(obj)
    if cid is None or not isinstance(obj, pikepdf.Dictionary):
        return False
    return _own_data(obj.get("/ToUnicode")) == IDENTITY_TO_UNICODE and _cid_font_ok(
        cid, lambda data: data == SHARED_CID_TO_GID
    )


def wide_text_font_cid(obj: object) -> pikepdf.Object | None:
    """Return the CID font of ``obj`` when ``obj`` is a font of this module for wide characters.

    Its ``/CIDToGIDMap`` maps code 0 to glyph 0 and each other code to the
    text glyph; its CMap is a stream (each code has its own character).
    """
    cid = _type0_ok(obj)
    if cid is None or not isinstance(obj, pikepdf.Dictionary):
        return None
    glyph = TEXT_GLYPH.to_bytes(2, "big")

    def ok(data: bytes) -> bool:
        return (
            len(data) >= 4  # noqa: PLR2004 - code 0 and at least one code
            and len(data) % 2 == 0
            and data[:2] == b"\0\0"
            and data[2:] == glyph * (len(data) // 2 - 1)
        )

    if not isinstance(obj.get("/ToUnicode"), pikepdf.Stream):
        return None
    return cid if _cid_font_ok(cid, ok) else None


def add_text_layer(
    pdf_bytes: bytes,
    *,
    page_index: int,
    word_boxes: Sequence[WordBox],
    raster_width_px: int,
    raster_height_px: int,
    page_width_pt: float,
    page_height_pt: float,
) -> bytes:
    """Return a new PDF bytestream with an invisible OCR layer on ``page_index``.

    The page is a composed page (:mod:`hankpdf.engine.compose`): its
    resources and its content are ours. The layer is added after the
    composed content.
    """
    with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
        page = pdf.pages[page_index]
        words, codes = layout_words(word_boxes)
        ops = build_text_ops(
            words,
            codes,
            font_name=_font_resource_name,
            raster_width_px=raster_width_px,
            raster_height_px=raster_height_px,
            page_width_pt=page_width_pt,
            page_height_pt=page_height_pt,
        )
        if ops:
            # Ensure /Resources and its /Font dictionary exist; add the fonts.
            if "/Resources" not in page:
                page.Resources = pikepdf.Dictionary()
            if "/Font" not in page.Resources:
                page.Resources.Font = pikepdf.Dictionary()
            for font_index, font in enumerate(TextLayerFonts(pdf).fonts_for(codes)):
                page.Resources.Font[_font_resource_name(font_index)] = font
            new_stream = pdf.make_stream(ops)
            # Content can be absent (blank page), a single stream, or an
            # array of streams. Normalize to an array.
            existing = page.obj.get("/Contents")
            if existing is None:
                page.Contents = new_stream
            elif isinstance(existing, pikepdf.Array):
                existing.append(new_stream)
            else:
                page.Contents = pikepdf.Array([existing, new_stream])

        return save_pdf(pdf)


# Tuning constants for is_native_text_decent. Centralized so they're greppable
# and so adjustments can be made without scattering magic numbers.
_NATIVE_DECENCY_SPARSE_THRESHOLD = (
    30  # below this many chars, treat the page as too sparse to judge
)
# At least half of the characters are letters, numbers, marks or whitespace
# (Unicode categories L, N, M, Z). Digits count: the shortest legitimate text
# layer is a page of lab values, which is mostly digits. Measured 2026-11-12:
# the reviewer's lab table (17 rows, twice) has 0.37 letters or spaces and
# 0.96 with the digits. The 275 pages with a text layer of the 7 public
# corpus files: min 0.506, p5 0.817, median 0.95 (the old letters-only rule
# failed 3 of them, ntrs-19930086910 pages 24, 28 and 32; this rule fails none).
_NATIVE_DECENCY_MIN_TEXT_RATIO = 0.5
_NATIVE_DECENCY_MIN_AVG_WORD_LEN = 2.0
_NATIVE_DECENCY_MAX_AVG_WORD_LEN = 12.0
_NATIVE_DECENCY_MAX_SINGLE_CHAR_RATIO = 0.4  # ">40% single-char words" = "S c a l i n g" pattern

# Scripts written without spaces between words: one "word" of such a script
# is a whole phrase, so the word-length checks do not apply to it. Matched by
# the first word of the Unicode character name.
_UNSPACED_SCRIPT_NAMES: Final = frozenset(
    {"CJK", "HIRAGANA", "KATAKANA", "THAI", "LAO", "KHMER", "MYANMAR", "TIBETAN"}
)


def _is_text_char(char: str) -> bool:
    """Return True for a letter, a number, a mark or a space separator."""
    return char.isspace() or unicodedata.category(char)[0] in "LNM"


def _in_unspaced_script(word: str) -> bool:
    """Return True when ``word`` has a character of a script without word spaces."""
    return any(unicodedata.name(c, "").split(" ", 1)[0] in _UNSPACED_SCRIPT_NAMES for c in word)


def is_native_text_decent(boxes: Sequence[WordBox]) -> bool:
    """Heuristic: is a native text layer reasonable enough to keep?

    Returns ``True`` for text that looks like real words; ``False`` for
    OCR-garbage signatures. Used only with ``--ocr``: it decides whether the
    existing text stays or a fresh Tesseract pass replaces it. Without
    ``--ocr`` the existing layer is always copied.

    Rejects:
      - Mostly symbol noise: fewer than half of the characters are letters,
        numbers, marks or whitespace. For example a corrupted text layer
        where most characters are ``?`` or U+FFFD replacement markers.
        Digits count as text, so a page of lab values or a table of amounts
        passes.
      - Average length of the alphabetic words outside 2-12 characters:
        gibberish OCR often produces single-char tokens or long runs of
        garbage. Words of a script without word spaces (Chinese, Japanese,
        Thai, and others) are not counted.
      - High single-char-word ratio (>40%): the "S c a l i n g" pattern
        you get when an OCR engine treats every glyph as its own word
        because it couldn't infer word boundaries.

    A layer with no alphabetic word (only numbers, or only an unspaced
    script) that passes the first check is decent. Sparse pages (covers,
    dividers) with very little text pass: light text density alone is not a
    quality signal. Below 30 chars we return ``True`` rather than forcing a
    Tesseract pass on a near-blank page.
    """
    if not boxes:
        return False
    full_text = " ".join(b.text for b in boxes)
    if len(full_text) < _NATIVE_DECENCY_SPARSE_THRESHOLD:
        return True  # too sparse to judge; keep what's there
    text_chars = sum(1 for c in full_text if _is_text_char(c))
    if text_chars / len(full_text) < _NATIVE_DECENCY_MIN_TEXT_RATIO:
        return False
    words = [w for w in full_text.split() if w.isalpha() and not _in_unspaced_script(w)]
    if not words:
        return True
    avg_len = sum(len(w) for w in words) / len(words)
    if avg_len < _NATIVE_DECENCY_MIN_AVG_WORD_LEN or avg_len > _NATIVE_DECENCY_MAX_AVG_WORD_LEN:
        return False
    single_char_ratio = sum(1 for w in words if len(w) == 1) / len(words)
    return single_char_ratio <= _NATIVE_DECENCY_MAX_SINGLE_CHAR_RATIO


def extract_native_word_boxes(
    pdf_bytes: bytes,
    *,
    page_index: int,
    raster_width_px: int,
    raster_height_px: int,
    password: str | None = None,
) -> list[WordBox]:
    """Read text + bounding boxes from an input page's existing text layer.

    Walks pdfium's per-character API and groups consecutive non-whitespace
    chars into word-level :class:`WordBox` records. Coordinates are
    converted from PDF points (bottom-left origin) to raster pixels
    (top-left origin) so the result is drop-in compatible with
    :func:`add_text_layer`.

    A new word starts on:
      - whitespace (the whitespace itself is not emitted)
      - a Y-baseline jump greater than half the current word's height
        (line break)
      - a horizontal gap to the next char larger than ``GAP_FACTOR x
        the current word's height`` (column / wide-spacing break)

    Returns an empty list when the page has no text layer (true scan).
    Callers should fall back to :func:`tesseract_word_boxes` in that
    case. Confidence is set to ``100.0`` — native extraction is faithful
    by construction (no recognition step).
    """
    # open_document releases pdf_bytes on exit (see hankpdf.engine._pdfium).
    with open_document(pdf_bytes, password=password) as pdf:
        page = pdf[page_index]
        page_width_pt, page_height_pt = page.get_size()
        if page_width_pt <= 0 or page_height_pt <= 0:
            return []
        tp = page.get_textpage()
        try:
            return _walk_chars_into_words(
                tp,
                raster_width_px=raster_width_px,
                raster_height_px=raster_height_px,
                page_width_pt=page_width_pt,
                page_height_pt=page_height_pt,
            )
        finally:
            tp.close()


def _native_char_style(
    tp_raw: object,
    index: int,
    *,
    page_height_pt: float,
    sy: float,
) -> dict[str, Any]:
    """Probe one glyph's font/size/weight/colour/baseline via pdfium's raw API.

    Returns the optional style fields of :class:`WordBox` as a kwargs dict.
    Best-effort by contract: each probe is guarded independently so a single
    unsupported field degrades to ``None`` without losing the others, and no
    probe ever raises out of here (style is fidelity, never correctness).

    ``baseline_y`` is derived from the text matrix: the text-space origin maps
    to the matrix translation ``(e, f)`` in page points, which is the glyph's
    baseline. We convert that to raster pixels (top-left origin) so it shares the
    coordinate frame of :class:`WordBox`'s ``x``/``y``.
    """
    flags = ctypes.c_int(0)
    name: str | None = None
    try:
        needed = pdfium_c.FPDFText_GetFontInfo(tp_raw, index, None, 0, ctypes.byref(flags))
        if needed and needed > 1:
            buf = ctypes.create_string_buffer(needed)
            pdfium_c.FPDFText_GetFontInfo(tp_raw, index, buf, needed, ctypes.byref(flags))
            # pdfium NUL-terminates; `needed` counts the terminator.
            name = buf.raw[: needed - 1].decode("utf-8", "replace") or None
    except _STYLE_PROBE_ERRORS:
        name = None

    try:
        size = float(pdfium_c.FPDFText_GetFontSize(tp_raw, index))
        size_pt: float | None = size if size > 0 else None
    except _STYLE_PROBE_ERRORS:
        size_pt = None

    try:
        weight = int(pdfium_c.FPDFText_GetFontWeight(tp_raw, index))
        weight_val: int | None = weight if weight > 0 else None
    except _STYLE_PROBE_ERRORS:
        weight_val = None

    color: tuple[int, int, int] | None = None
    try:
        r = ctypes.c_uint()
        g = ctypes.c_uint()
        b = ctypes.c_uint()
        a = ctypes.c_uint()
        if pdfium_c.FPDFText_GetFillColor(
            tp_raw, index, ctypes.byref(r), ctypes.byref(g), ctypes.byref(b), ctypes.byref(a)
        ):
            color = (int(r.value), int(g.value), int(b.value))
    except _STYLE_PROBE_ERRORS:
        color = None

    baseline_y: float | None = None
    try:
        matrix = pdfium_c.FS_MATRIX()
        if pdfium_c.FPDFText_GetMatrix(tp_raw, index, ctypes.byref(matrix)):
            baseline_y = (page_height_pt - matrix.f) * sy
    except _STYLE_PROBE_ERRORS:
        baseline_y = None

    return {
        "font_name": name,
        "font_flags": flags.value or None,
        "font_size_pt": size_pt,
        "font_weight": weight_val,
        "color": color,
        "baseline_y": baseline_y,
    }


def _emit_word(
    boxes: list[WordBox],
    text: str,
    style: dict[str, Any],
    *,
    left: float,
    bottom: float,
    right: float,
    top: float,
    sx: float,
    sy: float,
    page_height_pt: float,
) -> None:
    """Append one word-level :class:`WordBox`, converting pt bbox -> raster px.

    ``style`` is the kwargs dict from :func:`_native_char_style` (empty for a
    textpage with no raw handle), spread onto the box's optional style fields.
    """
    x_px = round(left * sx)
    y_px = round((page_height_pt - top) * sy)
    w_px = max(1, round((right - left) * sx))
    h_px = max(1, round((top - bottom) * sy))
    boxes.append(
        WordBox(text=text, x=x_px, y=y_px, width=w_px, height=h_px, confidence=100.0, **style)
    )


def _char_at(tp: object, index: int, n_chars: int) -> tuple[str, int]:
    """Return (the character at ``index``, the number of indexes it takes).

    pdfium gives a character outside the BMP as two indexes, its UTF-16
    surrogates, and the text of one surrogate alone is empty. The two
    indexes together give the character. Any other empty text (a surrogate
    without its pair, a character with no Unicode value) stays empty, as
    before: it adds nothing to the word.
    """
    ch: str = tp.get_text_range(index, 1)  # type: ignore[attr-defined]
    if ch or index + 1 >= n_chars:
        return ch, 1
    pair: str = tp.get_text_range(index, 2)  # type: ignore[attr-defined]
    if len(pair) == 1 and ord(pair) > 0xFFFF:  # noqa: PLR2004 - the last BMP code point
        return pair, 2
    return ch, 1


def _char_baseline(tp_raw: object, index: int, default: float) -> float:
    """Return the y of the glyph origin of char ``index`` (its baseline), in page points.

    ``default`` (the bottom of the glyph box) when the textpage has no raw
    handle or pdfium cannot give the origin.
    """
    if tp_raw is None:
        return default
    x = ctypes.c_double()
    y = ctypes.c_double()
    try:
        if pdfium_c.FPDFText_GetCharOrigin(tp_raw, index, ctypes.byref(x), ctypes.byref(y)):
            return float(y.value)
    except _STYLE_PROBE_ERRORS:
        return default
    return default


def _starts_new_word(
    prev: tuple[float | None, float, float], cur: tuple[float, float, float], gap_factor: float
) -> bool:
    """Return True when a char starts a new word: a new line or a wide gap.

    ``prev`` is (baseline or None, right edge or -1, height) of the char
    before; ``cur`` is (baseline, left edge, height) of this char.
    """
    prev_baseline, prev_right, prev_height = prev
    baseline, left, height = cur
    line_height = max(prev_height, height)
    # Line break: a baseline jump greater than half the line height.
    if prev_baseline is not None and abs(baseline - prev_baseline) > 0.5 * line_height:
        return True
    # A wide horizontal gap (column or inter-word break).
    return prev_right >= 0 and (left - prev_right) > gap_factor * line_height


def _walk_chars_into_words(
    tp: object,
    *,
    raster_width_px: int,
    raster_height_px: int,
    page_width_pt: float,
    page_height_pt: float,
) -> list[WordBox]:
    """Walk the textpage's per-char API and group runs into word-level boxes.

    Split out so :func:`extract_native_word_boxes` stays small enough for
    ruff's PLR0915. Caller owns the textpage lifecycle.
    """
    gap_factor = 0.6  # tuned on slide-deck inputs; chars within 0.6 line-height
    # of the previous char are part of the same word.
    sx = raster_width_px / page_width_pt
    sy = raster_height_px / page_height_pt
    tp_raw = getattr(tp, "raw", None)  # ctypes handle for the per-glyph style probe
    n_chars = tp.count_chars()  # type: ignore[attr-defined]
    boxes: list[WordBox] = []
    cur_text: list[str] = []
    cur_left = cur_right = cur_bottom = cur_top = 0.0
    # A word inherits the style of its first glyph (a dict so flush() can mutate,
    # not rebind, it through the closure). Empty -> WordBox style fields default
    # to None, e.g. when the textpage exposes no raw handle.
    cur_style: dict[str, Any] = {}
    prev_baseline: float | None = None
    prev_right = -1.0
    prev_height = 0.0

    def flush() -> None:
        if not cur_text:
            return
        text = "".join(cur_text)
        if text.strip():
            _emit_word(
                boxes,
                text,
                cur_style,
                left=cur_left,
                bottom=cur_bottom,
                right=cur_right,
                top=cur_top,
                sx=sx,
                sy=sy,
                page_height_pt=page_height_pt,
            )
        cur_text.clear()
        cur_style.clear()

    next_index = 0
    while next_index < n_chars:
        i = next_index
        ch, units = _char_at(tp, i, n_chars)
        next_index = i + units
        if ch.isspace():
            flush()
            prev_baseline = None
            prev_right = -1.0
            continue
        left, bottom, right, top = tp.get_charbox(i)  # type: ignore[attr-defined]
        height = top - bottom
        # The baseline is the glyph origin. The bottom of the glyph box is not:
        # a degree sign or a superscript sits above the baseline, and a split
        # there turned "38.5 °C" into "° C".
        baseline = _char_baseline(tp_raw, i, bottom)
        if _starts_new_word(
            (prev_baseline, prev_right, prev_height), (baseline, left, height), gap_factor
        ):
            flush()
        if not cur_text:
            cur_left, cur_bottom, cur_right, cur_top = left, bottom, right, top
            if tp_raw is not None:
                cur_style.update(
                    _native_char_style(tp_raw, i, page_height_pt=page_height_pt, sy=sy)
                )
        else:
            cur_left = min(cur_left, left)
            cur_right = max(cur_right, right)
            cur_bottom = min(cur_bottom, bottom)
            cur_top = max(cur_top, top)
        cur_text.append(ch)
        prev_baseline = baseline
        prev_right = right
        prev_height = height
    flush()
    return boxes
