"""Tests for hankpdf.engine.compose — build a MRC PDF page.

Assembles (mask, foreground, background, page_size) into a single-page PDF.
Uses pikepdf. Output is raw PDF bytes.

Roundtrip test: open the output with pypdfium2 and rasterize it; assert
visible content (foreground ink appears dark, background matches where no
ink).
"""

from __future__ import annotations

import numpy as np
import pypdfium2 as pdfium
from PIL import Image

from hankpdf.engine.compose import compose_mrc_page


def _black_blob_foreground(width: int = 600, height: int = 600) -> Image.Image:
    arr = np.zeros((height, width), dtype=bool)
    arr[200:400, 200:400] = True
    return Image.fromarray(arr).convert("1")


def _blank_background(width: int = 300, height: int = 300) -> Image.Image:
    return Image.new("RGB", (width, height), color=(240, 235, 220))  # cream


def _blank_mask(width: int = 600, height: int = 600) -> Image.Image:
    arr = np.zeros((height, width), dtype=bool)
    arr[200:400, 200:400] = True
    return Image.fromarray(arr).convert("1")


def test_compose_returns_bytes() -> None:
    fg = _black_blob_foreground()
    mask = _blank_mask()
    bg = _blank_background()
    out = compose_mrc_page(
        foreground=fg,
        foreground_color=(0, 0, 0),
        mask=mask,
        background=bg,
        page_width_pt=612.0,
        page_height_pt=792.0,
    )
    assert isinstance(out, bytes)
    assert out.startswith(b"%PDF-")


def test_compose_output_is_single_page() -> None:
    fg = _black_blob_foreground()
    mask = _blank_mask()
    bg = _blank_background()
    out = compose_mrc_page(
        foreground=fg,
        foreground_color=(0, 0, 0),
        mask=mask,
        background=bg,
        page_width_pt=612.0,
        page_height_pt=792.0,
    )
    pdf = pdfium.PdfDocument(out)
    try:
        assert len(pdf) == 1
    finally:
        pdf.close()


def test_compose_page_size_matches_requested() -> None:
    fg = _black_blob_foreground()
    mask = _blank_mask()
    bg = _blank_background()
    out = compose_mrc_page(
        foreground=fg,
        foreground_color=(0, 0, 0),
        mask=mask,
        background=bg,
        page_width_pt=612.0,
        page_height_pt=792.0,
    )
    pdf = pdfium.PdfDocument(out)
    try:
        w, h = pdf[0].get_size()
        assert round(w) == 612
        assert round(h) == 792
    finally:
        pdf.close()


def test_compose_rasterized_output_has_dark_ink_in_masked_region() -> None:
    """Round-trip: compose, rasterize, verify foreground ink is visible and dark."""
    fg = _black_blob_foreground()
    mask = _blank_mask()
    bg = _blank_background()
    out = compose_mrc_page(
        foreground=fg,
        foreground_color=(0, 0, 0),
        mask=mask,
        background=bg,
        page_width_pt=612.0,
        page_height_pt=792.0,
    )
    pdf = pdfium.PdfDocument(out)
    try:
        page = pdf[0]
        bitmap = page.render(scale=100 / 72)  # 100 DPI
        img = bitmap.to_pil().convert("RGB")
    finally:
        pdf.close()

    arr = np.asarray(img, dtype=np.int16)
    # At the center of the page (where the blob sits in user coordinates),
    # expect dark foreground.
    cy, cx = arr.shape[0] // 2, arr.shape[1] // 2
    center_sample = arr[cy - 10 : cy + 10, cx - 10 : cx + 10].mean(axis=(0, 1))
    assert center_sample.mean() < 100, (
        f"expected dark foreground in masked region; got RGB {center_sample}"
    )


