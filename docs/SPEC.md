# HankPDF: Functional Specification

Precise behaviors, contracts, and data formats. For the *why* behind these choices see [ARCHITECTURE.md](ARCHITECTURE.md). For algorithm and codec background see [KNOWLEDGE.md](KNOWLEDGE.md).

## 1. Python API (source of truth)

All other surfaces (CLI, Docker entrypoint) call this API internally. The dataclasses in `hankpdf/types.py` are the source of truth.

### 1.1 Types

Use finite numbers for `min_ratio`, `min_image_byte_fraction`, `min_input_mb` and `max_input_mb`.
`CompressOptions` raises `ValueError` for a non-finite value.

```python
@dataclass(frozen=True)
class CompressOptions:
    # Engine selection
    engine: Literal["mrc", "downsample-only"] = "mrc"  # reserved: no code reads it; compress() always runs the MRC engine
    bg_codec: Literal["jpeg", "jpeg2000"] = "jpeg"  # jpeg2000: each layer is coded at the PSNR of its JPEG and kept only when smaller; about 1 to 5 s per megapixel of layer; fast mode always uses jpeg (warning bg-codec-jpeg2000-demoted-fast-mode)

    # Quality / ratio knobs
    target_bg_dpi: int | None = None    # background layer DPI; None = the mode default (section 1.3); an explicit value wins in every mode
    target_color_quality: int = 55      # JPEG quality 0-100 on the Pillow scale (not PSNR dB) of the background, the picture crops and the photo-page image
    bg_chroma_subsampling: Literal["4:4:4", "4:2:2", "4:2:0"] | None = None  # None = the mode default (section 1.3); 4:4:4 keeps coloured text sharp in the background
    jpeg_encoder: Literal["auto", "pillow"] = "auto"  # auto: try the optional mozjpeg binary per JPEG layer, keep it only when smaller at the same luma and colour SSIM; pillow: Pillow only, never look for mozjpeg (same bytes on every machine). Other values raise ValueError.
    inplace_target_dpi: int | None = None    # in-place path: DPI of a downsampled image, 50-600 (an image is downsampled above 1.5 x this); None = the mode default (section 1.3)
    inplace_ssim_floor: float | None = None  # in-place path: the per-image luma mean SSIM floor, above 0.5 and at most 1.0; None = the mode default (section 1.3). The luma tile and colour tile floors of the guard stay at the mode's (ARCHITECTURE section 4.3.6)
    force_monochrome: bool = False      # paint every mask in grey and drop colour; every page is rebuilt
    mode: Literal["fast", "standard", "safe"] = "standard"

    # Archival / legal profile
    legal_codec_profile: str | None = None  # not built: "ccitt-g4" makes compress() raise NotImplementedError; the run stops
    target_pdf_a: bool = False          # not built: True makes compress() raise NotImplementedError; the run stops, so no output claims PDF/A

    # OCR behavior. An existing text layer that passes the quality check always stays.
    ocr: bool = False                   # run Tesseract on a page with no text layer or a poor one; a kept page (in place or verbatim) gets an invisible OCR overlay (section 8.5: ocr-text-added-kept-pages-N)
    ocr_language: str = "eng"           # Tesseract language code(s), for example "eng+spa"
    strip_text_layer: bool = False      # the output gets no text layer; every page is rebuilt
    re_ocr: bool = False                # ignore the existing text layer and run Tesseract on every page; every page is rebuilt

    # Safety / behavior gates
    allow_signed_invalidation: bool = False     # opt-in for signed PDFs (invalidates the signature)
    allow_certified_invalidation: bool = False  # stricter opt-in for /Perms/DocMDP certifying signatures
    preserve_signatures: bool = False   # a signed input comes back verbatim (signature stays valid): status="passed_through",
                                        # signature_state="passthrough-preserved", warning passthrough-signed.
                                        # Mutually exclusive with allow_signed_invalidation (OptionConflictError, a ValueError).
    allow_embedded_files: bool = False  # keep the attachments as inert data: the /EmbeddedFiles tree, /EF, the catalog /AF, /FileAttachment annotations (section 4.4); every other active content is still removed
    accept_drift: bool = False          # if True, verifier-flagged drift is a warning, not an abort
    skip_verify: bool = True            # skip the content-drift verifier (default True; --verify turns it on)
    password: str | None = None         # for encrypted inputs

    # Thresholds
    min_input_mb: float = 0.0           # below this, skip compression and pass through
    min_ratio: float = 1.5              # if the achieved ratio is below this, return the input
    min_image_byte_fraction: float = 0.30  # per-page MRC gate; a page below this fraction takes the in-place path. See section 4.1b.

    # Limits
    max_pages: int | None = 10000       # refuse inputs over this page count; None disables the check (API only)
    max_input_mb: float = 250.0         # refuse inputs over this size
    per_page_timeout_seconds: int = 120  # a finite number of seconds above 0 (ValueError otherwise)
    total_timeout_seconds: int = 1200   # a finite number of seconds; 0 = no total limit (API only: the CLI needs > 0)
    photo_target_dpi: int = 200         # DPI of the photo-page image and of each picture crop; the engine uses min(this, page render DPI)

    # Concurrency: each worker gets its own single-page slice (memory scales with workers x 1 page, not workers x whole source)
    max_workers: int = 0                # 0 = auto (cpu_count - 1, at least 1); 1 = one worker process; N > 1 = at most N worker processes (section 9)
    max_worker_memory_mb: int | None = None  # per-worker memory cap override (MB).
                                             # None = auto via _compute_worker_mem_cap:
                                             #   min(max(8 GB, 16 x input_size), 16 GB),
                                             # then clamped by the aggregate-envelope check
                                             #   psutil.virtual_memory().available x 0.7 / n_workers.
                                             # Under memory pressure the engine lowers the worker
                                             # count first (warning workers-reduced-for-memory-N-to-M).
                                             # 0 = disable the cap (advanced; opts out of both the
                                             # platform setrlimit/Job Object cap and the parent-side
                                             # psutil RSS watchdog).
                                             # If one worker cannot get 256 MB, compress() raises
                                             # HostResourceError (exit 19, [E-HOST-RESOURCE]).

    # Output
    emit_sidecar_manifest: bool = True  # reserved: no code reads it (section 6)
    output_pdf_version: str = "1.7"     # reserved: no code reads it

@dataclass(frozen=True)
class CompressReport:
    status: Literal["ok", "passed_through", "refused", "drift_aborted"]
    exit_code: int                      # 0, or 2 on a passthrough; see section 2.2
    input_bytes: int
    output_bytes: int
    ratio: float                        # input_bytes / output_bytes (1.0 if passthrough)
    pages: int
    wall_time_ms: int
    engine: str                         # always "mrc"
    engine_version: str
    verifier: VerifierResult
    input_sha256: str
    output_sha256: str
    canonical_input_sha256: str | None  # see section 5; None if canonicalization failed
    pages_skipped_verbatim: tuple[int, ...] = ()  # 0-indexed pages that are in the output unchanged; empty on whole-doc passthrough. See section 4.1b.
    warnings: tuple[str, ...] = ()      # structured warning codes; see section 8.5
    strips: tuple[str, ...] = ()        # what the sanitizer removed, as <code>-<count>; see section 4.4
    reason: str | None = None           # human-readable reason if passed through, refused or drift
    signature_state: Literal[
        "none",
        "passthrough-preserved",
        "invalidated-allowed",
        "certified-invalidated-allowed",
    ] = "none"
    signature_invalidated: bool = False
    worker_memory_cap_bytes: int = 0    # per-worker memory cap actually applied (bytes); 0 if uncapped
    worker_peak_rss_max_bytes: int = 0  # max observed worker RSS across the run (bytes); 0 if not measured
    images_replaced_in_place: int = 0   # source image objects whose streams the in-place path replaced (section 2.3)
    bytes_saved_in_place: int = 0       # stream bytes those replacements saved, before the structural save
    image_skip_reasons: Mapping[str, int] = field(default_factory=dict)  # keep reason -> count (section 2.3)
    candidate_wins: Mapping[str, int] = field(default_factory=dict)      # "in_place" / "mrc" / "verbatim" -> pages (section 2.3)
    mrc_below_quality_floor: Mapping[str, int] = field(default_factory=dict)  # "in_place" / "verbatim" -> pages; {} without verification
    schema_version: int = 6             # report schema version (see section 11)
    strategy_distribution: Mapping[str, int] = field(default_factory=dict)
    # strategy_distribution: per-page route counts. Keys are "text_only",
    # "photo_only", "mixed", "in_place", "already_optimized", "blank",
    # "text_and_pictures", "mixed_and_pictures"; values are page counts.
    # See section 8.5 and ARCHITECTURE.md section 4.3.
    background_coarse_pages: Mapping[str, int] = field(default_factory=dict)
    # Pages whose background layer passed the coarse-background check, by
    # the fraction of the planned background DPI it took ("1/2", "1/3").
    # Empty when no page took a coarser layer. ARCHITECTURE.md 4.3.3 step 6a.
    build_info: BuildInfo | None = None  # identity of the binary; None only when the version cannot be resolved
    correlation_id: str = field(default_factory=_new_correlation_id)  # UUID4 hex, or the caller's id
    jpeg_layer_encoders: Mapping[str, int]  # {"pillow": n, "mozjpeg": m}: the stored JPEG layers of the output by the encoder that made them (plain or under Flate; JPEG 2000 layers not counted). Both keys always present; 0/0 on a passthrough. Only the JPEG layers of rebuilt (MRC) pages count: a JPEG that the in-place path writes (ARCHITECTURE section 4.3.6; Pillow only, never mozjpeg) is not a layer, so an in-place-only output reports 0/0.

@dataclass(frozen=True)
class BuildInfo:
    # Every field is a string; "?" means "not recorded".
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
    mozjpeg_version: str = "?"          # banner of the mozjpeg cjpeg that the run used; "?" with jpeg_encoder="pillow" or when not found

@dataclass(frozen=True)
class VerifierResult:
    status: Literal["pass", "fail", "skipped"]
    ocr_levenshtein: float              # worst per-page Levenshtein ratio
    ssim_global: float                  # min over pages
    ssim_min_tile: float                # min over all tiles, all pages
    digit_multiset_match: bool          # exact-match on the multiset of digits extracted from input vs output OCR
    structural_match: bool              # exact match on structural audit
    failing_pages: tuple[int, ...] = () # 1-indexed, empty on pass
    color_preserved: bool = True        # false if monochrome-mode flattened a color page (see force_monochrome)

class CompressError(Exception): ...
class OptionConflictError(ValueError): ...         # the options contradict each other or the input; not a CompressError
class EncryptedPDFError(CompressError): ...        # needs password
class SignedPDFError(CompressError): ...           # signed, needs opt-in
class CertifiedSignatureError(SignedPDFError): ... # /Perms/DocMDP: stricter opt-in required
class MaliciousPDFError(CompressError): ...        # sandbox resource cap exceeded
class ContentDriftError(CompressError): ...        # verifier failed
class OversizeError(CompressError): ...            # exceeds max_input_mb or max_pages
class DecompressionBombError(CompressError): ...   # exceeds Pillow MAX_IMAGE_PIXELS or pixel-count cap
class CorruptPDFError(CompressError): ...          # unrecoverable by pikepdf/qpdf
class EnvironmentError(CompressError): ...         # qpdf/pdfium version floor violated; see --doctor
class OcrTimeoutError(CompressError): ...          # a Tesseract call ran past the per-page timeout
class PerPageTimeoutError(CompressError): ...      # a page ran past per_page_timeout_seconds
class TotalTimeoutError(CompressError): ...        # the run ran past total_timeout_seconds
class MemoryCapExceededError(CompressError): ...   # a worker exceeded its memory cap (exit 18)
class HostResourceError(CompressError): ...        # one worker cannot get its minimum memory (exit 19)
```

