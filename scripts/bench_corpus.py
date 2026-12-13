#!/usr/bin/env python3
"""Benchmark hankpdf compression over named sets of PDFs.

Usage::

    uv run python scripts/bench_corpus.py --manifest <file> --label <name>
        [--out <dir>] [--sample-pages N] [--ssim-pages N] [--only <set,set>]
        [--opts "k=v,k=v"] [--compare <baseline.json>]
        [--assert "<set|*>:<metric><op><number>" ...]
        [--competitors <name,name>] [--competitor-timeout <seconds>]

The harness compresses each file in each set with ``CompressOptions``
defaults plus ``--opts``. It prints one markdown table row per set. It
writes per-file and per-page detail to ``<out>/<label>.json`` when you give
``--out``. With ``--competitors``, it also runs other tools on each file and
compresses each file in the two other hankpdf modes. It prints one
``HEAD2HEAD`` line per file (see ``scripts/bench_competitors.py``).

Manifest shapes
---------------
Local shape::

    {"schema_version": 1, "sets": [
        {"id": "phone-photo", "class": "scanned", "paths": ["~/x.pdf"]},
        {"id": "native", "class": "native", "glob": "~/dir/*.pdf"}]}

Corpus shape (``tests/corpus/manifest.json``): each fixture is one set. The
set id is the fixture ``id``, or the file name stem when the fixture has no
``id``. The set class is the fixture ``class``. The file is
``tests/corpus/_cache/<filename>``.

Page selection
--------------
:func:`even_indices` is the only page selection rule. ``--sample-pages N``
compresses an in-memory slice of N evenly spaced pages. ``--sample-pages 0``
compresses the whole file. Then ``--ssim-pages N`` picks the quality pages
with the same rule, so the indices match a sampled baseline of the same N.
Without ``--ssim-pages``, a whole-file run measures quality on every page.
A sampled run always builds the slice, also when N covers every page.

Definitions
-----------
Visible vector marks: a page has visible vector marks when its content
stream (and its Form XObjects, to a depth of 4) does one of these:

* It runs a text-showing operator (``Tj``, ``TJ``, ``'``, ``"``) while the
  text render mode (``Tr``) is not 3 (invisible).
* It runs path-painting operators (``S s f F f* B B* b b*``). An input page
  needs more than 4 of them. An output page needs more than 2 of them, so
  that one background rectangle fill does not count.

``vector_pages_rasterized`` counts measured pages where the input page has
visible vector marks and the output page has none.

``annotations_lost`` counts, over the measured pages, the input annotations
that are missing on the matching output page: for each page, the positive
difference between its input and output ``/Annots`` counts.

Single full-page image: a page that draws exactly one image XObject, places
it over at least 95% of the page area, and shows no visible text. The
quality render of such a page uses the pixel width of that image. All other
pages render at 150 DPI.

Mask: an image with ``/ImageMask true`` or 1 bit per component. Any other
image is a continuous-tone image.

Quality numbers
---------------
The harness renders each quality page from the input and from the output
at the same scale. It computes four numbers for each page:

``ssim``
    The mean SSIM of the luma (``hankpdf.engine.verifier.ssim_score``).
``ssim_colour``
    The lowest of the three per-channel mean SSIM values. The harness
    scores R, G and B separately. Colour damage at equal luma lowers this
    number and does not lower ``ssim``.
``tile_min``
    The lowest tile value on luma. A tile is a 50 x 50 px square, and its
    value is the mean of the SSIM map inside the square. The harness does
    not use the partial tiles at the right and bottom edges. A page side
    shorter than 50 px gives a tile as long as that side. One small damaged
    area lowers this number and does not lower ``ssim`` much.
``tile_min_colour``
    The same as ``tile_min``, the lowest over R, G and B.

The set metrics are ``ssim`` and ``ssim_colour`` (means over the quality
pages), ``tile_min`` and ``tile_min_colour`` (the lowest page values). The
JSON and ``--assert`` have all four. The markdown table shows ``ssim``
only. The harness computes the SSIM map one channel at a time, in bands of
rows (see :func:`ssim_detail` for the banded implementation).

Certified files
---------------
A manifest entry can have a ``tags`` list. When the list has
``certified-signature``, every hankpdf run on that set uses
``allow_certified_invalidation=true``. The harness prints a ``NOTE`` line
for the set. The JSON records ``certified_invalidation_allowed``.

Privacy
-------
The harness never prints or stores an input path or a raw file name. It
uses the set id and ``redact_filename`` labels. The JSON keeps a SHA-1 of
the resolved path so that two runs can match files.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import importlib.util
import io
import json
import math
import re
import shutil
import sys
import tempfile
import time
import types
import typing
from collections import Counter, deque
from collections.abc import Iterable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import numpy as np
import pikepdf
import pypdfium2 as pdfium
from PIL import Image, ImageChops
from scipy.ndimage import uniform_filter  # type: ignore[import-untyped]

from hankpdf import CompressError, CompressOptions, compress
from hankpdf._limits import MAX_BOMB_PIXELS
from hankpdf.engine._pdfium import open_document
from hankpdf.engine.geometry import PlacedImage, ScanBudgets, scan_page_geometry
from hankpdf.engine.ocr import tesseract_word_boxes
from hankpdf.engine.verifier import _page_has_color, digit_multiset_match, ssim_score
from hankpdf.types import ProgressEvent
from hankpdf.utils.log import redact_filename

ROOT = Path(__file__).resolve().parent.parent
CORPUS_CACHE_DIR = ROOT / "tests" / "corpus" / "_cache"

JSON_SCHEMA_VERSION = 1
DEFAULT_SAMPLE_PAGES = 12
DEFAULT_RENDER_DPI = 150.0
OCR_MAX_WORKERS = 3
OCR_TIMEOUT_SECONDS = 120.0
FORM_DEPTH_CENSUS = 1
FULL_PAGE_AREA_FRACTION = 0.95
RGB_BG_AREA_FRACTION = 0.50
# The harness metric vector_pages_rasterized keeps its own looser path rule.
# The engine render plan is stricter: one path paint is a non-image mark.
INPUT_PATH_PAINT_MIN = 5  # more than 4
OUTPUT_PATH_PAINT_MIN = 3  # more than 2
_PT_PER_INCH = 72.0

_PAGE_DONE_RE = re.compile(r"^page (\d+)/(\d+) done: strategy=")
_ASSERT_RE = re.compile(
    r"^(?P<set>[^:]+):(?P<metric>[A-Za-z_][A-Za-z0-9_]*)(?P<op>>=|<=)(?P<num>[-+0-9.eE]+)$"
)

TABLE_COLUMNS = (
    "set",
    "files",
    "pages",
    "in_MB",
    "out_MB",
    "ratio",
    "KB/page",
    "ssim",
    "ssim_delta",
    "digits_ok",
    "digit_agreement",
    "routes",
    "bg_KB/page",
    "mask_KB/page",
)

BASE_METRICS = (
    "files",
    "pages",
    "in_mb",
    "out_mb",
    "ratio",
    "kb_per_page",
    "wall_s",
    "ssim",
    "ssim_colour",
    "tile_min",
    "tile_min_colour",
    "digits_ok",
    "digit_agreement",
    "colour_preserved_pages_pct",
    "bg_kb_per_page",
    "mask_kb_per_page",
    "max_layer_px_over_source",
    "rgb_bg_pages",
    "vector_pages_rasterized",
    "annotations_lost",
    "inflated_files",
    "error_files",
    "refused_files",
)
COMPARE_METRICS = (
    "ssim_delta",
    "digits_ok_delta",
    "digit_agreement_delta",
    "bg_kb_per_page_ratio_vs_baseline",
    "mask_kb_per_page_ratio_vs_baseline",
    "baseline_photo_pages_mb",
)
# File counts per set from the head-to-head rule (scripts/bench_competitors.py).
# They have a value only when --competitors is given.
H2H_METRICS = (
    "h2h_ahead",
    "h2h_ahead_worked",
    "h2h_level",
    "h2h_behind",
    "h2h_undercut",
    "h2h_trade",
    "h2h_dominated",
)
ALL_METRICS = frozenset(BASE_METRICS + COMPARE_METRICS + H2H_METRICS)

# A manifest tag. The file carries a certifying signature. The harness sets
# allow_certified_invalidation for every hankpdf run on such a file.
CERTIFIED_TAG = "certified-signature"

# Local quality: the SSIM map is averaged over square tiles of this size.
TILE_PX = 50
_SSIM_WIN = 7  # the skimage default window for uniform weights
_SSIM_K1 = 0.01
_SSIM_K2 = 0.03
_SSIM_DATA_RANGE = 255.0
_SSIM_BAND_ROWS = 250  # rows per band of the SSIM map; a multiple of TILE_PX


class BenchUsageError(Exception):
    """Bad manifest, flag or assert spec. The CLI exits with code 2."""


# --------------------------------------------------------------------------
# Page selection
# --------------------------------------------------------------------------


def even_indices(n_pages: int, k: int) -> list[int]:
    """Return ``k`` evenly spaced page indices from the first to the last page.

    ``k == 0`` or ``k >= n_pages`` returns every index. The result is sorted
    and has no duplicates.

    >>> even_indices(10, 0)
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9]
    >>> even_indices(10, 3)
    [0, 4, 9]
    >>> even_indices(10, 1)
    [0]
    """
    if n_pages <= 0:
        return []
    if k <= 0 or k >= n_pages:
        return list(range(n_pages))
    if k == 1:
        return [0]
    step = (n_pages - 1) / (k - 1)
    return sorted({round(i * step) for i in range(k)})


# --------------------------------------------------------------------------
# Manifest
# --------------------------------------------------------------------------


@dataclass
class BenchSet:
    """One named set of input files."""

    id: str
    cls: str
    files: list[Path] = field(default_factory=list)
    unavailable_reason: str | None = None
    tags: list[str] = field(default_factory=list)
    local_inputs: bool = False

    @property
    def certified(self) -> bool:
        """True when the manifest tags the set ``certified-signature``."""
        return CERTIFIED_TAG in self.tags


def _expand(p: str) -> Path:
    return Path(p).expanduser()


def _glob(pattern: str) -> list[Path]:
    """Return the sorted files that match ``pattern`` (``~`` expanded)."""
    p = _expand(pattern)
    if p.is_absolute():
        hits = Path(p.anchor).glob(str(p.relative_to(p.anchor)))
    else:
        hits = Path().glob(str(p))
    return sorted(h for h in hits if h.is_file())


def _tags(entry: dict[str, Any], name: str) -> list[str]:
    tags = entry.get("tags", [])
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        msg = f"{name}: 'tags' must be a list of strings"
        raise BenchUsageError(msg)
    return list(tags)


def _local_set(entry: dict[str, Any]) -> BenchSet:
    set_id = entry.get("id")
    if not isinstance(set_id, str) or not set_id:
        msg = "every local set needs a non-empty string 'id'"
        raise BenchUsageError(msg)
    cls = str(entry.get("class", "unknown"))
    paths = entry.get("paths", [])
    pattern = entry.get("glob")
    if not isinstance(paths, list) or (pattern is not None and not isinstance(pattern, str)):
        msg = f"set {set_id}: 'paths' must be a list and 'glob' a string"
        raise BenchUsageError(msg)
    if not paths and pattern is None:
        msg = f"set {set_id}: give 'paths', 'glob' or both"
        raise BenchUsageError(msg)
    bset = BenchSet(id=set_id, cls=cls, tags=_tags(entry, f"set {set_id}"), local_inputs=True)
    reasons: list[str] = []
    listed = [_expand(str(p)) for p in paths]
    missing = [p for p in listed if not p.is_file()]
    if missing:
        reasons.append(f"{len(missing)} of {len(listed)} listed files missing")
    found: list[Path] = [p for p in listed if p.is_file()]
    if pattern is not None:
        matched = _glob(pattern)
        if not matched:
            reasons.append("glob matched no files")
        found.extend(matched)
    if reasons:
        bset.unavailable_reason = "; ".join(reasons)
    else:
        seen: set[Path] = set()
        for p in found:
            resolved = p.resolve()
            if resolved not in seen:
                seen.add(resolved)
                bset.files.append(resolved)
    return bset


def _corpus_set(entry: dict[str, Any], cache_dir: Path) -> BenchSet:
    filename = entry.get("filename")
    if not isinstance(filename, str) or not filename:
        msg = "every corpus fixture needs a 'filename'"
        raise BenchUsageError(msg)
    # The same rule as scripts/fetch_corpus.py: a plain file name of the
    # cache directory. A name with a directory part would make this harness
    # read (and time, and render) any file that the manifest points at.
    if (
        filename in (".", "..")
        or Path(filename).name != filename
        or "\\" in filename
        or "\0" in filename
    ):
        msg = "a corpus fixture 'filename' must be a plain file name of the cache directory"
        raise BenchUsageError(msg)
    fixture_id = entry.get("id")
    if fixture_id is not None and (not isinstance(fixture_id, str) or not fixture_id):
        msg = f"fixture {filename}: 'id' must be a non-empty string"
        raise BenchUsageError(msg)
    bset = BenchSet(
        id=fixture_id or Path(filename).stem,
        cls=str(entry.get("class", "unknown")),
        tags=_tags(entry, f"fixture {filename}"),
    )
    target = cache_dir / filename
    if target.is_file():
        bset.files.append(target.resolve())
    else:
        bset.unavailable_reason = "not in tests/corpus/_cache (run scripts/fetch_corpus.py)"
    return bset


def load_manifest(path: Path, *, cache_dir: Path = CORPUS_CACHE_DIR) -> list[BenchSet]:
    """Read a local-shape or corpus-shape manifest and return its sets."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        msg = f"cannot read manifest: {type(e).__name__}"
        raise BenchUsageError(msg) from e
    if not isinstance(raw, dict):
        msg = "manifest must be a JSON object"
        raise BenchUsageError(msg)
    if "sets" in raw:
        sets = [_local_set(e) for e in raw["sets"]]
    elif "fixtures" in raw:
        sets = [_corpus_set(e, cache_dir) for e in raw["fixtures"]]
    else:
        msg = "manifest needs a 'sets' list or a 'fixtures' list"
        raise BenchUsageError(msg)
    ids = [s.id for s in sets]
    dupes = sorted(k for k, v in Counter(ids).items() if v > 1)
    if dupes:
        msg = f"duplicate set ids: {','.join(dupes)}"
        raise BenchUsageError(msg)
    return sets


