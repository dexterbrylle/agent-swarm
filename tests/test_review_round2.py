"""Regression coverage for the second review round: terminal reuse, abort races, chmod on Linux, leftovers."""

from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, herdr, ownership, spawn
from asw.policy import build_worker_policy
from asw.schema import EventType
from asw.spawn import is_group_alive, mission_state, spawn_worker
from asw.store import LedgerStore
from test_spawn_and_invariants import FakeHerdr

REPO = Path(__file__).resolve().parents[1]
SRC = Path(cli.__file__).resolve().parents[1]
SLEEP = [sys.executable, "-c", "import time; time.sleep(30)"]
CONFIG = {"roles": {"worker": {"provider_family": "openai", "model": "m"}},
          "domains": {"code": {"read_only": True, "capabilities": ["read"]}}}
PASS_RESULT = json.dumps({"role": "coder", "status": "PASS", "summary": "done cleanly",
                          "claims": [], "artifacts": [], "blocked_reason": None})


@pytest.fixture(autouse=True)
def no_real_herdr(monkeypatch):
    monkeypatch.setattr(herdr, "_RUNNER", lambda *a, **k: pytest.fail("real herdr-core called"))
    monkeypatch.delenv("HC_TERMINAL_ID", raising=False)


@pytest.fixture(autouse=True)
def no_leftover_processes():
    spawn._CHILDREN.clear()
    yield
    for pid in list(spawn._CHILDREN):
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            spawn._CHILDREN[pid].wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            pass
    spawn._CHILDREN.clear()


def worker_policy(role="coder"):
    return build_worker_policy(role, "code", "openai", "m", config=CONFIG, role_profile="worker")


