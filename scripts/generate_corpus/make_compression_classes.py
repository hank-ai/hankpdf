#!/usr/bin/env python3
"""Make synthetic PDFs, one for each compression defect class.

Each public function returns the bytes of one PDF. The output is
deterministic: the noise comes from a seeded ``numpy.random.default_rng``,
pikepdf saves with ``deterministic_id=True``, and no function writes a
timestamp. Two calls in the same environment return the same bytes.

Run the module to write every fixture to ``tests/corpus/_generated/``::

    uv run python scripts/generate_corpus/make_compression_classes.py
"""

from __future__ import annotations

import io
import zlib
from collections.abc import Callable
from pathlib import Path

import numpy as np
import pikepdf
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[2]
OUT_DIR = ROOT / "tests" / "corpus" / "_generated"

LETTER_W_PT = 612.0
LETTER_H_PT = 792.0
_PT_PER_INCH = 72.0
_SCAN_JPEG_QUALITY = 85
_INK_GREY = 128  # a pixel darker than this is printed ink (to place a mark next to it)
_LINE_TEMPLATES = (
    "Invoice {a} line {b} amount {c}.00 due 2026-03-{d:02d}",
    "Account {a} reference {b} balance {c}.50 paid {d} times",
    "Order {a} item {b} quantity {d} unit price {c}.25",
)


def _text_line(i: int) -> str:
    """Return one deterministic line of text with digits for OCR checks."""
    template = _LINE_TEMPLATES[i % len(_LINE_TEMPLATES)]
    return template.format(a=4800 + 17 * i, b=10 + i, c=100 + 37 * i, d=1 + i % 28)


def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    return ImageFont.load_default(size=size)


def _letter_canvas(dpi: int, paper: tuple[int, int, int]) -> Image.Image:
    w = round(LETTER_W_PT / _PT_PER_INCH * dpi)
    h = round(LETTER_H_PT / _PT_PER_INCH * dpi)
    return Image.new("RGB", (w, h), paper)


def _add_noise(img: Image.Image, sigma: float, seed: int) -> Image.Image:
    """Add seeded Gaussian sensor noise to an RGB image."""
    rng = np.random.default_rng(seed)
    arr = np.asarray(img, dtype=np.float32)
    noise = rng.normal(0.0, sigma, size=arr.shape[:2]).astype(np.float32)
    out = np.clip(arr + noise[..., None], 0, 255).astype(np.uint8)
    return Image.fromarray(out, "RGB")


def _draw_lines(
    img: Image.Image,
    *,
    first_line: int,
    count: int,
    top: int,
    left: int,
    line_px: int,
    font_px: int,
    ink: tuple[int, int, int] = (0, 0, 0),
) -> None:
    draw = ImageDraw.Draw(img)
    font = _font(font_px)
    for k in range(count):
        draw.text((left, top + k * line_px), _text_line(first_line + k), fill=ink, font=font)


def _jpeg_bytes(img: Image.Image, quality: int = _SCAN_JPEG_QUALITY) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def _image_stream(pdf: pikepdf.Pdf, img: Image.Image, *, codec: str) -> pikepdf.Stream:
    """Wrap a PIL image as an image XObject with DCTDecode or FlateDecode."""
    if img.mode not in {"RGB", "L"}:
        msg = f"unsupported image mode {img.mode}"
        raise ValueError(msg)
    colour_space = pikepdf.Name.DeviceRGB if img.mode == "RGB" else pikepdf.Name.DeviceGray
    if codec == "jpeg":
        data = _jpeg_bytes(img)
        filt = pikepdf.Name.DCTDecode
    elif codec == "flate":
        data = zlib.compress(img.tobytes(), 6)
        filt = pikepdf.Name.FlateDecode
    else:
        msg = f"unknown codec {codec}"
        raise ValueError(msg)
    return pikepdf.Stream(
        pdf,
        data,
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Image,
        Width=img.width,
        Height=img.height,
        ColorSpace=colour_space,
        BitsPerComponent=8,
        Filter=filt,
    )


def _helvetica() -> pikepdf.Dictionary:
    return pikepdf.Dictionary(
        Type=pikepdf.Name.Font,
        Subtype=pikepdf.Name.Type1,
        BaseFont=pikepdf.Name.Helvetica,
        Encoding=pikepdf.Name.WinAnsiEncoding,
    )


