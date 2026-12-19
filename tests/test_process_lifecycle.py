"""Process lifecycle: write-ahead launch, race reaping, foreign groups, and leftover processes.

Every test uses real short-lived processes and a temporary ledger. No real herdr is called.
"""

from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401

from asw import cli, herdr, resources, spawn
from asw.policy import build_worker_policy, load_config
from asw.schema import EventType
from asw.spawn import is_group_alive, is_pid_alive, mission_state, reap_worker, spawn_worker
from asw.store import LedgerStore

REPO = Path(__file__).resolve().parents[1]
SRC_IN_USE = str(Path(cli.__file__).resolve().parents[1])
CONFIG = load_config(REPO / "agentswarm.toml")
SLEEP = "import time; time.sleep(30)"
EXTRA_PROCS: list[subprocess.Popen] = []
EXTRA_GROUPS: list[int] = []


def python(script: str) -> list[str]:
    return [sys.executable, "-c", script]


@pytest.fixture(autouse=True)
def no_real_herdr(monkeypatch):
    monkeypatch.setattr(herdr, "_RUNNER", lambda *a, **k: pytest.fail("real herdr-core called"))
    monkeypatch.delenv("HC_TERMINAL_ID", raising=False)


@pytest.fixture(autouse=True)
def no_leftover_processes():
    spawn._CHILDREN.clear()
    yield
    for proc in list(EXTRA_PROCS):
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
    for pgid in list(EXTRA_GROUPS):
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
    EXTRA_PROCS.clear()
    EXTRA_GROUPS.clear()
    spawn._CHILDREN.clear()


@pytest.fixture
def mission(tmp_path, capsys):
    squad = tmp_path / "squad"
    flags = ["--mission-id", "m1", "--squad-dir", str(squad)]
    assert cli.main(["start", "o", *flags, "--done", "d", "--base", str(tmp_path)]) == 0
    capsys.readouterr()
    return LedgerStore(squad), flags


def policy(role: str = "scout"):
    return build_worker_policy(role, "codebase_readonly", "anthropic", "sonnet", config=CONFIG)


def start(store, tmp_path, role="scout", script=SLEEP, **kwargs):
    return spawn_worker(store, "m1", policy(role), "brief", tmp_path,
                        command_override=python(script), **kwargs)


def state_of(store):
    return mission_state(store.events("m1"))


def run_json(capsys, *argv):
    code = cli.main([str(a) for a in argv])
    out = capsys.readouterr().out
    return code, json.loads(out) if out.strip() else None


def gone(pgid: int, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while is_group_alive(pgid):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def count(store, kind) -> int:
    return sum(e.event_type is kind for e in store.events("m1"))


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                   cwd=repo, check=True, capture_output=True, text=True)


@pytest.fixture
def git_project(tmp_path, monkeypatch):
    monkeypatch.setattr(resources, "default_doctrine_text", lambda name="worker.md": "doctrine")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "file.txt").write_text("hello\n")
    git(repo, "init", "-q")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "one")
    config = tmp_path / "agentswarm.toml"
    domains = "".join((REPO / "agentswarm.toml").read_text(encoding="utf-8").partition("\n[domains.")[1:])
    config.write_text(
        f'[runtime]\nworktree_root = "{tmp_path / "trees"}"\ndispatch_mode = "headless"\n'
        '[roles.worker]\nprovider_family = "openai"\nmodel = "m"\n' + domains,
        encoding="utf-8",
    )
    monkeypatch.chdir(repo)
    return tmp_path


# --- race losers ------------------------------------------------------------


def test_reap_winner_continues_past_an_unidentifiable_loser(mission, tmp_path, capsys):
    store, flags = mission
    winner = start(store, tmp_path, role="winner")
    good = start(store, tmp_path, role="good")
    unknown = start(store, tmp_path, role="unknown")
    # The live group can no longer be tied to its leader: signalling it would be unsafe.
    store.append("m1", EventType.WORKER_RUNNING,
                 {"pid": unknown.pid + 1, "pgid": unknown.pgid, "pid_start": unknown.pid_start,
                  "spawn_token": unknown.spawn_token}, "unknown")

    code, out = run_json(capsys, "reap", *flags, "--winner", "winner")
    assert code != 0 and out["ok"] is False
    assert out.get("reaped") == ["good"]
    assert [f["role"] for f in out.get("failed", [])] == ["unknown"]
    assert "leader" in out["failed"][0]["reason"].lower()
    assert gone(good.pgid)
    assert is_group_alive(unknown.pgid) and is_group_alive(winner.pgid)
    states = state_of(store).workers
    assert [states[r]["state"] for r in ("good", "unknown", "winner")] == ["REAPED", "RUNNING", "RUNNING"]
    assert [(e.role, e.payload["reason"]) for e in store.events("m1")
            if e.event_type is EventType.WORKER_REAP] == [("good", "race_loser")]


