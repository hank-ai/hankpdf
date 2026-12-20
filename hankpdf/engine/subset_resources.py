"""Private, pruned resources for the kept pages of a page subset.

When pages are removed (``only_pages``, :func:`hankpdf.engine.assembly.extract_pages`,
each chunk of ``--max-output-mb``), the kept pages often still point at the
images of the removed pages. Many generators give all pages one
``/Resources`` dictionary, or put it on ``/Pages`` (qpdf then copies the
reference to each page when it reads the file). That dictionary lists the
image of every page, so the subset kept the image data of every removed
page: measured 2026-11-12, a 1-page subset of a 6-page input of 397,761
bytes was 395,248 bytes and held the image data of all six pages.

The rule. Each kept page gets a private ``/Resources`` dictionary and a
private ``/XObject`` dictionary, and an ``/XObject`` entry is removed when
no content stream that can reach the page's resources names it in a ``Do``
operator. The streams read for the names are: the page ``/Contents``; every
Form XObject that a name resolves to, at any depth, in any ``/XObject``
dictionary met on the way (pdfium falls back to the page resources when a
form's own resources lack a name, so the union of all names is what may be
used); the annotation appearance streams (``/AP`` ``/N``, ``/R``, ``/D``);
the tiling patterns, the soft-mask groups of ``/ExtGState`` and the glyph
procedures of Type 3 fonts in each resource dictionary met.

What is pruned: image and form XObjects named in the page's ``/XObject``
dictionary, and the unused entries of nested ``/XObject`` dictionaries (see
below). What is not pruned: fonts, colour spaces, patterns, shadings and
graphics states of a shared dictionary stay. A page whose resources are
not shared and whose XObjects are all used is not changed at all.

Fail safe. The streams are read with a bounded reader: only no filter or
one ``/FlateDecode`` without ``/DecodeParms`` is decoded, with a budget of
decoded bytes, of parser tokens and of streams per page (:class:`ReadBudgets`).
When a stream cannot be read completely (a budget, another filter, a parse
error), the page keeps all its resources and the page is counted in
:attr:`SubsetStats.pages_kept_whole`; the caller reports it with the
warning ``removed-page-resources-may-remain-N``.

Nested dictionaries. A nested ``/XObject`` dictionary is one that a stream
other than the page content uses: the dictionary of a form, a tiling
pattern, a soft-mask group or a Type 3 font. A page dictionary that a form
also uses (a form whose ``/Resources`` is the page resources) is nested
too. A private copy of the page resources does not take such a dictionary
out of the page's reach. The invariant: a dictionary is changed only when
every kept page that reaches it was walked completely, is in the proof
cases and was proved; an empty or short verdict list, a missing prover or
one false verdict restores everything exactly (bytes equal to before). The
rule that this module applies is stricter. A nested entry is removed only
when its name is in the names of NO kept page. Nested entries are removed
only when every kept page was walked completely, and then every kept page
is a proof case. When a verdict is not True, every nested entry goes back.
Here "everything" is every nested entry: the private dictionary of a page
belongs to that page alone, so it changes on its own True verdict. With no
prover, nothing changes at all.

The proof. Pruning without a proof never happens. Each page to prove goes,
as bytes only (:class:`ProofCase`: its one-page slice, built as a worker
slice is built, with each removed entry replaced by a placeholder form), to
a prover: ``prover(cases) -> one bool per case``. The pages of one subset
go to it in batches of at most :data:`PROOF_BATCH_BYTES` of slices and
:data:`PROOF_PIXEL_BUDGET` of image pixels, one job per batch, so the
calling process holds one batch of slices at a time. A job that fails ends
the proof of the subset: no further job starts, and each page not yet
proved keeps everything. The job function is :func:`prove_cases`; it renders each
slice three times at :data:`PROOF_SIZE_PX` pixels on its long side (the
placeholders empty, then painting the whole plane black, then white) and
needs three identical rasters. The renders decode the page's images, so
the prover runs the job in a worker process with a memory cap and a
timeout, never in the parent (:mod:`hankpdf.sandbox.prover`; compress()
and the CLI pass it). The job has a pixel budget over every image of every
case (:data:`PROOF_PIXEL_BUDGET`) and a time budget
(:data:`PROOF_TIME_BUDGET_S`); a case past either is not proved. With no
prover, or when it says False, raises, times out or is killed, a page
keeps everything.

The last check does not trust the pruning: after it, a kept page that can
still reach, through any resource dictionary at any depth, an image stream
that the walk of no kept page saw drawn is counted in
:attr:`SubsetStats.pages_kept_whole`.
"""

