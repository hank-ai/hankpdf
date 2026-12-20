"""Render PDF pages to JPEG, PNG, or WebP images.

A separate output mode from the MRC compress pipeline - skips mask /
classify / compose / verify entirely and just rasterizes each requested
page, then encodes via Pillow.

Each page renders in a worker process, as a page job of ``compress()``
does (SPEC section 9.6, THREAT_MODEL section 1): the calling process cuts
a one-page slice with pikepdf, and the job renders and encodes it under
the worker memory cap, the RSS watchdog and a timeout, and returns the
encoded bytes. pdfium never opens the input in the calling process.

Formats:
  - ``jpeg`` (lossy, ``jpeg_quality`` 0-100) via libjpeg-turbo
  - ``png``  (lossless, ``png_compress_level`` 0-9) via libpng + zlib
  - ``webp`` (lossy or lossless, ``webp_quality`` 0-100) via libwebp

All three codecs are permissively licensed (see THIRD_PARTY_LICENSES.md):
libjpeg-turbo (IJG/BSD), libpng + zlib (BSD/zlib), libwebp (BSD-3-Clause).
Pillow itself is MIT-CMU.
"""

from __future__ import annotations

import io
import time
import typing
from collections.abc import Callable, Generator, Iterator
from typing import Final, Literal

import pikepdf
import PIL.Image

from hankpdf._limits import (
    MAX_BOMB_PIXELS as _MAX_BOMB_PIXELS,  # noqa: F401  — re-exported for tests/unit/test_pillow_hardening.py
)
from hankpdf._pillow_hardening import ensure_capped
from hankpdf.engine._render_safety import check_render_size
from hankpdf.engine.page_size import pdfium_page_size, xmp_free_view
from hankpdf.engine.page_slice import PageSlicer
from hankpdf.engine.rasterize import rasterize_page
from hankpdf.exceptions import (
    CompressError,
    DecompressionBombError,
    MemoryCapExceededError,
    PerPageTimeoutError,
    TotalTimeoutError,
)
from hankpdf.sandbox.job import run_capped_job
from hankpdf.types import CompressOptions

ensure_capped()

ImageFormat = Literal["jpeg", "png", "webp"]

_JPEG_SUBSAMPLING_444 = 0  # match compose.py default (no chroma subsampling)

_SUPPORTED_FORMATS: tuple[str, ...] = ("jpeg", "png", "webp")

# PNG zlib level 9 activates Pillow's extra-optimize pass (huffman tuning etc.)
# at the cost of CPU. 6 is the default; any other level skips the pass.
_PNG_OPTIMIZE_LEVEL = 9

# libwebp method: 0=fastest/largest, 6=slowest/smallest. 4 is Pillow's default
# and a reasonable speed/size balance.
_WEBP_METHOD_DEFAULT = 4

_POINTS_PER_INCH: Final = 72.0

# The memory model of one export job (the guard of _check_export_need):
# a base for the worker and the codecs, plus bytes per raster pixel for each
# encoder. Measured 2026-11-12 on an Apple M-series Mac, one fresh process
# per case, ru_maxrss after the job less ru_maxrss after a 72 pt warm-up job,
# for pages of 16, 36 and 64 Mpx at 150 DPI, blank and full of noise
# (/tmp/m14u/measure_export.py of the fix wave): the largest growth per
# pixel was 16.3 for JPEG, 15.9 for PNG, 28.9 for lossy WebP and 38.3 for
# lossless WebP (16 and 36 Mpx only). Each factor is that maximum rounded
# up with at least 9% to spare. The base is the 200 MiB of the page-job
# model (SPEC section 9.3): the measured base was 50 to 84 MiB without the
# worker preload.
_EXPORT_NEED_BASE_BYTES: Final = 200 * 1024**2
_EXPORT_NEED_BYTES_PER_PIXEL: Final[dict[str, int]] = {
    "jpeg": 20,
    "png": 20,
    "webp": 32,
    "webp-lossless": 42,
}

