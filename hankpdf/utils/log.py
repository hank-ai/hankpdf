"""Log-redaction helpers.

Every log site in HankPDF that references a filename or user-derived value
MUST route through one of these helpers. Docs: ``docs/SPEC.md`` §9.2 and
``docs/THREAT_MODEL.md`` §5.

CI lint (Phase 2 T2.x onward) bans ``logger.info(f"...{filename}...")`` and
any log call whose f-string contains ``path``, ``filename``, ``basename``,
``producer``, ``ocr_text``, or ``content``. Use these helpers instead.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

HASH_PREFIX_CHARS = 8
#: The file types that a redacted name may show after the hash: the types
#: the CLI reads and writes. Nothing else of a name is ever shown. A tail of
#: the name was shown before 2026-11-12; a file name of a medical record
#: often ends in an identifier ("..._ssn_6789.pdf"), so the tail is gone.
#: Any other "suffix" can be most of a name ("a.johnson"), so it is not shown.
SHOWN_SUFFIXES = frozenset({".pdf", ".jpg", ".jpeg", ".png", ".webp", ".json", ".partial"})


def redact_filename(name: str | Path) -> str:
    """Redact a filename for safe logging.

    Format: ``sha1(basename)[:8]…<file type>``. The hash of the full
    basename gives correlation: the same name always gives the same hash.
    No character of the name itself is shown. The file type follows the
    hash only when it is a type the CLI reads or writes; else nothing
    follows.

    >>> redact_filename("patient-records-2026.pdf")
    '647bc025….pdf'
    >>> redact_filename("/scans/doe.pdf")
    '5de30050….pdf'
    >>> redact_filename("jdoe")
    'd3551473…'
    """
    basename = Path(str(name)).name
    digest = hashlib.sha1(basename.encode("utf-8"), usedforsecurity=False).hexdigest()
    suffix = Path(basename).suffix
    shown = suffix if suffix.lower() in SHOWN_SUFFIXES else ""
    return f"{digest[:HASH_PREFIX_CHARS]}…{shown}"


def redact_text(text: str, *, limit: int = 0) -> str:
    """Return a non-PHI-bearing summary of a blob of text.

    Never returns the text itself. Returns ``"<redacted:N-chars>"``.
    """
    length = len(text)
    if limit and length > limit:
        length = limit
    return f"<redacted:{length}-chars>"
