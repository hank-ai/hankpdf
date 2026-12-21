"""Compression contracts for image placements, palette colours and shared page costs."""

from __future__ import annotations

import io
import zlib

import numpy as np
import pikepdf
from PIL import Image

from hankpdf import CompressOptions, compress
from tests.product_fixtures import text_and_pixels


def _image(pdf: pikepdf.Pdf, picture: Image.Image, colorspace: pikepdf.Object) -> pikepdf.Object:
    return pdf.make_stream(
        zlib.compress(picture.tobytes()),
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Image,
        Width=picture.width,
        Height=picture.height,
        BitsPerComponent=8,
        ColorSpace=colorspace,
        Filter=pikepdf.Name.FlateDecode,
    )


def _place(pdf: pikepdf.Pdf, image: pikepdf.Object, width: int, *, caption: bool) -> None:
    page = pdf.add_blank_page(page_size=(384, 288))
    page.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Picture=image))
    drawing = f"q {width} 0 0 {width * 2 / 3} 12 16 cm /Picture Do Q".encode()
    if caption:
        font = pikepdf.Dictionary(
            Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica
        )
        page.Resources.Font = pikepdf.Dictionary(F1=font)
        drawing += b" BT /F1 14 Tf 12 264 Td (Spring field guide) Tj ET"
    page.Contents = pdf.make_stream(drawing)


def _save(pdf: pikepdf.Pdf) -> bytes:
    buffer = io.BytesIO()
    pdf.save(buffer)
    return buffer.getvalue()


