"""The production prover of the resource pruning of a page subset.

A page subset (``only_pages``, the verbatim subset of a passthrough, each
chunk of ``--max-output-mb``) prunes the resources of its kept pages only
when a prover proves, by rendering, that each page draws the same
(:mod:`hankpdf.engine.subset_resources`). The renders decode the images of
the page, so they must not run in the parent process.

:func:`capped_prover` runs :func:`hankpdf.engine.subset_resources.prove_cases`
as ONE job in a fresh worker process (:func:`hankpdf.sandbox.job.run_capped_job`):
the memory cap of a page job, the RSS watchdog and a timeout. When the job
raises (no worker can start, the timeout, the memory cap, a killed worker),
the prover raises, nothing is pruned, and the run reports
``removed-page-resources-may-remain-N``. There is no fallback to a render
in the parent.

The inline rule. ``HANKPDF_INLINE_BELOW_PAGES`` is the opt-out for trusted
input: when a run processes fewer pages than that value, its page jobs run
in the calling process (:func:`hankpdf._inline_below_pages`). Only then does
the proof run in the calling process too (:func:`inline_prover`). The
fallback of the page jobs when no worker can start does NOT move the proof
into the calling process. :func:`subset_prover` applies the rule.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Final

from hankpdf.engine.subset_resources import (
    PROOF_PIXEL_BUDGET,
    PROOF_TIME_BUDGET_S,
    ProofCase,
    Prover,
    prove_cases,
)
from hankpdf.exceptions import TotalTimeoutError
from hankpdf.sandbox.job import run_capped_job

# Measured 2026-11-12 on an Apple M-series Mac (forkserver) with a load
# average of 17 to 20 from other work. The start of the first worker of a
# process (the forkserver and its preload) took 18.0 s; each later job
# started in 0.04 s to 0.07 s. The proof of every page of the seven public
# corpus files, one capped job per file (302 pages), rendered in 1.1 s to
# 3.6 s per file (14.4 s for all), at most 0.19 s for one page and at most
# 443 million image pixels per file, with a worker peak of 144 MiB.

#: The worker start that a proof job may need: 1.7 times the cold start
#: measured above.
PROOF_STARTUP_S: Final = 30.0

#: The longest render of one case that the job timeout allows for: the last
#: case starts before the render budget ends. 26 times the measured maximum.
PROOF_CASE_S: Final = 5.0

#: The timeout of one proof job: the render budget, the worker start and one case.
PROOF_TIMEOUT_S: Final = PROOF_TIME_BUDGET_S + PROOF_STARTUP_S + PROOF_CASE_S


def _prove_job(
    slices: tuple[bytes, ...],
    pixels: tuple[int, ...],
    pixel_budget: int,
    ends_at: float,
) -> tuple[bool, ...]:
    """The job function: prove each slice in the worker process (plain values in and out).

    ``ends_at`` is a ``time.monotonic()`` value of the parent (the clock is
    the same in every process of the host). No case starts after it, and
    no case starts after :data:`PROOF_TIME_BUDGET_S` of renders, so the
    time that the worker start takes is not given twice.
    """
    time_budget = min(PROOF_TIME_BUDGET_S, ends_at - time.monotonic())
    cases = [ProofCase(slice_pdf=s, pixels=p) for s, p in zip(slices, pixels, strict=True)]
    return tuple(prove_cases(cases, pixel_budget=pixel_budget, time_budget_s=time_budget))


def _time_left(timeout_seconds: float, deadline: float | None) -> float:
    """Return the timeout of a job that starts now; raise when the deadline has passed."""
    left = timeout_seconds
    if deadline is not None:
        left = min(left, deadline - time.monotonic())
    if left <= 0:
        msg = "the total time of the run ended before the proof job; nothing is pruned"
        raise TotalTimeoutError(msg)
    return left


def capped_prover(
    mem_cap_bytes: int,
    timeout_seconds: float = PROOF_TIMEOUT_S,
    *,
    deadline: float | None = None,
) -> Prover:
    """Return a prover that proves all cases of a subset in one capped worker job.

    ``mem_cap_bytes`` is the memory cap of the worker (the cap that a page
    job of the run gets; 0 means no cap, the test escape hatch).
    ``timeout_seconds`` bounds one job, worker start included. ``deadline``
    (a ``time.monotonic()`` value) is the end of the total time of the run:
    a job never runs past it, and no job starts after it (the prover
    raises :class:`TotalTimeoutError`). Inside the job, renders stop after
    :data:`PROOF_TIME_BUDGET_S`, or earlier so that the job ends before its
    timeout.

    The prover raises when the job raises: a caller (``prune_kept_pages``)
    then prunes nothing.
    """

    def prover(cases: Sequence[ProofCase]) -> Sequence[bool]:
        timeout = _time_left(timeout_seconds, deadline)
        # The last case can start just before this time; PROOF_CASE_S
        # bounds its render, so the job returns before its timeout.
        ends_at = time.monotonic() + max(0.0, timeout - PROOF_CASE_S)
        return run_capped_job(
            _prove_job,
            tuple(c.slice_pdf for c in cases),
            tuple(c.pixels for c in cases),
            PROOF_PIXEL_BUDGET,
            ends_at,
            mem_cap_bytes=mem_cap_bytes,
            timeout_seconds=timeout,
        )

    return prover


def inline_prover(*, deadline: float | None = None) -> Prover:
    """Return a prover that renders in the calling process (trusted input only).

    Use it only under the inline rule of the module docstring.
    """

    def prover(cases: Sequence[ProofCase]) -> Sequence[bool]:
        left = _time_left(PROOF_TIME_BUDGET_S, deadline)
        return prove_cases(cases, time_budget_s=left)

    return prover


def subset_prover(*, n_pages: int, mem_cap_bytes: int, deadline: float | None = None) -> Prover:
    """Return the prover of a run that processes ``n_pages`` pages (the inline rule).

    In the calling process when ``n_pages`` is below
    ``HANKPDF_INLINE_BELOW_PAGES``, else in a capped worker job.
    """
    from hankpdf import _inline_below_pages  # noqa: PLC0415 - hankpdf imports this module

    if n_pages < _inline_below_pages():
        return inline_prover(deadline=deadline)
    return capped_prover(mem_cap_bytes, deadline=deadline)