`ProgressEvent` is emitted via the optional `progress_callback` parameter on `compress()` (see section 1.2). It carries no PHI: only the pipeline phase, page indices, strategy names, byte counts and ratios. The CLI drives its tqdm bar from these events. Programmatic callers can log them, collect metrics, or drive their own UI.

```python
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
    phase: ProgressPhase
    message: str
    current: int = 0                    # 1-indexed page number during per-page phases; 0 otherwise
    total: int = 0                      # total page count; 0 outside the per-page phase
    strategy: str | None = None         # set for page_start / page_done (e.g. "text_only", "mixed")
    ratio: float | None = None          # set for page_done: true per-page file ratio
    input_bytes: int | None = None      # set for page_done: this page's size in the input PDF
    output_bytes: int | None = None     # set for page_done: this page's size in the output PDF
    verifier_passed: bool | None = None # set for page_done: False if the per-page verifier failed, None if it did not run
```

### 1.2 Functions

```python
def compress(
    input_data: bytes,
    options: CompressOptions | None = None,
    *,
    progress_callback: Callable[[ProgressEvent], None] | None = None,
    only_pages: set[int] | None = None,
    correlation_id: str | None = None,
) -> tuple[bytes, CompressReport]:
    """
    Compress a PDF. Returns (output_bytes, report).

    On success: output_bytes is the compressed PDF.
    On passthrough: output_bytes is the input unchanged.
    On refuse or drift: raises the appropriate exception.

    progress_callback: optional fn(event: ProgressEvent) -> None invoked at
    pipeline milestones (triage, per-page start/done, merge, verify). No document content
    is emitted (see section 1.1 ProgressEvent). The CLI drives tqdm from these.

    only_pages: 1-indexed page numbers to restrict processing to. Output PDF
    contains only the selected pages, in original order. Pages outside the
    set are skipped entirely (no rasterize / OCR / verify). Useful for smoke
    tests and partial re-processing.

    correlation_id: optional, [A-Za-z0-9._:-]{1,64}; stamped onto the
    report. None gives a fresh UUID4 hex.
    """

def compress_stream(
    input_stream: IO[bytes],
    output_stream: IO[bytes],
    options: CompressOptions | None = None,
    *,
    correlation_id: str | None = None,
) -> CompressReport:
    """
    Reads the whole input stream, calls compress(), and writes the output
    to output_stream. Returns the report.
    """

def triage(input_data: bytes, *, password: str | None = None) -> TriageReport:
    """
    Cheap structural scan. Never decodes image streams.
    Returns classification + detected hazards.
    """
```

