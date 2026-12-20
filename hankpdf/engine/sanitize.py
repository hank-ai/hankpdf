"""Allow-list sanitizer for the output document.

The output is built from the source document (see
:mod:`hankpdf.engine.assembly`), so everything the source carries stays
unless this module removes it. The sanitizer keeps a fixed allow-list of
structure and removes the rest. Every removal is recorded as a strip code
(kebab-case, with a count suffix in the report, for example
``javascript-action-2``). Nothing is removed silently. Strip codes are a
closed vocabulary: a PDF name that is not in the tables below counts
under one ``...-other`` code, so no input-derived text reaches the report.

The work runs in two parts:

1. Structure rules. Catalog keys, ``/Names``, named destinations,
   ``/OpenAction``, the outline, page annotations and the form-field tree
   are checked against the allow-list.
2. A reachability sweep over every object reachable from the trailer. It
   removes active content wherever it is (``/AA``, ``/JS``, disallowed
   ``/A`` and ``/PA`` actions, file payloads, external stream data,
   reference XObjects) and cuts every reference to a dead object (a
   removed page or a removed annotation). The structure rules know where
   these things usually are; the sweep makes sure they are nowhere else.

``keep_embedded_files=True`` (``CompressOptions.allow_embedded_files``)
keeps the attachments and nothing else: the leaves of the
``/Names /EmbeddedFiles`` tree, the entries of the catalog ``/AF`` array
and the ``/FileAttachment`` annotations whose file specification holds an
embedded file (:func:`is_embedded_filespec`), with their file data
unchanged. A file specification that only refers to an external file is
removed. A kept specification keeps only an allow-list of keys
(:func:`_accept_embedded_filespec` is the one place that decides). The
engine never parses or runs an embedded file: it is inert data. (The
structural save can re-deflate its stream losslessly, like any plain
Flate stream, so the decoded bytes stay the same.) Every other rule
stays: actions, ``/JS``, ``/AA``, ``/RF`` and external stream data are
still removed.

Every walk is cycle-safe (visited object ids). The structure walks are
bounded by named budgets: a budget that runs out, or a cycle, removes the
structure being walked and records it. The sweep visits each reachable
object once. This module never parses a content stream.
"""

from __future__ import annotations

import bisect
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Final, TypeGuard

import pikepdf

from hankpdf.engine._numbers import bounded_int
from hankpdf.exceptions import MaliciousPDFError, TotalTimeoutError

KEPT_CATALOG_KEYS: Final = frozenset(
    {
        "/Type",
        "/Pages",
        "/Outlines",
        "/Dests",
        "/Names",
        "/PageLabels",
        "/PageLayout",
        "/PageMode",
        "/ViewerPreferences",
        "/Lang",
        "/Metadata",
        "/OCProperties",
        "/AcroForm",
        # /Version only raises the declared PDF version. Removing it could
        # make the output claim an older version than its content needs.
        "/Version",
        # Inert declarations. Removing /OutputIntents changes colour in
        # PDF/A and PDF/X viewers; the sweep removes /DestOutputProfileRef.
        "/OutputIntents",
        "/Extensions",
        # Handled by their own rules below.
        "/MarkInfo",
        "/StructTreeRoot",
        "/OpenAction",
    }
)

KEPT_ANNOTATION_SUBTYPES: Final = frozenset(
    {
        "/Text",
        "/FreeText",
        "/Line",
        "/Square",
        "/Circle",
        "/Polygon",
        "/PolyLine",
        "/Highlight",
        "/Underline",
        "/Squiggly",
        "/StrikeOut",
        "/Stamp",
        "/Caret",
        "/Ink",
        "/Popup",
        "/Link",
        "/Watermark",
        "/Redact",
        "/Widget",
    }
)

# Kept only with keep_embedded_files=True (CompressOptions.allow_embedded_files),
# and only for file specifications that pass is_embedded_filespec.
EMBEDDED_FILE_ANNOTATION_SUBTYPES: Final = frozenset({"/FileAttachment"})
# The keys a kept file specification keeps (ISO 32000-2, table 43). /F and
# /UF are display names: kept only as strings, never interpreted.
EMBEDDED_FILESPEC_KEYS: Final = frozenset({"/Type", "/F", "/UF", "/Desc", "/EF", "/AFRelationship"})
# The keys of a kept /EF dictionary; each value must be a stream.
EMBEDDED_FILE_STREAM_SLOTS: Final = ("/F", "/UF")
# The keys a kept embedded file stream keeps, besides the data.
EMBEDDED_STREAM_KEYS: Final = frozenset(
    {"/Type", "/Subtype", "/Params", "/Filter", "/DecodeParms", "/Length"}
)

# The keys a kept action keeps: the keys common to every action (ISO 32000-2,
# table 196: /Type, /S, /Next) and the keys of its type. Only three action
# types are kept: /GoTo (table 202: /D; /SD, a structure destination, is not
# kept, because the structure tree can be removed), /URI (table 210: /URI,
# /IsMap) and /Named (table 215: /N). Each other key is removed as
# action-key-removed; the keys the sweep removes everywhere (/JS, /AA, ...)
# keep their own codes.
_ACTION_COMMON_KEYS: Final = frozenset({"/Type", "/S", "/Next"})
KEPT_ACTION_KEYS: Final[dict[str, frozenset[str]]] = {
    "/GoTo": _ACTION_COMMON_KEYS | {"/D"},
    "/URI": _ACTION_COMMON_KEYS | {"/URI", "/IsMap"},
    "/Named": _ACTION_COMMON_KEYS | {"/N"},
}

ALLOWED_URI_SCHEMES: Final = ("http:", "https:", "mailto:")
# The four standard /Named actions. Other names are viewer menu commands.
ALLOWED_NAMED_ACTIONS: Final = frozenset({"/NextPage", "/PrevPage", "/FirstPage", "/LastPage"})

# ---------------------------------------------------------------------------
# Closed strip-code vocabulary (names from the PDF 2.0 specification)
# ---------------------------------------------------------------------------

# Action types (ISO 32000-2, table 201).
_ACTION_CODES: Final[dict[str, str]] = {
    "/GoTo": "goto",
    "/GoToR": "gotor",
    "/GoToE": "gotoe",
    "/GoToDp": "gotodp",
    "/Launch": "launch",
    "/Thread": "thread",
    "/URI": "uri",
    "/Sound": "sound",
    "/Movie": "movie",
    "/Hide": "hide",
    "/Named": "named",
    "/SubmitForm": "submitform",
    "/ResetForm": "resetform",
    "/ImportData": "importdata",
    "/SetOCGState": "setocgstate",
    "/Rendition": "rendition",
    "/Trans": "trans",
    "/GoTo3DView": "goto3dview",
    "/JavaScript": "javascript",
    "/RichMediaExecute": "richmediaexecute",
}
# Annotation subtypes (ISO 32000-2, table 171).
_ANNOTATION_CODES: Final[dict[str, str]] = {
    "/Text": "text",
    "/Link": "link",
    "/FreeText": "freetext",
    "/Line": "line",
    "/Square": "square",
    "/Circle": "circle",
    "/Polygon": "polygon",
    "/PolyLine": "polyline",
    "/Highlight": "highlight",
    "/Underline": "underline",
    "/Squiggly": "squiggly",
    "/StrikeOut": "strikeout",
    "/Caret": "caret",
    "/Stamp": "stamp",
    "/Ink": "ink",
    "/Popup": "popup",
    "/FileAttachment": "fileattachment",
    "/Sound": "sound",
    "/Movie": "movie",
    "/Screen": "screen",
    "/Widget": "widget",
    "/PrinterMark": "printermark",
    "/TrapNet": "trapnet",
    "/Watermark": "watermark",
    "/3D": "3d",
    "/Redact": "redact",
    "/Projection": "projection",
    "/RichMedia": "richmedia",
}
# Catalog keys (ISO 32000-2, table 29).
_CATALOG_CODES: Final[dict[str, str]] = {
    "/Type": "type",
    "/Version": "version",
    "/Extensions": "extensions",
    "/Pages": "pages",
    "/PageLabels": "pagelabels",
    "/Names": "names",
    "/Dests": "dests",
    "/ViewerPreferences": "viewerpreferences",
    "/PageLayout": "pagelayout",
    "/PageMode": "pagemode",
    "/Outlines": "outlines",
    "/Threads": "threads",
    "/OpenAction": "openaction",
    "/AA": "aa",
    "/URI": "uri",
    "/AcroForm": "acroform",
    "/Metadata": "metadata",
    "/StructTreeRoot": "structtreeroot",
    "/MarkInfo": "markinfo",
    "/Lang": "lang",
    "/SpiderInfo": "spiderinfo",
    "/OutputIntents": "outputintents",
    "/PieceInfo": "pieceinfo",
    "/OCProperties": "ocproperties",
    "/Perms": "perms",
    "/Legal": "legal",
    "/Requirements": "requirements",
    "/Collection": "collection",
    "/NeedsRendering": "needsrendering",
    "/DSS": "dss",
    "/AF": "af",
    "/DPartRoot": "dpartroot",
}
# Name-tree keys of the /Names dictionary (ISO 32000-2, table 32).
_NAME_TREE_CODES: Final[dict[str, str]] = {
    "/Dests": "dests",
    "/AP": "ap",
    "/JavaScript": "javascript",
    "/Pages": "pages",
    "/Templates": "templates",
    "/IDS": "ids",
    "/URLS": "urls",
    "/EmbeddedFiles": "embeddedfiles",
    "/AlternatePresentations": "alternatepresentations",
    "/Renditions": "renditions",
}


def _code(table: dict[str, str], name: str | None) -> str:
    """Return the fixed code part of ``name`` (a name's text), or ``other``.

    The caller reads the name with :func:`_name_text`, never with ``str()``
    of an object of unknown type: ``str()`` of an array writes the whole
    array, and one shared array can have a million holders.
    """
    return table.get(name, "other") if name is not None else "other"


def _name_text(value: object) -> str | None:
    """Return the text of a PDF name (``/GoTo``), or None for any other type.

    Only a name is converted. An array, a dictionary or a string at a
    position that must hold a name reads as None, at no cost.
    """
    return str(value) if isinstance(value, pikepdf.Name) else None  # str-ok: a name only


