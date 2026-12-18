"""PR #1 process-ownership, stale-collector, terminal-label and capture-cleanup regressions."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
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
