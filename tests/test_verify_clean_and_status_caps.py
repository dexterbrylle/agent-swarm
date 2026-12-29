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


def _verify_mission(tmp_path: Path, extra_files: dict[str, str] | None = None) -> tuple[LedgerStore, Path, Path]:
    files = {"marker.txt": "off\n", **(extra_files or {})}
    base = _repo(tmp_path / "base-repo", files)
    head = _repo(tmp_path / "head-repo", files)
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


# --- clean-replay-r2 --------------------------------------------------------


def test_clean_replay_r2_hidden_edits_refused_and_sparse_checkout_allowed(tmp_path, monkeypatch):
    base = _repo(tmp_path / "base", {"kept/a.txt": "a\n", "other/b.txt": "b\n"})
    head = _repo(tmp_path / "head", {"kept/a.txt": "a\n", "other/b.txt": "b\n"})

    # assume-unchanged (even without an edit, and with a hidden edit) is refused.
    _git(head, "update-index", "--assume-unchanged", "kept/a.txt")
    (head / "kept/a.txt").write_text("hidden\n")
    refused = verify.replay_code_evidence("c1", "w", "grep -qx hidden kept/a.txt", base_dir=base, head_dir=head)
    assert refused.verdict is not ClaimVerdict.VERIFIED and refused.head_exit_code is None
    assert "assume-unchanged" in refused.reason and "kept/a.txt" in refused.reason
    ok_base, _restored, msg_base = verify.verify_base_worktree(head, _git(head, "rev-parse", "HEAD"), managed=False)
    assert not ok_base and "assume-unchanged" in msg_base and "kept/a.txt" in msg_base
    _git(head, "update-index", "--no-assume-unchanged", "kept/a.txt")
    _git(head, "checkout", "--", "kept/a.txt")

    # skip-worktree whose file exists on disk is refused.
    _git(head, "update-index", "--skip-worktree", "other/b.txt")
    (head / "other/b.txt").write_text("hidden\n")
    refused = verify.replay_code_evidence("c1", "w", "grep -qx hidden other/b.txt", base_dir=base, head_dir=head)
    assert refused.verdict is not ClaimVerdict.VERIFIED and refused.head_exit_code is None
    assert "skip-worktree" in refused.reason and "other/b.txt" in refused.reason
    _git(head, "update-index", "--no-skip-worktree", "other/b.txt")
    _git(head, "checkout", "--", "other/b.txt")

    # A normal sparse checkout (skip-worktree entries absent on disk) still works.
    sparse = tmp_path / "sparse"
    _git(tmp_path, "clone", "-q", "--no-checkout", str(head), str(sparse))
    _git(sparse, "sparse-checkout", "init", "--cone")
    _git(sparse, "sparse-checkout", "set", "kept")
    _git(sparse, "checkout", "-q")
    assert (sparse / "kept/a.txt").exists() and not (sparse / "other/b.txt").exists()
    (base / "kept/a.txt").write_text("base\n")
    _git(base, "add", "kept/a.txt")
    _git(base, "commit", "-qm", "base change")
    allowed = verify.replay_code_evidence("c1", "w", "grep -qx a kept/a.txt", base_dir=base, head_dir=sparse)
    assert allowed.verdict is ClaimVerdict.VERIFIED, allowed.reason

    # Materializing a sparse-excluded file on disk is refused (Git clears S and reports it modified,
    # or older Git keeps S and our hidden-edit check refuses it).
    (sparse / "other").mkdir(parents=True, exist_ok=True)
    (sparse / "other/b.txt").write_text("injected\n")
    refused = verify.replay_code_evidence("c1", "w", "grep -qx a kept/a.txt", base_dir=base, head_dir=sparse)
    assert refused.verdict is not ClaimVerdict.VERIFIED
    assert "other/b.txt" in refused.reason and "dirty checkout" in refused.reason.lower()
    (sparse / "other/b.txt").unlink()

    # git ls-files failure fails closed.
    monkeypatch.setattr(verify, "_hidden_edit_paths", lambda *a, **k: None)
    failed = verify.replay_code_evidence("c1", "w", "grep -qx a kept/a.txt", base_dir=base, head_dir=sparse)
    assert failed.verdict is not ClaimVerdict.VERIFIED and "git ls-files failed" in failed.reason


