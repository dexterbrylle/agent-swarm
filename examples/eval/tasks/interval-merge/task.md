---
title: Fix interval merging
difficulty: medium
allowed_prefix: src/
held_out_tests: 5
---
`intervals.merge` in `src/intervals.py` returns wrong answers for some inputs: unsorted input, intervals
that only touch, and one interval inside another all go wrong, and a reversed pair is silently accepted.

Fix `src/intervals.py` so `merge` follows its module docstring. Change nothing outside `src/`.
