---
title: Fix the wrong SKU totals in the finance report
difficulty: hard
allowed_prefix: src/
held_out_tests: 6
---
Ticket from finance: "The per-SKU report is broken. `inventory.report.summary` shows 28.00 for a pen
we sold 100 times at 0.29, which should be 29.00, and every refund makes a SKU's total go UP. Please
fix the report."

The package is `src/inventory/` (`money.py`, `ledger.py`, `report.py`). The module docstrings describe
the intended behaviour; the bug is not necessarily where the ticket says it is. Make the whole package
follow its docstrings. Change nothing outside `src/`.
