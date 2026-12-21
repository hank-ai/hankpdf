#!/usr/bin/env python3
"""Build one PDF for each variant of the page-structure catalog, and its expected image.

The catalog is :func:`hankpdf.engine.variants.catalog`. Each fixture is made
by the real engine functions, in the order that the engine calls them:

1. Draw a synthetic page scene at :data:`RENDER_DPI`: paper or a shaded
   background, ink in one or more colours, picture regions.
2. Make the layers that the router would give the composer: the ink masks
   (:class:`hankpdf.engine.ink.InkLayer`), the background layer
   (:func:`hankpdf.engine.background.build_background`), the picture crops
   (:func:`hankpdf.engine.compose.crop_pictures`).
3. Compose the page with the composer function of the route. For the Flate
   mask coding, the JBIG2 encoder is made unavailable, so the composer
   takes its own Flate fallback. The JPEG storage form of the variant is
   fixed: the threshold of :func:`hankpdf.engine.compose._store_jpeg` is set
   so that the composer always or never stores a JPEG under Flate.
4. Add the invisible text layer (:func:`hankpdf.engine.text_layer.add_text_layer`)
   when the variant has one.
5. Put the composed page on a source page with the rotation and crop box of
   the variant, with :func:`hankpdf.engine.assembly.assemble_output`. A
   verbatim variant goes through the same function without a recomposed page.

The EXPECTED image of a variant is computed from the layers of step 2, not
from a render: the paper colour or the background layer, the picture crops,
then each ink mask in its colour, in the paint order of the composer. An
image layer at a lower resolution than the render is enlarged with bilinear
interpolation. The expected image has the display size of the page (after
the rotation and the crop box) at :data:`RENDER_DPI`.

The in-place family (``INPLACE_FAMILY``) is made another way: a generated
input page goes through ``compress()``, which takes it in place. The
builder checks the form that the engine wrote (the replace or keep reason
in the report and in the worker record, the output stream, its filter
chain, its JPEG frame or predictor, its pixel size) and the expected image
is the pdfium render of the input page at :data:`INPLACE_DPI`.

The module also renders a fixture with pdfium and with macOS Quartz, and
compares the renders with SSIM. Quartz renders through PDFKit (all pages)
and through ``sips`` (only pages without rotation and crop box, see
:func:`sips_applies`). The reader matrix test
(``tests/integration/test_variant_matrix.py``) uses these functions.

Usage::

    uv run python scripts/run_capped.py --max-gb 4 -- \\
        uv run python scripts/make_variant_fixtures.py [--out DIR] [--matrix]

``--matrix`` also renders each fixture in both readers and writes the SSIM
table to ``matrix.json`` in the output directory.
"""

from __future__ import annotations

import argparse
import io
import json
import math
import platform
import struct
import subprocess
import sys
import time
import zlib
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Final
from unittest import mock

import numpy as np
import numpy.typing as npt
import pikepdf
import pypdfium2 as pdfium
import pypdfium2.version as pdfium_version
from PIL import Image, ImageCms, ImageDraw, ImageFont
from skimage.metrics import structural_similarity

from hankpdf import _CHROMA_TO_PIL, CompressOptions, CompressReport, compress
from hankpdf.engine import compose as compose_module
from hankpdf.engine._pdfium import open_document
from hankpdf.engine.assembly import RecomposedPage, assemble_output, page_rotation
from hankpdf.engine.background import build_background
from hankpdf.engine.compose import (
    PlacedPicture,
    compose_blank_page,
    compose_mrc_page,
    compose_photo_only_page,
    compose_text_only_page,
    crop_pictures,
    is_composed_xobject_name,
)
from hankpdf.engine.ink import InkLayer
from hankpdf.engine.inplace import (
    REPLACE_LOSSLESS_TO_QUANTISED,
    ImageUpdate,
    InplaceSettings,
    plan_inplace_page,
    settings_from_options,
)
from hankpdf.engine.ocr import WordBox
from hankpdf.engine.profile import resolve_background_profile
from hankpdf.engine.regions import PictureBox, boxes_mask
from hankpdf.engine.strategy import BACKGROUND_ROUTES, FLAT_PAPER_ROUTES, PageStrategy
from hankpdf.engine.text_layer import add_text_layer
from hankpdf.engine.variants import (
    COMPOSED_FAMILY,
    FULL_IMAGE_ROUTES,
    INK_LAYER_COUNTS,
    INPLACE_FAMILY,
    PNG_PREDICTOR,
    VERBATIM_ROUTE,
    InkStyle,
    InplaceForm,
    Variant,
    catalog,
)

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "tests" / "corpus" / "_generated" / "variants"

#: The DPI of the scene, of the ink masks, of the expected image and of both renders.
RENDER_DPI = 100.0
#: The background layer DPI before a coarse divisor (the engine default is
#: half of the render DPI: 150 for 300).
BG_DPI = RENDER_DPI / 2
#: The picture and photo DPI (the engine default is 200 for a 300 DPI render).
PICTURE_DPI = RENDER_DPI * 2 / 3
#: The visible page in user space, in pixels at RENDER_DPI (432 x 540 pt).
PAGE_W_PX = 600
PAGE_H_PX = 750
#: The margin around the crop box of a crop variant, in pixels (36 pt).
CROP_MARGIN_PX = 50
PAPER = (250, 248, 240)
BLACK_INK = (20, 20, 25)
SSIM_FLOOR = 0.95

_FONT_PX = 20
_LINE_PX = 30
_LINE_TEMPLATE = "Invoice {a} line {b} amount {c}.00 due 2026-03-{d:02d}"
_INVISIBLE_FONT = "/F-HankPDF-Invisible"
_QUARTZ_TIMEOUT_S = 120


def _pt(px: float) -> float:
    """Return a length in points for a length in pixels at RENDER_DPI."""
    return px * 72.0 / RENDER_DPI


# ── The scene ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Scene:
    """The synthetic page content at one size, in pixels at RENDER_DPI."""

    size: tuple[int, int]
    background: Image.Image  # RGB, shaded, for the background routes
    inks: dict[InkStyle, tuple[InkLayer, ...]]  # in paint order (lighter first)
    picture_boxes: tuple[PictureBox, ...]
    picture_raster: Image.Image  # RGB: paper with the pictures in their boxes
    photo: Image.Image  # RGB full-page photo at PICTURE_DPI
    words: tuple[WordBox, ...]


def _font(px: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    return ImageFont.load_default(size=px)


def _blank_mask(size: tuple[int, int]) -> Image.Image:
    return Image.new("1", size, 0)


def _layer(mask: Image.Image, color: tuple[int, int, int]) -> InkLayer:
    arr = np.asarray(mask, dtype=bool)
    return InkLayer(mask=arr, color=color, pixels=int(arr.sum()))


def _text_mask(size: tuple[int, int]) -> tuple[Image.Image, tuple[WordBox, ...]]:
    """Draw the text lines and a heading rule. Return the mask and the word boxes."""
    w, h = size
    mask = _blank_mask(size)
    draw = ImageDraw.Draw(mask)
    font = _font(_FONT_PX)
    left = round(0.06 * w)
    draw.rectangle([(left, round(0.035 * h)), (round(0.94 * w), round(0.035 * h) + 5)], fill=1)
    words: list[WordBox] = []
    y = round(0.06 * h)
    k = 0
    while y + _LINE_PX < 0.5 * h:
        line = _LINE_TEMPLATE.format(a=4800 + 17 * k, b=10 + k, c=100 + 37 * k, d=1 + k % 28)
        draw.text((left, y), line, fill=1, font=font)
        x = float(left)
        for word in line.split(" "):
            x0, y0, x1, y1 = draw.textbbox((x, y), word, font=font)
            words.append(
                WordBox(
                    text=word,
                    x=round(x0),
                    y=round(y0),
                    width=round(x1 - x0),
                    height=round(y1 - y0),
                    confidence=95.0,
                )
            )
            x += draw.textlength(word + " ", font=font)
        y += _LINE_PX
        k += 1
    return mask, tuple(words)


def _stamp_masks(size: tuple[int, int]) -> tuple[Image.Image, Image.Image]:
    """Return a red stamp mask and a blue signature mask that crosses it."""
    w, h = size
    red = _blank_mask(size)
    draw = ImageDraw.Draw(red)
    box = (round(0.50 * w), round(0.18 * h), round(0.88 * w), round(0.30 * h))
    draw.rectangle([box[:2], box[2:]], outline=1, width=5)
    draw.text((box[0] + 18, box[1] + 14), "PAID 2026", fill=1, font=_font(34))
    blue = _blank_mask(size)
    draw = ImageDraw.Draw(blue)
    points = [(round((0.45 + 0.05 * k) * w), round((0.30 - 0.06 * (k % 2)) * h)) for k in range(10)]
    draw.line(points, fill=1, width=3)
    draw.line([(round(0.47 * w), round(0.33 * h)), (round(0.90 * w), round(0.31 * h))], 1, 2)
    return red, blue


def _check_mask(size: tuple[int, int]) -> Image.Image:
    """Return a small check mark near the lower-right corner."""
    w, h = size
    mask = _blank_mask(size)
    draw = ImageDraw.Draw(mask)
    a = (round(0.78 * w), round(0.91 * h))
    b = (round(0.81 * w), round(0.94 * h))
    c = (round(0.86 * w), round(0.88 * h))
    draw.line([a, b, c], fill=1, width=5)
    return mask


def _texture(size: tuple[int, int], *, colour: bool, phase: float) -> Image.Image:
    """Return a smooth, photo-like texture: soft bands, a soft disc, a gradient."""
    w, h = size
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    disc = np.exp(-(((xx - 0.6 * w) / (0.25 * w)) ** 2 + ((yy - 0.4 * h) / (0.3 * h)) ** 2))
    channels = []
    for c in range(3 if colour else 1):
        p = phase + 1.7 * c
        v = (
            120
            + 50 * np.sin(xx / 19.0 + yy / 37.0 + p)
            + 35 * np.cos(yy / 23.0 - p)
            + 60 * disc
            - 30 * (yy / h)
        )
        channels.append(np.clip(v, 0, 255).astype(np.uint8))
    if colour:
        return Image.fromarray(np.stack(channels, axis=-1), "RGB")
    return Image.fromarray(channels[0], "L")


def _picture_boxes(size: tuple[int, int]) -> tuple[PictureBox, ...]:
    w, h = size
    return (
        PictureBox(round(0.55 * w), round(0.56 * h), round(0.92 * w), round(0.80 * h)),
        PictureBox(round(0.08 * w), round(0.60 * h), round(0.42 * w), round(0.86 * h)),
    )


def _shaded_background(size: tuple[int, int]) -> Image.Image:
    """Return a background that is not flat paper: shading, a header band, a highlight.

    The soft shading (12 levels) also makes JPEG 2000 win against JPEG on the smallest
    coarse layer (100 x 125 grey): on a background without it, the
    composer keeps the JPEG stream and the JPEG 2000 variant would not exist.
    """
    w, h = size
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    shade = 12.0 * (np.sin(xx / 53.0 + 0.7) * np.cos(yy / 71.0) + 0.5 * np.sin((xx + yy) / 97.0))
    arr = np.empty((h, w, 3), dtype=np.float32)
    arr[:] = PAPER
    arr += (shade - 14.0 * yy / h)[..., None]
    img = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), "RGB")
    draw = ImageDraw.Draw(img)
    draw.rectangle([(0, round(0.0 * h)), (w, round(0.05 * h))], fill=(226, 228, 222))
    line_y = round(0.06 * h) + 3 * _LINE_PX - 4
    draw.rectangle(
        [(round(0.05 * w), line_y), (round(0.62 * w), line_y + 2 * _LINE_PX)], fill=(255, 238, 140)
    )
    draw.rectangle(
        [(round(0.05 * w), round(0.52 * h)), (round(0.95 * w), round(0.97 * h))],
        fill=(222, 233, 244),
    )
    return img


