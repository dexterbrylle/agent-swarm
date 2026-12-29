"""Tests for web_lead: lead launch, strict command guard, PATH wrapper, ownership, and collectors."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, spawn, web, web_actions, web_lead
from asw.schema import EventType
from asw.store import LedgerStore


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    cli._git(path, "init", "-q")
    cli._git(path, "config", "user.name", "Test")
    cli._git(path, "config", "user.email", "test@example.org")
    (path / "app.txt").write_text("base\n")
    cli._git(path, "add", "app.txt")
    cli._git(path, "commit", "-q", "-m", "base")
    return path


def _make_stub(directory: Path, name: str, script: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    stub = directory / name
    stub.write_text("#!/bin/sh\n" + script)
    stub.chmod(0o755)
    return stub


def test_start_lead_claude_pi_guards_prompt_stdin_and_rollback(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path / "repo")
    root = repo / ".agent-swarm"
    home = tmp_path / "home"
    home.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    dump = tmp_path / "lead_dump.json"
    claude_stub = bin_dir / "claude"
    claude_stub.write_text(
        f"#!{sys.executable}\n"
        "import json, os, shutil, sys, time\n"
        "data = {'argv': sys.argv[1:], 'stdin': sys.stdin.read(), 'env': dict(os.environ), "
        "'cwd': os.getcwd(), 'asw': shutil.which('asw')}\n"
        f"open({str(dump)!r}, 'w').write(json.dumps(data))\n"
        "time.sleep(30)\n"
    )
    claude_stub.chmod(0o755)
    _make_stub(bin_dir, "codex", "exit 0\n")
    _make_stub(bin_dir, "agy", "exit 0\n")
    pi_dump = tmp_path / "pi_dump.json"
    pi_stub = bin_dir / "pi"
    pi_stub.write_text(
        f"#!{sys.executable}\n"
        "import json, os, shutil, sys\n"
        "data = {'argv': sys.argv[1:], 'stdin': sys.stdin.read(), 'env': dict(os.environ), 'asw': shutil.which('asw')}\n"
        f"open({str(pi_dump)!r}, 'w').write(json.dumps(data))\n"
    )
    pi_stub.chmod(0o755)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + "/usr/bin:/bin")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-lead-test-1234567890")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-other-1234567890")
    monkeypatch.setenv("ASW_SPAWN_TOKEN", "should-not-leak")
    monkeypatch.setenv("PYTHONPATH", "/should/not/leak")

    for unavailable in ("codex", "agy"):
        code, body = web_actions.ACTIONS["/api/start"](root, {
            "mode": "lead", "lead": unavailable, "playbook": "implement",
            "objective": "o", "done": "d",
        })
        assert code == 400 and body["error"]
    assert not root.exists()

    code, body = web_actions.ACTIONS["/api/start"](root, {
        "mode": "lead", "lead": "claude", "playbook": "implement",
        "objective": "Build widget", "done": "Widget works", "checks": ["Tests pass"],
        "budget": {"max_spawns": 4},
    })
    assert code == 201 and body["errors"] == [], body
    mission = body["mission"]
    lead_json = root / mission / "lead.json"
    assert lead_json.is_file()
    assert stat.S_IMODE(lead_json.stat().st_mode) == 0o600
    record = json.loads(lead_json.read_text())
    assert set(record) >= {"pid", "pgid", "token", "harness", "model", "started_at", "pid_start"}
    assert (root / mission / "logs" / f"lead-{record['token']}.log").is_file()
    for _ in range(100):
        if dump.exists():
            break
        time.sleep(0.05)
    assert dump.exists()
    seen = json.loads(dump.read_text())
    argv = seen["argv"]
    assert "--dangerously-skip-permissions" not in argv
    assert "--allow-dangerously-skip-permissions" not in argv
    assert "--tools" in argv and "--allowedTools" in argv
    assert "--permission-mode" in argv and argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert "--settings" in argv
    settings_path = Path(argv[argv.index("--settings") + 1])
    assert settings_path.is_file()
    assert "PreToolUse" in json.loads(settings_path.read_text())["hooks"]

    prompt = seen["stdin"]
    assert mission in prompt
    assert "confirmed this mission and its limits" in prompt
    assert "Do not run `asw start` again" in prompt
    assert "# Agent Swarm Skill" in prompt
    assert "## Playbook: implement" in prompt
    assert "## Dashboard Override Rules" in prompt
    assert "End your turn once only user approvals remain" in prompt
    assert seen["cwd"] == str(repo.resolve())
    assert seen["env"].get("ANTHROPIC_API_KEY") == "sk-ant-lead-test-1234567890"
    assert "OPENAI_API_KEY" not in seen["env"]
    assert seen["env"].get("ASW_SPAWN_TOKEN") == record["token"]
    assert "PYTHONPATH" not in seen["env"]
    wrapper = root / mission / "lead-bin" / "asw"
    assert seen["asw"] == str(wrapper)
    assert wrapper.is_file()

    # The private wrapper runs `asw status` even with a minimal PATH.
    status_proc = subprocess.run(
        [str(wrapper), "status", "--squad-dir", str(root), "--mission-id", mission],
        env={"PATH": "/usr/bin:/bin", "HOME": str(home)},
        capture_output=True, text=True, timeout=15,
    )
    assert status_proc.returncode == 0, status_proc.stderr

    # Stop lead cleanly.
    view = web.snapshot(root, mission, "lead")
    assert view["lead"]["running"] is True
    code, stop_body = web_actions.ACTIONS["/api/reap"](root, {"mission": mission, "lead": True})
    assert code == 200 and stop_body == {"ok": True}
    for _ in range(50):
        if not web.snapshot(root, mission, "lead")["lead"]["running"]:
            break
        time.sleep(0.05)
    assert web.snapshot(root, mission, "lead")["lead"]["running"] is False

    # Pi lead uses explicit --tools allowlist, -e guard, --no-extensions, and prompt on stdin.
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-ds-test-1234567890")
    code, body = web_actions.ACTIONS["/api/start"](root, {
        "mode": "lead", "lead": "pi", "playbook": "investigate",
        "objective": "Audit repo", "done": "Report ready",
    })
    assert code == 201, body
    for _ in range(100):
        if pi_dump.exists():
            break
        time.sleep(0.05)
    assert pi_dump.exists()
    pi_seen = json.loads(pi_dump.read_text())
    pi_argv = pi_seen["argv"]
    assert "--tools" in pi_argv and "-e" in pi_argv and "--no-extensions" in pi_argv and "--no-mcp" in pi_argv
    assert Path(pi_argv[pi_argv.index("-e") + 1]).is_file()
    assert body["mission"] in pi_seen["stdin"]
    assert "# Agent Swarm Skill" in pi_seen["stdin"]
    assert "ANTHROPIC_API_KEY" not in pi_seen["env"]
    assert pi_seen["asw"] == str(root / body["mission"] / "lead-bin" / "asw")

    # Failing lead aborts mission and clears current.
    _make_stub(bin_dir, "claude", "exit 1\n")
    monkeypatch.setattr(web_actions, "start_filtered",
                        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("boom")))
    code, body = web_actions.ACTIONS["/api/start"](root, {
        "mode": "lead", "lead": "claude", "playbook": "implement",
        "objective": "Will fail", "done": "Never",
    })
    assert code == 400 and "boom" in body["error"]
    assert cli.read_current(root) is None


def test_lead_guard_allowlist_and_injections(tmp_path):
    project = tmp_path / "repo"
    squad = project / ".agent-swarm"
    other = tmp_path / "other" / ".agent-swarm"
    squad.mkdir(parents=True)
    other.mkdir(parents=True)
    mission = "m-lead"

    def check(cmd: str) -> tuple[bool, str]:
        return web_lead.check_lead_command(cmd, mission, str(squad), str(project))

    # Allowed commands including quoted characters used in briefs.
    for cmd in (
        f"asw status --mission-id {mission}",
        f"asw status --mission-id={mission} --squad-dir={squad}",
        f"asw status --mission-id {mission} --squad-dir .agent-swarm",
        f"asw collect --mission-id {mission} worker",
        f"asw reap --mission-id {mission} --role worker --reason 'stuck'",
        f"asw resolve --mission-id {mission} item-1 --why 'done; all good' --evidence 'commit abc'",
        f"asw decide --mission-id {mission} --role w --what ok --why 'a && b' --evidence c --result noted",
        f"asw spawn --mission-id {mission} --write --provider anthropic -- w 'fix a; b && c | d\n$(id) `uname`'",
        f'asw spawn --mission-id={mission} -- w "fix a; b && c | d\n> out"',
    ):
        allowed, reason = check(cmd)
        assert allowed, f"expected allowed: {cmd!r}, got {reason}"

    # Refused commands.
    for cmd in (
        f"git status",
        f"/usr/bin/asw status --mission-id {mission}",
        f"FOO=1 asw status --mission-id {mission}",
        f"env asw status --mission-id {mission}",
        f"asw status --mission-id {mission}; id",
        f"asw status --mission-id {mission} && id",
        f"asw status --mission-id {mission} | cat",
        f"asw status --mission-id {mission}\nid",
        f"asw status --mission-id {mission} > /tmp/out",
        f"asw status --mission-id $(echo {mission})",
        f'asw spawn --mission-id {mission} -- w "$(id)"',
        f'asw spawn --mission-id {mission} -- w "`id`"',
        f"asw status --mission-id other",
        f"asw status --mission-id {mission} --mission-id other",
        f"asw status",
        f"asw status --mission-id {mission} --squad-dir {other}",
        f"asw spawn --mission-id {mission} --command-json '{{\"a\":1}}' -- w task",
        f"asw spawn --mission-id {mission} --command-j '{{\"a\":1}}' -- w task",
        f"asw spawn --mission-id {mission} --allow-provider-env -- w task",
        f"asw spawn --mission-id {mission} --config /tmp/c.toml -- w task",
        f"asw spawn --mission-id {mission} --work-dir /tmp -- w task",
        f"asw start --mission-id {mission} --amend --max-usd 100",
        f"asw finish --mission-id {mission} --test id",
        f"asw verify --mission-id {mission} w c1 id",
        f"asw reap --mission-id {mission} --abort",
        f"asw reap --mission-id {mission}",
        f"asw decide --mission-id {mission} --role lead --what x --why y --evidence z --result aborted",
        f"asw decide --mission-id {mission} --role w --what x --why y --evidence z --result approved",
        f"asw decide --mission-id {mission} --role w --what x --why y --evidence z --result changes_requested",
        f"asw resolve --mission-id {mission} --amend item-1 --why y",
    ):
        allowed, _ = check(cmd)
        assert not allowed, f"expected blocked: {cmd!r}"


def test_claude_hook_enforces_guard(tmp_path):
    project = tmp_path / "repo"
    squad = project / ".agent-swarm"
    mission_dir = squad / "m1"
    mission_dir.mkdir(parents=True)
    settings = web_lead._write_lead_guard(mission_dir, "claude", "m1", squad, project)
    hook_cmd = json.loads(settings.read_text())["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    import shlex
    argv = shlex.split(hook_cmd)

    ok = subprocess.run(
        argv, input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "asw status --mission-id m1"}}),
        capture_output=True, text=True, timeout=10,
    )
    assert ok.returncode == 0, ok.stderr

    bad = subprocess.run(
        argv, input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "git push"}}),
        capture_output=True, text=True, timeout=10,
    )
    assert bad.returncode == 2
    assert bad.stderr.strip()


def test_lead_cli_flags_match_real_help():
    claude_bin = shutil.which("claude")
    pi_bin = shutil.which("pi")
    if claude_bin:
        help_text = subprocess.run([claude_bin, "--help"], capture_output=True, text=True, timeout=15).stdout
        argv = web_lead._lead_argv("claude", None, None, Path("/tmp/settings.json"))
        for flag in ("-p", "--output-format", "--verbose", "--tools", "--allowedTools",
                     "--permission-mode", "--settings", "--strict-mcp-config", "--disable-slash-commands"):
            assert flag in argv and flag in help_text
    if pi_bin:
        help_text = subprocess.run([pi_bin, "--help"], capture_output=True, text=True, timeout=15).stdout
        argv = web_lead._lead_argv("pi", None, None, Path("/tmp/guard.mjs"))
        for flag in ("-p", "--mode", "--no-session", "--tools", "-e", "--no-extensions",
                     "--no-mcp", "--no-skills", "--no-prompt-templates"):
            assert flag in argv and flag in help_text


def test_lead_owner_token_and_abort_still_reaps_workers(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path / "repo")
    root = repo / ".agent-swarm"
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    store = LedgerStore.init(root)
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "c" * 32}, "w")

    # Background child inherits ASW_SPAWN_TOKEN while parent exits -> still OWNED.
    token = "a" * 32
    bg = subprocess.Popen(
        [sys.executable, "-c", "import subprocess, sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])"],
        env={**os.environ, "ASW_SPAWN_TOKEN": token},
        start_new_session=True,
    )
    bg.wait(timeout=5)
    record = {
        "pid": bg.pid, "pgid": bg.pid, "token": token, "harness": "claude",
        "model": "m", "started_at": "2026-01-01T00:00:00Z", "pid_start": None,
    }
    try:
        assert web_lead._lead_running(record) is True
        lead_json = root / "m1" / "lead.json"
        lead_json.parent.mkdir(parents=True, exist_ok=True)
        lead_json.write_text(json.dumps(record))
        lead_json.chmod(0o600)
        code, _ = web_actions.ACTIONS["/api/reap"](root, {"mission": "m1", "lead": True})
        assert code == 200
        assert web_lead._lead_running(record) is False
    finally:
        try:
            spawn.kill_process_group(bg.pid)
        except (OSError, ValueError, RuntimeError):
            pass

    # Unknown lead ownership during abort still reaps workers and then reports 409.
    store.append("m2", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("m2", EventType.WORKER_SPAWNING, {"spawn_token": "d" * 32}, "w")
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
    try:
        lead_json2 = root / "m2" / "lead.json"
        lead_json2.parent.mkdir(parents=True, exist_ok=True)
        lead_json2.write_text(json.dumps({
            "pid": sleeper.pid, "pgid": os.getpgid(0), "token": "e" * 32,
            "harness": "claude", "model": "m", "started_at": "2026-01-01T00:00:00Z", "pid_start": None,
        }))
        lead_json2.chmod(0o600)
        code, _ = web_actions.ACTIONS["/api/reap"](root, {"mission": "m2", "abort": True, "reason": "stop"})
        assert code == 409
        events = store.events("m2")
        state = cli.mission_state(events)
        assert state.workers["w"]["state"] == "REAPED"
        assert web_actions._is_aborted(events)[0] is True
    finally:
        sleeper.kill()
        sleeper.wait(timeout=5)


def test_workers_without_collector_recovered_on_stop_exit_and_finish(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path / "repo")
    root = repo / ".agent-swarm"
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    store = LedgerStore.init(root)
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "f" * 32, "pid": 123456}, "slow")
    lead_json = root / "m1" / "lead.json"
    lead_json.parent.mkdir(parents=True, exist_ok=True)
    lead_json.write_text(json.dumps({
        "pid": 999999, "pgid": 999999, "token": "1" * 32,
        "harness": "claude", "model": "m", "started_at": "2026-01-01T00:00:00Z",
        "pid_start": "dead",
    }))
    lead_json.chmod(0o600)

    collected = []

    class DummyProc:
        def poll(self):
            return None

        def wait(self):
            return 0

    def fake_start(r, m, role, command_fn=None):
        collected.append((m, role))
        return DummyProc()

    web_lead._COLLECTORS.clear()
    monkeypatch.setattr(web_lead, "_start_collector", fake_start)

    # Stopping lead triggers collector for active worker.
    code, _ = web_actions.ACTIONS["/api/reap"](root, {"mission": "m1", "lead": True})
    assert code == 200
    assert collected == [("m1", "slow")]

    # Seeing exited lead in snapshot triggers collector once (deduped while alive).
    collected.clear()
    web_lead._COLLECTORS.clear()
    web.snapshot(root, "m1", None)
    web.snapshot(root, "m1", None)
    assert collected == [("m1", "slow")]

    # Successful finish stops a running lead.
    store.append("m2", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    stopped = []
    monkeypatch.setattr(web_actions, "_run_json", lambda argv, timeout=60: (0, {"status": "FINISHED", "gate_results": {}}))
    monkeypatch.setattr(web_actions, "_stop_lead", lambda r, m: stopped.append(m))
    code, _ = web_actions.ACTIONS["/api/finish"](root, {"mission": "m2"})
    assert code == 200
    assert stopped == ["m2"]


def test_lead_launch_start_failure_uses_long_timeout_and_aborts(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo = _init_repo(tmp_path / "repo")
    root = repo / ".agent-swarm"
    bin_dir = tmp_path / "bin"
    _make_stub(bin_dir, "claude", "exit 0\n")
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + "/usr/bin:/bin")

    seen_timeouts = []
    aborted_calls = []
    real_run = web_actions._run

    def fail_start(argv, timeout=60):
        label = web_actions._cmd_label(argv)
        seen_timeouts.append((label, timeout))
        if label == "start":
            # Record mission in ledger before start fails to verify abort + decision run.
            real_run(argv, timeout=timeout)
            raise ValueError("asw start timed out after 240s; the process group was stopped.")
        return real_run(argv, timeout=timeout)

    real_abort = web_actions.abort_launch

    def track_abort(r, m, reason):
        aborted_calls.append((m, reason))
        return real_abort(r, m, reason)

    monkeypatch.setattr(web_actions, "_run", fail_start)
    monkeypatch.setattr(web_actions, "abort_launch", track_abort)

    with pytest.raises(web_actions.ActionError) as exc_info:
        web_actions.launch(root, {
            "mode": "lead",
            "lead": "claude",
            "playbook": "implement",
            "objective": "lead fail start",
            "done": "done",
        })
    assert exc_info.value.status == 400
    assert seen_timeouts[0] == ("start", web_actions._START_SPAWN_TIMEOUT)
    assert len(aborted_calls) == 1
    mission = aborted_calls[0][0]
    events = LedgerStore(root).events(mission)
    assert web_actions._is_aborted(events)[0] is True
    assert cli.read_current(root) is None


def test_lead_hook_and_pi_extension_rewrite_asw_to_wrapper(tmp_path):
    import shlex

    project = tmp_path / "repo"
    squad = project / ".agent-swarm"
    mission_dir = squad / "m1"
    mission_dir.mkdir(parents=True)
    wrapper_dir = web_lead._write_asw_wrapper(mission_dir)
    wrapper_path = str((wrapper_dir / "asw").resolve())
    settings = web_lead._write_lead_guard(mission_dir, "claude", "m1", squad, project)
    hook_cmd = json.loads(settings.read_text())["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    argv = shlex.split(hook_cmd)

    cmd = "asw status --mission-id m1"
    ok = subprocess.run(
        argv, input=json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}}),
        capture_output=True, text=True, timeout=10,
    )
    assert ok.returncode == 0, ok.stderr
    out = json.loads(ok.stdout)
    expected = f"{shlex.quote(wrapper_path)} status --mission-id m1"
    assert out["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
    assert out["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert out["hookSpecificOutput"]["updatedInput"]["command"] == expected

    # Verify pi extension mutates event.input.command in place (skip only if node absent).
    guard_mjs = web_lead._write_lead_guard(mission_dir, "pi", "m1", squad, project)
    node_bin = shutil.which("node")
    assert node_bin is not None
    runner = (
        f"import ext from {json.dumps(guard_mjs.as_uri())};"
        "let handler;"
        "ext({ on(name, fn) { if (name === 'tool_call') handler = fn; } });"
        f"const ev = {{ toolName: 'bash', input: {{ command: {json.dumps(cmd)} }} }};"
        "const res = handler(ev);"
        "console.log(JSON.stringify({ res: res ?? null, cmd: ev.input.command }));"
    )
    node_res = subprocess.run([node_bin, "--input-type=module", "-e", runner],
                              capture_output=True, text=True, timeout=10)
    assert node_res.returncode == 0, node_res.stderr
    parsed = json.loads(node_res.stdout)
    assert parsed["res"] is None
    assert parsed["cmd"] == expected


def test_lead_cannot_decide_approved_or_changes_requested(tmp_path):
    project = tmp_path / "repo"
    squad = project / ".agent-swarm"
    squad.mkdir(parents=True)
    for result in ("approved", "changes_requested", "aborted", "APPROVED"):
        allowed, reason = web_lead.check_lead_command(
            f"asw decide --mission-id m1 --role w --what x --why y --evidence z --result {result}",
            "m1", str(squad), str(project),
        )
        assert not allowed, result
        assert "approved" in reason and "changes_requested" in reason
    prompt = web_lead._lead_prompt("m1", "obj", "done", "implement", [], None)
    assert "approved" in prompt and "changes_requested" in prompt and "aborted" in prompt


def test_ensure_collectors_skips_workers_without_pid_or_terminal_when_dedupe(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path / "repo")
    root = repo / ".agent-swarm"
    store = LedgerStore.init(root)
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "a" * 32}, "orphan")
    store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "b" * 32, "terminal_id": "t1"}, "term")
    started = []

    class DummyProc:
        def poll(self):
            return None

    monkeypatch.setattr(web_lead, "_start_collector", lambda r, m, role, command_fn=None: (started.append(role), DummyProc())[1])
    web_lead._COLLECTORS.clear()
    res = web_lead.ensure_collectors(root, "m1", dedupe=True)
    assert res == ["term"]
    assert started == ["term"]

