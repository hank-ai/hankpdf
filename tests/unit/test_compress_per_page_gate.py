"""End-to-end behavior of the per-page MRC gate."""

from __future__ import annotations

import io
import random
import shutil
import zlib

import pikepdf
import pytest

from hankpdf import compress
from hankpdf.types import CompressOptions

_requires_tesseract = pytest.mark.skipif(
    shutil.which("tesseract") is None,
    reason="tesseract binary not on PATH (install per docs/INSTALL.md)",
)


def _make_text_only_pdf() -> bytes:
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    page.Resources = pikepdf.Dictionary(
        Font=pikepdf.Dictionary(
            F1=pikepdf.Dictionary(
                Type=pikepdf.Name.Font,
                Subtype=pikepdf.Name.Type1,
                BaseFont=pikepdf.Name.Helvetica,
                Encoding=pikepdf.Name.WinAnsiEncoding,
            ),
        )
    )
    page.Contents = pdf.make_stream(b"BT /F1 24 Tf 100 700 Td (Hello World) Tj ET\n")
    buf = io.BytesIO()
    pdf.save(buf, linearize=False)
    return buf.getvalue()


def _make_image_only_pdf() -> bytes:
    """A synthetic RGB image whose stream dominates the native page objects."""
    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    image_stream = pdf.make_stream(
        zlib.compress(random.Random(93).randbytes(128 * 128 * 3)),
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Image,
        Width=128,
        Height=128,
        BitsPerComponent=8,
        ColorSpace=pikepdf.Name.DeviceRGB,
        Filter=pikepdf.Name.FlateDecode,
    )
    page.Resources = pikepdf.Dictionary(
        XObject=pikepdf.Dictionary(Im0=image_stream),
    )
    page.Contents = pdf.make_stream(b"q 612 0 0 792 0 0 cm /Im0 Do Q\n")
    buf = io.BytesIO()
    pdf.save(buf, linearize=False)
    return buf.getvalue()


def _make_2page_mixed_pdf() -> bytes:
    """Page 0: text-only. Page 1: image-dominated. Tests partial MRC."""
    text = _make_text_only_pdf()
    image = _make_image_only_pdf()
    text_pdf = pikepdf.open(io.BytesIO(text))
    image_pdf = pikepdf.open(io.BytesIO(image))
    text_pdf.pages.append(image_pdf.pages[0])
    buf = io.BytesIO()
    text_pdf.save(buf, linearize=False)
    image_pdf.close()
    text_pdf.close()
    return buf.getvalue()


@pytest.fixture
def raster_calls(monkeypatch):
    """Record normal page renders without altering the output of the compressor."""
    from hankpdf.engine import rasterize

    original = rasterize.rasterize_page
    calls = []

    def record(*args, **kwargs):
        calls.append(kwargs["dpi"])
        return original(*args, **kwargs)

    monkeypatch.setattr(rasterize, "rasterize_page", record)
    return calls


def test_native_pdf_hits_whole_doc_passthrough() -> None:
    """A small native PDF stays byte-identical when compression misses the ratio floor."""
    pdf_bytes = _make_text_only_pdf()
    out_bytes, report = compress(pdf_bytes, options=CompressOptions())
    assert out_bytes == pdf_bytes
    assert report.status == "passed_through"
    assert "passthrough-ratio-floor" in report.warnings


@pytest.mark.parametrize("min_ratio", [1.0, 1.5])
def test_fast_compresses_a_photo_without_rebuilding_the_native_text_page(min_ratio: float) -> None:
    from scripts.generate_corpus.make_compression_classes import vector_text_over_image_page

    source = vector_text_over_image_page()
    output, report = compress(
        source, CompressOptions(mode="fast", min_ratio=min_ratio, max_workers=1)
    )

    assert report.images_replaced_in_place == 1
    assert report.strategy_distribution["in_place"] == 1
    assert len(output) < len(source)
    with pikepdf.open(io.BytesIO(source)) as original, pikepdf.open(io.BytesIO(output)) as saved:
        assert saved.pages[0].Contents.read_bytes() == original.pages[0].Contents.read_bytes()
        source_image = original.pages[0].images["/Im0"].read_raw_bytes()
        assert saved.pages[0].images["/Im0"].read_raw_bytes() != source_image


