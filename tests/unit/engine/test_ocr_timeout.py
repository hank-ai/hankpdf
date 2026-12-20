"""Per-page OCR timeout and forwarding contracts at the Tesseract runner."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from PIL import Image

from hankpdf.engine import ocr
from hankpdf.exceptions import OcrTimeoutError


@pytest.fixture(autouse=True)
def available_binary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ocr, "find_binary", lambda tool: "/example/tesseract")
    monkeypatch.setattr(ocr, "_checked_version", lambda binary: "5.4.0")


def test_ocr_timeout_raises_typed_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def timeout(argv, workdir, stderr_path, seconds):
        raise subprocess.TimeoutExpired(argv[0], seconds)

    monkeypatch.setattr(ocr, "_run", timeout)
    with pytest.raises(OcrTimeoutError):
        ocr.tesseract_word_boxes(Image.new("RGB", (100, 100)), timeout_seconds=0.01)


@pytest.mark.parametrize("options", [{}, {"timeout_seconds": 42}])
def test_ocr_passes_page_budget_to_runner(monkeypatch: pytest.MonkeyPatch, options: dict) -> None:
    observed = []

    def write_empty_result(argv, workdir, stderr_path, seconds):
        observed.append(seconds)
        Path(argv[2]).with_suffix(".tsv").write_bytes(b"left\ttop\twidth\theight\tconf\ttext\n")
        return 0

    monkeypatch.setattr(ocr, "_run", write_empty_result)
    result = ocr.tesseract_word_boxes(Image.new("RGB", (100, 100)), **options)
    assert result == []
    assert observed == [options.get("timeout_seconds", ocr.DEFAULT_OCR_TIMEOUT_SECONDS)]
    assert observed[0] > 0