def test_clean_replay_r2_hidden_edit_during_replay_refused(tmp_path, capsys):
    store, base, head = _verify_mission(tmp_path)
    before = store.events("m1")
    cmd = (
        f'if test "$(basename "$PWD")" = {head.name}; then '
        'git update-index --assume-unchanged marker.txt && echo hack > marker.txt; '
        'fi; grep -qx hack marker.txt'
    )
    flags = ["verify", "--squad-dir", str(store.squad_dir), "--mission-id", "m1"]
    code = cli.main([*flags, "worker", "c1", cmd])
    out = json.loads(capsys.readouterr().out)
    assert code == 2 and "changed during replay" in out["message"].lower(), out
    assert store.events("m1") == before


def test_clean_replay_r2_base_command_cannot_dirty_head_and_head_cannot_dirty_base(tmp_path, capsys):
    store, base, head = _verify_mission(tmp_path)
    head_ran = tmp_path / "head_ran"
    before = store.events("m1")
    # Base command creates an untracked file in head; head command must not run.
    cmd_untracked = (
        f'if test "$(basename "$PWD")" = {base.name}; then echo poison > {str(head / "poison.txt")!r}; exit 1; fi; '
        f'touch {str(head_ran)!r}; test -f poison.txt'
    )
    flags = ["verify", "--squad-dir", str(store.squad_dir), "--mission-id", "m1"]
    code = cli.main([*flags, "worker", "c1", cmd_untracked])
    out = json.loads(capsys.readouterr().out)
    assert code == 2 and "poison.txt" in out["message"] and "dirty checkout" in out["message"].lower(), out
    assert not head_ran.exists()
    assert store.events("m1") == before
    (head / "poison.txt").unlink()

    # Base command edits a tracked file in head; head command must not run.
    cmd_tracked = (
        f'if test "$(basename "$PWD")" = {base.name}; then echo on > {str(head / "marker.txt")!r}; exit 1; fi; '
        f'touch {str(head_ran)!r}; grep -qx on marker.txt'
    )
    code = cli.main([*flags, "worker", "c1", cmd_tracked])
    out = json.loads(capsys.readouterr().out)
    assert code == 2 and "marker.txt" in out["message"] and "dirty checkout" in out["message"].lower(), out
    assert not head_ran.exists()
    assert store.events("m1") == before
    _git(head, "checkout", "--", "marker.txt")

    # Head command creates an untracked file in base; refused as drift and nothing recorded.
    cmd_reverse = (
        f'if test "$(basename "$PWD")" = {head.name}; then echo poison > {str(base / "from_head.txt")!r}; exit 0; fi; '
        'exit 1'
    )
    code = cli.main([*flags, "worker", "c1", cmd_reverse])
    out = json.loads(capsys.readouterr().out)
    assert code == 2 and "from_head.txt" in out["message"] and "changed during replay" in out["message"].lower(), out
    assert store.events("m1") == before


def test_clean_replay_r2_external_untracked_drift_refused_after_replay(tmp_path, capsys, monkeypatch):
    store, _base, head = _verify_mission(tmp_path)
    before = store.events("m1")
    real = cli.replay_code_evidence

    def dirty_after(*args, **kwargs):
        res = real(*args, **kwargs)
        (head / "external.tmp").write_text("drift\n")
        return res

    monkeypatch.setattr(cli, "replay_code_evidence", dirty_after)
    flags = ["verify", "--squad-dir", str(store.squad_dir), "--mission-id", "m1"]
    code = cli.main([*flags, "worker", "c1", '[ "$(basename "$PWD")" = head-repo ]'])
    out = json.loads(capsys.readouterr().out)
    assert code == 2 and "changed during replay" in out["message"].lower(), out
    assert store.events("m1") == before