from __future__ import annotations

import io
import time
import zlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Final

import pikepdf
from pikepdf._core import StreamParser

from hankpdf._limits import MAX_BOMB_PIXELS
from hankpdf.engine._numbers import bounded_int
from hankpdf.engine._save import save_pdf
from hankpdf.engine.page_size import pdfium_page_size

ObjGen = tuple[int, int]

#: The long side of a proof render, in pixels.
PROOF_SIZE_PX: Final = 256
_STAND_IN_EXTENT: Final = 100_000

# Read budgets per page (decoded bytes, parser tokens, streams). Measured
# 2026-11-12 on all 302 pages of the seven public corpus files with this
# reader: at most 861,289 decoded bytes, 150,209 tokens and 39 streams on
# one page (the USGS photo book), and no page was unreadable. The budgets
# are 78, 53 and 256 times above those numbers.
MAX_DECODED_BYTES: Final = 64 * 1024 * 1024
MAX_TOKENS: Final = 8_000_000
MAX_STREAMS: Final = 10_000

# Errors that mean a stream or one of its objects is malformed.
_READ_ERRORS: Final = (
    pikepdf.PdfError,
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    AttributeError,
    OverflowError,
    NotImplementedError,
    RecursionError,
    zlib.error,
)


@dataclass(frozen=True)
class ReadBudgets:
    """The bounds of the name walk of one page."""

    max_decoded_bytes: int = MAX_DECODED_BYTES
    max_tokens: int = MAX_TOKENS
    max_streams: int = MAX_STREAMS


@dataclass
class SubsetStats:
    """What the pruning did, summed over the kept pages of a subset."""

    pages_pruned: int = 0
    xobjects_removed: int = 0
    # Kept pages whose resources stay whole: a stream could not be read, or
    # the proof render failed. Shared resources of removed pages may remain.
    pages_kept_whole: int = 0
    # The pages that needed a proof, the pages that were proved, and the
    # jobs that the prover ran for them (one job per batch).
    proof_cases: int = 0
    pages_proved: int = 0
    proof_jobs: int = 0
    # Entries of nested /XObject dictionaries: removed (after a proof), and
    # removed for the proof and then put back (a proof failed).
    nested_removed: int = 0
    nested_restored: int = 0
    # Subsets in which no nested dictionary was changed because a kept page
    # was not walked completely.
    nested_blocked: int = 0
    # The largest decoded bytes, tokens and streams of one page (for the budgets).
    max_page_decoded: int = 0
    max_page_tokens: int = 0
    max_page_streams: int = 0


class _UnreadableError(Exception):
    """A stream cannot be read completely within the rules."""


class _DoNames(StreamParser):
    """Collect the name operand of each ``Do`` operator, within a token budget."""

    def __init__(self, walk: _Walk) -> None:
        super().__init__()
        self._walk = walk
        self._last: object = None

    def handle_object(self, obj: object, offset: int, length: int) -> None:  # noqa: ARG002
        walk = self._walk
        walk.tokens += 1
        if walk.tokens > walk.budgets.max_tokens:
            raise _UnreadableError
        if isinstance(obj, pikepdf.Operator):
            if str(obj) == "Do" and isinstance(self._last, pikepdf.Name):
                walk.names.add(str(self._last))
            self._last = None
        else:
            self._last = obj

    def handle_eof(self) -> None:
        self._last = None