# --------------------------------------------------------------------------
# --opts coercion
# --------------------------------------------------------------------------

_TRUE = frozenset({"true", "1", "yes", "on"})
_FALSE = frozenset({"false", "0", "no", "off"})
_NONE = frozenset({"none", "null"})


def _to_bool(raw: str) -> bool:
    low = raw.lower()
    if low in _TRUE:
        return True
    if low in _FALSE:
        return False
    raise ValueError(raw)


_SCALAR_COERCERS: dict[Any, Any] = {bool: _to_bool, int: int, float: float, str: str}


def _coerce_scalar(name: str, raw: str, typ: Any) -> Any:
    if typing.get_origin(typ) is Literal:
        allowed = typing.get_args(typ)
        if raw not in allowed:
            msg = f"--opts {name}={raw}: expected one of {', '.join(map(str, allowed))}"
            raise BenchUsageError(msg)
        return raw
    coerce = _SCALAR_COERCERS.get(typ)
    if coerce is None:
        msg = f"--opts {name}: field type {typ!r} is not supported"
        raise BenchUsageError(msg)
    try:
        return coerce(raw)
    except ValueError as e:
        msg = f"--opts {name}={raw}: expected a {typ.__name__}"
        raise BenchUsageError(msg) from e


def _coerce_value(name: str, raw: str, typ: Any) -> Any:
    origin = typing.get_origin(typ)
    if origin is typing.Union or origin is types.UnionType:
        args = typing.get_args(typ)
        non_none = [a for a in args if a is not type(None)]
        if type(None) in args and raw.lower() in _NONE:
            return None
        if len(non_none) != 1:
            msg = f"--opts {name}: union type {typ!r} is not supported"
            raise BenchUsageError(msg)
        return _coerce_scalar(name, raw, non_none[0])
    return _coerce_scalar(name, raw, typ)


