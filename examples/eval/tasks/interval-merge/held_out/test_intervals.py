import pytest

from intervals import merge


def test_unsorted_input_is_sorted():
    assert merge([(5, 6), (1, 2)]) == [(1, 2), (5, 6)]
    assert merge([(4, 8), (1, 5)]) == [(1, 8)]


def test_touching_intervals_merge():
    assert merge([(1, 3), (3, 5)]) == [(1, 5)]


def test_nested_interval_keeps_the_outer_end():
    assert merge([(1, 10), (2, 3)]) == [(1, 10)]
    assert merge([(1, 10), (2, 3), (11, 12)]) == [(1, 10), (11, 12)]


def test_reversed_pair_is_rejected():
    with pytest.raises(ValueError):
        merge([(1, 2), (5, 4)])


def test_input_is_not_modified_and_empty_is_empty():
    data = [(3, 4), (1, 2)]
    assert merge(data) == [(1, 2), (3, 4)]
    assert data == [(3, 4), (1, 2)]
    assert merge([]) == []
