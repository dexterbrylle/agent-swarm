"""Worker argv, agy completion accounting, and watch output."""

import json
import os
import sys
from pathlib import Path

import pytest

from asw import cli, spawn
from asw.policy import build_worker_policy, compile_harness_guard
from asw.schema import EventType
from asw.store import LedgerStore


RESULT = {"role": "scout", "status": "PASS", "summary": "Read the files"}
USAGE = {"input_tokens": 16, "output_tokens": 8, "cost_usd": None}


def run(capsys, *args):
    code = cli.main(list(args))
    return code, json.loads(capsys.readouterr().out)


@pytest.fixture
def mission(tmp_path, capsys):
    squad = tmp_path / "squad"
    flags = ["--mission-id", "m1", "--squad-dir", str(squad)]
    assert run(capsys, "init", *flags, "--objective", "read files", "--done", "summarize")[0] == 0
    return LedgerStore(squad), flags


@pytest.fixture
def fake_harness(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", os.pathsep.join((str(tmp_path), os.environ["PATH"])))

    def install(name):
        executable = tmp_path / name
        executable.write_text(f"#!{sys.executable}\nimport json, sys\nprint(json.dumps(sys.argv[1:]))\n")
        executable.chmod(0o755)

    return install


def read_argv(record):
    process = spawn._CHILDREN.pop(record.pid)
    assert process.wait(timeout=10) == 0
    return json.loads(record.log_path.read_text())


def agy_envelope(**fields):
    return {
        "conversation_id": "fixture", "status": "SUCCESS", "num_turns": 1,
        "usage": {"input_tokens": 11, "cache_read_tokens": 5, "output_tokens": 8,
                  "thinking_tokens": 3, "total_tokens": 19},
        **fields,
    }


def test_f1_agy_command_prompt_sources(tmp_path):
    policy = build_worker_policy("scout", "review", "google", "gemini-flash")
    guard = compile_harness_guard(policy, tmp_path)
    brief = tmp_path / "brief.md"
    assert spawn.build_headless_command(policy, guard, brief)[-2:] == ["-p", ""]
    brief.write_text("file brief\n")
    assert spawn.build_headless_command(policy, guard, brief)[-2:] == ["-p", "file brief\n"]
    assert spawn.build_headless_command(policy, guard, brief, prompt_text="")[-2:] == ["-p", ""]
    command = spawn.build_headless_command(policy, guard, brief, prompt_text="new brief\n")
    assert command[:4] == ["agy", "--output-format", "json", "--json-schema"]
    assert json.loads(command[4])["type"] == "object"
    assert command.count("-p") == 1 and command[-2:] == ["-p", "new brief\n"]


def test_f1_agy_spawn_passes_current_brief(mission, tmp_path, fake_harness):
    store, _ = mission
    fake_harness("agy")
    brief = store.squad_dir / "m1" / "briefs" / "scout.md"
    brief.parent.mkdir(parents=True)
    brief.write_text("prior attempt")
    policy = build_worker_policy("scout", "review", "google", "gemini-flash")
    record = spawn.spawn_worker(store, "m1", policy, "current attempt\n", tmp_path)
    assert read_argv(record)[-2:] == ["-p", "current attempt\n"]
    assert brief.read_text() == "current attempt\n"


@pytest.mark.parametrize(("structured", "response", "expected"), [
    (RESULT, json.dumps({"summary": "other"}), RESULT),
    (None, json.dumps(RESULT), RESULT),
    (None, "plain text", None),
])
def test_f1_agy_parses_native_envelope(structured, response, expected):
    envelope = agy_envelope(structured_output=structured, response=response, denied_actions=[])
    assert spawn.parse_harness_output("agy", f"warning\n{json.dumps(envelope)}\n{{}}\n") == (expected, USAGE)


@pytest.mark.parametrize(("fields", "reason"), [
    ({"structured_output": RESULT, "denied_actions": []}, None),
    ({"structured_output": RESULT, "denied_actions": [{"action": "command", "display_name": "Bash"}]},
     "denied_actions"),
    ({"response": "plain text", "denied_actions": []}, "no result"),
])
def test_f1_agy_cli_completion_records_host_usage(mission, tmp_path, capsys, fields, reason):
    store, flags = mission
    log = tmp_path / "agy.log"
    log.write_text(json.dumps(agy_envelope(**fields)))
    store.append("m1", EventType.WORKER_SPAWNING, {"harness": "agy"}, "scout")
    store.append("m1", EventType.WORKER_RUNNING, {"log_path": str(log)}, "scout")
    args = ["complete", *flags, "--role", "scout"]
    code, out = run(capsys, *args)
    event = out["event"]
    assert event["payload"]["usage"] == USAGE
    if reason:
        assert code == 1 and event["event_type"] == "worker_fail"
        assert reason in event["payload"]["reason"]
        assert not any(e.event_type is EventType.WORKER_COMPLETE for e in store.events("m1"))
        assert not (store.squad_dir / "m1" / "results" / "scout.json").exists()
    else:
        assert code == 0 and event["event_type"] == "worker_complete"
        assert event["payload"]["result"]["summary"] == RESULT["summary"]
    assert run(capsys, *args)[1]["event"]["seq"] == event["seq"]
    events = store.events("m1")
    assert spawn._spend(events) == (0.0, 24)
    assert spawn.mission_state(events).workers["scout"]["tokens_used"] == 24


@pytest.mark.parametrize("provider", ["anthropic", "openai", "google"])
def test_f2_default_rejected_by_other_harnesses(tmp_path, provider):
    policy = build_worker_policy("scout", "review", provider, "default")
    guard = compile_harness_guard(policy, tmp_path)
    with pytest.raises(ValueError, match="default.*only supported by pi"):
        spawn.build_headless_command(policy, guard, tmp_path / "brief.md")


def test_f2_spawn_rejects_default_for_non_pi_with_command_override(mission, tmp_path, capsys):
    store, flags = mission
    code, out = run(capsys, "spawn", *flags, "--role", "scout", "--slice", "read",
                    "--work-dir", str(tmp_path), "--dispatch", "headless", "--provider", "openai",
                    "--model", "default", "--command-json", json.dumps([sys.executable, "-c", "pass"]))
    assert code == 2 and "only supported by pi" in out["message"]
    assert not any(event.event_type is EventType.WORKER_SPAWNING for event in store.events("m1"))


@pytest.mark.parametrize("from_config", [False, True])
def test_f2_pi_spawn_uses_default_model(mission, tmp_path, capsys, fake_harness, from_config):
    _, flags = mission
    fake_harness("pi")
    if from_config:
        config = tmp_path / "agentswarm.toml"
        config.write_text('[roles.scout]\nprovider_family = "deepseek"\nmodel = "default"\n'
                          '[roles.scout.models.deepseek]\nmodel = "default"\n'
                          '[domains.codebase_readonly]\nread_only = true\n')
        model_flags = ["--config", str(config)]
    else:
        model_flags = ["--provider", "deepseek", "--model", "default"]
    code, out = run(capsys, "spawn", *flags, "--role", "scout", "--slice", "read",
                    "--work-dir", str(tmp_path), "--dispatch", "headless", *model_flags)
    assert code == 0
    pid = out["spawn"]["pid"]
    assert spawn._CHILDREN.pop(pid).wait(timeout=10) == 0
    argv = json.loads(Path(out["spawn"]["log_path"]).read_text())
    assert argv[:4] == ["-p", "--mode", "json", "--no-session"]
    assert "--model" not in argv


def test_f3_watch_prints_recorded_model_and_effort(mission, tmp_path, capsys):
    store, flags = mission
    command = [sys.executable, "-c", "pass"]
    for role, effort in [("scout", "high"), ("plain", None)]:
        policy = build_worker_policy(role, "review", "deepseek", "deepseek-v4-pro", effort=effort)
        record = spawn.spawn_worker(store, "m1", policy, "brief", tmp_path, command_override=command)
        assert spawn._CHILDREN.pop(record.pid).wait(timeout=10) == 0
    spawns = [event.payload for event in store.events("m1") if event.event_type is EventType.WORKER_SPAWNING]
    assert [(payload["model"], payload["effort"]) for payload in spawns] == [
        ("deepseek-v4-pro", "high"), ("deepseek-v4-pro", None),
    ]
    store.append("m1", EventType.WORKER_SPAWNING, {"harness": "pi", "provider_family": "deepseek"}, "old")
    assert cli.main(["watch", *flags, "--once"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[3].split()[4:7] == ["VENDOR", "MODEL", "EFFORT"]
    assert {row[0]: row[5:7] for row in map(str.split, lines[4:])} == {
        "scout": ["deepseek-v4-pro", "high"], "plain": ["deepseek-v4-pro", "-"], "old": ["-", "-"],
    }
