"""Unhobbling Phase 0, U1 (silence timeout) and U2 (the brief's Limits block).

No test launches a real agent CLI: workers are ``sys.executable -c`` scripts passed with
``--command-json``. The NDJSON samples below are trimmed from one real run of each CLI.
"""

from __future__ import annotations

import inspect
import json
import os
import re
import signal
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401  (suite isolation: git/asw never walk above the temp root)

from asw import cli, herdr, policy, schema, spawn
from asw.resources import default_config_text
from asw.store import LedgerStore

MISSION = "m1"
RESULT = {"role": "scout", "status": "PASS", "summary": "done", "claims": [], "artifacts": [],
          "blocked_reason": None}


# --- environment ------------------------------------------------------------


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """No real home, no repo config, no real herdr, and no process left behind."""
    home = tmp_path / "home"
    (home / ".config").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(herdr, "_RUNNER", lambda *a, **k: pytest.fail("real herdr-core called"))
    monkeypatch.delenv("HC_TERMINAL_ID", raising=False)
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
def config_path(tmp_path):
    text = default_config_text()
    root = (tmp_path / "worktrees").as_posix()
    text, replaced = re.subn(r'(?m)^worktree_root\s*=.*$', f'worktree_root = "{root}"', text)
    assert replaced == 1
    path = tmp_path / "agentswarm-test.toml"
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def squad(tmp_path, config_path, capsys):
    squad_dir = tmp_path / "squad"
    assert cli.main(["start", "Fix the race", "--mission-id", MISSION, "--squad-dir", str(squad_dir),
                     "--done", "tests pass", "--base", str(tmp_path), "--config", str(config_path)]) == 0
    capsys.readouterr()
    return squad_dir


# --- CLI helpers (one place to change if command names change) --------------


def run(capsys, *argv):
    code = cli.main([str(a) for a in argv])
    out = capsys.readouterr().out
    return code, (json.loads(out) if out.strip() else None)


def spawn_cli(capsys, squad_dir, config_path, script, *extra, role="scout"):
    return run(capsys, "spawn", "--mission-id", MISSION, "--squad-dir", squad_dir, role, f"slice for {role}",
               "--provider", "anthropic", "--config", config_path,
               "--work-dir", squad_dir.parent, "--command-json", json.dumps([sys.executable, "-c", script]),
               *extra)


def collect_cli(capsys, squad_dir, *extra, role="scout"):
    """Wait for the worker, then record its result or failure (``asw collect``)."""
    return run(capsys, "collect", "--mission-id", MISSION, "--squad-dir", squad_dir, role,
               "--poll-interval", "0.05", *extra)


def exit_of(squad_dir, role="scout"):
    """Wait for the worker process itself without recording anything."""
    return spawn._CHILDREN[details(squad_dir, role)["pid"]].wait(timeout=30)


def amend_cli(capsys, squad_dir, config_path, *extra):
    return run(capsys, "start", "--amend", "--mission-id", MISSION, "--squad-dir", squad_dir,
               "--config", config_path, *extra)


def bundled_worker(provider="anthropic", model="sonnet"):
    """A read-only worker policy from the bundled defaults, never the repo's agentswarm.toml."""
    config_file = Path(os.environ["HOME"]) / "bundled.toml"
    config_file.write_text(default_config_text(), encoding="utf-8")
    config = policy.load_config(config_file)
    return policy.build_worker_policy("scout", "codebase_readonly", provider, model, config=config)


def details(squad_dir, role="scout"):
    state = spawn.mission_state(LedgerStore(squad_dir).events(MISSION))
    return state.workers[role]["details"]


def print_after(seconds: float, text: str) -> str:
    return f"import sys, time; time.sleep({seconds}); sys.stdout.write({text!r}); sys.stdout.flush()"


TICKING = "import time\nwhile True:\n    print('tick', flush=True); time.sleep(0.05)"


# --- NDJSON samples (trimmed from real runs of each CLI) --------------------