def _add_page(
    pdf: pikepdf.Pdf,
    *,
    width_pt: float,
    height_pt: float,
    content: bytes,
    xobjects: dict[str, pikepdf.Stream] | None = None,
    fonts: dict[str, pikepdf.Dictionary] | None = None,
) -> None:
    resources = pikepdf.Dictionary()
    if xobjects:
        resources.XObject = pikepdf.Dictionary({f"/{k}": v for k, v in xobjects.items()})
    if fonts:
        resources.Font = pikepdf.Dictionary({f"/{k}": v for k, v in fonts.items()})
    page = pikepdf.Dictionary(
        Type=pikepdf.Name.Page,
        MediaBox=pikepdf.Array([0, 0, width_pt, height_pt]),
        Resources=resources,
        Contents=pdf.make_stream(content),
    )
    pdf.pages.append(pikepdf.Page(page))


def _add_full_page_image(
    pdf: pikepdf.Pdf,
    img: Image.Image,
    *,
    width_pt: float,
    height_pt: float,
    codec: str,
) -> None:
    stream = _image_stream(pdf, img, codec=codec)
    content = f"q {width_pt:g} 0 0 {height_pt:g} 0 0 cm /Im0 Do Q\n".encode("ascii")
    _add_page(
        pdf, width_pt=width_pt, height_pt=height_pt, content=content, xobjects={"Im0": stream}
    )


def _save(pdf: pikepdf.Pdf) -> bytes:
    buf = io.BytesIO()
    pdf.save(buf, deterministic_id=True)
    return buf.getvalue()


def _single_image_pdf(img: Image.Image, *, width_pt: float, height_pt: float, codec: str) -> bytes:
    pdf = pikepdf.new()
    _add_full_page_image(pdf, img, width_pt=width_pt, height_pt=height_pt, codec=codec)
    return _save(pdf)


def _vector_text_content(*, first_line: int, count: int, top_pt: float) -> bytes:
    """Return a content stream that shows ``count`` Helvetica lines."""
    parts = ["BT", "/F1 11 Tf", "14 TL", f"72 {top_pt:g} Td"]
    parts.extend(f"({_text_line(first_line + k)}) Tj T*" for k in range(count))
    parts.append("ET")
    return ("\n".join(parts) + "\n").encode("ascii")


# --------------------------------------------------------------------------
# Raster images
# --------------------------------------------------------------------------


def _dense_text_image() -> Image.Image:
    img = _letter_canvas(300, (255, 255, 255))
    _draw_lines(img, first_line=0, count=48, top=150, left=150, line_px=62, font_px=40)
    return _add_noise(img, 3.0, seed=11)


