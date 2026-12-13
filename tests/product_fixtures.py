"""Ordinary native and scanned pages shared by public product tests."""

from __future__ import annotations

import io
import zlib

import pikepdf
from PIL import Image, ImageDraw, ImageFont


def native_document(pages: int) -> bytes:
    """Give each page its own size and label, with one font shared by every page."""
    with pikepdf.new() as pdf:
        font = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica
            )
        )
        resources = pdf.make_indirect(pikepdf.Dictionary(Font=pikepdf.Dictionary(Body=font)))
        for index in range(pages):
            page = pdf.add_blank_page(page_size=(180 + index, 240))
            page.Resources = resources
            page.Contents = pdf.make_stream(
                f"BT /Body 12 Tf 12 180 Td (Catalog {index + 1}) Tj ET".encode()
            )
        buf = io.BytesIO()
        pdf.save(buf)
    return buf.getvalue()


def bitonal_scan() -> bytes:
    """One bilevel image of a printed catalog with no native text."""
    picture = Image.new("1", (1200, 720), 1)
    pen = ImageDraw.Draw(picture)
    font = ImageFont.load_default(size=48)
    for y in range(55, 640, 94):
        pen.text((72, y), "Spring catalog   Blue paper   42 boxes", font=font, fill=0)
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page(page_size=(360, 216))
        scan = pdf.make_stream(
            zlib.compress(picture.tobytes()),
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Image,
            Width=picture.width,
            Height=picture.height,
            ColorSpace=pikepdf.Name.DeviceGray,
            BitsPerComponent=1,
            Filter=pikepdf.Name.FlateDecode,
        )
        page.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Scan=scan))
        page.Contents = pdf.make_stream(b"q 360 0 0 216 0 0 cm /Scan Do Q")
        buf = io.BytesIO()
        pdf.save(buf)
    return buf.getvalue()


def text_and_pixels(data: bytes) -> tuple[str, bytes]:
    """Extract text and a grayscale view of the first page."""
    from hankpdf.engine._pdfium import open_document

    with open_document(data) as doc:
        page = doc[0]
        try:
            textpage = page.get_textpage()
            try:
                text = textpage.get_text_range()
            finally:
                textpage.close()
            bitmap = page.render(scale=1.0)
            try:
                pixels = bitmap.to_pil().convert("L").tobytes()
            finally:
                bitmap.close()
        finally:
            page.close()
    return text, pixels
