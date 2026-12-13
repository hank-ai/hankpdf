"""Split a merged PDF into size-bounded chunks.

Supports the ``--max-output-mb`` CLI flag and the library-level
``split_pdf_by_size`` API. The algorithm is greedy: walk pages in their
original order, add each to the current chunk until the next would push
the chunk over the limit, then start a new chunk.

A chunk is a page subset of the input, made by the same operation as
``only_pages`` (:func:`hankpdf.engine.assembly.extract_pages`). A chunk
keeps its part of the outline, its named destinations, page labels and
document metadata, and nothing in it refers to a page of another chunk.
Links and bookmarks that cross chunks are removed and recorded in the
chunk's strip codes.

A chunk carries document-level structure that the page costs do not
include. The packing budget is the cap minus that overhead, measured once.
A chunk that is still over the cap keeps the longest prefix of its pages
that fits (found by bisection) and gives the other pages to the next chunk.
The repair has a fixed extraction budget, so its cost does not grow with
the square of the page count. A single page whose serialized size (with
the document-level structure) already exceeds the cap is emitted in its own
chunk (we can't split within a page); the chunk has ``over_cap`` set.

The source is pruned once before the page costs (each page gets private
resources without the XObjects it cannot use), and :func:`iter_chunks`
yields one finished chunk at a time, so a caller can write each chunk and
drop it.
"""

from __future__ import annotations

import io
from collections.abc import Iterator
from dataclasses import dataclass

import pikepdf

from hankpdf.engine._save import FLATE_LEVEL, save_pdf
from hankpdf.engine.assembly import extract_pages
from hankpdf.engine.subset_resources import Prover, SubsetStats, prune_kept_pages


@dataclass(frozen=True)
class Chunk:
    """One chunk of a split document."""

    data: bytes
    pages: tuple[int, ...]  # 0-based page indices of the input, in order
    strips: tuple[str, ...]  # strip codes of the subset operation, ``<code>-<count>``
    over_cap: bool = False  # larger than the cap: one page, or shared data over the cap
    # Pages of the chunk that kept their whole resources (subset_resources).
    pages_kept_whole: int = 0


def _page_costs(pdf_bytes: bytes) -> list[int]:
    """Return each page's standalone serialized size.

    Appending one page to a new document copies the objects the page
    reaches. qpdf's foreign copy replaces a reference to another PAGE
    object with null, so a link destination or a widget's page reference
    never copies other pages into the measurement.
    """
    costs: list[int] = []
    with pikepdf.open(io.BytesIO(pdf_bytes)) as probe:
        for i in range(len(probe.pages)):
            single = pikepdf.new()
            try:
                single.pages.append(probe.pages[i])
                # The save helper: qpdf decodes no stream of the input here.
                costs.append(len(save_pdf(single)))
            finally:
                single.close()
    return costs


def _pack(costs: list[int], max_bytes: int) -> list[list[int]]:
    chunks: list[list[int]] = []
    current: list[int] = []
    current_size = 0
    for i, cost in enumerate(costs):
        if current and current_size + cost > max_bytes:
            chunks.append(current)
            current = []
            current_size = 0
        current.append(i)
        current_size += cost
    if current:
        chunks.append(current)
    return chunks


# Extra page-subset extractions that the cap repair may spend, on top of
# one extraction per chunk. Each extraction opens and sanitizes the whole
# document, so the repair must not grow with the square of the page count
# on a hostile file. Real documents need none or a few: the packing budget
# already holds the measured document-level overhead.
_REPAIR_BASE_EXTRACTIONS = 32


def _document_overhead(pdf_bytes: bytes, costs: list[int], *, keep_embedded_files: bool) -> int:
    """Return the bytes a one-page chunk carries above its page cost.

    A chunk holds document-level structure (metadata, an output-intent
    profile, its part of the outline and of the named destinations) that the
    page costs do not include. One extraction measures it.
    """
    data, _ = extract_pages(pdf_bytes, [0], keep_embedded_files=keep_embedded_files)
    return max(0, len(data) - costs[0])


