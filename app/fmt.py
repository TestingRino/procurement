"""Number formatting for people."""

from __future__ import annotations

from decimal import Decimal


def qty(d: Decimal | int | float | None) -> str:
    """10.00 -> "10", 2.50 -> "2.5". Decimal.normalize() alone would print 10 as "1E+1"."""
    if d is None:
        return ""
    return format(Decimal(d).normalize(), "f")
