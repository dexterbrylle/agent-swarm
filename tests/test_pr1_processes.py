"""PR #1 process-ownership, stale-collector, terminal-label and capture-cleanup regressions."""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, herdr, spawn
from asw.policy import build_worker_policy
from asw.schema import EventType
from asw.spawn import GroupOwnership
from asw.store import LedgerStore

SLEEP = "import time; time.sleep(30)"
PASS = {"role": "coder", "status": "PASS", "summary": "ok"}
CONFIG = {"roles": {"worker": {"provider_family": "openai", "model": "m"}},
          "domains": {"code": {"read_only": True, "capabilities": ["read"]}}}
PROCS: list[subprocess.Popen] = []


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    config = tmp_path / "xdg"
    home.mkdir(exist_ok=True)
    config.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.delenv("HC_TERMINAL_ID", raising=False)
    monkeypatch.setattr(herdr, "_RUNNER", lambda *a, **k: pytest.fail("real herdr-core called"))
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
    for pid in list(spawn._CHILDREN):
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            spawn._CHILDREN[pid].wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            pass
    PROCS.clear()
    spawn._CHILDREN.clear()


def new_store(tmp_path: Path) -> LedgerStore:
    store = LedgerStore.init(tmp_path / "squad")
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    return store


def worker_policy(role: str = "coder"):
    return build_worker_policy(role, "code", "openai", "m", config=CONFIG, role_profile="worker")


def live_group(token: str | None = None) -> subprocess.Popen:
    env = dict(os.environ)
    if token is not None:
        env["ASW_SPAWN_TOKEN"] = token
    proc = subprocess.Popen([sys.executable, "-c", SLEEP], start_new_session=True, env=env)
    PROCS.append(proc)
    deadline = time.monotonic() + 5
    while not spawn._process_info(proc.pid):
        assert time.monotonic() < deadline
        time.sleep(0.01)
    return proc


def kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        pass


class FakeHerdr:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.terminals: dict[str, dict] = {}
        self.started = 0

    def __call__(self, command, **kwargs):
        assert command[0] == "herdr-core" and kwargs["timeout"] > 0
        verb, rest = command[1], command[2:]
        self.calls.append([verb, *rest])
        if verb == "run":
            labels = dict(rest[i + 1].split("=", 1) for i, a in enumerate(rest[: rest.index("--")])
                          if a == "--label")
            name = rest[rest.index("--name") + 1]
            self.started += 1
            address = f"t{self.started}"
            self.terminals[address] = {"address": address, "labels": labels, "state": "live",
                                       "pid": None, "status": None, "name": name, "rm": "--rm" in rest}
            return self.ok(self.short(self.terminals[address]))
        if verb == "ls":
            key, value = rest[rest.index("--label") + 1].split("=", 1)
            rows = [t for t in self.terminals.values()
                    if t["labels"].get(key) == value and ("--all" in rest or t["state"] == "live")]
            return self.ok({"terminals": [self.short(t) for t in rows], "hidden_finished": 0})
        terminal = self.terminals.get(rest[0])
        if terminal is None:
            return self.fail(3, "not_found")
        if verb == "get":
            return self.ok(terminal)
        if verb == "kill":
            if terminal.get("rm"):
                del self.terminals[rest[0]]
                return self.fail(3, "not_found", f"{rest[0]} was removed")
            terminal["state"] = "finished"
            return self.ok(terminal)
        if verb == "rm" and terminal["state"] == "live":
            return self.fail(1, "live")
        if verb == "rm":
            del self.terminals[rest[0]]
            return self.ok({"removed": rest[0]})
        if verb == "read":
            return self.ok({"text": "screen", "complete": True, "how": "screen"})
        if verb == "wait":
            return self.ok({"terminal": rest[0], "ended": False, "reason": "timeout", "turn": 0}, 124)
        raise AssertionError(command)

    @staticmethod
    def ok(data, code=0):
        return subprocess.CompletedProcess([], code, json.dumps(data), "")

    @staticmethod
    def fail(code, kind, message=None):
        error = {"error": {"kind": kind, "message": message or kind, "hint": ""}}
        return subprocess.CompletedProcess([], code, "", json.dumps(error))

    @staticmethod
    def short(terminal):
        return {key: terminal[key] for key in ("address", "name", "state") if key in terminal}


def herdr_launch(store: LedgerStore, tmp_path: Path, hc: FakeHerdr, role: str = "coder"):
    return spawn.spawn_worker(store, "m1", worker_policy(role), "brief", tmp_path,
                             command_override=["true"], dispatch_mode="herdr-core", herdr_runner=hc)


# --- P02 --------------------------------------------------------------------


def test_p02_unidentified_group_ownership_is_unknown_in_every_branch(monkeypatch):
    proc = live_group("unused")
    try:
        assert spawn.group_ownership(proc.pid, proc.pid, None, None) is GroupOwnership.UNKNOWN
        monkeypatch.setattr(spawn, "is_group_alive", lambda pgid: True)
        monkeypatch.setattr(spawn, "_process_info", lambda pid: None)
        monkeypatch.setattr(spawn, "is_pid_alive", lambda pid: True)
        assert spawn.group_ownership(4242, 4242, None, None) is GroupOwnership.UNKNOWN
        monkeypatch.setattr(spawn, "is_pid_alive", lambda pid: False)
        assert spawn.group_ownership(4242, 4242, None, None) is GroupOwnership.UNKNOWN
    finally:
        kill_group(proc)


