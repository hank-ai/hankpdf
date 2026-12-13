"""Benchmark contracts exercised with generated, distributable inputs."""

from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pikepdf
import pytest
from PIL import Image

from scripts import bench_competitors, bench_corpus
from scripts.bench_competitors import BINARY_TOOLS, HeadToHead, Match, Row, relate
from scripts.bench_corpus import census_summary, compare_metrics, scan_pdf
from scripts.fetch_corpus import fetch_one
from scripts.generate_corpus.make_compression_classes import blank_page
from scripts.generate_corpus.make_structure_classes import annotated_scan_page


def test_annotated_scan_census_preserves_structure_and_image_bytes() -> None:
    (page,) = scan_pdf(annotated_scan_page())
    image = page.single_full_page_image()
    assert image is not None
    assert page.annotations == 3
    assert not page.has_vector_marks(output_side=False)
    assert image.stream_bytes > 0
    census = census_summary(page)
    assert census["ct_bytes"] == image.stream_bytes
    assert census["mask_bytes"] == 0


def test_matched_quality_size_comparison_requires_colour_agreement() -> None:
    reference = Row("reference", "ok", 1000, 0.97, ssim_colour=0.96)
    compact = Row("compact", "ok", 800, 0.98, ssim_colour=0.80)
    faithful = Row("faithful", "ok", 1200, 0.97, ssim_colour=0.96)
    assert relate(reference, [compact, faithful]) == Match("reference", "behind", "faithful")


def test_corpus_refresh_replaces_a_cached_file_only_after_verification(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    cache.mkdir()
    target = cache / "sample.pdf"
    original = blank_page()
    target.write_bytes(original)

    updated = annotated_scan_page()
    source = tmp_path / "download.pdf"
    fixture = {
        "url": source.as_uri(),
        "filename": target.name,
        "bytes": len(updated),
        "sha256": hashlib.sha256(updated).hexdigest(),
    }
    source.write_bytes(updated[: len(updated) // 2])
    assert not fetch_one(fixture, cache_dir=cache)
    assert target.read_bytes() == original
    assert list(cache.iterdir()) == [target]

    source.write_bytes(updated)
    assert fetch_one(fixture, cache_dir=cache)
    assert target.read_bytes() == updated


def test_quality_delta_survives_a_change_in_filename_redaction() -> None:
    def report(label: str, ssim: float) -> dict:
        return {
            "metrics": {},
            "file_results": [
                {
                    "label": label,
                    "path_sha1": "stable-file-identity",
                    "pages": [{"index": 1, "quality": {"ssim": ssim, "digits_match": None}}],
                }
            ],
        }

    result = compare_metrics(report("new display label", 0.75), report("older display label", 0.5))
    assert result["ssim_delta"] == 0.25


def test_archived_digit_totals_require_the_same_scored_pages() -> None:
    def report(index: int) -> dict:
        return {
            "metrics": {"digit_agreement": 1.0},
            "file_results": [
                {"label": "sample", "pages": [{"index": index, "quality": {"ssim": 1.0}}]}
            ],
        }

    assert compare_metrics(report(0), report(1))["digit_agreement_delta"] is None


def test_ocr_optimizer_only_allows_signature_changes_for_tagged_copies() -> None:
    compare = HeadToHead(["ocrmypdf"], {}, 0, None)
    certified = compare._file_tools(certified=True)[0]
    plain = compare._file_tools(certified=False)[0]
    assert "--invalidate-digital-signatures" in certified.cache_args
    assert plain.cache_args == BINARY_TOOLS["ocrmypdf"].cache_args
    assert "--invalidate-digital-signatures" not in plain.cache_args


def test_quality_parallelism_respects_render_size_and_requested_workers() -> None:
    small = {"quality": {"render_px": (640, 480)}}
    scan = {"quality": {"render_px": (2550, 3300)}}
    assert bench_competitors._quality_workers([small], 2) == 2
    assert bench_competitors._quality_workers([small, scan], 3) == 1
    assert bench_competitors._quality_workers([small, {"quality": {"ssim": 1.0}}], 3) == 1


def test_quality_scores_identical_files_once_and_releases_the_file_pool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, duplicate, distinct = [tmp_path / f"{name}.pdf" for name in ("A", "B", "C")]
    with pikepdf.new() as pdf:
        for offset in (3, 8):
            page = pdf.add_blank_page(page_size=(48, 48))
            page.Contents = pdf.make_stream(f"{offset} 6 12 20 re f".encode())
        pdf.save(first)
    data = first.read_bytes()
    duplicate.write_bytes(data)
    distinct.write_bytes(data[:-1] + b"\r")  # same size and appearance, different bytes
    scored = []
    pools = []
    measure = bench_competitors.measure_output

    def record_input(in_path, out_path, positions):
        scored.append(Path(out_path))
        return measure(in_path, out_path, positions)

    def make_pool(workers):
        assert workers == 2  # the two distinct outputs
        pool = ThreadPoolExecutor(max_workers=1)
        pools.append(pool)
        return pool

    monkeypatch.setattr(bench_competitors, "measure_output", record_input)
    monkeypatch.setattr(bench_competitors, "_quality_pool", make_pool)
    compare = HeadToHead([], {}, 0, None)
    rows = compare._measure(data, [first, None, distinct, duplicate], [0, 1], 3)
    assert scored == [first, distinct]
    assert rows[0] == rows[2] == rows[3]
    assert rows[0] is not None
    assert rows[0].error is None
    assert rows[0].page_ssims == [1.0, 1.0]
    assert rows[0].text_chars_out == 0
    assert rows[1] is None
    with pytest.raises(RuntimeError, match="shutdown"):
        pools[0].submit(lambda: None)


def test_full_render_equality_checks_every_colour_sample(monkeypatch: pytest.MonkeyPatch) -> None:
    source = Image.new("RGB", (23, 19), (30, 100, 200))
    changed = source.copy()
    changed.putpixel((22, 18), (30, 100, 201))
    expected = bench_corpus.ssim_score(source, changed), bench_corpus.ssim_detail(source, changed)
    assert expected[1].ssim_colour < 1.0
    with monkeypatch.context() as patch:

        def unexpected(*args: object) -> None:
            pytest.fail("Identical renders should not allocate floating-point SSIM maps")

        patch.setattr(bench_corpus, "ssim_detail", unexpected)
        patch.setattr(bench_corpus, "ssim_score", unexpected)
        assert bench_corpus._page_ssim(source, source.copy()) == (
            1.0,
            bench_corpus.SsimDetail(1.0, 1.0, 1.0),
        )
    assert bench_corpus._page_ssim(source, changed) == expected
