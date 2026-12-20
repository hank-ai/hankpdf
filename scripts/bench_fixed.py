"""Compare one HankPDF output per input with the four external tools.

Use a trusted full-page report and the original frozen fixture manifest.
Run from the source checkout with python -m scripts.bench_fixed.
"""

from __future__ import annotations

import argparse
import json
import math
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from hankpdf import CompressOptions
from scripts.bench_competitors import (
    BINARY_TOOLS,
    HANKPDF_MODES,
    SIZE_NOISE,
    SSIM_NOISE,
    Row,
    reaches,
    relate,
)
from scripts.bench_corpus import CERTIFIED_TAG, JSON_SCHEMA_VERSION, quality_summary

Record = dict[str, Any]


def _settings(report: Record) -> str:
    rules = report["head2head"]
    options = report["options"]
    overrides = report["options_overrides"]
    defaults = asdict(CompressOptions())
    if (
        report["schema_version"] != JSON_SCHEMA_VERSION
        or report["sample_pages"] != 0
        or report["ssim_pages"] not in (None, 0)
        or rules["size_noise"] != SIZE_NOISE
        or rules["ssim_noise"] != SSIM_NOISE
        or options != defaults | overrides
        or overrides.keys() - defaults.keys()
        or options["mode"] not in HANKPDF_MODES
        or type(options["max_workers"]) is not int
        or options["max_workers"] < 0
        or not math.isfinite(options["min_ratio"])
        or options["allow_certified_invalidation"]
    ):
        raise ValueError
    if options == defaults:
        return "default"
    if options == defaults | {"max_workers": options["max_workers"]}:
        return "worker_override"
    return "diagnostic"


def _index(records: list[Record], field: str) -> dict[str, Record]:
    indexed = {r[field]: r for r in records}
    if len(indexed) != len(records):
        raise ValueError
    return indexed


def _identity(fixture: Record, group: Record) -> tuple[Record, Record]:
    """Require one original file and one comparison for this fixture."""
    (source,) = group["file_results"]
    (comparison,) = group["head2head"]
    signed = CERTIFIED_TAG in fixture.get("tags", [])
    if (
        group["available"] is not True
        or comparison["label"] != group["id"]
        or not re.fullmatch("[0-9a-f]{64}", fixture["sha256"])
        or comparison["input_sha256"] != fixture["sha256"]
        or source["in_bytes"] != fixture["bytes"]
        or source["pages_total"] != fixture["pages"]
        or fixture["pages"] < 1
        or fixture["bytes"] < 1
        or (CERTIFIED_TAG in group["tags"]) != signed
        or comparison["certified"] is not signed
        or group["certified_invalidation_allowed"] is not signed
    ):
        raise ValueError
    return source, comparison


def _score(value: float) -> bool:
    return type(value) in (int, float) and -1 <= value <= 1


def _measured(data: Record, pages: int) -> Row | None:
    size = data["out_bytes"]
    values = data["page_ssims"]
    if (
        data["status"] not in ("ok", "passed_through")
        or type(size) is not int
        or size <= 0
        or data["quality_error"] is not None
        or data["vector_pages_rasterized"] != 0
        or len(values) != pages
        or not all(_score(v) for v in (data["ssim"], data["ssim_colour"], *values))
        or not math.isclose(data["ssim"], sum(values) / pages)
    ):
        return None
    return Row(data["tool"], "ok", size, data["ssim"], ssim_colour=data["ssim_colour"])


def _selected(source: Record, comparison: Record, mode: str) -> Row | None:
    (selected,) = [r for r in comparison["hankpdf_modes"] if r["default"] is True]
    if (
        comparison["default_mode"] != mode
        or selected["tool"] != f"hankpdf-{mode}"
        or selected["mode"] != mode
        or selected["out_bytes"] != source["out_bytes"]
        or selected["status"] != source["status"]
    ):
        raise ValueError
    pages = source["pages"]
    if (
        not selected["candidate"]
        or len(pages) != source["pages_total"]
        or any(
            p["index"] != index
            or p["in_annotations"] != p["out_annotations"]
            or (p["in_vector_marks"] and not p["out_vector_marks"])
            or not p.get("quality")
            or p["quality"]["ocr_error"] is not None
            or not _score(p["quality"]["ssim_colour"])
            for index, p in enumerate(pages)
        )
    ):
        return None
    quality = [p["quality"] for p in pages]
    if selected["page_ssims"] != [q["ssim"] for q in quality] or not math.isclose(
        selected["ssim_colour"], quality_summary(quality)["ssim_colour"]
    ):
        raise ValueError
    return _measured(selected, len(pages))


@dataclass(frozen=True)
class Trial:
    certified: bool
    input_bytes: int
    pages: int
    status: str
    chosen: Row | None
    rivals: dict[str, Row | None]
    missing: set[str]
    page_scores: dict[str, list[float]]