def test_compose_rasterized_output_has_background_where_no_ink() -> None:
    fg = _black_blob_foreground()
    mask = _blank_mask()
    bg = _blank_background()
    out = compose_mrc_page(
        foreground=fg,
        foreground_color=(0, 0, 0),
        mask=mask,
        background=bg,
        page_width_pt=612.0,
        page_height_pt=792.0,
    )
    pdf = pdfium.PdfDocument(out)
    try:
        page = pdf[0]
        img = page.render(scale=100 / 72).to_pil().convert("RGB")
    finally:
        pdf.close()
    arr = np.asarray(img, dtype=np.int16)
    # A corner pixel (well outside the central blob) should be the cream bg.
    corner = arr[10, 10]
    assert corner.mean() > 180, f"expected cream bg at corner; got RGB {corner}"


def test_compose_output_has_no_fg_xobject_when_using_imagemask() -> None:
    """With the /ImageMask optimization, the mask is painted directly in the
    ink color — no separate foreground image XObject is needed."""
    import io

    import pikepdf

    fg = _black_blob_foreground()
    mask = _blank_mask()
    bg = _blank_background()
    out = compose_mrc_page(
        foreground=fg,
        foreground_color=(0, 0, 0),
        mask=mask,
        background=bg,
        page_width_pt=612.0,
        page_height_pt=792.0,
    )
    with pikepdf.open(io.BytesIO(out)) as pdf_obj:
        page = pdf_obj.pages[0]
        xobjects = page.Resources.get("/XObject")
        assert xobjects is not None
        names = {str(k) for k in xobjects}
        # Background must be present.
        assert "/BG" in names
        # /FG as a separate foreground image XObject must NOT exist — the
        # mask XObject (/MASK) carries the foreground via /ImageMask.
        assert "/FG" not in names


# ---------- bg_color_mode (Task 3) ----------

import io  # noqa: E402
import zlib  # noqa: E402

import pikepdf  # noqa: E402


def test_mrc_uses_devicegray_when_bg_color_mode_is_grayscale() -> None:
    """bg_color_mode='grayscale' → DeviceGray JPEG in the output PDF."""
    arr = np.full((300, 300, 3), 240, dtype=np.uint8)
    bg = Image.fromarray(arr)
    fg = _black_blob_foreground()
    mask = _blank_mask()
    out = compose_mrc_page(
        foreground=fg,
        foreground_color=(0, 0, 0),
        mask=mask,
        background=bg,
        page_width_pt=612.0,
        page_height_pt=792.0,
        bg_color_mode="grayscale",
    )
    with pikepdf.open(io.BytesIO(out)) as pdf:
        bg_xobj = pdf.pages[0].Resources.XObject["/BG"]
        assert str(bg_xobj.stream_dict.get("/ColorSpace")) == "/DeviceGray"


def test_mrc_uses_devicergb_when_bg_color_mode_is_rgb() -> None:
    """bg_color_mode='rgb' → DeviceRGB even on a gray-looking bg."""
    arr = np.full((300, 300, 3), 240, dtype=np.uint8)
    bg = Image.fromarray(arr)
    fg = _black_blob_foreground()
    mask = _blank_mask()
    out = compose_mrc_page(
        foreground=fg,
        foreground_color=(0, 0, 0),
        mask=mask,
        background=bg,
        page_width_pt=612.0,
        page_height_pt=792.0,
        bg_color_mode="rgb",
    )
    with pikepdf.open(io.BytesIO(out)) as pdf:
        bg_xobj = pdf.pages[0].Resources.XObject["/BG"]
        assert str(bg_xobj.stream_dict.get("/ColorSpace")) == "/DeviceRGB"


def test_mrc_default_bg_color_mode_is_rgb() -> None:
    """Default preserves existing RGB behavior; caller explicitly opts into grayscale."""
    arr = np.full((300, 300, 3), 240, dtype=np.uint8)
    bg = Image.fromarray(arr)
    fg = _black_blob_foreground()
    mask = _blank_mask()
    out = compose_mrc_page(
        foreground=fg,
        foreground_color=(0, 0, 0),
        mask=mask,
        background=bg,
        page_width_pt=612.0,
        page_height_pt=792.0,
    )
    with pikepdf.open(io.BytesIO(out)) as pdf:
        bg_xobj = pdf.pages[0].Resources.XObject["/BG"]
        assert str(bg_xobj.stream_dict.get("/ColorSpace")) == "/DeviceRGB"


