"""Check fixed-mode comparisons on synthetic whole-file reports."""

from __future__ import annotations

import json
from dataclasses import asdict

import pytest

from hankpdf import CompressOptions
from scripts.bench_competitors import BINARY_TOOLS
from scripts.bench_fixed import main, summarize


def sample(*keys):
    manifest = {"fixtures": []}
    report = {
        "schema_version": 1,
        "sample_pages": 0,
        "ssim_pages": None,
        "options": asdict(CompressOptions()),
        "options_overrides": {},
        "ocr_enabled": True,
        "errors": 0,
        "assert_failures": 0,
        "head2head": {"size_noise": 0.01, "ssim_noise": 0.002},
        "sets": [],
    }
    for index, key in enumerate(keys):
        name = f"fixture-{index}"
        signed = key == "c"
        tags = ["certified-signature"] if signed else []
        fixture = {"id": name, "sha256": key * 64, "bytes": 2000, "pages": 1, "tags": tags}
        manifest["fixtures"].append(fixture)
        page = {
            "index": 0,
            "in_annotations": 1,
            "out_annotations": 1,
            "in_vector_marks": True,
            "out_vector_marks": True,
            "quality": {"ocr_error": None, "ssim": 0.99, "ssim_colour": 0.99},
        }
        source = {
            "in_bytes": 2000,
            "pages_total": 1,
            "pages": [page],
            "status": "ok",
            "refusal": None,
            "out_bytes": 900,
        }
        output = {
            "status": "ok",
            "ssim": 0.99,
            "ssim_colour": 0.99,
            "page_ssims": [0.99],
            "vector_pages_rasterized": 0,
            "quality_error": None,
            "out_bytes": 1000,
        }
        selected = dict(
            output,
            mode="standard",
            tool="hankpdf-standard",
            default=True,
            candidate=True,
            out_bytes=900,
        )
        comparison = {
            "input_sha256": key * 64,
            "certified": signed,
            "label": name,
            "default_mode": "standard",
            "hankpdf_modes": [
                dict(selected, mode="fast", tool="hankpdf-fast", default=False, out_bytes=450),
                selected,
            ],
            "competitors": [dict(output, tool=tool) for tool in BINARY_TOOLS],
        }
        report["sets"].append(
            {
                "id": name,
                "tags": tags.copy(),
                "available": True,
                "certified_invalidation_allowed": signed,
                "file_results": [source],
                "head2head": [comparison],
            }
        )
    return report, manifest


def test_one_output_and_one_pair_per_distinct_ordinary_input():
    report, manifest = sample("a", "a", "b", "c", "d")
    report["options_overrides"]["max_workers"] = report["options"]["max_workers"] = 3
    report["sets"][2]["head2head"][0]["competitors"][0]["out_bytes"] = 800
    report["sets"][4]["head2head"][0]["competitors"][1].update(out_bytes=600, ssim_colour=0.9)
    manifest["fixtures"][4]["bytes"] = report["sets"][4]["file_results"][0]["in_bytes"] = 900
    report["sets"].reverse()
    result = summarize(report, manifest)
    assert result["complete"]
    assert result["settings"] == "worker_override"
    assert result["ordinary"] == 3
    assert result["certified"] == 1
    assert result["duplicates"] == 1
    assert result["outcomes"] == {"potential_win": 1, "loss": 1, "unchanged": 1}
    assert result["relations"]["ocrmypdf"]["undercut"] == 1
    assert result["paired_documents"] == 3
    assert result["paired_hankpdf_bytes"] == 2700
    assert result["paired_external_bytes"] == 2800
    assert "fixture-" not in json.dumps(result)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("id", "other"),
        ("sha256", "b" * 64),
        ("bytes", 1999),
        ("pages", 2),
        ("tags", ["certified-signature"]),
    ],
)
def test_same_count_cannot_hide_a_substitution(field, value):
    report, manifest = sample("a")
    manifest["fixtures"][0][field] = value
    with pytest.raises(ValueError):
        summarize(report, manifest)


