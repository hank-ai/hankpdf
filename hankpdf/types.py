"""Public data types for the HankPDF API.

See ``docs/SPEC.md`` §1.1 for the full specification. These dataclasses are
the source of truth; any change here is a public-API change.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal, get_args

from hankpdf.exceptions import OptionConflictError

Mode = Literal["fast", "standard", "safe"]
Engine = Literal["mrc", "downsample-only"]
BgCodec = Literal["jpeg", "jpeg2000"]
ChromaSubsampling = Literal["4:4:4", "4:2:2", "4:2:0"]
#: The JPEG encoder of the composer. "auto" uses the optional mozjpeg binary
#: when it is installed (hankpdf.engine.codecs.mozjpeg) and Pillow when it
#: is not. "pillow" always uses Pillow and never looks for mozjpeg.
JpegEncoder = Literal["auto", "pillow"]
Status = Literal["ok", "passed_through", "refused", "drift_aborted"]
VerifierStatus = Literal["pass", "fail", "skipped"]


def _is_finite_number(value: object) -> bool:
    """Check that the option fits in a finite float."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


@dataclass(frozen=True)
class CompressOptions:
    """Compression options. All fields have sensible defaults."""

    # Engine selection. No code reads this field yet: compress() always runs
    # the MRC engine, and "downsample-only" has no effect.
    engine: Engine = "mrc"
    # "jpeg2000" codes the layer at the PSNR that JPEG reaches at the same
    # quality and chroma settings, and keeps the JPEG stream when JPEG 2000
    # does not win. Measured on real scan backgrounds (2026-11-10): 54-66%
    # of the JPEG bytes, at about 1.6 s more encode time per megapixel.
    bg_codec: BgCodec = "jpeg"

    # Quality / ratio knobs
    # Background layer DPI. None means the mode default: 100 in "standard"
    # and "fast", 150 in "safe". An explicit value wins in every mode. See
    # hankpdf.engine.profile.resolve_background_profile.
    target_bg_dpi: int | None = None
    target_color_quality: int = 55  # 0-100 scale (not PSNR dB)
    # Background JPEG chroma subsampling. None means the mode default: 4:2:0
    # in "standard" and "fast", 4:4:4 in "safe". An explicit value wins in
    # every mode.
    bg_chroma_subsampling: ChromaSubsampling | None = None
    # JPEG encoder for the continuous-tone layers. "auto": mozjpeg when it
    # is installed, kept per layer only when it is smaller at the same SSIM;
    # else Pillow. "pillow": Pillow only, so the same input, version and
    # options give the same bytes on every machine.
    jpeg_encoder: JpegEncoder = "auto"
    # In-place image path (hankpdf.engine.inplace). None means the mode
    # default (hankpdf.engine.profile.resolve_inplace_profile). An explicit
    # value wins in every mode.
    # Target resolution of a downsampled image, in DPI (50 to 600). An image
    # is downsampled when its largest effective DPI is above 1.5 x this.
    inplace_target_dpi: int | None = None
    # Per-image quality floor: greyscale SSIM of a re-encoded image against
    # its source (or the area-reduced source at the target size), above 0.5
    # and at most 1.0.
    inplace_ssim_floor: float | None = None
    force_monochrome: bool = False
    mode: Mode = "standard"

    # Archival / legal profile.
    # str because SPEC §1.1 names the profile "ccitt-g4" (a string value);
    # None means "not requested". Bool was wrong — `False is not None` is True,
    # which made the guard in compress() always fire and raise NotImplementedError.
    legal_codec_profile: str | None = None
    # Not built: compress() raises NotImplementedError when this is True, so
    # no output claims PDF/A that it does not meet (like legal_codec_profile).
    target_pdf_a: bool = False

    # OCR behavior:
    # - The output ALWAYS preserves an upstream text layer when one exists
    #   (and it passes a quality heuristic) — searchability is not opt-in
    #   for inputs that arrived searchable.
    # - ``ocr=True`` means "ensure searchable": if no upstream text layer is
    #   present, or the existing one looks like garbage, run Tesseract.
    # - ``strip_text_layer=True`` opts out: the output gets no text layer
    #   even when the input had one. Use for size-only workflows where
    #   searchability is unwanted.
    # - ``re_ocr=True`` opts out the other way: ignore the upstream text
    #   layer (even if good) and re-run Tesseract. Use when the upstream
    #   OCR is known to be wrong and you want a fresh Tesseract pass.
    ocr: bool = False
    ocr_language: str = "eng"
    strip_text_layer: bool = False
    re_ocr: bool = False

    # Safety / behavior gates
    allow_signed_invalidation: bool = False
    allow_certified_invalidation: bool = False
    # Mutually exclusive with allow_signed_invalidation. When True and the
    # input carries a non-certifying digital signature, compress() returns
    # the input bytes verbatim (status="passed_through",
    # signature_state="passthrough-preserved") instead of refusing — so the
    # signature stays valid. Certifying signatures still require the
    # explicit allow_certified_invalidation opt-in.
    preserve_signatures: bool = False
    # Keep the attachments of the input: the /EmbeddedFiles name tree, /EF
    # entries, the catalog /AF and /FileAttachment annotations, carried as
    # inert data (hankpdf.engine.sanitize). False removes them (strip code
    # "embedded-file"). Every other active content is removed either way.
    allow_embedded_files: bool = False
    accept_drift: bool = False  # if True, drift → warning instead of abort
    # Skip the content-drift verifier by default. It's slow (adds ~3s/page for
    # re-OCR on the output) and in its current form produces too many false
    # positives on realistic scans (Tesseract OCR is noisy between antialiased
    # source text and crisp binary-encoded output). Users who need the gate
    # (clinical, legal archival) can turn it on with verify=True / --verify.
    skip_verify: bool = True
    password: str | None = None

    # Thresholds
    min_input_mb: float = 0.0
    min_ratio: float = 1.5

    # Limits
    max_pages: int | None = 10000  # None disables the gate (programmatic-only escape hatch)
    max_input_mb: float = 250.0
    # Per-page MRC gate: a page whose image_xobject_bytes / page_byte_budget
    # is below this threshold is not rasterized. It takes the in-place path
    # (hankpdf.engine.inplace): only its image streams are recompressed
    # where they sit, and a page where nothing gets smaller stays verbatim.
    # Default 0.30 catches native-export PDFs (PowerPoint/Word output),
    # where a rebuilt page cannot beat the existing encoding. Set to 0.0 to
    # call every page MRC-worthy. strip_text_layer, re_ocr,
    # force_monochrome, legal_codec_profile and skip_verify=False (--verify)
    # also call every page MRC-worthy (docs/SPEC.md section 4.1b).
    min_image_byte_fraction: float = 0.30
    per_page_timeout_seconds: int = 120
    total_timeout_seconds: int = 1200
    # DPI of the one image of a photo-only page and of each picture crop;
    # the engine uses min(photo_target_dpi, page render DPI).
    photo_target_dpi: int = 200

    # Concurrency. Each worker gets its own single-page PDF slice, so
    # memory scales with (workers x one page's raster), not (workers x full source).
    #   0 = auto (cpu_count - 1, clamped >= 1)
    #   1 = one worker process (the pages go to it one after the other)
    #   N > 1 = at most N worker processes
    # Every page job runs in a worker process; docs/SPEC.md section 9 names
    # the two cases that run it in the calling process.
    max_workers: int = 0

    # Per-page worker memory cap. None = compute as max(8 GB, 16 * input_bytes).
    # Set explicitly to override; pass 0 to disable (test escape hatch).
    max_worker_memory_mb: int | None = None

    # Output. No code reads these two fields yet: the CLI always writes the
    # correlation sidecar, and the output keeps the version that qpdf writes.
    emit_sidecar_manifest: bool = True
    output_pdf_version: str = "1.7"

    def __post_init__(self) -> None:
        for name in ("min_ratio", "min_image_byte_fraction", "min_input_mb", "max_input_mb"):
            if not _is_finite_number(getattr(self, name)):
                msg = f"{name} must be a finite number"
                raise ValueError(msg)
        if self.jpeg_encoder not in get_args(JpegEncoder):
            msg = (
                f"jpeg_encoder must be one of {', '.join(get_args(JpegEncoder))}; "
                f"got {self.jpeg_encoder!r}"
            )
            raise ValueError(msg)
        if self.preserve_signatures and self.allow_signed_invalidation:
            msg = "preserve_signatures and allow_signed_invalidation are mutually exclusive"
            raise OptionConflictError(msg)
        dpi = self.inplace_target_dpi
        if dpi is not None and (
            isinstance(dpi, bool) or not isinstance(dpi, int) or not 50 <= dpi <= 600  # noqa: PLR2004
        ):
            msg = f"inplace_target_dpi must be an int from 50 to 600 (got {dpi!r})"
            raise ValueError(msg)
        floor = self.inplace_ssim_floor
        if floor is not None and (
            isinstance(floor, bool) or not isinstance(floor, (int, float)) or not 0.5 < floor <= 1.0  # noqa: PLR2004
        ):
            msg = f"inplace_ssim_floor must be above 0.5 and at most 1.0 (got {floor!r})"
            raise ValueError(msg)


