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