### 1.3 Mode defaults

`--mode` (`CompressOptions.mode`) selects one row of this table. An explicit option wins over its mode default in every mode. The values come from `hankpdf/engine/profile.py` (`_MODE_BACKGROUND`, `_MODE_INPLACE`) and from the mode DPI in `compress()`.

| Mode | Render DPI (cap) | Background DPI | Background chroma | In-place target DPI | In-place mean SSIM floor | In-place luma tile floor | In-place colour tile floor |
|---|---|---|---|---|---|---|---|
| fast | 200 | 100 | 4:2:0 | 200 | 0.975 | 0.85 | 0.60 |
| standard | 300 | 100 | 4:2:0 | 200 | 0.985 | 0.90 | 0.60 |
| safe | 300 | 150 | 4:4:4 | 200 | 0.99 | 0.92 | 0.75 |

- The options of the background columns are `target_bg_dpi` and `bg_chroma_subsampling`. The options of the in-place target DPI and the mean floor are `inplace_target_dpi` and `inplace_ssim_floor`. The tile floors have no option.
- Fast mode encodes the background as JPEG, including when `bg_codec="jpeg2000"`. With `min_ratio` at or below 1.0, fast mode keeps visible native text, paths and shading editable. With a higher minimum, it prefers the editable page when the estimated in-place savings meet the requested ratio on the bytes exclusive to that page. Otherwise it compares both candidates. The final ratio uses the actual document size. Options that explicitly require rebuilding still request a full render.
- Safe mode keeps the planned background DPI (no coarse background). Safe mode also uses the stricter verifier floors (ARCHITECTURE.md section 5).

## 2. CLI contract

The CLI binary is named `hankpdf`. Same binary on Windows, macOS, Linux (file extension differs).

### 2.1 Flags

Use finite numbers for the ratio, image fraction and size limits.
Use positive whole seconds for both CLI timeouts.
The timeout and photo DPI values must fit in a finite float.
The CLI rejects NaN and infinity with exit code 40 before it reads the input.

`hankpdf --help` prints the same flags.