def parse_opts(spec: str | None) -> dict[str, Any]:
    """Parse ``"k=v,k=v"`` into typed ``CompressOptions`` overrides.

    A value may contain ``:`` (for example ``bg_chroma_subsampling=4:4:4``).
    An unknown field raises :class:`BenchUsageError`.
    """
    if not spec:
        return {}
    hints = typing.get_type_hints(CompressOptions)
    names = {f.name for f in dataclasses.fields(CompressOptions)}
    out: dict[str, Any] = {}
    for part in spec.split(","):
        item = part.strip()
        if not item:
            continue
        if "=" not in item:
            msg = f"--opts entry {item!r} needs the form field=value"
            raise BenchUsageError(msg)
        key, value = (s.strip() for s in item.split("=", 1))
        if key not in names:
            msg = f"--opts: unknown CompressOptions field {key!r}"
            raise BenchUsageError(msg)
        out[key] = _coerce_value(key, value, hints[key])
    return out


def build_options(overrides: dict[str, Any]) -> CompressOptions:
    """Return ``CompressOptions`` defaults with ``overrides`` applied."""
    return dataclasses.replace(CompressOptions(), **overrides)


# --------------------------------------------------------------------------
# Asserts
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class AssertSpec:
    """One ``--assert`` rule."""

    target: str
    metric: str
    op: Literal[">=", "<="]
    number: float
    raw: str


def parse_assert(spec: str) -> AssertSpec:
    """Parse ``"<set|*>:<metric><op><number>"``."""
    m = _ASSERT_RE.match(spec.strip())
    if m is None:
        msg = f"--assert {spec!r}: expected <set|*>:<metric><op><number> with op >= or <="
        raise BenchUsageError(msg)
    metric = m.group("metric")
    if metric not in ALL_METRICS:
        msg = f"--assert {spec!r}: unknown metric {metric!r}"
        raise BenchUsageError(msg)
    try:
        number = float(m.group("num"))
    except ValueError as e:
        msg = f"--assert {spec!r}: bad number"
        raise BenchUsageError(msg) from e
    op: Literal[">=", "<="] = ">=" if m.group("op") == ">=" else "<="
    return AssertSpec(m.group("set").strip(), metric, op, number, spec)


def fmt_num(value: float | None) -> str:
    """Format a metric value for assert lines and the table."""
    if value is None:
        return "-"
    if isinstance(value, bool):
        return str(int(value))
    if isinstance(value, int):
        return str(value)
    if value.is_integer():
        return f"{value:.0f}"
    return f"{value:.4f}"


def evaluate_asserts(
    specs: Sequence[AssertSpec],
    set_metrics: dict[str, dict[str, Any] | None],
) -> tuple[list[str], int]:
    """Evaluate asserts. Return the printed lines and the FAIL count.

    ``set_metrics`` maps every set in the run to its metrics dict, or to
    ``None`` when the set is unavailable.
    """
    lines: list[str] = []
    fails = 0
    for spec in specs:
        if spec.target == "*":
            targets = list(set_metrics)
            wildcard = True
        else:
            targets = [spec.target]
            wildcard = False
        for set_id in targets:
            metrics = set_metrics.get(set_id)
            value = None if metrics is None else metrics.get(spec.metric)
            if value is None:
                if wildcard:
                    lines.append(f"ASSERT SKIP {set_id} {spec.metric} unavailable")
                else:
                    fails += 1
                    lines.append(
                        f"ASSERT FAIL {set_id} {spec.metric} unavailable {spec.op} {spec.number:g}"
                    )
                continue
            ok = value >= spec.number if spec.op == ">=" else value <= spec.number
            word = "PASS" if ok else "FAIL"
            if not ok:
                fails += 1
            lines.append(
                f"ASSERT {word} {set_id} {spec.metric} {fmt_num(value)} {spec.op} {spec.number:g}"
            )
    return lines, fails


# --------------------------------------------------------------------------
# Content-stream walks: image census and visible vector marks
# --------------------------------------------------------------------------


@dataclass
class ImageRecord:
    """One image XObject drawn on a page."""

    filter: str
    width: int
    height: int
    bits: int
    components: int | None
    image_mask: bool
    stream_bytes: int
    placed_area_pt2: float
    placements: int = 1
    role: str = "drawn"  # "drawn", or "smask"/"mask" for a drawn image's attached mask

    @property
    def is_mask(self) -> bool:
        """True for ``/ImageMask true`` or 1 bit per component."""
        return self.image_mask or self.bits == 1

    @property
    def pixels(self) -> int:
        """Return width times height."""
        return self.width * self.height


@dataclass
class PageScan:
    """What one content-stream walk found on a page."""

    page_area_pt2: float
    images: list[ImageRecord] = field(default_factory=list)
    image_draws: int = 0
    visible_text_ops: int = 0
    path_paint_ops: int = 0
    annotations: int = 0  # entries in the page's /Annots

    def has_vector_marks(self, *, output_side: bool) -> bool:
        """Apply the visible-vector-marks rule from the module docstring."""
        need = OUTPUT_PATH_PAINT_MIN if output_side else INPUT_PATH_PAINT_MIN
        return self.visible_text_ops > 0 or self.path_paint_ops >= need

    def single_full_page_image(self) -> ImageRecord | None:
        """Return the image when the page is one full-page image and no visible text."""
        drawn = [r for r in self.images if r.role == "drawn"]
        if self.image_draws != 1 or len(drawn) != 1 or self.visible_text_ops > 0:
            return None
        rec = drawn[0]
        if self.page_area_pt2 <= 0:
            return None
        if rec.placed_area_pt2 < FULL_PAGE_AREA_FRACTION * self.page_area_pt2:
            return None
        return rec


def _page_area(page: pikepdf.Page) -> float:
    box = [float(v) for v in page.mediabox]
    return abs(box[2] - box[0]) * abs(box[3] - box[1])


_HARNESS_SCAN_BUDGETS = ScanBudgets(max_operators=sys.maxsize, max_form_invocations=sys.maxsize)


def scan_page(page: pikepdf.Page) -> PageScan:
    """Walk one page's content stream and Form XObjects.

    The walk is :func:`hankpdf.engine.geometry.scan_page_geometry`, the same
    one the engine uses to plan the render. This function builds the
    census from its placements. The census keeps image XObjects placed on
    the page or one Form XObject deep, one record per object, and counts
    image XObject draws at every depth. Inline images are not in the census.
    """
    scan = PageScan(page_area_pt2=_page_area(page))
    by_objgen: dict[tuple[int, int], ImageRecord] = {}
    order: list[ImageRecord] = []

    def _on_image(placed: PlacedImage, stream: pikepdf.Stream | None) -> None:
        if stream is None or placed.object_id is None:
            return
        if placed.role == "drawn":
            scan.image_draws += 1
        if placed.form_depth > FORM_DEPTH_CENSUS:
            return
        key = placed.object_id
        rec = by_objgen.get(key)
        if rec is not None:
            rec.placements += 1
            rec.placed_area_pt2 = max(rec.placed_area_pt2, placed.placed_area_pt2)
            return
        rec = ImageRecord(
            filter=placed.filter,
            width=placed.width_px,
            height=placed.height_px,
            bits=placed.bits_per_component,
            components=placed.components,
            image_mask=bool(stream.get("/ImageMask", False)),
            stream_bytes=len(stream.read_raw_bytes()),
            placed_area_pt2=placed.placed_area_pt2,
            role=placed.role,
        )
        by_objgen[key] = rec
        order.append(rec)

    # The harness reads a local corpus it trusts and needs the full counts,
    # so the operator and form budgets are lifted. The decode byte budget
    # and the filter rules stay: the harness cannot count what it cannot read.
    geometry = scan_page_geometry(page, on_image=_on_image, budgets=_HARNESS_SCAN_BUDGETS)
    if geometry.incomplete:
        msg = (
            "content stream scan incomplete: "
            f"parse_failed={geometry.parse_failed}, depth_limit_hit={geometry.depth_limit_hit}, "
            f"budget_exceeded={geometry.budget_exceeded}, "
            f"unsupported_stream={geometry.unsupported_stream}"
        )
        raise pikepdf.PdfError(msg)
    scan.images = order
    scan.annotations = len(geometry.annotation_subtypes)
    scan.visible_text_ops = geometry.visible_text_ops
    scan.path_paint_ops = geometry.path_paint_ops
    return scan


