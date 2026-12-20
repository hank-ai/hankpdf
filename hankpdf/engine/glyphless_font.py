"""The TrueType font program of the invisible text layer.

The text layer of a rebuilt page is invisible (text render mode 3): a reader
does not paint its glyphs. The font is still a real font program, because a
reader loads it before it reads the text. This module writes the smallest
valid TrueType that the engine needs. The font is made by code; it holds no
third-party data, so no licence notice applies to it.

It has two glyphs. Glyph 0 (``.notdef``) is empty. Glyph 1, the glyph of
every character of the text layer, is a rectangle from the baseline to one
em, half an em wide. Render mode 3 never paints it. The rectangle is
necessary: pdfium measures a character by the outline of its glyph, and it
skips a text object of zero width (``CPDF_TextPage::ProcessTextObject``).
Measured 2026-11-12 with pdfium 149.0.7802.0: with an empty glyph, a word of
one character (``K``, ``½``, an emoji) was not in the extracted text, and
every character box had zero height. With the rectangle, every word came
back, and each box matched its word box to 1 px.

Every advance width is 500 units of a 1000-unit em, the same value as the
``/DW`` of the CID font in :mod:`hankpdf.engine.text_layer`.

The tables are the required TrueType tables (``head``, ``hhea``, ``maxp``,
``loca``, ``glyf``, ``hmtx``) and the tables that strict loaders want
(``cmap``, ``name``, ``OS/2``, ``post``). The PDF reader selects the glyph
through ``/CIDToGIDMap``, not through ``cmap``.
"""

from __future__ import annotations

import struct
from typing import Final

FONT_NAME: Final = "HankPDFGlyphless"
UNITS_PER_EM: Final = 1000
ADVANCE_WIDTH: Final = 500
# The glyph box: from the baseline to one em. The text layer puts the
# baseline at the bottom of each word box and sets the font size to the
# height of the box, so the glyph box is the word box.
ASCENT: Final = 1000
DESCENT: Final = 0
#: The ``/Descent`` of the PDF font descriptor. The glyph has no part below
#: the baseline, but macOS Quartz (PDFKit) extracts no text at all from a
#: font whose descriptor has a descent of 0: it logs "Failed to determine
#: ascent and decent for font" and ``PDFPage.string`` is nil. Measured
#: 2026-11-12 on macOS 27.2: a descent of 0 gave no text; -1 and -200 gave
#: every word, also right-to-left words and characters outside the BMP.
#: pdfium and pdf.js measure the glyph outline, so the value does not
#: change their boxes. -1 is the smallest value that Quartz accepts.
DESCRIPTOR_DESCENT: Final = -1
#: The glyph index of the text-layer glyph.
TEXT_GLYPH: Final = 1

_CHECKSUM_MAGIC: Final = 0xB1B0AFBA
_NUM_GLYPHS: Final = 2


def _checksum(data: bytes) -> int:
    """Return the TrueType table checksum: the sum of the big-endian uint32 words."""
    padded = data + b"\0" * (-len(data) % 4)
    words: tuple[int, ...] = struct.unpack(f">{len(padded) // 4}I", padded)
    return sum(words) & 0xFFFFFFFF


def _text_glyph() -> bytes:
    """Return glyph 1: one closed contour, a rectangle of 500 x 1000 units."""
    return (
        struct.pack(">hhhhh", 1, 0, DESCENT, ADVANCE_WIDTH, ASCENT)  # contours, bbox
        + struct.pack(">HH", 3, 0)  # endPtsOfContours[0], instructionLength
        + bytes([0x01] * 4)  # four on-curve points, 16-bit coordinates
        + struct.pack(">hhhh", 0, 0, ADVANCE_WIDTH, 0)  # x deltas
        + struct.pack(">hhhh", DESCENT, ASCENT - DESCENT, 0, DESCENT - ASCENT)  # y deltas
    )


def _head() -> bytes:
    # The checkSumAdjustment (third field) is 0 here and set after assembly.
    return struct.pack(
        ">IIIIHHqqhhhhHHhhh",
        0x00010000,  # version
        0x00010000,  # fontRevision
        0,  # checkSumAdjustment
        0x5F0F3CF5,  # magicNumber
        0x000B,  # flags: baseline at y=0, lsb at x=0, integer scaling
        UNITS_PER_EM,
        0,  # created
        0,  # modified
        0,  # xMin
        DESCENT,  # yMin
        ADVANCE_WIDTH,  # xMax
        ASCENT,  # yMax
        0,  # macStyle
        8,  # lowestRecPPEM
        2,  # fontDirectionHint
        0,  # indexToLocFormat: short offsets
        0,  # glyphDataFormat
    )


def _hhea() -> bytes:
    return struct.pack(
        ">IhhhHhhhhhhhhhhhH",
        0x00010000,  # version
        ASCENT,
        DESCENT,
        0,  # lineGap
        ADVANCE_WIDTH,  # advanceWidthMax
        0,  # minLeftSideBearing
        0,  # minRightSideBearing
        ADVANCE_WIDTH,  # xMaxExtent
        1,  # caretSlopeRise
        0,  # caretSlopeRun
        0,  # caretOffset
        0,
        0,
        0,
        0,  # reserved
        0,  # metricDataFormat
        1,  # numberOfHMetrics: every glyph has the one advance
    )


