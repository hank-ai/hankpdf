"""Render the public reader catalog and compare each variant with its reference."""

from __future__ import annotations

import shutil

import pytest
from PIL import features

from hankpdf.engine.codecs.jbig2 import _resolve_jbig2_bin
from hankpdf.engine.variants import INPLACE_FAMILY, Variant, catalog
from scripts.make_variant_fixtures import FixtureStore, quartz_available, reader_checks

pytestmark = pytest.mark.integration


@pytest.fixture(scope="session")
def reader_fixtures(tmp_path_factory: pytest.TempPathFactory) -> FixtureStore:
    return FixtureStore(tmp_path_factory.mktemp("reader-catalog"))


@pytest.mark.parametrize("variant", catalog(), ids=lambda variant: variant.id)
def test_variant_matches_reference(variant: Variant, reader_fixtures: FixtureStore) -> None:
    if "jbig2-decoder" in variant.probes and _resolve_jbig2_bin() is None:
        pytest.skip("This fixture needs jbig2enc to produce its JBIG2 stream")
    if "jpeg2000-decoder" in variant.probes and not features.check_codec("jpg_2000"):
        pytest.skip("This fixture needs Pillow with OpenJPEG")
    if variant.family == INPLACE_FAMILY and shutil.which("tesseract") is None:
        pytest.skip("The source compression step requires Tesseract")

    readers = ("pdfium", "quartz") if quartz_available() else ("pdfium",)
    for reader in readers:
        checks = reader_checks(reader_fixtures, variant, reader)
        assert checks, f"{reader} produced no comparisons"
        failed = {check.name: (check.value, check.minimum) for check in checks if not check.passed}
        assert not failed, f"{reader} scores below their floors: {failed}"
