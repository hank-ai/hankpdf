"""Public processing contracts using normal data and injected service failures."""

from __future__ import annotations

import pytest

from hankpdf import triage
from hankpdf.engine.ocr import WordBox, parse_tsv_words
from hankpdf.exceptions import CompressError, MaliciousPDFError, PerPageTimeoutError
from hankpdf.sandbox import job
from tests.product_fixtures import native_document


def test_ocr_tsv_retains_unicode_word_positions() -> None:
    lines = [
        b"left\ttop\twidth\theight\tconf\ttext\n",
        "12\t22\t60\t17\t96.3\tCafé\n".encode(),
        "80\t22\t26\t17\t98\t茶\n".encode(),
    ]
    words = parse_tsv_words(lines)
    assert words == [WordBox("Café", 12, 22, 60, 17, 96), WordBox("茶", 80, 22, 26, 17, 98)]
    assert words.replaced_bytes == 0


@pytest.mark.parametrize(
    "failure",
    [PerPageTimeoutError("time budget reached"), job.WorkerStoppedError("worker stopped", (-1,))],
)
def test_triage_reports_interrupted_worker(
    monkeypatch: pytest.MonkeyPatch, failure: CompressError
) -> None:
    calls = []
    source = native_document(1)
    monkeypatch.delenv("HANKPDF_INLINE_BELOW_PAGES", raising=False)

    def interrupt(fn, data, *args, **kwargs):
        calls.append(data)
        raise failure

    monkeypatch.setattr(job, "run_capped_job", interrupt)
    with pytest.raises(MaliciousPDFError):
        triage(source)
    assert calls == [source]


def test_required_letter_rebuild_refuses_768_mib_before_render(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io

    import pikepdf

    from hankpdf import CompressOptions, compress
    from hankpdf.engine import rasterize
    from hankpdf.exceptions import MemoryCapExceededError

    with pikepdf.open(io.BytesIO(native_document(1))) as doc:
        doc.pages[0].MediaBox = [0, 0, 612, 792]
        source = io.BytesIO()
        doc.save(source)

    def unexpected_render(*args, **kwargs):
        pytest.fail("a required over-budget render reached PDFium")

    monkeypatch.setattr(rasterize, "rasterize_page", unexpected_render)
    with pytest.raises(MemoryCapExceededError, match="768 MiB"):
        compress(
            source.getvalue(),
            CompressOptions(
                mode="standard", strip_text_layer=True, max_workers=1, max_worker_memory_mb=768
            ),
        )


def test_early_passthrough_reports_probe_protection(monkeypatch) -> None:
    import hankpdf

    monkeypatch.delenv("HANKPDF_INLINE_BELOW_PAGES", raising=False)
    monkeypatch.setattr(hankpdf, "_WORKER_BOOT_WARNINGS", ["W-CAPS-FAILED"])
    monkeypatch.setattr(job, "run_capped_job", lambda fn, *args, **kwargs: fn(*args))
    _, report = hankpdf.compress(native_document(1), hankpdf.CompressOptions(min_input_mb=1))
    assert "W-CAPS-FAILED" in report.warnings
    monkeypatch.setattr(hankpdf, "_WORKER_BOOT_WARNINGS", [])
    _, report = hankpdf.compress(
        native_document(1), hankpdf.CompressOptions(min_input_mb=1, max_worker_memory_mb=0)
    )
    assert "worker-memory-cap-off" in report.warnings
    warning = "workers-reduced-for-memory-8-to-2"
    assert hankpdf._run_location_warnings([warning]) == (warning,)
