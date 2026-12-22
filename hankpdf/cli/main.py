"""HankPDF CLI entry point.

See docs/SPEC.md §2 for the full contract: flags, exit codes, report
schema.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime
import errno
import functools
import hashlib
import io
import json
import os
import re
import shutil
import signal
import stat
import sys
import tempfile
import threading
import time
import traceback
import typing
from collections.abc import Iterator
from dataclasses import asdict
from pathlib import Path

import pikepdf

from hankpdf import (
    CertifiedSignatureError,
    CompressError,
    CompressOptions,
    CompressReport,
    ContentDriftError,
    CorruptPDFError,
    DecompressionBombError,
    EncryptedPDFError,
    HostResourceError,
    MaliciousPDFError,
    MemoryCapExceededError,
    OcrTimeoutError,
    OptionConflictError,
    OversizeError,
    PerPageTimeoutError,
    PolicyDecision,
    SignedPDFError,
    TotalTimeoutError,
    _compute_worker_mem_cap,
    _enforce_input_policy,
    _write_stderr,
    compress,
    triage,
)
from hankpdf._environment import EnvironmentReport, _is_blocking_failure, get_environment_report
from hankpdf.cli.warning_codes import CliErrorCode
from hankpdf.cli.warning_codes import emit as _warn
from hankpdf.cli.warning_codes import emit_error as _warn_error
from hankpdf.cli.warning_codes import emit_refusal as _refuse
from hankpdf.cli.warning_codes import line_prefix as _line_prefix
from hankpdf.engine._save import save_pdf
from hankpdf.engine.chunking import (
    Chunk,
    chunk_structure_removals,
    chunk_warnings,
    cross_chunk_removals,
    iter_chunks,
)
from hankpdf.engine.image_export import _MAX_IMAGE_DPI_LIB, iter_pages_as_images
from hankpdf.engine.subset_resources import Prover
from hankpdf.exceptions import EnvironmentError as HankEnvironmentError
from hankpdf.sandbox.prover import subset_prover
from hankpdf.types import _is_finite_number
from hankpdf.utils.atomic import (
    PARTIAL_SUFFIX,
    _atomic_write_bytes,
    _fsync_dir,
    _record_publication,
)
from hankpdf.utils.log import redact_filename
from hankpdf.utils.text import format_page_list_short

if typing.TYPE_CHECKING:
    from tqdm import tqdm  # type: ignore[import-untyped]


def _input_label(input_path: Path | None) -> str | Path | None:
    """Resolve the CLI input argument to a loggable label.

    Returns ``None`` for stdin or missing args — :func:`_line_prefix` and
    :func:`_warn` render that as the plain ``[hankpdf]`` prefix. Otherwise
    returns the path unchanged; redaction happens inside the warning_codes
    helpers per THREAT_MODEL.md §5.
    """
    if input_path is None:
        return None
    if str(input_path) == "-":
        return None
    return input_path


# Keep CLI cap in lockstep with the library cap (which is the real
# enforcer). The CLI layer just fails fast with a nicer argparse
# message instead of raising ValueError deep inside the generator.
_MAX_IMAGE_DPI = _MAX_IMAGE_DPI_LIB
_MAX_PAGES_RANGE = 1_000_000  # cap --pages "lo-hi" span to prevent DoS via
# set(range(1, 10**11)) materialization — see DCR Wave 1.


def _finite_float(raw: str) -> float:
    """Reject invalid limits before the CLI reads any input."""
    value = float(raw)
    if not _is_finite_number(value):
        msg = "Use a finite number."
        raise argparse.ArgumentTypeError(msg)
    return value


def _mb_to_bytes(value: float) -> int:
    """Convert the limit without overflow when the float is large."""
    numerator, denominator = value.as_integer_ratio()
    return numerator * 1024**2 // denominator


def _positive_mb_value(raw: str) -> float:
    """Require enough space for at least one output byte."""
    value = _finite_float(raw)
    if _mb_to_bytes(value) < 1:
        msg = "Specify at least one byte."
        raise argparse.ArgumentTypeError(msg)
    return value


def _positive_int(raw: str) -> int:
    """Require a positive integer that fits in a finite float."""
    n = int(raw)
    if n < 1 or not _is_finite_number(n):
        msg = "Use a finite whole number of 1 or more."
        raise argparse.ArgumentTypeError(msg)
    return n


# Upper bound on --max-workers. 256 matches the ProcessPoolExecutor default
# guidance (4 * cpu_count capped at 61 on Windows; anything beyond 256 is
# DoS-adjacent: each worker re-imports cv2/pikepdf/numpy for ~2-3s and holds
# a one-page raster worth of memory).
_MAX_WORKER_COUNT = 256


def _max_workers_value(raw: str) -> int:
    """argparse type for --max-workers. Reject negative or absurd values.

    0 = auto (cpu_count - 1, clamped ≥ 1) per CompressOptions.max_workers.
    1 = one worker process (the pages go to it one after the other).
    2..256 = at most that many worker processes.

    Reviewer B: negatives used to pass argparse and get silently coerced
    inside ``_resolve_worker_count``. Fail fast at parse time so the error
    names the right flag.
    """
    try:
        n = int(raw)
    except ValueError as e:
        msg = f"--max-workers: invalid int: {raw!r}"
        raise argparse.ArgumentTypeError(msg) from e
    if n < 0:
        msg = (
            f"--max-workers must be >= 0 (got {n}); 0=auto, 1=one worker process, "
            f"2..{_MAX_WORKER_COUNT}=explicit"
        )
        raise argparse.ArgumentTypeError(msg)
    if n > _MAX_WORKER_COUNT:
        msg = (
            f"--max-workers capped at {_MAX_WORKER_COUNT} (got {n}); each "
            "worker imports numpy/cv2/pikepdf and holds a one-page raster "
            "worth of memory"
        )
        raise argparse.ArgumentTypeError(msg)
    return n


def _inplace_dpi(raw: str) -> int:
    """argparse type for --inplace-target-dpi: an int from 50 to 600."""
    try:
        n = int(raw)
    except ValueError as e:
        msg = f"--inplace-target-dpi: invalid int: {raw!r}"
        raise argparse.ArgumentTypeError(msg) from e
    if not 50 <= n <= 600:  # noqa: PLR2004 - the CompressOptions range
        msg = f"--inplace-target-dpi must be from 50 to 600 (got {n})"
        raise argparse.ArgumentTypeError(msg)
    return n


def _inplace_floor(raw: str) -> float:
    """argparse type for --inplace-ssim-floor: above 0.5 and at most 1.0."""
    try:
        x = float(raw)
    except ValueError as e:
        msg = f"--inplace-ssim-floor: invalid number: {raw!r}"
        raise argparse.ArgumentTypeError(msg) from e
    if not 0.5 < x <= 1.0:  # noqa: PLR2004 - the CompressOptions range
        msg = f"--inplace-ssim-floor must be above 0.5 and at most 1.0 (got {x})"
        raise argparse.ArgumentTypeError(msg)
    return x


def _positive_dpi(raw: str) -> int:
    """argparse type for --image-dpi. Reject unreasonably large or
    non-positive values that would trigger a memory-exhaustion DoS in
    rasterize_page()."""
    try:
        n = int(raw)
    except ValueError as e:
        msg = f"invalid int: {raw!r}"
        raise argparse.ArgumentTypeError(msg) from e
    if n < 1:
        msg = f"--image-dpi must be >= 1 (got {n})"
        raise argparse.ArgumentTypeError(msg)
    if n > _MAX_IMAGE_DPI:
        msg = (
            f"--image-dpi capped at {_MAX_IMAGE_DPI} (got {n}); higher "
            "values can exceed addressable memory on realistic page sizes"
        )
        raise argparse.ArgumentTypeError(msg)
    return n


# Exit codes per SPEC.md §2.2. Kept in sync with the CompressError class tree.
EXIT_OK = 0
EXIT_NOOP_PASSTHROUGH = 2
EXIT_ENCRYPTED = 10
EXIT_SIGNED = 11
EXIT_OVERSIZE = 12
EXIT_CORRUPT = 13
EXIT_MALICIOUS = 14
EXIT_CERTIFIED_SIG = 15
EXIT_DECOMPRESSION_BOMB = 16
EXIT_ENV_MISSING = 17
EXIT_MEM_CAP = 18
EXIT_HOST_RESOURCE = 19
EXIT_VERIFIER_FAIL = 20
EXIT_ENGINE_ERROR = 30
EXIT_USAGE = 40
EXIT_DOCTOR_FAILED = 41
EXIT_INTERRUPTED = 130

# What a valid value of an option is, by the type function of the option.
# A usage error names this text, never the value that the user typed.
_VALUE_RULES: dict[object, str] = {
    _finite_float: "a finite number",
    _positive_mb_value: "a finite number of megabytes for at least 1 byte",
    _positive_int: "a finite whole number of 1 or more",
    _max_workers_value: f"a whole number from 0 to {_MAX_WORKER_COUNT}",
    _inplace_dpi: "a whole number from 50 to 600",
    _inplace_floor: "a number above 0.5 and at most 1.0",
    _positive_dpi: f"a whole number from 1 to {_MAX_IMAGE_DPI}",
    int: "a whole number",
}

# The fixed opening words of the argparse messages (Python 3.12), by fault.
# They select a text of the CLI; no part of the argparse message is printed.
_ARGPARSE_FAULTS: tuple[tuple[str, str], ...] = (
    ("expected ", "expects a value"),
    ("invalid choice", "is not one of the choices"),
    ("ignored explicit argument", "takes no value"),
    ("not allowed with argument", "is not allowed with another option of its group"),
)


def _option_name(action: argparse.Action) -> str:
    """Return the name of ``action`` that the CLI defines (its option strings, or its metavar)."""
    if action.option_strings:
        return "/".join(action.option_strings)
    return str(action.metavar or action.dest)


class _Parser(argparse.ArgumentParser):
    """The argument parser of the CLI: its error line comes from the parser state only.

    THREAT_MODEL section 5: no stderr line holds a file or directory name in
    clear, and a file name of a medical record often holds a patient name.
    argparse prints the refused value as it was typed ("unrecognized
    arguments: /scans/doe_john.pdf"). This parser never prints a string of
    the command line, not even redacted: one ``[E-USAGE]`` line names only
    strings that the CLI owns (the name of the option, the kind of fault,
    the choices, the rule of a valid value, the count of unknown arguments),
    after the usage text. The exit code is 40 (EXIT_USAGE), as for every
    other usage error (SPEC section 2.2).
    """

    def __init__(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        # ArgumentError reaches parse_args, which builds the line from the action.
        kwargs["exit_on_error"] = False
        super().__init__(*args, **kwargs)

    def parse_args(  # type: ignore[override]
        self, args: list[str] | None = None, namespace: argparse.Namespace | None = None
    ) -> argparse.Namespace:
        try:
            parsed, extras = self.parse_known_args(args, namespace)
        except argparse.ArgumentError as err:
            self._fail(self._describe(err))
        if extras:
            self._fail(
                f"{len(extras)} argument(s) that the CLI does not know (not shown); "
                "give one INPUT and the options of hankpdf --help"
            )
        return parsed

    def error(self, message: str) -> typing.NoReturn:
        """argparse calls this itself for a few faults; the message is not printed."""
        if message.startswith("ambiguous option"):
            self._fail("an abbreviated option matches more than one option")
        if message.startswith("the following arguments are required"):
            self._fail("a required argument is missing")
        self._fail("the command line is not valid; see hankpdf --help")

    def _describe(self, err: argparse.ArgumentError) -> str:
        """Return the text of an ArgumentError, built from its action."""
        action = next(
            (a for a in self._actions if err.argument_name in {_option_name(a), a.dest}),
            None,
        )
        if action is None:
            return "the command line is not valid; see hankpdf --help"
        name = _option_name(action)
        for opening, fault in _ARGPARSE_FAULTS:
            if err.message.startswith(opening):
                if fault == "is not one of the choices" and action.choices is not None:
                    choices = ", ".join(str(c) for c in action.choices)
                    return f"argument {name}: is not one of the choices: {choices}"
                return f"argument {name}: {fault}"
        rule = _VALUE_RULES.get(action.type, "a value that hankpdf --help describes")
        return f"argument {name}: the value is not valid (not shown); it must be {rule}"

    def _fail(self, text: str) -> typing.NoReturn:
        self.print_usage(sys.stderr)
        self.exit(EXIT_USAGE, _warn_error("E-USAGE", text) + "\n")


def _parser() -> _Parser:
    p = _Parser(
        prog="hankpdf",
        description="HankPDF: compress scanned PDFs locally. No network, no telemetry.",
    )
    p.add_argument("input", nargs="?", type=Path, help='Input PDF path; "-" for stdin')
    p.add_argument(
        "-o",
        "--output",
        type=Path,
        help='Output PDF path; "-" for stdout',
    )
    p.add_argument("-V", "--version", action="store_true", help="Print version and exit")
    p.add_argument("--doctor", action="store_true", help="Print environment report and exit")

    # Engine knobs
    p.add_argument(
        "--mode",
        choices=["fast", "standard", "safe"],
        default="standard",
        help=(
            "Compression mode. Default: standard. fast renders at 200 DPI; standard "
            "and safe render at 300 DPI. safe keeps a 150 DPI 4:4:4 background and "
            "stricter quality floors. See SPEC.md section 1.3 for the mode table."
        ),
    )
    p.add_argument(
        "--target-bg-dpi",
        type=int,
        default=None,
        help=(
            "Background layer DPI. Default: the mode default, 100 in standard "
            "and fast modes, 150 in safe mode. An explicit value wins in every mode."
        ),
    )
    p.add_argument(
        "--inplace-target-dpi",
        type=_inplace_dpi,
        default=None,
        help=(
            "In-place image path: the resolution that a downsampled image gets, "
            "50 to 600. An image is downsampled when it is placed above 1.5 x "
            "this. Default: the mode default, 200 in every mode. An explicit "
            "value wins in every mode."
        ),
    )
    p.add_argument(
        "--inplace-ssim-floor",
        type=_inplace_floor,
        default=None,
        help=(
            "In-place image path: the per-image quality floor, the greyscale "
            "mean SSIM of a re-encoded image against its source at the size of "
            "the result, above 0.5 and at most 1.0 (the tile and colour floors "
            "stay at the mode's). Default: the mode default, "
            "0.975 in fast, 0.985 in standard, 0.99 in safe mode. An explicit "
            "value wins in every mode."
        ),
    )
    p.add_argument(
        "--photo-target-dpi",
        type=_positive_int,
        default=200,
        help=(
            "Resolution of the one image of a photo-only page and of each picture "
            "crop. The engine uses the lower of this value and the page render "
            "DPI. Default: 200."
        ),
    )
    p.add_argument(
        "--target-color-quality",
        type=int,
        default=55,
        help=(
            "JPEG quality (Pillow scale, 0-100) of the background layer, the "
            "picture crops and the photo-only page image. JPEG 2000 matches the "
            "PSNR of this quality. Default: 55."
        ),
    )
    p.add_argument(
        "--legal-mode",
        action="store_true",
        help=(
            "CCITT G4 archival profile (BSI/NARA). Not built: the run stops with "
            "an error (exit 40) and writes no output."
        ),
    )
    p.add_argument(
        "--target-pdfa",
        action="store_true",
        help=(
            "PDF/A-2u output. Not built: the run stops with an error (exit 40) and "
            "writes no output, so no file claims to be PDF/A when it is not."
        ),
    )
    p.add_argument(
        "--force-monochrome",
        action="store_true",
        help=(
            "Collapse mixed/photo pages to the text-only route. Emits "
            "page-N-color-detected-in-monochrome-mode warnings when color "
            "content is flattened. See SPEC.md §2.1."
        ),
    )
    p.add_argument(
        "--bg-codec",
        choices=["jpeg", "jpeg2000"],
        default="jpeg",
        help=(
            "Background codec. Default: jpeg. jpeg2000 codes each layer at the PSNR "
            "of the JPEG and keeps it only when it is smaller; it adds about 1 to 5 s "
            "per megapixel of layer. fast mode always uses jpeg."
        ),
    )
    p.add_argument(
        "--jpeg-encoder",
        choices=["auto", "pillow"],
        default="auto",
        help=(
            "JPEG encoder for the image layers. auto (default): use mozjpeg when "
            "it is installed and it is smaller at the same quality, else Pillow. "
            "pillow: use Pillow only, so the same input, version and options give "
            "the same bytes on every machine."
        ),
    )
    p.add_argument(
        "--bg-chroma",
        choices=["4:4:4", "4:2:2", "4:2:0"],
        default=None,
        help=(
            "Chroma subsampling for bg JPEG. 4:4:4 preserves colored text; "
            "4:2:0 is smaller but smears color on thin strokes. Default: the "
            "mode default, 4:2:0 in standard and fast modes, 4:4:4 in safe "
            "mode. An explicit value wins in every mode."
        ),
    )

    # OCR — see CompressOptions docstring for the full semantics.
    # Default: existing text layer is preserved verbatim (no Tesseract).
    # --ocr: ensure output is searchable; run Tesseract only if native text
    #        is missing or fails the quality heuristic.
    # --strip-text-layer: explicitly drop any text layer (size-only workflow).
    # --re-ocr: force Tesseract even when the input has a usable text layer.
    p.add_argument(
        "--ocr",
        dest="ocr",
        action="store_true",
        default=False,
        help=(
            "Make the output searchable: run Tesseract on a page that has no text "
            "layer or a poor one. A good existing text layer stays. Default: off."
        ),
    )
    p.add_argument(
        "--no-ocr",
        dest="ocr",
        action="store_false",
        help="Do not add an OCR text layer (the default). An existing text layer stays.",
    )
    p.add_argument(
        "--ocr-language",
        default="eng",
        help='Tesseract language code or codes, for example "eng+spa". Default: eng.',
    )
    p.add_argument(
        "--strip-text-layer",
        action="store_true",
        default=False,
        help=("Remove every text layer: the output is not searchable. Every page is rebuilt."),
    )
    p.add_argument(
        "--re-ocr",
        action="store_true",
        default=False,
        help=(
            "Ignore the existing text layer and run Tesseract on every page. Every page is rebuilt."
        ),
    )
    p.add_argument(
        "--per-page-min-image-fraction",
        type=_finite_float,
        default=0.30,
        help=(
            "Use a finite fraction of page bytes for the image threshold. "
            "The default is 0.30. Below this fraction, HankPDF can still compress "
            "images in place. Set 0 to consider every page for rebuilding."
        ),
    )

    # Safety gates
    sig_group = p.add_mutually_exclusive_group()
    sig_group.add_argument(
        "--allow-signed-invalidation",
        action="store_true",
        help=(
            "When the input has a digital signature, recompress anyway. "
            "The signature WILL become invalid."
        ),
    )
    sig_group.add_argument(
        "--preserve-signatures",
        action="store_true",
        help=(
            "When the input has a digital signature, copy bytes verbatim "
            "(no compression) so the signature stays valid. Mutually "
            "exclusive with --allow-signed-invalidation."
        ),
    )
    p.add_argument(
        "--allow-certified-invalidation",
        action="store_true",
        help=(
            "When the input has a certifying signature (/Perms /DocMDP), "
            "recompress anyway. The signature WILL become invalid."
        ),
    )
    p.add_argument(
        "--allow-embedded-files",
        action="store_true",
        help=(
            "Keep the embedded files and file attachments of the input: the "
            "/EmbeddedFiles tree, /EF, the catalog /AF and /FileAttachment "
            "annotations. Only a file that is itself embedded is kept; a "
            "reference to an external file is removed. The engine carries them "
            "as inert data and never opens them. Every other active content is "
            "still removed. Default: off "
            "(strip code embedded-file)."
        ),
    )
    p.add_argument("--password-file", type=Path, help="Read password from file")

    # Limits + passthrough floors
    p.add_argument(
        "--max-pages",
        type=int,
        default=10000,
        help="Refuse an input with more pages than this (exit 12). Default: 10000.",
    )
    p.add_argument(
        "--max-input-mb",
        type=_finite_float,
        default=250.0,
        help="Set a finite input limit in MB. Larger inputs give exit 12. The default is 250.",
    )
    p.add_argument(
        "--min-input-mb",
        type=_finite_float,
        default=0.0,
        help=(
            "Use a finite size in MB. Return the input unchanged when it is "
            "smaller than this many MB. Default 0 (gate disabled). Emits a "
            "'passthrough-min-input-mb' warning in the report."
        ),
    )
    p.add_argument(
        "--min-ratio",
        type=_finite_float,
        default=1.5,
        help=(
            "Set a finite minimum ratio of input bytes to output bytes. "
            "The default is 1.5. Set 0 to disable this check. "
            "Below the ratio, HankPDF keeps the original pages and reports "
            "'passthrough-ratio-floor'."
        ),
    )
    p.add_argument(
        "--use-report-exit-code",
        action="store_true",
        help=(
            "Exit with code 2 after a successful PDF passthrough to match the report. "
            "The default is 0. A compressed PDF still gives 0."
        ),
    )
    p.add_argument(
        "--max-output-mb",
        type=_positive_mb_value,
        default=None,
        help=(
            "Set a finite output limit of at least one byte in MB. If the output exceeds this "
            "value, split into multiple files named {base}_001{ext}, "
            "{base}_002{ext}, ... (zero-padded, 1-indexed) preserving page "
            "order. Useful for email attachment limits, archival chunk "
            "sizes, etc. A single page that's already larger than the cap "
            "is emitted alone (you'll see a warning)."
        ),
    )
    p.add_argument(
        "--pages",
        type=str,
        default=None,
        help=(
            "Restrict processing to a subset of pages. 1-indexed. Accepts "
            "comma-separated single pages and ranges, e.g. "
            "'1,3-5,10' or '1-3' or '5'. Output PDF contains only the "
            "selected pages in their original order. Useful for smoke tests."
        ),
    )
    p.add_argument(
        "--accept-drift",
        action="store_true",
        help=(
            "Write the output PDF even if the content-preservation verifier "
            "flags drift. Keeps the full-quality (300 DPI source) pipeline, "
            "unlike --mode fast which also lowers DPI. Drift is recorded in "
            "report.warnings. Use only after visually verifying the output."
        ),
    )
    # --verify / --skip-verify: content-drift verifier. Off by default (skipped
    # for speed). --verify re-enables it (with --accept-drift controlling
    # whether drift aborts or just warns). --skip-verify is retained as a
    # no-op for backward compatibility — it matches the new default behavior.
    verify_group = p.add_mutually_exclusive_group()
    verify_group.add_argument(
        "--verify",
        action="store_true",
        help=(
            "Enable the content-drift verifier (off by default since v0.0.x). "
            "Re-rasterizes the output, re-runs OCR, compares against input. "
            "Adds ~2-5 s/page. Use for clinical / legal / archival runs "
            "where post-hoc content-preservation proof matters. Drift "
            "behavior is controlled by --accept-drift (default: abort)."
        ),
    )
    verify_group.add_argument(
        "--skip-verify",
        action="store_true",
        help=argparse.SUPPRESS,  # retained as alias; default is to skip
    )
    p.add_argument(
        "--max-workers",
        type=_max_workers_value,
        default=0,
        help=(
            f"Per-page parallelism. 0 (default) = auto (cpu_count-1, min 1). "
            "1 = one worker process: the pages go to it one after the other. "
            f"2..{_MAX_WORKER_COUNT} = at most N worker processes. The CPU count "
            "and available memory can reduce this number. Every page job "
            "runs in a worker process. Each worker gets its own single-page PDF "
            "slice, never the whole source."
        ),
    )
    p.add_argument(
        "--max-worker-memory-mb",
        type=int,
        default=None,
        help=(
            "Per-page worker memory cap in MB. Default: max(8 GB, 16 × input_size) "
            "clamped to 16 GB and an aggregate-envelope check against host RAM. "
            "Set explicitly to override; pass 0 to disable (test escape hatch)."
        ),
    )
    p.add_argument(
        "--per-page-timeout-seconds",
        type=_positive_int,
        default=120,
        help=(
            "Set the time budget per page in positive whole seconds. "
            "The default is 120. The budget includes rendering, OCR, "
            "assembly and verification. A timeout stops the run."
        ),
    )
    p.add_argument(
        "--total-timeout-seconds",
        type=_positive_int,
        default=1200,
        help=(
            "Set the total time budget in positive whole seconds. "
            "The default is 1200 (20 min). A timeout stops the run."
        ),
    )

    # Reporting
    p.add_argument(
        "--report",
        choices=["text", "json", "jsonl", "none"],
        default="text",
        help=(
            "Report format. Default: text (one line). json and jsonl write the "
            "CompressReport as one JSON object (SPEC.md section 2.3)."
        ),
    )
    p.add_argument(
        "--quiet",
        action="store_true",
        help=(
            "Suppress the progress bars, the report and most warnings. Errors and "
            "the warnings about removed data or stale files still print."
        ),
    )
    p.add_argument(
        "--correlation-id",
        type=str,
        default=None,
        metavar="ID",
        help=(
            "Stamp this correlation ID onto the CompressReport and stderr "
            "lines. Format: [A-Za-z0-9._:-]{1,64}. Default: fresh UUID4 hex."
        ),
    )

    # Image export mode (JPEG / PNG per page — skips the MRC pipeline).
    p.add_argument(
        "--output-format",
        choices=["pdf", "jpeg", "png", "webp"],
        default=None,
        help=(
            "Output format. Default: inferred from -o extension (.pdf, .jpg/"
            ".jpeg, .png, .webp) or 'pdf' if unknown. Selecting jpeg/png/webp "
            "switches to image-export mode — each selected page is rendered "
            "and encoded as a standalone image file (no MRC compression, no "
            "verifier, no OCR). Use --pages to select a subset."
        ),
    )
    p.add_argument(
        "--image-dpi",
        type=_positive_dpi,
        default=150,
        help=f"DPI for image-export formats. Default: 150. 300 for archival. Max: {_MAX_IMAGE_DPI}.",
    )
    p.add_argument(
        "--jpeg-quality",
        type=int,
        default=75,
        help="JPEG quality 0-100. Default: 75.",
    )
    p.add_argument(
        "--png-compress-level",
        type=int,
        default=6,
        choices=range(10),
        help=(
            "PNG zlib compression level 0-9. 0=no compression, 9=max. Default: 6 (Pillow standard)."
        ),
    )
    p.add_argument(
        "--webp-quality",
        type=int,
        default=80,
        help=(
            "WebP quality 0-100. With --webp-lossless this controls encoder "
            "effort rather than fidelity. Default: 80."
        ),
    )
    p.add_argument(
        "--webp-lossless",
        action="store_true",
        help=(
            "Encode WebP losslessly (bigger file, pixel-exact decode). "
            "Default: lossy WebP at --webp-quality."
        ),
    )
    return p


def _int_from_pages_token(raw: str, part: str) -> int:
    """Parse a token inside a --pages spec, re-raising ValueError with
    --pages context on failure.

    Without this wrapper, Python's built-in ``int("abc")`` surfaces as
    ``invalid literal for int() with base 10: 'abc'`` — no reference to
    --pages, so batch scripts grepping for flag errors miss it
    (Reviewer B).
    """
    try:
        return int(raw)
    except ValueError as exc:
        # Preserve the original text in the message so operators can see
        # WHICH token failed; chain the original via `from exc` for
        # programmatic inspection.
        msg = (
            f"--pages token {part!r} is malformed: expected 1-indexed "
            f"integers separated by ',' and ranges 'lo-hi'; got non-integer "
            f"part {raw!r}"
        )
        raise ValueError(msg) from exc


def _parse_pages_spec(spec: str) -> set[int]:
    """Parse a 1-indexed page spec like '1,3-5,10' into a set of ints.

    Raises ValueError on malformed input. Error messages always reference
    --pages so batch logs are greppable — see :func:`_int_from_pages_token`.
    """
    out: set[int] = set()
    for raw in spec.split(","):
        part = raw.strip()
        if not part:
            continue
        if "-" in part:
            lo_s, hi_s = part.split("-", 1)
            # Empty halves ('-5' -> lo_s='', hi_s='5'; '5-' -> hi_s='') also
            # trip the int() wrap; route through the helper so the error
            # names --pages rather than raising 'invalid literal … :'.
            lo = _int_from_pages_token(lo_s, part)
            hi = _int_from_pages_token(hi_s, part)
            if lo < 1 or hi < lo:
                msg = f"--pages range {part!r} invalid: must be 1-indexed, lo <= hi"
                raise ValueError(msg)
            if hi - lo + 1 > _MAX_PAGES_RANGE:
                msg = (
                    f"--pages range {part!r} too large: cap is "
                    f"{_MAX_PAGES_RANGE:,} pages per range to prevent "
                    "memory exhaustion"
                )
                raise ValueError(msg)
            out.update(range(lo, hi + 1))
        else:
            n = _int_from_pages_token(part, part)
            if n < 1:
                msg = f"--pages value {part!r} invalid: must be 1-indexed"
                raise ValueError(msg)
            out.add(n)
    # Total cardinality cap — a per-range check alone allows
    # `--pages 1-1000000,2000001-3000000,…` to accumulate unbounded.
    if len(out) > _MAX_PAGES_RANGE:
        msg = (
            f"--pages total set too large: {len(out):,} pages; cap is "
            f"{_MAX_PAGES_RANGE:,} total pages to prevent memory exhaustion"
        )
        raise ValueError(msg)
    return out


PASSWORD_ENV_VAR = "HANKPDF_PASSWORD"  # noqa: S105 - the variable name, not a secret


def _take_env_password() -> str | None:
    """Read HANKPDF_PASSWORD and remove it from ``os.environ``.

    Security review E15: a variable left in ``os.environ`` goes to every
    child process (tesseract, jbig2, cjpeg, qpdf, the ``--version`` probes).
    ``main()`` calls this first, before it starts any child, and the value
    then lives only in the CompressOptions that ``_build_options`` makes.
    """
    return os.environ.pop(PASSWORD_ENV_VAR, None)


def _read_password(args: argparse.Namespace, env_password: str | None = None) -> str | None:
    """The document password: ``--password-file`` wins, else the value that
    :func:`_take_env_password` removed from the environment.

    Raises OSError or UnicodeDecodeError for an unreadable password file;
    ``main()`` turns that into EXIT_USAGE.
    """
    if args.password_file is not None:
        content = args.password_file.read_text(encoding="utf-8")
        # Strip exactly one trailing newline (CR, LF, or CRLF). Don't use
        # .strip() — that would also eat leading/trailing spaces inside the
        # password itself.
        if content.endswith("\r\n"):
            content = content[:-2]
        elif content.endswith(("\n", "\r")):
            content = content[:-1]
        return content or None
    return env_password


def _build_options(args: argparse.Namespace, env_password: str | None = None) -> CompressOptions:
    return CompressOptions(
        mode=args.mode,
        bg_codec=args.bg_codec,
        bg_chroma_subsampling=args.bg_chroma,
        jpeg_encoder=args.jpeg_encoder,
        target_bg_dpi=args.target_bg_dpi,
        inplace_target_dpi=args.inplace_target_dpi,
        inplace_ssim_floor=args.inplace_ssim_floor,
        target_color_quality=args.target_color_quality,
        photo_target_dpi=args.photo_target_dpi,
        force_monochrome=args.force_monochrome,
        accept_drift=args.accept_drift,
        # Verifier is OFF by default (skip_verify=True). --verify opts in.
        # --skip-verify still accepted as a no-op alias for the default.
        skip_verify=not args.verify,
        max_workers=args.max_workers,
        max_worker_memory_mb=args.max_worker_memory_mb,
        legal_codec_profile="ccitt-g4" if args.legal_mode else None,
        target_pdf_a=args.target_pdfa,
        ocr=args.ocr,
        ocr_language=args.ocr_language,
        strip_text_layer=args.strip_text_layer,
        re_ocr=args.re_ocr,
        min_image_byte_fraction=args.per_page_min_image_fraction,
        allow_signed_invalidation=args.allow_signed_invalidation,
        allow_certified_invalidation=args.allow_certified_invalidation,
        preserve_signatures=args.preserve_signatures,
        allow_embedded_files=args.allow_embedded_files,
        password=_read_password(args, env_password),
        max_pages=args.max_pages,
        max_input_mb=args.max_input_mb,
        min_input_mb=args.min_input_mb,
        min_ratio=args.min_ratio,
        per_page_timeout_seconds=args.per_page_timeout_seconds,
        total_timeout_seconds=args.total_timeout_seconds,
    )


def _doctor_report(report: EnvironmentReport | None = None) -> str:
    """Render the ``--doctor`` diagnostic report.

    Uses :func:`hankpdf._environment.get_environment_report` as the single
    source of truth so the boot-check failure message and ``--doctor``
    output never drift apart. Adds the path of each tool (from
    :func:`hankpdf._binaries.find_binary`, the resolver that the pipeline
    uses) so users can see *where* the binary lives, not just what
    version we found.
    """
    import platform

    from hankpdf._binaries import find_binary
    from hankpdf._version import build_info, version_line

    if report is None:
        report = get_environment_report(probe_mozjpeg=True)
    lines = [
        version_line(),
        f"platform {platform.platform()}",
        f"python   {report.python_version}",
    ]
    _info = build_info()
    if _info is not None:
        lines.append("build info (from /etc/hankpdf/build-info.json):")
        for key in (
            "git_sha",
            "build_date",
            "base_image_digest",
            "jbig2enc_commit",
            "qpdf_version",
            "tesseract_version",
            "leptonica_version",
            "python_version",
            "os_platform",
        ):
            val = _info.get(key, "?")
            lines.append(f"  {key:20s} {val}")

    def _fmt(component: str, tool_name: str, version: str | None) -> str:
        path = find_binary(tool_name)
        if version is None and path is None:
            return f"  {component:12s} NOT FOUND"
        if version is None:
            return f"  {component:12s} unparseable  ({path})"
        if path is None:
            return f"  {component:12s} {version}"
        return f"  {component:12s} {version}  ({path})"

    lines.append(_fmt("tesseract", "tesseract", report.tesseract))
    lines.append(f"  {'libqpdf':12s} {report.qpdf or 'UNAVAILABLE'}  (pikepdf)")
    lines.append(_fmt("jbig2enc", "jbig2", report.jbig2enc))
    lines.append(
        f"  {'JPEG2000':12s} "
        + (report.openjpeg_via_pillow or "UNAVAILABLE (required for compression)")
    )
    if report.mozjpeg is not None:
        lines.append(f"  {'mozjpeg':12s} {report.mozjpeg}  ({report.mozjpeg_path})")
    else:
        lines.append(
            f"  {'mozjpeg':12s} not found (optional; JPEG layers use Pillow. "
            "Install with: brew install mozjpeg)"
        )
    if report.pdfium_revision:
        lines.append(f"  {'pdfium':12s} {report.pdfium_revision}")
    lines.append(f"  {'Pillow MAX':12s} {report.pillow_max_image_pixels}")

    if report.failures:
        lines.append("")
        lines.append("FAILURES:")
        lines.extend(
            f"  {f.component}: {f.reason} (found={f.found}, required={f.required})"
            for f in report.failures
        )

    return "\n".join(lines)


def _write_correlation_sidecar(
    output_path: Path,
    report: CompressReport,
    run_id: str,
    *,
    started_at: datetime.datetime,
    written: list[Path],
    split: bool,
) -> None:
    """Write ``{output_stem}_correlation.json`` next to the compressed output.

    Wave 5 / C3: the file maps the process-wide correlation_id (also
    stamped on every stderr line) to the input SHA-256 so an on-call
    can tie a batch-log slice back to the input without us ever
    recording the input filename in plaintext.

    Shape (single-entry — batched CLI invocations are a future
    ROADMAP item, but the schema is already array-shaped for forward
    compatibility):

    .. code-block:: json

        {
            "run_id": "<uuid4-hex>",
            "started_at": "<iso-8601-utc>",
            "build_info": { ... } | null,
            "entries": [
                {
                    "correlation_id": "<uuid4-hex-first-8>",
                    "input_sha256": "sha256:<hex>",
                    "input_size": 12345,
                    "exit_code": 0,
                    "output_path": "out.pdf",
                    "output_files": ["out.pdf"]
                }
            ]
        }

    ``started_at`` is the start of ``main()``. ``output_files`` names every
    file that the run wrote, in order (the chunks of a split run).
    ``output_path`` is the name of ``-o`` when the run wrote ``-o`` itself,
    and null when it wrote chunks (``-o`` is then not an output of the run).

    Failures to write the sidecar are swallowed — the output PDF is the
    user's primary artifact; a missing sidecar only degrades the
    on-call recovery workflow, not the correctness of the output.
    """
    import dataclasses

    sidecar_path = _sidecar_path(output_path)
    try:
        build_info_dict: dict[str, str] | None = None
        if report.build_info is not None:
            build_info_dict = dataclasses.asdict(report.build_info)
        payload = {
            "run_id": run_id,
            "started_at": started_at.isoformat(),
            "build_info": build_info_dict,
            "entries": [
                {
                    "correlation_id": report.correlation_id,
                    "input_sha256": f"sha256:{report.input_sha256}",
                    "input_size": report.input_bytes,
                    "exit_code": report.exit_code,
                    "output_path": None if split else output_path.name,
                    "output_files": [p.name for p in written],
                },
            ],
        }
        _atomic_write_bytes(sidecar_path, json.dumps(payload, indent=2).encode("utf-8"))
    except OSError as exc:
        # Sidecar write failed (disk full, permissions). The main output
        # already landed; surface a warning but don't fail the run
        # (SPEC section 6). _atomic_write_bytes leaves neither a truncated
        # sidecar under the final name nor a .partial sibling.
        print(
            _warn(
                "W-SIDECAR-WRITE-FAILED",
                f"could not write correlation sidecar to {redact_filename(sidecar_path)} "
                f"({_os_error_cause(exc)}); on-call recovery via correlation_id may be harder",
                input_name=None,
            ),
            file=sys.stderr,
        )


def _os_error_cause(exc: OSError) -> str:
    """Describe an OSError without the path it may carry.

    ``str(OSError(28, "No space left on device", "/data/doe.pdf"))`` ends in
    the full path. The CLI names the file through ``redact_filename``, so
    the cause keeps only the errno and the strerror.
    """
    if exc.strerror:
        return f"[Errno {exc.errno}] {exc.strerror}" if exc.errno is not None else exc.strerror
    return str(exc) or type(exc).__name__


def _usage_error(message: str, label: str | Path | None = None) -> int:
    """Print the one ``[E-USAGE]`` line of a usage error and return EXIT_USAGE.

    ``message`` holds only text of the CLI: never a value of the command
    line (a file name can hold a patient name), and never the text of an
    exception about such a value.
    """
    print(_warn_error("E-USAGE", message, input_name=label), file=sys.stderr)
    return EXIT_USAGE


def _output_write_failed(
    exc: OSError,
    target: Path | None,
    input_label: str | Path | None,
    *,
    done: int | None = None,
    total: int | None = None,
    what: str = "the output file",
) -> int:
    """Print the one ``[E-OUTPUT-WRITE]`` line for a failed output write.

    Every output write (the merged PDF, a chunk, an image page, a write to
    standard output) reports a failure through here, so one grep finds them
    all. ``target`` None means standard output. ``done`` adds the count of
    files that landed before the failure on a multi-file run, and ``total``
    the count of files of the run when it is known (the chunks stream, so
    their count is not). Returns the exit code (EXIT_ENGINE_ERROR, as SPEC
    section 2.2 states for an output write failure).
    """
    if done is None:
        progress = ""
    elif total is None:
        progress = f" after {done} files"
    else:
        progress = f" after {done}/{total} files"
    where = "to standard output" if target is None else redact_filename(target)
    print(
        _warn_error(
            "E-OUTPUT-WRITE",
            f"could not write {what} {where}{progress}: {_os_error_cause(exc)}",
            input_name=input_label,
        ),
        file=sys.stderr,
    )
    return EXIT_ENGINE_ERROR


# The typed errors of the engine: (class, code, exit code, prefix of the
# reason, refusal). The first class that matches wins, so a subclass comes
# before its base (CertifiedSignatureError before SignedPDFError). Every path
# of the CLI (compress, image export, the split) maps an engine error here,
# so an error class has one code and one exit code everywhere (SPEC 2.2).
_ENGINE_ERRORS: tuple[tuple[type[CompressError], CliErrorCode, int, str, bool], ...] = (
    (
        HankEnvironmentError,
        "E-ENV-MISSING",
        EXIT_ENV_MISSING,
        "native dependency check failed",
        True,
    ),
    (EncryptedPDFError, "E-INPUT-ENCRYPTED", EXIT_ENCRYPTED, "encrypted without password", True),
    (
        CertifiedSignatureError,
        "E-INPUT-CERTIFIED",
        EXIT_CERTIFIED_SIG,
        "certifying signature",
        True,
    ),
    (SignedPDFError, "E-INPUT-SIGNED", EXIT_SIGNED, "signed PDF", True),
    (OversizeError, "E-INPUT-OVERSIZE", EXIT_OVERSIZE, "oversize", True),
    (
        DecompressionBombError,
        "E-INPUT-DECOMPRESSION-BOMB",
        EXIT_DECOMPRESSION_BOMB,
        "decompression bomb",
        True,
    ),
    (CorruptPDFError, "E-INPUT-CORRUPT", EXIT_CORRUPT, "corrupt PDF", True),
    (MaliciousPDFError, "E-INPUT-MALICIOUS", EXIT_MALICIOUS, "malicious PDF", True),
    (ContentDriftError, "E-VERIFIER-FAIL", EXIT_VERIFIER_FAIL, "aborted: content drift", False),
    (
        HostResourceError,
        "E-HOST-RESOURCE",
        EXIT_HOST_RESOURCE,
        "insufficient host memory for the requested workers",
        True,
    ),
    (MemoryCapExceededError, "E-MEM-CAP", EXIT_MEM_CAP, "worker memory cap exceeded", True),
    (OcrTimeoutError, "E-OCR-TIMEOUT", EXIT_ENGINE_ERROR, "OCR subprocess timed out", False),
    (PerPageTimeoutError, "E-TIMEOUT-PER-PAGE", EXIT_ENGINE_ERROR, "per-page timeout", False),
    (TotalTimeoutError, "E-TIMEOUT-TOTAL", EXIT_ENGINE_ERROR, "total wall-clock timeout", False),
)


def _engine_error_exit(exc: CompressError, label: str | Path | None) -> int:
    """Print the one stderr line of an engine error and return its exit code.

    The table :data:`_ENGINE_ERRORS` gives the code; any other
    ``CompressError`` is ``E-ENGINE-ERROR`` with exit 30.
    """
    for cls, code, exit_code, what, refusal in _ENGINE_ERRORS:
        if isinstance(exc, cls):
            emit_line = _refuse if refusal else _warn_error
            print(emit_line(code, f"{what} ({exc})", input_name=label), file=sys.stderr)
            return exit_code
    print(_warn_error("E-ENGINE-ERROR", str(exc), input_name=label), file=sys.stderr)
    return EXIT_ENGINE_ERROR


def _stdout_closed() -> None:
    """Point the stdout file descriptor at the null device after a failed write.

    The data that the failed write left in the buffers of ``sys.stdout``
    then goes to the null device when Python flushes stdout at exit, so a
    closed pipe gives no second traceback. Best effort: a test's captured
    stdout has no file descriptor.
    """
    with contextlib.suppress(OSError, ValueError):
        null_fd = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(null_fd, sys.stdout.fileno())
        finally:
            os.close(null_fd)


def _write_stdout(data: bytes | str) -> OSError | None:
    """Write ``data`` to standard output and flush it; return the OSError of a failure.

    A reader that closes the pipe early (``| head``) gives BrokenPipeError,
    an OSError. The caller prints one ``[E-OUTPUT-WRITE]`` line through
    :func:`_output_write_failed` with ``target=None``.
    """
    try:
        # With Python -u the text wrapper can report the full character
        # count even if the raw file took only part of the encoded data.
        stream = sys.stdout
        if (
            isinstance(data, str)
            and isinstance(stream, io.TextIOWrapper)
            and isinstance(stream.buffer, io.RawIOBase)
        ):
            data = data.replace("\n", os.linesep).encode(stream.encoding, stream.errors or "strict")
        if isinstance(data, bytes):
            stream.flush()
        remaining = memoryview(data) if isinstance(data, bytes) else data
        while remaining:
            count = (
                stream.write(remaining)
                if isinstance(remaining, str)
                else stream.buffer.write(remaining)
            )
            if count is None or count <= 0:
                _stdout_closed()
                return OSError(errno.EIO, "Standard output accepted no data.")
            remaining = remaining[count:]
        stream.flush()
    except OSError as exc:
        _stdout_closed()
        return exc
    return None


def _read_capped(stream: typing.BinaryIO, limit_bytes: int) -> bytes:
    """Read ``stream`` up to ``limit_bytes + 1`` bytes, never more.

    Every input goes through this bounded read: stdin, a regular file, and a
    path that is not a regular file (a FIFO, ``/dev/fd/N`` of a process
    substitution, a link to a device), whose ``stat`` size says nothing.
    The caller refuses the input when the extra byte arrives
    (``len(result) > limit_bytes``), so an input far above --max-input-mb
    is never held in memory in full. The loop handles a stream that
    returns fewer bytes than asked.
    """
    want = limit_bytes + 1
    buf = bytearray()
    while len(buf) < want:
        chunk = stream.read(min(io.DEFAULT_BUFFER_SIZE, want - len(buf)))
        if not chunk:
            break
        buf += chunk
    return bytes(buf)


def _read_stdin_capped(limit_bytes: int) -> bytes:
    """Read stdin up to ``limit_bytes + 1`` bytes (:func:`_read_capped`)."""
    return _read_capped(sys.stdin.buffer, limit_bytes)


def _read_file_capped(path: Path, limit_bytes: int) -> tuple[bytes | None, int | None]:
    """Read the input file ``path`` with the bound of :func:`_read_capped`.

    Returns ``(data, None)``, or ``(None, size)`` when the input is over the
    limit: ``size`` is the ``st_size`` of a regular file that is refused
    before the read (the fast path), and ``-1`` when the bounded read found
    the extra byte. The ``fstat`` is of the open descriptor, so the size is
    the size of the file that is read. OSError reaches the caller.
    """
    with path.open("rb") as fh:
        info = os.fstat(fh.fileno())
        if stat.S_ISREG(info.st_mode) and info.st_size > limit_bytes:
            return None, info.st_size
        data = _read_capped(fh, limit_bytes)
    if len(data) > limit_bytes:
        return None, -1
    return data, None


def _input_read_failed(exc: OSError, input_path: Path) -> int:
    """One stderr line for an input that cannot be read (missing, a
    directory, no permission), with the name redacted. Used to be a
    traceback that printed the full path. Returns EXIT_USAGE.
    """
    return _usage_error(
        f"cannot read the input file {redact_filename(input_path)}: {_os_error_cause(exc)}"
    )


def _is_same_file(a: Path, b: Path) -> bool:
    """True when ``a`` and ``b`` name the same file.

    ``os.path.samefile`` compares the device and inode, so hard links,
    symlinks and a case-insensitive file system all count. A path that
    does not exist cannot be the (existing) input. If ``samefile`` fails
    for another reason (for example a permission error on ``stat``), the
    resolved paths are compared instead.
    """
    try:
        return a.samefile(b)
    except FileNotFoundError:
        return False
    except OSError:
        return a.resolve() == b.resolve()


def _sidecar_path(output_path: Path) -> Path:
    return output_path.parent / f"{output_path.stem}_correlation.json"


def _refuse_if_derived_is_input(
    input_path: Path | None,
    derived: list[Path],
    *,
    explicit: Path | None = None,
) -> int | None:
    """Refuse the run when a path derived from ``-o`` is the input file.

    Security review E12: chunk 1 of ``-o scan.pdf`` is ``scan_001.pdf``; when
    that was the input, the run overwrote it. ``derived`` holds every path
    the run writes that the user did not type (chunks, image pages, an
    extension-normalised image, the sidecar). The ``.partial`` sibling of
    each written path is checked too, because the writer reserves this name
    for the output. ``explicit`` is the ``-o`` path when the run writes it: only its
    ``.partial`` sibling is checked. An explicit ``-o`` equal to the input is
    the user's choice, and the atomic write replaces the input only with a
    complete output.

    Returns EXIT_USAGE after one stderr line, or None when nothing clashes.
    """
    if input_path is None or str(input_path) == "-":
        return None
    candidates: list[Path] = []
    for path in derived:
        candidates += [path, path.with_suffix(path.suffix + PARTIAL_SUFFIX)]
    if explicit is not None:
        candidates.append(explicit.with_suffix(explicit.suffix + PARTIAL_SUFFIX))
    for candidate in candidates:
        if _is_same_file(input_path, candidate):
            return _usage_error(
                f"the output file {redact_filename(candidate)} that the "
                "CLI makes from -o is the input file. The run stops and writes "
                "nothing. Use a different -o name."
            )
    return None


# The chunk numbers have at least this many digits ({base}_001{ext}).
_CHUNK_PAD_MIN = 3


def _chunk_pad(count: int) -> int:
    """Return the digit count of the chunk numbers of a run that writes ``count`` chunks.

    ``max(3, len(str(count)))``: 1,200 chunks are ``_0001`` to ``_1200``, so
    the names sort in chunk order. The chunks stream, so the CLI knows
    ``count`` only after the last chunk; see :class:`_ChunkWriter`.
    """
    return max(_CHUNK_PAD_MIN, len(str(count)))


def _chunk_path(output: Path, number: int, pad: int) -> Path:
    return output.parent / f"{output.stem}_{number:0{pad}d}{output.suffix}"


def _possible_chunk_paths(output: Path, n_pages: int) -> list[Path]:
    """Return every chunk path that a split of ``n_pages`` pages into two or more chunks can use.

    A chunk holds one page or more, so the chunk count c is from 2 to
    ``n_pages``, and the run writes the numbers 1 to c with ``_chunk_pad(c)``
    digits. The largest count with ``pad`` digits is ``min(n_pages, 10**pad - 1)``.
    """
    paths: list[Path] = []
    for pad in range(_chunk_pad(2), _chunk_pad(n_pages) + 1):
        top = min(n_pages, 10**pad - 1)
        paths += [_chunk_path(output, number, pad) for number in range(1, top + 1)]
    return paths


def _page_count(pdf_bytes: bytes) -> int:
    """Return the page count of ``pdf_bytes``. It is the upper bound of the chunk count."""
    with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
        return len(pdf.pages)


def _chunk_prover(options: CompressOptions, output_bytes: bytes, started: float) -> Prover:
    """Return the prover of the resource pruning of each chunk (hankpdf.sandbox.prover).

    The proof runs in a capped worker job with the cap of one page job of
    this run (``--max-worker-memory-mb`` applies). It runs in this process
    only when the page jobs of this run ran here by HANKPDF_INLINE_BELOW_PAGES:
    the run processed the pages of ``output_bytes``.

    ``started`` is the ``time.monotonic()`` value at the start of the run.
    The proofs of all chunks end at ``started`` plus
    ``options.total_timeout_seconds`` (0: no total limit). After that time
    no proof job starts, and the pages of each later chunk that can reach
    images of other chunks are counted in removed-page-resources-may-remain-N.
    """
    total = options.total_timeout_seconds
    return subset_prover(
        n_pages=_page_count(output_bytes),
        mem_cap_bytes=_compute_worker_mem_cap(len(output_bytes), 1, options),
        deadline=started + total if total > 0 else None,
    )


def _existing_chunk_files(output: Path) -> list[Path]:
    """Return the files in the directory of ``output`` that have its chunk name pattern.

    Matches ``{base}_NNN{ext}`` with 3 or more digits, so a file of an
    earlier 1,200-chunk run (``_0150``) is found by a 50-chunk run. An
    image export uses the same pattern for its page files. Raises OSError
    when the directory cannot be listed (a directory that the user can
    write but not read).
    """
    pattern = re.compile(rf"^{re.escape(output.stem)}_(\d{{3,}}){re.escape(output.suffix)}$")
    if not output.parent.exists():
        return []
    return [p for p in output.parent.iterdir() if pattern.match(p.name)]


@dataclasses.dataclass
class _StaleCheck:
    """The files that existed before the write and that this run can leave stale.

    ``listed`` is False when the output directory could not be listed: the
    CLI then cannot say which files are stale, and says that instead.
    """

    chunk_pattern: list[Path]
    unsplit: Path | None
    listed: bool


def _stale_check_before_write(output: Path, input_path: Path | None) -> _StaleCheck:
    """List, before the first write, the files that this run can leave stale.

    The files of the chunk pattern of ``output`` and ``output`` itself. The
    input file is never stale: it is not output of an earlier run (SPEC
    section 2.1 allows ``-o`` equal to the input).
    """

    def not_input(path: Path) -> bool:
        return input_path is None or str(input_path) == "-" or not _is_same_file(input_path, path)

    try:
        chunk_pattern = [p for p in _existing_chunk_files(output) if not_input(p)]
        unsplit = output if output.exists() and not_input(output) else None
    except OSError:
        return _StaleCheck([], None, listed=False)
    return _StaleCheck(chunk_pattern, unsplit, listed=True)


def _report_stale_files(
    check: _StaleCheck, written: list[Path], *, wrote_split: bool, label: str | Path | None
) -> None:
    """Print W-STALE-CHUNK-FILES for each earlier file that this run did not write.

    The rule compares names, not numbers: a file of the chunk pattern that
    this run did not write is stale, whatever its number or digit count, and
    so is an unsplit ``-o`` file when this run wrote files with other names
    (chunks, or image pages). Every write path calls this. Not suppressed by
    --quiet (SPEC section 8.5.1): batch jobs glob ``{base}_*{ext}``.
    """
    if not check.listed:
        print(
            _warn(
                "W-STALE-CHECK-FAILED",
                "the output directory cannot be listed, so the CLI cannot say "
                "whether files of an earlier run remain there",
                input_name=label,
            ),
            file=sys.stderr,
        )
        return
    names = {p.name for p in written}
    stale = [p for p in check.chunk_pattern if p.name not in names]
    if wrote_split and check.unsplit is not None and check.unsplit.name not in names:
        stale.append(check.unsplit)
    if not stale:
        return
    shown = sorted(redact_filename(p) for p in stale)
    print(
        _warn(
            "W-STALE-CHUNK-FILES",
            f"{len(stale)} stale file(s) of an earlier run remain in the output "
            f"directory: {shown}. This run did not write them. Remove them if "
            "they no longer belong to this output.",
            input_name=label,
        ),
        file=sys.stderr,
    )


@dataclasses.dataclass
class _ChunkFile:
    """What the CLI keeps of a written file. It never keeps the file bytes.

    ``pages`` are the 1-based numbers of the pages of the output document
    in this file.
    """

    path: Path
    size: int
    over_cap: bool
    sha256: str = ""
    pages: tuple[int, ...] = ()


def _written_file(path: Path, data: bytes, pages: tuple[int, ...]) -> _ChunkFile:
    return _ChunkFile(
        path, len(data), over_cap=False, sha256=hashlib.sha256(data).hexdigest(), pages=pages
    )


class _SplitTermination:
    """Finish accounting for a published chunk before handling SIGTERM."""

    def __init__(self) -> None:
        self.publishing = False
        self.requested = False

    def terminate(self, signum: int, _frame: object) -> None:
        if not self.requested:
            self.requested = True
            if not self.publishing:
                raise SystemExit(128 + signum)

    @contextlib.contextmanager
    def publication(self) -> Iterator[None]:
        self.publishing = True
        try:
            yield
        finally:
            self.publishing = False
            if self.requested:
                raise SystemExit(128 + signal.SIGTERM)


@contextlib.contextmanager
def _finish_split_on_termination() -> Iterator[_SplitTermination]:
    """Unwind the CLI writer before the default POSIX termination action."""
    termination = _SplitTermination()
    if (
        os.name != "posix"
        or threading.current_thread() is not threading.main_thread()
        or signal.getsignal(signal.SIGTERM) != signal.SIG_DFL
    ):
        yield termination
        return
    previous = signal.signal(signal.SIGTERM, termination.terminate)
    try:
        yield termination
    finally:
        signal.signal(signal.SIGTERM, previous)
        if termination.requested:
            signal.raise_signal(signal.SIGTERM)


class _ChunkWriter:
    """Write the chunks of :func:`iter_chunks` one at a time.

    The CLI holds one chunk while it writes it (two at the start, to tell one
    chunk from many) and keeps only the name, size, hash, page range and
    flags of each chunk, so the memory of the chunk phase does not grow with
    the chunk count.

    Chunk names. A chunk holds one page or more, so the page count bounds
    the chunk count. When every count up to the page count has 3-digit
    numbers (999 pages or fewer), each chunk goes to its final name at once.
    Otherwise the padding is known only after the last chunk: each chunk goes
    to a hidden staging directory in the output directory, and after the last
    chunk the CLI renames each one to its final name. The names are then the
    names that the earlier code (which built all chunks first) gave.

    Failures follow the rule of the earlier code: the chunks written before a
    failed write stay under their final names and the CLI lists them. A
    staged run first counts the chunks that remain (it builds and drops
    them) to know the padding. When the split itself fails in a staged run,
    the count is not known and the staged chunks are removed.
    """

    def __init__(
        self,
        output: Path,
        label: str | Path | None,
        *,
        staged: bool,
        termination: _SplitTermination | None = None,
    ) -> None:
        self.termination = termination or _SplitTermination()
        self.output = output
        self.label = label
        self.prefix = _line_prefix(label)
        self.files: list[_ChunkFile] = []
        self.published = 0
        # The strip codes and page flags of each chunk, without its bytes.
        self.meta: list[Chunk] = []
        self.stage_dir: Path | None = None
        if staged:
            # OSError (a directory where no directory can be made) reaches
            # the caller, which reports it as E-OUTPUT-WRITE.
            self.stage_dir = Path(tempfile.mkdtemp(prefix=".hankpdf-chunks-", dir=output.parent))

    def cleanup(self) -> None:
        """Remove the staging directory and every chunk that is still in it."""
        if self.stage_dir is not None:
            try:
                shutil.rmtree(self.stage_dir)
            except OSError as exc:
                print(
                    _warn(
                        "W-CHUNK-CLEANUP-FAILED",
                        f"staged files may remain in the output directory ({_os_error_cause(exc)})",
                        input_name=self.label,
                    ),
                    file=sys.stderr,
                )
            self.stage_dir = None

    def _record_chunk(self, written: _ChunkFile, meta: Chunk) -> None:
        self.files.append(written)
        self.meta.append(meta)
        if self.stage_dir is None:
            self.published = len(self.files)

    def run(self, pending: list[Chunk], stream: Iterator[Chunk], n_pages: int) -> int | None:
        """Write every chunk; return an exit code when the run stops, else None.

        ``pending`` holds the chunks that the caller already took from
        ``stream``; this method empties it, so the caller keeps no reference.
        """
        while True:
            try:
                chunk = pending.pop(0) if pending else next(stream, None)
            except Exception as exc:  # noqa: BLE001 - any split failure: report it, keep the rule
                return self._split_failed(exc)
            if chunk is None:
                break
            number = len(self.files) + 1
            if number > n_pages:
                # A chunk holds a page: more chunks than pages is a split bug.
                return self._split_failed(RuntimeError("the split gave more chunks than pages"))
            target = self._target(number)
            written = _ChunkFile(
                target,
                len(chunk.data),
                chunk.over_cap,
                hashlib.sha256(chunk.data).hexdigest(),
                tuple(i + 1 for i in chunk.pages),
            )
            meta = dataclasses.replace(chunk, data=b"")
            try:
                with self.termination.publication():
                    _atomic_write_bytes(
                        target, chunk.data, functools.partial(self._record_chunk, written, meta)
                    )
            except OSError as exc:
                del chunk
                return self._write_failed(exc, number, stream, len(pending))
            # Drop the chunk before the split builds the next one.
            chunk = None
        return self._publish(len(self.files))

    def _target(self, number: int) -> Path:
        if self.stage_dir is None:
            return _chunk_path(self.output, number, _CHUNK_PAD_MIN)
        return self.stage_dir / f"{number}{self.output.suffix}"

    def _publish(self, count: int) -> int | None:
        """Give each staged chunk its final name for a run of ``count`` chunks."""
        if self.stage_dir is None:
            return None
        pad = _chunk_pad(count)
        for number, written in enumerate(self.files, start=1):
            final = _chunk_path(self.output, number, pad)
            try:
                with self.termination.publication(), _record_publication():
                    written.path.replace(final)
                    written.path = final
                    self.published = number
            except OSError as exc:
                rc = _output_write_failed(exc, final, self.label, done=number - 1, total=count)
                del self.files[number - 1 :]
                self._list_written()
                return rc
        _fsync_dir(self.output.parent)
        return None

    def _list_written(self) -> None:
        if self.files:
            print(
                f"{self.prefix} wrote these before failure: "
                f"{[redact_filename(f.path) for f in self.files]}",
                file=sys.stderr,
            )

    def _write_failed(
        self, exc: OSError, number: int, stream: Iterator[Chunk], prefetched: int
    ) -> int:
        """Report a failed write of chunk ``number``; the chunks before it stay."""
        done = number - 1
        if self.stage_dir is None:
            rc = _output_write_failed(
                exc, _chunk_path(self.output, number, _CHUNK_PAD_MIN), self.label, done=done
            )
            self._list_written()
            return rc
        # Staged: count the chunks that remain to know the padding of the names.
        remaining = prefetched
        try:
            for _ in stream:
                remaining += 1
        except Exception:  # noqa: BLE001 - the count is not known: name no chunk
            rc = _output_write_failed(
                exc, self.output, self.label, done=0, what=f"chunk {number} of the output file"
            )
            print(
                f"{self.prefix} cannot publish the {done} staged chunk files: "
                "the chunk count, and so their names, is not known",
                file=sys.stderr,
            )
            return rc
        total = number + remaining
        failed_name = _chunk_path(self.output, number, _chunk_pad(total))
        rc = _output_write_failed(exc, failed_name, self.label, done=done, total=total)
        # A failed rename prints its own line and lists the renamed chunks.
        if self._publish(total) is None:
            self._list_written()
        return rc

    def _split_failed(self, exc: Exception) -> int:
        """Report a failure of the split itself (not a write)."""
        cause = _split_cause(exc)
        if self.stage_dir is None:
            message = f"the split into chunks failed after {len(self.files)} chunk files: {cause}"
        else:
            message = (
                f"the split into chunks failed: {cause}. The CLI cannot publish the "
                f"{len(self.files)} staged files, because the chunk "
                "count, and so their names, is not known"
            )
        print(_warn_error("E-ENGINE-ERROR", message, input_name=self.label), file=sys.stderr)
        if self.stage_dir is None:
            self._list_written()
        return EXIT_ENGINE_ERROR


def _split_cause(exc: Exception) -> str:
    """Describe a failure of the split without text that can come from the document.

    An error of hankpdf or of Python itself keeps its message. An error
    whose class comes from another package (``pikepdf.PdfError``, the qpdf
    errors) gives its class only: a qpdf message can quote a token of the
    file. An OSError keeps only its errno and strerror (:func:`_os_error_cause`).
    """
    if isinstance(exc, OSError):
        return f"{type(exc).__name__}: {_os_error_cause(exc)}"
    module = type(exc).__module__
    if module == "builtins" or module.startswith("hankpdf"):
        return f"{type(exc).__name__}: {exc}"
    return f"{type(exc).__name__} (the message is not shown)"


def _print_split_warnings(meta: list[Chunk], label: str | Path | None) -> None:
    """Print the links, bookmarks and structure that the split removed, and the kept resources.

    Not suppressed by --quiet: each is data that the chunks carry or do not
    carry, unlike the merged output.
    """
    links_removed = cross_chunk_removals(meta)
    if links_removed:
        print(
            _warn(
                "W-CHUNK-LINKS-REMOVED",
                f"{links_removed} link(s), bookmark(s) or named destination(s) "
                "pointed into another chunk and were removed from the chunk "
                "that held them.",
                input_name=label,
            ),
            file=sys.stderr,
        )
    structure_removed = chunk_structure_removals(meta)
    if structure_removed:
        print(
            _warn(
                "W-CHUNK-STRUCTURE-REMOVED",
                "the split removed document structure from the chunks: "
                + ", ".join(structure_removed),
                input_name=label,
            ),
            file=sys.stderr,
        )
    kept_whole = sum(c.pages_kept_whole for c in meta)
    if kept_whole:
        code = chunk_warnings(0, kept_whole)[0]
        print(
            _warn(
                "W-CHUNK-RESOURCES-KEPT",
                f"{kept_whole} page(s) kept their whole resources in their chunk, so "
                "image data of pages in other chunks can remain in a chunk "
                f"(report warning {code}).",
                input_name=label,
            ),
            file=sys.stderr,
        )


@dataclasses.dataclass
class _WriteOutcome:
    """What the PDF write of a run did, for the report and the sidecar.

    ``files``: every file written, in order. ``split``: True when the files
    are chunks (names ``{base}_NNN{ext}``), False when the run wrote ``-o``
    itself. ``warnings`` and ``strips``: what the write adds to the report.
    """

    files: list[_ChunkFile]
    split: bool = False
    warnings: tuple[str, ...] = ()
    strips: tuple[str, ...] = ()


def _split_source(output_bytes: bytes, password: str | None) -> tuple[bytes, bool]:
    """Return the bytes that the split reads, and True when they are a decrypted copy.

    The split opens the document with no password, so an encrypted output
    (a passthrough of an encrypted input) is decrypted first with the
    password of the run, through the save helper. Its chunks are then not
    encrypted, as the output of a compressed encrypted input and the page
    subset of a passthrough are not (report warning output-not-encrypted).
    """
    with pikepdf.open(io.BytesIO(output_bytes), password=password or "") as pdf:
        if not pdf.is_encrypted:
            return output_bytes, False
        return save_pdf(pdf), True


def _write_whole(
    args: argparse.Namespace,
    output_bytes: bytes,
    n_pages: int,
    label: str | Path | None,
    *,
    over_cap_reason: str | None = None,
    decrypted: bool = False,
) -> tuple[int | None, _WriteOutcome | None]:
    """Write ``output_bytes`` to ``-o`` itself.

    ``over_cap_reason``: the output is over --max-output-mb and is written
    whole for this reason (the line W-SINGLE-CHUNK-OVERSIZE gives it, and
    the report gets chunks-over-cap-1).
    """
    published = False

    def record_rename() -> None:
        nonlocal published
        published = True

    try:
        _atomic_write_bytes(args.output, output_bytes, record_rename if decrypted else None)
    except OSError as exc:
        return _output_write_failed(exc, args.output, label), None
    finally:
        # Output to a pipe can block. Restore SIGINT before writing to stderr.
        protection = _decrypted_warning(decrypted=published, label=label)
    written = _written_file(args.output, output_bytes, tuple(range(1, n_pages + 1)))
    if over_cap_reason is None:
        return None, _WriteOutcome([written], warnings=protection)
    written.over_cap = True
    warnings = chunk_warnings(1, 0)
    if not args.quiet:
        print(
            _warn(
                "W-SINGLE-CHUNK-OVERSIZE",
                f"output exceeds --max-output-mb cap "
                f"({len(output_bytes) / (1024 * 1024):.2f} MB > "
                f"{args.max_output_mb:.3f} MB); {over_cap_reason}; the oversize "
                f"output was retained (report warning {warnings[0]}).",
                input_name=label,
            ),
            file=sys.stderr,
        )
    return None, _WriteOutcome([written], warnings=(*warnings, *protection))


def _write_chunks(
    args: argparse.Namespace,
    options: CompressOptions,
    output_bytes: bytes,
    label: str | Path | None,
    *,
    started: float,
    source_decrypted: bool,
) -> tuple[int | None, _WriteOutcome | None]:
    """Split ``output_bytes`` for --max-output-mb and write each chunk as the split gives it.

    The caller calls this only when ``output_bytes`` is over the cap and is
    eligible for splitting under the signature policy. ``started`` (``time.monotonic()`` at the start
    of the run) bounds the proofs of the chunks (:func:`_chunk_prover`).

    Returns (exit code, None) when the run stops, else (None, the outcome:
    the files, and for the report the job warnings of the split
    (``chunks-over-cap-N``, ``removed-page-resources-may-remain-N``,
    ``output-not-encrypted``) and its strip codes).

    The input-clash rule (security review E12): before the first write the
    CLI checks every chunk name that a split of the document's pages can use
    (:func:`_possible_chunk_paths`), because the chunk count is known only
    after the last chunk. A refused run writes nothing. A name that a run
    can use is in that list, and a name that does not exist cannot be the
    input, so the check is complete. It refuses more names than the final
    count uses (a 10-page document in 2 chunks refuses ``_007`` too).
    """
    max_bytes = _mb_to_bytes(args.max_output_mb)
    output: Path = args.output
    pending: list[Chunk] = []
    try:
        source, decrypted = _split_source(
            output_bytes, None if source_decrypted else options.password
        )
        n_pages = _page_count(source)
        stream = iter_chunks(
            source,
            max_bytes=max_bytes,
            keep_embedded_files=options.allow_embedded_files,
            prover=_chunk_prover(options, source, started),
        )
        pending.append(next(stream))
        second = next(stream, None)
    except Exception as exc:  # noqa: BLE001 - no file is written yet
        message = f"the split into chunks failed: {_split_cause(exc)}"
        print(_warn_error("E-ENGINE-ERROR", message, input_name=label), file=sys.stderr)
        return EXIT_ENGINE_ERROR, None
    if second is None:
        # One chunk: it goes to -o itself. A chunk that is the source
        # unchanged and still over the cap (one page) is written as the
        # output bytes, so an encrypted output stays encrypted. A decrypted
        # source that fits the cap is written as its one chunk.
        chunk = pending.pop()
        if chunk.data is source and (not decrypted or chunk.over_cap):
            return _write_whole(
                args,
                output_bytes,
                n_pages,
                label,
                over_cap_reason="a single page cannot be split further",
                decrypted=source_decrypted,
            )
        rc, outcome = _write_whole(
            args,
            chunk.data,
            len(chunk.pages),
            label,
            over_cap_reason="the chunk cannot be split further" if chunk.over_cap else None,
            decrypted=decrypted or source_decrypted,
        )
        if outcome is None:
            return rc, None
        meta = [dataclasses.replace(chunk, data=b"")]
        _print_split_warnings(meta, label)
        outcome.warnings = (
            *outcome.warnings,
            *chunk_warnings(0, chunk.pages_kept_whole),
        )
        outcome.strips = _sum_strips(meta)
        return None, outcome
    pending.append(second)
    del second

    clash = _refuse_if_derived_is_input(args.input, _possible_chunk_paths(output, n_pages))
    if clash is not None:
        return clash, None

    decryption_warnings: tuple[str, ...] = ()
    with _finish_split_on_termination() as termination:
        try:
            writer = _ChunkWriter(
                output, label, staged=_chunk_pad(n_pages) > _CHUNK_PAD_MIN, termination=termination
            )
        except OSError as exc:
            return _output_write_failed(exc, output, label, what="the staging directory of"), None
        try:
            rc = writer.run(pending, stream, n_pages)
        finally:
            try:
                writer.cleanup()
            finally:
                # Cleanup itself can be interrupted after publication.
                if writer.published:
                    decryption_warnings = _decrypted_warning(
                        decrypted=decrypted or source_decrypted, label=label
                    )
                    _print_split_warnings(writer.meta[: writer.published], label)
    if rc is not None:
        return rc, None
    count = len(writer.files)
    # (chunk number, path): the number names a chunk without its file name,
    # which stderr shows only redacted.
    oversize = [(i, f.path) for i, f in enumerate(writer.files, start=1) if f.over_cap]
    warnings = chunk_warnings(len(oversize), sum(c.pages_kept_whole for c in writer.meta))
    if not args.quiet:
        print(
            f"{writer.prefix} wrote {count} chunks "
            f"({args.max_output_mb:.1f} MB cap); "
            f"sizes: {[f'{f.size / (1024 * 1024):.2f} MB' for f in writer.files]}",
            file=sys.stderr,
        )
        if oversize:
            print(
                _warn(
                    "W-CHUNKS-EXCEED-CAP",
                    f"{len(oversize)} chunk(s) exceed the cap, because a page or data "
                    "that every chunk needs is larger than the cap: chunk number(s) "
                    f"{[i for i, _ in oversize]}: {[redact_filename(p) for _, p in oversize]} "
                    f"(report warning {warnings[0]}).",
                    input_name=label,
                ),
                file=sys.stderr,
            )
    return None, _WriteOutcome(
        list(writer.files),
        split=True,
        warnings=(*warnings, *decryption_warnings),
        strips=_sum_strips(writer.meta),
    )


def _decrypted_warning(*, decrypted: bool, label: str | Path | None) -> tuple[str, ...]:
    """Warn on stderr when the PDF loses protection, even with --quiet."""
    if not decrypted:
        return ()
    _write_stderr(
        _warn(
            "W-OUTPUT-NOT-ENCRYPTED",
            "the input was encrypted. The output files have no password or permission restrictions "
            "(report warning output-not-encrypted).",
            input_name=label,
        )
    )
    return ("output-not-encrypted",)


def _sum_strips(meta: list[Chunk]) -> tuple[str, ...]:
    """Return the strip codes of the chunks, summed over the chunks, as ``<code>-<count>``."""
    totals: dict[str, int] = {}
    for chunk in meta:
        for entry in chunk.strips:
            code, _, count = entry.rpartition("-")
            totals[code] = totals.get(code, 0) + int(
                count
            )  # int-ok: digits of a strip code of ours
    return tuple(f"{code}-{n}" for code, n in sorted(totals.items()))


def _merge_strips(first: tuple[str, ...], second: tuple[str, ...]) -> tuple[str, ...]:
    """Return ``first`` with the counts of ``second`` added; new codes follow, in order.

    >>> _merge_strips(("acroform-1", "javascript-action-2"), ("acroform-6", "struct-tree-6"))
    ('acroform-7', 'javascript-action-2', 'struct-tree-6')
    """
    totals: dict[str, int] = {}
    for entry in (*first, *second):
        code, _, count = entry.rpartition("-")
        totals[code] = totals.get(code, 0) + int(count)  # int-ok: digits of a strip code of ours
    return tuple(f"{code}-{n}" for code, n in totals.items())


def _write_pdf_files(
    args: argparse.Namespace,
    options: CompressOptions,
    output_bytes: bytes,
    report: CompressReport,
    label: str | Path | None,
    *,
    started: float,
) -> tuple[int | None, _WriteOutcome | None]:
    """Write the PDF output to its file or files; return (exit code, None) or (None, outcome).

    The rule of --max-output-mb:

    - No cap, or an output at or below the cap: ``-o`` gets the output.
    - An explicit --preserve-signatures passthrough
      is never split: the output is the signed input byte for byte, and a
      chunk would lose the signature. Over the cap it is written whole, with
      W-SINGLE-CHUNK-OVERSIZE and the report warning chunks-over-cap-1.
    - Else the split writes the chunks (:func:`_write_chunks`).

    Every path looks for stale files of an earlier run first and reports
    them after the write (:func:`_report_stale_files`).
    """
    output: Path = args.output
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return _output_write_failed(exc, output, label), None
    check = _stale_check_before_write(output, args.input)
    n_pages = report.pages
    decrypted = "output-not-encrypted" in report.warnings
    if args.max_output_mb is None or len(output_bytes) <= _mb_to_bytes(args.max_output_mb):
        rc, outcome = _write_whole(args, output_bytes, n_pages, label, decrypted=decrypted)
    elif "passthrough-signed" in report.warnings:
        rc, outcome = _write_whole(
            args,
            output_bytes,
            n_pages,
            label,
            decrypted=decrypted,
            over_cap_reason=(
                "the CLI did not split it, because the output is the signed input "
                "byte for byte (--preserve-signatures) and a chunk would lose the signature"
            ),
        )
    else:
        rc, outcome = _write_chunks(
            args,
            options,
            output_bytes,
            label,
            started=started,
            source_decrypted=decrypted,
        )
    if outcome is None:
        return rc, None
    _report_stale_files(
        check, [f.path for f in outcome.files], wrote_split=outcome.split, label=label
    )
    return None, outcome


def _manifest_sha256(files: list[_ChunkFile]) -> str:
    """Return the SHA-256 of the ``sha256sum`` lines of ``files``, in order.

    For files ``doc_001.pdf`` and ``doc_002.pdf`` in the current directory,
    ``sha256sum doc_001.pdf doc_002.pdf | sha256sum`` gives the same value.
    """
    lines = "".join(f"{f.sha256}  {f.path.name}\n" for f in files)
    return hashlib.sha256(lines.encode("utf-8")).hexdigest()


def _report_for_files(report: CompressReport, outcome: _WriteOutcome) -> CompressReport:
    """Return ``report`` with what the write added: warnings, strips, and the written bytes.

    ``output_bytes`` is the sum of the bytes of the written files and
    ``ratio`` the input bytes over it. ``output_sha256`` is the SHA-256 of
    the one written file; for more than one file it is the SHA-256 of their
    ``sha256sum`` lines (:func:`_manifest_sha256`). The per-file values are
    in the ``output_files`` key of the JSON report (:func:`_format_report`).
    """
    total = sum(f.size for f in outcome.files)
    sha = outcome.files[0].sha256 if len(outcome.files) == 1 else _manifest_sha256(outcome.files)
    warnings = report.warnings
    for code in outcome.warnings:
        if code not in warnings:
            warnings = (*warnings, code)
    if report.signature_state == "passthrough-preserved" and sha != report.output_sha256:
        # A size gate kept the signed input, then an explicitly permitted
        # split rewrote it. A --preserve-signatures output never gets here.
        certified = "certified-signature-preserved" in warnings
        warnings = tuple(w for w in warnings if w != "certified-signature-preserved")
        report = dataclasses.replace(
            report,
            signature_invalidated=True,
            signature_state="certified-invalidated-allowed" if certified else "invalidated-allowed",
        )
    return dataclasses.replace(
        report,
        warnings=warnings,
        strips=_merge_strips(report.strips, outcome.strips),
        output_bytes=total,
        output_sha256=sha,
        ratio=report.input_bytes / max(1, total),
    )


def _format_report(report: CompressReport, fmt: str, files: list[_ChunkFile] | None = None) -> str:
    """Return the report line of ``fmt`` (``none``, ``text``, ``json``, ``jsonl``).

    ``files``: the files that the run wrote. The JSON report then has one
    more key than the CompressReport fields, ``output_files``: one entry
    per file, in order, with its bytes, its SHA-256 and the 1-based pages of
    the output document in it. The entries hold no file name (THREAT_MODEL
    section 5); the sidecar has the names.
    """
    if fmt == "none":
        return ""
    if fmt in {"json", "jsonl"}:
        payload = asdict(report)
        if files is not None:
            payload["output_files"] = [
                {"bytes": f.size, "sha256": f.sha256, "pages": list(f.pages)} for f in files
            ]
        # Enums / VerifierResult need flattening; asdict handles frozen dataclasses.
        return json.dumps(payload, default=str)
    # Plain text
    pct = (report.output_bytes / max(1, report.input_bytes)) * 100
    v_status = report.verifier.status
    suffix = f" verifier={v_status}"
    if report.warnings:
        suffix += f" warnings={len(report.warnings)}"
    if files is not None and len(files) > 1:
        suffix += f" files={len(files)}"
    return (
        f"ok  {report.input_bytes:,} -> {report.output_bytes:,} bytes "
        f"({pct:.1f}%, ratio {report.ratio:.2f}x, {report.pages} pages, "
        f"{report.wall_time_ms} ms){suffix}"
    )


def _image_export_failed(
    exc: Exception,
    label: str | Path | None,
    *,
    written: list[Path],
    total: int,
) -> int:
    """Report a failed image export; return its exit code.

    The error goes through :func:`_engine_error_exit` (a ``CompressError``)
    or gives ``E-ENGINE-ERROR`` (a ``RuntimeError`` of a page, with the page
    number). When pages were written before the failure,
    ``W-IMAGE-EXPORT-PARTIAL-FAILURE`` gives the count and the CLI lists them.
    """
    if written:
        print(
            _warn_error(
                "W-IMAGE-EXPORT-PARTIAL-FAILURE",
                f"image export failed after writing {len(written)}/{total} pages",
                input_name=label,
            ),
            file=sys.stderr,
        )
    if isinstance(exc, CompressError):
        rc = _engine_error_exit(exc, label)
    else:
        print(_warn_error("E-ENGINE-ERROR", str(exc), input_name=label), file=sys.stderr)
        rc = EXIT_ENGINE_ERROR
    if written:
        print(
            f"{_line_prefix(label)} wrote these before failure: "
            f"{[redact_filename(p) for p in written]}",
            file=sys.stderr,
        )
    return rc


def _page_progress(label: str, total: int) -> tqdm:
    """Initialize the timer before the first interruptible progress write."""
    from tqdm import tqdm

    # By default tqdm writes before it starts its timer. If Ctrl+C stops
    # that write, close() raises a second exception during cleanup.
    bar = tqdm(
        total=total,
        desc=label,
        unit="pg",
        file=sys.stderr,
        dynamic_ncols=True,
        delay=float("inf"),
    )
    bar.delay = 0
    with bar.get_lock():
        bar.refresh(nolock=True)
    return bar


def _run_image_export(
    args: argparse.Namespace,
    input_bytes: bytes,
    only_pages: set[int] | None,
    image_format: str,
    options: CompressOptions,
) -> int:
    """Image-export path: skip the MRC/compress pipeline, render each
    requested page as JPEG/PNG/WebP. Invoked from main() when the user picks
    an image format via --output-format or an image extension on -o.

    ``options`` is the one CompressOptions that main() built; it carries the
    password, which the CLI reads only once (HANKPDF_PASSWORD is gone from
    the environment after that read), and the limits of the page jobs
    (--max-worker-memory-mb, --per-page-timeout-seconds,
    --total-timeout-seconds): each page renders in a worker process
    (:func:`hankpdf.engine.image_export.iter_pages_as_images`).
    """
    _label = _input_label(args.input)
    _prefix = _line_prefix(_label)
    password = options.password

    # --max-output-mb is a PDF-only concept (it splits a merged PDF into
    # size-bounded sibling files). In image-export mode each page is
    # already its own file, so the flag has no semantics here. Warn
    # loudly rather than silently ignore.
    if args.max_output_mb is not None and not args.quiet:
        print(
            _warn(
                "W-MAX-OUTPUT-MB-IMAGE-MODE",
                "--max-output-mb applies only to PDF output; ignored in image-export mode",
                input_name=_label,
            ),
            file=sys.stderr,
        )

    # Triage, then the same safety gates as compress(): encrypted, signed,
    # certified and oversize inputs are refused whatever the output format,
    # and each typed error has the exit code of the PDF path.
    try:
        tri = triage(input_bytes, password=password)
        _decision = _enforce_input_policy(tri, options, input_bytes)
    except CompressError as e:
        return _engine_error_exit(e, _label)

    # Image-export can't honor --preserve-signatures: passthrough means
    # "return input bytes verbatim", but the user asked for JPEG/PNG/WebP
    # output — there's no equivalent. Refuse with a clear hint.
    if _decision is PolicyDecision.PASSTHROUGH_PRESERVE_SIGNATURE:
        print(
            _refuse(
                "E-INPUT-SIGNED",
                "image export does not support --preserve-signatures; "
                "drop --output-format to use the MRC pipeline (which can "
                "passthrough), or pass --allow-signed-invalidation",
                input_name=_label,
            ),
            file=sys.stderr,
        )
        return EXIT_SIGNED

    if only_pages is not None:
        out_of_range = [p for p in only_pages if p < 1 or p > tri.pages]
        if out_of_range:
            return _usage_error(
                f"--pages requested {format_page_list_short(out_of_range)} "
                f"but input has {tri.pages} pages",
                _label,
            )
        page_indices = sorted(p - 1 for p in only_pages)
    else:
        page_indices = list(range(tri.pages))

    if not page_indices:
        return _usage_error(
            "--pages parsed to an empty set (no pages selected); "
            "provide at least one 1-indexed page number",
            _label,
        )

    # Stdout (-o -) only supports a single image. Check up front so we
    # don't spin up rasterize just to reject after the fact.
    n = len(page_indices)
    if str(args.output) == "-" and n != 1:
        return _usage_error(
            f"-o - (stdout) supports exactly one image; "
            f"got {n} (use --pages to select a single page)",
            _label,
        )

    if str(args.output) != "-":
        try:
            args.output.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return _output_write_failed(exc, args.output, _label, what="the output directory of")

    out_ext = {"jpeg": ".jpg", "png": ".png", "webp": ".webp"}[image_format]
    # Map each valid image ext to its canonical image_format to detect
    # mismatches (e.g. -o out.jpeg --output-format png must NOT write
    # PNG bytes to a .jpeg file).
    ext_to_format = {
        "jpg": "jpeg",
        "jpeg": "jpeg",
        "png": "png",
        "webp": "webp",
    }
    base = args.output.stem
    parent = args.output.parent
    # Keep the user's image extension only if it matches the resolved
    # format; else replace it with the canonical one for image_format.
    requested_ext = args.output.suffix.lower()
    ext_matches_format = ext_to_format.get(requested_ext.lstrip(".")) == image_format
    final_ext = requested_ext if ext_matches_format else out_ext

    # Scale pad width so 1200-page exports don't mix 3- and 4-digit
    # filenames (which sort-lex wrong: out_100 < out_99). The width
    # tracks both count AND the largest page number we might print,
    # since --pages can select a sparse range.
    largest_num = max(page_indices) + 1 if page_indices else 1
    pad_w = max(3, len(str(n)), len(str(largest_num)))
    # The file of one page: -o itself, or -o with the extension of the format.
    single_target = args.output if ext_matches_format else parent / f"{base}{final_ext}"

    # Every file name is known now, before the rasterize: refuse a run whose
    # derived name is the input file (security review E12).
    if str(args.output) != "-":
        if n == 1 and ext_matches_format:
            clash = _refuse_if_derived_is_input(args.input, [], explicit=args.output)
        elif n == 1:
            clash = _refuse_if_derived_is_input(args.input, [single_target])
        else:
            clash = _refuse_if_derived_is_input(
                args.input,
                [parent / f"{base}_{i + 1:0{pad_w}d}{final_ext}" for i in page_indices],
            )
        if clash is not None:
            return clash

    # Files of an earlier export that this run can leave stale: the page
    # files of the name pattern, and the one-page file.
    stale_check = (
        _stale_check_before_write(single_target, args.input) if str(args.output) != "-" else None
    )

    # Progress: tqdm bar ticks on each encoded page, so a 400-page PNG
    # export shows real progress (was silent while ~8 GB buffered in
    # memory pre-Task-8). --quiet suppresses it.
    _bar = None if args.quiet else _page_progress(image_format, n)

    def _progress(phase: str, _current: int, _total: int) -> None:
        if _bar is not None and phase == "page_done":
            _bar.update(1)

    written_paths: list[Path] = []
    total_bytes = 0
    try:
        pages_iter = iter_pages_as_images(
            input_bytes,
            page_indices=page_indices,
            image_format=image_format,  # type: ignore[arg-type]
            dpi=args.image_dpi,
            jpeg_quality=args.jpeg_quality,
            png_compress_level=args.png_compress_level,
            webp_quality=args.webp_quality,
            webp_lossless=args.webp_lossless,
            progress_callback=_progress,
            password=password,
            options=options,
        )
        try:
            for page_idx, blob in zip(page_indices, pages_iter, strict=True):
                if str(args.output) == "-":
                    stdout_exc = _write_stdout(blob)
                    if stdout_exc is not None:
                        return _output_write_failed(stdout_exc, None, _label, what="the image")
                    return EXIT_OK
                target = (
                    single_target
                    if n == 1
                    else parent / f"{base}_{page_idx + 1:0{pad_w}d}{final_ext}"
                )
                try:
                    _atomic_write_bytes(target, blob)
                except OSError as exc:
                    rc = _output_write_failed(exc, target, _label, done=len(written_paths), total=n)
                    if written_paths:
                        print(
                            f"{_prefix} wrote these before failure: "
                            f"{[redact_filename(p) for p in written_paths]}",
                            file=sys.stderr,
                        )
                    return rc
                written_paths.append(target)
                total_bytes += len(blob)
                if not args.quiet:
                    if n == 1:
                        line = (
                            f"{_prefix} wrote {redact_filename(target)} ({len(blob):,} bytes, "
                            f"{image_format} @ {args.image_dpi} DPI)"
                        )
                    else:
                        line = (
                            f"{_prefix} wrote {redact_filename(target)} "
                            f"({len(blob):,} bytes, page {page_idx + 1})"
                        )
                    if _bar is not None:
                        _bar.write(line, file=sys.stderr)
                    else:
                        print(line, file=sys.stderr)
        except (CompressError, RuntimeError) as exc:
            if _bar is not None:
                _bar.close()
                _bar = None
            return _image_export_failed(exc, _label, written=written_paths, total=n)
    finally:
        if _bar is not None:
            _bar.close()
    if stale_check is not None:
        _report_stale_files(stale_check, written_paths, wrote_split=n > 1, label=_label)
    if not args.quiet and n > 1:
        print(
            f"{_prefix} exported {n} {image_format} pages "
            f"({total_bytes:,} total bytes, {args.image_dpi} DPI)",
            file=sys.stderr,
        )
    return EXIT_OK


def _internal_error(exc: Exception) -> int:
    """Print the one line of an exception that no handler of the CLI expected; return 30.

    The line gives the class of the exception and the place in hankpdf
    where it came from (``hankpdf/engine/canonical.py:28``). It does not
    give the message: the message of a foreign exception can hold a path
    or text of the document. SPEC section 2.2: no input gives exit 1.
    """
    where = ""
    frames = traceback.extract_tb(exc.__traceback__)
    ours = [f for f in frames if "/hankpdf/" in f.filename.replace("\\", "/")]
    if ours:
        inner = ours[-1]
        module = inner.filename.replace("\\", "/").rsplit("/hankpdf/", 1)[1]
        where = f" at hankpdf/{module}:{inner.lineno}"
    print(
        _warn_error(
            "E-ENGINE-ERROR",
            f"internal error: {type(exc).__name__}{where}. The message is not shown, "
            "because it can hold a path or text of the document",
        ),
        file=sys.stderr,
    )
    return EXIT_ENGINE_ERROR


def console() -> int:
    """Report an interruption at the terminal after the engine cleans up."""
    try:
        return main()
    except KeyboardInterrupt:
        _write_stderr(_warn_error("E-INTERRUPTED", "Operation interrupted."))
        return EXIT_INTERRUPTED


def main(argv: list[str] | None = None) -> int:
    """Run the CLI and return its exit code (SPEC section 2.2).

    No exception leaves this function, except the ``SystemExit`` of
    argparse (``--help``, and exit 40 for a refused argument) and
    ``KeyboardInterrupt``. An exception that no handler expected gives one
    ``[E-ENGINE-ERROR]`` line (:func:`_internal_error`) and exit 30.
    """
    started_at = datetime.datetime.now(datetime.UTC)
    try:
        return _main(sys.argv[1:] if argv is None else list(argv), started_at)
    except Exception as exc:  # noqa: BLE001 - the last handler: no exception leaves main()
        return _internal_error(exc)


def _main(argv: list[str], started_at: datetime.datetime) -> int:
    args = _parser().parse_args(argv)
    # First, before any child process starts (--doctor probes, the env
    # check, the encoders): take the password out of the environment.
    env_password = _take_env_password()

    # Validate user-supplied --correlation-id at the CLI boundary BEFORE
    # the env-check below, so a bad format short-circuits to EXIT_USAGE
    # (40) instead of being masked by an exit-17 env failure.
    if args.correlation_id is not None:
        from hankpdf import _validate_correlation_id

        try:
            _validate_correlation_id(args.correlation_id)
        except ValueError:
            # The text of the error holds the value: not printed.
            return _usage_error(
                "--correlation-id is not valid (the value is not shown): it must "
                "match [A-Za-z0-9._:-]{1,64}"
            )

    # Generate a correlation id for this invocation and register it with
    # the audit module so every warning_codes stderr line gets stamped.
    # Wave 5 / C2: on-call can grep a batch log for `corr=<id>` and tie
    # the log slice back to the structured CompressReport whose
    # `correlation_id` matches.
    import uuid as _uuid

    from hankpdf.audit import set_correlation_id

    _run_correlation_id = (
        args.correlation_id if args.correlation_id is not None else _uuid.uuid4().hex
    )
    set_correlation_id(_run_correlation_id)

    if args.version:
        # version_line() embeds git_sha + build_date + image digest when
        # running from a Docker image that wrote /etc/hankpdf/build-info.json
        # at build time (B3). Dev installs just print version + python.
        from hankpdf._version import version_line

        stdout_exc = _write_stdout(version_line() + "\n")
        if stdout_exc is not None:
            return _output_write_failed(stdout_exc, None, None, what="the version")
        return EXIT_OK

    if args.doctor:
        environment = get_environment_report(probe_mozjpeg=True)
        stdout_exc = _write_stdout(_doctor_report(environment) + "\n")
        if stdout_exc is not None:
            return _output_write_failed(stdout_exc, None, None, what="the environment report")
        if any(_is_blocking_failure(f) for f in environment.failures):
            return EXIT_DOCTOR_FAILED
        return EXIT_OK

    if args.input is None or args.output is None:
        return _usage_error("INPUT and -o/--output are required (or pass --doctor)")

    # A flag that asks for an output this build cannot make (--legal-mode,
    # --target-pdfa) is a usage error: one line, exit 40, no traceback. The
    # check comes before the env check and the input read, and it uses the
    # same table as compress() (hankpdf._raise_if_not_built).
    from hankpdf import _raise_if_not_built

    try:
        _raise_if_not_built(
            CompressOptions(
                legal_codec_profile="ccitt-g4" if args.legal_mode else None,
                target_pdf_a=args.target_pdfa,
            )
        )
    except NotImplementedError as e:
        return _usage_error(str(e))

    # Env check (skippable via HANKPDF_SKIP_ENV_CHECK=1 envvar). Runs AFTER
    # --doctor and AFTER usage validation so:
    #   * users on broken systems can still get a diagnostic via --doctor
    #   * `hankpdf` with no args returns EXIT_USAGE (40) regardless of
    #     whether the host has tesseract/qpdf installed (test contract)
    # The check is cached process-wide; cost is one round of subprocess
    # --version probes on the first call.
    from hankpdf._environment import assert_environment_ready

    try:
        # jpeg_encoder="pillow" never looks for cjpeg, so the check does not either.
        assert_environment_ready(probe_mozjpeg=args.jpeg_encoder == "auto")
    except HankEnvironmentError as e:
        # Multi-line install hint follows the bracketed tag for grep-ability.
        print(
            _refuse("E-ENV-MISSING", "native dependency check failed", input_name=None),
            file=sys.stderr,
        )
        print(str(e), file=sys.stderr)
        return EXIT_ENV_MISSING

    # Read input: one bounded read for every input (stdin, a file, a FIFO).
    limit_bytes = _mb_to_bytes(args.max_input_mb)
    input_bytes: bytes | None
    if str(args.input) == "-":
        input_bytes = _read_stdin_capped(limit_bytes)
        if len(input_bytes) > limit_bytes:
            print(
                _refuse(
                    "E-INPUT-OVERSIZE",
                    f"stdin input exceeds --max-input-mb={args.max_input_mb} "
                    f"({limit_bytes:,} bytes); the CLI stopped reading at "
                    f"{limit_bytes + 1:,} bytes",
                    input_name=None,
                ),
                file=sys.stderr,
            )
            return EXIT_OVERSIZE
    else:
        try:
            input_bytes, over_size = _read_file_capped(args.input, limit_bytes)
        except OSError as exc:
            return _input_read_failed(exc, args.input)
        if input_bytes is None:
            if over_size is not None and over_size >= 0:
                reason = (
                    f"input is {over_size / (1024 * 1024):.1f} MB, exceeds "
                    f"--max-input-mb={args.max_input_mb} (default tightened from "
                    "2000.0; pass --max-input-mb 2000 to restore the previous behavior)"
                )
            else:
                reason = (
                    f"input exceeds --max-input-mb={args.max_input_mb} "
                    f"({limit_bytes:,} bytes); it is not a regular file, and the CLI "
                    f"stopped reading at {limit_bytes + 1:,} bytes"
                )
            print(
                _refuse("E-INPUT-OVERSIZE", reason, input_name=_input_label(args.input)),
                file=sys.stderr,
            )
            return EXIT_OVERSIZE

    # Resolve the log-label once so every stderr line this run emits
    # carries the same redacted filename prefix (per THREAT_MODEL.md §5).
    # stdin returns None → plain "[hankpdf]" prefix; no empty hash.
    _label = _input_label(args.input)
    _prefix = _line_prefix(_label)

    try:
        options = _build_options(args, env_password)
    except (OSError, UnicodeDecodeError) as exc:
        cause = _os_error_cause(exc) if isinstance(exc, OSError) else "not UTF-8 text"
        return _usage_error(
            f"cannot read the password file {redact_filename(args.password_file)}: {cause}"
        )
    del env_password  # the value now lives only in options.password

    only_pages: set[int] | None = None
    if args.pages is not None:
        try:
            only_pages = _parse_pages_spec(args.pages)
        except ValueError:
            # The text of the error holds the value: not printed.
            return _usage_error(
                "--pages is not valid (the value is not shown): give 1-indexed page "
                "numbers and ranges lo-hi with lo <= hi, separated by commas, for "
                f"example 1,3-5,10; at most {_MAX_PAGES_RANGE:,} pages",
                _label,
            )
        # Empty spec (e.g., --pages "" from env-var expansion) must be
        # treated as a usage error regardless of output format. Without
        # this shared guard, the PDF path used to fall through to
        # compress() → CompressError → EXIT_ENGINE_ERROR=30, while the
        # image-export path returned EXIT_USAGE=40. Unify.
        if not only_pages:
            return _usage_error(
                "--pages parsed to an empty set (no pages selected); provide at "
                "least one 1-indexed page number",
                _label,
            )

    # Resolve output format. --output-format wins; otherwise infer from
    # the output file extension; default to pdf.
    if args.output_format is not None:
        resolved_format = args.output_format
    else:
        ext = args.output.suffix.lower().lstrip(".") if args.output else ""
        resolved_format = {
            "jpg": "jpeg",
            "jpeg": "jpeg",
            "png": "png",
            "webp": "webp",
        }.get(ext, "pdf")

    # Warn if an explicit --output-format overrides the -o extension.
    # Users expect -o out.pdf to produce a PDF; if they also pass
    # --output-format jpeg we silently wrote out.jpg with no explanation
    # for the rename. Surface the override. DCR Wave 1.
    if args.output_format is not None and args.output is not None:
        o_ext = args.output.suffix.lower().lstrip(".")
        implicit_format = {
            "jpg": "jpeg",
            "jpeg": "jpeg",
            "png": "png",
            "webp": "webp",
            "pdf": "pdf",
        }.get(o_ext)
        if implicit_format is not None and implicit_format != resolved_format and not args.quiet:
            print(
                _warn(
                    "W-OUTPUT-FORMAT-EXTENSION-OVERRIDE",
                    f"--output-format {resolved_format} overrides the "
                    f".{o_ext} extension; output will be written as "
                    f"{resolved_format} regardless of the filename suffix",
                    input_name=_label,
                ),
                file=sys.stderr,
            )

    # Image-export mode bypasses the MRC pipeline entirely.
    if resolved_format in {"jpeg", "png", "webp"}:
        return _run_image_export(args, input_bytes, only_pages, resolved_format, options)

    # The sidecar name and the .partial sibling of -o are known now, before
    # compress() spends any time: refuse a run that would write over the
    # input through one of them (security review E12). The chunk names
    # depend on the chunk count and are checked after the split, before the
    # first write.
    if str(args.output) != "-":
        clash = _refuse_if_derived_is_input(
            args.input, [_sidecar_path(args.output)], explicit=args.output
        )
        if clash is not None:
            return clash

    # Progress: tqdm bar for the per-page phase + plain stderr lines for
    # the triage/merge/verify milestones. All output goes to stderr so that
    # --report json on stdout stays clean for piping. --quiet suppresses both.
    from hankpdf import ProgressEvent

    _bar: tqdm | None = None

    def _progress(event: ProgressEvent) -> None:
        nonlocal _bar
        if args.quiet:
            return
        if event.phase == "triage_complete":
            print(f"{_prefix} {event.message}", file=sys.stderr, flush=True)
            # Create the per-page bar up front with total page count.
            _bar = _page_progress("pages", event.total)
        elif event.phase == "page_start" and _bar is not None:
            _bar.set_postfix_str(f"rasterizing p{event.current}")
        elif event.phase == "page_done" and _bar is not None:
            # Tri-state: True=pass, False=fail, None=verifier didn't run
            # (skip_verify). Surface each distinctly — don't collapse
            # None into "FAIL" since nothing was actually verified.
            if event.verifier_passed is True:
                tag = "pass"
            elif event.verifier_passed is False:
                tag = "FAIL"
            else:
                tag = "skip"
            ratio_str = f"{event.ratio:.2f}x" if event.ratio else "?x"
            byte_str = (
                f"{event.input_bytes // 1024}→{event.output_bytes // 1024}KB"
                if event.input_bytes and event.output_bytes
                else ""
            )
            _bar.set_postfix_str(f"{event.strategy} {byte_str} {ratio_str} {tag}")
            _bar.update(1)
            # On failure, tqdm.write a permanent line above the bar so the
            # user can see *which* page failed without losing the bar.
            if event.verifier_passed is False:
                _bar.write(
                    f"  ⚠ page {event.current}/{event.total} "
                    f"({event.strategy}, {byte_str} {ratio_str}): verifier FAIL",
                    file=sys.stderr,
                )
        elif event.phase == "merge_start":
            if _bar is not None:
                _bar.close()
                _bar = None
            print(f"{_prefix} {event.message}", file=sys.stderr, flush=True)
        elif event.phase in {"merge_complete", "triage"}:
            print(f"{_prefix} {event.message}", file=sys.stderr, flush=True)

    # The start of the run: the proofs of the chunk phase end at this time
    # plus --total-timeout-seconds (_chunk_prover).
    _run_started = time.monotonic()
    try:
        try:
            output_bytes, report = compress(
                input_bytes,
                options=options,
                progress_callback=_progress,
                only_pages=only_pages,
                correlation_id=_run_correlation_id,
            )
        except CompressError as e:
            # Close the page bar first, so the error is a line of its own.
            if _bar is not None:
                _bar.close()
                _bar = None
            return _engine_error_exit(e, _label)
        except OptionConflictError as e:
            # An option conflict that compress() finds only after the
            # triage (a page selection on a signed document whose signature
            # the options keep): a usage error, like the other conflicts.
            # Any other ValueError from the engine is a fault: the last
            # handler of main() reports it.
            if _bar is not None:
                _bar.close()
                _bar = None
            return _usage_error(str(e), _label)
    finally:
        if _bar is not None:
            _bar.close()

    # Write output — possibly as multiple chunked files if --max-output-mb set.
    written_files: list[_ChunkFile] | None = None
    if str(args.output) == "-":
        # Stdout: can't split; always write the merged bytes.
        if args.max_output_mb is not None and len(output_bytes) > _mb_to_bytes(args.max_output_mb):
            print(
                _warn(
                    "W-MAX-OUTPUT-MB-STDOUT",
                    "--max-output-mb is ignored when -o - (stdout); wrote merged output",
                    input_name=_label,
                ),
                file=sys.stderr,
            )
        # A pipe can expose part of the PDF even if the write fails.
        _decrypted_warning(decrypted="output-not-encrypted" in report.warnings, label=_label)
        stdout_exc = _write_stdout(output_bytes)
        if stdout_exc is not None:
            return _output_write_failed(stdout_exc, None, _label, what="the output")
    else:
        # The input is not needed any more: the chunk phase holds only the
        # merged output and one chunk at a time.
        del input_bytes
        rc_write, outcome = _write_pdf_files(
            args, options, output_bytes, report, _label, started=_run_started
        )
        if outcome is None:
            return rc_write if rc_write is not None else EXIT_ENGINE_ERROR
        del output_bytes
        report = _report_for_files(report, outcome)
        written_files = outcome.files

        # Correlation sidecar (Wave 5 / C3). Emits {output_stem}_correlation.json
        # alongside the output whenever output is a file. Maps the run's
        # correlation_id to the input SHA-256 so an on-call can:
        #   1. grep the batch log for `corr=<id>` to find the stderr slice
        #   2. open {output}_correlation.json to get the input_sha256
        #   3. cross-reference with the user's separate input-sha mapping
        #      to identify the original filename (filenames stay redacted
        #      per THREAT_MODEL.md §5).
        # See docs/TROUBLESHOOTING.md for the full recovery playbook.
        _write_correlation_sidecar(
            args.output,
            report,
            _run_correlation_id,
            started_at=started_at,
            written=[f.path for f in outcome.files],
            split=outcome.split,
        )

    # Verifier-status banner. Default skip_verify=True is a UX trap:
    # users see a clean text report and assume the output was content-
    # checked against the input. Surface verifier.status explicitly on
    # stderr when it's not a clean pass. --quiet suppresses the skip
    # banner along with the rest of the progress chrome; it does not
    # suppress W-VERIFIER-FAILED, the only sign that the verifier refused
    # the output that --accept-drift kept.
    v_status = report.verifier.status
    if v_status == "skipped" and not args.quiet:
        print(
            _warn(
                "W-VERIFIER-SKIPPED",
                "content-preservation verifier was SKIPPED (default). "
                "Output was NOT content-checked against input. "
                "Use --verify to enable.",
                input_name=_label,
            ),
            file=sys.stderr,
        )
    elif v_status == "fail":
        print(
            _warn(
                "W-VERIFIER-FAILED",
                "content-preservation verifier FAILED on "
                f"{len(report.verifier.failing_pages)} page(s); --accept-drift kept the output",
                input_name=_label,
            ),
            file=sys.stderr,
        )

    if not args.quiet and args.report != "none":
        line = _format_report(report, args.report, written_files)
        if line:
            # JSON reports go to stdout only when output was a file; when
            # output is stdout, report goes to stderr to avoid mixing.
            if str(args.output) == "-":
                print(line, file=sys.stderr)
            else:
                stdout_exc = _write_stdout(line + "\n")
                if stdout_exc is not None:
                    # The output files are complete; the report the caller
                    # asked for did not arrive, so the run is not "ok".
                    return _output_write_failed(stdout_exc, None, _label, what="the report")

    if report.status == "passed_through" and args.use_report_exit_code:
        return EXIT_NOOP_PASSTHROUGH
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(console())
