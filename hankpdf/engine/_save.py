"""The one way to save a document that comes from the input.

Every save of a document derived from the input goes through
:func:`save_pdf`.

The helper always passes these settings to qpdf:

- ``stream_decode_level=none``: qpdf decodes no stream for us.
- ``recompress_flate=False``: qpdf does not inflate Flate streams to
  deflate them again.
- ``fix_metadata_version=False``: pikepdf does not read and parse the XMP
  packet to update its ``pdf:PDFVersion``. That update read the whole
  packet (``Root.Metadata.read_bytes()``, then lxml, about 3 to 4 times the
  decoded size) in the parent, which has no memory cap. It also rewrote
  every packet through lxml and replaced a packet that does not parse with
  an empty one. The XMP packet now stays as the input has it, and its
  ``pdf:PDFVersion`` can differ from the version of the output file.
- ``deterministic_id=True`` and ``linearize=False``.

The catalog ``/Metadata``. qpdf writes the catalog XMP stream (a stream
with ``/Type /Metadata`` and ``/Subtype /XML``) decoded, at its decode level
"all", whatever ``stream_decode_level`` says (measured 2026-11-12, libqpdf
12.3.2: Flate, Flate over Flate, LZW, ASCIIHex, RunLength and DCT were
decoded, and pikepdf's JBIG2 decoder ran the ``jbig2dec`` program). So the
save prepares that stream first (:func:`_prepare_catalog_metadata`). An
unfiltered packet stays as it is. A packet with one or more ``/FlateDecode``
layers and no ``/DecodeParms`` is inflated here, with a bound that is
enforced while it inflates (:data:`METADATA_MAX_INFLATED`), and written back
unfiltered: these are the bytes that qpdf writes. Every other packet (another
filter, ``/DecodeParms``, a corrupt stream, a packet above the bound) is
removed from the catalog and counted in :attr:`SaveStats.metadata_removed`.
The callers record that count as the strip code ``metadata-unreadable``.

``compress_streams``. With ``compress_streams=True`` qpdf compresses the
unfiltered streams and its own object streams, and it also decodes and
deflates again every stream whose whole filter chain it can decode at its
"generalized" level, even at ``stream_decode_level=none``. That decode is
an unbounded streaming decode in the parent. So the save turns
``compress_streams`` on only when every stream that it can reach is in a
set that qpdf provably does not decode (:func:`compress_safe`). Any other
stream counts in :attr:`SaveStats.qpdf_decodable_chains`; qpdf then
compresses nothing in this save (warning ``object-streams-uncompressed-N``).
With ``compress_streams=False`` qpdf decodes no stream (it only drops
``/Crypt`` from a chain, see below).

The set is based on measurements with libqpdf.
Measured 2026-11-12 with libqpdf 12.3.2 (pikepdf 10.5.1): one stream with
valid data for each filter, written with ``stream_decode_level=none``,
``recompress_flate=False`` and ``compress_streams=True``; each Flate layer
uses stored blocks, so a stream that qpdf decodes and deflates again comes
out different. "kept": the raw bytes and ``/Filter`` stay. "compressed":
qpdf deflated the raw bytes, with no decode. "decoded": qpdf decoded the
stream and wrote it again. G is a generalized filter (``/ASCIIHexDecode``
``/AHx``, ``/ASCII85Decode`` ``/A85``, ``/LZWDecode`` ``/LZW``,
``/FlateDecode`` ``/Fl``); N is a filter that qpdf does not decode at this
level (``/RunLengthDecode`` ``/RL``, ``/CCITTFaxDecode`` ``/CCF``,
``/JBIG2Decode``, ``/DCTDecode`` ``/DCT``, ``/JPXDecode``).

====================================================  ===========  ======
``/Filter``                                           outcome      safe
====================================================  ===========  ======
absent, ``null`` or ``[]``                            compressed   yes
the name ``/FlateDecode`` or ``/Fl`` (any parms)      kept         yes
a name or an array made only of N names               kept         yes
an array of G and N names with at least one N         kept         yes
the name of an ASCII or LZW filter                    decoded      no
an array made only of G names (``[/FlateDecode]``     decoded      no
too, at every length tested: 1 to 12)
``/Crypt`` alone (any parms), or only ``/Crypt``s      compressed   no
an array with ``/Crypt`` and G names only             decoded      no
an array with ``/Crypt`` and an N name, no parms      qpdf error   no
an unknown name (``/FooDecode``), alone or in an      kept         no
array
a ``/Filter`` that is not a name or an array          kept         no
(a number, a string, a dictionary, a boolean)
an array with an element that is not a name           kept         no
an array longer than :data:`PROVEN_MAX_CHAIN`         not tested   no
====================================================  ===========  ======

The experiment covered each of the 17 names (10 full, 7 abbreviations) as
a name and as a one-element array, every ordered pair of them (289),
every chain of three of the 16 names other than ``/Crypt`` (4,096), 400
random chains of 4 to 12 names, ``/Crypt`` with and without
``/DecodeParms << /Name /Identity >>`` and ``/Name /StdCF``, and the forms
above. "safe" is yes only where the outcome was "kept" or "compressed" in
every case of its row and the row is a closed set of names. The unknown
names and the malformed forms were kept in the experiment, but they are
not a closed set, so they count as not proven.

``/Crypt``. In a document that the output does not encrypt, qpdf drops
each ``/Crypt`` from a filter chain on write (the data stays as it is).
When the chain is an array and ``/DecodeParms`` is absent, qpdf 12.3.2
raises ("operation for array attempted on object of type null") and the
save fails. The helper gives such a stream a ``/DecodeParms`` array of
nulls of the same length first (:func:`_repair_crypt_parms`). A null
parameter of a ``/Crypt`` filter means ``/Identity``, the meaning of the
absent key, so nothing else changes.
"""

