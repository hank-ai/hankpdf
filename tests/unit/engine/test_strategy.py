"""The route selector maps measured page properties to output layers."""

from __future__ import annotations

import pytest

from hankpdf.engine.strategy import PageStrategy, classify_page


@pytest.mark.parametrize(
    ("dominant", "picture", "ink", "flat", "wanted"),
    [
        (False, False, False, True, PageStrategy.BLANK),
        (False, False, True, True, PageStrategy.TEXT_ONLY),
        (True, True, False, False, PageStrategy.PHOTO_ONLY),
        (True, True, True, False, PageStrategy.PHOTO_ONLY),
        (False, False, True, False, PageStrategy.MIXED),
        (False, True, True, False, PageStrategy.MIXED_AND_PICTURES),
        (False, True, True, True, PageStrategy.TEXT_AND_PICTURES),
    ],
)
def test_classify_page(dominant, picture, ink, flat, wanted) -> None:
    result = classify_page(
        pictures_dominate=dominant, has_pictures=picture, has_ink=ink, flat_paper=flat
    )
    assert result is wanted


def test_sparse_scan_keeps_one_line_of_text_on_flat_paper() -> None:
    from hankpdf.engine.mask import build_mask
    from hankpdf.engine.rasterize import rasterize_page
    from hankpdf.engine.strategy import route_page
    from scripts.generate_corpus.make_compression_classes import sparse_text_page

    scan = rasterize_page(sparse_text_page(), page_index=0, dpi=300)
    mask = build_mask(scan, dpi=300)
    route = route_page(scan, mask=mask, render_dpi=300, bg_dpi=100)
    assert route.strategy == PageStrategy.TEXT_ONLY
