"""Triage phase: cheap structural scan of an input PDF.

Never decodes image streams. Returns a :class:`TriageReport` with enough
information for the sanitize + recompress phases to decide how to handle
the input. See SPEC.md §4 for the weird-PDF taxonomy.
"""

from __future__ import annotations

import io
import re
import time
import unicodedata
from typing import Final, Literal, TypeGuard

import pikepdf

from hankpdf.engine._numbers import bounded_int
from hankpdf.exceptions import CorruptPDFError, MaliciousPDFError, TotalTimeoutError
from hankpdf.types import TriageReport

TriageClassification = Literal["proceed", "refuse", "pass-through", "require-password"]

# Visits of the active-content walk (each container, each array element and
# each dictionary value read). Past it, triage refuses the document
# (MaliciousPDFError). Measured 2026-11-12: the largest of the seven public
# corpus files and the nine generated fixtures needs 41,334 visits (a
# 36-page NTRS report), at about 1 to 2 us of CPU per visit. 20,000,000 is
# 484 times that, and 1.7 times a 10,000-page document (the max_pages
# default) at the highest per-page rate measured (1,150 visits per page).
#
# One budget covers the whole triage of a document: the active-content walk,
# the JBIG2 scan of the page resources and the signature walk of the form
# fields and the page widgets. Each distinct resources dictionary, XObject
# dictionary and XObject stream is read once (by object id), so the cost is
# linear in the document, not in pages times entries. When the budget or the
# run deadline ends, triage does not guess a field of the report: it refuses
# the document (MaliciousPDFError, or TotalTimeoutError for the deadline), the
# stricter path.
MAX_TRIAGE_VISITS: Final = 20_000_000
_TRIAGE_BUDGET_MSG: Final = "the triage walk budget ran out; refusing the document"
# The deadline is read once per this many visits.
_DEADLINE_STRIDE: Final = 1024
# Levels of /Parent walked to resolve an inherited field attribute (/FT, /V).
# Real form trees are 1 to 5 levels deep; a deeper chain is read to this
# level and the walk of the fields from /AcroForm /Fields (with no depth
# bound, only the budget) still reaches every node.
MAX_FIELD_DEPTH: Final = 64
_CONTAINERS: Final = (pikepdf.Array, pikepdf.Dictionary, pikepdf.Stream)

# producer_fingerprint keeps at most this many characters of /Producer. Real
# producer strings are well under 100 characters (for example "Adobe PDF
# Library 15.0; modified using iText 5.5.13").
MAX_PRODUCER_CHARS: Final = 200
_UNSAFE_CATEGORIES: Final = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})

_LINEARIZED_SCAN_WINDOW = 1024
_LINEARIZED_MARKER = re.compile(rb"/Linearized\s+[0-9.]+")


def _has_keys(obj: object) -> TypeGuard[pikepdf.Object]:
    """True for a dictionary or a stream (whose dictionary holds keys).

    In pikepdf a Stream is not an instance of ``pikepdf.Dictionary``. Every
    place that means "a dictionary, or the dictionary of a stream" uses this
    test, so a stream-typed object is never skipped.
    """
    return isinstance(obj, (pikepdf.Dictionary, pikepdf.Stream))


class _Budget:
    """The visit budget and the run deadline of one triage."""

    def __init__(self, deadline: float | None = None) -> None:
        self.spent = 0
        self.deadline = deadline
        self._next_clock = _DEADLINE_STRIDE

    def check(self, extra: int = 0) -> None:
        """Refuse when ``spent + extra`` is over the budget, or the deadline has passed."""
        if self.spent + extra > MAX_TRIAGE_VISITS:
            raise MaliciousPDFError(_TRIAGE_BUDGET_MSG)
        if self.deadline is not None and self.spent >= self._next_clock:
            self._next_clock = self.spent + _DEADLINE_STRIDE
            if time.monotonic() > self.deadline:
                msg = "total_timeout_seconds ran out in triage"
                raise TotalTimeoutError(msg)

    def spend(self, n: int = 1) -> None:
        """Check that ``n`` more visits fit (before they are made), then count them."""
        self.check(n)
        self.spent += n


def _detect_linearized(pdf_bytes: bytes) -> bool:
    """Scan the first ~1 KB for the Linearized marker — cheaper than a full walk."""
    prefix = pdf_bytes[:_LINEARIZED_SCAN_WINDOW]
    return bool(_LINEARIZED_MARKER.search(prefix))