@dataclass
class _Walk:
    budgets: ReadBudgets
    scratch: pikepdf.Pdf
    names: set[str] = field(default_factory=set)
    decoded: int = 0
    tokens: int = 0
    streams: int = 0
    xobject_dicts: list[pikepdf.Dictionary] = field(default_factory=list)
    # One flag per entry of xobject_dicts: True when a content stream other
    # than the page content can use the dictionary (a form, a pattern, a
    # soft mask, a Type 3 glyph), so a private copy of the page resources
    # does not take it out of the page's reach.
    xobject_nested: list[bool] = field(default_factory=list)
    _xobject_index: dict[ObjGen, int] = field(default_factory=dict)
    seen: set[ObjGen] = field(default_factory=set)
    resolved: set[tuple[int, str]] = field(default_factory=set)
    pending: list[pikepdf.Stream] = field(default_factory=list)
    # Image streams that a collected name resolves to: the images seen drawn.
    drawn: set[ObjGen] = field(default_factory=set)

    def decode(self, stream: object) -> bytes:
        """Decode one content stream: no filter or one Flate, within the byte budget."""
        if not isinstance(stream, pikepdf.Stream) or stream.get("/DecodeParms") is not None:
            raise _UnreadableError
        filt = stream.get("/Filter")
        if isinstance(filt, pikepdf.Array) and len(filt) == 1:
            filt = filt[0]
        remaining = self.budgets.max_decoded_bytes - self.decoded
        raw = stream.read_raw_bytes()
        if filt is None:
            data = raw
        elif filt == pikepdf.Name.FlateDecode:
            inflater = zlib.decompressobj()
            data = inflater.decompress(raw, max(0, remaining) + 1)
            if len(data) <= remaining and not inflater.eof:
                raise _UnreadableError  # cut or corrupt: qpdf would repair it
        else:
            raise _UnreadableError
        if len(data) > remaining:
            raise _UnreadableError
        self.decoded += len(data)
        return data

    def parse(self, data: bytes) -> None:
        if data:
            pikepdf.Object._parse_stream(  # noqa: SLF001 - the streaming parser
                self.scratch.make_stream(data), _DoNames(self)
            )

    def walk_stream(self, stream: pikepdf.Stream) -> None:
        og = stream.objgen
        if og != (0, 0):
            if og in self.seen:
                return
            self.seen.add(og)
        self.streams += 1
        if self.streams > self.budgets.max_streams:
            raise _UnreadableError
        self.parse(self.decode(stream))
        self.add_resources(stream.get("/Resources"), nested=True)

    def add_resources(self, res: object, *, nested: bool) -> None:
        """Register a resource dictionary: its XObjects, patterns, soft masks, Type 3 glyphs.

        ``nested`` is False only for the page's own resources.
        """
        if not isinstance(res, pikepdf.Dictionary):
            return
        og = res.objgen
        if og != (0, 0):
            if og in self.seen:
                if nested and og in self._xobject_index:
                    self.xobject_nested[self._xobject_index[og]] = True
                return
            self.seen.add(og)
        xobjects = res.get("/XObject")
        if isinstance(xobjects, pikepdf.Dictionary):
            if og != (0, 0):
                self._xobject_index[og] = len(self.xobject_dicts)
            self.xobject_dicts.append(xobjects)
            self.xobject_nested.append(nested)
        streams, font_resources = _content_of_resources(res)
        self.pending.extend(streams)
        for font_res in font_resources:
            self.add_resources(font_res, nested=True)

    def resolve(self) -> None:
        """Queue every form that a collected name names in a known ``/XObject`` dictionary."""
        for k, xobjects in enumerate(self.xobject_dicts):
            for name in sorted(self.names):
                if (k, name) in self.resolved:
                    continue
                self.resolved.add((k, name))
                obj = xobjects.get(name)
                if isinstance(obj, pikepdf.Stream) and obj.get("/Subtype") == "/Form":
                    self.pending.append(obj)
                elif isinstance(obj, pikepdf.Stream) and obj.get("/Subtype") == "/Image":
                    self.drawn.add(obj.objgen)


def _copy(obj: pikepdf.Dictionary) -> pikepdf.Dictionary:
    """Return a new direct dictionary with the same entries (values are shared)."""
    return pikepdf.Dictionary({key: obj[key] for key in sorted(obj.keys())})