def test_p02_reap_leaves_unidentified_live_group_alive(tmp_path, capsys):
    store = new_store(tmp_path)
    proc = live_group("unused")
    try:
        store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "old"}, "coder")
        store.append("m1", EventType.WORKER_RUNNING, {"pid": proc.pid, "pgid": proc.pid}, "coder")
        with pytest.raises(RuntimeError, match="identity|by hand"):
            spawn.reap_worker(store, "m1", "coder", "cleanup")
        assert spawn.is_group_alive(proc.pid)
        code = cli.main(["reap", "--squad-dir", str(store.squad_dir), "--mission-id", "m1", "--abort"])
        capsys.readouterr()
        assert code != 0 and spawn.is_group_alive(proc.pid)
    finally:
        kill_group(proc)


def test_p02_reap_does_not_signal_an_unrecorded_pgid(tmp_path):
    store = new_store(tmp_path)
    store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "t"}, "coder")
    bystander = live_group("other")
    try:
        spawn.reap_worker(store, "m1", "coder", "cleanup", pgid=bystander.pid)
        assert bystander.poll() is None and spawn.is_group_alive(bystander.pid)
    finally:
        kill_group(bystander)


# --- P1A --------------------------------------------------------------------


def add_newer_launch(store: LedgerStore, tmp_path: Path) -> tuple[Path, Path]:
    log = store.squad_dir / "m1" / "logs" / "coder-new.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(json.dumps({**PASS, "summary": "from newer launch"}))
    capture = spawn.codex_capture_path_for(log)
    capture.parent.mkdir(parents=True, exist_ok=True)
    capture.write_text("raw newer capture")
    store.append("m1", EventType.WORKER_FAIL, {"reason": "replaced"}, "coder")
    store.append("m1", EventType.WORKER_SPAWNING,
                 {"spawn_token": "new-token", "dispatch_mode": "headless", "harness": "claude"}, "coder")
    store.append("m1", EventType.WORKER_RUNNING,
                 {"spawn_token": "new-token", "log_path": str(log), "harness": "claude"}, "coder")
    return log, capture.parent


