"""HankPDF — aggressive, safety-first PDF compressor for scanned documents.

Public API surface:

    from hankpdf import compress, triage, CompressOptions, CompressReport

Engine implementation lives in submodules; this module re-exports the stable
contract. See docs/SPEC.md §1 for the full specification.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import io
import os
import re as _re
import signal
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable, Sequence
from concurrent.futures import (
    ProcessPoolExecutor,
    ThreadPoolExecutor,
)
from concurrent.futures import wait as futures_wait
from concurrent.futures.process import BrokenProcessPool
from enum import Enum
from functools import partial
from typing import IO, TYPE_CHECKING, Any, Final, Literal

import pikepdf
import psutil

# Import for side effect: installs PIL.Image.MAX_IMAGE_PIXELS per SECURITY.md
# and docs/THREAT_MODEL.md. Must run before any other module that opens images
# via Pillow, so keep this import early in __init__.
from hankpdf import _pillow_hardening as _pillow_hardening
from hankpdf._binaries import find_binary as _find_binary
from hankpdf._limits import MAX_PAGE_AXIS_PT
from hankpdf._scratch import remove_marked_dir as _remove_marked_dir
from hankpdf._version import __engine_version__, __version__
from hankpdf.engine._save import save_pdf
from hankpdf.engine.assembly import RecomposedPage, assemble_output
from hankpdf.engine.geometry import page_user_unit, scan_page_geometry
from hankpdf.engine.render_plan import (
    RenderPlan,
    has_form_fields,
    plan_page_render,
    resolution_scale,
)
from hankpdf.engine.sanitize import annotation_subtypes
from hankpdf.engine.subset_resources import Prover
from hankpdf.exceptions import (
    CertifiedSignatureError,
    CompressError,
    ContentDriftError,
    CorruptPDFError,
    DecompressionBombError,
    EncryptedPDFError,
    EnvironmentError,  # noqa: A004 — part of our public error hierarchy
    HostResourceError,
    MaliciousPDFError,
    MemoryCapExceededError,
    OcrTimeoutError,
    OptionConflictError,
    OversizeError,
    PerPageTimeoutError,
    SignedPDFError,
    TotalTimeoutError,
)
from hankpdf.types import (
    BuildInfo,
    ChromaSubsampling,
    CompressOptions,
    CompressReport,
    ProgressEvent,
    TriageReport,
    VerifierResult,
)
from hankpdf.utils.text import format_page_list_short

if TYPE_CHECKING:
    from hankpdf.engine.ocr import WordBox


__all__ = [
    "BuildInfo",
    "CertifiedSignatureError",
    "CompressError",
    "CompressOptions",
    "CompressReport",
    "ContentDriftError",
    "CorruptPDFError",
    "DecompressionBombError",
    "EncryptedPDFError",
    "EnvironmentError",
    "HostResourceError",
    "MaliciousPDFError",
    "MemoryCapExceededError",
    "OcrTimeoutError",
    "OptionConflictError",
    "OversizeError",
    "PerPageTimeoutError",
    "PolicyDecision",
    "ProgressEvent",
    "SignedPDFError",
    "TotalTimeoutError",
    "TriageReport",
    "VerifierResult",
    "__version__",
    "_enforce_input_policy",
    "_init_worker",
    "check_abort",
    "compress",
    "compress_stream",
    "triage",
]


class PolicyDecision(Enum):
    """Outcome of :func:`_enforce_input_policy`.

    ``PROCEED`` — every safety gate passed; caller runs the full pipeline.
    ``PASSTHROUGH_PRESERVE_SIGNATURE`` — input is signed and the user opted
    into ``preserve_signatures``; caller must skip the pipeline and return
    the input bytes verbatim with ``signature_state='passthrough-preserved'``
    so the signature stays valid.

    All other policy violations still raise from the
    :class:`CompressError` hierarchy as before — only the signed-PDF
    passthrough branch needed a non-exceptional return.
    """

    PROCEED = "proceed"
    PASSTHROUGH_PRESERVE_SIGNATURE = "passthrough-preserve-signature"


_CHROMA_TO_PIL: dict[str, int] = {"4:4:4": 0, "4:2:2": 1, "4:2:0": 2}

# Per-page ratio above which the tile-SSIM gate tightens to the safe floor.
# Chosen at 200x because TEXT_ONLY hits 100-500x legitimately via JBIG2 on
# dense text; anything above that on MIXED or PHOTO_ONLY is suspicious.
_ANOMALY_RATIO_THRESHOLD = 200.0

# When the verifier fails, list failing pages inline in the error message only
# if the count is at or below this; otherwise summarize.
_FAILING_PAGES_INLINE_LIMIT = 10

# Every page job runs in a worker process, whatever the page count
# (docs/THREAT_MODEL.md section 1): the worker memory cap, the RSS watchdog
# and a timeout that stops the work apply only there. A run with fewer
# selected pages than this variable says runs in the calling process
# instead: the documented opt-out for a caller who trusts the input and
# wants the pool start-up time back. Default 0 (never). tests/conftest.py
# sets it to 4 for the suite, so tests that patch engine functions in the
# parent keep working on small documents.
_INLINE_BELOW_PAGES_ENV: Final = "HANKPDF_INLINE_BELOW_PAGES"

# Test-only: a hook that the worker initializer installs, only when the
# parent has this variable set at pool start. It makes each page job of the
# worker slow, so that tests can prove that a timeout stops the work and
# that a killed caller leaves no worker. See _install_page_hook.
_TEST_PAGE_HOOK_ENV: Final = "HANKPDF_TEST_PAGE_HOOK"

# The errors that mean "this host cannot start the process pool or its
# first worker" (a sandbox with no semaphores, no fork, no /dev/shm). The
# run then takes the in-process path with a warning. A daemon process (a
# prefork task worker, a multiprocessing.Pool worker) cannot have children:
# multiprocessing says so with an AssertionError of this text.
_POOL_START_ERRORS: Final[tuple[type[BaseException], ...]] = (
    OSError,
    NotImplementedError,
    ImportError,
)
_DAEMON_CHILDREN_MESSAGE: Final = "daemonic processes are not allowed to have children"

# Reserved cores left for the user's other work when auto-sizing the pool.
# Drop to 1 so we use N-1 of N cores: still headroom for the OS + user's
# other processes, but one more worker than before. Matters most on small
# core counts where cpu_count-2 was leaving too much idle.
_AUTO_WORKER_RESERVE = 1

# options.max_workers values: 0 = auto, 1 = one worker process, N >= this =
# at most N worker processes.
_MIN_EXPLICIT_WORKER_COUNT = 2

# Per-page worker memory cap constants (Task 8).
# Hard ceiling — even legit huge scans don't justify >16 GB per worker
# (rasterized bombs are already bounded by Pillow MAX_IMAGE_PIXELS).
_HARD_CEILING_BYTES = 16 * 1024**3
# Floor — small inputs still get a generous cap for legitimate raster work.
_FLOOR_BYTES = 8 * 1024**3
# Per-page raster inflation factor over input bytes (300 DPI rasterization).
_INFLATION_FACTOR = 16
# Minimum useful per-worker cap. Below this even a small page cannot render.
_MIN_WORKER_CAP_BYTES = 256 * 1024**2
# Share of the host's available RAM that all workers together may use.
_AGGREGATE_BUDGET_FRACTION = 0.7
# Per-page memory need model: base + factor x (width_px x height_px x 3).
# December 2026 calibration on 4.2, 8.4, 20.2 and 36.0 Mpx detailed pages:
# peak RSS 454, 898, 1760 and 2912 MiB (rounded up). The ink split and
# the native allocator's reusable buffers are part of the page's cost.
# At 300 DPI US Letter, the 100-page run reached its peak by page 20.
_PAGE_NEED_BASE_BYTES = 200 * 1024**2
_PAGE_NEED_RASTER_FACTOR = 32
# Worker death exit codes that signal kernel-level memory-cap kill.
_KERNEL_CAP_KILL_EXITCODES_UNIX = {-9, 137}  # SIGKILL or 128+9
_STATUS_QUOTA_EXCEEDED = 0xC0000044  # Windows: Job Object kill exit code

# Module-global so worker code can reach it without threading through
# every dataclass. Set ONCE per worker via _init_worker.
_WORKER_ABORT_EVENT: Any = None
# Worker-local boot warnings (e.g., W-CAPS-UNAVAILABLE, W-CAPS-FAILED).
# Drained into the first _PageResult.per_page_warnings tuple emitted by
# this worker so the parent's CompressReport.warnings surfaces them.
_WORKER_BOOT_WARNINGS: list[str] = []
_WORKER_BOOT_WARNINGS_DRAINED: bool = False
# Test-only page hook of this worker (see _install_page_hook). None in every
# process where _init_worker did not get a hook: the default.
_WORKER_PAGE_HOOK: Callable[[Any], None] | None = None


_CORRELATION_ID_RE = _re.compile(r"\A[A-Za-z0-9._:-]{1,64}\Z")


#: Options that ask for an output this build cannot make, with the reason.
#: compress() stops on them instead of writing an output that does not keep
#: the promise. The CLI checks the same table before it reads the input.
_NOT_BUILT_REASONS: Final[tuple[tuple[str, str], ...]] = (
    (
        "legal_codec_profile",
        "legal_codec_profile (the CCITT G4 archival profile, CLI --legal-mode) is not built",
    ),
    (
        "target_pdf_a",
        "target_pdf_a (PDF/A-2u output, CLI --target-pdfa) is not built: the output "
        "would not be PDF/A",
    ),
)


def _raise_if_not_built(options: CompressOptions) -> None:
    """Raise NotImplementedError when ``options`` sets an option that is not built.

    One message names every such option, so the CLI can print one line.
    """
    reasons = [reason for name, reason in _NOT_BUILT_REASONS if getattr(options, name)]
    if reasons:
        msg = "; ".join(reasons) + ". The run stops. Remove the option to compress."
        raise NotImplementedError(msg)


def _validate_timeouts(options: CompressOptions) -> None:
    """Refuse a timeout that would not bound the run (ValueError, as for any bad option).

    ``per_page_timeout_seconds`` must be a finite number above 0: 0 would
    mean "no timeout" to the OCR call and an instant timeout to the page
    wait. ``total_timeout_seconds`` must be a finite number of 0 or more;
    0 keeps its documented meaning, no total limit (docs/SPEC.md section
    1.1, _check_total_timeout). Then each page wait is still bounded by the
    per-page timeout. The CLI refuses 0 for both flags at parse time.
    """
    import math

    def _number(name: str) -> float:
        value = getattr(options, name)
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
        ):
            msg = f"{name} must be a finite number of seconds (got {value!r})"
            raise ValueError(msg)
        return float(value)

    if _number("per_page_timeout_seconds") <= 0:
        msg = f"per_page_timeout_seconds must be above 0 (got {options.per_page_timeout_seconds!r})"
        raise ValueError(msg)
    if _number("total_timeout_seconds") < 0:
        msg = (
            "total_timeout_seconds must be 0 (no total limit) or above "
            f"(got {options.total_timeout_seconds!r})"
        )
        raise ValueError(msg)


def _validate_correlation_id(cid: str | None) -> None:
    if cid is None:
        return
    if not _CORRELATION_ID_RE.match(cid):
        msg = f"correlation_id must match [A-Za-z0-9._:-]{{1,64}} (got {cid!r})"
        raise ValueError(msg)


def _resolve_worker_count(options: CompressOptions, n_pages: int) -> int:
    """Return the number of worker processes for this run (1 or more)."""
    if options.max_workers == 1:
        return 1
    if options.max_workers >= _MIN_EXPLICIT_WORKER_COUNT:
        # Share the memory budget only among workers the CPUs can run.
        return min(options.max_workers, n_pages, os.cpu_count() or options.max_workers)
    auto = max(1, (os.cpu_count() or 4) - _AUTO_WORKER_RESERVE)
    return min(auto, n_pages)


def _write_stderr(line: str) -> bool:
    """Write one line to stderr; return False when the write failed. Never raise.

    A log line must never stop the work that comes after it: the caller's
    ``sys.stderr`` can be None, closed, or a pipe whose reader is gone.
    Every stderr line of the pool machinery (the watchdog, the worker
    start, the orphan guard, the end of a pool) goes through this helper,
    and each of them does its work first and writes after.
    """
    try:
        stream = sys.stderr
        if stream is None:
            return False
        stream.write(line if line.endswith("\n") else line + "\n")
        stream.flush()
    except Exception:
        return False
    return True


def _pin_blas_threads() -> None:
    """Pin OMP/BLAS to single-thread per process.

    Pins each worker (and the parent, for consistency) to single-threaded
    native libraries so N workers use exactly N cores, not N * cpu_count cores.

    Without this, Tesseract's OpenMP (and numpy BLAS + OpenCV) each try to
    use every core for themselves. Running multiple Tesseract subprocesses
    in parallel workers then creates N*cpu_count threads competing for
    cpu_count cores — context-switch thrash can fully eat the parallel
    speedup (sometimes making parallel slower than serial on the same box).

    Safe to call from both parent and worker — env-vars only, no caps.
    Idempotent.
    """
    os.environ["OMP_NUM_THREADS"] = "1"
    os.environ["OPENBLAS_NUM_THREADS"] = "1"
    os.environ["MKL_NUM_THREADS"] = "1"
    os.environ["VECLIB_MAXIMUM_THREADS"] = "1"
    os.environ["NUMEXPR_NUM_THREADS"] = "1"


def _init_worker(
    mem_cap: int,
    abort_event: Any,
    page_hook: str = "",
    parent: tuple[int, float] | None = None,
    run_dir: str | None = None,
    page_board: Any = None,
) -> None:
    """ProcessPoolExecutor initializer (worker-only).

    Pins OMP/BLAS threads, applies per-worker memory cap, and stashes
    the shared cooperative-abort event on a module-global the worker
    code path checks at safe-write boundaries.

    ``mem_cap`` is bytes; ``0`` disables the cap (test escape hatch).
    ``abort_event`` is the shared mp.Event — created from the same
    mp_context as the executor by the parent — that all workers see;
    when the parent's RSS watchdog fires, it sets this event and ALL
    in-flight workers cooperatively drain and exit.
    ``page_hook`` is the test-only hook spec (``_TEST_PAGE_HOOK_ENV``);
    empty, the default, installs nothing.
    ``parent`` is (pid, creation time) of the process that runs
    compress(): the orphan guard ends this worker when that process is
    gone (the worker's own parent is the forkserver, not the caller).
    ``run_dir`` is the temporary directory of the run: every temporary
    file of this worker (the jbig2, mozjpeg and tesseract scratch
    directories) goes there, and the parent removes it when
    the pool ends, also after a kill.
    """
    global _WORKER_ABORT_EVENT
    _WORKER_ABORT_EVENT = abort_event
    # First: every program that this worker starts is then a member of its
    # session for its whole life, so the end of the pool can find it, also
    # when it starts late or this worker is killed (hankpdf._child).
    from hankpdf._child import lead_own_session

    if not lead_own_session() and sys.platform != "win32":
        _WORKER_BOOT_WARNINGS.append(_WORKER_SESSION_FAILED_CODE)
    _pin_blas_threads()
    if run_dir is not None:
        tempfile.tempdir = run_dir
    # Before the memory cap: under RLIMIT_AS a new thread can fail to get
    # its stack.
    _claim_page_slot(page_board)
    if parent is not None:
        _start_orphan_guard(parent, run_dir)
    if page_hook:
        _install_page_hook(page_hook)

    if mem_cap > 0:
        # Local import keeps the parent process from paying the
        # platform_caps import cost when no cap is requested.
        from hankpdf.cli.warning_codes import emit as _emit_warning
        from hankpdf.sandbox import (
            CapsUnavailableError,
            apply_self_memory_cap,
        )

        try:
            apply_self_memory_cap(mem_cap)
        except CapsUnavailableError as e:
            _WORKER_BOOT_WARNINGS.append("W-CAPS-UNAVAILABLE")
            _write_stderr(_emit_warning("W-CAPS-UNAVAILABLE", str(e)))
        except (OSError, ValueError) as e:
            # macOS rejects setrlimit(RLIMIT_AS, ...) with ValueError
            # ("current limit exceeds maximum limit") — the kernel
            # facility is unsupported, not a Python-level argument bug.
            # Treat the same as a kernel rejection so the worker still
            # boots and the parent's RSS watchdog backstops.
            _WORKER_BOOT_WARNINGS.append("W-CAPS-FAILED")
            _write_stderr(_emit_warning("W-CAPS-FAILED", str(e)))


#: The report code of a worker that could not start its own session: the
#: end of the pool then finds the programs of that worker only through the
#: parent pids of the processes that are alive at that moment.
_WORKER_SESSION_FAILED_CODE: Final = "worker-own-session-failed"

# The orphan guard of a worker looks for the calling process this often.
_ORPHAN_POLL_SECONDS: Final = 1.0
# The exit code of a worker that the orphan guard ends.
_ORPHAN_EXIT_CODE: Final = 70


def _parent_identity() -> tuple[int, float]:
    """Return (pid, creation time) of this process, for the orphan guard of its workers.

    A creation time of 0.0 means that psutil cannot read it; the guard then
    compares the pid only.
    """
    try:
        created = psutil.Process().create_time()
    except psutil.Error:
        created = 0.0
    return os.getpid(), created


def _parent_handle(pid: int) -> psutil.Process | None:
    """Return a handle of the calling process for the orphan guard, or None when it is gone.

    The handle is made in the worker when the guard starts. Its identity is
    the pid and the start time that psutil reads from the kernel since
    boot (Linux, macOS), which a step of the wall clock does not change.
    The start time of the caller must not be after the start of this
    worker: both are read here, in one process, so a clock step between
    two processes cannot make them differ. Before 2026-11-12 the guard
    compared the wall-clock creation time that the caller read with the
    one that the worker read every second: a step of the clock (an NTP
    step, a VM resume) made every worker end itself (exit code 70).
    """
    try:
        handle = psutil.Process(pid)
        if handle.create_time() > psutil.Process().create_time():
            return None  # the pid now belongs to a process that started after us
    except (psutil.NoSuchProcess, psutil.ZombieProcess):
        return None
    except psutil.Error:
        # Not readable: keep the pid only; a reused pid is then not detected.
        return psutil.Process(pid) if psutil.pid_exists(pid) else None
    return handle


def _parent_is_alive(parent: psutil.Process | None) -> bool:
    """Return True when the calling process still runs.

    A zombie counts as gone. A pid that the OS gave to another process
    counts as gone (psutil's identity check of the handle). A process that
    psutil may not read counts as alive: the guard must not end a worker
    by mistake.
    """
    if parent is None:
        return False
    try:
        return bool(parent.is_running()) and parent.status() != psutil.STATUS_ZOMBIE
    except (psutil.NoSuchProcess, psutil.ZombieProcess):
        return False
    except psutil.Error:
        return True


def _end_orphan_worker(run_dir: str | None) -> None:
    """End this worker now: kill its subprocesses, remove the run directory, exit.

    Each step is guarded on its own, and nothing here writes a log line:
    an error in one step must not keep the worker alive (os._exit runs in
    every case).
    """
    from hankpdf._child import kill_sessions

    try:
        # The members of this worker's session (every program that it
        # started, also one that a running job starts now), then the
        # descendants by parent pid (a program that left the session).
        # Each step on its own: an error in one must not skip the other.
        with contextlib.suppress(Exception):
            kill_sessions([psutil.Process()])
        with contextlib.suppress(Exception):
            for child in psutil.Process().children(recursive=True):
                with contextlib.suppress(psutil.Error):
                    child.kill()
    finally:
        try:
            if run_dir is not None:
                _remove_marked_dir(run_dir)
        finally:
            os._exit(_ORPHAN_EXIT_CODE)


def _start_orphan_guard(parent: tuple[int, float], run_dir: str | None) -> None:
    """Start the daemon thread that ends this worker when the caller is gone.

    After SIGTERM or SIGKILL to the hankpdf process, nothing else stops its
    workers: a worker is a child of the forkserver, and a running page job
    never reads the call queue. The thread looks once per second. It needs
    the GIL, so a native call that holds the GIL delays it until the call
    returns; sleeps, subprocess waits and pdfium calls release the GIL.
    """
    pid, _created = parent  # the creation time is not compared (_parent_handle)
    handle = _parent_handle(pid)

    def _loop() -> None:
        while True:
            time.sleep(_ORPHAN_POLL_SECONDS)
            # An error in one look must not end the guard: the next look
            # comes one second later (a dead guard leaves an orphan alive).
            try:
                alive = _parent_is_alive(handle)
            except Exception:  # noqa: S112 - no log line in a worker thread; the next look comes
                continue
            if not alive:
                _end_orphan_worker(run_dir)

    threading.Thread(target=_loop, daemon=True, name="hankpdf-orphan-guard").start()


def _install_page_hook(spec: str) -> None:
    """Test-only: make each page job of this worker slow (worker processes only).

    ``spec`` is a comma-separated list: ``delay=<seconds>`` sleeps that long
    before the page job starts; ``ignore-sigterm`` makes the worker ignore
    SIGTERM first, as a native call that does not return would;
    ``alloc=<MiB>`` fills that much memory first, as a large decode would
    (the memory stays allocated while the hook sleeps);
    ``child-pid-dir=<dir>`` starts a child that sleeps 600 s in its own
    process group, as tesseract, jbig2 and cjpeg are started, and records the start time of the hook in a
    file named by its pid in ``<dir>``; ``fail-page=<n>`` makes page n
    (1-based) wait 2 s and then raise OcrTimeoutError, a subclass of
    CompressError. The parent passes the spec through the pool
    initializer, so the variable must be set in the parent when the pool
    starts. Nothing reads it in the default path: with the variable unset,
    no hook exists.
    """
    global _WORKER_PAGE_HOOK
    delay = 0.0
    alloc_mib = 0
    ignore_sigterm = False
    child_pid_dir = ""
    fail_page = 0
    for raw in spec.split(","):
        item = raw.strip()
        if item.startswith("delay="):
            delay = float(item.removeprefix("delay="))
        elif item.startswith("alloc="):
            alloc_mib = int(item.removeprefix("alloc="))
        elif item.startswith("child-pid-dir="):
            child_pid_dir = item.removeprefix("child-pid-dir=")
        elif item.startswith("fail-page="):
            fail_page = int(item.removeprefix("fail-page="))
        elif item == "ignore-sigterm":
            ignore_sigterm = True
        elif item:
            msg = f"{_TEST_PAGE_HOOK_ENV}: unknown item {item!r}"
            raise ValueError(msg)

    def _hook(winput: _WorkerInput) -> None:
        started = time.monotonic()
        if winput.page_index + 1 == fail_page:
            time.sleep(2.0)
            msg = "the test hook stopped this page"
            raise OcrTimeoutError(msg)
        if ignore_sigterm and hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        if child_pid_dir:
            import subprocess
            from pathlib import Path

            from hankpdf._child import start_options

            # Started as tesseract, jbig2 and cjpeg are (hankpdf._child).
            child = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(600)"],
                **start_options(),
            )
            (Path(child_pid_dir) / str(child.pid)).write_text(str(started), encoding="ascii")
        # Filled, not zeroed: a zeroed buffer costs no memory until it is written.
        held = bytearray(b"\x01") * (alloc_mib * 1024**2)
        time.sleep(delay)
        del held

    _WORKER_PAGE_HOOK = _hook


def _run_page_job(winput: _WorkerInput) -> _PageResult:
    """The entry of a page job in a worker process (the pool submits this)."""
    _note_current_page(winput.page_index)
    if _WORKER_PAGE_HOOK is not None:
        _WORKER_PAGE_HOOK(winput)
    return _process_single_page(winput)


def _inline_below_pages() -> int:
    """Return ``HANKPDF_INLINE_BELOW_PAGES`` as a page count (0 when unset)."""
    raw = os.environ.get(_INLINE_BELOW_PAGES_ENV, "").strip()
    if not raw:
        return 0
    try:
        value = int(raw)
    except ValueError:
        value = -1
    if value < 0:
        msg = f"{_INLINE_BELOW_PAGES_ENV} must be a page count of 0 or more (got {raw!r})"
        raise ValueError(msg)
    return value


class _PoolUnavailableError(Exception):
    """The process pool or its first worker cannot start on this host (internal).

    ``__cause__`` holds the error of the platform. compress() then runs the
    pages in the calling process, with a warning.
    """


def _is_pool_start_error(error: BaseException) -> bool:
    """Return True when ``error`` means this host cannot start a worker process."""
    if isinstance(error, _POOL_START_ERRORS):
        return True
    return isinstance(error, AssertionError) and _DAEMON_CHILDREN_MESSAGE in str(error)


def check_abort() -> None:
    """Worker-side cooperative-abort check.

    Call this at safe-write boundaries inside _process_single_page
    (before each pikepdf.save() chunk emission, before heavy raster
    allocations, before strategy compose calls). Raises
    MemoryCapExceededError if the parent's watchdog has signaled abort.
    """
    if _WORKER_ABORT_EVENT is not None and _WORKER_ABORT_EVENT.is_set():
        msg = "aborted by parent watchdog (host memory pressure)"
        raise MemoryCapExceededError(msg)


def _per_worker_limit_bytes(input_size_bytes: int, options: CompressOptions) -> int:
    """Return the per-worker cap before the aggregate envelope applies.

    ``options.max_worker_memory_mb`` wins when set (0 is the documented
    test escape hatch and means "no cap"). Otherwise the cap scales with
    the input size between the floor and the hard ceiling.
    """
    if options.max_worker_memory_mb is not None:
        return int(options.max_worker_memory_mb) * 1024 * 1024
    per_worker = max(_FLOOR_BYTES, _INFLATION_FACTOR * input_size_bytes)
    return min(per_worker, _HARD_CEILING_BYTES)


def _aggregate_budget_bytes() -> int | None:
    """Return the memory that all workers together may use. None if unknown.

    None means psutil cannot read the host (for example /proc in a sealed
    container). The per-worker limit still applies then.
    """
    try:
        available = psutil.virtual_memory().available
    except Exception:
        return None
    return int(available * _AGGREGATE_BUDGET_FRACTION)


def _compute_worker_mem_cap(
    input_size_bytes: int,
    n_workers: int,
    options: CompressOptions,
) -> int:
    """Compute the per-worker memory cap with hard ceiling + aggregate envelope.

    Three constraints, in order of precedence:

    1. Aggregate envelope: cap x n_workers must not exceed 70% of host
       available RAM. We pick the smaller of (per-worker computed cap)
       and (host-available x 0.7 / n_workers). Avoids the 7 x 8 GB =
       56 GB scenario on a 32 GB host.
    2. Hard ceiling: never more than 16 GB per worker, regardless of
       input size. A library caller passing 4 GB of bytes would
       otherwise lift the cap to 64 GB (16 x 4 GB), which defeats the bomb
       defense for that input. The CLI clamps via --max-input-mb=250
       but the library API has no such clamp, hence this absolute cap.
    3. Per-input scaling: max(floor, inflation x input_size). Floor is
       8 GB so trivial inputs still get headroom for legitimate
       rasterization.

    options.max_worker_memory_mb overrides constraints 2 and 3 (caller
    knows their workload); constraint 1 (aggregate envelope) still
    applies as a host-protection floor.
    """
    per_worker = _per_worker_limit_bytes(input_size_bytes, options)
    if per_worker == 0:
        # 0 is the documented test escape hatch; bypass all clamps.
        return 0
    budget = _aggregate_budget_bytes()
    if budget is None:
        return per_worker
    return min(per_worker, budget // max(1, n_workers))


def _estimate_page_need_bytes(width_px: int, height_px: int) -> int:
    """Estimate the peak memory one worker needs for a page raster of this size."""
    return _PAGE_NEED_BASE_BYTES + _PAGE_NEED_RASTER_FACTOR * width_px * height_px * 3


def _plan_workers_for_memory(
    requested_workers: int,
    page_need_bytes: int,
    input_size_bytes: int,
    options: CompressOptions,
) -> tuple[int, int]:
    """Choose a worker count that the memory budget can carry.

    Returns ``(n_workers, per_worker_cap_bytes)``.

    The aggregate envelope (70% of available RAM) and the per-worker limit
    stay exactly as ``_compute_worker_mem_cap`` defines them. What changes
    is the response to a tight envelope: this function lowers the worker
    count until each worker can hold the largest page, where the old code
    kept the count and let the RSS watchdog kill the job. One worker is
    the floor. If one worker still cannot hold the page, the cap is what
    the host has, and the watchdog decides.
    """
    per_worker_limit = _per_worker_limit_bytes(input_size_bytes, options)
    if per_worker_limit == 0:
        return requested_workers, 0
    budget = _aggregate_budget_bytes()
    if budget is None:
        return requested_workers, per_worker_limit
    need = min(page_need_bytes, per_worker_limit)
    fit = budget // max(1, need)
    n_workers = max(1, min(requested_workers, fit))
    return n_workers, min(per_worker_limit, budget // n_workers)


class _WatchdogState:
    """Watchdog state object — readable by the result-collection loop
    after the watchdog has exited. ``exitcodes`` is populated as workers
    disappear from the executor's process table; this avoids the race
    where ``BrokenProcessPool`` clears ``_processes`` before
    ``_classify_worker_death`` reads it. ``stopped`` maps the pid of each
    worker that the watchdog killed to the memory it measured.
    """

    __slots__ = (
        "any_cap_exceeded",
        "exitcodes",
        "oom_kills_at_start",
        "over_cap",
        "peak_rss",
        "sample_errors",
        "stop_event",
        "stopped",
        "thread_died",
        "watch_failed",
        "workers",
    )

    def __init__(self) -> None:
        self.any_cap_exceeded: bool = False
        self.thread_died: bool = False
        self.stop_event: threading.Event = threading.Event()
        self.exitcodes: dict[int, int] = {}
        # Highest RSS observed across all workers during this run, in
        # bytes. Updated by the watchdog poll loop; surfaced on
        # CompressReport.worker_peak_rss_max_bytes.
        self.peak_rss: int = 0
        self.stopped: dict[int, int] = {}
        # Every worker process of the run, by pid: a psutil handle (it
        # carries the identity of the process). The end of the pool kills
        # the session of each (_end_pool), also of a worker that is gone.
        self.workers: dict[int, psutil.Process] = {}
        # pid -> (1-based page or None, measured bytes) of each worker that
        # the watchdog saw over its cap.
        self.over_cap: dict[int, tuple[int | None, int]] = {}
        # Samples that raised (counted; the run reports them).
        self.sample_errors: int = 0
        # Why the watchdog could not do its work; the run stops (None: it can).
        self.watch_failed: str | None = None
        # The cgroup OOM-kill count when the run started (None: not known).
        self.oom_kills_at_start: int | None = _cgroup_oom_kills()

    def record_workers(self, ex: Any) -> None:
        """Add the worker processes that ``ex`` has now (call it after each submit).

        A ProcessPoolExecutor with the forkserver or spawn start method
        starts its workers inside ``submit``, so a record after each
        submit holds every worker of the run.
        """
        for pid in list(getattr(ex, "_processes", None) or {}):
            if pid not in self.workers:
                with contextlib.suppress(psutil.Error):
                    self.workers[pid] = psutil.Process(pid)


# The watchdog samples each worker this often.
_WATCHDOG_POLL_SECONDS: Final = 0.5


def _kill_worker_sessions(workers: Sequence[psutil.Process]) -> None:
    """SIGKILL worker processes and every process of their sessions, until none is left.

    Each worker leads its own session (_init_worker), and every program
    that it starts stays in that session (hankpdf._child), so this finds a
    program that started after any snapshot, and one whose worker is gone.
    The descendants by parent pid are killed too, for a program that left
    the session. psutil checks the identity (pid and start time) of each
    handle, so a pid that the OS gave to a new process is not signalled.
    """
    from hankpdf._child import kill_sessions

    procs: list[psutil.Process] = []
    for worker in workers:
        with contextlib.suppress(psutil.Error):
            procs.extend([worker, *worker.children(recursive=True)])
    for proc in procs:
        with contextlib.suppress(psutil.Error):
            proc.kill()
    kill_sessions(list(workers))


def _kill_process_tree(pid: int, state: _WatchdogState | None = None) -> None:
    """SIGKILL a worker and every process of its session (OCR, encoders), by its handle."""
    handle = None if state is None else state.workers.get(pid)
    if handle is None:
        try:
            handle = psutil.Process(pid)
        except psutil.Error:
            return
    _kill_worker_sessions([handle])


def _start_rss_watchdog(
    ex: Any,  # ProcessPoolExecutor — kept Any for the thread-pool escape hatch
    mem_cap: int,
    abort_event: Any,  # mp.Event, shared with all workers
    state: _WatchdogState,
    page_board: Any = None,
) -> threading.Thread:
    """Poll the memory of each worker; stop the run when one passes the cap.

    A worker over the cap: the watchdog sets the shared abort_event, so ALL
    workers stop at their next check_abort() boundary with
    MemoryCapExceededError. A worker that is still over the cap at the next
    sample (0.5 s later) is killed with its subprocesses: a long native
    call (a decode, an encode) never reaches a check_abort() boundary.
    Killing a worker cannot damage the output: workers return bytes, the
    parent assembles the output, and the run fails with
    MemoryCapExceededError either way. The watchdog keeps the page that
    the worker ran (the shared page board of the pool, _note_current_page)
    and the memory it measured, for the error.

    The measure is the larger of the resident size and, on macOS, the
    physical footprint (hankpdf.sandbox.footprint): macOS refuses
    RLIMIT_AS, so this watchdog is the cap there, and resident size falls
    when the system compresses memory. On Linux (RLIMIT_AS) and Windows
    (Job Object) the kernel cap is the authoritative kill; the watchdog
    is a backstop that also catches malloc-by-mmap escapes from RLIMIT_AS.

    Enforcement first, logging second: each action (the abort event, the
    kill) comes before its stderr line, and a stderr line never raises
    (_write_stderr). An error in one sample is caught and counted
    (``state.sample_errors``). A worker that cannot be measured for two
    samples in a row, or a loop that fails twice in a row, is the same as
    a worker over its cap at the second sample: the watchdog kills the
    worker(s) and sets ``state.watch_failed``; the run then ends with
    HostResourceError (_raise_if_watch_failed). A thread that cannot
    start raises HostResourceError at once: no worker runs uncapped.

    Cost: two cheap reads per worker per 500 ms.

    Also snapshots worker exit codes as workers exit, so the
    result-collection loop can classify deaths even after
    BrokenProcessPool clears the executor's _processes table.
    """
    if mem_cap <= 0:
        # No cap: return a stub thread so the finally-block join is safe.
        t = threading.Thread(target=lambda: None, daemon=True)
        t.start()
        return t

    # The same "[hankpdf] warning [CODE]:" prefix as every other stderr
    # warning (docs/SPEC.md section 8.5.1).
    from hankpdf.cli.warning_codes import emit as _emit_warning
    from hankpdf.sandbox.footprint import footprint_bytes

    mib = 1024**2
    seen_pids: set[int] = set()
    over_cap: set[int] = set()
    unmeasured: dict[int, int] = {}

    def _fail(pids: list[int], why: str) -> None:
        """Kill workers that cannot be watched, then record and say why (once)."""
        for pid in pids:
            _kill_process_tree(pid, state)
        abort_event.set()
        first = state.watch_failed is None
        if first:
            state.watch_failed = why
            _write_stderr(_emit_warning("W-WATCHDOG-DIED", f"{why}; the run stops"))

    def _sample(pid: int, proc: Any) -> None:
        # Snapshot exitcode if the worker has died; do this before the
        # RSS poll so we capture deaths the poll missed. OVERWRITE only
        # when we have a real exit code to replace a placeholder.
        ec = getattr(proc, "exitcode", None)
        if ec is not None:
            existing = state.exitcodes.get(pid)
            if existing is None or existing == -1:
                state.exitcodes[pid] = ec
        if pid in state.stopped:
            return
        try:
            rss = psutil.Process(pid).memory_info().rss
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            return
        # Track peak RSS so CompressReport can surface it
        # (worker_peak_rss_max_bytes). Done BEFORE the cap comparison so
        # even pre-overrun samples land in the high-water mark.
        state.peak_rss = max(state.peak_rss, rss)
        used = max(rss, footprint_bytes(pid))
        if used <= mem_cap:
            over_cap.discard(pid)
            return
        # Act first: set the shared event, so ALL workers drain at the
        # next safe-write boundary; then record; then write the line.
        abort_event.set()
        state.any_cap_exceeded = True
        page = _worker_page(page_board, pid)
        state.over_cap[pid] = (page, used)
        if pid not in over_cap:
            over_cap.add(pid)
            _write_stderr(
                _emit_warning(
                    "W-MEM-RSS-WATCHDOG",
                    f"worker pid={pid} uses {used / mib:,.0f} MiB "
                    f"(RSS {rss / mib:,.0f} MiB), above its cap of "
                    f"{mem_cap / mib:,.0f} MiB; requesting cooperative shutdown",
                )
            )
            return
        # Still over the cap one sample later: the worker is in a call
        # that does not return to a check_abort() boundary. Kill first.
        _kill_process_tree(pid, state)
        state.stopped[pid] = used
        _write_stderr(
            _emit_warning(
                "W-MEM-RSS-WATCHDOG",
                f"worker pid={pid} still uses {used / mib:,.0f} MiB, above its "
                f"cap of {mem_cap / mib:,.0f} MiB; the worker was stopped",
            )
        )

    def _round() -> None:
        processes = dict(getattr(ex, "_processes", None) or {})
        state.record_workers(ex)
        for pid, proc in processes.items():
            seen_pids.add(pid)
            try:
                _sample(pid, proc)
                unmeasured.pop(pid, None)
            except Exception as e:
                state.sample_errors += 1
                unmeasured[pid] = unmeasured.get(pid, 0) + 1
                if unmeasured[pid] >= _WATCH_FAIL_SAMPLES:
                    _fail(
                        [pid],
                        f"the watchdog could not measure worker pid={pid} ({type(e).__name__})",
                    )
        # Capture exitcodes for workers that left the table.
        for pid in list(seen_pids - set(processes.keys())):
            if pid not in state.exitcodes:
                # Best-effort placeholder — table may not have entries for
                # workers that already cleaned up.
                state.exitcodes.setdefault(pid, -1)

    def _loop() -> None:
        failed_rounds = 0
        try:
            while not state.stop_event.wait(_WATCHDOG_POLL_SECONDS):
                try:
                    _round()
                    failed_rounds = 0
                except Exception as e:
                    state.sample_errors += 1
                    failed_rounds += 1
                    if failed_rounds >= _WATCH_FAIL_SAMPLES:
                        _fail(
                            list(state.workers),
                            f"the watchdog could not read the workers ({type(e).__name__})",
                        )
        finally:
            # A watchdog that ends before the stop signal leaves the
            # workers without their cap: the run must stop.
            if not state.stop_event.is_set():
                state.thread_died = True
                if state.watch_failed is None:
                    state.watch_failed = "the memory watchdog stopped"

    t = threading.Thread(target=_loop, daemon=True, name="hankpdf-rss-watchdog")
    try:
        t.start()
    except RuntimeError as e:
        msg = (
            f"the memory watchdog could not start ({e}); no worker runs without "
            "its memory cap, so the run stops"
        )
        raise HostResourceError(msg) from None
    return t


#: A worker that the watchdog cannot measure for this many samples in a row
#: (or a sampling round that fails this many times in a row) is treated as
#: a worker over its cap at the second sample: it is killed, and the run
#: stops. Two is the rule that the watchdog applies to a worker over the cap.
_WATCH_FAIL_SAMPLES: Final = 2
# Which page each worker runs, for the memory-cap error. No file: a shared
# array of the pool (made from the context of the executor, as the abort
# event), with one (pid, page) pair per worker. A file with a fixed name
# would be a path that another user could plant a symlink at, and the
# parent already owns this memory.
_WORKER_PAGE_BOARD: Any = None
_WORKER_PAGE_SLOT: int | None = None


def _make_page_board(ctx: Any, n_workers: int) -> Any:
    """Return the shared (pid, page) array of a pool of ``n_workers`` workers."""
    return ctx.Array("q", 2 * max(1, n_workers))


def _claim_page_slot(board: Any) -> None:
    """Take a free (pid, page) slot of ``board`` for this worker (worker only)."""
    global _WORKER_PAGE_BOARD, _WORKER_PAGE_SLOT
    _WORKER_PAGE_BOARD = board
    if board is None:
        return
    with board.get_lock():
        for slot in range(len(board) // 2):
            if board[2 * slot] == 0:
                board[2 * slot] = os.getpid()
                _WORKER_PAGE_SLOT = slot
                return


def _note_current_page(page_index: int) -> None:
    """Record the 1-based page that this worker runs now (worker only)."""
    board, slot = _WORKER_PAGE_BOARD, _WORKER_PAGE_SLOT
    if board is None or slot is None:
        return
    with contextlib.suppress(Exception):
        board[2 * slot + 1] = page_index + 1


def _worker_page(board: Any, pid: int) -> int | None:
    """Return the 1-based page that worker ``pid`` runs, from the board, or None."""
    if board is None:
        return None
    try:
        with board.get_lock():
            pairs = list(board)
    except Exception:
        return None
    for k in range(0, len(pairs) - 1, 2):
        if pairs[k] == pid and pairs[k + 1] > 0:
            return int(pairs[k + 1])
    return None


def _raise_if_watch_failed(state: _WatchdogState) -> None:
    """Raise HostResourceError when the watchdog could not do its work (the run must stop)."""
    if state.watch_failed is not None:
        msg = (
            f"{state.watch_failed}; the workers had no memory cap that a watchdog "
            "enforced, so the run stops"
        )
        raise HostResourceError(msg)


def _wait_watched(
    futures: Sequence[Any], timeout: float | None, state: _WatchdogState, return_when: str
) -> tuple[set[Any], set[Any]]:
    """futures_wait, in steps of one watchdog sample; raise when the watch failed."""
    end = None if timeout is None else time.monotonic() + timeout
    while True:
        step = _WATCHDOG_POLL_SECONDS
        if end is not None:
            step = max(0.0, min(step, end - time.monotonic()))
        done, pending = futures_wait(futures, timeout=step, return_when=return_when)
        _raise_if_watch_failed(state)
        if (return_when == "ALL_COMPLETED" and not pending) or (
            return_when != "ALL_COMPLETED" and done
        ):
            return done, pending
        if end is not None and time.monotonic() >= end:
            return done, pending


def _cgroup_oom_kills() -> int | None:
    """Return the ``oom_kill`` count of this process's cgroup (Linux cgroup v2), or None.

    The kernel OOM killer of a container sends SIGKILL. A rise of this
    count during a run tells that SIGKILL apart from a kill by an operator.
    """
    if not sys.platform.startswith("linux"):
        return None
    from pathlib import Path

    try:
        cgroup = Path("/proc/self/cgroup").read_text(encoding="ascii").splitlines()
        line = next((ln for ln in cgroup if ln.startswith("0::")), None)
        if line is None:
            return None
        events = Path("/sys/fs/cgroup") / line[3:].strip().lstrip("/") / "memory.events"
        for row in events.read_text(encoding="ascii").splitlines():
            key, _, value = row.partition(" ")
            if key == "oom_kill":
                return int(value)
    except (OSError, ValueError):
        return None
    return None


def _classify_worker_death(state: _WatchdogState) -> bool:
    """Return True iff at least one worker died from a memory cap.

    A death is a memory-cap death only when a cap acted: the watchdog saw
    a worker over its cap (or stopped it), the Windows Job Object quota
    ended it, or a SIGKILL came while the cgroup ``oom_kill`` count rose
    (a container's OOM killer). A SIGKILL with no such sign (an operator,
    a run with no cap) is a stopped worker: RLIMIT_AS does not send
    SIGKILL, and macOS has no kernel cap. Reads ONLY from the watchdog's
    snapshot state, never from executor._processes, which BrokenProcessPool
    may have cleared.
    """
    if state.any_cap_exceeded or state.stopped:
        return True
    codes = set(state.exitcodes.values())
    if sys.platform == "win32" and _STATUS_QUOTA_EXCEEDED in codes:
        return True
    if codes & _KERNEL_CAP_KILL_EXITCODES_UNIX and state.oom_kills_at_start is not None:
        now = _cgroup_oom_kills()
        return now is not None and now > state.oom_kills_at_start
    return False


from dataclasses import dataclass as _dc  # noqa: E402 — adjacent to other module-level aliases
from dataclasses import field as _field  # noqa: E402


@_dc(frozen=True)
class _WorkerInput:
    """Single-page compression job. All fields serialize cleanly over the
    stdlib multiprocessing marshaling path (dataclasses, primitives, bytes).
    """

    input_page_pdf: bytes  # 1-page PDF extracted from source
    page_index: int  # 0-indexed position in original PDF
    page_size: tuple[float, float]  # (width_pt, height_pt)
    mode_dpi: int  # render cap and verifier DPI: 300, or 200 in fast mode
    profile_bg_dpi: int  # resolved background DPI of the mode profile
    bg_chroma_subsampling: ChromaSubsampling  # resolved by resolve_background_profile
    effective_bg_codec: str
    options: CompressOptions
    is_safe: bool
    lev_ceiling: float
    ssim_floor: float
    # False = the per-page gate found too few image bytes for MRC: the page
    # takes the in-place path. Default True for back-compat.
    mrc_worthy: bool = True
    # hankpdf.engine.inplace.InplaceSettings, or None (the in-place path is
    # then off). Typed Any so `import hankpdf` does not import the engine.
    inplace_settings: Any = None
    # Raw stream bytes of this page's slice that at least one other selected
    # page also reaches (hankpdf.engine.shared_bytes): they stay in the
    # output whatever this page becomes. None = unknown (the parent's walk
    # ran out of budget or failed). Default 0: the slice rule.
    shared_bytes: int | None = 0
    shared_image_bytes: int = 0
    # The memory cap of this run, in bytes. Before each page raster the job
    # compares the model of _estimate_page_need_bytes with it and does not
    # make a raster that is over it (_raster_fits). 0 = no guard: the
    # documented test escape hatch (max_worker_memory_mb=0), and the default
    # for a caller that builds a worker input by hand.
    memory_cap_bytes: int = 0
    # The bytes that the drawing context (hankpdf.engine.page_slice) adds to
    # input_page_pdf. They are not the page's bytes: page_bytes leaves them out.
    context_bytes: int = 0
    # The slice holds an optional-content group of the document: a rebuilt
    # page then shows only the default view (page warning
    # page-N-optional-content-flattened).
    optional_content: bool = False
    # False: the parent could not read the drawing context or it was over
    # its bound, so the slice can draw the page differently from the whole
    # document. The page is not rebuilt from it.
    context_complete: bool = True

    @property
    def page_bytes(self) -> int:
        """Return the input bytes of the page: the slice without the drawing context."""
        return len(self.input_page_pdf) - self.context_bytes


@_dc(frozen=True)
class _WorkerPagePlan:
    """What the worker decides about its page before it renders."""

    plan: RenderPlan
    incomplete_causes: tuple[str, ...]
    # The page has a form field (/Widget). pdfium's render does not draw a
    # form field, so the page is not rebuilt (see _process_single_page).
    has_form_fields: bool
    # The page paints visible text, a path or a shading (not only images).
    has_visible_marks: bool = False
    # The scan is complete, the page draws at least one image, and every
    # image it draws is 1-bit (an /ImageMask stencil or 1 bit per component).
    all_images_bitonal: bool = False


def _plan_page_in_worker(winput: _WorkerInput) -> _WorkerPagePlan:
    """Scan the worker's own one-page slice and return its plan.

    Worker-only. The scan stops at the first visible mark that is not an
    image, because the plan needs no more. It decodes no image, and its work
    is bounded by the scan budgets. An incomplete scan gives the fixed mode
    plan; the caller adds the page warning.
    """
    with pikepdf.open(io.BytesIO(winput.input_page_pdf)) as pdf:
        page = pdf.pages[0]
        geometry = scan_page_geometry(page, stop_at_non_image_mark=True)
        subtypes = annotation_subtypes(page)
    plan = plan_page_render(
        geometry,
        mode_dpi=winput.mode_dpi,
        profile_bg_dpi=winput.profile_bg_dpi,
        is_safe=winput.is_safe,
    )
    return _WorkerPagePlan(
        plan=plan,
        incomplete_causes=geometry.incomplete_causes,
        has_form_fields=has_form_fields(subtypes),
        has_visible_marks=geometry.has_visible_non_image_mark(),
        all_images_bitonal=_all_drawn_images_bitonal(geometry),
    )


def _all_drawn_images_bitonal(geometry: Any) -> bool:
    """Return True when a complete scan found images and every drawn one is 1-bit."""
    if geometry.incomplete:
        return False
    drawn = [img for img in geometry.images if img.role == "drawn"]
    return bool(drawn) and all(img.is_mask for img in drawn)


def _page_need_upper_bound_bytes(
    page_size: tuple[float, float], mode_dpi: int, user_unit: float = 1.0
) -> int:
    """Bound the largest worker raster, including escalation and verification.

    The render plan is computed in the worker. Its mode cap uses render
    units, so a page with /UserUnit above 1 may need more pixels in each
    dimension than its page box at the nominal mode DPI.
    """
    return _raster_need_bytes(page_size, mode_dpi * resolution_scale(user_unit))


def _raster_size_px(page_size: tuple[float, float], dpi: float) -> tuple[int, int]:
    """Return the pixel size of a page raster, rounded as rasterize_page rounds it."""
    return round(page_size[0] * dpi / 72.0), round(page_size[1] * dpi / 72.0)


def _raster_need_bytes(page_size: tuple[float, float], dpi: float) -> int:
    """Return the modelled peak memory of a page job whose raster is at ``dpi``."""
    return _estimate_page_need_bytes(*_raster_size_px(page_size, dpi))


def _raster_fits(winput: _WorkerInput, dpi: float) -> bool:
    """Return True when the page raster at ``dpi`` fits the memory cap of the run.

    The deterministic memory guard: it runs BEFORE each rasterize_page call
    of a page job, on every path and every OS (macOS refuses RLIMIT_AS, so
    nothing else stops a large allocation there). The model is
    _estimate_page_need_bytes, and the cap is the one that the run already
    has (8 GiB floor, 16 GiB ceiling, 70% of the available memory across
    the workers), so the guard fires only where the run would pass its cap.
    A cap of 0 means no guard.
    """
    cap = winput.memory_cap_bytes
    return cap <= 0 or _raster_need_bytes(winput.page_size, dpi) <= cap


def _raster_over_cap_error(
    winput: _WorkerInput, dpi: float, purpose: str
) -> MemoryCapExceededError:
    """Return the error for a raster that the guard does not make."""
    width_px, height_px = _raster_size_px(winput.page_size, dpi)
    need_mib = _raster_need_bytes(winput.page_size, dpi) / 1024**2
    cap_mib = winput.memory_cap_bytes / 1024**2
    msg = (
        f"page {winput.page_index + 1}: the {purpose} raster at {dpi:g} DPI "
        f"({width_px} x {height_px} px) needs about {need_mib:,.0f} MiB, above the "
        f"worker memory cap of {cap_mib:,.0f} MiB; the raster was not made. "
        "Raise --max-worker-memory-mb, or remove the option that orders a rebuilt page"
    )
    return MemoryCapExceededError(msg)


@_dc(frozen=True)
class _PageResult:
    """What a worker returns. `page_index` is the original position; the
    parent places results into a dict keyed by this and sorts at merge.
    """

    page_index: int
    composed_bytes: bytes
    # A PageStrategy value (e.g. "text_only" / "mixed" / "blank"), or
    # "in_place" / "already_optimized".
    strategy_name: str
    verdict: Any  # PageVerdict — engine.verifier.PageVerdict
    per_page_warnings: tuple[str, ...]
    input_bytes: int
    output_bytes: int
    ratio: float
    # Wall-clock time INSIDE the worker. Compare sum(worker_wall_ms) vs total
    # parent wall to diagnose parallelism: if parallel, sum >> wall; if
    # serial/contention, sum ≈ wall.
    worker_wall_ms: int = 0
    # 2 or 3 when the background layer took 1/2 or 1/3 of the planned DPI.
    background_divisor: int = 1
    # JPEG layers of this page by the encoder that made them ("pillow",
    # "mozjpeg"); summed into CompressReport.jpeg_layer_encoders.
    jpeg_layer_encoders: dict[str, int] = _field(default_factory=dict)
    # In-place pages: one hankpdf.engine.inplace.ImageUpdate per image the
    # worker considered. The parent applies them to the source document.
    image_updates: tuple[Any, ...] = ()
    # When the worker planned both candidates for this page: which one the
    # page got ("in_place", "mrc", or "verbatim" when neither was smaller).
    candidate_winner: str = ""
    # The MRC page was below the page quality floor: the page took
    # "in_place", or stayed "verbatim". Empty otherwise.
    quality_floor_fallback: str = ""
    # A kept page under --ocr: the OCR words of the page
    # (hankpdf.engine.text_overlay.OcrOverlay). The parent adds them as an
    # invisible text layer when it assembles the output. None otherwise.
    ocr_overlay: Any = None


def _format_verifier_failing_pages(ids: tuple[int, ...], limit: int = 10) -> str:
    """Format failing-page IDs for a warning code: comma-separated ints,
    no brackets, no spaces, capped at ``limit`` with a ``+N`` suffix for
    longer lists. Keeps warning codes grep-friendly and bounded length.
    """
    sorted_ids = sorted(ids)
    if len(sorted_ids) <= limit:
        return ",".join(str(n) for n in sorted_ids)
    head = sorted_ids[:limit]
    remaining = len(sorted_ids) - limit
    return f"{','.join(str(n) for n in head)}+{remaining}"


def _run_build_info(options: CompressOptions) -> BuildInfo:
    """Return the BuildInfo of a run, with the mozjpeg version when the run looked for it.

    ``jpeg_encoder="pillow"`` never looks for mozjpeg, so the field stays "?".
    """
    from hankpdf.audit import resolve_build_info
    from hankpdf.engine.codecs.mozjpeg import mozjpeg_version

    info: BuildInfo = resolve_build_info()
    if options.jpeg_encoder != "auto":
        return info

    version = mozjpeg_version()
    return info if version is None else dataclasses.replace(info, mozjpeg_version=version)


def _signature_state(
    tri: TriageReport, *, rewritten: bool
) -> Literal[
    "none", "passthrough-preserved", "invalidated-allowed", "certified-invalidated-allowed"
]:
    """Report what happened to an input that passed the signature policy."""
    if not (tri.is_signed or tri.is_certified_signature):
        return "none"
    if not rewritten:
        return "passthrough-preserved"
    return "certified-invalidated-allowed" if tri.is_certified_signature else "invalidated-allowed"


def _build_passthrough_report(
    input_data: bytes,
    pages: int,
    wall_ms: int,
    reason: str,
    warning_code: str,
    *,
    correlation_id: str | None = None,
    tri: TriageReport,
    output_data: bytes | None = None,
    strips: tuple[str, ...] = (),
    extra_warnings: tuple[str, ...] = (),
    run_warnings: Sequence[str] = (),
    worker_memory_cap_bytes: int = 0,
    worker_peak_rss_max_bytes: int = 0,
) -> CompressReport:
    """Report a size or signature gate, including an optional page selection.

    ``output_data`` is the verbatim page subset when the caller selected
    pages: the report then gives its size and SHA-256, ``strips`` its strip
    codes, and the warning ``passthrough-page-subset`` follows the gate code.

    ``run_warnings`` and the two worker fields are for a passthrough after
    the page jobs ran (the min_ratio floor): the report still says where
    the page jobs ran and under which cap (_run_location_warnings).

    A size gate skips verification. A whole-file passthrough preserves
    signed bytes. A subset rewrites the input under the signature policy.

    Delegates to ``_VerifierAggregator().skipped_result()`` so there's a
    single source of truth for the fail-closed sentinel policy. Without
    this, the hand-rolled VerifierResult here and the one returned by
    ``skipped_result()`` can drift (ocr_levenshtein=0.0 vs 1.0 — one is
    fail-open, one fail-closed).
    """
    import hashlib

    # Local import to avoid circular import at module load: engine.verifier
    # imports from hankpdf.types, and this module re-exports from types.
    from hankpdf.audit import resolve_build_info
    from hankpdf.engine.verifier import _VerifierAggregator
    from hankpdf.types import _new_correlation_id

    sha = hashlib.sha256(input_data).hexdigest()
    out_data = input_data if output_data is None else output_data
    signature_state = _signature_state(tri, rewritten=output_data is not None)
    warnings: tuple[str, ...] = (warning_code,)
    if output_data is None and tri.is_certified_signature:
        warnings = (*warnings, "certified-signature-preserved")
    if output_data is not None:
        warnings = (warning_code, "passthrough-page-subset", *extra_warnings)
    return CompressReport(
        status="passed_through",
        exit_code=2,  # EXIT_NOOP_PASSTHROUGH per cli.main
        input_bytes=len(input_data),
        output_bytes=len(out_data),
        ratio=1.0,
        pages=pages,
        wall_time_ms=wall_ms,
        engine="mrc",
        engine_version=__engine_version__,
        verifier=_VerifierAggregator().skipped_result(),
        input_sha256=sha,
        output_sha256=hashlib.sha256(out_data).hexdigest() if output_data is not None else sha,
        canonical_input_sha256=None,
        warnings=(*warnings, *run_warnings),
        strips=strips,
        reason=reason,
        build_info=resolve_build_info(),
        correlation_id=correlation_id if correlation_id is not None else _new_correlation_id(),
        signature_state=signature_state,
        signature_invalidated=signature_state
        in ("invalidated-allowed", "certified-invalidated-allowed"),
        worker_memory_cap_bytes=worker_memory_cap_bytes,
        worker_peak_rss_max_bytes=worker_peak_rss_max_bytes,
    )


#: The report code of a run whose page jobs ran in threads (HANKPDF_POOL=thread).
_THREAD_POOL_CODE: Final = "ran-in-process-thread-pool"
#: The report code of a run with max_worker_memory_mb=0 (no cap, no watchdog).
_CAP_OFF_CODE: Final = "worker-memory-cap-off"
#: The report code of a run with HANKPDF_TEST_PAGE_HOOK set (test only).
_PAGE_HOOK_CODE: Final = "ran-with-test-page-hook"

#: Every report code of a run that gives up part of the protection
#: is documented in docs/SPEC.md section 9.10. "-N" stands for a number.
_PROTECTION_CODES: Final[tuple[str, ...]] = (
    "ran-in-process-inline-below-N-pages",
    "ran-in-process-triage-inline",
    "ran-in-process-triage-worker-unavailable",
    "worker-process-unavailable-ran-in-process",
    _THREAD_POOL_CODE,
    _CAP_OFF_CODE,
    _PAGE_HOOK_CODE,
    "worker-own-session-failed",
    "W-CAPS-UNAVAILABLE",
    "W-CAPS-FAILED",
    "watchdog-sample-errors-N",
    "workers-reduced-for-memory-N-to-N",
    "W-WATCHDOG-DIED",
)


def _code_pattern(code: str) -> str:
    """Return the regex of a code template: each "-N" part matches a number."""
    return "-".join("[0-9]+" if part == "N" else _re.escape(part) for part in code.split("-"))


_PROTECTION_RE: Final = _re.compile("|".join(f"(?:{_code_pattern(c)})" for c in _PROTECTION_CODES))


def _run_location_warnings(warnings: Sequence[str]) -> tuple[str, ...]:
    """Return the warnings that name a protection state of the run (docs/SPEC.md section 9.10).

    A passthrough report keeps them: a page job that ran in the calling
    process, or without the watchdog, ran so also when the output is the
    input.
    """
    return tuple(w for w in warnings if _PROTECTION_RE.fullmatch(w))


def _enforce_input_policy(
    tri: TriageReport,
    options: CompressOptions,
    input_data: bytes,
) -> PolicyDecision:
    """Apply every safety gate that compress() enforces on the input.

    Raises the appropriate exception from the :class:`CompressError`
    hierarchy if a refusal gate is tripped. Returns a
    :class:`PolicyDecision` to signal whether the caller should
    ``PROCEED`` with the full pipeline or take the signed-PDF passthrough
    shortcut (``PASSTHROUGH_PRESERVE_SIGNATURE``). Both compress() and
    the CLI's image-export path must route through this so users get the
    same refusal behavior regardless of the chosen output format.
    """
    if tri.classification == "require-password":
        # Triage opens the input with options.password. "require-password"
        # with a password set means that the password does not open it.
        if options.password is None:
            msg = "input is encrypted; supply CompressOptions.password"
        else:
            msg = "input is encrypted and the password does not open it"
        raise EncryptedPDFError(msg)

    if tri.is_certified_signature and not options.allow_certified_invalidation:
        msg = "input carries a certifying signature; --allow-certified-invalidation required"
        raise CertifiedSignatureError(msg)

    if tri.is_signed and not tri.is_certified_signature:
        if options.preserve_signatures:
            return PolicyDecision.PASSTHROUGH_PRESERVE_SIGNATURE
        if not options.allow_signed_invalidation:
            msg = (
                "input is signed; pass --allow-signed-invalidation to recompress "
                "(invalidates signature) or --preserve-signatures to passthrough "
                "(no compression)"
            )
            raise SignedPDFError(msg)

    if options.max_pages is not None and tri.pages > options.max_pages:
        msg = (
            f"input has {tri.pages} pages; max_pages={options.max_pages} "
            "(default tightened from unlimited; pass --max-pages 100000 or "
            "set CompressOptions(max_pages=None) to relax)"
        )
        raise OversizeError(msg)

    input_mb = len(input_data) / (1024 * 1024)
    if input_mb > options.max_input_mb:
        msg = (
            f"input {input_mb:.1f} MB exceeds max_input_mb={options.max_input_mb} "
            "(default tightened from 2000.0; pass --max-input-mb 2000 to relax)"
        )
        raise OversizeError(msg)

    # Page-dimension bomb guard. Rasterize-time check_render_size catches
    # over-pixel allocations inside the worker, but a 60000x20000 pt page
    # that is empty of image content gets routed to the verbatim/passthrough
    # fast path *before* any worker is dispatched — so the rasterize guard
    # never fires. Refuse at triage time regardless of page content density.
    _enforce_page_axis_cap(input_data, options)

    return PolicyDecision.PROCEED


def _enforce_page_axis_cap(input_data: bytes, options: CompressOptions) -> None:
    """Refuse if any page's MediaBox/CropBox axis exceeds MAX_PAGE_AXIS_PT.

    Walks pikepdf-parsed pages once; the open is cheap because triage has
    already validated the document. Uses CropBox when present (visible
    region) and falls back to MediaBox; either axis exceeding the cap
    triggers a :class:`DecompressionBombError`.
    """
    try:
        with pikepdf.open(io.BytesIO(input_data), password=options.password or "") as pdf:
            for idx, page in enumerate(pdf.pages):
                box = page.obj.get("/CropBox") or page.obj.get("/MediaBox")
                if box is None:
                    continue
                try:
                    coords = [float(v) for v in box]  # type: ignore[attr-defined]
                except (TypeError, ValueError):
                    continue
                if len(coords) < 4:
                    continue
                width = abs(coords[2] - coords[0])
                height = abs(coords[3] - coords[1])
                if width > MAX_PAGE_AXIS_PT or height > MAX_PAGE_AXIS_PT:
                    msg = (
                        f"page {idx + 1} declares {width:.0f}x{height:.0f} pt "
                        f"(MediaBox/CropBox); axis cap is {MAX_PAGE_AXIS_PT:.0f} pt "
                        f"(200 in). Refusing as a decompression-bomb candidate."
                    )
                    raise DecompressionBombError(msg)
    except pikepdf.PasswordError as e:
        # pikepdf.PasswordError is not a pikepdf.PdfError. Triage refuses a
        # wrong password first; this keeps the error typed if it gets here.
        msg = "input is encrypted and the password does not open it"
        raise EncryptedPDFError(msg) from e
    except pikepdf.PdfError as e:
        # Triage already accepted the document; if pikepdf can't reopen
        # it here, surface as CorruptPDFError so callers see a structured
        # exit code (13) rather than EXIT_ENGINE_ERROR=30.
        msg = f"unable to inspect page dimensions: {e}"
        raise CorruptPDFError(msg) from e


def _mrc_compose(
    raster: Any,
    mask: Any,
    width_pt: float,
    height_pt: float,
    bg_target_dpi: float,
    source_dpi: float,
    *,
    bg_codec: Literal["jpeg", "jpeg2000"] = "jpeg",
    bg_jpeg_quality: int = 45,
    bg_subsampling: int = 0,
    force_grayscale: bool = False,
    background: Any = None,
    pictures: Sequence[Any] = (),
    ink_layers: Sequence[Any] = (),
    jpeg_encoder: Literal["auto", "pillow"] = "auto",
) -> bytes:
    """MRC composition helper (Task 4a).

    ``background`` is a background layer the router already built; None
    builds it here. ``pictures`` are cropped picture images (PlacedPicture).
    ``ink_layers`` are the ink-colour masks (InkLayer); empty paints
    ``mask`` in one colour. The background is grey when the background
    image itself has no colour: the colour of the ink is in the masks.
    """
    from hankpdf.engine.background import extract_background
    from hankpdf.engine.compose import compose_mrc_page
    from hankpdf.engine.foreground import extract_foreground, is_effectively_monochrome

    # Each ink layer already has its paint colour. Only the single-mask
    # fallback needs the median of the RGB samples under the mask.
    ink_color = (
        ink_layers[0].color if ink_layers else extract_foreground(raster, mask=mask).ink_color
    )
    bg = (
        background
        if background is not None
        else extract_background(
            raster,
            mask=mask,
            source_dpi=source_dpi,
            target_dpi=bg_target_dpi,
        )
    )
    bg_color_mode: Literal["rgb", "grayscale"] = (
        "grayscale" if (force_grayscale or is_effectively_monochrome(bg)) else "rgb"
    )
    return compose_mrc_page(
        foreground=mask,
        foreground_color=ink_color,
        mask=mask,
        background=bg,
        page_width_pt=width_pt,
        page_height_pt=height_pt,
        bg_color_mode=bg_color_mode,
        bg_codec=bg_codec,
        bg_jpeg_quality=bg_jpeg_quality,
        bg_subsampling=bg_subsampling,
        pictures=pictures,
        ink_layers=ink_layers,
        jpeg_encoder=jpeg_encoder,
    )


def _sentinel_verdict() -> Any:
    """Return the verdict of a page that the verifier did not check (skip_verify)."""
    from hankpdf.engine.verifier import PageVerdict as _PageVerdict

    return _PageVerdict(
        page_index=-1,
        passed=True,  # don't add to failing_pages
        lev=1.0,  # sentinel: max drift
        ssim_global=0.0,
        ssim_tile_min=0.0,
        digits_match=False,
        color_preserved=False,
    )


def _unchanged_verdict(options: CompressOptions) -> Any:
    """Return the verdict of a page whose output is the input page itself.

    Under --verify these are the true values for identical pages, not
    sentinels: the output renders exactly as the input.
    """
    if options.skip_verify:
        return _sentinel_verdict()
    from hankpdf.engine.verifier import PageVerdict as _PageVerdict

    return _PageVerdict(
        page_index=-1,
        passed=True,
        lev=0.0,
        ssim_global=1.0,
        ssim_tile_min=1.0,
        digits_match=True,
        color_preserved=True,
    )


def _inplace_page_pdf(page_pdf: bytes, updates: tuple[Any, ...]) -> bytes:
    """Return the one-page slice with the in-place records applied (worker only)."""
    from hankpdf.engine.inplace import apply_image_updates

    with pikepdf.open(io.BytesIO(page_pdf)) as pdf:
        apply_image_updates(pdf, {0: updates})
        return save_pdf(pdf)


@_dc
class _SourceOCR:
    """Mode-DPI words for one source page. Each view retains empty readings as well."""

    content_words: Sequence[WordBox] | None = None
    content_raster_size: tuple[int, int] = (0, 0)
    verifier_words: Sequence[WordBox] | None = None


def _source_has_no_annotations(page_pdf: bytes) -> bool:
    """Ask the renderer whether annotation drawing can change this source raster."""
    from pypdfium2 import PdfiumError
    from pypdfium2 import raw as pdfium_c

    from hankpdf.engine._pdfium import open_document

    try:
        with open_document(page_pdf) as doc:
            page = doc[0]
            try:
                return bool(pdfium_c.FPDFPage_GetAnnotCount(page) == 0)
            finally:
                page.close()
    except (PdfiumError, IndexError):
        # The verifier already has the rendered image and can read it directly.
        return False


def _verify_assembled_page(winput: _WorkerInput, page_pdf: bytes) -> tuple[Any, list[str]]:
    """Score the replacement that survived the document vote on this page."""
    warnings = list(_WORKER_BOOT_WARNINGS)
    verdict = _verify_inplace_page(winput, page_pdf, warnings, _SourceOCR())
    return verdict, warnings


def _verify_inplace_page(
    winput: _WorkerInput, out_pdf: bytes, warnings: list[str], source_ocr: _SourceOCR
) -> Any:
    """Verify each mode-DPI raster with Tesseract words read from its matching view.

    An OCR result with replaced bytes adds its page warning to ``warnings``.
    """
    from hankpdf.engine.ocr import add_ocr_warnings, tesseract_word_boxes
    from hankpdf.engine.rasterize import rasterize_page
    from hankpdf.engine.verifier import (
        _DEFAULT_TILE_SSIM_FLOOR_SAFE,
        _DEFAULT_TILE_SSIM_FLOOR_STANDARD,
        verify_single_page,
    )

    options = winput.options
    check_abort()
    if not _raster_fits(winput, winput.mode_dpi):
        # The page is not changed without the check that --verify orders.
        raise _raster_over_cap_error(winput, winput.mode_dpi, "verifier")
    before = rasterize_page(winput.input_page_pdf, page_index=0, dpi=winput.mode_dpi)
    after = rasterize_page(out_pdf, page_index=0, dpi=winput.mode_dpi)
    words_in = source_ocr.verifier_words
    if words_in is None:
        if (
            source_ocr.content_words is not None
            and source_ocr.content_raster_size == before.size
            and _source_has_no_annotations(winput.input_page_pdf)
        ):
            words_in = source_ocr.content_words
        else:
            words_in = tesseract_word_boxes(
                before,
                language=options.ocr_language,
                timeout_seconds=options.per_page_timeout_seconds,
            )
        source_ocr.verifier_words = words_in
    words_out = tesseract_word_boxes(
        after, language=options.ocr_language, timeout_seconds=options.per_page_timeout_seconds
    )
    add_ocr_warnings(warnings, winput.page_index + 1, words_in, words_out)
    return verify_single_page(
        input_raster=before,
        output_raster=after,
        input_ocr_text=" ".join(b.text for b in words_in),
        output_ocr_text=" ".join(b.text for b in words_out),
        lev_ceiling=winput.lev_ceiling,
        ssim_floor=winput.ssim_floor,
        tile_ssim_floor=(
            _DEFAULT_TILE_SSIM_FLOOR_SAFE if winput.is_safe else _DEFAULT_TILE_SSIM_FLOOR_STANDARD
        ),
        check_color_preserved=not options.force_monochrome,
    )


def _plan_inplace(winput: _WorkerInput) -> Any:
    """Return the in-place records of the page (an InplacePageResult). Worker only."""
    from hankpdf.engine.inplace import plan_inplace_page

    check_abort()
    return plan_inplace_page(winput.input_page_pdf, winput.inplace_settings)


def _kept_page_ocr(winput: _WorkerInput, source_ocr: _SourceOCR) -> tuple[list[str], Any]:
    """Return the --ocr warnings and the OCR overlay of a page that is kept (in place or verbatim).

    Worker only. A kept page keeps its content stream. With ``ocr=True``
    and no text layer that passes the quality check, the worker renders
    the page (its slice, at the mode DPI, without the annotations, as a
    rebuilt page is rendered) and runs Tesseract on it. The words go back
    to the parent as an OcrOverlay (hankpdf.engine.text_overlay), which
    adds them as an invisible text layer before the page content. No
    overlay, and a page warning with the reason, when the slice is not
    proved to draw the page as the document does, when the raster is over
    the memory cap of the run, or when OCR finds no word. A page whose
    text layer fails the check keeps that layer: the overlay can only add
    text (``page-N-ocr-text-added-over-poor-native-text``).
    """
    if not winput.options.ocr:
        return [], None
    from hankpdf.engine.ocr import add_ocr_warnings, tesseract_word_boxes
    from hankpdf.engine.rasterize import rasterize_page
    from hankpdf.engine.text_layer import extract_native_word_boxes, is_native_text_decent
    from hankpdf.engine.text_overlay import make_overlay

    n = winput.page_index + 1
    width_pt, height_pt = winput.page_size
    boxes = extract_native_word_boxes(
        winput.input_page_pdf,
        page_index=0,
        raster_width_px=max(1, round(width_pt)),
        raster_height_px=max(1, round(height_pt)),
    )
    if boxes and is_native_text_decent(boxes):
        return [], None
    if not winput.context_complete:
        # The slice can draw a layer that the document hides: OCR of its
        # render could add text that the page does not show.
        return [f"page-{n}-ocr-text-not-added-page-kept-drawing-context-unknown"], None
    if not _raster_fits(winput, winput.mode_dpi):
        return [f"page-{n}-ocr-text-not-added-page-kept-raster-over-memory-cap"], None
    check_abort()
    if source_ocr.content_words is None:
        raster = rasterize_page(
            winput.input_page_pdf, page_index=0, dpi=winput.mode_dpi, draw_annotations=False
        )
        source_ocr.content_words = tesseract_word_boxes(
            raster,
            language=winput.options.ocr_language,
            timeout_seconds=winput.options.per_page_timeout_seconds,
        )
        source_ocr.content_raster_size = raster.size
    warnings: list[str] = []
    add_ocr_warnings(warnings, n, source_ocr.content_words)
    overlay = make_overlay(
        source_ocr.content_words, source_ocr.content_raster_size, float(winput.mode_dpi)
    )
    if overlay is None:
        warnings.append(f"page-{n}-ocr-text-not-added-page-kept-no-words-found")
    elif boxes:
        warnings.append(f"page-{n}-ocr-text-added-over-poor-native-text")
    return warnings, overlay


def _verbatim_page_result(
    winput: _WorkerInput, warnings: list[str], boot_warnings: tuple[str, ...], t0: float
) -> _PageResult:
    """Return the result of a page that is in the output unchanged (in-place path off)."""
    ocr_warnings, overlay = _kept_page_ocr(winput, _SourceOCR())
    return _PageResult(
        page_index=winput.page_index,
        composed_bytes=b"",
        strategy_name="already_optimized",
        verdict=_unchanged_verdict(winput.options),
        per_page_warnings=(*warnings, *ocr_warnings, *boot_warnings),
        ocr_overlay=overlay,
        # The page's own bytes: the slice without the drawing context.
        input_bytes=winput.page_bytes,
        output_bytes=winput.page_bytes,
        ratio=1.0,
        worker_wall_ms=int((time.monotonic() - t0) * 1000),
    )


def _inplace_page_result(
    winput: _WorkerInput,
    *,
    warnings: list[str],
    boot_warnings: tuple[str, ...],
    t0: float,
    inplace: Any = None,
    candidate: str = "",
    floor_fallback: str = "",
    source_ocr: _SourceOCR | None = None,
) -> _PageResult:
    """Return the result of a page that takes the in-place path.

    The page keeps its content stream; only image streams change. When no
    image changes, the page is verbatim (``already_optimized``). The size
    guard is per image: a record replaces an image only with a smaller
    stream. ``page-N-kept-verbatim-not-smaller`` marks a page where an
    image was re-encoded but no result was smaller.
    """
    from hankpdf.engine.inplace import KEEP_NOT_SMALLER

    i = winput.page_index
    options = winput.options
    # The OCR overlay is read from the source slice: every outcome below
    # keeps the page's content stream, and the in-place checks run on the
    # page without the overlay (the parent adds it at assembly).
    if source_ocr is None:
        source_ocr = _SourceOCR()
    ocr_warnings, overlay = _kept_page_ocr(winput, source_ocr)
    warnings.extend(ocr_warnings)
    if inplace is None:
        inplace = _plan_inplace(winput)
    for code in _scan_cause_warnings(i, inplace.incomplete_causes):
        if code not in warnings:
            warnings.append(code)
    saved = inplace.bytes_saved()
    changed = saved > 0
    if not changed and any(u.reason == KEEP_NOT_SMALLER for u in inplace.updates):
        warnings.append(f"page-{i + 1}-kept-verbatim-not-smaller")
    # The last check (hankpdf.engine.drift): a page on which an image
    # changed its pixels (a lossy form or a new pixel size) is compared
    # with its source; a page that lost its ink or does not follow the
    # source stays verbatim. Lossless replacements decode to the source.
    inplace_pdf: bytes | None = None
    if changed and any(u.changes_pixels for u in inplace.updates):
        from hankpdf.engine.drift import inplace_page_refusal

        check_abort()
        inplace_pdf = _inplace_page_pdf(winput.input_page_pdf, inplace.updates)
        refusal = inplace_page_refusal(
            page_number=i + 1,
            source_pdf=winput.input_page_pdf,
            inplace_pdf=inplace_pdf,
            page_size=winput.page_size,
        )
        if refusal:
            from hankpdf.engine.inplace import refused_records

            return _PageResult(
                page_index=i,
                composed_bytes=b"",
                strategy_name="already_optimized",
                verdict=_unchanged_verdict(options),
                per_page_warnings=(*warnings, refusal, *boot_warnings),
                input_bytes=winput.page_bytes,
                output_bytes=winput.page_bytes,
                ratio=1.0,
                worker_wall_ms=int((time.monotonic() - t0) * 1000),
                # The page is in the output unchanged, so it votes against
                # every change of the images it draws: each replace record
                # becomes keep (page-check-refused), and keep wins in the
                # parent. A refused page that sent nothing let another
                # page's record change the image it draws.
                image_updates=refused_records(inplace.updates),
                candidate_winner="verbatim" if candidate else "",
                quality_floor_fallback="verbatim" if floor_fallback else "",
                ocr_overlay=overlay,
            )
    if not changed:
        verdict = _unchanged_verdict(options)
    elif options.skip_verify:
        verdict = _sentinel_verdict()
    else:
        verdict = _verify_inplace_page(
            winput,
            inplace_pdf
            if inplace_pdf is not None
            else _inplace_page_pdf(winput.input_page_pdf, inplace.updates),
            warnings,
            source_ocr,
        )
    in_bytes = winput.page_bytes
    out_bytes = in_bytes - saved
    check_abort()
    return _PageResult(
        page_index=i,
        composed_bytes=b"",
        strategy_name="in_place" if changed else "already_optimized",
        verdict=verdict,
        per_page_warnings=tuple(warnings) + boot_warnings,
        input_bytes=in_bytes,
        output_bytes=out_bytes,
        ratio=in_bytes / max(1, out_bytes),
        worker_wall_ms=int((time.monotonic() - t0) * 1000),
        image_updates=tuple(inplace.updates),
        candidate_winner=candidate if changed or not candidate else "verbatim",
        quality_floor_fallback=floor_fallback,
        ocr_overlay=overlay,
    )


def _vote_on_shared_images(
    input_data: bytes,
    *,
    options: CompressOptions,
    image_updates_by_index: dict[int, tuple[Any, ...]],
    selected: Sequence[int],
    strategy_by_index: dict[int, str],
    rebuilt: set[int],
    records_dropped: set[int],
    reach: Any,
    strategy_counts: dict[str, int],
    verbatim_pages: set[int],
    warnings_list: list[str],
    deadline: float | None,
) -> dict[int, tuple[Any, ...]]:
    """Return the image records with every change that an output page did not accept as keep.

    As in hankpdf.engine.inplace.veto_unaccepted, a
    shared image object changes only when every output page that reaches
    it is an in-place page that sent a replace record for it. A page whose
    replace records are all turned to keep is in the output unchanged: it
    is counted as verbatim (``already_optimized``), so the report is true
    for every page. Parent only; it reads each image object once.
    """
    for i in records_dropped:
        if strategy_by_index[i] == "in_place":
            strategy_counts["in_place"] -= 1
            strategy_counts["already_optimized"] += 1
            verbatim_pages.add(i)
    if records_dropped:
        warnings_list.append(f"in-place-records-over-budget-{len(records_dropped)}")
    if not image_updates_by_index:
        return image_updates_by_index
    from hankpdf.engine.inplace import KEEP_REACH_UNKNOWN, veto_unaccepted

    accepted = {i for i, s in strategy_by_index.items() if s == "in_place"} - records_dropped
    reachers = None
    if reach is not None and reach.kept is not None and reach.rebuilt is not None:
        rebuilt_pages = frozenset(rebuilt)

        def reachers(og: tuple[int, int]) -> set[int]:
            return set(reach.pages_reaching(og, rebuilt_pages))

    with pikepdf.open(io.BytesIO(input_data), password=options.password or "") as pdf:
        voted, vetoed = veto_unaccepted(
            pdf,
            image_updates_by_index,
            accepted=accepted,
            reachers=reachers,
            output_pages=selected,
            deadline=deadline,
        )
    if any(u.reason == KEEP_REACH_UNKNOWN for records in voted.values() for u in records):
        warnings_list.append("in-place-shared-reach-unknown-images-kept")
    for i in sorted(vetoed):
        if i not in accepted:
            continue  # a refused page: its own warning says it is unchanged
        warnings_list.append(f"page-{i + 1}-in-place-images-kept-shared")
        if not any(u.decision == "replace" for u in voted[i]):
            strategy_counts["in_place"] -= 1
            strategy_counts["already_optimized"] += 1
            verbatim_pages.add(i)
    return voted


def _scan_cause_warnings(page_index: int, causes: tuple[str, ...]) -> list[str]:
    return [f"page-{page_index + 1}-geometry-scan-cause-{cause}" for cause in causes]


def _raster_over_cap_warnings(page_index: int, *, scan_incomplete: bool) -> list[str]:
    """Return the page warnings of a page that the memory guard kept in place."""
    out = (
        [f"page-{page_index + 1}-geometry-scan-incomplete-no-downsampling"]
        if scan_incomplete
        else []
    )
    out.append(f"page-{page_index + 1}-raster-over-memory-cap-kept-in-place")
    return out


def _process_single_page(winput: _WorkerInput) -> _PageResult:  # noqa: PLR0911 - one return per page fate
    """Run the full per-page pipeline on a single-page PDF slice.

    This function runs in a worker process when parallelism is enabled, or
    inline in the main process for small jobs / serial mode. It takes ONLY
    its own single-page PDF (not the whole source) so worker memory stays
    bounded to one page's raster + compose buffers.

    Imports are function-local so worker processes don't pay the engine
    import cost until they actually run (pool startup is cheap).
    """
    import contextlib

    from hankpdf.engine.compose import (
        compose_blank_page,
        compose_photo_only_page,
        compose_text_only_page,
        crop_pictures,
        reset_fallbacks,
        reset_jpeg_encoder_counts,
        take_fallbacks,
        take_jpeg_encoder_counts,
    )
    from hankpdf.engine.foreground import (
        extract_foreground,
        is_effectively_monochrome,
    )
    from hankpdf.engine.ink import grey_layers
    from hankpdf.engine.mask import build_mask, median_glyph_height_px
    from hankpdf.engine.ocr import add_ocr_warnings, tesseract_word_boxes
    from hankpdf.engine.rasterize import rasterize_page
    from hankpdf.engine.render_plan import small_print_action, small_print_rule_applies
    from hankpdf.engine.strategy import (
        BACKGROUND_ROUTES,
        FLAT_PAPER_ROUTES,
        PageStrategy,
        route_page,
    )
    from hankpdf.engine.text_layer import add_text_layer
    from hankpdf.engine.verifier import (
        _DEFAULT_TILE_SSIM_FLOOR_SAFE,
        _DEFAULT_TILE_SSIM_FLOOR_STANDARD,
        _page_has_color,
        verify_single_page,
    )

    _worker_t0 = time.monotonic()
    # Cooperative-abort check (Task 8): bail before any work begins.
    check_abort()
    # Drain boot warnings (e.g., W-CAPS-UNAVAILABLE, W-CAPS-FAILED) that
    # the worker accumulated in _init_worker. One worker may process
    # many pages; only include boot warnings on the FIRST page result
    # to avoid duplication. We track this with a worker-local "drained"
    # flag.
    _boot_warnings: tuple[str, ...] = ()
    global _WORKER_BOOT_WARNINGS_DRAINED
    if not _WORKER_BOOT_WARNINGS_DRAINED:
        _boot_warnings = tuple(_WORKER_BOOT_WARNINGS)
        _WORKER_BOOT_WARNINGS_DRAINED = True
    i = winput.page_index
    width_pt, height_pt = winput.page_size
    options = winput.options
    is_safe = winput.is_safe
    lev_ceiling = winput.lev_ceiling
    ssim_floor = winput.ssim_floor
    warnings: list[str] = []

    # ── Page fate ────────────────────────────────────────────────────
    # The in-place path (hankpdf.engine.inplace) keeps the page's content
    # stream and recompresses its image streams where they sit. It takes:
    #   - a page that the per-page gate did not call MRC-worthy (too few
    #     image bytes): it can still hold a large photo;
    #   - a page that paints visible text, a path or a shading. In fast
    #     mode a requested size reduction can also admit a rebuilt page.
    #     Standard and safe keep pages whose content scan is incomplete;
    #   - in every mode, an image-only page whose images are all 1-bit: a
    #     bitonal scan has nothing to gain from MRC, and re-binarizing it
    #     changes glyph edges (lossless JBIG2 in place, else verbatim).
    # Any other image-only page keeps the MRC path. A user flag that orders
    # a rebuilt output (per_page_gate.rasterize_requested: strip the text
    # layer, re-OCR, monochrome, legal codec) wins over all of this: every
    # page then takes the full pipeline, as before the in-place path.
    from hankpdf.engine.per_page_gate import rasterize_requested

    forced_raster = rasterize_requested(options)
    inplace_enabled = winput.inplace_settings is not None and not forced_raster
    if not winput.context_complete:
        # The parent could not prove that the slice draws this page as the
        # whole document draws it (hankpdf.engine.page_slice: the optional
        # content could not be read within its bound, or the copy dropped a
        # reference that pdfium draws through). A rebuilt page could bake a
        # hidden layer into its image. The in-place path is not used either:
        # its last check (hankpdf.engine.drift) and its verifier render this
        # same slice, so they would compare against a drawing that is not the
        # document's. The page stays verbatim.
        if forced_raster:
            # The options order a rebuilt page: the source page cannot take
            # its place (the same rule as a refusal of the last check).
            if not options.accept_drift:
                msg = (
                    f"page {i + 1}: the page slice may not draw the page as the whole "
                    "document draws it (its optional content could not be read within its "
                    "bound, or the page refers to an object that the slice cannot hold), so a "
                    "rebuilt page could show a hidden layer, and the options order a rebuilt "
                    "page. Set accept_drift (--accept-drift) to rebuild the page from that slice."
                )
                raise ContentDriftError(msg)
            warnings.append(f"page-{i + 1}-drawing-context-unknown-accepted")
        else:
            warnings.append(f"page-{i + 1}-drawing-context-unknown-kept-verbatim")
            return _verbatim_page_result(winput, warnings, _boot_warnings, _worker_t0)
    if not winput.mrc_worthy and not forced_raster:
        if inplace_enabled:
            return _inplace_page_result(
                winput, warnings=warnings, boot_warnings=_boot_warnings, t0=_worker_t0
            )
        # In-place off (a caller that built the worker input without
        # settings): the old verbatim copy of the page.
        return _verbatim_page_result(winput, warnings, _boot_warnings, _worker_t0)

    # --- Render plan, made here in the worker ---
    # The content-stream scan runs inside the worker, where the memory cap,
    # the RSS watchdog and the per-page timeout apply. Its work is bounded
    # by the scan budgets in hankpdf.engine.geometry.
    check_abort()
    _page_plan = _plan_page_in_worker(winput)
    plan = _page_plan.plan
    _candidate_inplace: Any = None
    if inplace_enabled and _page_plan.all_images_bitonal:
        return _inplace_page_result(
            winput, warnings=warnings, boot_warnings=_boot_warnings, t0=_worker_t0
        )
    if inplace_enabled and (_page_plan.has_visible_marks or _page_plan.incomplete_causes):
        # Without a minimum savings request, preserve visible marks directly.
        # Fast mode can weigh two candidates only when it knows the shared cost.
        if options.mode != "fast" or winput.shared_bytes is None or options.min_ratio <= 1.0:
            if _page_plan.incomplete_causes:
                warnings.append(f"page-{i + 1}-geometry-scan-incomplete-no-downsampling")
            return _inplace_page_result(
                winput, warnings=warnings, boot_warnings=_boot_warnings, t0=_worker_t0
            )
        _candidate_inplace = _plan_inplace(winput)
    elif inplace_enabled:
        # An image-only page that is not bitonal: plan the in-place result
        # too, and keep the smaller page at the end (candidate choice). The
        # in-place plan holds only encoded streams: its decoded images are
        # gone before the MRC raster below is made.
        _candidate_inplace = _plan_inplace(winput)
    if _page_plan.has_form_fields:
        # pdfium's render (rasterize_page) has no form environment, so it
        # does not draw a form field: a rebuilt page would lose the filled
        # values. The page keeps its content and its live fields (in place,
        # or verbatim when the in-place path is off).
        if not forced_raster:
            warnings.append(f"page-{i + 1}-form-fields-kept-page-not-rebuilt")
            if inplace_enabled:
                return _inplace_page_result(
                    winput,
                    warnings=warnings,
                    boot_warnings=_boot_warnings,
                    t0=_worker_t0,
                    inplace=_candidate_inplace,
                )
            return _verbatim_page_result(winput, warnings, _boot_warnings, _worker_t0)
        # An option orders a rebuilt page. The source page cannot take its
        # place (it keeps what the option removes), so the run stops, as
        # for a rebuilt page that the last check refuses. With accept_drift
        # the page is rebuilt and its fields stay live annotations over it.
        if not options.accept_drift:
            msg = (
                f"page {i + 1}: the page has form fields, which a rebuilt page cannot draw, "
                "and the options order a rebuilt page, so the source page cannot take its "
                "place. Set accept_drift (--accept-drift) to rebuild the page and keep the "
                "fields as live form fields over it."
            )
            raise ContentDriftError(msg)
        warnings.append(f"page-{i + 1}-form-fields-kept-on-rebuilt-page-accepted")
    if _page_plan.incomplete_causes:
        warnings.append(f"page-{i + 1}-geometry-scan-incomplete-using-mode-dpi")
        warnings.extend(_scan_cause_warnings(i, _page_plan.incomplete_causes))
    # Annotations stay annotations in the output, so the rasters leave them
    # out: they are not baked into the image layers and not drawn twice.
    # No annotation is flattened into the image.
    draw_annotations = False

    # --- Memory guard: no raster above the cap of the run ---
    # Before the first raster, both rasters that the rebuilt page needs are
    # checked: the page raster at the planned DPI and, under --verify, the
    # verifier raster at the mode DPI. When one is over the cap and no
    # option orders a rebuilt page, the page keeps its in-place result (the
    # in-place path renders no whole page; its render checks are bounded to
    # 16 Mpx). An ordered rebuild, or the in-place path off, stops the run.
    work_dpi = plan.render_dpi  # the DPI of `raster`; the escalation below raises it
    _guarded = [(work_dpi, "page")]
    if not options.skip_verify:
        _guarded.append((float(winput.mode_dpi), "verifier"))
    _over = next(((d, what) for d, what in _guarded if not _raster_fits(winput, d)), None)
    if _over is not None:
        if inplace_enabled:
            return _inplace_page_result(
                winput,
                warnings=_raster_over_cap_warnings(
                    i, scan_incomplete=bool(_page_plan.incomplete_causes)
                ),
                boot_warnings=_boot_warnings,
                t0=_worker_t0,
                inplace=_candidate_inplace,
            )
        raise _raster_over_cap_error(winput, *_over)

    # --- Rasterize input at the planned DPI, build the mask ---
    check_abort()  # heavy raster allocation — bail if parent watchdog signaled
    raster = rasterize_page(
        winput.input_page_pdf,
        page_index=0,
        dpi=work_dpi,
        password=None,
        draw_annotations=draw_annotations,
    )
    mask = build_mask(raster, dpi=work_dpi)

    # --- Mask-resolution rule (ARCHITECTURE 4.3.3 step 2) ---
    # Only for an image-only page rendered below the mode DPI. It runs
    # before the text layer and OCR, so word boxes are measured on the
    # raster that the page is finally composed from.
    small_print_continuous_tone = False
    if small_print_rule_applies(plan, mode_dpi=winput.mode_dpi):
        _action = small_print_action(median_glyph_height_px(mask), can_escalate=True)
        if _action == "escalate" and plan.escalated_dpi is not None:
            if not _raster_fits(winput, plan.escalated_dpi):
                if inplace_enabled:
                    del raster, mask
                    return _inplace_page_result(
                        winput,
                        warnings=_raster_over_cap_warnings(
                            i, scan_incomplete=bool(_page_plan.incomplete_causes)
                        ),
                        boot_warnings=_boot_warnings,
                        t0=_worker_t0,
                        inplace=_candidate_inplace,
                    )
                raise _raster_over_cap_error(winput, plan.escalated_dpi, "escalated page")
            check_abort()  # second raster allocation
            base_raster, base_mask, base_dpi = raster, mask, work_dpi
            work_dpi = plan.escalated_dpi
            raster = rasterize_page(
                winput.input_page_pdf,
                page_index=0,
                dpi=work_dpi,
                password=None,
                draw_annotations=draw_annotations,
            )
            mask = build_mask(raster, dpi=work_dpi)
            if work_dpi >= plan.mode_render_dpi(winput.mode_dpi):
                # The escalated render is the old resolution: keep it. (The
                # plan's DPI values are render units: /UserUnit raises them.)
                _action = "keep"
            else:
                _action = small_print_action(median_glyph_height_px(mask), can_escalate=False)
            if _action == "continuous_tone":
                # One continuous-tone image at native resolution, from the
                # base raster (the escalated raster is not downsampled).
                raster, mask, work_dpi = base_raster, base_mask, base_dpi
            del base_raster, base_mask
        if _action == "continuous_tone":
            small_print_continuous_tone = True
            warnings.append(f"page-{i + 1}-small-print-kept-continuous-tone")

    # --- Verifier raster ---
    # The verifier does not depend on the plan: it compares the input and
    # the output both rendered at the mode DPI. The input is rendered again
    # only when the plan rendered it at another DPI. Input OCR then runs on
    # this raster too, so both OCR passes see the same resolution.
    verify_raster = raster
    if not options.skip_verify and work_dpi != winput.mode_dpi:
        if not _raster_fits(winput, winput.mode_dpi):
            raise _raster_over_cap_error(winput, winput.mode_dpi, "verifier")
        check_abort()  # extra raster allocation for the verifier
        verify_raster = rasterize_page(
            winput.input_page_pdf,
            page_index=0,
            dpi=winput.mode_dpi,
            password=None,
            draw_annotations=draw_annotations,
        )
    ocr_raster = verify_raster

    # ── Text-layer policy (see CompressOptions docstring) ────────────────
    # Defaults: preserve any usable upstream text layer. --ocr fills gaps
    # via Tesseract. --strip-text-layer disables both. --re-ocr forces
    # Tesseract even when native is good.
    # open_document releases the slice when the block ends; a bare
    # PdfDocument keeps it alive after close() (hankpdf.engine._pdfium).
    from hankpdf.engine._pdfium import open_document

    with open_document(winput.input_page_pdf) as _doc:
        _tp = _doc[0].get_textpage()
        try:
            _native_text = _tp.get_text_range()
        finally:
            _tp.close()
    _has_native_text = bool(_native_text and _native_text.strip())
    if _has_native_text and winput.optional_content:
        # pdfium's text extraction also reads the text of a layer that the
        # document hides. A rebuilt page shows the default view only, so its
        # text layer must not hold text that the page does not show: the
        # native text is not copied and not used as the verifier's reference.
        # OCR of the rendered page (--ocr, or the verifier) reads what shows.
        _has_native_text = False
        warnings.append(f"page-{i + 1}-native-text-not-copied-optional-content")

    # Pre-load native word boxes (cheap) so the quality heuristic + the
    # decision below have data to work with. Skip entirely if the user
    # explicitly opted out via --strip-text-layer or --re-ocr.
    word_boxes: list[Any] = []
    # Pixel size of the raster that word_boxes are measured on.
    word_boxes_size: tuple[int, int] = raster.size
    _native_decent = False
    if _has_native_text and not options.strip_text_layer and not options.re_ocr:
        from hankpdf.engine.text_layer import (
            extract_native_word_boxes as _extract_native,
        )
        from hankpdf.engine.text_layer import is_native_text_decent

        _native_boxes = _extract_native(
            winput.input_page_pdf,
            page_index=0,
            raster_width_px=raster.size[0],
            raster_height_px=raster.size[1],
        )
        if _native_boxes:
            _native_decent = is_native_text_decent(_native_boxes)
            # Without --ocr nothing replaces the layer, so it is copied as it
            # is: the quality check only decides whether Tesseract replaces it.
            if _native_decent or not options.ocr:
                word_boxes = _native_boxes
            elif options.ocr:
                # Native exists but is garbage; we'll let the Tesseract path
                # below produce fresh word boxes and ignore _native_boxes.
                warnings.append(f"page-{i + 1}-native-text-quality-poor-using-tesseract")

    # Tesseract input OCR runs when:
    #   - native unusable AND user wants searchability (--ocr OR --re-ocr), OR
    #   - native unusable AND verifier runs (needs comparable input text), OR
    #   - --re-ocr is set (always replace native with Tesseract).
    _need_tesseract_for_text_layer = (
        not options.strip_text_layer
        and not word_boxes
        and (bool(options.ocr) or bool(options.re_ocr))
    )
    _need_tesseract_for_verifier = (not options.skip_verify) and not _has_native_text
    need_input_ocr = _need_tesseract_for_text_layer or _need_tesseract_for_verifier
    source_ocr = _SourceOCR()
    _input_ocr_future: Any = None
    ocr_text: str = ""
    # ExitStack guarantees the OCR ThreadPoolExecutor's __exit__ fires on
    # any path out of this block (happy return OR exception), which drains
    # in-flight tesseract subprocess threads instead of leaking them.
    _ocr_pool: ThreadPoolExecutor | None = None
    with contextlib.ExitStack() as _ocr_stack:
        if need_input_ocr:
            _ocr_pool = ThreadPoolExecutor(max_workers=2)  # 1 for input, 1 for output
            # Register an explicit shutdown callback that cancels pending
            # futures and skips waiting. The default ExitStack + `with`
            # on a ThreadPoolExecutor invokes shutdown(wait=True,
            # cancel_futures=False) — if a Tesseract subprocess is wedged
            # (timeout kwarg saves us for normal hangs, but signals like
            # SIGSTOP can defeat it), we'd block forever on worker-pool
            # exit. cancel_futures=True tells any queued-but-unstarted
            # tasks to abandon, and wait=False doesn't block.
            # The OCR call (hankpdf/engine/ocr.py) kills its tesseract child
            # on overrun, so in-flight work almost always completes.
            # Pin to the local binding so the lambda captures a non-None
            # ThreadPoolExecutor (mypy can't narrow across the lambda).
            _pool = _ocr_pool
            _ocr_stack.callback(
                lambda: _pool.shutdown(wait=False, cancel_futures=True),
            )
            _input_ocr_future = _ocr_pool.submit(
                tesseract_word_boxes,
                ocr_raster,
                language=options.ocr_language,
                timeout_seconds=options.per_page_timeout_seconds,
            )

        # Output OCR is also still kicked off below when --verify is on; the
        # ThreadPoolExecutor for that case must exist. Create it lazily here
        # if we skipped the input-OCR submission but the verifier will need
        # an output-OCR future. (When skip_verify is True AND native text
        # supplied word_boxes, no pool at all is needed — saves a thread.)
        if _ocr_pool is None and not options.skip_verify:
            _ocr_pool = ThreadPoolExecutor(max_workers=1)
            _pool2 = _ocr_pool
            _ocr_stack.callback(
                lambda: _pool2.shutdown(wait=False, cancel_futures=True),
            )

        def _await_input_ocr() -> None:
            """Populate word_boxes + ocr_text from the background OCR future.
            No-op if already resolved or not needed."""
            nonlocal word_boxes, word_boxes_size, ocr_text, _input_ocr_future
            if _input_ocr_future is None or word_boxes:
                return
            word_boxes = _input_ocr_future.result()
            _input_ocr_future = None
            if not draw_annotations and (not options.skip_verify or work_dpi == winput.mode_dpi):
                source_ocr.content_words = word_boxes
                source_ocr.content_raster_size = ocr_raster.size
            add_ocr_warnings(warnings, i + 1, word_boxes)
            word_boxes_size = ocr_raster.size
            ocr_text = " ".join(b.text for b in word_boxes)

        # Verifier ground-truth: native text wins when present (faithful).
        # Otherwise wait on Tesseract.
        if _has_native_text:
            input_ocr_text = _native_text.strip()
        else:
            _await_input_ocr()
            input_ocr_text = ocr_text

        # --- Route (ARCHITECTURE 4.3.1; the mask was built above) ---
        # The router finds the picture regions, removes the ink inside them
        # from the mask, builds the background layer and tests it for flat
        # paper. The logic lives in hankpdf.engine.strategy.
        _route = None
        if small_print_continuous_tone:
            # The text is too small for a 1-bit mask: one continuous-tone image.
            strategy = PageStrategy.PHOTO_ONLY
        else:
            check_abort()  # region detection and background build
            _route = route_page(
                raster,
                mask=mask,
                render_dpi=work_dpi,
                bg_dpi=plan.bg_dpi,
                # Safe mode keeps the planned background resolution.
                adaptive_background=not is_safe,
            )
            strategy = _route.strategy
            mask = _route.mask
            if _route.regions.too_many:
                warnings.append(f"page-{i + 1}-too-many-picture-regions")
            if _route.ink is not None and _route.ink.too_many_groups:
                warnings.append(f"page-{i + 1}-too-many-ink-colours")

        if options.force_monochrome and _page_has_color(raster):
            warnings.append(f"page-{i + 1}-color-detected-in-monochrome-mode")

        # Defensive: the router never returns ALREADY_OPTIMIZED, and the
        # per-page mrc_worthy gate above already short-circuited any
        # verbatim page before we got here. If we ever land here, something
        # upstream is wrong; keep the AssertionError as a tripwire.
        if strategy == PageStrategy.ALREADY_OPTIMIZED:
            msg = (
                f"page {i + 1}: the router returned ALREADY_OPTIMIZED but "
                "compress() has no handler for this value."
            )
            raise AssertionError(msg)

        # --- Strategy dispatch ---
        check_abort()  # bail before strategy compose (allocation-heavy)
        _pictures = (
            crop_pictures(
                raster,
                _route.regions.boxes,
                render_dpi=work_dpi,
                target_dpi=min(float(options.photo_target_dpi) * plan.resolution_scale, work_dpi),
                page_width_pt=width_pt,
                page_height_pt=height_pt,
                force_grayscale=options.force_monochrome,
            )
            if _route is not None and strategy != PageStrategy.PHOTO_ONLY
            else []
        )
        _paper = _route.paper_color if _route is not None else None
        # One mask per ink colour. With force_monochrome each mask is painted
        # in the grey of its colour: the tones stay apart, the colour goes.
        _ink_layers = (
            (grey_layers(_route.ink.layers) if options.force_monochrome else _route.ink.layers)
            if _route is not None and _route.ink is not None
            else ()
        )
        if _paper is None and (strategy == PageStrategy.BLANK or strategy in FLAT_PAPER_ROUTES):
            msg = f"page {i + 1}: route {strategy.value} has no paper colour"
            raise AssertionError(msg)
        reset_fallbacks()
        reset_jpeg_encoder_counts()
        if strategy == PageStrategy.BLANK and _paper is not None:
            composed = compose_blank_page(
                paper_color=_paper,
                page_width_pt=width_pt,
                page_height_pt=height_pt,
            )
        elif strategy in FLAT_PAPER_ROUTES and _paper is not None:
            ink_color = (
                _ink_layers[0].color
                if _ink_layers
                else extract_foreground(raster, mask=mask).ink_color
            )
            composed = compose_text_only_page(
                mask=mask,
                foreground_color=ink_color,
                paper_color=_paper,
                page_width_pt=width_pt,
                page_height_pt=height_pt,
                pictures=_pictures,
                ink_layers=_ink_layers,
                picture_codec=winput.effective_bg_codec,  # type: ignore[arg-type]
                picture_jpeg_quality=options.target_color_quality,
                picture_subsampling=_CHROMA_TO_PIL[winput.bg_chroma_subsampling],
                jpeg_encoder=options.jpeg_encoder,
            )
        elif strategy == PageStrategy.PHOTO_ONLY:
            _photo_bg_color_mode: Literal["rgb", "grayscale"] = (
                "grayscale"
                if (options.force_monochrome or is_effectively_monochrome(raster))
                else "rgb"
            )
            composed = compose_photo_only_page(
                raster=raster,
                page_width_pt=width_pt,
                page_height_pt=height_pt,
                # Never above the page's render DPI. A small-print page keeps
                # the full render DPI so its text survives.
                target_dpi=(
                    plan.render_dpi
                    if small_print_continuous_tone
                    else min(
                        float(options.photo_target_dpi) * plan.resolution_scale, plan.render_dpi
                    )
                ),
                bg_color_mode=_photo_bg_color_mode,
                bg_codec=winput.effective_bg_codec,  # type: ignore[arg-type]
                jpeg_quality=options.target_color_quality,
                subsampling=_CHROMA_TO_PIL[winput.bg_chroma_subsampling],
                jpeg_encoder=options.jpeg_encoder,
            )
        else:  # MIXED, MIXED_AND_PICTURES
            composed = _mrc_compose(
                raster,
                mask,
                width_pt,
                height_pt,
                plan.bg_dpi,
                work_dpi,
                bg_codec=winput.effective_bg_codec,  # type: ignore[arg-type]
                bg_jpeg_quality=options.target_color_quality,
                bg_subsampling=_CHROMA_TO_PIL[winput.bg_chroma_subsampling],
                force_grayscale=(
                    options.force_monochrome or (_route is not None and not _route.background_rgb)
                ),
                background=(
                    _route.background.image
                    if _route is not None and _route.background is not None
                    else None
                ),
                pictures=_pictures,
                ink_layers=_ink_layers,
                jpeg_encoder=options.jpeg_encoder,
            )
        _jpeg_counts = take_jpeg_encoder_counts()
        # Each encoder that failed on this page and fell back (for example
        # page-3-jbig2-fallback-to-flate, page-3-mozjpeg-fallback-to-pillow).
        warnings.extend(f"page-{i + 1}-{code}" for code in take_fallbacks())
        del _pictures

        # Add a text layer whenever we have word boxes — covers both:
        #  (a) native-preserved (default when input had a usable text layer)
        #  (b) Tesseract output from --ocr / --re-ocr / poor-native fallback
        # --strip-text-layer suppresses the layer entirely.
        if not options.strip_text_layer:
            # If --ocr or --re-ocr triggered Tesseract and native didn't
            # already fill word_boxes, await the input-OCR future now.
            if not word_boxes and _need_tesseract_for_text_layer:
                _await_input_ocr()
            if word_boxes:
                check_abort()  # bail before text-layer pikepdf.save() boundary
                composed = add_text_layer(
                    composed,
                    page_index=0,
                    word_boxes=word_boxes,
                    raster_width_px=word_boxes_size[0],
                    raster_height_px=word_boxes_size[1],
                    page_width_pt=width_pt,
                    page_height_pt=height_pt,
                )

        # --- Streaming verify ---
        # When skip_verify is set, synthesize a trivially-passing verdict and
        # don't re-rasterize / re-OCR the output. Saves 2-5 s/page (Tesseract
        # runs twice per page inside the verifier otherwise).
        if options.skip_verify:
            from hankpdf.engine.verifier import PageVerdict as _PageVerdict

            verdict = _PageVerdict(
                page_index=-1,
                passed=True,  # don't add to failing_pages
                lev=1.0,  # sentinel: max drift
                ssim_global=0.0,
                ssim_tile_min=0.0,
                digits_match=False,
                color_preserved=False,
            )
        else:
            # The mode DPI, the same as verify_raster: the two compare pixel
            # for pixel, whatever DPI the plan chose.
            if not _raster_fits(winput, winput.mode_dpi):
                raise _raster_over_cap_error(winput, winput.mode_dpi, "verifier")
            output_raster = rasterize_page(
                composed,
                page_index=0,
                dpi=winput.mode_dpi,
                password=None,
                draw_annotations=draw_annotations,
            )
            # Kick off output OCR in parallel with awaiting the input OCR (if
            # we haven't already needed it). Two tesseract subprocesses run
            # concurrently inside this worker — each uses 1 thread (OMP pinned)
            # so the pair still fits in 1 CPU core's worth of work, but they
            # overlap for ~40% wall-time reduction on the OCR phase.
            if _ocr_pool is not None:
                _output_ocr_future = _ocr_pool.submit(
                    tesseract_word_boxes,
                    output_raster,
                    language=options.ocr_language,
                    timeout_seconds=options.per_page_timeout_seconds,
                )
            else:
                _output_ocr_future = None
            # Resolve input OCR (may already be done if native text wasn't present).
            _await_input_ocr()
            # Reassign in case native text was used — verifier needs input_ocr_text
            # from our source-truth path above; here we need the RAW tesseract
            # output for comparison against RAW tesseract on the output.
            # Note: we use `input_ocr_text` (source-truth preferred) as the ground
            # truth, but compare against `output_ocr_text` which is always raw OCR.
            if _output_ocr_future is not None:
                _out_wb = _output_ocr_future.result()
            else:
                _out_wb = tesseract_word_boxes(
                    output_raster,
                    language=options.ocr_language,
                    timeout_seconds=options.per_page_timeout_seconds,
                )
            add_ocr_warnings(warnings, i + 1, _out_wb)
            output_ocr_text = " ".join(b.text for b in _out_wb)
            per_page_input_estimate = verify_raster.width * verify_raster.height * 3
            per_page_pixel_ratio = per_page_input_estimate / max(1, len(composed))
            anomalous = (
                per_page_pixel_ratio > _ANOMALY_RATIO_THRESHOLD
                and strategy not in FLAT_PAPER_ROUTES
                and strategy != PageStrategy.BLANK
            )
            if strategy in BACKGROUND_ROUTES:
                page_tile_ssim_floor = (
                    _DEFAULT_TILE_SSIM_FLOOR_SAFE
                    if (anomalous or is_safe)
                    else _DEFAULT_TILE_SSIM_FLOOR_STANDARD
                )
                page_ssim_floor = ssim_floor
                page_lev_ceiling = lev_ceiling
            elif strategy == PageStrategy.PHOTO_ONLY:
                page_tile_ssim_floor = -1.0
                page_ssim_floor = 0.5
                page_lev_ceiling = 1.0
            else:
                page_tile_ssim_floor = -1.0
                page_ssim_floor = ssim_floor
                page_lev_ceiling = lev_ceiling
            if anomalous:
                warnings.append(
                    f"page-{i + 1}-anomalous-ratio-{per_page_pixel_ratio:.0f}x-safe-verify",
                )
            verdict = verify_single_page(
                input_raster=verify_raster,
                output_raster=output_raster,
                input_ocr_text=input_ocr_text,
                output_ocr_text=output_ocr_text,
                lev_ceiling=page_lev_ceiling,
                ssim_floor=page_ssim_floor,
                tile_ssim_floor=page_tile_ssim_floor,
                check_color_preserved=not options.force_monochrome,
            )

    in_bytes = winput.page_bytes
    out_bytes = len(composed)
    true_ratio = in_bytes / max(1, out_bytes)
    # The cost of keeping this page (in place or verbatim): what only this
    # page holds. The slice also holds the fonts, images and forms that
    # other pages share; they stay in the output whatever this page
    # becomes. An unknown share (None) is the slice rule: the whole slice.
    keep_bytes = in_bytes if winput.shared_bytes is None else max(0, in_bytes - winput.shared_bytes)

    # --- Candidate choice: the in-place result against the MRC result ---
    # Planned for a nonbitonal image-only page, or an eligible native or
    # incompletely scanned page in fast mode. On a tie the
    # in-place page wins (no resampling, a per-image SSIM floor). When the
    # MRC route is one continuous-tone image of the whole page (the photo
    # route, or the small-print rule), the in-place page also wins when it
    # is up to ONE_IMAGE_PAGE_ALLOWANCE larger: it re-encodes the source
    # pixels once, while the MRC route resamples them through a render.
    from hankpdf.engine.inplace import ONE_IMAGE_PAGE_ALLOWANCE, meets_exclusive_ratio

    _fallback_warnings = (
        [
            f"page-{i + 1}-geometry-scan-incomplete-no-downsampling",
            *_scan_cause_warnings(i, _page_plan.incomplete_causes),
        ]
        if _page_plan.incomplete_causes
        else []
    )
    # --- Page quality floor: part of verification only ---
    # When the verifier ran (skip_verify False), an image-only page that MRC
    # rebuilt is held to the verifier's global SSIM floor
    # (verifier._DEFAULT_SSIM_FLOOR, ARCHITECTURE section 5); the verdict's
    # global SSIM is the number, and the page is not rendered again. Below
    # the floor MRC is not a candidate: the page takes the in-place result
    # when that saves bytes (whatever its size against MRC), else it stays
    # verbatim. Without verification (the default) there is no page floor:
    # a page mean SSIM at the mode DPI also falls when MRC removes scan
    # noise, and on real scan pages it does not separate good text pages
    # from damaged ones (ARCHITECTURE section 4.3.6). A user flag that
    # orders a rebuilt page (forced_raster) and a page that MRC did not make
    # smaller (the size guard below) skip this.
    from hankpdf.engine.verifier import _DEFAULT_SSIM_FLOOR

    if (
        not options.skip_verify
        and inplace_enabled
        and not _page_plan.has_visible_marks
        and not _page_plan.incomplete_causes
        and out_bytes < keep_bytes
        and float(verdict.ssim_global) < _DEFAULT_SSIM_FLOOR
    ):
        _floor_inplace = (
            _candidate_inplace if _candidate_inplace is not None else _plan_inplace(winput)
        )
        if _floor_inplace.bytes_saved() > 0:
            return _inplace_page_result(
                winput,
                warnings=[
                    *_fallback_warnings,
                    f"page-{i + 1}-mrc-below-quality-floor-in-place-kept",
                ],
                boot_warnings=_boot_warnings,
                t0=_worker_t0,
                inplace=_floor_inplace,
                source_ocr=source_ocr,
                candidate="in_place" if _candidate_inplace is not None else "",
                floor_fallback="in_place",
            )
        _ocr_warnings, _overlay = _kept_page_ocr(winput, source_ocr)
        return _PageResult(
            page_index=i,
            composed_bytes=b"",
            strategy_name="already_optimized",
            verdict=_unchanged_verdict(options),
            per_page_warnings=(
                *_fallback_warnings,
                f"page-{i + 1}-mrc-below-quality-floor-kept-verbatim",
                *_ocr_warnings,
                *_boot_warnings,
            ),
            ocr_overlay=_overlay,
            input_bytes=in_bytes,
            output_bytes=in_bytes,
            ratio=1.0,
            worker_wall_ms=int((time.monotonic() - _worker_t0) * 1000),
            image_updates=tuple(_floor_inplace.updates),
            candidate_winner="verbatim" if _candidate_inplace is not None else "",
            quality_floor_fallback="verbatim",
        )

    _candidate = ""
    if _candidate_inplace is not None:
        _saved = _candidate_inplace.bytes_saved()
        _one_image = strategy == PageStrategy.PHOTO_ONLY or small_print_continuous_tone
        _allowance = ONE_IMAGE_PAGE_ALLOWANCE if (_one_image and _saved > 0) else 1.0
        # The kept side counts the whole saving against what only this page
        # holds: the conservative side, it favours not rasterizing.
        _kept_cost = keep_bytes - _saved
        # Preserve editable marks if keeping the page already achieves the
        # requested ratio on its exclusive bytes. The whole-file floor still
        # measures the serialized result, including shared streams.
        _native_meets_ratio = (
            _page_plan.has_visible_marks or bool(_page_plan.incomplete_causes)
        ) and meets_exclusive_ratio(
            keep_bytes, winput.shared_image_bytes, _saved, options.min_ratio
        )
        if (_native_meets_ratio or _kept_cost <= _allowance * out_bytes) and (
            _saved > 0 or keep_bytes < out_bytes
        ):
            _inplace_result = _inplace_page_result(
                winput,
                # A copy: when this result is not used, its warnings go with it.
                warnings=list(_fallback_warnings),
                boot_warnings=_boot_warnings,
                t0=_worker_t0,
                inplace=_candidate_inplace,
                source_ocr=source_ocr,
                candidate="in_place",
            )
            if options.skip_verify or _inplace_result.verdict.passed or not verdict.passed:
                return _inplace_result
            # The verifier ran on both candidates: the in-place page failed
            # it and the rebuilt page passed. Size alone must not choose a
            # page that the verifier refuses when a page that it accepts
            # exists. (When both fail, the smaller one is returned above and
            # the run reports the drift as before.)
            warnings.append(f"page-{i + 1}-in-place-candidate-failed-verifier-rebuilt-page-used")
        _candidate = "mrc"
    # --- Per-page size guard (issue 52) ---
    # A rebuilt page that is not smaller than what only the input page
    # holds (keep_bytes: the slice less the shared streams) is not used.
    # The page then takes the in-place path, which never grows an image;
    # when that changes nothing the page is verbatim.
    # A user flag that orders a rebuilt page (forced_raster) keeps the
    # rebuilt page even when it is larger, as before the guard.
    # The last check (hankpdf.engine.drift) sends a rebuilt page the same
    # way, with its own warning, when the plan's raster is too small for
    # the page, pdfium draws more than the plan rendered, or the page lost
    # its ink or does not follow the source. It runs with every flag; under
    # a flag that orders a rebuilt page a refusal ends the run (see below).
    from hankpdf.engine.drift import rebuilt_page_refusal

    _not_smaller = out_bytes >= keep_bytes and not forced_raster
    _refusal = (
        ""
        if _not_smaller
        else rebuilt_page_refusal(
            page_number=i + 1,
            plan=plan,
            source_pdf=winput.input_page_pdf,
            rebuilt_pdf=composed,
            page_size=winput.page_size,
            mode_dpi=winput.mode_dpi,
            draw_annotations=draw_annotations,
        )
    )
    if _refusal and forced_raster:
        # The caller ordered a rebuilt page (a flag such as --strip-text-layer,
        # --re-ocr or --force-monochrome). To keep the source page in its
        # place would leave in the output what the caller ordered changed (a
        # text layer, the colour), with only a warning. So a refusal ends the
        # run here. A caller who accepts drift gets the rebuilt page, and the
        # page warning says that the check refused it.
        _refused = _refusal.removeprefix(f"page-{i + 1}-").removesuffix("-kept")
        if not options.accept_drift:
            msg = (
                f"page {i + 1}: the rebuilt page failed the last check ({_refused}), and "
                "the options order a rebuilt page, so the source page cannot take its place. "
                "Set accept_drift (--accept-drift) to use the rebuilt page."
            )
            raise ContentDriftError(msg)
        warnings.append(f"page-{i + 1}-{_refused}-accepted")
        _refusal = ""
    if _not_smaller or _refusal:
        _kept_records: tuple[Any, ...] = ()
        if inplace_enabled:
            _inplace = (
                _candidate_inplace if _candidate_inplace is not None else _plan_inplace(winput)
            )
            # The keep records still count in image_skip_reasons.
            _kept_records = tuple(_inplace.updates)
            if _inplace.bytes_saved() > 0:
                return _inplace_page_result(
                    winput,
                    warnings=[*_fallback_warnings, _refusal] if _refusal else _fallback_warnings,
                    boot_warnings=_boot_warnings,
                    t0=_worker_t0,
                    inplace=_inplace,
                    source_ocr=source_ocr,
                    candidate="in_place" if _candidate else "",
                )
        _ocr_warnings, _overlay = _kept_page_ocr(winput, source_ocr)
        return _PageResult(
            page_index=i,
            composed_bytes=b"",
            strategy_name="already_optimized",
            verdict=_unchanged_verdict(options),
            per_page_warnings=(
                *_fallback_warnings,
                _refusal or f"page-{i + 1}-kept-verbatim-not-smaller",
                *_ocr_warnings,
                *_boot_warnings,
            ),
            ocr_overlay=_overlay,
            input_bytes=in_bytes,
            output_bytes=in_bytes,
            ratio=1.0,
            worker_wall_ms=int((time.monotonic() - _worker_t0) * 1000),
            image_updates=_kept_records,
            candidate_winner="verbatim" if _candidate else "",
        )

    if winput.optional_content:
        # The rebuilt page is one image of the default view: the hidden
        # layers are not in it, and the layer switches no longer act on it.
        warnings.append(f"page-{i + 1}-optional-content-flattened")
    check_abort()  # last chance to bail before parent merges this result
    return _PageResult(
        page_index=i,
        composed_bytes=composed,
        strategy_name=strategy.name.lower(),
        verdict=verdict,
        per_page_warnings=tuple(warnings) + _boot_warnings,
        input_bytes=in_bytes,
        output_bytes=out_bytes,
        ratio=true_ratio,
        candidate_winner=_candidate,
        worker_wall_ms=int((time.monotonic() - _worker_t0) * 1000),
        background_divisor=_route.background_divisor if _route is not None else 1,
        jpeg_layer_encoders=_jpeg_counts,
    )


def _extract_ground_truth_text(
    pdf_bytes: bytes,
    page_index: int,
    fallback_ocr_text: str,
) -> str:
    """Return the native text layer for `page_index`, or `fallback_ocr_text`.

    Prefers the native PDF text layer when present and non-empty; falls back
    to the pre-computed OCR text when the page has no native layer (e.g., a
    scanned PDF with no embedded text). Prevents both-OCR-wrong scenarios
    where Tesseract misreads a digit on BOTH input and output (Task 0.5).
    """
    from hankpdf.engine._pdfium import open_document

    try:
        with open_document(pdf_bytes) as _doc:
            _tp = _doc[page_index].get_textpage()
            try:
                native = _tp.get_text_range()
                if native and native.strip():
                    return str(native).strip()
            finally:
                _tp.close()
    except Exception:  # noqa: S110 — best-effort native-text probe; any error → fall back to OCR.
        pass
    return fallback_ocr_text


def triage(input_data: bytes, *, password: str | None = None) -> TriageReport:
    """Cheap structural scan. Never decodes image streams. See SPEC.md §4.

    The scan runs in a capped worker job, as the first step of
    :func:`compress` does (the structure probe, SPEC.md section 9.9): the
    calling process does not parse the input. When
    ``HANKPDF_INLINE_BELOW_PAGES`` is above 0 (the opt-out for trusted
    input), or when no worker process can start here, the scan runs in the
    calling process, and ``notes`` of the report holds the code of that
    case (``ran-in-process-triage-inline`` or
    ``ran-in-process-triage-worker-unavailable``).
    """
    tri, code = _probe_document(input_data, password=password, options=None, only_pages=None)
    return tri if code is None else dataclasses.replace(tri, notes=(*tri.notes, code))


# ---------------------------------------------------------------------------
# The structure probe: the first parse of the input, in a capped worker job
# ---------------------------------------------------------------------------

#: The report code of a structure probe that ran in the calling process
#: because ``HANKPDF_INLINE_BELOW_PAGES`` is above 0.
_TRIAGE_INLINE_CODE: Final = "ran-in-process-triage-inline"
#: The report code of a structure probe that ran in the calling process
#: because no worker process can start here.
_TRIAGE_NO_WORKER_CODE: Final = "ran-in-process-triage-worker-unavailable"


#: The isolated input probe runs on a smaller stack than the caller.
#: This leaves the calling thread headroom for the same document operations.
_PROBE_STACK_BYTES: Final = 256 * 1024

#: Minimum supported stack when calling compress() or triage() from a thread.
#: Embedders on platforms with small default stacks can configure the thread
#: before starting it (SPEC.md section 9.9).
CALLER_STACK_MIN_BYTES: Final = 2 * _PROBE_STACK_BYTES


def _select_pages(tri: TriageReport, only_pages: set[int] | tuple[int, ...] | None) -> list[int]:
    """Return the 0-based indices of the selected pages, sorted; raise for a bad selection."""
    if only_pages is None:
        return list(range(tri.pages))
    if not only_pages:
        msg = "only_pages is empty"
        raise OptionConflictError(msg)
    out_of_range = [p for p in only_pages if p < 1 or p > tri.pages]
    if out_of_range:
        msg = (
            f"only_pages requested {format_page_list_short(out_of_range)} "
            f"but input has {tri.pages} pages"
        )
        raise OptionConflictError(msg)
    return sorted(p - 1 for p in only_pages)


def _check_signed_selection(decision: PolicyDecision, n_selected: int, n_pages: int) -> None:
    """Refuse a page selection that leaves pages out of a signed input that passes through."""
    if decision is PolicyDecision.PASSTHROUGH_PRESERVE_SIGNATURE and n_selected < n_pages:
        # The signed input would come back byte for byte, with every page.
        msg = (
            "preserve_signatures returns the signed input byte for byte, so a page "
            "selection cannot be honoured: select every page, or pass "
            "allow_signed_invalidation to compress the selected pages"
        )
        raise OptionConflictError(msg)


def _below_min_input(options: CompressOptions, input_data: bytes) -> bool:
    """Return True when the min_input_mb passthrough sends the input back before any work."""
    return options.min_input_mb > 0 and len(input_data) / (1024 * 1024) < options.min_input_mb


@dataclasses.dataclass(frozen=True)
class _PageReads:
    """What compress() reads from the document for its page jobs (_read_pages)."""

    mrc_flags: tuple[bool, ...]
    page_sizes: list[tuple[float, float]]
    user_units: dict[int, float]
    #: The image reach of the selected pages (hankpdf.engine.shared_bytes);
    #: None when a walk budget ran out or an object could not be read.
    reach: Any


def _read_pages(
    input_data: bytes,
    tri: TriageReport,
    options: CompressOptions,
    selected: list[int],
) -> _PageReads:
    """Read per-page metadata before making any worker input."""
    from hankpdf.engine import shared_bytes as _shared_module
    from hankpdf.engine.page_size import document_page_sizes
    from hankpdf.engine.per_page_gate import run_per_page_gate

    gate = run_per_page_gate(input_data, tri, options)
    with pikepdf.open(io.BytesIO(input_data), password=options.password or "") as src:
        page_sizes = document_page_sizes(src)
        user_units = {i: page_user_unit(src.pages[i]) for i in selected}
        reach = _shared_module.page_reach(src, selected)
    return _PageReads(
        mrc_flags=tuple(gate.mrc_worthy),
        page_sizes=page_sizes,
        user_units=user_units,
        reach=reach,
    )


def _probe_reads(
    input_data: bytes,
    password: str | None,
    options: CompressOptions | None,
    only_pages: tuple[int, ...] | None,
    deadline: float | None = None,
) -> TriageReport:
    """Triage, then (for compress(), ``options`` set) the reads before the page jobs.

    The same functions and the same order as compress(): the input-policy
    gate with the page-axis walk, the page selection, the check of
    a signed selection, the min_input_mb passthrough, and _read_pages. Each
    error goes on as it is: the calling process would raise the same error
    at the same step, and it does nothing after a probe that raised. The
    verbatim subset of a min_input_mb passthrough with a page selection
    (hankpdf.engine.assembly.extract_pages) is not repeated here (SPEC.md
    section 9.9).
    """
    from hankpdf.engine.triage import triage as _triage

    # ``deadline`` is a time.monotonic() value of the parent: the clock is
    # the same in every process of the host (as in hankpdf.sandbox.prover).
    tri = _triage(input_data, password=password, deadline=deadline)
    if options is None:
        return tri
    decision = _enforce_input_policy(tri, options, input_data)
    selected = _select_pages(tri, only_pages)
    _check_signed_selection(decision, len(selected), tri.pages)
    if decision is PolicyDecision.PASSTHROUGH_PRESERVE_SIGNATURE or _below_min_input(
        options, input_data
    ):
        return tri
    from hankpdf.engine.page_slice import PageSlicer

    _read_pages(input_data, tri, options, selected)
    with (
        pikepdf.open(io.BytesIO(input_data), password=password or "") as src,
        PageSlicer(src) as slicer,
    ):
        for i in selected:
            slicer.slice(i)
    return tri


def _probe_failure(error: BaseException) -> BaseException:
    """Return the error of the run for an error that the probe raised (fail closed).

    A typed error (CompressError, OptionConflictError) stays as it is.
    RecursionError and MemoryError are deaths of the probe:
    MaliciousPDFError. Any other error means that the probe could not read
    the document: CorruptPDFError. The type names the cause; the message
    of a foreign error is not shown (it can hold text of the document).
    """
    where = "the calling process did not parse the input; refusing it"
    if isinstance(error, (CompressError, OptionConflictError)):
        return error
    if isinstance(error, (RecursionError, MemoryError)):
        msg = (
            f"the structure probe of the input ended with {type(error).__name__} "
            f"(a structure too deep or too large to read); {where}"
        )
        return MaliciousPDFError(msg)
    msg = f"the structure probe could not read the input ({type(error).__name__}); {where}"
    return CorruptPDFError(msg)


def _probe_job(
    input_data: bytes,
    password: str | None,
    options: CompressOptions | None,
    only_pages: tuple[int, ...] | None,
    deadline: float | None = None,
) -> TriageReport:
    """The job function of the structure probe (it runs in a worker process).

    The reads (:func:`_probe_reads`) run on a thread with a stack of
    :data:`_PROBE_STACK_BYTES`, so the probe is the harder test for the
    calling thread (:data:`CALLER_STACK_MIN_BYTES`). A stack overflow there
    ends the worker (SIGSEGV or SIGBUS): the parent sees a stopped worker
    and refuses the input. Plain values in, a :class:`TriageReport` out.
    """
    outcome: list[tuple[bool, Any]] = []

    def body() -> None:
        try:
            outcome.append(
                (True, _probe_reads(input_data, password, options, only_pages, deadline))
            )
        except BaseException as e:
            outcome.append((False, e))

    old = threading.stack_size(_PROBE_STACK_BYTES)
    try:
        thread = threading.Thread(target=body, name="hankpdf-structure-probe")
        try:
            thread.start()
        except RuntimeError as e:
            msg = f"the structure probe could not start its thread ({e})"
            raise HostResourceError(msg) from None
    finally:
        threading.stack_size(old)
    thread.join()
    ok, value = outcome[0]
    if not ok:
        raise _probe_failure(value) from None
    result: TriageReport = value
    if _WORKER_BOOT_WARNINGS:
        result = dataclasses.replace(result, notes=(*result.notes, *_WORKER_BOOT_WARNINGS))
    return result


def _probe_timeout(options: CompressOptions, deadline: float | None) -> tuple[float, bool]:
    """Return the timeout of the probe job, and whether the total timeout sets it.

    The probe is one job: it gets ``per_page_timeout_seconds`` plus the
    start of a worker (``PROOF_STARTUP_S``, measured in
    hankpdf.sandbox.prover), and never more than what is left of
    ``total_timeout_seconds`` (``deadline``, a ``time.monotonic()`` value).
    """
    from hankpdf.sandbox.prover import PROOF_STARTUP_S

    timeout = float(options.per_page_timeout_seconds) + PROOF_STARTUP_S
    if deadline is None:
        return timeout, False
    left = deadline - time.monotonic()
    if left <= 0:
        msg = "total_timeout_seconds ended before the structure probe of the input"
        raise TotalTimeoutError(msg)
    return (left, True) if left < timeout else (timeout, False)


def _probe_document(
    input_data: bytes,
    *,
    password: str | None,
    options: CompressOptions | None,
    only_pages: set[int] | None,
    deadline: float | None = None,
) -> tuple[TriageReport, str | None]:
    """Run the structure probe; return the triage report and the code of an unprotected probe.

    The calling process never opens a document that a capped probe did not
    survive (SPEC.md section 9.9). The probe is ONE job of
    :func:`hankpdf.sandbox.job.run_capped_job`, with the memory cap of a
    page job and the timeout of :func:`_probe_timeout`. ``options`` is the
    run's options (None for the public :func:`triage`, which runs triage
    only, with the default options for the cap and the timeout).

    A probe that dies is a refusal, and the calling process has not parsed
    the bytes: a crash, a kill or the memory cap give
    :class:`MaliciousPDFError` (exit 14: the input tripped a sandbox
    resource cap); the timeout gives :class:`MaliciousPDFError` too, or
    :class:`TotalTimeoutError` when the end of ``total_timeout_seconds``
    set it. An error that triage raises (``CorruptPDFError``,
    ``MaliciousPDFError``) reaches the caller as it is.

    The inline rule: when ``HANKPDF_INLINE_BELOW_PAGES`` is above 0, the
    probe runs in the calling process (triage only), whatever the page
    count, which is not known yet. When no worker process can start here,
    the probe runs in the calling process too, as the page jobs then do.
    The second value names these cases with a report code; it is None for
    a capped probe.
    """
    from hankpdf.engine.triage import triage as _triage
    from hankpdf.sandbox.thread_stack import require_caller_stack

    require_caller_stack(CALLER_STACK_MIN_BYTES)
    if _inline_below_pages() > 0:
        return _triage(input_data, password=password, deadline=deadline), _TRIAGE_INLINE_CODE

    from hankpdf.sandbox.job import WorkerStoppedError, WorkerUnavailableError, run_capped_job

    opts = options or CompressOptions()
    mem_cap = _compute_worker_mem_cap(len(input_data), 1, opts)
    timeout, total_binds = _probe_timeout(opts, deadline)
    where = "the calling process did not parse the input; refusing it"
    try:
        tri: TriageReport = run_capped_job(
            _probe_job,
            input_data,
            password,
            options,
            None if only_pages is None else tuple(sorted(only_pages)),
            deadline,
            mem_cap_bytes=mem_cap,
            timeout_seconds=timeout,
        )
    except WorkerUnavailableError as e:
        from hankpdf.cli.warning_codes import emit as _emit_warning

        _cause = e.__cause__ if e.__cause__ is not None else e
        _write_stderr(
            _emit_warning(
                "W-WORKER-PROCESS-UNAVAILABLE",
                f"no worker process can start here ({type(_cause).__name__}: {_cause}); "
                "triage parses the input in the calling process, without the worker "
                "memory cap or a timeout that stops the work",
            )
        )
        return _triage(input_data, password=password, deadline=deadline), _TRIAGE_NO_WORKER_CODE
    except PerPageTimeoutError:
        if total_binds:
            msg = (
                f"total_timeout_seconds={opts.total_timeout_seconds} ended during the "
                f"structure probe of the input; {where}"
            )
            raise TotalTimeoutError(msg) from None
        msg = f"the structure probe of the input did not end within {timeout:g} s; {where}"
        raise MaliciousPDFError(msg) from None
    except MemoryCapExceededError as e:
        msg = (
            f"the structure probe of the input passed the memory cap of a page job "
            f"({mem_cap / 1024**2:,.0f} MiB): {e}; {where}"
        )
        raise MaliciousPDFError(msg) from None
    except WorkerStoppedError as e:
        codes = _format_exit_codes(e.exit_codes)
        if set(e.exit_codes) == {1}:
            # Exit code 1 is a Python exit while the worker starts: a script
            # with no main guard, not a crash on the input. Any other code
            # (a signal; 255, which multiprocessing gives when it could not
            # read the status) is a refusal: fail closed.
            msg = (
                f"the worker process of the structure probe stopped before it returned "
                f"(exit code {codes}){_main_guard_hint(e.exit_codes)}"
            )
            raise CompressError(msg) from None
        msg = f"the structure probe of the input stopped (exit code {codes}); {where}"
        raise MaliciousPDFError(msg) from None
    return tri, _CAP_OFF_CODE if mem_cap == 0 else None


# ---------------------------------------------------------------------------
# Page dispatch: the worker processes, and the in-process opt-out
# ---------------------------------------------------------------------------

#: The forkserver imports these once, so that each worker fork is cheap.
_FORKSERVER_PRELOAD: Final[tuple[str, ...]] = (
    "numpy",
    "PIL",
    "PIL.Image",
    "cv2",
    "pikepdf",
    "pypdfium2",
    "skimage",
    "skimage.metrics",
    "hankpdf.engine.rasterize",
    "hankpdf.engine.ocr",
    "hankpdf.engine.mask",
    "hankpdf.engine.strategy",
    "hankpdf.engine.compose",
    "hankpdf.engine.foreground",
    "hankpdf.engine.text_layer",
    "hankpdf.engine.verifier",
    "hankpdf.engine.background",
    "hankpdf.engine.geometry",
    "hankpdf.engine.inplace",
)

_EmitFn = Callable[..., None]
_MergeFn = Callable[[int, _PageResult], None]
_ErrorContextFn = Callable[[int, BaseException], str]


def _page_start_message(w: _WorkerInput, total_pages: int) -> str:
    return f"page {w.page_index + 1}/{total_pages}: rasterizing + OCR (at most {w.mode_dpi} DPI)"


def _wait_limit(seconds: float, t0: float, total_seconds: int) -> tuple[float, bool]:
    """Return how long a wait on page jobs may last, and whether the total timeout sets it.

    A wait is never longer than what is left of ``total_timeout_seconds``
    (counted from ``t0``, the start of compress()); 0 turns that limit off.
    """
    if total_seconds <= 0:
        return seconds, False
    left = t0 + total_seconds - time.monotonic()
    if left < seconds:
        return max(0.0, left), True
    return seconds, False


def _total_timeout_error(total_seconds: int, t0: float, pending: list[int]) -> TotalTimeoutError:
    shown = _format_verifier_failing_pages(tuple(pending), limit=10)
    msg = (
        f"total_timeout_seconds={total_seconds} exceeded during the page jobs: "
        f"{time.monotonic() - t0:.2f}s elapsed; {len(pending)} page(s) still pending: {shown}"
    )
    return TotalTimeoutError(msg)


def _run_pages_in_process(
    indices: list[int],
    *,
    make_input: Callable[[int], _WorkerInput],
    options: CompressOptions,
    t0: float,
    total_pages: int,
    emit: _EmitFn,
    merge: _MergeFn,
    error_context: _ErrorContextFn,
) -> None:
    """Run the page jobs one by one in a thread of the calling process.

    This is the opt-out path (``HANKPDF_INLINE_BELOW_PAGES``) and the
    fallback when no worker process can start. It has no worker memory cap
    and no RSS watchdog; the raster guard applies. The timeouts name the
    page, but nothing can stop a thread: leaving the ``with`` block joins
    it, so the error reaches the caller when the page job ends.
    """
    per_page = options.per_page_timeout_seconds
    with ThreadPoolExecutor(max_workers=1) as ex:
        for pos, index in enumerate(indices, start=1):
            w = make_input(index)
            emit("page_start", _page_start_message(w, total_pages), current=pos, total=len(indices))
            fut = ex.submit(_process_single_page, w)
            del w  # Only the executor needs the slice after submission.
            limit, total_binds = _wait_limit(per_page, t0, options.total_timeout_seconds)
            done, _ = futures_wait([fut], timeout=limit)
            if not done:
                ex.shutdown(wait=False, cancel_futures=True)
                if total_binds:
                    pending = [i + 1 for i in indices[pos - 1 :]]
                    raise _total_timeout_error(options.total_timeout_seconds, t0, pending)
                msg = f"page {index + 1}/{total_pages} exceeded per_page_timeout_seconds={per_page}"
                raise PerPageTimeoutError(msg)
            try:
                result = fut.result()
            except (AssertionError, CompressError) as e:
                # The same object, so its type and its cause (the traceback) stay.
                _with_page_context(e, f"page {index + 1}/{total_pages}")
                raise
            except Exception as e:
                raise CompressError(error_context(index, e)) from e
            merge(pos, result)


def _with_page_context(error: BaseException, where: str) -> BaseException:
    """Put ``where`` ("page 2/7") at the start of the message of ``error``; keep its type.

    An error that leaves a page job reaches the caller with its page and
    the page total, and keeps its class, so the CLI exit codes do not move.
    The context goes into the message (``args[0]``), the one place that
    every caller and the CLI line print. A message that already starts with
    the page (``"page 2: ..."``) gets the total; ``where`` holds no file
    name and no page text.
    """
    text = str(error.args[0]) if error.args else ""
    if text.startswith(f"{where}:"):
        return error
    short = where.split("/", 1)[0] + ":"
    body = text[len(short) :].lstrip() if text.startswith(short) else text
    error.args = (f"{where}: {body}" if body else where, *error.args[1:])
    return error


def _submit_page(
    ex: Any,
    job: Callable[[_WorkerInput], _PageResult],
    w: _WorkerInput,
    *,
    first: bool,
    state: _WatchdogState,
) -> Any:
    """Submit one page job. The first submit starts the first worker process.

    Each worker that the submit starts goes into ``state.workers``, so the
    end of the pool kills its session. A start-up error on the first
    submit means that no worker can start here: it becomes
    :class:`_PoolUnavailableError`, and compress() runs the pages in
    process. The same error later (a second worker that cannot start)
    ends the run.
    """
    try:
        fut = ex.submit(job, w)
    except BaseException as e:
        state.record_workers(ex)
        if not _is_pool_start_error(e):
            raise
        if first:
            raise _PoolUnavailableError(str(e)) from e
        msg = f"a worker process for page {w.page_index + 1} could not start: {e}"
        raise CompressError(msg) from e
    state.record_workers(ex)
    return fut


def _format_exit_codes(codes: Sequence[int]) -> str:
    """Return exit codes as text: a negative code also gets its signal name ("-11 (signal SIGSEGV)")."""

    def _code(c: int) -> str:
        if c >= 0:
            return str(c)
        try:
            return f"{c} (signal {signal.Signals(-c).name})"
        except ValueError:
            return str(c)

    return ", ".join(_code(c) for c in codes) or "unknown"


def _worker_stopped_message(state: _WatchdogState) -> str:
    """Describe a worker process that stopped without a memory-cap cause."""
    codes = sorted({c for c in state.exitcodes.values() if c != -1})
    msg = (
        f"a worker process stopped before it returned the page"
        f" (exit code {_format_exit_codes(codes)}). A crash in a decoder stays in the worker;"
        " nothing of the run is in the output"
    )
    return msg + _main_guard_hint(codes)


def _main_guard_hint(codes: Sequence[int]) -> str:
    """Return the hint for a worker that stopped with exit code 1, else ''."""
    if 1 not in codes:
        return ""
    return (
        ". A worker that stops with exit code 1 is often a script that calls compress()"
        " at import time: multiprocessing runs the main script again in each worker,"
        ' so put the call under if __name__ == "__main__":'
    )


def _page_result(
    fut: Any,
    page_index: int,
    ex: Any,
    state: _WatchdogState,
    error_context: _ErrorContextFn,
    *,
    total_pages: int,
    shared_pool: bool,
) -> _PageResult:
    """Return the result of a finished page job, or raise the error of the run.

    Every error names the page and the page total, and keeps its class
    (_with_page_context). When a worker of a pool with more than one worker
    dies, every page in flight fails at once, so the page that the error
    names may not be the page that the dead worker ran: ``shared_pool``
    says so in the message.
    """
    where = f"page {page_index + 1}/{total_pages}"
    death_where = f"{where} (or another page in flight)" if shared_pool else where
    try:
        result: _PageResult = fut.result()
    except MemoryCapExceededError as e:
        if not state.over_cap:
            # The raster guard of the worker: its message names this page.
            _with_page_context(e, where)
            raise
        # check_abort() in a worker: the watchdog set the shared event. The
        # page that passed the cap is the one that the watchdog measured,
        # not always this one.
        raise MemoryCapExceededError(_cap_message(where, page_index, state)) from e
    except (AssertionError, CompressError) as e:
        # The same object, so its type and its cause (the remote traceback) stay.
        _with_page_context(e, where)
        raise
    except BrokenProcessPool:
        _raise_if_watch_failed(state)
        # Workers killed faster than the watchdog poll (500 ms) have no
        # exit code in state.exitcodes yet. Read the process table now,
        # before BrokenProcessPool clears it. OVERWRITE: a placeholder
        # must not hide a real exit code.
        for pid, proc in dict(getattr(ex, "_processes", None) or {}).items():
            code = getattr(proc, "exitcode", None)
            if code is not None:
                state.exitcodes[pid] = code
        if _classify_worker_death(state):
            raise MemoryCapExceededError(_cap_message(death_where, page_index, state)) from None
        msg = f"{death_where}: {_worker_stopped_message(state)}"
        raise CompressError(msg) from None
    except MemoryError as e:
        # RLIMIT_AS (Linux) refuses the allocation inside the worker.
        msg = f"{where}: the worker ran out of memory under its cap ({e})"
        raise MemoryCapExceededError(msg) from e
    except Exception as e:
        raise CompressError(error_context(page_index, e)) from e
    return result


def _cap_message(where: str, page_index: int, state: _WatchdogState) -> str:
    """Name the page that passed the memory cap, and what the watchdog measured."""
    mib = 1024**2
    over = [(page, used) for page, used in state.over_cap.values()]
    known = sorted({page for page, _ in over if page is not None})
    if not over:
        return f"{where}: per-page worker exceeded memory cap"
    used = max(u for _, u in over) / mib
    if state.stopped:
        # The words of the kill (W-MEM-RSS-WATCHDOG, second line).
        used = max(state.stopped.values()) / mib
        measured = f"the watchdog stopped a worker at {used:,.0f} MiB"
    else:
        measured = f"the watchdog measured {used:,.0f} MiB"
    if known == [page_index + 1]:
        return f"{where}: the page passed the memory cap ({measured})"
    if known:
        pages = ", ".join(str(p) for p in known)
        return (
            f"{where}: stopped because page {pages} passed the memory cap "
            f"({measured}); this page did not"
        )
    return f"{where} (or another page in flight): a worker passed the memory cap ({measured})"


# A process of the pool gets this long after SIGTERM before SIGKILL, and as
# long again to be gone after SIGKILL.
_POOL_END_GRACE_SECONDS: Final = 2.0


def _pool_processes(ex: Any) -> list[psutil.Process]:
    """Return the worker processes of ``ex`` and their subprocesses (OCR, encoders)."""
    procs: list[psutil.Process] = []
    for pid in list(getattr(ex, "_processes", None) or {}):
        try:
            worker = psutil.Process(pid)
            procs.append(worker)
            procs.extend(worker.children(recursive=True))
        except psutil.Error:
            continue
    return procs


def _process_alive(proc: psutil.Process) -> bool:
    try:
        return bool(proc.is_running()) and proc.status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


def _stop_processes(procs: list[psutil.Process], grace: float = _POOL_END_GRACE_SECONDS) -> None:
    """SIGTERM, wait up to ``grace``, SIGKILL what is left, and wait for it to be gone.

    psutil checks the creation time of each handle, so a pid that the OS
    gave to a new process meanwhile is not signalled.

    The descendants come in ``procs`` (taken before any signal): a child
    in its own process group (tesseract, jbig2, cjpeg) gets no signal
    from its parent's death. A process that ignored SIGTERM may have
    started a child during the grace, so the descendants of what is left
    are taken again before SIGKILL.
    """
    if not procs:
        return
    for proc in procs:
        with contextlib.suppress(psutil.Error):
            proc.terminate()
    _, alive = psutil.wait_procs(procs, timeout=grace)
    late: list[psutil.Process] = []
    for proc in alive:
        with contextlib.suppress(psutil.Error):
            late.extend(proc.children(recursive=True))
    known = {p.pid for p in alive}
    alive += [p for p in late if p.pid not in known]
    for proc in alive:
        with contextlib.suppress(psutil.Error):
            proc.kill()
    psutil.wait_procs(alive, timeout=grace)


def _end_pool(ex: Any, *, graceful: bool, state: _WatchdogState | None = None) -> None:
    """End a pool for real: after this, no worker process of it and no subprocess runs.

    ``graceful`` (every page job finished): shut down and wait for the idle
    workers to exit. Otherwise (a timeout, KeyboardInterrupt, any error
    that ends the run): cancel what is queued, SIGTERM the workers and
    their subprocesses (``terminate_workers()`` where Python has it, 3.14+),
    wait up to 2 s, SIGKILL what is left, and join the manager thread of
    the executor. ``shutdown(wait=False, cancel_futures=True)`` alone
    cancels nothing that runs. The kill step uses its own snapshot of the
    process table: shutdown() clears the table, so a later
    ``kill_workers()`` would find nothing.

    Then, in both cases and whatever raised before: the session of every
    worker of the run (``state.workers`` plus the table now) is killed
    until a pass finds no process in it (_kill_worker_sessions). A
    snapshot of descendants can always be late: a worker can start a
    program after it, and a worker that something outside killed leaves
    its programs with a new parent. Every such program is still a member
    of its worker's session.

    Killing a worker cannot damage the output: workers return bytes, and
    the parent assembles the output. A killed worker can leave temporary
    files; they are in the run directory, which the caller removes.

    A thread pool cannot be stopped: its threads are joined.
    """
    if isinstance(ex, ThreadPoolExecutor):
        ex.shutdown(wait=True, cancel_futures=not graceful)
        return
    if state is None:
        state = _WatchdogState()
    state.record_workers(ex)
    procs = _pool_processes(ex)  # before shutdown, which clears the table
    manager = getattr(ex, "_executor_manager_thread", None)
    try:
        if graceful:
            ex.shutdown(wait=True)
        else:
            terminate = getattr(ex, "terminate_workers", None)
            if callable(terminate):
                terminate()
            else:
                ex.shutdown(wait=False, cancel_futures=True)
            _stop_processes(procs)
            if isinstance(manager, threading.Thread):
                manager.join(timeout=_POOL_END_GRACE_SECONDS)
    finally:
        # Backstop for both: nothing of the pool may outlive this call.
        _stop_processes([p for p in procs if _process_alive(p)])
        _kill_worker_sessions(list(state.workers.values()))


def _make_run_dir() -> str | None:
    """Create the temporary directory of a run (mode 0700); None when that fails.

    The workers put every temporary file there (see _init_worker), and the
    parent removes it when the pool ends, so the page images that the
    encoders and Tesseract write do not outlive a killed worker.
    """
    from hankpdf._scratch import make_marked_dir

    try:
        # A marked directory: when the parent and its workers are all killed
        # at once, the sweep of a later run removes it (hankpdf._scratch).
        return make_marked_dir()
    except OSError:
        return None


def _run_pages_in_pool(
    indices: list[int],
    *,
    make_input: Callable[[int, int], _WorkerInput],
    n_workers: int,
    options: CompressOptions,
    t0: float,
    page_need: int,
    input_size: int,
    total_pages: int,
    emit: _EmitFn,
    merge: _MergeFn,
    error_context: _ErrorContextFn,
    warnings_list: list[str],
) -> tuple[int, _WatchdogState]:
    """Run the page jobs in worker processes. Return (memory cap, watchdog state).

    Executor choice:

    - pdfium is NOT thread-safe (pypdfium2 #303); threads crash with heap
      corruption under concurrent access, so threads are not a default.
    - ``forkserver`` starts ONE small server process up front and forks
      workers from it. With ``set_forkserver_preload`` the heavy modules
      are imported ONCE in the server, so every worker fork is ~10-50 ms.
      It is safer than raw ``fork`` (no fork-after-threads hazard) and
      faster than ``spawn``, which makes every worker import
      numpy/OpenCV/pikepdf again (~2-3 s each).
    - Windows has no forkserver: ``spawn`` there.

    ``HANKPDF_POOL=thread`` runs the jobs in threads instead (a test escape
    hatch; liable to crash on pdfium access).

    One worker gets the pages one after the other, each with
    ``per_page_timeout_seconds``, and a ``page_start`` event. More workers
    get up to two pages per worker in flight, with ``per_page_timeout_seconds`` x pages for
    the whole set. No wait is longer than what is left of
    ``total_timeout_seconds``. A timeout or an error ends the pool for real
    (_end_pool): when the error reaches the caller, no worker of the run
    and no subprocess of a worker runs. Each worker also ends itself when
    the calling process is gone (the orphan guard).

    Raises :class:`_PoolUnavailableError` when the pool or its first worker
    cannot start; nothing has run then.
    """
    import multiprocessing as _mp

    pool_kind = os.environ.get("HANKPDF_POOL", "process").lower()
    _pin_blas_threads()  # parent: env-vars only; never apply RLIMIT to ourselves
    mem_cap = 0
    abort_event: Any = None
    page_board: Any = None
    run_dir: str | None = None
    ex_kwargs: dict[str, Any] = {}
    job: Callable[[_WorkerInput], _PageResult]
    if pool_kind == "thread":
        # RLIMIT_AS from a thread initializer would cap the parent itself,
        # so the thread pool runs with no worker cap and no watchdog.
        executor_cls: Callable[..., Any] = ThreadPoolExecutor
        label = "thread (UNSAFE: pdfium not thread-safe, may crash)"
        warnings_list.append(_THREAD_POOL_CODE)
        job = _process_single_page
        # The raster guard still applies: the cap that each thread would get.
        guard_cap = _plan_workers_for_memory(n_workers, page_need, input_size, options)[1]
    else:
        available = _mp.get_all_start_methods()
        chosen_method = "forkserver" if "forkserver" in available else "spawn"
        # Size the pool to the memory budget. A tight envelope lowers the
        # worker count; it does not shrink the cap below what the largest
        # page needs.
        planned, mem_cap = _plan_workers_for_memory(n_workers, page_need, input_size, options)
        if planned < n_workers:
            warnings_list.append(f"workers-reduced-for-memory-{n_workers}-to-{planned}")
            n_workers = planned
        # 0 is the documented test escape hatch: no floor check.
        if 0 < mem_cap < _MIN_WORKER_CAP_BYTES:
            # Less than 256 MB for one worker is below the floor for
            # legitimate rasterization. HostResourceError, not
            # MemoryCapExceededError (no worker exists yet).
            msg = (
                f"computed worker memory cap {mem_cap / 1024**2:.0f} MB is below "
                "the 256 MB minimum even for one worker (host RAM pressure). "
                "Free memory before retrying."
            )
            raise HostResourceError(msg)
        try:
            ctx = _mp.get_context(chosen_method)
            # One shared abort event, from the context of the executor, so
            # its semaphore works with forkserver and spawn.
            abort_event = ctx.Event()
            page_board = _make_page_board(ctx, n_workers)
        except BaseException as e:
            if _is_pool_start_error(e):
                raise _PoolUnavailableError(str(e)) from e
            raise
        if chosen_method == "forkserver":
            try:
                ctx.set_forkserver_preload(list(_FORKSERVER_PRELOAD))
            except (ValueError, RuntimeError) as e:
                # Workers still run, but each imports the heavy modules
                # again (~2-3 s each): a silent slowdown, so say it.
                warnings_list.append(f"forkserver-preload-failed-{type(e).__name__}")
        run_dir = _make_run_dir()
        ex_kwargs = {
            "mp_context": ctx,
            "initializer": _init_worker,
            "initargs": (
                mem_cap,
                abort_event,
                os.environ.get(_TEST_PAGE_HOOK_ENV, ""),
                _parent_identity(),
                run_dir,
                page_board,
            ),
        }
        executor_cls = ProcessPoolExecutor
        label = f"process/{chosen_method}"
        if mem_cap == 0 and _CAP_OFF_CODE not in warnings_list:
            warnings_list.append(_CAP_OFF_CODE)
        if os.environ.get(_TEST_PAGE_HOOK_ENV, ""):
            warnings_list.append(_PAGE_HOOK_CODE)
        job = _run_page_job
        guard_cap = mem_cap
    try:
        try:
            ex = executor_cls(max_workers=n_workers, **ex_kwargs)
        except BaseException as e:
            if _is_pool_start_error(e):
                raise _PoolUnavailableError(str(e)) from e
            raise
        # The parent-side RSS watchdog. mem_cap=0 (test escape hatch or
        # thread pool) gives a stub thread, so the join below is always safe.
        # From here on, the pool ends for real whatever raises (a progress
        # callback, a watchdog that cannot start).
        state = _WatchdogState()
        watchdog: threading.Thread | None = None
        finished = False
        try:
            noun = "worker" if n_workers == 1 else "workers"
            emit(
                "triage",
                f"{'worker' if n_workers == 1 else 'parallel'} dispatch: {n_workers} {noun} "
                f"({label}) x {len(indices)} pages",
                total=len(indices),
            )
            watchdog = _start_rss_watchdog(ex, mem_cap, abort_event, state, page_board)
            run = (
                _run_pages_one_by_one
                if n_workers == 1
                else partial(_run_pages_windowed, window=2 * n_workers)
            )
            run(
                ex,
                job,
                indices,
                make_input=lambda i: make_input(i, guard_cap),
                options=options,
                t0=t0,
                total_pages=total_pages,
                emit=emit,
                merge=merge,
                error_context=error_context,
                state=state,
            )
            finished = True
        finally:
            state.stop_event.set()
            if watchdog is not None:
                watchdog.join(timeout=2)
            # A watchdog that stopped after the last page: the cap was not
            # watched for part of the run, and the report says so.
            if state.thread_died:
                warnings_list.append("W-WATCHDOG-DIED")
            if state.sample_errors:
                warnings_list.append(f"watchdog-sample-errors-{state.sample_errors}")
            _end_pool(ex, graceful=finished, state=state)
    finally:
        if run_dir is not None:
            _remove_marked_dir(run_dir)
    return mem_cap, state


def _run_pages_one_by_one(
    ex: Any,
    job: Callable[[_WorkerInput], _PageResult],
    indices: list[int],
    *,
    make_input: Callable[[int], _WorkerInput],
    options: CompressOptions,
    t0: float,
    total_pages: int,
    emit: _EmitFn,
    merge: _MergeFn,
    error_context: _ErrorContextFn,
    state: _WatchdogState,
) -> None:
    """One worker: submit the pages one after the other, each with its own timeout."""
    per_page = options.per_page_timeout_seconds
    for pos, index in enumerate(indices, start=1):
        w = make_input(index)
        emit("page_start", _page_start_message(w, total_pages), current=pos, total=len(indices))
        fut = _submit_page(ex, job, w, first=pos == 1, state=state)
        del w
        limit, total_binds = _wait_limit(per_page, t0, options.total_timeout_seconds)
        done, _ = _wait_watched([fut], limit, state, "ALL_COMPLETED")
        if not done:
            if total_binds:
                pending = [i + 1 for i in indices[pos - 1 :]]
                raise _total_timeout_error(options.total_timeout_seconds, t0, pending)
            msg = f"page {index + 1}/{total_pages} exceeded per_page_timeout_seconds={per_page}"
            raise PerPageTimeoutError(msg)
        merge(
            pos,
            _page_result(
                fut, index, ex, state, error_context, total_pages=total_pages, shared_pool=False
            ),
        )


def _run_pages_windowed(
    ex: Any,
    job: Callable[[_WorkerInput], _PageResult],
    indices: list[int],
    *,
    make_input: Callable[[int], _WorkerInput],
    window: int,
    options: CompressOptions,
    t0: float,
    total_pages: int,
    emit: _EmitFn,
    merge: _MergeFn,
    error_context: _ErrorContextFn,
    state: _WatchdogState,
) -> None:
    """More workers: keep at most two page slices per worker in flight under one deadline.

    The workers start together, so a strict per-page limit cannot be told
    from the outside. The budget is per_page_timeout_seconds x pages for
    the whole set, and never more than what is left of the total timeout;
    at its end the pages still pending are named. No ``page_start``
    events: completion order is all that means anything.
    """
    del emit  # one signature for both runners
    futures: dict[Any, int] = {}

    def submit(position: int) -> None:
        index = indices[position]
        fut = _submit_page(ex, job, make_input(index), first=position == 0, state=state)
        futures[fut] = index

    # Charge pool startup to the total deadline. The page processing budget
    # starts after submitting the initial batch, as it does for one worker.
    next_page = min(window, len(indices))
    for position in range(next_page):
        submit(position)
    per_page = options.per_page_timeout_seconds
    budget = per_page * max(1, len(indices))
    limit, total_binds = _wait_limit(budget, t0, options.total_timeout_seconds)
    # Wait in steps of one watchdog sample (_wait_watched): a watchdog that
    # cannot do its work ends the run at once, not at the end of the budget.
    end = time.monotonic() + limit
    pos = 0
    while pos < len(indices):
        done, _ = _wait_watched(
            list(futures), max(0.0, end - time.monotonic()), state, "FIRST_COMPLETED"
        )
        if not done:
            pending = [i + 1 for f, i in futures.items() if not f.done()]
            pending.extend(i + 1 for i in indices[next_page:])
            if total_binds:
                raise _total_timeout_error(options.total_timeout_seconds, t0, pending)
            shown = _format_verifier_failing_pages(tuple(pending), limit=10)
            msg = (
                f"per-page timeout ({per_page}s x {len(indices)} pages) "
                f"exceeded; {len(pending)} page(s) still pending: {shown}"
            )
            raise PerPageTimeoutError(msg)
        # Completion order, as as_completed gives it (the order of the set
        # does not matter: each result is merged by its page index).
        for fut in done:
            pos += 1
            merge(
                pos,
                _page_result(
                    fut,
                    futures.pop(fut),
                    ex,
                    state,
                    error_context,
                    total_pages=total_pages,
                    shared_pool=True,
                ),
            )
        while len(futures) < window and next_page < len(indices) and time.monotonic() < end:
            submit(next_page)
            next_page += 1


def compress(
    input_data: bytes,
    options: CompressOptions | None = None,
    *,
    progress_callback: Callable[[ProgressEvent], None] | None = None,
    only_pages: set[int] | None = None,
    correlation_id: str | None = None,
) -> tuple[bytes, CompressReport]:
    """Compress a PDF.

    Full pipeline per SPEC.md §1: triage → sanitize → recompress → verify →
    report. Raises one of the :class:`CompressError` subclasses on refusal
    or drift.

    ``progress_callback`` is an optional ``fn(event: ProgressEvent) -> None``
    hook invoked at pipeline milestones (triage, per-page start/done,
    merge, verify). The CLI drives a tqdm progress bar from these events.
    Events carry no PHI — only phase, page indices, strategy names, byte
    counts, and ratios.

    ``only_pages`` (1-indexed page numbers) restricts processing to a
    subset of pages. The output PDF contains only the selected pages in
    their original order. Pages outside the set are skipped entirely —
    no rasterization, no OCR, no verification. Useful for smoke tests.

    ``correlation_id`` (Wave 5 / C2) is stamped into the returned
    :class:`CompressReport` so callers can tie this report to the stderr
    lines their own logger emits around the invocation. If omitted, a
    fresh UUID4 is generated. Library callers who drive multiple pages
    through one logger should pass the same id they prefix stderr with.
    """
    # NEW (Task 3): validate args before env precondition
    _validate_correlation_id(correlation_id)
    _validate_timeouts(options or CompressOptions())

    # Lazy native-dep boot check (cached for the process lifetime via
    # functools.cache on get_environment_report). Raises EnvironmentError
    # with a friendly install hint if tesseract/qpdf/openjpeg are missing
    # or below their floors. Library callers only pay the subprocess
    # probe cost once, on first compress() call in the process.
    from hankpdf._environment import assert_environment_ready

    # jpeg_encoder="pillow" never looks for cjpeg, so the check does not either.
    assert_environment_ready(probe_mozjpeg=(options or CompressOptions()).jpeg_encoder == "auto")

    t0 = time.monotonic()
    options = options or CompressOptions()
    deadline = t0 + options.total_timeout_seconds if options.total_timeout_seconds > 0 else None

    def _check_total_timeout(phase: str) -> None:
        """Raise TotalTimeoutError if the cumulative wall-clock since t0
        exceeds options.total_timeout_seconds.

        Called between pipeline phases (post-triage, post-per-page, post-
        merge, post-verify). ``total_timeout_seconds=0`` disables the
        watchdog entirely.
        """
        budget = options.total_timeout_seconds
        if budget <= 0:
            return
        elapsed = time.monotonic() - t0
        if elapsed > budget:
            msg = f"total_timeout_seconds={budget} exceeded after {phase}: {elapsed:.2f}s elapsed"
            raise TotalTimeoutError(msg)

    def _emit(
        phase: str,
        message: str,
        *,
        current: int = 0,
        total: int = 0,
        strategy: str | None = None,
        ratio: float | None = None,
        input_bytes: int | None = None,
        output_bytes: int | None = None,
        verifier_passed: bool | None = None,
    ) -> None:
        if progress_callback is not None:
            progress_callback(
                ProgressEvent(
                    phase=phase,  # type: ignore[arg-type]
                    message=message,
                    current=current,
                    total=total,
                    strategy=strategy,
                    ratio=ratio,
                    input_bytes=input_bytes,
                    output_bytes=output_bytes,
                    verifier_passed=verifier_passed,
                ),
            )

    # GUARD: options that promise an output this build cannot make. Placed
    # before triage so the error is actionable even on empty input.
    _raise_if_not_built(options)

    # ── Host-resource envelope check (Task 8) ──────────────────────────
    # Fires BEFORE triage / per-page gate / passthrough / executor setup
    # so a host with insufficient available RAM gets a clean refusal
    # regardless of whether the input would otherwise short-circuit
    # (0-page input, whole-doc passthrough, corrupt-PDF refusal, etc.).
    # Uses the user's *requested* worker count (not clamped to n_pages)
    # so the error reflects user intent.
    #
    # The thread-pool escape hatch (HANKPDF_POOL=thread) deliberately
    # bypasses this check — applying RLIMIT_AS to threads would cap the
    # parent. Tests and library callers that want to disable the check
    # also use ``CompressOptions(max_worker_memory_mb=0)``.
    _pool_kind_for_check = os.environ.get("HANKPDF_POOL", "process").lower()
    if _pool_kind_for_check != "thread":
        # The worker count adapts to the budget at dispatch time, so the
        # question here is only whether ONE worker can get a useful cap.
        _check_mem_cap = _compute_worker_mem_cap(len(input_data), 1, options)
        if _check_mem_cap > 0 and _check_mem_cap < _MIN_WORKER_CAP_BYTES:
            _msg = (
                f"computed worker memory cap {_check_mem_cap / 1024**2:.0f} MB is below "
                "the 256 MB minimum even for one worker (host RAM pressure). "
                "Free memory before retrying."
            )
            raise HostResourceError(_msg)

    # Lazy imports of engine modules so ``from hankpdf import CompressOptions``
    # doesn't pay the startup cost of loading pdfium / OpenCV / Tesseract.
    from hankpdf.engine.canonical import canonical_input_sha256
    from hankpdf.engine.verifier import _VerifierAggregator

    # --- Triage: the structure probe ---
    # The first parse of the input runs in a capped worker job (section 9.9
    # of docs/SPEC.md): the calling process opens the document below only
    # after a probe survived the same reads. _probe_code names a probe that
    # ran in this process (the opt-out, or no worker process).
    _emit("triage", f"triage: {len(input_data):,} bytes input")
    tri, _probe_code = _probe_document(
        input_data,
        password=options.password,
        options=options,
        only_pages=only_pages,
        deadline=deadline,
    )
    _probe_warnings = _run_location_warnings(tri.notes)
    if _probe_code is not None:
        _probe_warnings = (*_probe_warnings, _probe_code)

    # Validate + apply only_pages filter (0-indexed, sorted). Every read of
    # the document from here to the page jobs goes through the functions
    # that the probe ran (_probe_reads): the probe survived the same calls.
    decision = _enforce_input_policy(tri, options, input_data)
    _selected_indices = _select_pages(tri, only_pages)
    # A selection that leaves pages out: no returned document may hold an
    # unselected page, so a passthrough returns the verbatim subset.
    _is_subset = len(_selected_indices) < tri.pages
    _subset_cache: list[tuple[bytes, tuple[str, ...], tuple[str, ...]]] = []

    def _subset_prover() -> Prover:
        """Return the prover of the resource pruning of this run's page subset.

        The proof renders the kept pages, so it runs in a capped worker job
        (the cap of one page job, the time left of total_timeout_seconds).
        It runs in this process only when the page jobs of this run do so
        by HANKPDF_INLINE_BELOW_PAGES (hankpdf.sandbox.prover).
        """
        from hankpdf.sandbox.prover import subset_prover

        return subset_prover(
            n_pages=len(_selected_indices),
            mem_cap_bytes=_compute_worker_mem_cap(len(input_data), 1, options),
            deadline=deadline,
        )

    def _verbatim_subset() -> tuple[bytes, tuple[str, ...], tuple[str, ...]]:
        """Return the selected pages as they are (extract_pages), the strips and the warnings."""
        if not _subset_cache:
            from hankpdf.engine.assembly import SubsetStats as _SubsetStats
            from hankpdf.engine.assembly import extract_pages

            _stats = _SubsetStats()
            _data, _strips = extract_pages(
                input_data,
                _selected_indices,
                keep_embedded_files=options.allow_embedded_files,
                password=options.password,
                subset_stats=_stats,
                prover=_subset_prover(),
                deadline=deadline,
            )
            _extra: list[str] = []
            if _stats.pages_kept_whole:
                _extra.append(f"removed-page-resources-may-remain-{_stats.pages_kept_whole}")
            if tri.is_encrypted:
                _extra.append("output-not-encrypted")
            _subset_cache.append((_data, _strips, tuple(_extra)))
        return _subset_cache[0]

    _emit(
        "triage_complete",
        (
            f"triage complete: {tri.pages} pages, classification={tri.classification}, "
            f"encrypted={tri.is_encrypted}, signed={tri.is_signed}"
            + (
                f" — processing {len(_selected_indices)}/{tri.pages} pages"
                if only_pages is not None
                else ""
            )
        ),
        total=len(_selected_indices),
    )

    _check_signed_selection(decision, len(_selected_indices), tri.pages)
    if decision is PolicyDecision.PASSTHROUGH_PRESERVE_SIGNATURE:
        # Signed input + preserve_signatures=True → return bytes verbatim
        # so the signature stays valid. No pipeline, no rewrite, no merge.
        wall_ms = int((time.monotonic() - t0) * 1000)
        return input_data, _build_passthrough_report(
            input_data,
            pages=tri.pages,
            wall_ms=wall_ms,
            reason="passthrough-signed: preserve_signatures=True",
            warning_code="passthrough-signed",
            correlation_id=correlation_id,
            tri=tri,
            run_warnings=_probe_warnings,
        )
    _check_total_timeout("triage")

    # --- Passthrough: min_input_mb floor ---
    # If the input is below the configured minimum size, return it
    # unchanged. The MRC pipeline's per-page overhead (~2-3 s/page even
    # in --mode fast) isn't worth the ratio gain on small files; batch
    # operators set this to skip anything already below their quota.
    # Must fire BEFORE the expensive pdfium open / page-split phase.
    input_mb = len(input_data) / (1024 * 1024)
    if _below_min_input(options, input_data):
        wall_ms = int((time.monotonic() - t0) * 1000)
        reason = f"input {input_mb:.3f} MB below min_input_mb={options.min_input_mb} MB"
        if _is_subset:
            subset_data, subset_strips, subset_warnings = _verbatim_subset()
            return subset_data, _build_passthrough_report(
                input_data,
                pages=len(_selected_indices),
                wall_ms=wall_ms,
                reason=reason,
                warning_code="passthrough-min-input-mb",
                tri=tri,
                correlation_id=correlation_id,
                output_data=subset_data,
                strips=subset_strips,
                extra_warnings=subset_warnings,
                run_warnings=_probe_warnings,
            )
        return input_data, _build_passthrough_report(
            input_data,
            pages=tri.pages,
            wall_ms=wall_ms,
            reason=reason,
            warning_code="passthrough-min-input-mb",
            tri=tri,
            correlation_id=correlation_id,
            run_warnings=_probe_warnings,
        )

    # ── Per-page MRC gate ────────────────────────────────────────────
    # Score every page once (cheap pikepdf walk: image_xobject_bytes /
    # page_byte_budget). True = MRC-worthy, False = verbatim copy.
    # If no page meets the threshold AND no flag forces full MRC, the
    # input passes through unchanged at <1s wall. Otherwise the
    # per-page flag is threaded into _WorkerInput and the worker
    # short-circuits the pipeline for verbatim pages.
    #
    # The gate is disabled (every page MRC'd) when:
    #   --re-ocr            → Tesseract on every page; verbatim incompatible.
    #   --strip-text-layer  → no-text-layer output; verbatim preserves it.
    #   --legal-mode        → CCITT G4 archival profile re-encodes every page;
    #                          verbatim copy would defeat the legal codec
    #                          guarantee.
    #   --verify (skip_verify=False) → verbatim pages would feed synthetic
    #                          PageVerdict values into _VerifierAggregator
    #                          and pollute the aggregate ssim/lev/digit
    #                          metrics on partial-passthrough runs.
    _reads = _read_pages(input_data, tri, options, _selected_indices)
    _check_total_timeout("page metadata")
    _mrc_flags = list(_reads.mrc_flags)

    # The gate no longer short-circuits the document: a page that is not
    # MRC-worthy takes the in-place path, which can still recompress its
    # photos, and the structural save can still shrink the file. The
    # min_ratio floor below decides whether the result is worth returning.

    # --- Per-page recompress ---
    # The mode DPI caps every page render. Each worker makes the plan of its
    # own page (render, background and escalation DPI) from the page's images.
    mode_dpi = 200 if options.mode == "fast" else 300
    # Resolve the per-mode background DPI and chroma once. An explicit
    # option wins over the mode default.
    from hankpdf.engine.profile import resolve_background_profile

    profile_bg_dpi, bg_chroma = resolve_background_profile(options)
    is_safe = options.mode == "safe"

    # Each worker (parallel or serial) gets only its own 1-page PDF, never
    # the whole source. The slice carries the catalog entries that change
    # how the page is drawn (hankpdf.engine.page_slice: the optional
    # content). Byproduct: the length of the slice without that context is
    # the page's input bytes, used for the ratio display and the candidate
    # choice. The reach decides which shared image may change
    # (inplace.veto_unaccepted, before the assembly below).
    page_sizes = _reads.page_sizes
    _page_reach = _reads.reach
    _shared_by_index = None if _page_reach is None else _page_reach.shared_bytes

    lev_ceiling = 0.02 if is_safe else 0.05
    ssim_floor = 0.92

    warnings_list: list[str] = list(_probe_warnings)
    if options.skip_verify:
        warnings_list.append("verifier-skipped")
    if _shared_by_index is None and options.mode == "fast":
        # Without a known shared cost, fast mode keeps marked or incompletely
        # scanned pages in place.
        warnings_list.append("shared-objects-unknown-fast-pages-kept-in-place")
    if _find_binary("jbig2") is None:
        warnings_list.append("jbig2enc-unavailable-using-flate-fallback")

    # Fast mode forces JPEG on the bg path: JPEG2000 via Pillow/OpenJPEG is
    # ~1-2 s/page at 300 DPI (+3-6 min on a 200-page doc). Users who asked
    # for fast explicitly traded ratio for speed — don't silently undo that.
    # Emit a warning so a user who set bg_codec=jpeg2000 isn't surprised.
    effective_bg_codec = options.bg_codec
    if options.mode == "fast" and options.bg_codec == "jpeg2000":
        warnings_list.append("bg-codec-jpeg2000-demoted-fast-mode")
        effective_bg_codec = "jpeg"
    verifier_agg = _VerifierAggregator()
    strategy_counts: dict[str, int] = {
        "text_only": 0,
        "photo_only": 0,
        "mixed": 0,
        "in_place": 0,
        "already_optimized": 0,
        # ARCHITECTURE 4.3.1 region-aware routes (additive).
        "blank": 0,
        "text_and_pictures": 0,
        "mixed_and_pictures": 0,
    }
    # In-place path settings, resolved once for every worker.
    from hankpdf.engine.inplace import (
        DOCUMENT_RECORD_MAX,
        InplaceStats,
        StreamEdit,
        intern_edits,
        settings_from_options,
    )

    inplace_settings = settings_from_options(options, chroma_subsampling=_CHROMA_TO_PIL[bg_chroma])
    # Image records of the in-place and verbatim pages, by source index.
    image_updates_by_index: dict[int, tuple[Any, ...]] = {}
    # The strategy of each page result, and the record count that the parent
    # holds (bounded by DOCUMENT_RECORD_MAX; the pages past it are counted).
    _strategy_by_index: dict[int, str] = {}
    _records_held: list[int] = [0]
    _records_dropped: set[int] = set()
    # Pages where the worker planned both candidates: which one won.
    candidate_by_page: dict[int, str] = {}
    # Pages whose MRC result was below the page quality floor: where they went.
    floor_by_page: dict[int, str] = {}
    # The OCR overlays of the kept pages (--ocr), by source index, and the
    # payload bytes that the parent holds (bounded by
    # OVERLAY_DOCUMENT_BYTES_MAX; the pages past it are named).
    from hankpdf.engine.text_overlay import OVERLAY_DOCUMENT_BYTES_MAX

    ocr_overlays_by_index: dict[int, Any] = {}
    _overlay_bytes_held: list[int] = [0]
    _overlays_dropped: set[int] = set()

    # Pages whose background layer took a coarser DPI, by divisor ("1/2").
    coarse_backgrounds: dict[str, int] = {}
    # JPEG layers of the output by the encoder that made them.
    jpeg_layer_encoders: dict[str, int] = {"pillow": 0, "mozjpeg": 0}

    # Page results accumulate by original index; output merges in sorted order
    # regardless of completion order (matters when parallel).
    # Pages the workers rebuilt, by source index. Verbatim pages need no
    # entry: the output is built from the source document, where they are.
    page_pdfs_by_index: dict[int, RecomposedPage] = {}
    _done_pages: set[int] = set()
    _verbatim_pages: set[int] = set()

    _worker_wall_ms_total: list[int] = []
    _edit_cache: dict[StreamEdit, StreamEdit] = {}
    _proposals: dict[int, int] = {}
    _verdicts: dict[int, Any] = {}

    def _merge_result(pos: int, result: _PageResult) -> None:
        """Accumulate a worker result into parent state + emit page_done."""
        _done_pages.add(result.page_index)
        _strategy_by_index[result.page_index] = result.strategy_name
        if result.strategy_name == "in_place":
            _proposals[result.page_index] = sum(
                u.decision == "replace" for u in result.image_updates
            )
        if result.image_updates:
            # The parent holds at most DOCUMENT_RECORD_MAX records. A page
            # past it keeps no records: it then votes for no change, and
            # veto_unaccepted keeps every image that it reaches.
            if _records_held[0] + len(result.image_updates) > DOCUMENT_RECORD_MAX:
                _records_dropped.add(result.page_index)
            else:
                _records_held[0] += len(result.image_updates)
                image_updates_by_index[result.page_index] = intern_edits(
                    result.image_updates, _edit_cache
                )
        if result.ocr_overlay is not None:
            _cost = result.ocr_overlay.payload_bytes
            if _overlay_bytes_held[0] + _cost > OVERLAY_DOCUMENT_BYTES_MAX:
                _overlays_dropped.add(result.page_index)
            else:
                _overlay_bytes_held[0] += _cost
                ocr_overlays_by_index[result.page_index] = result.ocr_overlay
        if result.candidate_winner:
            candidate_by_page[result.page_index] = result.candidate_winner
        if result.quality_floor_fallback:
            floor_by_page[result.page_index] = result.quality_floor_fallback
        if result.strategy_name not in ("already_optimized", "in_place"):
            page_pdfs_by_index[result.page_index] = RecomposedPage(
                composed_pdf=result.composed_bytes
            )
        warnings_list.extend(w for w in result.per_page_warnings if w not in _probe_warnings)
        # 1-indexed: failing_pages, the drift error and the verifier-fail
        # warning name pages as the page-N- warning codes do.
        if not options.skip_verify:
            _verdicts[result.page_index] = result.verdict
        strategy_counts[result.strategy_name] += 1
        if result.background_divisor > 1:
            key = f"1/{result.background_divisor}"
            coarse_backgrounds[key] = coarse_backgrounds.get(key, 0) + 1
        for _enc, _n in result.jpeg_layer_encoders.items():
            jpeg_layer_encoders[_enc] = jpeg_layer_encoders.get(_enc, 0) + _n
        if result.strategy_name == "already_optimized":
            _verbatim_pages.add(result.page_index)
        _worker_wall_ms_total.append(result.worker_wall_ms)
        # Under skip_verify the worker synthesizes a trivially-passing
        # verdict so it can still be aggregated; don't let that leak
        # into the progress event as "verifier=pass". Emit None (tri-
        # state) and surface "skipped" in the human-readable message.
        if options.skip_verify:
            v_passed: bool | None = None
            v_label = "skipped"
        else:
            v_passed = result.verdict.passed
            v_label = "pass" if result.verdict.passed else "fail"
        _emit(
            "page_done",
            f"page {result.page_index + 1}/{tri.pages} done: strategy={result.strategy_name}, "
            f"{result.input_bytes:,}→{result.output_bytes:,} bytes "
            f"({result.ratio:.2f}x), worker={result.worker_wall_ms}ms, "
            f"verifier={v_label}",
            current=pos,
            total=len(_selected_indices),
            strategy=result.strategy_name,
            ratio=result.ratio,
            input_bytes=result.input_bytes,
            output_bytes=result.output_bytes,
            verifier_passed=v_passed,
        )

    # Remove what dead runs left in the temporary directory: run directories
    # and scratch directories that hold page rasters (hankpdf._scratch: only
    # marked directories of this user whose owner process is gone, older than
    # ten minutes). It never raises.
    from hankpdf._scratch import sweep_stale_scratch_dirs

    sweep_stale_scratch_dirs()

    def make_input(i: int, memory_cap: int) -> _WorkerInput:
        _check_total_timeout("page slice")
        piece = slicer.slice(i)
        _check_total_timeout("page slice")
        return _WorkerInput(
            input_page_pdf=piece.data,
            context_bytes=piece.context_bytes,
            optional_content=piece.optional_content,
            context_complete=piece.context_complete,
            memory_cap_bytes=memory_cap,
            page_index=i,
            page_size=page_sizes[i],
            mode_dpi=mode_dpi,
            profile_bg_dpi=profile_bg_dpi,
            bg_chroma_subsampling=bg_chroma,
            effective_bg_codec=effective_bg_codec,
            options=options,
            is_safe=is_safe,
            lev_ceiling=lev_ceiling,
            ssim_floor=ssim_floor,
            mrc_worthy=_mrc_flags[i],
            inplace_settings=inplace_settings,
            shared_bytes=None if _shared_by_index is None else _shared_by_index.get(i, 0),
            shared_image_bytes=0 if _page_reach is None else _page_reach.shared_image_bytes[i],
        )

    # Every page job runs in a worker process, under the worker memory cap,
    # the RSS watchdog and a timeout that stops the work. The in-process
    # path is the opt-out (HANKPDF_INLINE_BELOW_PAGES) and the fallback
    # when no worker process can start here; the report names both.
    n_workers = _resolve_worker_count(options, len(_selected_indices))
    _inline_below = _inline_below_pages()
    # The parent cannot see a page's render plan (it is made in the worker),
    # so the memory need of the largest page is bounded at the mode DPI. A
    # page that is not MRC-worthy still does work on the in-place path, so
    # every page counts.
    _page_need = max(
        (
            _page_need_upper_bound_bytes(page_sizes[i], mode_dpi, _reads.user_units[i])
            for i in _selected_indices
        ),
        default=_PAGE_NEED_BASE_BYTES,
    )

    # Observability hooks for CompressReport.worker_memory_cap_bytes and
    # worker_peak_rss_max_bytes (schema v5). The pool path sets them; an
    # in-process run leaves them at 0 (no worker process, no watchdog).
    _run_mem_cap: int = 0
    _run_wd_state: _WatchdogState | None = None

    def _page_error_context(page_index: int, exc: BaseException) -> str:
        return f"compression failed on page {page_index + 1}/{tri.pages}: {exc}"

    from hankpdf.engine.page_slice import PageSlicer

    _in_process = len(_selected_indices) < _inline_below
    if _in_process:
        warnings_list.append(f"ran-in-process-inline-below-{_inline_below}-pages")
    elif _selected_indices:
        try:
            with (
                pikepdf.open(io.BytesIO(input_data), password=options.password or "") as src,
                PageSlicer(src) as slicer,
            ):
                _run_mem_cap, _run_wd_state = _run_pages_in_pool(
                    _selected_indices,
                    make_input=make_input,
                    n_workers=max(1, n_workers),
                    options=options,
                    t0=t0,
                    page_need=_page_need,
                    input_size=len(input_data),
                    total_pages=tri.pages,
                    emit=_emit,
                    merge=_merge_result,
                    error_context=_page_error_context,
                    warnings_list=warnings_list,
                )
        except _PoolUnavailableError as e:
            from hankpdf.cli.warning_codes import emit as _emit_warning

            _cause = e.__cause__ if e.__cause__ is not None else e
            warnings_list.append("worker-process-unavailable-ran-in-process")
            _write_stderr(
                _emit_warning(
                    "W-WORKER-PROCESS-UNAVAILABLE",
                    f"no worker process can start here ({type(_cause).__name__}: {_cause}); "
                    "the pages run in the calling process, without the worker memory "
                    "cap, the RSS watchdog or a timeout that stops the work",
                )
                + "\n"
            )
            _in_process = True
    if _in_process:
        # The in-process run has no worker cap, but the raster guard uses
        # the cap that one worker would get.
        _guard_cap = _plan_workers_for_memory(1, _page_need, len(input_data), options)[1]
        with (
            pikepdf.open(io.BytesIO(input_data), password=options.password or "") as src,
            PageSlicer(src) as slicer,
        ):
            _run_pages_in_process(
                _selected_indices,
                make_input=partial(make_input, memory_cap=_guard_cap),
                options=options,
                t0=t0,
                total_pages=tri.pages,
                emit=_emit,
                merge=_merge_result,
                error_context=_page_error_context,
            )

    # Parallelism diagnostic. Compare the sum of per-worker wall times to
    # the pages-phase wall time. If workers truly parallelize, the sum is
    # much bigger than the wall (N cores worth of work packed into 1 core
    # worth of wall). If workers end up serialized (thermal throttle,
    # single-core, scheduler contention), the sum approximately equals wall.
    if _worker_wall_ms_total:
        _total_worker_ms = sum(_worker_wall_ms_total)
        _pages_phase_ms = int((time.monotonic() - t0) * 1000)
        _efficiency = _total_worker_ms / max(1, _pages_phase_ms)
        _emit(
            "triage",
            f"parallelism: sum(worker)={_total_worker_ms}ms, wall={_pages_phase_ms}ms, "
            f"efficiency={_efficiency:.2f}x "
            f"(ideal={len(_worker_wall_ms_total)}x if fully parallel, "
            f"1.0x = no parallelism)",
        )

    _check_total_timeout("per-page")

    assert _done_pages == set(_selected_indices), (
        f"{len(_done_pages)} pages finished but {len(_selected_indices)} were selected"
    )

    n_color_discarded = sum(1 for w in warnings_list if "color-detected-in-monochrome-mode" in w)
    if n_color_discarded > 0:
        warnings_list.append(f"force-monochrome-discarded-color-on-{n_color_discarded}-pages")

    _edit_cache.clear()
    image_updates_by_index = _vote_on_shared_images(
        input_data,
        options=options,
        image_updates_by_index=image_updates_by_index,
        selected=_selected_indices,
        strategy_by_index=_strategy_by_index,
        rebuilt=set(page_pdfs_by_index),
        records_dropped=_records_dropped,
        reach=_page_reach,
        strategy_counts=strategy_counts,
        verbatim_pages=_verbatim_pages,
        warnings_list=warnings_list,
        deadline=deadline,
    )

    def _final_counts(by_page: dict[int, str]) -> dict[str, int]:
        counts = Counter(
            "verbatim" if page in _verbatim_pages else winner for page, winner in by_page.items()
        )
        return dict(sorted(counts.items()))

    # Assemble: the output is the source document with the rebuilt pages'
    # content swapped in, the unselected pages removed, and the allow-list
    # sanitizer applied (hankpdf.engine.assembly / hankpdf.engine.sanitize).
    _emit(
        "merge_start",
        f"merging {len(_selected_indices)} pages into output PDF",
        total=len(_selected_indices),
    )
    inplace_stats = InplaceStats()
    from hankpdf.engine.assembly import SaveStats, SubsetStats
    from hankpdf.engine.text_overlay import (
        REFUSED_CONTENTS,
        REFUSED_RESOURCES,
        OverlayStats,
    )

    save_stats = SaveStats()
    subset_stats = SubsetStats()
    overlay_stats = OverlayStats()
    output_bytes, strips = assemble_output(
        input_data,
        password=options.password,
        selected=sorted(_selected_indices),
        recomposed=page_pdfs_by_index,
        image_updates=image_updates_by_index,
        inplace_stats=inplace_stats,
        # The structural save stops re-deflating streams at the total timeout.
        deadline=deadline,
        save_stats=save_stats,
        keep_embedded_files=options.allow_embedded_files,
        subset_stats=subset_stats,
        prover=_subset_prover() if _is_subset else None,
        ocr_overlays=ocr_overlays_by_index,
        overlay_stats=overlay_stats,
    )
    # Assembly can refuse a record even after voting (a shared mask or
    # a source mismatch). A page with no applied edit stayed verbatim.
    for index in _proposals:
        if not inplace_stats.applied_by_page[index] and index not in _verbatim_pages:
            _verbatim_pages.add(index)
            strategy_counts["in_place"] -= 1
            strategy_counts["already_optimized"] += 1
    # --ocr on kept pages: each page without its overlay is named with the reason.
    warnings_list.extend(
        f"page-{_i + 1}-ocr-text-not-added-page-kept-overlay-budget"
        for _i in sorted(_overlays_dropped)
    )
    for _i, _reason in sorted(overlay_stats.refused.items()):
        if _reason == REFUSED_RESOURCES:
            warnings_list.append(f"page-{_i + 1}-ocr-text-not-added-page-kept-resources-unreadable")
        elif _reason == REFUSED_CONTENTS:
            warnings_list.append(f"page-{_i + 1}-ocr-text-not-added-page-kept-contents-unreadable")
        else:
            warnings_list.append(f"page-{_i + 1}-ocr-text-not-added-page-kept-page-size-mismatch")
    if overlay_stats.pages_with_overlay:
        warnings_list.append(f"ocr-text-added-kept-pages-{overlay_stats.pages_with_overlay}")
    if save_stats.flate_streams_skipped:
        warnings_list.append(f"flate-recompress-skipped-{save_stats.flate_streams_skipped}")
    if save_stats.qpdf_decodable_chains:
        warnings_list.append(
            f"object-streams-uncompressed-{save_stats.qpdf_decodable_chains}",
        )
    if tri.is_encrypted:
        # The output is not encrypted and has every permission.
        warnings_list.append("output-not-encrypted")
    if subset_stats.pages_kept_whole:
        # A page subset could not prove some kept pages' resources private:
        # shared resources of removed pages may remain (subset_resources).
        warnings_list.append(
            f"removed-page-resources-may-remain-{subset_stats.pages_kept_whole}",
        )
    _emit(
        "merge_complete",
        f"merge complete: {len(output_bytes):,} bytes "
        f"(ratio {len(input_data) / max(1, len(output_bytes)):.2f}x)",
        ratio=len(input_data) / max(1, len(output_bytes)),
    )

    _check_total_timeout("merge")

    # --- Passthrough: min_ratio floor ---
    # If realized compression ratio is below options.min_ratio, return
    # the ORIGINAL input — a user who set min_ratio=1.5 doesn't want an
    # output bigger than the input. Must fire BEFORE the verifier so we
    # don't waste wall time re-OCRing a shard we're about to discard.
    # The ratio of a selection is taken against its verbatim subset: one
    # page of six would otherwise read as a 6 x gain.
    _ratio_base = len(_verbatim_subset()[0]) if _is_subset and options.min_ratio > 0 else None
    realized_ratio = (len(input_data) if _ratio_base is None else _ratio_base) / max(
        1, len(output_bytes)
    )
    if options.min_ratio > 0 and realized_ratio < options.min_ratio:
        wall_ms = int((time.monotonic() - t0) * 1000)
        # The input comes back as it is: no OCR text that --ocr found is in it.
        _ocr_dropped = ("ocr-text-not-added-passthrough-ratio-floor",) if options.ocr else ()
        reason = (
            f"realized ratio {realized_ratio:.2f}x below "
            f"min_ratio={options.min_ratio}x; returning original input"
        )
        # One set of run fields for both branches: a passthrough after the
        # page jobs still says where they ran and under which cap.
        _run_fields: dict[str, Any] = {
            "tri": tri,
            "correlation_id": correlation_id,
            "run_warnings": (*_run_location_warnings(warnings_list), *_ocr_dropped),
            "worker_memory_cap_bytes": _run_mem_cap,
            "worker_peak_rss_max_bytes": _run_wd_state.peak_rss if _run_wd_state else 0,
        }
        if _is_subset:
            subset_data, subset_strips, subset_warnings = _verbatim_subset()
            return subset_data, _build_passthrough_report(
                input_data,
                pages=len(_selected_indices),
                wall_ms=wall_ms,
                reason=reason.replace("original input", "the selected pages unchanged"),
                warning_code="passthrough-ratio-floor",
                output_data=subset_data,
                strips=subset_strips,
                extra_warnings=subset_warnings,
                **_run_fields,
            )
        return input_data, _build_passthrough_report(
            input_data,
            pages=tri.pages,
            wall_ms=wall_ms,
            reason=reason,
            warning_code="passthrough-ratio-floor",
            **_run_fields,
        )

    if not options.skip_verify:
        # A partial veto or a different shared resolution invalidates the
        # worker score. Reopen only those pages, in output order, after the
        # ratio gate. Fully vetoed pages have the unchanged verdict.
        recheck = set(inplace_stats.substituted)
        for i, count in _proposals.items():
            if i in _verbatim_pages:
                _verdicts[i] = _unchanged_verdict(options)
            elif inplace_stats.applied_by_page[i] != count:
                recheck.add(i)
        if recheck:
            from hankpdf.sandbox.job import run_capped_job

            inline = _in_process or _THREAD_POOL_CODE in warnings_list
            cap = (
                _plan_workers_for_memory(1, _page_need, len(input_data), options)[1]
                if inline
                else _run_mem_cap
            )
            with (
                pikepdf.open(io.BytesIO(input_data), password=options.password or "") as src,
                PageSlicer(src) as slicer,
                pikepdf.open(io.BytesIO(output_bytes)) as saved,
                PageSlicer(saved) as output_slicer,
            ):
                for position, i in enumerate(_selected_indices):
                    if i not in recheck:
                        continue
                    winput = make_input(i, cap)
                    page_pdf = output_slicer.slice(position).data
                    _check_total_timeout("final page verification")
                    if inline:
                        verdict, notes = _verify_assembled_page(winput, page_pdf)
                    else:
                        timeout, total_binds = _probe_timeout(options, deadline)
                        try:
                            verdict, notes = run_capped_job(
                                _verify_assembled_page,
                                winput,
                                page_pdf,
                                mem_cap_bytes=cap,
                                timeout_seconds=timeout,
                            )
                        except PerPageTimeoutError:
                            if total_binds:
                                msg = "total_timeout_seconds ended during final page verification"
                                raise TotalTimeoutError(msg) from None
                            raise
                    _check_total_timeout("final page verification")
                    _verdicts[i] = verdict
                    warnings_list.extend(note for note in notes if note not in warnings_list)
        for i in _selected_indices:
            verifier_agg.merge(i + 1, _verdicts[i])

    # --ocr on pages that kept their content: one job-wide count.
    _ocr_kept = sum(1 for w in warnings_list if "-ocr-text-not-added-page-kept-" in w)
    if _ocr_kept:
        warnings_list.append(f"ocr-text-not-added-pages-kept-{_ocr_kept}")

    verifier_result = (
        verifier_agg.skipped_result() if options.skip_verify else verifier_agg.result()
    )
    if verifier_result.status == "fail":
        # Drift stops the run in every mode unless the caller accepts it:
        # the verifier ran because the caller asked for it (skip_verify=False).
        if not options.accept_drift:
            summary = verifier_agg.failure_summary()
            failing = list(verifier_result.failing_pages)
            failing_display = (
                f"pages {failing}"
                if len(failing) <= _FAILING_PAGES_INLINE_LIMIT
                else f"{len(failing)} pages ({failing[:5]} ... {failing[-3:]})"
            )
            msg = (
                f"content drift on {failing_display}.\n\n"
                f"{summary}\n\n"
                f"raw metrics: ocr_lev={verifier_result.ocr_levenshtein:.4f}, "
                f"ssim_global={verifier_result.ssim_global:.4f}, "
                f"ssim_tile_min={verifier_result.ssim_min_tile:.4f}, "
                f"digit_multiset_match={verifier_result.digit_multiset_match}, "
                f"color_preserved={verifier_result.color_preserved}\n\n"
                f"to proceed anyway (accepts drift): --accept-drift"
            )
            raise ContentDriftError(msg)
        # Warning codes must stay grep-friendly — no brackets, no spaces.
        # _format_verifier_failing_pages caps at the first 10 ids with a
        # +N suffix for longer lists.
        warnings_list.append(
            "verifier-fail-accept-drift-pages-"
            f"{_format_verifier_failing_pages(verifier_result.failing_pages)}",
        )

    # --- Hashes ---
    input_sha = hashlib.sha256(input_data).hexdigest()
    output_sha = hashlib.sha256(output_bytes).hexdigest()
    # The canonical hash is optional: any error while it is made (a malformed
    # shape that the canonical save does not accept) gives None, never a raw
    # exception after every page job, the assembly and the save have run.
    try:
        canonical_sha: str | None = canonical_input_sha256(input_data, password=options.password)
    except Exception:  # an optional value; the output is already made
        canonical_sha = None

    wall_ms = int((time.monotonic() - t0) * 1000)
    ratio = len(input_data) / max(1, len(output_bytes))
    status: Literal["ok", "drift_aborted"] = "ok"
    exit_code = 0

    # Build the audit-sidecar fields (Wave 5 / C2). build_info is cached
    # across compress() calls in this process; correlation_id is whatever
    # the caller passed or a fresh UUID4 via CompressReport's default
    # factory.
    from hankpdf.types import _new_correlation_id

    # If some-but-not-all pages were verbatim, emit an aggregate warning
    # so consumers see in the report that the gate fired on some pages.
    # Dash separator (not colon) for grammar consistency with the existing
    # `verifier-fail-...-pages-...` pattern. The actual indices are on
    # report.pages_skipped_verbatim; the count here is for log-grep.
    if _verbatim_pages and len(_verbatim_pages) < tri.pages:
        warnings_list.append(f"pages-skipped-verbatim-{len(_verbatim_pages)}")

    _sig_state = _signature_state(tri, rewritten=True)

    report = CompressReport(
        status=status,
        exit_code=exit_code,
        input_bytes=len(input_data),
        output_bytes=len(output_bytes),
        ratio=ratio,
        pages=len(_selected_indices),
        wall_time_ms=wall_ms,
        engine="mrc",
        engine_version=__engine_version__,
        verifier=verifier_result,
        input_sha256=input_sha,
        output_sha256=output_sha,
        canonical_input_sha256=canonical_sha,
        warnings=tuple(warnings_list),
        strips=strips,
        pages_skipped_verbatim=tuple(sorted(_verbatim_pages)),
        strategy_distribution=dict(strategy_counts),
        background_coarse_pages=dict(coarse_backgrounds),
        jpeg_layer_encoders=dict(jpeg_layer_encoders),
        build_info=_run_build_info(options),
        correlation_id=correlation_id if correlation_id is not None else _new_correlation_id(),
        signature_state=_sig_state,
        signature_invalidated=_sig_state != "none",
        # Schema v5 observability — see SPEC.md §11. _run_mem_cap is the
        # cap actually applied (0 when caps disabled / an in-process run /
        # thread pool). _run_wd_state.peak_rss is the high-water mark
        # observed by the parent-side watchdog (0 when no watchdog ran).
        worker_memory_cap_bytes=_run_mem_cap,
        worker_peak_rss_max_bytes=_run_wd_state.peak_rss if _run_wd_state else 0,
        images_replaced_in_place=inplace_stats.images_replaced,
        bytes_saved_in_place=inplace_stats.bytes_saved,
        image_skip_reasons=dict(sorted(inplace_stats.skip_reasons.items())),
        candidate_wins=_final_counts(candidate_by_page),
        mrc_below_quality_floor=_final_counts(floor_by_page),
    )
    return output_bytes, report


def compress_stream(
    input_stream: IO[bytes],
    output_stream: IO[bytes],
    options: CompressOptions | None = None,
    *,
    correlation_id: str | None = None,
) -> CompressReport:
    """Streaming compression variant. See ``docs/SPEC.md`` §1.2.

    ``correlation_id`` (optional, ``[A-Za-z0-9._:-]{1,64}``) is stamped
    onto the returned :class:`CompressReport`. Pass the same id your
    upstream logger prefixes its lines with so the report can be
    joined back to the calling system's log slice. If omitted, a fresh
    UUID4 hex is generated.
    """
    data = input_stream.read()
    out, report = compress(data, options=options, correlation_id=correlation_id)
    output_stream.write(out)
    return report