def _values(obj: object) -> list[object]:
    if not isinstance(obj, pikepdf.Dictionary):
        return []
    return [obj[key] for key in sorted(obj.keys())]


def _content_of_resources(res: pikepdf.Dictionary) -> tuple[list[pikepdf.Stream], list[object]]:
    """Return the content streams that a resource dictionary holds, and its Type 3 font resources.

    The streams are the tiling patterns, the soft-mask groups of
    ``/ExtGState`` and the glyph procedures of Type 3 fonts.
    """
    streams = [v for v in _values(res.get("/Pattern")) if isinstance(v, pikepdf.Stream)]
    for value in _values(res.get("/ExtGState")):
        smask = value.get("/SMask") if isinstance(value, pikepdf.Dictionary) else None
        group = smask.get("/G") if isinstance(smask, pikepdf.Dictionary) else None
        if isinstance(group, pikepdf.Stream):
            streams.append(group)
    font_resources: list[object] = []
    for value in _values(res.get("/Font")):
        if isinstance(value, pikepdf.Dictionary) and value.get("/Subtype") == "/Type3":
            procs = _values(value.get("/CharProcs"))
            streams.extend(v for v in procs if isinstance(v, pikepdf.Stream))
            font_resources.append(value.get("/Resources"))
    return streams, font_resources


def _appearance_streams(page: pikepdf.Page) -> list[pikepdf.Stream]:
    annots = page.obj.get("/Annots")
    if not isinstance(annots, pikepdf.Array):
        return []
    found: list[pikepdf.Stream] = []
    for k in range(len(annots)):
        annot = annots[k]
        ap = annot.get("/AP") if isinstance(annot, pikepdf.Dictionary) else None
        if not isinstance(ap, pikepdf.Dictionary):
            continue
        for key in ("/N", "/R", "/D"):
            value = ap.get(key)
            if isinstance(value, pikepdf.Stream):
                found.append(value)
            else:
                found.extend(v for v in _values(value) if isinstance(v, pikepdf.Stream))
    return found


def _walk_page(
    page: pikepdf.Page, budgets: ReadBudgets | None, stats: SubsetStats | None
) -> _Walk | None:
    """Walk every content stream that can reach ``page``'s resources; None when unknown."""
    with pikepdf.new() as scratch:
        walk = _Walk(budgets=budgets or ReadBudgets(), scratch=scratch)
        try:
            contents = page.obj.get("/Contents")
            parts = (
                [contents[k] for k in range(len(contents))]
                if isinstance(contents, pikepdf.Array)
                else ([] if contents is None else [contents])
            )
            for part in parts:
                walk.parse(walk.decode(part))
            walk.add_resources(page.obj.get("/Resources"), nested=False)
            walk.pending.extend(_appearance_streams(page))
            walk.resolve()
            while walk.pending:
                walk.walk_stream(walk.pending.pop())
                walk.resolve()
        except (_UnreadableError, *_READ_ERRORS):
            return None
        finally:
            if stats is not None:
                stats.max_page_decoded = max(stats.max_page_decoded, walk.decoded)
                stats.max_page_tokens = max(stats.max_page_tokens, walk.tokens)
                stats.max_page_streams = max(stats.max_page_streams, walk.streams)
        if scratch.get_warnings():
            return None  # qpdf recovered from a syntax error: the rest of a stream is lost
        return walk


def used_xobject_names(
    page: pikepdf.Page, budgets: ReadBudgets | None = None, stats: SubsetStats | None = None
) -> frozenset[str] | None:
    """Return every name that a ``Do`` operator reachable from ``page`` uses; None when unknown."""
    walk = _walk_page(page, budgets, stats)
    return None if walk is None else frozenset(walk.names)


def _pixels(stream: object) -> int:
    if not isinstance(stream, pikepdf.Stream):
        return 0
    width = bounded_int(stream.get("/Width")) or 0
    height = bounded_int(stream.get("/Height")) or 0
    return max(0, width) * max(0, height)


