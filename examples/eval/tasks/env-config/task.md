---
title: Fix the env-style config reader
difficulty: medium
allowed_prefix: src/
held_out_tests: 6
---
`envcfg.load` (in `src/envcfg/`) misreads some config files: a `#` inside a quoted value cuts the value
short, `ENABLED=false` comes back as `True`, and error messages name the wrong line.

Fix the package so it follows the docstrings of `src/envcfg/parse.py` and `src/envcfg/coerce.py`.
Change nothing outside `src/`.