# ---------------------------------------------------------------------------
# Budgets
# ---------------------------------------------------------------------------

# A budget that runs out removes the structure being walked.
# Real outlines have hundreds to a few thousand items; 100,000 is far above
# any real document and stops a hostile outline from costing time.
MAX_OUTLINE_NODES: Final = 100_000
# Real outlines nest fewer than 10 levels; the depth bound keeps the walk
# off the Python stack limit.
MAX_OUTLINE_DEPTH: Final = 64
# Levels of the /EmbeddedFiles name tree that keep_embedded_files walks. A
# balanced name tree of a million leaves is under 10 levels deep; a deeper
# tree is malformed or hostile and is removed whole (fail closed).
MAX_NAME_TREE_DEPTH: Final = 64
# Name-tree nodes (intermediate nodes and leaf pairs). LaTeX documents can
# carry tens of thousands of named destinations; 1,000,000 is far above that.
MAX_NAME_TREE_NODES: Final = 1_000_000
# Form-field tree nodes. Large forms have a few thousand fields.
MAX_FIELD_NODES: Final = 100_000
# Allowed actions in one /Next chain. Real chains have one to a few actions
# (the longest in the public corpus is 1, measured 2026-11-12). The walk is
# iterative, so the budget is reachable: chain 101 is removed whole.
MAX_ACTION_NODES: Final = 100
# Page-tree levels walked to resolve an inherited attribute. Real page
# trees are 2 to 6 levels deep.
MAX_PAGE_TREE_DEPTH: Final = 64
# Page-label number-tree entries. A label range per page of a huge document
# stays far below this.
MAX_PAGE_LABEL_NODES: Final = 1_000_000
# Visits of the whole sanitize_document run: every object, array element,
# dictionary value, tree node and action it looks at. Shared objects are
# decided once, so the work is linear in the document, and this bounds it.
# Past it the document is refused (MaliciousPDFError). Measured 2026-11-12,
# with the structure map (_map_structure, which reads the drawing closure of
# the kept pages once more): the largest of the seven public corpus files
# needs 82,361 visits (a 36-page NTRS report, all pages; at most 2,287
# visits per page; 41,399 and 1,150 before the map), at 0.8 to 5 us of CPU
# per visit. 40,000,000 is 485 times that, and 1.7 times a 10,000-page
# document (the max_pages default) at 2,287 visits per page, the same margin
# as before the map. It bounds a hostile run to about 30 to 200 s of CPU;
# the run deadline (``deadline``) stops it sooner when the caller passes one.
MAX_SANITIZE_VISITS: Final = 40_000_000

# The sanitizer checks the run deadline once per this many visits (a clock
# read costs about 50 ns; a visit costs 0.8 to 5 us).
_DEADLINE_STRIDE: Final = 1024

ObjGen = tuple[int, int]

# The roles of the structure map (_map_structure): the objects that the kept
# pages need. ROLE_DRAW is every object that a kept page, a kept annotation
# appearance or the catalog drawing keys reach (resources, content streams,
# fonts, images, optional content). The other roles are the objects
# themselves: the catalog, the page-tree nodes, the kept pages and the kept
# annotations.
ROLE_CATALOG: Final = "catalog"
ROLE_PAGE_TREE: Final = "page-tree"
ROLE_PAGE: Final = "page"
ROLE_ANNOTATION: Final = "annotation"
ROLE_DRAW: Final = "draw"
# The roles of the rules that edit an object which is not in the map. A rule
# that edits an object of the map in such a role edits a private copy.
ROLE_ACTION: Final = "action"
ROLE_NAMES: Final = "names"
ROLE_DESTS: Final = "dests"
ROLE_ACROFORM: Final = "acroform"
ROLE_FILESPEC: Final = "filespec"
ROLE_EMBEDDED_STREAM: Final = "embedded-stream"

# Page keys that decide what the page draws. The structure map follows only
# these keys of a kept page (and the inheritable ones of the page-tree
# nodes). The other page keys (/Annots, /B, /DPart, /PresSteps, /SeparationInfo,
# /PieceInfo, ...) are navigation or metadata, and can name other pages.
_PAGE_DRAW_KEYS: Final = (
    "/Resources",
    "/Contents",
    "/Group",
    "/MediaBox",
    "/CropBox",
    "/BleedBox",
    "/TrimBox",
    "/ArtBox",
    "/Rotate",
    "/UserUnit",
    "/Thumb",
    "/OutputIntents",
)
_INHERITABLE_KEYS: Final = ("/Resources", "/MediaBox", "/CropBox", "/Rotate")
# Annotation keys that decide what a kept annotation draws.
_ANNOTATION_DRAW_KEYS: Final = ("/AP", "/MK")
# Catalog keys that decide what the pages draw.
_CATALOG_DRAW_KEYS: Final = ("/OCProperties", "/OutputIntents")


class _WalkAbortedError(Exception):
    """A walk met a cycle or ran out of its budget."""


@dataclass
class StripLog:
    """Counts of removed items by strip code."""

    counts: Counter[str] = field(default_factory=Counter)

    def add(self, code: str, n: int = 1) -> None:
        if n > 0:
            self.counts[code] += n

    def codes(self) -> tuple[str, ...]:
        """Return ``<code>-<count>`` strings, sorted by code."""
        return tuple(f"{code}-{n}" for code, n in sorted(self.counts.items()))


def _has_keys(obj: object) -> TypeGuard[pikepdf.Object]:
    """True for a dictionary or a stream (whose dictionary holds keys).

    In pikepdf a Stream is not an instance of ``pikepdf.Dictionary``. A walk
    that removes things uses this test wherever it means "a dictionary", so
    a stream-typed object is never skipped. A rule that keeps something
    tests ``pikepdf.Dictionary`` on purpose: there a stream is malformed and
    goes (an action, an annotation, a destination dictionary, a tree node).
    """
    return isinstance(obj, (pikepdf.Dictionary, pikepdf.Stream))


def _objgen(obj: object) -> ObjGen | None:
    if isinstance(obj, pikepdf.Object) and obj.is_indirect:
        og: ObjGen = obj.objgen
        return og
    return None


def annotation_subtypes(page: pikepdf.Page) -> tuple[str, ...]:
    """Return the ``/Subtype`` of every entry of the page's ``/Annots``.

    This reads the page dictionary only. An entry with no subtype gives ``""``.
    """
    annots = page.obj.get("/Annots")
    if not isinstance(annots, pikepdf.Array):
        return ()
    out: list[str] = []
    for k in range(len(annots)):
        annot = annots[k]
        # A stream-typed annotation gives "": the sanitizer removes it as
        # malformed, so it is not an annotation that stays.
        subtype = annot.get("/Subtype") if isinstance(annot, pikepdf.Dictionary) else None
        out.append(_name_text(subtype) or "")
    return tuple(out)


def page_annotation_ids(page: pikepdf.Page) -> set[ObjGen]:
    """Return the object ids of the page's indirect annotation dictionaries."""
    annots = page.obj.get("/Annots")
    if not isinstance(annots, pikepdf.Array):
        return set()
    out: set[ObjGen] = set()
    for k in range(len(annots)):
        og = _objgen(annots[k])
        if og is not None:
            out.add(og)
    return out


@dataclass
class _Context:
    """What the sanitizer knows about the output document."""

    pdf: pikepdf.Pdf
    log: StripLog
    page_ids: frozenset[ObjGen]
    recomposed: bool = False
    pages_removed: bool = False
    keep_embedded_files: bool = False
    # keep_embedded_files: the decision for each indirect file specification.
    embedded_specs: dict[ObjGen, bool] = field(default_factory=dict)
    dead: set[ObjGen] = field(default_factory=set)
    string_dests: set[bytes] = field(default_factory=set)  # /Names /Dests keys
    name_dests: set[str] = field(default_factory=set)  # catalog /Dests keys
    # Decisions made once per indirect object and reused by every holder:
    # an action (True: it stays), an /AF array (the entries that stay).
    action_decisions: dict[ObjGen, pikepdf.Object | None] = field(default_factory=dict)
    af_decisions: dict[ObjGen, tuple[list[pikepdf.Object], bool]] = field(default_factory=dict)
    # keep_embedded_files: the dictionaries with /EF that the sweep met; at
    # its end, /EF stays only on an accepted specification.
    ef_pending: list[pikepdf.Object] = field(default_factory=list)
    # Indirect objects whose removal is already recorded: counted once.
    counted: set[ObjGen] = field(default_factory=set)
    # The visit budget of the whole sanitize_document run.
    visits: int = 0
    # The run deadline (a time.monotonic() value), or None.
    deadline: float | None = None
    _next_clock: int = _DEADLINE_STRIDE
    # The structure map (_map_structure): object id -> its roles.
    roles: dict[ObjGen, set[str]] = field(default_factory=dict)
    # The private copies made by _private: (role, original id) -> copy.
    copies: dict[tuple[str, ObjGen], pikepdf.Object] = field(default_factory=dict)
    # keep_embedded_files: original specification id -> the kept object.
    spec_replacements: dict[ObjGen, pikepdf.Object] = field(default_factory=dict)
    # Decisions on indirect scalar values, made once however many holders
    # name them: a URI string (True: an allowed scheme), a destination string.
    uri_decisions: dict[ObjGen, bool] = field(default_factory=dict)
    string_texts: dict[ObjGen, bytes] = field(default_factory=dict)
    name_texts: dict[ObjGen, str | None] = field(default_factory=dict)

    def visit(self, n: int = 1) -> None:
        """Count ``n`` visits; past the budget or the deadline, stop (fail closed)."""
        self.visits += n
        if self.visits > MAX_SANITIZE_VISITS:
            msg = "the sanitizer visit budget ran out; refusing the document"
            raise MaliciousPDFError(msg)
        if self.deadline is not None and self.visits >= self._next_clock:
            self._next_clock = self.visits + _DEADLINE_STRIDE
            if time.monotonic() > self.deadline:
                msg = "total_timeout_seconds ran out in the sanitizer"
                raise TotalTimeoutError(msg)

    def name(self, value: object) -> str | None:
        """Return :func:`_name_text` of ``value``, read once per indirect object."""
        og = _objgen(value)
        if og is None:
            return _name_text(value)
        if og not in self.name_texts:
            self.name_texts[og] = _name_text(value)
        return self.name_texts[og]

    def string_bytes(self, value: pikepdf.String) -> bytes:
        """Return the bytes of a PDF string, read once per indirect object."""
        og = _objgen(value)
        if og is None:
            return bytes(value)  # str-ok: a direct String, read once by its one holder
        if og not in self.string_texts:
            self.string_texts[og] = bytes(value)  # str-ok: once per indirect String
        return self.string_texts[og]

    def shared(self, obj: object, role: str) -> bool:
        """True when ``obj`` is an indirect object that the structure map holds in another role.

        A direct object belongs to its one holder, and the caller has made
        that holder private before it reads the direct object.
        """
        og = _objgen(obj)
        if og is None:
            return False
        roles = self.roles.get(og)
        return roles is not None and bool(roles - {role})

    def log_once(self, removed: object, code: str) -> None:
        """Record the removal of ``removed`` once per indirect object (always for a direct one)."""
        og = _objgen(removed)
        if og is not None:
            if og in self.counted:
                return
            self.counted.add(og)
        self.log.add(code)

    def page_target_ok(self, dest: object) -> bool:
        """Return True when an explicit destination array names a page of this document."""
        if not isinstance(dest, pikepdf.Array) or len(dest) < 1:
            return False
        og = _objgen(dest[0])
        return og is not None and og in self.page_ids

    def destination_ok(self, dest: object) -> bool:
        """Return True for a destination (array, dict with an array /D, or name) in this document.

        A destination dictionary's ``/D`` must be an array; it is never
        followed further, so a self-referencing dictionary cannot recurse.
        """
        if isinstance(dest, pikepdf.Array):
            return self.page_target_ok(dest)
        if isinstance(dest, pikepdf.Dictionary):
            return self.page_target_ok(dest.get("/D"))
        if isinstance(dest, pikepdf.String):
            return self.string_bytes(dest) in self.string_dests
        if isinstance(dest, pikepdf.Name):
            return self.name(dest) in self.name_dests
        return False