def _fit_prefix(
    pdf_bytes: bytes,
    indices: list[int],
    max_bytes: int,
    budget: list[int],
    *,
    keep_embedded_files: bool,
) -> tuple[int, bytes, tuple[str, ...]] | None:
    """Return the longest prefix of ``indices`` that fits the cap, by bisection.

    The result is (page count, chunk bytes, strip codes). A prefix of one
    page is returned although it is over the cap: a page cannot be split.
    None means the repair budget ran out before a prefix was found. The
    sizes are measured without the proof. The caller extracts the prefix
    again with the proof and sets ``over_cap`` from that size.
    """
    lo, hi = 1, len(indices) - 1
    best: tuple[int, bytes, tuple[str, ...]] | None = None
    while lo <= hi:
        if budget[0] <= 0:
            return best
        budget[0] -= 1
        mid = (lo + hi) // 2
        data, strips = extract_pages(
            pdf_bytes, indices[:mid], keep_embedded_files=keep_embedded_files
        )
        if len(data) <= max_bytes:
            best = (mid, data, strips)
            lo = mid + 1
        else:
            if mid == 1:
                best = (1, data, strips)
            hi = mid - 1
    return best


def _pruned_source(pdf_bytes: bytes, prover: Prover | None) -> bytes:
    """Return ``pdf_bytes`` with each page's resources private and pruned, once.

    A chunk is a page subset, so each chunk would prune its pages anyway
    (:mod:`hankpdf.engine.subset_resources`). Pruning once before the page
    costs makes the costs the real ones: a page that shares one resource
    dictionary with all others no longer costs the whole document. When no
    page changes, the input bytes come back as they are.
    """
    stats = SubsetStats()
    with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
        prune_kept_pages(pdf, prover=prover, stats=stats)
        if not (stats.pages_pruned or stats.nested_removed):
            return pdf_bytes
        return save_pdf(pdf, object_streams=True, flate_level=FLATE_LEVEL)


def iter_chunks(
    pdf_bytes: bytes,
    *,
    max_bytes: int,
    keep_embedded_files: bool = False,
    prover: Prover | None = None,
) -> Iterator[Chunk]:
    """Yield the chunks of ``pdf_bytes``, each <= ``max_bytes`` when possible, one at a time.

    A caller writes each chunk and drops it, so only one chunk is in memory
    (with the pruned source document). If the input is already <=
    ``max_bytes``, or has one page, the only chunk is the input bytes
    unchanged, with no strip codes.

    The work is bounded: one prune of the source, one extraction per
    chunk, one to measure the document-level overhead, and at most
    ``2 * packs + 32`` more to repair chunks that are over the cap. When
    that budget runs out, the remaining chunks come as packed. A chunk that
    is over the cap has ``over_cap`` set: a page cannot be split, and
    shared data that every chunk needs can be larger than the cap. No chunk
    is refused for its size.

    Raises
    ------
    ValueError
        If ``max_bytes`` is not positive (when the iteration starts).
    """
    if max_bytes <= 0:
        msg = f"max_bytes must be > 0, got {max_bytes}"
        raise ValueError(msg)
    with pikepdf.open(io.BytesIO(pdf_bytes)) as src:
        n_pages = len(src.pages)
    if len(pdf_bytes) <= max_bytes or n_pages <= 1:
        # Nothing to split: the input is the only chunk, unchanged.
        yield Chunk(
            data=pdf_bytes,
            pages=tuple(range(n_pages)),
            strips=(),
            over_cap=len(pdf_bytes) > max_bytes,
        )
        return
    source = _pruned_source(pdf_bytes, prover)
    costs = _page_costs(source)
    page_budget = max_bytes - _document_overhead(
        source, costs, keep_embedded_files=keep_embedded_files
    )
    # When the document-level structure alone is over the cap, one page per
    # chunk is the smallest possible output; no repair can do better.
    packs = [[i] for i in range(n_pages)] if page_budget <= 0 else _pack(costs, page_budget)
    repair_budget = [2 * len(packs) + _REPAIR_BASE_EXTRACTIONS]
    k = 0
    while k < len(packs):
        indices = packs[k]
        stats = SubsetStats()
        data, strips = extract_pages(
            source,
            indices,
            keep_embedded_files=keep_embedded_files,
            subset_stats=stats,
            prover=prover,
        )
        # A chunk's part of the outline and of the named destinations can
        # still push it over the cap. It then keeps the longest prefix that
        # fits and gives the other pages to the front of the next chunk.
        if len(data) > max_bytes and len(indices) > 1:
            fit = _fit_prefix(
                source,
                indices,
                max_bytes,
                repair_budget,
                keep_embedded_files=keep_embedded_files,
            )
            if fit is not None:
                keep = fit[0]
                tail = indices[keep:]
                indices = indices[:keep]
                # The bisection measured without the proof: extract the
                # prefix once more with it, so the chunk is pruned and its
                # kept-whole count is the count of these pages.
                stats = SubsetStats()
                data, strips = extract_pages(
                    source,
                    indices,
                    keep_embedded_files=keep_embedded_files,
                    subset_stats=stats,
                    prover=prover,
                )
                if k + 1 < len(packs):
                    packs[k + 1][:0] = tail
                else:
                    packs.append(tail)
        yield Chunk(
            data=data,
            pages=tuple(indices),
            strips=strips,
            over_cap=len(data) > max_bytes,
            pages_kept_whole=stats.pages_kept_whole,
        )
        del data
        k += 1