def test_fast_can_rebuild_a_native_page_to_meet_requested_savings() -> None:
    from scripts.generate_corpus.make_compression_classes import vector_text_over_image_page

    source = vector_text_over_image_page()
    output, report = compress(source, CompressOptions(mode="fast", min_ratio=4.0, max_workers=1))

    assert report.status == "ok"
    assert len(output) * 4 <= len(source)
    assert report.candidate_wins["mrc"] == 1


@_requires_tesseract
def test_re_ocr_disables_the_gate(raster_calls) -> None:
    """--re-ocr forces every page through MRC even on a native PDF."""
    pdf_bytes = _make_text_only_pdf()
    options = CompressOptions(re_ocr=True, skip_verify=True)
    compress(pdf_bytes, options=options)
    assert raster_calls


def test_strip_text_layer_disables_the_gate(raster_calls) -> None:
    """--strip-text-layer forces every page through MRC."""
    pdf_bytes = _make_text_only_pdf()
    options = CompressOptions(strip_text_layer=True, skip_verify=True)
    compress(pdf_bytes, options=options)
    assert raster_calls


def test_legal_mode_disables_the_gate() -> None:
    """--legal-mode (CCITT G4 archival) forces every page through MRC.

    The user invoked legal_codec_profile to guarantee a re-encode under the
    archival profile. Verbatim copy would defeat the guarantee — the gate
    must back off when this option is non-None.
    """
    pdf_bytes = _make_text_only_pdf()
    options = CompressOptions(legal_codec_profile="ccitt-g4", skip_verify=True, accept_drift=True)
    # legal_codec_profile is currently RESERVED; we expect a
    # NotImplementedError (per types.py docstring) which is fine — the
    # important assertion is that the gate did NOT short-circuit before
    # the engine got the chance to refuse.
    with pytest.raises(NotImplementedError):
        compress(pdf_bytes, options=options)


@pytest.fixture
def page_decisions(monkeypatch):
    from hankpdf.engine import per_page_gate

    original = per_page_gate.run_per_page_gate
    decisions = []

    def record(*args, **kwargs):
        result = original(*args, **kwargs)
        decisions.extend(result.mrc_worthy)
        return result

    monkeypatch.setattr(per_page_gate, "run_per_page_gate", record)
    return decisions


def test_threshold_zero_marks_even_native_pages_as_mrc_worthy(page_decisions) -> None:
    """The gate can select a native page while later planning retains its vectors."""
    source = _make_text_only_pdf()
    compress(source, options=CompressOptions(min_image_byte_fraction=0, min_ratio=0))
    assert page_decisions == [True]


@pytest.mark.slow
@_requires_tesseract
def test_verify_disables_the_gate(page_decisions) -> None:
    source = _make_text_only_pdf()
    _, report = compress(source, options=CompressOptions(skip_verify=False, min_ratio=0))
    assert page_decisions == [True]
    assert report.verifier.status == "pass"


def test_partial_mrc_run_skips_only_text_pages() -> None:
    """2-page mixed PDF: page 0 (text) is verbatim; page 1 (image) is MRC'd.

    Asserts the report carries the right pages_skipped_verbatim indices
    AND the aggregate warning code fires.
    """
    pdf_bytes = _make_2page_mixed_pdf()
    _, report = compress(pdf_bytes, options=CompressOptions())
    assert report.status != "passed_through"
    assert report.pages_skipped_verbatim == (0,)
    assert any(w.startswith("pages-skipped-verbatim-") for w in report.warnings)


