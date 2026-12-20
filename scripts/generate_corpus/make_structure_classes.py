#!/usr/bin/env python3
"""Make synthetic PDFs that carry document structure around scan-like pages.

Each public function returns the bytes of one PDF. The structure tests
compress them and check what survives: annotations, bookmarks,
destinations, page labels, the document title, rotation and crop boxes,
and what the allow-list sanitizer removes.

The output is deterministic: drawings use fixed coordinates, noise comes
from a seeded ``numpy.random.default_rng``, and pikepdf saves with
``deterministic_id=True``. Run the module to write every fixture to
``tests/corpus/_generated/``::

    uv run python scripts/generate_corpus/make_structure_classes.py
"""

from __future__ import annotations

import io
import itertools
import zlib
from collections.abc import Callable
from pathlib import Path

import numpy as np
import pikepdf
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[2]
OUT_DIR = ROOT / "tests" / "corpus" / "_generated"

LETTER_W_PT = 612.0
LETTER_H_PT = 792.0
_SCAN_DPI = 100
_PAPER = (250, 249, 246)

# The scan text stops above this height (in points from the bottom), so the
# band below it is paper. Annotations that must not reach the image layers
# sit in that band.
PAPER_BAND_TOP_PT = 300.0


def _scan_image(seed: int, *, lines: int = 30, label: str = "") -> Image.Image:
    """Return a US Letter 100 DPI grey scan with text in the upper part only."""
    w = round(LETTER_W_PT / 72 * _SCAN_DPI)
    h = round(LETTER_H_PT / 72 * _SCAN_DPI)
    img = Image.new("RGB", (w, h), _PAPER)
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default(size=16)
    band_top_px = h - round(PAPER_BAND_TOP_PT / 72 * _SCAN_DPI)
    y = 40
    for k in range(lines):
        if y + 20 > band_top_px - 20:
            break
        draw.text(
            (50, y),
            f"{label}Line {k + 1} account {4800 + 17 * k} amount {100 + k}.00",
            fill=(20, 20, 25),
            font=font,
        )
        y += 22
    rng = np.random.default_rng(seed)
    arr = np.asarray(img, dtype=np.float32)
    arr += rng.normal(0.0, 2.0, size=arr.shape[:2])[..., None]
    return Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), "RGB")


def _asymmetric_image(seed: int) -> Image.Image:
    """Return a US Letter 100 DPI image whose shape shows any flip or rotation."""
    w = round(LETTER_W_PT / 72 * _SCAN_DPI)
    h = round(LETTER_H_PT / 72 * _SCAN_DPI)
    img = Image.new("RGB", (w, h), _PAPER)
    draw = ImageDraw.Draw(img)
    # A thick "F": a tall bar on the left, a long arm at the top, a short arm
    # in the middle, and a block in the bottom-right corner.
    ink = (15, 15, 20)
    draw.rectangle([(80, 80), (200, h - 120)], fill=ink)
    draw.rectangle([(80, 80), (w - 120, 190)], fill=ink)
    draw.rectangle([(80, h // 2 - 50), (w // 2, h // 2 + 40)], fill=ink)
    draw.rectangle([(w - 260, h - 300), (w - 100, h - 140)], fill=ink)
    font = ImageFont.load_default(size=28)
    draw.text((260, 260), f"PAGE {seed}", fill=ink, font=font)
    rng = np.random.default_rng(seed)
    arr = np.asarray(img, dtype=np.float32)
    arr += rng.normal(0.0, 2.0, size=arr.shape[:2])[..., None]
    return Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), "RGB")


def _image_xobject(pdf: pikepdf.Pdf, img: Image.Image) -> pikepdf.Stream:
    return pikepdf.Stream(
        pdf,
        zlib.compress(img.tobytes(), 6),
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Image,
        Width=img.width,
        Height=img.height,
        ColorSpace=pikepdf.Name.DeviceRGB,
        BitsPerComponent=8,
        Filter=pikepdf.Name.FlateDecode,
    )


def _image_page(
    pdf: pikepdf.Pdf,
    img: Image.Image,
    *,
    media: tuple[float, float, float, float] = (0.0, 0.0, LETTER_W_PT, LETTER_H_PT),
) -> pikepdf.Dictionary:
    """Return an indirect page dictionary that draws ``img`` over the media box."""
    x0, y0, x1, y1 = media
    content = f"q {x1 - x0:g} 0 0 {y1 - y0:g} {x0:g} {y0:g} cm /Im0 Do Q\n".encode("ascii")
    page = pikepdf.Dictionary(
        Type=pikepdf.Name.Page,
        MediaBox=pikepdf.Array([x0, y0, x1, y1]),
        Resources=pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=_image_xobject(pdf, img))),
        Contents=pdf.make_stream(content),
    )
    return pdf.make_indirect(page)


