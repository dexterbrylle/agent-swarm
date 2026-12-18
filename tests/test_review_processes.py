"""Regression tests for the process-ownership, terminal-identity and reap fixes.

Every process is real, short-lived and killed in teardown. No real herdr is called.
"""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, herdr, spawn
from asw.policy import build_worker_policy, load_config
from asw.schema import EventType
from asw.spawn import is_group_alive, mission_state, spawn_worker
from asw.store import LedgerStore
from test_spawn_and_invariants import FakeHerdr

REPO = Path(__file__).resolve().parents[1]
CONFIG = load_config(REPO / "agentswarm.toml")
SLEEP = "import time; time.sleep(30)"
PROCS: list[subprocess.Popen] = []
GROUPS: list[int] = []


def python(script: str) -> list[str]:
    return [sys.executable, "-c", script]


@pytest.fixture(autouse=True)
def no_real_herdr(monkeypatch):
    monkeypatch.setattr(herdr, "_RUNNER", lambda *a, **k: pytest.fail("real herdr-core called"))
    monkeypatch.delenv("HC_TERMINAL_ID", raising=False)


@pytest.fixture(autouse=True)
def cleanup_processes():
    spawn._CHILDREN.clear()
    yield
    for proc in list(PROCS):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            pass
    for pgid in list(GROUPS):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    for pid, proc in list(spawn._CHILDREN.items()):
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            proc.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            pass
    PROCS.clear()
    GROUPS.clear()
    spawn._CHILDREN.clear()


@pytest.fixture
def mission(tmp_path):
    store = LedgerStore.init(tmp_path / "squad")
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    return store


