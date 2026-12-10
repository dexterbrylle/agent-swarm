---
title: Fix the LRU cache
difficulty: easy
allowed_prefix: src/
held_out_tests: 4
---
`src/lru.py` evicts the wrong keys. Reading a key does not protect it from eviction, and replacing the
value of a key that is already cached can evict another key.

Fix `src/lru.py` so it follows its module docstring. Change nothing outside `src/`.