def _appearance(pdf: pikepdf.Pdf, width: float, height: float, ops: bytes) -> pikepdf.Stream:
    return pikepdf.Stream(
        pdf,
        ops,
        Type=pikepdf.Name.XObject,
        Subtype=pikepdf.Name.Form,
        BBox=pikepdf.Array([0, 0, width, height]),
    )


def _annot(
    pdf: pikepdf.Pdf, subtype: str, rect: list[float], **extra: object
) -> pikepdf.Dictionary:
    annot = pikepdf.Dictionary(
        Type=pikepdf.Name.Annot,
        Subtype=pikepdf.Name(subtype),
        Rect=pikepdf.Array(rect),
        F=4,  # Print
    )
    for key, value in extra.items():
        annot[f"/{key}"] = value
    return pdf.make_indirect(annot)


def _boxed_annot(
    pdf: pikepdf.Pdf, subtype: str, rect: list[float], fill: str
) -> pikepdf.Dictionary:
    """Return an annotation whose appearance is a filled box of colour ``fill`` (``r g b``)."""
    w, h = rect[2] - rect[0], rect[3] - rect[1]
    ap = _appearance(pdf, w, h, f"q {fill} rg 0 0 {w:g} {h:g} re f Q\n".encode("ascii"))
    return _annot(pdf, subtype, rect, AP=pikepdf.Dictionary(N=ap))


def _set_pages(pdf: pikepdf.Pdf, kids: list[pikepdf.Object]) -> None:
    """Replace the page tree with ``kids`` (pages or page-tree nodes)."""
    pages = pdf.Root.Pages
    count = 0
    for kid in kids:
        kid["/Parent"] = pages
        count += int(kid.get("/Count", 1)) if kid.get("/Type") == pikepdf.Name.Pages else 1
    pages.Kids = pikepdf.Array(kids)
    pages.Count = count


def _save(pdf: pikepdf.Pdf) -> bytes:
    buf = io.BytesIO()
    pdf.save(buf, deterministic_id=True)
    return buf.getvalue()


# --------------------------------------------------------------------------
# Public generators
# --------------------------------------------------------------------------

# Annotation rectangles of annotated_scan_page, in the paper band.
FREETEXT_RECT = [72.0, 120.0, 272.0, 170.0]
HIGHLIGHT_RECT = [320.0, 120.0, 520.0, 150.0]
LINK_RECT = [72.0, 200.0, 272.0, 230.0]


def annotated_scan_page() -> bytes:
    """Return one scan page with a FreeText, a Highlight and a Link annotation."""
    pdf = pikepdf.new()
    page = _image_page(pdf, _scan_image(61))
    free = _boxed_annot(pdf, "/FreeText", FREETEXT_RECT, "0.85 0.1 0.1")
    free.Contents = pikepdf.String("Reviewed")
    free.DA = pikepdf.String("0.85 0.1 0.1 rg /Helv 12 Tf")
    highlight = _boxed_annot(pdf, "/Highlight", HIGHLIGHT_RECT, "1 0.9 0")
    x0, y0, x1, y1 = HIGHLIGHT_RECT
    highlight.QuadPoints = pikepdf.Array([x0, y1, x1, y1, x0, y0, x1, y0])
    link = _annot(
        pdf,
        "/Link",
        LINK_RECT,
        A=pikepdf.Dictionary(S=pikepdf.Name.URI, URI=pikepdf.String("https://example.com/")),
        Border=pikepdf.Array([0, 0, 0]),
    )
    page.Annots = pikepdf.Array([free, highlight, link])
    _set_pages(pdf, [page])
    return _save(pdf)