def reachable_images(
    page: pikepdf.Page, *, max_dicts: int = MAX_STREAMS
) -> dict[ObjGen, int] | None:
    """Return every image stream in any ``/XObject`` dictionary that ``page`` can reach.

    The walk follows the structure, not the content: the page resources,
    the resources of every form, pattern, soft mask and Type 3 font in
    them, and the annotation appearances. The value is the pixel count of
    the image dictionary. None when more than ``max_dicts`` resource
    dictionaries are met.
    """
    found: dict[ObjGen, int] = {}
    seen: set[ObjGen] = set()
    queue: list[object] = [page.obj.get("/Resources")]
    queue += [s.get("/Resources") for s in _appearance_streams(page)]
    visited = 0
    while queue:
        res = queue.pop()
        if not isinstance(res, pikepdf.Dictionary):
            continue
        og = res.objgen
        if og != (0, 0):
            if og in seen:
                continue
            seen.add(og)
        visited += 1
        if visited > max_dicts:
            return None
        for value in _values(res.get("/XObject")):
            if not isinstance(value, pikepdf.Stream):
                continue
            if value.get("/Subtype") == "/Image":
                found[value.objgen] = _pixels(value)
            else:
                queue.append(value.get("/Resources"))
        streams, font_resources = _content_of_resources(res)
        queue += [s.get("/Resources") for s in streams]
        queue += font_resources
    return found


@dataclass(frozen=True)
class ProofCase:
    """One page to prove, as bytes only (it can cross a process boundary).

    ``slice_pdf`` is the one-page document of the pruned page, built as a
    worker slice is built. Each removed ``/XObject`` entry, of the page or
    of a nested dictionary, is there as a placeholder form that draws
    nothing and carries the key ``/HankProofPlaceholder``. ``pixels`` is
    the pixel count of every image that the slice can reach (the images
    that the job can decode), not of the source page.
    """

    slice_pdf: bytes
    pixels: int


#: A prover proves the cases of one batch in one job and returns one bool
#: per case. It may raise; then no case of the batch is proved and the
#: proof of the subset ends.
Prover = Callable[[Sequence[ProofCase]], Sequence[bool]]

#: The bounds of one proof job: the pixels of every image of every case,
#: and the time of the renders. A case past a bound is not proved, and its
#: page keeps its resources and is counted. Measured 2026-11-12 with one job
#: per public corpus file (all 302 pages as cases): the largest job had 443
#: million image pixels (the pixel budget, the decompression-bomb limit, is
#: 1.6 times that) and rendered in 3.6 s; all 302 pages rendered in 14.4 s,
#: 0.048 s a page. 60 s holds about 1,250 pages at that rate.
PROOF_PIXEL_BUDGET: Final = MAX_BOMB_PIXELS
PROOF_TIME_BUDGET_S: Final = 60.0

#: The proof slices of one job, in bytes. The calling process builds the
#: slices, and it has no memory cap, so it holds one batch at a time and
#: not every slice of the subset: with shared resources the slices of a
#: subset add up to (pages x shared bytes). Measured 2026-11-12: the proof
#: slices of all pages of one public corpus file add up to 26 MiB at most
#: (the 58-page serial set), so 64 MiB keeps each corpus file in one job. A
#: subset past this size, or past :data:`PROOF_PIXEL_BUDGET`, is proved in
#: more jobs: the number is a batch size, and no page is left out for it.
#: One slice that is larger than the batch is a batch of its own.
PROOF_BATCH_BYTES: Final = 64 * 1024 * 1024


def _render_variant(slice_pdf: bytes, gray: int | None) -> bytes:
    """Render the slice with each placeholder empty (None) or painting a grey plane."""
    from hankpdf.engine.rasterize import rasterize_page  # noqa: PLC0415 - pdfium in the job

    e = _STAND_IN_EXTENT
    with pikepdf.open(io.BytesIO(slice_pdf)) as pdf:
        if gray is not None:
            for obj in pdf.objects:
                if isinstance(obj, pikepdf.Stream) and obj.get(_PLACEHOLDER_KEY) is not None:
                    obj.write(f"{gray} g {-e} {-e} {2 * e} {2 * e} re f".encode("ascii"))
                    obj["/BBox"] = pikepdf.Array([-e, -e, e, e])
        width, height = pdfium_page_size(pdf.pages[0])
        data = save_pdf(pdf)
    dpi = PROOF_SIZE_PX * 72.0 / max(width, height)
    return rasterize_page(data, page_index=0, dpi=dpi).tobytes()