def _maxp() -> bytes:
    # Version 1.0: two glyphs, at most 4 points in 1 contour, no instructions.
    return struct.pack(
        ">IHHHHHHHHHHHHHH", 0x00010000, _NUM_GLYPHS, 4, 1, 0, 0, 2, 0, 0, 0, 0, 0, 0, 0, 0
    )


def _cmap() -> bytes:
    # One format 4 subtable (Windows, Unicode BMP) with only the final
    # 0xFFFF segment: no character maps to a glyph.
    subtable = struct.pack(
        ">HHHHHHHHHHHH",
        4,  # format
        24,  # length
        0,  # language
        2,  # segCountX2
        2,  # searchRange
        0,  # entrySelector
        0,  # rangeShift
        0xFFFF,  # endCode[0]
        0,  # reservedPad
        0xFFFF,  # startCode[0]
        1,  # idDelta[0]
        0,  # idRangeOffset[0]
    )
    return struct.pack(">HHHHI", 0, 1, 3, 1, 12) + subtable


def _name() -> bytes:
    # Name IDs 1 (family), 2 (subfamily), 3 (unique id), 4 (full name) and
    # 6 (PostScript name); Windows platform, Unicode BMP, US English.
    family = FONT_NAME.encode("utf-16-be")
    regular = "Regular".encode("utf-16-be")
    records = [
        (1, 0, len(family)),
        (2, len(family), len(regular)),
        (3, 0, len(family)),
        (4, 0, len(family)),
        (6, 0, len(family)),
    ]
    header = struct.pack(">HHH", 0, len(records), 6 + 12 * len(records))
    body = b"".join(
        struct.pack(">HHHHHH", 3, 1, 0x0409, name_id, length, offset)
        for name_id, offset, length in records
    )
    return header + body + family + regular


def _os2() -> bytes:
    # Version 4 (96 bytes). fsType 0: installable embedding.
    return (
        struct.pack(
            ">HhHHHhhhhhhhhhhh",
            4,  # version
            ADVANCE_WIDTH,  # xAvgCharWidth
            400,  # usWeightClass
            5,  # usWidthClass
            0,  # fsType
            650,  # ySubscriptXSize
            600,  # ySubscriptYSize
            0,  # ySubscriptXOffset
            75,  # ySubscriptYOffset
            650,  # ySuperscriptXSize
            600,  # ySuperscriptYSize
            0,  # ySuperscriptXOffset
            350,  # ySuperscriptYOffset
            50,  # yStrikeoutSize
            300,  # yStrikeoutPosition
            0,  # sFamilyClass
        )
        + b"\0" * 10  # panose
        + b"\0" * 16  # ulUnicodeRange1-4
        + b"NONE"  # achVendID
        + struct.pack(
            ">HHHhhhHHIIhhHHH",
            0x0040,  # fsSelection: REGULAR
            0x0020,  # usFirstCharIndex
            0xFFFF,  # usLastCharIndex
            ASCENT,  # sTypoAscender
            DESCENT,  # sTypoDescender
            0,  # sTypoLineGap
            ASCENT,  # usWinAscent
            -DESCENT,  # usWinDescent
            1,  # ulCodePageRange1: Latin 1
            0,  # ulCodePageRange2
            500,  # sxHeight
            700,  # sCapHeight
            0,  # usDefaultChar
            0x0020,  # usBreakChar
            0,  # usMaxContext
        )
    )


def _post() -> bytes:
    # Version 3.0: no glyph names.
    return struct.pack(">IIhhIIIII", 0x00030000, 0, -100, 50, 0, 0, 0, 0, 0)


def build_glyphless_truetype() -> bytes:
    """Return the bytes of the text-layer TrueType font program.

    The output is the same on every call and every machine.
    """
    glyph = _text_glyph()
    glyf = glyph + b"\0" * (-len(glyph) % 2)
    tables = {
        b"OS/2": _os2(),
        b"cmap": _cmap(),
        b"glyf": glyf,
        b"head": _head(),
        b"hhea": _hhea(),
        # One long metric (advance, lsb) and the lsb of glyph 1.
        b"hmtx": struct.pack(">Hhh", ADVANCE_WIDTH, 0, 0),
        # Short offsets (in units of 2 bytes): glyph 0 is empty, glyph 1 is the rectangle.
        b"loca": struct.pack(">HHH", 0, 0, len(glyf) // 2),
        b"maxp": _maxp(),
        b"name": _name(),
        b"post": _post(),
    }
    num_tables = len(tables)
    entry_selector = num_tables.bit_length() - 1
    search_range = 16 * (1 << entry_selector)
    header = struct.pack(
        ">IHHHH",
        0x00010000,
        num_tables,
        search_range,
        entry_selector,
        num_tables * 16 - search_range,
    )
    offset = len(header) + 16 * num_tables
    directory = b""
    body = b""
    head_offset = 0
    for tag in sorted(tables):
        data = tables[tag]
        if tag == b"head":
            head_offset = offset
        directory += tag + struct.pack(">III", _checksum(data), offset, len(data))
        padded = data + b"\0" * (-len(data) % 4)
        body += padded
        offset += len(padded)
    font = bytearray(header + directory + body)
    adjustment = (_CHECKSUM_MAGIC - _checksum(bytes(font))) & 0xFFFFFFFF
    struct.pack_into(">I", font, head_offset + 8, adjustment)
    return bytes(font)


GLYPHLESS_TRUETYPE: Final = build_glyphless_truetype()
