"""Explicit collection is retry-safe within one attempt, including concurrent callers."""

import json
import stat
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from asw import cli, spawn
from asw.policy import build_worker_policy
from asw.schema import EventType
from asw.spawn import mission_state
from asw.store import LedgerStore
from _isolation import git_ceiling  # noqa: F401


@pytest.fixture
def mission(tmp_path):
    store = LedgerStore.init(tmp_path)
    store.append("m", EventType.MISSION_INIT)
    result = tmp_path / "result.json"
    result.write_text(json.dumps({"role": "coder", "status": "PASS", "summary": "done",
                                  "tokens_used": 80, "cost_usd": 0.25}))
    return store, result


def collect(store, result):
    flags = ["--result-file", str(result)] if result else ["--fail", "no output"]
    return cli.main(["collect", "--squad-dir", str(store.squad_dir), "--mission-id", "m", "coder", *flags])


@pytest.mark.parametrize("failure", [False, True])
def test_retry_skips_second_charge_and_cleanup(mission, failure, monkeypatch, capsys):
    store, result = mission
    cleanup = []
    monkeypatch.setattr(cli, "_discard_worker_terminal", lambda _, role: cleanup.append(role) or {})
    monkeypatch.setattr(cli, "host_usage", lambda *_: (80, 0.25))
    path = None if failure else result
    assert collect(store, path) == 0
    capsys.readouterr()
    store.append("m", EventType.DECISION, {"what": "review"}, "coder")
    store.append("m", EventType.CHECKLIST_RESOLVED, {"item_id": "review"}, "coder")
    store.append("m", EventType.WORKER_FAIL, {"reason": "missing"}, "other")
    before = store.events("m")
    assert collect(store, path) == 0
    assert store.events("m") == before
    assert json.loads(capsys.readouterr().out)["event"] is None
    assert cleanup == ["coder"]  # once, by the call that recorded the outcome
    worker = mission_state(before).workers["coder"]
    assert (worker["tokens_used"], worker["cost_usd"], worker["failures"]) == (80, 0.25, int(failure))


@pytest.mark.parametrize("failure", [False, True])
def test_concurrent_retry_records_once(mission, failure, monkeypatch):
    store, result = mission
    ready = Barrier(2)

    def observe(*args):
        ready.wait(timeout=10)  # both callers have seen the same initial state
        return 80, 0.25

    monkeypatch.setattr(cli, "host_usage", observe)
    with ThreadPoolExecutor(max_workers=2) as pool:
        codes = list(pool.map(lambda _: collect(store, None if failure else result), range(2)))
    assert codes == [0, 0]
    assert len(store.events("m")) == 2


@pytest.mark.parametrize("failure", [False, True])
def test_relaunch_during_load_rejects_stale_result(mission, failure, monkeypatch):
    store, result = mission
    store.append("m", EventType.WORKER_SPAWNING, {"spawn_token": "old"}, "coder")

    def replace(*args):
        store.append("m", EventType.WORKER_REAP, {}, "coder")
        store.append("m", EventType.WORKER_SPAWNING, {"spawn_token": "new"}, "coder")
        return 80, 0.25

    monkeypatch.setattr(cli, "host_usage", replace)
    assert collect(store, None if failure else result) != 0
    assert store.events("m")[-1].event_type is EventType.WORKER_SPAWNING


def test_changed_result_and_new_attempt_are_recorded(mission):
    store, result = mission
    assert collect(store, result) == 0
    result.write_text(json.dumps({**json.loads(result.read_text()), "summary": "updated"}))
    assert collect(store, result) == 0
    store.append("m", EventType.WORKER_SPAWNING, {"spawn_token": "next"}, "coder")
    assert collect(store, result) == 0
    completions = [e for e in store.events("m") if e.event_type is EventType.WORKER_COMPLETE]
    assert [e.payload["result"]["summary"] for e in completions] == ["done", "updated", "updated"]


def test_duplicate_claim_id_rejected_before_append(mission, capsys):
    store, result = mission
    claim = {"claim_id": "x", "summary": "s", "verdict": "INCONCLUSIVE"}
    result.write_text(json.dumps({**json.loads(result.read_text()),
                                  "claims": [claim, {**claim, "verdict": "NOT_VERIFIED"}]}))
    assert collect(store, result) == 2
    assert "Duplicate claim" in json.loads(capsys.readouterr().out)["message"]
    assert len(store.events("m")) == 1