def _copy_object(ctx: _Context, obj: pikepdf.Object) -> pikepdf.Object:
    """Return a new indirect copy of ``obj`` (a dictionary, an array or a stream).

    Direct values are copied too; indirect values stay shared references.
    A stream copy holds the same encoded data and the same dictionary.
    """
    if isinstance(obj, pikepdf.Stream):
        copy: pikepdf.Object = pikepdf.Stream(ctx.pdf, obj.read_raw_bytes(), obj.stream_dict.copy())
        return copy
    return ctx.pdf.make_indirect(obj.copy())


def _private(ctx: _Context, obj: pikepdf.Object, role: str) -> pikepdf.Object:
    """Return ``obj``, or a private copy when the structure map holds it in another role.

    The rule of the class: the sanitizer never changes an object that a
    kept page, a kept annotation, the catalog or the page tree also uses in
    another role. A rule that must edit such an object in its own role edits
    a copy, and the caller stores the copy at the position it cleans. One
    copy is made per role and object, so every holder of the same role
    shares it. Each copy is recorded as ``shared-object-copied``.
    """
    if not ctx.shared(obj, role):
        return obj
    key = (role, obj.objgen)
    copy = ctx.copies.get(key)
    if copy is None:
        copy = _copy_object(ctx, obj)
        ctx.copies[key] = copy
        ctx.log.add("shared-object-copied")
    return copy


def _same(a: object, b: object) -> bool:
    """True when ``a`` and ``b`` are the same object (one handle, or one object id)."""
    if a is b:
        return True
    og = _objgen(a)
    return og is not None and og == _objgen(b)


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------


def _uri_ok(ctx: _Context, uri: object) -> bool:
    """True for a string URI with an allowed scheme; decided once per indirect string."""
    if not isinstance(uri, pikepdf.String):
        return False
    og = _objgen(uri)
    if og is not None and og in ctx.uri_decisions:
        return ctx.uri_decisions[og]
    text = ctx.string_bytes(uri).decode("latin-1").lstrip().lower()
    ok = text.startswith(ALLOWED_URI_SCHEMES)
    if og is not None:
        ctx.uri_decisions[og] = ok
    return ok


def _single_action_code(ctx: _Context, action: pikepdf.Dictionary) -> str | None:
    """Return None when the action itself is allowed, else its strip code."""
    kind = ctx.name(action.get("/S"))
    if kind == "/GoTo":
        return None if ctx.destination_ok(action.get("/D")) else "goto-action-invalid-destination"
    if kind == "/URI":
        return None if _uri_ok(ctx, action.get("/URI")) else "uri-action-unsafe-scheme"
    if kind == "/Named":
        return None if ctx.name(action.get("/N")) in ALLOWED_NAMED_ACTIONS else "named-action-other"
    if kind == "/JavaScript":
        return "javascript-action"
    return f"action-removed-{_code(_ACTION_CODES, kind)}"


def _action_code(ctx: _Context, action: object) -> str | None:
    """Return None when ``action`` itself may stay, else its strip code.

    An action that is not a dictionary (a stream-typed action included) is
    malformed.
    """
    if not isinstance(action, pikepdf.Dictionary):
        return "action-removed-malformed"
    return _single_action_code(ctx, action)


def _next_items(action: pikepdf.Dictionary) -> list[object]:
    """Return the actions of ``action``'s ``/Next`` (one action or an array), by index."""
    nxt = action.get("/Next")
    if nxt is None:
        return []
    if isinstance(nxt, pikepdf.Array):
        return [nxt[k] for k in range(len(nxt))]
    return [nxt]


# A /Next item of a walked action whose decision is the walk of that item.
_PENDING: Final = object()


@dataclass
class _ChainPlan:
    """What one read of a ``/Next`` chain decided, before any change.

    ``walked`` lists the allowed actions in walk order (a parent before its
    children). For each one, ``items`` holds its ``/Next`` items and
    ``states`` the decision of each item: None (removed), an index into
    ``walked`` (an allowed action of this chain), or the object an earlier
    chain decided to keep.
    """

    walked: list[pikepdf.Dictionary] = field(default_factory=list)
    items: list[list[object]] = field(default_factory=list)
    states: list[list[object]] = field(default_factory=list)
    seen: set[ObjGen] = field(default_factory=set)  # indirect allowed actions walked
    removed: dict[ObjGen, str] = field(default_factory=dict)  # indirect, counted once
    direct_removed: list[str] = field(default_factory=list)  # each its own object


def _item_state(ctx: _Context, plan: _ChainPlan, child: object) -> object:
    """Return the state of a ``/Next`` item (see :class:`_ChainPlan`), or _PENDING to walk it.

    An indirect action decided by an earlier chain keeps its decision and is
    not read again (nor counted again).
    """
    child_og = _objgen(child)
    if child_og is not None and child_og in ctx.action_decisions:
        return ctx.action_decisions[child_og]
    code = _action_code(ctx, child)
    if code is None:
        return _PENDING
    if child_og is None:
        plan.direct_removed.append(code)
    else:
        plan.removed.setdefault(child_og, code)
    return None


def _read_action_chain(ctx: _Context, head: pikepdf.Dictionary, plan: _ChainPlan) -> None:
    """Read the chain below an allowed ``head`` into ``plan`` without a change.

    Raises :class:`_WalkAbortedError` for an allowed action met a second
    time (a cycle, or the same action twice in one chain) and for more than
    MAX_ACTION_NODES allowed actions.
    """
    stack: list[tuple[pikepdf.Dictionary, int, int]] = [(head, -1, -1)]
    while stack:
        node, parent, position = stack.pop()
        ctx.visit()
        og = _objgen(node)
        if og is not None:
            if og in plan.seen:
                raise _WalkAbortedError
            plan.seen.add(og)
        index = len(plan.walked)
        plan.walked.append(node)
        if len(plan.walked) > MAX_ACTION_NODES:
            raise _WalkAbortedError
        if parent >= 0:
            plan.states[parent][position] = index
        items = _next_items(node)
        ctx.visit(len(items))
        states: list[object] = []
        for k, child in enumerate(items):
            state = _item_state(ctx, plan, child)
            if state is _PENDING:
                assert isinstance(child, pikepdf.Dictionary)  # _action_code checked it
                stack.append((child, index, k))
            states.append(state)
        plan.items.append(items)
        plan.states.append(states)


def _action_drop_keys(ctx: _Context, action: pikepdf.Dictionary) -> list[str]:
    """Return the keys that a kept action loses (not in KEPT_ACTION_KEYS of its type).

    The keys that the sweep removes everywhere (/JS, /AA, ...) are left to
    the sweep, which records them under their own codes.
    """
    allowed = KEPT_ACTION_KEYS.get(ctx.name(action.get("/S")) or "", _ACTION_COMMON_KEYS)
    return [k for k in sorted(action.keys()) if k not in allowed and k not in _SWEEP_DROP_KEYS]


def _rewrite_action(
    ctx: _Context, node: pikepdf.Dictionary, drop: list[str], nxt: list[object] | None
) -> pikepdf.Object:
    """Apply the changes of one kept action and return the object that holds them.

    ``nxt`` is the new ``/Next`` (None: unchanged). An indirect action that
    the structure map holds in another role, and every direct action, is
    changed in a copy: the holder of a direct action stores the copy, so an
    object that another role also reads is never changed in place.
    """
    target = node.copy() if _objgen(node) is None else _private(ctx, node, ROLE_ACTION)
    for key in drop:
        del target[key]
        ctx.log.add("action-key-removed")
    if nxt is not None:
        old = node.get("/Next")
        if not nxt:
            if "/Next" in target:
                del target["/Next"]
        elif isinstance(old, pikepdf.Array):
            target["/Next"] = pikepdf.Array(nxt)
        else:
            target["/Next"] = nxt[0]
    return target