```
hankpdf INPUT [-o OUTPUT] [--options...]

Positional:
  INPUT                     Path to input PDF, or "-" for stdin.

Output:
  -o, --output PATH         Path to output PDF, or "-" for stdout.
                            The CLI also makes file names from PATH: the
                            chunks, the image pages, the sidecar
                            {stem}_correlation.json and a .partial file for
                            each write. When one of these names is the input
                            file (also through a link or a different letter
                            case), the CLI writes nothing and exits 40. A
                            PATH equal to the input is allowed: the CLI
                            replaces the input with the complete output.
  --output-format {pdf,jpeg,png,webp}
                            Default: inferred from -o extension (.pdf, .jpg/
                            .jpeg, .png, .webp) or 'pdf' if unknown.
                            Selecting jpeg/png/webp switches to image-export
                            mode: each selected page is rendered and encoded
                            as a standalone image file (no MRC compression,
                            no verifier, no OCR). Use --pages to select a
                            subset. Each page renders in a worker process,
                            with --max-worker-memory-mb,
                            --per-page-timeout-seconds and
                            --total-timeout-seconds (section 9).
  --max-output-mb FLOAT     Cap the output PDF size. If the compressed output
                            exceeds this value, split into multiple files
                            named {base}_001{ext}, {base}_002{ext}, ...
                            (zero-padded, 1-indexed) preserving page order.
                            Pad width scales to max(3, len(str(total))) so
                            1200-chunk jobs produce {base}_0001{ext} rather
                            than a mix of 3- and 4-digit names that sort-lex
                            wrong. Useful for email attachment limits. A
                            single page that is already larger than the cap
                            is emitted alone (see stderr warning). PDF-only;
                            ignored in image-export mode. Ignored with
                            -o - (stdout).

                            **Scheme change (schema v2):** the chunk
                            filename scheme changed from
                            `{base}_{idx}{ext}` (0-indexed, unpadded) in v1
                            to `{base}_{NNN}{ext}` (1-indexed, zero-padded
                            to max(3, len(str(total))) digits) in v2. Sort
                            order is now lexically stable. Automation that
                            hardcoded `{base}_0.pdf` must update to
                            `{base}_001.pdf` (or glob `{base}_*.pdf` and
                            sort lexically).

                            The CLI writes each chunk when the split
                            gives it and keeps only its name, size and
                            flags, so the memory of the split does not
                            grow with the chunk count. A chunk holds one
                            page or more, so the page count bounds the
                            chunk count. For a document of 999 pages or
                            fewer, each chunk gets its final name at once.
                            For a larger document, the chunks wait in a
                            hidden staging directory in the output
                            directory, and the CLI gives them their final
                            names after the last chunk. The names are
                            always max(3, len(str(total))) digits.
                            Before the first write, the CLI refuses the
                            run (exit 40) when any name that a split of
                            the document's pages can use is the input
                            file. A refused run writes nothing.
                            When a chunk write fails, the chunks written
                            before it stay and the CLI lists them
                            (`E-OUTPUT-WRITE`, exit 30). When the split
                            itself fails, the CLI prints `E-ENGINE-ERROR`
                            (exit 30); the chunks written before it stay,
                            but staged chunks are removed, because their
                            names are not known.
                            If cleanup fails, W-CHUNK-CLEANUP-FAILED
                            warns that staged files can remain. An existing
                            .partial file stops the write. HankPDF leaves
                            it and the previous complete file unchanged.
                            An output at or below the cap is written to
                            PATH as it is. If a size gate keeps the original
                            and the user permits signature invalidation, a
                            split or a page subset still invalidates the
                            signature. The report records the final state.
                            A certified input kept intact has the warning
                            certified-signature-preserved.
                            An explicit signed passthrough
                            (--preserve-signatures, signature_state
                            passthrough-preserved) is never split: a chunk
                            loses the signature. Over the cap it is
                            written whole to PATH, with
                            W-SINGLE-CHUNK-OVERSIZE and the report warning
                            chunks-over-cap-1. An encrypted output (a
                            passthrough of an encrypted input) over the
                            cap is decrypted with the password of the run
                            and split: the chunks are not encrypted
                            (report warning output-not-encrypted, stderr
                            W-OUTPUT-NOT-ENCRYPTED), as the output of a
                            compressed encrypted input is not.
                            Every PDF and image write looks for files of an
                            earlier run first: each file of the
                            {base}_NNN{ext} pattern that this run did not
                            write, and PATH itself when this run wrote
                            chunks, gives W-STALE-CHUNK-FILES.

Engine (the mode defaults are in section 1.3):
  --mode {fast,standard,safe}      Default: standard.
  --bg-codec {jpeg,jpeg2000}       Default: jpeg. jpeg2000 codes each layer
                                   at the PSNR of its JPEG and keeps it only
                                   when it is smaller; it adds about 1 to 5 s
                                   per megapixel of layer. fast mode always
                                   uses jpeg.
  --target-bg-dpi INT              Default: the mode default (100 in
                                   standard and fast, 150 in safe). An
                                   explicit value wins in every mode.
  --inplace-target-dpi INT         In-place path: the DPI that a downsampled
                                   image gets, 50 to 600. An image is
                                   downsampled when it is placed above
                                   1.5 x this. Default: the mode default
                                   (200 in every mode). An explicit value
                                   wins in every mode.
  --inplace-ssim-floor FLOAT       In-place path: the per-image quality
                                   floor (greyscale mean SSIM of a re-encoded
                                   image against its source at the size of
                                   the result), above 0.5 and at most 1.0.
                                   The tile and colour floors of the guard
                                   stay at the mode's.
                                   Default: the mode default (0.975 in fast,
                                   0.985 in standard, 0.99 in safe). An
                                   explicit value wins in every mode.
  --photo-target-dpi INT           DPI of the one image of a photo-only page
                                   and of each picture crop. The engine uses
                                   the lower of this value and the page
                                   render DPI. Default: 200.
  --target-color-quality INT       Default: 55 (0-100, the Pillow JPEG
                                   scale). The quality of the background,
                                   the picture crops and the photo-page
                                   image.
  --jpeg-encoder {auto,pillow}     Default: auto. auto tries the optional
                                   mozjpeg binary on each JPEG layer and
                                   keeps it only when it is smaller at the
                                   same quality. pillow uses Pillow only:
                                   the same input, version and options give
                                   the same bytes on every machine.
  --bg-chroma {4:4:4,4:2:2,4:2:0}  Default: the mode default (4:2:0 in
                                   standard and fast, 4:4:4 in safe). 4:4:4
                                   preserves colored text; 4:2:0 is smaller
                                   but smears color on thin strokes. An
                                   explicit value wins in every mode.
  --force-monochrome               Collapse mixed/photo pages to the text-only
                                   route. Emits
                                   page-N-color-detected-in-monochrome-mode
                                   warnings when color content is flattened.
  --legal-mode                     Not built: the run stops. One line
                                   "error: ... is not built ..." and exit
                                   40, before the input is read. (The CCITT
                                   G4 profile is not built.)
  --target-pdfa                    Not built: the run stops, as for
                                   --legal-mode. No output claims PDF/A.

Image-export (requires --output-format {jpeg,png,webp} or a matching -o extension):
  --image-dpi INT            DPI for image-export formats. Default: 150.
                             300 for archival. Max: 1200 (above this, the
                             render can exhaust memory; the parser rejects
                             it with exit 40).
  --jpeg-quality INT         JPEG quality 0-100. Default: 75.
  --png-compress-level INT   PNG zlib compression level 0-9. 0=no compression,
                             9=max. Default: 6 (Pillow standard).
  --webp-quality INT         WebP quality 0-100. With --webp-lossless this
                             controls encoder effort rather than fidelity.
                             Default: 80.
  --webp-lossless            Encode WebP losslessly (bigger file, pixel-exact
                             decode). Default: lossy WebP at --webp-quality.

OCR (an existing text layer that passes the quality check always stays):
  --ocr / --no-ocr           Default: --no-ocr. --ocr runs Tesseract on a
                             page with no text layer or a poor one, so the
                             page is searchable. A rebuilt page gets the
                             text in its layer. A kept page (in place or
                             verbatim, for example every bitonal scan) gets
                             an invisible overlay before its content. A
                             page with no overlay gets the warning
                             page-N-ocr-text-not-added-page-kept-<reason>.
  --ocr-language STR         Default: eng.
  --strip-text-layer         The output gets no text layer. Every page is
                             rebuilt.
  --re-ocr                   Ignore the existing text layer and run
                             Tesseract on every page. Every page is
                             rebuilt.

Safety:
  --allow-signed-invalidation    Explicit opt-in for signed PDFs.
  --allow-certified-invalidation Stricter opt-in for certifying signatures
                                 (/Perms/DocMDP).
  --preserve-signatures          When the input is signed, pass the bytes
                                 through verbatim (no compression) so the
                                 signature stays valid. Mutually exclusive
                                 with --allow-signed-invalidation.
                                 Report warning passthrough-signed.
  --allow-embedded-files         Keep the embedded files and file
                                 attachments of the input (section 4.4).
                                 The engine carries them as inert data and
                                 never opens them. Every other active
                                 content is still removed. Default: off
                                 (strip code embedded-file).
  --password-file PATH           Read password from file. There is no
                                 password flag, because argv is visible to
                                 other processes. The env var
                                 HANKPDF_PASSWORD also works. The CLI
                                 removes it from its environment before it
                                 starts a child process, so no encoder,
                                 OCR or qpdf child gets the password. A
                                 password file that the CLI cannot read
                                 gives exit 40. --password-file wins over
                                 the env var.

Verifier (content-drift gate):
  --verify                       Enable the content-drift verifier (off by
                                 default). Compares the output render and OCR with the input.
                                 Drift
                                 behavior is controlled by --accept-drift
                                 (default: abort). Drift stops the run with
                                 exit 20 in every mode, fast mode too, unless
                                 --accept-drift is set. With --verify, the
                                 page quality floor applies (section 8.5).
  --skip-verify                  Hidden alias for the default behavior
                                 (verifier skipped). Retained as a no-op for
                                 backward compatibility.
  --accept-drift                 Write the output PDF even if the
                                 content-preservation verifier flags drift.
                                 Drift is recorded in report.warnings. Use
                                 only after visually verifying the output.

Per-page MRC gate:
  --per-page-min-image-fraction FLOAT  Default: 0.30. Per-page threshold on
                                 image_xobject_bytes / page_byte_budget.
                                 Pages below this fraction take the
                                 in-place path (no rasterize: only their
                                 image streams are recompressed where they
                                 sit); pages at or above are MRC-worthy.
                                 There is no whole-document shortcut: the
                                 min-ratio floor decides if the output is
                                 returned.
                                 Set to 0.0 to call every page MRC-worthy.
                                 --re-ocr, --strip-text-layer,
                                 --force-monochrome, --legal-mode and
                                 --verify also call every page MRC-worthy
                                 (see section 4.1b).

Passthrough options:
  --use-report-exit-code     Exit with code 2 after a successful PDF
                             passthrough. The default is 0.
  --min-input-mb FLOAT       Default: 0 (off). Return the input unchanged
                             when it is smaller than this many MB (report
                             warning passthrough-min-input-mb).
  --min-ratio FLOAT          Default: 1.5. Return the input unchanged when
                             the achieved ratio is below this (report
                             warning passthrough-ratio-floor). 0 turns
                             the floor off.

Selection:
  --pages SPEC               Restrict processing to a subset of pages.
                             1-indexed. Accepts comma-separated single
                             pages and ranges, e.g. '1,3-5,10' or '1-3' or
                             '5'. Output PDF contains only the selected
                             pages in their original order. Useful for
                             smoke tests. A single range accepts at most 1,000,000 pages.

Limits:
  --max-pages INT            Default: 10000. Refuse an input with more
                             pages (exit 12).
  --max-input-mb FLOAT       Default: 250. Refuse a larger input (exit 12).
                             The size limit applies to files and stdin.
  --max-workers INT          Per-page parallelism. 0 (default) = auto
                             (cpu_count-1, min 1). 1 = one worker
                             process: the pages go to it one after the
                             other. N>1 = at most N worker processes.
                             Every page job runs in a worker process
                             (section 9). The engine limits the count
                             to the CPU count if known. It lowers the
                             count when the memory budget is too small
                             (report warning
                             workers-reduced-for-memory-N-to-M). Each
                             worker gets its own single-page PDF slice,
                             never the whole source.
  --max-worker-memory-mb INT Per-page worker memory cap in MB. Default
                             (when not set) is computed as
                             min(max(8 GB, 16 x input_size), 16 GB) and
                             then clamped by an aggregate-envelope check
                             against psutil.virtual_memory().available
                             x 0.7 / n_workers. When one worker cannot get
                             256 MB, compress() raises HostResourceError,
                             exit 19 ([E-HOST-RESOURCE]). Workers
                             self-apply the cap on init via RLIMIT_AS
                             (Linux; macOS refuses it) or a Job Object
                             (Windows). Before each page raster the
                             engine compares its memory model with the
                             cap and does not make a raster over it
                             (section 9). A parent-side watchdog
                             measures each worker every 0.5 s: over the
                             cap it sets a shared event, so the workers
                             stop at the next safe-write boundary, and
                             it kills a worker that is still over the
                             cap at the next sample. Pass 0 to disable
                             the cap, the raster guard and the watchdog
                             (escape hatch for tests).
  --per-page-timeout-seconds INT
                             Default: 120. Wall-clock budget of one page
                             (render, OCR, compose, verify). With more
                             than one worker the set of pages has this
                             budget x pages. On overrun the engine stops
                             every worker process of the run and its
                             subprocesses (section 9), and the run
                             fails with E-TIMEOUT-PER-PAGE (exit 30).
  --total-timeout-seconds INT
                             Default: 1200. Wall-clock budget of the whole
                             run. No wait on the page jobs is longer than
                             what is left of it, and it is also checked
                             between phases. On overrun the engine stops
                             the workers in the same way, and the run
                             fails with E-TIMEOUT-TOTAL (exit 30).

Reporting:
  --report {text,json,jsonl,none}  Default: text.
  --quiet                          Suppress non-error output (also
                                   suppresses tqdm progress bars and
                                   per-chunk write lines). The warnings
                                   about removed data and stale chunk
                                   files still print (section 8.5.1).
  --correlation-id ID              Stamp this id onto the report and every
                                   stderr line. Format:
                                   [A-Za-z0-9._:-]{1,64}. Default: a fresh
                                   UUID4 hex. A bad value exits 40.

Meta:
  -h, --help
  -V, --version
  --doctor                   Print the environment report. Exit 41 if a required dependency fails.
```

