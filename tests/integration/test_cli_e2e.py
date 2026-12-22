"""End-to-end CLI tests: run hankpdf against real fixtures."""

from __future__ import annotations

import io
import json

import pikepdf
import pypdfium2 as pdfium
import pytest
from PIL import Image, ImageDraw, ImageFont

from hankpdf.cli.main import main


def _make_pdf(tmp_path, text: str = "HELLO WORLD") -> object:  # type: ignore[no-untyped-def]
    img = Image.new("RGB", (1700, 2200), color="white")
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("Arial.ttf", 60)
    except OSError:
        font = ImageFont.load_default(size=60)
    draw.text((200, 400), text, fill="black", font=font)

    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(612, 792))
    page = pdf.pages[0]
    jbuf = io.BytesIO()
    img.save(jbuf, format="JPEG", quality=92, subsampling=0)
    xobj = pdf.make_stream(
        jbuf.getvalue(),
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Image,
        Width=img.width,
        Height=img.height,
        ColorSpace=pikepdf.Name.DeviceRGB,
        BitsPerComponent=8,
        Filter=pikepdf.Name.DCTDecode,
    )
    page.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Scan=xobj))
    page.Contents = pdf.make_stream(b"q 612 0 0 792 0 0 cm /Scan Do Q\n")
    path = tmp_path / "in.pdf"
    pdf.save(path)
    return path


@pytest.mark.integration
def test_cli_end_to_end_happy_path(tmp_path, capsys) -> None:  # type: ignore[no-untyped-def]
    in_path = _make_pdf(tmp_path, text="SEARCHABLE TEXT")
    out_path = tmp_path / "out.pdf"
    # --ocr: searchable text layer is opt-in (defaults off for speed).
    rc = main([str(in_path), "-o", str(out_path), "--ocr"])
    assert rc == 0
    assert out_path.exists()
    assert out_path.stat().st_size > 0

    # Output is a valid PDF and text is searchable.
    pdf = pdfium.PdfDocument(out_path.read_bytes())
    try:
        tp = pdf[0].get_textpage()
        text = tp.get_text_bounded()
        tp.close()
    finally:
        pdf.close()
    assert "SEARCHABLE" in text


@pytest.mark.integration
def test_cli_json_report(tmp_path, capsys) -> None:  # type: ignore[no-untyped-def]
    in_path = _make_pdf(tmp_path)
    out_path = tmp_path / "out.pdf"
    rc = main([str(in_path), "-o", str(out_path), "--report", "json", "--use-report-exit-code"])
    assert rc == 0
    out = capsys.readouterr().out
    data = json.loads(out)
    assert data["status"] == "ok"
    assert data["exit_code"] == 0
    assert "ratio" in data
    assert "input_bytes" in data
    assert data["pages"] == 1


@pytest.mark.integration
def test_passthrough_exit_code_matches_the_report_on_request(tmp_path, capsys):
    from hankpdf import CompressOptions, compress
    from tests.product_fixtures import native_document

    source = native_document(1)
    original = tmp_path / "original.pdf"
    original.write_bytes(source)
    result, report = compress(source, options=CompressOptions(min_input_mb=1))
    assert result == source
    assert report.status == "passed_through"
    assert report.exit_code == 2
    for expected, flags in ((0, []), (2, ["--use-report-exit-code"])):
        output = tmp_path / f"out-{expected}.pdf"
        rc = main(
            [str(original), "-o", str(output), "--min-input-mb", "1", "--report", "json", *flags]
        )
        assert rc == expected
        data = json.loads(capsys.readouterr().out)
        assert data["exit_code"] == report.exit_code
        assert data["status"] == report.status
        assert data["warnings"] == list(report.warnings)
        assert output.read_bytes() == source
    assert original.read_bytes() == source


@pytest.mark.integration
def test_cli_encrypted_input_exits_10(tmp_path, capsys) -> None:  # type: ignore[no-untyped-def]
    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(612, 792))
    in_path = tmp_path / "enc.pdf"
    pdf.save(in_path, encryption=pikepdf.Encryption(user="secret", owner="o"))
    out_path = tmp_path / "out.pdf"
    rc = main([str(in_path), "-o", str(out_path)])
    assert rc == 10
    assert not out_path.exists()


@pytest.mark.integration
def test_cli_signed_input_exits_11(tmp_path) -> None:  # type: ignore[no-untyped-def]
    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(612, 792))
    pdf.Root["/AcroForm"] = pikepdf.Dictionary(SigFlags=3, Fields=pikepdf.Array([]))
    in_path = tmp_path / "signed.pdf"
    pdf.save(in_path)
    out_path = tmp_path / "out.pdf"
    rc = main([str(in_path), "-o", str(out_path)])
    assert rc == 11


def _make_mixed_pdf(tmp_path) -> object:  # type: ignore[no-untyped-def]
    """Build a PDF with a MIXED-route page: noisy gray bg + dark content.
    Needed because a plain white-bg text fixture routes TEXT_ONLY already,
    making --force-monochrome a no-op on size.
    """
    import numpy as np

    arr = np.full((2200, 1700, 3), 140, dtype=np.uint8)
    arr[300:1900, 200:1500] = 80  # dark band → MIXED routing
    arr[50:100, 50:400] = [200, 40, 40]  # red banner → not effectively monochrome
    img = Image.fromarray(arr)
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("Arial.ttf", 60)
    except OSError:
        font = ImageFont.load_default(size=60)
    draw.text((300, 500), "MIXED MONO TEST", fill="black", font=font)

    pdf = pikepdf.new()
    pdf.add_blank_page(page_size=(612, 792))
    page = pdf.pages[0]
    jbuf = io.BytesIO()
    img.save(jbuf, format="JPEG", quality=92, subsampling=0)
    xobj = pdf.make_stream(
        jbuf.getvalue(),
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Image,
        Width=img.width,
        Height=img.height,
        ColorSpace=pikepdf.Name.DeviceRGB,
        BitsPerComponent=8,
        Filter=pikepdf.Name.DCTDecode,
    )
    page.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Scan=xobj))
    page.Contents = pdf.make_stream(b"q 612 0 0 792 0 0 cm /Scan Do Q\n")
    path = tmp_path / "in-mixed.pdf"
    pdf.save(path)
    return path


@pytest.mark.integration
def test_cli_force_monochrome_flag_routes_through_options(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """The option turns a visible colour mark to grayscale in the rendered output."""
    in_path = _make_mixed_pdf(tmp_path)
    out_default = tmp_path / "default.pdf"
    out_mono = tmp_path / "mono.pdf"

    rc1 = main([str(in_path), "-o", str(out_default), "--mode", "fast"])
    assert rc1 == 0
    rc2 = main([str(in_path), "-o", str(out_mono), "--mode", "fast", "--force-monochrome"])
    assert rc2 == 0

    import numpy as np

    from hankpdf.engine.rasterize import rasterize_page

    def max_colour_spread(path) -> float:
        image = rasterize_page(path.read_bytes(), page_index=0, dpi=72)
        channels = np.asarray(image.convert("RGB"), dtype=np.int16)
        return float(np.ptp(channels, axis=2).max())

    assert max_colour_spread(out_default) > 30
    assert max_colour_spread(out_mono) == 0


def test_cli_doctor_reports_jpeg2000_and_jbig2(capsys) -> None:  # type: ignore[no-untyped-def]
    """--doctor surfaces JPEG2000 (Pillow/OpenJPEG) + jbig2enc availability so
    users can diagnose why text-only compression fell back to flate.
    """
    rc = main(["--doctor"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "JPEG2000" in out
    assert "jbig2enc" in out
