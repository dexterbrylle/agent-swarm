"""Cleaning up Herdr terminals: repeatable, limited to the launches it is about, and separate from the outcome."""

from __future__ import annotations

import json
import threading

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, herdr, spawn
from asw.policy import build_worker_policy
from asw.schema import EventType
from asw.spawn import mission_state, reap_worker, spawn_worker, terminate_losers, wait_worker
from asw.store import LedgerStore
from test_spawn_and_invariants import FakeHerdr

CHANGES = {"run", "kill", "rm"}


@pytest.fixture
def hc(monkeypatch):
    fake = FakeHerdr()
    monkeypatch.setattr(herdr, "_RUNNER", fake)
    monkeypatch.setattr(herdr, "is_herdr_core_available", lambda env=None: True)
    return fake


@pytest.fixture
def store(tmp_path):
    store = LedgerStore.init(tmp_path / "squad")
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    return store


def launch(store, tmp_path, role="coder"):
    config = {"roles": {"worker": {"provider_family": "openai", "model": "m"}},
              "domains": {"code": {"read_only": True, "capabilities": ["read"]}}}
    policy = build_worker_policy(role, "code", "openai", "m", config=config, role_profile="worker",
                                 worktree_path=tmp_path)
    return spawn_worker(store, "m1", policy, "brief", tmp_path, command_override=["true"], dispatch_mode="herdr-core")


def asw(store, capsys, *argv):
    code = cli.main([argv[0], "--squad-dir", str(store.squad_dir), "--mission-id", "m1", *argv[1:]])
    return code, json.loads(capsys.readouterr().out)


def result(tmp_path, role="coder"):
    path = tmp_path / f"{role}.json"
    path.write_text(json.dumps({"role": role, "status": "PASS", "summary": "s"}))
    return str(path)


def worker(store, role="coder"):
    return mission_state(store.events("m1")).workers[role]


def kinds(store, kind):
    return sum(e.event_type is kind for e in store.events("m1"))


def stranger(hc, address, **labels):
    """A terminal that now answers to an address one of our launches once had."""
    hc.terminals[address] = {"address": address, "labels": {"asw.mission": "m1", "asw.role": "coder", **labels},
                             "state": "live", "pid": None, "status": None, "name": "x", "rm": True}


def test_reaping_again_changes_nothing_and_asks_once(store, tmp_path, hc):
    launch(store, tmp_path)
    for attempt in range(3):
        hc.calls.clear()
        reap_worker(store, "m1", "coder", "r")
        assert hc.verbs() == (["ls", "get", "get", "kill"] if attempt == 0 else ["ls"])
    assert kinds(store, EventType.WORKER_REAP) == 1 and hc.terminals == {}


