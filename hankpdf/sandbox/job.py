"""Run ONE job in a worker process, with the protection that a page job has.

Use :func:`run_capped_job` for work that decodes data of a hostile document
outside a page job: for example the proof that a pruned page still draws
the same, where pdfium decodes the images of the page. Such work must not
run in the calling process.

The job runs in a fresh worker process, started the way the page pool
starts one (forkserver, or spawn where there is no forkserver), with the
same worker initializer (hankpdf._init_worker): the memory cap, the orphan
guard and the run directory for temporary files. The RSS watchdog of the
pool watches it, and the job is killed when its time ends. When the call
returns or raises, no process of the job is alive.

There is no in-process fallback. When no worker process can start here,
the call raises :class:`WorkerUnavailableError` and the job does not run:
for a caller of this primitive, "cannot isolate" means "do not do it".

The job function must be a module-level function (it is pickled by
reference), and its arguments and its result must be plain picklable
values (bytes, numbers, strings, tuples). A script that calls this at
import time needs ``if __name__ == "__main__":`` (docs/SPEC.md section
9.5).
"""

# The pool machinery (the worker initializer, the watchdog, the end of a
# pool) is private to hankpdf/__init__.py; this module is its second user.
# ruff: noqa: SLF001

from __future__ import annotations

import contextlib
import multiprocessing as mp
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from types import ModuleType
from typing import Any, TypeVar

from hankpdf._scratch import remove_marked_dir
from hankpdf.exceptions import CompressError, MemoryCapExceededError, PerPageTimeoutError

T = TypeVar("T")


class WorkerUnavailableError(CompressError):
    """No worker process can start on this host, so the job did not run.

    The cause is the error of the platform (``__cause__``): a sandbox with
    no semaphores or no fork, a daemon process that cannot have children,
    or a macOS ``TMPDIR`` of 72 characters or more.
    """


class WorkerStoppedError(CompressError):
    """The worker process of the job stopped before it returned, and no memory cap acted.

    A crash in a decoder (SIGSEGV, SIGBUS, an abort) or a kill from outside
    gives this error. ``exit_codes`` holds the exit codes of the workers
    that stopped (a negative code is a signal number), sorted.
    """

    def __init__(self, message: str, exit_codes: tuple[int, ...] = ()) -> None:
        super().__init__(message)
        self.exit_codes = exit_codes

    def __reduce__(self) -> tuple[Any, ...]:
        return (type(self), (str(self), self.exit_codes))


def _name(func: Callable[..., Any]) -> str:
    return f"{getattr(func, '__module__', '?')}.{getattr(func, '__qualname__', repr(func))}"


def _engine() -> ModuleType:
    """Return the hankpdf package, which holds the pool machinery.

    Imported when a job runs, not when this module loads: hankpdf imports
    engine modules at its top, and an engine module may import this one.
    """
    import hankpdf  # noqa: PLC0415 - see the docstring

    return hankpdf


def _start(
    func: Callable[..., Any],
    args: tuple[Any, ...],
    mem_cap_bytes: int,
    run_dir: str | None,
    state: Any,
) -> tuple[Any, Any, Any]:
    """Start the worker and submit the job. Return (executor, future, abort event).

    The worker goes into ``state.workers`` right after the submit (which
    starts it), so the end of the job kills its session. A start-up error
    becomes WorkerUnavailableError; the job has not run.
    """
    hp = _engine()
    ex: Any = None
    try:
        ctx = mp.get_context(
            "forkserver" if "forkserver" in mp.get_all_start_methods() else "spawn"
        )
        abort_event = ctx.Event()
        if ctx.get_start_method() == "forkserver":
            # Only the first start of the forkserver reads the list; a
            # failure there costs speed, not safety.
            with contextlib.suppress(ValueError, RuntimeError):
                ctx.set_forkserver_preload(list(hp._FORKSERVER_PRELOAD))
        ex = ProcessPoolExecutor(
            max_workers=1,
            mp_context=ctx,
            initializer=hp._init_worker,
            initargs=(mem_cap_bytes, abort_event, "", hp._parent_identity(), run_dir),
        )
        fut = ex.submit(func, *args)
        state.record_workers(ex)
    except BaseException as e:
        if ex is not None:
            hp._end_pool(ex, graceful=False, state=state)
        if hp._is_pool_start_error(e):
            msg = (
                f"no worker process can start here ({type(e).__name__}: {e}); "
                f"the job {_name(func)} did not run"
            )
            raise WorkerUnavailableError(msg) from e
        raise
    return ex, fut, abort_event