def new_store(tmp_path, mission_id="m1"):
    store = LedgerStore.init(tmp_path / "squad")
    store.append(mission_id, EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    return store


def terminal(address, labels, state="live", name="term", rm=True):
    return {"address": address, "labels": dict(labels), "state": state, "pid": None,
            "status": None, "name": name, "rm": rm}


def gone(pgid, timeout=3.0):
    deadline = time.monotonic() + timeout
    while is_group_alive(pgid):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


# --- terminal reuse ---------------------------------------------------------


def test_kill_and_remove_rechecks_labels_before_rm():
    hc = FakeHerdr()
    labels = {"asw.mission": "m1", "asw.role": "coder", "asw.token": "tok"}
    hc.terminals["t1"] = terminal("t1", labels, name="ours")

    class ReuseDuringSettle:
        def __init__(self):
            self.reused = False

        def __call__(self, command, **kwargs):
            if command[1] == "kill" and command[2] == "t1" and not self.reused:
                return FakeHerdr.ok({"address": "t1", "state": "live"})
            if command[1] == "wait" and command[2] == "t1" and not self.reused:
                self.reused = True
                hc.terminals["t1"] = terminal("t1", {"owner": "stranger"}, state="finished", name="stranger")
                return FakeHerdr.fail(3, "not_found")
            return hc(command, **kwargs)

    report = herdr.kill_and_remove_terminal("t1", labels=labels, runner=ReuseDuringSettle())
    assert "t1" in hc.terminals and hc.terminals["t1"]["labels"] == {"owner": "stranger"}
    assert report.get("skipped") == "not this launch's terminal"


def test_kill_and_remove_treats_a_terminal_gone_before_rm_as_removed():
    hc = FakeHerdr()
    labels = {"asw.mission": "m1", "asw.role": "coder", "asw.token": "tok"}
    hc.terminals["t1"] = terminal("t1", labels, name="ours")

    class GoneDuringSettle:
        def __init__(self):
            self.gone = False

        def __call__(self, command, **kwargs):
            if command[1] == "kill" and command[2] == "t1" and not self.gone:
                return FakeHerdr.ok({"address": "t1", "state": "live"})
            if command[1] == "wait" and command[2] == "t1" and not self.gone:
                self.gone = True
                hc.terminals.pop("t1", None)
                return FakeHerdr.ok({"terminal": "t1", "ended": False, "reason": "timeout"})
            return hc(command, **kwargs)

    report = herdr.kill_and_remove_terminal("t1", labels=labels, runner=GoneDuringSettle())
    assert report["killed"] and report["removed"]
    assert "rm" not in hc.verbs()


def test_wait_terminal_treats_reused_address_as_ended_and_keeps_captured_result(tmp_path):
    hc = FakeHerdr()
    hc.screen = PASS_RESULT
    store = new_store(tmp_path)
    record = spawn_worker(store, "m1", worker_policy(), "brief", tmp_path, command_override=["true"],
                          dispatch_mode="herdr-core", herdr_runner=hc)
    stolen = json.dumps({**json.loads(PASS_RESULT), "summary": "stolen from stranger"})

    class ReuseDuringWait:
        def __init__(self):
            self.wait_calls = 0

        def __call__(self, command, **kwargs):
            if command[1] == "wait" and command[2] == "t1":
                self.wait_calls += 1
                if self.wait_calls == 2:
                    hc.terminals["t1"] = terminal("t1", {"owner": "stranger"}, name="stranger-long-job")
                    hc.screen = stolen
                return FakeHerdr.ok({"terminal": "t1", "ended": False, "reason": "timeout"}, 124)
            return hc(command, **kwargs)

    outcome = spawn.wait_worker(record, wall_timeout_s=0.5, no_output_stall_s=10, poll_interval_s=0.01,
                                herdr_runner=ReuseDuringWait())
    assert not outcome.timed_out and not outcome.stalled
    assert record.log_path.read_text() == PASS_RESULT
    assert "stolen from stranger" not in record.log_path.read_text()


def test_collect_with_reused_terminal_and_no_result_records_failure_not_timeout(
    tmp_path, monkeypatch, capsys
):
    hc = FakeHerdr()
    hc.screen = "not a result yet"
    store = new_store(tmp_path)
    spawn_worker(store, "m1", worker_policy(), "brief", tmp_path, command_override=["true"],
                 dispatch_mode="herdr-core", herdr_runner=hc)
    stolen = json.dumps({**json.loads(PASS_RESULT), "summary": "stolen from stranger"})

    class ReuseDuringWait:
        def __init__(self):
            self.wait_calls = 0

        def __call__(self, command, **kwargs):
            if command[1] == "wait" and command[2] == "t1":
                self.wait_calls += 1
                if self.wait_calls == 2:
                    hc.terminals["t1"] = terminal("t1", {"owner": "stranger"}, name="stranger-long-job")
                    hc.screen = stolen
                return FakeHerdr.ok({"terminal": "t1", "ended": False, "reason": "timeout"}, 124)
            return hc(command, **kwargs)

    monkeypatch.setattr(herdr, "_RUNNER", ReuseDuringWait())
    code = cli.main(["collect", "coder", "--wall-timeout", "0.5", "--stall", "10", "--poll-interval", "0.01",
                     "--squad-dir", str(store.squad_dir), "--mission-id", "m1"])
    out = json.loads(capsys.readouterr().out)
    worker = mission_state(store.events("m1")).workers["coder"]
    assert code != 0 and out["state"] == "FAILED" and worker["state"] == "FAILED"
    assert worker["fail_reasons"][-1].startswith("bad_result")


# --- abort during prune -----------------------------------------------------


def test_abort_repeats_cleanup_when_a_worker_spawns_during_prune(tmp_path, monkeypatch):
    repo, squad, trees = tmp_path / "repo", tmp_path / "squad", tmp_path / "trees"
    repo.mkdir()
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run([*git, "commit", "--allow-empty", "-qm", "init"], cwd=repo, check=True)
    cfg = tmp_path / "c.toml"
    domains = "".join((REPO / "agentswarm.toml").read_text(encoding="utf-8").partition("\n[domains.")[1:])
    cfg.write_text(f'[runtime]\nworktree_root = "{trees}"\n'
                   f'[prompts]\nworker_doctrine = "{REPO / "doctrine" / "worker.md"}"\n'
                   '[roles.worker]\nprovider_family = "openai"\nmodel = "m"\n' + domains, encoding="utf-8")
    assert cli.main(["start", "obj", "--done", "d", "--base", str(repo), "--config", str(cfg),
                     "--squad-dir", str(squad), "--mission-id", "m1"]) == 0

    pid_file = tmp_path / "pid_b"
    argv_b = [sys.executable, "-c",
              f"import os, time; open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(60)"]
    spawn_b = (
        "from asw import cli, store\n"
        f"rc = cli.main(['spawn', 'b', 'slice', '--write', '--dispatch', 'headless', "
        f"'--command-json', {json.dumps(argv_b)!r}, '--squad-dir', {str(squad)!r}, '--mission-id', 'm1'])\n"
        "assert rc == 0\n"
        f"store.LedgerStore({str(squad)!r}).append('m1', store.EventType.WORKER_FAIL, {{'reason': 'ended'}}, 'b')\n"
    )
    env = {**os.environ, "PYTHONPATH": str(SRC), "PYTHONDONTWRITEBYTECODE": "1"}
    original = cli._prune_worktrees
    spawned = [False]

    def hook(store_, mission_id):
        result = original(store_, mission_id)
        if not spawned[0]:
            spawned[0] = True
            done = subprocess.run([sys.executable, "-c", spawn_b], cwd=repo, env=env,
                                  capture_output=True, text=True, check=False)
            assert done.returncode == 0, done.stdout + done.stderr
        return result

    monkeypatch.setattr(cli, "_prune_worktrees", hook)
    pid = 0
    try:
        code = cli.main(["reap", "--abort", "--squad-dir", str(squad), "--mission-id", "m1"])
        if pid_file.exists() and pid_file.read_text().strip():
            pid = int(pid_file.read_text().strip())
        assert code == 0
        assert cli.read_current(squad) is None
        assert gone(pid) if pid else True
        assert not (trees / "m1" / "b").exists()
    finally:
        if pid:
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass


# --- chmod without follow_symlinks on Linux --------------------------------


@pytest.mark.parametrize("umask", [0o022, 0o077, 0o777])
def test_ownership_chmod_works_without_follow_symlinks_and_under_any_umask(tmp_path, umask):
    script = (
        "import os, stat, sys\n"
        "from pathlib import Path\n"
        "from asw import ownership\n"
        "real_chmod = os.chmod\n"
        "def strict_chmod(path, mode, *args, **kwargs):\n"
        "    if kwargs.get('follow_symlinks') is False:\n"
        "        raise NotImplementedError('chmod follow_symlinks=False is not supported')\n"
        "    return real_chmod(path, mode, *args, **kwargs)\n"
        "os.chmod = strict_chmod\n"
        "base = Path(sys.argv[1])\n"
        "os.umask(int(sys.argv[2]))\n"
        "with ownership.claimed_directory(base / 'claimed') as owned:\n"
        "    assert stat.S_IMODE(owned.path.stat().st_mode) == 0o700, oct(owned.path.stat().st_mode)\n"
        "with ownership.staged_directory(base / 'bundle') as staging:\n"
        "    assert stat.S_IMODE(staging.stat().st_mode) == 0o700, oct(staging.stat().st_mode)\n"
        "    ownership.publish(staging, base / 'bundle')\n"
        "assert stat.S_IMODE((base / 'bundle').stat().st_mode) == 0o700\n"
        "ownership._restore_empty(base / 'restored', 0o755)\n"
        "assert stat.S_IMODE((base / 'restored').stat().st_mode) == 0o755\n"
        "target = base / 'target'\n"
        "target.mkdir()\n"
        "real_chmod(target, 0o755)\n"
        "link = base / 'link'\n"
        "link.symlink_to(target, target_is_directory=True)\n"
        "try:\n"
        "    with ownership.claimed_directory(link):\n"
        "        raise AssertionError('accepted symlink')\n"
        "except ValueError:\n"
        "    pass\n"
        "assert stat.S_IMODE(target.stat().st_mode) == 0o755\n"
    )
    done = subprocess.run([sys.executable, "-c", script, str(tmp_path), str(umask)],
                          capture_output=True, text=True, timeout=30,
                          env={**os.environ, "PYTHONPATH": str(SRC), "PYTHONDONTWRITEBYTECODE": "1"})
    assert done.returncode == 0, done.stdout + done.stderr


# --- plain collect finishes leftover cleanup --------------------------------


def test_plain_collect_cleans_leftover_process_of_ended_role(tmp_path, capsys):
    store = new_store(tmp_path)
    record = spawn_worker(store, "m1", worker_policy(), "brief", tmp_path, command_override=SLEEP)
    store.append("m1", EventType.WORKER_COMPLETE,
                 {"result": {"role": "coder", "status": "PASS", "summary": "s"}}, "coder")
    assert is_group_alive(record.pgid)
    try:
        code = cli.main(["collect", "coder", "--squad-dir", str(store.squad_dir), "--mission-id", "m1"])
        out = json.loads(capsys.readouterr().out)
        assert code == 0 and out["ok"] is True and out["state"] == "COMPLETED"
        assert gone(record.pgid)
    finally:
        spawn.kill_process_group(record.pgid)


def test_plain_collect_reports_failed_leftover_process_cleanup(tmp_path, capsys, monkeypatch):
    store = new_store(tmp_path)
    record = spawn_worker(store, "m1", worker_policy(), "brief", tmp_path, command_override=SLEEP)
    store.append("m1", EventType.WORKER_COMPLETE,
                 {"result": {"role": "coder", "status": "PASS", "summary": "s"}}, "coder")

    def refuse(events, role=None):
        raise RuntimeError("cannot end leftover process")

    monkeypatch.setattr(cli, "end_processes", refuse)
    try:
        code = cli.main(["collect", "coder", "--squad-dir", str(store.squad_dir), "--mission-id", "m1"])
        out = json.loads(capsys.readouterr().out)
        assert code != 0 and out["ok"] is False and out["state"] == "COMPLETED"
        assert "cannot end leftover process" in out.get("cleanup_error", "")
    finally:
        spawn.kill_process_group(record.pgid)


def test_plain_collect_on_ended_herdr_role_keeps_terminal_error_in_herdr_cleanup(tmp_path, capsys, monkeypatch):
    hc = FakeHerdr()
    store = new_store(tmp_path)
    spawn_worker(store, "m1", worker_policy(), "brief", tmp_path, command_override=["true"],
                 dispatch_mode="herdr-core", herdr_runner=hc)
    store.append("m1", EventType.WORKER_COMPLETE,
                 {"result": {"role": "coder", "status": "PASS", "summary": "s"}}, "coder")
    hc.errors = {"kill": (1, "internal")}
    monkeypatch.setattr(herdr, "_RUNNER", hc)
    code = cli.main(["collect", "coder", "--squad-dir", str(store.squad_dir), "--mission-id", "m1"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["ok"] is True and out["state"] == "COMPLETED"
    assert out["herdr_cleanup"]["error"]