@dataclass(frozen=True)
class VerifierResult:
    """Outcome of the content-preservation gate. See docs/SPEC.md §5."""

    status: VerifierStatus
    ocr_levenshtein: float
    ssim_global: float
    ssim_min_tile: float
    digit_multiset_match: bool
    structural_match: bool
    failing_pages: tuple[int, ...] = ()
    color_preserved: bool = True


@dataclass(frozen=True)
class TriageReport:
    """Triage-phase classification of an input PDF. See docs/SPEC.md §4."""

    pages: int
    input_bytes: int
    is_encrypted: bool
    is_signed: bool
    is_certified_signature: bool
    is_linearized: bool
    is_tagged: bool
    is_pdf_a: bool
    has_embedded_files: bool
    has_javascript: bool
    has_jbig2_streams: bool
    # The cleaned /Info /Producer text, not a hash: only a PDF string counts,
    # control and format characters are removed, at most 200 characters.
    # It is text from the document: do not log it.
    producer_fingerprint: str | None
    classification: Literal["proceed", "refuse", "pass-through", "require-password"]
    notes: tuple[str, ...] = ()


ProgressPhase = Literal[
    "triage",
    "triage_complete",
    "page_start",
    "page_done",
    "merge_start",
    "merge_complete",
    "verify_complete",
]


