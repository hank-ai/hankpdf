"""Render planning and quality profiles on a native catalog and a printed scan."""

from __future__ import annotations

import io

import pikepdf
import pytest

from hankpdf import CompressOptions, _page_need_upper_bound_bytes
from hankpdf.engine.geometry import scan_page_geometry
from hankpdf.engine.profile import resolve_background_profile, resolve_inplace_profile
from hankpdf.engine.render_plan import plan_page_render
from tests.product_fixtures import bitonal_scan, native_document


@pytest.mark.parametrize(
    ("mode", "bg_dpi", "chroma", "mean"),
    [
        ("fast", 100, "4:2:0", 0.975),
        ("standard", 100, "4:2:0", 0.985),
        ("safe", 150, "4:4:4", 0.99),
    ],
)
def test_profile_defaults_and_explicit_controls(mode, bg_dpi, chroma, mean) -> None:
    options = CompressOptions(mode=mode)
    assert resolve_background_profile(options) == (bg_dpi, chroma)
    assert resolve_inplace_profile(options).mean_floor == mean
    overrides = CompressOptions(
        mode=mode,
        target_bg_dpi=125,
        bg_chroma_subsampling="4:4:4",
        inplace_target_dpi=275,
        inplace_ssim_floor=0.995,
    )
    assert resolve_background_profile(overrides) == (125, "4:4:4")
    applied = resolve_inplace_profile(overrides)
    assert (applied.target_dpi, applied.mean_floor) == (275, 0.995)
    assert applied.colour_tile_floor == resolve_inplace_profile(options).colour_tile_floor


def test_image_only_render_uses_printed_resolution() -> None:
    with pikepdf.open(io.BytesIO(bitonal_scan())) as pdf:
        geometry = scan_page_geometry(pdf.pages[0])
    assert geometry.native_dpi() == pytest.approx(240)
    standard = plan_page_render(geometry, mode_dpi=300, profile_bg_dpi=150, is_safe=False)
    safe = plan_page_render(geometry, mode_dpi=300, profile_bg_dpi=150, is_safe=True)
    assert standard.image_only
    assert standard.render_dpi == 240
    assert standard.escalated_dpi == 300
    assert (standard.bg_dpi, safe.bg_dpi) == (120, 150)


def test_native_marks_keep_resolution_and_memory_budget_on_scaled_pages() -> None:
    with pikepdf.open(io.BytesIO(native_document(1))) as pdf:
        page = pdf.pages[0]
        page.UserUnit = 2
        page.Rotate = 90
        geometry = scan_page_geometry(page)
    plan = plan_page_render(geometry, mode_dpi=300, profile_bg_dpi=100, is_safe=False)
    assert not plan.image_only
    assert plan.render_dpi == 600
    assert plan.bg_dpi == 200
    assert _page_need_upper_bound_bytes((180, 240), 300, 2) == _page_need_upper_bound_bytes(
        (180, 240), 600
    )