def _trial(fixture: Record, group: Record, mode: str) -> Trial:
    source, comparison = _identity(fixture, group)
    outputs = _index(comparison["competitors"], "tool")
    if outputs.keys() - {*BINARY_TOOLS, "hankpdf-main"}:
        raise ValueError
    missing = {t for t in BINARY_TOOLS if t not in outputs or outputs[t]["status"] == "not_run"}
    pages = fixture["pages"]
    chosen = None if source["refusal"] else _selected(source, comparison, mode)
    scores = {t: outputs[t]["page_ssims"] for t in BINARY_TOOLS if t not in missing}
    if chosen:
        for measure in ("ssim", "ssim_colour"):
            scores[measure] = [page["quality"][measure] for page in source["pages"]]
    return Trial(
        comparison["certified"],
        fixture["bytes"],
        pages,
        source["status"],
        chosen,
        {t: _measured(outputs[t], pages) for t in BINARY_TOOLS if t not in missing},
        missing,
        scores,
    )


def _match(trial: Trial, relations: dict[str, str]) -> tuple[str, int]:
    """Use only complete pairs. Keep a loss to any rival visible."""
    chosen = trial.chosen
    if not chosen or not chosen.out_bytes:
        return ("refused" if trial.status == "refused" else "invalid_output", 0)
    if chosen.out_bytes > trial.input_bytes:
        return "grew", 0
    if "unscored" in relations.values():
        return "incomplete", 0
    ahead = all(v == "ahead" for v in relations.values())
    eligible = [
        (r.out_bytes, relations[name])
        for name, r in trial.rivals.items()
        if r and r.out_bytes and (ahead or reaches(r, chosen))
    ]
    if not eligible:
        return "no_quality_match", 0
    smallest = min(size for size, _ in eligible)
    tied = {v for size, v in eligible if size == smallest}
    if trial.status == "passed_through" or chosen.out_bytes == trial.input_bytes:
        outcome = "unchanged"
    elif "behind" in relations.values():
        outcome = "loss"
    elif "trade" in tied:
        outcome = "trade"
    else:
        outcome = "potential_win" if tied == {"ahead"} else "tie"
    return outcome, smallest


def summarize(report: Record, manifest: Record) -> Record:
    """Return aggregate results. Reject inconsistent identities and repeated measurements."""
    settings = _settings(report)
    mode = report["options"]["mode"]
    fixtures = [
        entry if entry.get("id") is not None else dict(entry, id=Path(entry["filename"]).stem)
        for entry in manifest["fixtures"]
    ]
    frozen = _index(fixtures, "id")
    groups = _index(report["sets"], "id")
    if not frozen or frozen.keys() != groups.keys():
        raise ValueError
    distinct: dict[str, Trial] = {}
    for key, fixture in frozen.items():
        trial = _trial(fixture, groups[key], mode)
        if distinct.setdefault(fixture["sha256"], trial) != trial:
            raise ValueError

    outcomes: Counter[str] = Counter()
    missing: Counter[str] = Counter()
    tools: dict[str, Counter[str]] = {t: Counter() for t in BINARY_TOOLS}
    paired = hankpdf = external = behind = signed = signed_incomplete = 0
    for trial in distinct.values():
        missing.update(trial.missing)
        relations = {}
        for tool in BINARY_TOOLS:
            rival = trial.rivals.get(tool)
            relations[tool] = (
                relate(rival, [trial.chosen]).relation if trial.chosen and rival else "unscored"
            )
        if trial.certified:
            signed += 1
            signed_incomplete += "unscored" in relations.values()
            continue
        outcome, size = _match(trial, relations)
        outcomes[outcome] += 1
        if outcome in {"refused", "invalid_output", "grew"}:
            # A rejected HankPDF file supplies no pair for any rival.
            continue
        for tool, relation in relations.items():
            tools[tool][relation] += 1
        behind += "behind" in relations.values()
        if size and trial.chosen and trial.chosen.out_bytes:
            paired += 1
            hankpdf += trial.chosen.out_bytes
            external += size
    ordinary = len(distinct) - signed
    return {
        "complete": (
            paired == ordinary > 0
            and not signed_incomplete
            and report["ocr_enabled"] is True
            and report["errors"] == report["assert_failures"] == 0
        ),
        "ocr_enabled": report["ocr_enabled"] is True,
        "benchmark_errors": int(report["errors"]),
        "failed_assertions": int(report["assert_failures"]),
        "settings": settings,
        "mode": mode,
        "min_ratio": report["options"]["min_ratio"],
        "max_workers": report["options"]["max_workers"],
        "distinct": len(distinct),
        "pages": sum(t.pages for t in distinct.values()),
        "duplicates": len(groups) - len(distinct),
        "ordinary": ordinary,
        "certified": signed,
        "certified_incomplete": signed_incomplete,
        "missing_tools": {t: missing[t] for t in BINARY_TOOLS},
        "outcomes": outcomes,
        "relations": tools,
        "documents_behind_any_rival": behind,
        "paired_documents": paired,
        "paired_hankpdf_bytes": hankpdf,
        "paired_external_bytes": external,
    }


def _read(path: Path, role: str, parser: argparse.ArgumentParser) -> Record:
    try:
        return json.loads(path.read_bytes())
    except OSError:
        parser.error(f"Cannot read the {role}.")
    except ValueError:
        parser.error(f"Invalid JSON in the {role}.")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--manifest", type=Path, required=True, help="Frozen fixture manifest")
    args = parser.parse_args(argv)
    report = _read(args.report, "report", parser)
    manifest = _read(args.manifest, "manifest", parser)
    try:
        result = summarize(report, manifest)
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        parser.error("Check the fixture identities, options and full-page measurements.")
    print(json.dumps(result, indent=2))
    return 0 if result["complete"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
