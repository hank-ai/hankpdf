"""Structure-preserving output assembly.

The output is built FROM the source document. Verbatim pages stay as they
are. A recomposed page keeps its page dictionary (boxes, rotation, user
unit, annotations, metadata); only its ``/Resources`` and ``/Contents`` are
replaced by those of the composed page, under a matrix that maps the
composed page back into the page's own user space. Then the allow-list
sanitizer (:mod:`hankpdf.engine.sanitize`) runs over the whole document.

The composed page is the page as pdfium shows it: rotated by ``/Rotate``
and cut to the visible box (the crop box clipped to the media box). Its
size is ``[0, w] x [0, h]``.
"""

from __future__ import annotations

import hashlib
import io
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Final

import pikepdf

from hankpdf.engine._save import (
    FLATE_LEVEL,
    RECOMPRESS_BUDGET_BASE,
    RECOMPRESS_BUDGET_FACTOR,
    RECOMPRESS_MAX_STREAM_INFLATED,
    SaveStats,
    qpdf_decodable_chains,
    recompress_budget,
    recompress_flate_streams,
    save_pdf,
)
from hankpdf.engine.page_size import pdfium_page_box, quarter_turns
from hankpdf.engine.sanitize import (
    ObjGen,
    StripLog,
    make_context,
    page_annotation_ids,
    remap_page_labels,
    sanitize_document,
)
from hankpdf.engine.subset_resources import Prover, SubsetStats, prune_kept_pages
from hankpdf.engine.text_layer import TextLayerFonts, is_shared_text_font, wide_text_font_cid

if TYPE_CHECKING:
    from hankpdf.engine.inplace import ImageUpdate, InplaceStats
    from hankpdf.engine.text_overlay import OcrOverlay, OverlayStats

__all__ = [
    "FLATE_LEVEL",
    "RECOMPRESS_BUDGET_BASE",
    "RECOMPRESS_BUDGET_FACTOR",
    "RECOMPRESS_MAX_STREAM_INFLATED",
    "RecomposedPage",
    "SaveStats",
    "SubsetStats",
    "assemble_output",
    "extract_pages",
    "page_rotation",
    "qpdf_decodable_chains",
    "recompose_matrix",
    "recompress_budget",
    "recompress_flate_streams",
    "swap_page_content",
    "visible_box",
]

Matrix = tuple[float, float, float, float, float, float]

_ROT_90: Final = 90
_ROT_180: Final = 180
_ROT_270: Final = 270

# Page keys that describe the old content and go with it, with their strip
# codes (recomposed-page-<name>). (/B, the article beads, is removed from
# every page by the sanitizer.)
_RECOMPOSED_PAGE_DROP_KEYS: Final = {
    "/Thumb": "recomposed-page-thumb",
    "/PieceInfo": "recomposed-page-pieceinfo",
    "/StructParents": "recomposed-page-structparents",
    "/Group": "recomposed-page-group",
}


@dataclass(frozen=True)
class RecomposedPage:
    """A page the pipeline rebuilt, and how."""

    composed_pdf: bytes  # one-page PDF from the worker


def _box(value: object) -> tuple[float, float, float, float] | None:
    """Return a rectangle of four numbers, normalised; None for anything else."""
    if not isinstance(value, pikepdf.Array) or len(value) != 4:  # noqa: PLR2004 - a PDF rectangle
        return None
    coords: list[float] = []
    for k in range(4):
        item = value[k]
        if isinstance(item, bool) or not isinstance(item, (int, Decimal)):
            return None
        coords.append(float(item))
    a, b, c, d = coords
    return min(a, c), min(b, d), max(a, c), max(b, d)


def visible_box(page: pikepdf.Page) -> tuple[float, float, float, float]:
    """Return the box that pdfium shows: the crop box cut to the media box.

    The composed page is pdfium's render of the page, so the box follows
    pdfium's rules (:func:`hankpdf.engine.page_size.pdfium_page_box`). A
    malformed box reads as pdfium reads it, never as an exception.
    """
    return pdfium_page_box(page)


def page_rotation(page: pikepdf.Page) -> int:
    """Return ``/Rotate`` (inheritance resolved) as pdfium reads it: 0, 90, 180 or 270."""
    return quarter_turns(page) * 90