def claude_stream(result):
    lines = [
        {"type": "system", "subtype": "hook_started", "hook_name": "SessionStart:startup"},
        {"type": "system", "subtype": "init", "tools": ["Bash", "Read", "StructuredOutput"], "model": "m"},
        {"type": "assistant", "message": {
            "type": "message", "role": "assistant",
            "content": [{"type": "tool_use", "id": "toolu_1", "name": "StructuredOutput", "input": result}],
            "usage": {"input_tokens": 2, "cache_creation_input_tokens": 28299, "cache_read_input_tokens": 0,
                      "output_tokens": 53}}},
        {"type": "user", "message": {"role": "user", "content": [
            {"tool_use_id": "toolu_1", "type": "tool_result", "content": "Structured output provided successfully"}]}},
        {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}},
        {"type": "result", "subtype": "success", "is_error": False, "num_turns": 2,
         "result": json.dumps(result), "structured_output": result, "total_cost_usd": 0.22746000000000002,
         "usage": {"input_tokens": 2, "cache_creation_input_tokens": 28299, "cache_read_input_tokens": 0,
                   "output_tokens": 53, "output_tokens_details": {"thinking_tokens": 0}}},
    ]
    return "".join(json.dumps(line) + "\n" for line in lines)


def agy_stream(result):
    text = json.dumps(result)
    lines = [
        {"event": "init", "conversation_id": "c", "init": {"tools": ["view_file"]}},
        {"event": "step_update", "step_update": {"step_index": 0, "state": "DONE", "step_type": "user_input"}},
        {"event": "step_update", "step_update": {"step_index": 1, "state": "ACTIVE", "step_type": "agent_response",
                                                 "text_delta": "OK"}},
        {"event": "step_update", "step_update": {
            "step_index": 1, "state": "DONE", "step_type": "agent_response", "text_delta": "\n",
            "usage": {"input_tokens": 17379, "output_tokens": 19, "thinking_tokens": 17, "cache_read_tokens": 0,
                      "total_tokens": 17398}}},
        {"event": "step_update", "step_update": {
            "step_index": 3, "state": "DONE", "step_type": "agent_response", "text_delta": text + "\n",
            "usage": {"input_tokens": 2315, "output_tokens": 48, "thinking_tokens": 31, "cache_read_tokens": 15185,
                      "total_tokens": 2363}}},
        {"event": "step_update", "step_update": {"step_index": 4, "state": "DONE", "step_type": "finish"}},
        {"event": "result", "result": {
            "conversation_id": "c", "status": "SUCCESS", "response": f"OK\n{text}\n", "num_turns": 2,
            "structured_output": result,
            "usage": {"input_tokens": 19694, "output_tokens": 67, "thinking_tokens": 48,
                      "cache_read_tokens": 15185, "total_tokens": 19761}}},
    ]
    return "".join(json.dumps(line) + "\n" for line in lines)


# --- U1 ---------------------------------------------------------------------