@dataclass(frozen=True)
class ProgressEvent:
    """Structured progress event emitted during :func:`compress`.

    Carries no PHI — only phase, page indices, strategy names, and byte
    counts. CLI renders via tqdm; programmatic callers can log, collect
    metrics, or drive their own UI. ``total`` and ``current`` are both
    0 outside the per-page phase.
    """

    phase: ProgressPhase
    message: str
    current: int = 0  # 1-indexed page number during per-page phases
    total: int = 0  # total page count
    strategy: str | None = None  # for page_start / page_done
    ratio: float | None = None  # for page_done: true per-page file ratio
    input_bytes: int | None = None  # for page_done: this page's size in the input PDF
    output_bytes: int | None = None  # for page_done: this page's size in the output PDF
    # page_done only. Tri-state: True (pass), False (fail), None
    # (verifier did not run — skip_verify was set OR this phase doesn't
    # emit a verifier outcome). Callers keying on "pass unless False"
    # must also handle None as "no verification happened here".
    verifier_passed: bool | None = None


@dataclass(frozen=True)
class BuildInfo:
    """Identity of the HankPDF binary that produced a report (Wave 5 / C2).

    Populated from /etc/hankpdf/build-info.json (Docker image, B3) plus
    at-runtime probes of native deps (qpdf --version, tesseract --version,
    …). All fields are strings so the dataclass serializes cleanly through
    ``json.dumps(asdict(report))``.

    ``"?"`` is the sentinel for "not recorded" — chosen over None so the
    JSON shape is stable for downstream tooling (no ``if field is not None``
    per-field dance).
    """

    version: str
    git_sha: str
    build_date: str
    jbig2enc_commit: str
    qpdf_version: str
    tesseract_version: str
    leptonica_version: str
    python_version: str
    os_platform: str
    base_image_digest: str = "?"
    # Version banner of the optional mozjpeg cjpeg that the run used when
    # jpeg_encoder="auto" (schema v6). "?" when the run did not look for it
    # (jpeg_encoder="pillow") or did not find it.
    mozjpeg_version: str = "?"


def _new_correlation_id() -> str:
    """UUID4 hex; short enough for log lines, unique enough for grepping."""
    return uuid.uuid4().hex