def _apply_action_chain(ctx: _Context, plan: _ChainPlan) -> pikepdf.Object:
    """Record the removals of a chain that passed, rewrite it, keep the decisions.

    The actions are rewritten children first, so a parent stores the
    object that holds each changed child. Return the object for the head.
    """
    for code in plan.direct_removed:
        ctx.log.add(code)
    for removed_og, code in plan.removed.items():
        ctx.action_decisions[removed_og] = None
        ctx.counted.add(removed_og)
        ctx.log.add(code)
    results: list[pikepdf.Object] = list(plan.walked)
    for index in range(len(plan.walked) - 1, -1, -1):
        node = plan.walked[index]
        kept: list[object] = []
        changed = False
        for item, state in zip(plan.items[index], plan.states[index], strict=True):
            if state is None:
                changed = True
                continue
            new = results[state] if isinstance(state, int) else state
            kept.append(new)
            changed = changed or not _same(new, item)
        drop = _action_drop_keys(ctx, node)
        if drop or changed:
            results[index] = _rewrite_action(ctx, node, drop, kept if changed else None)
        og = _objgen(node)
        if og is not None:
            ctx.action_decisions[og] = results[index]
        result_og = _objgen(results[index])
        if result_og is not None:
            ctx.action_decisions[result_og] = results[index]
    return results[0]


def sanitize_action(ctx: _Context, action: object) -> pikepdf.Object | None:
    """Sanitize an action and return the object to keep at its position, or None.

    A disallowed head action makes the whole action go (the caller removes
    it). Disallowed actions in the ``/Next`` chain are removed from it, and
    each kept action keeps only the keys of its type. Every removal is
    recorded; one object is counted once, however many holders name it.

    The caller stores the returned object at the position it cleans when it
    is not the same object (:func:`_same`): a direct action, or an indirect
    action that the structure map holds in another role (a page, a
    resource, ...), is changed in a copy, never in place.

    The walk is iterative. It first reads the whole chain without a
    change: an allowed action met a second time (a cycle) or more than
    MAX_ACTION_NODES actions raises :class:`_WalkAbortedError`, and the
    caller removes the whole chain (``action-chain-removed``). Only a chain
    that passes is changed and its removals recorded. The decision for each
    indirect action is made once: a later holder of the same action (or of
    an action in the same chain) reuses it, so a shared chain costs one read.
    """
    og = _objgen(action)
    if og is not None and og in ctx.action_decisions:
        return ctx.action_decisions[og]
    ctx.visit()
    head_code = _action_code(ctx, action)
    if head_code is not None:
        ctx.log_once(action, head_code)
        if og is not None:
            ctx.action_decisions[og] = None
        return None
    assert isinstance(action, pikepdf.Dictionary)  # _action_code checked it
    plan = _ChainPlan()
    try:
        _read_action_chain(ctx, action, plan)
    except _WalkAbortedError:
        # The whole chain goes. Every action read in it is decided: a later
        # holder of one of them drops it without a second read or count.
        for walked in plan.seen:
            ctx.action_decisions[walked] = None
            ctx.counted.add(walked)
        raise
    return _apply_action_chain(ctx, plan)


def _sanitize_action_key(ctx: _Context, holder: pikepdf.Object, key: str = "/A") -> bool:
    """Sanitize ``holder[key]``. Return False when the action was removed.

    The holder stores the returned object when it differs. This is an edit
    at an action position (``/A``, ``/PA``, ``/NA``, ``/OpenAction``): the
    one other meaning of such a key (``/A`` of a structure element, the
    attributes) never holds a dictionary with a name ``/S`` of the action
    table.
    """
    action = holder.get(key)
    if action is None:
        return True
    try:
        new = sanitize_action(ctx, action)
    except _WalkAbortedError:
        ctx.log.add("action-chain-removed")
        new = None
    if new is None:
        del holder[key]
        return False
    if not _same(new, action):
        holder[key] = new
    return True


def _remove_aa(ctx: _Context, holder: pikepdf.Object) -> None:
    if "/AA" in holder:
        ctx.log_once(holder["/AA"], "additional-actions")
        del holder["/AA"]


def _private_value(ctx: _Context, holder: pikepdf.Object, key: str, role: str) -> pikepdf.Object:
    """Return ``holder[key]`` made private for ``role`` (:func:`_private`), stored back.

    The caller has made ``holder`` private first.
    """
    value: pikepdf.Object = holder[key]
    new = _private(ctx, value, role)
    if new is not value:
        holder[key] = new
    return new


# ---------------------------------------------------------------------------
# Name trees and number trees
# ---------------------------------------------------------------------------