from __future__ import annotations

import io
import time
import zlib
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Final, Literal

import pikepdf

from hankpdf.exceptions import CorruptPDFError

ObjGen = tuple[int, int]
#: A zlib level as pikepdf takes it (-1 is the zlib default).
FlateLevel = Literal[-1, 0, 1, 2, 3, 4, 5, 6, 7, 8, 9]

# The structural save. Measured 2026-11-11 on the public corpus, qpdf's own
# recompress_flate gives the same bytes as the pass below on six files, but
# grows the native USGS file by 10 KB over a save without it: it removes the
# PNG or TIFF predictor of a Flate stream and the stream can grow (a
# 1,011-byte predictor image became 286,704 bytes). So the save does not
# use it. The pass below re-deflates a Flate stream that has no
# /DecodeParms at the highest zlib level and keeps the result only when it
# is smaller. DCT, JPX, JBIG2 and CCITT streams, streams with /DecodeParms
# and streams with more than one filter are never touched.
FLATE_LEVEL: Final[FlateLevel] = 9
# The bounds of the pass, which runs in the parent. On the public corpus
# the plain Flate streams of a file inflate to at most 0.62 x the input size
# in total, and the largest one to 861 KB (2026-11-11). The budget is
# 4 x the input size plus 16 MiB, the per-stream bound 32 MiB. A stream
# above a bound, or every stream after the budget or the deadline runs out,
# stays as it is and is counted (warning flate-recompress-skipped-N).
RECOMPRESS_MAX_STREAM_INFLATED: Final = 32 * 1024 * 1024
RECOMPRESS_BUDGET_FACTOR: Final = 4
RECOMPRESS_BUDGET_BASE: Final = 16 * 1024 * 1024
#: The largest catalog XMP packet that the save inflates. The packets of
#: the seven public corpus files are unfiltered and 1,472 to 5,217 bytes
#: (2026-11-12); a packet with a thumbnail and an edit history stays under
#: 1 MiB. The inflate holds up to about twice the bound at its peak.
METADATA_MAX_INFLATED: Final = 16 * 1024 * 1024
#: Flate layers of a catalog XMP packet that the save inflates. A real
#: packet has none or one.
METADATA_MAX_LAYERS: Final = 4

_FLATE_NAMES: Final = frozenset({"/FlateDecode", "/Fl"})


@dataclass
class SaveStats:
    """What one save did."""

    flate_bytes_saved: int = 0
    # Plain Flate streams left as they are: above the per-stream bound,
    # corrupt, or reached after the total budget or the deadline ran out.
    flate_streams_skipped: int = 0
    # Reachable streams that are not in the proven set of compress_safe()
    # (module docstring). When there is one, qpdf compresses nothing in this
    # save, so its object streams stay uncompressed (warning
    # object-streams-uncompressed-N).
    qpdf_decodable_chains: int = 0
    # The catalog /Metadata was removed: 1 or 0 (strip code metadata-unreadable).
    metadata_removed: int = 0


