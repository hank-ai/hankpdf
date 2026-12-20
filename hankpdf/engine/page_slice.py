"""One-page slices that draw what the whole document draws (parent only).

``compress()`` gives each page worker a one-page PDF (a slice): a new
document with a new catalog and only the page. Before 0.4.1 the slice lost
every catalog entry. The catalog ``/OCProperties`` (optional content, or
"layers") changes how pdfium draws a page, so a layer that the document
hides was visible in the slice. A rebuilt page then showed hidden content,
and the checks did not see it because they render the same slice.

:class:`PageSlicer` makes the slice and puts into it exactly the catalog
entries that change the drawing of the page. It decodes no stream and opens
nothing with pdfium.

The result of the experiment
----------------------------

Measured 2026-11-12 with pdfium 149.0.7802.0 (pypdfium2 5.7.1) and pikepdf
10.5.1 (libqpdf 12.3.2). Each row is a hand-built document. The page of the
whole document and the page of the plain slice (``pikepdf.new()`` and
``pages.append``) were rendered with
:func:`hankpdf.engine.rasterize.rasterize_page`, with and without
``draw_annotations``. "Changes" is yes when the pixels differ.

==========================================================  =======  =======
Entry and shape                                             Changes  Carried
==========================================================  =======  =======
``/OCProperties /D /OFF [g]``                               yes      yes
``/D /BaseState /OFF`` (a name or the string ``(OFF)``)     yes      yes
``/D /BaseState /OFF`` with ``/ON [g]``                     no       yes
``/D /ON [g]`` alone, ``/BaseState /Unchanged``             no       yes
``/OCGs`` that does not hold g, ``/OCGs`` that is a         no       yes
reference and not an array, ``/OFF`` that is not an array
``/D /Intent /Design`` with ``/OFF [g]``: still hidden      yes      no
(pdfium ignores the ``/Intent`` of ``/D``)
``/Configs`` entry with ``/Intent`` ``/View``, ``/All`` or  yes      yes
an array with ``/View``: pdfium uses the first such entry
in place of ``/D``
``/Configs`` entry with no ``/Intent``                      no       yes
``/D /Order``, ``/RBGroups``, ``/Locked``, ``/ListMode``    no       no
``/D /AS`` (``/Event /View`` or ``/Print``)                 no       no
OCG ``/Usage /View /ViewState /OFF`` (in the OCG, which     no       (1)
the page reaches)
OCG ``/Intent /Design`` with ``/OFF [g]``: visible          no       (1)
OCG with no ``/Type``, in ``/OFF``: hidden                  yes      yes
OCMD ``/P /AllOn``, ``/AnyOff``, ``/VE [/Or ...]``          yes      yes
OCMD ``/P /AnyOn``, ``/AllOff``, ``/VE [/Not on]``          no       yes
``/OC`` on an image XObject, on a form XObject              yes      yes
an OCG reached only from the resources of a form XObject    yes      yes
nested marked content, outer group on, inner group off      yes      yes
``/OC`` on a Square annotation: pdfium draws it             no       yes
``/OC`` on a Widget annotation                              no       yes
``/AcroForm /NeedAppearances``, ``/DA``, ``/DR``, ``/Q``,   no       no
a widget whose value comes from a parent field (2)
==========================================================  =======  =======

(1) The OCG is an object that the page reaches, so the plain slice already
holds it. (2) :func:`~hankpdf.engine.rasterize.rasterize_page` draws no
``/Widget`` annotation: it opens no pdfium form environment. A widget is
not drawn in the whole document or in the slice, with or without
``/NeedAppearances``. When the renderer starts to draw form fields, do this
experiment again: ``/AcroForm`` then changes the drawing.

"Carried" is yes when the new slice holds the entry. pdfium tests whether
a group is in ``/OCGs`` by object identity (the row "``/OCGs`` that does
not hold g"). So each group in the slice's ``/OCProperties`` is the SAME
object that the page content refers to: the copy that ``pages.append``
made. The plain slice does not hold another page: qpdf stops at another
page object (an annotation ``/P``, a field ``/Kids``).

Which groups the slice holds
----------------------------

qpdf decides which objects ``pages.append`` copies into the slice, by its
own rules (it follows ``/Parent``, an annotation, any key; it stops at the
objects of the page tree). pdfium can draw any group that the slice holds.
So the slicer does not walk the page itself: it asks qpdf what it copied.
Before the copy, each group of the document's ``/OCGs`` gets a marker key
(a name with a random part, made for each slicer) with its position in
``/OCGs``. qpdf copies the marker with the object. After the copy, the
objects of the slice that hold a marker are exactly the groups that the
slice holds. The marker is removed from those copies before the slice is
saved, and from the source when the slicer closes.

The rule: EVERY group that the slice holds goes into the slice's
``/OCProperties``, with the same state as in the document. A group that
the page holds and does not draw changes nothing. So a group that is in
the slice is never left out, whatever path brought it there.

What the slice holds
--------------------

When the document has ``/OCProperties`` with an ``/OCGs`` array, and the
slice holds at least one of its groups, the slice gets a new
``/OCProperties`` with only these entries:

- ``/OCGs``: the groups that the slice holds, in the document order;
- ``/D`` and each dictionary of ``/Configs``: ``/BaseState`` (a name or a
  string), ``/ON`` and ``/OFF`` (only the groups above), and for a
  ``/Configs`` entry its ``/Intent`` (names and strings only).

Each value is a new direct object, except the groups, which are the copies
that ``pages.append`` made. So no carried entry can bring another page,
another page's content or other data into the slice. The page "uses
optional content" when the slice holds at least one group. No other
catalog entry is carried: the table shows that none changes the drawing.

References that qpdf drops
--------------------------

``pages.append`` does not copy a node of the page tree other than the page
itself, nor an object that claims ``/Type /Page`` or ``/Pages``, nor what
sits behind such a dictionary: the reference is gone from the slice.
pdfium does not care about that ``/Type``: an OCMD that claims
``/Type /Page`` is still an OCMD, and a resource dictionary that claims
``/Type /Pages`` is still used. So the slicer does not predict
the drops: it observes them. After ``pages.append`` it walks the source
page and its copy in lockstep, and records each place where the source
holds an object and the copy holds nothing or null (a drop). A reference
to a real node of the page tree (by identity: ``src.pages`` and the
``/Pages`` nodes reached from the catalog through ``/Kids``) counts as a
drop too, because qpdf keeps it only in the slice of that page. qpdf
copies an object in the same way into every slice, so each source object
is compared once for the document.

A drop is harmless only when (1) its target is a real node of the page
tree, (2) its place is one of these, defined by the place in the page's
graph and never by a key name alone: the ``/P``, the ``/Dest`` ``[0]`` and
the ``/A /D [0]`` of an element of the page's own ``/Annots``, and the
``/P`` of a bead of an article thread that the page's own ``/B`` reaches;
and (3) the object that holds it is not reachable from a drawing root of
the page (its ``/Resources`` with inheritance, ``/Contents``, ``/Group``,
and every key of each annotation other than ``/P``, ``/Dest``, ``/A``,
``/Parent``, ``/Popup`` and ``/IRT``). The page's own ``/Parent`` is not
compared. Every other drop makes the slice not complete.

Observed 2026-11-12 on the 302 public corpus pages, the 21 generated
compression-class pages and the 7 scan-desync pages (330 slices):

=============================================  ======  =========
Drop position                                  Count   Harmless
=============================================  ======  =========
``/P`` of a bead (govinfo-gao-06-788.pdf)      3,820   yes
``/P`` of an annotation                        87      yes
``/A /D [0]`` of an annotation                 22      yes
``/P`` of a signature widget, and the          2 + 2   no
catalog's ``/Pages``: page 1 of the two
signed govinfo files reaches the catalog
through the field ``/V`` (``/Reference``
``/Data``), so the widget is also reached
from a drawing root
=============================================  ======  =========

So two corpus pages are not complete: page 1 of
govinfo-fr-1950-06-01.pdf and of
govinfo-serialset-09520-architect-of-the-capitol-1931.pdf. No slice holds
another page or its content: qpdf stops at each other page.

:data:`DROP_SCAN_MAX_ENTRIES` bounds the entries that the comparisons and
the walks of one document read. Measured 2026-11-12: the corpus files need
1,539 to 39,930 entries, and the slices of a file take at most 0.56 s
(with the saves). The bound is 100 times the largest measured need.

The bound of the context
------------------------

:data:`CONTEXT_MAX_ENTRIES` counts, for one document, the array elements
read from ``/OCProperties`` (``/OCGs``, ``/Configs``, ``/ON``, ``/OFF``,
``/Intent``), :data:`MARK_COST` entries for each group that gets a marker,
and each entry written into all the slices. Measured 2026-11-12: the
public corpus file with ``/OCProperties`` (govinfo-gao-06-788.pdf: one
group, 59 pages) uses 13 entries, and its one slice that holds the group
gets 54 bytes of context. A hand-built document with 20,000 groups in
``/OCGs`` and in ``/OFF`` reads and marks its context in 0.72 s; one with
100,000 groups is over the bound and stops after 0.76 s. So the bound
holds the parent-side work below about 1 s.

When a bound is used up or an object cannot be read, the slice is the
plain slice and :attr:`PageSlice.context_complete` is False. The worker
then does not rebuild the page, and does not take the in-place path
either (its checks render the same slice): the page stays verbatim (page
warning ``page-N-drawing-context-unknown-kept-verbatim``).

The context adds bytes to the slice. :attr:`PageSlice.page_bytes` is the
length of the plain slice (saved before the context is added), so the
per-page byte counts (ratio display, the candidate choice,
:mod:`hankpdf.engine.shared_bytes`) do not change: measured equal on all
330 slices above.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from types import TracebackType
from typing import Final, Self

import pikepdf

from hankpdf.engine._save import save_pdf
from hankpdf.engine.sanitize import resolve_inherited

ObjGen = tuple[int, int]

#: Context entries read, marked and written for one document (see the
#: module docstring for the measured basis).
CONTEXT_MAX_ENTRIES: Final = 250_000
#: The entries that one marker costs: pikepdf sets a key in about 27
#: microseconds and reads an array element in about 4 (measured 2026-11-12).
MARK_COST: Final = 8
#: Dictionary and array entries that the scan for dropped references reads
#: in one document (see the module docstring for the measured basis).
DROP_SCAN_MAX_ENTRIES: Final = 4_000_000


@dataclass(frozen=True)
class PageSlice:
    """The one-page PDF of a page, and what the worker must know about it."""

    #: The one-page PDF that the worker gets.
    data: bytes
    #: The length of the slice without the drawing context: the page's
    #: input bytes for every per-page count.
    page_bytes: int
    #: The slice holds at least one group of the document's ``/OCGs``.
    optional_content: bool = False
    #: False: the drawing context could not be read or is over the bound.
    #: The slice can draw the page differently from the whole document.
    context_complete: bool = True

    @property
    def context_bytes(self) -> int:
        """Return the bytes that the drawing context adds to the slice."""
        return len(self.data) - self.page_bytes


class _ContextError(Exception):
    """The context is over its bound."""


@dataclass(frozen=True)
class _Config:
    """The entries of one optional-content configuration that pdfium reads."""

    base_state: pikepdf.Object | None
    on: tuple[ObjGen, ...] | None
    off: tuple[ObjGen, ...] | None
    # None for /D (pdfium ignores it there) or when absent.
    intent: pikepdf.Object | tuple[pikepdf.Object, ...] | None


@dataclass(frozen=True)
class _Context:
    """The optional content of the document, as pdfium reads it."""

    ocgs: tuple[ObjGen, ...]
    default: _Config | None
    configs: tuple[_Config, ...] | None


#: A place in an object: the keys and array indexes from the object down.
Path = tuple[str | int, ...]


def _entries(obj: pikepdf.Object) -> list[tuple[str | int, object]]:
    """Return the (key or index, value) pairs of a dictionary, stream or array."""
    if isinstance(obj, pikepdf.Array):
        return [(k, obj[k]) for k in range(len(obj))]
    if isinstance(obj, pikepdf.Stream):
        return list(obj.stream_dict.items())
    return list(obj.items())


def _value_at(obj: pikepdf.Object, key: str | int) -> object:
    """Return ``obj[key]`` of the slice copy, or None when it is not there."""
    if isinstance(obj, pikepdf.Array):
        return obj[key] if isinstance(key, int) and key < len(obj) else None
    if isinstance(obj, pikepdf.Stream):
        return obj.stream_dict.get(key)
    if isinstance(obj, pikepdf.Dictionary) and isinstance(key, str):
        return obj.get(key)
    return None


_CONTAINERS = (pikepdf.Dictionary, pikepdf.Array, pikepdf.Stream)

#: The keys of an annotation that link to another object and are not drawn.
#: Every other key of an annotation (its /AP, its /OC, ...) is a drawing root.
_LINK_KEYS: Final = frozenset({"/P", "/Dest", "/A", "/Parent", "/Popup", "/IRT"})


@dataclass(frozen=True)
class _Compared:
    """One source object compared with its copy in a slice."""

    # Each place below the object where the source holds an object and the
    # copy holds nothing (or null): (path, the source target or None when
    # the target is direct). A reference to a node of the page tree counts
    # as a drop too: qpdf keeps it only in the slice of that very page.
    drops: tuple[tuple[Path, ObjGen | None], ...]
    # The indirect objects below it that the copy holds.
    children: tuple[ObjGen, ...]


def _position_name(src: pikepdf.Pdf, holder: ObjGen, path: Path) -> str:
    """Return a name of a drop position: the holder's /Type or /Subtype, then the path."""
    obj = src.get_object(holder)
    kind = ""
    if isinstance(obj, pikepdf.Dictionary | pikepdf.Stream):
        for key in ("/Type", "/Subtype", "/S"):
            value = obj.get(key)
            if isinstance(value, pikepdf.Name):
                kind = str(value)
                break
    steps = "".join(f"[{p}]" if isinstance(p, int) else p for p in path)
    return f"{kind or type(obj).__name__}{' ' if steps else ''}{steps}"