def _canonical_oid(obj: object) -> int | None:
    """Canonical identity for pikepdf objects, or ``None`` for direct objects.

    pikepdf returns a fresh Python wrapper each time you traverse the
    same indirect reference, so plain ``id(obj)`` does not dedupe and
    the cycle-detection set grows unboundedly. ``objgen`` (a tuple of
    object number + generation) is the PDF-spec canonical identity for
    indirect refs; we hash it.

    **Direct (inline) objects return ``None``** — pikepdf reports
    ``objgen=(0, 0)`` for every direct Dictionary or Array regardless of
    position in the tree, so objgen cannot disambiguate them. ``id()``
    on the Python wrapper is also unsafe: pikepdf creates a fresh
    wrapper per access and Python's allocator can recycle the address of
    a recently-GC'd wrapper, making two distinct direct siblings collide
    intermittently (verified by macOS/Windows CI flakes on the
    JS-detection regression test). Returning ``None`` tells the walker
    "don't dedup this object" — which is correct because a well-formed
    PDF cannot form cycles through direct objects (cycles require
    indirect references). The walker still bounds recursion via
    ``max_depth``.

    ``getattr`` defends against future pikepdf versions whose ``objgen``
    raises on access for direct objects; we treat any failure as direct.
    """
    try:
        objgen = getattr(obj, "objgen", None)
    except Exception:  # noqa: BLE001 — defensive; any pikepdf error → treat as direct
        return None
    if objgen is not None and objgen != (0, 0):
        return hash(objgen)
    return None


def _mark_visited_indirect(obj: object, visited: set[int]) -> bool:
    """Add ``obj``'s canonical id to ``visited`` if it's an indirect ref.

    Returns ``True`` if the caller should skip recursing (already visited).
    Direct objects always return ``False`` (no dedup; they can't form
    cycles in a well-formed PDF).
    """
    oid = _canonical_oid(obj)
    if oid is None:
        return False
    if oid in visited:
        return True
    visited.add(oid)
    return False


def _read_container(
    cur: pikepdf.Object, target_names: frozenset[str], hits: set[str], spent: int
) -> tuple[int, list[object]]:
    """Read one dictionary, stream or array: return (visits, child containers).

    Keys found in ``target_names`` go into ``hits``. Arrays are read by index.
    The budget is checked against ``spent`` BEFORE the elements are read, so
    one huge container cannot spend more than the budget.
    """
    children: list[object] = []
    if _has_keys(cur):
        keys = sorted(cur.keys())
        if spent + 1 + len(keys) > MAX_TRIAGE_VISITS:
            raise MaliciousPDFError(_TRIAGE_BUDGET_MSG)
        for key in keys:
            bare = str(key).lstrip("/")  # str-ok: a key of keys() is a short Python str
            if bare in target_names:
                hits.add(bare)
            value = cur[key]
            if isinstance(value, _CONTAINERS):
                children.append(value)
        return 1 + len(keys), children
    n = len(cur)
    if spent + 1 + n > MAX_TRIAGE_VISITS:
        raise MaliciousPDFError(_TRIAGE_BUDGET_MSG)
    for k in range(n):
        item = cur[k]
        if isinstance(item, _CONTAINERS):
            children.append(item)
    return 1 + n, children


def _walk_dict_for_names(
    obj: object,
    target_names: frozenset[str],
    visited: set[int],
    depth: int = 0,
    max_depth: int = 64,
    *,
    visits: list[int] | None = None,
    budget: _Budget | None = None,
) -> set[str]:
    """Walk a pikepdf Object tree; return the subset of ``target_names`` found as keys.

    ``target_names`` is compared against dict keys as plain strings (leading
    slash stripped). Visited indirect object identities are tracked via
    :func:`_canonical_oid` (which returns ``None`` for direct objects). A
    stream's dictionary is read like any dictionary.

    The walk is iterative, so a long chain of indirect objects costs no
    Python stack. ``depth`` counts DIRECT (inline) nesting only: the number
    of inline containers between an object and the nearest indirect object
    above it. It restarts at 0 at every indirect object. Past ``max_depth``
    the walk refuses the document.

    A chain of indirect objects is not nesting. The siblings of an outline
    are linked by ``/Next``, so the path from the catalog to bookmark k is k
    objects long. The first version of this walk counted every such step as
    one level and refused any document with more than about 60 bookmarks in
    a row (a public GAO report, for example). The visited set already stops
    a cycle of indirect objects, and the cap on inline nesting is what
    bounds a hostile tree of direct objects.

    The cost is bounded too. Arrays are read by index (a pikepdf iterator
    costs about 100 us to make, an index read about 1 us), only containers
    go on the stack, and each container and each element or value read
    counts one visit. Past MAX_TRIAGE_VISITS the walk refuses the document
    (``MaliciousPDFError``). ``visits`` (a one-item list) receives the count.
    ``budget`` is the budget of the whole triage: the walk starts from what
    the other phases spent, adds its own visits and checks the deadline.
    """
    hits: set[str] = set()
    stack: list[tuple[object, int]] = [(obj, depth)]
    start = budget.spent if budget is not None else 0
    count = 0
    try:
        while stack:
            cur, direct_depth = stack.pop()
            if direct_depth > max_depth:
                msg = f"nested resource tree exceeds inspection depth ({max_depth}); refusing"
                raise MaliciousPDFError(msg)
            if not isinstance(cur, _CONTAINERS) or _mark_visited_indirect(cur, visited):
                continue
            # The children of an indirect object start a new inline count.
            child_depth = 1 if _canonical_oid(cur) is not None else direct_depth + 1
            reads, children = _read_container(cur, target_names, hits, start + count)
            count += reads
            if budget is not None:
                budget.spent = start + count
                budget.check()
            stack.extend((child, child_depth) for child in children)
    finally:
        if visits is not None:
            visits[0] += count
        if budget is not None:
            budget.spent = start + count
    return hits