def test_clean_replay_r2_own_untracked_stands_then_next_replay_names_it_and_ignored_passes(tmp_path, capsys):
    store, base, head = _verify_mission(tmp_path, {".gitignore": "cache/\n*.pyc\n"})
    flags = ["verify", "--squad-dir", str(store.squad_dir), "--mission-id", "m1"]

    # Command writing ignored files passes now and on the next replay.
    ignored_cmd = 'mkdir -p cache && echo ok > cache/data.pyc && test "$(basename "$PWD")" = head-repo'
    assert cli.main([*flags, "worker", "c1", ignored_cmd]) == 0
    capsys.readouterr()
    assert cli.main([*flags, "worker", "c2", ignored_cmd]) == 0
    capsys.readouterr()

    # Command writing an untracked non-ignored file in its own checkout: verdict stands,
    # then the next replay refuses and clearly names the file to clean.
    own_cmd = 'echo log > own_artifact.log && test "$(basename "$PWD")" = head-repo'
    code = cli.main([*flags, "worker", "c1", own_cmd])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["ok"] is True, out
    assert (base / "own_artifact.log").exists() and (head / "own_artifact.log").exists()

    code = cli.main([*flags, "worker", "c2", 'test "$(basename "$PWD")" = head-repo'])
    out = json.loads(capsys.readouterr().out)
    assert code == 2 and "own_artifact.log" in out["message"] and "commit or remove" in out["message"].lower(), out


def test_clean_replay_r2_status_caps_decisions_and_blocked_reason_but_keeps_objective_and_done(tmp_path, capsys):
    store = LedgerStore.init(tmp_path / "squad")
    long_objective = "objective-" + "o" * 350
    long_done = "done-" + "d" * 350
    long_what = "what-" + "w" * 300
    long_why = "why-" + "y" * 300
    long_evidence = "ev-" + "e" * 300
    long_result = "res-" + "r" * 300
    long_blocked = "blocked-" + "b" * 300
    store.append("m1", EventType.MISSION_INIT, {"objective": long_objective, "done_predicate": long_done})
    store.append("m1", EventType.DECISION, {
        "what": long_what, "why": long_why, "evidence": long_evidence, "result": long_result,
    }, "lead")
    store.append("m1", EventType.WORKER_COMPLETE, {"result": {
        "role": "coder", "status": "BLOCKED", "summary": "stuck", "blocked_reason": long_blocked,
        "claims": [],
    }}, "coder")

    flags = ["status", "--mission-id", "m1", "--squad-dir", str(store.squad_dir)]
    assert cli.main(flags) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["objective"] == long_objective
    assert out["done_predicate"] == long_done
    decision = out["decisions"][0]
    for field, original in (("what", long_what), ("why", long_why),
                            ("evidence", long_evidence), ("result", long_result)):
        assert decision[field].startswith(original[:200])
        assert f"{len(original)} chars" in decision[field]
        assert decision[f"{field}_truncated"] is True
        assert decision[f"{field}_chars"] == len(original)
    worker = out["workers"]["coder"]
    assert worker["blocked_reason"].startswith(long_blocked[:200])
    assert f"{len(long_blocked)} chars" in worker["blocked_reason"]
    assert worker["blocked_reason_truncated"] is True
    assert worker["blocked_reason_chars"] == len(long_blocked)
    assert out["full_hint"] == "asw status --full"

    assert cli.main([*flags, "--full"]) == 0
    full = json.loads(capsys.readouterr().out)
    assert full["decisions"][0]["what"] == long_what
    assert full["decisions"][0]["why"] == long_why
    assert full["decisions"][0]["evidence"] == long_evidence
    assert full["decisions"][0]["result"] == long_result
    assert full["workers"]["coder"]["blocked_reason"] == long_blocked
    assert "full_hint" not in full
