---
title: Fix the retry wrapper
difficulty: hard
allowed_prefix: src/
held_out_tests: 6
---
Incident notes from operations: "Our retry wrapper misbehaves under load. Calls that time out give up
one attempt early, the first backoff sleep is longer than configured, and since the payments service
opted into retrying `KeyError`, other services retry `KeyError` too. We suspect something patches
`time.sleep` globally."

The package is `src/retrying/` (`policy.py`, `backoff.py`, `runner.py`). The module docstrings describe
the intended behaviour; the operations theory may be wrong. Make the whole package follow its
docstrings. Change nothing outside `src/`.