### 2.2 Exit codes

Stable across versions. Scripts MUST branch on these, not on parsed stdout.

| Code | Meaning | Script action |
|---|---|---|
| 0 | Compressed, verifier passed (or verifier skipped, or `--accept-drift` kept an output that the verifier refused: stderr `W-VERIFIER-FAILED`) | Upload output |
| 2 | Successful PDF passthrough with `--use-report-exit-code` | Check `output_files` in the current `--report json` result for file output |
| 10 | Refused: encrypted, no password | Prompt user or pass-through |
| 11 | Refused: digitally signed, no invalidate flag | Pass-through original |
| 12 | Refused: oversize (`--max-pages` or `--max-input-mb`) | Pass-through, alert ops |
| 13 | Refused: malformed / unrecoverable | Pass-through, log |
| 14 | Refused: malicious (resource-cap exceeded in sandbox) | Quarantine, alert security |
| 15 | Refused: certifying signature (/Perms/DocMDP), requires stricter opt-in | Pass-through; never silently override |
| 16 | Refused: decompression bomb (pixel-count cap exceeded) | Quarantine, alert security |
| 17 | `E-ENV-MISSING`: a native dependency is missing or below the supported floor | Run `hankpdf --doctor` |
| 18 | `E-MEM-CAP`: a per-page worker exceeded its memory cap | Retry with fewer `--max-workers` |
| 19 | `E-HOST-RESOURCE`: one worker cannot get the 256 MB minimum memory cap | Free memory, then retry |
| 20 | Verifier failed: content drift detected | Do NOT upload output; keep original |
| 30 | Engine internal error, a timeout, or a failed output write (`E-OUTPUT-WRITE`). An exception that no handler of the CLI expected gives one `E-ENGINE-ERROR` line with its class and its place in hankpdf, and exit 30: no input gives a traceback and exit 1 | Retry; then fall back to original |
| 40 | Invalid CLI usage (a refused parse: an unknown flag, a refused flag value, an extra argument; or caught after parse: missing INPUT/-o, unreadable password file, out-of-range `--pages`, empty `--pages` set, stdout chosen with multi-page image export, a bad `--correlation-id`, `--legal-mode` or `--target-pdfa`, which are not built, a file name that the CLI makes from `-o` and that is the input file, an input file that the CLI cannot read, `--pages` that selects a subset of a signed document with `--preserve-signatures`) | Fix invocation |
| 130 | The user interrupted the command | Check for completed files before retrying |
| 2xx | Reserved for transient failures; not used by the local CLI today | Retry with exponential backoff |

A PDF passthrough has `status="passed_through"` and `exit_code=2` in the report.
The CLI exits 0 by default after successful delivery.
Use `--use-report-exit-code` to get the report code from the process.
A write error takes precedence over the passthrough code.
Page selection and file splitting can change the delivered bytes.

The Docker entrypoint checks whether it can write to `/data` before it starts the CLI.
If that check fails, the container exits 2 by default and 30 with `--use-report-exit-code`.
It produces no report or output in that case.

The terminal command reports `E-INTERRUPTED` on a keyboard interrupt.
If a decrypted file reached its final name, check for `W-OUTPUT-NOT-ENCRYPTED`
even when you used `--quiet`. An interrupted command can leave complete files.
For PDF output to stdout, the CLI gives this warning before it writes any
decrypted bytes. A pipe can deliver some bytes before it fails.
Python callers of `main()` and `compress()` still receive `KeyboardInterrupt`.

Invalid arguments produce a coded usage error (exit 40).

### 2.3 JSON report schema

`--report json` and `--report jsonl` both write the `CompressReport` (section 1.1) as one JSON object on one line: `json.dumps(dataclasses.asdict(report))`. The object goes to stdout, or to stderr when the output PDF goes to stdout (`-o -`).