_SCAN_NAMES: Final = frozenset({"JavaScript", "JS", "EmbeddedFiles", "EmbeddedFile"})


def _scan_active_content(pdf: pikepdf.Pdf, budget: _Budget | None = None) -> tuple[bool, bool]:
    """Return (has_javascript, has_embedded_files) from ONE walk of the catalog."""
    hits = _walk_dict_for_names(pdf.Root, _SCAN_NAMES, set(), budget=budget)
    return bool(hits & {"JavaScript", "JS"}), bool(hits & {"EmbeddedFiles", "EmbeddedFile"})


def _detect_javascript(pdf: pikepdf.Pdf) -> bool:
    """True if any object tree contains JavaScript, JS, OpenAction with JS."""
    root = pdf.Root
    hits = _walk_dict_for_names(root, frozenset({"JavaScript", "JS"}), set())
    return bool(hits)


def _detect_embedded_files(pdf: pikepdf.Pdf) -> bool:
    root = pdf.Root
    hits = _walk_dict_for_names(root, frozenset({"EmbeddedFiles", "EmbeddedFile"}), set())
    return bool(hits)


def _first_seen(obj: object, seen: set[int]) -> bool:
    """True the first time an indirect ``obj`` is met (always for a direct one)."""
    return not _mark_visited_indirect(obj, seen)


def _is_jbig2(xobj: pikepdf.Stream, budget: _Budget) -> bool:
    filt = xobj.stream_dict.get("/Filter")
    if isinstance(filt, pikepdf.Array):
        budget.spend(len(filt))
        filters: list[object] = [filt[k] for k in range(len(filt))]
    else:
        filters = [filt]
    return any(isinstance(f, pikepdf.Name) and f == pikepdf.Name.JBIG2Decode for f in filters)


def _detect_jbig2_streams(pdf: pikepdf.Pdf, budget: _Budget | None = None) -> bool:
    """Scan page resources for any XObject with /Filter /JBIG2Decode.

    A ``/Resources`` or ``/XObject`` that is not a dictionary reads as absent.
    Each distinct resources dictionary, ``/XObject`` dictionary and XObject
    stream is read once, and every page and entry counts against the triage
    budget, so N pages that share one dictionary of M entries cost N + M
    visits, not N x M.
    """
    budget = budget if budget is not None else _Budget()
    seen: set[int] = set()
    for page in pdf.pages:
        budget.spend()
        resources = page.obj.get("/Resources")
        if not _has_keys(resources) or not _first_seen(resources, seen):
            continue
        xobjects = resources.get("/XObject")
        if not _has_keys(xobjects) or not _first_seen(xobjects, seen):
            continue
        keys = sorted(xobjects.keys())
        budget.spend(len(keys))
        for key in keys:
            xobj = xobjects[key]
            if not isinstance(xobj, pikepdf.Stream) or not _first_seen(xobj, seen):
                continue
            if _is_jbig2(xobj, budget):
                return True
    return False


def _signature_value(ft: object, value: object) -> bool:
    """True for a signature value.

    A ``/V`` dictionary of a ``/Sig`` field, or a ``/V`` dictionary that
    holds ``/ByteRange`` and ``/Contents``.
    """
    if not _has_keys(value):
        return False
    if isinstance(ft, pikepdf.Name) and ft == pikepdf.Name.Sig:
        return True
    return "/ByteRange" in value and "/Contents" in value