def test_p1a_stale_collector_leaves_newer_launch_untouched(tmp_path, monkeypatch, capsys):
    store = new_store(tmp_path)
    record = spawn.spawn_worker(store, "m1", worker_policy(), "brief", tmp_path,
                                command_override=[sys.executable, "-c", SLEEP])
    seen: dict[str, Path] = {}

    def fake_wait(record_, **kwargs):
        _, seen["capture"] = add_newer_launch(store, tmp_path)
        return spawn.WaitOutcome(role="coder", exit_code=0, timed_out=False, stalled=False,
                                 elapsed_s=0.0, log_path=record_.log_path)

    monkeypatch.setattr(cli, "wait_worker", fake_wait)
    try:
        code = cli.main(["collect", "--squad-dir", str(store.squad_dir), "--mission-id", "m1", "coder"])
        capsys.readouterr()
        assert "capture" in seen
        assert code != 0
        assert seen["capture"].is_dir()
        assert not (store.squad_dir / "m1" / "results" / "coder.json").exists()
        state = spawn.mission_state(store.events("m1"))
        assert state.workers["coder"]["state"] == "RUNNING"
        assert state.workers["coder"]["details"]["spawn_token"] == "new-token"
        assert not any(e.event_type is EventType.WORKER_COMPLETE for e in store.events("m1"))
    finally:
        try:
            os.killpg(record.pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        child = spawn._CHILDREN.get(record.pid)
        if child is not None:
            try:
                child.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                pass


def test_p1a_collect_worker_result_rechecks_launch_after_read(tmp_path, monkeypatch):
    store = new_store(tmp_path)
    script = f"print({json.dumps(PASS)!r})"
    record = spawn.spawn_worker(store, "m1", worker_policy(), "brief", tmp_path,
                                command_override=[sys.executable, "-c", script])
    child = spawn._CHILDREN[record.pid]
    child.wait(timeout=15)
    log_new, capture_new = add_newer_launch(store, tmp_path)
    real_read = spawn._read_host_output
    injected = [False]

    def read_and_relaunch(harness, path):
        if not injected[0]:
            injected[0] = True
            store.append("m1", EventType.WORKER_FAIL, {"reason": "replaced"}, "coder")
            store.append("m1", EventType.WORKER_SPAWNING,
                         {"spawn_token": "newer", "dispatch_mode": "headless", "harness": "claude"}, "coder")
            store.append("m1", EventType.WORKER_RUNNING,
                         {"spawn_token": "newer", "log_path": str(log_new), "harness": "claude"}, "coder")
        return real_read(harness, path)

    monkeypatch.setattr(spawn, "_read_host_output", read_and_relaunch)
    with pytest.raises(RuntimeError, match="changed"):
        spawn.collect_worker_result(store, "m1", "coder")
    assert capture_new.is_dir()
    assert not (store.squad_dir / "m1" / "results" / "coder.json").exists()


# --- P2T --------------------------------------------------------------------


@pytest.mark.parametrize("mutation", ["missing-role", "wrong-role"])
def test_p2t_reap_leaves_terminal_with_mismatched_role_open(tmp_path, monkeypatch, mutation):
    store = new_store(tmp_path)
    hc = FakeHerdr()
    monkeypatch.setattr(herdr, "_RUNNER", hc)
    record = herdr_launch(store, tmp_path, hc)
    labels = hc.terminals[record.terminal_id]["labels"]
    if mutation == "missing-role":
        labels.pop("asw.role")
    else:
        labels["asw.role"] = "someone-else"
    spawn.reap_worker(store, "m1", "coder", "cleanup", herdr_runner=hc)
    assert record.terminal_id in hc.terminals


def test_p2t_abort_leaves_terminal_with_wrong_role_open(tmp_path, monkeypatch, capsys):
    store = new_store(tmp_path)
    hc = FakeHerdr()
    monkeypatch.setattr(herdr, "_RUNNER", hc)
    record = herdr_launch(store, tmp_path, hc)
    hc.terminals[record.terminal_id]["labels"]["asw.role"] = "someone-else"
    cli.main(["reap", "--squad-dir", str(store.squad_dir), "--mission-id", "m1", "--abort"])
    capsys.readouterr()
    assert record.terminal_id in hc.terminals


def test_p2t_launch_rollback_leaves_terminal_missing_role_open(tmp_path, monkeypatch):
    store = new_store(tmp_path)
    hc = FakeHerdr()
    monkeypatch.setattr(herdr, "_RUNNER", hc)

    def failing_launch(argv, *, cwd, mission_id, role, spawn_token, auto_rm=True, runner=None):
        labels = herdr.launch_labels(mission_id, role, spawn_token)
        labels.pop("asw.role")
        hc.terminals["t1"] = {"address": "t1", "labels": labels, "state": "live", "pid": None,
                               "status": None, "name": "x", "rm": True}
        raise RuntimeError("terminal start failed")

    monkeypatch.setattr(herdr, "run_worker_terminal", failing_launch)
    with pytest.raises(RuntimeError, match="terminal start failed"):
        herdr_launch(store, tmp_path, hc)
    assert "t1" in hc.terminals


# --- P2R --------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["result-file", "fail"])
def test_p2r_manual_collect_removes_capture_after_group_gone(tmp_path, capsys, mode):
    store = new_store(tmp_path)
    record = spawn.spawn_worker(store, "m1", worker_policy(), "brief", tmp_path,
                                command_override=[sys.executable, "-c", SLEEP])
    capture = spawn.codex_capture_path_for(record.log_path)
    capture.parent.mkdir(parents=True, exist_ok=True)
    capture.write_text("raw capture")
    try:
        base = ["collect", "--squad-dir", str(store.squad_dir), "--mission-id", "m1", "coder"]
        if mode == "result-file":
            result = tmp_path / "result.json"
            result.write_text(json.dumps(PASS))
            argv = [*base, "--result-file", str(result)]
        else:
            argv = [*base, "--fail", "stopped"]
        code = cli.main(argv)
        capsys.readouterr()
        assert code == 0
        assert not spawn.is_group_alive(record.pgid)
        assert not capture.parent.exists()
    finally:
        try:
            os.killpg(record.pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def test_p2r_abort_removes_capture_of_ended_launch(tmp_path, capsys):
    store = new_store(tmp_path)
    record = spawn.spawn_worker(store, "m1", worker_policy(), "brief", tmp_path,
                                command_override=[sys.executable, "-c", "pass"])
    child = spawn._CHILDREN[record.pid]
    child.wait(timeout=15)
    store.append("m1", EventType.WORKER_FAIL, {"reason": "ended"}, "coder")
    capture = spawn.codex_capture_path_for(record.log_path)
    capture.parent.mkdir(parents=True, exist_ok=True)
    capture.write_text("raw capture")
    code = cli.main(["reap", "--squad-dir", str(store.squad_dir), "--mission-id", "m1", "--abort"])
    capsys.readouterr()
    assert code == 0 and not capture.parent.exists()


def test_p2r_launch_failure_removes_capture(tmp_path, monkeypatch):
    import uuid
    store = new_store(tmp_path)
    token = uuid.uuid4()
    monkeypatch.setattr(spawn.uuid, "uuid4", lambda: token)
    log = store.squad_dir / "m1" / "logs" / f"coder-{token.hex}.log"
    capture = spawn.codex_capture_path_for(log)
    capture.parent.mkdir(parents=True, exist_ok=True)
    capture.write_text("raw capture")
    with pytest.raises(OSError):
        spawn.spawn_worker(store, "m1", worker_policy(), "brief", tmp_path,
                           command_override=["/nonexistent/asw-pr1-no-such-program"])
    assert not capture.parent.exists()


def test_p2r_capture_kept_until_process_group_is_confirmed_gone(tmp_path):
    store = new_store(tmp_path)
    proc = live_group(None)
    log = store.squad_dir / "m1" / "logs" / "coder-old.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(json.dumps(PASS))
    capture = spawn.codex_capture_path_for(log)
    capture.parent.mkdir(parents=True, exist_ok=True)
    capture.write_text("raw capture")
    store.append("m1", EventType.WORKER_SPAWNING, {"dispatch_mode": "headless"}, "coder")
    store.append("m1", EventType.WORKER_RUNNING,
                 {"pid": proc.pid, "pgid": proc.pid, "log_path": str(log), "harness": "claude"}, "coder")
    try:
        _, result, _, _ = spawn.collect_worker_result(store, "m1", "coder")
        assert result["status"] == "PASS"
        assert capture.parent.exists()
        kill_group(proc)
        spawn.collect_worker_result(store, "m1", "coder")
        assert not capture.parent.exists()
    finally:
        kill_group(proc)


# --- residual regressions ----------------------------------------------------


@pytest.mark.parametrize("labels", [
    None, {}, {"asw.mission": "m1", "asw.role": "coder"},
    {"asw.mission": "m1", "asw.role": "coder", "asw.token": ""},
])
def test_p2t_kill_requires_full_launch_labels(tmp_path, monkeypatch, labels):
    store = new_store(tmp_path)
    hc = FakeHerdr()
    monkeypatch.setattr(herdr, "_RUNNER", hc)
    record = herdr_launch(store, tmp_path, hc)
    with pytest.raises(ValueError):
        herdr.kill_and_remove_terminal(record.terminal_id, labels=labels, runner=hc)
    assert record.terminal_id in hc.terminals
    assert not any(call[0] in ("kill", "rm") for call in hc.calls)


def test_p02_end_processes_ends_owned_groups_before_reporting_unknown(tmp_path):
    store = new_store(tmp_path)
    legacy = live_group(None)
    owned = live_group("owned-token")
    spawn._CHILDREN[owned.pid] = owned
    try:
        store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "old"}, "coder")
        store.append("m1", EventType.WORKER_RUNNING, {"pid": legacy.pid, "pgid": legacy.pid}, "coder")
        store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "owned-token"}, "coder")
        store.append("m1", EventType.WORKER_RUNNING,
                     {"pid": owned.pid, "pgid": owned.pid,
                      "pid_start": spawn._process_info(owned.pid)[1],
                      "spawn_token": "owned-token"}, "coder")
        with pytest.raises(RuntimeError, match="by hand|identity"):
            spawn.end_processes(store.events("m1"), "coder")
        assert spawn.is_group_alive(legacy.pid)
        assert not spawn.is_group_alive(owned.pid)
        with pytest.raises(RuntimeError, match="by hand|identity"):
            spawn.reap_worker(store, "m1", "coder", "cleanup")
        assert spawn.is_group_alive(legacy.pid)
    finally:
        kill_group(legacy)
        kill_group(owned)