class TestU1:
    def worker(self, provider="anthropic", model="sonnet"):
        return bundled_worker(provider, model)

    def test_claude_and_agy_stream_json_argv(self, tmp_path):
        inline = json.dumps(schema.WORKER_RESULT_JSON_SCHEMA, separators=(",", ":"))
        claude = self.worker("anthropic")
        guard = policy.compile_harness_guard(claude, tmp_path / "g")
        command = spawn.build_headless_command(claude, guard, tmp_path / "brief.md")
        assert command[:7] == ["claude", "-p", "--output-format", "stream-json", "--verbose", "--json-schema", inline]
        assert command[-1] == f"Read and execute {tmp_path / 'brief.md'}"

        agy = self.worker("google", "gemini-flash")
        guard = policy.compile_harness_guard(agy, tmp_path / "g")
        command = spawn.build_headless_command(agy, guard, tmp_path / "brief.md", schema_path=tmp_path / "s.json",
                                               prompt_text="THE BRIEF")
        assert command[:3] == ["agy", "--output-format", "stream-json"]
        assert command[command.index("--json-schema") + 1] == str(tmp_path / "s.json")
        assert command[-2:] == ["-p", "THE BRIEF"] and "json" not in command

    def test_streams_output_table_is_read_at_call_time(self, monkeypatch):
        assert policy.HARNESS_STREAMS_OUTPUT == {"claude": True, "codex": True, "agy": True, "pi": True}
        assert all(policy.streams_output(h) for h in ("claude", "codex", "agy", "pi", "unknown-cli"))
        monkeypatch.setitem(policy.HARNESS_STREAMS_OUTPUT, "agy", False)
        assert policy.streams_output("agy") is False and policy.streams_output("claude") is True

    def test_default_stall_is_600_and_wall_stays_1800(self):
        assert schema.BudgetConfig().no_output_stall_s == 600
        assert schema.BudgetConfig().wall_timeout_s == 1800
        params = inspect.signature(spawn.wait_worker).parameters
        assert params["no_output_stall_s"].default == 600.0 and params["wall_timeout_s"].default == 1800.0
        assert spawn.SpawnRecord(MISSION, "r", "t", "claude", "anthropic", 1, 1, (), Path("l"),
                                 Path("p")).streams_output is True

    def test_spawn_records_streams_output(self, squad, config_path, capsys, monkeypatch):
        code, out = spawn_cli(capsys, squad, config_path, "pass")
        assert code == 0 and out["spawn"]["streams_output"] is True
        assert details(squad)["streams_output"] is True
        assert exit_of(squad) == 0
        monkeypatch.setitem(policy.HARNESS_STREAMS_OUTPUT, "claude", False)
        code, out = spawn_cli(capsys, squad, config_path, "pass", role="other")
        assert code == 0 and out["spawn"]["streams_output"] is False
        assert details(squad, "other")["streams_output"] is False

    def test_silent_non_streaming_worker_is_not_stalled_and_succeeds(self, squad, config_path, capsys, monkeypatch):
        monkeypatch.setitem(policy.HARNESS_STREAMS_OUTPUT, "claude", False)
        assert spawn_cli(capsys, squad, config_path, print_after(2, json.dumps(RESULT)))[0] == 0
        code, out = collect_cli(capsys, squad, "--stall", "1")
        assert code == 0, out
        assert not out["wait"]["stalled"] and not out["wait"]["timed_out"]
        assert out["wait"]["elapsed_s"] >= 1.5
        assert out["ok"] and out["outcome"] == "complete" and out["state"] == "COMPLETED"

    def test_silent_streaming_worker_still_stalls(self, squad, config_path, capsys):
        assert spawn_cli(capsys, squad, config_path, print_after(5, json.dumps(RESULT)))[0] == 0
        code, out = collect_cli(capsys, squad, "--stall", "1")
        assert code == 1 and out["wait"]["stalled"] and out["state"] == "FAILED"

    @pytest.mark.parametrize("streams", [True, False])
    def test_hanging_streaming_worker_hits_the_wall_not_the_stall(
        self, squad, config_path, capsys, monkeypatch, streams
    ):
        monkeypatch.setitem(policy.HARNESS_STREAMS_OUTPUT, "claude", streams)
        assert spawn_cli(capsys, squad, config_path, TICKING)[0] == 0
        code, out = collect_cli(capsys, squad, "--stall", "1", "--wall-timeout", "2")
        assert code == 1 and out["wait"]["timed_out"] and not out["wait"]["stalled"]

    @pytest.mark.parametrize("streams", [True, False])
    def test_terminal_wait_skips_the_silence_check_when_not_streaming(self, tmp_path, monkeypatch, streams):
        started = time.monotonic()

        def wait_terminal(terminal_id, *, timeout_s, runner=None):
            time.sleep(0.05)
            return {"reason": "exit", "exit_code": 0} if time.monotonic() - started > 1.5 else {"reason": "timeout"}

        monkeypatch.setattr(herdr, "wait_terminal", wait_terminal)
        monkeypatch.setattr(herdr, "read_terminal", lambda *a, **k: "same screen")
        monkeypatch.setattr(herdr, "kill_and_remove_terminal", lambda *a, **k: {"killed": False})
        record = spawn.SpawnRecord(MISSION, "scout", "tok", "claude", "anthropic", 0, 0, (), tmp_path / "log",
                                   tmp_path / "p", terminal_id="t1", dispatch_mode="herdr-core",
                                   streams_output=streams)
        outcome = spawn.wait_worker(record, wall_timeout_s=30, no_output_stall_s=0.5, poll_interval_s=0.01)
        assert outcome.stalled is streams
        assert (outcome.exit_code == 0) is (not streams) and not outcome.timed_out

    @pytest.mark.parametrize("harness, stream, tokens, cost", [
        ("claude", claude_stream, 28354, 0.22746000000000002),
        ("agy", agy_stream, 34946, None),
    ])
    def test_ndjson_result_and_usage(self, harness, stream, tokens, cost):
        spoofed = {**RESULT, "tokens_used": 1, "cost_usd": 99.0}
        result, got_tokens, got_cost = spawn.extract_host_result_and_usage(harness, stream(spoofed))
        assert (got_tokens, got_cost) == (tokens, cost)
        assert result == {**RESULT, "tokens_used": tokens, "cost_usd": cost}

    def test_agy_ndjson_through_complete(self, squad, config_path, capsys):
        assert spawn_cli(capsys, squad, config_path, print_after(0, agy_stream(RESULT)))[0] == 0
        assert exit_of(squad) == 0
        log = Path(details(squad)["log_path"])
        assert spawn.extract_host_result_and_usage("agy", log.read_text())[1:] == (34946, None)