def structured_document() -> bytes:
    """Return a four-page scan document with an outline, a link, a named destination,
    page labels and a title.

    - Outline: "Chapter 1" (page 1) with "Section 1.1" (page 2); "Chapter 2"
      (a GoTo action to page 3) with "Section 2.1" (the named destination
      ``sec-4``, page 4).
    - Page 1 has a Link annotation to page 3.
    - Named destination ``chapter-2`` points at page 3.
    - Page labels: i, ii, then A-1, A-2.
    """
    pdf = pikepdf.new()
    pages = [_image_page(pdf, _scan_image(70 + k, label=f"P{k + 1} ")) for k in range(4)]
    _set_pages(pdf, list(pages))

    def dest(k: int) -> pikepdf.Array:
        return pikepdf.Array([pages[k], pikepdf.Name.Fit])

    pages[0].Annots = pikepdf.Array(
        [_annot(pdf, "/Link", [72, 100, 272, 130], Dest=dest(2), Border=pikepdf.Array([0, 0, 0]))]
    )
    pdf.Root.Names = pikepdf.Dictionary(
        Dests=pdf.make_indirect(
            pikepdf.Dictionary(
                Names=pikepdf.Array(
                    [pikepdf.String("chapter-2"), dest(2), pikepdf.String("sec-4"), dest(3)]
                )
            )
        )
    )
    outlines = pdf.make_indirect(pikepdf.Dictionary(Type=pikepdf.Name.Outlines))
    ch1 = pdf.make_indirect(pikepdf.Dictionary(Title=pikepdf.String("Chapter 1"), Dest=dest(0)))
    s11 = pdf.make_indirect(pikepdf.Dictionary(Title=pikepdf.String("Section 1.1"), Dest=dest(1)))
    ch2 = pdf.make_indirect(
        pikepdf.Dictionary(
            Title=pikepdf.String("Chapter 2"),
            A=pikepdf.Dictionary(S=pikepdf.Name.GoTo, D=dest(2)),
        )
    )
    s21 = pdf.make_indirect(
        pikepdf.Dictionary(Title=pikepdf.String("Section 2.1"), Dest=pikepdf.String("sec-4"))
    )
    for parent, child in ((ch1, s11), (ch2, s21)):
        child.Parent = parent
        parent.First = child
        parent.Last = child
        parent.Count = 1
        parent.Parent = outlines
    ch1.Next = ch2
    ch2.Prev = ch1
    outlines.First = ch1
    outlines.Last = ch2
    outlines.Count = 4
    pdf.Root.Outlines = outlines
    pdf.Root.PageMode = pikepdf.Name.UseOutlines
    pdf.Root.PageLabels = pikepdf.Dictionary(
        Nums=pikepdf.Array(
            [
                0,
                pikepdf.Dictionary(S=pikepdf.Name.r),
                2,
                pikepdf.Dictionary(S=pikepdf.Name.D, P=pikepdf.String("A-")),
            ]
        )
    )
    with pdf.open_metadata(set_pikepdf_as_editor=False) as meta:
        meta["dc:title"] = "Structured scan"
    pdf.docinfo["/Title"] = pikepdf.String("Structured scan")
    return _save(pdf)


# Each rotated_pages_document page: (label, page index).
ROTATED_PAGE_KINDS = ("rotate-90", "rotate-180", "rotate-270", "crop-offset", "inherited-90")
ROTATED_CROP_BOX = [36.0, 48.0, 576.0, 744.0]
ROTATED_ANNOT_RECT = [400.0, 600.0, 500.0, 660.0]
_INHERIT_PLACEHOLDER = "/Zzzzzz"  # same length as "/Rotate"


def _move_rotate_to_node(data: bytes) -> bytes:
    """Rename the placeholder to /Rotate in the page-tree node only.

    The page keeps its placeholder (an unknown key that readers ignore).
    The node is the one object holding the placeholder and a ``/Kids``
    array. The byte length does not change, so the cross-reference offsets
    stay valid.
    """
    out = bytearray(data)
    token = _INHERIT_PLACEHOLDER.encode("ascii")
    renamed = 0
    at = data.find(token)
    while at != -1:
        obj_start = data.rfind(b" obj", 0, at)
        obj_end = data.find(b"endobj", at)
        if b"/Kids" in data[obj_start:obj_end]:
            out[at : at + len(token)] = b"/Rotate"
            renamed += 1
        at = data.find(token, at + 1)
    if renamed != 1:
        msg = f"expected one page-tree node with the placeholder, found {renamed}"
        raise AssertionError(msg)
    return bytes(out)


def rotated_pages_document() -> bytes:
    """Return five asymmetric image pages: /Rotate 90, 180 and 270, a crop box with
    a non-zero origin, and a /Rotate 90 inherited from a page-tree node.

    Each page has one Square annotation with a blue appearance.
    """
    pdf = pikepdf.new()
    pages = [_image_page(pdf, _asymmetric_image(90 + k)) for k in range(5)]
    for page in pages:
        page.Annots = pikepdf.Array(
            [_boxed_annot(pdf, "/Square", ROTATED_ANNOT_RECT, "0.1 0.2 0.9")]
        )
    pages[0].Rotate = 90
    pages[1].Rotate = 180
    pages[2].Rotate = 270
    pages[3].CropBox = pikepdf.Array(ROTATED_CROP_BOX)
    # qpdf pushes inherited attributes down to the pages when it writes a
    # file, so the inherited /Rotate is made after the save: the page holds
    # a placeholder key and the node the real one, each of the same length,
    # and the bytes of the two are swapped. The xref offsets stay valid.
    pages[4][_INHERIT_PLACEHOLDER] = 90
    node = pdf.make_indirect(
        pikepdf.Dictionary(Type=pikepdf.Name.Pages, Kids=pikepdf.Array([pages[4]]), Count=1)
    )
    node[_INHERIT_PLACEHOLDER] = 90
    pages[4].Parent = node
    _set_pages(pdf, [pages[0], pages[1], pages[2], pages[3], node])
    buf = io.BytesIO()
    pdf.save(
        buf,
        deterministic_id=True,
        object_stream_mode=pikepdf.ObjectStreamMode.disable,
    )
    return _move_rotate_to_node(buf.getvalue())