@dataclass(frozen=True)
class CompressReport:
    """Result of a compression run. See docs/SPEC.md §2.3 for schema."""

    status: Status
    exit_code: int
    input_bytes: int
    output_bytes: int
    ratio: float
    pages: int
    wall_time_ms: int
    engine: str
    engine_version: str
    verifier: VerifierResult
    input_sha256: str
    output_sha256: str
    canonical_input_sha256: str | None
    # 0-indexed page numbers that the per-page gate copied verbatim
    # from the input rather than running through the MRC pipeline.
    # Empty tuple = every page was MRC'd OR a whole-doc passthrough
    # fired (in which case status="passed_through").
    pages_skipped_verbatim: tuple[int, ...] = ()
    warnings: tuple[str, ...] = ()
    strips: tuple[str, ...] = ()
    reason: str | None = None
    # Signature handling outcome. "none" = input wasn't signed. The
    # other three values let downstream tooling distinguish a clean
    # passthrough (signature still valid) from one of the two opt-in
    # invalidation paths.
    signature_state: Literal[
        "none",
        "passthrough-preserved",
        "invalidated-allowed",
        "certified-invalidated-allowed",
    ] = "none"
    signature_invalidated: bool = False
    # Per-worker memory cap actually applied this run, in bytes (Task 8).
    # 0 = caps disabled (max_worker_memory_mb=0, thread pool, or no
    # per-page parallelism happened). Always populated; matches SPEC.md
    # §11 schema-v5 declaration of `int = 0`.
    worker_memory_cap_bytes: int = 0
    # Maximum observed peak RSS across all workers, in bytes. 0 if we
    # couldn't sample (no parallelism, or psutil probe failed). Always
    # populated; matches SPEC.md §11 schema-v5 declaration of `int = 0`.
    worker_peak_rss_max_bytes: int = 0
    # In-place path (schema v6). The number of source image objects whose
    # streams were replaced where they sit, and the stream bytes that saved
    # (before the structural save). An image that many pages share counts once.
    images_replaced_in_place: int = 0
    bytes_saved_in_place: int = 0
    # Why each image that the in-place path considered was not replaced:
    # a closed set of kebab-case codes (hankpdf.engine.inplace.KEEP_REASONS)
    # mapped to counts. No code holds text from the input.
    image_skip_reasons: Mapping[str, int] = field(default_factory=dict)
    # Pages where the worker planned both the in-place and the MRC result:
    # how many each candidate won ("in_place", "mrc"), and "verbatim" when
    # neither was smaller than the input page.
    candidate_wins: Mapping[str, int] = field(default_factory=dict)
    # Image-only pages whose MRC result was below the page quality floor
    # (verifier._DEFAULT_SSIM_FLOOR): how many took the in-place result
    # ("in_place") and how many stayed as they were ("verbatim"). The floor
    # applies only when the verifier runs (skip_verify False); without
    # verification (the default) this is {}.
    mrc_below_quality_floor: Mapping[str, int] = field(default_factory=dict)
    # Schema version history (additive only; readers must not assert
    # equality on the version number — see SPEC.md §11.1).
    #   v6 (2026-11-11, in-place image recompression):
    #     - CompressReport.images_replaced_in_place: int = 0
    #     - CompressReport.bytes_saved_in_place: int = 0
    #     - CompressReport.image_skip_reasons: Mapping[str, int]
    #     - CompressReport.candidate_wins: Mapping[str, int]
    #     - CompressReport.mrc_below_quality_floor: Mapping[str, int]
    #     - strategy_distribution gains the "in_place" key
    #   v5 (2026-05-02, signed-PDF passthrough + worker memory caps):
    #     - CompressReport.signature_state: Literal[...]
    #     - CompressReport.signature_invalidated: bool
    #     - CompressReport.worker_memory_cap_bytes: int = 0
    #     - CompressReport.worker_peak_rss_max_bytes: int = 0
    #     - CompressOptions.preserve_signatures: bool = False
    #     - CompressOptions.max_worker_memory_mb: int | None
    #   v4 (2026-04-27, per-page MRC):
    #     - CompressReport.pages_skipped_verbatim: tuple[int, ...]
    #     - CompressOptions.min_image_byte_fraction: float = 0.30
    #     - new warning codes: passthrough-no-image-content,
    #       pages-skipped-verbatim-N
    #   v3 (Wave 5, 2026-04-23):
    #     - CompressReport.build_info (BuildInfo | None) — identity of the
    #       binary (git sha, build date, dep versions). None only on dev
    #       checkouts that can't resolve importlib.metadata.version().
    #     - CompressReport.correlation_id — a UUID4 hex string that also
    #       appears in every stderr line emitted during this run, letting
    #       on-call grep a batch log and tie each line back to its report.
    #   v2 (Wave 3): "skipped" verifier status, kebab-case warning codes,
    #     populated strategy_distribution.
    schema_version: int = field(default=6)
    strategy_distribution: Mapping[str, int] = field(default_factory=dict)
    # Pages whose background layer passed the coarse-background check, by
    # the fraction of the planned background DPI it took ("1/2", "1/3").
    # Additive; empty when no page took a coarser layer. ARCHITECTURE 4.3.3.
    background_coarse_pages: Mapping[str, int] = field(default_factory=dict)
    build_info: BuildInfo | None = None
    correlation_id: str = field(default_factory=_new_correlation_id)
    # JPEG layers of the output by the encoder that made them (schema v6):
    # {"pillow": n, "mozjpeg": m}. Counts every stored JPEG stream (plain or
    # under Flate) of the recomposed pages; a JPEG 2000 layer is not
    # counted. Both keys are always present. mozjpeg > 0 means that mozjpeg
    # made at least one stream of this output. A JPEG that the in-place
    # path writes is not counted (it is Pillow only, never mozjpeg).
    jpeg_layer_encoders: Mapping[str, int] = field(
        default_factory=lambda: {"pillow": 0, "mozjpeg": 0}
    )
