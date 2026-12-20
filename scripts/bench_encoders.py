#!/usr/bin/env python3
"""Measure encoders for the continuous-tone layers that the composer writes.

Usage::

    uv run python scripts/run_capped.py --max-gb 10 -- \\
        uv run python scripts/bench_encoders.py --manifest <file> [--out <dir>]
        [--only <set,set>] [--sample-pages N] [--workers N] [--calibrate Q,Q,...]

What the script does
--------------------
1. For each set of the manifest (the shapes of ``scripts/bench_corpus.py``),
   it selects at most ``--sample-pages`` pages over all the files of the set
   with :func:`bench_corpus.even_indices`.
2. It compresses an in-memory slice of those pages with :func:`hankpdf.compress`
   and the default options, in one process (``max_workers=1``). A hook on
   :func:`hankpdf.engine.compose._encode_bg` writes each layer that the
   composer encodes to a temporary PNG file, with the quality and the chroma
   subsampling of the call. The layers are therefore the real layers: the
   render, the mask, the router, the background builder and the picture crops
   of the engine made them. The caller of ``_encode_bg`` gives the class:

   - ``background``: the background layer of a mixed page;
   - ``picture``: a picture crop;
   - ``page``: the one image of a photo-only page (also a page that the
     mask-resolution rule keeps continuous-tone).

3. Each layer goes to a worker process. The worker encodes the layer with the
   current encoder (Pillow and libjpeg-turbo, ``optimize=True``, the quality
   and subsampling of the call). The SSIM of that stream against the layer is
   the target. For each other encoder, the worker searches the quality
   (:func:`match_quality`): the quality whose SSIM is nearest to the target,
   at most :data:`MATCH_TOLERANCE` away. It records the bytes and the time of
   one encode at that quality, and the bytes of the same stream under Flate
   (``[/FlateDecode /DCTDecode]``). Pillow progressive keeps the engine
   quality: it uses the same quantization tables, so only the entropy coding
   changes. The control ``pillow-baseline-search`` is the current encoder
   through the same search. Its saving comes from the search and the metric,
   not from an encoder, so read each candidate against it too. JPEG 2000 goes through the engine's own
   PSNR-matched encoder (:func:`hankpdf.engine.compose._jpeg2000_matched`);
   when it returns no stream, the engine keeps the JPEG stream, and so does
   this measurement.
4. The form ``composer-jpeg`` is the call that the composer makes
   (:func:`hankpdf.engine.compose._jpeg_bytes`): no search, mozjpeg at the
   measured quality map, kept only when it is smaller and passes the
   composer's SSIM check, else the Pillow stream. It shows what the engine
   gets, where the searched forms show what the encoder can do. Without
   mozjpeg it is the Pillow stream.
5. With ``--calibrate 30,55,85``, the worker also finds, for each of these
   Pillow qualities, the mozjpeg quality whose SSIM is nearest to the Pillow
   stream's SSIM. The median over the layers is one point of the quality map.
6. The script prints one table per layer class and the decision lines.

SSIM is :func:`hankpdf.engine.verifier.ssim_score` (on the luma channel), the
function of the benchmark harness.

Privacy
-------
The script prints set ids, counts, sizes and metrics only. It never prints a
path, a file name or page content. The layer files go to a temporary
directory, and the script deletes it when the set is measured.
"""

from __future__ import annotations

import argparse
import io
import json
import math
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import zlib
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pikepdf
from PIL import Image
from skimage.metrics import structural_similarity

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from bench_corpus import (  # noqa: E402
    BenchSet,
    BenchUsageError,
    even_indices,
    load_manifest,
    slice_pdf,
)

from hankpdf import CompressError, CompressOptions, compress  # noqa: E402
from hankpdf.engine import compose as compose_module  # noqa: E402
from hankpdf.engine.codecs import mozjpeg as engine_mozjpeg  # noqa: E402
from hankpdf.engine.verifier import ssim_score  # noqa: E402

DEFAULT_SAMPLE_PAGES = 12
DEFAULT_WORKERS = 2
#: The SSIM window of a match: a candidate stream must reach the target SSIM
#: minus this value.
MATCH_TOLERANCE = 0.002
#: An external encoder is adopted only when its median saving reaches this.
ADOPT_ENCODER_SAVING = 0.05
#: The Flate wrapper is adopted when its median saving reaches this.
ADOPT_FLATE_SAVING = 0.02
ENCODER_TIMEOUT_SECONDS = 120
_FLATE_LEVEL = 9
#: SSIM's window side in pixels (the verifier's setting): a smaller layer has no SSIM.
_SSIM_WINDOW = 7
_MPIX = 1_000_000

#: The engine function that calls ``_encode_bg`` gives the layer class.
_CALLER_CLASS = {
    "compose_mrc_page": "background",
    "_picture_xobjects": "picture",
    "compose_photo_only_page": "page",
}
LAYER_CLASSES = ("background", "picture", "page")