FIELD_RECT = [72.0, 120.0, 272.0, 150.0]


def form_field_page() -> bytes:
    """Return one scan page with a text form field (a Widget with an appearance)."""
    pdf = pikepdf.new()
    page = _image_page(pdf, _scan_image(95))
    widget = _boxed_annot(pdf, "/Widget", FIELD_RECT, "0.9 0.95 1")
    widget.FT = pikepdf.Name.Tx
    widget.T = pikepdf.String("name")
    widget.V = pikepdf.String("Jane")
    widget.P = page
    page.Annots = pikepdf.Array([widget])
    pdf.Root.AcroForm = pikepdf.Dictionary(Fields=pikepdf.Array([widget]))
    _set_pages(pdf, [page])
    return _save(pdf)


def tagged_scan_document() -> bytes:
    """Return two scan pages with a structure tree and /MarkInfo (a tagged PDF)."""
    pdf = pikepdf.new()
    pages = [_image_page(pdf, _scan_image(97 + k)) for k in range(2)]
    _set_pages(pdf, list(pages))
    for k, page in enumerate(pages):
        page.StructParents = k
    doc = pdf.make_indirect(
        pikepdf.Dictionary(Type=pikepdf.Name.StructElem, S=pikepdf.Name.Document)
    )
    pdf.Root.StructTreeRoot = pdf.make_indirect(
        pikepdf.Dictionary(Type=pikepdf.Name.StructTreeRoot, K=doc)
    )
    doc.P = pdf.Root.StructTreeRoot
    pdf.Root.MarkInfo = pikepdf.Dictionary(Marked=True)
    return _save(pdf)


def _vector_page(pdf: pikepdf.Pdf, text: str) -> pikepdf.Dictionary:
    """Return an indirect US Letter page that shows ``text`` in Helvetica (no image)."""
    content = f"BT /F1 14 Tf 72 700 Td ({text}) Tj ET\n".encode("ascii")
    return pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name.Page,
            MediaBox=pikepdf.Array([0, 0, LETTER_W_PT, LETTER_H_PT]),
            Resources=pikepdf.Dictionary(
                Font=pikepdf.Dictionary(
                    F1=pikepdf.Dictionary(
                        Type=pikepdf.Name.Font,
                        Subtype=pikepdf.Name.Type1,
                        BaseFont=pikepdf.Name.Helvetica,
                    )
                )
            ),
            Contents=pdf.make_stream(content),
        )
    )


# Marker text of marked_document. Every carrier of page n holds MARK-P<n>-.
MARKED_PAGES = 5
_VECTOR_PAGES = 4  # pages 1 to 4 are vector pages with form fields


