"""Proof tests for I2 (write-ahead spawn, live-process G1) and I9 (bounded termination).

No test launches a real harness: every spawn runs ``sys.executable``.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401  (suite isolation: git/asw never walk above the temp root)

from asw import cli, herdr, spawn
from asw.policy import build_worker_policy, compile_harness_guard, load_config
from asw.schema import WORKER_RESULT_JSON_SCHEMA, BudgetConfig, EventType, MissionState
from asw.store import LedgerStore
from asw.spawn import (
    BudgetExceededError,
    PremiseStopError,
    SimulatedCrashBeforeExec,
    build_headless_command,
    check_budgets_before_spawn,
    check_g1_liveness,
    codex_capture_path_for,
    codex_output_path_for,
    collect_worker_result,
    extract_host_result_and_usage,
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
CONFIG = load_config(REPO / "agentswarm.toml")
SLEEP = "import time; time.sleep(30)"
# Each starts a grandchild in the same group, to show that no orphan survives.
CHILD = "import subprocess, sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
SILENT = CHILD + "import time; time.sleep(30)"
TICKING = CHILD + "import time; [(print('tick', flush=True), time.sleep(0.05)) for _ in range(600)]"


def python(script: str) -> list[str]:
    return [sys.executable, "-c", script]


@pytest.fixture(autouse=True)
def no_real_herdr(monkeypatch):
    """This shell may sit inside a live Herdr server: never let a test reach it."""
    monkeypatch.setattr(herdr, "_RUNNER", lambda *a, **k: pytest.fail("real herdr-core called"))
    monkeypatch.delenv("HC_TERMINAL_ID", raising=False)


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
    assert cli.main(["start", "o", *flags, "--done", "d", "--base", str(tmp_path)]) == 0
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
    code, out = run_json(capsys, "collect", *flags, "scout")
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
             "['ASW_MISSION_ID', 'ASW_ROLE', 'ASW_SPAWN_TOKEN', 'PORT_OFFSET', 'TMPDIR', 'PATH']}))"
    record = start(store, tmp_path, script=script, slot_index=3)
    assert wait_worker(record).exit_code == 0
    env = json.loads(record.log_path.read_text())
    assert env["ASW_MISSION_ID"] == "m1" and env["ASW_ROLE"] == "scout"
    assert env["ASW_SPAWN_TOKEN"] == record.spawn_token and env["PORT_OFFSET"] == "300"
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
    # A live earlier attempt refuses a new spawn, so record the second attempt as completed directly.
    store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "second"}, "scout")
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


SCHEMA_JSON = json.dumps(WORKER_RESULT_JSON_SCHEMA, separators=(",", ":"))


@pytest.mark.parametrize(
    "provider, model, guard_flag",
    [("anthropic", "sonnet", "--allowedTools"), ("openai", "codex", "--sandbox"),
     ("pi", "deepseek-v4", "-e"), ("google", "gemini-flash", "--settings")],
)
def test_headless_commands(tmp_path, provider, model, guard_flag):
    worker = policy("scout", provider, model)
    guard = compile_harness_guard(worker, tmp_path)
    brief, schema, last = tmp_path / "briefs" / "scout.md", tmp_path / "schema.json", tmp_path / "last.json"
    command = build_headless_command(
        worker, guard, brief, schema_path=schema, codex_output_path=last, briefs_dir=brief.parent
    )
    add_dir = ["--add-dir", str(brief.parent)]
    instruction = f"Read and execute {brief}"
    expected = {
        "anthropic": ["claude", "-p", "--output-format", "stream-json", "--verbose", "--json-schema", SCHEMA_JSON,
                      *guard.cli_flags, *add_dir,
                      "--tools", "Read,Glob,Grep", "--strict-mcp-config", "--disable-slash-commands",
                      "--model", model, instruction],
        "google": ["agy", "--output-format", "stream-json", "--json-schema", str(schema),
                   *guard.cli_flags, *add_dir, "--model", model, "-p", instruction],
        "openai": ["codex", "exec", "--json", "--skip-git-repo-check", *guard.cli_flags, "--model", model,
                   "--output-schema", str(schema), "-o", str(last), "-"],
        "pi": ["pi", "-p", "--mode", "json", "--no-session", *guard.cli_flags,
               "--tools", "read,find,grep", "--no-mcp", "--no-skills", "--no-prompt-templates", "--model", model],
    }[provider]
    assert command == expected and guard_flag in guard.cli_flags
    if provider in ("openai", "pi"):  # the brief arrives on stdin: no path into .agent-swarm
        assert str(brief) not in command and str(brief.parent) not in command


@pytest.mark.parametrize("provider", ["anthropic", "openai", "pi", "google"])
@pytest.mark.parametrize("model", ["default", "DEFAULT", " Default ", ""])
def test_model_default_omits_the_model_flag_so_the_cli_picks_its_own(tmp_path, provider, model):
    worker = policy("scout", provider, "sonnet")
    object.__setattr__(worker, "model", model)  # the policy may be frozen; the config value is what matters
    brief = tmp_path / "briefs" / "scout.md"
    command = build_headless_command(worker, compile_harness_guard(worker, tmp_path), brief,
                                     schema_path=tmp_path / "s.json", codex_output_path=tmp_path / "l.json",
                                     briefs_dir=brief.parent)
    assert "--model" not in command and model not in command
    assert command[0] == {"anthropic": "claude", "openai": "codex", "pi": "pi", "google": "agy"}[provider]
    named = policy("scout", provider, "gemini-flash")
    command = build_headless_command(named, compile_harness_guard(named, tmp_path), brief,
                                     schema_path=tmp_path / "s.json", codex_output_path=tmp_path / "l.json",
                                     briefs_dir=brief.parent)
    assert command[command.index("--model") + 1] == "gemini-flash"  # a real model name is still passed


def test_codex_exec_is_headless_safe_and_only_write_domains_get_write_flags(tmp_path):
    brief = tmp_path / "brief.md"

    def codex_command(domain):
        worker = build_worker_policy("coder" if domain == "codebase_write" else "scout", domain, "openai", "codex",
                                     config=CONFIG)
        return worker, build_headless_command(worker, compile_harness_guard(worker, tmp_path), brief)

    worker, read = codex_command("codebase_readonly")
    assert worker.read_only and "--skip-git-repo-check" in read
    assert read[read.index("--sandbox") + 1] == "read-only"
    assert "-c" not in read and not any("approval" in token for token in read)  # zero write permissions

    worker, write = codex_command("codebase_write")
    assert not worker.read_only and "--skip-git-repo-check" in write
    assert write[write.index("--sandbox") + 1] == "workspace-write"
    assert write[write.index("-c") + 1] == 'approval_policy="never"'  # piped stdin cannot answer a prompt
    assert "--dangerously-bypass-approvals-and-sandbox" not in write
    assert write[:2] == ["codex", "exec"] and write[-1] == "-"


def test_agy_gets_the_brief_inline_and_no_squad_directory(tmp_path):
    worker = policy("scout", "google", "gemini-flash")
    guard = compile_harness_guard(worker, tmp_path)
    brief = tmp_path / "briefs" / "scout.md"
    command = build_headless_command(worker, guard, brief, schema_path=tmp_path / "s.json",
                                     briefs_dir=brief.parent, prompt_text="THE BRIEF")
    assert command[-2:] == ["-p", "THE BRIEF"] and "--add-dir" not in command
    assert command.index("-p") == len(command) - 2  # -p takes the next token as its prompt
    assert str(brief.parent) not in command and str(brief) not in " ".join(command)


def test_headless_command_defaults_are_backward_compatible(tmp_path):
    brief = tmp_path / "brief.md"
    for provider, model in (("anthropic", "sonnet"), ("google", "gemini-flash")):
        worker = policy("scout", provider, model)
        command = build_headless_command(worker, compile_harness_guard(worker, tmp_path), brief)
        assert "--add-dir" not in command and command[-1] == f"Read and execute {brief}"
        assert provider != "google" or command[-2] == "-p"
        assert command[command.index("--json-schema") + 1] == SCHEMA_JSON  # agy falls back to inline JSON
    worker = policy("scout", "openai", "codex")
    command = build_headless_command(worker, compile_harness_guard(worker, tmp_path), brief)
    assert command[-1] == "-" and "--output-schema" not in command and "-o" not in command


def test_spawn_writes_a_read_only_result_schema_and_passes_the_real_flags(mission, tmp_path, monkeypatch):
    store, _ = mission
    seen = {}

    def fake(worker, guard, prompt_path, **kwargs):
        seen.update(kwargs, prompt_path=prompt_path)
        return python("pass")

    monkeypatch.setattr(spawn, "build_headless_command", fake)
    record = spawn_worker(store, "m1", policy(), "brief", tmp_path)
    schema = store.squad_dir.resolve() / "m1" / "guards" / record.spawn_token / "result_schema.json"
    assert schema.stat().st_mode & 0o777 == 0o400
    assert json.loads(schema.read_text()) == WORKER_RESULT_JSON_SCHEMA
    assert seen["schema_path"] == schema and seen["briefs_dir"] == seen["prompt_path"].parent
    assert seen["codex_output_path"] == codex_capture_path_for(record.log_path)
    wait_worker(record)


@pytest.mark.parametrize("provider, model, piped", [("openai", "codex", True), ("pi", "pi", True),
                                                    ("anthropic", "sonnet", False), ("google", "gemini", False)])
def test_brief_is_piped_on_stdin_only_where_the_cli_reads_it(mission, tmp_path, monkeypatch, provider, model, piped):
    store, _ = mission
    script = "import sys; sys.stdout.write(sys.stdin.read())"
    monkeypatch.setattr(spawn, "build_headless_command", lambda *a, **k: python(script))
    record = spawn_worker(store, "m1", policy("scout", provider, model), "THE BRIEF", tmp_path)
    assert wait_worker(record).exit_code == 0
    assert record.log_path.read_text() == ("THE BRIEF" if piped else "")


def test_herdr_terminal_gets_the_brief_by_redirect_only_for_stdin_clis(mission, tmp_path, hc):
    store, _ = mission
    spawn_worker(store, "m1", policy("scout", "openai", "codex"), "brief", tmp_path,
                 dispatch_mode="herdr-core", herdr_runner=hc)
    runs = lambda: [call[call.index("--") + 1:] for call in hc.calls if "--" in call]
    argv = runs()[0]
    wrapper = argv.index("/bin/sh")
    assert argv[wrapper + 1:wrapper + 3] == ["-c", 'exec "$@" < "$0"']
    assert argv[wrapper + 3].endswith("briefs/scout.md") and argv[-1] == "-"
    worker = argv.index("codex")  # under the filter, which sanitizes the file codex is told to write
    assert "asw.logfilter" in argv[wrapper + 8] and wrapper + 8 < worker
    assert argv[argv.index("-o", worker) + 1].endswith(".capture/last-message")

    spawn_worker(store, "m1", policy("reviewer", "anthropic", "sonnet"), "brief", tmp_path,
                 dispatch_mode="herdr-core", herdr_runner=hc)
    other = runs()[-1]
    assert "/bin/sh" not in other and "claude" in other


# --- host-observed results and spend ----------------------------------------


def worker_json(role="scout", **extra):
    return {"role": role, "status": "PASS", "summary": "found it", **extra}


SPOOF = {"tokens_used": 0, "cost_usd": 0.0}


def jsonl(*events):
    return "\n".join(json.dumps(event) for event in events) + "\n"


def envelope(harness, result, *, noise=False):
    """Output shaped like each CLI's JSON; the usage is 2000 tokens at 1.25 USD in every case."""
    text = json.dumps(result)
    if harness == "claude":
        out = json.dumps({
            "type": "result", "subtype": "success", "is_error": False, "result": "", "structured_output": result,
            "usage": {"input_tokens": 1000, "output_tokens": 500,
                      "cache_creation_input_tokens": 200, "cache_read_input_tokens": 300},
            "total_cost_usd": 1.25,
        })
    elif harness == "agy":
        out = json.dumps({"conversation_id": "c", "status": "SUCCESS", "response": text, "duration_seconds": 3.4,
                          "num_turns": 1, "cost_usd": 1.25,
                          "usage": {"input_tokens": 1000, "output_tokens": 500, "thinking_tokens": 20,
                                    "cache_read_tokens": 500, "total_tokens": 1500}})
    elif harness == "codex":
        out = jsonl({"type": "thread.started", "thread_id": "t"},
                    {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
                    {"type": "turn.completed", "usage": {"input_tokens": 700, "cached_input_tokens": 50,
                                                         "output_tokens": 300}, "cost_usd": 0.5},
                    {"type": "turn.completed", "usage": {"input_tokens": 800, "output_tokens": 200},
                     "cost_usd": 0.75})
    else:
        message = {"role": "assistant", "content": [{"type": "thinking", "thinking": "{}"},
                                                    {"type": "text", "text": text}],
                   "usage": {"input": 500, "output": 500, "cacheRead": 700, "cacheWrite": 300,
                             "cost": {"total": 1.25}}}
        out = jsonl({"type": "session"}, {"type": "message_end", "message": {"role": "user", "content": "x"}},
                    {"type": "message_end", "message": message}, {"type": "turn_end", "message": message},
                    {"type": "agent_end", "messages": []})
    return f"warning: something on stderr\n{out}trailing noise\n" if noise else out


@pytest.mark.parametrize("harness", ["claude", "agy", "codex", "pi"])
@pytest.mark.parametrize("noise", [False, True])
def test_host_usage_comes_from_the_envelope_and_overwrites_a_spoofed_result(harness, noise, tmp_path):
    result, tokens, cost = extract_host_result_and_usage(
        harness, envelope(harness, worker_json(**SPOOF, claims=[]), noise=noise)
    )
    assert (tokens, cost) == (2000, 1.25)
    assert result == worker_json(claims=[], tokens_used=2000, cost_usd=1.25)


def test_claude_result_text_may_be_fenced_json_and_usage_survives_an_unparseable_result():
    fenced = json.dumps({"type": "result", "result": "```json\n" + json.dumps(worker_json()) + "\n```",
                         "usage": {"input_tokens": 3, "output_tokens": 4}, "total_cost_usd": 0.5})
    assert extract_host_result_and_usage("claude", fenced) == (
        worker_json(tokens_used=7, cost_usd=0.5), 7, 0.5)
    broken = json.dumps({"type": "result", "result": "I could not", "usage": {"input_tokens": 3, "output_tokens": 4}})
    assert extract_host_result_and_usage("claude", broken) == (None, 7, None)


def test_codex_prefers_the_output_file_and_falls_back_to_the_last_message(tmp_path):
    out = tmp_path / "last.json"
    out.write_text(json.dumps(worker_json(summary="from file", **SPOOF)))
    stream = envelope("codex", worker_json(summary="from stream"))
    assert extract_host_result_and_usage("codex", stream, codex_output_path=out)[0]["summary"] == "from file"
    assert extract_host_result_and_usage("codex", stream, codex_output_path=tmp_path / "none")[0]["summary"] == (
        "from stream")


def test_plain_worker_json_is_accepted_and_has_no_spend():
    raw = json.dumps(worker_json(tokens_used=99, cost_usd=9.0))
    for harness in ("claude", "codex", "pi", "agy"):
        assert extract_host_result_and_usage(harness, raw) == (
            worker_json(tokens_used=0, cost_usd=None), 0, None)
        assert extract_host_result_and_usage(harness, "no json here\n{broken") == (None, 0, None)
    with pytest.raises(ValueError, match="Unknown harness"):
        extract_host_result_and_usage("nope", raw)


def test_non_finite_and_negative_usage_is_ignored():
    text = '{"type":"result","structured_output":' + json.dumps(worker_json()) + \
        ',"usage":{"input_tokens":-5,"output_tokens":true},"total_cost_usd":NaN}'
    assert extract_host_result_and_usage("claude", text) == (None, 0, None)  # NaN: the object is rejected


def test_token_accounting_counts_cached_input_once_across_all_harnesses(tmp_path):
    text = json.dumps(worker_json())
    # pi reports cacheRead and cacheWrite separately from input; both are added across messages.
    m1 = {"role": "assistant", "content": "step",
          "usage": {"input": 100, "output": 50, "cacheRead": 4000, "cacheWrite": 600, "cost": {"total": 0.1}}}
    m2 = {"role": "assistant", "content": text,
          "usage": {"input": 200, "output": 80, "cacheRead": 5000, "cacheWrite": 300, "cost": {"total": 0.2}}}
    pi_raw = jsonl({"type": "message_end", "message": m1}, {"type": "turn_end", "message": m1},
                   {"type": "message_end", "message": m2}, {"type": "turn_end", "message": m2})
    _, pi_tokens, pi_cost = extract_host_result_and_usage("pi", pi_raw)
    assert pi_tokens == 100 + 50 + 4000 + 600 + 200 + 80 + 5000 + 300
    assert pi_cost == pytest.approx(0.3)
    pi_log = tmp_path / "pi.log"
    pi_log.write_text(pi_raw, encoding="utf-8")
    assert spawn._read_host_output("pi", pi_log)[1] == pi_tokens

    # agy reports cache_read_tokens separately from input_tokens; thinking_tokens is inside output_tokens.
    agy_raw = json.dumps({"event": "result", "result": {
        "status": "SUCCESS", "structured_output": worker_json(),
        "usage": {"input_tokens": 2315, "output_tokens": 48, "thinking_tokens": 31,
                  "cache_read_tokens": 15185, "total_tokens": 2363},
    }})
    _, agy_tokens, _ = extract_host_result_and_usage("agy", agy_raw)
    assert agy_tokens == 2315 + 48 + 15185

    # codex input_tokens already includes cached_input_tokens: never count cached_input_tokens twice.
    codex_raw = jsonl(
        {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
        {"type": "turn.completed", "usage": {"input_tokens": 1500, "cached_input_tokens": 1200, "output_tokens": 500}},
    )
    _, codex_tokens, _ = extract_host_result_and_usage("codex", codex_raw)
    assert codex_tokens == 2000

    # claude counts input + output + cache_creation_input_tokens + cache_read_input_tokens.
    claude_raw = json.dumps({
        "type": "result", "structured_output": worker_json(),
        "usage": {"input_tokens": 10, "output_tokens": 20,
                  "cache_creation_input_tokens": 300, "cache_read_input_tokens": 4000},
    })
    _, claude_tokens, _ = extract_host_result_and_usage("claude", claude_raw)
    assert claude_tokens == 4330


def print_script(text):
    return f"import sys; sys.stdout.write({text!r})"


def run_worker(store, flags, capsys, tmp_path, text, role="scout"):
    """Spawn ``role`` printing ``text`` through the CLI, and wait until it has exited."""
    assert cli.main(spawn_args(flags, tmp_path, print_script(text), role=role)) == 0
    pid = json.loads(capsys.readouterr().out)["spawn"]["pid"]
    spawn._CHILDREN[pid].wait(timeout=30)  # exited, and nothing recorded yet


def test_cli_complete_collects_the_result_from_stdout_and_writes_it_from_the_host(mission, tmp_path, capsys):
    store, flags = mission
    run_worker(store, flags, capsys, tmp_path, envelope("claude", worker_json(**SPOOF)))
    code, out = run_json(capsys, "collect", *flags, "scout")
    assert code == 0, out
    written = store.squad_dir / "m1" / "results" / "scout.json"
    on_disk = json.loads(written.read_text())
    assert on_disk == worker_json(tokens_used=2000, cost_usd=1.25)
    result = store.events("m1")[-1].payload["result"]
    assert (result["tokens_used"], result["cost_usd"]) == (2000, 1.25)
    assert state_of(store).workers["scout"]["state"] == "COMPLETED"
    assert not list(written.parent.glob(".*"))  # the atomic write left no temp file


def test_cli_collect_without_output_or_result_records_a_bad_result(mission, tmp_path, capsys):
    store, flags = mission
    run_worker(store, flags, capsys, tmp_path, "no result here")
    code, out = run_json(capsys, "collect", *flags, "scout")
    assert code == 1 and out["reason"].startswith("bad_result: ") and "No WorkerResult JSON" in out["reason"]
    assert state_of(store).workers["scout"]["state"] == "FAILED"
    assert not (store.squad_dir / "m1" / "results" / "scout.json").exists()
    assert run_json(capsys, "collect", *flags, "nobody")[0] == 2


def test_cli_codex_result_is_read_from_the_output_file(mission, tmp_path, capsys):
    store, flags = mission
    args = spawn_args(flags, tmp_path, print_script(envelope("codex", worker_json(summary="stream"))))
    assert cli.main([*args, "--provider", "openai"]) == 0
    spawn._CHILDREN[json.loads(capsys.readouterr().out)["spawn"]["pid"]].wait(timeout=30)
    log = Path(state_of(store).workers["scout"]["details"]["log_path"])
    codex_output_path_for(log).write_text(json.dumps(worker_json(summary="from -o file")))
    code, out = run_json(capsys, "collect", *flags, "scout")
    assert code == 0 and store.events("m1")[-1].payload["result"]["summary"] == "from -o file"
    assert store.events("m1")[-1].payload["result"]["tokens_used"] == 2000


def test_cli_result_file_keeps_host_usage_over_a_spoofed_file(mission, tmp_path, capsys):
    store, flags = mission
    run_worker(store, flags, capsys, tmp_path, envelope("claude", worker_json()))
    path = tmp_path / "result.json"
    path.write_text(json.dumps(worker_json(tokens_used=0, cost_usd=0.0)))
    code, _ = run_json(capsys, "collect", *flags, "scout", "--result-file", str(path))
    result = store.events("m1")[-1].payload["result"]
    assert code == 0 and (result["tokens_used"], result["cost_usd"]) == (2000, 1.25)


def test_cli_result_file_keeps_its_own_numbers_when_the_host_saw_none(mission, tmp_path, capsys):
    store, flags = mission
    run_worker(store, flags, capsys, tmp_path, "pass")
    path = tmp_path / "result.json"
    path.write_text(json.dumps(worker_json(tokens_used=77, cost_usd=0.5)))
    assert run_json(capsys, "collect", *flags, "scout", "--result-file", str(path))[0] == 0
    result = store.events("m1")[-1].payload["result"]
    assert (result["tokens_used"], result["cost_usd"]) == (77, 0.5)


def test_host_reported_cost_blocks_the_next_spawn_even_if_the_worker_reports_zero(mission, tmp_path, capsys):
    store, flags = mission
    config = ["--config", str(REPO / "agentswarm.toml")]
    assert run_json(capsys, "start", "--amend", *flags, *config, "--max-usd", "1.0")[0] == 0
    run_worker(store, flags, capsys, tmp_path, envelope("claude", worker_json(**SPOOF)))
    assert run_json(capsys, "collect", *flags, "scout")[0] == 0
    code, out = run_json(capsys, *spawn_args(flags, tmp_path, "pass", role="second"))
    assert code == 1 and out["error"] == "BudgetExceededError" and "max_usd reached: 1.2500/1.0" in out["message"]
    assert "second" not in state_of(store).workers


def test_failed_runs_still_count_toward_max_usd(mission, tmp_path, capsys):
    store, flags = mission
    config = ["--config", str(REPO / "agentswarm.toml")]
    assert run_json(capsys, "start", "--amend", *flags, *config, "--max-usd", "1.0")[0] == 0
    run_worker(store, flags, capsys, tmp_path, envelope("claude", worker_json(**SPOOF)))
    assert run_json(capsys, "collect", *flags, "scout", "--fail", "bad output")[0] == 0
    payload = store.events("m1")[-1].payload
    assert isinstance(payload.get("ended_at"), str) and payload["ended_at"].endswith("Z")
    assert {k: v for k, v in payload.items() if k != "ended_at"} == {
        "reason": "bad output", "tokens_used": 2000, "cost_usd": 1.25,
    }
    code, out = run_json(capsys, *spawn_args(flags, tmp_path, "pass", role="second"))
    assert code == 1 and out["error"] == "BudgetExceededError"


def test_a_failure_without_output_records_only_its_reason(mission, tmp_path, capsys):
    store, flags = mission
    run_worker(store, flags, capsys, tmp_path, "nothing useful")
    assert run_json(capsys, "collect", *flags, "scout", "--fail", "x")[0] == 0
    payload = store.events("m1")[-1].payload
    assert isinstance(payload.get("ended_at"), str) and payload["ended_at"].endswith("Z")
    assert {k: v for k, v in payload.items() if k != "ended_at"} == {"reason": "x"}


def test_collect_worker_result_reads_the_ledgered_log(mission, tmp_path, capsys):
    store, flags = mission
    run_worker(store, flags, capsys, tmp_path, json.dumps(worker_json(cost_usd=9.0)))  # plain JSON, no envelope
    other = tmp_path / "elsewhere"
    path, result, tokens, cost = collect_worker_result(store, "m1", "scout", squad_dir=other)
    assert path == other / "m1" / "results" / "scout.json" and path.is_file()
    assert result == worker_json(tokens_used=0, cost_usd=None) and (tokens, cost) == (0, None)
    with pytest.raises(ValueError, match="No such worker"):
        collect_worker_result(store, "m1", "ghost")
    with pytest.raises(ValueError, match="Unknown mission"):
        collect_worker_result(store, "nope", "scout")


def test_result_contract_no_longer_asks_workers_for_spend():
    assert "tokens_used" not in cli.RESULT_CONTRACT and "cost_usd" not in cli.RESULT_CONTRACT


def test_spawn_prompt_tells_the_worker_to_print_not_write(mission, tmp_path, capsys):
    store, flags = mission
    code, out = run_json(capsys, *spawn_args(flags, tmp_path, "pass"))
    brief = Path(out["spawn"]["prompt_path"]).read_text()
    assert code == 0 and "Print your result JSON as your final output" in brief
    assert "Write your result to" not in brief and out["result_path"].endswith("results/scout.json")
    assert '"tokens_used"' not in brief


# --- CLI --------------------------------------------------------------------


def spawn_args(flags, tmp_path, script, role="scout"):
    return ["spawn", *flags, role, "look around", "--work-dir", str(tmp_path),
            "--config", str(REPO / "agentswarm.toml"), "--command-json", json.dumps(python(script))]


def test_cli_start_amend_records_pairs_budget_and_checklist(mission, capsys):
    store, flags = mission
    config = ["--config", str(REPO / "agentswarm.toml")]
    code, _ = run_json(capsys, "start", "--amend", *flags, *config, "--pair", "anthropic:pi",
                       "--max-spawns", "3", "--check", "repro", "--wave", "1")
    state = state_of(store)
    assert code == 0 and state.budget.max_spawns == 3 and state.wave == 1
    assert state.checklist == [
        {"id": "repro", "item": "repro", "required": True, "claim_id": None, "resolved": False}]
    assert store.events("m1")[-1].payload["cross_vendor_pairs"] == [
        {"author": "anthropic", "reviewer": "pi"}]
    code, status = run_json(capsys, "status", *flags)
    assert status["budget"]["max_spawns"] == 3


@pytest.mark.parametrize(
    "values, rows",
    [
        (["Reproduce the bug"], [("reproduce-the-bug", "Reproduce the bug", None)]),
        (["repro=c1"], [("repro", "repro", "c1")]),
        (['{"id": "perf", "item": "benchmark", "claim_id": "c9"}'], [("perf", "benchmark", "c9")]),
        (['{"item": "No claim"}', "  x  "], [("no-claim", "No claim", None), ("x", "x", None)]),
        (["a=c1", "!!!"], [("a", "a", "c1"), ("item-2", "!!!", None)]),
    ],
)
def test_checklist_rows_are_normalized_with_stable_ids(values, rows):
    got = cli.checklist_rows(values)
    assert [(r["id"], r["item"], r.get("claim_id")) for r in got] == rows
    assert all(r["required"] is True for r in got)


@pytest.mark.parametrize(
    "values", [[""], ["a", "a"], ["Dup", "dup"], ['{"id": "a", "oops": 1}'], ['{"claim_id": "c"}'],
               ['{"item": "x", "required": "yes"}'], ["[1]".join("{}")], ['{"id": "has space", "item": "x"}']],
)
def test_checklist_rows_reject_bad_input(values):
    with pytest.raises(ValueError):
        cli.checklist_rows(values)


def test_cli_resolve(mission, capsys):
    store, flags = mission
    run_json(capsys, "start", "--amend", *flags, "--check", "repro", "--check", "docs=c2")
    code, out = run_json(capsys, "resolve", *flags, "repro", "--role", "lead",
                         "--why", "read the diff", "--evidence", "commit abc123")
    assert code == 0 and out["event"]["event_type"] == "checklist_resolved"
    assert out["event"]["payload"] == {"item_id": "repro", "resolved_by": "lead", "why": "read the diff",
                                       "evidence": "commit abc123"}
    rows = {row["id"]: row["resolved"] for row in state_of(store).checklist}
    assert rows == {"repro": True, "docs": False}

    code, out = run_json(capsys, "resolve", *flags, "nope", "--why", "w")
    assert code == 2 and "No checklist item 'nope'" in out["message"] and "repro" in out["message"]
    assert run_json(capsys, "resolve", *flags, "docs", "--role", "bad/role", "--why", "w")[0] == 2
    assert run_json(capsys, "resolve", *flags, "docs", "--why", "w")[0] == 0
    assert run_json(capsys, "finish", *flags)[0] == 0
    code, out = run_json(capsys, "resolve", *flags, "docs", "--why", "w")
    assert code == 2 and "already finished" in out["message"]


def test_cli_start_rejects_a_bad_checklist(mission, capsys):
    _, flags = mission
    assert run_json(capsys, "start", "--amend", *flags, "--check", "a", "--check", "a")[0] == 2


@pytest.mark.parametrize(
    "extra",
    [["--pair", "anthropic:anthropic"], ["--pair", "anthropic: Anthropic "], ["--pair", "antrophic:openai"],
     ["--pair", "openai"], ["--max-usd", "nan"], ["--max-spawns", "0"], ["--wave", "99"], []],
)
def test_cli_start_amend_rejects_invalid_input(mission, capsys, extra):
    store, flags = mission
    code, out = run_json(capsys, "start", "--amend", *flags, "--config", str(REPO / "agentswarm.toml"), *extra)
    assert code == 2 and not out["ok"] and len(store.events("m1")) == 2


def test_cli_planned_budget_is_enforced_and_cannot_be_raised(mission, tmp_path, capsys):
    store, flags = mission
    assert run_json(capsys, "start", "--amend", *flags, "--max-spawns", "1")[0] == 0
    assert run_json(capsys, *spawn_args(flags, tmp_path, "pass"))[0] == 0
    code, out = run_json(capsys, *spawn_args(flags, tmp_path, "pass", role="second"))
    assert code == 1 and out["error"] == "BudgetExceededError"
    assert count(store, EventType.WORKER_SPAWNING) == 1
    code, out = run_json(capsys, "start", "--amend", *flags, "--max-spawns", "5")
    assert code == 2 and "Cannot raise" in out["message"]


def test_cli_spawn_collect_reap(mission, tmp_path, capsys):
    store, flags = mission
    code, out = run_json(capsys, *spawn_args(flags, tmp_path, SLEEP))
    assert code == 0
    pid = out["spawn"]["pid"]
    prompt = Path(out["spawn"]["prompt_path"]).read_text()
    assert "look around" in prompt and "## Mission\no" in prompt
    code, out = run_json(capsys, "collect", *flags, "scout", "--no-block")
    assert code == 0 and out["alive"] is True and out["state"] == "RUNNING" and out["outcome"] == "running"
    code, out = run_json(capsys, "reap", *flags, "--role", "scout", "--reason", "done testing")
    assert code == 0 and gone(pid)
    code, out = run_json(capsys, "collect", *flags, "scout")  # already ended: reported, nothing recorded
    assert code == 1 and out["outcome"] == "failed" and out["state"] == "REAPED" and out["event"] is None
    assert run_json(capsys, "reap", *flags, "--role", "nobody")[0] == 2


@pytest.mark.parametrize("flag, reason", [("--stall", "no_output_stall"), ("--wall-timeout", "wall_timeout")])
def test_cli_collect_from_another_process_kills_and_records(mission, tmp_path, capsys, flag, reason):
    """Launcher and waiter are separate processes, as in real use."""
    store, flags = mission
    env = {**os.environ, "PYTHONPATH": str(REPO / "src")}

    def asw(*argv):
        done = subprocess.run([sys.executable, "-m", "asw.cli", *argv], env=env, capture_output=True,
                              text=True, timeout=60)
        return done.returncode, json.loads(done.stdout)

    code, out = asw(*spawn_args(flags, tmp_path, SILENT))
    assert code == 0, out
    pgid = out["spawn"]["pgid"]
    try:
        code, out = asw("collect", *flags, "scout", flag, "0.4")
        assert code == 1 and out["state"] == "FAILED" and out["wait"]["exit_code"] is None
        assert gone(pgid)
        assert state_of(store).workers["scout"]["fail_reasons"] == [reason]
    finally:
        if is_group_alive(pgid):
            os.killpg(pgid, signal.SIGKILL)


def test_cli_collect_never_kills_a_recycled_pid(mission, capsys):
    store, flags = mission
    bystander = subprocess.Popen(python(SLEEP), start_new_session=True)
    try:
        store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "t"}, "scout")
        store.append("m1", EventType.WORKER_RUNNING,
                     {"pid": bystander.pid, "pgid": bystander.pid, "pid_start": "Thu Jan  1 00:00:00 1970",
                      "log_path": "/nonexistent"}, "scout")
        code, out = run_json(capsys, "collect", *flags, "scout", "--wall-timeout", "0")
        # Not ours: treated as exited (never waited on), so only its missing output is recorded.
        assert code == 1 and out["wait"] is None and out["reason"].startswith("bad_result")
        assert bystander.poll() is None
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