def test_concurrent_reaps_all_succeed_with_one_event(store, tmp_path, hc):
    launch(store, tmp_path)
    launch(store, tmp_path, "other")
    barrier, errors = threading.Barrier(6), []
    real = herdr.list_mission_terminals

    def listed(*args, **kwargs):
        rows = real(*args, **kwargs)
        barrier.wait()  # everyone has seen the terminal before anyone ends it
        return rows

    def reap():
        try:
            reap_worker(store, "m1", "coder", "r")
        except Exception as exc:
            errors.append(exc)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(herdr, "list_mission_terminals", listed)
        threads = [threading.Thread(target=reap) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert errors == [] and kinds(store, EventType.WORKER_REAP) == 1
    assert [t["labels"]["asw.role"] for t in hc.terminals.values()] == ["other"]


def test_a_cleanup_that_failed_after_collection_is_finished_by_collecting_again(store, tmp_path, hc, capsys):
    launch(store, tmp_path)
    hc.errors = {"kill": (1, "internal")}
    code, out = asw(store, capsys, "collect", "coder", "--result-file", result(tmp_path))
    assert code != 0 and out["ok"] is False and out["state"] == "COMPLETED" and out["herdr_cleanup"]["error"]
    hc.errors = {}
    code, out = asw(store, capsys, "collect", "coder")
    assert code == 0 and out["state"] == "COMPLETED" and out["herdr_cleanup"]["removed"] and hc.terminals == {}
    hc.calls.clear()
    code, out = asw(store, capsys, "collect", "coder")
    assert code == 0 and out["herdr_cleanup"]["skipped"] == "already removed" and hc.verbs() == ["get"]
    assert kinds(store, EventType.WORKER_COMPLETE) == 1


def test_a_finished_program_whose_terminal_stays_is_still_collected(store, tmp_path, hc, capsys):
    launch(store, tmp_path)
    hc.screens = [json.dumps({"role": "coder", "status": "PASS", "summary": "done"})]
    hc.waits = [{"reason": "exit", "exit_code": 0}]
    hc.errors = {"kill": (1, "internal")}
    code, out = asw(store, capsys, "collect", "coder")
    assert code == 0 and out["state"] == "COMPLETED" and out["herdr_cleanup"]["error"]


def test_reaping_a_completed_worker_cleans_up_and_keeps_it_completed(store, tmp_path, hc, capsys):
    launch(store, tmp_path)
    hc.errors = {"kill": (1, "internal")}
    asw(store, capsys, "collect", "coder", "--result-file", result(tmp_path))
    hc.errors = {}
    for _ in range(2):
        assert asw(store, capsys, "reap", "--role", "coder")[0] == 0
        assert hc.terminals == {} and worker(store)["state"] == "COMPLETED"
        assert kinds(store, EventType.WORKER_REAP) == 1


@pytest.mark.parametrize("labels", [{"asw.token": "another-launch"}, {}, {"asw.token": None}])
@pytest.mark.parametrize("action", ["collect", "reap", "wait", "losers", "abort"])
def test_a_terminal_that_took_over_the_address_is_never_touched(store, tmp_path, hc, capsys, labels, action):
    record = launch(store, tmp_path)
    hc.exit_all()
    stranger(hc, record.terminal_id, **labels)
    hc.calls.clear()
    if action == "collect":
        code, out = asw(store, capsys, "collect", "coder", "--result-file", result(tmp_path))
        assert code == 0 and "launch" in out["herdr_cleanup"]["skipped"]
    elif action == "reap":
        reap_worker(store, "m1", "coder", "r")
    elif action == "abort":
        assert asw(store, capsys, "reap", "--abort")[0] == 0
    elif action == "wait":
        assert wait_worker(record, wall_timeout_s=0).timed_out
    else:
        assert terminate_losers([record], "winner") == []
    assert list(hc.terminals) == [record.terminal_id] and not CHANGES & set(hc.verbs())


def test_a_relaunch_during_a_reap_survives_it(store, tmp_path, hc, monkeypatch):
    first = launch(store, tmp_path)
    real, second = herdr.list_mission_terminals, []

    def listed(*args, **kwargs):
        if not second:
            store.append("m1", EventType.WORKER_FAIL, {"reason": "gone"}, "coder")
            second.append(launch(store, tmp_path))
        return real(*args, **kwargs)

    monkeypatch.setattr(herdr, "list_mission_terminals", listed)
    with pytest.raises(RuntimeError, match="respawned"):
        reap_worker(store, "m1", "coder", "r")
    assert list(hc.terminals) == [second[0].terminal_id] != [first.terminal_id]
    assert worker(store)["state"] == "RUNNING"


def test_a_relaunch_survives_a_late_retry_of_the_first_collection(store, tmp_path, hc, capsys):
    launch(store, tmp_path)
    hc.errors = {"kill": (1, "internal")}
    asw(store, capsys, "collect", "coder", "--result-file", result(tmp_path))
    old = mission_state(store.events("m1"))
    hc.errors = {}
    second = launch(store, tmp_path)
    assert cli._discard_worker_terminal(old, "coder")["herdr_cleanup"]["removed"]  # what a slow retry would do
    assert list(hc.terminals) == [second.terminal_id]


def test_an_interrupted_reap_is_completed_by_the_next_one(store, tmp_path, hc, monkeypatch):
    """Interrupted after the terminal is gone, before the event: the retry finds nothing to end and records it."""
    launch(store, tmp_path)
    real = spawn._kill_terminals_by_token

    def interrupted(*args):
        real(*args)
        raise KeyboardInterrupt

    monkeypatch.setattr(spawn, "_kill_terminals_by_token", interrupted)
    with pytest.raises(KeyboardInterrupt):
        reap_worker(store, "m1", "coder", "r")
    assert hc.terminals == {} and worker(store)["state"] == "RUNNING"
    monkeypatch.undo()
    monkeypatch.setattr(herdr, "_RUNNER", hc)
    reap_worker(store, "m1", "coder", "r")
    assert worker(store)["state"] == "REAPED"


def test_one_failure_does_not_stop_the_rest_and_abort_can_be_repeated(store, tmp_path, hc, capsys):
    records = {role: launch(store, tmp_path, role) for role in ("a", "b", "c")}
    cli._write_current(store.squad_dir, "m1")

    def stubborn(command, **kwargs):
        if command[1:3] == ["kill", records["a"].terminal_id]:
            return FakeHerdr.fail(1, "internal")
        return hc(command, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(herdr, "_RUNNER", stubborn)
        code, out = asw(store, capsys, "reap", "--abort")
    assert code == 2 and "run reap --abort again" in out["message"]
    assert list(hc.terminals) == [records["a"].terminal_id]
    assert (store.squad_dir / "current").exists() and worker(store, "a")["state"] == "RUNNING"
    code, out = asw(store, capsys, "reap", "--abort")
    assert code == 0 and out["reaped"] == ["a"] and hc.terminals == {}


def test_abort_also_removes_a_terminal_left_by_a_worker_that_had_ended(store, tmp_path, hc, capsys):
    launch(store, tmp_path)
    hc.errors = {"kill": (1, "internal")}
    asw(store, capsys, "collect", "coder", "--result-file", result(tmp_path))
    hc.errors = {}
    assert asw(store, capsys, "reap", "--abort")[0] == 0
    assert hc.terminals == {} and worker(store)["state"] == "COMPLETED"


def test_no_herdr_call_is_made_while_the_ledger_is_locked(store, tmp_path, hc, monkeypatch, capsys):
    def unlocked(command, **kwargs):
        with store.transaction():  # would wait for the lock and fail if a caller held it
            pass
        return hc(command, **kwargs)

    monkeypatch.setattr(herdr, "_RUNNER", unlocked)
    for end in (["collect", "coder", "--result-file", result(tmp_path)], ["reap", "--role", "coder"],
                ["reap", "--abort"]):
        launch(store, tmp_path)
        assert asw(store, capsys, *end)[0] == 0
        assert hc.terminals == {}
