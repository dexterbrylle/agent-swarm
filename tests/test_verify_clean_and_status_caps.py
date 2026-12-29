"""Clean-checkout replay refusals, bounded status output, and the agy brief placeholder."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401

from asw import cli, spawn, verify, web_lead
from asw.evidence import claim_key
from asw.schema import ClaimVerdict, EventType
from asw.store import LedgerStore


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".config").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    spawn._CHILDREN.clear()
    yield
    for pid, proc in list(spawn._CHILDREN.items()):
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
    spawn._CHILDREN.clear()


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True, timeout=30,
    )
    return done.stdout.strip()


def _repo(path: Path, files: dict[str, str]) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.name", "T")
    _git(path, "config", "user.email", "t@example.org")
    for relative, text in files.items():
        target = path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "init")
    return path


def _verify_mission(tmp_path: Path) -> tuple[LedgerStore, Path, Path]:
    base = _repo(tmp_path / "base-repo", {"marker.txt": "off\n"})
    head = _repo(tmp_path / "head-repo", {"marker.txt": "off\n"})
    squad = tmp_path / "squad"
    store = LedgerStore.init(squad)
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("m1", EventType.MISSION_PLAN, {"defaults": {
        "base_dir": str(base), "base_sha": _git(base, "rev-parse", "HEAD"),
    }})
    store.append("m1", EventType.WORKER_SPAWNING, {"work_dir": str(head)}, "worker")
    store.append("m1", EventType.WORKER_COMPLETE, {"result": {
        "role": "worker", "status": "PASS", "summary": "ok",
        "claims": [
            {"claim_id": "c1", "summary": "s1", "verdict": "VERIFIED", "evidence": None},
            {"claim_id": "c2", "summary": "s2", "verdict": "VERIFIED", "evidence": None},
        ],
    }}, "worker")
    return store, base, head


# --- clean-replay -----------------------------------------------------------


def test_clean_replay_refuses_uncommitted_head_edit_that_changes_result(tmp_path):
    base = _repo(tmp_path / "base", {"marker.txt": "off\n"})
    head = _repo(tmp_path / "head", {"marker.txt": "off\n"})
    (head / "marker.txt").write_text("on\n")
    refused = verify.replay_code_evidence(
        "c1", "coder", "grep -qx on marker.txt", base_dir=base, head_dir=head,
    )
    assert refused.verdict is not ClaimVerdict.VERIFIED
    assert "marker.txt" in refused.reason and "commit or remove" in refused.reason.lower()
    assert refused.base_exit_code is None and refused.head_exit_code is None
    _git(head, "add", "marker.txt")
    _git(head, "commit", "-q", "-m", "on")
    verified = verify.replay_code_evidence(
        "c1", "coder", "grep -qx on marker.txt", base_dir=base, head_dir=head,
    )
    assert verified.verdict is ClaimVerdict.VERIFIED


def test_clean_replay_refuses_every_dirty_kind_and_allows_ignored_asw_files(tmp_path, monkeypatch):
    base = _repo(tmp_path / "base", {"marker.txt": "off\n"})
    head = _repo(tmp_path / "head", {"marker.txt": "off\n", ".gitignore": "cache/\n*.pyc\n"})

    def refused(command: str) -> str:
        result = verify.replay_code_evidence("c1", "w", command, base_dir=base, head_dir=head)
        assert result.verdict is not ClaimVerdict.VERIFIED
        assert result.head_exit_code is None
        return result.reason

    (head / "marker.txt").write_text("on\n")
    assert "marker.txt" in refused("test -f marker.txt")
    _git(head, "checkout", "--", "marker.txt")

    (head / "marker.txt").write_text("on\n")
    _git(head, "add", "marker.txt")
    assert "marker.txt" in refused("test -f marker.txt")
    _git(head, "reset", "-q", "--hard", "HEAD")

    for index in range(6):
        (head / f"u{index}.txt").write_text("x\n")
    reason = refused("test -f marker.txt")
    assert all(f"u{index}.txt" in reason for index in range(5))
    assert "and 1 more" in reason
    for index in range(6):
        (head / f"u{index}.txt").unlink()

    (head / "cache").mkdir()
    (head / "cache" / "a.pyc").write_text("cache\n")
    (head / ".agent-swarm").mkdir()
    (head / ".agent-swarm" / "ledger.db").write_text("db\n")
    allowed = verify.replay_code_evidence(
        "c1", "w", "test -f cache/a.pyc", base_dir=base, head_dir=head,
    )
    assert allowed.verdict is ClaimVerdict.VERIFIED, allowed.reason

    monkeypatch.setattr(verify, "_status_porcelain", lambda *a, **k: None)
    assert "git status failed" in refused("test -f cache/a.pyc")


def test_clean_replay_cli_refuses_dirty_head_and_records_nothing(tmp_path, capsys):
    store, _base, head = _verify_mission(tmp_path)
    (head / "marker.txt").write_text("on\n")
    before = store.events("m1")
    flags = ["verify", "--squad-dir", str(store.squad_dir), "--mission-id", "m1"]
    code = cli.main([*flags, "worker", "c1", "grep -qx on marker.txt"])
    out = json.loads(capsys.readouterr().out)
    assert code == 2 and "marker.txt" in out["message"] and "commit or remove" in out["message"].lower(), out
    code = cli.main([*flags, "--claim", "worker:c1:grep -qx on marker.txt",
                     "--claim", "worker:c2:grep -qx on marker.txt"])
    out = json.loads(capsys.readouterr().out)
    assert code == 2 and "marker.txt" in out["message"], out
    assert store.events("m1") == before


# --- status-caps ------------------------------------------------------------


def _status_mission(tmp_path: Path):
    store = LedgerStore.init(tmp_path / "squad")
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    long_summary = "claim-summary-" + "x" * 400
    long_command = "echo " + "c" * 400
    long_task = "task-" + "t" * 400
    workers = {
        "a": ("a" * 3000, long_task),
        "b": ("b" * 3000, "short"),
        "c": ("c" * 3000, ""),
        "d": ("d" * 1000, ""),
    }
    for role, (summary, task) in workers.items():
        claims = ([{
            "claim_id": "c1", "summary": long_summary, "verdict": "VERIFIED",
            "evidence": {"command": long_command, "mode": "REPLAY_VERIFIED", "exit_code": 0,
                         "base_sha": "a" * 40, "head_sha": "b" * 40},
        }] if role == "a" else [{"claim_id": "c1", "summary": "ok", "verdict": "INCONCLUSIVE"}])
        store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": f"tok-{role}", "task": task}, role)
        store.append("m1", EventType.WORKER_COMPLETE, {"result": {
            "role": role, "status": "PASS", "summary": summary, "claims": claims,
        }}, role)
    return store, long_summary, long_command, long_task, workers


def test_status_caps_default_bounds_text_but_keeps_fields_and_records(tmp_path, capsys):
    store, long_summary, long_command, long_task, workers = _status_mission(tmp_path)
    before = store.events("m1")
    flags = ["status", "--mission-id", "m1", "--squad-dir", str(store.squad_dir)]
    assert cli.main(flags) == 0
    out = json.loads(capsys.readouterr().out)
    claim = out["claims"][claim_key("a", "c1")]
    assert claim["claim_id"] == "c1" and claim["verdict"] == "VERIFIED"
    assert claim["evidence"]["mode"] == "REPLAY_VERIFIED" and claim["evidence"]["exit_code"] == 0
    assert claim["summary"].startswith(long_summary[:200])
    assert f"{len(long_summary)} chars" in claim["summary"]
    assert claim["evidence"]["command"].startswith(long_command[:200])
    assert f"{len(long_command)} chars" in claim["evidence"]["command"]
    task = out["workers"]["a"]["details"]["task"]
    assert task.startswith(long_task[:200]) and f"{len(long_task)} chars" in task
    inline = {role: out["workers"][role]["summary"] for role in workers}
    assert all(len(text) <= 2000 for text in inline.values())
    assert sum(map(len, inline.values())) <= 6000
    assert out["workers"]["a"]["summary_chars"] == 3000
    assert out["workers"]["d"]["summary"] == "" and out["workers"]["d"]["summary_truncated"] is True
    assert out["full_hint"] == "asw status --full"
    assert not (store.squad_dir / "m1" / "spills").exists()
    assert store.events("m1") == before

    assert cli.main([*flags, "--full"]) == 0
    full = json.loads(capsys.readouterr().out)
    assert full["claims"][claim_key("a", "c1")]["summary"] == long_summary
    assert full["claims"][claim_key("a", "c1")]["evidence"]["command"] == long_command
    assert full["workers"]["a"]["details"]["task"] == long_task
    assert all(full["workers"][role]["summary"] == workers[role][0] for role in workers)
    assert "full_hint" not in full

    assert cli.main([*flags, "--events"]) == 0
    events = json.loads(capsys.readouterr().out)
    assert isinstance(events, list) and long_summary in json.dumps(events)

    spills = tmp_path / "spills"
    assert cli.main([*flags, "--spill-dir", str(spills)]) == 0
    capped = json.loads(capsys.readouterr().out)
    assert capped["inline_caps"]["spill_dir"] == str(spills)
    assert (spills / "a.txt").read_text() == workers["a"][0]


def test_status_caps_full_is_allowed_for_a_lead(tmp_path):
    project = tmp_path / "repo"
    squad = project / ".agent-swarm"
    squad.mkdir(parents=True)
    allowed, reason = web_lead.check_lead_command(
        "asw status --mission-id m1 --full", "m1", str(squad), str(project),
    )
    assert allowed, reason


# --- spawn-output -----------------------------------------------------------


def test_spawn_output_hides_agy_brief_in_printed_json_only(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "agentswarm.toml"
    config.write_text(
        '[roles.worker]\nprovider_family = "openai"\nmodel = "m"\nharness = "agy"\n'
        '[domains.codebase_readonly]\nread_only = true\n'
    )
    flags = ["--mission-id", "m1", "--squad-dir", str(tmp_path / "squad")]
    assert cli.main(["start", "o", *flags, "--done", "d", "--base", str(tmp_path)]) == 0
    capsys.readouterr()
    brief_text = "BRIEF_MARKER " + "z" * 400
    seen = {}

    def fake(worker, guard, prompt_path, **kwargs):
        seen["prompt"] = kwargs.get("prompt_text")
        return [sys.executable, "-c", "pass", "-p", kwargs.get("prompt_text")]

    monkeypatch.setattr(spawn, "build_headless_command", fake)
    code = cli.main(["spawn", *flags, "coder", brief_text, "--config", str(config),
                     "--work-dir", str(tmp_path)])
    out = json.loads(capsys.readouterr().out)
    assert code == 0, out
    assert brief_text in seen["prompt"]
    assert out["spawn"]["harness"] == "agy"
    command = out["spawn"]["command"]
    assert command[-2] == "-p" and command[-1] == "<brief omitted; see prompt_path>"
    assert brief_text not in json.dumps(out) and "z" * 100 not in json.dumps(out)
    assert brief_text in Path(out["spawn"]["prompt_path"]).read_text()
