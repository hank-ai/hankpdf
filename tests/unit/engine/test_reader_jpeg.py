"""An embedded RGB profile can change which JPEG quality a PDF reader accepts."""

from __future__ import annotations

import io
import zlib

import numpy as np
import numpy.typing as npt
import pikepdf
import pypdfium2 as pdfium
from PIL import Image, ImageCms

from hankpdf import CompressOptions, compress
from hankpdf.engine.inplace import GuardFloors, estimate_jpeg_quality, guard_scores


def _illustration(samples: npt.NDArray[np.uint8]) -> bytes:
    height, width = samples.shape[:2]
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page(page_size=(width, height))
        profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
        image = pdf.make_stream(
            zlib.compress(samples.tobytes()),
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Image,
            Width=width,
            Height=height,
            BitsPerComponent=8,
            ColorSpace=pikepdf.Array([pikepdf.Name.ICCBased, pdf.make_stream(profile, N=3)]),
            Filter=pikepdf.Name.FlateDecode,
        )
        page.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Art=image))
        page.Contents = pdf.make_stream(
            f"q {width} 0 0 {height} 0 0 cm /Art Do Q 0 0 {width} {height} re S".encode()
        )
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
    rng = np.random.default_rng(0)
    texture = rng.integers(0, 256, size=(56, 80, 3), dtype=np.uint8)
    smooth = Image.fromarray(texture).resize((640, 448), Image.Resampling.BICUBIC)
    grain = rng.integers(-10, 11, size=(448, 640, 1), dtype=np.int16)
    samples = np.clip(np.asarray(smooth, dtype=np.int16) + grain, 0, 255).astype(np.uint8)
    source = _illustration(samples)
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


def test_high_quality_jpeg_can_still_shrink_a_lossless_colour_gradient() -> None:
    rng = np.random.default_rng(3)
    grid = rng.integers(32, 245, size=(7, 9, 3), dtype=np.uint8)
    smooth = Image.fromarray(grid).resize((528, 416), Image.Resampling.BICUBIC)
    grain = rng.integers(-1, 2, size=(416, 528, 1), dtype=np.int16)
    samples = np.clip(np.asarray(smooth, dtype=np.int16) + grain, 0, 255).astype(np.uint8)
    source = _illustration(samples)
    result, report = compress(source, CompressOptions(max_workers=1, min_ratio=0))
    assert report.images_replaced_in_place == 1
    assert len(result) < len(source)
    with pikepdf.open(io.BytesIO(result)) as pdf:
        encoded = io.BytesIO()
        image = pdf.pages[0].Resources.XObject.Art
        assert pikepdf.PdfImage(image).extract_to(stream=encoded) == ".jpg"
        with Image.open(encoded) as jpeg:
            quality = estimate_jpeg_quality(jpeg)
            assert quality is not None
            assert quality > 95
    floors = GuardFloors(mean=0.985, luma_tile=0.90, colour_tile=0.60)
    assert guard_scores(_render(source), _render(result), floors).holds(floors)