def test_reap_winner_continues_past_a_loser_that_cannot_be_reaped_and_retry_finishes(
    mission, tmp_path, capsys, monkeypatch
):
    store, flags = mission
    winner = start(store, tmp_path, role="winner")
    good = start(store, tmp_path, role="good")
    stubborn = start(store, tmp_path, role="stubborn")
    real_kill = spawn.kill_process_group

    def fail_stubborn(pgid, *args, **kwargs):
        if pgid == stubborn.pgid:
            raise RuntimeError("could not signal sk-ant-api03-" + "A" * 40)
        return real_kill(pgid, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(spawn, "kill_process_group", fail_stubborn)
        code, out = run_json(capsys, "reap", *flags, "--winner", "winner")
    assert code != 0 and out["ok"] is False
    assert out.get("reaped") == ["good"]
    assert out.get("terminated") == ["good"]
    assert [f["role"] for f in out.get("failed", [])] == ["stubborn"]
    reason = out["failed"][0]["reason"]
    assert "could not signal" in reason and "sk-ant-" not in reason and "[REDACTED" in reason
    assert gone(good.pgid)
    assert is_group_alive(stubborn.pgid) and is_group_alive(winner.pgid)

    code, out = run_json(capsys, "reap", *flags, "--winner", "winner")
    assert code == 0 and out["ok"] is True and "failed" not in out
    assert out["reaped"] == ["stubborn"] and out["terminated"] == ["stubborn"]
    assert out["winner"] == "winner" and out["reason"] == "race_loser"
    assert gone(stubborn.pgid) and is_group_alive(winner.pgid)
    assert state_of(store).workers["stubborn"]["state"] == "REAPED"


def test_reap_winner_continues_when_one_loser_cannot_be_recorded_and_retry_finishes(
    mission, tmp_path, capsys, monkeypatch
):
    store, flags = mission
    winner = start(store, tmp_path, role="winner")
    good = start(store, tmp_path, role="good")
    unlucky = start(store, tmp_path, role="unlucky")
    real = cli.reap_worker
    failed_once = [True]

    def flaky(store_, mission_id, role, reason, **kwargs):
        if role == "unlucky" and failed_once[0]:
            failed_once[0] = False
            raise RuntimeError("could not record the reap")
        return real(store_, mission_id, role, reason, **kwargs)

    monkeypatch.setattr(cli, "reap_worker", flaky)
    code, out = run_json(capsys, "reap", *flags, "--winner", "winner")
    assert code != 0 and out["ok"] is False
    assert out.get("reaped") == ["good"]
    assert [f["role"] for f in out.get("failed", [])] == ["unlucky"]
    assert "could not record" in out["failed"][0]["reason"]
    assert gone(good.pgid) and gone(unlucky.pgid) and is_group_alive(winner.pgid)
    assert state_of(store).workers["unlucky"]["state"] == "RUNNING"

    code, out = run_json(capsys, "reap", *flags, "--winner", "winner")
    assert code == 0 and out["ok"] is True and out["reaped"] == ["unlucky"]
    assert state_of(store).workers["unlucky"]["state"] == "REAPED"
    assert is_group_alive(winner.pgid)


# --- spawn killed before RUNNING is committed -------------------------------

SPAWN_WRAPPER = r'''
import json, sys
sys.path.insert(0, sys.argv[1])
from asw import cli, spawn
real = spawn._process_info
def hook(pid):
    sys.stdout.write(json.dumps({"filter_pid": pid}) + "\n")
    sys.stdout.flush()
    sys.stdin.buffer.read()
    return real(pid)
spawn._process_info = hook
raise SystemExit(cli.main(json.loads(sys.argv[2])))
'''


def test_spawn_killed_after_launch_before_running_commit_runs_nothing(mission, tmp_path, capsys):
    store, flags = mission
    work = tmp_path / "work"
    work.mkdir()
    marker = tmp_path / "worker-ran"
    worker_script = f"import pathlib, time; pathlib.Path({str(marker)!r}).write_text('ran'); time.sleep(30)"
    argv = ["spawn", "scout", "brief", *flags, "--work-dir", str(work),
            "--config", str(REPO / "agentswarm.toml"),
            "--command-json", json.dumps(python(worker_script))]
    proc = subprocess.Popen(
        [sys.executable, "-c", SPAWN_WRAPPER, SRC_IN_USE, json.dumps(argv)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    EXTRA_PROCS.append(proc)
    try:
        ready, _, _ = select.select([proc.stdout], [], [], 15)
        assert ready, "spawn wrapper never reached the launch hook"
        line = proc.stdout.readline()
        filter_pid = json.loads(line)["filter_pid"]
        EXTRA_GROUPS.append(filter_pid)
        proc.kill()
        proc.wait(timeout=10)
        # The filter held the process group: with no secrets it must exit without starting the worker.
        assert gone(filter_pid, timeout=5), "the launched filter survived its launcher"
        assert not marker.exists(), "the worker command ran although RUNNING was never committed"
        assert state_of(store).workers["scout"]["state"] == "SPAWNING"
        assert count(store, EventType.WORKER_RUNNING) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        if "filter_pid" in locals() and is_group_alive(filter_pid):
            os.killpg(filter_pid, signal.SIGKILL)


# --- RUNNING committed while reap is between look and write -----------------


def test_running_committed_during_reap_is_ended_and_reaped_once(mission, tmp_path, monkeypatch):
    store, _ = mission
    paused, release_spawn = threading.Event(), threading.Event()
    reap_at_gate, allow_reap = threading.Event(), threading.Event()
    real_info = spawn._process_info
    real_tx = LedgerStore.transaction
    first = [True]

    def blocked_info(pid):
        if first[0]:
            first[0] = False
            paused.set()
            assert release_spawn.wait(10)
        return real_info(pid)

    def gated_transaction(self):
        if threading.current_thread().name == "reap-thread" and not reap_at_gate.is_set():
            reap_at_gate.set()
            assert allow_reap.wait(10)
        return real_tx(self)

    monkeypatch.setattr(spawn, "_process_info", blocked_info)
    monkeypatch.setattr(LedgerStore, "transaction", gated_transaction)
    spawned: dict = {}

    def spawn_it():
        try:
            spawned["record"] = start(store, tmp_path, role="racer")
        except BaseException as exc:  # pragma: no cover - surfaced by the assertion below
            spawned["error"] = exc

    spawn_thread = threading.Thread(target=spawn_it, name="spawn-thread")
    spawn_thread.start()
    assert paused.wait(10)
    reap_errors: list[BaseException] = []

    def reap_it():
        try:
            reap_worker(store, "m1", "racer", "raced")
        except BaseException as exc:  # pragma: no cover - surfaced by the assertion below
            reap_errors.append(exc)

    reap_thread = threading.Thread(target=reap_it, name="reap-thread")
    reap_thread.start()
    assert reap_at_gate.wait(10)
    release_spawn.set()
    spawn_thread.join(10)
    assert not spawn_thread.is_alive() and "error" not in spawned
    assert state_of(store).workers["racer"]["state"] == "RUNNING"
    allow_reap.set()
    reap_thread.join(10)
    assert not reap_thread.is_alive() and reap_errors == []

    record = spawned["record"]
    assert gone(record.pgid)
    assert state_of(store).workers["racer"]["state"] == "REAPED"
    assert count(store, EventType.WORKER_REAP) == 1


# --- recorded as ended, process still runs ----------------------------------


@pytest.mark.parametrize("mode", ["fail", "result"])
def test_collect_recording_an_outcome_ends_a_leftover_process(mission, tmp_path, capsys, mode):
    store, flags = mission
    record = start(store, tmp_path, role="scout")
    if mode == "fail":
        argv = ["collect", *flags, "scout", "--fail", "lead gave up"]
        expected = "FAILED"
    else:
        result = tmp_path / "result.json"
        result.write_text(json.dumps({"role": "scout", "status": "PASS", "summary": "s"}))
        argv = ["collect", *flags, "scout", "--result-file", str(result)]
        expected = "COMPLETED"
    code, out = run_json(capsys, *argv)
    assert code == 0 and out["state"] == expected
    assert gone(record.pgid)


def test_abort_ends_a_leftover_process_of_a_recorded_ended_worker(mission, tmp_path, capsys):
    store, flags = mission
    record = start(store, tmp_path, role="scout")
    store.append("m1", EventType.WORKER_COMPLETE,
                 {"result": {"role": "scout", "status": "PASS", "summary": "s"}}, "scout")
    code, out = run_json(capsys, "reap", *flags, "--abort")
    assert code == 0 and gone(record.pgid)
    assert state_of(store).workers["scout"]["state"] == "COMPLETED"


def _spawn_managed(project: Path, squad: Path, capsys):
    config = project / "agentswarm.toml"
    assert cli.main(["start", "o", "--done", "d", "--squad-dir", str(squad), "--mission-id", "m1",
                     "--config", str(config)]) == 0
    capsys.readouterr()
    code, out = run_json(capsys, "spawn", "coder", "fix", "--write", "--squad-dir", str(squad),
                         "--mission-id", "m1", "--command-json", json.dumps(python(SLEEP)))
    assert code == 0, out
    return LedgerStore(squad), out["spawn"], Path(out["work_dir"])


def test_finish_blocks_g1_for_a_live_ended_worker_and_prune_spares_its_worktree(git_project, capsys):
    project = git_project
    store, record, tree = _spawn_managed(project, project / "squad", capsys)
    store.append("m1", EventType.WORKER_COMPLETE,
                 {"result": {"role": "coder", "status": "PASS", "summary": "s"}}, "coder")

    code, out = run_json(capsys, "finish", "--squad-dir", str(project / "squad"), "--mission-id", "m1")
    assert code != 0 and out["gate_results"]["G1"]["passed"] is False
    assert record["pid"] in out["gate_results"]["G1"]["live_pids"]
    assert tree.is_dir() and is_group_alive(record["pgid"])

    # A repeated finish over a mission already marked finished still must not remove a live worktree.
    store.append("m1", EventType.MISSION_FINISH, {"status": "FINISHED", "gate_results": {}})
    code, out = run_json(capsys, "finish", "--squad-dir", str(project / "squad"), "--mission-id", "m1")
    assert code == 0 and str(tree) not in out.get("pruned", [])
    assert tree.is_dir() and is_group_alive(record["pgid"])


def test_respawn_refuses_a_live_ended_process_then_works_after_reap(git_project, capsys):
    project = git_project
    squad = project / "squad"
    store, first, tree = _spawn_managed(project, squad, capsys)
    store.append("m1", EventType.WORKER_COMPLETE,
                 {"result": {"role": "coder", "status": "PASS", "summary": "s"}}, "coder")

    code, out = run_json(capsys, "spawn", "coder", "fix", "--write", "--squad-dir", str(squad),
                         "--mission-id", "m1", "--command-json", json.dumps(python(SLEEP)))
    assert code != 0 and out["ok"] is False
    assert "asw reap --role coder" in out.get("message", "")
    assert is_group_alive(first["pid"]) and tree.is_dir()

    code, out = run_json(capsys, "reap", "--role", "coder", "--squad-dir", str(squad), "--mission-id", "m1")
    assert code == 0 and gone(first["pgid"])
    code, out = run_json(capsys, "spawn", "coder", "fix", "--write", "--squad-dir", str(squad),
                         "--mission-id", "m1", "--command-json", json.dumps(python(SLEEP)))
    assert code == 0 and Path(out["work_dir"]).is_dir() and is_group_alive(out["spawn"]["pgid"])


# --- foreign process groups -------------------------------------------------


def _foreign_group():
    env = {key: value for key, value in os.environ.items() if key != "ASW_SPAWN_TOKEN"}
    proc = subprocess.Popen(python(SLEEP), start_new_session=True, env=env)
    EXTRA_PROCS.append(proc)
    return proc


def _record_group(store, role: str, pid: int, token: str) -> None:
    store.append("m1", EventType.WORKER_SPAWNING,
                 {"spawn_token": token, "dispatch_mode": "headless"}, role)
    store.append("m1", EventType.WORKER_RUNNING,
                 {"pid": pid, "pgid": pid, "spawn_token": token}, role)


def test_foreign_group_is_never_signalled_or_counted_alive(mission, tmp_path, capsys):
    store, flags = mission
    foreign = _foreign_group()
    token = "our-launch-token"
    _record_group(store, "other", foreign.pid, token)

    code, out = run_json(capsys, "collect", *flags, "other", "--no-block")
    assert code == 0 and out["alive"] is False and foreign.poll() is None
    code, out = run_json(capsys, "status", *flags)
    assert code == 0 and foreign.poll() is None

    code, out = run_json(capsys, "reap", *flags, "--role", "other")
    assert code == 0 and foreign.poll() is None
    assert state_of(store).workers["other"]["state"] == "REAPED"

    # The same recorded process group with our token and a dead leader is ours and is ended.
    orphan_token = "our-orphan-token"
    leader = subprocess.Popen(
        python("import subprocess, sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])"),
        start_new_session=True, env={**os.environ, "ASW_SPAWN_TOKEN": orphan_token},
    )
    EXTRA_PROCS.append(leader)
    leader.wait(timeout=10)
    pgid = leader.pid
    EXTRA_GROUPS.append(pgid)
    deadline = time.monotonic() + 5
    while not is_group_alive(pgid):
        assert time.monotonic() < deadline
        time.sleep(0.01)
    _record_group(store, "orphan", pgid, orphan_token)
    code, out = run_json(capsys, "reap", *flags, "--role", "orphan")
    assert code == 0 and gone(pgid)
    assert state_of(store).workers["orphan"]["state"] == "REAPED"


def test_abort_never_signals_or_counts_a_foreign_group(mission, tmp_path, capsys):
    store, flags = mission
    foreign = _foreign_group()
    _record_group(store, "other", foreign.pid, "our-launch-token")
    code, out = run_json(capsys, "reap", *flags, "--abort")
    assert code == 0 and foreign.poll() is None
    assert state_of(store).workers["other"]["state"] == "REAPED"


def test_finish_g1_does_not_count_a_foreign_group(mission, tmp_path, capsys):
    store, flags = mission
    foreign = _foreign_group()
    _record_group(store, "other", foreign.pid, "our-launch-token")
    store.append("m1", EventType.WORKER_FAIL, {"reason": "done"}, "other")
    code, out = run_json(capsys, "finish", *flags)
    assert code == 0 and out["gate_results"]["G1"]["passed"] is True
    assert out["gate_results"]["G1"]["live_pids"] == []
    assert foreign.poll() is None


# --- herdr address reuse ----------------------------------------------------


class ReuseHerdr:
    """Fake herdr runner; on the first kill it gives another mission the next address."""

    from test_spawn_and_invariants import FakeHerdr as _Fake

    def __init__(self):
        self.fake = self._Fake()
        self.reuse = None

    def __getattr__(self, name):
        return getattr(self.fake, name)

    def __call__(self, command, **kwargs):
        result = self.fake(command, **kwargs)
        if self.reuse and command[1] == "kill" and command[2] == self.reuse["first"]:
            # The next terminal disappeared while the first was killed; herdr reused its address.
            second = self.reuse["second"]
            self.fake.terminals[second] = {
                "address": second, "labels": dict(self.reuse["foreign_labels"]),
                "state": "live", "pid": None, "status": None, "name": "foreign", "rm": True,
            }
        return result


def test_herdr_address_reuse_between_kills_leaves_the_foreign_terminal_alone(mission, tmp_path, monkeypatch,
                                                                             capsys):
    store, flags = mission
    runner = ReuseHerdr()
    monkeypatch.setattr(herdr, "_RUNNER", runner)
    monkeypatch.setattr(herdr, "is_herdr_core_available", lambda env=None: True)
    first = spawn_worker(store, "m1", policy("alpha"), "brief", tmp_path, command_override=["true"],
                         dispatch_mode="herdr-core", herdr_runner=runner)
    store.append("m1", EventType.WORKER_FAIL, {"reason": "done"}, "alpha")
    second = spawn_worker(store, "m1", policy("beta"), "brief", tmp_path, command_override=["true"],
                          dispatch_mode="herdr-core", herdr_runner=runner)
    store.append("m1", EventType.WORKER_FAIL, {"reason": "done"}, "beta")
    assert set(runner.terminals) == {first.terminal_id, second.terminal_id}
    runner.reuse = {
        "first": first.terminal_id, "second": second.terminal_id,
        "foreign_labels": {"asw.mission": "m2", "asw.role": "other", "asw.token": "foreign-token"},
    }
    runner.calls.clear()

    code, out = run_json(capsys, "reap", *flags, "--abort")
    assert code == 0, out
    assert second.terminal_id in runner.terminals
    assert runner.terminals[second.terminal_id]["labels"]["asw.mission"] == "m2"
    assert ["kill", second.terminal_id, "--json"] not in runner.calls