def split_pdf_into_chunks(
    pdf_bytes: bytes,
    *,
    max_bytes: int,
    keep_embedded_files: bool = False,
    prover: Prover | None = None,
) -> list[Chunk]:
    """Return every chunk of :func:`iter_chunks` in one list.

    This holds all chunks in memory at once; a caller that writes files
    uses :func:`iter_chunks` instead.

    Raises
    ------
    ValueError
        If ``max_bytes`` is not positive.
    """
    return list(
        iter_chunks(
            pdf_bytes,
            max_bytes=max_bytes,
            keep_embedded_files=keep_embedded_files,
            prover=prover,
        )
    )


def chunk_warnings(over_cap: int, pages_kept_whole: int) -> tuple[str, ...]:
    """Return the job warnings of a split: chunks over the cap, pages kept whole.

    ``over_cap`` counts the chunks with :attr:`Chunk.over_cap`, and
    ``pages_kept_whole`` sums :attr:`Chunk.pages_kept_whole`.
    """
    warnings: list[str] = []
    if over_cap:
        warnings.append(f"chunks-over-cap-{over_cap}")
    if pages_kept_whole:
        warnings.append(f"removed-page-resources-may-remain-{pages_kept_whole}")
    return tuple(warnings)


def split_pdf_by_size(
    pdf_bytes: bytes, *, max_bytes: int, prover: Prover | None = None
) -> list[bytes]:
    """Greedy-pack pages into chunks each <= ``max_bytes`` (when possible).

    Parameters
    ----------
    pdf_bytes:
        A single merged PDF.
    max_bytes:
        Per-chunk byte cap. Must be > 0.
    prover:
        The prover of the resource pruning of each chunk
        (:func:`hankpdf.sandbox.prover.capped_prover`). Without one, nothing
        is pruned, and a chunk can hold image data of pages of another
        chunk. This function returns no warnings:
        :func:`split_pdf_into_chunks` gives the count of such pages.

    Returns
    -------
    list[bytes]
        One or more PDFs. If the input is already <= ``max_bytes``, returns
        ``[pdf_bytes]`` unchanged. Order of pages across chunks preserves
        the original page order. :func:`split_pdf_into_chunks` also
        returns the strip codes of each chunk.

    Raises
    ------
    ValueError
        If ``max_bytes`` is not positive.
    """
    chunks = split_pdf_into_chunks(pdf_bytes, max_bytes=max_bytes, prover=prover)
    return [chunk.data for chunk in chunks]


# Strip codes that mean "a link or bookmark pointed into another chunk".
CROSS_CHUNK_STRIP_CODES = frozenset(
    {
        "link-destination-removed",
        "goto-action-invalid-destination",
        "outline-item-removed",
        "outline-destination-removed",
        "destination-removed",
    }
)


def cross_chunk_removals(chunks: list[Chunk]) -> int:
    """Return how many links, bookmarks and named destinations the split removed."""
    total = 0
    for chunk in chunks:
        for entry in chunk.strips:
            code, _, count = entry.rpartition("-")
            if code in CROSS_CHUNK_STRIP_CODES:
                total += int(count)  # int-ok: digits of a warning code of ours
    return total


def chunk_structure_removals(chunks: list[Chunk]) -> tuple[str, ...]:
    """Return the other strip codes of the split, summed over the chunks.

    These are the codes that :func:`cross_chunk_removals` does not count:
    document structure that a page subset cannot keep (for example
    ``acroform`` and ``struct-tree``). Each entry is ``<code>-<count>``,
    sorted by code.
    """
    totals: dict[str, int] = {}
    for chunk in chunks:
        for entry in chunk.strips:
            code, _, count = entry.rpartition("-")
            if code not in CROSS_CHUNK_STRIP_CODES:
                removed = int(count)  # int-ok: digits of a warning code of ours
                totals[code] = totals.get(code, 0) + removed
    return tuple(f"{code}-{n}" for code, n in sorted(totals.items()))