# --- U2 ---------------------------------------------------------------------


LIMITS = {"deadline": "2026-12-10T08:30:00Z", "wall_timeout_s": 1800, "remaining_usd": 1234.5,
          "remaining_tokens": 1_990_000, "pace": "normal"}
NORMAL_BLOCK = (
    "## Limits\n"
    "- Deadline: 2026-12-10T08:30:00Z (1,800 s from launch). asw stops you after this.\n"
    "- Mission budget remaining at launch: $1,234.50 and 1,990,000 tokens.\n"
    "- Pace: use the time you need, and print your result before the deadline.\n"
)
FAST_PACE = "- Pace: the lead wants this slice finished quickly; keep the scope tight and print your result early.\n"
DEADLINE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def brief_of(squad_dir, role="scout"):
    return Path(details(squad_dir, role)["prompt_path"]).read_text(encoding="utf-8")


def expected_block(limits):
    pace = {"normal": NORMAL_BLOCK.splitlines(True)[-1], "fast": FAST_PACE}[limits["pace"]]
    return (
        "## Limits\n"
        f"- Deadline: {limits['deadline']} ({limits['wall_timeout_s']:,} s from launch). asw stops you after this.\n"
        f"- Mission budget remaining at launch: ${limits['remaining_usd']:,.2f} and "
        f"{limits['remaining_tokens']:,} tokens.\n"
        f"{pace}"
    )