def _flatten_tree(
    ctx: _Context, root: object, *, leaf_key: str, budget: int, max_depth: int | None = None
) -> list[tuple[object, object]]:
    """Return the (key, value) leaves of a name or number tree, bounded and cycle-safe.

    ``max_depth`` (None: no depth bound) raises the walk error when a node
    is deeper than that many levels below the root.
    """
    leaves: list[tuple[object, object]] = []
    seen: set[ObjGen] = set()
    stack: list[tuple[object, int]] = [(root, 0)]
    nodes = 0
    while stack:
        node, depth = stack.pop()
        if max_depth is not None and depth > max_depth:
            raise _WalkAbortedError
        if not isinstance(node, pikepdf.Dictionary):
            raise _WalkAbortedError
        og = _objgen(node)
        if og is not None:
            if og in seen:
                raise _WalkAbortedError
            seen.add(og)
        nodes += 1
        ctx.visit()
        pairs = node.get(leaf_key)
        if isinstance(pairs, pikepdf.Array):
            nodes += len(pairs) // 2
            if nodes > budget:
                raise _WalkAbortedError
            ctx.visit(len(pairs) // 2)
            leaves.extend((pairs[k], pairs[k + 1]) for k in range(0, len(pairs) - 1, 2))
        kids = node.get("/Kids")
        if isinstance(kids, pikepdf.Array):
            nodes += len(kids)
            if nodes > budget:
                raise _WalkAbortedError
            ctx.visit(len(kids))
            stack.extend((kids[k], depth + 1) for k in range(len(kids) - 1, -1, -1))
    return leaves


def _sanitize_named_dests(ctx: _Context) -> None:
    """Keep the named destinations that point at a page of this document.

    Sets ``ctx.string_dests`` and ``ctx.name_dests`` to the names that stay.
    """
    root = ctx.pdf.Root
    names = root.get("/Names")
    if isinstance(names, pikepdf.Dictionary) and "/Dests" in names:
        names = _private_value(ctx, root, "/Names", ROLE_NAMES)
        try:
            leaves = _flatten_tree(
                ctx, names["/Dests"], leaf_key="/Names", budget=MAX_NAME_TREE_NODES
            )
        except _WalkAbortedError:
            del names["/Dests"]
            ctx.log.add("name-tree-dests")
            leaves = []
        else:
            kept: list[tuple[bytes, object]] = []
            for key, value in leaves:
                if isinstance(key, pikepdf.String) and ctx.destination_ok(value):
                    kept.append((ctx.string_bytes(key), value))
                else:
                    ctx.log.add("destination-removed")
            kept.sort(key=lambda kv: kv[0])
            flat: list[object] = []
            for key_bytes, value in kept:
                flat.extend((pikepdf.String(key_bytes), value))
            names["/Dests"] = ctx.pdf.make_indirect(pikepdf.Dictionary(Names=pikepdf.Array(flat)))
            ctx.string_dests = {k for k, _ in kept}
    _sanitize_catalog_dests(ctx)


def _sanitize_catalog_dests(ctx: _Context) -> None:
    """Keep the entries of the catalog ``/Dests`` (PDF 1.1 names) that point at a page."""
    root = ctx.pdf.Root
    old = root.get("/Dests")
    if old is not None and not isinstance(old, pikepdf.Dictionary):
        # A stream or any other type here is malformed; its entries were
        # never checked, so none of them stays.
        del root["/Dests"]
        ctx.log.add("catalog-dests")
    elif isinstance(old, pikepdf.Dictionary):
        removed = {key for key in sorted(old.keys()) if not ctx.destination_ok(old[key])}
        ctx.visit(len(old.keys()))
        if removed:
            old = _private_value(ctx, root, "/Dests", ROLE_DESTS)
        for key in sorted(old.keys()):
            if key in removed:
                del old[key]
                ctx.log.add("destination-removed")
            else:
                ctx.name_dests.add(key)


def _log_removed_tree(ctx: _Context, key: str, tree: object, entry_code: str) -> None:
    """Record a removed name tree by what it held.

    A tree with entries counts each entry under ``entry_code``. A tree with
    no entry, or a tree whose walk fails (a cycle, a malformed node, over
    the budget), has no entry to count: it is recorded once as the tree
    itself, ``name-tree-<name>``.
    """
    try:
        n = len(_flatten_tree(ctx, tree, leaf_key="/Names", budget=MAX_NAME_TREE_NODES))
    except _WalkAbortedError:
        n = 0
    if n:
        ctx.log.add(entry_code, n)
    else:
        ctx.log.add(f"name-tree-{_code(_NAME_TREE_CODES, key)}")


def _sanitize_names(ctx: _Context) -> None:
    """Rebuild ``/Names`` so that only its ``/Dests`` tree survives."""
    names = ctx.pdf.Root.get("/Names")
    if names is None:
        return
    if not isinstance(names, pikepdf.Dictionary):
        del ctx.pdf.Root["/Names"]
        ctx.log.add("catalog-names")
        return
    if any(key != "/Dests" for key in sorted(names.keys())):
        names = _private_value(ctx, ctx.pdf.Root, "/Names", ROLE_NAMES)
    for key in sorted(names.keys()):
        if key == "/Dests":
            continue
        if key == "/EmbeddedFiles" and ctx.keep_embedded_files:
            _filter_embedded_files_tree(ctx, names)
            continue
        tree = names[key]
        if key == "/EmbeddedFiles":
            _log_removed_tree(ctx, key, tree, "embedded-file")
        elif key == "/JavaScript":
            _log_removed_tree(ctx, key, tree, "javascript-action")
        else:
            ctx.log.add(f"name-tree-{_code(_NAME_TREE_CODES, key)}")
        del names[key]
    if len(names.keys()) == 0:
        del ctx.pdf.Root["/Names"]


# ---------------------------------------------------------------------------
# Embedded files (keep_embedded_files)
# ---------------------------------------------------------------------------


def is_embedded_filespec(spec: object) -> bool:
    """Return True when ``spec`` is a file specification that holds an embedded file.

    True only for a dictionary (not a stream) whose ``/EF`` is a dictionary
    with a stream under ``/F`` or ``/UF``, and whose ``/FS`` is absent or is
    not ``/URL``. A string specification, a specification with no ``/EF``
    and a URL specification only refer to a file outside the document.
    """
    if not isinstance(spec, pikepdf.Dictionary) or isinstance(spec, pikepdf.Stream):
        return False
    if _name_text(spec.get("/FS")) == "/URL":
        return False
    ef = spec.get("/EF")
    if not isinstance(ef, pikepdf.Dictionary) or isinstance(ef, pikepdf.Stream):
        return False
    return any(isinstance(ef.get(key), pikepdf.Stream) for key in EMBEDDED_FILE_STREAM_SLOTS)


def _clean_embedded_filespec(ctx: _Context, spec: pikepdf.Object) -> None:
    """Reduce a kept file specification to its allow-list of keys.

    The caller has made ``spec`` private (:func:`_private`). Its ``/EF``
    dictionary and each embedded file stream are made private here before
    a change, so an object that a kept page also uses (a page, an image) is
    never changed. The keys that the reachability sweep removes everywhere
    (``/RF``, ``/AA``, ``/JS``, the external stream data, ...) are left to
    the sweep, so one rule decides each key and each removal is counted once.
    """
    for key in sorted(spec.keys()):
        if key in _SWEEP_DROP_KEYS:
            continue
        if key not in EMBEDDED_FILESPEC_KEYS:
            del spec[key]
            ctx.log.add("filespec-key-removed")
    for key in ("/F", "/UF"):
        if key in spec and not isinstance(spec[key], pikepdf.String):
            del spec[key]
            ctx.log.add("filespec-key-removed")
    ef = spec["/EF"]
    drop = [
        key
        for key in sorted(ef.keys())
        if key not in EMBEDDED_FILE_STREAM_SLOTS or not isinstance(ef[key], pikepdf.Stream)
    ]
    if drop:
        ef = _private_value(ctx, spec, "/EF", ROLE_FILESPEC)
    for key in drop:
        del ef[key]
        ctx.log.add("filespec-key-removed")
    for key in sorted(ef.keys()):
        _clean_embedded_stream(ctx, ef, key)


def _clean_embedded_stream(ctx: _Context, ef: pikepdf.Object, slot: str) -> None:
    """Keep the data and only the allow-listed keys of the embedded file stream ``ef[slot]``."""
    stream = ef[slot]
    drop = [
        key
        for key in sorted(stream.stream_dict.keys())
        if key not in EMBEDDED_STREAM_KEYS
        and key not in _SWEEP_DROP_KEYS
        and key not in _SWEEP_STREAM_DROP_KEYS  # the sweep decides these keys
    ]
    if not drop:
        return
    stream = _private_value(ctx, ef, slot, ROLE_EMBEDDED_STREAM)
    for key in drop:
        del stream.stream_dict[key]
        ctx.log.add("filespec-key-removed")


def _accept_embedded_filespec(ctx: _Context, spec: object) -> pikepdf.Object | None:
    """Return the specification to keep at a file-specification position, or None.

    The one place that decides, for the positions that make a value a file
    specification: a leaf of the ``/EmbeddedFiles`` tree, an entry of an
    ``/AF`` array, the ``/FS`` of an annotation. Only with
    ``keep_embedded_files``. A kept specification is cleaned to its
    allow-list and recorded as accepted (``ctx.embedded_specs``); the sweep
    keeps an ``/EF`` only on an accepted specification. A direct
    specification has no object id, so it is made indirect: the caller
    stores the returned object in place of the old one. The decision of an
    indirect specification is made once.
    """
    if not ctx.keep_embedded_files:
        return None
    og = _objgen(spec)
    if og is not None and og in ctx.embedded_specs:
        return ctx.spec_replacements.get(og) if ctx.embedded_specs[og] else None
    if not is_embedded_filespec(spec):
        if og is not None:
            ctx.embedded_specs[og] = False
        return None
    assert isinstance(spec, pikepdf.Dictionary)  # is_embedded_filespec checked it
    # A specification that a kept page also uses in another role (a page
    # with /EF listed in /AF, for example) is kept as a private copy.
    kept = _private(ctx, spec, ROLE_FILESPEC) if og is not None else ctx.pdf.make_indirect(spec)
    if og is not None:
        ctx.embedded_specs[og] = True
        ctx.spec_replacements[og] = kept
    ctx.embedded_specs[kept.objgen] = True
    ctx.spec_replacements[kept.objgen] = kept
    _clean_embedded_filespec(ctx, kept)
    return kept


def _filter_embedded_files_tree(ctx: _Context, names: pikepdf.Object) -> None:
    """Keep only the embedded-file leaves of ``/Names /EmbeddedFiles``.

    A cycle, a node deeper than MAX_NAME_TREE_DEPTH, more than
    MAX_NAME_TREE_NODES nodes or a malformed node removes the whole tree
    (fail closed: nothing that was not checked is kept). The kept leaves
    become one flat, ordered ``/Names`` array.
    """
    try:
        leaves = _flatten_tree(
            ctx,
            names["/EmbeddedFiles"],
            leaf_key="/Names",
            budget=MAX_NAME_TREE_NODES,
            max_depth=MAX_NAME_TREE_DEPTH,
        )
    except _WalkAbortedError:
        del names["/EmbeddedFiles"]
        ctx.log.add("name-tree-embeddedfiles")  # the whole tree; no entry was counted
        return
    kept: list[object] = []
    for key, value in leaves:
        if not isinstance(key, pikepdf.String):
            ctx.log.add(_removed_filespec_code(value))
        elif (accepted := _accept_embedded_filespec(ctx, value)) is not None:
            kept.extend((key, accepted))
        else:
            ctx.log.add("file-reference")
    if kept:
        names["/EmbeddedFiles"] = pikepdf.Dictionary(Names=pikepdf.Array(kept))
    else:
        del names["/EmbeddedFiles"]


def _removed_filespec_code(spec: object) -> str:
    """Return the strip code of a removed file specification."""
    return "embedded-file" if is_embedded_filespec(spec) else "file-reference"


def _filter_af(ctx: _Context, holder: pikepdf.Object, *, malformed_code: str) -> None:
    """Keep only the embedded-file entries of ``holder``'s ``/AF`` (associated files).

    Option off: no entry passes, so the key goes. Option on: only the
    entries that pass :func:`_accept_embedded_filespec` stay. An empty
    result, or an ``/AF`` that is not an array, removes the key.

    An indirect ``/AF`` array that many holders share is decided once: each
    later holder reuses the kept entries, and each removed entry is
    counted once.
    """
    af = holder["/AF"]
    if not isinstance(af, pikepdf.Array):
        ctx.log_once(af, malformed_code)
        del holder["/AF"]
        return
    og = _objgen(af)
    if og is not None and og in ctx.af_decisions:
        kept, changed = ctx.af_decisions[og]
    else:
        ctx.visit(len(af))
        kept = []
        changed = False
        for k in range(len(af)):
            entry = af[k]
            accepted = _accept_embedded_filespec(ctx, entry)
            if accepted is None:
                ctx.log_once(entry, _removed_filespec_code(entry))
                changed = True
            else:
                kept.append(accepted)
                changed = changed or not _same(accepted, entry)  # a new object: store it
        if og is not None:
            ctx.af_decisions[og] = (kept, changed)
    if not kept:
        del holder["/AF"]
    elif changed:
        holder["/AF"] = pikepdf.Array(kept)


def _filter_catalog_af(ctx: _Context) -> None:
    """Keep only the embedded-file entries of the catalog ``/AF``."""
    _filter_af(ctx, ctx.pdf.Root, malformed_code="catalog-af")


def _filter_annotation_fs(ctx: _Context, annot: pikepdf.Object) -> None:
    """Remove the ``/FS`` file specification of an annotation unless it is a kept embedded file.

    ``/FS`` of an annotation is a file specification. (``/FS`` of a file
    specification is a file-system name, always a name, and is not handled
    here.)
    """
    accepted = _accept_embedded_filespec(ctx, annot["/FS"])
    if accepted is None:
        ctx.log_once(annot["/FS"], _removed_filespec_code(annot["/FS"]))
        del annot["/FS"]
    elif not _same(accepted, annot["/FS"]):
        annot["/FS"] = accepted


# ---------------------------------------------------------------------------
# Page labels
# ---------------------------------------------------------------------------

_Label = tuple[str, str, int]  # (style name, prefix, number)
# qpdf holds a PDF integer in 64 bits; a label number outside this range
# cannot be written back.
_PDF_INT_MIN: Final = -(2**63)
_PDF_INT_MAX: Final = 2**63 - 1


@dataclass(frozen=True)
class _LabelRanges:
    """The ranges of a page-label tree: each start index and its (style, prefix, first number).

    Each entry is read once here, so a label read per page costs no read of
    the document (one shared entry can serve every page).
    """

    starts: list[int]
    entries: list[tuple[str, str, int | None]]

    def label_of(self, old: int) -> _Label:
        k = max(0, bisect.bisect_right(self.starts, old) - 1)
        start, (style, prefix, first) = self.starts[k], self.entries[k]
        number = None if first is None else first + (old - start)
        if number is None or not _PDF_INT_MIN <= number <= _PDF_INT_MAX:
            # A start number that is not a usable integer, or a label number
            # that a PDF integer cannot hold: the labels cannot be read (the
            # caller removes them).
            msg = "page label number is not a usable integer"
            raise ValueError(msg)
        return (style, prefix, number)


def _label_parts(ctx: _Context, entry: pikepdf.Dictionary) -> tuple[str, str, int | None]:
    """Read one page-label entry: (style name, prefix, first number or None)."""
    raw_style = entry.get("/S")
    style = ctx.name(raw_style)
    if raw_style is not None and style is None:
        msg = "page label style is not a name"
        raise ValueError(msg)
    prefix = entry.get("/P")
    raw_first = entry.get("/St")
    return (
        style or "",
        ctx.string_bytes(prefix).decode("latin-1") if isinstance(prefix, pikepdf.String) else "",
        1 if raw_first is None else bounded_int(raw_first),
    )


def _label_ranges(ctx: _Context, labels: object) -> _LabelRanges:
    leaves = _flatten_tree(ctx, labels, leaf_key="/Nums", budget=MAX_PAGE_LABEL_NODES)
    ranges: list[tuple[int, tuple[str, str, int | None]]] = []
    for key, value in leaves:
        if not isinstance(value, pikepdf.Dictionary):
            continue
        start = bounded_int(key)
        if start is None:
            msg = "page label key is not a usable integer"
            raise ValueError(msg)
        ranges.append((start, _label_parts(ctx, value)))
    ranges.sort(key=lambda r: r[0])
    return _LabelRanges(starts=[s for s, _ in ranges], entries=[e for _, e in ranges])


def _label_entry(label: _Label) -> pikepdf.Dictionary:
    style, prefix, number = label
    entry = pikepdf.Dictionary()
    if style:
        entry["/S"] = pikepdf.Name(style)
    if prefix:
        entry["/P"] = pikepdf.String(prefix.encode("latin-1"))
    if number != 1:
        entry["/St"] = number
    return entry


def remap_page_labels(ctx: _Context, kept_old_indices: list[int]) -> None:
    """Rewrite ``/PageLabels`` for a document whose pages were removed.

    ``kept_old_indices`` lists, in output order, the source index of each
    page that stays. Each kept page keeps its source label. Labels that
    cannot be read are removed and recorded.
    """
    labels = ctx.pdf.Root.get("/PageLabels")
    if labels is None:
        return
    try:
        ranges = _label_ranges(ctx, labels)
        if not ranges.starts:
            return
        new_pairs: list[object] = []
        prev: _Label | None = None
        for new_index, old in enumerate(kept_old_indices):
            cur = ranges.label_of(old)
            if prev is None or cur[:2] != prev[:2] or cur[2] != prev[2] + 1:
                new_pairs.extend((new_index, _label_entry(cur)))
            prev = cur
    except (_WalkAbortedError, TypeError, ValueError, OverflowError):
        del ctx.pdf.Root["/PageLabels"]
        ctx.log.add("page-labels")
        return
    ctx.pdf.Root["/PageLabels"] = pikepdf.Dictionary(Nums=pikepdf.Array(new_pairs))


# ---------------------------------------------------------------------------
# Outlines
# ---------------------------------------------------------------------------


@dataclass
class _OutlineItem:
    """One source outline item. The source is read, never changed: fresh items are written."""

    source: pikepdf.Dictionary
    children: list[_OutlineItem]
    is_open: bool
    dest_ok: bool = False  # the source /Dest stays
    action: pikepdf.Object | None = None  # the object to write as /A (None: no /A)


def _read_outline(ctx: _Context, first: object) -> list[_OutlineItem]:
    """Read an outline item list into Python, bounded and cycle-safe."""
    seen: set[ObjGen] = set()
    count = [0]

    def read_level(node: object, depth: int) -> list[_OutlineItem]:
        if depth > MAX_OUTLINE_DEPTH:
            raise _WalkAbortedError
        items: list[_OutlineItem] = []
        while node is not None:
            if not isinstance(node, pikepdf.Dictionary):
                raise _WalkAbortedError
            og = _objgen(node)
            if og is not None:
                if og in seen:
                    raise _WalkAbortedError
                seen.add(og)
            count[0] += 1
            ctx.visit()
            if count[0] > MAX_OUTLINE_NODES:
                raise _WalkAbortedError
            # A /Count that is not a usable integer reads as a closed item.
            count_value = bounded_int(node.get("/Count"))
            is_open = count_value is not None and count_value > 0
            children = read_level(node.get("/First"), depth + 1)
            items.append(_OutlineItem(source=node, children=children, is_open=is_open))
            node = node.get("/Next")
        return items

    return read_level(first, 0)


def _outline_item_target_ok(ctx: _Context, item: _OutlineItem) -> bool:
    """Check ``/Dest`` and ``/A`` (both, when both are present). Return True if one stays.

    The decisions go into ``item``; the source item is not changed (it can
    be another object too, a page for example). Its ``/AA`` is recorded
    here and not written (:func:`_write_outline` copies only
    ``_OUTLINE_ITEM_KEYS``).
    """
    src = item.source
    item.dest_ok = "/Dest" in src and ctx.destination_ok(src["/Dest"])
    item.action = None
    if "/A" in src:
        try:
            item.action = sanitize_action(ctx, src["/A"])
        except _WalkAbortedError:
            ctx.log.add("action-chain-removed")
    if "/AA" in src:
        ctx.log_once(src["/AA"], "additional-actions")
    return item.dest_ok or item.action is not None


def _filter_outline(ctx: _Context, items: list[_OutlineItem]) -> list[_OutlineItem]:
    kept: list[_OutlineItem] = []
    for item in items:
        item.children = _filter_outline(ctx, item.children)
        had_target = "/Dest" in item.source or "/A" in item.source
        target_ok = _outline_item_target_ok(ctx, item)
        if not target_ok and not item.children:
            ctx.log.add("outline-item-removed")
            continue
        if had_target and not target_ok:
            ctx.log.add("outline-destination-removed")
        kept.append(item)
    return kept


_OUTLINE_ITEM_KEYS: Final = ("/Title", "/Dest", "/A", "/C", "/F")


def _visible_descendants(item: _OutlineItem) -> int:
    return sum(1 + (_visible_descendants(c) if c.is_open else 0) for c in item.children)


def _outline_item_dict(item: _OutlineItem, keys: tuple[str, ...]) -> pikepdf.Dictionary:
    """Return a fresh outline item with the kept ``keys`` of the source and the decided target."""
    new = pikepdf.Dictionary()
    for key in keys:
        if key == "/A":
            if item.action is not None:
                new[key] = item.action
        elif key in item.source and (key != "/Dest" or item.dest_ok):
            new[key] = item.source[key]
    return new


def _write_outline(
    pdf: pikepdf.Pdf, parent: pikepdf.Object, items: list[_OutlineItem], *, keep_se: bool
) -> list[pikepdf.Object]:
    """Write fresh outline item objects. ``/SE`` (a structure element) stays
    only when the structure tree stays."""
    written: list[pikepdf.Object] = []
    keys = (*_OUTLINE_ITEM_KEYS, "/SE") if keep_se else _OUTLINE_ITEM_KEYS
    for item in items:
        new = _outline_item_dict(item, keys)
        new["/Parent"] = parent
        written.append(pdf.make_indirect(new))
    for k, (item, obj) in enumerate(zip(items, written, strict=True)):
        if k > 0:
            obj["/Prev"] = written[k - 1]
        if k + 1 < len(written):
            obj["/Next"] = written[k + 1]
        kids = _write_outline(pdf, obj, item.children, keep_se=keep_se)
        if kids:
            obj["/First"] = kids[0]
            obj["/Last"] = kids[-1]
            n = _visible_descendants(item)
            obj["/Count"] = n if item.is_open else -n
    return written


def _sanitize_outline(ctx: _Context) -> None:
    root = ctx.pdf.Root
    outlines = root.get("/Outlines")
    if outlines is None:
        return
    try:
        items = _read_outline(
            ctx, outlines.get("/First") if isinstance(outlines, pikepdf.Dictionary) else outlines
        )
    except (_WalkAbortedError, TypeError, ValueError):
        del root["/Outlines"]
        ctx.log.add("outline-removed")
        return
    items = _filter_outline(ctx, items)
    new_root = ctx.pdf.make_indirect(pikepdf.Dictionary(Type=pikepdf.Name.Outlines))
    keep_se = not (ctx.recomposed or ctx.pages_removed)
    top = _write_outline(ctx.pdf, new_root, items, keep_se=keep_se)
    if top:
        new_root["/First"] = top[0]
        new_root["/Last"] = top[-1]
        new_root["/Count"] = sum(1 + (_visible_descendants(i) if i.is_open else 0) for i in items)
    root["/Outlines"] = new_root


# ---------------------------------------------------------------------------
# Catalog, pages, annotations, forms
# ---------------------------------------------------------------------------


def _sanitize_open_action(ctx: _Context) -> None:
    root = ctx.pdf.Root
    action = root.get("/OpenAction")
    if action is None:
        return
    keep = False
    if isinstance(action, pikepdf.Array):
        keep = ctx.page_target_ok(action)
    elif isinstance(action, pikepdf.Dictionary) and ctx.name(action.get("/S")) == "/GoTo":
        keep = _sanitize_action_key(ctx, root, "/OpenAction")
    if not keep:
        if "/OpenAction" in root:
            del root["/OpenAction"]
        ctx.log.add("open-action")


def _keeps_annotation(ctx: _Context, annot: object) -> bool:
    """True for an entry of a page's ``/Annots`` that the sanitizer keeps.

    A dictionary whose ``/Subtype`` is in KEPT_ANNOTATION_SUBTYPES, or, with
    ``keep_embedded_files``, a ``/FileAttachment`` whose ``/FS`` holds an
    embedded file. This reads the annotation only; it changes nothing.
    """
    if not isinstance(annot, pikepdf.Dictionary):
        return False
    subtype = ctx.name(annot.get("/Subtype"))
    if subtype in KEPT_ANNOTATION_SUBTYPES:
        return True
    return (
        ctx.keep_embedded_files
        and subtype in EMBEDDED_FILE_ANNOTATION_SUBTYPES
        and is_embedded_filespec(annot.get("/FS"))
    )


def _sanitize_annotation(ctx: _Context, annot: pikepdf.Dictionary) -> pikepdf.Object:
    """Clean a kept annotation and return the object that the page keeps.

    The decisions are made first, without a change. When the annotation
    must change and the structure map holds it in another role too (a page,
    a resource, the catalog), the change goes to a private copy, and the
    page keeps the copy: the other role keeps the object as it is.
    """
    _remove_aa(ctx, annot)  # /AA goes from every dictionary (the sweep rule)
    drop_dest = "/Dest" in annot and not ctx.destination_ok(annot["/Dest"])
    action: pikepdf.Object | None = None
    action_changed = False
    if "/A" in annot:
        try:
            action = sanitize_action(ctx, annot["/A"])
        except _WalkAbortedError:
            ctx.log.add("action-chain-removed")
            action = None
        action_changed = action is None or not _same(action, annot["/A"])
    drop_parent = (
        ctx.pages_removed and ctx.name(annot.get("/Subtype")) == "/Widget" and "/Parent" in annot
    )
    fs: pikepdf.Object | None = None
    if ctx.keep_embedded_files and ctx.name(annot.get("/Subtype")) in (
        EMBEDDED_FILE_ANNOTATION_SUBTYPES
    ):
        fs = _accept_embedded_filespec(ctx, annot.get("/FS"))
    fs_changed = fs is not None and not _same(fs, annot["/FS"])
    if not (drop_dest or action_changed or drop_parent or fs_changed):
        return annot
    target = _private(ctx, annot, ROLE_ANNOTATION)
    if drop_dest:
        del target["/Dest"]
        ctx.log.add("link-destination-removed")
    if action_changed:
        if action is None:
            del target["/A"]
        else:
            target["/A"] = action
    if drop_parent:
        # The parent field can hold values of widgets on removed pages.
        del target["/Parent"]
        ctx.log.add("widget-parent-removed")
    if fs_changed:
        target["/FS"] = fs
    return target


def _sanitize_page_keys(ctx: _Context, page: pikepdf.Page) -> None:
    _remove_aa(ctx, page.obj)
    if "/B" in page.obj:
        # Article beads; the catalog /Threads they belong to never survives.
        del page.obj["/B"]
        ctx.log.add("page-beads")
    if "/DPart" in page.obj and "/DPartRoot" not in ctx.pdf.Root:
        # The page's node of the document-part tree. The catalog /DPartRoot
        # is never kept, and its nodes hold metadata of other pages.
        del page.obj["/DPart"]
        ctx.log.add("page-dpart")


def _sanitize_page(ctx: _Context, page: pikepdf.Page) -> None:
    _sanitize_page_keys(ctx, page)
    annots = page.obj.get("/Annots")
    if annots is None:
        return
    if not isinstance(annots, pikepdf.Array):
        del page.obj["/Annots"]
        ctx.log.add("annotation-removed-malformed")
        return
    kept: list[pikepdf.Object] = []
    changed = False
    ctx.visit(len(annots))
    for k in range(len(annots)):
        annot = annots[k]
        if not isinstance(annot, pikepdf.Dictionary):
            # A stream-typed annotation is malformed too. It is not made
            # dead: the same stream can be page content elsewhere, and the
            # sweep still cleans it wherever it stays reachable.
            ctx.log.add("annotation-removed-malformed")
            changed = True
            continue
        if not _keeps_annotation(ctx, annot):
            subtype = ctx.name(annot.get("/Subtype"))
            ctx.log.add(f"annotation-removed-{_code(_ANNOTATION_CODES, subtype)}")
            og = _objgen(annot)
            if og is not None:
                ctx.dead.add(og)
            changed = True
            continue
        new = _sanitize_annotation(ctx, annot)
        changed = changed or not _same(new, annot)
        kept.append(new)
    if changed:
        # A new array: an /Annots array that another page also lists is
        # not changed.
        page.obj["/Annots"] = pikepdf.Array(kept)


def _sanitize_fields(ctx: _Context, acroform: pikepdf.Object) -> None:
    """Remove ``/AA`` and disallowed ``/A`` from every node of the field tree."""
    fields = acroform.get("/Fields")
    if fields is None:
        return
    seen: set[ObjGen] = set()
    stack: list[object] = (
        [fields[k] for k in range(len(fields))] if isinstance(fields, pikepdf.Array) else []
    )
    nodes = 0
    while stack:
        node = stack.pop()
        if not _has_keys(node):  # a stream-typed field node is checked too
            continue
        og = _objgen(node)
        if og is not None:
            if og in seen:
                raise _WalkAbortedError
            seen.add(og)
        nodes += 1
        if nodes > MAX_FIELD_NODES:
            raise _WalkAbortedError
        ctx.visit()
        _remove_aa(ctx, node)
        _sanitize_action_key(ctx, node)
        kids = node.get("/Kids")
        if isinstance(kids, pikepdf.Array):
            stack.extend(kids[k] for k in range(len(kids)))


def _sanitize_acroform(ctx: _Context) -> None:
    root = ctx.pdf.Root
    acroform = root.get("/AcroForm")
    if acroform is None:
        return
    if ctx.pages_removed or not isinstance(acroform, pikepdf.Dictionary):
        del root["/AcroForm"]
        ctx.log.add("acroform")
        return
    if "/XFA" in acroform:
        acroform = _private_value(ctx, root, "/AcroForm", ROLE_ACROFORM)
        del acroform["/XFA"]
        ctx.log.add("xfa")
    try:
        _sanitize_fields(ctx, acroform)
    except _WalkAbortedError:
        del root["/AcroForm"]
        ctx.log.add("acroform")


def _sanitize_catalog_keys(ctx: _Context) -> None:
    root = ctx.pdf.Root
    drop_structure = ctx.recomposed or ctx.pages_removed
    for key in sorted(root.keys()):
        if key == "/AA":
            del root[key]
            ctx.log.add("additional-actions")
        elif key in {"/StructTreeRoot", "/MarkInfo"}:
            if drop_structure:
                del root[key]
                ctx.log.add("struct-tree" if key == "/StructTreeRoot" else "mark-info")
        elif key == "/AF" and ctx.keep_embedded_files:
            _filter_catalog_af(ctx)
        elif key == "/Metadata" and not isinstance(root[key], pikepdf.Stream):
            # XMP metadata is a stream (ISO 32000-2, 14.3.2). Any other type
            # is malformed, and the structural save cannot update it.
            del root[key]
            ctx.log.add("catalog-metadata")
        elif key not in KEPT_CATALOG_KEYS:
            del root[key]
            ctx.log.add(f"catalog-{_code(_CATALOG_CODES, key)}")


# ---------------------------------------------------------------------------
# Reachability sweep
# ---------------------------------------------------------------------------

# Keys removed from every dictionary, with their strip codes.
_SWEEP_DROP_KEYS: Final[dict[str, str]] = {
    "/AA": "additional-actions",
    "/JS": "javascript-action",
    "/EF": "embedded-file",
    "/RF": "related-files",
    "/Ref": "reference-xobject",
    "/DestOutputProfileRef": "output-profile-reference",
    # OPI proxies (XObject /OPI, deprecated in PDF 2.0) name an external
    # high-resolution file through their /F file specification.
    "/OPI": "file-reference",
}
# Keys removed from stream dictionaries only: external stream data.
_SWEEP_STREAM_DROP_KEYS: Final = ("/F", "/FFilter", "/FDecodeParms")
# The keys whose value is an action wherever they are (ISO 32000-1 12.6.2,
# 12.4.4.2): /A of annotations, fields and outline items, /PA of link
# annotations (PDF 2.0) and of navigation nodes, /NA of navigation nodes
# (/PresSteps). The table "Where an action can live" in SPEC section 4.4
# names every other place.
_ACTION_KEYS: Final = ("/A", "/PA", "/NA")


def _is_action(value: object) -> bool:
    """True for a dictionary or a stream with a name ``/S``: an action.

    A stream-typed action is an action too, and :func:`sanitize_action`
    removes it as malformed (``action-removed-malformed``).
    """
    return _has_keys(value) and isinstance(value.get("/S"), pikepdf.Name)


def _sweep_file_specifications(ctx: _Context, holder: pikepdf.Object) -> None:
    """Apply the file-specification rule at the keys whose position makes them one.

    ``/AF`` (associated files) on any dictionary or stream: pages,
    XObjects, annotations, structure elements, marked-content property
    lists. ``/FS`` of an annotation (any subtype that the sanitizer keeps).
    The decision is by the key that leads to the value, never by shape
    alone: a string under ``/F`` in a font, a function or an inline image
    is not touched.
    """
    if "/AF" in holder:
        _filter_af(ctx, holder, malformed_code="file-reference")
    if (
        "/FS" in holder
        and ctx.name(holder.get("/Subtype")) in _ANNOTATION_CODES
        and not isinstance(holder["/FS"], pikepdf.Name)
    ):
        _filter_annotation_fs(ctx, holder)


def _sweep_dictionary(ctx: _Context, holder: pikepdf.Object, *, is_stream: bool) -> None:
    _sweep_file_specifications(ctx, holder)
    for key, code in _SWEEP_DROP_KEYS.items():
        if key == "/EF" and key in holder and ctx.keep_embedded_files:
            # Kept only on a specification accepted by position, never by
            # shape. The sweep can meet a specification before the /AF or
            # /FS that accepts it, so the decision waits for the end.
            ctx.ef_pending.append(holder)
            continue
        if key in holder:
            ctx.log_once(holder[key], code)
            del holder[key]
    if is_stream:
        for key in _SWEEP_STREAM_DROP_KEYS:
            if key in holder:
                del holder[key]
                ctx.log.add("external-stream-data")
    for key in _ACTION_KEYS:
        if key in holder and _is_action(holder[key]):
            _sanitize_action_key(ctx, holder, key)


def _cut_dead(ctx: _Context, value: object) -> bool:
    og = _objgen(value)
    return og is not None and og in ctx.dead


_CONTAINERS: Final = (pikepdf.Array, pikepdf.Dictionary, pikepdf.Stream)


def _sweep_array(ctx: _Context, arr: pikepdf.Object, stack: list[pikepdf.Object]) -> None:
    ctx.visit(len(arr))
    for k in range(len(arr)):
        item = arr[k]
        if _cut_dead(ctx, item):
            arr[k] = None
            ctx.log.add("dead-reference")
        elif isinstance(item, _CONTAINERS):
            stack.append(item)


def _sweep_values(ctx: _Context, obj: pikepdf.Object, stack: list[pikepdf.Object]) -> None:
    keys = sorted(obj.keys())  # a set: sorted, so the walk order is the same each run
    ctx.visit(len(keys))
    for key in keys:
        value = obj[key]
        if _cut_dead(ctx, value):
            del obj[key]
            ctx.log.add("dead-reference")
        elif isinstance(value, _CONTAINERS):
            stack.append(value)


def _sweep(ctx: _Context) -> None:
    """Visit every object reachable from the trailer once.

    Remove active content wherever it is, and cut every reference to a dead
    object: a dictionary key is deleted, an array element becomes null (the
    array keeps its length, so positions do not shift).
    """
    seen: set[ObjGen] = set()
    stack: list[pikepdf.Object] = [ctx.pdf.trailer]
    while stack:
        obj = stack.pop()
        og = _objgen(obj)
        if og is not None:
            if og in seen:
                continue
            seen.add(og)
        ctx.visit()
        if isinstance(obj, pikepdf.Array):
            _sweep_array(ctx, obj, stack)
            continue
        is_stream = isinstance(obj, pikepdf.Stream)
        if not is_stream and not isinstance(obj, pikepdf.Dictionary):
            continue
        _sweep_dictionary(ctx, obj, is_stream=is_stream)
        _sweep_values(ctx, obj, stack)
    for holder in ctx.ef_pending:
        og = _objgen(holder)
        kept = ctx.spec_replacements.get(og) if og is not None else None
        if "/EF" in holder and (kept is None or not _same(kept, holder)):
            ctx.log_once(holder["/EF"], "embedded-file")
            del holder["/EF"]


# ---------------------------------------------------------------------------
# Structure map: what the kept pages need
# ---------------------------------------------------------------------------


def _add_role(ctx: _Context, obj: object, role: str) -> None:
    og = _objgen(obj)
    if og is not None:
        ctx.roles.setdefault(og, set()).add(role)


def _map_draw_closure(ctx: _Context, starts: list[object]) -> None:
    """Give ROLE_DRAW to every indirect object reachable from ``starts`` (every key followed).

    Each object is read once; every container and every element or value
    read counts against the visit budget.
    """
    seen: set[ObjGen] = set()
    stack = [obj for obj in starts if isinstance(obj, _CONTAINERS)]
    while stack:
        obj = stack.pop()
        og = _objgen(obj)
        if og is not None:
            if og in seen:
                continue
            seen.add(og)
            ctx.roles.setdefault(og, set()).add(ROLE_DRAW)
        ctx.visit()
        if isinstance(obj, pikepdf.Array):
            ctx.visit(len(obj))
            stack.extend(item for k in range(len(obj)) if isinstance(item := obj[k], _CONTAINERS))
            continue
        keys = list(obj.keys())
        ctx.visit(len(keys))
        stack.extend(value for key in keys if isinstance(value := obj[key], _CONTAINERS))


def _map_structure(ctx: _Context) -> None:
    """Record the roles of the objects that the kept pages need (``ctx.roles``).

    The catalog, the page-tree nodes above each kept page, the kept pages,
    the annotations that the sanitizer keeps on them, and ROLE_DRAW for
    every object that decides what a kept page draws: the page drawing keys
    (_PAGE_DRAW_KEYS), the inheritable keys of the page-tree nodes, the
    appearance of each kept annotation and the catalog drawing keys, each
    followed through every key. The rules then never change one of these
    objects in another role (:func:`_private`) and never make one dead
    (:func:`_protect_in_use`).
    """
    root = ctx.pdf.Root
    _add_role(ctx, root, ROLE_CATALOG)
    _add_role(ctx, root.get("/Pages"), ROLE_PAGE_TREE)
    starts: list[object] = [root.get(key) for key in _CATALOG_DRAW_KEYS]
    acroform = root.get("/AcroForm")
    if isinstance(acroform, pikepdf.Dictionary):
        starts.append(acroform.get("/DR"))
    nodes_seen: set[ObjGen] = set()
    for page in ctx.pdf.pages:
        obj = page.obj
        _add_role(ctx, obj, ROLE_PAGE)
        ctx.visit(len(_PAGE_DRAW_KEYS))
        starts.extend(obj.get(key) for key in _PAGE_DRAW_KEYS)
        node = obj.get("/Parent")
        for _ in range(MAX_PAGE_TREE_DEPTH):
            og = _objgen(node)
            if not isinstance(node, pikepdf.Dictionary) or og is None or og in nodes_seen:
                break
            nodes_seen.add(og)
            _add_role(ctx, node, ROLE_PAGE_TREE)
            ctx.visit(len(_INHERITABLE_KEYS))
            starts.extend(node.get(key) for key in _INHERITABLE_KEYS)
            node = node.get("/Parent")
        annots = obj.get("/Annots")
        if isinstance(annots, pikepdf.Array):
            ctx.visit(len(annots))
            for k in range(len(annots)):
                annot = annots[k]
                if _keeps_annotation(ctx, annot):
                    _add_role(ctx, annot, ROLE_ANNOTATION)
                    starts.extend(annot.get(key) for key in _ANNOTATION_DRAW_KEYS)
    _map_draw_closure(ctx, starts)


def _protect_in_use(ctx: _Context) -> None:
    """Keep out of ``ctx.dead`` every object of the structure map.

    A dead object is an annotation that the sanitizer removed from a page,
    or a removed page and the annotations of removed and flattened pages
    (given by the caller). When the same object is also the catalog, a
    page-tree node, a kept page, a kept annotation or something a kept page
    draws, only the removed position goes: the object stays in its other
    use, recorded as ``dead-object-in-use``, and the sweep still removes
    its active content. A removed page that a kept page needs is refused:
    keeping it would keep the content of a page that is not selected.
    """
    for og in sorted(ctx.dead):
        if og not in ctx.roles:
            continue
        if og not in ctx.page_ids:
            obj = ctx.pdf.get_object(og)
            if isinstance(obj, pikepdf.Dictionary) and ctx.name(obj.get("/Type")) == "/Page":
                msg = "a page that is not selected is also used by a kept page; refusing"
                raise MaliciousPDFError(msg)
        ctx.dead.discard(og)
        ctx.log.add("dead-object-in-use")


def _private_catalog(ctx: _Context) -> None:
    """Make the catalog private before its rules change it.

    A catalog that a kept page also uses in another role (as its
    resources, for example) is copied: the trailer gets the copy, and the
    other role keeps the object as it is.
    """
    root = ctx.pdf.Root
    new = _private(ctx, root, ROLE_CATALOG)
    if new is not root:
        ctx.pdf.trailer["/Root"] = new


def sanitize_document(
    pdf: pikepdf.Pdf,
    *,
    recomposed: bool,
    pages_removed: bool = False,
    dead: set[ObjGen] | None = None,
    log: StripLog | None = None,
    keep_embedded_files: bool = False,
    deadline: float | None = None,
) -> StripLog:
    """Apply the allow-list to the whole of ``pdf`` in place and return the strip log.

    ``recomposed`` is True when at least one page was rebuilt from images:
    the structure tree then refers to content that no longer exists.
    ``pages_removed`` is
    True when pages of the source are not in the output: the structure
    tree, ``/AcroForm`` and widget ``/Parent`` links then go, because they
    can hold content of the removed pages. ``dead`` holds the object ids of
    removed pages and annotations; no reference to them survives, except
    where a kept page needs the object (:func:`_protect_in_use`).
    ``keep_embedded_files`` keeps the attachments (module docstring).
    ``deadline`` (a ``time.monotonic()`` value) stops the run with
    :class:`~hankpdf.exceptions.TotalTimeoutError`.

    Raises :class:`~hankpdf.exceptions.MaliciousPDFError` (a structured
    error that every caller handles) when the document cannot be sanitized
    within bounded work. As a last resort, a ``RecursionError`` or a walk
    error that a rule did not handle becomes the same error, so no raw
    traceback leaves the sanitizer.
    """
    strips = log if log is not None else StripLog()
    try:
        _sanitize_document(
            pdf,
            strips,
            recomposed=recomposed,
            pages_removed=pages_removed,
            dead=dead,
            keep_embedded_files=keep_embedded_files,
            deadline=deadline,
        )
    except (RecursionError, _WalkAbortedError):
        msg = "the document structure is too deep or too large to sanitize; refusing"
        raise MaliciousPDFError(msg) from None
    return strips


def _sanitize_document(
    pdf: pikepdf.Pdf,
    strips: StripLog,
    *,
    recomposed: bool,
    pages_removed: bool,
    dead: set[ObjGen] | None,
    keep_embedded_files: bool,
    deadline: float | None,
) -> None:
    ctx = _Context(
        pdf=pdf,
        log=strips,
        page_ids=frozenset(p.obj.objgen for p in pdf.pages),
        recomposed=recomposed,
        pages_removed=pages_removed,
        keep_embedded_files=keep_embedded_files,
        dead=set(dead) if dead is not None else set(),
        deadline=deadline,
    )
    _map_structure(ctx)
    _private_catalog(ctx)
    _sanitize_catalog_keys(ctx)
    _sanitize_named_dests(ctx)
    _sanitize_names(ctx)
    _sanitize_open_action(ctx)
    _sanitize_outline(ctx)
    for page in pdf.pages:
        _sanitize_page(ctx, page)
    _sanitize_acroform(ctx)
    _protect_in_use(ctx)
    _sweep(ctx)


def make_context(pdf: pikepdf.Pdf, log: StripLog) -> _Context:
    """Return a sanitizer context for ``pdf`` (used by page-label remapping)."""
    return _Context(pdf=pdf, log=log, page_ids=frozenset(p.obj.objgen for p in pdf.pages))


def resolve_inherited(page: pikepdf.Page, key: str) -> pikepdf.Object | None:
    """Return ``key`` from the page or the nearest ``/Parent``, bounded and cycle-safe."""
    node: object = page.obj
    seen: set[ObjGen] = set()
    for _ in range(MAX_PAGE_TREE_DEPTH):
        if not isinstance(node, pikepdf.Dictionary):
            return None
        if key in node:
            value: pikepdf.Object = node[key]
            return value
        og = _objgen(node)
        if og is not None:
            if og in seen:
                return None
            seen.add(og)
        node = node.get("/Parent")
    return None