# Decompression-bomb cap: refuse rasters larger than ~2 GB RGB. At 3 bytes
# per pixel this is the maximum unsigned 32-bit allocation we allow.
# SINGLE source of truth is hankpdf._limits.MAX_BOMB_PIXELS, shared
# with PIL.Image.MAX_IMAGE_PIXELS (installed by _pillow_hardening).
# _MAX_BOMB_PIXELS is a local alias for backward-compat with existing
# call sites inside this module.

# Library-level DPI cap. The CLI enforces this via _positive_dpi argparse
# type, but library callers (programmatic use) were previously unbounded —
# dpi=99999 on a letter page is a 600k-pixel-wide raster. Keep in sync with
# cli.main._MAX_IMAGE_DPI (which is imported from here).
_MAX_IMAGE_DPI_LIB = 1200


def iter_pages_as_images(
    pdf_bytes: bytes,
    page_indices: list[int],
    *,
    image_format: ImageFormat,
    dpi: int = 150,
    jpeg_quality: int = 75,
    jpeg_subsampling: int = _JPEG_SUBSAMPLING_444,
    png_compress_level: int = 6,
    webp_quality: int = 80,
    webp_lossless: bool = False,
    webp_method: int = _WEBP_METHOD_DEFAULT,
    progress_callback: Callable[[str, int, int], None] | None = None,
    _force_rasterize_error_for_test: bool = False,
    _simulate_huge_page_for_test: bool = False,
    password: str | None = None,
    options: CompressOptions | None = None,
) -> Iterator[bytes]:
    """Streaming counterpart to :func:`render_pages_as_images`.

    Yields one encoded image per requested page, never buffers more
    than one in memory. Callers can write-as-they-go to avoid OOM on
    huge batches (300 DPI x 400 pages ~= 8 GB if buffered).

    Parameters are identical to :func:`render_pages_as_images`.
    ``options`` gives the limits of the page jobs: ``max_worker_memory_mb``
    (the cap of each job, as for a page job of ``compress()``),
    ``per_page_timeout_seconds`` and ``total_timeout_seconds``. None means
    the defaults of :class:`CompressOptions`. The password is
    ``password``, not ``options.password``.

    Raises
    ------
    ValueError
        If ``image_format`` is not recognized or ``dpi`` exceeds the
        library cap ``_MAX_IMAGE_DPI_LIB``. Raised at call time (before
        the generator is returned), so callers that pass bad values see
        the error immediately, not only once they iterate.
    DecompressionBombError
        If a page's pixel budget would exceed the bomb cap. Raised
        BEFORE pdfium allocates, so huge pages never touch RAM.
    MemoryCapExceededError
        If the memory model of the page raster is above the memory cap
        (raised before a worker starts), or the job passed its cap.
    PerPageTimeoutError, TotalTimeoutError
        If a page job or the export ran out of time; the worker is stopped.
    hankpdf.sandbox.job.WorkerUnavailableError
        If no worker process can start on this host. The page did not
        render: there is no fallback to the calling process.
    RuntimeError
        Wraps any rasterize/encode failure with
        ``"page {N+1}/{total}"`` context. The underlying exception is
        chained via ``__cause__``.
    """
    if image_format not in _SUPPORTED_FORMATS:
        msg = f"image_format must be one of {_SUPPORTED_FORMATS}; got {image_format!r}"
        raise ValueError(msg)
    if dpi < 1:
        msg = f"dpi must be >= 1 (got {dpi})"
        raise ValueError(msg)
    if dpi > _MAX_IMAGE_DPI_LIB:
        msg = (
            f"dpi {dpi} exceeds the library cap of {_MAX_IMAGE_DPI_LIB}. "
            "Higher values can exceed addressable memory on realistic "
            "page sizes."
        )
        raise ValueError(msg)

    return _iter_pages_impl(
        pdf_bytes,
        page_indices,
        image_format=image_format,
        dpi=dpi,
        jpeg_quality=jpeg_quality,
        jpeg_subsampling=jpeg_subsampling,
        png_compress_level=png_compress_level,
        webp_quality=webp_quality,
        webp_lossless=webp_lossless,
        webp_method=webp_method,
        progress_callback=progress_callback,
        _force_rasterize_error_for_test=_force_rasterize_error_for_test,
        _simulate_huge_page_for_test=_simulate_huge_page_for_test,
        password=password,
        options=options,
    )