def test_p02_wait_worker_does_not_crash_or_kill_a_live_legacy_group(tmp_path):
    proc = live_group(None)
    log = tmp_path / "legacy.log"
    log.write_text("")
    record = spawn.SpawnRecord("m1", "coder", None, "claude", "openai", proc.pid, proc.pid, (),
                               log, tmp_path / "brief.md")
    try:
        outcome = spawn.wait_worker(record, wall_timeout_s=0.1, poll_interval_s=0.01)
        assert outcome.timed_out
        assert spawn.is_group_alive(proc.pid)
    finally:
        kill_group(proc)


def pidless_launch(store: LedgerStore, token: str, log_name: str) -> tuple[Path, Path, Path]:
    log = store.squad_dir / "m1" / "logs" / log_name
    log.parent.mkdir(parents=True, exist_ok=True)
    capture = spawn.codex_capture_path_for(log)
    capture.parent.mkdir(parents=True, exist_ok=True)
    capture.write_text("raw capture")
    store.append("m1", EventType.WORKER_SPAWNING,
                 {"spawn_token": token, "dispatch_mode": "headless", "harness": "claude"}, "coder")
    store.append("m1", EventType.WORKER_RUNNING,
                 {"spawn_token": token, "pid": None, "pgid": None,
                  "log_path": str(log), "harness": "claude"}, "coder")
    return log, capture, capture.parent


def test_p2r_pidless_launch_keeps_capture_until_an_ended_event(tmp_path):
    store = new_store(tmp_path)
    log, capture, directory = pidless_launch(store, "old", "coder-old.log")
    spawn.discard_captures(store.events("m1"), "coder")
    assert directory.is_dir()
    store.append("m1", EventType.WORKER_REAP, {"reason": "cleanup"}, "coder")
    spawn.discard_captures(store.events("m1"), "coder")
    assert not directory.exists()


@pytest.mark.parametrize("mode", ["result-file", "fail", "not-live"])
def test_p1a_manual_and_cleanup_paths_keep_relaunched_capture(tmp_path, monkeypatch, capsys, mode):
    store = new_store(tmp_path)
    old_log, old_capture, old_dir = pidless_launch(store, "old", "coder-old.log")
    if mode == "not-live":
        store.append("m1", EventType.WORKER_FAIL, {"reason": "ended"}, "coder")
    real_end = cli.end_processes
    injected: list[Path] = []

    def end_and_relaunch(events, role=None):
        if not injected:
            _, capture, directory = pidless_launch(store, "new-token", "coder-new.log")
            injected.append(directory)
        return real_end(events, role)

    monkeypatch.setattr(cli, "end_processes", end_and_relaunch)
    base = ["collect", "--squad-dir", str(store.squad_dir), "--mission-id", "m1", "coder"]
    if mode == "result-file":
        result = tmp_path / "result.json"
        result.write_text(json.dumps(PASS))
        argv = [*base, "--result-file", str(result)]
    elif mode == "fail":
        argv = [*base, "--fail", "stopped"]
    else:
        argv = base
    cli.main(argv)
    capsys.readouterr()
    assert injected, "relaunch was not injected"
    assert injected[0].is_dir()
    assert not old_dir.exists()
    state = spawn.mission_state(store.events("m1"))
    assert state.workers["coder"]["state"] == "RUNNING"
    assert state.workers["coder"]["details"]["spawn_token"] == "new-token"


# --- second-round residuals --------------------------------------------------


def test_p02_wait_worker_leaves_untracked_legacy_group_alive_and_reports_unknown_ownership(tmp_path):
    proc = live_group(None)
    log = tmp_path / "legacy.log"
    log.write_text("")
    record = spawn.SpawnRecord("m1", "coder", None, "claude", "openai", proc.pid, proc.pid, (),
                               log, tmp_path / "brief.md")
    try:
        outcome = spawn.wait_worker(record, wall_timeout_s=0.1, poll_interval_s=0.01)
        assert proc.poll() is None, "wait_worker killed a group whose ownership it could not establish"
        assert outcome.timed_out and outcome.ownership_unknown
        assert spawn.is_group_alive(proc.pid)
    finally:
        kill_group(proc)


