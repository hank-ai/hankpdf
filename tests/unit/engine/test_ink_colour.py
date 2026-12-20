"""Check the ink colours on a generated scan."""

from __future__ import annotations

from PIL import Image, ImageDraw, ImageFont

from hankpdf.engine.ink import split_ink
from hankpdf.engine.mask import build_mask


def _close(a: tuple[int, int, int], b: tuple[int, int, int], tol: int) -> bool:
    return all(abs(x - y) <= tol for x, y in zip(a, b, strict=True))


def test_colour_red_stamp_gets_its_own_layer() -> None:
    img = Image.new("RGB", (1200, 500), "white")
    draw = ImageDraw.Draw(img)
    draw.text((40, 50), "Invoice 4800", fill="black", font=ImageFont.load_default(size=80))
    draw.rectangle([(300, 200), (1100, 450)], outline=(200, 20, 30), width=12)
    draw.text((370, 245), "PAID", fill=(200, 20, 30), font=ImageFont.load_default(size=150))
    split = split_ink(img, build_mask(img, dpi=300), dpi=300)
    colours = [layer.color for layer in split.layers]
    assert len(colours) == 2
    assert any(_close(c, (200, 20, 30), 12) for c in colours), colours
    assert any(_close(c, (0, 0, 0), 12) for c in colours), colours