def _reraise_per_page_error(
    exc: BaseException,
    page_index: int,
    total: int,
) -> typing.NoReturn:
    """Re-raise a per-page exception with the appropriate typing.

    Consolidates the per-page error translation so ``_iter_pages_impl``'s
    ``except`` stays a single branch (keeps the PLR0912 branch count under
    ruff's cap). Never returns normally.

    - A ``CompressError`` of ours (``DecompressionBombError``,
      ``MemoryCapExceededError``, ``PerPageTimeoutError``,
      ``TotalTimeoutError``, the ``WorkerUnavailableError`` of the sandbox):
      the same class, with ``page N/total`` before the message, so the CLI
      routes it to its own exit code.
    - ``PIL.Image.DecompressionBombError`` (Pillow's class, NOT a subclass
      of ours): translate to our typed class so the CLI's
      ``except DecompressionBombError`` routes uniformly.
    - Anything else: wrap in ``RuntimeError`` with ``"page N/total"``
      context. Original chained via ``__cause__``.
    """
    where = f"page {page_index + 1}/{total}"
    if isinstance(exc, CompressError):
        if str(exc).startswith(where):
            raise exc
        msg = f"{where}: {exc}"
        raise type(exc)(msg) from exc
    if isinstance(exc, PIL.Image.DecompressionBombError):
        msg = f"{where}: {exc}"
        raise DecompressionBombError(msg) from exc
    wrapped = f"image export failed on {where}: {exc}"
    raise RuntimeError(wrapped) from exc


def _page_slices(
    pdf_bytes: bytes, page_indices: list[int], password: str | None
) -> Generator[tuple[bytes, int, tuple[float, float]]]:
    """Yield (document, page index in it, page size in points) for each page, in order.

    The document is the one-page slice that ``compress()`` gives a page job
    (:class:`hankpdf.engine.page_slice.PageSlicer`): it carries the layer
    state of the input, so the image shows what the whole document shows
    (a plain slice draws a layer that the document hides). The slice is
    not encrypted, and its new catalog has no XMP stream. pikepdf opens the
    input once; pdfium does not open the input in the calling process. The
    page size is the size that pdfium gives, read from the page dictionary
    (:func:`pdfium_page_size`).

    When the slicer cannot prove that the slice draws the page as the
    document draws it (``context_complete`` False), the job gets the whole
    document instead, without the catalog ``/Metadata``
    (:func:`xmp_free_view`), and renders the page from it. The job is the
    capped worker, so the whole document is decoded there and never here.
    """
    whole_view: bytes | None = None
    with (
        pikepdf.open(io.BytesIO(pdf_bytes), password=password or "") as src,
        PageSlicer(src) as slicer,
    ):
        for page_index in page_indices:
            size = pdfium_page_size(src.pages[page_index])
            page_slice = slicer.slice(page_index)
            if page_slice.context_complete:
                yield page_slice.data, 0, size
                continue
            if whole_view is None:
                whole_view = xmp_free_view(pdf_bytes, password=password)
            yield whole_view, page_index, size


def _export_need_bytes(width_px: int, height_px: int, encoder: str) -> int:
    """Return the modelled peak memory of an export job whose raster is ``width_px`` x ``height_px``.

    ``encoder`` is ``jpeg``, ``png``, ``webp`` or ``webp-lossless``. The
    model is :data:`_EXPORT_NEED_BASE_BYTES` plus the bytes per raster
    pixel of :data:`_EXPORT_NEED_BYTES_PER_PIXEL` (the measurement is at
    the constants).

    >>> _export_need_bytes(1000, 1000, "jpeg") // 1024**2
    219
    """
    per_pixel = _EXPORT_NEED_BYTES_PER_PIXEL[encoder]
    return _EXPORT_NEED_BASE_BYTES + per_pixel * width_px * height_px