def prove_one(slice_pdf: bytes) -> bool:
    """Return True when the three proof renders of the module docstring are identical.

    A pure function of bytes. It decodes the page's images: run it where a
    memory cap and a timeout apply, never in the parent process.
    """
    renders = [_render_variant(slice_pdf, gray) for gray in (None, 0, 1)]
    return renders[0] == renders[1] == renders[2]


def prove_cases(
    cases: Sequence[ProofCase],
    *,
    pixel_budget: int = PROOF_PIXEL_BUDGET,
    time_budget_s: float = PROOF_TIME_BUDGET_S,
) -> list[bool]:
    """Prove each case in turn (:func:`prove_one`) within one pixel and one time budget.

    The job function of the prover: a pure function of bytes. A case past
    a budget, or whose renders fail, is False.
    """
    started = time.monotonic()
    pixels = 0
    results: list[bool] = []
    for case in cases:
        # A case past what is left of the pixel budget is not rendered, and
        # its pixels do not count: a later, smaller case can still be proved.
        if pixels + case.pixels > pixel_budget or time.monotonic() - started > time_budget_s:
            results.append(False)
            continue
        pixels += case.pixels
        try:
            results.append(prove_one(case.slice_pdf))
        except Exception:  # noqa: BLE001 - any render failure is "not proved"
            results.append(False)
    return results


_PLACEHOLDER_KEY: Final = "/HankProofPlaceholder"


def _placeholder(pdf: pikepdf.Pdf) -> pikepdf.Stream:
    return pdf.make_stream(
        b"",
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Form,
        BBox=pikepdf.Array([0, 0, 0, 0]),
        HankProofPlaceholder=True,
    )


#: One removed entry of a nested ``/XObject`` dictionary: (dictionary, name, value).
_NestedEntry = tuple[pikepdf.Dictionary, str, object]


def _proof_slice(
    pdf: pikepdf.Pdf,
    page: pikepdf.Page,
    pruned: pikepdf.Dictionary | None,
    removed: list[str],
    nested: list[_NestedEntry],
) -> tuple[bytes, int]:
    """Return the one-page slice of ``page`` as pruned, and the image pixels that it can reach.

    Each removed entry is a placeholder. ``pruned`` None: the page keeps its
    own resources, and only the nested entries are placeholders. The slice
    holds the page alone (no catalog entries): the name walk is static and
    does not depend on optional content, so a slice with every layer on is
    the conservative input.

    The pixels are those of the slice, not of the source page: the job
    decodes only what the slice holds. With shared resources the source
    page reaches the images of every page, and that count would put each
    case of a large document past the budget of a job, so that nothing
    was pruned (found 2026-11-12). A reach that cannot be read counts as
    past the budget.
    """
    holder = _placeholder(pdf)
    original = page.obj.get("/Resources")
    if pruned is not None:
        with_holders = _copy(pruned)
        sub = _copy(pruned["/XObject"])  # type: ignore[arg-type]
        for name in removed:
            sub[name] = holder
        with_holders["/XObject"] = sub
        page.obj["/Resources"] = with_holders
    for xobjects, name, _value in nested:
        xobjects[name] = holder
    try:
        reach = reachable_images(page)
        pixels = PROOF_PIXEL_BUDGET + 1 if reach is None else sum(reach.values())
        single = pikepdf.new()
        try:
            single.pages.append(page)
            return save_pdf(single), pixels
        finally:
            single.close()
    finally:
        if pruned is not None:
            page.obj["/Resources"] = original
        for xobjects, name, _value in nested:
            del xobjects[name]


@dataclass
class _Plan:
    page: pikepdf.Page
    # The private resources without the unused entries of the page's own
    # /XObject dictionary; None when that dictionary loses nothing.
    pruned: pikepdf.Dictionary | None
    removed: list[str]