@pytest.mark.parametrize("fault", ["survivor", "unknown"])
def test_p02_end_processes_ends_remaining_owned_groups_before_reporting_error(tmp_path, monkeypatch, fault):
    store = new_store(tmp_path)
    first = live_group(f"owned-{fault}-first")
    second = live_group(f"owned-{fault}-second")
    spawn._CHILDREN[first.pid] = first
    spawn._CHILDREN[second.pid] = second
    for proc, token in ((first, "t-first"), (second, "t-second")):
        store.append("m1", EventType.WORKER_RUNNING,
                     {"pid": proc.pid, "pgid": proc.pid, "pid_start": spawn._process_info(proc.pid)[1],
                      "spawn_token": token}, "coder")
    real_kill, real_owns = spawn.kill_process_group, spawn.owns_group
    first_rechecks = [0]

    def kill(pgid, *args, **kwargs):
        if fault == "survivor" and pgid == first.pid:
            return
        return real_kill(pgid, *args, **kwargs)

    def owns(pid, pgid, pid_start, token=None):
        if fault == "unknown" and pid == first.pid:
            first_rechecks[0] += 1
            if first_rechecks[0] > 1:
                raise spawn._UnknownOwner(
                    f"Cannot confirm identity of process group {pgid}; inspect and end it by hand")
        return real_owns(pid, pgid, pid_start, token)

    monkeypatch.setattr(spawn, "kill_process_group", kill)
    monkeypatch.setattr(spawn, "owns_group", owns)
    try:
        with pytest.raises(RuntimeError, match="survived|identity|by hand"):
            spawn.end_processes(store.events("m1"), "coder")
        if fault == "survivor":
            assert first.poll() is None
        else:
            assert first.poll() is not None
        assert second.poll() is not None, "an owned group after the failing one was left running"
    finally:
        kill_group(first)
        kill_group(second)


class CompletingHerdr(FakeHerdr):
    def __init__(self, screen: str, exit_code: int = 0) -> None:
        super().__init__()
        self.screen = screen
        self.exit_code = exit_code

    def __call__(self, command, **kwargs):
        assert command[0] == "herdr-core" and kwargs["timeout"] > 0
        if command[1] == "read":
            self.calls.append(["read", *command[2:]])
            return self.ok({"text": self.screen, "complete": True, "how": "screen"})
        if command[1] == "wait":
            self.calls.append(["wait", *command[2:]])
            return self.ok({"terminal": command[2], "ended": True, "reason": "exit",
                            "exit_code": self.exit_code})
        return super().__call__(command, **kwargs)


def test_p2r_fail_keeps_capture_when_terminal_kill_fails(tmp_path, monkeypatch, capsys):
    real_kill = herdr.kill_and_remove_terminal
    store = new_store(tmp_path)
    hc = FakeHerdr()
    monkeypatch.setattr(herdr, "_RUNNER", hc)
    record = herdr_launch(store, tmp_path, hc)
    capture = spawn.codex_capture_path_for(record.log_path)
    capture.parent.mkdir(parents=True, exist_ok=True)
    capture.write_text("raw capture")

    def refuse(*args, **kwargs):
        raise herdr.HerdrError("terminal kill refused")

    monkeypatch.setattr(herdr, "kill_and_remove_terminal", refuse)
    code = cli.main(["collect", "--squad-dir", str(store.squad_dir), "--mission-id", "m1",
                     "coder", "--fail", "stopped"])
    out = json.loads(capsys.readouterr().out)
    assert code != 0 and out["cleanup_error"]
    assert capture.parent.is_dir(), "capture was deleted although the terminal kill failed"
    assert record.terminal_id in hc.terminals

    monkeypatch.setattr(herdr, "kill_and_remove_terminal", real_kill)
    ok_dir = tmp_path / "ok"
    ok_dir.mkdir()
    ok_store = new_store(ok_dir)
    ok_hc = FakeHerdr()
    monkeypatch.setattr(herdr, "_RUNNER", ok_hc)
    ok_record = herdr_launch(ok_store, ok_dir, ok_hc)
    ok_capture = spawn.codex_capture_path_for(ok_record.log_path)
    ok_capture.parent.mkdir(parents=True, exist_ok=True)
    ok_capture.write_text("raw capture")
    code = cli.main(["collect", "--squad-dir", str(ok_store.squad_dir), "--mission-id", "m1",
                     "coder", "--fail", "stopped"])
    capsys.readouterr()
    assert code == 0 and not ok_capture.parent.exists(), "confirmed terminal still kept its capture"


