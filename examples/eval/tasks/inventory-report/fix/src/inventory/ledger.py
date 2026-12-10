"""An append-only sales ledger.

``Ledger.record(sku, qty, unit_price, kind="sale")`` appends one entry.

- ``qty`` is a count of at least 1 and is stored exactly as given; a smaller one raises ``ValueError``.
- ``unit_price`` is a decimal string (see ``money.to_cents``).
- ``kind`` is ``"sale"`` or ``"refund"``; anything else raises ``ValueError``.

``entries(sku)`` returns that SKU's entries in the order recorded, and ``skus()`` the sorted SKUs.
``total_cents(sku)`` is the sum of ``qty * to_cents(unit_price)`` over sales, minus the same sum over
refunds.
"""

from __future__ import annotations

from dataclasses import dataclass

from .money import to_cents


@dataclass(frozen=True)
class Entry:
    sku: str
    qty: int
    unit_price: str
    kind: str


class Ledger:
    def __init__(self) -> None:
        self._entries: list[Entry] = []

    def record(self, sku: str, qty: int, unit_price: str, kind: str = "sale") -> None:
        if kind not in ("sale", "refund"):
            raise ValueError(f"unknown kind: {kind}")
        if qty < 1:
            raise ValueError(f"qty must be at least 1, got {qty}")
        self._entries.append(Entry(sku, qty, unit_price, kind))

    def entries(self, sku: str) -> list[Entry]:
        return [entry for entry in self._entries if entry.sku == sku]

    def skus(self) -> list[str]:
        return sorted({entry.sku for entry in self._entries})

    def total_cents(self, sku: str) -> int:
        total = 0
        for entry in self.entries(sku):
            sign = -1 if entry.kind == "refund" else 1
            total += sign * entry.qty * to_cents(entry.unit_price)
        return total
