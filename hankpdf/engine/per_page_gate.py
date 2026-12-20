"""Per-page MRC gate.

Decides which pages go through the MRC pipeline vs verbatim passthrough,
based on the per-page image-byte fraction. Lifted out of
``hankpdf/__init__.py`` in v0.3.0 so the 1455-line module stops growing.

The gate is a pre-filter, not a verifier. Conservative biases (no nested
Form XObject walk, no parent-inherited /Resources) push toward MRC, the
safe direction. See SPEC.md §4.1b.
"""

from __future__ import annotations

from dataclasses import dataclass

from hankpdf.engine.page_classifier import score_pages_for_mrc
from hankpdf.types import CompressOptions, TriageReport


@dataclass(frozen=True, slots=True)
class PerPageGateResult:
    """Outcome of the per-page MRC gate.

    Fields:
        mrc_worthy: per-page bool. True → MRC-worthy; False → the page
            takes the in-place path (hankpdf.engine.inplace).

    The gate emits no warning. When no page meets the threshold, every page
    takes the in-place path and the min_ratio floor decides; there is no
    whole-document shortcut and no ``passthrough-no-image-content`` code
    any more. The caller appends ``pages-skipped-verbatim-N`` after worker
    dispatch, from the pages that actually stayed verbatim.
    """

    mrc_worthy: tuple[bool, ...]


def rasterize_requested(options: CompressOptions) -> bool:
    """Return True when a user flag asks for every page to be rebuilt.

    These flags are orders about the output, and they win over the rule
    that a page with visible text or vector content is never rasterized:
      --strip-text-layer  → the output carries no searchable text;
      --re-ocr            → the text layer comes from Tesseract;
      --force-monochrome  → the output carries no colour;
      --legal-mode        → every page is re-encoded with the archival codec.
    """
    return bool(
        options.re_ocr
        or options.strip_text_layer
        or options.force_monochrome
        or options.legal_codec_profile
    )


def _force_full_pipeline(options: CompressOptions) -> bool:
    """Mirror the existing interlock from compress(): any of these flags
    forces every page through the MRC pipeline.

    Disable conditions (kept in lockstep with the worker fast-path
    assertion at hankpdf/__init__.py:411):
      --re-ocr            → Tesseract on every page; verbatim incompatible.
      --strip-text-layer  → no-text-layer output; verbatim preserves it.
      --legal-mode        → CCITT G4 archival profile re-encodes every page;
                            verbatim copy would defeat the legal codec
                            guarantee.
      --force-monochrome  → every page is rebuilt without colour.
      --verify (skip_verify=False) → verbatim pages would feed synthetic
                            PageVerdict values into _VerifierAggregator
                            and pollute the aggregate ssim/lev/digit
                            metrics on partial-passthrough runs.
    """
    return rasterize_requested(options) or not options.skip_verify


def run_per_page_gate(
    input_data: bytes,
    triage: TriageReport,
    options: CompressOptions,
) -> PerPageGateResult:
    """Score pages and return which pages are MRC-worthy.

    The caller threads ``mrc_worthy`` into ``_WorkerInput.mrc_worthy``
    per page.

    Note: ``score_pages_for_mrc`` takes raw bytes and re-opens via
    pikepdf internally. Reusing the caller's already-open Pdf would be
    a different refactor; staying byte-based preserves call semantics.
    """
    if _force_full_pipeline(options):
        return PerPageGateResult(mrc_worthy=tuple([True] * triage.pages))

    flags = score_pages_for_mrc(
        input_data,
        password=options.password,
        min_image_byte_fraction=options.min_image_byte_fraction,
    )

    # Defensive: if the classifier disagreed with triage on the page count
    # (qpdf-repaired inputs, or a future pikepdf upgrade that changes the
    # iteration semantics), surface the contract drift now rather than
    # IndexError-ing deep in the per-page loop. Coerce to triage's count
    # (the source of truth for everything downstream).
    if len(flags) != triage.pages:
        flags = (list(flags) + [True] * triage.pages)[: triage.pages]

    return PerPageGateResult(mrc_worthy=tuple(flags))