def scan_pdf(data: bytes) -> list[PageScan]:
    """Return one :class:`PageScan` per page of ``data``."""
    with pikepdf.open(io.BytesIO(data)) as pdf:
        return [scan_page(p) for p in pdf.pages]


def census_summary(scan: PageScan) -> dict[str, Any]:
    """Return the per-page census fields stored in the JSON."""
    mask_bytes = sum(r.stream_bytes for r in scan.images if r.is_mask)
    ct_bytes = sum(r.stream_bytes for r in scan.images if not r.is_mask)
    rgb_bg = any(
        not r.is_mask
        and r.components == 3  # noqa: PLR2004
        and r.placed_area_pt2 > RGB_BG_AREA_FRACTION * scan.page_area_pt2
        for r in scan.images
    )
    return {
        "has_mask": any(r.is_mask for r in scan.images),
        "mask_bytes": mask_bytes,
        "ct_bytes": ct_bytes,
        "rgb_bg": rgb_bg,
        "max_image_px": max((r.pixels for r in scan.images), default=0),
        "images": [dataclasses.asdict(r) for r in scan.images],
    }


# --------------------------------------------------------------------------
# Rendering and quality
# --------------------------------------------------------------------------


def _render(doc: pdfium.PdfDocument, index: int, scale: float) -> Image.Image:
    page = doc[index]
    try:
        bitmap = page.render(scale=scale)
        try:
            return bitmap.to_pil().convert("RGB")
        finally:
            bitmap.close()
    finally:
        page.close()


def render_scale(width_pt: float, height_pt: float, src_scan: PageScan) -> tuple[float, bool]:
    """Return the render scale for a quality page and whether the cap lowered it.

    A single full-page image renders at its own pixel width. Other pages
    render at 150 DPI. The scale is lowered when the bitmap would pass
    ``MAX_BOMB_PIXELS``, the same cap the engine uses before rendering.
    """
    rec = src_scan.single_full_page_image()
    scale = (
        rec.width / width_pt
        if rec is not None and width_pt > 0
        else DEFAULT_RENDER_DPI / _PT_PER_INCH
    )
    px = (width_pt * scale) * (height_pt * scale)
    if px > MAX_BOMB_PIXELS:
        return scale * math.sqrt(MAX_BOMB_PIXELS / px), True
    return scale, False


def tesseract_available() -> bool:
    """Return True when the tesseract binary is on PATH."""
    return shutil.which("tesseract") is not None


@dataclass(frozen=True)
class DigitStats:
    """What OCR reads as digits on one page, input against output. Counts only."""

    match: bool  # the exact digit-token multisets are equal
    digits_src: int  # digit characters in the input OCR text
    char_l1: int  # L1 distance of the two digit-character multisets


def digit_stats(a: str, b: str) -> DigitStats:
    """Compare the digits of two OCR texts of the same page.

    ``match`` is the verifier's exact rule. OCR may split the same digits into different tokens.
    The character counts feed :func:`digit_agreement` for a graded comparison.
    """
    ca = Counter(ch for ch in a if ch.isdigit())
    cb = Counter(ch for ch in b if ch.isdigit())
    return DigitStats(
        match=digit_multiset_match(a, b),
        digits_src=sum(ca.values()),
        char_l1=sum(abs(ca[d] - cb[d]) for d in set(ca) | set(cb)),
    )


def digit_agreement(digits_src: int, char_l1: int) -> float | None:
    """Return ``1 - char_l1 / digits_src``, or None when the input has no digit.

    1.0 means OCR reads the same digit characters in the input and in the
    output. OCR varies with rendering and resampling. Compare small changes with a control.
    """
    if digits_src <= 0:
        return None
    return 1.0 - char_l1 / digits_src


def _ocr_digits(src: Image.Image, out: Image.Image) -> DigitStats:
    a = " ".join(w.text for w in tesseract_word_boxes(src, timeout_seconds=OCR_TIMEOUT_SECONDS))
    b = " ".join(w.text for w in tesseract_word_boxes(out, timeout_seconds=OCR_TIMEOUT_SECONDS))
    return digit_stats(a, b)


def _ssim_map(x: np.ndarray, y: np.ndarray) -> np.ndarray:
    """Return the SSIM map of two equal 2-D arrays.

    The formula and the constants are those of
    ``skimage.metrics.structural_similarity`` with its defaults (a 7 x 7
    uniform window, sample covariance, K1 0.01, K2 0.03, data range 255),
    which ``hankpdf.engine.verifier.ssim_score`` uses.
    """
    xf = x.astype(np.float64)
    yf = y.astype(np.float64)
    n = _SSIM_WIN * _SSIM_WIN
    cov_norm = n / (n - 1)
    ux = uniform_filter(xf, size=_SSIM_WIN)
    uy = uniform_filter(yf, size=_SSIM_WIN)
    vx = cov_norm * (uniform_filter(xf * xf, size=_SSIM_WIN) - ux * ux)
    vy = cov_norm * (uniform_filter(yf * yf, size=_SSIM_WIN) - uy * uy)
    vxy = cov_norm * (uniform_filter(xf * yf, size=_SSIM_WIN) - ux * uy)
    del xf, yf
    c1 = (_SSIM_K1 * _SSIM_DATA_RANGE) ** 2
    c2 = (_SSIM_K2 * _SSIM_DATA_RANGE) ** 2
    num = (2 * ux * uy + c1) * (2 * vxy + c2)
    den = (ux * ux + uy * uy + c1) * (vx + vy + c2)
    return np.asarray(num / den)


@dataclass(frozen=True)
class ChannelSsim:
    """The SSIM of one channel: the mean of the map and the lowest tile mean."""

    mean: float
    tile_min: float


