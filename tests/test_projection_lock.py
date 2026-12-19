"""Projection publication uses the shared, per-mission lock."""

import multiprocessing

import pytest

from asw import ownership, projections
from asw.schema import EventType
from asw.store import LedgerStore


def _publish(path, started, read):
    store = LedgerStore(path)
    original = store.events

    def events(mission_id):
        read.set()
        return original(mission_id)

    store.events = events
    started.set()
    projections.publish(store, "m")


def test_publish_serializes_and_reads_after_lock(tmp_path):
    store = LedgerStore.init(tmp_path)
    store.append("m", EventType.MISSION_INIT)
    lock = projections.ledger_path(store.squad_dir, "m") / projections.LOCK_NAME
    ctx = multiprocessing.get_context("spawn")
    started, read = ctx.Event(), ctx.Event()
    with ownership.exclusive(lock, "", wait=True):
        process = ctx.Process(target=_publish, args=(tmp_path, started, read))
        process.start()
        assert started.wait(5)
        assert not read.wait(0.3)
    process.join(10)
    assert process.exitcode == 0
    assert read.is_set()


def test_exception_releases_shared_lock(tmp_path, monkeypatch):
    store = LedgerStore.init(tmp_path)
    store.append("m", EventType.MISSION_INIT)
    lock = projections.ledger_path(store.squad_dir, "m") / projections.LOCK_NAME
    def fail(*args):
        raise RuntimeError("failed")
    monkeypatch.setattr(store, "events", fail)
    with pytest.raises(RuntimeError, match="failed"):
        projections.publish(store, "m")
    with ownership.exclusive(lock, "busy"):
        pass


def test_publisher_uses_shared_lock():
    assert not hasattr(projections, "_publishing")