class TestU2:
    def worker(self):
        return bundled_worker()

    def test_limits_block_exact_text_normal_and_fast(self):
        worker = self.worker()
        prompt = policy.build_worker_prompt("PREFIX\n", worker, "the slice", LIMITS)
        assert prompt.endswith("\n## Assigned slice\nthe slice\n\n" + NORMAL_BLOCK)
        assert not prompt.endswith("\n\n")
        fast = policy.build_worker_prompt("PREFIX\n", worker, "the slice", {**LIMITS, "pace": "fast"})
        assert fast.endswith(NORMAL_BLOCK.rsplit("- Pace:", 1)[0] + FAST_PACE)
        assert policy.build_worker_prompt("PREFIX\n", worker, "the slice") == fast.split("\n## Limits\n")[0]

    def test_spawn_brief_ends_with_limits_matching_the_ledger(self, squad, config_path, capsys):
        assert amend_cli(capsys, squad, config_path, "--max-usd", "10", "--max-tokens", "100000")[0] == 0
        # Spend from an earlier worker: 1.25 USD and 2,000 tokens, as the host observed them.
        envelope = json.dumps({"type": "result", "structured_output": RESULT, "total_cost_usd": 1.25,
                               "usage": {"input_tokens": 1500, "output_tokens": 500}})
        assert spawn_cli(capsys, squad, config_path, print_after(0, envelope))[0] == 0
        assert collect_cli(capsys, squad)[0] == 0

        before = datetime.now(timezone.utc).replace(microsecond=0)
        code, _ = spawn_cli(capsys, squad, config_path, "pass", "--pace", "fast", role="second")
        after = datetime.now(timezone.utc)
        assert code == 0
        limits = details(squad, "second")["limits"]
        assert limits == {"deadline": limits["deadline"], "wall_timeout_s": 1800, "remaining_usd": 8.75,
                          "remaining_tokens": 98000, "pace": "fast"}
        assert DEADLINE.match(limits["deadline"])
        deadline = datetime.strptime(limits["deadline"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        assert before + timedelta(seconds=1800) <= deadline <= after + timedelta(seconds=1800)
        brief = brief_of(squad, "second")
        assert brief.endswith("\n\n" + expected_block(limits)) and brief.count("## Limits") == 1
        assert brief.endswith(FAST_PACE)
        first = details(squad)["limits"]
        assert first["pace"] == "normal" and first["remaining_usd"] == 10.0 and first["remaining_tokens"] == 100000
        assert brief_of(squad).endswith(expected_block(first))

    def test_remaining_budget_never_goes_negative(self, squad, config_path, capsys):
        assert amend_cli(capsys, squad, config_path, "--max-usd", "1", "--max-tokens", "1000")[0] == 0
        store = LedgerStore(squad)
        with store.transaction() as tx:
            tx.append(MISSION, schema.EventType.WORKER_SPAWNING, {"spawn_token": "x"}, "old")
            tx.append(MISSION, schema.EventType.WORKER_FAIL, {"reason": "x", "cost_usd": 0.5, "tokens_used": 999},
                      "old")
        assert spawn_cli(capsys, squad, config_path, "pass")[0] == 0
        limits = details(squad)["limits"]
        assert (limits["remaining_usd"], limits["remaining_tokens"]) == (0.5, 1)
        assert "$0.50 and 1 tokens." in brief_of(squad)

    def test_shared_prefix_is_byte_identical_across_workers(self, squad, config_path, capsys):
        assert spawn_cli(capsys, squad, config_path, "pass", role="one")[0] == 0
        assert spawn_cli(capsys, squad, config_path, "pass", "--pace", "fast", "--wall-timeout", "60",
                         role="two")[0] == 0
        one, two = brief_of(squad, "one"), brief_of(squad, "two")
        prefix_one, prefix_two = one.split("\n## Worker\n")[0], two.split("\n## Worker\n")[0]
        assert prefix_one == prefix_two and "## Limits" not in prefix_one and "Deadline" not in prefix_one
        assert one.count("Deadline") == 1 and two.count("Deadline") == 1

    def test_wall_timeout_may_only_tighten(self, squad, config_path, capsys):
        store = LedgerStore(squad)
        before = len(store.events(MISSION))
        code, out = spawn_cli(capsys, squad, config_path, "pass", "--wall-timeout", "1801")
        assert code == 2 and "wall" in out["message"] and len(store.events(MISSION)) == before
        code, _ = spawn_cli(capsys, squad, config_path, "pass", "--wall-timeout", "0")
        assert code == 2 and len(store.events(MISSION)) == before
        assert spawn_cli(capsys, squad, config_path, "pass", "--wall-timeout", "1800", role="equal")[0] == 0
        assert details(squad, "equal")["limits"]["wall_timeout_s"] == 1800
        assert spawn_cli(capsys, squad, config_path, "pass", "--wall-timeout", "900", role="tight")[0] == 0
        assert details(squad, "tight")["limits"]["wall_timeout_s"] == 900
        assert "(900 s from launch)" in brief_of(squad, "tight")

    def test_wait_enforces_the_tightened_wall_timeout(self, squad, config_path, capsys):
        assert spawn_cli(capsys, squad, config_path, TICKING, "--wall-timeout", "1")[0] == 0
        started = time.monotonic()
        code, out = collect_cli(capsys, squad)
        assert code == 1 and out["wait"]["timed_out"] and time.monotonic() - started < 10

    def test_pace_choices(self, squad, config_path, capsys):
        before = len(LedgerStore(squad).events(MISSION))
        assert spawn_cli(capsys, squad, config_path, "pass", "--pace", "slow")[0] == 2
        assert len(LedgerStore(squad).events(MISSION)) == before
