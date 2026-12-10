---
title: Fix the sliding-window rate limiter
difficulty: medium
allowed_prefix: pkg/
held_out_tests: 4
---
`pkg/rate_limiter.py` does not behave as its module docstring says: a burst gets one request more than
the limit, and rejected requests keep a key locked out for longer than one window.

Fix `pkg/rate_limiter.py` so it follows its docstring. Change nothing outside `pkg/`.
