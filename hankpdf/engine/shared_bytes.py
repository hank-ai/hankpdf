"""The stream bytes that a page shares with other pages (parent only).

The worker of a page sees a one-page slice of the source. The slice holds
every object that the page reaches, also the fonts, template images and
form XObjects that other pages reach too. In the output those shared
objects stay once whatever this page becomes, so they are not a cost of
keeping this page. :func:`page_shared_bytes` returns, for each selected
page, the raw stream bytes reachable from the page that at least one other
selected page also reaches. The worker subtracts them from the slice size
when it compares the kept page (in place or verbatim) with the rebuilt
page (hankpdf/__init__.py, candidate choice and size guard).

The same walk gives :func:`page_reach`: an index from each image object to
the pages that reach it, for a page that keeps its content and for a
rebuilt page. The in-place path changes a shared image only when every
page that reaches it accepted the change (``inplace.veto_unaccepted``).

The walk is iterative and reads dictionaries and arrays only: it never
decodes a stream. From each page it follows every indirect reference, with
these limits:

- it does not follow a ``/Parent`` entry (the page tree, a field
  hierarchy), and it does not enter another page or page-tree node (a link
  destination or an annotation's ``/P`` names another page); the page's
  inherited ``/Resources`` are a start point;
- each indirect object is read once for the whole document: the set of
  streams that an object reaches is computed once (strongly connected
  components, so a reference cycle is one node) and shared by every page
  that reaches the object;
- one budget of entry reads for the whole document,
  :data:`SHARED_WALK_MAX_ENTRIES`, and one budget of set entries,
  :data:`SHARED_WALK_MAX_SET_ENTRIES`. When the walk uses up a budget, or
  raises any error on a damaged object, the result is None (unknown) for
  every page.

The size of a stream is its ``/Length`` entry when that is a non-negative
integer, else the length of its raw bytes.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Final

import pikepdf
from pikepdf import ObjectType

from hankpdf.engine._numbers import bounded_int
from hankpdf.engine.sanitize import resolve_inherited

#: Dictionary and array entries read in the whole walk. Each object is
#: read once, so a document needs about as many entries as its objects
#: hold, not that many per page. Measured 2026-11-12: the seven public
#: corpus files need 1,494 to 39,888 entries (12 to 102 ms); a generated
#: hostile document (2,000 pages of 300 objects each) used up 500,000
#: entries in 9.1 s, about 18 microseconds per entry with the component
#: work. This budget bounds the parent-side time at about 5 s.
SHARED_WALK_MAX_ENTRIES: Final = 250_000
#: Stream entries over all the reach sets. A chain of streams, each one
#: reaching the next, makes sets whose total size grows as the square of
#: its length; this bound stops it.
SHARED_WALK_MAX_SET_ENTRIES: Final = 2_000_000

_PAGE_TYPES: Final = frozenset({"/Page", "/Pages"})
_CONTAINERS: Final = (ObjectType.dictionary, ObjectType.array, ObjectType.stream)

ObjGen = tuple[int, int]


class _BudgetExceededError(Exception):
    """The walk used up one of its budgets."""


class _Walk:
    """One walk of the document: the reach set of each indirect object, once."""

    def __init__(self, max_entries: int, max_set_entries: int) -> None:
        self.entries_left = max_entries
        self.set_entries_left = max_set_entries
        self.sizes: dict[ObjGen, int] = {}  # streams only
        self.images: set[ObjGen] = set()  # streams with /Subtype /Image
        self.succ: dict[ObjGen, list[ObjGen]] = {}
        self.objects: dict[ObjGen, pikepdf.Object] = {}
        self.comp: dict[ObjGen, int] = {}
        self.comp_reach: list[frozenset[ObjGen]] = []
        self._index: dict[ObjGen, int] = {}
        self._low: dict[ObjGen, int] = {}
        self._on_stack: set[ObjGen] = set()
        self._stack: list[ObjGen] = []

    def _entries(self, obj: pikepdf.Object) -> Iterator[tuple[str | None, object]]:
        kind = obj._type_code  # noqa: SLF001 - the cheap type test of pikepdf
        if kind == ObjectType.stream:
            yield from obj.stream_dict.items()
        elif kind == ObjectType.dictionary:
            yield from obj.items()
        elif kind == ObjectType.array:
            for k in range(len(obj)):
                yield None, obj[k]

    def children(
        self,
        obj: pikepdf.Object,
        extra: pikepdf.Object | None = None,
        *,
        skip: frozenset[str] = frozenset(),
    ) -> list[ObjGen]:
        """Return the indirect objects that ``obj`` names (direct parts read inline).

        ``obj`` (the start object, a page too) is always read itself, less
        its keys in ``skip``. The optional ``extra`` (a page's inherited
        ``/Resources``) is read inline when it is direct, and is a child
        when it is indirect.
        """
        found: list[ObjGen] = []
        pending: list[pikepdf.Object] = []
        self._read(obj, found, pending, skip)
        if extra is not None:
            if extra.is_indirect:
                self._add(extra, found)
            else:
                self._read(extra, found, pending)
        while pending:
            # Only direct containers are pending: an indirect one is a child.
            self._read(pending.pop(), found, pending)
        return found

    def _read(
        self,
        current: pikepdf.Object,
        found: list[ObjGen],
        pending: list[pikepdf.Object],
        skip: frozenset[str] = frozenset(),
    ) -> None:
        """Read the entries of one container: indirect ones are children, direct ones pend."""
        for key, value in self._entries(current):
            self.entries_left -= 1
            if self.entries_left < 0:
                raise _BudgetExceededError
            if key == "/Parent" or key in skip or not isinstance(value, pikepdf.Object):
                continue
            if value._type_code not in _CONTAINERS:  # noqa: SLF001
                continue
            if value.is_indirect:
                self._add(value, found)
            else:
                pending.append(value)

    def _add(self, value: pikepdf.Object, found: list[ObjGen]) -> None:
        if value._type_code == ObjectType.dictionary:  # noqa: SLF001
            kind = value.get("/Type")
            if kind is not None and str(kind) in _PAGE_TYPES:
                return  # another page or a page-tree node
        og = value.objgen
        self.objects.setdefault(og, value)
        found.append(og)

    def _expand(self, og: ObjGen) -> list[ObjGen]:
        if og not in self.succ:
            obj = self.objects[og]
            if obj._type_code == ObjectType.stream:  # noqa: SLF001
                self.sizes[og] = _stream_size(obj)
                if obj.stream_dict.get("/Subtype") == "/Image":
                    self.images.add(og)
            self.succ[og] = self.children(obj)
        return self.succ[og]

    def reach(self, root: ObjGen) -> frozenset[ObjGen]:
        """Return the streams reachable from ``root`` (iterative Tarjan SCC)."""
        if root not in self._index:
            self._strongconnect(root)
        return self.comp_reach[self.comp[root]]

    def _strongconnect(self, start: ObjGen) -> None:
        counter = len(self._index)
        self._index[start] = self._low[start] = counter
        self._stack.append(start)
        self._on_stack.add(start)
        work: list[tuple[ObjGen, Iterator[ObjGen]]] = [(start, iter(self._expand(start)))]
        while work:
            node, successors = work[-1]
            descended = False
            for nxt in successors:
                if nxt not in self._index:
                    counter = len(self._index)
                    self._index[nxt] = self._low[nxt] = counter
                    self._stack.append(nxt)
                    self._on_stack.add(nxt)
                    work.append((nxt, iter(self._expand(nxt))))
                    descended = True
                    break
                if nxt in self._on_stack:
                    self._low[node] = min(self._low[node], self._index[nxt])
            if descended:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                self._low[parent] = min(self._low[parent], self._low[node])
            if self._low[node] == self._index[node]:
                self._close_component(node)

    def _close_component(self, head: ObjGen) -> None:
        members: list[ObjGen] = []
        while True:
            og = self._stack.pop()
            self._on_stack.discard(og)
            members.append(og)
            if og == head:
                break
        cid = len(self.comp_reach)
        for og in members:
            self.comp[og] = cid
        reach: set[ObjGen] = {og for og in members if og in self.sizes}
        for og in members:
            for nxt in self.succ[og]:
                other = self.comp[nxt]
                if other != cid:
                    reach |= self.comp_reach[other]
        self.set_entries_left -= len(reach)
        if self.set_entries_left < 0:
            raise _BudgetExceededError
        self.comp_reach.append(frozenset(reach))


def _stream_size(obj: pikepdf.Object) -> int:
    # bounded_int: a /Length written as a real with a million digits must not
    # cost seconds here (None means "not a usable integer": measure the bytes).
    number = bounded_int(obj.stream_dict.get("/Length"))
    size = number if number is not None else -1
    return size if size >= 0 else len(obj.read_raw_bytes())


#: The page keys that a rebuilt page loses (its new content and resources
#: replace /Contents and /Resources; hankpdf.engine.assembly drops the
#: others). What a rebuilt page reaches through its other keys (its
#: annotations, say) stays in the output.
REBUILT_PAGE_LOST_KEYS: Final = frozenset(
    {"/Contents", "/Resources", "/Thumb", "/PieceInfo", "/StructParents", "/Group"}
)


@dataclass(frozen=True)
class PageReach:
    """What each selected page reaches (the result of :func:`page_reach`)."""

    #: {page index: the stream bytes that the page shares with another selected page}
    shared_bytes: dict[int, int]
    # Only image streams can contribute to in-place savings.
    shared_image_bytes: dict[int, int]
    #: {image object: the pages that reach it when they keep their content},
    #: or None when the index went past IMAGE_REACH_MAX_ENTRIES (unknown).
    kept: dict[ObjGen, frozenset[int]] | None
    #: {image object: the pages that still reach it when they are rebuilt}
    rebuilt: dict[ObjGen, frozenset[int]] | None

    def pages_reaching(self, og: ObjGen, rebuilt_pages: set[int] | frozenset[int]) -> set[int]:
        """Return the pages that reach image ``og`` in the output.

        A page in ``rebuilt_pages`` counts with what its kept keys reach;
        every other page with all that it reaches. The cost is the number
        of pages that reach ``og``, not the number of pages. Raises
        ValueError when the index is unknown.
        """
        if self.kept is None or self.rebuilt is None:
            msg = "the image reach is unknown"
            raise ValueError(msg)
        kept = {p for p in self.kept.get(og, ()) if p not in rebuilt_pages}
        return kept | {p for p in self.rebuilt.get(og, ()) if p in rebuilt_pages}


#: The image reach index (:class:`PageReach`) holds at most this many
#: (image, page) entries in all; past it the index is unknown (None) and
#: the in-place path changes no shared image. The same bound as the reach
#: sets of the walk (SHARED_WALK_MAX_SET_ENTRIES). Building and reading the
#: index costs time in proportion to its entries (a scan of
#: every page for every image cost pages x images).
IMAGE_REACH_MAX_ENTRIES: Final = SHARED_WALK_MAX_SET_ENTRIES


def _invert(
    per_page: dict[int, frozenset[ObjGen]], images: set[ObjGen], budget: list[int]
) -> dict[ObjGen, frozenset[int]] | None:
    """Return {image: pages} from {page: objects}, or None past the entry budget."""
    index: dict[ObjGen, set[int]] = {}
    for page, objects in per_page.items():
        for og in objects:
            if og not in images:
                continue
            budget[0] -= 1
            if budget[0] < 0:
                return None
            index.setdefault(og, set()).add(page)
    return {og: frozenset(pages) for og, pages in index.items()}


def page_reach(
    pdf: pikepdf.Pdf,
    indices: Sequence[int],
    *,
    max_entries: int = SHARED_WALK_MAX_ENTRIES,
    max_set_entries: int = SHARED_WALK_MAX_SET_ENTRIES,
) -> PageReach | None:
    """Return what each page of ``indices`` reaches, or None when that is unknown.

    One walk gives three results: the shared stream bytes of each page (a
    stream is shared when at least two of the pages reach it), and the
    image objects that each page reaches, once for a page that keeps its
    content and once for a rebuilt page (without the keys of
    :data:`REBUILT_PAGE_LOST_KEYS`). The in-place path changes a shared
    image only when every page that reaches it accepted the change
    (``inplace.veto_unaccepted``). None means unknown: a budget ran out or
    an object could not be read.
    """
    walk = _Walk(max_entries, max_set_entries)
    per_page: dict[int, frozenset[ObjGen]] = {}
    rebuilt: dict[int, frozenset[ObjGen]] = {}
    try:
        for i in indices:
            page = pdf.pages[i]
            inherited = resolve_inherited(page, "/Resources")
            direct = inherited if inherited is not None and not inherited.is_indirect else None
            reached: set[ObjGen] = set()
            if inherited is not None and inherited.is_indirect:
                walk.objects.setdefault(inherited.objgen, inherited)
                reached |= walk.reach(inherited.objgen)
            for og in walk.children(page.obj, direct):
                reached |= walk.reach(og)
            per_page[i] = frozenset(reached)
            kept_keys: set[ObjGen] = set()
            for og in walk.children(page.obj, skip=REBUILT_PAGE_LOST_KEYS):
                kept_keys |= walk.reach(og)
            rebuilt[i] = frozenset(og for og in kept_keys if og in walk.images)
    except Exception:  # noqa: BLE001 - walk of untrusted input: any failure is "unknown"
        # A damaged or hostile object can make pikepdf raise any error
        # (PdfError, RuntimeError, KeyError, IndexError, AttributeError,
        # ...); none may abort a compress() that works without the walk.
        # None means unknown, and every caller then takes its safe side.
        return None
    reach_count: Counter[ObjGen] = Counter()
    for streams in per_page.values():
        reach_count.update(streams)
    budget = [IMAGE_REACH_MAX_ENTRIES]
    kept_index = _invert(per_page, walk.images, budget)
    rebuilt_index = None if kept_index is None else _invert(rebuilt, walk.images, budget)
    return PageReach(
        shared_bytes={
            i: sum(walk.sizes[og] for og in streams if reach_count[og] >= 2)  # noqa: PLR2004
            for i, streams in per_page.items()
        },
        shared_image_bytes={
            i: sum(walk.sizes[og] for og in streams if og in walk.images and reach_count[og] > 1)
            for i, streams in per_page.items()
        },
        kept=None if rebuilt_index is None else kept_index,
        rebuilt=rebuilt_index,
    )


def page_shared_bytes(
    pdf: pikepdf.Pdf,
    indices: Sequence[int],
    *,
    max_entries: int = SHARED_WALK_MAX_ENTRIES,
    max_set_entries: int = SHARED_WALK_MAX_SET_ENTRIES,
) -> dict[int, int] | None:
    """Return {page index: shared stream bytes} for the pages ``indices``, or None.

    A stream is shared when at least two of the pages reach it. None means
    unknown: a budget ran out or an object could not be read.
    """
    reach = page_reach(pdf, indices, max_entries=max_entries, max_set_entries=max_set_entries)
    return None if reach is None else reach.shared_bytes