def _raster_size(page_size: tuple[float, float], dpi: int) -> tuple[int, int]:
    """Return the pixel size of a page raster, rounded as rasterize_page rounds it."""
    return round(page_size[0] * dpi / _POINTS_PER_INCH), round(
        page_size[1] * dpi / _POINTS_PER_INCH
    )


def _check_export_need(
    page_size: tuple[float, float], dpi: int, mem_cap_bytes: int, page_index: int, encoder: str
) -> None:
    """Raise MemoryCapExceededError when the raster of the page does not fit the cap.

    The memory guard of a page job (SPEC section 9.3), with the model of
    the export job: it runs before the raster is made. A cap of 0 means no
    guard.
    """
    if mem_cap_bytes <= 0:
        return
    width_px, height_px = _raster_size(page_size, dpi)
    need = _export_need_bytes(width_px, height_px, encoder)
    if need > mem_cap_bytes:
        msg = (
            f"page {page_index + 1}: the image export raster at {dpi} DPI "
            f"({width_px} x {height_px} px) needs about {need / 1024**2:,.0f} MiB, above "
            f"the worker memory cap of {mem_cap_bytes / 1024**2:,.0f} MiB; the raster was "
            "not made. Lower --image-dpi or raise --max-worker-memory-mb"
        )
        raise MemoryCapExceededError(msg)


def _export_page_job(
    slice_pdf: bytes,
    render_index: int,
    page_size: tuple[float, float],
    page_index: int,
    dpi: int,
    image_format: str,
    jpeg_quality: int,
    jpeg_subsampling: int,
    png_compress_level: int,
    webp_quality: int,
    webp_lossless: bool,  # noqa: FBT001 - a plain value of the job, pickled by position
    webp_method: int,
    mem_cap_bytes: int,
) -> bytes:
    """The job of one page: render page ``render_index`` of ``slice_pdf``; return the encoded image.

    ``slice_pdf`` is the one-page slice (``render_index`` 0), or the whole
    document without its catalog XMP when the slice is not proved faithful
    (:func:`_page_slices`). ``page_index`` is the page in the input, for
    messages.

    It runs in a worker process (:func:`hankpdf.sandbox.job.run_capped_job`),
    or in the calling process under the inline rule. pdfium decodes the
    images of the page here, a ``/JBIG2Decode`` stream too, so this must
    not run in the calling process for input that is not trusted.
    """
    # The guard again, where the raster is made: the job may be called
    # without the check of the caller.
    encoder = "webp-lossless" if image_format == "webp" and webp_lossless else image_format
    _check_export_need(page_size, dpi, mem_cap_bytes, page_index, encoder)
    raster = rasterize_page(slice_pdf, page_index=render_index, dpi=dpi)
    # rasterize_page returns RGB; a convert would copy every pixel again.
    rgb = raster if raster.mode == "RGB" else raster.convert("RGB")
    del raster
    buf = io.BytesIO()
    if image_format == "jpeg":
        # optimize=True uses two-pass Huffman; runs out of buffer
        # space on large high-quality images ("Suspension not allowed
        # here"). Skip it - the 2-5% size saving isn't worth the
        # reliability hit for users who want full-DPI page exports.
        rgb.save(
            buf,
            format="JPEG",
            quality=jpeg_quality,
            subsampling=jpeg_subsampling,
        )
    elif image_format == "png":
        rgb.save(
            buf,
            format="PNG",
            compress_level=png_compress_level,
            optimize=(png_compress_level == _PNG_OPTIMIZE_LEVEL),
        )
    else:  # webp
        rgb.save(
            buf,
            format="WEBP",
            quality=webp_quality,
            lossless=webp_lossless,
            method=webp_method,
        )
    return buf.getvalue()


