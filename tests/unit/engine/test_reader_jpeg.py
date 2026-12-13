"""An embedded RGB profile can change which JPEG quality a PDF reader accepts."""

from __future__ import annotations

import io
import zlib

import numpy as np
import pikepdf
import pypdfium2 as pdfium
from PIL import Image, ImageCms

from hankpdf import CompressOptions, compress
from hankpdf.engine.inplace import GuardFloors, guard_scores


def _illustration() -> bytes:
    rng = np.random.default_rng(0)
    texture = rng.integers(0, 256, size=(56, 80, 3), dtype=np.uint8)
    smooth = Image.fromarray(texture).resize((640, 448), Image.Resampling.BICUBIC)
    grain = rng.integers(-10, 11, size=(448, 640, 1), dtype=np.int16)
    samples = np.clip(np.asarray(smooth, dtype=np.int16) + grain, 0, 255).astype(np.uint8)
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page(page_size=smooth.size)
        profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
        image = pdf.make_stream(
            zlib.compress(samples.tobytes()),
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Image,
            Width=smooth.width,
            Height=smooth.height,
            BitsPerComponent=8,
            ColorSpace=pikepdf.Array([pikepdf.Name.ICCBased, pdf.make_stream(profile, N=3)]),
            Filter=pikepdf.Name.FlateDecode,
        )
        page.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Art=image))
        page.Contents = pdf.make_stream(b"q 640 0 0 448 0 0 cm /Art Do Q 0 0 640 448 re S")
        buf = io.BytesIO()
        pdf.save(buf)
    return buf.getvalue()


def _render(data: bytes) -> Image.Image:
    with pdfium.PdfDocument(data) as pdf:
        page = pdf[0]
        try:
            bitmap = page.render()
            try:
                return bitmap.to_pil().convert("RGB")
            finally:
                bitmap.close()
        finally:
            page.close()


def test_profiled_illustration_uses_a_jpeg_that_passes_the_reader_floors() -> None:
    source = _illustration()
    result, report = compress(source, CompressOptions(max_workers=1, min_ratio=0))
    assert report.images_replaced_in_place == 1
    assert len(result) < len(source) // 3
    with pikepdf.open(io.BytesIO(result)) as pdf:
        image = pdf.pages[0].Resources.XObject.Art
        assert "/DCTDecode" in str(image.Filter)
        assert image.ColorSpace[0] == pikepdf.Name.ICCBased
        assert (int(image.Width), int(image.Height)) == (640, 448)
    floor = GuardFloors(mean=0.985, luma_tile=0.90, colour_tile=0.60)
    assert guard_scores(_render(source), _render(result), floor).holds(floor)
