"""Canonical input hashing (SPEC.md §5).

Two PDFs that differ only in ``/ID``, ``/CreationDate``, ``/ModDate``, or
XMP timestamps canonicalize to the same hash. Two PDFs with genuinely
different content hash differently.

Callers can use this value for dedup, caching, audit, or sidecar
correlation. HankPDF itself stores nothing.
"""

from __future__ import annotations

import hashlib
import io

import pikepdf

from hankpdf.engine._save import save_pdf


def canonical_input_sha256(pdf_bytes: bytes, *, password: str | None = None) -> str:
    """Return the SHA-256 hex digest of a canonicalized form of ``pdf_bytes``."""
    with pikepdf.open(io.BytesIO(pdf_bytes), password=password or "") as pdf:
        # Strip metadata that changes per save / per producer but not content.
        if "/Info" in pdf.trailer:
            info = pdf.trailer["/Info"]
            if isinstance(info, (pikepdf.Dictionary, pikepdf.Stream)):
                # This open is only for the hash, so an edit in place changes
                # no output, and the hash of every valid file stays the same.
                for key in ("/CreationDate", "/ModDate", "/Producer", "/Creator"):
                    if key in info:
                        del info[key]
            else:
                # An /Info that is not a dictionary (a number, a name, an
                # array, a string) is malformed: it reads as absent.
                del pdf.trailer["/Info"]
        if "/ID" in pdf.trailer:
            del pdf.trailer["/ID"]
        # Drop XMP metadata entirely — timestamps and producer strings live there.
        if "/Metadata" in pdf.Root:
            del pdf.Root["/Metadata"]

        # The save helper: qpdf decodes no stream of the input here.
        return hashlib.sha256(save_pdf(pdf)).hexdigest()