def policy(role: str = "coder"):
    return build_worker_policy(role, "codebase_readonly", "anthropic", "sonnet", config=CONFIG)


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def gone(pgid: int, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while is_group_alive(pgid):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def run_json(capsys, *argv):
    code = cli.main([str(a) for a in argv])
    out = capsys.readouterr().out
    return code, json.loads(out) if out.strip() else None


def live_group(token: str) -> tuple[subprocess.Popen, str]:
    env = {**os.environ, "ASW_SPAWN_TOKEN": token}
    proc = subprocess.Popen(python(SLEEP), start_new_session=True, env=env)
    PROCS.append(proc)
    spawn._CHILDREN[proc.pid] = proc
    deadline = time.monotonic() + 5
    while not spawn._process_info(proc.pid):
        assert time.monotonic() < deadline
        time.sleep(0.01)
    return proc, spawn._process_info(proc.pid)[1]


def child_group(env: dict[str, str]) -> int:
    script = (
        "import subprocess, sys\n"
        f"env = {env!r}\n"
        "proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], env=env)\n"
        "print(proc.pid, flush=True)\n"
    )
    leader = subprocess.Popen(python(script), stdout=subprocess.PIPE, text=True,
                              start_new_session=True, env=os.environ)
    kid = int(leader.stdout.readline().strip())
    leader.wait(timeout=10)
    GROUPS.append(leader.pid)
    return kid


def record_process(store, role: str, pid: int, token: str, pid_start: str | None, **extra) -> None:
    store.append("m1", EventType.WORKER_SPAWNING,
                 {"spawn_token": token, "dispatch_mode": extra.get("dispatch_mode", "headless")}, role)
    store.append("m1", EventType.WORKER_RUNNING,
                 {"pid": pid, "pgid": pid, "pid_start": pid_start, "spawn_token": token, **extra}, role)


# --- fix-ownership-states ---------------------------------------------------


def test_unknown_dead_leader_with_unmarked_members_is_live_and_never_signalled(mission, capsys):
    store = mission
    kid = child_group({"PATH": os.environ.get("PATH", "/usr/bin:/bin")})
    # The recorded leader is the group id; it exited leaving a child with no spawn token.
    leader_pid = GROUPS[-1]
    record_process(store, "coder", leader_pid, "our-token", "Mon Jan  1 00:00:00 2024")
    store.append("m1", EventType.WORKER_FAIL, {"reason": "done"}, "coder")
    events = store.events("m1")
    assert [p["pid"] for p in spawn.live_processes(events, "coder")] == [leader_pid]

    with pytest.raises(RuntimeError) as caught:
        spawn.reap_worker(store, "m1", "coder", "cleanup")
    message = str(caught.value)
    assert str(leader_pid) in message and "by hand" in message.lower()
    assert alive(kid)

    code, out = run_json(capsys, "reap", "--squad-dir", store.squad_dir, "--mission-id", "m1", "--abort")
    assert code != 0 and out["ok"] is False
    assert str(leader_pid) in out["message"] and "by hand" in out["message"].lower()
    assert alive(kid)


def test_foreign_members_carrying_another_token_are_not_touched(mission):
    store = mission
    kid = child_group({"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                       "ASW_SPAWN_TOKEN": "other-launch"})
    pgid = GROUPS[-1]
    record_process(store, "coder", pgid, "our-token", "Mon Jan  1 00:00:00 2024")
    assert spawn.live_processes(store.events("m1"), "coder") == []
    spawn.reap_worker(store, "m1", "coder", "cleanup")
    assert alive(kid)


def test_old_rows_without_start_or_token_are_never_reaped(mission):
    store = mission
    proc, _ = live_group("unused")
    store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "old"}, "coder")
    store.append("m1", EventType.WORKER_RUNNING, {"pid": proc.pid, "pgid": proc.pid}, "coder")
    with pytest.raises(RuntimeError, match="identity|by hand"):
        spawn.reap_worker(store, "m1", "coder", "cleanup")
    assert alive(proc.pid)


# --- fix-terminal-identity --------------------------------------------------


def test_launch_rollback_keeps_a_strangers_terminal(mission, tmp_path, monkeypatch):
    store = mission
    hc = FakeHerdr()
    monkeypatch.setattr(herdr, "_RUNNER", hc)
    monkeypatch.setattr(herdr, "is_herdr_core_available", lambda env=None: True)
    original = spawn._group_leader_start

    def hook(pid):
        store.append("m1", EventType.WORKER_REAP, {"reason": "reaped"}, "a")
        hc.terminals["t1"] = {"address": "t1", "labels": {"owner": "stranger"}, "state": "live",
                              "pid": None, "status": None, "name": "stranger-term"}
        return original(pid)

    monkeypatch.setattr(spawn, "_group_leader_start", hook)
    with pytest.raises(RuntimeError, match="reaped or closed"):
        spawn_worker(store, "m1", policy("a"), "brief", tmp_path, command_override=["prog"],
                     dispatch_mode="herdr-core", herdr_runner=hc)
    assert "t1" in hc.terminals and hc.terminals["t1"]["labels"] == {"owner": "stranger"}


def test_run_worker_terminal_does_not_take_a_strangers_pid(tmp_path):
    def runner(command, **kwargs):
        if command[1] == "run":
            return FakeHerdr.ok({"address": "t1", "name": "x", "state": "live"})
        if command[1] == "get":
            return FakeHerdr.ok({"address": "t1", "pid": 999, "labels": {"owner": "stranger"}})
        raise AssertionError(command)

    out = herdr.run_worker_terminal(["p"], cwd=tmp_path, mission_id="m1", role="r", spawn_token="tok",
                                    runner=runner)
    assert out["terminal_id"] == "t1" and out["pid"] is None


def test_collect_does_not_read_a_reused_terminals_screen(mission, tmp_path, monkeypatch):
    store = mission
    hc = FakeHerdr()
    monkeypatch.setattr(herdr, "is_herdr_core_available", lambda env=None: True)
    record = spawn_worker(store, "m1", policy("a"), "brief", tmp_path, command_override=["prog"],
                          dispatch_mode="herdr-core", herdr_runner=hc)
    stolen = json.dumps({"role": "a", "status": "PASS", "summary": "STOLEN FROM REUSED TERMINAL"})

    class ReuseRunner:
        def __call__(self, command, **kwargs):
            result = hc(command, **kwargs)
            if len(command) >= 2 and command[1] == "wait":
                hc.terminals["t1"] = {
                    "address": "t1",
                    "labels": {"asw.mission": "m1", "asw.role": "other", "asw.token": "other-token"},
                    "state": "live", "pid": None, "status": None, "name": "other-term",
                }
                hc.screen = stolen
            return result

    hc.waits = [{"reason": "not_found", "ended": True, "exit_code": None}]
    monkeypatch.setattr(herdr, "_RUNNER", ReuseRunner())
    outcome = spawn.wait_worker(record, herdr_runner=ReuseRunner())
    assert outcome.exit_code is None
    assert not record.log_path.exists() or stolen not in record.log_path.read_text()


def test_list_mission_terminals_rechecks_the_mission_label(monkeypatch):
    hc = FakeHerdr()
    hc.terminals["t1"] = {
        "address": "t1", "labels": {"asw.mission": "m1", "asw.role": "a", "asw.token": "tok1"},
        "state": "live", "pid": None, "status": None, "name": "asw-m1-a",
    }

    class SwapBeforeGet:
        def __call__(self, command, **kwargs):
            if len(command) >= 2 and command[1] == "get" and command[2] == "t1":
                hc.terminals["t1"] = {
                    "address": "t1", "labels": {"owner": "stranger"}, "state": "live",
                    "pid": None, "status": None, "name": "stranger-term",
                }
            return hc(command, **kwargs)

    assert herdr.list_mission_terminals("m1", runner=SwapBeforeGet()) == []


# --- fix-reap-launch --------------------------------------------------------


def test_reap_retry_refuses_a_replacement_launch_before_signal(mission, monkeypatch):
    store = mission
    first, first_start = live_group("T1")
    second, second_start = live_group("T2")
    store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "T1"}, "loser")
    real_end = spawn.end_processes
    injected = [False]

    def end_and_inject(events, role=None):
        real_end(events, role)
        if not injected[0]:
            injected[0] = True
            store.append("m1", EventType.WORKER_RUNNING,
                         {"pid": first.pid, "pgid": first.pid, "pid_start": first_start,
                          "spawn_token": "T1"}, "loser")

    real_reap = spawn.reap_worker
    calls = [0]

    def wrapper(*args, **kwargs):
        calls[0] += 1
        if calls[0] > 1:
            store.append("m1", EventType.WORKER_FAIL, {"reason": "replaced"}, "loser")
            store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "T2"}, "loser")
            store.append("m1", EventType.WORKER_RUNNING,
                         {"pid": second.pid, "pgid": second.pid, "pid_start": second_start,
                          "spawn_token": "T2"}, "loser")
        return real_reap(*args, **kwargs)

    monkeypatch.setattr(spawn, "end_processes", end_and_inject)
    monkeypatch.setattr(spawn, "reap_worker", wrapper)
    with pytest.raises(RuntimeError, match="respawned|changed"):
        spawn.reap_worker(store, "m1", "loser", "cleanup")
    assert alive(first.pid) and alive(second.pid)


