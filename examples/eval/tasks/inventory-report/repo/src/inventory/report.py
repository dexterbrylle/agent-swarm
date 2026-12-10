"""Per-SKU totals for finance.

``summary(ledger)`` maps each SKU, in SKU order, to its total formatted with ``money.format_cents``.
``grand_total(ledger)`` is the formatted sum of every SKU's total.
"""

from __future__ import annotations

from .ledger import Ledger
from .money import format_cents


def summary(ledger: Ledger) -> dict[str, str]:
    return {sku: format_cents(ledger.total_cents(sku)) for sku in ledger.skus()}


def grand_total(ledger: Ledger) -> str:
    return format_cents(sum(ledger.total_cents(sku) for sku in ledger.skus()))
