"""Proof tests for I2 (write-ahead spawn, live-process G1) and I9 (bounded termination).

No test launches a real harness: every spawn runs ``sys.executable``.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from asq import cli, spawn
from asq.policy import build_worker_policy, compile_harness_guard, load_config
from asq.schema import BudgetConfig, EventType, MissionState
from asq.store import LedgerStore
from asq.spawn import (
    BudgetExceededError,
    PremiseStopError,
    SimulatedCrashBeforeExec,
    build_headless_command,
    check_budgets_before_spawn,
    check_g1_liveness,
    is_group_alive,
    is_pid_alive,
    kill_process_group,
    mission_state,
    reap_worker,
    spawn_worker,
    terminate_losers,
    wait_worker,
)

REPO = Path(__file__).resolve().parents[1]
CONFIG = load_config(REPO / "agentsquad.toml")
SLEEP = "import time; time.sleep(30)"
# Each starts a grandchild in the same group, to show that no orphan survives.
CHILD = "import subprocess, sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
SILENT = CHILD + "import time; time.sleep(30)"
TICKING = CHILD + "import time; [(print('tick', flush=True), time.sleep(0.05)) for _ in range(600)]"


def python(script: str) -> list[str]:
    return [sys.executable, "-c", script]


@pytest.fixture(autouse=True)
def no_leftover_processes():
    """Kill and reap everything a test spawned, even when it fails."""
    spawn._CHILDREN.clear()
    yield
    for pid, proc in list(spawn._CHILDREN.items()):
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        proc.wait(timeout=10)
    spawn._CHILDREN.clear()


@pytest.fixture
def mission(tmp_path, capsys):
    squad = tmp_path / "squad"
    flags = ["--mission-id", "m1", "--squad-dir", str(squad)]
    assert cli.main(["init", *flags, "--objective", "o", "--done", "d"]) == 0
    capsys.readouterr()
    return LedgerStore(squad), flags


def policy(role: str = "scout", provider: str = "anthropic", model: str = "sonnet"):
    return build_worker_policy(role, "codebase_readonly", provider, model, config=CONFIG)


def start(store, tmp_path, role="scout", script=SLEEP, **kwargs):
    return spawn_worker(store, "m1", policy(role), "brief", tmp_path, command_override=python(script), **kwargs)


def state_of(store) -> MissionState:
    return mission_state(store.events("m1"))


def run_json(capsys, *argv):
    code = cli.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


def count(store, kind) -> int:
    return sum(e.event_type is kind for e in store.events("m1"))


def gone(pgid: int, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while is_group_alive(pgid):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def complete(store, role, **extra):
    result = {"role": role, "status": "PASS", "summary": "s", **extra}
    store.append("m1", EventType.WORKER_COMPLETE, {"result": result}, role)


# --- I2 ---------------------------------------------------------------------


def test_i2_crash_before_exec_leaves_spawning_row_that_blocks_finish(mission, tmp_path, capsys, monkeypatch):
    store, flags = mission
    with monkeypatch.context() as patched:
        patched.setattr(spawn.subprocess, "Popen", lambda *a, **k: pytest.fail("nothing may be launched"))
        with pytest.raises(SimulatedCrashBeforeExec):
            start(store, tmp_path, inject_crash_before_exec=True)

    worker = state_of(store).workers["scout"]
    assert worker["state"] == "SPAWNING" and worker["details"]["spawn_token"]
    code, out = run_json(capsys, "finish", *flags)
    assert code == 1 and out["gate_results"]["G1"]["active_workers"] == ["scout"]
    code, out = run_json(capsys, "wait", *flags, "--role", "scout")
    assert code == 1 and out["launched"] is False

    reap_worker(store, "m1", "scout", "crashed before exec")
    assert check_g1_liveness(state_of(store))["passed"]
    assert run_json(capsys, "finish", *flags)[0] == 0


def test_i2_spawning_is_committed_before_exec(mission, tmp_path, monkeypatch):
    store, _ = mission
    seen = []
    real = subprocess.Popen

    def observe(command, *args, **kwargs):
        if kwargs.get("start_new_session"):
            seen.append(state_of(store).workers["scout"]["state"])
            assert kwargs["stdin"] is subprocess.DEVNULL
        return real(command, *args, **kwargs)

    monkeypatch.setattr(spawn.subprocess, "Popen", observe)
    record = start(store, tmp_path)
    assert seen == ["SPAWNING"]
    details = state_of(store).workers["scout"]["details"]
    assert (details["pid"], details["pgid"]) == (record.pid, record.pid)
    assert details["spawn_token"] == record.spawn_token and details["pid_start"]
    assert os.getpgid(record.pid) == record.pid != os.getpgrp()


def test_i2_spawn_files_environment_and_grade(mission, tmp_path):
    store, _ = mission
    script = "import os, json; print(json.dumps({k: os.environ.get(k) for k in " \
             "['ASQ_MISSION_ID', 'ASQ_ROLE', 'ASQ_SPAWN_TOKEN', 'PORT_OFFSET', 'TMPDIR', 'PATH']}))"
    record = start(store, tmp_path, script=script, slot_index=3)
    assert wait_worker(record).exit_code == 0
    env = json.loads(record.log_path.read_text())
    assert env["ASQ_MISSION_ID"] == "m1" and env["ASQ_ROLE"] == "scout"
    assert env["ASQ_SPAWN_TOKEN"] == record.spawn_token and env["PORT_OFFSET"] == "300"
    assert env["PATH"] and Path(env["TMPDIR"]).is_dir()
    mission_dir = (store.squad_dir / "m1").resolve()
    assert record.prompt_path == mission_dir / "briefs" / "scout.md"
    assert record.prompt_path.read_text() == "brief"
    assert record.log_path.parent == mission_dir / "logs"
    assert not (store.squad_dir / "briefs").exists()
    assert state_of(store).workers["scout"]["details"]["enforcement_grade"] == "ADVISORY"


def test_i2_failed_launch_records_worker_fail(mission, tmp_path):
    store, _ = mission
    with pytest.raises(OSError):
        spawn_worker(store, "m1", policy(), "brief", tmp_path, command_override=["/no/such/binary"])
    worker = state_of(store).workers["scout"]
    assert worker["state"] == "FAILED" and worker["fail_reasons"][0].startswith("launch_failed:")


def test_i2_process_killed_if_reaped_during_launch(mission, tmp_path, monkeypatch):
    store, _ = mission
    real = subprocess.Popen

    def reap_then_launch(command, *args, **kwargs):
        if kwargs.get("start_new_session"):
            reap_worker(store, "m1", "scout", "raced")
        return real(command, *args, **kwargs)

    monkeypatch.setattr(spawn.subprocess, "Popen", reap_then_launch)
    with pytest.raises(RuntimeError, match="during launch"):
        start(store, tmp_path)
    (pid,) = spawn._CHILDREN
    assert gone(pid) and state_of(store).workers["scout"]["state"] == "REAPED"


def test_i2_reap_does_not_mark_a_newer_attempt(mission, tmp_path, monkeypatch):
    store, _ = mission
    start(store, tmp_path)
    store.append("m1", EventType.WORKER_FAIL, {"reason": "gave up"}, "scout")
    real = spawn.kill_process_group

    def respawn_during_kill(pgid, grace_s=0.5):
        real(pgid, grace_s)
        store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "newer"}, "scout")

    monkeypatch.setattr(spawn, "kill_process_group", respawn_during_kill)
    with pytest.raises(RuntimeError, match="respawned during reap"):
        reap_worker(store, "m1", "scout", "stale")
    assert count(store, EventType.WORKER_REAP) == 0
    assert state_of(store).workers["scout"]["state"] == "SPAWNING"


def test_i2_active_role_cannot_be_spawned_twice(mission, tmp_path):
    store, _ = mission
    start(store, tmp_path)
    with pytest.raises(ValueError, match="already active"):
        start(store, tmp_path)
    assert count(store, EventType.WORKER_SPAWNING) == 1


def test_i2_case_colliding_role_cannot_overwrite_a_brief(mission, tmp_path):
    store, _ = mission
    record = start(store, tmp_path, role="Scout")
    with pytest.raises(ValueError, match="differs only by case"):
        start(store, tmp_path, role="scout")
    assert record.prompt_path.name == "Scout.md" and count(store, EventType.WORKER_SPAWNING) == 1


def test_i2_live_orphan_pid_blocks_g1_until_killed(mission, tmp_path, capsys):
    store, flags = mission
    record = start(store, tmp_path)
    complete(store, "scout")  # ledger says done; the process is still running
    code, out = run_json(capsys, "finish", *flags)
    gate = out["gate_results"]["G1"]
    assert code == 1 and gate["active_workers"] == [] and gate["live_pids"] == [record.pid]

    kill_process_group(record.pgid)
    assert check_g1_liveness(state_of(store))["passed"]
    assert run_json(capsys, "finish", *flags)[0] == 0


def test_i2_children_outliving_their_leader_block_g1(mission, tmp_path):
    store, _ = mission
    record = start(store, tmp_path, script=CHILD)  # leader exits at once
    spawn._CHILDREN[record.pid].wait(timeout=10)
    complete(store, "scout")
    assert not is_pid_alive(record.pid) and is_group_alive(record.pgid)
    assert check_g1_liveness(state_of(store))["live_pids"] == [record.pid]
    reap_worker(store, "m1", "scout", "orphans")
    assert gone(record.pgid) and check_g1_liveness(state_of(store))["passed"]


def test_i2_earlier_attempt_still_running_blocks_finish(mission, tmp_path, capsys):
    store, flags = mission
    first = start(store, tmp_path)
    store.append("m1", EventType.WORKER_FAIL, {"reason": "gave up"}, "scout")
    second = start(store, tmp_path, script="pass")
    wait_worker(second)
    complete(store, "scout")
    code, out = run_json(capsys, "finish", *flags)
    assert code == 1 and out["gate_results"]["G1"]["live_pids"] == [first.pid]
    reap_worker(store, "m1", "scout", "stale attempt")
    assert gone(first.pgid) and run_json(capsys, "finish", *flags)[0] == 0


def test_i2_recycled_pid_is_neither_blocking_nor_killed(mission):
    store, _ = mission
    bystander = subprocess.Popen(python(SLEEP), start_new_session=True)
    try:
        store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "t"}, "scout")
        store.append("m1", EventType.WORKER_RUNNING,
                     {"pid": bystander.pid, "pgid": bystander.pid, "pid_start": "Thu Jan  1 00:00:00 1970"},
                     "scout")
        reap_worker(store, "m1", "scout", "stale row")
        assert bystander.poll() is None
        assert check_g1_liveness(state_of(store))["passed"]
    finally:
        bystander.kill()
        bystander.wait()


def test_i2_g1_injected_liveness_and_herdr_roles():
    state = MissionState("m1", "o", "d", "investigate")
    state.workers["a"] = {"state": "COMPLETED", "details": {"pid": 4242}}
    assert check_g1_liveness(state, is_alive_fn=lambda pid: False)["passed"]
    assert check_g1_liveness(state, is_alive_fn=lambda pid: True)["live_pids"] == [4242]
    gate = check_g1_liveness(state, is_alive_fn=lambda pid: False, herdr_working_roles_fn=lambda: {"b"})
    assert not gate["passed"] and gate["herdr_working"] == ["b"]


def test_is_pid_alive_edge_cases(monkeypatch):
    assert is_pid_alive(os.getpid())
    assert not is_pid_alive(0) and not is_pid_alive(-1)
    for error, expected in ((ProcessLookupError, False), (PermissionError, True)):
        def raise_error(pid, signum, error=error):
            raise error
        monkeypatch.setattr(spawn.os, "kill", raise_error)
        assert is_pid_alive(12345) is expected


@pytest.mark.parametrize("pgid", [0, 1, -5, None])
def test_kill_refuses_dangerous_groups(monkeypatch, pgid):
    monkeypatch.setattr(spawn.os, "killpg", lambda *a: pytest.fail("must not signal"))
    for target in (pgid, os.getpgrp()):
        with pytest.raises(ValueError, match="Refusing"):
            kill_process_group(target)


def test_kill_escalates_to_sigkill(mission, tmp_path):
    store, _ = mission
    script = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('up', flush=True); time.sleep(30)"
    record = start(store, tmp_path, script=script)
    deadline = time.monotonic() + 10
    while b"up" not in record.log_path.read_bytes():
        assert time.monotonic() < deadline
        time.sleep(0.01)
    kill_process_group(record.pgid, grace_s=0.1)
    assert gone(record.pgid)
    assert spawn._CHILDREN[record.pid].returncode == -signal.SIGKILL


# --- I9 budgets -------------------------------------------------------------


@pytest.mark.parametrize(
    "budget, spent, message",
    [
        ({"max_spawns": 1}, {}, "max_spawns"),
        ({"max_usd": 1.0}, {"cost_usd": 1.0}, "max_usd"),
        ({"max_tokens": 100}, {"tokens_used": 100}, "max_tokens"),
    ],
)
def test_i9_exhausted_budget_blocks_before_spawning(mission, tmp_path, monkeypatch, budget, spent, message):
    store, _ = mission
    store.append("m1", EventType.MISSION_PLAN, {"budget": budget})
    store.append("m1", EventType.WORKER_SPAWNING, {}, "first")
    complete(store, "first", **spent)
    monkeypatch.setattr(spawn.subprocess, "Popen", lambda *a, **k: pytest.fail("must not launch"))
    with pytest.raises(BudgetExceededError, match=message):
        start(store, tmp_path)
    assert count(store, EventType.WORKER_SPAWNING) == 1
    assert not (store.squad_dir / "m1" / "briefs").exists()


def test_i9_spend_accumulates_across_retries(mission, tmp_path):
    store, _ = mission
    store.append("m1", EventType.MISSION_PLAN, {"budget": {"max_usd": 1.0}})
    for _ in range(2):
        store.append("m1", EventType.WORKER_SPAWNING, {}, "scout")
        complete(store, "scout", cost_usd=0.6)
    with pytest.raises(BudgetExceededError, match="max_usd"):
        start(store, tmp_path, role="other")


def test_i9_wave_limit():
    state = MissionState("m1", "o", "d", "investigate", wave=3, budget=BudgetConfig(max_waves=2))
    with pytest.raises(BudgetExceededError, match="max_waves"):
        check_budgets_before_spawn(state, "a")


def test_i9_two_failures_stop_the_third_spawn_even_with_different_messages(mission, tmp_path):
    store, _ = mission
    for reason in ("tests: timeout after 30s", "tests: assertion error on line 9"):
        record = start(store, tmp_path, script="pass")
        wait_worker(record)
        store.append("m1", EventType.WORKER_FAIL, {"reason": reason}, "scout")
    with pytest.raises(PremiseStopError, match="Attack the Premise"):
        start(store, tmp_path)
    assert count(store, EventType.WORKER_SPAWNING) == 2
    state = state_of(store)
    with pytest.raises(PremiseStopError, match="on gate tests"):
        check_budgets_before_spawn(state, "scout", gate="tests")
    check_budgets_before_spawn(state, "scout", gate="lint")
    check_budgets_before_spawn(state, "other")


# --- I9 watchdogs -----------------------------------------------------------


def test_i9_wall_timeout_kills_the_whole_group(mission, tmp_path):
    store, _ = mission
    record = start(store, tmp_path, script=TICKING)
    outcome = wait_worker(record, wall_timeout_s=0.3, no_output_stall_s=30)
    assert outcome.timed_out and not outcome.stalled and outcome.elapsed_s < 5
    assert outcome.exit_code is not None and outcome.exit_code < 0
    assert gone(record.pgid)


def test_i9_silent_worker_is_killed_as_stalled(mission, tmp_path):
    store, _ = mission
    record = start(store, tmp_path, script=SILENT)
    outcome = wait_worker(record, wall_timeout_s=30, no_output_stall_s=0.25)
    assert outcome.stalled and not outcome.timed_out and outcome.elapsed_s < 5
    assert gone(record.pgid)


def test_i9_output_keeps_the_stall_timer_from_firing(mission, tmp_path):
    store, _ = mission
    script = "import time; [(print('tick', flush=True), time.sleep(0.1)) for _ in range(8)]"
    outcome = wait_worker(start(store, tmp_path, script=script), wall_timeout_s=30, no_output_stall_s=0.5)
    assert (outcome.exit_code, outcome.stalled, outcome.timed_out) == (0, False, False)


def test_i9_normal_exit_leaves_no_orphans(mission, tmp_path):
    store, _ = mission
    record = start(store, tmp_path, script=CHILD)
    assert wait_worker(record).exit_code == 0
    assert gone(record.pgid)


def test_race_mode_terminates_only_losers(mission, tmp_path):
    store, _ = mission
    winner = start(store, tmp_path, role="winner")
    loser = start(store, tmp_path, role="loser", script=SILENT)
    began = time.monotonic()
    assert terminate_losers([winner, loser], "winner") == ["loser"]
    assert time.monotonic() - began < 5
    assert gone(loser.pgid) and is_pid_alive(winner.pid)
    assert terminate_losers([winner, loser], "winner") == []


# --- harness commands -------------------------------------------------------


@pytest.mark.parametrize(
    "provider, model, head, guard_flag",
    [
        ("anthropic", "sonnet", ["claude", "-p", "--output-format", "stream-json"], "--allowedTools"),
        ("openai", "codex", ["codex", "exec", "--json"], "--sandbox"),
        ("deepseek", "deepseek-v4", ["pi", "-p", "--mode", "json", "--no-session"], "-e"),
        ("google", "gemini-flash", ["agy", "-p", "--output-format", "stream-json"], "--settings"),
    ],
)
def test_headless_commands(tmp_path, provider, model, head, guard_flag):
    worker = policy("scout", provider, model)
    guard = compile_harness_guard(worker, tmp_path)
    command = build_headless_command(worker, guard, tmp_path / "brief.md")
    expected = [*head, *guard.cli_flags, "--model", model, f"Read and execute {tmp_path / 'brief.md'}"]
    assert command == expected and guard_flag in guard.cli_flags


# --- CLI --------------------------------------------------------------------


def spawn_args(flags, tmp_path, script, role="scout"):
    return ["spawn", *flags, "--role", role, "--slice", "look around", "--work-dir", str(tmp_path),
            "--config", str(REPO / "agentsquad.toml"), "--command-json", json.dumps(python(script))]


def test_cli_plan_records_pairs_budget_and_checklist(mission, capsys):
    store, flags = mission
    config = ["--config", str(REPO / "agentsquad.toml")]
    code, _ = run_json(capsys, "plan", *flags, *config, "--pair", "anthropic:deepseek",
                       "--max-spawns", "3", "--checklist", "repro", "--wave", "1")
    state = state_of(store)
    assert code == 0 and state.budget.max_spawns == 3 and state.wave == 1
    assert state.checklist == [{"item": "repro", "required": True}]
    assert store.events("m1")[-1].payload["cross_vendor_pairs"] == [
        {"author": "anthropic", "reviewer": "deepseek"}]
    code, status = run_json(capsys, "status", *flags)
    assert status["budget"]["max_spawns"] == 3


@pytest.mark.parametrize(
    "extra",
    [["--pair", "anthropic:anthropic"], ["--pair", "anthropic: Anthropic "], ["--pair", "antrophic:openai"],
     ["--pair", "openai"], ["--max-usd", "nan"], ["--max-spawns", "0"], ["--wave", "99"], []],
)
def test_cli_plan_rejects_invalid_input(mission, capsys, extra):
    store, flags = mission
    code, out = run_json(capsys, "plan", *flags, "--config", str(REPO / "agentsquad.toml"), *extra)
    assert code == 2 and not out["ok"] and len(store.events("m1")) == 1


def test_cli_planned_budget_is_enforced_and_cannot_be_raised(mission, tmp_path, capsys):
    store, flags = mission
    assert run_json(capsys, "plan", *flags, "--max-spawns", "1")[0] == 0
    assert run_json(capsys, *spawn_args(flags, tmp_path, "pass"))[0] == 0
    code, out = run_json(capsys, *spawn_args(flags, tmp_path, "pass", role="second"))
    assert code == 1 and out["error"] == "BudgetExceededError"
    assert count(store, EventType.WORKER_SPAWNING) == 1
    code, out = run_json(capsys, "plan", *flags, "--max-spawns", "5")
    assert code == 2 and "Cannot raise" in out["message"]


def test_cli_spawn_wait_reap(mission, tmp_path, capsys):
    store, flags = mission
    code, out = run_json(capsys, *spawn_args(flags, tmp_path, SLEEP))
    assert code == 0
    pid = out["spawn"]["pid"]
    prompt = Path(out["spawn"]["prompt_path"]).read_text()
    assert "look around" in prompt and out["result_path"] in prompt and "## Mission\no" in prompt
    code, out = run_json(capsys, "wait", *flags, "--role", "scout", "--no-block")
    assert code == 0 and out["alive"] is True and out["state"] == "RUNNING"
    code, out = run_json(capsys, "reap", *flags, "--role", "scout", "--reason", "done testing")
    assert code == 0 and gone(pid)
    code, out = run_json(capsys, "wait", *flags, "--role", "scout")
    assert code == 0 and out["alive"] is False and out["state"] == "REAPED"
    assert run_json(capsys, "reap", *flags, "--role", "nobody")[0] == 2


@pytest.mark.parametrize("flag, reason", [("--stall", "no_output_stall"), ("--wall-timeout", "wall_timeout")])
def test_cli_wait_from_another_process_kills_and_records(mission, tmp_path, capsys, flag, reason):
    """Launcher and waiter are separate processes, as in real use."""
    store, flags = mission
    env = {**os.environ, "PYTHONPATH": str(REPO / "src")}

    def asq(*argv):
        done = subprocess.run([sys.executable, "-m", "asq.cli", *argv], env=env, capture_output=True,
                              text=True, timeout=60)
        return done.returncode, json.loads(done.stdout)

    code, out = asq(*spawn_args(flags, tmp_path, SILENT))
    assert code == 0, out
    pgid = out["spawn"]["pgid"]
    try:
        code, out = asq("wait", *flags, "--role", "scout", flag, "0.4")
        assert code == 1 and out["state"] == "FAILED" and out["outcome"]["exit_code"] is None
        assert gone(pgid)
        assert state_of(store).workers["scout"]["fail_reasons"] == [reason]
    finally:
        if is_group_alive(pgid):
            os.killpg(pgid, signal.SIGKILL)


def test_cli_wait_never_kills_a_recycled_pid(mission, capsys):
    store, flags = mission
    bystander = subprocess.Popen(python(SLEEP), start_new_session=True)
    try:
        store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "t"}, "scout")
        store.append("m1", EventType.WORKER_RUNNING,
                     {"pid": bystander.pid, "pgid": bystander.pid, "pid_start": "Thu Jan  1 00:00:00 1970",
                      "log_path": "/nonexistent"}, "scout")
        code, out = run_json(capsys, "wait", *flags, "--role", "scout", "--wall-timeout", "0")
        assert code == 0 and out["alive"] is False and bystander.poll() is None
    finally:
        bystander.kill()
        bystander.wait()


def test_cli_premise_stop(mission, tmp_path, capsys):
    store, flags = mission
    for reason in ("one", "two"):
        store.append("m1", EventType.WORKER_FAIL, {"reason": reason}, "scout")
    code, out = run_json(capsys, *spawn_args(flags, tmp_path, "pass"))
    assert code == 1 and out["error"] == "PremiseStopError"
    assert count(store, EventType.WORKER_SPAWNING) == 0