def test_reap_winner_refuses_a_replacement_launch(mission, monkeypatch, capsys):
    store = mission
    first, first_start = live_group("T1")
    second, second_start = live_group("T2")
    store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "W"}, "winner")
    store.append("m1", EventType.WORKER_RUNNING, {"spawn_token": "W", "pid": 0, "pgid": 0}, "winner")
    store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "T1"}, "loser")
    store.append("m1", EventType.WORKER_RUNNING,
                 {"spawn_token": "T1", "pid": first.pid, "pgid": first.pid,
                  "pid_start": first_start}, "loser")

    def replaced(records, winner, **kwargs):
        store.append("m1", EventType.WORKER_FAIL, {"reason": "replaced"}, "loser")
        store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "T2"}, "loser")
        store.append("m1", EventType.WORKER_RUNNING,
                     {"pid": second.pid, "pgid": second.pid, "pid_start": second_start,
                      "spawn_token": "T2"}, "loser")
        return []

    monkeypatch.setattr(cli, "terminate_losers", replaced)
    code, out = run_json(capsys, "reap", "--squad-dir", store.squad_dir, "--mission-id", "m1",
                         "--winner", "winner")
    assert code != 0 and out["ok"] is False
    assert [f["role"] for f in out["failed"]] == ["loser"]
    assert "respawned" in out["failed"][0]["reason"] or "changed" in out["failed"][0]["reason"]
    assert alive(second.pid)


# --- fix-race-losers --------------------------------------------------------