def _make_4page_alternating_pdf() -> bytes:
    """4 pages: text, image, text, image. Tests that pages_skipped_verbatim
    indices survive non-contiguous skip patterns and arrive sorted."""
    text = _make_text_only_pdf()
    image = _make_image_only_pdf()
    out = pikepdf.open(io.BytesIO(text))
    image_pdf = pikepdf.open(io.BytesIO(image))
    # text already has page 0; append image, text, image to reach indices 1,2,3.
    out.pages.append(image_pdf.pages[0])
    text2 = pikepdf.open(io.BytesIO(_make_text_only_pdf()))
    out.pages.append(text2.pages[0])
    image2 = pikepdf.open(io.BytesIO(_make_image_only_pdf()))
    out.pages.append(image2.pages[0])
    buf = io.BytesIO()
    out.save(buf, linearize=False)
    out.close()
    image_pdf.close()
    text2.close()
    image2.close()
    return buf.getvalue()


def test_partial_mrc_skipped_indices_are_sorted_and_non_contiguous() -> None:
    """4-page text/image/text/image PDF: skipped indices must be (0, 2)
    in sorted order. Catches off-by-one and set-iteration-order bugs in
    the _verbatim_pages → tuple(sorted(...)) pipeline.
    """
    pdf_bytes = _make_4page_alternating_pdf()
    _, report = compress(pdf_bytes, options=CompressOptions())
    assert report.status != "passed_through"
    assert report.pages_skipped_verbatim == (0, 2)
    # Aggregate warning carries the count.
    assert "pages-skipped-verbatim-2" in report.warnings


def test_compress_stream_routes_through_the_gate() -> None:
    """compress_stream() uses compress() under the hood; verify the gate
    fires through the streaming entry point too.

    compress_stream signature is `(input_stream, output_stream, options=None) -> CompressReport`
    (per hankpdf/__init__.py:1322-1331) — note: TWO positional streams
    and a single CompressReport return.
    """
    from hankpdf import compress_stream

    pdf_bytes = _make_text_only_pdf()
    out_buf = io.BytesIO()
    report = compress_stream(io.BytesIO(pdf_bytes), out_buf, options=CompressOptions())
    assert "passthrough-ratio-floor" in report.warnings
    assert out_buf.getvalue() == pdf_bytes  # whole-doc passthrough returns input unchanged


def test_size_guard_keeps_compact_image_and_reports_why() -> None:
    """Keep the page when the rebuilt PDF costs more than the input slice."""
    from PIL import Image

    from scripts.generate_corpus.make_compression_classes import _single_image_pdf

    # Seventeen shades require eight bits per index. A palette cannot shrink this scan.
    image = Image.new("L", (8, 8), 255)
    image.paste(Image.frombytes("L", (4, 4), bytes(range(16))), (2, 2))
    source = _single_image_pdf(image, width_pt=612, height_pt=792, codec="flate")
    output, report = compress(source, CompressOptions(min_ratio=0, max_workers=1))

    assert report.pages_skipped_verbatim == (0,)
    assert "page-1-kept-verbatim-not-smaller" in report.warnings
    assert sum(report.image_skip_reasons.values()) == 1
    with pikepdf.open(io.BytesIO(source)) as before, pikepdf.open(io.BytesIO(output)) as after:
        original, kept = before.pages[0], after.pages[0]
        assert kept.Contents.read_bytes() == original.Contents.read_bytes()
        assert (
            kept.Resources.XObject.Im0.read_raw_bytes()
            == original.Resources.XObject.Im0.read_raw_bytes()
        )


def test_fast_preserves_text_when_the_content_scan_is_incomplete() -> None:
    import base64

    from scripts.generate_corpus.make_compression_classes import vector_text_over_image_page

    source = io.BytesIO()
    with pikepdf.open(io.BytesIO(vector_text_over_image_page())) as pdf:
        stream = pdf.pages[0].Contents
        drawing = stream.read_bytes()
        stream.write(base64.a85encode(drawing) + b"~>", filter=pikepdf.Name.ASCII85Decode)
        pdf.save(source, compress_streams=False, stream_decode_level=pikepdf.StreamDecodeLevel.none)
    output, report = compress(source.getvalue(), CompressOptions(mode="fast", min_ratio=1.0))
    assert "page-1-geometry-scan-incomplete-no-downsampling" in report.warnings
    with pikepdf.open(io.BytesIO(output)) as saved:
        assert saved.pages[0].Contents.read_bytes() == drawing