When the output goes to files, the report describes the files that the CLI wrote, and the object has one more key, `output_files`:

- `output_files`: one entry per written file, in order: `{"bytes": N, "sha256": "<hex>", "pages": [1, 2]}`. `pages` are the 1-based numbers of the pages of the output document in that file. An entry holds no file name; the sidecar (section 6) has the names.
- `output_bytes`: the sum of the bytes of the written files. `ratio` is `input_bytes` divided by it.
- `output_sha256`: the SHA-256 of the one written file. When the run wrote more than one file (the chunks of `--max-output-mb`), it is the SHA-256 of their `sha256sum` lines in chunk order: `sha256sum doc_001.pdf doc_002.pdf | sha256sum` in the output directory gives the same value.
- `strips` also holds the strip codes of the split, summed over the chunks (for example `acroform-6` when each of 6 chunks lost the form-field tree).
- `warnings` also holds the warnings of the write: `chunks-over-cap-N`, `removed-page-resources-may-remain-N` of the chunks, and `output-not-encrypted` for the chunks of an encrypted output.

For example, a consumer can select these fields from the report:

```json
{"schema_version": 6, "status": "passed_through", "signature_state": "passthrough-preserved"}
```

In-place fields (schema 6):

- `images_replaced_in_place`: the number of source image objects whose streams the in-place path replaced. An image that many pages share counts once.
- `bytes_saved_in_place`: the stream bytes that these replacements saved, before the structural save.
- `image_skip_reasons`: for each image that the in-place path considered and did not replace, one count under a reason code. The codes are a closed set of kebab-case names (`hankpdf.engine.inplace.KEEP_REASONS`); they hold no text from the input. The set: `jbig2-input`, `jpx-input`, `unsupported-filter`, `unsupported-ccitt-parameters`, `jpeg-color-transform-parameter`, `unsupported-bit-depth`, `indexed-colour-space`, `separation-colour-space`, `lab-colour-space`, `unsupported-colour-space`, `non-default-decode`, `colour-key-mask`, `attached-mask`, `inline-image`, `over-pixel-limit`, `invalid-image-dictionary`, `decoded-size-mismatch`, `decode-error`, `encode-error`, `jpeg-at-target-quality`, `quality-floor-not-met`, `not-smaller`, `render-check-failed`, `jbig2-unavailable`, `jbig2-encode-failed`, `smask-unsupported`, `smask-shared`, `image-used-as-mask`, `source-mismatch`, `resource-walk-limit`, `unsupported-filter-chain`, `header-size-mismatch`, `render-proof-empty`, `page-check-refused`, `shared-with-unchanged-page`, `shared-reach-unknown`, `page-image-limit`, `document-record-limit`.
- Replacement codes are not in the report. The worker records one on each image that it replaces (`ImageUpdate.reason`, the `REPLACE_*` constants of `hankpdf/engine/inplace.py`): `jpeg-requantised` (an existing JPEG at a lower quality), `jpeg-downsampled` (a JPEG at a lower resolution), `lossless-to-jpeg` (a lossless image that became JPEG), `lossless-redeflated` (a lossless image that stays lossless, deflated again or downsampled), `lossless-to-indexed` (a lossless image with at most 256 colours, written as an Indexed image; lossless), `lossless-to-quantised-indexed` (a lossless RGB image quantised to at most 256 colours under the guard, written as an Indexed image), and `bitonal-to-jbig2` (a 1-bit image that became lossless JBIG2). The variant catalog of the reader matrix uses them as names.
- `mrc_below_quality_floor`: image-only pages whose MRC page was below the page quality floor: how many took the in-place result (`in_place`) and how many stayed unchanged (`verbatim`). The floor applies only when the verifier runs (`skip_verify=False`); without verification (the default) this is `{}`.
- `candidate_wins` counts pages won by `in_place`, `mrc`, or `verbatim` when the worker planned both candidates. This comparison applies to eligible image-only pages. Fast mode can also compare candidates on a marked page with a requested size reduction, or after an incomplete scan, when it can measure shared bytes. A page that kept its original image after the shared-image vote counts as `verbatim` (ARCHITECTURE.md section 4.3).

### 2.4 Streaming

```bash
cat input.pdf | hankpdf - -o - > output.pdf
```

- The CLI reads all of stdin into memory before it starts.
- With `-o -`, stdout carries only the PDF bytes. The report (in any `--report` format) and every warning go to stderr. `--max-output-mb` does not split a stdout output (warning `W-MAX-OUTPUT-MB-STDOUT`).
- When a write to stdout fails (for example, the reader closes the pipe), the CLI prints one `E-OUTPUT-WRITE` line that names "standard output" and exits 30. This applies to the PDF, a single image, the report, `--version` and `--doctor`. When only the report write fails, the output files are complete.

### 2.5 Batch mode

Batch mode is not built. The CLI takes one input and writes one output. To compress a directory, run one `hankpdf` process per file, for example with `find` or a shell loop, and use `--report jsonl` to collect one report line per file.

## 3. (Reserved: the CLI is the only user-facing surface)

There is no GUI for HankPDF. The CLI (section 2) and Python API (section 1) are the only surfaces the user sees. Users who want drag-drop integration can add `hankpdf` to their OS's "Open with" list themselves (Windows Explorer "Send To", macOS Automator / Shortcuts, Linux `.desktop` files). Those are user-configured shell conveniences, not product features we ship.

## 4. Document structure and input policies

Signature handling is explicit. The default refuses a signed input. To keep the signature, request passthrough of the complete original. To rewrite a signed file, permit signature invalidation explicitly. Certifying signatures require their own opt-in.

### 4.1b Per-page MRC gate

Pages that meet the image-content threshold can be rebuilt from separate ink, picture and background layers. Pages with native content can keep their drawing commands and recompress eligible images in place. Pages with no smaller suitable candidate retain their original content.

### 4.4 Assembly and the strip log

Assembly keeps supported page annotations and navigation and adjusts destinations for a page selection. Removing or rebuilding pages can also remove form or tag structures. The report lists changes in `strips` as a name and count. Page selection is a document editing operation. It does not provide redaction. When a resource could not be pruned, the report includes `removed-page-resources-may-remain-N`.