def _job_timeout(per_page_s: float, deadline: float | None, total_s: float) -> tuple[float, bool]:
    """Return (the timeout of the next page job, True when the total time sets it).

    Raises TotalTimeoutError when the total time has ended: no job starts then.
    """
    if deadline is None:
        return per_page_s, False
    left = deadline - time.monotonic()
    if left <= 0:
        msg = f"image export exceeded total_timeout_seconds={total_s:g}"
        raise TotalTimeoutError(msg)
    return (left, True) if left < per_page_s else (per_page_s, False)


def _iter_pages_impl(
    pdf_bytes: bytes,
    page_indices: list[int],
    *,
    image_format: ImageFormat,
    dpi: int,
    jpeg_quality: int,
    jpeg_subsampling: int,
    png_compress_level: int,
    webp_quality: int,
    webp_lossless: bool,
    webp_method: int,
    progress_callback: Callable[[str, int, int], None] | None,
    _force_rasterize_error_for_test: bool,
    _simulate_huge_page_for_test: bool,
    password: str | None = None,
    options: CompressOptions | None = None,
) -> Iterator[bytes]:
    """Real generator body for :func:`iter_pages_as_images`.

    Kept private so the public entry point can validate ``image_format``
    synchronously (raising ``ValueError`` at call time rather than at
    first ``next()``).

    The calling process builds the one-page slice of each page with pikepdf
    and checks the raster size; pdfium never opens the input here. Each
    page is one job of :func:`hankpdf.sandbox.job.run_capped_job` (SPEC
    section 9.6): a fresh worker process with the memory cap of one page
    job of ``options`` (``max_worker_memory_mb`` applies), the RSS
    watchdog, and a timeout of ``per_page_timeout_seconds``, never past the
    end of ``total_timeout_seconds``. The inline rule of the page jobs
    applies: fewer selected pages than ``HANKPDF_INLINE_BELOW_PAGES`` run
    their jobs in the calling process (trusted input only; no cap, no
    watchdog, no timeout that stops a job). There is no fallback to the
    calling process when no worker can start: the export raises
    ``WorkerUnavailableError``.
    """
    from hankpdf import (  # noqa: PLC0415 - hankpdf imports the engine at its top
        _compute_worker_mem_cap,
        _inline_below_pages,
    )

    total = len(page_indices)
    if not page_indices:
        return
    opts = options if options is not None else CompressOptions()
    mem_cap = _compute_worker_mem_cap(len(pdf_bytes), 1, opts)
    inline = total < _inline_below_pages()
    started = time.monotonic()
    total_s = opts.total_timeout_seconds
    deadline = started + total_s if total_s > 0 else None
    encoder = "webp-lossless" if image_format == "webp" and webp_lossless else image_format
    slices = _page_slices(pdf_bytes, page_indices, password)
    del pdf_bytes, password
    for pos, page_index in enumerate(page_indices, start=1):
        if progress_callback is not None:
            progress_callback("page_start", pos, total)
        try:
            slice_pdf, render_index, page_size = next(slices)
            # Pre-allocation pixel-budget check, in the calling process and
            # before a worker starts: the bomb cap, then the memory guard.
            if _simulate_huge_page_for_test:
                page_size = (100_000.0, 100_000.0)
            check_render_size(width_pt=page_size[0], height_pt=page_size[1], dpi=dpi)
            _check_export_need(page_size, dpi, mem_cap, page_index, encoder)
            if _force_rasterize_error_for_test:
                _forced = "forced test error"
                raise RuntimeError(_forced)
            job_args = (
                slice_pdf,
                render_index,
                page_size,
                page_index,
                dpi,
                image_format,
                jpeg_quality,
                jpeg_subsampling,
                png_compress_level,
                webp_quality,
                webp_lossless,
                webp_method,
                mem_cap,
            )
            del slice_pdf
            if inline:
                _job_timeout(opts.per_page_timeout_seconds, deadline, total_s)
                encoded = _export_page_job(*job_args)
            else:
                timeout, total_binds = _job_timeout(
                    opts.per_page_timeout_seconds, deadline, total_s
                )
                try:
                    encoded = run_capped_job(
                        _export_page_job, *job_args, mem_cap_bytes=mem_cap, timeout_seconds=timeout
                    )
                except PerPageTimeoutError as exc:
                    if not total_binds:
                        raise
                    msg = f"image export exceeded total_timeout_seconds={total_s:g}"
                    raise TotalTimeoutError(msg) from exc
            del job_args
        except Exception as exc:  # noqa: BLE001 — helper re-raises every path (never returns)
            slices.close()
            _reraise_per_page_error(exc, page_index, total)
        yield encoded
        if progress_callback is not None:
            progress_callback("page_done", pos, total)