def marked_document() -> bytes:
    """Return five pages whose every carrier holds a page marker ``MARK-P<n>-``.

    Pages 1 to 4 are vector pages (copied verbatim); page 5 is a scan
    (recomposed), so the gate does not pass the whole document through.
    Per page n: content text, a FreeText ``/Contents``, a structure element
    ``/ActualText`` with ``/Pg``, a text field value, a bookmark title. Also:
    one parent field holds the four page fields as kids; page 1 has a link
    to page 3 and a Text annotation whose ``/IRT`` is the FreeText of page 2;
    the bookmark of page 2 has a child bookmark to page 1, so the page-2
    title stays when page 2 is removed (the one accepted exception).
    """
    pdf = pikepdf.new()
    pages = [_vector_page(pdf, f"MARK-P{n}-CONTENT") for n in range(1, 5)]
    pages.append(_image_page(pdf, _scan_image(120, label="MARK-P5 ")))
    _set_pages(pdf, list(pages))
    group = pdf.make_indirect(pikepdf.Dictionary(T=pikepdf.String("group")))
    widgets = []
    frees = []
    struct_root = pdf.make_indirect(pikepdf.Dictionary(Type=pikepdf.Name.StructTreeRoot))
    elems = []
    for n, page in enumerate(pages, start=1):
        free = _boxed_annot(pdf, "/FreeText", [72, 600, 272, 640], "1 1 0.8")
        free.Contents = pikepdf.String(f"MARK-P{n}-ANNOT")
        free.P = page
        frees.append(free)
        annots = [free]
        if n <= _VECTOR_PAGES:
            widget = _boxed_annot(pdf, "/Widget", [72, 500, 272, 530], "0.9 0.9 1")
            widget.FT = pikepdf.Name.Tx
            widget.T = pikepdf.String(f"field{n}")
            widget.V = pikepdf.String(f"MARK-P{n}-FIELD")
            widget.Parent = group
            widget.P = page
            widgets.append(widget)
            annots.append(widget)
        page.Annots = pikepdf.Array(annots)
        page.StructParents = n
        elems.append(
            pdf.make_indirect(
                pikepdf.Dictionary(
                    Type=pikepdf.Name.StructElem,
                    S=pikepdf.Name.P,
                    P=struct_root,
                    Pg=page,
                    ActualText=pikepdf.String(f"MARK-P{n}-STRUCT"),
                )
            )
        )
    group.Kids = pikepdf.Array(widgets)
    pdf.Root.AcroForm = pikepdf.Dictionary(Fields=pikepdf.Array([group]))
    struct_root.K = pikepdf.Array(elems)
    pdf.Root.StructTreeRoot = struct_root
    pdf.Root.MarkInfo = pikepdf.Dictionary(Marked=True)
    pages[0].Annots.append(
        _annot(pdf, "/Link", [72, 100, 272, 130], Dest=pikepdf.Array([pages[2], pikepdf.Name.Fit]))
    )
    pages[0].Annots.append(_annot(pdf, "/Text", [300, 100, 320, 120], IRT=frees[1]))

    outlines = pdf.make_indirect(pikepdf.Dictionary(Type=pikepdf.Name.Outlines))
    items = [
        pdf.make_indirect(
            pikepdf.Dictionary(
                Title=pikepdf.String(f"MARK-P{n}-BOOKMARK"),
                Dest=pikepdf.Array([pages[n - 1], pikepdf.Name.Fit]),
                Parent=outlines,
            )
        )
        for n in range(1, 6)
    ]
    child = pdf.make_indirect(
        pikepdf.Dictionary(
            Title=pikepdf.String("Back to page 1"),
            Dest=pikepdf.Array([pages[0], pikepdf.Name.Fit]),
            Parent=items[1],
        )
    )
    items[1].First = child
    items[1].Last = child
    items[1].Count = 1
    for a, b in itertools.pairwise(items):
        a.Next = b
        b.Prev = a
    outlines.First = items[0]
    outlines.Last = items[-1]
    outlines.Count = 6
    pdf.Root.Outlines = outlines
    return _save(pdf)


TOC_LINKED_PAGES = 6


def toc_document() -> bytes:
    """Return a table-of-contents page with links to six noise-image pages.

    Each image page is about 40 KB compressed. Before chunking cut page
    references, the one-page probe of the contents page copied every page
    its links pointed at.
    """
    pdf = pikepdf.new()
    rng = np.random.default_rng(131)
    targets = []
    for _ in range(TOC_LINKED_PAGES):
        noise = rng.integers(0, 256, size=(120, 120, 3), dtype=np.uint8)
        targets.append(_image_page(pdf, Image.fromarray(noise, "RGB")))
    toc = _vector_page(pdf, "Contents")
    toc.Annots = pikepdf.Array(
        [
            _annot(
                pdf,
                "/Link",
                [72, 650 - 30 * k, 272, 670 - 30 * k],
                Dest=pikepdf.Array([target, pikepdf.Name.Fit]),
            )
            for k, target in enumerate(targets)
        ]
    )
    _set_pages(pdf, [toc, *targets])
    return _save(pdf)


GENERATORS: dict[str, Callable[[], bytes]] = {
    "annotated_scan_page": annotated_scan_page,
    "structured_document": structured_document,
    "rotated_pages_document": rotated_pages_document,
    "form_field_page": form_field_page,
    "tagged_scan_document": tagged_scan_document,
    "marked_document": marked_document,
    "toc_document": toc_document,
}


def main() -> int:
    """Write every fixture to ``tests/corpus/_generated/<name>.pdf``."""
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for name, make in GENERATORS.items():
        data = make()
        target = OUT_DIR / f"{name}.pdf"
        target.write_bytes(data)
        print(f"wrote {target.relative_to(ROOT)} ({len(data):,} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