def test_conflicting_duplicate_cannot_depend_on_report_order():
    report, manifest = sample("a", "a")
    report["sets"][1]["head2head"][0]["competitors"][0]["out_bytes"] = 700
    with pytest.raises(ValueError):
        summarize(report, manifest)


def test_equal_averages_cannot_hide_different_pages():
    report, manifest = sample("a", "a")
    for index, group in enumerate(report["sets"]):
        manifest["fixtures"][index]["pages"] = 2
        (source,) = group["file_results"]
        source["pages_total"] = 2
        source["pages"].append(dict(source["pages"][0], index=1))
        (comparison,) = group["head2head"]
        for row in comparison["competitors"] + comparison["hankpdf_modes"]:
            row["page_ssims"] = [0.99, 0.99]
        comparison["competitors"][0]["page_ssims"] = [0.98, 1.0] if index else [1.0, 0.98]
    with pytest.raises(ValueError):
        summarize(report, manifest)


def test_implicit_fixture_id_and_certified_refusal(tmp_path, capsys):
    report, manifest = sample("a", "c")
    entry = manifest["fixtures"][0]
    entry["filename"] = entry.pop("id") + ".pdf"
    certified = report["sets"][1]
    certified["file_results"][0].update(status="refused", refusal="CertifiedPDFError")
    certified["head2head"][0]["hankpdf_modes"][1].update(status="refused", candidate=False)
    source = tmp_path / "report.json"
    frozen = tmp_path / "manifest.json"
    source.write_text(json.dumps(report))
    frozen.write_text(json.dumps(manifest))
    assert main([str(source), "--manifest", str(frozen)]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["certified_incomplete"] == 1
    assert result["paired_documents"] == 1
    assert result["paired_hankpdf_bytes"] == 900
    assert result["paired_external_bytes"] == 1000


def test_input_errors_name_the_role_without_exposing_paths_or_contents(tmp_path, capsys):
    report = tmp_path / "sensitive-report"
    manifest = tmp_path / "sensitive-manifest"
    for message in ("Cannot read the report", "Invalid JSON in the manifest"):
        with pytest.raises(SystemExit) as exc:
            main([str(report), "--manifest", str(manifest)])
        assert exc.value.code == 2
        output = capsys.readouterr()
        assert not output.out
        assert message in output.err
        assert "sensitive" not in output.err
        report.write_text("{}")
        manifest.write_text("sensitive data")


def test_incomplete_tool_or_page_does_not_contribute_paired_bytes(tmp_path, capsys):
    report, manifest = sample("a", "b", "c", "d")
    report["sets"][0]["head2head"][0]["competitors"].pop(0)
    report["sets"][1]["file_results"][0]["pages"][0]["out_annotations"] = 0
    report["sets"][3]["head2head"][0]["competitors"][0]["page_ssims"] = []
    source = tmp_path / "report.json"
    frozen = tmp_path / "manifest.json"
    source.write_text(json.dumps(report))
    frozen.write_text(json.dumps(manifest))
    assert main([str(source), "--manifest", str(frozen)]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["ordinary"] == 3
    assert result["outcomes"] == {"incomplete": 2, "invalid_output": 1}
    assert result["missing_tools"]["qpdf"] == 1
    assert result["relations"]["qpdf"]["unscored"] == 2
    assert result["relations"]["ocrmypdf"] == {"ahead": 2}
    assert result["paired_documents"] == result["paired_external_bytes"] == 0


def test_fixed_settings_and_selected_output_must_agree():
    report, manifest = sample("a")
    report["options"]["min_ratio"] = report["options_overrides"]["min_ratio"] = 1.0
    assert summarize(report, manifest)["settings"] == "diagnostic"
    report["sets"][0]["head2head"][0]["hankpdf_modes"][0]["default"] = True
    with pytest.raises(ValueError):
        summarize(report, manifest)