@dataclass
class _Pages:
    """The result of the walk of every kept page (:func:`_plan_pages`)."""

    plans: list[_Plan]
    walks: dict[int, _Walk]
    # Pages that can reach an image and whose walk did not complete.
    whole: set[int]
    # True when every kept page was walked completely (with or without images).
    all_walked: bool


def _plan_pages(pdf: pikepdf.Pdf, budgets: ReadBudgets | None, out: SubsetStats) -> _Pages:
    """Walk every page; plan the pruning of the page's own ``/XObject`` dictionary.

    A page that can reach no image is walked too: its names decide what a
    nested dictionary keeps. Its own dictionary is not pruned (it holds no
    image to lose), and a failed walk of such a page is not counted.
    """
    result = _Pages(plans=[], walks={}, whole=set(), all_walked=True)
    for k, page in enumerate(pdf.pages):
        reach = reachable_images(page)
        walk = None if reach is None else _walk_page(page, budgets, out)
        if walk is None:
            result.all_walked = False
            if reach != {}:
                result.whole.add(k)
            continue
        result.walks[k] = walk
        resources = page.obj.get("/Resources")
        xobjects = resources.get("/XObject") if isinstance(resources, pikepdf.Dictionary) else None
        removed: list[str] = []
        pruned = None
        if reach and isinstance(xobjects, pikepdf.Dictionary):
            names = sorted(xobjects.keys())
            removed = [n for n in names if n not in walk.names]
        if removed:
            pruned = _copy(resources)  # type: ignore[arg-type]
            pruned["/XObject"] = pikepdf.Dictionary(
                {n: xobjects[n] for n in names if n in walk.names}  # type: ignore[index]
            )
        result.plans.append(_Plan(page, pruned, removed))
    return result


def _remove_nested(pages: _Pages, out: SubsetStats) -> list[_NestedEntry]:
    """Remove each entry that no kept page can name from every nested ``/XObject`` dictionary.

    The dictionaries are the ones that the walks met through a stream other
    than the page content (a form, a pattern, a soft mask, a Type 3 glyph).
    A page dictionary that such a stream also uses (a form whose
    ``/Resources`` is the page resources) is one of them. An
    entry stays when its name is in the names of ANY kept page, so the rule
    holds for a dictionary that several pages share and for the pdfium
    fallback to the page resources. Nothing is removed unless every kept
    page was walked completely. Return the removed entries, so that a failed
    proof can put each one back.
    """
    if not pages.walks:
        return []
    if not pages.all_walked:
        out.nested_blocked += 1
        return []
    names: set[str] = set().union(*(w.names for w in pages.walks.values()))
    removed: list[_NestedEntry] = []
    for walk in pages.walks.values():
        for xobjects, is_nested in zip(walk.xobject_dicts, walk.xobject_nested, strict=True):
            if not is_nested:
                continue  # the page's own dictionary: _plan_pages prunes a private copy
            # A key that another handle of the same dictionary already removed
            # is not in this list: each entry is removed and recorded once.
            for name in sorted(xobjects.keys()):
                if name not in names:
                    removed.append((xobjects, name, xobjects[name]))
                    del xobjects[name]
    return removed


def _run_prover(prover: Prover, cases: list[ProofCase]) -> list[bool] | None:
    """Run one proof job. None means the job failed: it raised or gave a wrong count."""
    try:
        got = [v is True for v in prover(cases)]
    except Exception:  # noqa: BLE001 - a failed, killed or timed-out job proves nothing
        return None
    return got if len(got) == len(cases) else None


