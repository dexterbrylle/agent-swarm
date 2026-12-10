"""A least-recently-used cache.

``LRUCache(capacity)`` holds at most ``capacity`` keys; a capacity below 1 raises ``ValueError``.

- ``get(key, default=None)`` returns the cached value (or ``default``) and marks the key as the most
  recently used.
- ``put(key, value)`` inserts or replaces a value and marks the key as the most recently used. Only
  a new key can make the cache evict, and then it evicts the least recently used key.
- ``len(cache)`` is the number of keys held.
"""

from __future__ import annotations

from collections import OrderedDict
from typing import Any, Hashable


class LRUCache:
    def __init__(self, capacity: int) -> None:
        if capacity < 1:
            raise ValueError("capacity must be at least 1")
        self.capacity = capacity
        self._data: OrderedDict[Hashable, Any] = OrderedDict()

    def get(self, key: Hashable, default: Any = None) -> Any:
        if key not in self._data:
            return default
        self._data.move_to_end(key)
        return self._data[key]

    def put(self, key: Hashable, value: Any) -> None:
        if key in self._data:
            self._data.move_to_end(key)
        elif len(self._data) >= self.capacity:
            self._data.popitem(last=False)
        self._data[key] = value

    def __len__(self) -> int:
        return len(self._data)