def test_p2r_normal_collect_discards_capture_after_completion(tmp_path, monkeypatch, capsys):
    store = new_store(tmp_path)
    hc = CompletingHerdr(json.dumps(PASS))
    monkeypatch.setattr(herdr, "_RUNNER", hc)
    record = herdr_launch(store, tmp_path, hc)
    capture = spawn.codex_capture_path_for(record.log_path)
    capture.parent.mkdir(parents=True, exist_ok=True)
    capture.write_text("raw capture")
    code = cli.main(["collect", "--squad-dir", str(store.squad_dir), "--mission-id", "m1", "coder"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["state"] == "COMPLETED"
    assert not capture.parent.exists(), "completed launch kept its raw capture"

    real_kill = herdr.kill_and_remove_terminal
    live_dir = tmp_path / "live"
    live_dir.mkdir()
    live_store = new_store(live_dir)
    live_hc = CompletingHerdr(json.dumps(PASS))
    monkeypatch.setattr(herdr, "_RUNNER", live_hc)
    live_record = herdr_launch(live_store, live_dir, live_hc)
    live_capture = spawn.codex_capture_path_for(live_record.log_path)
    live_capture.parent.mkdir(parents=True, exist_ok=True)
    live_capture.write_text("raw capture")

    def refuse(*args, **kwargs):
        raise herdr.HerdrError("terminal kill refused")

    monkeypatch.setattr(herdr, "kill_and_remove_terminal", refuse)
    code = cli.main(["collect", "--squad-dir", str(live_store.squad_dir), "--mission-id", "m1", "coder"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["state"] == "COMPLETED" and out["herdr_cleanup"]["error"]
    assert live_capture.parent.is_dir(), "capture was deleted while its terminal was still alive"
    monkeypatch.setattr(herdr, "kill_and_remove_terminal", real_kill)


@pytest.mark.parametrize("flags", [["--wall-timeout", "0.1"], ["--stall", "0.05"]])
def test_p2r_timeout_and_stall_collect_discard_capture(tmp_path, monkeypatch, capsys, flags):
    store = new_store(tmp_path)
    hc = FakeHerdr()
    monkeypatch.setattr(herdr, "_RUNNER", hc)
    record = herdr_launch(store, tmp_path, hc)
    capture = spawn.codex_capture_path_for(record.log_path)
    capture.parent.mkdir(parents=True, exist_ok=True)
    capture.write_text("raw capture")
    real_record = cli._record_if_current
    seen_before_record: list[bool] = []

    def observe(store_, args_, token, event_type, payload, role=None):
        if event_type is EventType.WORKER_FAIL:
            seen_before_record.append(capture.parent.is_dir())
        return real_record(store_, args_, token, event_type, payload, role=role)

    monkeypatch.setattr(cli, "_record_if_current", observe)
    code = cli.main(["collect", "--squad-dir", str(store.squad_dir), "--mission-id", "m1", "coder",
                     *flags, "--poll-interval", "0.01"])
    out = json.loads(capsys.readouterr().out)
    assert code != 0 and out["outcome"] == "failed"
    assert seen_before_record == [True], "capture was deleted before the failure was recorded"
    assert not capture.parent.exists(), "failed launch kept its raw capture"


# --- w-b3 residuals ----------------------------------------------------------


def _newer_launch_files(store: LedgerStore) -> tuple[Path, Path]:
    log = store.squad_dir / "m1" / "logs" / "coder-new.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(json.dumps({**PASS, "summary": "from newer launch"}))
    capture = spawn.codex_capture_path_for(log)
    capture.parent.mkdir(parents=True, exist_ok=True)
    capture.write_text("raw newer capture")
    return log, capture


@pytest.mark.parametrize("phase", ["blocked-relaunch", "stale-fails"])
def test_p1a_publish_is_atomic_against_relaunch(tmp_path, monkeypatch, phase):
    tmp_path = tmp_path / phase
    tmp_path.mkdir()
    store = new_store(tmp_path)
    script = f"print({json.dumps(PASS)!r})"
    record = spawn.spawn_worker(store, "m1", worker_policy(), "brief", tmp_path,
                                command_override=[sys.executable, "-c", script])
    spawn._CHILDREN[record.pid].wait(timeout=15)
    new_log, new_capture = _newer_launch_files(store)
    results_file = store.squad_dir / "m1" / "results" / "coder.json"
    real_transaction = store.transaction
    injected = [False]

    def append_relaunch() -> None:
        store.append("m1", EventType.WORKER_FAIL, {"reason": "replaced"}, "coder")
        store.append("m1", EventType.WORKER_SPAWNING,
                     {"spawn_token": "new-token", "dispatch_mode": "headless", "harness": "claude"}, "coder")
        store.append("m1", EventType.WORKER_RUNNING,
                     {"spawn_token": "new-token", "log_path": str(new_log), "harness": "claude"}, "coder")

    if phase == "blocked-relaunch":
        real_connect = LedgerStore.connect

        def fast_connect(self_):
            conn = real_connect(self_)
            conn.execute("PRAGMA busy_timeout=0")
            return conn

        monkeypatch.setattr(LedgerStore, "connect", fast_connect)
        real_write = spawn.write_private_text
        outcome: dict[str, object] = {}

        def write_racing(path, text, **kwargs):
            if Path(path).resolve() == results_file.resolve() and "interleaved" not in outcome:
                try:
                    append_relaunch()
                except sqlite3.OperationalError:
                    outcome["interleaved"] = False
                else:
                    outcome["interleaved"] = True
            return real_write(path, text, **kwargs)

        monkeypatch.setattr(spawn, "write_private_text", write_racing)
        spawn.collect_worker_result(store, "m1", "coder")
        assert outcome.get("interleaved") is False, (
            "a relaunch committed between the current-launch check and the result write")
        assert results_file.is_file() and json.loads(results_file.read_text())["summary"] == "ok"
    else:
        def racing_transaction():
            if not injected[0]:
                injected[0] = True
                with real_transaction() as tx:
                    tx.append("m1", EventType.WORKER_FAIL, {"reason": "replaced"}, "coder")
                    tx.append("m1", EventType.WORKER_SPAWNING,
                              {"spawn_token": "new-token", "dispatch_mode": "headless",
                               "harness": "claude"}, "coder")
                    tx.append("m1", EventType.WORKER_RUNNING,
                              {"spawn_token": "new-token", "log_path": str(new_log),
                               "harness": "claude"}, "coder")
            return real_transaction()

        monkeypatch.setattr(store, "transaction", racing_transaction)
        with pytest.raises(RuntimeError, match="changed"):
            spawn.collect_worker_result(store, "m1", "coder")
        assert injected[0], "the publication did not take the ledger lock before checking"
        assert not results_file.exists()
        assert new_capture.parent.is_dir()


def test_p2r_reap_discards_confirmed_capture_before_reporting_unknown_group(tmp_path):
    store = new_store(tmp_path)
    legacy = live_group(None)
    owned = live_group("owned-token")
    spawn._CHILDREN[owned.pid] = owned
    try:
        old_log = store.squad_dir / "m1" / "logs" / "coder-old.log"
        owned_log = store.squad_dir / "m1" / "logs" / "coder-owned.log"
        old_capture = spawn.codex_capture_path_for(old_log)
        owned_capture = spawn.codex_capture_path_for(owned_log)
        for capture in (old_capture, owned_capture):
            capture.parent.mkdir(parents=True, exist_ok=True)
            capture.write_text("raw capture")
        store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "old"}, "coder")
        store.append("m1", EventType.WORKER_RUNNING,
                     {"pid": legacy.pid, "pgid": legacy.pid, "log_path": str(old_log),
                      "harness": "claude"}, "coder")
        store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "owned-token"}, "coder")
        store.append("m1", EventType.WORKER_RUNNING,
                     {"pid": owned.pid, "pgid": owned.pid,
                      "pid_start": spawn._process_info(owned.pid)[1],
                      "spawn_token": "owned-token", "log_path": str(owned_log),
                      "harness": "claude"}, "coder")
        with pytest.raises(RuntimeError, match="identity|by hand"):
            spawn.reap_worker(store, "m1", "coder", "cleanup")
        assert owned.poll() is not None
        assert not owned_capture.parent.exists(), "the ended group's raw capture was kept"
        assert spawn.is_group_alive(legacy.pid)
        assert old_capture.parent.is_dir(), "capture of an unknown-ownership group was deleted"
    finally:
        kill_group(legacy)
        kill_group(owned)


