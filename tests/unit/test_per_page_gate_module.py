"""The page classifier respects explicit rebuild requests on native pages."""

from __future__ import annotations

from hankpdf import CompressOptions, triage
from hankpdf.engine.per_page_gate import run_per_page_gate
from tests.product_fixtures import native_document


def test_per_page_gate_reports_each_native_page_and_explicit_rebuilds() -> None:
    source = native_document(2)
    info = triage(source)
    assert run_per_page_gate(source, info, CompressOptions()).mrc_worthy == (False, False)
    forced = CompressOptions(strip_text_layer=True)
    assert run_per_page_gate(source, info, forced).mrc_worthy == (True, True)