def _prove(
    prover: Prover | None,
    pdf: pikepdf.Pdf,
    plans: list[_Plan],
    nested: list[_NestedEntry],
    out: SubsetStats,
) -> list[bool]:
    """Return one verdict per plan; anything but a True from the prover is False.

    The slices go to the prover in batches of at most
    :data:`PROOF_BATCH_BYTES` and :data:`PROOF_PIXEL_BUDGET`, one job per
    batch, so the calling process holds one batch of slices at a time. A
    job that fails (it raises, or gives a wrong count) ends the proof: no
    further job starts, and every page not yet proved is False. So a
    failure costs the time of one job, whatever the size of the subset.
    """
    out.proof_cases += len(plans)
    if prover is None:
        return [False] * len(plans)
    verdicts: list[bool] = []
    batch: list[ProofCase] = []
    size = pixels = 0
    alive = True

    def flush() -> None:
        nonlocal batch, size, pixels, alive
        if not batch:
            return
        got = None
        if alive:
            out.proof_jobs += 1
            got = _run_prover(prover, batch)
        if got is None:
            alive = False
            got = [False] * len(batch)
        verdicts.extend(got)
        batch, size, pixels = [], 0, 0

    for plan in plans:
        if not alive:
            verdicts.append(False)  # no slice is built after a failed job
            continue
        slice_pdf, slice_pixels = _proof_slice(pdf, plan.page, plan.pruned, plan.removed, nested)
        case = ProofCase(slice_pdf=slice_pdf, pixels=slice_pixels)
        over_bytes = size + len(case.slice_pdf) > PROOF_BATCH_BYTES
        over_pixels = pixels + case.pixels > PROOF_PIXEL_BUDGET
        if batch and (over_bytes or over_pixels):
            flush()
        batch.append(case)
        size += len(case.slice_pdf)
        pixels += case.pixels
    flush()
    return verdicts


def _kept_whole(pdf: pikepdf.Pdf, walks: dict[int, _Walk], whole: set[int]) -> set[int]:
    """The last check, which does not trust the pruning (module docstring).

    An image that the walk of some kept page saw drawn is data of a kept
    page, so a page that can reach it is not counted for it. Every other
    image that a page can reach counts the page.
    """
    out = set(whole)
    drawn: set[ObjGen] = set().union(*(w.drawn for w in walks.values()))
    for k, page in enumerate(pdf.pages):
        if k in out:
            continue
        reach = reachable_images(page)
        if reach is None or any(og not in drawn for og in reach):
            out.add(k)
    return out


def prune_kept_pages(
    pdf: pikepdf.Pdf,
    *,
    prover: Prover | None = None,
    budgets: ReadBudgets | None = None,
    stats: SubsetStats | None = None,
) -> SubsetStats:
    """Give each page of ``pdf`` private resources without the XObjects it cannot use.

    Call it on a document whose other pages were removed. ``prover`` proves
    the pruned pages, one job per batch (:func:`prove_cases` in a capped
    worker process). Without a prover, or when it raises or says False, a page
    keeps everything; such a page, and a page that can still reach an image
    that its walk did not see drawn, is counted in ``pages_kept_whole``.
    """
    out = stats if stats is not None else SubsetStats()
    pages = _plan_pages(pdf, budgets, out)
    # With no prover nothing can be proved: change nothing at all.
    nested = _remove_nested(pages, out) if prover is not None else []
    # The nested entries are out of the open document from here until the
    # proof ends. Whatever happens in between (a slice that cannot be
    # saved, an interrupt), they go back unless every page was proved.
    nested_proved = False
    try:
        # A nested change needs every kept page in the proof (module
        # docstring); otherwise only the pages that lose an entry of their
        # own dictionary.
        plans = pages.plans if nested else [p for p in pages.plans if p.removed]
        verdicts = _prove(prover, pdf, plans, nested, out)
        nested_proved = bool(nested) and bool(verdicts) and all(verdicts)
    finally:
        if nested and not nested_proved:
            # Pruning without a proof never happens: put every entry back.
            for xobjects, name, value in reversed(nested):
                xobjects[name] = value
            out.nested_restored += len(nested)
    out.pages_proved += sum(verdicts)
    if nested_proved:
        out.nested_removed += len(nested)
        out.xobjects_removed += len(nested)
    for plan, proved in zip(plans, verdicts, strict=True):
        if proved and plan.pruned is not None:
            plan.page.obj["/Resources"] = plan.pruned
            out.pages_pruned += 1
            out.xobjects_removed += len(plan.removed)
    out.pages_kept_whole += len(_kept_whole(pdf, pages.walks, pages.whole))
    return out
