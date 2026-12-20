"""The PDFium quality proof must use the same BOX pixel grid as the image edit."""

from __future__ import annotations

import zlib

import numpy as np
import pikepdf
import pytest
from PIL import Image, ImageDraw

from hankpdf.engine import inplace as ip


def _image_pdf(image: Image.Image) -> bytes:
    with pikepdf.new() as pdf:
        stream = pdf.make_stream(
            zlib.compress(image.tobytes()),
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Image,
            Width=image.width,
            Height=image.height,
            BitsPerComponent=8,
            ColorSpace=pikepdf.Name.DeviceRGB,
            Filter=pikepdf.Name.FlateDecode,
        )
        data, _, _ = ip._one_image_pdf(stream, None, None)
    return data


@pytest.mark.parametrize(
    ("size", "edit_size", "cap"),
    [
        ((1153, 743), (513, 331), 250_000),  # just the source needs bands
        ((1153, 743), (513, 331), 100_000),  # the edit also exceeds the proof cap
        ((139, 142), (76, 108), 10_564),  # half-pixel ties at a row boundary
        ((103, 163), (93, 49), 5_253),  # Pillow applies the vertical filter first
    ],
)
def test_proof_samples_match_the_whole_image(
    monkeypatch: pytest.MonkeyPatch, size: tuple[int, int], edit_size: tuple[int, int], cap: int
) -> None:
    native = Image.new("RGB", size, "white")
    drawing = ImageDraw.Draw(native)
    for x in range(8, native.width - 5, 4):
        drawing.line((x, 4, x + 9, native.height - 5), fill=(43, 107, 161), width=2)
    edited = native.resize(edit_size, Image.Resampling.BOX)

    monkeypatch.setattr(ip, "RENDER_CHECK_MAX_PIXELS", cap)
    render = ip._render_band

    def check_band(page, height, scale, band):
        assert int(page.get_width()) * (band[1] - band[0]) <= cap
        return render(page, height, scale, band)

    monkeypatch.setattr(ip, "_render_band", check_band)

    def sample(image: Image.Image) -> Image.Image:
        with ip._one_page(_image_pdf(image)) as page:
            return ip._sample_proof_page(page, image.size, edit_size)

    reference = sample(native)
    candidate = sample(edited)
    assert reference.width * reference.height <= cap
    assert np.array_equal(reference, edited.resize(reference.size, Image.Resampling.BOX))
    assert np.array_equal(reference, candidate)