# ---------- bg_codec (Task 7) ----------


def _openjpeg_available() -> bool:
    """Probe Pillow's JPEG2000 encoder using the SAME parameters compose uses.

    Old Pillow-SIMD builds have OpenJPEG but not quality_mode='rates' — a
    probe that only checks `format="JPEG2000"` passes, but the real encode
    raises TypeError. Use the exact params here.
    """
    import io as _io

    try:
        buf = _io.BytesIO()
        Image.new("RGB", (4, 4)).save(
            buf,
            format="JPEG2000",
            quality_mode="rates",
            quality_layers=[25],
        )
    except (OSError, KeyError, TypeError):
        return False
    return True


import pytest  # noqa: E402


@pytest.mark.skipif(
    not _openjpeg_available(),
    reason="Pillow build lacks OpenJPEG — bg_codec='jpeg2000' falls back to JPEG",
)
def test_compose_mrc_jpeg2000_bg_option() -> None:
    """Select JPEG 2000 when it saves bytes at the required quality."""
    fg = _black_blob_foreground()
    mask = _blank_mask()
    bg = _natural_image("RGB", (300, 300))
    out = compose_mrc_page(
        foreground=fg,
        foreground_color=(0, 0, 0),
        mask=mask,
        background=bg,
        page_width_pt=612.0,
        page_height_pt=792.0,
        bg_codec="jpeg2000",
    )
    with pikepdf.open(io.BytesIO(out)) as pdf:
        bg_xobj = pdf.pages[0].Resources.XObject["/BG"]
        assert str(bg_xobj.stream_dict.get("/Filter")) == "/JPXDecode"


def test_bg_jpeg_quality_affects_output_size() -> None:
    """Lower JPEG quality reduces the size of a textured background."""
    bg = _natural_image("RGB", (300, 300))
    fg = _black_blob_foreground()
    mask = _blank_mask()
    out_hi = compose_mrc_page(
        foreground=fg,
        foreground_color=(0, 0, 0),
        mask=mask,
        background=bg,
        page_width_pt=612.0,
        page_height_pt=792.0,
        bg_jpeg_quality=80,
    )
    out_lo = compose_mrc_page(
        foreground=fg,
        foreground_color=(0, 0, 0),
        mask=mask,
        background=bg,
        page_width_pt=612.0,
        page_height_pt=792.0,
        bg_jpeg_quality=20,
    )
    assert len(out_lo) < len(out_hi)


def test_bg_chroma_subsampling_affects_output_size() -> None:
    """4:2:0 subsampling produces smaller JPEG than 4:4:4 on color content."""
    rng = np.random.default_rng(seed=5)
    bg = Image.fromarray(rng.integers(0, 256, size=(600, 600, 3), dtype=np.uint8))
    fg = _black_blob_foreground()
    mask = _blank_mask()
    out_444 = compose_mrc_page(
        foreground=fg,
        foreground_color=(0, 0, 0),
        mask=mask,
        background=bg,
        page_width_pt=612.0,
        page_height_pt=792.0,
        bg_subsampling=0,
    )
    out_420 = compose_mrc_page(
        foreground=fg,
        foreground_color=(0, 0, 0),
        mask=mask,
        background=bg,
        page_width_pt=612.0,
        page_height_pt=792.0,
        bg_subsampling=2,
    )
    assert len(out_420) < len(out_444)