# --- herdr-core -------------------------------------------------------------


class FakeHerdr:
    """A stand-in runner holding terminals in memory. Launches nothing.

    Output shapes follow herdr-core 0.1.23: ``run`` and ``ls`` print short rows without
    labels or pid, and killing a live ``--rm`` terminal answers "was removed".
    """

    def __init__(self):
        self.calls: list[list[str]] = []
        self.terminals: dict[str, dict] = {}
        self.errors: dict[str, tuple[int, str]] = {}  # command -> (exit code, kind), every time
        self.waits: list[dict] = []  # replies for "wait", in order; then "timeout"
        self.screens: list[str] = []  # replies for "read", in order; then the last one repeats
        self.screen = "screen"
        self.on_run = None
        self.started = 0

    def __call__(self, command, **kwargs):
        assert command[0] == "herdr-core" and kwargs["timeout"] > 0 and kwargs["capture_output"]
        verb, rest = command[1], command[2:]
        self.calls.append([verb, *rest])
        if verb in self.errors:
            return self.fail(*self.errors[verb])
        if verb == "run":
            if self.on_run:
                self.on_run()
            labels = dict(rest[i + 1].split("=", 1) for i, a in enumerate(rest[: rest.index("--")]) if a == "--label")
            name = rest[rest.index("--name") + 1]
            if any(t.get("name") == name and t["state"] == "live" for t in self.terminals.values()):
                return self.fail(1, "name_taken")
            self.started += 1
            address = f"t{self.started}"
            self.terminals[address] = {"address": address, "labels": labels, "state": "live", "pid": None,
                                       "status": None, "name": name,
                                       "rm": "--rm" in rest[: rest.index("--")]}
            return self.ok(self.short(self.terminals[address]))
        if verb == "ls":
            key, value = rest[rest.index("--label") + 1].split("=", 1)
            rows = [t for t in self.terminals.values()
                    if t["labels"].get(key) == value and ("--all" in rest or t["state"] == "live")]
            return self.ok({"terminals": [self.short(t) for t in rows], "hidden_finished": 0})
        terminal = self.terminals.get(rest[0])
        if verb == "wait" and self.waits:
            reply = self.waits.pop(0)
            return self.ok({"terminal": rest[0], "ended": reply["reason"] == "exit", "turn": 0, **reply},
                           reply.get("exit_code") or 0)
        if terminal is None:
            return self.fail(3, "not_found")
        if verb == "wait":
            return self.ok({"terminal": rest[0], "ended": False, "reason": "timeout", "turn": 0}, 124)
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
            if self.screens:
                self.screen = self.screens.pop(0)
            return self.ok({"text": self.screen, "complete": True, "how": "screen"})
        if verb == "label":
            terminal["labels"].update(pair.split("=", 1) for pair in rest[1:-1])
            return self.ok(terminal)
        raise AssertionError(command)

    @staticmethod
    def ok(data, code=0):
        return subprocess.CompletedProcess([], code, json.dumps(data), "")

    @staticmethod
    def short(terminal):
        return {key: terminal[key] for key in ("address", "name", "state") if key in terminal}

    @staticmethod
    def fail(code, kind, message=None):
        error = {"error": {"kind": kind, "message": message or kind, "hint": ""}}
        return subprocess.CompletedProcess([], code, "", json.dumps(error))

    def verbs(self):
        return [call[0] for call in self.calls]

    def exit_all(self):
        """The programs end; ``--rm`` removes their terminals."""
        self.terminals.clear()