def recompose_matrix(
    rotate: int,
    box: tuple[float, float, float, float],
    composed_size: tuple[float, float],
) -> Matrix:
    """Return the matrix that maps the composed page into page user space.

    ``/Rotate`` turns the page clockwise for display. The composed page is
    that display, ``[0, w] x [0, h]``. ``sx`` and ``sy`` are the user units
    per composed unit along the composed x and y axes. For a 90 or 270
    degree page the composed x axis runs along the user y axis.
    """
    x0, y0, x1, y1 = box
    w, h = composed_size
    width, height = x1 - x0, y1 - y0
    if rotate in (_ROT_90, _ROT_270):
        sx, sy = height / w, width / h
    else:
        sx, sy = width / w, height / h
    if rotate == _ROT_90:
        # u = y - y0, v = x1 - x  ->  x = x1 - sy*v, y = y0 + sx*u
        return (0.0, sx, -sy, 0.0, x1, y0)
    if rotate == _ROT_180:
        return (-sx, 0.0, 0.0, -sy, x1, y1)
    if rotate == _ROT_270:
        # u = y1 - y, v = x - x0  ->  x = x0 + sy*v, y = y1 - sx*u
        return (0.0, -sx, sy, 0.0, x0, y1)
    return (sx, 0.0, 0.0, sy, x0, y0)


def _content_bytes(page: pikepdf.Page) -> bytes:
    contents = page.obj.get("/Contents")
    if contents is None:
        return b""
    if isinstance(contents, pikepdf.Array):
        return b"\n".join(contents[k].read_bytes() for k in range(len(contents)))
    return contents.read_bytes()


def _fmt(x: float) -> str:
    text = f"{x:.6f}".rstrip("0").rstrip(".")
    return "0" if text in {"-0", ""} else text


def swap_page_content(
    out: pikepdf.Pdf, index: int, recomposed: RecomposedPage, log: StripLog | None = None
) -> None:
    """Put the composed page's content on ``out.pages[index]`` in place.

    Record each page key removed with the old content in ``log``.
    """
    page = out.pages[index]
    with pikepdf.open(io.BytesIO(recomposed.composed_pdf)) as composed:
        cpage = composed.pages[0]
        cbox = _box(cpage.obj.get("/MediaBox"))
        if cbox is None:
            msg = "composed page has no MediaBox"
            raise ValueError(msg)
        size = (cbox[2] - cbox[0], cbox[3] - cbox[1])
        resources = cpage.obj.get("/Resources")
        if resources is None:
            page.obj["/Resources"] = pikepdf.Dictionary()
        else:
            # copy_foreign takes indirect objects only; the composer writes a
            # direct dictionary, so make it indirect in the composed file first.
            if resources.objgen == (0, 0):
                resources = composed.make_indirect(resources)
            page.obj["/Resources"] = out.copy_foreign(resources)
        body = _content_bytes(cpage)
    matrix = recompose_matrix(page_rotation(page), visible_box(page), size)
    head = ("q " + " ".join(_fmt(v) for v in matrix) + " cm\n").encode("ascii")
    page.obj["/Contents"] = out.make_stream(head + body + b"\nQ\n")
    for key, code in _RECOMPOSED_PAGE_DROP_KEYS.items():
        if key in page.obj:
            del page.obj[key]
            if log is not None:
                log.add(code)


def share_text_fonts(out: pikepdf.Pdf, index: int, fonts: TextLayerFonts) -> None:
    """Give a rebuilt page the text-layer font objects of the document.

    Every rebuilt page carries its own copy of the text-layer fonts
    (:mod:`hankpdf.engine.text_layer`); :func:`swap_page_content` copies
    them into ``out`` as new objects. Each font that is our shared font,
    by its structure and its bytes (:func:`is_shared_text_font`), is
    replaced by the one shared font of ``out``; each font of ours for
    characters outside the BMP gets the one descriptor (and font program)
    of ``out``. The page's ``/Font`` dictionary is the copy of
    :func:`swap_page_content`: no other page uses it. A font that is not
    exactly ours is not changed.
    """
    resources = out.pages[index].obj.get("/Resources")
    font_dict = resources.get("/Font") if isinstance(resources, pikepdf.Dictionary) else None
    if not isinstance(font_dict, pikepdf.Dictionary):
        return
    for name in sorted(font_dict.keys()):
        font = font_dict[name]
        if is_shared_text_font(font):
            font_dict[name] = fonts.shared_font()
            continue
        cid = wide_text_font_cid(font)
        if cid is not None:
            cid["/FontDescriptor"] = fonts.descriptor()