def _fields_hold_signature(fields: pikepdf.Array, budget: _Budget) -> bool:
    """Walk ``/AcroForm /Fields`` and every ``/Kids`` for a signature value.

    ``/FT`` and ``/V`` are inherited from the parent field. The walk is
    iterative and cycle-safe; every node counts against the triage budget,
    so its depth needs no other bound.
    """
    seen: set[int] = set()
    budget.spend(len(fields))
    stack: list[tuple[object, object, object]] = [
        (fields[k], None, None) for k in range(len(fields))
    ]
    while stack:
        node, inherited_ft, inherited_v = stack.pop()
        if not _has_keys(node) or not _first_seen(node, seen):
            continue
        budget.spend()
        own_ft, own_v = node.get("/FT"), node.get("/V")  # inherited when absent
        ft = inherited_ft if own_ft is None else own_ft
        value = inherited_v if own_v is None else own_v
        if _signature_value(ft, value):
            return True
        kids = node.get("/Kids")
        if isinstance(kids, pikepdf.Array):
            budget.spend(len(kids))
            stack.extend((kids[k], ft, value) for k in range(len(kids)))
    return False


def _inherited(node: pikepdf.Object, key: str, budget: _Budget) -> object:
    """Return ``key`` from ``node`` or the nearest ``/Parent`` (MAX_FIELD_DEPTH levels, cycle-safe)."""
    seen: set[int] = set()
    cur: object = node
    for _ in range(MAX_FIELD_DEPTH):
        if not _has_keys(cur) or not _first_seen(cur, seen):
            return None
        budget.spend()
        if key in cur:
            return cur[key]
        cur = cur.get("/Parent")
    return None


def _widgets_hold_signature(pdf: pikepdf.Pdf, budget: _Budget) -> bool:
    """Look at every annotation of every page for a signature value (a widget not in ``/Fields``)."""
    seen: set[int] = set()
    for page in pdf.pages:
        budget.spend()
        annots = page.obj.get("/Annots")
        if not isinstance(annots, pikepdf.Array) or not _first_seen(annots, seen):
            continue
        budget.spend(len(annots))
        for k in range(len(annots)):
            annot = annots[k]
            if not _has_keys(annot) or not _first_seen(annot, seen):
                continue
            ft = _inherited(annot, "/FT", budget)
            if _signature_value(ft, _inherited(annot, "/V", budget)):
                return True
    return False


def _detect_signature(pdf: pikepdf.Pdf, budget: _Budget | None = None) -> tuple[bool, bool]:
    """Return (is_signed, is_certifying_signature).

    A document is signed when ``/AcroForm /SigFlags`` has bit 1, or when it
    holds a signature value, whatever ``/SigFlags`` says (it is optional in
    ISO 32000): a field of ``/AcroForm /Fields`` at any depth, or a widget
    on any page, whose ``/FT`` is ``/Sig`` (inherited through ``/Parent``)
    with a ``/V`` dictionary, or whose ``/V`` dictionary holds ``/ByteRange``
    and ``/Contents``. A ``/SigFlags`` bit 1 with no signature value still
    marks the document as signed (the stricter reading, as before).

    An ``/AcroForm`` or ``/Perms`` that is not a dictionary reads as absent.
    ``/Perms /DocMDP`` marks a certified file even when ``/AcroForm`` is
    absent or malformed (fail closed: the signature gate refuses it).
    """
    budget = budget if budget is not None else _Budget()
    acroform = pdf.Root.get("/AcroForm")
    is_signed = False
    if _has_keys(acroform):
        # Bit 1: signatures exist. A /SigFlags that is not a usable integer
        # reads as no flag.
        sig_flags = bounded_int(acroform.get("/SigFlags"))
        is_signed = sig_flags is not None and bool(sig_flags & 1)
        fields = acroform.get("/Fields")
        if not is_signed and isinstance(fields, pikepdf.Array):
            is_signed = _fields_hold_signature(fields, budget)
    # Certifying-signature marker: /Perms /DocMDP
    perms = pdf.Root.get("/Perms")
    is_certifying = _has_keys(perms) and perms.get("/DocMDP") is not None
    if not (is_signed or is_certifying):
        is_signed = _widgets_hold_signature(pdf, budget)
    # DocMDP implies a signature even if SigFlags wasn't set.
    return (is_signed or is_certifying), is_certifying


def _detect_pdf_a(pdf: pikepdf.Pdf) -> bool:
    """Look for pdfaid:part in the document XMP metadata."""
    metadata = pdf.Root.get("/Metadata")
    if metadata is None:
        return False
    try:
        raw = metadata.read_raw_bytes() if isinstance(metadata, pikepdf.Stream) else None
    except pikepdf.PdfError:
        return False
    if not raw:
        return False
    return b"pdfaid:part" in raw