def test_p2t_herdr_terminal_reuse_race_is_documented_in_limitations():
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    limits = readme.split("## Known limits", 1)[1].split("\n## ", 1)[0]
    assert "herdr-core" in limits and "address" in limits
    assert "rechecks" in limits and "replacement" in limits


def _usage_log(path: Path, tokens: int, cost: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "type": "result", "result": json.dumps(PASS),
        "usage": {"input_tokens": tokens, "output_tokens": 0},
        "total_cost_usd": cost,
    }))


@pytest.mark.parametrize("mode", ["result-file", "fail"])
def test_p1a_manual_collect_reads_no_spend_from_newer_launch(tmp_path, monkeypatch, capsys, mode):
    store = new_store(tmp_path)
    old_log, new_log = tmp_path / "old.log", tmp_path / "new.log"
    _usage_log(old_log, 11, 0.25)
    _usage_log(new_log, 9001, 7.5)
    store.append("m1", EventType.WORKER_SPAWNING,
                 {"spawn_token": "old-token", "dispatch_mode": "headless", "harness": "claude"}, "coder")
    store.append("m1", EventType.WORKER_RUNNING,
                 {"spawn_token": "old-token", "log_path": str(old_log), "harness": "claude"}, "coder")
    result_file = tmp_path / "result.json"
    result_file.write_text(json.dumps(PASS))
    reads: list[Path] = []
    real_read = spawn._read_host_output

    def read(harness, path):
        reads.append(Path(path))
        return real_read(harness, path)

    monkeypatch.setattr(spawn, "_read_host_output", read)
    real_host_usage = cli.host_usage
    observed: list[tuple[int, float]] = []
    injected = [False]

    def host_usage_with_relaunch(*args, **kwargs):
        if not injected[0]:
            injected[0] = True
            store.append("m1", EventType.WORKER_FAIL, {"reason": "replaced"}, "coder")
            store.append("m1", EventType.WORKER_SPAWNING,
                         {"spawn_token": "new-token", "dispatch_mode": "headless", "harness": "claude"}, "coder")
            store.append("m1", EventType.WORKER_RUNNING,
                         {"spawn_token": "new-token", "log_path": str(new_log), "harness": "claude"}, "coder")
        value = real_host_usage(*args, **kwargs)
        observed.append(value)
        return value

    monkeypatch.setattr(cli, "host_usage", host_usage_with_relaunch)
    extra = ["--result-file", str(result_file)] if mode == "result-file" else ["--fail", "no output"]
    code = cli.main(["collect", "--squad-dir", str(store.squad_dir), "--mission-id", "m1", "coder", *extra])
    capsys.readouterr()
    assert injected[0] and code != 0
    assert observed == [(0, None)]
    assert new_log not in reads
    state = spawn.mission_state(store.events("m1"))
    assert state.workers["coder"]["state"] == "RUNNING"
    assert state.workers["coder"]["details"]["spawn_token"] == "new-token"
    assert not (store.squad_dir / "m1" / "results" / "coder.json").exists()


@pytest.mark.parametrize("source", ["log", "result-file"])
def test_p01_prov_unknown_result_keys_are_dropped_and_flagged(tmp_path, monkeypatch, capsys, source):
    store = new_store(tmp_path)
    token = "a" * 32
    payload = {
        **PASS,
        "spawn_token": token,
        "provenance_note": "not-in-schema",
        "claims": [{
            "claim_id": "c1", "summary": "checked", "verdict": "VERIFIED",
            "spawn_token": "b" * 32,
            "evidence": {
                "command": "true", "mode": "ARTIFACT_VERIFIED",
                "spawn_token": "c" * 32,
                "evidence_note": "also-not-in-schema",
            },
        }],
    }
    if source == "log":
        script = f"print({json.dumps(payload)!r})"
        record = spawn.spawn_worker(store, "m1", worker_policy(), "brief", tmp_path,
                                    command_override=[sys.executable, "-c", script])
        spawn._CHILDREN[record.pid].wait(timeout=15)
        extra: list[str] = []
    else:
        old_log = tmp_path / "old.log"
        store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "old-token"}, "coder")
        store.append("m1", EventType.WORKER_RUNNING,
                     {"spawn_token": "old-token", "log_path": str(old_log), "harness": "claude"}, "coder")
        result_file = tmp_path / "result.json"
        result_file.write_text(json.dumps(payload))
        extra = ["--result-file", str(result_file)]
    code = cli.main(["collect", "--squad-dir", str(store.squad_dir), "--mission-id", "m1", "coder", *extra])
    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    event = next(e for e in reversed(store.events("m1")) if e.event_type is EventType.WORKER_COMPLETE)
    persisted_docs = [json.dumps(event.payload["result"])]
    if source == "log":
        persisted_docs.append((store.squad_dir / "m1" / "results" / "coder.json").read_text())
    for persisted in persisted_docs:
        assert "spawn_token" not in persisted
        assert "provenance_note" not in persisted
        assert "evidence_note" not in persisted
    flags = event.payload["anomaly_flags"]
    paths = {flag["field_path"] for flag in flags}
    assert {
        "spawn_token", "provenance_note", "claims[0].spawn_token",
        "claims[0].evidence.spawn_token", "claims[0].evidence.evidence_note",
    } <= paths
    serialized = json.dumps(flags)
    assert token not in serialized and "b" * 32 not in serialized and "c" * 32 not in serialized