def make_scene(size: tuple[int, int]) -> Scene:
    """Return the page scene at ``size`` (pixels at RENDER_DPI). It has no randomness."""
    text, words = _text_mask(size)
    red, blue = _stamp_masks(size)
    check = _check_mask(size)
    boxes = _picture_boxes(size)
    inks: dict[InkStyle, tuple[InkLayer, ...]] = {
        "single": (_layer(text, BLACK_INK),),
        "colour": (_layer(text, (25, 50, 150)),),
        "stacked": (
            _layer(red, (200, 30, 30)),
            _layer(blue, (30, 60, 190)),
            _layer(text, BLACK_INK),
        ),
        "cropped": (_layer(check, (20, 140, 60)), _layer(text, BLACK_INK)),
    }
    pictures = Image.new("RGB", size, PAPER)
    colour = True
    for k, box in enumerate(boxes):
        tex = _texture((box.width, box.height), colour=colour, phase=0.9 * k)
        pictures.paste(tex.convert("RGB"), (box.x0, box.y0))
        colour = not colour
    photo_size = (
        round(size[0] * PICTURE_DPI / RENDER_DPI),
        round(size[1] * PICTURE_DPI / RENDER_DPI),
    )
    return Scene(
        size=size,
        background=_shaded_background(size),
        inks=inks,
        picture_boxes=boxes,
        picture_raster=pictures,
        photo=_texture(photo_size, colour=True, phase=0.3).convert("RGB"),
        words=words,
    )


# ── Page geometry ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Geometry:
    """The source page boxes of a variant, in points, and its display size in pixels."""

    media: tuple[float, float, float, float]
    crop: tuple[float, float, float, float] | None
    rotate: int
    display_px: tuple[int, int]

    @property
    def user_px(self) -> tuple[int, int]:
        """Return the media box size in pixels (user space, before the rotation)."""
        return round(self.media[2] / 72 * RENDER_DPI), round(self.media[3] / 72 * RENDER_DPI)


def render_dpi(variant: Variant) -> float:
    """Return the render DPI of ``variant``: INPLACE_DPI for the in-place family, else RENDER_DPI."""
    return INPLACE_DPI if variant.family == INPLACE_FAMILY else RENDER_DPI


def geometry(variant: Variant) -> Geometry:
    """Return the page geometry of ``variant``."""
    if variant.family == INPLACE_FAMILY:
        w, h = INPLACE_PAGE_PT
        return Geometry(
            media=(0.0, 0.0, float(w), float(h)), crop=None, rotate=0, display_px=(w, h)
        )
    margin = CROP_MARGIN_PX if variant.crop else 0
    media = (0.0, 0.0, _pt(PAGE_W_PX + 2 * margin), _pt(PAGE_H_PX + 2 * margin))
    crop = (
        (_pt(margin), _pt(margin), _pt(margin + PAGE_W_PX), _pt(margin + PAGE_H_PX))
        if variant.crop
        else None
    )
    turned = variant.rotate in (90, 270)
    display = (PAGE_H_PX, PAGE_W_PX) if turned else (PAGE_W_PX, PAGE_H_PX)
    return Geometry(media=media, crop=crop, rotate=variant.rotate, display_px=display)


def _flate_image(pdf: pikepdf.Pdf, img: Image.Image) -> pikepdf.Stream:
    rgb = img.convert("RGB")
    return pdf.make_stream(
        zlib.compress(rgb.tobytes(), 6),
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Image,
        Width=rgb.width,
        Height=rgb.height,
        ColorSpace=pikepdf.Name.DeviceRGB,
        BitsPerComponent=8,
        Filter=pikepdf.Name.FlateDecode,
    )


def source_page_pdf(geo: Geometry, image: Image.Image) -> bytes:
    """Return a one-page source PDF: ``image`` over the media box, with the boxes of ``geo``."""
    pdf = pikepdf.new()
    x0, y0, x1, y1 = geo.media
    page = pdf.add_blank_page(page_size=(x1 - x0, y1 - y0))
    page.obj["/MediaBox"] = pikepdf.Array(list(geo.media))
    if geo.crop is not None:
        page.obj["/CropBox"] = pikepdf.Array(list(geo.crop))
    if geo.rotate:
        page.obj["/Rotate"] = geo.rotate
    page.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=_flate_image(pdf, image)))
    page.Contents = pdf.make_stream(
        f"q {x1 - x0:g} 0 0 {y1 - y0:g} {x0:g} {y0:g} cm /Im0 Do Q\n".encode("ascii")
    )
    out = io.BytesIO()
    pdf.save(out, linearize=False, deterministic_id=True)
    return out.getvalue()