def test_jpeg2000_produces_smaller_bg_than_jpeg_on_paper_texture() -> None:
    """JPEG2000 must produce a strictly smaller output than JPEG on paper
    texture when available — otherwise the option is not worth wiring.
    Skip (via equality fallthrough) if OpenJPEG is unavailable: compose
    falls back to JPEG and both outputs equal by construction.
    """
    arr = np.full((600, 600, 3), 240, dtype=np.uint8)
    rng = np.random.default_rng(seed=1)
    noise = rng.integers(-15, 16, size=arr.shape, dtype=np.int16)
    arr = np.clip(arr.astype(np.int16) + noise, 0, 255).astype(np.uint8)
    bg = Image.fromarray(arr)
    fg = _black_blob_foreground()
    mask = _blank_mask()

    out_jpeg = compose_mrc_page(
        foreground=fg,
        foreground_color=(0, 0, 0),
        mask=mask,
        background=bg,
        page_width_pt=612.0,
        page_height_pt=792.0,
        bg_codec="jpeg",
    )
    out_jpx = compose_mrc_page(
        foreground=fg,
        foreground_color=(0, 0, 0),
        mask=mask,
        background=bg,
        page_width_pt=612.0,
        page_height_pt=792.0,
        bg_codec="jpeg2000",
    )
    if out_jpeg != out_jpx:
        assert len(out_jpx) < len(out_jpeg) * 0.95, (
            f"JPEG2000 must be >=5% smaller when available: "
            f"jpeg={len(out_jpeg):,}, jpx={len(out_jpx):,}"
        )


# ---------------------------------------------------------------------------
# JPEG 2000 settings and quality matching
# ---------------------------------------------------------------------------

from hankpdf.engine import compose as compose_mod  # noqa: E402

needs_openjpeg = pytest.mark.skipif(
    not _openjpeg_available(),
    reason="Pillow build lacks OpenJPEG",
)


def _cod_fields(jp2: bytes) -> tuple[int, int]:
    """Return (MCT flag, wavelet transform) from the COD marker of a JPEG 2000 stream.

    Walks the main-header marker segments from SOC. In the COD segment the
    MCT flag is the fourth SGcod byte and the transform is the fifth SPcod
    byte: 0 means the irreversible 9-7 wavelet, 1 the reversible 5-3.
    """
    soc = jp2.find(b"\xff\x4f\xff\x51")
    assert soc >= 0, "no JPEG 2000 codestream found"
    pos = soc + 2
    while pos + 4 <= len(jp2):
        marker = jp2[pos : pos + 2]
        length = int.from_bytes(jp2[pos + 2 : pos + 4], "big")
        if marker == b"\xff\x52":
            return jp2[pos + 8], jp2[pos + 13]
        if marker == b"\xff\x90":  # SOT: the main header ended
            break
        pos += 2 + length
    msg = "no COD marker in the main header"
    raise AssertionError(msg)


def _natural_image(mode: str = "RGB", size: tuple[int, int] = (320, 240)) -> Image.Image:
    """Smooth gradients, soft shapes and mild texture: a stand-in for a scan background."""
    w, h = size
    yy, xx = np.mgrid[0:h, 0:w]
    base = 200 + 30 * np.sin(xx / 37.0) + 20 * np.cos(yy / 23.0)
    rng = np.random.default_rng(seed=7)
    tex = rng.normal(0, 3, size=(h, w))
    chans = [np.clip(base + tex + k * 6, 0, 255).astype(np.uint8) for k in range(3)]
    rgb = Image.fromarray(np.dstack(chans))
    return rgb if mode == "RGB" else rgb.convert("L")


def _stored_jpeg(data: bytes, filt: object) -> bytes | None:
    """Return the JPEG stream of a stored JPEG layer (plain or under Flate), else None."""
    if str(filt) == "/DCTDecode":
        return data
    if isinstance(filt, pikepdf.Array) and [str(f) for f in filt] == [
        "/FlateDecode",
        "/DCTDecode",
    ]:
        return zlib.decompress(data)
    return None


@needs_openjpeg
def test_jpeg2000_lossy_uses_irreversible_wavelet_and_mct_for_rgb() -> None:
    data = compose_mod._jpeg2000_bytes(_natural_image("RGB"), rate=40.0)
    assert data is not None
    mct, transform = _cod_fields(data)
    assert mct == 1, "RGB input must use the multiple component transform"
    assert transform == 0, "lossy coding must use the irreversible 9-7 wavelet"


@needs_openjpeg
def test_jpeg2000_lossy_gray_has_no_component_transform() -> None:
    data = compose_mod._jpeg2000_bytes(_natural_image("L"), rate=40.0)
    assert data is not None
    mct, transform = _cod_fields(data)
    assert mct == 0
    assert transform == 0