def test_wait_worker_rechecks_exit_on_budget_hit(tmp_path):
    store = new_store(tmp_path)
    script = "import time; time.sleep(0.05)"
    record = spawn.spawn_worker(store, "m1", worker_policy(), "brief", tmp_path,
                                command_override=[sys.executable, "-c", script])
    proc = spawn._CHILDREN[record.pid]

    def slow_budget_check():
        proc.wait(timeout=10)  # worker finishes while budget check is running
        return "budget_exceeded: max_usd 99/1"

    outcome = spawn.wait_worker(record, proc, wall_timeout_s=10, no_output_stall_s=10,
                                poll_interval_s=0.01, budget_check=slow_budget_check,
                                budget_check_interval_s=0.01)
    assert outcome.budget_reason is None
    assert outcome.exit_code == 0


def test_collect_any_rechecks_exit_on_budget_hit(tmp_path, monkeypatch, capsys):
    store = new_store(tmp_path)
    script = f"import time; time.sleep(0.05); print({json.dumps(PASS)!r})"
    record = spawn.spawn_worker(store, "m1", worker_policy(), "brief", tmp_path,
                                command_override=[sys.executable, "-c", script])
    proc = spawn._CHILDREN[record.pid]
    real_check = cli._live_budget_check

    def slow_check(store_, mission_id, cache):
        proc.wait(timeout=10)
        return ("coder", record.spawn_token, "budget_exceeded: max_usd 99/1", 10, 99.0)

    monkeypatch.setattr(cli, "_live_budget_check", slow_check)
    code = cli.main(["collect", "--any", "--squad-dir", str(store.squad_dir), "--mission-id", "m1",
                     "--poll-interval", "0.01", "--timeout", "10"])
    monkeypatch.setattr(cli, "_live_budget_check", real_check)
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["outcome"] == "complete" and out["state"] == "COMPLETED"


def test_collect_single_role_ignores_other_workers_budget_hit(tmp_path, monkeypatch, capsys):
    store = new_store(tmp_path)
    script = f"import time; time.sleep(0.05); print({json.dumps(PASS)!r})"
    record = spawn.spawn_worker(store, "m1", worker_policy(), "brief", tmp_path,
                                command_override=[sys.executable, "-c", script])
    seen: list[str] = []

    def other_culprit(_store, _mission_id, _cache):
        seen.append("checked")
        return ("other", "other-token", "budget_exceeded: max_usd 99/1", 10, 99.0)

    monkeypatch.setattr(cli, "_live_budget_check", other_culprit)
    code = cli.main(["collect", "--squad-dir", str(store.squad_dir), "--mission-id", "m1", "coder",
                     "--poll-interval", "0.01"])
    out = json.loads(capsys.readouterr().out)
    assert seen, "budget check never ran"
    assert code == 0 and out["outcome"] == "complete" and out["state"] == "COMPLETED"


def test_collect_any_rechecks_timeout_before_stop(tmp_path, monkeypatch, capsys):
    store = new_store(tmp_path)
    script = "import time; time.sleep(30)"
    record = spawn.spawn_worker(store, "m1", worker_policy(), "brief", tmp_path,
                                command_override=[sys.executable, "-c", script])
    stopped: list[str] = []
    real_stop = cli.stop_worker
    monkeypatch.setattr(cli, "stop_worker", lambda rec: stopped.append(rec.role) or real_stop(rec))

    def slow_check(_store, _mission_id, _cache):
        time.sleep(0.15)  # push past --timeout 0.05 during budget check
        return ("coder", record.spawn_token, "budget_exceeded: max_usd 99/1", 10, 99.0)

    monkeypatch.setattr(cli, "_live_budget_check", slow_check)
    try:
        code = cli.main(["collect", "--any", "--squad-dir", str(store.squad_dir), "--mission-id", "m1",
                         "--poll-interval", "0.01", "--timeout", "0.05"])
        out = json.loads(capsys.readouterr().out)
        assert code == 0 and out["outcome"] == "timeout"
        assert stopped == []
    finally:
        real_stop(record)


def test_live_pi_usage_counts_compact_turn_end_without_message_end(tmp_path):
    log = tmp_path / "pi.log"
    line = json.dumps({
        "type": "turn_end",
        "message": {"role": "assistant", "content": "hi", "usage": {"input": 42, "cost": {"total": 0.12}}},
    }, separators=(",", ":")) + "\n"
    log.write_text(line)
    cache = spawn.LiveUsageCache()
    assert cache.read(("tok", str(log)), "pi", log) == (42, 0.12)
    _, final_tokens, final_cost = spawn.extract_host_result_and_usage("pi", line)
    assert (final_tokens, final_cost) == (42, 0.12)