def _scalar(obj: object) -> pikepdf.Object | None:
    """Return a new name or string equal to ``obj``, else None."""
    if isinstance(obj, pikepdf.Name):
        return pikepdf.Name(str(obj))
    if isinstance(obj, pikepdf.String):
        return pikepdf.String(bytes(obj))
    return None


class PageSlicer:
    """Make the slices of the pages of one open source document.

    Use it as a context manager while ``src`` is open: it reads the
    document's optional content once and marks the groups; on exit it
    removes the marks from ``src``. Call :meth:`slice` for each page.
    """

    def __init__(
        self,
        src: pikepdf.Pdf,
        *,
        max_entries: int = CONTEXT_MAX_ENTRIES,
        max_scan_entries: int = DROP_SCAN_MAX_ENTRIES,
    ) -> None:
        self._src = src
        self._entries_left = max_entries
        self._failed = False
        self._context: _Context | None = None
        self._marked: list[pikepdf.Object] = []
        # A new key for each slicer: no input can hold it already.
        self._mark = f"/HankpdfSliceGroup{secrets.token_hex(8)}"
        self._scan_left = max_scan_entries
        # Source objgen -> its comparison with its copy (one per document:
        # qpdf copies an object in the same way into every slice).
        self._compared: dict[ObjGen, _Compared] = {}
        # Source objgen -> the indirect objects that it names (one per document).
        self._below: dict[ObjGen, tuple[ObjGen, ...]] = {}
        #: Every drop position seen, by name (see :meth:`drop_positions`).
        self.observed: dict[str, int] = {}
        try:
            self._tree_nodes = self._page_tree_nodes()
            self._context = self._read_context()
            if self._context is not None:
                self._mark_groups(self._context)
        except Exception:  # noqa: BLE001 - untrusted input: any error is "unreadable"
            # A damaged or hostile object can make pikepdf raise any error,
            # and a bound can run out; none may stop the run. The pages are
            # then not rebuilt.
            self._failed = True
            self._unmark()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        """Remove the marks from the source document."""
        self._unmark()

    def _unmark(self) -> None:
        for obj in self._marked:
            if self._mark in obj:
                del obj[self._mark]
        self._marked.clear()

    # -- references that qpdf drops ------------------------------------------

    def _page_tree_nodes(self) -> frozenset[ObjGen]:
        """Return the real nodes of the page tree: the pages and the /Pages nodes."""
        nodes = {page.obj.objgen for page in self._src.pages}
        stack = [self._src.Root.get("/Pages")]
        while stack:
            node = stack.pop()
            if not isinstance(node, pikepdf.Dictionary) or not node.is_indirect:
                continue
            if node.objgen in nodes and node.get("/Type") != "/Pages":
                continue  # a page (a leaf)
            if node.objgen in nodes:
                continue  # a cycle
            nodes.add(node.objgen)
            kids = node.get("/Kids")
            if isinstance(kids, pikepdf.Array):
                self._scan_left -= len(kids)
                if self._scan_left < 0:
                    raise _ContextError
                stack.extend(kids[k] for k in range(len(kids)))
        return frozenset(nodes)

    def _compare(
        self, src: pikepdf.Object, copy: pikepdf.Object, *, skip: frozenset[str] = frozenset()
    ) -> tuple[_Compared, list[tuple[ObjGen, pikepdf.Object]]]:
        """Compare ``src`` with its slice copy, in lockstep, down to indirect objects.

        Return the comparison and the (source objgen, copy) pairs of the
        indirect objects below. ``skip`` keys of ``src`` itself are not read.
        """
        drops: list[tuple[Path, ObjGen | None]] = []
        children: list[tuple[ObjGen, pikepdf.Object]] = []
        stack: list[tuple[pikepdf.Object, pikepdf.Object, Path]] = [(src, copy, ())]
        while stack:
            s_obj, c_obj, path = stack.pop()
            items = _entries(s_obj)
            self._scan_left -= len(items)
            if self._scan_left < 0:
                raise _ContextError
            for key, value in items:
                if not path and key in skip:
                    continue
                if not isinstance(value, _CONTAINERS):
                    continue  # a scalar or null: qpdf copies it as it is
                here = (*path, key)
                target = value.objgen if value.is_indirect else None
                twin = _value_at(c_obj, key)
                if target is not None and target in self._tree_nodes:
                    drops.append((here, target))  # kept only in its own slice
                elif not isinstance(twin, _CONTAINERS) or type(twin) is not type(value):
                    drops.append((here, target))
                elif target is not None:
                    children.append((target, twin))
                else:
                    stack.append((value, twin, here))
        return (
            _Compared(drops=tuple(drops), children=tuple(og for og, _ in children)),
            children,
        )

    def _page_drops(
        self, index: int, single: pikepdf.Pdf
    ) -> list[tuple[ObjGen, Path, ObjGen | None]]:
        """Return each drop under page ``index``: (holder objgen, path, target)."""
        page = self._src.pages[index].obj
        page_og = page.objgen
        # The page's own /Parent is the page tree: qpdf gives the slice its own.
        first, pending = self._compare(page, single.pages[0].obj, skip=frozenset({"/Parent"}))
        found = [(page_og, path, target) for path, target in first.drops]
        seen = {page_og}
        while pending:
            og, copy = pending.pop()
            if og in seen:
                continue
            seen.add(og)
            known = self._compared.get(og)
            if known is None:
                known, more = self._compare(self._src.get_object(og), copy)
                self._compared[og] = known
                pending.extend(more)
            else:
                # Compared in an earlier slice: its children were compared too,
                # so their copies are not needed here.
                for child in known.children:
                    if child not in self._compared:
                        raise _ContextError
                    pending.append((child, copy))
            found.extend((og, path, target) for path, target in known.drops)
        return found

    def _beads(self, page: pikepdf.Object) -> set[ObjGen]:
        """Return the beads of the article threads that the page's /B names."""
        beads: set[ObjGen] = set()
        start = page.get("/B")
        if not isinstance(start, pikepdf.Array):
            return beads
        self._scan_left -= len(start)
        stack: list[object] = [start[k] for k in range(len(start))]
        while stack:
            bead = stack.pop()
            if not isinstance(bead, pikepdf.Dictionary) or not bead.is_indirect:
                continue
            if bead.objgen in beads:
                continue
            beads.add(bead.objgen)
            self._scan_left -= 3
            if self._scan_left < 0:
                raise _ContextError
            stack.extend((bead.get("/N"), bead.get("/V")))
            thread = bead.get("/T")
            if isinstance(thread, pikepdf.Dictionary):
                stack.append(thread.get("/F"))
        return beads

    def _harmless_sites(self, index: int) -> frozenset[tuple[ObjGen, Path]]:
        """Return the places under page ``index`` where a dropped page reference is not drawn.

        Each place is defined by its position in the page's graph: the /P
        (the page of the annotation), the /Dest and the /A /D (a destination
        or an action target) of an element of the page's own /Annots; and the
        /P (the page of the bead) of each bead of an article thread that the
        page's own /B reaches (through /N, /V and the thread's /F).
        """
        page = self._src.pages[index].obj
        sites: set[tuple[ObjGen, Path]] = {(og, ("/P",)) for og in self._beads(page)}
        annots = page.get("/Annots")
        if not isinstance(annots, pikepdf.Array):
            return frozenset(sites)
        holder, base = (annots.objgen, ()) if annots.is_indirect else (page.objgen, ("/Annots",))
        for k in range(len(annots)):
            annot = annots[k]
            if not isinstance(annot, pikepdf.Dictionary):
                continue
            a_holder, a_base = (annot.objgen, ()) if annot.is_indirect else (holder, (*base, k))
            for tail in (("/P",), ("/Dest", 0), ("/A", "/D", 0)):
                sites.add((a_holder, (*a_base, *tail)))
            dest = annot.get("/Dest")
            if isinstance(dest, pikepdf.Array) and dest.is_indirect:
                sites.add((dest.objgen, (0,)))
            action = annot.get("/A")
            if isinstance(action, pikepdf.Dictionary) and action.is_indirect:
                sites.add((action.objgen, ("/D", 0)))
                d = action.get("/D")
                if isinstance(d, pikepdf.Array) and d.is_indirect:
                    sites.add((d.objgen, (0,)))
            elif isinstance(action, pikepdf.Dictionary):
                d = action.get("/D")
                if isinstance(d, pikepdf.Array) and d.is_indirect:
                    sites.add((d.objgen, (0,)))
        return frozenset(sites)

    def _drawn_drop(self, index: int, single: pikepdf.Pdf) -> bool:
        """Return True when the copy of page ``index`` dropped something that can be drawn."""
        drops = self._page_drops(index, single)
        if not drops:
            return False
        harmless = self._harmless_sites(index)
        drawing: frozenset[ObjGen] | None = None
        drawn = False
        for holder, path, target in drops:
            ok = target is not None and target in self._tree_nodes and (holder, path) in harmless
            if ok:
                # The holder must not also be reached in a drawing role (an
                # annotation that is also the /Properties dictionary, say).
                if drawing is None:
                    drawing = self._drawing_objects(index)
                ok = holder not in drawing
            name = _position_name(self._src, holder, path) + ("" if ok else " (drawn)")
            self.observed[name] = self.observed.get(name, 0) + 1
            drawn = drawn or not ok
        return drawn

    def _indirect_below(self, obj: pikepdf.Object) -> list[ObjGen]:
        """Return the indirect objects that ``obj`` names, its direct parts read inline."""
        found: list[ObjGen] = []
        stack = [obj]
        while stack:
            cur = stack.pop()
            items = _entries(cur)
            self._scan_left -= len(items)
            if self._scan_left < 0:
                raise _ContextError
            for _key, value in items:
                if not isinstance(value, _CONTAINERS):
                    continue
                if value.is_indirect:
                    found.append(value.objgen)
                else:
                    stack.append(value)
        return found

    def _drawing_roots(self, index: int) -> list[object]:
        """Return the values from which page ``index`` is drawn (see _drawing_objects)."""
        page = self._src.pages[index].obj
        roots: list[object] = [
            resolve_inherited(self._src.pages[index], "/Resources"),
            page.get("/Contents"),
            page.get("/Group"),
        ]
        annots = page.get("/Annots")
        if isinstance(annots, pikepdf.Array):
            for k in range(len(annots)):
                annot = annots[k]
                if isinstance(annot, pikepdf.Dictionary):
                    roots.extend(v for key, v in annot.items() if key not in _LINK_KEYS)
        return roots

    def _drawing_objects(self, index: int) -> frozenset[ObjGen]:
        """Return the indirect objects reachable from the drawing roots of page ``index``.

        The roots: the page's /Resources (with inheritance), /Contents and
        /Group, and every entry of each element of its /Annots except the
        link keys (:data:`_LINK_KEYS`). The walk follows every key below a
        root and does not enter a node of the page tree.
        """
        reached: set[ObjGen] = set()
        pending: list[ObjGen] = []
        for root in self._drawing_roots(index):
            if not isinstance(root, _CONTAINERS):
                continue
            if root.is_indirect:
                pending.append(root.objgen)
            else:
                pending.extend(self._indirect_below(root))
        while pending:
            og = pending.pop()
            if og in reached:
                continue
            reached.add(og)
            if og in self._tree_nodes:
                continue  # qpdf does not copy it; its own entries are not drawn here
            below = self._below.get(og)
            if below is None:
                below = tuple(self._indirect_below(self._src.get_object(og)))
                self._below[og] = below
            pending.extend(below)
        return frozenset(reached)

    # -- reading -----------------------------------------------------------

    def _spend(self, n: int = 1) -> None:
        self._entries_left -= n
        if self._entries_left < 0:
            raise _ContextError

    def _array(self, obj: object) -> list[object] | None:
        """Return the elements of an array (a budget entry each), else None."""
        if not isinstance(obj, pikepdf.Array):
            return None
        n = len(obj)
        self._spend(n)
        return [obj[k] for k in range(n)]

    def _groups(self, obj: object) -> tuple[ObjGen, ...] | None:
        """Return the indirect objects of an array, else None.

        pdfium compares a group by object identity, so a direct element can
        never be the group that a page refers to.
        """
        items = self._array(obj)
        if items is None:
            return None
        return tuple(
            item.objgen for item in items if isinstance(item, pikepdf.Object) and item.is_indirect
        )

    def _config(self, obj: object, *, with_intent: bool) -> _Config | None:
        if not isinstance(obj, pikepdf.Dictionary):
            return None
        intent: pikepdf.Object | tuple[pikepdf.Object, ...] | None = None
        if with_intent:
            raw = obj.get("/Intent")
            items = self._array(raw)
            if items is None:
                intent = _scalar(raw)
            else:
                intent = tuple(s for s in (_scalar(item) for item in items) if s is not None)
        return _Config(
            base_state=_scalar(obj.get("/BaseState")),
            on=self._groups(obj.get("/ON")),
            off=self._groups(obj.get("/OFF")),
            intent=intent,
        )

    def _read_context(self) -> _Context | None:
        ocp = self._src.Root.get("/OCProperties")
        if not isinstance(ocp, pikepdf.Dictionary):
            return None  # pdfium reads no optional content
        ocgs = self._groups(ocp.get("/OCGs"))
        if not ocgs:
            # Not an array (pdfium then reads no optional content), or no
            # group: no group is ever in /OCGs.
            return None
        configs: tuple[_Config, ...] | None = None
        items = self._array(ocp.get("/Configs"))
        if items is not None:
            read = (self._config(item, with_intent=True) for item in items)
            configs = tuple(c for c in read if c is not None)
        return _Context(
            ocgs=tuple(dict.fromkeys(ocgs)),
            default=self._config(ocp.get("/D"), with_intent=False),
            configs=configs,
        )

    def _mark_groups(self, context: _Context) -> None:
        """Give each group of /OCGs the marker key, with its position."""
        for position, og in enumerate(context.ocgs):
            self._spend(MARK_COST)
            obj = self._src.get_object(og)
            if not isinstance(obj, pikepdf.Dictionary | pikepdf.Stream):
                continue  # not a dictionary: pdfium cannot use it as a group
            obj[self._mark] = position
            self._marked.append(obj)

    def _held_groups(self, single: pikepdf.Pdf, context: _Context) -> dict[ObjGen, pikepdf.Object]:
        """Return {source group: its copy}; remove the marker key from each copy."""
        held: dict[ObjGen, pikepdf.Object] = {}
        for obj in single.objects:
            if not isinstance(obj, pikepdf.Dictionary | pikepdf.Stream):
                continue
            if self._mark in obj:
                position = int(obj[self._mark])
                del obj[self._mark]
                held[context.ocgs[position]] = obj
        return held

    # -- writing -----------------------------------------------------------

    def _groups_array(
        self, groups: tuple[ObjGen, ...] | None, held: dict[ObjGen, pikepdf.Object]
    ) -> pikepdf.Array | None:
        if groups is None:
            return None
        kept = [held[og] for og in groups if og in held]
        self._spend(len(kept) + 1)
        return pikepdf.Array(kept)

    def _config_dict(
        self, config: _Config, held: dict[ObjGen, pikepdf.Object]
    ) -> pikepdf.Dictionary:
        out = pikepdf.Dictionary()
        self._spend()
        if config.base_state is not None:
            out["/BaseState"] = config.base_state
        on = self._groups_array(config.on, held)
        if on is not None:
            out["/ON"] = on
        off = self._groups_array(config.off, held)
        if off is not None:
            out["/OFF"] = off
        if isinstance(config.intent, tuple):
            self._spend(len(config.intent))
            out["/Intent"] = pikepdf.Array(list(config.intent))
        elif config.intent is not None:
            out["/Intent"] = config.intent
        return out

    def _context_dict(
        self, context: _Context, held: dict[ObjGen, pikepdf.Object]
    ) -> pikepdf.Dictionary:
        ocp = pikepdf.Dictionary()
        ocp["/OCGs"] = self._groups_array(context.ocgs, held)
        if context.default is not None:
            ocp["/D"] = self._config_dict(context.default, held)
        if context.configs is not None:
            self._spend(len(context.configs))
            ocp["/Configs"] = pikepdf.Array([self._config_dict(c, held) for c in context.configs])
        return ocp

    def slice(self, index: int) -> PageSlice:
        """Return the slice of page ``index`` of the source document."""
        single = pikepdf.new()
        try:
            single.pages.append(self._src.pages[index])
            context = self._context
            held: dict[ObjGen, pikepdf.Object] = {}
            dropped = False
            if not self._failed:
                try:
                    if context is not None and self._marked:
                        # Before the plain save: no marker may reach any bytes.
                        held = self._held_groups(single, context)
                    dropped = self._drawn_drop(index, single)
                except Exception:  # noqa: BLE001 - untrusted input: any error is "unreadable"
                    # A bound ran out or an object could not be read. The
                    # comparisons kept for later slices can be partial.
                    self._failed = True
            plain = save_pdf(single, preserve_image_bytes=True)
            if self._failed or dropped:
                # qpdf dropped a reference that pdfium can draw through.
                return PageSlice(
                    data=plain,
                    page_bytes=len(plain),
                    optional_content=bool(held),
                    context_complete=False,
                )
            if context is None or not held:
                return PageSlice(data=plain, page_bytes=len(plain))
            try:
                single.Root["/OCProperties"] = self._context_dict(context, held)
            except Exception:  # noqa: BLE001 - untrusted input: any error is "unreadable"
                # CONTEXT_MAX_ENTRIES is used up (or a write failed): this
                # slice cannot carry its context.
                return PageSlice(
                    data=plain,
                    page_bytes=len(plain),
                    optional_content=True,
                    context_complete=False,
                )
            return PageSlice(
                data=save_pdf(single, preserve_image_bytes=True),
                page_bytes=len(plain),
                optional_content=True,
            )
        finally:
            single.close()