def _stream_kind(obj: pikepdf.Stream) -> str | None:
    """Return "flate" (one /FlateDecode, no /DecodeParms), "raw" (no filter), or None.

    None for every other stream: other filters, chains, /DecodeParms, and
    XMP metadata (left uncompressed, as qpdf leaves it).
    """
    if obj.get("/DecodeParms") is not None or obj.get("/Type") == pikepdf.Name.Metadata:
        return None
    filt = obj.get("/Filter")
    if filt is None:
        return "raw"
    if isinstance(filt, pikepdf.Array):
        if len(filt) != 1:
            return None
        filt = filt[0]
    return "flate" if filt == pikepdf.Name.FlateDecode else None


def _inflate_bounded(raw: bytes, bound: int) -> bytes | None:
    """Inflate ``raw``, stopping at ``bound`` bytes. None when larger, cut or corrupt."""
    inflater = zlib.decompressobj()
    try:
        data = inflater.decompress(raw, bound + 1)
    except zlib.error:
        return None
    if len(data) > bound or not inflater.eof:
        return None
    return data


_CONTAINERS: Final = (pikepdf.Array, pikepdf.Dictionary, pikepdf.Stream)


def reachable_streams(pdf: pikepdf.Pdf) -> Iterator[pikepdf.Stream]:
    """Yield each stream reachable from the trailer once (iterative, cycle-safe)."""
    seen: set[ObjGen] = set()
    stack: list[pikepdf.Object] = [pdf.trailer]
    while stack:
        obj = stack.pop()
        og = obj.objgen if hasattr(obj, "objgen") else (0, 0)
        if og != (0, 0):
            if og in seen:
                continue
            seen.add(og)
        if isinstance(obj, pikepdf.Array):
            items = [obj[k] for k in range(len(obj))]
        elif isinstance(obj, (pikepdf.Dictionary, pikepdf.Stream)):
            if isinstance(obj, pikepdf.Stream):
                yield obj
            # Sorted: keys() is a set, and the order reaches the output
            # when the re-deflate budget runs out (PYTHONHASHSEED).
            items = [obj[key] for key in sorted(obj.keys())]
        else:
            continue
        stack.extend(v for v in items if isinstance(v, _CONTAINERS))


def recompress_flate_streams(
    pdf: pikepdf.Pdf,
    *,
    budget_bytes: int,
    deadline: float | None = None,
    stats: SaveStats | None = None,
) -> SaveStats:
    """Re-deflate the reachable plain Flate streams of ``pdf``, and deflate the
    unfiltered ones, when that makes them smaller.

    qpdf saves with no stream decoding, so this pass is the only code that
    inflates a stream at save time (the catalog XMP aside, see the module
    docstring). An unfiltered stream is compressed from its raw bytes (no
    inflate); its size counts against the budget too. One stream is in
    memory at a time. Each inflate stops at
    :data:`RECOMPRESS_MAX_STREAM_INFLATED` and at what is left of
    ``budget_bytes``; ``deadline`` is a ``time.monotonic()`` value. A stream
    that a bound stops, and every stream after the budget or the deadline
    runs out, stays as it is and is counted in ``flate_streams_skipped``. A
    stream is replaced only by a smaller one, so no stream grows.
    """
    out = stats if stats is not None else SaveStats()
    remaining = budget_bytes
    for obj in reachable_streams(pdf):
        kind = _stream_kind(obj)
        if kind is None:
            continue
        raw = obj.read_raw_bytes()
        if not raw:
            continue  # nothing to compress
        if remaining <= 0 or (deadline is not None and time.monotonic() > deadline):
            out.flate_streams_skipped += 1
            continue
        if kind == "raw":
            data: bytes | None = raw if len(raw) <= remaining else None
        else:
            data = _inflate_bounded(raw, min(RECOMPRESS_MAX_STREAM_INFLATED, remaining))
        if data is None:
            out.flate_streams_skipped += 1
            continue
        remaining -= len(data)
        packed = zlib.compress(data, FLATE_LEVEL)
        del data
        if len(packed) < len(raw):
            obj.write(packed, filter=pikepdf.Name.FlateDecode)
            out.flate_bytes_saved += len(raw) - len(packed)
    return out