@needs_openjpeg
@pytest.mark.parametrize("mode", ["RGB", "L"])
@pytest.mark.parametrize("subsampling", [0, 2])
def test_jpeg2000_match_is_never_larger_and_never_worse_than_jpeg(
    mode: str, subsampling: int
) -> None:
    """The two guarantees of the matcher hold by construction."""
    img = _natural_image(mode)
    jpeg = compose_mod._jpeg_bytes(img, 55, subsampling=subsampling)
    data, filt = compose_mod._encode_bg(
        img, bg_codec="jpeg2000", jpeg_quality=55, subsampling=subsampling
    )
    if _stored_jpeg(data, filt) is not None:
        assert _stored_jpeg(data, filt) == jpeg  # JPEG 2000 did not win; the JPEG is kept
        return
    assert str(filt) == "/JPXDecode"
    assert len(data) <= len(jpeg)
    with Image.open(io.BytesIO(jpeg)) as dec:
        jpeg_psnr = compose_mod._psnr_db(img, dec)
    jpx_psnr = compose_mod._jpeg2000_psnr(img, data)
    assert jpx_psnr is not None
    assert jpx_psnr >= jpeg_psnr - compose_mod._PSNR_MATCH_TOLERANCE_DB


@needs_openjpeg
@pytest.mark.parametrize("size", [(16, 16), (24, 24), (40, 30)])
def test_jpeg2000_match_is_never_larger_than_jpeg_on_a_small_image(
    size: tuple[int, int],
) -> None:
    """Keep the smaller JPEG if the JPEG 2000 header exceeds its size.

    OpenJPEG does not hit the requested rate on a small image. At the
    JPEG's own size it wrote 256 to 260 bytes where the JPEG stream had
    166 to 189 (measured 2026-11-11). The matcher must then keep the JPEG.
    """
    img = _natural_image("L", size)
    jpeg = compose_mod._jpeg_bytes(img, 45)
    data, filt = compose_mod._encode_bg(img, bg_codec="jpeg2000", jpeg_quality=45)
    assert len(data) <= len(jpeg)
    if str(filt) != "/JPXDecode":
        assert _stored_jpeg(data, filt) == jpeg


@needs_openjpeg
def test_jpeg2000_flat_image_is_matched_losslessly() -> None:
    """Keep every pixel when the reference JPEG is exact."""
    img = Image.new("RGB", (120, 90), (240, 240, 240))
    data, filt = compose_mod._encode_bg(
        img, bg_codec="jpeg2000", jpeg_quality=55, jpeg_encoder="pillow"
    )
    # Both the wrapped JPEG and the lossless JPEG 2000 must preserve the pixels.
    stored = _stored_jpeg(data, filt)
    if stored is None:
        assert str(filt) == "/JPXDecode"
    with Image.open(io.BytesIO(data if stored is None else stored)) as dec:
        assert np.array_equal(np.asarray(dec.convert("RGB")), np.asarray(img))


def test_encode_bg_keeps_jpeg_when_jpeg2000_does_not_win(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    img = _natural_image("RGB")
    monkeypatch.setattr(compose_mod, "_jpeg2000_matched", lambda _image, _jpeg: None)
    data, filt = compose_mod._encode_bg(img, bg_codec="jpeg2000", jpeg_quality=55)
    assert _stored_jpeg(data, filt) == compose_mod._jpeg_bytes(img, 55)


def test_store_jpeg_wraps_a_flat_layer_under_flate() -> None:
    """Flate compresses repeated codes in a flat JPEG layer."""
    jpeg = compose_mod._jpeg_bytes(Image.new("RGB", (800, 600), (240, 236, 228)), 55)
    data, filt = compose_mod._store_jpeg(jpeg)
    assert [str(f) for f in filt] == ["/FlateDecode", "/DCTDecode"]
    assert len(data) <= len(jpeg) * (1 - compose_mod.FLATE_WRAP_MIN_SAVING)
    assert zlib.decompress(data) == jpeg
