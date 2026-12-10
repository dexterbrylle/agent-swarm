"""Merging closed intervals.

``merge(intervals)`` takes ``(start, end)`` pairs in any order and returns the shortest sorted list of
disjoint ``(start, end)`` tuples that covers exactly the same points.

- Intervals that overlap or touch (``(1, 3)`` and ``(3, 5)``) merge into one.
- A pair with ``start > end`` raises ``ValueError``.
- The input is never modified; ``merge([])`` is ``[]``.
"""

from __future__ import annotations

from typing import Iterable


def merge(intervals: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    pairs = [(start, end) for start, end in intervals]
    for start, end in pairs:
        if start > end:
            raise ValueError(f"start > end in {(start, end)}")
    result: list[tuple[int, int]] = []
    for start, end in sorted(pairs):
        if result and start <= result[-1][1]:
            result[-1] = (result[-1][0], max(result[-1][1], end))
        else:
            result.append((start, end))
    return result