def recompress_budget(input_size: int) -> int:
    """Return the total inflate budget of the structural save for an input of this size."""
    return RECOMPRESS_BUDGET_FACTOR * input_size + RECOMPRESS_BUDGET_BASE


#: The longest filter chain in the proven set (the experiment tested 1 to 12).
PROVEN_MAX_CHAIN: Final = 12
# The filters that qpdf decodes at its generalized level, and the filters
# that it does not decode at that level (full names and abbreviations).
_GENERALIZED: Final = frozenset(
    {
        "/ASCIIHexDecode",
        "/AHx",
        "/ASCII85Decode",
        "/A85",
        "/LZWDecode",
        "/LZW",
        "/FlateDecode",
        "/Fl",
    }
)
_NOT_DECODED: Final = frozenset(
    {
        "/RunLengthDecode",
        "/RL",
        "/CCITTFaxDecode",
        "/CCF",
        "/JBIG2Decode",
        "/DCTDecode",
        "/DCT",
        "/JPXDecode",
    }
)
_CRYPT: Final = pikepdf.Name("/Crypt")


def _chain_names(filt: pikepdf.Array) -> list[str] | None:
    """Return the names of a filter array of at most :data:`PROVEN_MAX_CHAIN`, else None."""
    if len(filt) > PROVEN_MAX_CHAIN:
        return None
    names: list[str] = []
    for k in range(len(filt)):
        item = filt[k]
        if not isinstance(item, pikepdf.Name):
            return None
        names.append(str(item))
    return names


def compress_safe(obj: pikepdf.Stream) -> bool:
    """Return True when qpdf provably does not decode ``obj`` with ``compress_streams=True``.

    The proven set is the table of the module docstring. Every other stream
    counts as one that qpdf may decode.
    """
    filt = obj.get("/Filter")
    if filt is None:
        return True
    if isinstance(filt, pikepdf.Name):
        name = str(filt)
        return name in _FLATE_NAMES or name in _NOT_DECODED
    names = _chain_names(filt) if isinstance(filt, pikepdf.Array) else None
    if names is None:
        return False
    if not names:
        return True
    # /Crypt and names that are not a closed set are not proven.
    known = all(n in _GENERALIZED or n in _NOT_DECODED for n in names)
    return known and any(n in _NOT_DECODED for n in names)


def _repair_crypt_parms(obj: pikepdf.Stream) -> None:
    """Give a ``/Crypt`` chain with no ``/DecodeParms`` an array of nulls (module docstring)."""
    filt = obj.get("/Filter")
    if not isinstance(filt, pikepdf.Array) or obj.get("/DecodeParms") is not None:
        return
    if _CRYPT in filt:
        obj["/DecodeParms"] = pikepdf.Array([None] * len(filt))


def qpdf_decodable_chains(pdf: pikepdf.Pdf) -> int:
    """Return the number of reachable streams that are not in the proven set.

    A save may use ``compress_streams=True`` only when this is 0.
    """
    return sum(1 for obj in reachable_streams(pdf) if not compress_safe(obj))


def _is_catalog_xmp(obj: pikepdf.Stream) -> bool:
    """Return True when qpdf can treat ``obj`` as the catalog XMP stream.

    qpdf asks for ``/Type /Metadata`` and ``/Subtype /XML`` (measured); this
    test takes either one, so a later qpdf that asks for less is covered.
    """
    return obj.get("/Type") == pikepdf.Name.Metadata or obj.get("/Subtype") == pikepdf.Name.XML


def _flate_layers(obj: pikepdf.Stream) -> int | None:
    """Return the number of Flate layers of ``obj``, 0 for none, None for anything else."""
    if obj.get("/DecodeParms") is not None:
        return None
    filt = obj.get("/Filter")
    if filt is None:
        return 0
    if isinstance(filt, pikepdf.Name):
        return 1 if str(filt) in _FLATE_NAMES else None
    if not isinstance(filt, pikepdf.Array) or len(filt) > METADATA_MAX_LAYERS:
        return None
    for k in range(len(filt)):
        item = filt[k]
        if not isinstance(item, pikepdf.Name) or str(item) not in _FLATE_NAMES:
            return None
    return len(filt)