def _apply_overlays(
    out: pikepdf.Pdf,
    input_data: bytes,
    overlays: Mapping[int, OcrOverlay],
    skip: set[int],
    fonts: TextLayerFonts,
    stats: OverlayStats | None,
) -> None:
    """Add the OCR overlay of each kept page (:mod:`hankpdf.engine.text_overlay`)."""
    from hankpdf.engine.text_overlay import apply_overlay  # noqa: PLC0415

    seed = hashlib.sha256(input_data).hexdigest()[:16]
    for index in sorted(overlays):
        if index in skip or not 0 <= index < len(out.pages):
            continue  # a rebuilt page has its own layer
        reason, words = apply_overlay(out, index, overlays[index], fonts, seed)
        if stats is None:
            continue
        if reason:
            stats.refused[index] = reason
        elif words:
            stats.pages_with_overlay += 1
            stats.words += words


def _keep_pages(
    out: pikepdf.Pdf,
    selected: list[int],
    log: StripLog,
    subset_stats: SubsetStats | None = None,
    prover: Prover | None = None,
) -> tuple[bool, set[ObjGen]]:
    """Remove the pages of ``out`` that are not selected and remap the page labels.

    Return (pages_removed, dead object ids): the removed pages and the
    annotations on them. The ids are collected before the deletion. When
    pages were removed, each kept page gets private resources without the
    XObjects that it cannot use (:mod:`hankpdf.engine.subset_resources`);
    ``subset_stats`` receives the counts.
    """
    keep = set(selected)
    dead: set[ObjGen] = set()
    removed_any = False
    for index in range(len(out.pages) - 1, -1, -1):
        if index not in keep:
            page = out.pages[index]
            dead.add(page.obj.objgen)
            dead |= page_annotation_ids(page)
            del out.pages[index]
            removed_any = True
    if removed_any:
        remap_page_labels(make_context(out, log), sorted(keep))
        prune_kept_pages(out, prover=prover, stats=subset_stats)
    return removed_any, dead


def _save(
    out: pikepdf.Pdf,
    log: StripLog,
    *,
    recompress_budget_bytes: int | None = None,
    deadline: float | None = None,
    stats: SaveStats | None = None,
) -> bytes:
    """Save with object streams and Flate level 9 (:func:`hankpdf.engine._save.save_pdf`).

    ``recompress_budget_bytes`` None skips the re-deflate pass (a chunk
    is cut from an output whose streams the pass already handled). A
    catalog XMP packet that the save cannot keep is recorded in ``log``
    as ``metadata-unreadable``.
    """
    used = stats if stats is not None else SaveStats()
    data = save_pdf(
        out,
        object_streams=True,
        flate_level=FLATE_LEVEL,
        recompress_budget_bytes=recompress_budget_bytes,
        deadline=deadline,
        stats=used,
    )
    log.add("metadata-unreadable", used.metadata_removed)
    return data