def launch(store, result):
    policy = build_worker_policy("coder", "codebase_readonly", "anthropic", "sonnet")
    return spawn.spawn_worker(store, "m", policy, "private", store.squad_dir,
                              command_override=[sys.executable, "-c", f"print({result.read_text()!r})"])


def test_private_spawn_files_replace_linked_brief(mission):
    store, result = mission
    prompt = store.squad_dir / "m" / "briefs" / "coder.md"
    prompt.parent.mkdir(parents=True)
    prompt.symlink_to(result)
    original = result.read_bytes()
    record = launch(store, result)
    assert spawn.wait_worker(record).exit_code == 0
    assert result.read_bytes() == original
    assert not prompt.is_symlink() and prompt.read_text() == "private"
    output, *_ = spawn.collect_worker_result(store, "m", "coder")
    for path in (prompt, record.log_path, output):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_headless_log_creation_is_exclusive(mission, monkeypatch):
    store, result = mission
    token = uuid.uuid4()
    monkeypatch.setattr(spawn.uuid, "uuid4", lambda: token)
    log = store.squad_dir / "m" / "logs" / f"coder-{token.hex}.log"
    log.parent.mkdir(parents=True)
    log.write_text("existing")
    with pytest.raises(FileExistsError):
        spawn.wait_worker(launch(store, result))
    assert log.read_text() == "existing"
    assert store.events("m")[-1].event_type is EventType.WORKER_FAIL


@pytest.fixture
def unknown_group(mission, monkeypatch):
    store, _ = mission
    details = {"pid": 47001, "pgid": 47001, "pid_start": "recorded"}
    store.append("m", EventType.WORKER_SPAWNING, {}, "coder")
    store.append("m", EventType.WORKER_RUNNING, details, "coder")
    store.append("m", EventType.WORKER_FAIL, {"reason": "no result"}, "coder")
    monkeypatch.setattr(spawn, "is_group_alive", lambda pgid: True)
    monkeypatch.setattr(spawn, "is_pid_alive", lambda pid: True)
    monkeypatch.setattr(spawn.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(spawn, "_process_info", lambda pid: None)
    monkeypatch.setattr(spawn, "kill_process_group", lambda *args: pytest.fail("unsafe signal"))
    state = mission_state(store.events("m"))
    return store, state, cli._spawn_record("m", "coder", state.workers["coder"])


def test_unknown_identity_blocks_finish_and_signals(unknown_group):
    store, state, record = unknown_group
    gate = spawn.check_g1_liveness(state, is_alive_fn=spawn.is_pid_alive)
    assert not gate["passed"] and gate["live_pids"] == [record.pid]
    with pytest.raises(RuntimeError, match="identity"):
        spawn.reap_worker(store, "m", "coder", "cleanup")
    with pytest.raises(RuntimeError, match="identity"):
        spawn.wait_worker(record, wall_timeout_s=0)
    with pytest.raises(RuntimeError, match="identity"):
        spawn.terminate_losers([record], "other")
    assert store.events("m")[-1].event_type is EventType.WORKER_FAIL


def test_recycled_or_nonleader_group_is_never_signalled(unknown_group, monkeypatch):
    _, _, record = unknown_group
    monkeypatch.setattr(spawn, "_process_info", lambda pid: ("S", "new"))
    assert spawn.terminate_losers([record], "other") == []
    monkeypatch.setattr(spawn, "_process_info", lambda pid: ("S", "recorded"))
    monkeypatch.setattr(spawn.os, "getpgid", lambda pid: pid + 1)
    with pytest.raises(RuntimeError, match="leader"):
        spawn.owns_group(record.pid, record.pid + 1, record.pid_start)


def test_leader_exiting_during_identity_lookup(unknown_group, monkeypatch):
    _, _, record = unknown_group
    alive = iter([True, False])
    groups = iter([True, False])
    monkeypatch.setattr(spawn, "is_pid_alive", lambda pid: next(alive))
    monkeypatch.setattr(spawn, "is_group_alive", lambda pgid: next(groups))
    assert not spawn.owns_group(record.pid, record.pgid, record.pid_start)


def test_local_child_fallback_requires_matching_start(unknown_group, monkeypatch):
    _, _, record = unknown_group

    class Child:
        def poll(self):
            return None

    child = Child()
    monkeypatch.setitem(spawn._CHILDREN, record.pid, child)
    monkeypatch.setitem(spawn._CHILD_STARTS, child, record.pid_start)
    assert spawn.owns_group(record.pid, record.pgid, record.pid_start)
    with pytest.raises(RuntimeError, match="identity"):
        spawn.owns_group(record.pid, record.pgid, "older")
