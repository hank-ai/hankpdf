"""Compression choices for illustrations with embedded RGB profiles."""

from __future__ import annotations

import io
import math
import struct
import zlib

import numpy as np
import numpy.typing as npt
import pikepdf
import pypdfium2 as pdfium
import pytest
from PIL import Image, ImageCms, ImageDraw, ImageFont, JpegImagePlugin

from hankpdf import CompressOptions, compress
from hankpdf.engine.inplace import GuardFloors, estimate_jpeg_quality, guard_scores


def _illustration(samples: npt.NDArray[np.uint8], profile: bytes | None = None) -> bytes:
    height, width = samples.shape[:2]
    with pikepdf.new() as pdf:
        page = pdf.add_blank_page(page_size=(width, height))
        profile = profile or ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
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


def test_colour_print_keeps_luminance_detail_with_a_smaller_chroma_table_stream() -> None:
    rng = np.random.default_rng(7)
    colours = rng.integers(28, 224, size=(42, 65, 3), dtype=np.uint8)
    smooth = Image.fromarray(colours).resize((544, 360), Image.Resampling.BICUBIC)
    grain = rng.integers(-9, 10, size=(360, 544, 1), dtype=np.int16)
    samples = np.clip(np.asarray(smooth, dtype=np.int16) + grain, 0, 255).astype(np.uint8)
    reference = Image.fromarray(samples)
    source = _illustration(samples)
    result, report = compress(
        source, CompressOptions(max_workers=1, min_ratio=0, jpeg_encoder="pillow")
    )
    assert report.images_replaced_in_place == 1
    floors = GuardFloors(mean=0.985, luma_tile=0.90, colour_tile=0.60)
    with pikepdf.open(io.BytesIO(result)) as pdf:
        obj = pdf.pages[0].Resources.XObject.Art
        encoded = io.BytesIO()
        assert pikepdf.PdfImage(obj).extract_to(stream=encoded) == ".jpg"
        encoded.seek(0)
        with JpegImagePlugin.JpegImageFile(encoded) as jpeg:
            quality = estimate_jpeg_quality(jpeg)
            assert quality is not None
            sampling = JpegImagePlugin.get_sampling(jpeg)
            assert guard_scores(reference, jpeg, floors).holds(floors)
            default_sizes = []
            for progressive in (False, True):
                standard = io.BytesIO()
                reference.save(
                    standard,
                    format="JPEG",
                    quality=quality,
                    subsampling=sampling,
                    optimize=True,
                    progressive=progressive,
                )
                standard.seek(0)
                with JpegImagePlugin.JpegImageFile(standard) as baseline:
                    assert jpeg.quantization[0] == baseline.quantization[0]
                    assert sum(jpeg.quantization[1]) > sum(baseline.quantization[1])
                raw = standard.getvalue()
                default_sizes.extend((len(raw), len(zlib.compress(raw, 9))))
            assert len(obj.read_raw_bytes()) < min(default_sizes)
    assert guard_scores(_render(source), _render(result), floors).holds(floors)


def _wide_gamut_profile() -> bytes:
    # Display P3 uses the sRGB tone curves. Replace the three D50-adapted
    # XYZ colorants (ICC signed 16.16 numbers) in a generated matrix profile.
    data = bytearray(ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes())
    data[84:100] = bytes(16)  # clear the optional profile ID after editing
    colorants = {
        b"rXYZ": (33758, 15807, -69),
        b"gXYZ": (19135, 45367, 2744),
        b"bXYZ": (10296, 4362, 51385),
    }
    (count,) = struct.unpack_from(">I", data, 128)
    for pos in range(132, 132 + 12 * count, 12):
        tag, offset, _ = struct.unpack_from(">4sII", data, pos)
        if tag in colorants:
            struct.pack_into(">iii", data, offset + 8, *colorants[tag])
    return bytes(data)


@pytest.mark.parametrize(
    ("wide_gamut", "palette_entries", "byte_limit"),
    [
        pytest.param(True, 128, 8000, id="retry-rejected-palette"),
        pytest.param(False, 64, 5200, id="compact-alternative-quantiser"),
    ],
)
def test_profiled_chart_uses_the_smallest_palette_that_passes_the_reader(
    wide_gamut: bool,
    palette_entries: int,
    byte_limit: int,
) -> None:
    width, height, scale = 288, 212, 3
    y, x = np.indices((height * scale, width * scale), dtype=np.float32)
    colors = np.stack(
        (
            70 + 30 * x / (width * scale),
            55 + 20 * y / (height * scale),
            59 + 22 * x / (width * scale),
        ),
        axis=2,
    )
    chart = Image.fromarray(colors.astype(np.uint8))
    pen = ImageDraw.Draw(chart)
    for i, color in enumerate(np.random.default_rng(504).integers(15, 245, (14, 3))):
        left = scale * (8 + (i % 7) * 39)
        top = scale * (10 + (i // 7) * 91)
        box = (left, top, left + 28 * scale, top + int(35 + 8 * math.cos(i)) * scale)
        pen.rounded_rectangle(box, radius=4 * scale, fill=tuple(color))
    font = ImageFont.load_default(size=33)
    for i in range(4):
        pen.text(
            (8 * scale, (65 + 33 * i) * scale),
            f"Spring print catalog  /  {i * 32 + 17}",
            font=font,
            fill=(15 + 8 * i, 57, 80),
        )
    samples = np.asarray(chart.resize((width, height), Image.Resampling.LANCZOS))
    source = _illustration(samples, profile=_wide_gamut_profile() if wide_gamut else None)
    result, report = compress(
        source, CompressOptions(max_workers=1, min_ratio=0, jpeg_encoder="pillow")
    )
    assert report.images_replaced_in_place == 1
    with pikepdf.open(io.BytesIO(result)) as pdf:
        image = pdf.pages[0].Resources.XObject.Art
        assert image.ColorSpace[0] == pikepdf.Name.Indexed
        assert int(image.ColorSpace[2]) + 1 == palette_entries
    assert len(result) < byte_limit
    floors = GuardFloors(mean=0.985, luma_tile=0.90, colour_tile=0.60)
    assert guard_scores(_render(source), _render(result), floors).holds(floors)
