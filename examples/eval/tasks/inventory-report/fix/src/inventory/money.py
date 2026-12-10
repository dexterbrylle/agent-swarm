"""Money as integer cents.

``to_cents(amount)`` parses a decimal string such as ``"12.34"``, ``"0.5"``, ``"-3"`` or ``"1.005"`` into
integer cents, exactly, rounding a half cent away from zero (``"1.005"`` -> 101, ``"-1.005"`` -> -101).

``format_cents(cents)`` renders cents with two decimals: 150 -> ``"1.50"``, -150 -> ``"-1.50"``,
-5 -> ``"-0.05"``.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal


def to_cents(amount: str) -> int:
    return int((Decimal(amount) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def format_cents(cents: int) -> str:
    whole, part = divmod(abs(cents), 100)
    return f"{'-' if cents < 0 else ''}{whole}.{part:02d}"
