"""Integers that come from a document.

pikepdf gives a PDF integer as ``int`` and a PDF real as ``decimal.Decimal``.
``int(Decimal)`` is quadratic in the number of digits and cannot be
interrupted: measured 2026-11-12, a real of 1,000,000 digits (a 1,686-byte
file) costs 21.5 s of CPU in one ``int()`` call. A document controls the
digits, so no code of the engine calls ``int()`` on a value from a document.
It calls :func:`bounded_int`.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Final

#: A real is read as an integer only below 10**18. A page count, a
#: rotation, a size in samples, a flag word and a page label are all far
#: below it; a larger value is not a usable integer.
MAX_DECIMAL_EXPONENT: Final = 18


def bounded_int(value: object) -> int | None:
    """Return ``value`` as an int, or None when it is not a usable integer.

    - A Python ``int`` is returned as it is (pikepdf made it from a PDF
      integer, which qpdf holds in 64 bits). A ``bool`` is not a number.
    - A finite ``Decimal`` below ``10**18`` in size is truncated toward
      zero, as ``int()`` does.
    - Every other value (a longer real, an infinity, a NaN, a name, a
      string, an array, a dictionary, None) gives None. The caller decides
      what a missing integer means.

    The test of the size reads the exponent only, so the cost does not grow
    with the number of digits.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, Decimal):
        if not value.is_finite() or value.adjusted() >= MAX_DECIMAL_EXPONENT:
            return None
        return int(value)
    return None