| Strip code or family | Related suffixes |
|---|---|
| `open-action` |  |
| `additional-actions` |  |
| `javascript-action` |  |
| `action-removed-<type>` | `gotor`, `gotoe`, `gotodp`, `launch`, `thread`, `sound`, `movie`, `hide`, `submitform`, `resetform`, `importdata`, `setocgstate`, `rendition`, `trans`, `goto3dview`, `richmediaexecute`, `other`, `action-removed-malformed` |
| `named-action-other` |  |
| `uri-action-unsafe-scheme` |  |
| `goto-action-invalid-destination` |  |
| `action-key-removed` |  |
| `action-chain-removed` |  |
| `embedded-file` |  |
| `file-reference` |  |
| `filespec-key-removed` |  |
| `related-files` |  |
| `external-stream-data` |  |
| `reference-xobject` |  |
| `output-profile-reference` |  |
| `name-tree-<name>` | `ap`, `pages`, `templates`, `ids`, `urls`, `alternatepresentations`, `renditions`, `other`, `name-tree-dests`, `name-tree-embeddedfiles`, `name-tree-javascript`, `embedded-file`, `javascript-action` |
| `annotation-removed-<subtype>` | `fileattachment`, `sound`, `movie`, `screen`, `printermark`, `trapnet`, `projection`, `richmedia`, `other`, `malformed` |
| `link-destination-removed` |  |
| `destination-removed` |  |
| `outline-item-removed` |  |
| `outline-destination-removed` |  |
| `outline-removed` |  |
| `page-labels` |  |
| `metadata-unreadable` |  |
| `page-beads` |  |
| `page-dpart` |  |
| `recomposed-page-<key>` | `thumb`, `pieceinfo`, `structparents`, `group` |
| `dead-reference` |  |
| `dead-object-in-use` |  |
| `shared-object-copied` |  |
| `widget-parent-removed` |  |
| `struct-tree`, `mark-info` |  |
| `acroform`, `xfa` |  |
| `catalog-<key>` | `threads`, `uri`, `spiderinfo`, `pieceinfo`, `perms`, `legal`, `requirements`, `collection`, `needsrendering`, `dss`, `af`, `dpartroot`, `names`, `metadata`, `dests`, `other` |

## 5. Canonical input hash (exposed for caller use)

HankPDF computes a canonical-content hash of every input and includes it in the `CompressReport`. Callers who run HankPDF in a pipeline can use this for dedup, caching, or audit. HankPDF itself stores nothing and does no caching.

### 5.1 Canonicalization

1. Open input with pikepdf.
2. Remove `/ID` from trailer.
3. Remove `/Info /CreationDate`, `/Info /ModDate`, `/Info /Producer` and `/Info /Creator`. An `/Info` that is not a dictionary (a number, a name, an array, a string) is malformed and reads as absent.
4. Strip XMP fields: `xmp:CreateDate`, `xmp:ModifyDate`, `xmp:MetadataDate`, producer strings.
5. Re-serialize through the save helper (`hankpdf/engine/_save.py`): a deterministic id, no stream decode, and stream compression only when qpdf provably decodes no stream (ARCHITECTURE.md section 4.3).
6. Hash the re-serialized bytes with SHA-256.

### 5.2 What this catches

- Same-content documents that only differ in metadata timestamps, producer strings, or random `/ID` arrays → same hash. (Useful: two email sends of the same scan dedupe.)
- Two concatenations of the same pages with different page-tree structure → different hashes. Treated as distinct.

### 5.3 Where it appears

`CompressReport.canonical_input_sha256`. Caller decides what to do with it. The hash is optional: when the canonical save fails on a malformed input, the value is `None` and `compress()` still returns its result.

## 6. Sidecar files

The CLI writes one sidecar next to every file output: `{output_stem}_correlation.json` (`hankpdf/cli/main.py`, `_write_correlation_sidecar`). It maps the correlation id of the run to the input SHA-256, so an on-call can tie a log slice to an input without the input file name. A failed sidecar write prints a warning; the output stays. With `-o -` there is no sidecar.

```json
{
  "run_id": "<uuid4-hex>",
  "started_at": "<iso-8601-utc>",
  "build_info": { "version": "0.4.0", "git_sha": "?", "...": "..." },
  "entries": [
    {
      "correlation_id": "<uuid4-hex>",
      "input_sha256": "sha256:<hex>",
      "input_size": 12345,
      "exit_code": 0,
      "output_path": "out.pdf",
      "output_files": ["out.pdf"]
    }
  ]
}
```

- `started_at`: the time when `main()` started.
- `output_files`: the name of every file that the run wrote, in order (the chunks of a split run).
- `output_path`: the name of `-o` when the run wrote `-o` itself; `null` when the run wrote chunks, because `-o` is then not an output of the run (a file of that name can be the output of an earlier run).
- A failed sidecar write prints `W-SIDECAR-WRITE-FAILED`.

A full provenance manifest (`<output-basename>.hankpdf.json` with the strips, the verifier metrics and the redacted options) is planned and not built. `CompressOptions.emit_sidecar_manifest` is reserved for it; no code reads it yet. Until then, keep the `--report json` output: it carries the same data.

## 7. Error model

### 7.1 Exception hierarchy

```
CompressError
├── EncryptedPDFError
├── SignedPDFError
│   └── CertifiedSignatureError
├── MaliciousPDFError
├── ContentDriftError
├── OversizeError
├── DecompressionBombError
├── CorruptPDFError
├── EnvironmentError
├── OcrTimeoutError
├── PerPageTimeoutError
├── TotalTimeoutError
├── MemoryCapExceededError
└── HostResourceError

ValueError
└── OptionConflictError
```

`OptionConflictError` is an error of the call, so it is a `ValueError` and not a `CompressError`. `CompressOptions` raises it for `preserve_signatures` with `allow_signed_invalidation`. `compress()` raises it for an empty or out-of-range page selection, or a selection that leaves pages out of a signed input whose signature the options keep. The CLI exits with code 40 for it. The CLI does not catch any other `ValueError`.

### 7.2 Structured warning codes

`report.warnings` carries stable kebab-case codes, never free text. Section 8.5 lists every code that the engine emits.


## 8. Local diagnostics

Run `hankpdf --doctor` to inspect the native libraries and tools. Progress and diagnostics go to stderr. Filenames are represented by a short hash and file type. Collect `--report json` to retain build information, page decisions, verifier status and output hashes.

### 8.5 Report warnings

A page warning uses the 1-based page number for N. A job warning describes the whole document. An unchanged page can still contribute searchable text if OCR is requested. A passthrough returns the applicable input bytes. Check the verifier status independently of the ratio.