def test_reap_winner_continues_past_sqlite_errors_first_and_in_the_middle(mission, tmp_path, monkeypatch, capsys):
    store = mission
    roles = ["a_fail", "b_good", "c_fail", "d_good"]
    records = {}
    for role in roles:
        records[role] = spawn_worker(store, "m1", policy(role), "brief", tmp_path,
                                     command_override=python(SLEEP))
    winner = spawn_worker(store, "m1", policy("winner"), "brief", tmp_path,
                          command_override=python(SLEEP))
    real_reap = cli.reap_worker

    def busy(store_, mission_id, role, reason, **kwargs):
        if role in ("a_fail", "c_fail"):
            raise sqlite3.OperationalError("database is locked")
        return real_reap(store_, mission_id, role, reason, **kwargs)

    monkeypatch.setattr(cli, "reap_worker", busy)
    code, out = run_json(capsys, "reap", "--squad-dir", store.squad_dir, "--mission-id", "m1",
                         "--winner", "winner")
    assert code != 0 and out["ok"] is False
    assert out["reaped"] == ["b_good", "d_good"]
    assert [f["role"] for f in out["failed"]] == ["a_fail", "c_fail"]
    assert all("database is locked" in f["reason"] for f in out["failed"])
    assert gone(records["b_good"].pgid) and gone(records["d_good"].pgid)
    assert is_group_alive(winner.pgid)


# --- fix-unmanaged-respawn --------------------------------------------------


@pytest.mark.parametrize("mode", ["headless", "herdr-core"])
def test_spawn_refuses_a_live_earlier_process_before_touching_role_files(mission, tmp_path, mode, monkeypatch):
    store = mission
    proc, start = live_group("earlier-token")
    store.append("m1", EventType.WORKER_SPAWNING,
                 {"spawn_token": "earlier-token", "dispatch_mode": mode}, "coder")
    store.append("m1", EventType.WORKER_RUNNING,
                 {"pid": proc.pid, "pgid": proc.pid, "pid_start": start,
                  "spawn_token": "earlier-token", "dispatch_mode": mode}, "coder")
    store.append("m1", EventType.WORKER_FAIL, {"reason": "gave up"}, "coder")
    mission_dir = store.squad_dir / "m1"
    brief = mission_dir / "briefs" / "coder.md"
    brief.parent.mkdir(parents=True)
    brief.write_text("old brief\n")
    result = mission_dir / "results" / "coder.json"
    result.parent.mkdir(parents=True)
    result.write_text("old result\n")

    hc = FakeHerdr()
    monkeypatch.setattr(herdr, "_RUNNER", hc)
    monkeypatch.setattr(herdr, "is_herdr_core_available", lambda env=None: True)
    kwargs = {"herdr_runner": hc} if mode == "herdr-core" else {}
    with pytest.raises(RuntimeError, match="asw reap --role coder"):
        spawn_worker(store, "m1", policy("coder"), "new brief", tmp_path,
                     command_override=python(SLEEP), dispatch_mode=mode, **kwargs)
    assert brief.read_text() == "old brief\n"
    assert result.read_text() == "old result\n"
    assert alive(proc.pid)
    assert sum(e.event_type is EventType.WORKER_SPAWNING for e in store.events("m1")) == 1
    if mode == "herdr-core":
        assert hc.calls == []


# --- fix-ps-outside-lock ----------------------------------------------------


def test_spawn_checks_liveness_outside_the_write_transaction(mission, tmp_path, monkeypatch):
    store = mission
    real = spawn.live_processes
    checks = []

    def concurrent_writer(events, role=None):
        checks.append(role)
        conn = sqlite3.connect(store.db_path, isolation_level=None, timeout=0)
        try:
            conn.execute("PRAGMA busy_timeout=0")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO events (mission_id, event_type, role, timestamp, payload_json) VALUES (?, ?, ?, ?, ?)",
                ("m1", EventType.DECISION.value, None, "2026-01-01T00:00:00Z", "{}"),
            )
            conn.execute("COMMIT")
        finally:
            conn.close()
        return real(events, role)

    monkeypatch.setattr(spawn, "live_processes", concurrent_writer)
    record = spawn_worker(store, "m1", policy("coder"), "brief", tmp_path, command_override=python(SLEEP))
    assert checks and any(e.event_type is EventType.DECISION for e in store.events("m1"))
    assert is_group_alive(record.pgid)