def test_rotated_cmyk_gradient_preserves_ink_samples_mask_and_overprint() -> None:
    y, x = np.indices((211, 303))
    inks = np.stack([x, y, x + y, x // 3 + 2 * y], axis=2).astype(np.uint8)
    mask = (x ^ y).astype(np.uint8)
    drawing = b"q /Ink gs 0 210 -150 0 200 10 cm /Picture Do Q"
    with pikepdf.new() as pdf:
        image = _image(
            pdf, Image.frombytes("CMYK", (303, 211), inks.tobytes()), pikepdf.Name.DeviceCMYK
        )
        image.SMask = _image(pdf, Image.fromarray(mask), pikepdf.Name.DeviceGray)
        _place(pdf, image, 210, caption=False)
        page = pdf.pages[0]
        page.Resources.ExtGState = pikepdf.Dictionary(
            Ink=pikepdf.Dictionary(OP=True, op=True, OPM=1)
        )
        page.Contents = pdf.make_stream(drawing)
        source = _save(pdf)

    result, report = compress(source, CompressOptions(max_workers=1))
    assert report.images_replaced_in_place == 1
    assert len(result) < len(source)
    with pikepdf.open(io.BytesIO(result)) as output:
        page = output.pages[0]
        assert page.Contents.read_bytes() == drawing
        state = page.Resources.ExtGState.Ink
        assert state.OP
        assert state.op
        assert state.OPM == 1
        image = page.Resources.XObject.Picture
        assert image.ColorSpace == pikepdf.Name.DeviceCMYK
        assert image.DecodeParms.Predictor == 15
        assert image.DecodeParms.Colors == 4
        assert image.read_bytes() == inks.tobytes()
        assert image.SMask.read_bytes() == mask.tobytes()


def test_filtered_cmyk_does_not_make_a_lossy_resize_eligible() -> None:
    # At 400 DPI the resize averages away one-level black and mask detail.
    # Plain Flate cannot beat this source. It already uses the PNG Sub filter.
    side = 1024
    y, x = np.indices((side, side), dtype=np.uint16)
    inks = np.stack(
        [np.minimum(x % 512, 511 - x % 512), y // 4, np.zeros_like(x), x % 2], axis=2
    ).astype(np.uint8)
    mask = (254 + x % 2).astype(np.uint8)
    rows = np.ones((side, 1 + 4 * side), dtype=np.uint8)
    delta = rows[:, 1:].reshape(inks.shape)
    delta[:, 0] = inks[:, 0]
    delta[:, 1:] = inks[:, 1:] - inks[:, :-1]
    with pikepdf.new() as pdf:
        image = pdf.make_stream(
            zlib.compress(rows.tobytes(), 1),
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Image,
            Width=side,
            Height=side,
            BitsPerComponent=8,
            ColorSpace=pikepdf.Name.DeviceCMYK,
            Filter=pikepdf.Name.FlateDecode,
            DecodeParms=pikepdf.Dictionary(
                Predictor=15, Colors=4, Columns=side, BitsPerComponent=8
            ),
        )
        image.SMask = _image(pdf, Image.fromarray(mask), pikepdf.Name.DeviceGray)
        assert image.read_bytes() == inks.tobytes()
        _place(pdf, image, 184, caption=True)
        page = pdf.pages[0]
        page.Contents = pdf.make_stream(
            b"q 184.32 0 0 184.32 12 16 cm /Picture Do Q BT /F1 14 Tf 12 264 Td (Print) Tj ET"
        )
        source = _save(pdf)

    result, _ = compress(source, CompressOptions(max_workers=1))
    with pikepdf.open(io.BytesIO(result), attempt_recovery=False) as output:
        saved = output.pages[0].Resources.XObject.Picture
        assert (saved.Width, saved.Height) == (side, side)
        assert saved.read_bytes() == inks.tobytes()
        assert saved.SMask.read_bytes() == mask.tobytes()


def test_shared_photo_keeps_resolution_for_the_large_print_and_selectable_caption(
    monkeypatch,
) -> None:
    rng = np.random.default_rng(12)
    texture = rng.integers(0, 256, size=(40, 60, 3), dtype=np.uint8)
    photo = Image.fromarray(texture).resize((1440, 960), Image.Resampling.BICUBIC)
    with pikepdf.new() as pdf:
        shared = _image(pdf, photo, pikepdf.Name.DeviceRGB)
        _place(pdf, shared, 360, caption=True)
        _place(pdf, shared, 72, caption=True)
        source = _save(pdf)
    import dataclasses

    import hankpdf

    # Reject the thumbnail candidate. Its page must receive the score
    # of the shared photo that was actually written.
    checked = {}

    def score(winput, output, warnings, source_ocr):
        with pikepdf.open(io.BytesIO(output)) as pdf:
            width = int(pdf.pages[0].Resources.XObject.Picture.Width)
        checked.setdefault(winput.page_index, []).append(width)
        return dataclasses.replace(hankpdf._unchanged_verdict(winput.options), passed=width == 750)

    monkeypatch.setattr(hankpdf, "_verify_inplace_page", score)
    result, report = compress(
        source, CompressOptions(inplace_target_dpi=150, max_workers=1, skip_verify=False)
    )
    assert report.verifier.status == "pass"
    assert checked[0] == [750]
    assert checked[1][0] < 750
    assert checked[1][-1] == 750
    assert report.images_replaced_in_place == 1
    assert len(result) < len(source)
    with pikepdf.open(io.BytesIO(result)) as output:
        first, second = (page.Resources.XObject.Picture for page in output.pages)
        assert first.objgen == second.objgen
        # Five inches at 150 dpi. The thumbnail would get only the 512 px floor.
        assert (int(first.Width), int(first.Height)) == (750, 500)
        actual = np.asarray(pikepdf.PdfImage(first).as_pil_image().convert("RGB"), dtype=np.int16)
    expected = np.asarray(photo.resize((750, 500), Image.Resampling.LANCZOS), dtype=np.int16)
    assert np.abs(actual - expected).mean() < 5
    assert text_and_pixels(result)[0].strip() == "Spring field guide"


def test_compact_indexed_diagram_preserves_every_palette_sample() -> None:
    y, x = np.indices((40, 60))
    samples = ((x // 9 + y // 7) % 4).astype(np.uint8)
    palette = bytes([255, 255, 255, 30, 55, 115, 221, 83, 54, 192, 184, 127])
    colorspace = pikepdf.Array([pikepdf.Name.Indexed, pikepdf.Name.DeviceRGB, 3, palette])
    with pikepdf.new() as pdf:
        diagram = _image(pdf, Image.fromarray(samples), colorspace)
        _place(pdf, diagram, 180, caption=True)
        source = _save(pdf)
    result, report = compress(source, CompressOptions(min_ratio=0, max_workers=1))
    assert report.image_skip_reasons.get("indexed-colour-space") == 1
    with pikepdf.open(io.BytesIO(result)) as output:
        kept = output.pages[0].Resources.XObject.Picture
        assert kept.read_bytes() == samples.tobytes()
        assert bytes(kept.ColorSpace[3]) == palette
    assert text_and_pixels(result) == text_and_pixels(source)


def test_sharing_a_scan_changes_whether_rebuilding_the_page_saves_bytes() -> None:
    from PIL import ImageDraw, ImageFont

    paper = np.random.default_rng(14).integers(247, 255, size=(320, 480), dtype=np.uint8)
    scan = Image.fromarray(paper)
    pen = ImageDraw.Draw(scan)
    font = ImageFont.load_default(size=24)
    for row in range(6):
        pen.text((16, 16 + row * 50), f"Fig {row + 1}  Spring field guide", font=font, fill=32)
    lookup = bytes(c for gray in range(256) for c in (gray, gray, gray))
    colorspace = pikepdf.Array([pikepdf.Name.Indexed, pikepdf.Name.DeviceRGB, 255, lookup])
    with pikepdf.new() as pdf:
        picture = _image(pdf, scan, colorspace)
        _place(pdf, picture, 360, caption=False)
        single = _save(pdf)
        # The caption on the second page keeps its original drawing and image.
        _place(pdf, picture, 360, caption=True)
        shared = _save(pdf)
    options = CompressOptions(min_ratio=0, max_workers=1)
    single_result, single_report = compress(single, options)
    assert single_report.candidate_wins.get("mrc") == 1
    assert len(single_result) < len(single)

    result, report = compress(shared, options)
    assert report.pages_skipped_verbatim == (0, 1)
    with pikepdf.open(io.BytesIO(result)) as output:
        one, two = (page.Resources.XObject.Picture for page in output.pages)
        assert one.objgen == two.objgen
        assert one.read_bytes() == scan.tobytes()
    assert text_and_pixels(result) == text_and_pixels(shared)


def test_separate_image_objects_share_storage_but_count_both_savings() -> None:
    from hankpdf.engine.inplace import ImageUpdate, InplacePageResult, StreamEdit, intern_edits

    def update(name):
        return ImageUpdate(
            (name,),
            "image",
            "replace",
            "indexed",
            10,
            100,
            "same",
            image=StreamEdit(bytes(range(20)), None),
        )

    cache = {}
    first = intern_edits((update("A"),), cache)
    second = intern_edits((update("B"),), cache)
    assert first[0].image is second[0].image
    assert InplacePageResult(first + second, ()).bytes_saved() == 160


def test_unfiltered_photo_matches_source_at_assembly() -> None:
    source = io.BytesIO()
    with pikepdf.new() as pdf:
        photo = _image(pdf, Image.new("RGB", (640, 480), "blue"), pikepdf.Name.DeviceRGB)
        photo.write(photo.read_bytes())
        _place(pdf, photo, 280, caption=True)
        pdf.save(source, compress_streams=False)
    _, report = compress(source.getvalue(), CompressOptions(min_ratio=0))
    assert report.images_replaced_in_place == 1
    assert "source-mismatch" not in report.image_skip_reasons


def test_shared_photo_savings_do_not_count_toward_each_pages_ratio() -> None:
    from hankpdf.engine.inplace import meets_exclusive_ratio
    from hankpdf.engine.shared_bytes import page_reach

    with pikepdf.new() as pdf:
        image = _image(pdf, Image.new("RGB", (128, 128)), pikepdf.Name.DeviceRGB)
        _place(pdf, image, 120, caption=True)
        _place(pdf, image, 120, caption=True)
        extra = pdf.make_stream(b"shared resource")
        for page in pdf.pages:
            page.Resources.Extra = extra
        reach = page_reach(pdf, [0, 1])
        assert reach is not None
        size = len(image.read_raw_bytes())
        assert reach.shared_image_bytes == {0: size, 1: size}
        assert reach.shared_bytes[0] > size
        assert not meets_exclusive_ratio(size, size, size // 2 + 1, 2)
        assert meets_exclusive_ratio(100, size, size + 50, 2)
