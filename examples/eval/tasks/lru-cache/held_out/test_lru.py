import pytest

from lru import LRUCache


def test_get_refreshes_recency():
    cache = LRUCache(2)
    cache.put("a", 1)
    cache.put("b", 2)
    assert cache.get("a") == 1
    cache.put("c", 3)
    assert cache.get("b") is None
    assert cache.get("a") == 1 and cache.get("c") == 3


def test_replacing_a_key_never_evicts():
    cache = LRUCache(2)
    cache.put("a", 1)
    cache.put("b", 2)
    cache.put("b", 5)
    assert len(cache) == 2
    assert cache.get("a") == 1 and cache.get("b") == 5


def test_replacing_a_key_refreshes_recency():
    cache = LRUCache(2)
    cache.put("a", 1)
    cache.put("b", 2)
    cache.put("a", 3)
    cache.put("c", 4)
    assert cache.get("b", "gone") == "gone"
    assert cache.get("a") == 3 and cache.get("c") == 4


def test_capacity_and_default():
    cache = LRUCache(1)
    cache.put("a", 1)
    cache.put("b", 2)
    assert cache.get("a", "x") == "x" and len(cache) == 1
    with pytest.raises(ValueError):
        LRUCache(0)
