"""Tests for dashboard POST actions, lead mode, git safety guards, and web.py defect fixes."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
import time
from http.client import HTTPConnection
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, spawn, web, web_actions
from asw.schema import EventType
from asw.store import LedgerStore


def _client(server):
    def request(path, body=None, **headers):
        headers.setdefault("Authorization", "Bearer " + server.token)
        if body is not None:
            headers.setdefault("Content-Type", "application/json")
            headers.setdefault("Origin", server.origin)
        data = json.dumps(body) if body is not None else None
        conn = HTTPConnection(*server.server_address, timeout=30)
        try:
            conn.request("POST" if data is not None else "GET", path, data, headers)
            response = conn.getresponse()
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
        finally:
            conn.close()
    return request


def _git(repo: Path, *args: str) -> str:
    done = cli._git(repo, *args)
    return done.stdout.strip()


def _init_repo(path: Path) -> tuple[Path, str, str]:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "user.email", "test@example.org")
    (path / "app.txt").write_text("base\n")
    _git(path, "add", "app.txt")
    _git(path, "commit", "-q", "-m", "base")
    base = _git(path, "rev-parse", "HEAD")
    main = _git(path, "symbolic-ref", "--short", "HEAD")
    return path, base, main


def _make_stub(directory: Path, name: str, script: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    stub = directory / name
    stub.write_text("#!/bin/sh\n" + script)
    stub.chmod(0o755)
    return stub


def _worker_stub(directory: Path, name: str = "claude") -> Path:
    return _make_stub(directory, name, (
        "for arg do last=$arg; done\n"
        "name=${last##*/}\n"
        "printf '{\"role\":\"%s\",\"status\":\"PASS\",\"summary\":\"ok\","
        "\"claims\":[],\"artifacts\":[],\"blocked_reason\":null,\"cost_usd\":0.5,\"tokens_used\":20}\\n' \"${name%.md}\"\n"
    ))


def _make_completed_mission(
    tmp_path: Path,
    monkeypatch,
    *,
    mission: str = "m1",
    role: str = "worker",
    branch: str | None = "m1/worker",
    work_content: str = "base\nchange\n",
    file_name: str = "app.txt",
    claims: list[dict] | None = None,
    checklist: list[dict] | None = None,
    g3_timeout: float = 120.0,
    g3_cmd: list[str] | None = None,
):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    repo, base, main = _init_repo(tmp_path / "repo")
    base_dir = tmp_path / "base-wt"
    _git(repo, "worktree", "add", "-f", "--detach", str(base_dir), base)
    work_dir = repo
    if branch is not None:
        work_dir = tmp_path / "work-wt"
        _git(repo, "worktree", "add", "-b", branch, str(work_dir), base)
        (work_dir / file_name).write_text(work_content)
        _git(work_dir, "add", file_name)
        _git(work_dir, "commit", "-q", "-m", "worker change")
        head_sha = _git(repo, "rev-parse", f"refs/heads/{branch}")
    else:
        head_sha = None
    root = repo / ".agent-swarm"
    store = LedgerStore.init(root)
    store.append(mission, EventType.MISSION_INIT, {
        "objective": "Ship feature", "done_predicate": "All tests pass", "playbook": "implement",
    })
    plan: dict = {
        "defaults": {
            "base_repo": str(repo),
            "base_sha": base,
            "base_dir": str(base_dir),
            "worktree_root": str(tmp_path / "wt-root"),
            "g3_timeout": g3_timeout,
            "g3_cmd": g3_cmd,
        }
    }
    if checklist is not None:
        plan["checklist"] = checklist
    store.append(mission, EventType.MISSION_PLAN, plan)
    cli._write_current(root, mission)
    details: dict = {
        "spawn_token": "a" * 32,
        "harness": "claude",
        "provider_family": "anthropic",
        "model": "claude-test",
        "work_dir": str(work_dir),
    }
    if branch is not None:
        details.update(branch=branch, managed_worktree=True)
    store.append(mission, EventType.WORKER_SPAWNING, details, role)
    store.append(mission, EventType.WORKER_COMPLETE, {"result": {
        "role": role,
        "status": "PASS",
        "summary": "Done.",
        "claims": claims if claims is not None else [],
        "artifacts": [file_name] if branch is not None else [],
        "blocked_reason": None,
        "cost_usd": 0.25,
        "tokens_used": 100,
    }}, role)
    snap = web.snapshot(root, mission, None)
    task = next(t for t in snap["tasks"] if t["role"] == role)
    return {
        "repo": repo, "root": root, "store": store, "base": base, "main": main,
        "base_dir": base_dir, "work_dir": work_dir, "branch": branch,
        "head_sha": head_sha, "launch": task["launch"], "mission": mission, "role": role,
    }


# --- layout & web.py defect fixes ------------------------------------------


def test_actions_contract_and_one_way_imports():
    assert set(web_actions.ACTIONS) == {
        "/api/start", "/api/approve", "/api/request-changes", "/api/resolve", "/api/reap", "/api/finish",
    }
    assert not hasattr(web, "_INITIAL_ACTIONS")
    source = Path(web_actions.__file__).read_text()
    assert "from asw import web\n" not in source and "import asw.web" not in source
    assert "from asw.web " not in source


def test_cost_complete_false_when_zero_with_tokens_or_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for label, payload, expected in (
        ("zero-with-tokens", {"cost_usd": 0, "tokens_used": 500}, False),
        ("missing-cost", {"tokens_used": 500}, False),
        ("nonzero-cost", {"cost_usd": 0.12, "tokens_used": 500}, True),
    ):
        root = tmp_path / label
        store = LedgerStore.init(root)
        store.append("m", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
        store.append("m", EventType.WORKER_SPAWNING, {"spawn_token": "a" * 32}, "a")
        store.append("m", EventType.WORKER_COMPLETE, {"result": {
            "role": "a", "status": "PASS", "summary": "ok", "claims": [], "artifacts": [], **payload,
        }}, "a")
        view = web.snapshot(root, "m", None)
        assert view["kpis"]["spend"]["cost_complete"] is expected, label


def test_avg_work_seconds_counts_completed_workers_only(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    times = iter([
        "2026-01-01T00:00:00Z",  # init
        "2026-01-01T00:00:10Z",  # done spawn
        "2026-01-01T00:00:30Z",  # done complete (work_s = 20)
        "2026-01-01T00:00:10Z",  # run spawn (work_s = 110)
        "2026-01-01T00:00:12Z",  # run running
        "2026-01-01T00:00:10Z",  # fail spawn
        "2026-01-01T00:00:50Z",  # fail (work_s = 40)
    ])
    root = tmp_path / "avg"
    store = LedgerStore.init(root, clock=lambda: next(times))
    store.append("m", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("m", EventType.WORKER_SPAWNING, {"spawn_token": "1" * 32}, "done_w")
    store.append("m", EventType.WORKER_COMPLETE, {"result": {
        "role": "done_w", "status": "PASS", "summary": "ok", "claims": [], "artifacts": [],
        "cost_usd": 1.0, "tokens_used": 10,
    }}, "done_w")
    store.append("m", EventType.WORKER_SPAWNING, {"spawn_token": "2" * 32, "streams_output": True}, "run_w")
    store.append("m", EventType.WORKER_RUNNING, {
        "pid": os.getpid(), "pgid": os.getpgid(0), "spawn_token": "2" * 32,
    }, "run_w")
    store.append("m", EventType.WORKER_SPAWNING, {"spawn_token": "3" * 32}, "fail_w")
    store.append("m", EventType.WORKER_FAIL, {"reason": "oops"}, "fail_w")
    monkeypatch.setattr(web, "utc_now", lambda: "2026-01-01T00:02:00Z")
    view = web.snapshot(root, "m", None)
    assert view["kpis"]["avg_work_seconds"] == 20.0


def test_changes_requested_decision_sets_done_unapproved(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    times = iter([
        "2026-01-01T00:00:00Z",
        "2026-01-01T00:00:10Z",
        "2026-01-01T00:00:20Z",
        "2026-01-01T00:00:35Z",
    ])
    root = tmp_path / "cr"
    store = LedgerStore.init(root, clock=lambda: next(times))
    store.append("m", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("m", EventType.WORKER_SPAWNING, {"spawn_token": "a" * 32}, "a")
    store.append("m", EventType.WORKER_COMPLETE, {"result": {
        "role": "a", "status": "PASS", "summary": "ok", "claims": [], "artifacts": [],
        "cost_usd": 1.0, "tokens_used": 10,
    }}, "a")
    store.append("m", EventType.DECISION, {
        "what": "changes requested", "why": "fix edge case", "evidence": "a-r2", "result": "changes_requested",
    }, "a")
    monkeypatch.setattr(web, "utc_now", lambda: "2026-01-01T00:05:00Z")
    view = web.snapshot(root, "m", None)
    task = view["tasks"][0]
    assert task["lane"] == "done" and task["approved"] is False
    assert (task["wait_began_s"], task["wait_ended_s"], task["wait_s"]) == (20, 35, 15)


def test_branch_refs_win_over_tags_and_handle_odd_names(tmp_path, monkeypatch):
    branch = "m1/feat+odd=1@ok"
    ctx = _make_completed_mission(tmp_path, monkeypatch, branch=branch)
    repo, root, base = ctx["repo"], ctx["root"], ctx["base"]
    # Tag with the exact same name points at base, NOT at the branch tip.
    _git(repo, "tag", branch, base)
    assert ctx["head_sha"] != base

    view = web.snapshot(root, "m1", None)
    task = view["tasks"][0]
    assert task["branch_status"]["head_sha"] == ctx["head_sha"]
    assert task["branch_status"]["merged"] is False

    diff = web.diff(root, "m1", "worker")
    assert diff["head_sha"] == ctx["head_sha"]
    assert any(item["path"] == "app.txt" for item in diff["files"])

    code, body = web_actions.ACTIONS["/api/approve"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": ctx["head_sha"], "claim_commands": {},
    })
    assert code == 200, body
    assert body["merged_sha"] == _git(repo, "rev-parse", "HEAD")
    assert (repo / "app.txt").read_text() == "base\nchange\n"


# --- /api/start lead mode --------------------------------------------------


def test_start_lead_claude_pi_unavailable_and_rollback(tmp_path, monkeypatch):
    repo, _, _ = _init_repo(tmp_path / "repo")
    root = repo / ".agent-swarm"
    home = tmp_path / "home"
    home.mkdir()
    bin_dir = tmp_path / "bin"
    dump = tmp_path / "lead_dump.json"
    claude_stub = bin_dir / "claude"
    bin_dir.mkdir(parents=True, exist_ok=True)
    claude_stub.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys, time\n"
        f"open({str(dump)!r}, 'w').write(json.dumps({{'argv': sys.argv[1:], 'env': dict(os.environ), 'cwd': os.getcwd()}}))\n"
        "time.sleep(30)\n"
    )
    claude_stub.chmod(0o755)
    _make_stub(bin_dir, "codex", "exit 0\n")
    _make_stub(bin_dir, "agy", "exit 0\n")
    pi_dump = tmp_path / "pi_dump.json"
    pi_stub = bin_dir / "pi"
    pi_stub.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"open({str(pi_dump)!r}, 'w').write(json.dumps({{'argv': sys.argv[1:], 'stdin': sys.stdin.read(), 'env': dict(os.environ)}}))\n"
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
    prompt = argv[-1]
    assert mission in prompt
    assert "confirmed this mission and its limits" in prompt
    assert "Do not run `asw start` again" in prompt
    assert seen["cwd"] == str(repo.resolve())
    assert seen["env"].get("ANTHROPIC_API_KEY") == "sk-ant-lead-test-1234567890"
    assert "OPENAI_API_KEY" not in seen["env"]
    assert "ASW_SPAWN_TOKEN" not in seen["env"]
    assert "PYTHONPATH" not in seen["env"]

    view = web.snapshot(root, mission, "lead")
    assert view["lead"]["running"] is True
    code, stop_body = web_actions.ACTIONS["/api/reap"](root, {"mission": mission, "lead": True})
    assert code == 200 and stop_body == {"ok": True}
    for _ in range(50):
        if not web.snapshot(root, mission, "lead")["lead"]["running"]:
            break
        time.sleep(0.05)
    assert web.snapshot(root, mission, "lead")["lead"]["running"] is False

    # Pi lead uses explicit --tools allowlist and reads prompt on stdin.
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
    assert "--tools" in pi_seen["argv"] and "--no-mcp" in pi_seen["argv"]
    assert body["mission"] in pi_seen["stdin"]
    assert "ANTHROPIC_API_KEY" not in pi_seen["env"]

    # Failing lead aborts mission and removes lead.json / current / base worktree.
    _make_stub(bin_dir, "claude", "exit 1\n")
    monkeypatch.setattr(web_actions, "start_filtered",
                        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("boom")))
    code, body = web_actions.ACTIONS["/api/start"](root, {
        "mode": "lead", "lead": "claude", "playbook": "implement",
        "objective": "Will fail", "done": "Never",
    })
    assert code == 400 and "boom" in body["error"]
    assert cli.read_current(root) is None


# --- /api/approve ----------------------------------------------------------


def test_approve_verifies_edited_command_merges_resolves_and_skips_commandless(tmp_path, monkeypatch):
    ctx = _make_completed_mission(
        tmp_path, monkeypatch,
        claims=[
            {
                "claim_id": "c1", "summary": "has cmd", "verdict": "VERIFIED",
                "evidence": {"command": "false", "mode": "REPLAY_VERIFIED", "exit_code": 0},
            },
            {
                "claim_id": "c2", "summary": "no cmd", "verdict": "VERIFIED", "evidence": None,
            },
        ],
        checklist=[{"id": "worker", "item": "Finish worker task", "required": True}],
    )
    root, repo = ctx["root"], ctx["repo"]
    # Omitting a pending VERIFIED claim with a command is 409 before anything runs.
    code, body = web_actions.ACTIONS["/api/approve"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": ctx["head_sha"], "claim_commands": {},
    })
    assert code == 409 and "c1" in body["error"]

    # Unknown claim is 400.
    code, _ = web_actions.ACTIONS["/api/approve"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": ctx["head_sha"], "claim_commands": {"c1": "true", "unknown": "true"},
    })
    assert code == 400

    # Edited command ("grep -q change app.txt") runs instead of recorded "false".
    code, body = web_actions.ACTIONS["/api/approve"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": ctx["head_sha"], "claim_commands": {"c1": "grep -q change app.txt"},
    })
    assert code == 200, body
    assert body["ok"] is True
    assert body["verified"] == ["c1"]
    assert body["skipped_claims"] == ["c2"]
    assert body["resolved"] == ["worker"]
    assert body["merged_sha"] == _git(repo, "rev-parse", "HEAD")
    assert (repo / "app.txt").read_text() == "base\nchange\n"

    view = web.snapshot(root, "m1", None)
    task = view["tasks"][0]
    assert task["lane"] == "done" and task["approved"] is True
    assert any(d["result"] == "approved" for d in view["decisions"])

    # Already approved returns 409; already verified claim returns 400 if checked before settled.
    code, _ = web_actions.ACTIONS["/api/approve"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": ctx["head_sha"], "claim_commands": {"c1": "true"},
    })
    assert code == 409


def test_approve_refuses_redacted_command_and_never_runs_it(tmp_path, monkeypatch):
    secret = "super-secret-token-778899"
    monkeypatch.setenv("MY_API_KEY", secret)
    marker = tmp_path / "ran.txt"
    ctx = _make_completed_mission(
        tmp_path, monkeypatch,
        claims=[{
            "claim_id": "c1", "summary": "redacted cmd", "verdict": "VERIFIED",
            "evidence": {"command": f"echo {secret} > {marker}", "mode": "REPLAY_VERIFIED", "exit_code": 0},
        }],
    )
    displayed = web.snapshot(ctx["root"], "m1", None)["tasks"][0]["claims"][0]["command"]
    assert "[REDACTED_SECRET]" in displayed
    code, body = web_actions.ACTIONS["/api/approve"](ctx["root"], {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": ctx["head_sha"], "claim_commands": {"c1": displayed},
    })
    assert code == 422, body
    assert "redaction" in body["error"].lower() or "manual" in body["error"].lower()
    assert body["failed_claims"][0]["id"] == "c1"
    assert not marker.exists()
    assert (ctx["repo"] / "app.txt").read_text() == "base\n"


def test_approve_staleness_and_already_verified_claim(tmp_path, monkeypatch):
    ctx = _make_completed_mission(
        tmp_path, monkeypatch,
        claims=[{
            "claim_id": "c1", "summary": "verified", "verdict": "VERIFIED",
            "evidence": {"command": "true", "mode": "REPLAY_VERIFIED", "exit_code": 0},
        }],
        checklist=[{"id": "worker", "item": "Do it", "required": True}],
    )
    root, store = ctx["root"], ctx["store"]
    # Wrong launch -> 409
    code, _ = web_actions.ACTIONS["/api/approve"](root, {
        "mission": "m1", "role": "worker", "launch": "0" * 16,
        "head_sha": ctx["head_sha"], "claim_commands": {"c1": "true"},
    })
    assert code == 409
    # Wrong head_sha -> 409
    code, _ = web_actions.ACTIONS["/api/approve"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": "deadbeef", "claim_commands": {"c1": "true"},
    })
    assert code == 409
    # Already verified claim -> 400
    store.append("m1", EventType.CLAIM_VERIFIED, {
        "claim_id": "c1", "verdict": "VERIFIED",
        "evidence": {"command": "true", "mode": "REPLAY_VERIFIED", "exit_code": 0},
    }, "worker")
    code, body = web_actions.ACTIONS["/api/approve"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": ctx["head_sha"], "claim_commands": {"c1": "true"},
    })
    assert code == 400 and "already verified" in body["error"].lower()


def test_approve_git_prechecks_conflict_and_hook_failure(tmp_path, monkeypatch):
    ctx = _make_completed_mission(tmp_path, monkeypatch, file_name="app.txt", work_content="worker\n")
    repo, root, work_dir = ctx["repo"], ctx["root"], ctx["work_dir"]
    req = {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": ctx["head_sha"], "claim_commands": {},
    }

    # Dirty worker worktree -> 409
    (work_dir / "dirty.txt").write_text("x")
    assert web_actions.ACTIONS["/api/approve"](root, req)[0] == 409
    (work_dir / "dirty.txt").unlink()

    # Detached HEAD -> 409
    _git(repo, "checkout", "-q", "--detach", "HEAD")
    assert web_actions.ACTIONS["/api/approve"](root, req)[0] == 409
    _git(repo, "checkout", "-q", ctx["main"])

    # Open merge in progress -> 409 and NOT aborted
    merge_head = Path(_git(repo, "rev-parse", "--git-path", "MERGE_HEAD"))
    if not merge_head.is_absolute():
        merge_head = repo / merge_head
    merge_head.write_text(ctx["base"] + "\n")
    assert web_actions.ACTIONS["/api/approve"](root, req)[0] == 409
    assert merge_head.exists()
    merge_head.unlink()

    # Overlapping tracked uncommitted change -> 409 with conflicts
    (repo / "app.txt").write_text("local edit\n")
    code, body = web_actions.ACTIONS["/api/approve"](root, req)
    assert code == 409 and body["conflicts"] == ["app.txt"]
    _git(repo, "checkout", "-q", "--", "app.txt")

    # Pre-merge-commit hook failure -> 409 and clean abort (no MERGE_HEAD left)
    hooks = repo / ".git" / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    hook = hooks / "pre-merge-commit"
    hook.write_text("#!/bin/sh\necho hook blocked >&2\nexit 1\n")
    hook.chmod(0o755)
    # Create a non-ff commit on main so git creates a merge commit and triggers pre-merge-commit.
    (repo / "other.txt").write_text("main\n")
    _git(repo, "add", "other.txt")
    _git(repo, "commit", "-q", "-m", "main change")
    main_head = _git(repo, "rev-parse", "HEAD")
    code, body = web_actions.ACTIONS["/api/approve"](root, req)
    assert code == 409 and "hook blocked" in body["error"].lower()
    assert not merge_head.exists()
    assert _git(repo, "rev-parse", "HEAD") == main_head
    assert _git(repo, "status", "--porcelain", "--untracked-files=no") == ""
    hook.unlink()

    # Merge conflict -> 409 with conflicts list and clean abort
    (repo / "app.txt").write_text("conflicting main\n")
    _git(repo, "add", "app.txt")
    _git(repo, "commit", "-q", "-m", "conflict")
    conflict_head = _git(repo, "rev-parse", "HEAD")
    code, body = web_actions.ACTIONS["/api/approve"](root, req)
    assert code == 409 and body["conflicts"] == ["app.txt"]
    assert not merge_head.exists()
    assert _git(repo, "rev-parse", "HEAD") == conflict_head
    assert (repo / "app.txt").read_text() == "conflicting main\n"
    assert _git(repo, "status", "--porcelain", "--untracked-files=no") == ""


def test_approve_verify_failure_timeout_and_retry_without_remerge(tmp_path, monkeypatch):
    ctx = _make_completed_mission(
        tmp_path, monkeypatch,
        claims=[{
            "claim_id": "c1", "summary": "fails", "verdict": "VERIFIED",
            "evidence": {"command": "grep -q missing app.txt", "mode": "REPLAY_VERIFIED", "exit_code": 0},
        }],
        checklist=[{"id": "worker", "item": "First", "required": True},
                   {"id": "extra", "item": "Second", "claim_id": "c1", "required": True}],
        g3_timeout=150.0,
    )
    root, repo = ctx["root"], ctx["repo"]
    # Verify failure -> 422, nothing merged
    code, body = web_actions.ACTIONS["/api/approve"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": ctx["head_sha"], "claim_commands": {"c1": "grep -q missing app.txt"},
    })
    assert code == 422 and body["failed_claims"][0]["id"] == "c1"
    assert (repo / "app.txt").read_text() == "base\n"

    # Verify timeout uses max(120, g3_timeout) + 60 and returns 422 without merging
    seen_timeouts = []
    real_run_json = web_actions._run_json

    def fake_timeout(argv, timeout=60):
        seen_timeouts.append(timeout)
        raise ValueError(f"asw verify timed out after {timeout:g}s; the process group was stopped.")

    monkeypatch.setattr(web_actions, "_run_json", fake_timeout)
    code, body = web_actions.ACTIONS["/api/approve"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": ctx["head_sha"], "claim_commands": {"c1": "grep -q change app.txt"},
    })
    assert code == 422 and "timed out" in body["error"]
    assert seen_timeouts == [210.0]
    assert (repo / "app.txt").read_text() == "base\n"

    # Claim changed during verify -> 409 without merging
    def fake_stale(argv, timeout=60):
        raise ValueError("claim changed: worker:c1 changed during replay; verify again")

    monkeypatch.setattr(web_actions, "_run_json", fake_stale)
    code, _ = web_actions.ACTIONS["/api/approve"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": ctx["head_sha"], "claim_commands": {"c1": "grep -q change app.txt"},
    })
    assert code == 409
    assert (repo / "app.txt").read_text() == "base\n"

    # Partial failure after merge: resolve fails on `worker`, retry finishes without re-merging
    monkeypatch.setattr(web_actions, "_run_json", real_run_json)
    real_run = web_actions._run
    resolve_calls = {"count": 0}

    def fail_first_resolve(argv, timeout=60):
        if len(argv) > 3 and argv[3] == "resolve":
            resolve_calls["count"] += 1
            if resolve_calls["count"] == 1:
                raise ValueError("simulated resolve failure")
        return real_run(argv, timeout=timeout)

    monkeypatch.setattr(web_actions, "_run", fail_first_resolve)
    code, body = web_actions.ACTIONS["/api/approve"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": ctx["head_sha"], "claim_commands": {"c1": "grep -q change app.txt"},
    })
    assert code == 400 and "simulated resolve failure" in body["error"]
    merged_head = _git(repo, "rev-parse", "HEAD")
    assert (repo / "app.txt").read_text() == "base\nchange\n"

    monkeypatch.setattr(web_actions, "_run", real_run)
    # Claim c1 is now already verified, so omit it from claim_commands on retry.
    code, body = web_actions.ACTIONS["/api/approve"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": ctx["head_sha"], "claim_commands": {},
    })
    assert code == 200, body
    assert body["merged_sha"] is None  # did not re-merge
    assert body["resolved"] == ["worker"]
    assert _git(repo, "rev-parse", "HEAD") == merged_head
    assert web.snapshot(root, "m1", None)["tasks"][0]["approved"] is True


# --- /api/request-changes --------------------------------------------------


def test_request_changes_spawns_revision_and_approving_revision_resolves_original(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    _worker_stub(bin_dir, "claude")
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + "/usr/bin:/bin")
    ctx = _make_completed_mission(
        tmp_path, monkeypatch,
        branch="m1/worker",
        checklist=[{"id": "worker", "item": "Build app", "required": True}],
    )
    root, repo = ctx["root"], ctx["repo"]

    # Stale launch -> 409
    assert web_actions.ACTIONS["/api/request-changes"](root, {
        "mission": "m1", "role": "worker", "launch": "0" * 16, "feedback": "more tests",
    })[0] == 409

    code, body = web_actions.ACTIONS["/api/request-changes"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"], "feedback": "Add error handling",
    })
    assert code == 201 and body == {"ok": True, "role": "worker-r2"}, body

    # Wait for revision worker to complete via detached collector.
    for _ in range(50):
        view = web.snapshot(root, "m1", None)
        tasks = {t["id"]: t for t in view["tasks"]}
        if tasks["worker-r2"]["state"] == "done":
            break
        time.sleep(0.15)
    assert tasks["worker"]["lane"] == "done" and tasks["worker"]["approved"] is False
    assert tasks["worker-r2"]["state"] == "done"
    assert next(c for c in view["checks"] if c["id"] == "worker")["resolved"] is False

    r2_task = tasks["worker-r2"]
    code, approve_body = web_actions.ACTIONS["/api/approve"](root, {
        "mission": "m1", "role": "worker-r2", "launch": r2_task["launch"],
        "head_sha": r2_task["branch_status"]["head_sha"], "claim_commands": {},
    })
    assert code == 200, approve_body
    assert "worker" in approve_body["resolved"]
    assert (repo / "app.txt").read_text() == "base\nchange\n"


# --- /api/resolve, /api/reap, /api/finish ----------------------------------


def test_resolve_action_handles_dash_prefixed_values(tmp_path, monkeypatch):
    ctx = _make_completed_mission(
        tmp_path, monkeypatch,
        branch=None,
        checklist=[{"id": "item1", "item": "Do item", "required": True}],
    )
    code, body = web_actions.ACTIONS["/api/resolve"](ctx["root"], {
        "mission": "m1", "item_id": "item1", "why": "--verified manually", "evidence": "-commit abc",
    })
    assert code == 200 and body == {"ok": True}
    assert web.snapshot(ctx["root"], "m1", None)["checks"][0]["resolved"] is True


def test_reap_role_reused_pid_and_abort(tmp_path, monkeypatch):
    ctx = _make_completed_mission(tmp_path, monkeypatch, branch=None)
    root = ctx["root"]

    # Bad combinations -> 400
    assert web_actions.ACTIONS["/api/reap"](root, {"mission": "m1", "role": "worker", "abort": True})[0] == 400
    assert web_actions.ACTIONS["/api/reap"](root, {"mission": "m1", "lead": "yes"})[0] == 400
    assert web_actions.ACTIONS["/api/reap"](root, {"mission": "m1"})[0] == 400

    # Reap role with stale launch -> 409
    assert web_actions.ACTIONS["/api/reap"](root, {
        "mission": "m1", "role": "worker", "launch": "0" * 16,
    })[0] == 409

    # Reused PID (wrong pid_start) must NEVER be signalled
    sleeper = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
    )
    try:
        lead_json = root / "m1" / "lead.json"
        lead_json.parent.mkdir(parents=True, exist_ok=True)
        lead_json.write_text(json.dumps({
            "pid": sleeper.pid, "pgid": sleeper.pid, "token": "b" * 32,
            "harness": "claude", "model": "m", "started_at": "2026-01-01T00:00:00Z",
            "pid_start": "Mon Jan  1 00:00:00 1999",
        }))
        lead_json.chmod(0o600)
        code, body = web_actions.ACTIONS["/api/reap"](root, {"mission": "m1", "lead": True})
        assert code == 200 and body == {"ok": True}
        assert sleeper.poll() is None

        # Unknown owner (pid != live pgid) -> 409, still alive
        lead_json.write_text(json.dumps({
            "pid": sleeper.pid, "pgid": os.getpgid(0), "token": "b" * 32,
            "harness": "claude", "model": "m", "started_at": "2026-01-01T00:00:00Z",
            "pid_start": None,
        }))
        code, _ = web_actions.ACTIONS["/api/reap"](root, {"mission": "m1", "lead": True})
        assert code == 409
        assert sleeper.poll() is None

        # Owned lead IS stopped on abort, and mission becomes aborted
        info = spawn._process_info(sleeper.pid)
        lead_json.write_text(json.dumps({
            "pid": sleeper.pid, "pgid": sleeper.pid, "token": "b" * 32,
            "harness": "claude", "model": "m", "started_at": "2026-01-01T00:00:00Z",
            "pid_start": info[1],
        }))
        code, body = web_actions.ACTIONS["/api/reap"](root, {
            "mission": "m1", "abort": True, "reason": "stop now",
        })
        assert code == 200 and body == {"ok": True}
        sleeper.wait(timeout=5)
        assert sleeper.poll() is not None
    finally:
        if sleeper.poll() is None:
            sleeper.kill()
            sleeper.wait(timeout=5)

    view = web.snapshot(root, "m1", None)
    assert view["aborted"] is True
    assert all(t["lane"] != "review" for t in view["tasks"])
    for path, payload in (
        ("/api/approve", {"mission": "m1", "role": "worker", "launch": ctx["launch"], "head_sha": None, "claim_commands": {}}),
        ("/api/request-changes", {"mission": "m1", "role": "worker", "launch": ctx["launch"], "feedback": "no"}),
        ("/api/finish", {"mission": "m1"}),
    ):
        assert web_actions.ACTIONS[path](root, payload)[0] == 409


def test_finish_gate_failure_and_success_over_http(tmp_path, monkeypatch):
    ctx = _make_completed_mission(
        tmp_path, monkeypatch,
        branch=None,
        checklist=[{"id": "todo", "item": "Still open", "required": True}],
        g3_timeout=130.0,
    )
    root = ctx["root"]
    with web.Dashboard(root, "m1", 1) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        request = _client(server)
        try:
            # Unresolved checklist item blocks finish (422 with gates).
            code, body = request("/api/finish", {"mission": "m1"})
            assert code == 422 and "gates" in body and body["gates"]["G2"]["passed"] is False

            # Resolve it, then finish succeeds with 200.
            code, _ = request("/api/resolve", {"mission": "m1", "item_id": "todo", "why": "done"})
            assert code == 200

            code, body = request("/api/finish", {"mission": "m1"})
            assert code == 200, body
            assert body["ok"] is True and body["gates"]["G2"]["passed"] is True
            assert body["result"]["status"] == "FINISHED"

            # Finishing again returns 409.
            code, _ = request("/api/finish", {"mission": "m1"})
            assert code == 409
        finally:
            server.shutdown()
            thread.join()


def test_finish_passes_head_project_dir_and_timeout_when_g3_configured(tmp_path, monkeypatch):
    ctx = _make_completed_mission(
        tmp_path, monkeypatch,
        branch=None,
        g3_timeout=140.0,
        g3_cmd=["true"],
    )
    calls = []

    def fake_run_json(argv, timeout=60):
        calls.append((argv, timeout))
        return 0, {"ok": True, "status": "FINISHED", "gate_results": {"G3": {"passed": True}}}

    monkeypatch.setattr(web_actions, "_run_json", fake_run_json)
    code, body = web_actions.ACTIONS["/api/finish"](ctx["root"], {"mission": "m1"})
    assert code == 200 and body["ok"] is True
    assert len(calls) == 1
    argv, timeout = calls[0]
    assert timeout == 200.0
    assert f"--head={ctx['repo'].resolve()}" in argv