def _result(fut: Any, ex: Any, state: Any, func: Callable[..., T]) -> T:
    """Return the result of the finished job, or raise its error."""
    hp = _engine()
    try:
        result: T = fut.result()
    except BrokenProcessPool:
        hp._raise_if_watch_failed(state)
        for pid, proc in dict(getattr(ex, "_processes", None) or {}).items():
            code = getattr(proc, "exitcode", None)
            if code is not None:
                state.exitcodes[pid] = code
        if hp._classify_worker_death(state):
            msg = f"the job {_name(func)} exceeded its memory cap"
            if state.stopped:
                used = max(state.stopped.values()) / 1024**2
                msg += f" (the watchdog stopped its worker at {used:,.0f} MiB)"
            raise MemoryCapExceededError(msg) from None
        codes = tuple(sorted({c for c in state.exitcodes.values() if c != -1}))
        msg = (
            f"the worker process of the job {_name(func)} stopped before it "
            f"returned (exit code {hp._format_exit_codes(codes)})"
        )
        raise WorkerStoppedError(msg, codes) from None
    except MemoryError as e:
        # RLIMIT_AS (Linux) refused an allocation inside the worker.
        msg = f"the job {_name(func)} ran out of memory under its cap ({e})"
        raise MemoryCapExceededError(msg) from e
    return result


def run_capped_job(
    func: Callable[..., T],
    *args: Any,
    mem_cap_bytes: int,
    timeout_seconds: float,
) -> T:
    """Run ``func(*args)`` in a fresh worker process and return its result.

    ``mem_cap_bytes`` is the memory cap of the worker (0 = no cap and no
    watchdog: the test escape hatch). ``timeout_seconds`` is the wall-clock
    limit of the job, from the moment it is submitted (it includes the
    start of the worker).

    Raises:
        MemoryCapExceededError: the cap or the watchdog ended the job.
        PerPageTimeoutError: the time ended; the worker was killed.
        WorkerUnavailableError: no worker process can start here; the job
            did not run.
        CompressError: the worker stopped for another reason (a crash in
            a decoder), with its exit code.
        Exception: any error that ``func`` raises reaches the caller as is.
    """
    if mem_cap_bytes < 0:
        msg = f"mem_cap_bytes must be 0 (no cap) or more (got {mem_cap_bytes})"
        raise ValueError(msg)
    if not timeout_seconds > 0:
        msg = f"timeout_seconds must be above 0 (got {timeout_seconds})"
        raise ValueError(msg)
    hp = _engine()
    hp._pin_blas_threads()  # env vars only; the parent gets no cap
    run_dir = hp._make_run_dir()
    try:
        state = hp._WatchdogState()
        ex, fut, abort_event = _start(func, args, mem_cap_bytes, run_dir, state)
        finished = False
        watchdog: Any = None
        try:
            watchdog = hp._start_rss_watchdog(ex, mem_cap_bytes, abort_event, state)
            # In steps of one watchdog sample: a watchdog that cannot do its
            # work ends the job with HostResourceError (no uncapped job).
            done, _ = hp._wait_watched([fut], timeout_seconds, state, "ALL_COMPLETED")
            if not done:
                msg = (
                    f"the job {_name(func)} exceeded timeout_seconds={timeout_seconds:g}; "
                    "its worker process was stopped"
                )
                raise PerPageTimeoutError(msg)
            result = _result(fut, ex, state, func)
            # A watchdog that stopped while the job ran: the job ran uncapped
            # for part of its time, so its result is not used.
            if state.thread_died:
                hp._raise_if_watch_failed(state)
            finished = True
            return result
        finally:
            state.stop_event.set()
            if watchdog is not None:
                watchdog.join(timeout=2)
            hp._end_pool(ex, graceful=finished, state=state)
    finally:
        if run_dir is not None:
            remove_marked_dir(run_dir)