#: Pillow subsampling value -> cjpeg ``-sample`` factors of the luma component.
_CJPEG_SAMPLE = {0: "1x1", 1: "2x1", 2: "2x2"}
#: Pillow subsampling value -> cjpegli ``--chroma_subsampling``.
_CJPEGLI_SAMPLE = {0: "444", 1: "422", 2: "420"}

# --------------------------------------------------------------------------
# Encoders
# --------------------------------------------------------------------------


def encoder_version(binary: str, flag: str) -> str:
    """Return the first output line of ``binary flag`` (the version banner)."""
    try:
        out = subprocess.run([binary, flag], capture_output=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"unknown ({type(e).__name__})"
    text = (out.stdout + out.stderr).decode("utf-8", "replace").strip()
    return text.splitlines()[0] if text else "unknown"


def pillow_bytes(image: Image.Image, quality: int, subsampling: int, *, progressive: bool) -> bytes:
    """Encode with Pillow (libjpeg-turbo), optimized Huffman tables."""
    buf = io.BytesIO()
    image.save(
        buf,
        format="JPEG",
        quality=quality,
        subsampling=subsampling,
        optimize=True,
        progressive=progressive,
    )
    return buf.getvalue()


def _pnm_name(image: Image.Image) -> str:
    return "in.pgm" if image.mode == "L" else "in.ppm"


def cjpeg_args(
    binary: str, image: Image.Image, quality: int, subsampling: int, *, progressive: bool
) -> list[str]:
    """Return the mozjpeg command line. Trellis quantization is on (the mozjpeg default)."""
    args = [binary, "-quality", str(quality)]
    if image.mode != "L":
        args += ["-sample", _CJPEG_SAMPLE[subsampling]]
    if not progressive:
        args.append("-baseline")
    args += ["-outfile", "out.jpg", _pnm_name(image)]
    return args


def cjpegli_args(
    binary: str, image: Image.Image, quality: int, subsampling: int, *, progressive: bool
) -> list[str]:
    """Return the jpegli command line: YCbCr (no ``--xyb``), Huffman coding."""
    args = [binary, _pnm_name(image), "out.jpg", "-q", str(quality), "--quiet"]
    if image.mode != "L":
        args.append(f"--chroma_subsampling={_CJPEGLI_SAMPLE[subsampling]}")
    args.append(f"--progressive_level={2 if progressive else 0}")
    return args


@dataclass(frozen=True)
class Encoder:
    """One encoder form under test."""

    name: str
    kind: str  # "pillow", "external", or "engine" (the engine's own mozjpeg call)
    progressive: bool
    binary: str | None = None
    args: Callable[..., list[str]] | None = None
    #: False keeps the engine quality: for a form that uses the same
    #: quantization tables, so the pixels are the same and only the entropy
    #: coding differs.
    search: bool = True


def external_bytes(
    enc: Encoder, image: Image.Image, quality: int, subsampling: int, workdir: Path
) -> bytes:
    """Run an external encoder in ``workdir``. The PNM input must already be there."""
    if enc.binary is None or enc.args is None:
        msg = f"{enc.name} has no binary"
        raise ValueError(msg)
    out = workdir / "out.jpg"
    out.unlink(missing_ok=True)
    subprocess.run(
        enc.args(enc.binary, image, quality, subsampling, progressive=enc.progressive),
        cwd=workdir,
        capture_output=True,
        check=True,
        timeout=ENCODER_TIMEOUT_SECONDS,
    )
    return out.read_bytes()


# --------------------------------------------------------------------------
# Layer capture
# --------------------------------------------------------------------------


@dataclass
class LayerSpec:
    """One captured layer, as the worker gets it."""

    set_id: str
    layer_class: str
    path: str
    quality: int
    subsampling: int
    mode: str
    width: int
    height: int


@contextmanager
def capture_layers(workdir: Path, set_id: str, sink: list[LayerSpec]) -> Iterator[None]:
    """Write each layer that the composer encodes to ``workdir`` while the block runs."""
    original = compose_module._encode_bg  # noqa: SLF001 - the measured function

    def hook(
        image: Image.Image,
        *,
        bg_codec: Any,
        jpeg_quality: int,
        subsampling: int = 0,
        **kwargs: Any,
    ) -> Any:
        caller = sys._getframe(1).f_code.co_name  # noqa: SLF001 - the layer class
        path = workdir / f"layer-{len(sink):04d}.png"
        image.save(path, format="PNG", compress_level=1)
        sink.append(
            LayerSpec(
                set_id=set_id,
                layer_class=_CALLER_CLASS.get(caller, "unknown"),
                path=str(path),
                quality=jpeg_quality,
                subsampling=subsampling,
                mode=image.mode,
                width=image.size[0],
                height=image.size[1],
            )
        )
        # Every other keyword (for example jpeg_encoder) goes on unchanged.
        return original(
            image,
            bg_codec=bg_codec,
            jpeg_quality=jpeg_quality,
            subsampling=subsampling,
            **kwargs,
        )

    compose_module._encode_bg = hook  # type: ignore[assignment]  # noqa: SLF001
    try:
        yield
    finally:
        compose_module._encode_bg = original  # noqa: SLF001


def page_counts(files: Sequence[Path]) -> list[int]:
    """Return the page count of each file (pikepdf reads the page tree only)."""
    counts = []
    for f in files:
        with pikepdf.open(f) as pdf:
            counts.append(len(pdf.pages))
    return counts


def sample_by_file(counts: Sequence[int], k: int) -> list[list[int]]:
    """Spread ``k`` evenly spaced pages over the files. Return the page indices of each file.

    >>> sample_by_file([3, 3], 2)
    [[0], [2]]
    >>> sample_by_file([2], 0)
    [[0, 1]]
    """
    picks = even_indices(sum(counts), k)
    out: list[list[int]] = []
    start = 0
    for n in counts:
        out.append([p - start for p in picks if start <= p < start + n])
        start += n
    return out


def capture_set(
    bset: BenchSet, workdir: Path, sample_pages: int
) -> tuple[list[LayerSpec], dict[str, int]]:
    """Compress the sampled pages of ``bset`` and capture the layers.

    Returns the layers and counts: sampled pages, files that the engine
    refused, files that failed.
    """
    layers: list[LayerSpec] = []
    stats = {"pages": 0, "refused": 0, "errors": 0}
    counts = page_counts(bset.files)
    options = CompressOptions(max_workers=1)
    for path, indices in zip(bset.files, sample_by_file(counts, sample_pages), strict=True):
        if not indices:
            continue
        stats["pages"] += len(indices)
        data = path.read_bytes()
        sliced = slice_pdf(data, indices)
        del data
        try:
            with capture_layers(workdir, bset.id, layers):
                _out, report = compress(sliced, options=options)
            del _out
            # A passed-through file still had its layers encoded: the ratio
            # gate decides after the composer ran.
            stats[f"status_{report.status}"] = stats.get(f"status_{report.status}", 0) + 1
            for route, n in report.strategy_distribution.items():
                if n:
                    stats[f"route_{route}"] = stats.get(f"route_{route}", 0) + n
        except CompressError as e:
            stats["refused"] += 1
            print(f"  {bset.id}: one file refused ({type(e).__name__})", flush=True)
        except Exception as e:  # count and continue; the type is printed
            stats["errors"] += 1
            print(f"  {bset.id}: one file failed ({type(e).__name__})", flush=True)
        del sliced
    return layers, stats


# --------------------------------------------------------------------------
# Measurement (worker side)
# --------------------------------------------------------------------------


def _ssim_of(image: Image.Image, data: bytes) -> float:
    with Image.open(io.BytesIO(data)) as decoded:
        decoded.load()
        return ssim_score(image, decoded.convert(image.mode))


def _timed(fn: Callable[[], bytes]) -> tuple[bytes, float]:
    t0 = time.perf_counter()
    data = fn()
    return data, time.perf_counter() - t0


def _flate_len(data: bytes) -> int:
    return len(zlib.compress(data, _FLATE_LEVEL))


def match_quality(
    encode: Callable[[int], bytes],
    ssim_of: Callable[[bytes], float],
    target: float,
    start: int,
) -> tuple[int | None, bytes | None, float | None]:
    """Return the quality (1..100) whose SSIM is nearest to ``target``, with its stream.

    SSIM rises with the quality, so a bisection finds the lowest quality that
    reaches ``target``. That quality and the one below it bracket the target;
    the nearer of the two is the match. The search does not take the whole
    tolerance as a gift: a stream that sits ``MATCH_TOLERANCE`` below the
    target can be several percent smaller. ``start`` is the first probe.
    Returns (None, None, None) when no quality comes within
    ``MATCH_TOLERANCE`` of the target.
    """
    cache: dict[int, tuple[bytes, float]] = {}

    def probe(q: int) -> bool:
        if q not in cache:
            data = encode(q)
            cache[q] = (data, ssim_of(data))
        return cache[q][1] >= target

    if probe(start):
        lo, hi = 0, start
    elif probe(100):
        lo, hi = start, 100
    else:
        lo, hi = 99, 100
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if probe(mid):
            hi = mid
        else:
            lo = mid
    probe(hi)
    candidates = [hi]
    if lo >= 1:
        probe(lo)
        candidates.append(lo)
    best = min(candidates, key=lambda q: abs(cache[q][1] - target))
    data, ssim = cache[best]
    if abs(ssim - target) > MATCH_TOLERANCE:
        return None, None, None
    return best, data, ssim


def colour_ssim(image: Image.Image, data: bytes) -> float | None:
    """Return the lowest per-channel SSIM of an RGB stream, None for a grey layer.

    The match uses luma SSIM only. This value shows what an encoder does to
    the colour: a stream can match in luma and lose more in the chroma.
    """
    if image.mode != "RGB":
        return None
    with Image.open(io.BytesIO(data)) as decoded:
        dec = np.asarray(decoded.convert("RGB"), dtype=np.float64)
    ref = np.asarray(image, dtype=np.float64)
    return min(
        float(structural_similarity(ref[..., c], dec[..., c], data_range=255.0)) for c in range(3)
    )


def _form_result(
    image: Image.Image,
    data: bytes,
    ssim: float,
    seconds: float,
    quality: int | None,
    *,
    deterministic: bool,
) -> dict[str, Any]:
    return {
        "bytes": len(data),
        "flate_bytes": _flate_len(data),
        "ssim": ssim,
        "ssim_rgb_min": colour_ssim(image, data),
        "seconds": seconds,
        "quality": quality,
        "deterministic": deterministic,
    }


def _encode_functions(
    enc: Encoder, image: Image.Image, sub: int, workdir: Path
) -> tuple[Callable[[int], bytes], Callable[[int], bytes]]:
    """Return (encode for the search, encode for the timing) of one form."""
    if enc.kind == "engine":
        # The composer's own JPEG call: mozjpeg at the mapped quality, kept
        # only when it is smaller and passes the composer's SSIM check.
        def engine(q: int) -> bytes:
            return compose_module._jpeg_bytes(image, q, subsampling=sub)  # noqa: SLF001

        return engine, engine
    if enc.kind == "pillow":

        def pil(q: int) -> bytes:
            return pillow_bytes(image, q, sub, progressive=enc.progressive)

        return pil, pil
    image.save(workdir / _pnm_name(image))

    def ext(q: int) -> bytes:
        return external_bytes(enc, image, q, sub, workdir)

    def ext_timed(q: int) -> bytes:
        # The timed encode writes the input file too, as the engine must.
        image.save(workdir / _pnm_name(image))
        return external_bytes(enc, image, q, sub, workdir)

    return ext, ext_timed


def _measure_form(
    enc: Encoder, image: Image.Image, start: int, sub: int, target: float, workdir: Path
) -> dict[str, Any]:
    """Match one encoder form to ``target`` and time one encode at the matched quality."""
    encode, timed_encode = _encode_functions(enc, image, sub, workdir)
    try:
        if enc.search:
            q, data, ssim = match_quality(encode, lambda d: _ssim_of(image, d), target, start)
        else:
            q, data = start, encode(start)
            ssim = _ssim_of(image, data)
        if q is None or data is None or ssim is None:
            return {"unmatched": True}
        again, secs = _timed(lambda: timed_encode(q))
    except (OSError, subprocess.SubprocessError, engine_mozjpeg.MozjpegError) as e:
        return {"error": type(e).__name__}
    return _form_result(image, data, ssim, secs, q, deterministic=again == data)


def calibrate_layer(
    spec: LayerSpec, qualities: Sequence[int], binary: str
) -> dict[int, int | None]:
    """Return, for each Pillow quality, the mozjpeg baseline quality at the same SSIM."""
    with Image.open(spec.path) as im:
        image = im.convert(spec.mode)
    enc = Encoder("mozjpeg-baseline", "external", progressive=False, binary=binary, args=cjpeg_args)
    out: dict[int, int | None] = {}
    with tempfile.TemporaryDirectory(prefix="hpdf-cal-") as td:
        workdir = Path(td)
        encode, _ = _encode_functions(enc, image, spec.subsampling, workdir)
        for q in qualities:
            target = _ssim_of(image, pillow_bytes(image, q, spec.subsampling, progressive=False))
            start = min(100, q + 15)
            try:
                out[q] = match_quality(encode, lambda d: _ssim_of(image, d), target, start)[0]
            except (OSError, subprocess.SubprocessError):
                out[q] = None
    return out


def calibration_lines(
    results: Sequence[dict[int, int | None]], qualities: Sequence[int]
) -> list[str]:
    """Return one line per Pillow quality: the median matched mozjpeg quality and its spread."""
    lines = []
    for q in qualities:
        got = sorted(r[q] for r in results if r.get(q) is not None)
        if not got:
            lines.append(f"CALIBRATION pillow {q} -> mozjpeg n/a (0 layers)")
            continue
        q1, med, q3 = _quartiles([float(v) for v in got])
        lines.append(
            f"CALIBRATION pillow {q} -> mozjpeg {round(med)} "
            f"(quartiles {q1:.0f}..{q3:.0f}, {len(got)} layers)"
        )
    return lines


def _measure_jpeg2000(image: Image.Image, current: bytes, target: float) -> dict[str, Any]:
    """Run the engine's PSNR-matched JPEG 2000 encoder; the JPEG stays when it does not win."""
    t0 = time.perf_counter()
    j2k = compose_module._jpeg2000_matched(image, current)  # noqa: SLF001 - the engine encoder
    secs = time.perf_counter() - t0
    if j2k is None:
        return {"bytes": len(current), "ssim": target, "seconds": secs, "kept_jpeg": True}
    with Image.open(io.BytesIO(j2k)) as decoded:
        decoded.load()
        j2k_ssim = ssim_score(image, decoded.convert(image.mode))
    return {"bytes": len(j2k), "ssim": j2k_ssim, "seconds": secs, "kept_jpeg": False}


def _add_smaller_form(forms: dict[str, Any], family: str) -> None:
    """Add ``<family>-smaller``: the smaller matched stream of the baseline and progressive forms.

    This is an encoder that writes both and keeps the smaller one.
    """
    pair = [forms.get(f"{family}-baseline"), forms.get(f"{family}-progressive")]
    ok = [f for f in pair if f is not None and "bytes" in f]
    if not ok:
        return
    best = min(ok, key=lambda f: f["bytes"])
    both_secs = sum(f["seconds"] for f in ok)
    forms[f"{family}-smaller"] = best | {"seconds": both_secs}


def measure_layer(spec: LayerSpec, encoders: Sequence[Encoder]) -> dict[str, Any]:
    """Measure one layer with every encoder. Returns numbers only."""
    with Image.open(spec.path) as im:
        image = im.convert(spec.mode)
    q0, sub = spec.quality, spec.subsampling
    current = pillow_bytes(image, q0, sub, progressive=False)
    # The second encode is timed: the first one pays the import and table setup.
    again, t_cur = _timed(lambda: pillow_bytes(image, q0, sub, progressive=False))
    if again != current:
        msg = "Pillow JPEG output is not deterministic"
        raise RuntimeError(msg)
    target = _ssim_of(image, current)
    forms: dict[str, Any] = {
        "pillow-baseline": _form_result(image, current, target, t_cur, q0, deterministic=True)
    }
    with tempfile.TemporaryDirectory(prefix="hpdf-enc-") as td:
        for enc in encoders:
            forms[enc.name] = _measure_form(enc, image, q0, sub, target, Path(td))
    _add_smaller_form(forms, "mozjpeg")
    _add_smaller_form(forms, "jpegli")
    forms["jpeg2000"] = _measure_jpeg2000(image, current, target)
    return {
        "set": spec.set_id,
        "class": spec.layer_class,
        "mode": spec.mode,
        "mpix": spec.width * spec.height / _MPIX,
        "target_ssim": target,
        "forms": forms,
    }


# --------------------------------------------------------------------------
# Aggregation
# --------------------------------------------------------------------------


def _quartiles(values: Sequence[float]) -> tuple[float, float, float]:
    if len(values) == 1:
        return values[0], values[0], values[0]
    q = statistics.quantiles(values, n=4, method="inclusive")
    return q[0], statistics.median(values), q[2]


@dataclass
class FormStats:
    """The aggregate of one encoder form over a group of layers."""

    layers: int = 0
    unmatched: int = 0
    errors: int = 0
    rel: list[float] = field(default_factory=list)  # bytes / current bytes
    sec_per_mpix: list[float] = field(default_factory=list)
    ssim_delta: list[float] = field(default_factory=list)
    colour_delta: list[float] = field(default_factory=list)  # RGB layers only


def form_names(rows: Sequence[dict[str, Any]]) -> list[str]:
    """Return every form name in the rows, the plain forms first, then the wrapped ones."""
    names: list[str] = []
    for r in rows:
        for n in r["forms"]:
            if n not in names:
                names.append(n)
    wrapped = [f"{n}+flate" for n in names if n != "jpeg2000"]
    return [*names, *wrapped]


def form_value(row: dict[str, Any], name: str) -> tuple[float | None, str]:
    """Return (bytes, status) of a form; the ``+flate`` suffix reads the wrapped bytes."""
    base, _, wrap = name.partition("+")
    form = row["forms"].get(base)
    if form is None:
        return None, "absent"
    if "error" in form:
        return None, "error"
    if form.get("unmatched"):
        return None, "unmatched"
    return float(form["flate_bytes"] if wrap else form["bytes"]), "ok"


CURRENT = "pillow-baseline"
CONTROL = "pillow-baseline-search"


def aggregate(rows: Sequence[dict[str, Any]], name: str, ref: str = CURRENT) -> FormStats:
    """Aggregate one form over ``rows``, relative to the form ``ref`` (the current encoder).

    A layer where ``ref`` has no stream counts as an error of ``name``.
    """
    st = FormStats()
    for r in rows:
        st.layers += 1
        cur, ref_status = form_value(r, ref)
        if ref_status != "ok" or not cur:
            st.errors += 1
            continue
        value, status = form_value(r, name)
        if status == "unmatched":
            st.unmatched += 1
            continue
        if status != "ok" or value is None:
            st.errors += 1
            continue
        st.rel.append(value / cur)
        base = name.partition("+")[0]
        form = r["forms"][base]
        if r["mpix"] > 0:
            st.sec_per_mpix.append(form["seconds"] / r["mpix"])
        st.ssim_delta.append(form["ssim"] - r["target_ssim"])
        ref_colour = r["forms"][CURRENT].get("ssim_rgb_min")
        if form.get("ssim_rgb_min") is not None and ref_colour is not None:
            st.colour_delta.append(form["ssim_rgb_min"] - ref_colour)
    return st


def class_table(rows: Sequence[dict[str, Any]], layer_class: str) -> list[str]:
    """Return the markdown table of one layer class."""
    sel = [r for r in rows if r["class"] == layer_class]
    mpix = sum(r["mpix"] for r in sel)
    cur_bytes = sum(r["forms"]["pillow-baseline"]["bytes"] for r in sel)
    lines = [
        f"### {layer_class}: {len(sel)} layers, {mpix:.1f} Mpx, current {cur_bytes / 1024:.0f} KiB",
        "",
        "| form | layers | unmatched | bytes q1 | bytes median | bytes q3 | total bytes "
        "| median SSIM delta | median colour SSIM delta | median s/Mpx |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    if not sel:
        return [*lines, "| (no layers) | | | | | | | | | |", ""]
    for name in form_names(sel):
        st = aggregate(sel, name)
        if not st.rel:
            lines.append(f"| {name} | {st.layers} | {st.unmatched} | | | | | | | |")
            continue
        q1, med, q3 = _quartiles(st.rel)
        colour = f"{statistics.median(st.colour_delta):+.4f}" if st.colour_delta else "-"
        total = sum(form_value(r, name)[0] or 0.0 for r in sel if form_value(r, name)[1] == "ok")
        total_cur = sum(
            r["forms"]["pillow-baseline"]["bytes"] for r in sel if form_value(r, name)[1] == "ok"
        )
        lines.append(
            f"| {name} | {st.layers} | {st.unmatched + st.errors} | {q1:.3f} | {med:.3f} | {q3:.3f} "
            f"| {total / max(1, total_cur):.3f} | {statistics.median(st.ssim_delta):+.4f} "
            f"| {colour} | {statistics.median(st.sec_per_mpix):.3f} |"
        )
    return [*lines, ""]


def median_set_saving(
    rows: Sequence[dict[str, Any]], name: str, ref: str = CURRENT
) -> float | None:
    """Return the median over the sets of each set's median saving (1 - bytes / ref bytes)."""
    per_set: list[float] = []
    for set_id in sorted({r["set"] for r in rows}):
        st = aggregate([r for r in rows if r["set"] == set_id], name, ref)
        if st.rel:
            per_set.append(1.0 - statistics.median(st.rel))
    return statistics.median(per_set) if per_set else None


def flate_saving(rows: Sequence[dict[str, Any]], name: str) -> float | None:
    """Return the median over the sets of each set's median Flate saving on form ``name``."""
    per_set: list[float] = []
    for set_id in sorted({r["set"] for r in rows}):
        savings = []
        for r in rows:
            if r["set"] != set_id:
                continue
            form = r["forms"].get(name)
            if form is None or "flate_bytes" not in form:
                continue
            savings.append(1.0 - form["flate_bytes"] / form["bytes"])
        if savings:
            per_set.append(statistics.median(savings))
    return statistics.median(per_set) if per_set else None


def _pct(v: float | None) -> str:
    return "n/a" if v is None else f"{v * 100:.1f}%"


def _pct2(v: float | None) -> str:
    return "n/a" if v is None else f"{v * 100:.2f}%"


def _kept_pillow(rows: Sequence[dict[str, Any]]) -> int:
    """Count the layers where the composer's stream is the Pillow stream (same size)."""
    return sum(
        1
        for r in rows
        if r["forms"].get("composer-jpeg", {}).get("bytes") == r["forms"][CURRENT]["bytes"]
    )


def decision_lines(
    rows: Sequence[dict[str, Any]], external: Sequence[str], not_run: dict[str, str]
) -> list[str]:
    """Return the three decision lines and the per-candidate data behind them."""
    out: list[str] = []
    best_name, best = None, -math.inf

    pct = _pct
    control = median_set_saving(rows, CONTROL)
    out.append(f"control {CONTROL}: median saving across sets {pct(control)}")
    for name in external:
        s = median_set_saving(rows, name)
        vs_control = median_set_saving(rows, name, CONTROL)
        wrapped = median_set_saving(rows, f"{name}+flate", f"{CURRENT}+flate")
        out.append(
            f"candidate {name}: median saving across sets {pct(s)} "
            f"(against the searched control: {pct(vs_control)}; "
            f"both under Flate: {pct(wrapped)})"
        )
        if s is not None and s > best:
            best_name, best = name, s
    for name, reason in not_run.items():
        out.append(f"candidate {name}: not run: {reason}")
    if best_name is not None and best >= ADOPT_ENCODER_SAVING:
        out.append(
            f"ENCODER DECISION adopt {best_name} (median saving {best * 100:.1f}% at matched SSIM)"
        )
    else:
        shown = 0.0 if best_name is None else best
        out.append(
            f"ENCODER DECISION keep libjpeg-turbo (median saving {shown * 100:.1f}% at matched SSIM"
            + ("" if best_name is None else f", best candidate {best_name}")
            + ")"
        )
    fl = flate_saving(rows, "pillow-baseline")
    fl_v = 0.0 if fl is None else fl
    verdict = "adopt" if fl_v >= ADOPT_FLATE_SAVING else "reject"
    out.append(f"FLATE WRAPPER DECISION {verdict} (median saving {fl_v * 100:.1f}%)")
    j2k = median_set_saving(rows, "jpeg2000")
    secs = [
        r["forms"]["jpeg2000"]["seconds"] / r["mpix"]
        for r in rows
        if "jpeg2000" in r["forms"] and r["mpix"] > 0
    ]
    out.append(
        "JPEG2000 DEFAULT DATA median saving "
        + ("n/a" if j2k is None else f"{j2k * 100:.1f}%")
        + ", median encode time "
        + (f"{statistics.median(secs):.2f}" if secs else "n/a")
        + " s per megapixel"
    )
    return out


def set_lines(rows: Sequence[dict[str, Any]], names: Sequence[str]) -> list[str]:
    """Return a table of the median relative bytes per set, for each form."""
    sets = sorted({r["set"] for r in rows})
    head = "| set | layers | " + " | ".join(names) + " |"
    lines = [head, "|" + "---|" * (len(names) + 2)]
    for s in sets:
        sel = [r for r in rows if r["set"] == s]
        cells = []
        for n in names:
            st = aggregate(sel, n)
            cells.append(f"{statistics.median(st.rel):.3f}" if st.rel else "-")
        lines.append(f"| {s} | {len(sel)} | " + " | ".join(cells) + " |")
    return lines


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def build_encoders() -> tuple[list[Encoder], dict[str, str], dict[str, str]]:
    """Return the encoders to test, the encoders that cannot run (with the reason), and versions."""
    encoders = [
        # The control: the current encoder through the same search. Its
        # saving is what the search and the SSIM metric give with no encoder
        # change; a candidate must beat it, not only the fixed quality.
        Encoder("pillow-baseline-search", "pillow", progressive=False),
        Encoder("pillow-progressive", "pillow", progressive=True, search=False),
    ]
    not_run: dict[str, str] = {}
    versions: dict[str, str] = {"pillow": Image.__version__}
    moz = engine_mozjpeg.resolve_mozjpeg_bin()
    if moz is None:
        not_run["mozjpeg"] = "no mozjpeg cjpeg found (brew install mozjpeg)"
    else:
        versions["mozjpeg"] = encoder_version(moz, "-version")
        encoders += [
            Encoder("mozjpeg-baseline", "external", progressive=False, binary=moz, args=cjpeg_args),
            Encoder(
                "mozjpeg-progressive", "external", progressive=True, binary=moz, args=cjpeg_args
            ),
            # What the composer writes: no search, the measured quality map,
            # and the composer's SSIM check against the Pillow stream.
            Encoder("composer-jpeg", "engine", progressive=False, search=False),
        ]
    jpegli = shutil.which("cjpegli")
    if jpegli is None:
        not_run["jpegli"] = "no cjpegli on PATH"
    else:
        versions["jpegli"] = encoder_version(jpegli, "--version")
        encoders += [
            Encoder(
                "jpegli-baseline", "external", progressive=False, binary=jpegli, args=cjpegli_args
            ),
            Encoder(
                "jpegli-progressive", "external", progressive=True, binary=jpegli, args=cjpegli_args
            ),
        ]
    return encoders, not_run, versions


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--out", type=Path, default=None, help="write encoders-<manifest>.json here")
    p.add_argument("--only", default=None, help="comma-separated set ids")
    p.add_argument("--sample-pages", type=int, default=DEFAULT_SAMPLE_PAGES)
    p.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    p.add_argument(
        "--calibrate",
        default=None,
        help="comma-separated Pillow qualities: also measure the matched mozjpeg quality of each",
    )
    return p


@dataclass
class RunResult:
    """What the measurement of all sets gives."""

    rows: list[dict[str, Any]] = field(default_factory=list)
    set_stats: dict[str, dict[str, int]] = field(default_factory=dict)
    calibration: list[dict[int, int | None]] = field(default_factory=list)


def measure_sets(
    sets: Sequence[BenchSet],
    encoders: Sequence[Encoder],
    *,
    sample_pages: int,
    workers: int,
    calibrate: Sequence[int],
) -> RunResult:
    """Capture the layers of each set and measure them in ``workers`` processes."""
    result = RunResult()
    binary = engine_mozjpeg.resolve_mozjpeg_bin()
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for bset in sets:
            if bset.unavailable_reason is not None:
                print(f"set {bset.id}: unavailable ({bset.unavailable_reason})", flush=True)
                continue
            t0 = time.perf_counter()
            with tempfile.TemporaryDirectory(prefix="hpdf-m11-") as td:
                layers, stats = capture_set(bset, Path(td), sample_pages)
                # SSIM has a 7 x 7 window: a smaller layer cannot be matched.
                # The composer keeps Pillow on such a layer too.
                stats["tiny_layers"] = sum(
                    1 for x in layers if min(x.width, x.height) < _SSIM_WINDOW
                )
                layers = [x for x in layers if min(x.width, x.height) >= _SSIM_WINDOW]
                t1 = time.perf_counter()
                by_class = {c: sum(1 for x in layers if x.layer_class == c) for c in LAYER_CLASSES}
                routes = {k[6:]: v for k, v in stats.items() if k.startswith("route_")}
                status = {k[7:]: v for k, v in stats.items() if k.startswith("status_")}
                print(
                    f"set {bset.id}: {stats['pages']} pages, files {status}, routes {routes}, "
                    f"{len(layers)} layers {by_class}, "
                    f"{stats['tiny_layers']} under 7 px not measured, capture {t1 - t0:.1f} s",
                    flush=True,
                )
                set_rows = list(pool.map(measure_layer, layers, [encoders] * len(layers)))
                if calibrate and binary is not None:
                    n = len(layers)
                    result.calibration.extend(
                        pool.map(calibrate_layer, layers, [calibrate] * n, [binary] * n)
                    )
            result.rows.extend(set_rows)
            stats["layers"] = len(set_rows)
            result.set_stats[bset.id] = stats
            print(f"set {bset.id}: measured in {time.perf_counter() - t1:.1f} s", flush=True)
    return result


def report_lines(
    result: RunResult,
    encoders: Sequence[Encoder],
    not_run: dict[str, str],
    calibrate: Sequence[int],
) -> tuple[list[str], list[str]]:
    """Return (all printed lines, the decision lines)."""
    rows = result.rows
    lines: list[str] = [""]
    for c in LAYER_CLASSES:
        lines.extend(class_table(rows, c))
    lines += ["### median bytes relative to the current encoder, per set (all classes)", ""]
    lines += [*set_lines(rows, form_names(rows)), ""]
    if any(e.kind == "engine" for e in encoders):
        lines.append(
            "engine form composer-jpeg: median saving across sets "
            + _pct2(median_set_saving(rows, "composer-jpeg"))
            + " (under Flate, against pillow-baseline under Flate: "
            + _pct2(median_set_saving(rows, "composer-jpeg+flate", f"{CURRENT}+flate"))
            + f"; {len({r['set'] for r in rows})} sets; "
            + f"{_kept_pillow(rows)} of {len(rows)} layers keep the Pillow stream)"
            + ", quality map "
            + ",".join(f"{a}:{b}" for a, b in engine_mozjpeg.QUALITY_MAP)
        )
    if calibrate:
        lines.extend(calibration_lines(result.calibration, calibrate))
    external = [e.name for e in encoders if e.kind == "external"]
    names = {e.name for e in encoders}
    external += [f"{f}-smaller" for f in ("mozjpeg", "jpegli") if f"{f}-baseline" in names]
    decisions = decision_lines(rows, external, not_run)
    return [*lines, *decisions], decisions


def run(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not 1 <= args.sample_pages <= DEFAULT_SAMPLE_PAGES:
        print(f"--sample-pages must be 1..{DEFAULT_SAMPLE_PAGES}", file=sys.stderr)
        return 2
    if not 1 <= args.workers <= DEFAULT_WORKERS:
        print(f"--workers must be 1..{DEFAULT_WORKERS}", file=sys.stderr)
        return 2
    calibrate = [int(q) for q in args.calibrate.split(",")] if args.calibrate else []
    try:
        sets = load_manifest(args.manifest)
    except BenchUsageError as e:
        print(f"usage error: {e}", file=sys.stderr)
        return 2
    if args.only:
        wanted = set(args.only.split(","))
        sets = [s for s in sets if s.id in wanted]
    encoders, not_run, versions = build_encoders()
    print("encoders: " + "; ".join(f"{k}={v}" for k, v in versions.items()), flush=True)
    for name, reason in not_run.items():
        print(f"not run: {name}: {reason}", flush=True)

    t_start = time.perf_counter()
    result = measure_sets(
        sets,
        encoders,
        sample_pages=args.sample_pages,
        workers=args.workers,
        calibrate=calibrate,
    )
    lines, decisions = report_lines(result, encoders, not_run, calibrate)
    print("\n".join(lines))
    print(f"total {time.perf_counter() - t_start:.0f} s", flush=True)

    if args.out is not None:
        args.out.mkdir(parents=True, exist_ok=True)
        target = args.out / f"encoders-{args.manifest.stem}.json"
        target.write_text(
            json.dumps(
                {
                    "versions": versions,
                    "not_run": not_run,
                    "match_tolerance": MATCH_TOLERANCE,
                    "sets": result.set_stats,
                    "decisions": decisions,
                    "calibration": result.calibration,
                    "layers": result.rows,
                    "encoders": [asdict(e) | {"args": None} for e in encoders],
                },
                indent=1,
            ),
            encoding="utf-8",
        )
        print(f"wrote {target.name}", flush=True)
    return 0


def main() -> int:
    return run()


if __name__ == "__main__":
    sys.exit(main())