- `passthrough-ratio-floor`
- `passthrough-min-input-mb`
- `passthrough-signed`
- `passthrough-page-subset`
- `removed-page-resources-may-remain-N`
- `chunks-over-cap-N`
- `output-not-encrypted`
- `jbig2enc-unavailable-using-flate-fallback`
- `workers-reduced-for-memory-N-to-M`
- `ran-in-process-inline-below-N-pages`
- `ran-in-process-triage-inline`
- `ran-in-process-triage-worker-unavailable`
- `worker-process-unavailable-ran-in-process`
- `page-N-native-text-quality-poor-using-tesseract`
- `watchdog-sample-errors-N`
- `ran-in-process-thread-pool`
- `worker-memory-cap-off`
- `ran-with-test-page-hook`
- `worker-own-session-failed`
- `W-CAPS-UNAVAILABLE`, `W-CAPS-FAILED`, `W-WATCHDOG-DIED`
- `page-N-raster-over-memory-cap-kept-in-place`
- `page-N-kept-verbatim-not-smaller`
- `flate-recompress-skipped-N`
- `page-N-mrc-below-quality-floor-in-place-kept`
- `page-N-mrc-below-quality-floor-kept-verbatim`
- `object-streams-uncompressed-N`
- `page-N-geometry-scan-cause-REASON`
- `page-N-geometry-scan-incomplete-no-downsampling`
- `pages-skipped-verbatim-N`
- `page-N-jbig2-fallback-to-flate`
- `page-N-jbig2-output-rejected-fallback-to-flate`
- `page-N-mozjpeg-fallback-to-pillow`
- `page-N-ocr-text-invalid-utf8-replaced`
- `page-N-color-detected-in-monochrome-mode`
- `page-N-too-many-ink-colours`
- `page-N-anomalous-ratio-{N}x-safe-verify`
- `page-N-small-print-kept-continuous-tone`
- `page-N-too-many-picture-regions`
- `page-N-geometry-scan-incomplete-using-mode-dpi`
- `page-N-raster-too-small-kept`
- `page-N-plan-below-renderer-kept`
- `page-N-rebuilt-page-differs-kept`
- `page-N-rebuilt-page-check-failed-kept`
- `page-N-raster-too-small-accepted`, `page-N-plan-below-renderer-accepted`, `page-N-rebuilt-page-differs-accepted`, `page-N-rebuilt-page-check-failed-accepted`
- `page-N-in-place-page-differs-kept-verbatim`
- `page-N-in-place-page-check-failed-kept-verbatim`
- `page-N-in-place-candidate-failed-verifier-rebuilt-page-used`
- `page-N-native-text-not-copied-optional-content`
- `page-N-optional-content-flattened`
- `page-N-drawing-context-unknown-kept-verbatim`
- `page-N-drawing-context-unknown-accepted`
- `page-N-in-place-images-kept-shared`
- `in-place-records-over-budget-N`
- `in-place-shared-reach-unknown-images-kept`
- `page-N-form-fields-kept-page-not-rebuilt`
- `page-N-form-fields-kept-on-rebuilt-page-accepted`
- `ocr-text-added-kept-pages-N`
- `page-N-ocr-text-added-over-poor-native-text`
- `page-N-ocr-text-not-added-page-kept-drawing-context-unknown`
- `page-N-ocr-text-not-added-page-kept-raster-over-memory-cap`
- `page-N-ocr-text-not-added-page-kept-no-words-found`
- `page-N-ocr-text-not-added-page-kept-overlay-budget`
- `page-N-ocr-text-not-added-page-kept-resources-unreadable`
- `page-N-ocr-text-not-added-page-kept-contents-unreadable`
- `page-N-ocr-text-not-added-page-kept-page-size-mismatch`
- `ocr-text-not-added-passthrough-ratio-floor`
- `ocr-text-not-added-pages-kept-N`
- `bg-codec-jpeg2000-demoted-fast-mode`
- `shared-objects-unknown-fast-pages-kept-in-place`
- `verifier-skipped`
- `verifier-fail-accept-drift-pages-{N}`
- `forkserver-preload-failed-<ExceptionType>`

#### 8.5.1 Stderr codes

The CLI includes a bracketed code on diagnostic lines. Warnings describe the output or a fallback. Errors describe the reason the invocation stopped.

- `W-MAX-OUTPUT-MB-IMAGE-MODE`
- `W-MAX-OUTPUT-MB-STDOUT`
- `W-OUTPUT-FORMAT-EXTENSION-OVERRIDE`
- `W-CHUNKS-EXCEED-CAP`
- `W-CHUNK-CLEANUP-FAILED`
- `W-STALE-CHUNK-FILES`
- `W-STALE-CHECK-FAILED`
- `W-CHUNK-LINKS-REMOVED`
- `W-CHUNK-STRUCTURE-REMOVED`
- `W-CHUNK-RESOURCES-KEPT`
- `W-SINGLE-CHUNK-OVERSIZE`
- `W-OUTPUT-NOT-ENCRYPTED`
- `W-SIDECAR-WRITE-FAILED`
- `W-VERIFIER-SKIPPED`
- `W-VERIFIER-FAILED`
- `W-IMAGE-EXPORT-PARTIAL-FAILURE`
- `W-PASSTHROUGH-SIGNED`
- `W-MEM-RSS-WATCHDOG`
- `W-CAPS-UNAVAILABLE`
- `W-CAPS-FAILED`
- `W-WATCHDOG-DIED`
- `W-WORKER-PROCESS-UNAVAILABLE`
- `E-INPUT-ENCRYPTED`
- `E-INPUT-SIGNED`
- `E-INPUT-CERTIFIED`
- `E-INPUT-OVERSIZE`
- `E-INPUT-CORRUPT`
- `E-INPUT-MALICIOUS`
- `E-INPUT-DECOMPRESSION-BOMB`
- `E-INPUT-NOT-PDF`
- `E-VERIFIER-FAIL`
- `E-ENGINE-ERROR`
- `E-TIMEOUT-PER-PAGE`
- `E-TIMEOUT-TOTAL`
- `E-OCR-TIMEOUT`
- `E-ENV-MISSING`
- `E-USAGE`
- `E-INTERRUPTED`
- `E-MEM-CAP`
- `E-HOST-RESOURCE`
- `E-OUTPUT-WRITE`

## 9. Page workers

The default configuration runs its initial structure probe and page processing in child processes, including when `max_workers=1`. Worker memory and time budgets apply to page rendering, OCR and compression. A host with less available memory can receive fewer workers than requested. Check the recorded memory cap, peak and warning codes when diagnosing a run.

### 9.3 Planning a raster

Before a page raster is allocated, the planner estimates worker memory as `200 MiB + 32 × RGB raster bytes`. RGB raster bytes are the pixel width times the pixel height times three. At 300 DPI a US Letter page is 2550 × 3300 pixels, so the estimate is about 970 MiB. With an explicit 768 MiB worker cap, a mandatory rebuild at that size is refused before rasterization. When the requested options permit a kept page, the engine may take the in-place path instead.

Four detailed synthetic images used for calibration produced worker peaks of 454, 898, 1760 and 2912 MiB. Those are observed peaks for individual inputs. Use the planner estimate for admission and the worker report for the memory observed on a particular run.

Library programs that start worker processes should put their entry point under `if __name__ == "__main__":`. An environment that cannot start a worker may use in-process execution and report the reduced protection. Use process isolation and host-level limits when handling untrusted documents. The worker limit describes a worker, not the total size of a job.

## 10. Build and native tools

See [installation](INSTALL.md) and [native dependencies](NATIVE_DEPS.md). Build information in each report identifies the versions used for that run.

## 11. Versioning and compatibility

Schema version 6 includes the per-page strategy counts, in-place image decisions, encoder choices, and candidate outcomes. Consumers should retain unknown fields when forwarding a report and use the schema version when interpreting counts.

## 12. Testing interface

The unit tests check API, CLI and report parity. Synthetic fixtures provide repeatable pages with known text, graphics, images and navigation. See [the benchmark method](PERFORMANCE.md) for quality and byte comparisons and [the developer tools](../scripts/README.md) for fixture generation and reader checks.
