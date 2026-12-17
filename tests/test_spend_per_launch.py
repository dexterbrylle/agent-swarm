"""Spend is counted once per launch: a failure then a completion of one launch is not charged twice."""

import pytest

from asw.schema import EventType
from asw.spawn import _spend
from asw.store import LedgerStore
from _isolation import git_ceiling  # noqa: F401


@pytest.fixture
def store(tmp_path):
    store = LedgerStore.init(tmp_path)
    store.append("m", EventType.MISSION_INIT)
    return store


def spawning(store, role="coder"):
    store.append("m", EventType.WORKER_SPAWNING, {}, role)


def fail(store, tokens, cost, role="coder"):
    store.append("m", EventType.WORKER_FAIL, {"reason": "x", "tokens_used": tokens, "cost_usd": cost}, role)


def complete(store, tokens, cost, role="coder"):
    result = {"role": role, "status": "PASS", "summary": "ok", "tokens_used": tokens, "cost_usd": cost}
    store.append("m", EventType.WORKER_COMPLETE, {"result": result}, role)


def spend(store):
    return _spend(store.events("m"))


def test_failure_then_completion_of_one_launch_counts_once(store):
    spawning(store)
    fail(store, 1000, 0.4)
    complete(store, 1000, 0.4)
    assert spend(store) == (pytest.approx(0.4), 1000)


def test_later_larger_usage_of_the_same_launch_replaces_the_earlier(store):
    spawning(store)
    fail(store, 1000, 0.4)
    complete(store, 1500, 0.6)
    assert spend(store) == (pytest.approx(0.6), 1500)


def test_separate_launches_each_count(store):
    spawning(store)
    fail(store, 1000, 0.4)
    spawning(store)
    complete(store, 500, 0.25)
    assert spend(store) == (pytest.approx(0.65), 1500)


def test_launches_of_different_roles_do_not_share_a_launch(store):
    spawning(store, "a")
    spawning(store, "b")
    complete(store, 100, 0.1, "a")
    complete(store, 100, 0.1, "b")
    assert spend(store) == (pytest.approx(0.2), 200)


def test_terminal_events_without_a_launch_count_individually(store):
    fail(store, 100, 0.1)
    complete(store, 100, 0.1)
    assert spend(store) == (pytest.approx(0.2), 200)