@pytest.fixture
def hc(monkeypatch):
    fake = FakeHerdr()
    monkeypatch.setattr(herdr, "_RUNNER", fake)
    monkeypatch.setattr(herdr, "is_herdr_core_available", lambda env=None: True)
    return fake


def in_terminal(store, tmp_path, hc, role="scout"):
    return start(store, tmp_path, role=role, dispatch_mode="herdr-core", herdr_runner=hc)


def test_herdr_run_command_and_parse(tmp_path, hc):
    out = herdr.run_worker_terminal(["prog", "--flag"], cwd=tmp_path, mission_id="m1", role="scout",
                                    spawn_token="tok", runner=hc)
    assert out["terminal_id"] == "t1" and out["pid"] is None and out["raw"]["address"] == "t1"
    assert hc.calls[1] == ["get", "t1", "--json"]
    assert hc.calls[0] == [
        "run", "--bg", "--rm", "--json", "--name", herdr.sanitize_terminal_name("m1", "scout", "tok"),
        "--cwd", str(tmp_path.resolve()), "--label", "asw.mission=m1", "--label", "asw.role=scout",
        "--label", "asw.token=tok", "--", "prog", "--flag"]
    herdr.run_worker_terminal(["p"], cwd=tmp_path, mission_id="m1", role="b", spawn_token="t",
                              auto_rm=False, runner=hc)
    assert "--rm" not in hc.calls[-2]