def render_pages_as_images(
    pdf_bytes: bytes,
    page_indices: list[int],
    *,
    image_format: ImageFormat,
    dpi: int = 150,
    jpeg_quality: int = 75,
    jpeg_subsampling: int = _JPEG_SUBSAMPLING_444,
    png_compress_level: int = 6,
    webp_quality: int = 80,
    webp_lossless: bool = False,
    webp_method: int = _WEBP_METHOD_DEFAULT,
    progress_callback: Callable[[str, int, int], None] | None = None,
    _force_rasterize_error_for_test: bool = False,
    _simulate_huge_page_for_test: bool = False,
    password: str | None = None,
    options: CompressOptions | None = None,
) -> list[bytes]:
    """Rasterize the requested pages and return one encoded image per page.

    Eager counterpart to :func:`iter_pages_as_images`. Kept for backward
    compatibility; prefer ``iter_pages_as_images`` for large batches
    where holding every encoded blob in memory would risk OOM.

    Parameters
    ----------
    pdf_bytes:
        The source PDF.
    page_indices:
        Zero-indexed page numbers to render. Order is preserved - the
        returned list's i-th element corresponds to ``page_indices[i]``.
    image_format:
        ``"jpeg"`` (lossy), ``"png"`` (lossless), or ``"webp"`` (lossy
        by default; opt into lossless via ``webp_lossless=True``).
    dpi:
        Rasterization density. 150 is a reasonable screen default; 300
        matches print / archival.
    jpeg_quality:
        0-100 for JPEG. Ignored for PNG/WebP.
    jpeg_subsampling:
        Chroma subsampling index (0=4:4:4, 1=4:2:2, 2=4:2:0). JPEG only.
    png_compress_level:
        0-9 for PNG zlib deflate level. 0 = no compression (fastest,
        largest), 9 = max compression (slowest, smallest). 6 is the
        Pillow default. Ignored for JPEG/WebP.
    webp_quality:
        0-100 for WebP lossy. For WebP lossless (``webp_lossless=True``)
        this controls encoder effort, not fidelity. Ignored for JPEG/PNG.
    webp_lossless:
        When True, WebP writes the pixel data losslessly (bigger file but
        bit-exact decode). WebP only.
    webp_method:
        0-6 for the WebP encoder speed/size tradeoff. 0 = fastest, 6 =
        smallest. WebP only.

    Returns
    -------
    list[bytes]
        One encoded image per index, in the order given.

    Raises
    ------
    ValueError
        If ``image_format`` is not recognized.
    IndexError / ValueError
        If any ``page_indices`` entry is out of range for the source PDF.

    progress_callback receives (phase, current, total) triples:
        - ('page_start', i, total) at the top of each iteration.
        - ('page_done',  i, total) after each page is encoded.

    Exceptions raised during rasterize or encode are wrapped to include
    "page {i + 1}/{total}" in the message so logs tell you which page
    failed during which stage.
    """
    return list(
        iter_pages_as_images(
            pdf_bytes,
            page_indices,
            image_format=image_format,
            dpi=dpi,
            jpeg_quality=jpeg_quality,
            jpeg_subsampling=jpeg_subsampling,
            png_compress_level=png_compress_level,
            webp_quality=webp_quality,
            webp_lossless=webp_lossless,
            webp_method=webp_method,
            progress_callback=progress_callback,
            _force_rasterize_error_for_test=_force_rasterize_error_for_test,
            _simulate_huge_page_for_test=_simulate_huge_page_for_test,
            password=password,
            options=options,
        )
    )
