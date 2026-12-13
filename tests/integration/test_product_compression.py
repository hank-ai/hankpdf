"""Public end-to-end contracts on ordinary documents generated entirely in memory."""

from __future__ import annotations

import io
from pathlib import Path

import pikepdf
import pytest
from PIL import Image

from hankpdf import CompressOptions, compress
from hankpdf.cli.main import main
from hankpdf.engine.page_slice import PageSlice, PageSlicer
from hankpdf.types import ProgressEvent
from tests.product_fixtures import bitonal_scan, native_document, text_and_pixels

pytestmark = pytest.mark.integration


def test_400_selected_pages_are_sliced_as_worker_slots_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("HANKPDF_INLINE_BELOW_PAGES", raising=False)
    selected = set(range(1, 403)) - {80, 320}
    source = native_document(402)
    real_slice = PageSlicer.slice
    made: list[int] = []
    completed: list[int] = []

    def observe_slice(slicer: PageSlicer, index: int) -> PageSlice:
        made.append(index)
        assert len(made) - len(completed) <= 4
        return real_slice(slicer, index)

    def progress(event: ProgressEvent) -> None:
        if event.phase == "page_done":
            completed.append(event.current)
            assert event.total == 400

    monkeypatch.setattr(PageSlicer, "slice", observe_slice)
    output, report = compress(
        source,
        CompressOptions(min_ratio=0, max_workers=2),
        only_pages=selected,
        progress_callback=progress,
    )
    assert made == sorted(n - 1 for n in selected)
    assert completed == list(range(1, 401))
    assert report.pages == 400
    with pikepdf.open(io.BytesIO(output)) as pdf:
        assert [int(page.MediaBox[2]) for page in pdf.pages] == [180 + index for index in made]


def test_ocr_keeps_the_printed_page_and_adds_searchable_words() -> None:
    source = bitonal_scan()
    plain, _ = compress(source, CompressOptions(max_workers=1, min_ratio=0))
    searchable, report = compress(source, CompressOptions(max_workers=1, min_ratio=0, ocr=True))
    before, before_pixels = text_and_pixels(plain)
    after, after_pixels = text_and_pixels(searchable)
    assert before.strip() == ""
    assert {"spring", "catalog", "paper"} <= set(after.lower().split())
    assert before_pixels == after_pixels
    assert "ocr-text-added-kept-pages-1" in report.warnings


def test_ratio_passthrough_reports_the_requested_ocr() -> None:
    source = bitonal_scan()
    data, report = compress(source, CompressOptions(min_ratio=1000, max_workers=1, ocr=True))
    assert data == source
    assert report.status == "passed_through"
    assert "ocr-text-not-added-passthrough-ratio-floor" in report.warnings


def test_cli_exports_the_selected_page_to_a_readable_image(tmp_path: Path) -> None:
    source = tmp_path / "catalog.pdf"
    source.write_bytes(native_document(4))
    dest = tmp_path / "page.png"
    assert main([str(source), "--pages", "3", "--output-format", "png", "-o", str(dest)]) == 0
    with Image.open(dest) as image:
        assert image.format == "PNG"
        assert image.width / image.height == pytest.approx(182 / 240, abs=0.005)


def test_subsetting_keeps_the_requested_pages_with_a_ratio_floor() -> None:
    source = native_document(5)
    output, report = compress(
        source, CompressOptions(min_ratio=1000, max_workers=1), only_pages={4, 2}
    )
    assert report.pages == 2
    with pikepdf.open(io.BytesIO(output)) as pdf:
        assert [int(page.MediaBox[2]) for page in pdf.pages] == [181, 183]
    words, _ = text_and_pixels(output)
    assert words.strip() == "Catalog 2"


@pytest.mark.parametrize("keep", [False, True])
def test_plain_text_attachment_policy_after_subset(keep: bool) -> None:
    with pikepdf.open(io.BytesIO(native_document(2))) as pdf:
        pdf.attachments["contents.txt"] = b"Spring catalog"
        source = io.BytesIO()
        pdf.save(source)
    out, _ = compress(
        source.getvalue(),
        CompressOptions(min_ratio=0, max_workers=1, allow_embedded_files=keep),
        only_pages={1},
    )
    with pikepdf.open(io.BytesIO(out)) as result:
        assert len(result.pages) == 1
        assert list(result.attachments) == (["contents.txt"] if keep else [])
        if keep:
            assert result.attachments["contents.txt"].get_file().read_bytes() == b"Spring catalog"


def test_subset_preserves_links_to_retained_pages_in_reading_order() -> None:
    from scripts.generate_corpus.make_structure_classes import toc_document

    output, _ = compress(
        toc_document(),
        CompressOptions(min_ratio=0, max_workers=1),
        only_pages={1, 4, 6},
    )
    with pikepdf.open(io.BytesIO(output)) as doc:
        assert len(doc.pages) == 3
        kept_targets = [link.Dest[0].objgen for link in doc.pages[0].Annots if "/Dest" in link]
        assert kept_targets == [page.obj.objgen for page in list(doc.pages)[1:]]