def assemble_output(
    input_data: bytes,
    *,
    password: str | None,
    selected: list[int],
    recomposed: Mapping[int, RecomposedPage],
    image_updates: Mapping[int, Sequence[ImageUpdate]] | None = None,
    inplace_stats: InplaceStats | None = None,
    deadline: float | None = None,
    save_stats: SaveStats | None = None,
    keep_embedded_files: bool = False,
    subset_stats: SubsetStats | None = None,
    prover: Prover | None = None,
    ocr_overlays: Mapping[int, OcrOverlay] | None = None,
    overlay_stats: OverlayStats | None = None,
) -> tuple[bytes, tuple[str, ...]]:
    """Build the output from the source document and return (bytes, strip codes).

    ``selected`` lists the 0-based source pages that the output keeps, in
    order. ``recomposed`` maps a source page index to its rebuilt page;
    every other selected page is copied as it is. Pages that are not
    selected are removed: nothing reachable in the output refers to them
    or to their annotations any more, and every destination, outline item
    and page label that pointed at them is removed or remapped (and
    recorded).

    ``image_updates`` maps a source page index to the in-place records of
    the page (:mod:`hankpdf.engine.inplace`). They are applied to the source
    document first; ``inplace_stats`` receives the counts. An in-place page
    keeps its content stream, marked content and structure, so it does not
    count as recomposed: the structure tree survives when every changed
    page is in-place.

    The structural save re-deflates plain Flate streams within a budget of
    :func:`recompress_budget` bytes and before ``deadline`` (a
    ``time.monotonic()`` value); ``save_stats`` receives the counts.

    ``keep_embedded_files`` (``CompressOptions.allow_embedded_files``) makes
    the sanitizer keep the attachments (:func:`sanitize_document`).
    ``subset_stats`` receives the counts of the resource pruning of a page
    subset (:mod:`hankpdf.engine.subset_resources`); ``prover`` proves it,
    one job per batch. Without a prover nothing is pruned and the kept pages that can
    reach an image of a removed page are counted.

    ``ocr_overlays`` maps a source page index to the OCR words of a kept
    page (:mod:`hankpdf.engine.text_overlay`). Each is added where the
    in-place records are applied, so it follows the same gates (a
    password, a page subset, a chunk, a signed input). ``overlay_stats``
    receives the counts and the refusals. Every rebuilt page and every
    overlay page uses the same text-layer font objects: one set per
    document (:func:`share_text_fonts`).
    """
    log = StripLog()
    with pikepdf.open(io.BytesIO(input_data), password=password or "") as out:
        if image_updates:
            from hankpdf.engine.inplace import apply_image_updates  # noqa: PLC0415

            apply_image_updates(out, image_updates, inplace_stats, deadline=deadline)
        # Sorted: the worker results arrive in completion order, and the order
        # of the copies decides the object numbers of the output.
        fonts = TextLayerFonts(out)
        for index in sorted(recomposed):
            page = recomposed[index]
            swap_page_content(out, index, page, log)
            share_text_fonts(out, index, fonts)
        if ocr_overlays:
            _apply_overlays(out, input_data, ocr_overlays, set(recomposed), fonts, overlay_stats)
        pages_removed, removed = _keep_pages(out, selected, log, subset_stats, prover)
        sanitize_document(
            out,
            recomposed=bool(recomposed),  # in-place pages are not recomposed
            pages_removed=pages_removed,
            dead=removed,
            log=log,
            keep_embedded_files=keep_embedded_files,
            # The sanitizer stops at the total timeout too (TotalTimeoutError).
            deadline=deadline,
        )
        data = _save(
            out,
            log,
            recompress_budget_bytes=recompress_budget(len(input_data)),
            deadline=deadline,
            stats=save_stats,
        )
        return data, log.codes()


def extract_pages(
    pdf_bytes: bytes,
    indices: list[int],
    *,
    keep_embedded_files: bool = False,
    subset_stats: SubsetStats | None = None,
    password: str | None = None,
    prover: Prover | None = None,
    deadline: float | None = None,
) -> tuple[bytes, tuple[str, ...]]:
    """Return a document that holds only ``indices`` of ``pdf_bytes``, and its strip codes.

    ``deadline`` (a ``time.monotonic()`` value, None for no limit) ends the
    sanitizer with ``TotalTimeoutError``.

    This is the page-subset operation of :func:`assemble_output` without a
    recomposed page. Chunking uses it, so a chunk keeps its outline
    subset, named destinations, page labels and metadata, and nothing in
    it refers to a page of another chunk.
    """
    log = StripLog()
    with pikepdf.open(io.BytesIO(pdf_bytes), password=password or "") as out:
        pages_removed, dead = _keep_pages(out, indices, log, subset_stats, prover)
        sanitize_document(
            out,
            recomposed=False,
            pages_removed=pages_removed,
            dead=dead,
            log=log,
            keep_embedded_files=keep_embedded_files,
            deadline=deadline,
        )
        data = _save(out, log)
        return data, log.codes()