def _prepare_catalog_metadata(pdf: pikepdf.Pdf, stats: SaveStats) -> None:
    """Make the catalog XMP stream one that qpdf writes without a decode (module docstring)."""
    root = pdf.trailer.get("/Root")
    if not isinstance(root, pikepdf.Dictionary):
        return
    meta = root.get("/Metadata")
    if not isinstance(meta, pikepdf.Stream) or not _is_catalog_xmp(meta):
        return
    layers = _flate_layers(meta)
    if layers == 0:
        return
    data: bytes | None = None
    if layers is not None:
        data = meta.read_raw_bytes()
        for _ in range(layers):
            data = _inflate_bounded(data, METADATA_MAX_INFLATED)
            if data is None:
                break
    if data is None:
        del root["/Metadata"]
        stats.metadata_removed += 1
        return
    meta.write(data)


def save_pdf(
    pdf: pikepdf.Pdf,
    *,
    object_streams: bool = False,
    preserve_image_bytes: bool = False,
    flate_level: FlateLevel | None = None,
    recompress_budget_bytes: int | None = None,
    deadline: float | None = None,
    stats: SaveStats | None = None,
) -> bytes:
    """Save ``pdf`` with the fixed settings of the module docstring and return the bytes.

    ``object_streams`` True makes qpdf generate object streams; False keeps
    the object streams of the document as they are. ``flate_level`` sets
    the zlib level of the streams that qpdf compresses during this save
    (None keeps the pikepdf default). ``recompress_budget_bytes`` runs the
    bounded re-deflate pass first (:func:`recompress_flate_streams`), with
    ``deadline``; None skips it. ``stats`` receives what the save did. The
    save changes ``pdf`` (the catalog XMP stream, the re-deflated streams).
    """
    out = stats if stats is not None else SaveStats()
    if recompress_budget_bytes is not None:
        recompress_flate_streams(
            pdf, budget_bytes=recompress_budget_bytes, deadline=deadline, stats=out
        )
    _prepare_catalog_metadata(pdf, out)
    # compress_streams only when qpdf provably decodes no reachable stream
    # (the table of the module docstring).
    chains = 0
    raw_image = False
    for obj in reachable_streams(pdf):
        # Worker edits identify source streams by their exact raw bytes.
        if preserve_image_bytes and obj.get("/Subtype") == "/Image" and not obj.get("/Filter"):
            raw_image = True
        _repair_crypt_parms(obj)
        if not compress_safe(obj):
            chains += 1
    out.qpdf_decodable_chains = chains
    pages = len(pdf.pages)
    buf = io.BytesIO()
    if flate_level is not None:
        pikepdf.settings.set_flate_compression_level(flate_level)
    try:
        pdf.save(
            buf,
            linearize=False,
            deterministic_id=True,
            object_stream_mode=(
                pikepdf.ObjectStreamMode.generate
                if object_streams
                else pikepdf.ObjectStreamMode.preserve
            ),
            stream_decode_level=pikepdf.StreamDecodeLevel.none,
            compress_streams=chains == 0 and not raw_image,
            recompress_flate=False,
            fix_metadata_version=False,
        )
    finally:
        if flate_level is not None:
            pikepdf.settings.set_flate_compression_level(-1)
    data = buf.getvalue()
    _check_saved(data, pages)
    return data


def _check_saved(data: bytes, pages: int) -> None:
    """Refuse saved bytes that do not open again, or that hold another page count.

    qpdf can open a damaged input by repair and then write a file that no
    reader opens. Measured 2026-11-12: an input whose trailer holds an
    integer past 64 bits (``/Info 99999999999999999999``) opens with a
    trailer of ``/Root`` only, and the save writes a cross-reference stream
    without ``/Size``; ``compress()`` returned those bytes with status ok.
    So every save is opened once more here, WITHOUT qpdf's repair: bytes
    that open only after a repair (a cut file, a bad cross-reference
    table) are refused too, because other readers do not repair as qpdf
    does. The open reads the cross-reference data that this module wrote;
    it decodes no stream of the document.

    The error holds no text of the qpdf message (it can hold an object
    number or a name of the document), only the kind of fault.
    """
    try:
        with pikepdf.open(io.BytesIO(data), attempt_recovery=False) as saved:
            count = len(saved.pages)
    except pikepdf.PdfError as exc:
        msg = (
            "the document cannot be saved in a form that opens again "
            f"({type(exc).__name__}): the input is damaged in a way that qpdf repairs only in part"
        )
        raise CorruptPDFError(msg) from None
    if count != pages:
        msg = f"the saved document has {count} pages; the document in memory has {pages}"
        raise CorruptPDFError(msg)