def channel_ssim(a: np.ndarray, b: np.ndarray, *, tile_px: int = TILE_PX) -> ChannelSsim:
    """Return the mean SSIM and the lowest tile SSIM of two equal 2-D ``uint8`` arrays.

    ``mean`` uses the rule of ``skimage.metrics.structural_similarity``: the
    mean of the map without a 3 px border. A tile value is the mean of the
    map inside one ``tile_px`` square. Partial tiles at the right and bottom
    edges are not used. When a side of the page is shorter than
    ``tile_px``, the tile is as long as that side, so a page smaller than
    one tile is one tile.

    The map is computed in bands of rows. Each band reads 3 rows more on
    each side, so the band values are equal to the values of a full-page
    map. Only one band of float64 arrays exists at a time.
    """
    if a.shape != b.shape or a.ndim != 2:  # noqa: PLR2004
        msg = f"channel_ssim needs two equal 2-D arrays, got {a.shape} and {b.shape}"
        raise ValueError(msg)
    h, w = a.shape
    if h < _SSIM_WIN or w < _SSIM_WIN:
        msg = f"channel_ssim needs at least {_SSIM_WIN} x {_SSIM_WIN} px, got {w} x {h}"
        raise ValueError(msg)
    pad = (_SSIM_WIN - 1) // 2
    th, tw = min(tile_px, h), min(tile_px, w)
    ny, nx = h // th, w // tw
    tile_rows = ny * th
    band = th * max(1, _SSIM_BAND_ROWS // th)
    tile_sums = np.zeros((ny, nx), dtype=np.float64)
    total = 0.0
    count = 0
    for r0 in range(0, h, band):
        r1 = min(h, r0 + band)
        s0, s1 = max(0, r0 - pad), min(h, r1 + pad)
        smap = _ssim_map(a[s0:s1], b[s0:s1])[r0 - s0 : r1 - s0]
        m0, m1 = max(r0, pad), min(r1, h - pad)
        if m1 > m0:
            total += float(smap[m0 - r0 : m1 - r0, pad : w - pad].sum(dtype=np.float64))
            count += (m1 - m0) * (w - 2 * pad)
        t1 = min(r1, tile_rows)
        if t1 > r0:
            k = (t1 - r0) // th
            block = smap[: k * th, : nx * tw].reshape(k, th, nx, tw)
            tile_sums[r0 // th : r0 // th + k] = block.sum(axis=(1, 3))
        del smap
    return ChannelSsim(mean=total / count, tile_min=float(tile_sums.min() / (th * tw)))


@dataclass(frozen=True)
class SsimDetail:
    """Colour and local SSIM numbers of one page pair."""

    ssim_colour: float  # the lowest per-channel mean SSIM of R, G and B
    tile_min: float  # the lowest 50 px tile mean SSIM on luma
    tile_min_colour: float  # the lowest 50 px tile mean SSIM over R, G and B


def ssim_detail(src: Image.Image, out: Image.Image) -> SsimDetail:
    """Return the colour and local SSIM numbers of two renders of one page.

    Luma is PIL ``convert("L")``, the same luma as ``ssim_score``. The
    function scores one channel at a time, in bands (see
    :func:`channel_ssim`) to limit intermediate array sizes.
    """
    if out.size != src.size:
        msg = f"ssim_detail needs equal sizes, got {src.size} and {out.size}"
        raise ValueError(msg)
    luma = channel_ssim(np.asarray(src.convert("L")), np.asarray(out.convert("L")))
    src_rgb = np.asarray(src if src.mode == "RGB" else src.convert("RGB"))
    out_rgb = np.asarray(out if out.mode == "RGB" else out.convert("RGB"))
    channels = [channel_ssim(src_rgb[:, :, c], out_rgb[:, :, c]) for c in range(3)]
    return SsimDetail(
        ssim_colour=min(c.mean for c in channels),
        tile_min=luma.tile_min,
        tile_min_colour=min(c.tile_min for c in channels),
    )


def _page_ssim(src: Image.Image, out: Image.Image) -> tuple[float, SsimDetail]:
    """Score the full renders. Identical RGB samples have SSIM one in every window."""
    if src.mode == out.mode == "RGB" and src.size == out.size and min(src.size) >= _SSIM_WIN:
        with ImageChops.difference(src, out) as difference:
            if difference.getbbox() is None:
                return 1.0, SsimDetail(ssim_colour=1.0, tile_min=1.0, tile_min_colour=1.0)
    detail = ssim_detail(src, out)
    return ssim_score(src, out), detail


@dataclass
class QualityPage:
    """Quality numbers for one measured page."""

    pos: int  # position in the measured PDF
    ssim: float
    render_px: tuple[int, int]
    render_capped: bool
    src_colour: bool
    out_colour: bool
    single_image_px: int | None
    max_layer_px_over_source: float | None
    ssim_colour: float | None = None
    tile_min: float | None = None
    tile_min_colour: float | None = None
    digits_match: bool | None = None
    digits_src: int | None = None
    digit_char_l1: int | None = None
    ocr_error: str | None = None

    def set_digits(self, stats: DigitStats) -> None:
        """Store the OCR digit comparison of this page."""
        self.digits_match = stats.match
        self.digits_src = stats.digits_src
        self.digit_char_l1 = stats.char_l1


def measure_quality(
    in_pdf: bytes,
    out_pdf: bytes,
    positions: Sequence[int],
    in_scans: Sequence[PageScan],
    out_scans: Sequence[PageScan],
    pool: ThreadPoolExecutor | None,
) -> list[QualityPage]:
    """Render each quality page from both PDFs and compute the quality metrics.

    Rendering runs on this thread because pdfium is not thread-safe. OCR
    runs in ``pool`` when it is given. At most ``OCR_MAX_WORKERS`` pages
    wait for OCR at one time, which bounds memory.
    """
    results: list[QualityPage] = []
    pending: deque[tuple[QualityPage, Future[DigitStats]]] = deque()

    def _drain(limit: int) -> None:
        while len(pending) > limit:
            qp, fut = pending.popleft()
            try:
                qp.set_digits(fut.result())
            except CompressError as e:  # OcrTimeoutError is a CompressError
                qp.ocr_error = type(e).__name__
                print(f"NOTE ocr failed on page position {qp.pos}: {type(e).__name__}")

    with open_document(in_pdf) as src_doc, open_document(out_pdf) as out_doc:
        for pos in positions:
            page = src_doc[pos]
            try:
                width_pt, height_pt = page.get_size()
            finally:
                page.close()
            scale, capped = render_scale(width_pt, height_pt, in_scans[pos])
            src_img = _render(src_doc, pos, scale)
            out_page = out_doc[pos]
            try:
                out_w_pt, _ = out_page.get_size()
            finally:
                out_page.close()
            # The same scale as the input when the page widths are equal, so
            # an output that is identical to the input renders to the same
            # pixels and scores 1.0. (A scale taken from the rounded bitmap
            # width differs a little, and that sub-pixel stretch cost up to
            # 0.05 SSIM on an identical page of small text.)
            out_scale = scale * width_pt / out_w_pt if out_w_pt > 0 else scale
            out_img = _render(out_doc, pos, out_scale)
            if out_img.size != src_img.size:
                out_img = out_img.resize(src_img.size, Image.Resampling.LANCZOS)
            single = in_scans[pos].single_full_page_image()
            layer_ratio = None
            if single is not None and single.pixels > 0:
                out_max = max((r.pixels for r in out_scans[pos].images), default=0)
                layer_ratio = out_max / single.pixels
            luma, detail = _page_ssim(src_img, out_img)
            qp = QualityPage(
                pos=pos,
                ssim=luma,
                render_px=src_img.size,
                render_capped=capped,
                src_colour=_page_has_color(src_img),
                out_colour=_page_has_color(out_img),
                single_image_px=None if single is None else single.pixels,
                max_layer_px_over_source=layer_ratio,
                ssim_colour=detail.ssim_colour,
                tile_min=detail.tile_min,
                tile_min_colour=detail.tile_min_colour,
            )
            results.append(qp)
            if pool is not None:
                pending.append((qp, pool.submit(_ocr_digits, src_img, out_img)))
                _drain(OCR_MAX_WORKERS)
            del src_img, out_img
        _drain(0)
    # open_document closes both documents and releases their input bytes. A
    # closed PdfDocument otherwise holds its input until the cycle collector
    # runs (see hankpdf.engine._pdfium): one input and one output per file.
    return results


# --------------------------------------------------------------------------
# Per-file run
# --------------------------------------------------------------------------


def path_sha1(path: Path) -> str:
    """Return the SHA-1 of the resolved path (the JSON stores this, not the path)."""
    return hashlib.sha1(str(path.resolve()).encode("utf-8"), usedforsecurity=False).hexdigest()


def slice_pdf(data: bytes, indices: Sequence[int]) -> bytes:
    """Return an in-memory PDF that holds only ``indices`` of ``data``."""
    with pikepdf.open(io.BytesIO(data)) as src, pikepdf.new() as dst:
        for i in indices:
            dst.pages.append(src.pages[i])
        buf = io.BytesIO()
        dst.save(buf, deterministic_id=True)
        return buf.getvalue()


@dataclass
class FileResult:
    """Everything measured for one input file."""

    label: str
    path_sha1: str
    status: str  # ok, passed_through, refused, error
    pages_total: int = 0
    in_bytes: int = 0
    out_bytes: int = 0
    wall_s: float = 0.0
    routes: dict[str, int] = field(default_factory=dict)
    error_type: str | None = None
    refusal: str | None = None
    pages: list[dict[str, Any]] = field(default_factory=list)


def _collect_events(
    events: list[ProgressEvent], measured: Sequence[int]
) -> dict[int, dict[str, Any]]:
    """Map ``page_done`` events to original page indices."""
    out: dict[int, dict[str, Any]] = {}
    for ev in events:
        if ev.phase != "page_done":
            continue
        m = _PAGE_DONE_RE.match(ev.message)
        if m is None:
            msg = f"page_done message has an unexpected shape: {ev.message[:40]!r}"
            raise RuntimeError(msg)
        pos = int(m.group(1)) - 1
        if not 0 <= pos < len(measured):
            msg = f"page_done names page {pos + 1}, outside the measured {len(measured)} pages"
            raise RuntimeError(msg)
        out[measured[pos]] = {
            "strategy": ev.strategy,
            "in_bytes": ev.input_bytes,
            "out_bytes": ev.output_bytes,
        }
    return out


def _check_same_page_count(in_scans: Sequence[PageScan], out_scans: Sequence[PageScan]) -> None:
    if len(out_scans) != len(in_scans):
        msg = f"output has {len(out_scans)} pages, input has {len(in_scans)}"
        raise RuntimeError(msg)


def run_file(
    path: Path,
    options: CompressOptions,
    *,
    sample_pages: int,
    ssim_pages: int | None,
    pool: ThreadPoolExecutor | None,
) -> FileResult:
    """Compress one file and measure it."""
    label = redact_filename(path)
    result = FileResult(label=label, path_sha1=path_sha1(path), status="error")
    try:
        data = path.read_bytes()
        with pikepdf.open(io.BytesIO(data)) as pdf:
            n_pages = len(pdf.pages)
        result.pages_total = n_pages
        if sample_pages > 0:
            measured = even_indices(n_pages, sample_pages)
            in_pdf = slice_pdf(data, measured)
            quality_positions = list(range(len(measured)))
        else:
            measured = list(range(n_pages))
            in_pdf = data
            quality_positions = even_indices(n_pages, ssim_pages or 0)
        result.in_bytes = len(in_pdf)
        events: list[ProgressEvent] = []
        t0 = time.perf_counter()
        try:
            out_pdf, report = compress(in_pdf, options=options, progress_callback=events.append)
        except CompressError as e:
            result.wall_s = time.perf_counter() - t0
            result.status = "refused"
            result.refusal = type(e).__name__
            # A refusal reads as ratio 1.00. Print it so it is never silent.
            print(f"REFUSED {label}: {type(e).__name__}")
            out_pdf = in_pdf
        else:
            result.wall_s = time.perf_counter() - t0
            result.status = report.status
            result.routes = dict(report.strategy_distribution)
            if report.status == "passed_through":
                out_pdf = in_pdf
        result.out_bytes = len(out_pdf)
        per_page = _collect_events(events, measured) if result.status == "ok" else {}

        in_scans = scan_pdf(in_pdf)
        out_scans = scan_pdf(out_pdf)
        _check_same_page_count(in_scans, out_scans)
        quality = {
            q.pos: q
            for q in measure_quality(in_pdf, out_pdf, quality_positions, in_scans, out_scans, pool)
        }
        for pos, orig in enumerate(measured):
            ev = per_page.get(orig, {})
            row: dict[str, Any] = {
                "index": orig,
                "strategy": ev.get("strategy"),
                "in_bytes": ev.get("in_bytes"),
                "out_bytes": ev.get("out_bytes"),
                "in_vector_marks": in_scans[pos].has_vector_marks(output_side=False),
                "out_vector_marks": out_scans[pos].has_vector_marks(output_side=True),
                "in_annotations": in_scans[pos].annotations,
                "out_annotations": out_scans[pos].annotations,
                "census": census_summary(out_scans[pos]),
            }
            q = quality.get(pos)
            if q is not None:
                row["quality"] = {
                    "ssim": q.ssim,
                    "ssim_colour": q.ssim_colour,
                    "tile_min": q.tile_min,
                    "tile_min_colour": q.tile_min_colour,
                    "render_px": list(q.render_px),
                    "render_capped": q.render_capped,
                    "src_colour": q.src_colour,
                    "out_colour": q.out_colour,
                    "single_image_px": q.single_image_px,
                    "max_layer_px_over_source": q.max_layer_px_over_source,
                    "digits_match": q.digits_match,
                    "digits_src": q.digits_src,
                    "digit_char_l1": q.digit_char_l1,
                    "ocr_error": q.ocr_error,
                }
            result.pages.append(row)
    except Exception as e:
        result.status = "error"
        result.error_type = type(e).__name__
        print(f"ERROR {label}: {type(e).__name__}")
    return result


# --------------------------------------------------------------------------
# Set metrics
# --------------------------------------------------------------------------


def _mean(values: Iterable[float]) -> float | None:
    vals = list(values)
    return sum(vals) / len(vals) if vals else None


def annotations_lost(pages: Sequence[dict[str, Any]]) -> int:
    """Return how many input annotations are missing on the matching output pages.

    Pages match by position. Each page adds the positive difference between
    its input and output annotation counts.
    """
    return sum(
        max(0, int(p.get("in_annotations", 0)) - int(p.get("out_annotations", 0))) for p in pages
    )


def _min(values: Iterable[float]) -> float | None:
    vals = list(values)
    return min(vals) if vals else None


def quality_summary(quality: Sequence[dict[str, Any]]) -> dict[str, float | None]:
    """Return the SSIM numbers of a set of quality pages.

    ``ssim`` and ``ssim_colour`` are means over the pages. ``tile_min`` and
    ``tile_min_colour`` are the lowest page values. A page without a number
    does not count for that number.
    """

    def _vals(key: str) -> list[float]:
        return [float(q[key]) for q in quality if q.get(key) is not None]

    return {
        "ssim": _mean(_vals("ssim")),
        "ssim_colour": _mean(_vals("ssim_colour")),
        "tile_min": _min(_vals("tile_min")),
        "tile_min_colour": _min(_vals("tile_min_colour")),
    }


def _pages_digit_agreement(quality: Iterable[dict[str, Any]]) -> float | None:
    """Return the digit agreement over the pages that carry digit counts."""
    counted = [
        q for q in quality if q.get("digits_src") is not None and q.get("digit_char_l1") is not None
    ]
    if not counted:
        return None
    return digit_agreement(
        sum(int(q["digits_src"]) for q in counted),
        sum(int(q["digit_char_l1"]) for q in counted),
    )


def set_metrics(files: Sequence[FileResult], *, ocr_enabled: bool) -> dict[str, Any]:
    """Aggregate per-file results into the set metrics."""
    good = [f for f in files if f.status != "error"]
    pages = [p for f in good for p in f.pages]
    in_b = sum(f.in_bytes for f in good)
    out_b = sum(f.out_bytes for f in good)
    routes: Counter[str] = Counter()
    for f in good:
        routes.update(f.routes)
    quality = [p["quality"] for p in pages if "quality" in p]
    digits_vals = [q["digits_match"] for q in quality]
    digits_ok: int | None = None
    if ocr_enabled and quality:
        digits_ok = sum(1 for v in digits_vals if v is True)
    colour_src = [q for q in quality if q["src_colour"]]
    colour_pct = (
        100.0 * sum(1 for q in colour_src if q["out_colour"]) / len(colour_src)
        if colour_src
        else None
    )
    mask_pages = [p["census"] for p in pages if p["census"]["has_mask"]]
    layer = [
        q["max_layer_px_over_source"] for q in quality if q["max_layer_px_over_source"] is not None
    ]
    return {
        "files": len(good),
        "pages": len(pages),
        "in_mb": in_b / 1e6 if good else None,
        "out_mb": out_b / 1e6 if good else None,
        "ratio": in_b / out_b if out_b > 0 else None,
        "kb_per_page": out_b / len(pages) / 1000 if pages else None,
        "wall_s": sum(f.wall_s for f in good) if good else None,
        "routes": dict(sorted(routes.items())),
        **quality_summary(quality),
        "digits_ok": digits_ok,
        "digit_agreement": _pages_digit_agreement(quality) if ocr_enabled else None,
        "colour_preserved_pages_pct": colour_pct,
        "bg_kb_per_page": _mean(c["ct_bytes"] / 1000 for c in mask_pages),
        "mask_kb_per_page": _mean(c["mask_bytes"] / 1000 for c in mask_pages),
        "max_layer_px_over_source": max(layer) if layer else None,
        "rgb_bg_pages": sum(1 for p in pages if p["census"]["rgb_bg"]) if good else None,
        "vector_pages_rasterized": (
            sum(1 for p in pages if p["in_vector_marks"] and not p["out_vector_marks"])
            if good
            else None
        ),
        "annotations_lost": annotations_lost(pages) if good else None,
        "inflated_files": sum(1 for f in good if f.out_bytes > f.in_bytes) if good else None,
        "error_files": len(files) - len(good),
        "refused_files": sum(1 for f in good if f.status == "refused") if good else None,
    }


def _page_map(
    set_entry: dict[str, Any], shared_paths: set[str]
) -> dict[tuple[str, int], dict[str, Any]]:
    out: dict[tuple[str, int], dict[str, Any]] = {}
    for f in set_entry.get("file_results", []):
        if f.get("status") == "error":
            continue
        path_id = f.get("path_sha1")
        # A label can change with the privacy policy. Fall back to it only
        # for legacy reports or files measured in a different checkout.
        identity = f"path:{path_id}" if path_id in shared_paths else f"label:{f['label']}"
        for p in f.get("pages", []):
            out[(identity, int(p["index"]))] = p
    return out


def _ratio(a: float | None, b: float | None) -> float | None:
    if a is None or b is None or b == 0:
        return None
    return a / b


def compare_metrics(current: dict[str, Any], baseline: dict[str, Any] | None) -> dict[str, Any]:
    """Return the ``--compare`` delta metrics for one set.

    Both arguments are set entries in the JSON shape (``metrics`` plus
    ``file_results``). Pages match by file identity and source page index.
    """
    empty: dict[str, Any] = dict.fromkeys(COMPARE_METRICS)
    if baseline is None or baseline.get("metrics") is None or current.get("metrics") is None:
        return empty
    current_paths = {f["path_sha1"] for f in current.get("file_results", []) if f.get("path_sha1")}
    baseline_paths = {
        f["path_sha1"] for f in baseline.get("file_results", []) if f.get("path_sha1")
    }
    shared_paths = current_paths & baseline_paths
    cur_pages = _page_map(current, shared_paths)
    base_pages = _page_map(baseline, shared_paths)
    shared = sorted(set(cur_pages) & set(base_pages))
    ssim_pairs = [
        (cur_pages[k]["quality"]["ssim"], base_pages[k]["quality"]["ssim"])
        for k in shared
        if "quality" in cur_pages[k] and "quality" in base_pages[k]
    ]
    ssim_delta = None
    if ssim_pairs:
        ssim_delta = sum(c for c, _ in ssim_pairs) / len(ssim_pairs) - sum(
            b for _, b in ssim_pairs
        ) / len(ssim_pairs)
    digit_pairs = [
        (cur_pages[k]["quality"]["digits_match"], base_pages[k]["quality"]["digits_match"])
        for k in shared
        if "quality" in cur_pages[k] and "quality" in base_pages[k]
    ]
    digit_pairs = [(c, b) for c, b in digit_pairs if c is not None and b is not None]
    digits_delta = None
    if digit_pairs:
        digits_delta = sum(1 for c, _ in digit_pairs if c) - sum(1 for _, b in digit_pairs if b)
    cm = current["metrics"]
    bm = baseline["metrics"]
    # Page by page when both sides carry digit counts. A baseline taken
    # before the counts existed carries only the set value (measured on the
    # same quality pages); then the delta is the difference of the set values.
    quality_keys = [k for k in shared if "quality" in cur_pages[k] and "quality" in base_pages[k]]
    cur_agreement = _pages_digit_agreement(cur_pages[k]["quality"] for k in quality_keys)
    base_agreement = _pages_digit_agreement(base_pages[k]["quality"] for k in quality_keys)
    if base_agreement is None:
        # Legacy reports kept the digit score only at set level. It is
        # comparable only when both sets scored the same source pages.
        current_quality = {k for k, page in cur_pages.items() if "quality" in page}
        baseline_quality = {k for k, page in base_pages.items() if "quality" in page}
        if current_quality and current_quality == baseline_quality:
            cur_agreement, base_agreement = cm.get("digit_agreement"), bm.get("digit_agreement")
    agreement_delta = None
    if cur_agreement is not None and base_agreement is not None:
        agreement_delta = cur_agreement - base_agreement
    photo_keys = [k for k, p in base_pages.items() if p.get("strategy") == "photo_only"]
    photo_mb = None
    if photo_keys and all(cur_pages.get(k, {}).get("out_bytes") is not None for k in photo_keys):
        photo_mb = sum(int(cur_pages[k]["out_bytes"]) for k in photo_keys) / 1e6
    return {
        "ssim_delta": ssim_delta,
        "digits_ok_delta": digits_delta,
        "digit_agreement_delta": agreement_delta,
        "bg_kb_per_page_ratio_vs_baseline": _ratio(
            cm.get("bg_kb_per_page"), bm.get("bg_kb_per_page")
        ),
        "mask_kb_per_page_ratio_vs_baseline": _ratio(
            cm.get("mask_kb_per_page"), bm.get("mask_kb_per_page")
        ),
        "baseline_photo_pages_mb": photo_mb,
    }


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------


def _routes_cell(routes: dict[str, int] | None) -> str:
    used = {k: v for k, v in (routes or {}).items() if v}
    if not used:
        return "-"
    return " ".join(f"{k}:{v}" for k, v in sorted(used.items()))


def table_lines(rows: Sequence[dict[str, Any]]) -> list[str]:
    """Return the markdown table for the available sets."""
    lines = [
        "| " + " | ".join(TABLE_COLUMNS) + " |",
        "|" + "|".join(["---"] + ["---:"] * (len(TABLE_COLUMNS) - 1)) + "|",
    ]
    for row in rows:
        m = row["metrics"]
        cells = [
            row["id"],
            fmt_num(m["files"]),
            fmt_num(m["pages"]),
            "-" if m["in_mb"] is None else f"{m['in_mb']:.2f}",
            "-" if m["out_mb"] is None else f"{m['out_mb']:.2f}",
            "-" if m["ratio"] is None else f"{m['ratio']:.2f}",
            "-" if m["kb_per_page"] is None else f"{m['kb_per_page']:.1f}",
            "-" if m["ssim"] is None else f"{m['ssim']:.4f}",
            "-" if m.get("ssim_delta") is None else f"{m['ssim_delta']:+.4f}",
            fmt_num(m["digits_ok"]),
            "-" if m.get("digit_agreement") is None else f"{m['digit_agreement']:.3f}",
            _routes_cell(m["routes"]),
            "-" if m["bg_kb_per_page"] is None else f"{m['bg_kb_per_page']:.1f}",
            "-" if m["mask_kb_per_page"] is None else f"{m['mask_kb_per_page']:.1f}",
        ]
        lines.append("| " + " | ".join(cells) + " |")
    return lines


def _file_json(f: FileResult) -> dict[str, Any]:
    return dataclasses.asdict(f)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    """Return the argument parser."""
    p = argparse.ArgumentParser(
        description="Benchmark hankpdf compression over named sets of PDFs.",
    )
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--label", required=True)
    p.add_argument("--out", type=Path)
    p.add_argument("--sample-pages", type=int, default=DEFAULT_SAMPLE_PAGES)
    p.add_argument("--ssim-pages", type=int)
    p.add_argument("--only")
    p.add_argument("--opts")
    p.add_argument("--compare", type=Path)
    p.add_argument("--assert", dest="asserts", action="append", default=[])
    p.add_argument(
        "--competitors",
        help=(
            "Comma-separated competitor names. Known names: hankpdf-main, qpdf, "
            "ocrmypdf, ghostscript-ebook, ghostscript-screen. The harness runs each "
            "one on each file, also compresses each file in the two other hankpdf "
            "modes, and prints one HEAD2HEAD line per file (the matched-quality "
            "rule). See scripts/bench_competitors.py."
        ),
    )
    p.add_argument(
        "--competitor-timeout",
        type=float,
        default=1800.0,
        help="Timeout in seconds for one competitor run on one file. Default: 1800.",
    )
    return p


def _head_to_head(args: argparse.Namespace, overrides: dict[str, Any]) -> Any:
    """Return a ``bench_competitors.HeadToHead`` for ``--competitors``, or None."""
    if not args.competitors:
        return None
    if args.competitor_timeout <= 0:
        msg = "--competitor-timeout must be more than 0"
        raise BenchUsageError(msg)
    name = "bench_competitors"
    module = sys.modules.get(name)
    if module is None:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
        if spec is None or spec.loader is None:
            msg = "cannot load scripts/bench_competitors.py"
            raise BenchUsageError(msg)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    try:
        names = module.parse_names(args.competitors)
    except ValueError as e:
        raise BenchUsageError(str(e)) from e
    return module.HeadToHead(
        names=names,
        overrides=overrides,
        sample_pages=args.sample_pages,
        ssim_pages=args.ssim_pages,
        timeout=args.competitor_timeout,
    )


def _check_args(args: argparse.Namespace) -> None:
    if not re.fullmatch(r"[A-Za-z0-9._-]+", args.label):
        msg = "--label may use only letters, digits, '.', '_' and '-'"
        raise BenchUsageError(msg)
    if args.sample_pages < 0:
        msg = "--sample-pages must be 0 or more"
        raise BenchUsageError(msg)
    if args.ssim_pages is not None and (args.sample_pages != 0 or args.ssim_pages < 0):
        msg = "--ssim-pages needs --sample-pages 0 and a value of 0 or more"
        raise BenchUsageError(msg)


def _select_sets(sets: list[BenchSet], only: str | None) -> list[BenchSet]:
    if not only:
        return sets
    wanted = [s.strip() for s in only.split(",") if s.strip()]
    known = {s.id for s in sets}
    unknown = [w for w in wanted if w not in known]
    if unknown:
        msg = f"--only names unknown set ids: {','.join(unknown)}"
        raise BenchUsageError(msg)
    return [s for s in sets if s.id in wanted]


def _load_baseline(path: Path) -> dict[str, dict[str, Any]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        msg = f"cannot read --compare baseline: {type(e).__name__}"
        raise BenchUsageError(msg) from e
    return {s["id"]: s for s in raw.get("sets", [])}


def run(argv: Sequence[str] | None = None) -> int:  # noqa: C901, PLR0912, PLR0915
    """Run the harness. Return the process exit code."""
    args = build_parser().parse_args(argv)
    try:
        _check_args(args)
        overrides = parse_opts(args.opts)
        options = build_options(overrides)
        specs = [parse_assert(a) for a in args.asserts]
        sets = _select_sets(load_manifest(args.manifest), args.only)
        baseline = _load_baseline(args.compare) if args.compare else None
        h2h = _head_to_head(args, overrides)
    except BenchUsageError as e:
        print(f"bench_corpus: {e}", file=sys.stderr)
        return 2
    if h2h is not None:
        h2h.start()

    ocr_enabled = tesseract_available()
    if not ocr_enabled:
        print("NOTE tesseract not found: digits_ok and digit_agreement are undefined")

    set_entries: list[dict[str, Any]] = []
    errors = 0
    with ExitStack() as resources:
        if h2h is not None and any(bset.local_inputs for bset in sets):
            scratch = resources.enter_context(tempfile.TemporaryDirectory(prefix="hpdf-local-"))
            h2h.cache_dir = Path(scratch)
        ocr_workers = max(1, min(options.max_workers or OCR_MAX_WORKERS, OCR_MAX_WORKERS))
        pool = (
            resources.enter_context(ThreadPoolExecutor(max_workers=ocr_workers))
            if ocr_enabled
            else None
        )
        for bset in sets:
            if bset.unavailable_reason is not None:
                print(f"UNAVAILABLE {bset.id}: {bset.unavailable_reason}")
                set_entries.append(
                    {
                        "id": bset.id,
                        "class": bset.cls,
                        "available": False,
                        "reason": bset.unavailable_reason,
                        "tags": bset.tags,
                        "metrics": None,
                        "file_results": [],
                    }
                )
                continue
            set_options = options
            if bset.certified:
                set_options = dataclasses.replace(options, allow_certified_invalidation=True)
                print(
                    f"NOTE {bset.id}: tag {CERTIFIED_TAG}, every hankpdf run uses "
                    "allow_certified_invalidation=true"
                )
            files = [
                run_file(
                    p,
                    set_options,
                    sample_pages=args.sample_pages,
                    ssim_pages=args.ssim_pages,
                    pool=pool,
                )
                for p in bset.files
            ]
            errors += sum(1 for f in files if f.status == "error")
            entry = {
                "id": bset.id,
                "class": bset.cls,
                "available": True,
                "reason": None,
                "tags": bset.tags,
                "certified_invalidation_allowed": set_options.allow_certified_invalidation,
                "metrics": set_metrics(files, ocr_enabled=ocr_enabled),
                "file_results": [_file_json(f) for f in files],
            }
            entry["metrics"].update(
                compare_metrics(entry, baseline.get(bset.id))
                if baseline is not None
                else dict.fromkeys(COMPARE_METRICS)
            )
            if h2h is not None:
                entry["head2head"] = h2h.run_set(
                    bset.id,
                    bset.cls,
                    bset.files,
                    files,
                    options=set_options,
                    certified=bset.certified,
                )
                entry["metrics"].update(h2h.set_metrics(entry["head2head"]))
            else:
                entry["metrics"].update(dict.fromkeys(H2H_METRICS))
            set_entries.append(entry)

    available = [e for e in set_entries if e["available"]]
    for line in table_lines(available):
        print(line)

    assert_lines, fails = evaluate_asserts(specs, {e["id"]: e["metrics"] for e in set_entries})
    for line in assert_lines:
        print(line)

    total_pages = sum(e["metrics"]["pages"] for e in available)
    doc = {
        "schema_version": JSON_SCHEMA_VERSION,
        "label": args.label,
        "sample_pages": args.sample_pages,
        "ssim_pages": args.ssim_pages,
        "options_overrides": overrides,
        "options": dataclasses.asdict(options),
        "ocr_enabled": ocr_enabled,
        "sets": set_entries,
        "asserts": [{"spec": s.raw} for s in specs],
        "assert_lines": assert_lines,
        "errors": errors,
        "assert_failures": fails,
    }
    if h2h is not None:
        doc["head2head"] = h2h.finish()
    if args.out is not None:
        args.out.mkdir(parents=True, exist_ok=True)
        target = args.out / f"{args.label}.json"
        target.write_text(
            json.dumps(doc, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8"
        )

    if fails or errors:
        parts = []
        if fails:
            parts.append(f"asserts={fails}")
        if errors:
            parts.append(f"errors={errors}")
        print("BENCH FAIL " + " ".join(parts))
        return 1
    print(f"BENCH OK sets={len(available)} pages={total_pages}")
    return 0


def main() -> int:
    """CLI entry point."""
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
