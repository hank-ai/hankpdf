#!/usr/bin/env python3
"""Run other PDF tools on the benchmark inputs and compare hankpdf to them.

``scripts/bench_corpus.py --competitors <names>`` uses this module. Each
competitor is an external program. The harness runs it as a subprocess with
a timeout, in a new temporary directory. The harness never imports a
competitor, so no GPL or AGPL code goes into the hankpdf shipping path.

Competitors
-----------
``hankpdf-main``
    The hankpdf engine at git ref ``main``. The harness extracts
    ``git archive main`` into ``tests/corpus/_cache/competitors/_env/`` and
    runs ``uv sync --frozen --no-dev`` there. The working tree does not
    change. The harness keeps the environment until ``main`` moves.
``qpdf``
    Lossless structure optimization with image optimization.
``ocrmypdf``
    ``--optimize 3`` with OCR off (``--ocr-engine none``). The harness
    counts the text characters on each page before and after, so a report
    shows that the tool added no text layer.
``ghostscript-ebook``, ``ghostscript-screen``
    Ghostscript ``pdfwrite`` with ``/ebook`` or ``/screen`` settings.

A competitor that is not installed, or that fails, gives a row with a
reason. It never fails the run.

Quality
-------
The harness measures each output on the quality pages, against the original
input. The method is ``bench_corpus.measure_quality``, the same method and
the same pages that the harness uses for hankpdf. Each output gets these
numbers:

``ssim``
    The mean luma SSIM of the quality pages.
``ssim_colour``
    The mean over the quality pages of the lowest per-channel SSIM (R, G
    or B).
``tile_min`` and ``tile_min_colour``
    The lowest 50 px tile SSIM over the quality pages, on luma and on the
    three colour channels.

The rule uses ``ssim`` and ``ssim_colour``. The tile numbers go to the line
and to the JSON.

hankpdf modes
-------------
The harness also compresses each file in the two other hankpdf modes. The
three outputs are ``hankpdf-fast``, ``hankpdf-standard`` and
``hankpdf-safe``. The mode of the run (``--opts mode=...``, default
``standard``) gives the default output. The other two modes use the same
options object, with only ``mode`` changed. The harness compresses them in
its own process, as it compresses the default output. It deletes their
output files after the measurement. A mode that refuses or errors is not a
candidate. The line shows its reason.

Matched-quality rule
--------------------
The rule compares the smallest hankpdf output that keeps the quality of a
competitor output with that competitor output.

Two quality numbers within ``SSIM_NOISE`` (0.002) are equal. Two sizes
within ``SIZE_NOISE`` (1% of the competitor size) are equal.

A hankpdf output H reaches the quality of a competitor output C when both
of these are true:

* ``H.ssim >= C.ssim - SSIM_NOISE``.
* ``H.ssim_colour >= C.ssim_colour - SSIM_NOISE``.

For each valid competitor output C:

1. Find the candidates: the valid hankpdf outputs that reach the quality
   of C.
2. Take the smallest candidate, M. When two candidates have the same
   size, take the default mode. Else take the first name in alphabetical
   order.
3. Compare the sizes. M smaller by more than ``SIZE_NOISE`` gives
   ``ahead``. M within ``SIZE_NOISE`` gives ``level``.
4. M larger by more than ``SIZE_NOISE`` gives one of two relations:

   * ``behind``: C also reaches the quality of M. C is smaller at equal
     or better quality. This is a loss at matched quality.
   * ``undercut``: C does not reach the quality of M. C is smaller and
     lower in quality, and hankpdf has no output that small.
5. When no candidate exists, compare C with the smallest valid hankpdf
   output. C not larger (within ``SIZE_NOISE``) gives ``behind``: C is
   smaller and better than all hankpdf outputs. Else the relation is
   ``trade``: C keeps more quality at a larger size. A ``trade`` counts
   as neither ``ahead`` nor ``behind``. When no hankpdf output is valid,
   a valid C gives ``behind``.

An output that does not open, does not render, or has no quality numbers
is not valid. A competitor that is not valid gives ``not counted``.

The file verdict:

* ``BEHIND``: the default mode errored, or one competitor is ``behind``.
* ``UNDERCUT``: else, one competitor or more is ``undercut``. An undercut
  file is never ``AHEAD``, because a timid output must not read as a win.
* ``AHEAD``: else, one competitor or more is ``ahead``.
* ``LEVEL``: else, one competitor or more is ``level``.
* ``TRADE``: in all other cases. This includes a file with no valid
  competitor output. The line then says so.

The rule also tests the default output D alone. A competitor dominates D
when it is not larger than D (within ``SIZE_NOISE``), it reaches the
quality of D, and it is better than D outside the noise bands in size, in
``ssim`` or in ``ssim_colour``. The line ends with ``default dominated
by:`` and the list. The list does not change the verdict. The line also
names the mode that matched each competitor. Thus the line shows when a
different mode rescues a dominated default output.

Why this rule: an earlier rule compared one hankpdf output with each
competitor and gave hankpdf a tolerance of 0.01 SSIM. That rule rewarded a
timid output. An output at the input size with SSIM 1.0 won every file. A
luma-only SSIM also missed colour damage, for example red text on a green
field of equal brightness.

The harness prints one ``HEAD2HEAD`` line per file. At the end it prints
one summary line for all files, one line for each class (``scanned``,
``native``, ``mixed``) and one line for each competitor. All classes count.
The JSON keeps the verdict, the relation and the matched mode of each
competitor, the numbers of the three hankpdf outputs and ``dominated_by``.
The set metrics ``h2h_ahead``, ``h2h_level``, ``h2h_behind``,
``h2h_undercut``, ``h2h_trade`` and ``h2h_dominated`` count files, so
``--assert "*:h2h_behind<=0"`` works. A pass-through mode can match every
``ahead`` and ``level`` relation of an ``AHEAD`` or ``LEVEL`` file: the
line then ends with ``; by pass-through``, the summary lines count the file
in brackets, and ``h2h_ahead_worked`` does not count it.

SSIM does not show that a page of text became an image. The harness
counts, for each output, the quality pages where the input has visible
vector marks and the output has none. When the count is not zero, the
numbers of that output end with ``rasterized N vector pages``, and the
JSON has the count as ``vector_pages_rasterized``. The ``fast`` mode can
rasterize such a page when the result is smaller. Read a ``fast`` match
with this count.

Certified files
---------------
A manifest tag ``certified-signature`` marks a file with a certifying
signature. On such a file, every hankpdf run (all three modes, and
``hankpdf-main``) uses ``allow_certified_invalidation=true``. The line
says ``certified: invalidation allowed``. OCRmyPDF receives its equivalent
flag on the same temporary copy. The signed input remains intact.

Cache
-----
Outputs go to ``tests/corpus/_cache/competitors/<tool>/<key>.pdf``. The key
is a SHA-256 of the input SHA-256, the tool name, the tool version and the
tool arguments. When only the hankpdf engine changes, a run uses the cache
for every other tool.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import io
import json
import multiprocessing
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from types import ModuleType
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "scripts"
COMPETITOR_CACHE_DIR = ROOT / "tests" / "corpus" / "_cache" / "competitors"

CACHE_SCHEMA = 1
# The matched-quality rule. Two quality numbers within SSIM_NOISE are equal.
# Two sizes within SIZE_NOISE (a fraction of the competitor size) are equal.
SSIM_NOISE = 0.002
SIZE_NOISE = 0.01
# SIZE_NOISE as an exact fraction, so a size edge does not move with float
# rounding.
_SIZE_NOISE_Q = Fraction(str(SIZE_NOISE))
# Floating-point slack for the SSIM comparison only. 0.950 - 0.002 is not
# exactly 0.948 in binary, and "within SSIM_NOISE" includes the boundary.
_FLOAT_SLACK = 1e-9
HANKPDF_MODES = ("fast", "standard", "safe")
CLASSES = ("scanned", "native", "mixed")
VERDICTS = ("AHEAD", "LEVEL", "BEHIND", "UNDERCUT", "TRADE")
RELATIONS = ("ahead", "level", "behind", "undercut", "trade", "not_counted")
DEFAULT_TIMEOUT_SECONDS = 1800.0
VERSION_TIMEOUT_SECONDS = 60.0
ENV_BUILD_TIMEOUT_SECONDS = 1800.0
MAIN_REF = "main"
QUALITY_WORKERS = 3
# Native-resolution scans allocate two RGB renders and several float64
# arrays per scorer. Share one 8-megapixel render budget across workers;
# a larger page keeps its full resolution and gets the pool to itself.
_CONCURRENT_SCORE_PIXELS = 8_000_000
_STDERR_TAIL_CHARS = 400

IN_TOKEN = "{in}"
OUT_TOKEN = "{out}"


class CompetitorUsageError(ValueError):
    """Bad ``--competitors`` value."""


_GROUP_EXIT_WAIT_S = 5.0


def _kill_group(proc: subprocess.Popen[Any]) -> None:
    """Kill the process group of ``proc`` and wait until it is empty.

    ``proc`` leads its own session, so its pid is the group id. The kill goes
    out before the leader is reaped, so the group id cannot belong to a new
    process yet.
    """
    if sys.platform == "win32":
        proc.kill()
        proc.wait()
        return
    pgid = proc.pid
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGKILL)
    proc.wait()
    end = time.monotonic() + _GROUP_EXIT_WAIT_S
    while time.monotonic() < end:
        try:
            os.killpg(pgid, 0)
        except (ProcessLookupError, PermissionError):
            return
        time.sleep(0.02)


def run_in_session(
    argv: Sequence[str],
    *,
    timeout: float,
    cwd: Path | str | None = None,
    env: dict[str, str] | None = None,
    capture_output: bool = True,
    text: bool = False,
    check: bool = False,
) -> subprocess.CompletedProcess[Any]:
    """Run ``argv`` like ``subprocess.run``, in a new session.

    On a timeout (or any other exit from the wait) the whole process group
    dies, not only the direct child: a tool that starts helpers leaves no
    process behind. Then ``subprocess.TimeoutExpired`` goes up as before.
    """
    pipe = subprocess.PIPE if capture_output else None
    with subprocess.Popen(
        list(argv),
        cwd=cwd,
        env=env,
        stdout=pipe,
        stderr=pipe,
        text=text,
        start_new_session=True,
    ) as proc:
        try:
            out, err = proc.communicate(timeout=timeout)
        except BaseException:
            _kill_group(proc)
            raise
    if check and proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, list(argv), out, err)
    return subprocess.CompletedProcess(list(argv), proc.returncode, out, err)


# --------------------------------------------------------------------------
# Tool definitions
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Resolved:
    """The result of a tool probe: a command prefix and a version, or a reason."""

    prefix: tuple[str, ...] = ()
    version: str | None = None
    reason: str | None = None

    @property
    def available(self) -> bool:
        """True when the tool can run."""
        return self.version is not None and self.reason is None


@dataclass(frozen=True)
class BinaryTool:
    """A competitor that is one installed program."""

    name: str
    binary: str
    version_args: tuple[str, ...]
    template: tuple[str, ...]
    ok_returncodes: frozenset[int] = frozenset({0})
    which: Callable[[str], str | None] = shutil.which

    @property
    def cache_args(self) -> tuple[str, ...]:
        """Return the arguments that go into the cache key."""
        return self.template

    def resolve(self) -> Resolved:
        """Find the program and read its version."""
        exe = self.which(self.binary)
        if exe is None:
            return Resolved(reason=f"{self.binary} is not installed (not on PATH)")
        try:
            proc = run_in_session(
                [exe, *self.version_args],
                capture_output=True,
                text=True,
                timeout=VERSION_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            return Resolved(reason=f"{self.binary} version probe failed: {type(e).__name__}")
        lines = (proc.stdout or proc.stderr).strip().splitlines()
        if proc.returncode != 0 or not lines:
            return Resolved(reason=f"{self.binary} version probe exited {proc.returncode}")
        return Resolved(prefix=(exe,), version=lines[0].strip())

    def argv(self, resolved: Resolved, in_path: Path, out_path: Path) -> list[str]:
        """Return the full command line for one input."""
        return [*resolved.prefix, *_fill(self.template, in_path, out_path)]


def display_argv(argv: Sequence[str]) -> list[str]:
    """Return ``argv`` with the repository path as ``<repo>`` and the home path as ``~``.

    The harness prints and stores command lines. This keeps local paths out
    of the output.

    >>> display_argv([str(ROOT / "x" / "python"), "-I"])
    ['<repo>/x/python', '-I']
    """
    home = str(Path.home())
    out = []
    for arg in argv:
        shown = arg.replace(str(ROOT), "<repo>")
        if home and home != "/":
            shown = shown.replace(home, "~")
        out.append(shown)
    return out


def _fill(template: Sequence[str], in_path: Path, out_path: Path) -> list[str]:
    return [t.replace(IN_TOKEN, str(in_path)).replace(OUT_TOKEN, str(out_path)) for t in template]


_GS_COMMON = ("-sDEVICE=pdfwrite", "-dNOPAUSE", "-dBATCH", "-dQUIET", "-dSAFER")

BINARY_TOOLS: dict[str, BinaryTool] = {
    "qpdf": BinaryTool(
        name="qpdf",
        binary="qpdf",
        version_args=("--version",),
        template=(
            "--optimize-images",
            "--object-streams=generate",
            "--recompress-flate",
            "--compression-level=9",
            IN_TOKEN,
            OUT_TOKEN,
        ),
        # qpdf exits 3 when it wrote the output with warnings.
        ok_returncodes=frozenset({0, 3}),
    ),
    "ocrmypdf": BinaryTool(
        name="ocrmypdf",
        binary="ocrmypdf",
        version_args=("--version",),
        # --ocr-engine none: no OCR on any page. --mode skip: do not refuse
        # pages that already have text. --output-type pdf: no PDF/A
        # conversion, so the image optimizer is the only change.
        template=(
            "--ocr-engine",
            "none",
            "--mode",
            "skip",
            "--optimize",
            "3",
            "--output-type",
            "pdf",
            "--jobs",
            "1",
            "--quiet",
            IN_TOKEN,
            OUT_TOKEN,
        ),
    ),
    "ghostscript-ebook": BinaryTool(
        name="ghostscript-ebook",
        binary="gs",
        version_args=("--version",),
        template=(*_GS_COMMON, "-dPDFSETTINGS=/ebook", f"-sOutputFile={OUT_TOKEN}", IN_TOKEN),
    ),
    "ghostscript-screen": BinaryTool(
        name="ghostscript-screen",
        binary="gs",
        version_args=("--version",),
        template=(*_GS_COMMON, "-dPDFSETTINGS=/screen", f"-sOutputFile={OUT_TOKEN}", IN_TOKEN),
    ),
}

_MAIN_DRIVER = '''\
"""Compress one PDF with the hankpdf engine of this environment."""
import dataclasses
import json
import sys
from pathlib import Path

from hankpdf import CompressError, CompressOptions, compress


def main() -> int:
    src, dst, raw = sys.argv[1], sys.argv[2], sys.argv[3]
    overrides = json.loads(raw)
    known = {f.name for f in dataclasses.fields(CompressOptions)}
    unknown = sorted(set(overrides) - known)
    if unknown:
        print("option fields not on this ref: " + ",".join(unknown), file=sys.stderr)
        return 4
    data = Path(src).read_bytes()
    options = dataclasses.replace(CompressOptions(), **overrides)
    try:
        out, report = compress(data, options=options)
    except CompressError as e:
        print("refused: " + type(e).__name__, file=sys.stderr)
        return 3
    if report.status == "passed_through":
        out = data
    Path(dst).write_bytes(out)
    print(json.dumps({"status": report.status}))
    return 0


# The engine starts worker processes with spawn. A spawned worker imports
# this file again, so the work must stay behind the main guard.
if __name__ == "__main__":
    sys.exit(main())
'''
_MAIN_DRIVER_SHA = hashlib.sha256(_MAIN_DRIVER.encode("utf-8")).hexdigest()[:16]


def _venv_python(project: Path) -> Path:
    if os.name == "nt":
        return project / ".venv" / "Scripts" / "python.exe"
    return project / ".venv" / "bin" / "python"


def _child_env() -> dict[str, str]:
    """Return an environment for uv that does not point at the harness venv."""
    env = dict(os.environ)
    for key in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "PYTHONPATH", "PYTHONHOME"):
        env.pop(key, None)
    return env


@dataclass
class HankpdfMainTool:
    """The hankpdf engine at a git ref, in an isolated cached environment."""

    overrides: dict[str, Any] = field(default_factory=dict)
    ref: str = MAIN_REF
    env_root: Path = COMPETITOR_CACHE_DIR / "_env"
    repo: Path = ROOT
    name: str = "hankpdf-main"
    ok_returncodes: frozenset[int] = frozenset({0})
    which: Callable[[str], str | None] = shutil.which

    @property
    def cache_args(self) -> tuple[str, ...]:
        """Return the arguments that go into the cache key."""
        return (
            f"driver={_MAIN_DRIVER_SHA}",
            json.dumps(self.overrides, sort_keys=True, default=str),
        )

    def resolve(self) -> Resolved:
        """Build or reuse the environment for the ref. Return the driver command."""
        git = self.which("git")
        uv = self.which("uv")
        if git is None or uv is None:
            missing = "git" if git is None else "uv"
            return Resolved(reason=f"{missing} is not installed (not on PATH)")
        proc = run_in_session(
            [git, "-C", str(self.repo), "rev-parse", "--verify", f"{self.ref}^{{commit}}"],
            capture_output=True,
            text=True,
            timeout=VERSION_TIMEOUT_SECONDS,
            check=False,
        )
        if proc.returncode != 0:
            return Resolved(reason=f"git ref {self.ref!r} not found")
        sha = proc.stdout.strip()
        env_dir = self.env_root / f"hankpdf-{self.ref}-{sha[:12]}"
        try:
            if not (env_dir / ".ready").is_file():
                self._build(git, uv, sha, env_dir)
            # Write the driver every time, so a driver change takes effect
            # without a new build. The driver hash is in the cache key.
            (env_dir / "driver.py").write_text(_MAIN_DRIVER, encoding="utf-8")
        except subprocess.CalledProcessError as e:
            return Resolved(
                reason=f"environment build failed: exit {e.returncode}: {_tail(e.stderr)}"
            )
        except (OSError, subprocess.SubprocessError, tarfile.TarError) as e:
            return Resolved(reason=f"environment build failed: {type(e).__name__}: {e}")
        python = _venv_python(env_dir / "src")
        ver = run_in_session(
            [str(python), "-I", "-c", "import hankpdf; print(hankpdf.__version__)"],
            capture_output=True,
            text=True,
            timeout=VERSION_TIMEOUT_SECONDS,
            check=False,
        )
        if ver.returncode != 0:
            return Resolved(reason="hankpdf does not import in the built environment")
        version = f"{ver.stdout.strip()} (git {sha[:12]})"
        return Resolved(prefix=(str(python), "-I", str(env_dir / "driver.py")), version=version)

    def _build(self, git: str, uv: str, sha: str, env_dir: Path) -> None:
        # A venv is not relocatable, so the build happens in place. A
        # directory without the .ready marker is an incomplete build.
        if env_dir.exists():
            shutil.rmtree(env_dir)
        src = env_dir / "src"
        src.mkdir(parents=True)
        print(f"NOTE building the hankpdf-{self.ref} environment at git {sha[:12]}", flush=True)
        archive = run_in_session(
            [git, "-C", str(self.repo), "archive", "--format=tar", sha],
            capture_output=True,
            timeout=ENV_BUILD_TIMEOUT_SECONDS,
            check=True,
        )
        with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
            tar.extractall(src, filter="data")
        run_in_session(
            [uv, "sync", "--frozen", "--no-dev", "--python", sys.executable],
            cwd=src,
            env=_child_env(),
            capture_output=True,
            timeout=ENV_BUILD_TIMEOUT_SECONDS,
            check=True,
        )
        (env_dir / ".ready").write_text(sha + "\n", encoding="utf-8")
        # Remove the environments of older commits. They are cache only.
        for old in self.env_root.glob(f"hankpdf-{self.ref}-*"):
            if old != env_dir and old.is_dir():
                shutil.rmtree(old, ignore_errors=True)
                print(f"NOTE removed the old environment {old.name}", flush=True)

    def argv(self, resolved: Resolved, in_path: Path, out_path: Path) -> list[str]:
        """Return the full command line for one input."""
        return [
            *resolved.prefix,
            str(in_path),
            str(out_path),
            json.dumps(self.overrides, sort_keys=True, default=str),
        ]


Tool = BinaryTool | HankpdfMainTool
COMPETITOR_NAMES = ("hankpdf-main", *BINARY_TOOLS)


def parse_names(spec: str) -> list[str]:
    """Parse ``"a,b,c"`` into known competitor names, in the given order."""
    names = [s.strip() for s in spec.split(",") if s.strip()]
    if not names:
        msg = "--competitors needs one or more names"
        raise CompetitorUsageError(msg)
    unknown = [n for n in names if n not in COMPETITOR_NAMES]
    if unknown:
        msg = (
            f"--competitors: unknown names {','.join(unknown)} "
            f"(known: {','.join(COMPETITOR_NAMES)})"
        )
        raise CompetitorUsageError(msg)
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        msg = f"--competitors: names given twice: {','.join(dupes)}"
        raise CompetitorUsageError(msg)
    return names


def make_tool(name: str, overrides: dict[str, Any]) -> Tool:
    """Return the tool object for a known competitor name."""
    if name == "hankpdf-main":
        return HankpdfMainTool(overrides=dict(overrides))
    return BINARY_TOOLS[name]


# --------------------------------------------------------------------------
# Cache and subprocess runs
# --------------------------------------------------------------------------


def cache_key(input_sha256: str, tool: str, version: str, args: Sequence[str]) -> str:
    """Return the cache key for one tool run on one input."""
    payload = json.dumps(
        {
            "schema": CACHE_SCHEMA,
            "input_sha256": input_sha256,
            "tool": tool,
            "version": version,
            "args": list(args),
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass
class ToolRun:
    """The result of one tool on one input."""

    tool: str
    status: str  # ok, failed, not_run
    version: str | None = None
    reason: str | None = None
    out_path: Path | None = None
    out_bytes: int | None = None
    wall_s: float | None = None
    cached: bool = False
    returncode: int | None = None


def _tail(text: str | bytes | None) -> str:
    if text is None:
        return ""
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    # Tool messages can name local paths. Keep them out of the output.
    scrubbed = " ".join(display_argv(text.split()))
    return scrubbed[-_STDERR_TAIL_CHARS:]


def _cached_run(tool: str, version: str, meta_path: Path, out_path: Path) -> ToolRun | None:
    """Return the cached result for a run, or None when there is no usable entry."""
    if not meta_path.is_file():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    status = meta.get("status")
    if status == "ok" and out_path.is_file():
        return ToolRun(
            tool=tool,
            status="ok",
            version=version,
            out_path=out_path,
            out_bytes=out_path.stat().st_size,
            wall_s=meta.get("wall_s"),
            cached=True,
            returncode=meta.get("returncode"),
        )
    if status == "failed":
        return ToolRun(
            tool=tool,
            status="failed",
            version=version,
            reason=meta.get("reason"),
            cached=True,
            returncode=meta.get("returncode"),
        )
    return None


def run_tool(
    tool: Tool,
    resolved: Resolved,
    in_pdf: bytes,
    input_sha256: str,
    *,
    cache_dir: Path,
    timeout: float,
    runner: Callable[..., subprocess.CompletedProcess[bytes]] = run_in_session,
) -> ToolRun:
    """Run one tool on ``in_pdf``, or read its output from the cache.

    The default runner starts the tool in its own session. On a timeout the
    whole process group of the tool dies, and the row is a failed row.
    """
    if not resolved.available or resolved.version is None:
        return ToolRun(tool=tool.name, status="not_run", reason=resolved.reason)
    key = cache_key(input_sha256, tool.name, resolved.version, tool.cache_args)
    tool_dir = cache_dir / tool.name
    out_cached = tool_dir / f"{key}.pdf"
    meta_path = tool_dir / f"{key}.json"
    hit = _cached_run(tool.name, resolved.version, meta_path, out_cached)
    if hit is not None:
        return hit
    with tempfile.TemporaryDirectory(prefix=f"hpdf-{tool.name}-") as tmp:
        tmp_dir = Path(tmp)
        in_path = tmp_dir / "input.pdf"
        out_path = tmp_dir / "output.pdf"
        in_path.write_bytes(in_pdf)
        argv = tool.argv(resolved, in_path, out_path)
        t0 = time.perf_counter()
        try:
            proc = runner(argv, cwd=tmp_dir, capture_output=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            # A timeout can depend on machine load, so it is not cached.
            return ToolRun(
                tool=tool.name,
                status="failed",
                version=resolved.version,
                reason=f"timeout after {timeout:g} s",
                wall_s=time.perf_counter() - t0,
            )
        except OSError as e:
            return ToolRun(
                tool=tool.name,
                status="failed",
                version=resolved.version,
                reason=f"cannot start: {type(e).__name__}",
            )
        wall = time.perf_counter() - t0
        ok = proc.returncode in tool.ok_returncodes
        if ok and (not out_path.is_file() or out_path.stat().st_size == 0):
            ok = False
            reason = "exit code ok, but no output file"
        else:
            reason = f"exit {proc.returncode}: {_tail(proc.stderr)}".strip()
        tool_dir.mkdir(parents=True, exist_ok=True)
        meta = {
            "tool": tool.name,
            "version": resolved.version,
            "args": list(tool.cache_args),
            "input_sha256": input_sha256,
            "returncode": proc.returncode,
            "wall_s": wall,
            "status": "ok" if ok else "failed",
            "reason": None if ok else reason,
        }
        if ok:
            shutil.copyfile(out_path, out_cached)
        meta_path.write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if not ok:
        return ToolRun(
            tool=tool.name,
            status="failed",
            version=resolved.version,
            reason=reason,
            wall_s=wall,
            returncode=proc.returncode,
        )
    return ToolRun(
        tool=tool.name,
        status="ok",
        version=resolved.version,
        out_path=out_cached,
        out_bytes=out_cached.stat().st_size,
        wall_s=wall,
        returncode=proc.returncode,
    )


# --------------------------------------------------------------------------
# Quality of an output
# --------------------------------------------------------------------------


@dataclass
class OutputQuality:
    """Quality numbers for one output (a competitor or a hankpdf mode)."""

    ssim: float | None
    page_ssims: list[float] = field(default_factory=list)
    error: str | None = None
    text_chars_in: int | None = None
    text_chars_out: int | None = None
    text_pages_added: int | None = None
    ssim_colour: float | None = None
    tile_min: float | None = None
    tile_min_colour: float | None = None
    # Quality pages where the input page has visible vector marks and the
    # output page has none (the rule of bench_corpus.PageScan). None when
    # the output was not scanned.
    vector_pages_rasterized: int | None = None


def _load_bench() -> ModuleType:
    """Return the bench_corpus module (already loaded, or loaded by path)."""
    for name in ("bench_corpus", "__main__"):
        mod = sys.modules.get(name)
        if mod is not None and hasattr(mod, "measure_quality") and hasattr(mod, "scan_pdf"):
            return mod
    import importlib.util  # noqa: PLC0415

    spec = importlib.util.spec_from_file_location("bench_corpus", SCRIPTS_DIR / "bench_corpus.py")
    if spec is None or spec.loader is None:
        msg = "cannot load bench_corpus"
        raise ImportError(msg)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["bench_corpus"] = mod
    spec.loader.exec_module(mod)
    return mod


def text_chars_per_page(pdf: bytes) -> list[int]:
    """Return the count of text characters on each page."""
    from hankpdf.engine._pdfium import open_document  # noqa: PLC0415

    with open_document(pdf) as doc:
        counts = []
        for i in range(len(doc)):
            page = doc[i]
            try:
                textpage = page.get_textpage()
                try:
                    counts.append(int(textpage.count_chars()))
                finally:
                    textpage.close()
            finally:
                page.close()
        return counts


def measure_output(in_path: str, out_path: str, positions: Sequence[int]) -> OutputQuality:
    """Measure one output against its input.

    The function runs in a worker process, so it reads both files by path.
    It uses ``bench_corpus.measure_quality`` without OCR. The quality call
    gets empty placeholders for the output scans: the head-to-head rows use
    only its SSIM numbers. The output is scanned once more for the count of
    vector pages that it rasterized (``vector_pages_rasterized``).
    """
    bench = _load_bench()
    in_pdf = Path(in_path).read_bytes()
    out_pdf = Path(out_path).read_bytes()
    try:
        in_scans = bench.scan_pdf(in_pdf)
        in_chars = text_chars_per_page(in_pdf)
        out_chars = text_chars_per_page(out_pdf)
        if len(out_chars) != len(in_scans):
            return OutputQuality(
                ssim=None,
                error=f"output has {len(out_chars)} pages, input has {len(in_scans)}",
            )
        placeholders = [bench.PageScan(page_area_pt2=0.0) for _ in in_scans]
        pages = bench.measure_quality(in_pdf, out_pdf, positions, in_scans, placeholders, None)
        out_scans = bench.scan_pdf(out_pdf)
        rasterized = sum(
            1
            for pos in positions
            if in_scans[pos].has_vector_marks(output_side=False)
            and not out_scans[pos].has_vector_marks(output_side=True)
        )
    except Exception as e:
        return OutputQuality(ssim=None, error=f"output does not open or render: {type(e).__name__}")
    summary = bench.quality_summary(
        [
            {
                "ssim": p.ssim,
                "ssim_colour": p.ssim_colour,
                "tile_min": p.tile_min,
                "tile_min_colour": p.tile_min_colour,
            }
            for p in pages
        ]
    )
    return OutputQuality(
        ssim=summary["ssim"],
        page_ssims=[p.ssim for p in pages],
        error=None if pages else "no quality pages",
        text_chars_in=sum(in_chars),
        text_chars_out=sum(out_chars),
        text_pages_added=sum(1 for a, b in zip(in_chars, out_chars, strict=True) if a == 0 < b),
        ssim_colour=summary["ssim_colour"],
        tile_min=summary["tile_min"],
        tile_min_colour=summary["tile_min_colour"],
        vector_pages_rasterized=rasterized,
    )


# --------------------------------------------------------------------------
# Matched-quality rule
# --------------------------------------------------------------------------


@dataclass
class Row:
    """One output on one file, as the matched-quality rule sees it.

    A competitor row has the status ``ok``, ``failed`` or ``not_run``. A
    hankpdf mode row has the status ``ok`` (also for a passed-through
    output), ``refused`` or ``error``.
    """

    tool: str
    status: str
    out_bytes: int | None = None
    ssim: float | None = None
    reason: str | None = None
    ssim_colour: float | None = None
    tile_min: float | None = None
    tile_min_colour: float | None = None
    note: str | None = None
    # A hankpdf mode output that is the input itself: the engine reported
    # "passed_through" and the output has the size of the input.
    passed_through: bool = False
    # Quality pages whose visible vector marks are gone in this output (the
    # page became an image). None when the output was not scanned.
    vector_rasterized: int | None = None

    @property
    def valid(self) -> bool:
        """True when the output opened, rendered and has both quality numbers."""
        return (
            self.status == "ok"
            and self.out_bytes is not None
            and self.ssim is not None
            and self.ssim_colour is not None
        )


def _numbers_of(row: Row) -> tuple[int, float, float] | None:
    """Return (bytes, ssim, ssim_colour) of a valid row, or None."""
    if not row.valid or row.out_bytes is None or row.ssim is None or row.ssim_colour is None:
        return None
    return row.out_bytes, row.ssim, row.ssim_colour


def reaches(h: Row, c: Row) -> bool:
    """True when ``h`` reaches the quality of ``c``.

    Both rows must be valid. Both numbers count: the luma ``ssim`` and the
    ``ssim_colour``. A number within ``SSIM_NOISE`` below the other is equal.

    >>> c = Row("c", "ok", 1, 0.951, ssim_colour=0.90)
    >>> reaches(Row("h", "ok", 1, 0.950, ssim_colour=0.90), c)
    True
    >>> reaches(Row("h", "ok", 1, 0.951, ssim_colour=0.70), c)
    False
    """
    hn, cn = _numbers_of(h), _numbers_of(c)
    if hn is None or cn is None:
        return False
    floor = SSIM_NOISE + _FLOAT_SLACK
    return hn[1] >= cn[1] - floor and hn[2] >= cn[2] - floor


def size_relation(m_bytes: int, c_bytes: int) -> str:
    """Return ``ahead``, ``level`` or ``behind`` for hankpdf size ``m_bytes``.

    ``ahead``: ``m_bytes`` is below ``c_bytes`` by more than ``SIZE_NOISE``.
    ``behind``: it is above ``c_bytes`` by more than ``SIZE_NOISE``.
    ``level``: the two sizes are within ``SIZE_NOISE`` (the edges included).
    The arithmetic is exact, so the edges do not move with float rounding.

    >>> size_relation(989, 1000), size_relation(990, 1000), size_relation(1010, 1000)
    ('ahead', 'level', 'level')
    >>> size_relation(1011, 1000)
    'behind'
    """
    if Fraction(m_bytes) < Fraction(c_bytes) * (1 - _SIZE_NOISE_Q):
        return "ahead"
    if Fraction(m_bytes) > Fraction(c_bytes) * (1 + _SIZE_NOISE_Q):
        return "behind"
    return "level"


def not_larger(a_bytes: int, b_bytes: int) -> bool:
    """True when ``a_bytes`` is not larger than ``b_bytes`` by more than ``SIZE_NOISE``."""
    return Fraction(a_bytes) <= Fraction(b_bytes) * (1 + _SIZE_NOISE_Q)


def dominates(c: Row, d: Row) -> bool:
    """True when competitor ``c`` dominates the hankpdf output ``d``.

    ``c`` is not larger than ``d`` (within ``SIZE_NOISE``) and reaches the
    quality of ``d``. Also, ``c`` is better than ``d`` outside the noise
    bands in at least one of: size, ``ssim``, ``ssim_colour``.
    """
    cn, dn = _numbers_of(c), _numbers_of(d)
    if cn is None or dn is None or not reaches(c, d) or not not_larger(cn[0], dn[0]):
        return False
    floor = SSIM_NOISE + _FLOAT_SLACK
    return size_relation(cn[0], dn[0]) == "ahead" or cn[1] > dn[1] + floor or cn[2] > dn[2] + floor


@dataclass(frozen=True)
class Match:
    """The relation of hankpdf to one competitor output on one file."""

    tool: str
    relation: str  # one of RELATIONS
    matched_by: str | None = None  # the hankpdf mode that reached the quality


def relate(c: Row, modes: Sequence[Row], *, default_tool: str | None = None) -> Match:
    """Apply the matched-quality rule to competitor ``c`` and the hankpdf ``modes``.

    The candidates are the valid modes that reach the quality of ``c``. The
    smallest candidate M gives ``ahead``, ``level`` or ``behind`` by size.
    When two candidates have the same size, the mode ``default_tool`` wins,
    then the first name in alphabetical order. When M is larger and ``c``
    does not reach the quality of M, the relation is ``undercut``: ``c`` is
    smaller and lower in quality, and hankpdf has no output that small.
    With no candidate, ``c`` is ``behind`` when it is not larger than the
    smallest valid mode (or when no mode is valid), else ``trade``. An
    invalid ``c`` is ``not_counted``.
    """
    if not c.valid or c.out_bytes is None:
        return Match(c.tool, "not_counted")
    valid = [h for h in modes if h.valid and h.out_bytes is not None]
    candidates = [h for h in valid if reaches(h, c)]
    if candidates:
        best = min(candidates, key=lambda h: (h.out_bytes or 0, h.tool != default_tool, h.tool))
        relation = size_relation(best.out_bytes or 0, c.out_bytes)
        if relation == "behind" and not reaches(c, best):
            relation = "undercut"
        return Match(c.tool, relation, best.tool)
    smallest = min((h.out_bytes for h in valid if h.out_bytes is not None), default=None)
    if smallest is None or not_larger(c.out_bytes, smallest):
        return Match(c.tool, "behind")
    return Match(c.tool, "trade")


def _mb(n: int) -> str:
    return f"{n / 1e6:.3f} MB"


def _numbers(row: Row) -> str:
    text = f"{_mb(row.out_bytes or 0)} ssim {row.ssim:.4f} colour {row.ssim_colour:.4f}"
    if row.tile_min is not None:
        text += f" tile {row.tile_min:.3f}"
    if row.vector_rasterized:
        text += f" rasterized {row.vector_rasterized} vector pages"
    return text


def _mode_text(row: Row, *, default: bool) -> str:
    name = row.tool + ("*" if default else "")
    if row.valid:
        text = f"{name} {_numbers(row)}"
        if row.passed_through:
            text += " passed through"
        return f"{text} {row.note}" if row.note else text
    if row.status in {"refused", "error"}:
        return f"{name} {row.status}: {row.reason} (not a candidate)"
    return f"{name} invalid output: {row.reason} (not a candidate)"


_RELATION_TEXT = {
    "ahead": "ahead by {by}",
    "level": "level with {by}",
    "undercut": "undercut, smallest match {by} (competitor is lower in quality)",
    "trade": "trade",
}


def _competitor_text(row: Row, match: Match) -> str:
    if row.status == "not_run":
        return f"{row.tool} not run: {row.reason} (not counted)"
    if row.status != "ok":
        return f"{row.tool} failed: {row.reason} (not counted)"
    if not row.valid:
        return f"{row.tool} invalid output: {row.reason} (not counted)"
    if match.relation == "behind":
        how = (
            f"behind, smallest match {match.matched_by}"
            if match.matched_by is not None
            else "behind, no hankpdf mode reaches its quality"
        )
    else:
        how = _RELATION_TEXT[match.relation].format(by=match.matched_by)
    return f"{row.tool} {_numbers(row)}: {how}"


@dataclass
class Verdict:
    """The head-to-head result for one file."""

    verdict: str  # one of VERDICTS
    cls: str
    detail: str
    matches: list[Match] = field(default_factory=list)
    dominated_by: list[str] = field(default_factory=list)
    # True when the verdict is AHEAD or LEVEL and a pass-through mode
    # matched every ahead and level relation of the file.
    by_pass_through: bool = False


def judge(
    cls: str,
    modes: Sequence[Row],
    competitors: Sequence[Row],
    *,
    default_tool: str,
    hankpdf_error: str | None = None,
    certified: bool = False,
) -> Verdict:
    """Apply the matched-quality rule to one file.

    ``modes`` holds one row per hankpdf mode. ``default_tool`` names the row
    of the mode of the run. ``hankpdf_error`` is the error of the default
    mode, when it errored.
    """
    if hankpdf_error is not None:
        matches = [Match(c.tool, "not_counted") for c in competitors]
    else:
        matches = [relate(c, modes, default_tool=default_tool) for c in competitors]
    default = next((m for m in modes if m.tool == default_tool), None)
    dominated = (
        [c.tool for c in competitors if dominates(c, default)]
        if default is not None and hankpdf_error is None
        else []
    )
    relations = {m.relation for m in matches}
    if hankpdf_error is not None or "behind" in relations:
        word = "BEHIND"
    elif "undercut" in relations:
        # An undercut file is never AHEAD: a timid output must not read as a win.
        word = "UNDERCUT"
    elif "ahead" in relations:
        word = "AHEAD"
    elif "level" in relations:
        word = "LEVEL"
    else:
        word = "TRADE"
    parts: list[str] = []
    if hankpdf_error is not None:
        parts.append(f"{default_tool}* error: {hankpdf_error}")
    ordered = sorted(modes, key=lambda m: m.tool != default_tool)
    parts.extend(
        _mode_text(m, default=m.tool == default_tool)
        for m in ordered
        if hankpdf_error is None or m.tool != default_tool
    )
    parts.extend(_competitor_text(c, m) for c, m in zip(competitors, matches, strict=True))
    if hankpdf_error is None and all(m.relation == "not_counted" for m in matches):
        parts.append("no valid competitor output")
    if certified:
        parts.append("certified: invalidation allowed")
    if default is None or not default.valid or hankpdf_error is not None:
        parts.append("default dominated by: n/a (no valid default output)")
    else:
        parts.append("default dominated by: " + (",".join(dominated) or "none"))
    by_pass_through = word in {"AHEAD", "LEVEL"} and _all_by_pass_through(matches, modes)
    marker = ["by pass-through"] if by_pass_through else []
    detail = "; ".join([*parts, *marker])
    return Verdict(
        verdict=word,
        cls=cls,
        detail=detail,
        matches=matches,
        dominated_by=dominated,
        by_pass_through=by_pass_through,
    )


def _all_by_pass_through(matches: Sequence[Match], modes: Sequence[Row]) -> bool:
    """True when a pass-through mode matched every ``ahead`` and ``level`` relation."""
    passed = {m.tool for m in modes if m.passed_through}
    wins = [m for m in matches if m.relation in {"ahead", "level"}]
    return bool(wins) and all(m.matched_by in passed for m in wins)


def _verdict_counts(verdicts: Sequence[Verdict]) -> dict[str, int]:
    counts = Counter(v.verdict for v in verdicts)
    return {w: counts.get(w, 0) for w in VERDICTS}


def _pass_through_counts(verdicts: Sequence[Verdict]) -> dict[str, int]:
    counts = Counter(v.verdict for v in verdicts if v.by_pass_through)
    return {w: counts.get(w, 0) for w in ("AHEAD", "LEVEL")}


def _verdict_line(prefix: str, verdicts: Sequence[Verdict]) -> str:
    c = _verdict_counts(verdicts)
    p = _pass_through_counts(verdicts)

    def _by(word: str) -> str:
        return f" ({p[word]} by pass-through)" if p[word] else ""

    return (
        f"{prefix}: hankpdf AHEAD on {c['AHEAD']}{_by('AHEAD')}, "
        f"LEVEL on {c['LEVEL']}{_by('LEVEL')}, "
        f"BEHIND on {c['BEHIND']}, UNDERCUT on {c['UNDERCUT']}, TRADE on {c['TRADE']} "
        f"of {len(verdicts)} files"
    )


def _tool_counts(verdicts: Sequence[Verdict]) -> dict[str, dict[str, int]]:
    out: dict[str, Counter[str]] = {}
    for v in verdicts:
        for m in v.matches:
            out.setdefault(m.tool, Counter())[m.relation] += 1
    return {tool: {r: c.get(r, 0) for r in RELATIONS} for tool, c in out.items()}


def summary_lines(verdicts: Sequence[Verdict]) -> list[str]:
    """Return the summary lines: all files, one line per class, one per competitor."""
    lines = [_verdict_line("HEAD2HEAD matched quality", verdicts)]
    extra = sorted({v.cls for v in verdicts} - set(CLASSES))
    lines.extend(
        _verdict_line(
            f"HEAD2HEAD matched quality, class {cls}", [v for v in verdicts if v.cls == cls]
        )
        for cls in (*CLASSES, *extra)
    )
    for tool, c in _tool_counts(verdicts).items():
        n = sum(c.values())
        lines.append(
            f"HEAD2HEAD matched quality vs {tool}: ahead {c['ahead']}, level {c['level']}, "
            f"behind {c['behind']}, undercut {c['undercut']}, trade {c['trade']}, "
            f"not counted {c['not_counted']} "
            f"of {n} files"
        )
    return lines


def h2h_set_metrics(records: Sequence[dict[str, Any]]) -> dict[str, int]:
    """Return the file counts of one set for ``--assert``: ``h2h_ahead`` and so on."""
    counts = Counter(r["verdict"] for r in records)
    out: dict[str, int] = {}
    for w in VERDICTS:
        out[f"h2h_{w.lower()}"] = counts.get(w, 0)
        if w == "AHEAD":
            out["h2h_ahead_worked"] = sum(
                1 for r in records if r["verdict"] == "AHEAD" and not r.get("by_pass_through")
            )
    out["h2h_dominated"] = sum(1 for r in records if r.get("dominated_by"))
    return out


# --------------------------------------------------------------------------
# Orchestration
# --------------------------------------------------------------------------


def _quality_workers(pages: Sequence[dict[str, Any]], max_workers: int) -> int:
    """Choose parallelism from the actual render dimensions of the scored pages."""
    sizes = [page["quality"].get("render_px") for page in pages if "quality" in page]
    if not all(sizes):
        return 1
    largest = max((width * height for width, height in sizes), default=0)
    if largest <= 0:
        return 1
    return max(
        1, min(QUALITY_WORKERS, max_workers or QUALITY_WORKERS, _CONCURRENT_SCORE_PIXELS // largest)
    )


def _quality_pool(n_jobs: int) -> ProcessPoolExecutor:
    # A spawned worker imports this module by name. It inherits sys.path.
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    return ProcessPoolExecutor(
        max_workers=n_jobs,
        mp_context=multiprocessing.get_context("spawn"),
    )


@dataclass
class ModeRun:
    """One hankpdf mode on one input, compressed by the harness itself."""

    tool: str
    mode: str
    status: str  # ok, passed_through, refused, error
    out_bytes: int | None = None
    wall_s: float | None = None
    reason: str | None = None
    out_path: Path | None = None


def _mode_tool(mode: str) -> str:
    return f"hankpdf-{mode}"


def _mode_row(run: ModeRun, q: OutputQuality | None, input_bytes: int) -> Row:
    """Return the rule row of a mode output.

    The row is a pass-through when the engine reported ``passed_through``
    and the output has the size of the input (``input_bytes``).
    """
    if run.status not in {"ok", "passed_through"}:
        status = run.status if run.status in {"refused", "error"} else "error"
        return Row(tool=run.tool, status=status, out_bytes=run.out_bytes, reason=run.reason)
    return Row(
        tool=run.tool,
        status="ok",
        out_bytes=run.out_bytes,
        ssim=q.ssim if q else None,
        ssim_colour=q.ssim_colour if q else None,
        tile_min=q.tile_min if q else None,
        tile_min_colour=q.tile_min_colour if q else None,
        reason=(q.error if q else "not measured"),
        vector_rasterized=q.vector_pages_rasterized if q else None,
        passed_through=run.status == "passed_through" and run.out_bytes == input_bytes,
        note=(
            "reported passed through, size differs from the input"
            if run.status == "passed_through" and run.out_bytes != input_bytes
            else None
        ),
    )


def _quality_json(q: OutputQuality | None) -> dict[str, Any]:
    return {
        "ssim": q.ssim if q else None,
        "ssim_colour": q.ssim_colour if q else None,
        "tile_min": q.tile_min if q else None,
        "tile_min_colour": q.tile_min_colour if q else None,
        "page_ssims": q.page_ssims if q else [],
        "quality_error": q.error if q else None,
        "vector_pages_rasterized": q.vector_pages_rasterized if q else None,
    }


@dataclass
class HeadToHead:
    """Run the competitors and the hankpdf modes for a bench run. Collect the verdicts."""

    names: Sequence[str]
    overrides: dict[str, Any]
    sample_pages: int
    ssim_pages: int | None
    timeout: float = DEFAULT_TIMEOUT_SECONDS
    cache_dir: Path = COMPETITOR_CACHE_DIR
    tools: list[Tool] = field(default_factory=list)
    resolved: dict[str, Resolved] = field(default_factory=dict)
    verdicts: list[Verdict] = field(default_factory=list)
    # The compress function for the other hankpdf modes. None means
    # bench_corpus.compress, the function that compresses the default mode.
    compress_fn: Callable[..., Any] | None = None

    def __post_init__(self) -> None:
        if not self.tools:
            self.tools = [make_tool(n, self.overrides) for n in self.names]

    def start(self) -> None:
        """Probe every tool once and print one COMPETITOR line per tool."""
        for tool in self.tools:
            res = tool.resolve()
            self.resolved[tool.name] = res
            if res.available:
                shown = display_argv(tool.argv(res, Path(IN_TOKEN), Path(OUT_TOKEN)))
                print(f"COMPETITOR {tool.name} {res.version}: {' '.join(shown)}", flush=True)
            else:
                print(f"COMPETITOR {tool.name} not run: {res.reason}", flush=True)

    def describe(self) -> list[dict[str, Any]]:
        """Return the competitor table for the output JSON."""
        out = []
        for tool in self.tools:
            res = self.resolved.get(tool.name, Resolved(reason="not probed"))
            out.append(
                {
                    "name": tool.name,
                    "version": res.version,
                    "not_run_reason": None if res.available else res.reason,
                    "argv": (
                        display_argv(tool.argv(res, Path(IN_TOKEN), Path(OUT_TOKEN)))
                        if res.available
                        else None
                    ),
                }
            )
        return out

    def _input_for(self, bench: ModuleType, path: Path) -> tuple[bytes, list[int]]:
        """Rebuild the exact input and quality pages that ``run_file`` used."""
        data = path.read_bytes()
        import pikepdf  # noqa: PLC0415

        with pikepdf.open(io.BytesIO(data)) as pdf:
            n_pages = len(pdf.pages)
        if self.sample_pages > 0:
            measured = bench.even_indices(n_pages, self.sample_pages)
            return bench.slice_pdf(data, measured), list(range(len(measured)))
        return data, bench.even_indices(n_pages, self.ssim_pages or 0)

    def _file_tools(self, *, certified: bool) -> list[Tool]:
        """Apply the manifest's certified-copy policy to the tools that require opt-in."""
        if not certified:
            return list(self.tools)
        configured: list[Tool] = []
        for tool in self.tools:
            variant = tool
            if isinstance(tool, HankpdfMainTool):
                variant = dataclasses.replace(
                    tool, overrides={**tool.overrides, "allow_certified_invalidation": True}
                )
            elif isinstance(tool, BinaryTool) and tool.name == "ocrmypdf":
                variant = dataclasses.replace(
                    tool, template=("--invalidate-digital-signatures", *tool.template)
                )
            configured.append(variant)
        return configured

    def run_set(
        self,
        set_id: str,
        set_class: str,
        paths: Sequence[Path],
        files: Sequence[Any],
        *,
        options: Any = None,
        certified: bool = False,
    ) -> list[dict[str, Any]]:
        """Run every competitor and the other hankpdf modes on every file of one set.

        ``options`` is the ``CompressOptions`` object that compressed the
        default mode of the set (None: the run overrides on the defaults).
        Print one line per file.
        """
        bench = _load_bench()
        if options is None:
            options = bench.build_options(self.overrides)
            if certified:
                options = dataclasses.replace(options, allow_certified_invalidation=True)
        records = []
        for path, result in zip(paths, files, strict=True):
            label = set_id if len(paths) == 1 else f"{set_id}/{result.label}"
            records.append(
                self._run_file(bench, label, set_class, path, result, options, certified=certified)
            )
        return records

    @staticmethod
    def set_metrics(records: Sequence[dict[str, Any]]) -> dict[str, int]:
        """Return the head-to-head file counts of one set (see :func:`h2h_set_metrics`)."""
        return h2h_set_metrics(records)

    def _run_modes(
        self, bench: ModuleType, in_pdf: bytes, options: Any, tmp_dir: Path
    ) -> list[ModeRun]:
        """Compress ``in_pdf`` in each hankpdf mode other than the default mode.

        The call is the one ``bench_corpus.run_file`` makes, in this process,
        with the same options object and only ``mode`` replaced.
        """
        compress_fn = self.compress_fn or bench.compress
        runs = []
        for mode in HANKPDF_MODES:
            if mode == options.mode:
                continue
            tool = _mode_tool(mode)
            mode_options = dataclasses.replace(options, mode=mode)
            t0 = time.perf_counter()
            try:
                out, report = compress_fn(in_pdf, options=mode_options)
            except bench.CompressError as e:
                runs.append(
                    ModeRun(tool, mode, "refused", reason=type(e).__name__, wall_s=_since(t0))
                )
                continue
            except Exception as e:
                runs.append(
                    ModeRun(tool, mode, "error", reason=type(e).__name__, wall_s=_since(t0))
                )
                continue
            wall = _since(t0)
            if report.status == "passed_through":
                out = in_pdf
            elif report.status != "ok":
                runs.append(
                    ModeRun(tool, mode, "error", reason=f"status {report.status}", wall_s=wall)
                )
                continue
            out_path = tmp_dir / f"{mode}.pdf"
            out_path.write_bytes(out)
            runs.append(
                ModeRun(tool, mode, report.status, len(out), wall_s=wall, out_path=out_path)
            )
            del out
        return runs

    def _run_file(
        self,
        bench: ModuleType,
        label: str,
        cls: str,
        path: Path,
        result: Any,
        options: Any,
        *,
        certified: bool,
    ) -> dict[str, Any]:
        default_tool = _mode_tool(options.mode)
        tools = self._file_tools(certified=certified)
        if result.status == "error":
            reason = "hankpdf errored on the default mode"
            verdict = judge(
                cls,
                [Row(tool=default_tool, status="error", reason=result.error_type)],
                [Row(tool=t.name, status="not_run", reason=reason) for t in tools],
                default_tool=default_tool,
                hankpdf_error=result.error_type,
                certified=certified,
            )
            self.verdicts.append(verdict)
            print(f"HEAD2HEAD {label} {verdict.verdict} ({verdict.detail})", flush=True)
            return {
                "label": label,
                "class": cls,
                "certified": certified,
                "default_mode": options.mode,
                "verdict": verdict.verdict,
                "detail": verdict.detail,
                "dominated_by": [],
                "by_pass_through": False,
                "hankpdf": None,
                "hankpdf_modes": [],
                "competitors": [],
            }
        in_pdf, positions = self._input_for(bench, path)
        input_sha = hashlib.sha256(in_pdf).hexdigest()
        default_quality = bench.quality_summary(
            [p["quality"] for p in result.pages if "quality" in p]
        )
        default_reason = result.refusal
        if default_reason is None and result.status not in {"ok", "passed_through"}:
            default_reason = f"status {result.status}"
        default_run = ModeRun(
            default_tool,
            options.mode,
            result.status,
            result.out_bytes,
            wall_s=result.wall_s,
            reason=default_reason,
        )
        default_q = OutputQuality(
            ssim=default_quality["ssim"],
            ssim_colour=default_quality["ssim_colour"],
            tile_min=default_quality["tile_min"],
            tile_min_colour=default_quality["tile_min_colour"],
            page_ssims=[p["quality"]["ssim"] for p in result.pages if "quality" in p],
            error=None if default_quality["ssim"] is not None else "no quality pages",
            vector_pages_rasterized=sum(
                1
                for p in result.pages
                if "quality" in p and p.get("in_vector_marks") and not p.get("out_vector_marks")
            ),
        )

        # Each tool gets its own time interval and worker budget.
        runs = [
            run_tool(
                tool,
                self.resolved[tool.name],
                in_pdf,
                input_sha,
                cache_dir=self.cache_dir,
                timeout=self.timeout,
            )
            for tool in tools
        ]
        with tempfile.TemporaryDirectory(prefix="hpdf-modes-") as tmp:
            mode_runs = self._run_modes(bench, in_pdf, options, Path(tmp))
            out_paths = [r.out_path if r.status == "ok" else None for r in runs]
            out_paths += [r.out_path for r in mode_runs]
            qualities = self._measure(
                in_pdf, out_paths, positions, _quality_workers(result.pages, options.max_workers)
            )
        comp_q = qualities[: len(runs)]
        mode_q = qualities[len(runs) :]

        mode_rows = [_mode_row(default_run, default_q, len(in_pdf))]
        mode_rows += [_mode_row(r, q, len(in_pdf)) for r, q in zip(mode_runs, mode_q, strict=True)]
        comp_rows = []
        for run, q in zip(runs, comp_q, strict=True):
            comp_rows.append(
                Row(
                    tool=run.tool,
                    status=run.status,
                    out_bytes=run.out_bytes,
                    ssim=q.ssim if q else None,
                    ssim_colour=q.ssim_colour if q else None,
                    tile_min=q.tile_min if q else None,
                    tile_min_colour=q.tile_min_colour if q else None,
                    reason=run.reason if run.status != "ok" else (q.error if q else None),
                    vector_rasterized=q.vector_pages_rasterized if q else None,
                )
            )
        verdict = judge(cls, mode_rows, comp_rows, default_tool=default_tool, certified=certified)
        self.verdicts.append(verdict)
        print(f"HEAD2HEAD {label} {verdict.verdict} ({verdict.detail})", flush=True)

        modes_json = []
        for mode_run, q, row in zip(
            [default_run, *mode_runs], [default_q, *mode_q], mode_rows, strict=True
        ):
            failed = mode_run.status not in {"ok", "passed_through"}
            modes_json.append(
                {
                    "tool": mode_run.tool,
                    "mode": mode_run.mode,
                    "default": mode_run.tool == default_tool,
                    "status": mode_run.status,
                    "candidate": row.valid,
                    "reason": mode_run.reason if failed else None,
                    "out_bytes": mode_run.out_bytes,
                    "wall_s": mode_run.wall_s,
                    **_quality_json(q),
                }
            )
        comp_json = []
        for run, q, match in zip(runs, comp_q, verdict.matches, strict=True):
            comp_json.append(
                {
                    **dataclasses.asdict(run),
                    "out_path": None,
                    **_quality_json(q),
                    "text_chars_in": q.text_chars_in if q else None,
                    "text_chars_out": q.text_chars_out if q else None,
                    "text_pages_added": q.text_pages_added if q else None,
                    "relation": match.relation,
                    "matched_by": match.matched_by,
                }
            )
        return {
            "label": label,
            "class": cls,
            "input_sha256": input_sha,
            "certified": certified,
            "default_mode": options.mode,
            "verdict": verdict.verdict,
            "dominated_by": verdict.dominated_by,
            "by_pass_through": verdict.by_pass_through,
            "detail": verdict.detail,
            "hankpdf": {
                "out_bytes": result.out_bytes,
                "status": result.status,
                **default_quality,
            },
            "hankpdf_modes": modes_json,
            "competitors": comp_json,
        }

    def _measure(
        self,
        in_pdf: bytes,
        out_paths: Sequence[Path | None],
        positions: Sequence[int],
        workers: int,
    ) -> list[OutputQuality | None]:
        """Score each distinct output once; free all scorers before the next file."""
        out: list[OutputQuality | None] = [None] * len(out_paths)
        jobs: dict[bytes, list[int]] = {}
        for i, path in enumerate(out_paths):
            if path is None:
                continue
            try:
                with path.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").digest()
            except OSError as e:
                out[i] = OutputQuality(
                    ssim=None, error=f"quality worker failed: {type(e).__name__}"
                )
                continue
            jobs.setdefault(digest, []).append(i)
        if not jobs:
            return out
        with tempfile.TemporaryDirectory(prefix="hpdf-h2h-") as tmp:
            in_path = Path(tmp) / "input.pdf"
            in_path.write_bytes(in_pdf)
            with _quality_pool(min(workers, len(jobs))) as pool:
                futures = {
                    pool.submit(
                        measure_output, str(in_path), str(out_paths[group[0]]), list(positions)
                    ): group
                    for group in jobs.values()
                }
                for fut, group in futures.items():
                    try:
                        quality = fut.result()
                    except Exception as e:
                        quality = OutputQuality(
                            ssim=None, error=f"quality worker failed: {type(e).__name__}"
                        )
                    for i in group:
                        out[i] = quality
        return out

    def finish(self) -> dict[str, Any]:
        """Print the summary lines. Return the summary block for the output JSON."""
        for line in summary_lines(self.verdicts):
            print(line, flush=True)
        by_class = {
            cls: _verdict_counts([v for v in self.verdicts if v.cls == cls])
            for cls in sorted({*CLASSES, *(v.cls for v in self.verdicts)})
        }
        return {
            "competitors": self.describe(),
            "rule": "matched-quality",
            "ssim_noise": SSIM_NOISE,
            "size_noise": SIZE_NOISE,
            "modes": list(HANKPDF_MODES),
            "files": len(self.verdicts),
            "verdicts": _verdict_counts(self.verdicts),
            "by_class": by_class,
            "by_tool": _tool_counts(self.verdicts),
            "dominated_files": sum(1 for v in self.verdicts if v.dominated_by),
            "by_pass_through": _pass_through_counts(self.verdicts),
        }


def _since(t0: float) -> float:
    return time.perf_counter() - t0