def _detect_tagged(pdf: pikepdf.Pdf) -> bool:
    """True for ``/MarkInfo /Marked true`` or a ``/StructTreeRoot``.

    A ``/MarkInfo`` that is not a dictionary reads as absent.
    """
    mark = pdf.Root.get("/MarkInfo")
    if _has_keys(mark):
        marked: object = mark.get("/Marked")  # pikepdf gives a PDF boolean as a bool
        if marked is True:
            return True
    return pdf.Root.get("/StructTreeRoot") is not None


def _get_producer(pdf: pikepdf.Pdf) -> str | None:
    """Return ``TriageReport.producer_fingerprint``: the ``/Info /Producer`` text.

    It is the producer text itself, not a hash. Only a string counts (any
    other type gives None). Control and format characters (Unicode
    categories Cc, Cf, Cs, Zl, Zp: terminal escapes, line breaks, NUL,
    bidirectional overrides) are removed, and the text is cut to
    MAX_PRODUCER_CHARS characters, so a hostile value cannot change what a
    terminal or a log shows, or grow the report.
    """
    info = pdf.trailer.get("/Info")
    if not _has_keys(info):
        return None
    prod = info.get("/Producer")
    if not isinstance(prod, pikepdf.String):
        return None
    raw = str(prod)  # str-ok: a String (checked above), read once per document
    text = "".join(ch for ch in raw if unicodedata.category(ch) not in _UNSAFE_CATEGORIES)
    return text[:MAX_PRODUCER_CHARS]


def _classify(
    *,
    is_encrypted: bool,
    is_signed: bool,
    is_certified: bool,
) -> TriageClassification:
    if is_encrypted:
        return "require-password"
    if is_certified or is_signed:
        return "refuse"
    return "proceed"


def triage(
    pdf_bytes: bytes, *, password: str | None = None, deadline: float | None = None
) -> TriageReport:
    """Classify a PDF input. See SPEC.md §4 for the full handling taxonomy.

    One visit budget (MAX_TRIAGE_VISITS) covers every walk of the document.
    ``deadline`` (a ``time.monotonic()`` value) stops it with
    :class:`~hankpdf.exceptions.TotalTimeoutError`. Neither ends in a guess:
    triage refuses the document.
    """
    budget = _Budget(deadline)
    is_linearized = _detect_linearized(pdf_bytes)

    # Probe encryption separately — pikepdf.open raises on missing password.
    is_encrypted = False
    try:
        pdf = pikepdf.open(io.BytesIO(pdf_bytes), password=password or "")
    except pikepdf.PasswordError:
        is_encrypted = True
        # We can still count pages but not inspect objects — return minimal
        # report with require-password classification.
        return TriageReport(
            pages=0,
            input_bytes=len(pdf_bytes),
            is_encrypted=True,
            is_signed=False,
            is_certified_signature=False,
            is_linearized=is_linearized,
            is_tagged=False,
            is_pdf_a=False,
            has_embedded_files=False,
            has_javascript=False,
            has_jbig2_streams=False,
            producer_fingerprint=None,
            classification="require-password",
        )
    except pikepdf.PdfError as e:
        msg = f"unable to parse PDF: {e}"
        raise CorruptPDFError(msg) from e

    try:
        report_is_encrypted = bool(pdf.is_encrypted)
        pages = len(pdf.pages)
        is_signed, is_certified = _detect_signature(pdf, budget)
        is_tagged = _detect_tagged(pdf)
        is_pdf_a = _detect_pdf_a(pdf)
        has_javascript, has_embedded_files = _scan_active_content(pdf, budget)
        has_jbig2_streams = _detect_jbig2_streams(pdf, budget)
        producer = _get_producer(pdf)
    except RecursionError:
        # Last resort: no raw traceback leaves triage.
        msg = "the document structure is too deep to inspect; refusing"
        raise MaliciousPDFError(msg) from None
    finally:
        pdf.close()

    classification = _classify(
        is_encrypted=is_encrypted,
        is_signed=is_signed,
        is_certified=is_certified,
    )
    return TriageReport(
        pages=pages,
        input_bytes=len(pdf_bytes),
        is_encrypted=report_is_encrypted,
        is_signed=is_signed,
        is_certified_signature=is_certified,
        is_linearized=is_linearized,
        is_tagged=is_tagged,
        is_pdf_a=is_pdf_a,
        has_embedded_files=has_embedded_files,
        has_javascript=has_javascript,
        has_jbig2_streams=has_jbig2_streams,
        producer_fingerprint=producer,
        classification=classification,
    )
