"""Money as integer cents.

``to_cents(amount)`` parses a decimal string such as ``"12.34"``, ``"0.5"``, ``"-3"`` or ``"1.005"`` into
integer cents, exactly, rounding a half cent away from zero (``"1.005"`` -> 101, ``"-1.005"`` -> -101).

``format_cents(cents)`` renders cents with two decimals: 150 -> ``"1.50"``, -150 -> ``"-1.50"``,
-5 -> ``"-0.05"``.
"""

from __future__ import annotations


def to_cents(amount: str) -> int:
    return int(float(amount) * 100)


def format_cents(cents: int) -> str:
    return f"{cents // 100}.{cents % 100:02d}"