def _photo_texture(width: int, height: int, seed: int) -> np.ndarray:
    """Return a smooth greyscale photo-like texture as float32 in 0-255."""
    rng = np.random.default_rng(seed)
    ys, xs = np.mgrid[0:height, 0:width].astype(np.float32)
    base = 128 + 60 * np.sin(xs / (width / 3.1)) * np.cos(ys / (height / 2.3))
    base += 40 * np.exp(
        -(((xs - width * 0.6) ** 2 + (ys - height * 0.4) ** 2) / (0.08 * width * height))
    )
    coarse = rng.normal(0.0, 1.0, size=(height // 16 + 1, width // 16 + 1)).astype(np.float32)
    coarse_img = Image.fromarray(coarse * 20 + 128).resize(
        (width, height), Image.Resampling.BICUBIC
    )
    base += np.asarray(coarse_img, dtype=np.float32) - 128
    base += rng.normal(0.0, 4.0, size=(height, width)).astype(np.float32)
    return np.clip(base, 0, 255).astype(np.float32)


# --------------------------------------------------------------------------
# Public generators
# --------------------------------------------------------------------------


def low_res_photo_page() -> bytes:
    """Return a phone photo of a paper form, 1080x1920 px, FlateDecode, 1080x1920 pt."""
    width, height = 1080, 1920
    ys, xs = np.mgrid[0:height, 0:width].astype(np.float32)
    # Off-white paper with a lighting gradient from top-left to bottom-right.
    light = 0.82 + 0.16 * (1 - (xs / width + ys / height) / 2)
    paper = np.stack([238 * light, 232 * light, 220 * light], axis=-1)
    img = Image.fromarray(np.clip(paper, 0, 255).astype(np.uint8), "RGB")
    _draw_lines(
        img, first_line=0, count=26, top=180, left=90, line_px=58, font_px=30, ink=(40, 38, 45)
    )
    draw = ImageDraw.Draw(img)
    for k in range(4):
        y = 1720 + k * 40
        draw.line([(90, y), (990, y)], fill=(90, 90, 100), width=2)
    noisy = _add_noise(img, 5.0, seed=7)
    return _single_image_pdf(noisy, width_pt=float(width), height_pt=float(height), codec="flate")


def sparse_text_page() -> bytes:
    """Return a US Letter 300 DPI scan JPEG with one line of black text."""
    img = _letter_canvas(300, (255, 255, 255))
    _draw_lines(img, first_line=3, count=1, top=300, left=150, line_px=62, font_px=40)
    img = _add_noise(img, 3.0, seed=13)
    return _single_image_pdf(img, width_pt=LETTER_W_PT, height_pt=LETTER_H_PT, codec="jpeg")


def dense_text_page() -> bytes:
    """Return a US Letter 300 DPI scan JPEG that is full of text."""
    return _single_image_pdf(
        _dense_text_image(), width_pt=LETTER_W_PT, height_pt=LETTER_H_PT, codec="jpeg"
    )


def red_stamp_page() -> bytes:
    """Return a US Letter 300 DPI scan JPEG with black text and a red stamp word."""
    img = _letter_canvas(300, (255, 255, 255))
    _draw_lines(img, first_line=5, count=20, top=150, left=150, line_px=62, font_px=40)
    draw = ImageDraw.Draw(img)
    red = (200, 20, 30)
    draw.rectangle([(1450, 1700), (2250, 1950)], outline=red, width=12)
    draw.text((1520, 1745), "PAID", fill=red, font=_font(150))
    img = _add_noise(img, 3.0, seed=17)
    return _single_image_pdf(img, width_pt=LETTER_W_PT, height_pt=LETTER_H_PT, codec="jpeg")


def grey_photo_on_white_page() -> bytes:
    """Return a US Letter 300 DPI scan JPEG with text and a greyscale photo."""
    img = _letter_canvas(300, (255, 255, 255))
    _draw_lines(img, first_line=9, count=10, top=150, left=150, line_px=62, font_px=40)
    photo = _photo_texture(1800, 1500, seed=19).astype(np.uint8)
    photo_rgb = Image.fromarray(np.stack([photo] * 3, axis=-1), "RGB")
    img.paste(photo_rgb, (375, 1000))
    _draw_lines(img, first_line=19, count=6, top=2650, left=150, line_px=62, font_px=40)
    img = _add_noise(img, 2.0, seed=23)
    return _single_image_pdf(img, width_pt=LETTER_W_PT, height_pt=LETTER_H_PT, codec="jpeg")


def blank_page() -> bytes:
    """Return a US Letter 300 DPI scan JPEG of white paper with faint noise."""
    img = _add_noise(_letter_canvas(300, (250, 250, 248)), 2.0, seed=29)
    return _single_image_pdf(img, width_pt=LETTER_W_PT, height_pt=LETTER_H_PT, codec="jpeg")


def vector_text_over_image_page() -> bytes:
    """Return a page with Helvetica text drawn over a lossless photo image."""
    tex = _photo_texture(1200, 900, seed=31)
    rgb = np.stack([tex, np.clip(tex * 0.9 + 20, 0, 255), np.clip(tex * 0.7 + 50, 0, 255)], axis=-1)
    img = Image.fromarray(rgb.astype(np.uint8), "RGB")
    pdf = pikepdf.new()
    stream = _image_stream(pdf, img, codec="flate")
    content = b"q 468 0 0 351 72 380 cm /Im0 Do Q\n" + _vector_text_content(
        first_line=0, count=48, top_pt=740.0
    )
    _add_page(
        pdf,
        width_pt=LETTER_W_PT,
        height_pt=LETTER_H_PT,
        content=content,
        xobjects={"Im0": stream},
        fonts={"F1": _helvetica()},
    )
    return _save(pdf)


def scan_200dpi_page() -> bytes:
    """Return a US Letter 200 DPI colour scan JPEG with text and a small picture."""
    img = _letter_canvas(200, (252, 250, 246))
    _draw_lines(img, first_line=2, count=24, top=100, left=100, line_px=42, font_px=27)
    ys, xs = np.mgrid[0:300, 0:400].astype(np.float32)
    pic = np.stack(
        [
            120 + 100 * np.sin(xs / 40),
            110 + 90 * np.cos(ys / 35),
            140 + 80 * np.sin((xs + ys) / 50),
        ],
        axis=-1,
    )
    img.paste(Image.fromarray(np.clip(pic, 0, 255).astype(np.uint8), "RGB"), (1200, 1150))
    img = _add_noise(img, 3.0, seed=37)
    return _single_image_pdf(
        img,
        width_pt=LETTER_W_PT,
        height_pt=LETTER_H_PT,
        codec="jpeg",
    )


def _small_print_image(*, font_px: int, line_px: int, seed: int) -> Image.Image:
    """Return a 1200x1600 px photo of a form whose text is ``font_px`` tall.

    The text is drawn at 4x and reduced with a box filter, the way a camera
    sensor integrates light. The glyphs then have soft edges at their small
    native size, not the hard edges of a bitmap font.
    """
    width, height, k = 1200, 1600, 4
    big = Image.new("RGB", (width * k, height * k), (246, 244, 238))
    count = (height - 120) // line_px
    _draw_lines(
        big,
        first_line=0,
        count=count,
        top=60 * k,
        left=60 * k,
        line_px=line_px * k,
        font_px=font_px * k,
        ink=(30, 30, 35),
    )
    img = big.resize((width, height), Image.Resampling.BOX)
    return _add_noise(img, 3.0, seed=seed)


def small_print_page() -> bytes:
    """Return a 1200x1600 px form photo at 72 DPI whose glyphs are about 10 px tall.

    At 2x (144 DPI) the glyphs are about 19 px: still below the 24 px mask
    floor, so the page stays one continuous-tone image at native size.
    """
    img = _small_print_image(font_px=13, line_px=18, seed=41)
    return _single_image_pdf(img, width_pt=1200.0, height_pt=1600.0, codec="flate")


def tiny_print_page() -> bytes:
    """Return a 1200x1600 px form photo at 72 DPI whose glyphs are about 4-5 px tall."""
    img = _small_print_image(font_px=7, line_px=10, seed=43)
    return _single_image_pdf(img, width_pt=1200.0, height_pt=1600.0, codec="flate")


def _two_column_scan(
    dpi: int, *, font_px: int, line_px: int, paper: tuple[int, int, int], seed: int
) -> Image.Image:
    """Return a US Letter scan with two columns of text lines, top to bottom."""
    img = _letter_canvas(dpi, paper)
    margin = dpi // 2
    count = (img.height - 2 * margin) // line_px
    for left in (margin, img.width // 2):
        _draw_lines(
            img, first_line=0, count=count, top=margin, left=left, line_px=line_px, font_px=font_px
        )
    return _add_noise(img, 3.0, seed=seed)


def book_scan_200dpi_page() -> bytes:
    """Return a US Letter 200 DPI book scan on tinted paper with glyphs about 20 px tall.

    The tinted paper has only scanner noise, so the router codes it as flat
    paper. At the 300 DPI mode cap the glyphs are about 30 px.
    """
    img = _two_column_scan(200, font_px=30, line_px=40, paper=(222, 210, 182), seed=151)
    return _single_image_pdf(img, width_pt=LETTER_W_PT, height_pt=LETTER_H_PT, codec="jpeg")


def fine_print_300dpi_page() -> bytes:
    """Return a US Letter 300 DPI scan on white paper with glyphs about 14 px tall.

    The glyphs are below the 24 px mask floor, but the page renders at the
    mode DPI, so the mask-resolution rule must leave it alone.
    """
    img = _two_column_scan(300, font_px=20, line_px=24, paper=(255, 255, 255), seed=157)
    return _single_image_pdf(img, width_pt=LETTER_W_PT, height_pt=LETTER_H_PT, codec="jpeg")


def bold_heading_rule_page() -> bytes:
    """Return a US Letter 300 DPI scan with a large bold heading, text and thick rules.

    The heading is about 110 px tall with strokes about 20 px wide. One
    rule is 0.1 inch (30 px) thick, one is 0.05 inch. None of them is a
    picture: they must stay in the 1-bit mask.
    """
    img = _letter_canvas(300, (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.text((150, 150), "QUARTERLY REPORT 2026", fill=(0, 0, 0), font=_font(110), stroke_width=5)
    draw.rectangle([(150, 330), (2400, 360)], fill=(0, 0, 0))
    _draw_lines(img, first_line=1, count=12, top=420, left=150, line_px=62, font_px=40)
    draw.text((150, 1250), "Section 2 Totals", fill=(0, 0, 0), font=_font(70), stroke_width=3)
    draw.rectangle([(150, 1360), (2400, 1375)], fill=(0, 0, 0))
    _draw_lines(img, first_line=13, count=12, top=1420, left=150, line_px=62, font_px=40)
    img = _add_noise(img, 3.0, seed=163)
    return _single_image_pdf(img, width_pt=LETTER_W_PT, height_pt=LETTER_H_PT, codec="jpeg")


def highlight_page() -> bytes:
    """Return a US Letter 300 DPI scan of text with one line under a pale yellow highlight.

    The highlight is drawn under the ink (a highlighter multiplies the
    paper colour). It reaches 40 px past the ends of the line and 12 px
    above and below the glyphs.
    """
    img = _letter_canvas(300, (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle([(110, 150 + 4 * 62 - 12), (1500, 150 + 4 * 62 + 52)], fill=(255, 246, 168))
    _draw_lines(img, first_line=31, count=12, top=150, left=150, line_px=62, font_px=40)
    img = _add_noise(img, 3.0, seed=167)
    return _single_image_pdf(img, width_pt=LETTER_W_PT, height_pt=LETTER_H_PT, codec="jpeg")


def pencil_line_page() -> bytes:
    """Return a US Letter 300 DPI scan of text with light grey pencil marks.

    Two marks made with a hard pencil, away from the printed text, both
    4 px wide on white paper: a hand-drawn curve in the margin in grey 228
    (the 1-bit mask catches it), and a light underline in grey 240 (below
    the mask threshold: it lives in the background layer).
    """
    img = _letter_canvas(300, (255, 255, 255))
    _draw_lines(img, first_line=43, count=12, top=150, left=400, line_px=62, font_px=40)
    draw = ImageDraw.Draw(img)
    ys = np.arange(200, 900, 4)
    points = [(int(160 + 25 * np.sin(y / 70.0)), int(y)) for y in ys]
    draw.line(points, fill=(228, 228, 228), width=4)
    draw.line([(400, 1000), (1700, 1012)], fill=(240, 240, 240), width=4)
    img = _add_noise(img, 3.0, seed=173)
    return _single_image_pdf(img, width_pt=LETTER_W_PT, height_pt=LETTER_H_PT, codec="jpeg")


def photo_dominant_page() -> bytes:
    """Return a US Letter 300 DPI scan that is mostly one greyscale photograph."""
    img = _letter_canvas(300, (255, 255, 255))
    photo = _photo_texture(2400, 3000, seed=179).astype(np.uint8)
    img.paste(Image.fromarray(np.stack([photo] * 3, axis=-1), "RGB"), (75, 75))
    _draw_lines(img, first_line=7, count=1, top=3120, left=150, line_px=62, font_px=40)
    img = _add_noise(img, 2.0, seed=181)
    return _single_image_pdf(img, width_pt=LETTER_W_PT, height_pt=LETTER_H_PT, codec="jpeg")


def shaded_header_photo_page() -> bytes:
    """Return a US Letter 300 DPI scan: a table with shaded header rows, and a photograph.

    The table has two shaded header rows (grey 170 and grey 205) with dense
    black text on them, then plain rows. The greyscale photograph sits
    below the table. The shaded rows are not picture regions (their text
    stays in the 1-bit mask); the photograph is one.
    """
    img = _letter_canvas(300, (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle([(150, 200), (2400, 290)], fill=(170, 170, 170))
    draw.rectangle([(150, 290), (2400, 380)], fill=(205, 205, 205))
    font = _font(40)
    for k, top in enumerate((222, 312)):
        for col in range(5):
            label = f"Item {col + 1} Qty {12 + col + 7 * k} Amount {300 + 41 * col}.00"
            draw.text((170 + col * 450, top), label[:20], fill=(0, 0, 0), font=font)
    for row in range(8):
        y = 380 + row * 80
        draw.line([(150, y), (2400, y)], fill=(0, 0, 0), width=2)
    _draw_lines(img, first_line=3, count=7, top=400, left=170, line_px=80, font_px=40)
    photo = _photo_texture(1600, 1200, seed=191).astype(np.uint8)
    img.paste(Image.fromarray(np.stack([photo] * 3, axis=-1), "RGB"), (475, 1300))
    img = _add_noise(img, 3.0, seed=193)
    return _single_image_pdf(img, width_pt=LETTER_W_PT, height_pt=LETTER_H_PT, codec="jpeg")


def highlight_over_text_page() -> bytes:
    """Return a US Letter 300 DPI scan with a pale yellow stroke over one dense text line.

    The stroke covers the line height plus 12 px (1 mm) above and below and
    ends where the text ends: the hardest case for the flat-paper test.
    """
    img = _letter_canvas(300, (255, 255, 255))
    _draw_lines(img, first_line=51, count=12, top=150, left=150, line_px=62, font_px=40)
    arr = np.asarray(img, dtype=np.float32)
    top, left = 150 + 4 * 62, 150
    ink = arr[top - 5 : top + 57, left:2400].min(axis=-1) < _INK_GREY
    rows = np.flatnonzero(ink.any(axis=1))
    cols = np.flatnonzero(ink.any(axis=0))
    y0, y1 = top - 5 + int(rows[0]) - 12, top - 5 + int(rows[-1]) + 13
    x0, x1 = left + int(cols[0]), left + int(cols[-1]) + 1
    arr[y0:y1, x0:x1] *= np.array([1.0, 246 / 255, 168 / 255], dtype=np.float32)
    img = Image.fromarray(arr.astype(np.uint8), "RGB")
    img = _add_noise(img, 3.0, seed=197)
    return _single_image_pdf(img, width_pt=LETTER_W_PT, height_pt=LETTER_H_PT, codec="jpeg")


def pencil_underline_page() -> bytes:
    """Return a US Letter 300 DPI scan with a light grey pencil underline 1 mm under a line.

    The underline is 4 px wide, grey 225, 12 px (1 mm) under the lowest
    ink of the line, and as long as the line.
    """
    img = _letter_canvas(300, (255, 255, 255))
    _draw_lines(img, first_line=63, count=12, top=150, left=150, line_px=62, font_px=40)
    arr = np.asarray(img)
    top, left = 150 + 6 * 62, 150
    ink = arr[top - 5 : top + 57, left:2400].min(axis=-1) < _INK_GREY
    rows = np.flatnonzero(ink.any(axis=1))
    cols = np.flatnonzero(ink.any(axis=0))
    y = top - 5 + int(rows[-1]) + 12
    draw = ImageDraw.Draw(img)
    draw.line(
        [(left + int(cols[0]), y), (left + int(cols[-1]), y + 3)], fill=(225, 225, 225), width=4
    )
    img = _add_noise(img, 3.0, seed=199)
    return _single_image_pdf(img, width_pt=LETTER_W_PT, height_pt=LETTER_H_PT, codec="jpeg")


def mixed_document() -> bytes:
    """Return two pages: a dense text scan, then a native vector-text page."""
    pdf = pikepdf.new()
    _add_full_page_image(
        pdf, _dense_text_image(), width_pt=LETTER_W_PT, height_pt=LETTER_H_PT, codec="jpeg"
    )
    _add_page(
        pdf,
        width_pt=LETTER_W_PT,
        height_pt=LETTER_H_PT,
        content=_vector_text_content(first_line=0, count=40, top_pt=740.0),
        fonts={"F1": _helvetica()},
    )
    return _save(pdf)


GENERATORS: dict[str, Callable[[], bytes]] = {
    "low_res_photo_page": low_res_photo_page,
    "sparse_text_page": sparse_text_page,
    "dense_text_page": dense_text_page,
    "red_stamp_page": red_stamp_page,
    "grey_photo_on_white_page": grey_photo_on_white_page,
    "blank_page": blank_page,
    "vector_text_over_image_page": vector_text_over_image_page,
    "scan_200dpi_page": scan_200dpi_page,
    "mixed_document": mixed_document,
    "small_print_page": small_print_page,
    "tiny_print_page": tiny_print_page,
    "book_scan_200dpi_page": book_scan_200dpi_page,
    "fine_print_300dpi_page": fine_print_300dpi_page,
    "bold_heading_rule_page": bold_heading_rule_page,
    "highlight_page": highlight_page,
    "pencil_line_page": pencil_line_page,
    "photo_dominant_page": photo_dominant_page,
    "shaded_header_photo_page": shaded_header_photo_page,
    "highlight_over_text_page": highlight_over_text_page,
    "pencil_underline_page": pencil_underline_page,
}


def main() -> int:
    """Write every fixture to ``tests/corpus/_generated/<name>.pdf``."""
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for name, make in GENERATORS.items():
        data = make()
        target = OUT_DIR / f"{name}.pdf"
        target.write_bytes(data)
        print(f"wrote {target.relative_to(ROOT)} ({len(data):,} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