@pytest.mark.parametrize("reply", [
    FakeHerdr.fail(1, "spawn_failed"), subprocess.CompletedProcess([], 0, "not json", ""),
    FakeHerdr.ok({"state": "live"}), FakeHerdr.ok({"address": "-x"}),
])
def test_herdr_run_errors(tmp_path, reply):
    with pytest.raises(RuntimeError):
        herdr.run_worker_terminal(["p"], cwd=tmp_path, mission_id="m", role="r", spawn_token="t",
                                  runner=lambda *a, **k: reply)


def test_herdr_runner_timeouts_and_missing_binary_are_errors():
    for error in (subprocess.TimeoutExpired("herdr-core", 1), FileNotFoundError("herdr-core")):
        def boom(*a, error=error, **k):
            raise error
        with pytest.raises(herdr.HerdrError):
            herdr.working_mission_roles("m1", runner=boom)


def test_herdr_terminal_names():
    names = [herdr.sanitize_terminal_name(m, r) for m, r in [
        ("m1", "scout"), ("m1", "Scout"), ("a-b", "c"), ("a", "b-c"), ("m" * 40, "one"), ("m" * 40, "two"),
        ("_", "."), ("Ünïcode mission", "r/ole")]]
    assert len(set(names)) == len(names)
    assert all(re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", name) for name in names)


def test_herdr_ls_parsing_and_working_roles():
    rows = [
        {"address": "t1", "labels": {"asw.mission": "m1", "asw.role": "b"}, "state": "live",
         "status": {"state": "idle"}, "pid": 7},
        {"address": "t2", "labels": {"asw.mission": "m1"}, "name": "named", "state": "live", "status": None},
        {"address": "t3", "labels": {"asw.mission": "m1", "asw.role": "done"}, "state": "finished"},
    ]
    seen = []

    def runner(command, **kwargs):
        seen.append(command[1:])
        return FakeHerdr.ok({"terminals": rows, "hidden_finished": 0})

    listed = herdr.list_mission_terminals("m1", include_finished=True, runner=runner)
    assert seen[0] == ["ls", "--json", "--all", "--label", "asw.mission=m1"]
    assert [(t["terminal_id"], t["role"], t["status"], t["pid"], t["live"]) for t in listed] == [
        ("t1", "b", "idle", 7, True), ("t2", "named", "live", None, True), ("t3", "done", "finished", None, False)]
    assert herdr.working_mission_roles("m1", runner=runner) == ["b", "named"]
    assert seen[1] == ["ls", "--json", "--label", "asw.mission=m1"]
    for bad in (FakeHerdr.ok({"nope": 1}), FakeHerdr.fail(1, "boom"), subprocess.CompletedProcess([], 0, "", "")):
        with pytest.raises(herdr.HerdrError):
            herdr.working_mission_roles("m1", runner=lambda *a, **k: bad)


def test_herdr_ls_looks_up_short_rows_and_skips_vanished_ones():
    def runner(command, **kwargs):
        if command[1] == "ls":
            return FakeHerdr.ok({"terminals": [{"address": "t1", "state": "live"}, {"address": "t2", "state": "live"}]})
        if command[2] == "t2":
            return FakeHerdr.fail(3, "not_found")
        return FakeHerdr.ok({"address": "t1", "state": "live", "pid": 9,
                             "labels": {"asw.mission": "m1", "asw.role": "r", "asw.token": "k"}})

    listed = herdr.list_mission_terminals("m1", runner=runner)
    assert [(t["role"], t["token"], t["pid"]) for t in listed] == [("r", "k", 9)]


def test_herdr_run_takes_the_pid_from_get(tmp_path):
    def runner(command, **kwargs):
        if command[1] == "run":
            return FakeHerdr.ok({"address": "t1"})
        return FakeHerdr.ok({"address": "t1", "pid": 42,
                             "labels": {"asw.mission": "m", "asw.role": "r", "asw.token": "t"}})

    out = herdr.run_worker_terminal(["p"], cwd=tmp_path, mission_id="m", role="r", spawn_token="t", runner=runner)
    assert out["pid"] == 42


def test_herdr_wait_read_label_commands(tmp_path, hc):
    in_dir = {"cwd": tmp_path, "mission_id": "m1", "role": "r", "spawn_token": "t", "runner": hc}
    tid = herdr.run_worker_terminal(["p"], **in_dir)["terminal_id"]
    hc.waits = [{"reason": "exit", "exit_code": 3}]  # the CLI's own exit code is the program's
    assert herdr.wait_terminal(tid, timeout_s=9, runner=hc)["exit_code"] == 3
    assert hc.calls[-1] == ["wait", tid, "--timeout", "9", "--json"]
    assert herdr.wait_terminal("t99", runner=hc)["reason"] == "not_found"
    assert herdr.read_terminal(tid, lines=5, runner=hc) == "screen"
    assert hc.calls[-1] == ["read", tid, "--lines", "5", "--json"]
    assert herdr.label_terminal(tid, {"asw.state": "done"}, runner=hc)["labels"]["asw.state"] == "done"
    assert hc.calls[-1] == ["label", tid, "asw.state=done", "--json"]


def test_herdr_kill_and_remove(tmp_path, hc):
    tid = herdr.run_worker_terminal(["p"], cwd=tmp_path, mission_id="m1", role="r", spawn_token="t",
                                    runner=hc)["terminal_id"]
    labels = herdr.launch_labels("m1", "r", "t")
    assert herdr.kill_and_remove_terminal(tid, labels=labels, runner=hc) == {
        "terminal_id": tid, "killed": True, "removed": True}
    assert hc.calls[-1] == ["kill", tid, "--json"] and hc.terminals == {}  # it answered "was removed": no rm needed
    assert herdr.kill_and_remove_terminal(tid, labels=labels, runner=hc) == {
        "terminal_id": tid, "killed": False, "removed": False, "skipped": "already removed"}

    def fresh(role="r"):
        address = herdr.run_worker_terminal(["p"], cwd=tmp_path, mission_id="m1", role=role,
                                            spawn_token="t", auto_rm=False, runner=hc)["terminal_id"]
        return address, herdr.launch_labels("m1", role, "t")

    tid, labels = fresh("r1")
    hc.errors = {"kill": (11, "finished"), "rm": (3, "not_found")}
    assert not herdr.kill_and_remove_terminal(tid, labels=labels, runner=hc)["removed"]
    tid, labels = fresh("r2")
    hc.errors = {"kill": (1, "internal")}
    with pytest.raises(herdr.HerdrError):
        herdr.kill_and_remove_terminal(tid, labels=labels, runner=hc)
    tid, labels = fresh("r3")
    hc.errors = {"kill": (11, "finished"), "rm": (1, "internal")}
    with pytest.raises(herdr.HerdrError):
        herdr.kill_and_remove_terminal(tid, labels=labels, runner=hc)
    assert [v for v in hc.verbs()[-6:] if v in ("rm", "wait")][-3:] == ["rm", "wait", "rm"]  # one retry
    hc.errors = {}
    kept, kept_labels = fresh("k")
    assert herdr.kill_and_remove_terminal(kept, labels=kept_labels, runner=hc) == {
        "terminal_id": kept, "killed": True, "removed": True}
    assert kept not in hc.terminals


@pytest.mark.parametrize("bad", ["", None, "-t1", "--all", "scout", "t1 t2"])
def test_herdr_never_runs_a_command_without_a_real_address(bad):
    for call in (herdr.kill_and_remove_terminal, herdr.wait_terminal, herdr.read_terminal):
        with pytest.raises(ValueError):
            call(bad, runner=lambda *a, **k: pytest.fail("must not run"))


def test_herdr_never_kills_the_callers_own_terminal():
    out = herdr.kill_and_remove_terminal(
        "t7", runner=lambda *a, **k: pytest.fail("must not run"), env={"HC_TERMINAL_ID": "t7"})
    assert out["skipped"] == "own terminal"


def test_herdr_availability(monkeypatch):
    monkeypatch.setattr(herdr.shutil, "which", lambda name: "/bin/hc")
    assert herdr.is_herdr_core_available({"HC_TERMINAL_SOCKET": "/s"})
    assert not herdr.is_herdr_core_available({})
    monkeypatch.setattr(herdr.shutil, "which", lambda name: None)
    assert not herdr.is_herdr_core_available({"HC_TERMINAL_SOCKET": "/s"})


def test_herdr_spawn_is_write_ahead_and_records_the_terminal(mission, tmp_path, hc, monkeypatch):
    store, _ = mission
    monkeypatch.setattr(spawn.subprocess, "Popen", lambda *a, **k: pytest.fail("no direct launch"))
    seen = []
    hc.on_run = lambda: seen.append([e.event_type for e in store.events("m1")][2:])
    record = in_terminal(store, tmp_path, hc)

    assert seen == [[EventType.WORKER_SPAWNING]]
    assert (record.terminal_id, record.dispatch_mode, record.pid) == ("t1", "herdr-core", 0)
    details = state_of(store).workers["scout"]["details"]
    assert (details["terminal_id"], details["dispatch_mode"], details["pid"]) == ("t1", "herdr-core", None)
    run = hc.calls[0]
    argv = run[run.index("--") + 1:]
    assert argv[0] == sys.executable and argv[-3:] == python(SLEEP)  # the allowlist shim, then the worker command
    isolation = json.loads(argv[argv.index("--") - 1])["set"]
    assert isolation["ASW_SPAWN_TOKEN"] == record.spawn_token and isolation["ASW_ROLE"] == "scout"

    gate = check_g1_liveness(state_of(store), herdr_working_roles_fn=lambda: herdr.working_mission_roles("m1"))
    assert not gate["passed"] and gate["herdr_working"] == ["scout"]
    complete(store, "scout")  # the ledger says done, Herdr still shows it live
    gate = check_g1_liveness(state_of(store), herdr_working_roles_fn=lambda: herdr.working_mission_roles("m1"))
    assert not gate["passed"] and gate["active_workers"] == [] and gate["herdr_working"] == ["scout"]


def test_herdr_spawn_passes_the_guard_flags(mission, tmp_path, hc):
    store, _ = mission
    spawn_worker(store, "m1", policy(), "brief", tmp_path, dispatch_mode="herdr-core", herdr_runner=hc)
    run = hc.calls[0]
    argv = run[run.index("--") + 1:]
    assert "claude" in argv and "--allowedTools" in argv and "--settings" in argv


def test_herdr_failed_launch_records_fail_or_stays_blocking(mission, tmp_path, hc):
    store, _ = mission
    hc.errors = {"run": (1, "spawn_failed")}
    with pytest.raises(herdr.HerdrError):
        in_terminal(store, tmp_path, hc)
    assert state_of(store).workers["scout"]["state"] == "FAILED"
    hc.errors = {"run": (1, "boom"), "ls": (1, "boom")}  # cannot tell whether a terminal exists
    with pytest.raises(herdr.HerdrError):
        in_terminal(store, tmp_path, hc, role="other")
    assert state_of(store).workers["other"]["state"] == "SPAWNING"


def test_herdr_terminal_discarded_if_reaped_during_launch(mission, tmp_path, hc):
    store, _ = mission
    hc.on_run = lambda: store.append("m1", EventType.WORKER_REAP, {"reason": "raced"}, "scout")
    with pytest.raises(RuntimeError, match="reaped or closed"):
        in_terminal(store, tmp_path, hc)
    assert hc.terminals == {} and hc.verbs() == ["run", "get", "get", "kill"]
    assert count(store, EventType.WORKER_RUNNING) == 0


def test_herdr_reap_discards_the_terminal(mission, tmp_path, hc):
    store, _ = mission
    record = in_terminal(store, tmp_path, hc)
    hc.errors = {"kill": (1, "internal")}
    with pytest.raises(herdr.HerdrError):
        reap_worker(store, "m1", "scout", "r", herdr_runner=hc)
    assert state_of(store).workers["scout"]["state"] == "RUNNING"  # not reaped while it may live
    hc.errors = {}
    reap_worker(store, "m1", "scout", "r", herdr_runner=hc)
    assert hc.terminals == {} and ["kill", record.terminal_id, "--json"] in hc.calls
    assert state_of(store).workers["scout"]["state"] == "REAPED"


def test_herdr_reap_finds_a_terminal_known_only_by_its_token(mission, tmp_path, hc):
    store, _ = mission
    with pytest.raises(SimulatedCrashBeforeExec):
        start(store, tmp_path, dispatch_mode="herdr-core", herdr_runner=hc, inject_crash_before_exec=True)
    token = state_of(store).workers["scout"]["details"]["spawn_token"]
    for spawn_token in (token, "another-ledger"):  # same mission id and role elsewhere
        herdr.run_worker_terminal(["p"], cwd=tmp_path, mission_id="m1", role="scout",
                                  spawn_token=spawn_token, runner=hc)
    reap_worker(store, "m1", "scout", "crashed mid-launch", herdr_runner=hc)
    assert [t["labels"]["asw.token"] for t in hc.terminals.values()] == ["another-ledger"]


def test_herdr_retry_while_the_old_terminal_is_still_live(mission, tmp_path, capsys, hc):
    store, flags = mission
    assert run_json(capsys, *herdr_spawn_args(flags, tmp_path))[0] == 0
    assert run_json(capsys, "collect", *flags, "scout", "--fail", "gave up")[0] == 0
    code, out = run_json(capsys, *herdr_spawn_args(flags, tmp_path))
    assert code == 0, out
    names = [call[call.index("--name") + 1] for call in hc.calls if call[0] == "run"]
    assert len(set(names)) == 2 and list(hc.terminals) == ["t2"]  # recording the failure ended the first one
    complete(store, "scout")
    code, out = run_json(capsys, "finish", *flags)
    assert code == 1 and out["gate_results"]["G1"]["herdr_working"] == ["scout"]
    assert run_json(capsys, "reap", *flags, "--role", "scout")[0] == 0 and hc.terminals == {}
    assert run_json(capsys, "finish", *flags)[0] == 0


def test_herdr_respawn_while_the_failed_launch_terminal_survives(mission, tmp_path, capsys, hc):
    store, flags = mission
    assert run_json(capsys, *herdr_spawn_args(flags, tmp_path))[0] == 0
    hc.errors = {"kill": (1, "internal")}
    code, out = run_json(capsys, "collect", *flags, "scout", "--fail", "gave up")
    assert code == 1 and out["ok"] is False
    assert state_of(store).workers["scout"]["state"] == "FAILED"
    assert list(hc.terminals) == ["t1"]  # failure recorded, old terminal still alive
    hc.errors = {}
    code, out = run_json(capsys, *herdr_spawn_args(flags, tmp_path))
    assert code == 0, out
    names = [call[call.index("--name") + 1] for call in hc.calls if call[0] == "run"]
    assert len(set(names)) == 2 and set(hc.terminals) == {"t1", "t2"}
    complete(store, "scout")
    code, out = run_json(capsys, "finish", *flags)
    assert code == 1 and out["gate_results"]["G1"]["herdr_working"] == ["scout"]
    assert run_json(capsys, "reap", *flags, "--role", "scout")[0] == 0 and hc.terminals == {}
    assert run_json(capsys, "finish", *flags)[0] == 0


def test_herdr_terminate_losers(mission, tmp_path, hc):
    store, _ = mission
    winner, loser, other = (in_terminal(store, tmp_path, hc, role=r) for r in ("winner", "loser", "other"))
    assert terminate_losers([winner, loser, other], "winner", herdr_runner=hc) == ["loser", "other"]
    assert list(hc.terminals) == [winner.terminal_id]
    assert terminate_losers([winner, loser, other], "winner", herdr_runner=hc) == []


def test_herdr_wait_ignores_checkins_and_reports_exit(mission, tmp_path, hc):
    store, _ = mission
    record = in_terminal(store, tmp_path, hc)
    hc.waits = [{"reason": "message"}, {"reason": "timeout"}, {"reason": "exit", "exit_code": 4}]
    began = time.monotonic()
    outcome = wait_worker(record, wall_timeout_s=30, poll_interval_s=0.01, herdr_runner=hc)
    assert time.monotonic() - began >= 1.0  # a pending message must not spin the loop
    assert (outcome.exit_code, outcome.timed_out, outcome.stalled) == (4, False, False)
    assert [v for v in hc.verbs() if v != "read"] == [
        "run", "get", "wait", "get", "wait", "get", "wait", "get", "get", "kill"]
    assert hc.verbs().count("read") == 3 and hc.terminals == {}  # the screen is read after every wait
    assert record.log_path.read_text() == "screen"
    outcome = wait_worker(record, wall_timeout_s=30, herdr_runner=hc)  # already removed by --rm
    assert outcome.exit_code is None and not outcome.timed_out


def test_herdr_wait_timeout_kills_and_removes(mission, tmp_path, hc):
    store, _ = mission
    record = in_terminal(store, tmp_path, hc)
    began = time.monotonic()
    outcome = wait_worker(record, wall_timeout_s=0.2, poll_interval_s=0.02, herdr_runner=hc)
    assert outcome.timed_out and time.monotonic() - began < 5 and hc.terminals == {}
    assert hc.verbs()[-2:] == ["get", "kill"]


@pytest.fixture
def no_signals(monkeypatch):
    """Make any pgid look alive and owned, and fail if one is signalled."""
    monkeypatch.setattr(spawn, "is_group_alive", lambda pgid: True)
    monkeypatch.setattr(spawn, "_process_info", lambda pid: ("S", "someone else"))
    monkeypatch.setattr(spawn.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(spawn, "kill_process_group", lambda *a: pytest.fail("signalled a process group"))


@pytest.mark.parametrize("wall", [0, -5])
def test_herdr_wait_expired_deadline_never_waits(mission, tmp_path, hc, wall):
    store, _ = mission
    record = in_terminal(store, tmp_path, hc)
    hc.calls.clear()
    outcome = wait_worker(record, wall_timeout_s=wall, herdr_runner=hc)
    assert outcome.timed_out and outcome.exit_code is None
    assert hc.verbs() == ["get", "kill"] and hc.terminals == {}


def hanging_wait(hc, before=lambda: None):
    def runner(command, **kwargs):
        if command[1] == "wait":
            hc.calls.append(command[1:])
            before()
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return hc(command, **kwargs)

    return runner


@pytest.mark.parametrize("wall", [0.5, 1800])
def test_herdr_wait_subprocess_timeout_still_kills_and_removes(mission, tmp_path, hc, wall):
    store, _ = mission
    record = in_terminal(store, tmp_path, hc)
    outcome = wait_worker(record, wall_timeout_s=wall, herdr_runner=hanging_wait(hc))
    assert outcome.timed_out and hc.verbs()[-3:] == ["wait", "get", "kill"] and hc.terminals == {}


def test_herdr_wait_other_errors_kill_only_past_the_deadline(mission, tmp_path, hc):
    store, _ = mission
    record = in_terminal(store, tmp_path, hc)

    def failing(delay):
        def runner(command, **kwargs):
            if command[1] == "wait":
                time.sleep(delay)
                return FakeHerdr.fail(1, "internal")
            return hc(command, **kwargs)

        return runner

    with pytest.raises(herdr.HerdrError):
        wait_worker(record, wall_timeout_s=30, herdr_runner=failing(0))
    assert list(hc.terminals) == [record.terminal_id]
    assert wait_worker(record, wall_timeout_s=0.05, herdr_runner=failing(0.1)).timed_out
    assert hc.terminals == {}


def test_herdr_wait_raises_if_the_terminal_cannot_be_killed(mission, tmp_path, hc):
    store, _ = mission
    record = in_terminal(store, tmp_path, hc)
    hc.errors = {"kill": (1, "internal")}
    with pytest.raises(herdr.HerdrError):  # never report a clean timeout for a live terminal
        wait_worker(record, wall_timeout_s=0, herdr_runner=hc)


def test_herdr_cli_wait_records_failure_when_the_wait_hangs(mission, tmp_path, capsys, hc, monkeypatch):
    store, flags = mission
    run_json(capsys, *herdr_spawn_args(flags, tmp_path))
    monkeypatch.setattr(herdr, "_RUNNER", hanging_wait(hc))
    code, out = run_json(capsys, "collect", *flags, "scout")
    assert code == 1 and out["wait"]["timed_out"] and out["state"] == "FAILED" and hc.terminals == {}


def stale_record(**changes):
    values = dict(mission_id="m1", role="loser", spawn_token="tok", harness="claude",
                  provider_family="anthropic", pid=12345, pgid=12345, command=(), log_path=Path("log"),
                  prompt_path=Path("prompt"), terminal_id="t1", dispatch_mode="herdr-core")
    return spawn.SpawnRecord(**{**values, **changes})


@pytest.mark.parametrize("changes", [{}, {"terminal_id": None}, {"dispatch_mode": "headless"}])
def test_herdr_terminate_losers_never_signals_a_pgid(no_signals, changes):
    gone_runner = lambda *a, **k: FakeHerdr.fail(3, "not_found")
    assert terminate_losers([stale_record(**changes)], "winner", herdr_runner=gone_runner) == []


def test_herdr_wait_never_signals_a_pgid(no_signals):
    gone_runner = lambda *a, **k: FakeHerdr.fail(3, "not_found")
    for wall in (0, 30):
        wait_worker(stale_record(), wall_timeout_s=wall, herdr_runner=gone_runner)


def result_file(tmp_path, role="scout"):
    path = tmp_path / f"{role}.json"
    path.write_text(json.dumps({"role": role, "status": "PASS", "summary": "s"}))
    return str(path)


def herdr_spawn_args(flags, tmp_path, role="scout"):
    return [*spawn_args(flags, tmp_path, "pass", role=role), "--dispatch", "herdr-core"]


def test_herdr_cli_complete_discards_the_terminal(mission, tmp_path, capsys, hc):
    store, flags = mission
    code, out = run_json(capsys, *herdr_spawn_args(flags, tmp_path))
    assert code == 0 and out["spawn"]["terminal_id"] == "t1" and out["spawn"]["dispatch_mode"] == "herdr-core"
    code, out = run_json(capsys, "collect", *flags, "scout", "--result-file", result_file(tmp_path))
    assert code == 0 and out["herdr_cleanup"]["removed"] and hc.terminals == {}
    assert hc.verbs()[-2:] == ["get", "kill"]


@pytest.mark.parametrize("own, broken", [(True, False), (False, True)])
def test_herdr_cli_complete_survives_own_terminal_and_failures(
    mission, tmp_path, capsys, hc, monkeypatch, own, broken
):
    store, flags = mission
    run_json(capsys, *herdr_spawn_args(flags, tmp_path))
    if own:
        monkeypatch.setenv("HC_TERMINAL_ID", "t1")
    if broken:
        hc.errors = {"kill": (1, "internal")}
    code, out = run_json(capsys, "collect", *flags, "scout", "--result-file", result_file(tmp_path))
    assert state_of(store).workers["scout"]["state"] == "COMPLETED"
    assert list(hc.terminals) == ["t1"]
    if own:
        assert code == 0 and out["herdr_cleanup"]["skipped"] == "own terminal"
    else:
        assert code != 0 and out["ok"] is False and out["herdr_cleanup"]["error"]


def test_herdr_cli_finish_asks_herdr_and_fails_closed(mission, tmp_path, capsys, hc):
    store, flags = mission
    run_json(capsys, *herdr_spawn_args(flags, tmp_path))
    complete(store, "scout")  # ledger only: the terminal stays
    code, out = run_json(capsys, "finish", *flags)
    assert code == 1 and out["gate_results"]["G1"]["herdr_working"] == ["scout"]
    hc.errors = {"ls": (1, "internal")}
    code, out = run_json(capsys, "finish", *flags)
    assert code == 2 and state_of(store).status == "ACTIVE"
    hc.errors = {}
    hc.exit_all()
    assert run_json(capsys, "finish", *flags)[0] == 0


def test_herdr_cli_finish_asks_only_when_needed(mission, capsys, hc):
    store, flags = mission
    hc.terminals["t5"] = {"address": "t5", "labels": {"asw.mission": "m1", "asw.role": "stray"}, "state": "live"}
    code, out = run_json(capsys, "finish", *flags, "--check-herdr")
    assert code == 1 and out["gate_results"]["G1"]["herdr_working"] == ["stray"]
    hc.calls.clear()
    assert run_json(capsys, "finish", *flags)[0] == 0 and hc.calls == []


def test_herdr_cli_collect_and_reap(mission, tmp_path, capsys, hc):
    store, flags = mission
    run_json(capsys, *herdr_spawn_args(flags, tmp_path))
    code, out = run_json(capsys, "collect", *flags, "scout", "--no-block")
    assert code == 0 and out["launched"] and out["alive"]
    code, out = run_json(capsys, "collect", *flags, "scout", "--wall-timeout", "0.2")
    assert code == 1 and out["wait"]["timed_out"] and out["state"] == "FAILED" and hc.terminals == {}
    code, out = run_json(capsys, "collect", *flags, "scout")  # already failed: nothing more is recorded
    assert code == 1 and out["event"] is None and out["state"] == "FAILED"
    run_json(capsys, *herdr_spawn_args(flags, tmp_path, role="two"))
    assert run_json(capsys, "reap", *flags, "--role", "two")[0] == 0 and hc.terminals == {}


def test_herdr_cli_spawn_needs_a_server_before_writing(mission, tmp_path, capsys, monkeypatch):
    store, flags = mission
    monkeypatch.setattr(herdr, "is_herdr_core_available", lambda env=None: False)
    code, out = run_json(capsys, *herdr_spawn_args(flags, tmp_path))
    assert code == 2 and "herdr-core" in out["message"] and len(store.events("m1")) == 2


MODELS_TOML = """
[runtime]
dispatch_mode = "herdr-core"

[roles.worker]
provider_family = "anthropic"
model = "base-model"

[roles.worker.models.anthropic]
model = "worker-claude"
effort = "medium"

[roles.scout]
provider_family = "google"
model = "scout-default"
effort = "low"

[roles.scout.models.google]
model = "scout-gemini"
effort = "high"

[roles.scout.models.openai]
model = "scout-codex"
effort = "max"

[domains.codebase_readonly]
read_only = true
"""


@pytest.mark.parametrize(
    "role, extra, model, effort",
    [
        ("scout", [], "scout-gemini", "high"),
        ("scout", ["--provider", "openai"], "scout-codex", "max"),
        ("scout", ["--effort", "xhigh"], "scout-gemini", "xhigh"),
        ("helper", [], "worker-claude", "medium"),
        ("helper", ["--role-profile", "scout"], "scout-gemini", "high"),
        ("scout", ["--model", "scout-default"], "scout-default", "high"),
    ],
)
def test_cli_spawn_resolves_model_effort_and_dispatch(
    mission, tmp_path, capsys, hc, monkeypatch, role, extra, model, effort
):
    store, flags = mission
    config = tmp_path / "models.toml"
    config.write_text(MODELS_TOML)
    built = []
    real = cli.build_worker_policy
    monkeypatch.setattr(cli, "build_worker_policy", lambda *a, **k: built.append(real(*a, **k)) or built[-1])
    code, out = run_json(capsys, "spawn", *flags, role, "s", "--work-dir", str(tmp_path),
                         "--config", str(config), *extra)
    assert code == 0, out
    assert (built[0].model, built[0].effort) == (model, effort)
    assert out["spawn"]["dispatch_mode"] == "herdr-core"  # the configured default
    assert hc.calls[0][hc.calls[0].index("--model") + 1] == model


def test_cli_spawn_rejects_model_outside_role_config(mission, tmp_path, capsys):
    store, flags = mission
    config = tmp_path / "models.toml"
    config.write_text(MODELS_TOML)
    code, out = run_json(
        capsys, "spawn", *flags, "writer-b", "s",
        "--work-dir", str(tmp_path), "--config", str(config), "--model", "claude-opus-5-5",
    )
    assert code == 2
    assert "not allowed for role profile 'worker'" in out["message"]
    assert len(store.events("m1")) == 2


def test_cli_spawn_rejects_unknown_role_profile(mission, tmp_path, capsys):
    store, flags = mission
    code, _ = run_json(capsys, *spawn_args(flags, tmp_path, "pass"), "--role-profile", "nope")
    assert code == 2 and len(store.events("m1")) == 2


def test_cli_spawn_with_the_repo_config_stays_headless(mission, tmp_path, capsys):
    store, flags = mission
    code, out = run_json(capsys, *spawn_args(flags, tmp_path, "pass"))
    assert code == 0 and out["spawn"]["dispatch_mode"] == "headless" and out["spawn"]["terminal_id"] is None
    code, out = run_json(capsys, "collect", *flags, "scout")  # a headless wait: the worker prints no result
    assert code == 1 and out["reason"].startswith("bad_result")


# --- effort, pi tools, terminal stall polling (Wave 2) ----------------------


def worker_policy(provider, domain="codebase_readonly", effort=None, model="m"):
    return build_worker_policy("scout", domain, provider, model, config=CONFIG, effort=effort)


@pytest.mark.parametrize(
    "provider, expected",
    [("anthropic", ["--effort", "high"]), ("google", ["--effort", "high"]),
     ("pi", ["--thinking", "high"]), ("openai", ["-c", "model_reasoning_effort=high"])],
)
def test_effort_is_forwarded_to_each_cli(tmp_path, provider, expected):
    worker, plain = worker_policy(provider, effort="high"), worker_policy(provider)
    command = build_headless_command(worker, compile_harness_guard(worker, tmp_path), tmp_path / "b.md")
    at = command.index(expected[0])
    assert command[at:at + len(expected)] == expected and command.count(expected[0]) == 1
    without = build_headless_command(plain, compile_harness_guard(plain, tmp_path), tmp_path / "b.md")
    assert not {"--effort", "--thinking"} & set(without) and "model_reasoning_effort=high" not in without


@pytest.mark.parametrize("effort", ["", "--model", "-x", "a b", "high;ls"])
def test_invalid_effort_is_refused(tmp_path, effort):
    worker = worker_policy("anthropic", effort=effort)
    with pytest.raises(ValueError, match="Invalid effort"):
        build_headless_command(worker, compile_harness_guard(worker, tmp_path), tmp_path / "b.md")


FORBIDDEN_STARTUP_FLAGS = (
    "--setting-sources", "--bare", "--safe-mode", "--no-context-files", "--no-extensions",
)


def test_pi_read_only_and_write_workers_get_mapped_tools_and_lean_flags(tmp_path):
    brief = tmp_path / "b.md"
    worker = worker_policy("pi")
    command = build_headless_command(worker, compile_harness_guard(worker, tmp_path), brief)
    assert command[command.index("--tools") + 1] == "read,find,grep"
    for flag in ("--no-mcp", "--no-skills", "--no-prompt-templates", "-e"):
        assert flag in command
    assert not any(flag in command for flag in FORBIDDEN_STARTUP_FLAGS)
    assert "bash" not in command[command.index("--tools") + 1].split(",")

    writer = worker_policy("pi", "codebase_write")
    write_cmd = build_headless_command(writer, compile_harness_guard(writer, tmp_path), brief)
    assert write_cmd[write_cmd.index("--tools") + 1] == "read,find,grep,edit,write,bash"
    for flag in ("--no-mcp", "--no-skills", "--no-prompt-templates", "-e"):
        assert flag in write_cmd
    assert not any(flag in write_cmd for flag in FORBIDDEN_STARTUP_FLAGS)

    docs = worker_policy("pi", "docs")
    docs_cmd = build_headless_command(docs, compile_harness_guard(docs, tmp_path), brief)
    assert docs_cmd[docs_cmd.index("--tools") + 1] == "read,find,grep,edit,write"

    all_names = build_worker_policy(
        "coder", "codebase_write", "pi", "m", config=CONFIG,
        allowed_tools=["Read", "view_file", "Glob", "find", "Grep", "ls", "list_dir", "Edit", "Write", "Bash"],
    )
    all_cmd = build_headless_command(all_names, compile_harness_guard(all_names, tmp_path), brief)
    assert all_cmd[all_cmd.index("--tools") + 1] == "read,find,grep,ls,edit,write,bash"

    for domain in ("codebase_readonly", "codebase_write"):
        empty = build_worker_policy("scout", domain, "pi", "m", config=CONFIG, allowed_tools=[])
        empty_cmd = build_headless_command(empty, compile_harness_guard(empty, tmp_path), brief)
        assert "--no-tools" in empty_cmd and "--tools" not in empty_cmd
        for flag in ("--no-mcp", "--no-skills", "--no-prompt-templates"):
            assert flag in empty_cmd

    # Even if a read-only policy is constructed bypassing build_worker_policy, write tools are refused.
    for bad in ("Write", "Edit", "Bash"):
        forged = dataclasses.replace(worker, allowed_tools=("Read", bad))
        with pytest.raises(ValueError, match="read-only pi tool"):
            spawn._pi_tool_flags(forged)
    unknown = build_worker_policy("coder", "codebase_write", "pi", "m", config=CONFIG, allowed_tools=["WebFetch"])
    with pytest.raises(ValueError, match="No pi tool"):
        spawn._pi_tool_flags(unknown)


@pytest.mark.parametrize("domain", ["codebase_readonly", "docs", "codebase_write"])
def test_pi_guard_hook_matches_launched_tools_across_domains(tmp_path, domain):
    worker = worker_policy("pi", domain)
    guard = compile_harness_guard(worker, tmp_path / domain)
    command = build_headless_command(worker, guard, tmp_path / "b.md")
    launched = command[command.index("--tools") + 1].split(",")
    known_pi_tools = sorted(set(spawn.PI_TOOLS.values()))
    assert set(launched) <= set(known_pi_tools)
    assert "find" in launched

    cases = [
        (tool, {"command": "echo ok"} if tool == "bash" else {"path": "app.py"})
        for tool in known_pi_tools
    ]
    hook = guard.hook_path.with_name("pre_tool_use.py")
    for tool, tool_input in cases:
        check = subprocess.run(
            [sys.executable, "-I", str(hook)],
            input=json.dumps({"tool_name": tool, "tool_input": tool_input}),
            text=True, capture_output=True, timeout=5,
        )
        if tool in launched:
            assert check.returncode == 0, (domain, tool, check.stderr)
        else:
            assert check.returncode == 2, (domain, tool, check.stderr)
            assert "Tool blocked by worker policy" in check.stderr

    node = shutil.which("node")
    if node is not None:
        script = """
import fs from "node:fs";
let check;
const { default: guard } = await import(process.argv[1]);
guard({ on: (name, handler) => { if (name === "tool_call") check = handler; } });
const cases = JSON.parse(fs.readFileSync(0, "utf8"));
const results = cases.map(([toolName, input]) => Boolean(check({ toolName, input })?.block));
console.log(JSON.stringify(results));
"""
        run = subprocess.run(
            [node, "--input-type=module", "-e", script, str(guard.hook_path)],
            input=json.dumps(cases),
            text=True, capture_output=True, check=True, timeout=15,
        )
        assert json.loads(run.stdout) == [tool not in launched for tool, _ in cases]


def test_claude_workers_get_lean_startup_flags_and_tools(tmp_path):
    brief = tmp_path / "b.md"
    for domain, expected_tools in (
        ("codebase_readonly", "Read,Glob,Grep"),
        ("codebase_write", "Read,Glob,Grep,Edit,Write,Bash"),
    ):
        worker = worker_policy("anthropic", domain, model="default")
        guard = compile_harness_guard(worker, tmp_path)
        command = build_headless_command(worker, guard, brief)
        assert "--strict-mcp-config" in command and "--disable-slash-commands" in command
        assert not any(flag in command for flag in FORBIDDEN_STARTUP_FLAGS)
        idx = command.index("--tools")
        assert command[idx + 1] == expected_tools
        assert "StructuredOutput" not in command[idx + 1].split(",")
        assert "StructuredOutput" in command[command.index("--allowedTools") + 1].split(",")
        # --tools is variadic: it must always be followed by another flag, never by the prompt.
        assert command[idx + 2].startswith("-") and command[idx + 2] != command[-1]

    empty = build_worker_policy("scout", "codebase_readonly", "anthropic", "default", config=CONFIG, allowed_tools=[])
    empty_cmd = build_headless_command(empty, compile_harness_guard(empty, tmp_path), brief)
    idx = empty_cmd.index("--tools")
    assert empty_cmd[idx + 1] == ""
    assert empty_cmd[idx + 2].startswith("-") and empty_cmd[idx + 2] != empty_cmd[-1]
    assert empty_cmd[empty_cmd.index("--allowedTools") + 1] == "StructuredOutput"

    explicit = build_worker_policy(
        "coder", "codebase_write", "anthropic", "sonnet", config=CONFIG,
        allowed_tools=["Read", "StructuredOutput", "Edit"],
    )
    explicit_cmd = build_headless_command(explicit, compile_harness_guard(explicit, tmp_path), brief)
    assert explicit_cmd[explicit_cmd.index("--tools") + 1] == "Read,Edit"
    assert "StructuredOutput" in explicit_cmd[explicit_cmd.index("--allowedTools") + 1].split(",")


def test_cli_spawn_passes_the_configured_effort_through(mission, tmp_path, capsys, monkeypatch):
    store, flags = mission
    seen = {}
    monkeypatch.setattr(spawn, "build_headless_command", lambda w, g, p, **k: seen.update(effort=w.effort)
                        or python("pass"))
    args = ["spawn", *flags, "scout", "x", "--work-dir", str(tmp_path),
            "--config", str(REPO / "agentswarm.toml"), "--effort", "max"]
    assert cli.main(args) == 0 and seen["effort"] == "max"


def toml_effort_policy():
    """A scout whose model and effort both come from agentswarm.toml."""
    worker = build_worker_policy("scout", "codebase_readonly", "anthropic", config=CONFIG)
    assert worker.effort == CONFIG["roles"]["scout"]["effort"] is not None
    return worker


def spawning_payload(store):
    return [e for e in store.events("m1") if e.event_type is EventType.WORKER_SPAWNING][-1].payload


def test_spawning_event_and_record_carry_the_toml_effort(mission, tmp_path, monkeypatch):
    store, _ = mission
    worker = toml_effort_policy()
    monkeypatch.setattr(spawn, "build_headless_command", lambda *a, **k: python("pass"))
    record = spawn_worker(store, "m1", worker, "brief", tmp_path)
    assert spawning_payload(store)["effort"] == record.effort == worker.effort
    assert state_of(store).workers["scout"]["details"]["effort"] == worker.effort
    wait_worker(record)


def test_command_override_records_no_effort(mission, tmp_path):
    store, _ = mission
    worker = toml_effort_policy()
    record = spawn_worker(store, "m1", worker, "brief", tmp_path, command_override=python("pass"))
    assert "effort" in spawning_payload(store) and spawning_payload(store)["effort"] is None
    assert record.effort is None
    wait_worker(record)


def test_herdr_spawn_records_and_passes_the_toml_effort(mission, tmp_path, hc):
    store, _ = mission
    worker = toml_effort_policy()
    record = spawn_worker(store, "m1", worker, "brief", tmp_path, dispatch_mode="herdr-core", herdr_runner=hc)
    assert spawning_payload(store)["effort"] == record.effort == worker.effort
    run = hc.calls[0]
    argv = run[run.index("--") + 1:]
    assert argv[argv.index("--effort") + 1] == worker.effort
    assert argv[argv.index("--model") + 1] == worker.model


@pytest.mark.parametrize(
    "harness, model, effort, expected",
    [
        ("claude", "sonnet", "high", ["--effort", "high", "--model", "sonnet"]),
        ("agy", "gemini-pro", "low", ["--effort", "low", "--model", "gemini-pro"]),
        ("codex", "gpt-5", "medium", ["-c", "model_reasoning_effort=medium", "--model", "gpt-5"]),
        ("pi", "deepseek", "max", ["--thinking", "max", "--model", "deepseek"]),
        ("claude", "default", "high", ["--effort", "high"]),
        ("codex", "DEFAULT", "low", ["-c", "model_reasoning_effort=low"]),
        ("pi", "", "high", ["--thinking", "high"]),
        ("agy", None, "medium", ["--effort", "medium"]),
        ("claude", "opus", None, ["--model", "opus"]),
        ("codex", "gpt-5", None, ["--model", "gpt-5"]),
        ("pi", "default", None, []),
        ("agy", "", None, []),
    ],
)
def test_model_effort_flags_are_exact_per_harness(harness, model, effort, expected):
    assert spawn.model_effort_flags(harness, model, effort) == expected


@pytest.mark.parametrize("effort", ["", "--model", "high;ls"])
def test_model_effort_flags_refuse_an_invalid_effort(effort):
    with pytest.raises(ValueError, match="Invalid effort"):
        spawn.model_effort_flags("claude", "sonnet", effort)


def wrapped(text, width=23):
    return "\n".join(text[i:i + width] for i in range(0, len(text), width))


def test_terminal_screen_text_with_wrapped_lines_still_yields_the_result():
    result = json.dumps(worker_json(summary="a long enough summary to wrap across several screen rows"))
    out = extract_host_result_and_usage("claude", wrapped(result))
    assert out[0]["summary"].startswith("a long enough") and out[1:] == (0, None)
    assert extract_host_result_and_usage("claude", wrapped("noise " + "x" * 80))[0] is None


def test_herdr_wait_persists_screen_text_and_the_result_is_collected(mission, tmp_path, capsys, hc):
    store, flags = mission
    run_json(capsys, *herdr_spawn_args(flags, tmp_path))
    record = spawn_record_from(store)
    result = json.dumps(worker_json(summary="from the screen"))
    hc.screens = ["working", wrapped(result)]
    hc.waits = [{"reason": "timeout"}, {"reason": "exit", "exit_code": 0}]
    outcome = wait_worker(record, wall_timeout_s=30, poll_interval_s=0.01, herdr_runner=hc)
    assert (outcome.exit_code, outcome.stalled) == (0, False) and record.log_path.read_text() == wrapped(result)
    assert "scout.json" in str(collect_worker_result(store, "m1", "scout")[0])
    code, out = run_json(capsys, "collect", *flags, "scout")
    assert code == 0 and store.events("m1")[-1].payload["result"]["summary"] == "from the screen"


def spawn_record_from(store, role="scout"):
    return cli._spawn_record("m1", role, state_of(store).workers[role])


def test_herdr_silent_screen_is_a_stall_and_the_terminal_is_discarded(mission, tmp_path, hc):
    store, _ = mission
    record = in_terminal(store, tmp_path, hc)
    began = time.monotonic()
    outcome = wait_worker(record, wall_timeout_s=30, no_output_stall_s=1.5, poll_interval_s=0.01, herdr_runner=hc)
    assert outcome.stalled and not outcome.timed_out and time.monotonic() - began < 10
    assert hc.verbs()[-2:] == ["get", "kill"] and hc.terminals == {}


def test_herdr_changing_screen_keeps_the_stall_timer_from_firing(mission, tmp_path, hc):
    store, _ = mission
    record = in_terminal(store, tmp_path, hc)
    hc.screens = [f"line {i}" for i in range(40)]
    hc.waits = [{"reason": "timeout"}] * 3 + [{"reason": "exit", "exit_code": 0}]
    outcome = wait_worker(record, wall_timeout_s=30, no_output_stall_s=1.5, poll_interval_s=0.2, herdr_runner=hc)
    assert not outcome.stalled and outcome.exit_code == 0
    assert record.log_path.read_text() == "line 3"


def test_herdr_unreadable_screen_never_gets_a_worker_stalled(mission, tmp_path, hc):
    store, _ = mission
    record = in_terminal(store, tmp_path, hc)
    hc.errors = {"read": (1, "internal")}
    outcome = wait_worker(record, wall_timeout_s=3.2, no_output_stall_s=1, poll_interval_s=0.01, herdr_runner=hc)
    assert outcome.timed_out and not outcome.stalled
    assert not record.log_path.exists()


def test_codex_result_is_collected_from_the_output_file_when_there_is_no_log(mission, tmp_path, capsys, hc):
    store, flags = mission
    run_json(capsys, *[*herdr_spawn_args(flags, tmp_path), "--provider", "openai"])
    log = Path(state_of(store).workers["scout"]["details"]["log_path"])
    assert state_of(store).workers["scout"]["details"]["harness"] == "codex" and not log.exists()
    with pytest.raises(ValueError, match="Cannot read output"):
        collect_worker_result(store, "m1", "scout")
    codex_output_path_for(log).parent.mkdir(parents=True, exist_ok=True)
    codex_output_path_for(log).write_text(json.dumps(worker_json(summary="from -o")))
    path, result, tokens, cost = collect_worker_result(store, "m1", "scout")
    assert result["summary"] == "from -o" and (tokens, cost) == (0, None) and path.is_file()


def test_resolve_requires_a_reason_and_old_rows_without_one_still_fold(mission, capsys):
    store, flags = mission
    run_json(capsys, "start", "--amend", *flags, "--check", "docs", "--check", "old")
    code, out = run_json(capsys, "resolve", *flags, "docs")
    assert code == 2 and "--why" in out["message"]
    assert run_json(capsys, "resolve", *flags, "docs", "--why", "   ")[0] == 2
    assert not any(e.event_type is EventType.CHECKLIST_RESOLVED for e in store.events("m1"))
    store.append("m1", EventType.CHECKLIST_RESOLVED, {"item_id": "old", "resolved_by": None})  # a historical row
    assert {r["id"]: r["resolved"] for r in state_of(store).checklist}["old"] is True