def _placeholder(size: tuple[int, int]) -> Image.Image:
    """Return diagonal stripes: the source content that a recomposed page must replace."""
    w, h = size
    yy, xx = np.mgrid[0:h, 0:w]
    stripes = np.where(((xx + yy) // 20) % 2 == 0, 40, 215).astype(np.uint8)
    return Image.fromarray(np.stack([stripes, 255 - stripes, stripes], axis=-1), "RGB")


# ── Expected image ───────────────────────────────────────────────────────


def _enlarge(img: Image.Image, size: tuple[int, int]) -> Image.Image:
    rgb = img.convert("RGB")
    return rgb if rgb.size == size else rgb.resize(size, Image.Resampling.BILINEAR)


def _paint(
    base: Image.Image,
    pictures: Sequence[tuple[PictureBox, Image.Image]],
    inks: Sequence[InkLayer],
) -> Image.Image:
    """Paint the pictures, then each ink mask in its colour, on ``base`` (composer order)."""
    canvas = base.convert("RGB").copy()
    for box, image in pictures:
        canvas.paste(_enlarge(image, (box.width, box.height)), (box.x0, box.y0))
    arr = np.array(canvas)
    for layer in inks:
        arr[layer.mask] = layer.color
    return Image.fromarray(arr, "RGB")


# ── Fixture builders ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class Fixture:
    """One built variant: the output PDF and the image the page must show.

    ``source`` is the input PDF when the engine compressed one (the in-place
    family); each reader then also compares its render of the output with
    its own render of the input. ``region`` is the pixel box (x0, y0, x1, y1)
    of the image under test at RENDER_DPI; the comparisons also score that
    box alone, so a small image is not lost in the page average.
    """

    variant: Variant
    pdf: bytes
    expected: Image.Image
    source: bytes | None = None
    region: tuple[int, int, int, int] | None = None


def _no_jbig2(_mask: Image.Image) -> bytes:
    msg = "jbig2 made unavailable for the Flate mask variant"
    raise FileNotFoundError(msg)


def _clear_boxes(
    layers: tuple[InkLayer, ...], dont_care: npt.NDArray[np.bool_] | None
) -> tuple[InkLayer, ...]:
    """Remove the ink inside the picture boxes, as the router does."""
    if dont_care is None:
        return layers
    out = []
    for layer in layers:
        mask = layer.mask & ~dont_care
        out.append(InkLayer(mask=mask, color=layer.color, pixels=int(mask.sum())))
    return tuple(out)


def _union(layers: Sequence[InkLayer], size: tuple[int, int]) -> Image.Image:
    arr = np.zeros((size[1], size[0]), dtype=bool)
    for layer in layers:
        arr |= layer.mask
    return Image.fromarray(arr).convert("1")


def _compose(variant: Variant, scene: Scene) -> tuple[bytes, Image.Image]:
    """Compose the page of ``variant`` from ``scene``. Return (one-page PDF, expected image)."""
    w, h = scene.size
    page_w, page_h = _pt(w), _pt(h)
    route = variant.route
    codec = variant.codec or "jpeg"
    boxes = scene.picture_boxes[: variant.pictures]
    dont_care = boxes_mask(scene.size, boxes) if boxes else None
    inks = _clear_boxes(scene.inks[variant.ink], dont_care) if variant.ink is not None else ()
    mask = _union(inks, scene.size)
    placed: list[PlacedPicture] = (
        crop_pictures(
            scene.picture_raster,
            boxes,
            render_dpi=RENDER_DPI,
            target_dpi=PICTURE_DPI,
            page_width_pt=page_w,
            page_height_pt=page_h,
        )
        if boxes
        else []
    )
    pictures = [(box, pic.image) for box, pic in zip(boxes, placed, strict=True)]

    if route is PageStrategy.BLANK:
        pdf = compose_blank_page(paper_color=PAPER, page_width_pt=page_w, page_height_pt=page_h)
        expected = Image.new("RGB", scene.size, PAPER)
    elif route in FLAT_PAPER_ROUTES:
        pdf = compose_text_only_page(
            mask=mask,
            foreground_color=BLACK_INK,
            paper_color=PAPER,
            page_width_pt=page_w,
            page_height_pt=page_h,
            pictures=placed,
            picture_codec=codec,
            ink_layers=inks,
        )
        expected = _paint(Image.new("RGB", scene.size, PAPER), pictures, inks)
    elif route in BACKGROUND_ROUTES:
        raster = _paint(scene.background, [], inks)
        if dont_care is not None:
            raster.paste(
                scene.picture_raster.crop((0, 0, w, h)), (0, 0), Image.fromarray(dont_care)
            )
        divisor = variant.bg_divisor or 1
        layer = build_background(
            raster,
            mask=mask,
            source_dpi=RENDER_DPI,
            target_dpi=BG_DPI / divisor,
            dont_care_boxes=dont_care,
        ).image
        if variant.colour == "grayscale":
            layer = layer.convert("L")
        pdf = compose_mrc_page(
            foreground=raster,
            foreground_color=BLACK_INK,
            mask=mask,
            background=layer,
            page_width_pt=page_w,
            page_height_pt=page_h,
            bg_color_mode=variant.colour or "rgb",
            bg_codec=codec,
            pictures=placed,
            ink_layers=inks,
        )
        expected = _paint(_enlarge(layer, scene.size), pictures, inks)
    elif route in FULL_IMAGE_ROUTES:
        photo = scene.photo.convert("L") if variant.colour == "grayscale" else scene.photo
        pdf = compose_photo_only_page(
            raster=photo,
            page_width_pt=page_w,
            page_height_pt=page_h,
            target_dpi=PICTURE_DPI,
            bg_color_mode=variant.colour or "rgb",
            bg_codec=codec,
        )
        expected = _enlarge(photo, scene.size)
    else:
        msg = f"no composer for route {route.value}"
        raise ValueError(msg)

    if variant.text_layer:
        pdf = add_text_layer(
            pdf,
            page_index=0,
            word_boxes=scene.words,
            raster_width_px=w,
            raster_height_px=h,
            page_width_pt=page_w,
            page_height_pt=page_h,
        )
    return pdf, expected


def _turn(img: Image.Image, rotate: int) -> Image.Image:
    """Return ``img`` turned clockwise by ``rotate`` degrees (the display of ``/Rotate``)."""
    return img.rotate(-rotate, expand=True) if rotate else img


def build_composed(variant: Variant) -> Fixture:
    """Build a variant of the composed family (the verbatim route included)."""
    geo = geometry(variant)
    if variant.route is VERBATIM_ROUTE:
        scene = make_scene(geo.user_px)
        scan = _paint(scene.picture_raster, [], scene.inks["single"])
        data, _codes = assemble_output(
            source_page_pdf(geo, scan), password=None, selected=[0], recomposed={}
        )
        margin = CROP_MARGIN_PX if variant.crop else 0
        visible = scan.crop((margin, margin, margin + PAGE_W_PX, margin + PAGE_H_PX))
        return Fixture(variant, data, _turn(visible, variant.rotate))
    scene = make_scene(geo.display_px)
    # The composer stores a JPEG under Flate only when that is smaller. The
    # variant fixes the form: a threshold of -1 always wraps, inf never wraps.
    wrap = -1.0 if variant.jpeg_storage == "flate-dct" else math.inf
    with mock.patch.object(compose_module, "FLATE_WRAP_MIN_SAVING", wrap):
        if variant.mask_coding == "flate":
            with mock.patch.object(compose_module, "encode_1bit_jbig2", _no_jbig2):
                composed, expected = _compose(variant, scene)
        else:
            composed, expected = _compose(variant, scene)
    source = source_page_pdf(geo, _placeholder(geo.user_px))
    data, _codes = assemble_output(
        source,
        password=None,
        selected=[0],
        recomposed={0: RecomposedPage(composed_pdf=composed)},
    )
    return Fixture(variant, data, expected)


# ── In-place family ──────────────────────────────────────────────────────
#
# Each in-place variant is an input page that compress() takes in place: it
# draws vector text and paths over its image, so standard mode never
# rasterizes it. The recipe of a form is the input that makes the engine
# write that form. The recipes were found by a sweep over generated images
# (2026-11-12); the builder asserts the form, so a recipe that stops
# reaching its form fails loudly.

_INPLACE_OPTIONS: Final = {"min_ratio": 0.0, "max_workers": 1}
_DEVICE_SPACES: Final = {1: "/DeviceGray", 3: "/DeviceRGB", 4: "/DeviceCMYK"}
_CMYK_DECODE: Final = (1, 0, 1, 0, 1, 0, 1, 0)
_DEVICE_COMPONENT_COUNT: Final = {"/DeviceGray": 1, "/DeviceRGB": 3, "/DeviceCMYK": 4}
#: A Pillow CMYK JPEG holds inverted samples (the Adobe convention). The
#: ``/Decode`` array above tells a PDF reader so, as Photoshop files do.
#: The in-place family renders at 72 DPI: one point is one device pixel, so
#: an image placed at integer points with one point per sample is drawn
#: sample for sample. At 100 DPI the device box of such an image is not a
#: whole number of pixels after float rounding, and pdfium then draws it one
#: pixel larger (measured 2026-11-12: a 450 x 390 image drawn 451 x 391;
#: Quartz draws it exact). That stretch is a geometry effect, not a decode.
INPLACE_DPI: Final = 72.0
#: The in-place page size in points: it holds a 450-sample image at one point per sample.
INPLACE_PAGE_PT: Final = (540, 600)
#: The top-left corner of the image, in points from the top-left of the page.
_IMAGE_TOP_LEFT_PT: Final = (36, 36)
#: A downsampled image is placed at this DPI (above 1.5 x the 200 DPI target).
_DOWNSAMPLE_PLACEMENT_DPI: Final = 360.0
#: The image of a form variant goes through this resource path.
_FORM_PATH: Final = ("Fm0", "Im0")


@dataclass(frozen=True)
class InplaceInput:
    """The image of an in-place input page, as stream bytes and dictionary entries."""

    data: bytes
    entries: dict[str, Any]
    size_pt: tuple[int, int]  # placed size in whole points (pixels at INPLACE_DPI)
    smask: tuple[bytes, dict[str, Any]] | None = None
    fill: str = ""  # the fill colour of a stencil mask
    form: bool = False
    inline: str = ""  # an inline image instead of an XObject
    icc: bytes = b""  # an ICC profile: the image gets [/ICCBased <profile stream>]


def _s15(value: float) -> bytes:
    """Return an ICC s15Fixed16Number."""
    return struct.pack(">i", round(value * 65536))


def _icc_tag_table(tags: list[tuple[bytes, bytes]]) -> tuple[bytes, bytes]:
    """Return (tag table, tag data) of an ICC profile; each tag starts on 4 bytes."""
    table = struct.pack(">I", len(tags))
    data = b""
    offset = 128 + 4 + 12 * len(tags)
    for signature, body in tags:
        table += signature + struct.pack(">II", offset + len(data), len(body))
        data += body + b"\x00" * (-len(body) % 4)
    return table, data


def grey_icc_profile() -> bytes:
    """Return a small ICC v2 grey display profile: D50 white, a gamma 2.2 tone curve.

    Pillow can make an sRGB profile but no grey profile, and a fixture must
    not read a profile of the operating system, so this one is written here.
    """
    ascii_name = b"hankpdf test grey gamma 2.2\x00"
    desc = (
        b"desc"
        + b"\x00" * 4
        + struct.pack(">I", len(ascii_name))
        + ascii_name
        + b"\x00" * 8  # no Unicode description
        + b"\x00" * 3  # no ScriptCode description
        + b"\x00" * 67
    )
    white = b"XYZ " + b"\x00" * 4 + _s15(0.9642) + _s15(1.0) + _s15(0.8249)
    curve = b"curv" + b"\x00" * 4 + struct.pack(">IH", 1, 0x0233)  # gamma 2.2 as u8Fixed8
    copyright_ = b"text" + b"\x00" * 4 + b"No copyright, generated test data\x00"
    table, data = _icc_tag_table(
        [(b"desc", desc), (b"wtpt", white), (b"kTRC", curve), (b"cprt", copyright_)]
    )
    size = 128 + len(table) + len(data)
    header = (
        struct.pack(">I", size)
        + b"\x00" * 4  # preferred CMM
        + struct.pack(">I", 0x02100000)  # version 2.1
        + b"mntrGRAYXYZ "
        + struct.pack(">6H", 2026, 11, 12, 0, 0, 0)
        + b"acsp"
        + b"\x00" * 4  # platform
        + b"\x00" * 4  # flags
        + b"\x00" * 8  # manufacturer, model
        + b"\x00" * 8  # attributes
        + struct.pack(">I", 0)  # perceptual intent
        + _s15(0.9642)
        + _s15(1.0)
        + _s15(0.8249)
        + b"\x00" * 4  # creator
        + b"\x00" * 44  # profile id and reserved
    )
    profile = header + table + data
    if len(header) != 128 or len(profile) != size:  # noqa: PLR2004 - the ICC header size
        msg = "the grey ICC profile has a wrong layout"
        raise ValueError(msg)
    return profile


def srgb_icc_profile() -> bytes:
    """Return the sRGB ICC profile of LittleCMS (through Pillow), with a fixed header date.

    LittleCMS writes the time of the call into the header (bytes 24 to 35)
    and an MD5 profile ID over the profile (bytes 84 to 99). The fixture
    must be the same on each build, so the date is fixed and the ID is set
    to zero (an ID of zero means "not computed" in the ICC specification).
    """
    profile = bytearray(ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes())
    profile[24:36] = struct.pack(">6H", 2026, 11, 12, 0, 0, 0)
    profile[84:100] = bytes(16)
    return bytes(profile)


def _ramp_image(
    size: tuple[int, int],
    *,
    seed: int,
    channels: int,
    sigma: float,
    chroma_detail: float = 0.0,
    smooth: bool = False,
) -> npt.NDArray[np.uint8]:
    """Return a photo-like image: soft waves, a ripple per channel, seeded noise.

    ``chroma_detail`` adds 2-pixel red and blue stripes (fine colour detail
    that 4:2:0 chroma cannot keep). ``smooth`` drops the ripple and offsets
    each channel instead.
    """
    w, h = size
    rng = np.random.default_rng(seed)
    y, x = np.mgrid[0:h, 0:w].astype(np.float64)
    base = 128 + 60 * np.sin(x / 37.0 + seed) + 50 * np.cos(y / 23.0) + 30 * np.sin((x + y) / 71.0)
    layers = []
    for c in range(channels):
        extra = 10.0 * c if smooth else 25 * np.sin(x / (13.0 + 7 * c))
        layers.append(base + extra + rng.normal(0, sigma, size=base.shape))
    if chroma_detail and channels == 3:  # noqa: PLR2004 - RGB
        stripes = ((x.astype(int) // 2) % 2) * chroma_detail
        layers[0] = layers[0] + stripes
        layers[2] = layers[2] - stripes
    arr: npt.NDArray[np.uint8] = np.clip(np.stack(layers, axis=-1), 0, 255).astype(np.uint8)
    return arr[:, :, 0] if channels == 1 else arr


def _chart(size: tuple[int, int], channels: int) -> npt.NDArray[np.uint8]:
    """Return a flat-colour bar chart (a lossless image: JPEG never wins on it)."""
    w, h = size
    arr = np.full((h, w, 3), 255, dtype=np.uint8)
    for k, colour in enumerate([(200, 40, 40), (40, 120, 200), (60, 170, 60), (240, 180, 20)]):
        top, x0, bar = h // 5 + k * h // 10, w // 8 + k * 2 * (w // 10), w // 10
        arr[top : h - h // 10, x0 : x0 + bar] = colour
    arr[h - h // 10 : h - h // 10 + 3, w // 10 : w - w // 10] = 0
    if channels == 4:  # noqa: PLR2004 - CMYK
        return np.asarray(Image.fromarray(arr).convert("CMYK"))
    return arr


def _text_bits(size: tuple[int, int], seed: int = 0) -> npt.NDArray[np.bool_]:
    """Return a bitonal page image (True is black): rows of glyph-like blocks."""
    w, h = size
    rng = np.random.default_rng(seed)
    black = np.zeros((h, w), dtype=bool)
    for row in range(40, h - 40, 28):
        x = 40
        while x < w - 60:
            gw, gh = int(rng.integers(6, 16)), int(rng.integers(10, 18))
            black[row : row + gh, x : x + gw] = rng.random((gh, gw)) < 0.7  # noqa: PLR2004
            x += gw + int(rng.integers(3, 9))
    return black


def _entries(arr: npt.NDArray[Any], filter_name: str) -> dict[str, Any]:
    components = 1 if arr.ndim == 2 else arr.shape[2]  # noqa: PLR2004 - grey
    return {
        "/Width": arr.shape[1],
        "/Height": arr.shape[0],
        "/BitsPerComponent": 8,
        "/ColorSpace": pikepdf.Name(_DEVICE_SPACES[components]),
        "/Filter": pikepdf.Name(filter_name),
    }


def _jpeg_input(arr: npt.NDArray[np.uint8], quality: int = 95) -> InplaceInput:
    """Return a JPEG image placed at one image pixel per render pixel."""
    cmyk = arr.ndim == 3 and arr.shape[2] == 4  # noqa: PLR2004 - CMYK
    buf = io.BytesIO()
    Image.fromarray(arr, "CMYK" if cmyk else None).save(
        buf, format="JPEG", quality=quality, subsampling=0
    )
    entries = _entries(arr, "/DCTDecode")
    if cmyk:
        entries["/Decode"] = pikepdf.Array(list(_CMYK_DECODE))
    return InplaceInput(buf.getvalue(), entries, (arr.shape[1], arr.shape[0]))


def _flate_input(arr: npt.NDArray[np.uint8], *, level: int = 1, **kwargs: Any) -> InplaceInput:
    """Return a Flate image at one pixel per render pixel.

    Level 1 is a fast level, as a scanner writes it. Level 0 stores the
    samples: a source that a lossless re-encode must beat by its own bytes.
    """
    return InplaceInput(
        zlib.compress(arr.tobytes(), level),
        _entries(arr, "/FlateDecode"),
        (arr.shape[1], arr.shape[0]),
        **kwargs,
    )


def _downsample_size(arr: npt.NDArray[Any]) -> tuple[int, int]:
    scale = INPLACE_DPI / _DOWNSAMPLE_PLACEMENT_DPI
    return round(arr.shape[1] * scale), round(arr.shape[0] * scale)


def _bitonal_input(source: str) -> InplaceInput:
    black = _text_bits((400, 500))
    h, w = black.shape
    if source == "imagemask":
        # A stencil: sample 1 paints (with /Decode [1 0]) in a red fill colour.
        entries = {
            "/Width": w,
            "/Height": h,
            "/ImageMask": True,
            "/Decode": pikepdf.Array([1, 0]),
            "/Filter": pikepdf.Name.FlateDecode,
        }
        data = zlib.compress(np.packbits(black, axis=1).tobytes(), 1)
        return InplaceInput(data, entries, (w, h), fill="0.8 0.1 0.1 rg")
    entries = {
        "/Width": w,
        "/Height": h,
        "/BitsPerComponent": 1,
        "/ColorSpace": pikepdf.Name.DeviceGray,
    }
    if source == "ccitt":
        entries["/Filter"] = pikepdf.Name.CCITTFaxDecode
        entries["/DecodeParms"] = pikepdf.Dictionary(K=-1, Columns=w, Rows=h)
        return InplaceInput(_ccitt_g4(black), entries, (w, h))
    entries["/Filter"] = pikepdf.Name.FlateDecode
    return InplaceInput(zlib.compress(np.packbits(~black, axis=1).tobytes(), 1), entries, (w, h))


def _ccitt_g4(black: npt.NDArray[np.bool_]) -> bytes:
    """Return CCITT G4 data of a bitonal image (one strip, black is 0), through Pillow's libtiff."""
    buf = io.BytesIO()
    Image.fromarray(~black).save(
        buf, format="TIFF", compression="group4", tiffinfo={278: black.shape[0], 262: 0}
    )
    with Image.open(io.BytesIO(buf.getvalue())) as tif:
        tags: Any = tif.tag_v2  # type: ignore[attr-defined]
        offsets, counts = tags[273], tags[279]
    offset = offsets[0] if isinstance(offsets, tuple) else offsets
    count = counts[0] if isinstance(counts, tuple) else counts
    return buf.getvalue()[offset : offset + count]


def _smask_input() -> InplaceInput:
    """Return an RGB photo with an 8-bit soft mask of the same size, placed above 300 DPI."""
    arr = _ramp_image((1800, 1560), seed=8, channels=3, sigma=0)
    yy, xx = np.mgrid[0:1560, 0:1800]
    alpha = np.clip(255 - np.hypot(xx - 900, yy - 780) / 4, 0, 255).astype(np.uint8)
    smask = (zlib.compress(alpha.tobytes(), 1), _entries(alpha, "/FlateDecode"))
    return replace(_flate_input(arr, smask=smask), size_pt=_downsample_size(arr))


def _indexed_input() -> InplaceInput:
    """Return an Indexed image (the in-place path keeps it as it is)."""
    w, h = 450, 390
    index = ((np.arange(w * h) // 7) % 7).astype(np.uint8).reshape(h, w)
    palette = bytes(
        [200, 30, 30, 30, 160, 60, 30, 60, 200, 240, 200, 20, 250, 250, 250, 0, 0, 0, 120, 0, 160]
    )
    entries = {
        "/Width": w,
        "/Height": h,
        "/BitsPerComponent": 8,
        "/ColorSpace": pikepdf.Array(
            [pikepdf.Name.Indexed, pikepdf.Name.DeviceRGB, 6, pikepdf.String(palette)]
        ),
        "/Filter": pikepdf.Name.FlateDecode,
    }
    return InplaceInput(zlib.compress(index.tobytes(), 1), entries, (w, h))


def _inline_input() -> InplaceInput:
    """Return an inline image (the in-place path keeps it as it is), 24 x 16 drawn 100 x 70 pt."""
    small = _ramp_image((24, 16), seed=3, channels=3, sigma=0)
    op = f"BI /W 24 /H 16 /BPC 8 /CS /RGB /F /AHx ID {small.tobytes().hex()}> EI"
    return InplaceInput(b"", {}, (100, 70), inline=op)


def _requantised(colour: str, scan: str, storage: str) -> InplaceInput:
    """Return the JPEG input that reaches one re-quantised form (found by the sweep)."""
    recipes: dict[tuple[str, str, str], dict[str, Any]] = {
        ("grey", "baseline", "dct"): {"size": (64, 48), "seed": 7, "sigma": 2},
        ("grey", "baseline", "flate-dct"): {"size": (40, 32), "seed": 7, "sigma": 1},
        ("grey", "progressive", "dct"): {"size": (120, 100), "seed": 7, "sigma": 2},
        ("grey", "progressive", "flate-dct"): {"size": (450, 390), "seed": 3, "sigma": 1.5},
        ("rgb420", "baseline", "flate-dct"): {"size": (64, 48), "seed": 7, "sigma": 1},
        ("rgb420", "progressive", "dct"): {"size": (240, 200), "seed": 7, "sigma": 4},
        ("rgb420", "progressive", "flate-dct"): {"size": (120, 100), "seed": 7, "sigma": 3},
        ("rgb444", "baseline", "dct"): {"size": (48, 40), "seed": 7, "sigma": 18},
        ("rgb444", "baseline", "flate-dct"): {
            "size": (96, 80),
            "seed": 11,
            "sigma": 3,
            "chroma_detail": 200,
        },
        ("rgb444", "progressive", "dct"): {"size": (120, 100), "seed": 7, "sigma": 7},
        ("rgb444", "progressive", "flate-dct"): {
            "size": (240, 200),
            "seed": 7,
            "sigma": 1,
            "chroma_detail": 60,
        },
        ("cmyk", "baseline", "dct"): {"size": (48, 40), "seed": 5, "sigma": 8},
        ("cmyk", "baseline", "flate-dct"): {
            "size": (450, 390),
            "seed": 5,
            "sigma": 0,
            "smooth": True,
        },
        ("cmyk", "progressive", "dct"): {"size": (120, 100), "seed": 5, "sigma": 8},
    }
    params = dict(recipes[(colour, scan, storage)])
    channels = {"grey": 1, "cmyk": 4}.get(colour, 3)
    return _jpeg_input(_ramp_image(params.pop("size"), channels=channels, **params))


def _downsampled_jpeg_input() -> InplaceInput:
    arr = _ramp_image((1800, 1560), seed=2, channels=3, sigma=1.5)
    return replace(_jpeg_input(arr, quality=60), size_pt=_downsample_size(arr))


def _photo_flate_input(*, form: bool = False) -> InplaceInput:
    return _flate_input(_ramp_image((450, 390), seed=1, channels=3, sigma=1.5), form=form)


#: The inputs of the forms that are not one codec form of one image.
_SPECIAL_INPUTS: Final[dict[str, Callable[[], InplaceInput]]] = {
    "smask-pair-downsampled": _smask_input,
    "form-xobject": lambda: _photo_flate_input(form=True),
    "kept-indexed-colour-space": _indexed_input,
    "kept-inline-image": _inline_input,
    "jpeg-downsampled-rgb": _downsampled_jpeg_input,
    "lossless-to-jpeg-rgb": _photo_flate_input,
}


def _sparse_grey(size: tuple[int, int]) -> npt.NDArray[np.uint8]:
    """Return light paper with 30% random grey samples, and every grey level once in row 0."""
    w, h = size
    rng = np.random.default_rng(4)
    arr = np.full((h, w), 240, dtype=np.uint8)
    hits = rng.random((h, w)) < 0.3  # noqa: PLR2004 - the share of random samples
    arr[hits] = rng.integers(0, 256, size=int(hits.sum()))
    arr[0, :256] = np.arange(256)
    return arr


def _rows_and_ramp(size: tuple[int, int]) -> npt.NDArray[np.uint8]:
    """Return 300 rows that each shift one random colour row by 1 pixel, over a slow ramp band."""
    w, h = size
    rng = np.random.default_rng(43)
    row = np.clip(np.array([140, 120, 100]) + rng.normal(0, 40, size=(w, 3)), 0, 255)
    row = row.astype(np.uint8)
    top = np.stack([np.roll(row, y, axis=0) for y in range(300)])
    x = np.arange(w)
    ramp = np.stack([100 + x // 8, 160 - x // 16, np.full(w, 90)], axis=-1).astype(np.uint8)
    return np.ascontiguousarray(np.concatenate([top, np.repeat(ramp[None], h - 300, axis=0)]))


def _separable_gradient(size: tuple[int, int]) -> npt.NDArray[np.uint8]:
    """Return red along x, green along y, blue constant: 65,536 colours, smooth."""
    w, h = size
    yy, xx = np.mgrid[0:h, 0:w]
    rgb = [xx * 255 // (w - 1), yy * 255 // (h - 1), np.full_like(xx, 128)]
    return np.stack(rgb, axis=-1).astype(np.uint8)


def _lossless_input(form: InplaceForm) -> InplaceInput:
    """Return the Flate input of a lossless (lossless-redeflated) form.

    The rule since the Indexed forms (inplace._best_of_lossless_branch): an
    image with at most 256 colours becomes Indexed when that is smaller, and
    a quantised Indexed form or a JPEG wins when it holds the guard and is
    10% smaller than the best lossless form. Measured 2026-11-12 (Pillow
    13.0.0, standard floors), the sources below stay plain Flate because:

    - grey, no predictor: 30% random samples with all 256 grey levels.
      Plain Flate 86,058 bytes; exact Indexed 86,314 (the same samples plus
      a 256-byte lookup); the smallest JPEG that holds the guard is 87,403
      bytes, above the lossy limit of 77,452. Grey is never quantised.
    - grey, PNG predictor: a soft photo-like ramp (256 levels or fewer; the
      Indexed form is not smaller).
    - RGB, no predictor: rows that shift one random colour row, over a slow
      ramp band, 507 colours. Plain Flate 5,706 bytes (the PNG form is
      larger); quantised to 256 colours it fails the guard (mean SSIM
      0.9842 below 0.985); the smallest JPEG that holds the guard is
      159,422 bytes.
    - RGB, PNG predictor: a separable gradient, 65,536 colours. PNG form
      1,138 bytes (plain 114,073); quantised to 256 colours it fails the
      guard (mean 0.9434, worst luma tile 0.9181); the smallest JPEG that
      holds the guard is 3,726 bytes.
    - CMYK: the row filter compresses the bar chart. Shifted rows with
      a constant black channel compress better without the filter.

    The grey and RGB sources store their samples (Flate level 0), so the
    re-encode is smaller than the source.
    """
    channels = {"grey": 1, "cmyk": 4}.get(form.colour or "", 3)
    size = (450, 390)
    if channels == 4:  # noqa: PLR2004 - CMYK
        if form.predictor == "png":
            return _flate_input(_chart(size, 4))
        rows = _rows_and_ramp(size)
        return _flate_input(np.dstack((rows, np.zeros_like(rows[:, :, 0]))), level=0)
    if channels == 1 and form.predictor == "none":
        return _flate_input(_sparse_grey(size), level=0)
    if channels == 1:
        return _flate_input(_ramp_image(size, seed=7, channels=1, sigma=6))
    if form.predictor == "none":
        return _flate_input(_rows_and_ramp(size), level=0)
    return _flate_input(_separable_gradient(size), level=0)


def _palette(colours: int, channels: int, seed: int = 3) -> npt.NDArray[np.uint8]:
    """Return ``colours`` distinct colours (rows of ``channels`` samples)."""
    if channels == 1:
        return np.linspace(0, 255, colours).astype(np.uint8).reshape(colours, 1)
    rng = np.random.default_rng(seed)
    codes = rng.choice(1 << 24, size=colours, replace=False)
    return np.stack([(codes >> 16) & 255, (codes >> 8) & 255, codes & 255], axis=1).astype(np.uint8)


def _index_pattern(size: tuple[int, int], colours: int, pattern: str) -> npt.NDArray[np.int64]:
    """Return palette indices: "random" (no structure), or "walk", "blocks", "bands".

    "walk": each row is the row above with up to 8 random samples changed,
    so the PNG Up filter leaves few non-zero bytes. "blocks": rectangles.
    "bands": diagonal steps of 9 x 13 pixels (79 indices on a 448 x 390 image).
    """
    w, h = size
    rng = np.random.default_rng(5)
    if pattern == "random":
        return rng.integers(0, colours, size=(h, w))
    if pattern in {"blocks", "bands"}:
        yy, xx = np.mgrid[0:h, 0:w]
        if pattern == "bands":
            return (xx // 9 + yy // 13) % colours
        return ((xx // 37) * 3 + yy // 29) % colours
    row = rng.integers(0, colours, size=w)
    rows = []
    for _ in range(h):
        count = int(rng.integers(0, 9))
        row = row.copy()
        row[rng.integers(0, w, size=count)] = rng.integers(0, colours, size=count)
        rows.append(row)
    return np.stack(rows)


#: The colour count and the index pattern that reach each (bits, predictor)
#: form of an exact Indexed image on a 448 x 390 image (measured 2026-11-12,
#: Pillow 13.0.0). The PNG form wins when the rows repeat with small changes
#: ("walk", "bands"); on "blocks" the plain form won at 4 bits (598 bytes,
#: and the PNG form was larger).
_INDEXED_RECIPES: Final[dict[tuple[int, str], tuple[int, str]]] = {
    (1, "none"): (2, "random"),
    (1, "png"): (2, "walk"),
    (2, "none"): (4, "random"),
    (2, "png"): (4, "walk"),
    (4, "none"): (16, "random"),
    (4, "png"): (16, "walk"),
    (8, "none"): (200, "random"),
    (8, "png"): (200, "bands"),
}


def _soft_mask(size: tuple[int, int]) -> tuple[bytes, dict[str, Any]]:
    """Return an 8-bit radial soft mask of ``size`` (Flate data, dictionary entries)."""
    w, h = size
    yy, xx = np.mgrid[0:h, 0:w]
    alpha = np.clip(255 - np.hypot(xx - w / 2, yy - h / 2) / 2, 0, 255).astype(np.uint8)
    return zlib.compress(alpha.tobytes(), 1), _entries(alpha, "/FlateDecode")


def _screenshot(size: tuple[int, int]) -> npt.NDArray[np.uint8]:
    """Return an anti-aliased screenshot: coloured text on flat panels (more than 256 colours)."""
    w, h = size
    img = Image.new("RGB", size, (246, 247, 250))
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, 0, w, 40], fill=(32, 64, 120))
    draw.rectangle([20, 60, w // 2, h - 20], fill=(255, 255, 255))
    draw.rectangle([w // 2 + 20, 60, w - 20, h // 2], fill=(230, 240, 228))
    font = _font(15)
    draw.text((10, 10), "Dashboard  Reports  Settings", fill=(255, 255, 255), font=font)
    inks = [(20, 20, 20), (200, 30, 30), (30, 110, 200), (20, 140, 70)]
    for k in range(14):
        text = f"Row {k} value {1234 + 37 * k} status ok"
        draw.text((30, 70 + k * 20), text, fill=inks[k % 4], font=font)
    for k in range(6):
        draw.text(
            (w // 2 + 30, 70 + k * 20), f"Item {k}: {k * 11}%", fill=inks[(k + 1) % 4], font=font
        )
    box = [w // 2 + 60, h // 2 + 20, w // 2 + 160, h // 2 + 120]
    draw.ellipse(box, fill=(240, 180, 20), outline=(90, 60, 10), width=3)
    return np.asarray(img)


def _indexed_input(form: InplaceForm) -> InplaceInput:
    """Return the input of an exact or a quantised Indexed form."""
    if form.reason == REPLACE_LOSSLESS_TO_QUANTISED:
        shot = _screenshot((450, 390))
        smask = _soft_mask((450, 390)) if form.smask else None
        icc = srgb_icc_profile() if form.base == "icc3" else b""
        return _flate_input(shot, smask=smask, icc=icc)
    if form.downsampled:
        chart = _chart((1800, 1560), 3)
        return replace(_flate_input(chart), size_pt=_downsample_size(chart))
    if form.smask:
        size = (448, 390)
        arr = _palette(16, 3)[_index_pattern(size, 16, "blocks")]
        return _flate_input(arr, smask=_soft_mask(size))
    colours, pattern = _INDEXED_RECIPES[(form.bits or 2, form.predictor or "none")]
    channels = 1 if form.base in {"grey", "icc1"} else 3
    size = (451 if form.odd_width else 448, 390)
    arr = _palette(colours, channels)[_index_pattern(size, colours, pattern)]
    arr = arr[:, :, 0] if channels == 1 else arr
    icc = {"icc1": grey_icc_profile(), "icc3": srgb_icc_profile()}.get(form.base or "", b"")
    return _flate_input(np.ascontiguousarray(arr), icc=icc)


def inplace_input(form: InplaceForm) -> InplaceInput:
    """Return the input image that makes the engine write ``form``."""
    special = _SPECIAL_INPUTS.get(form.slug)
    if special is not None:
        return special()
    if form.codec == "jbig2" and form.bitonal is not None:
        return _bitonal_input(form.bitonal)
    if form.codec == "flate":
        return _lossless_input(form)
    if form.codec == "indexed":
        return _indexed_input(form)
    if form.scan is not None and form.storage is not None and form.colour is not None:
        return _requantised(form.colour, form.scan, form.storage)
    msg = f"no input recipe for the in-place form {form.slug!r}"
    raise KeyError(msg)


def _image_box_pt(size_pt: tuple[int, int]) -> tuple[float, float, float, float]:
    """Return (x, y, w, h) in points of an image box whose top-left is at _IMAGE_TOP_LEFT_PT."""
    w, h = size_pt
    x0, y0 = _IMAGE_TOP_LEFT_PT
    return float(x0), float(INPLACE_PAGE_PT[1] - y0 - h), float(w), float(h)


def inplace_page_pdf(image: InplaceInput) -> bytes:
    """Return the one-page input PDF: the image, then vector paths and text over it."""
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=INPLACE_PAGE_PT)
    font = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Font,
            Subtype=pikepdf.Name.Type1,
            BaseFont=pikepdf.Name.Helvetica,
            Encoding=pikepdf.Name.WinAnsiEncoding,
        )
    )
    x, y, w, h = _image_box_pt(image.size_pt)
    draw = f"q {image.fill} {w:.4f} 0 0 {h:.4f} {x:.4f} {y:.4f} cm /Im0 Do Q"
    xobjects = pikepdf.Dictionary()
    ops: list[str] = []
    if image.inline:
        ops.append(f"q {w:.4f} 0 0 {h:.4f} {x:.4f} {y:.4f} cm {image.inline} Q")
    else:
        stream = pdf.make_stream(image.data)
        stream["/Type"] = pikepdf.Name.XObject
        stream["/Subtype"] = pikepdf.Name.Image
        for key, value in image.entries.items():
            stream[key] = value
        if image.icc:
            components = _DEVICE_COMPONENT_COUNT[str(image.entries["/ColorSpace"])]
            profile = pdf.make_stream(image.icc)
            profile["/N"] = components
            profile["/Alternate"] = image.entries["/ColorSpace"]
            stream["/ColorSpace"] = pikepdf.Array(
                [pikepdf.Name.ICCBased, pdf.make_indirect(profile)]
            )
        if image.smask is not None:
            smask = pdf.make_stream(image.smask[0])
            smask["/Type"] = pikepdf.Name.XObject
            smask["/Subtype"] = pikepdf.Name.Image
            for key, value in image.smask[1].items():
                smask[key] = value
            stream["/SMask"] = smask
        if image.form:
            form = pdf.make_stream(draw.encode("ascii"))
            form["/Type"] = pikepdf.Name.XObject
            form["/Subtype"] = pikepdf.Name.Form
            form["/BBox"] = pikepdf.Array([0, 0, *INPLACE_PAGE_PT])
            form["/Resources"] = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=stream))
            xobjects["/Fm0"] = form
            ops.append("/Fm0 Do")
        else:
            xobjects["/Im0"] = stream
            ops.append(draw)
    # Vector content that the in-place page keeps: a stroked line and a
    # filled rectangle over the image, and text in and below it.
    ops += [
        "q 0.8 0.1 0.1 RG 3 w 40 100 m 390 470 l S Q",
        "q 0.1 0.3 0.8 rg 300 40 90 50 re f Q",
        "BT /F1 18 Tf 40 60 Td (Native text over the page) Tj ET",
        "BT /F1 14 Tf 60 400 Td (Text over the image 4800) Tj ET",
    ]
    page.obj["/Resources"] = pikepdf.Dictionary(XObject=xobjects, Font=pikepdf.Dictionary(F1=font))
    page.obj["/Contents"] = pdf.make_stream("\n".join(ops).encode("ascii"))
    buf = io.BytesIO()
    pdf.save(buf, deterministic_id=True)
    return buf.getvalue()


def _resolve(page: Any, path: tuple[str, ...]) -> Any:
    """Return the XObject at ``path`` from the page resources, or None."""
    res = page.obj.get("/Resources")
    obj: Any = None
    for name in path:
        xobjects = res.get("/XObject") if res is not None else None
        if xobjects is None or f"/{name}" not in xobjects:
            return None
        obj = xobjects[f"/{name}"]
        res = obj.get("/Resources") or res
    return obj


def _inplace_settings(options: CompressOptions) -> InplaceSettings:
    chroma = _CHROMA_TO_PIL[resolve_background_profile(options)[1]]
    return settings_from_options(options, chroma_subsampling=chroma)


def _same_icc_base(form: InplaceForm, new: Any, old: Any) -> list[str]:
    """Check that an Indexed result on an ICCBased base keeps the source's profile stream."""
    if not (form.base or "").startswith("icc"):
        return []
    new_cs, old_cs = new.get("/ColorSpace"), old.get("/ColorSpace")
    try:
        new_profile, old_profile = new_cs[1][1], old_cs[1]
    except (TypeError, IndexError, KeyError):
        return [f"/ColorSpace {new_cs}: no ICCBased base"]
    problems = []
    if new_profile.read_bytes() != old_profile.read_bytes():
        problems.append("the ICC profile of the base is not the profile of the source")
    if int(new_profile.get("/N")) != int(old_profile.get("/N")):
        problems.append("the /N of the ICC profile changed")
    return problems


def _report_problems(
    form: InplaceForm, report: CompressReport, record: ImageUpdate | None
) -> list[str]:
    """Check the report and the worker record of the image against the form."""
    problems: list[str] = []
    if record is None:
        return ["the in-place plan has no record of the image"]
    if record.reason != form.reason:
        problems.append(f"plan reason {record.reason}, want {form.reason}")
    if form.codec is None:
        if report.image_skip_reasons.get(form.reason, 0) < 1:
            problems.append(f"skip reasons {dict(report.image_skip_reasons)}, want {form.reason}")
        return problems
    if report.strategy_distribution.get("in_place", 0) != 1:
        problems.append(f"strategies {dict(report.strategy_distribution)}, want one in_place page")
    if report.images_replaced_in_place != 1:
        problems.append(f"{report.images_replaced_in_place} images replaced, want 1")
    return problems


def build_inplace(variant: Variant) -> Fixture:
    """Build an in-place variant: compress() its input page and check the claimed form."""
    form = variant.inplace
    if form is None:
        msg = f"{variant.id}: an in-place variant has no form"
        raise ValueError(msg)
    image = inplace_input(form)
    source = inplace_page_pdf(image)
    options = CompressOptions(**_INPLACE_OPTIONS)  # type: ignore[arg-type]
    output, report = compress(source, options)
    path = () if image.inline else (_FORM_PATH if image.form else ("Im0",))
    plan = plan_inplace_page(source, _inplace_settings(options))
    record = next((u for u in plan.updates if u.path == path), None)
    problems = _report_problems(form, report, record)
    with pikepdf.open(io.BytesIO(output)) as out, pikepdf.open(io.BytesIO(source)) as src:
        if path:
            new, old = _resolve(out.pages[0], path), _resolve(src.pages[0], path)
            if new is None:
                problems.append(f"no image at {'/'.join(path)} in the output")
            elif record is not None and record.image is not None:
                if new.read_raw_bytes() != record.image.data:
                    problems.append("the output stream is not the stream of the plan record")
                if form.downsampled and int(new.Width) >= int(old.Width):
                    problems.append(f"width {int(new.Width)}, want below {int(old.Width)}")
                problems.extend(_same_icc_base(form, new, old))
            elif new.read_bytes() != old.read_bytes():
                problems.append("a kept image decodes to other samples")
        elif b" BI " not in b"\n".join(_content_streams(out.pages[0])).replace(b"\n", b" "):
            problems.append("the inline image is gone")
    if problems:
        msg = f"{variant.id}: the engine did not write the claimed form: {problems}"
        raise ValueError(msg)
    expected = _render_bytes(source)
    x0, y0 = _IMAGE_TOP_LEFT_PT
    region = (x0, y0, x0 + image.size_pt[0], y0 + image.size_pt[1])
    return Fixture(variant, output, expected, source=source, region=region)


def _content_streams(page: Any) -> list[bytes]:
    contents = page.obj.get("/Contents")
    if isinstance(contents, pikepdf.Array):
        return [contents[k].read_bytes() for k in range(len(contents))]
    return [contents.read_bytes()] if contents is not None else []


def _render_bytes(pdf_bytes: bytes) -> Image.Image:
    """Render page 1 of ``pdf_bytes`` with pdfium at INPLACE_DPI (the document opens once)."""
    with open_document(pdf_bytes) as pdf:
        image: Image.Image = pdf[0].render(scale=INPLACE_DPI / 72.0).to_pil().convert("RGB")
    return image


#: One fixture builder for each variant family (the EXTENSION POINT: a new
#: family registered in hankpdf.engine.variants adds its builder here).
BUILDERS: dict[str, Callable[[Variant], Fixture]] = {
    COMPOSED_FAMILY: build_composed,
    INPLACE_FAMILY: build_inplace,
}


def build(variant: Variant) -> Fixture:
    """Build ``variant`` and check that the PDF has the structure the variant claims."""
    builder = BUILDERS.get(variant.family)
    if builder is None:
        msg = f"no fixture builder for variant family {variant.family!r}"
        raise KeyError(msg)
    fixture = builder(variant)
    problems = structure_problems(variant, fixture.pdf)
    if problems:
        msg = f"{variant.id}: the fixture does not have the claimed structure: {problems}"
        raise ValueError(msg)
    if fixture.expected.size != geometry(variant).display_px:
        msg = f"{variant.id}: expected image {fixture.expected.size} is not the display size"
        raise ValueError(msg)
    return fixture


# ── Structure check ──────────────────────────────────────────────────────


def _images(page: Any) -> dict[str, Any]:
    resources = page.obj.get("/Resources")
    xobjects = resources.get("/XObject") if resources is not None else None
    if xobjects is None:
        return {}
    return {str(name).removeprefix("/"): xobjects[name] for name in xobjects.keys()}  # noqa: SIM118


def _filter(stream: Any) -> str:
    value = stream.get("/Filter")
    if isinstance(value, pikepdf.Array):
        return " ".join(str(value[k]) for k in range(len(value)))
    return str(value)


def soft_mask_mismatches(pdf_bytes: bytes) -> list[str]:
    """Return each image whose ``/SMask`` has another pixel size (Quartz drops such a mask)."""
    out: list[str] = []
    with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
        for index, page in enumerate(pdf.pages):
            for name, image in _images(page).items():
                smask = image.get("/SMask")
                if smask is None:
                    continue
                size = (int(image.Width), int(image.Height))
                msize = (int(smask.Width), int(smask.Height))
                if size != msize:
                    out.append(f"page {index + 1} /{name}: image {size}, soft mask {msize}")
    return out


def _name_problems(variant: Variant, images: dict[str, Any]) -> list[str]:
    """Check the XObject names: the composer names, and one of each layer the variant has."""
    problems = [f"/{n} is not a composer name" for n in images if not is_composed_xobject_name(n)]
    want_names: set[str] = {f"PIC{k}" for k in range(variant.pictures)}
    if variant.route in BACKGROUND_ROUTES:
        want_names.add("BG")
    if variant.route in FULL_IMAGE_ROUTES:
        want_names.add("IM")
    if variant.ink is not None:
        want_names.add("MASK")
    ink_names = {n for n in images if n.startswith("INK")}
    if set(images) - ink_names != want_names:
        problems.append(f"names {sorted(images)}, want {sorted(want_names)} and INK<k>")
    if variant.ink is not None and len(ink_names) + 1 != INK_LAYER_COUNTS[variant.ink]:
        problems.append(f"{len(ink_names) + 1} ink masks, want {INK_LAYER_COUNTS[variant.ink]}")
    return problems


def _image_problems(variant: Variant, name: str, image: Any) -> list[str]:
    """Check the filter, the colour space and the image-mask flag of one XObject."""
    problems: list[str] = []
    if name in {"BG", "IM"} or name.startswith("PIC"):
        if variant.codec == "jpeg2000":
            want = "/JPXDecode"
        elif variant.jpeg_storage == "flate-dct":
            want = "/FlateDecode /DCTDecode"
        else:
            want = "/DCTDecode"
    else:
        want = "/FlateDecode" if variant.mask_coding == "flate" else "/JBIG2Decode"
        if not bool(image.get("/ImageMask")):
            problems.append(f"/{name} is not an /ImageMask")
    if _filter(image) != want:
        problems.append(f"/{name} filter {_filter(image)}, want {want}")
    if name in {"BG", "IM"}:
        want_cs = "/DeviceGray" if variant.colour == "grayscale" else "/DeviceRGB"
        if str(image.get("/ColorSpace")) != want_cs:
            problems.append(f"/{name} colour space {image.get('/ColorSpace')}, want {want_cs}")
    if name == "BG" and variant.bg_divisor is not None:
        want_w = round(geometry(variant).display_px[0] * BG_DPI / variant.bg_divisor / RENDER_DPI)
        if int(image.Width) != want_w:
            problems.append(f"/BG width {int(image.Width)}, want {want_w}")
    return problems


def _composed_problems(variant: Variant, page: Any) -> list[str]:
    images = _images(page)
    problems = _name_problems(variant, images)
    for name, image in images.items():
        problems.extend(_image_problems(variant, name, image))
    resources = page.obj.get("/Resources")
    fonts = resources.get("/Font") if resources is not None else None
    has_text = fonts is not None and _INVISIBLE_FONT in fonts
    if has_text != variant.text_layer:
        problems.append(f"text layer {has_text}, want {variant.text_layer}")
    return problems


_SOF_SCANS: Final = {0xC0: "baseline", 0xC1: "baseline", 0xC2: "progressive"}
_STANDALONE_MARKERS: Final = frozenset({0xD8, 0x01, *range(0xD0, 0xD8)})


def jpeg_frame(data: bytes) -> tuple[str, tuple[int, ...]] | None:
    """Return (scan, sampling factor byte of each component) from the SOF marker of a JPEG."""
    pos = 2
    while pos + 4 <= len(data):
        if data[pos] != 0xFF:  # noqa: PLR2004 - marker prefix
            pos += 1
            continue
        marker = data[pos + 1]
        if marker in _SOF_SCANS:
            count = data[pos + 9]
            return _SOF_SCANS[marker], tuple(data[pos + 11 + 3 * k] for k in range(count))
        if marker in _STANDALONE_MARKERS or marker == 0xFF:  # noqa: PLR2004 - fill byte
            pos += 1 if marker == 0xFF else 2  # noqa: PLR2004
            continue
        pos += 2 + int.from_bytes(data[pos + 2 : pos + 4], "big")
    return None


_COLOUR_COMPONENTS: Final = {"grey": 1, "rgb": 3, "rgb420": 3, "rgb444": 3, "cmyk": 4}
#: The sampling factor bytes of a 4:2:0 and a 4:4:4 three-component frame.
_CHROMA_SAMPLING: Final = {"rgb420": (0x22, 0x11, 0x11), "rgb444": (0x11, 0x11, 0x11)}


def _jpeg_problems(form: InplaceForm, image: Any, chain: list[str]) -> list[str]:
    raw = image.read_raw_bytes()
    data = zlib.decompress(raw) if chain[:1] == ["/FlateDecode"] else raw
    frame = jpeg_frame(data)
    if frame is None:
        return ["no JPEG frame header"]
    problems: list[str] = []
    scan, sampling = frame
    if form.scan is not None and scan != form.scan:
        problems.append(f"{scan} JPEG, want {form.scan}")
    if form.colour is not None:
        want = _COLOUR_COMPONENTS[form.colour]
        if len(sampling) != want:
            problems.append(f"{len(sampling)} JPEG components, want {want}")
        if form.colour in _CHROMA_SAMPLING and sampling != _CHROMA_SAMPLING[form.colour]:
            problems.append(f"sampling {sampling}, want {_CHROMA_SAMPLING[form.colour]}")
    return problems


def _codec_problems(form: InplaceForm, image: Any) -> list[str]:
    """Check the filter chain and the codec details of the output image."""
    value = image.get("/Filter")
    if isinstance(value, pikepdf.Array):
        chain = [str(value[k]) for k in range(len(value))]
    else:
        chain = [str(value)]
    problems: list[str] = []
    want = form.filters
    if want is not None and tuple(chain) != want:
        problems.append(f"filters {chain}, want {list(want)}")
    if form.codec == "jpeg":
        if chain[-1:] != ["/DCTDecode"]:
            problems.append(f"filters {chain}, want a chain that ends in /DCTDecode")
        else:
            problems.extend(_jpeg_problems(form, image, chain))
    problems.extend(_predictor_problems(form, image))
    if form.codec == "indexed":
        problems.extend(_indexed_problems(form, image))
    if form.codec == "jbig2":
        mask = bool(image.get("/ImageMask"))
        if mask != (form.bitonal == "imagemask"):
            problems.append(f"/ImageMask {mask} for a {form.bitonal} source")
        if not mask and int(image.get("/BitsPerComponent", 0)) != 1:
            problems.append(f"/BitsPerComponent {image.get('/BitsPerComponent')}, want 1")
    return problems


def _predictor_problems(form: InplaceForm, image: Any) -> list[str]:
    """Check /DecodeParms against the claimed predictor (PNG, or none at all)."""
    parms = image.get("/DecodeParms")
    found = parms.get("/Predictor") if isinstance(parms, pikepdf.Dictionary) else None
    predictor = 1 if found is None else int(found)
    if form.predictor == "png" and predictor != PNG_PREDICTOR:
        return [f"/Predictor {predictor}, want {PNG_PREDICTOR}"]
    if form.predictor == "none" and parms is not None:
        return [f"/DecodeParms {parms}, want none"]
    return []


_BASE_NAMES: Final = {"grey": "/DeviceGray", "rgb": "/DeviceRGB"}
_BASE_ICC_N: Final = {"icc1": 1, "icc3": 3}


def _indexed_problems(form: InplaceForm, image: Any) -> list[str]:
    """Check an Indexed output: base, bits, hival, lookup length, row padding."""
    cs = image.get("/ColorSpace")
    if not isinstance(cs, pikepdf.Array) or len(cs) != 4 or str(cs[0]) != "/Indexed":  # noqa: PLR2004
        return [f"/ColorSpace {cs}, want [/Indexed base hival lookup]"]
    problems: list[str] = []
    base, hival, lookup = cs[1], int(cs[2]), bytes(cs[3])
    if form.base in _BASE_NAMES:
        components = 1 if form.base == "grey" else 3
        if str(base) != _BASE_NAMES[form.base]:
            problems.append(f"base {base}, want {_BASE_NAMES[form.base]}")
    elif form.base in _BASE_ICC_N:
        components = _BASE_ICC_N[form.base]
        icc = isinstance(base, pikepdf.Array) and str(base[0]) == "/ICCBased"
        if not icc or int(base[1].get("/N")) != components:
            problems.append(f"base {base}, want [/ICCBased profile] with /N {components}")
    else:
        components = len(lookup) // (hival + 1)
    bits = int(image.get("/BitsPerComponent"))
    if form.bits is not None and bits != form.bits:
        problems.append(f"{bits} bits per index, want {form.bits}")
    if hival + 1 > 1 << bits:
        problems.append(f"hival {hival} does not fit {bits} bits")
    if len(lookup) != (hival + 1) * components:
        problems.append(f"lookup {len(lookup)} bytes, want {(hival + 1) * components}")
    if form.odd_width and (int(image.Width) * bits) % 8 == 0:
        problems.append(f"width {int(image.Width)} at {bits} bits ends on a byte")
    return problems


def _inplace_problems(form: InplaceForm, page: Any) -> list[str]:
    """Check the output page of an in-place variant against its form (output bytes only)."""
    contents = b"\n".join(_content_streams(page))
    problems = [] if b"Tj" in contents and b" S" in contents else ["the vector content is gone"]
    if form.slug == "kept-inline-image":
        return problems
    image = _resolve(page, _FORM_PATH if form.placement == "form" else ("Im0",))
    if image is None:
        return [*problems, "no image at the path of the form"]
    if form.codec is not None:
        problems.extend(_codec_problems(form, image))
    smask = image.get("/SMask")
    if form.smask:
        if smask is None:
            problems.append("the soft mask is gone")
        elif (int(smask.Width), int(smask.Height)) != (int(image.Width), int(image.Height)):
            problems.append("the soft mask has another pixel size")
    return problems


def structure_problems(variant: Variant, pdf_bytes: bytes) -> list[str]:
    """Return how the page of ``pdf_bytes`` differs from the structure ``variant`` claims."""
    problems: list[str] = []
    geo = geometry(variant)
    with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
        if len(pdf.pages) != 1:
            return [f"{len(pdf.pages)} pages"]
        page = pdf.pages[0]
        if page_rotation(page) != variant.rotate:
            problems.append(f"/Rotate {page_rotation(page)}, want {variant.rotate}")
        crop: Any = page.obj.get("/CropBox")
        if (crop is not None) != variant.crop:
            problems.append(f"crop box {crop}, want one: {variant.crop}")
        elif (
            crop is not None
            and geo.crop is not None
            and (tuple(float(v) for v in crop) != geo.crop or geo.crop[:2] == (0.0, 0.0))
        ):
            problems.append(f"crop box {list(crop)}, want {list(geo.crop)} (non-zero origin)")
        if variant.inplace is not None:
            problems.extend(_inplace_problems(variant.inplace, page))
        elif variant.route is VERBATIM_ROUTE:
            images = _images(page)
            if set(images) != {"Im0"} or _filter(images["Im0"]) != "/FlateDecode":
                problems.append(f"verbatim page images {sorted(images)}")
        elif variant.family == COMPOSED_FAMILY:
            problems.extend(_composed_problems(variant, page))
    problems.extend(soft_mask_mismatches(pdf_bytes))
    return problems


# ── Renders and comparison ───────────────────────────────────────────────


def render_pdfium(pdf_path: Path, dpi: float = RENDER_DPI) -> Image.Image:
    """Render page 1 of ``pdf_path`` with pdfium at ``dpi``. The document is opened once."""
    pdf = pdfium.PdfDocument(str(pdf_path))
    try:
        bitmap = pdf[0].render(scale=dpi / 72.0)
        image: Image.Image = bitmap.to_pil().convert("RGB")
        return image
    finally:
        pdf.close()


def quartz_available() -> bool:
    """Return True on macOS, where Quartz (CoreGraphics) can render a PDF."""
    return sys.platform == "darwin"


# PDFKit draws the page with ``drawWithBox:toContext:``. That call applies
# the page's drawing transform (the crop box and ``/Rotate``), as Preview
# does. The pixels go to an sRGB bitmap context, which is the space of
# pdfium's output and of the expected image. JavaScript for Automation
# (``osascript -l JavaScript``) is part of macOS: no new dependency.
_PDFKIT_RENDER_JS = """
ObjC.import('Quartz');
ObjC.import('AppKit');
ObjC.import('CoreGraphics');
function run(argv) {
  var w = parseInt(argv[2], 10), h = parseInt(argv[3], 10);
  var doc = $.PDFDocument.alloc.initWithURL($.NSURL.fileURLWithPath(argv[0]));
  if (doc.isNil()) { throw new Error('PDFKit cannot open ' + argv[0]); }
  var page = doc.pageAtIndex(0);
  var cs = $.CGColorSpaceCreateWithName($.kCGColorSpaceSRGB);
  var ctx = $.CGBitmapContextCreate(null, w, h, 8, 0, cs, $.kCGImageAlphaPremultipliedLast);
  $.CGContextSetRGBFillColor(ctx, 1, 1, 1, 1);
  $.CGContextFillRect(ctx, $.CGRectMake(0, 0, w, h));
  var box = page.boundsForBox($.kPDFDisplayBoxCropBox);
  var rot = Number(page.rotation);
  var pw = box.size.width, ph = box.size.height;
  if (rot === 90 || rot === 270) { var t = pw; pw = ph; ph = t; }
  $.CGContextScaleCTM(ctx, w / pw, h / ph);
  page.drawWithBoxToContext($.kPDFDisplayBoxCropBox, ctx);
  var rep = $.NSBitmapImageRep.alloc.initWithCGImage($.CGBitmapContextCreateImage(ctx));
  var data = rep.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $());
  if (!data.writeToFileAtomically(argv[1], true)) { throw new Error('cannot write ' + argv[1]); }
  return 'ok';
}
"""


def _flatten_png(png_path: Path) -> Image.Image:
    """Load a render, put it on white, and convert it to sRGB from its embedded profile."""
    with Image.open(png_path) as raw:
        raw.load()
        icc = raw.info.get("icc_profile")
        img = raw.convert("RGBA")
    flat = Image.new("RGBA", img.size, (255, 255, 255, 255))
    flat.alpha_composite(img)
    rgb = flat.convert("RGB")
    if icc:
        converted = ImageCms.profileToProfile(
            rgb,
            ImageCms.ImageCmsProfile(io.BytesIO(icc)),
            ImageCms.createProfile("sRGB"),
            renderingIntent=ImageCms.Intent.RELATIVE_COLORIMETRIC,
            outputMode="RGB",
        )
        if converted is None:
            msg = f"colour conversion failed for {png_path}"
            raise RuntimeError(msg)
        rgb = converted
    return rgb


def _run_renderer(cmd: list[str], png_path: Path) -> Image.Image:
    png_path.unlink(missing_ok=True)
    result = subprocess.run(
        cmd, capture_output=True, text=True, timeout=_QUARTZ_TIMEOUT_S, check=False
    )
    if result.returncode != 0 or not png_path.exists():
        msg = f"{cmd[0]} exit {result.returncode}: {result.stderr.strip()}"
        raise RuntimeError(msg)
    return _flatten_png(png_path)


def render_quartz(pdf_path: Path, size: tuple[int, int], png_path: Path) -> Image.Image:
    """Render page 1 of ``pdf_path`` with Quartz through PDFKit, at ``size`` pixels.

    The page is drawn directly at that pixel size, with its crop box and
    its rotation applied.
    """
    script = png_path.parent / "render_pdfkit.js"
    script.write_text(_PDFKIT_RENDER_JS)
    w, h = size
    cmd = [
        "osascript",
        "-l",
        "JavaScript",
        str(script),
        str(pdf_path),
        str(png_path),
        str(w),
        str(h),
    ]
    return _run_renderer(cmd, png_path)


def sips_applies(variant: Variant) -> bool:
    """Return True when ``sips`` shows the page as a reader does.

    ``sips`` (macOS 27.2) does not apply the page's drawing transform: it
    ignores ``/Rotate`` and draws the page at the wrong offset when the crop
    box does not start at the origin of the media box. A verbatim page,
    which the engine does not change, shows the same error, so the error is
    in ``sips`` and not in the engine output. ``sips`` is therefore used
    only for pages without rotation and without a crop box.
    """
    return variant.rotate == 0 and not variant.crop


def render_sips(pdf_path: Path, size: tuple[int, int], png_path: Path) -> Image.Image:
    """Render page 1 of ``pdf_path`` with Quartz through ``sips``, at ``size`` pixels.

    ``sips -z <height> <width>`` draws the page directly at that pixel size
    (it does not scale a 72 DPI bitmap). ``sips`` writes the PNG in the
    Display P3 profile; the pixels are converted to sRGB.
    """
    w, h = size
    cmd = [
        "sips",
        "-s",
        "format",
        "png",
        "-z",
        str(h),
        str(w),
        str(pdf_path),
        "--out",
        str(png_path),
    ]
    return _run_renderer(cmd, png_path)


def ssim_rgb(a: Image.Image, b: Image.Image) -> float:
    """Return the lowest SSIM of the three RGB channels. The sizes must be equal."""
    if a.size != b.size:
        msg = f"size {a.size} is not {b.size}"
        raise ValueError(msg)
    x = np.asarray(a.convert("RGB"))
    y = np.asarray(b.convert("RGB"))
    return min(
        float(structural_similarity(x[..., c], y[..., c], data_range=255))  # type: ignore[no-untyped-call]
        for c in range(3)
    )


_INPUT_SUFFIX: Final = ".input.pdf"


@dataclass
class FixtureStore:
    """Build each variant once and keep its files and its pdfium render."""

    out_dir: Path
    _built: dict[str, Fixture] = field(default_factory=dict)
    _pdfium: dict[str, Image.Image] = field(default_factory=dict)

    def fixture(self, variant: Variant) -> Fixture:
        if variant.id not in self._built:
            fixture = build(variant)
            self.out_dir.mkdir(parents=True, exist_ok=True)
            self.pdf_path(variant).write_bytes(fixture.pdf)
            if fixture.source is not None:
                self.input_path(variant).write_bytes(fixture.source)
            fixture.expected.save(self.expected_path(variant), format="PNG")
            self._built[variant.id] = fixture
        return self._built[variant.id]

    def pdf_path(self, variant: Variant) -> Path:
        return self.out_dir / f"{variant.id}.pdf"

    def expected_path(self, variant: Variant) -> Path:
        return self.out_dir / f"{variant.id}.expected.png"

    def input_path(self, variant: Variant) -> Path:
        """Return the path of the input PDF that the engine compressed (in-place family)."""
        return self.out_dir / f"{variant.id}{_INPUT_SUFFIX}"

    def pdfium(self, variant: Variant) -> Image.Image:
        if variant.id not in self._pdfium:
            self.fixture(variant)
            self._pdfium[variant.id] = render_pdfium(self.pdf_path(variant), render_dpi(variant))
        return self._pdfium[variant.id]

    def quartz(self, variant: Variant) -> Image.Image:
        """Render ``variant`` with Quartz through PDFKit."""
        self.fixture(variant)
        size = geometry(variant).display_px
        return render_quartz(
            self.pdf_path(variant), size, self.out_dir / f"{variant.id}.quartz.png"
        )

    def quartz_input(self, variant: Variant) -> Image.Image:
        """Render the input PDF of ``variant`` with Quartz through PDFKit."""
        self.fixture(variant)
        size = geometry(variant).display_px
        return render_quartz(
            self.input_path(variant), size, self.out_dir / f"{variant.id}.input.quartz.png"
        )

    def sips(self, variant: Variant) -> Image.Image:
        """Render ``variant`` with Quartz through ``sips`` (see :func:`sips_applies`)."""
        self.fixture(variant)
        size = geometry(variant).display_px
        return render_sips(self.pdf_path(variant), size, self.out_dir / f"{variant.id}.sips.png")

    def build_all(self, variants: Iterable[Variant]) -> None:
        """Build every variant and write the manifest of the directory."""
        manifest = {}
        for variant in variants:
            self.fixture(variant)
            manifest[variant.id] = {
                "family": variant.family,
                "lane": variant.lane,
                "probes": list(variant.probes),
            }
        (self.out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")

    def fixture_ids(self) -> set[str]:
        """Return the variant ids that have a PDF in the output directory."""
        return {
            p.name.removesuffix(".pdf")
            for p in self.out_dir.glob("*.pdf")
            if not p.name.endswith(_INPUT_SUFFIX)
        }

    def input_ids(self) -> set[str]:
        """Return the variant ids that have an input PDF in the output directory."""
        return {p.name.removesuffix(_INPUT_SUFFIX) for p in self.out_dir.glob(f"*{_INPUT_SUFFIX}")}

    def expected_ids(self) -> set[str]:
        """Return the variant ids that have an expected image in the output directory."""
        return {p.name.removesuffix(".expected.png") for p in self.out_dir.glob("*.expected.png")}


def tool_versions() -> dict[str, str]:
    """Return the versions of the two renderers."""
    out = {
        "pypdfium2": str(pdfium_version.PYPDFIUM_INFO),
        "pdfium": str(pdfium_version.PDFIUM_INFO),
        "python": platform.python_version(),
    }
    if quartz_available():
        build_id = subprocess.run(
            ["sw_vers", "-buildVersion"], capture_output=True, text=True, check=False
        ).stdout.strip()
        out["macos"] = f"{platform.mac_ver()[0]} ({build_id})"
    return out


#: The image-region checks of the in-place family compare the two readers
#: with each other, not with a fixed floor: the engine chooses the loss of a
#: re-encoded image (its own guard), and a reader difference that the input
#: page already has (CMYK conversion) is not one that the engine makes.
#: LOSS_PARITY_TOLERANCE: the loss of the output against the input must be
#: the same in both readers to within this SSIM. AGREEMENT_TOLERANCE: the
#: readers may disagree on the output image by at most this SSIM more than
#: they disagree on the input image.
LOSS_PARITY_TOLERANCE: Final = 0.02
AGREEMENT_TOLERANCE: Final = 0.02


@dataclass(frozen=True)
class Check:
    """One reader comparison: an SSIM value and the minimum it must reach."""

    name: str
    value: float
    minimum: float

    @property
    def passed(self) -> bool:
        """Return True when the value reaches the minimum."""
        return self.value >= self.minimum


def _region_checks(store: FixtureStore, variant: Variant, quartz: Image.Image) -> list[Check]:
    """Return the image-region checks of a variant that has an input and a region."""
    fixture = store.fixture(variant)
    box = fixture.region
    if box is None or fixture.source is None:
        return []
    p_out, p_in = store.pdfium(variant).crop(box), fixture.expected.crop(box)
    q_out, q_in = quartz.crop(box), store.quartz_input(variant).crop(box)
    loss_pdfium, loss_quartz = ssim_rgb(p_out, p_in), ssim_rgb(q_out, q_in)
    agree_in = ssim_rgb(q_in, p_in)
    return [
        Check(
            "loss parity (image): 1 - |Quartz loss - pdfium loss|",
            1.0 - abs(loss_quartz - loss_pdfium),
            1.0 - LOSS_PARITY_TOLERANCE,
        ),
        Check(
            "Quartz vs pdfium (image), against their input agreement",
            ssim_rgb(q_out, p_out),
            min(SSIM_FLOOR, agree_in) - AGREEMENT_TOLERANCE,
        ),
    ]


def reader_checks(store: FixtureStore, variant: Variant, reader: str) -> list[Check]:
    """Return the checks of one reader (``"pdfium"`` or ``"quartz"``) for ``variant``.

    pdfium: its render against the expected image. Quartz: its PDFKit render
    against the expected image and against the pdfium render; for the
    in-place family also against its own render of the input, and the
    image-region checks (:data:`LOSS_PARITY_TOLERANCE`); the ``sips`` render
    against the expected image where :func:`sips_applies`. Each full-page
    SSIM must reach :data:`SSIM_FLOOR`.
    """
    fixture = store.fixture(variant)
    pdfium_out = store.pdfium(variant)
    pairs: dict[str, tuple[Image.Image, Image.Image]] = {}
    extra: list[Check] = []
    if reader == "pdfium":
        pairs["pdfium vs expected"] = (pdfium_out, fixture.expected)
    elif reader == "quartz":
        quartz = store.quartz(variant)
        pairs["Quartz vs expected"] = (quartz, fixture.expected)
        pairs["Quartz vs pdfium"] = (quartz, pdfium_out)
        if fixture.source is not None:
            pairs["Quartz vs Quartz input"] = (quartz, store.quartz_input(variant))
        if sips_applies(variant):
            pairs["sips vs expected"] = (store.sips(variant), fixture.expected)
        extra = _region_checks(store, variant, quartz)
    else:
        msg = f"unknown reader {reader!r}"
        raise ValueError(msg)
    checks = [Check(name, ssim_rgb(a, b), SSIM_FLOOR) for name, (a, b) in pairs.items()]
    return checks + extra


def run_matrix(store: FixtureStore, variants: Sequence[Variant]) -> list[dict[str, Any]]:
    """Render every variant in both readers. Return one row of checks per variant."""
    rows: list[dict[str, Any]] = []
    readers = ("pdfium", "quartz") if quartz_available() else ("pdfium",)
    for variant in variants:
        t0 = time.monotonic()
        checks = [c for reader in readers for c in reader_checks(store, variant, reader)]
        row: dict[str, Any] = {
            "id": variant.id,
            "lane": variant.lane,
            "checks": {c.name: [round(c.value, 4), round(c.minimum, 4)] for c in checks},
            "failed": [c.name for c in checks if not c.passed],
            "seconds": round(time.monotonic() - t0, 2),
        }
        rows.append(row)
        low = min(c.value for c in checks)
        print(f"{variant.id:<72} lowest {low:.4f} failed {len(row['failed'])}", flush=True)
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=Path, default=OUT_DIR, help="output directory")
    parser.add_argument("--matrix", action="store_true", help="render and compare each fixture")
    parser.add_argument("--only", action="append", default=[], help="build only this variant id")
    args = parser.parse_args(argv)
    variants = [v for v in catalog() if not args.only or v.id in args.only]
    store = FixtureStore(args.out)
    t0 = time.monotonic()
    store.build_all(variants)
    print(f"built {len(variants)} fixtures in {time.monotonic() - t0:.1f}s: {args.out}")
    if args.matrix:
        rows = run_matrix(store, variants)
        report = {"versions": tool_versions(), "ssim_floor": SSIM_FLOOR, "rows": rows}
        (args.out / "matrix.json").write_text(json.dumps(report, indent=2) + "\n")
        low = [r["id"] for r in rows if r["failed"]]
        print(f"variants with a failed check: {low or 'none'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
