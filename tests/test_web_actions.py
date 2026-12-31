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
from asw import cli, spawn, web, web_actions, web_lead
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
        ("zero-with-tokens", {"cost_usd": 0, "tokens_used": 500}, True),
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
    assert seen_timeouts == [660.0]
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
        if web_actions._cmd_label(argv) == "resolve":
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


# --- defect fix regression tests -------------------------------------------


def test_approve_replay_not_merged_tree_and_ignored_files(tmp_path, monkeypatch):
    ctx = _make_completed_mission(
        tmp_path, monkeypatch,
        file_name="app.txt",
        work_content="bad\n",
        claims=[{
            "claim_id": "c1", "summary": "passes check", "verdict": "VERIFIED",
            "evidence": {"command": "grep -q good app.txt", "mode": "REPLAY_VERIFIED", "exit_code": 0},
        }],
    )
    root, work_dir = ctx["root"], ctx["work_dir"]
    req = {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": ctx["head_sha"], "claim_commands": {"c1": "grep -q good app.txt"},
    }

    # Commit a detached passing commit while branch tip still points at failing code.
    (work_dir / "app.txt").write_text("good\n")
    _git(work_dir, "checkout", "-q", "--detach", "HEAD")
    _git(work_dir, "add", "app.txt")
    _git(work_dir, "commit", "-q", "-m", "detached good")
    code, body = web_actions.ACTIONS["/api/approve"](root, req)
    assert code == 409 and "head" in body["error"].lower()

    # Restore worktree to recorded branch tip, then point another branch at the same commit.
    _git(work_dir, "checkout", "-q", ctx["branch"])
    _git(work_dir, "checkout", "-q", "-b", "other-branch", ctx["head_sha"])
    code, body = web_actions.ACTIONS["/api/approve"](root, req)
    assert code == 409 and "branch" in body["error"].lower()
    _git(work_dir, "checkout", "-q", ctx["branch"])

    # Non-cache ignored file in worktree -> 409 listing it.
    (work_dir / ".gitignore").write_text("secret.out\n__pycache__/\n")
    _git(work_dir, "add", ".gitignore")
    _git(work_dir, "commit", "-q", "-m", "gitignore")
    new_head = _git(work_dir, "rev-parse", "HEAD")
    req["head_sha"] = new_head
    (work_dir / "secret.out").write_text("fake pass\n")
    code, body = web_actions.ACTIONS["/api/approve"](root, req)
    assert code == 409 and "secret.out" in body.get("ignored_files", [])
    (work_dir / "secret.out").unlink()

    # Cache ignored files are allowed.
    cache_dir = work_dir / "__pycache__"
    cache_dir.mkdir()
    (cache_dir / "mod.pyc").write_bytes(b"\x00")
    req["claim_commands"] = {"c1": "grep -q bad app.txt"}
    code, body = web_actions.ACTIONS["/api/approve"](root, req)
    assert code == 200, body

    # Failed git status fails closed (409).
    real_git_proc = web_actions._git_proc

    def fail_status(cwd, *args):
        if args[:1] == ("status",):
            return subprocess.CompletedProcess(["git"], 128, "", "fatal: status broke")
        return real_git_proc(cwd, *args)

    monkeypatch.setattr(web_actions, "_git_proc", fail_status)
    with pytest.raises(web_actions.ActionError) as exc_info:
        web_actions._check_worktree_for_replay(work_dir, f"refs/heads/{ctx['branch']}", new_head, "worker")
    assert exc_info.value.status == 409


def test_approve_target_branch_race_and_exact_head_sha(tmp_path, monkeypatch):
    ctx = _make_completed_mission(
        tmp_path, monkeypatch,
        claims=[{
            "claim_id": "c1", "summary": "changes app", "verdict": "VERIFIED",
            "evidence": {"command": "grep -q change app.txt", "mode": "REPLAY_VERIFIED", "exit_code": 0},
        }],
    )
    root, repo, main = ctx["root"], ctx["repo"], ctx["main"]
    _git(repo, "branch", "other", ctx["base"])

    # Mismatched target_branch in request -> 409 before anything runs.
    code, body = web_actions.ACTIONS["/api/approve"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": ctx["head_sha"], "target_branch": "other",
        "claim_commands": {"c1": "grep -q change app.txt"},
    })
    assert code == 409 and "target branch" in body["error"].lower()

    # Switching target branch during replay -> 409, nothing merged into either branch.
    real_run_json = web_actions._run_json

    def switch_during_replay(argv, timeout=60):
        res = real_run_json(argv, timeout=timeout)
        _git(repo, "switch", "-q", "other")
        return res

    monkeypatch.setattr(web_actions, "_run_json", switch_during_replay)
    code, body = web_actions.ACTIONS["/api/approve"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": ctx["head_sha"], "target_branch": main,
        "claim_commands": {"c1": "grep -q change app.txt"},
    })
    assert code == 409 and "target branch" in body["error"].lower()
    assert _git(repo, "rev-parse", f"refs/heads/{main}") == ctx["base"]
    assert _git(repo, "rev-parse", "refs/heads/other") == ctx["base"]

    # Switch back to main and verify exact head_sha is merged with explicit branch message.
    _git(repo, "switch", "-q", main)
    monkeypatch.setattr(web_actions, "_run_json", real_run_json)
    # Create a non-ff commit on main so a merge commit with -m message is produced.
    (repo / "main.txt").write_text("main\n")
    _git(repo, "add", "main.txt")
    _git(repo, "commit", "-q", "-m", "main commit")

    seen_merge_args: list[tuple[str, ...]] = []
    real_merge_git = web_actions._run_merge_git

    def capture_merge(project, *args, timeout=web_actions._MERGE_TIMEOUT):
        seen_merge_args.append(args)
        return real_merge_git(project, *args, timeout=timeout)

    monkeypatch.setattr(web_actions, "_run_merge_git", capture_merge)
    code, body = web_actions.ACTIONS["/api/approve"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": ctx["head_sha"], "target_branch": main,
        "claim_commands": {},  # already verified during the earlier replay
    })
    assert code == 200, body
    assert len(seen_merge_args) == 1
    args = seen_merge_args[0]
    assert ctx["head_sha"] in args and f"refs/heads/{ctx['branch']}" not in args
    assert "--commit" in args and "--no-squash" in args and "-m" in args
    assert ctx["branch"] in _git(repo, "log", "-1", "--format=%s")


def test_approve_does_not_abort_foreign_merge_and_uses_repo_lock(tmp_path, monkeypatch):
    ctx = _make_completed_mission(tmp_path, monkeypatch, file_name="app.txt", work_content="worker\n")
    repo, root = ctx["repo"], ctx["root"]
    # Make a separate branch with a conflicting edit for the foreign user merge.
    _git(repo, "checkout", "-q", "-b", "foreign", ctx["base"])
    (repo / "app.txt").write_text("foreign\n")
    _git(repo, "add", "app.txt")
    _git(repo, "commit", "-q", "-m", "foreign change")
    foreign_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", ctx["main"])
    (repo / "app.txt").write_text("main\n")
    _git(repo, "add", "app.txt")
    _git(repo, "commit", "-q", "-m", "main change")

    # Holding the repo lock blocks approve with 409.
    lock_path = web_actions._repo_merge_lock(repo)
    with web_actions.exclusive(lock_path, "busy", wait=False):
        code, body = web_actions.ACTIONS["/api/approve"](root, {
            "mission": "m1", "role": "worker", "launch": ctx["launch"],
            "head_sha": ctx["head_sha"], "claim_commands": {},
        })
        assert code == 409 and "another merge" in body["error"].lower()

    # Start a conflicting foreign user merge just before approve's merge call.
    real_run_merge_git = web_actions._run_merge_git
    injected = {"done": False}

    def inject_foreign_merge(project, *args, timeout=web_actions._MERGE_TIMEOUT):
        if args and args[0] == "merge" and not injected["done"]:
            injected["done"] = True
            web_actions._git_proc(repo, "merge", "--no-edit", foreign_sha)
        return real_run_merge_git(project, *args, timeout=timeout)

    monkeypatch.setattr(web_actions, "_run_merge_git", inject_foreign_merge)
    code, body = web_actions.ACTIONS["/api/approve"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": ctx["head_sha"], "claim_commands": {},
    })
    assert code == 409 and "different merge" in body["error"].lower()
    assert _git(repo, "rev-parse", "MERGE_HEAD") == foreign_sha


def test_request_changes_spawn_failure_leaves_worker_in_review(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    _worker_stub(bin_dir, "claude")
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + "/usr/bin:/bin")
    ctx = _make_completed_mission(
        tmp_path, monkeypatch,
        branch="m1/worker",
        checklist=[{"id": "worker", "item": "Build app", "required": True}],
    )
    root, store = ctx["root"], ctx["store"]
    # Tighten max_spawns to 1 so spawning worker-r2 fails.
    store.append("m1", EventType.MISSION_PLAN, {"budget": {"max_spawns": 1}})
    code, body = web_actions.ACTIONS["/api/request-changes"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"], "feedback": "Try again",
    })
    assert code == 400
    assert not any(
        ev.event_type is EventType.DECISION and ev.payload.get("result") == "changes_requested"
        for ev in store.events("m1")
    )
    view = web.snapshot(root, "m1", None)
    task = next(t for t in view["tasks"] if t["role"] == "worker")
    assert task["lane"] == "review"

    # Worker is still approvable after the failed request-changes.
    code, body = web_actions.ACTIONS["/api/approve"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": ctx["head_sha"], "claim_commands": {},
    })
    assert code == 200, body


def test_approve_revision_supersedes_original_and_unblocks_finish(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    _make_stub(bin_dir, "claude", (
        "for arg do last=$arg; done\n"
        "name=${last##*/}\n"
        "printf '{\"role\":\"%s\",\"status\":\"PASS\",\"summary\":\"ok\","
        "\"claims\":[{\"claim_id\":\"r2c1\",\"summary\":\"fixed\",\"verdict\":\"VERIFIED\","
        "\"evidence\":{\"command\":\"grep -q change app.txt\",\"mode\":\"REPLAY_VERIFIED\",\"exit_code\":0}}],"
        "\"artifacts\":[],\"blocked_reason\":null,\"cost_usd\":0.5,\"tokens_used\":20}\\n' \"${name%.md}\"\n"
    ))
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + "/usr/bin:/bin")
    ctx = _make_completed_mission(
        tmp_path, monkeypatch,
        branch="m1/worker",
        claims=[
            {"claim_id": "c_nocmd", "summary": "no cmd", "verdict": "VERIFIED", "evidence": None},
            {"claim_id": "c_inc", "summary": "unclear", "verdict": "INCONCLUSIVE", "evidence": None},
        ],
        checklist=[{"id": "worker", "item": "Build app", "required": True}],
    )
    root = ctx["root"]
    # Directly approving a worker with commandless VERIFIED claim skips it and finish still blocks on G4.
    code, body = web_actions.ACTIONS["/api/request-changes"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"], "feedback": "Fix claims",
    })
    assert code == 201 and body["role"] == "worker-r2"

    for _ in range(50):
        view = web.snapshot(root, "m1", None)
        tasks = {t["id"]: t for t in view["tasks"]}
        if tasks["worker-r2"]["state"] == "done":
            break
        time.sleep(0.15)
    r2 = tasks["worker-r2"]
    code, body = web_actions.ACTIONS["/api/approve"](root, {
        "mission": "m1", "role": "worker-r2", "launch": r2["launch"],
        "head_sha": r2["branch_status"]["head_sha"],
        "claim_commands": {"r2c1": "grep -q change app.txt"},
    })
    assert code == 200, body
    assert any(e.event_type is EventType.CLAIM_SUPERSEDED and e.role == "worker"
               for e in ctx["store"].events("m1"))

    # Finish now passes both G2 and G4.
    code, fin = web_actions.ACTIONS["/api/finish"](root, {"mission": "m1"})
    assert code == 200, fin
    assert fin["gates"]["G2"]["passed"] is True and fin["gates"]["G4"]["passed"] is True


def test_request_changes_preserves_full_task_and_earlier_feedback(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    _worker_stub(bin_dir, "claude")
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + "/usr/bin:/bin")
    ctx = _make_completed_mission(tmp_path, monkeypatch, branch=None, checklist=[])
    root, store = ctx["root"], ctx["store"]

    # Without details.task and without a matching checklist item -> 409 refusing to lose the task.
    code, body = web_actions.ACTIONS["/api/request-changes"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"], "feedback": "missing task",
    })
    assert code == 409 and "original task" in body["error"].lower()

    # Spawn a worker normally (stores details.task) with NO matching checklist item, then request changes twice.
    cli._git(ctx["repo"], "branch", "-f", "m1/lead-w", ctx["base"])
    web_actions._run(web_actions._command(
        root, "m1", "spawn", "--role-profile=scout", "--provider=anthropic", "--dispatch=headless",
        "--", "lead-w", "Original task text 12345",
    ))
    store.append("m1", EventType.WORKER_COMPLETE, {"result": {
        "role": "lead-w", "status": "PASS", "summary": "v1",
        "claims": [], "artifacts": [], "blocked_reason": None,
        "cost_usd": 0.1, "tokens_used": 10,
    }}, "lead-w")
    snap = web.snapshot(root, "m1", None)
    lw = next(t for t in snap["tasks"] if t["role"] == "lead-w")
    assert web_actions.ACTIONS["/api/request-changes"](root, {
        "mission": "m1", "role": "lead-w", "launch": lw["launch"], "feedback": "First feedback 67890",
    })[0] == 201

    for _ in range(50):
        snap = web.snapshot(root, "m1", None)
        r2 = next((t for t in snap["tasks"] if t["role"] == "lead-w-r2"), None)
        if r2 and r2["state"] == "done":
            break
        time.sleep(0.15)
    assert r2 and r2["state"] == "done"

    code, body = web_actions.ACTIONS["/api/request-changes"](root, {
        "mission": "m1", "role": "lead-w-r2", "launch": r2["launch"], "feedback": "Second feedback ABCDE",
    })
    assert code == 201 and body["role"] == "lead-w-r3"
    brief = (root / "m1" / "briefs" / "lead-w-r3.md").read_text()
    assert "Original task text 12345" in brief
    assert "First feedback 67890" in brief
    assert "Second feedback ABCDE" in brief


def test_verify_sigterm_kills_replay_orphans_and_scales_timeouts(tmp_path, monkeypatch):
    claims = [
        {"claim_id": f"c{i}", "summary": f"claim {i}", "verdict": "VERIFIED",
         "evidence": {"command": "true", "mode": "REPLAY_VERIFIED", "exit_code": 0}}
        for i in range(5)
    ]
    ctx = _make_completed_mission(tmp_path, monkeypatch, claims=claims, g3_timeout=120.0)
    root = ctx["root"]

    # Check each claim side gets max(120, g3_timeout) and outer timeout covers all batches.
    captured_argv = []

    def fake_run_json(argv, timeout=60):
        captured_argv.append((argv, timeout))
        return 0, {"ok": True, "results": []}

    monkeypatch.setattr(web_actions, "_run_json", fake_run_json)
    code, body = web_actions.ACTIONS["/api/approve"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": ctx["head_sha"],
        "claim_commands": {f"c{i}": "true" for i in range(5)},
    })
    assert code == 200, body
    argv, outer_timeout = captured_argv[0]
    inner_timeout = float(argv[argv.index("--timeout") + 1])
    assert inner_timeout == 120.0
    assert outer_timeout == 1020.0
    assert 2 * 4 * inner_timeout < outer_timeout

    # Real SIGTERM test: replay fails fast on base and spawns a tagged sleeper on head.
    pid_file = tmp_path / "sleeper.pid"
    cmd = (
        f"if grep -q change app.txt; then "
        f"echo $$ > {pid_file}; exec sleep 600; "
        f"else exit 1; fi"
    )
    sub2 = tmp_path / "sub2"
    sub2.mkdir()
    ctx2 = _make_completed_mission(
        sub2, monkeypatch,
        claims=[{"claim_id": "slow", "summary": "slow head", "verdict": "VERIFIED",
                 "evidence": {"command": cmd, "mode": "REPLAY_VERIFIED", "exit_code": 0}}],
    )
    proc = subprocess.Popen(
        web_actions._command(ctx2["root"], "m1", "verify", "--timeout", "120", "worker", "slow", cmd),
        cwd=ctx2["repo"], start_new_session=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        for _ in range(50):
            if pid_file.exists() and pid_file.read_text().strip():
                break
            time.sleep(0.1)
        assert pid_file.exists(), "head replay command did not start"
        sleeper_pid = int(pid_file.read_text().strip())
        spawn.kill_process_group(proc.pid)
        proc.wait(timeout=5)
        time.sleep(0.2)
        with pytest.raises(ProcessLookupError):
            os.kill(sleeper_pid, 0)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        if pid_file.exists() and pid_file.read_text().strip():
            try:
                os.kill(int(pid_file.read_text().strip()), 9)
            except ProcessLookupError:
                pass


def test_approve_merge_options_no_commit_and_timeout_cleanup(tmp_path, monkeypatch):
    ctx = _make_completed_mission(tmp_path, monkeypatch, file_name="worker_file.txt", work_content="added\n")
    repo, root, main = ctx["repo"], ctx["root"], ctx["main"]
    # Add non-ff commit on main and configure mergeOptions --no-commit.
    (repo / "main_file.txt").write_text("main\n")
    _git(repo, "add", "main_file.txt")
    _git(repo, "commit", "-q", "-m", "main diverge")
    main_head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "config", f"branch.{main}.mergeOptions", "--no-commit")

    # Slow pre-merge-commit hook + short timeout -> 409, clean MERGE_HEAD/index.lock/worker_file.txt,
    # unrelated dirty file preserved.
    hooks = repo / ".git" / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    hook = hooks / "pre-merge-commit"
    hook.write_text("#!/bin/sh\nsleep 30\n")
    hook.chmod(0o755)
    (repo / "app.txt").write_text("unrelated user edit\n")
    monkeypatch.setattr(web_actions, "_MERGE_TIMEOUT", 0.5)
    code, body = web_actions.ACTIONS["/api/approve"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": ctx["head_sha"], "claim_commands": {},
    })
    assert code == 409 and "timed out" in body["error"].lower()
    assert not (repo / ".git" / "MERGE_HEAD").exists()
    assert not (repo / ".git" / "index.lock").exists()
    assert not (repo / "worker_file.txt").exists()
    assert _git(repo, "rev-parse", "HEAD") == main_head
    assert (repo / "app.txt").read_text() == "unrelated user edit\n"
    _git(repo, "checkout", "-q", "--", "app.txt")
    hook.unlink()

    # Fake merge returning exit 0 without moving HEAD -> 409, nothing approved or resolved.
    monkeypatch.setattr(web_actions, "_MERGE_TIMEOUT", 60.0)
    monkeypatch.setattr(web_actions, "_run_merge_git",
                        lambda *a, **kw: (subprocess.CompletedProcess(["git"], 0, "", ""), False))
    code, body = web_actions.ACTIONS["/api/approve"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": ctx["head_sha"], "claim_commands": {},
    })
    assert code == 409 and "did not create a commit" in body["error"].lower()
    assert not any(ev.event_type is EventType.DECISION for ev in ctx["store"].events("m1"))

    # With mergeOptions --no-commit still set, real merge passes --commit --no-squash and commits!
    monkeypatch.undo()
    code, body = web_actions.ACTIONS["/api/approve"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": ctx["head_sha"], "claim_commands": {},
    })
    assert code == 200, body
    assert body["merged_sha"] and body["merged_sha"] != main_head
    assert cli._git(repo, "merge-base", "--is-ancestor", ctx["head_sha"], "HEAD", check=False).returncode == 0


def test_approve_retry_after_revision_resolve_failure_and_keeps_merge_evidence(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    _worker_stub(bin_dir, "claude")
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + "/usr/bin:/bin")
    ctx = _make_completed_mission(
        tmp_path, monkeypatch,
        branch="m1/worker",
        checklist=[{"id": "worker", "item": "Original item", "required": True}],
    )
    root, store = ctx["root"], ctx["store"]
    code, body = web_actions.ACTIONS["/api/request-changes"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"], "feedback": "Add claim",
    })
    assert code == 201
    # Complete worker-r2 manually with one claim so we can fail after replay+merge before resolve.
    store.append("m1", EventType.WORKER_COMPLETE, {"result": {
        "role": "worker-r2", "status": "PASS", "summary": "r2",
        "claims": [{"claim_id": "rc1", "summary": "verified", "verdict": "VERIFIED",
                    "evidence": {"command": "grep -q change app.txt", "mode": "REPLAY_VERIFIED", "exit_code": 0}}],
        "artifacts": ["app.txt"], "blocked_reason": None, "cost_usd": 0.1, "tokens_used": 10,
    }}, "worker-r2")
    r2_task = next(t for t in web.snapshot(root, "m1", None)["tasks"] if t["role"] == "worker-r2")

    real_run = web_actions._run
    calls = {"resolve": 0}

    def fail_resolve(argv, timeout=60):
        if web_actions._cmd_label(argv) == "resolve":
            calls["resolve"] += 1
            if calls["resolve"] == 1:
                raise ValueError("boom resolve")
        return real_run(argv, timeout=timeout)

    monkeypatch.setattr(web_actions, "_run", fail_resolve)
    code, body = web_actions.ACTIONS["/api/approve"](root, {
        "mission": "m1", "role": "worker-r2", "launch": r2_task["launch"],
        "head_sha": r2_task["branch_status"]["head_sha"],
        "claim_commands": {"rc1": "grep -q change app.txt"},
    })
    assert code == 400 and "boom resolve" in body["error"]
    merged_head = _git(ctx["repo"], "rev-parse", "HEAD")

    # Retry succeeds, resolves original item, and records decision mentioning merge commit + replayed claim.
    monkeypatch.setattr(web_actions, "_run", real_run)
    code, body = web_actions.ACTIONS["/api/approve"](root, {
        "mission": "m1", "role": "worker-r2", "launch": r2_task["launch"],
        "head_sha": r2_task["branch_status"]["head_sha"],
        "claim_commands": {},
    })
    assert code == 200, body
    assert body["merged_sha"] is None
    assert "worker" in body["resolved"]
    approved_ev = next(
        ev for ev in reversed(store.events("m1"))
        if ev.event_type is EventType.DECISION and ev.role == "worker-r2" and ev.payload.get("result") == "approved"
    )
    assert merged_head in approved_ev.payload["evidence"]
    assert "rc1" in approved_ev.payload["evidence"]


def test_request_changes_keeps_profile_effort_and_rejects_dirty_worktree(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    _worker_stub(bin_dir, "pi")
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + "/usr/bin:/bin")
    ctx = _make_completed_mission(tmp_path, monkeypatch, branch=None)
    root, repo, store = ctx["root"], ctx["repo"], ctx["store"]

    # Spawn a pi worker with role_profile="worker" (high effort in bundled config).
    web_actions._run(web_actions._command(
        root, "m1", "spawn", "--role-profile=worker", "--provider=pi", "--write", "--dispatch=headless",
        "--", "pi-impl", "Implement feature",
    ))
    store.append("m1", EventType.WORKER_COMPLETE, {"result": {
        "role": "pi-impl", "status": "PASS", "summary": "done",
        "claims": [], "artifacts": [], "blocked_reason": None, "cost_usd": 0.1, "tokens_used": 10,
    }}, "pi-impl")
    pw = next(t for t in web.snapshot(root, "m1", None)["tasks"] if t["role"] == "pi-impl")
    orig_spawn = next(
        ev for ev in reversed(store.events("m1"))
        if ev.event_type is EventType.WORKER_SPAWNING and ev.role == "pi-impl"
    )
    wt = Path(orig_spawn.payload["work_dir"])

    # Uncommitted file in worker worktree -> 409.
    (wt / "uncommitted.txt").write_text("wip\n")
    code, body = web_actions.ACTIONS["/api/request-changes"](root, {
        "mission": "m1", "role": "pi-impl", "launch": pw["launch"], "feedback": "polish",
    })
    assert code == 409 and "uncommitted" in body["error"].lower()
    (wt / "uncommitted.txt").unlink()

    code, body = web_actions.ACTIONS["/api/request-changes"](root, {
        "mission": "m1", "role": "pi-impl", "launch": pw["launch"], "feedback": "polish",
    })
    assert code == 201 and body["role"] == "pi-impl-r2"
    r2_spawn = next(
        ev for ev in reversed(store.events("m1"))
        if ev.event_type is EventType.WORKER_SPAWNING and ev.role == "pi-impl-r2"
    )
    orig_spawn = next(
        ev for ev in reversed(store.events("m1"))
        if ev.event_type is EventType.WORKER_SPAWNING and ev.role == "pi-impl"
    )
    assert r2_spawn.payload["role_profile"] == "worker"
    assert r2_spawn.payload["effort"] == orig_spawn.payload["effort"]


def test_start_timeout_rollback_and_aborted_decision(tmp_path, monkeypatch):
    assert web_actions._START_SPAWN_TIMEOUT > 120
    bin_dir = tmp_path / "bin"
    _worker_stub(bin_dir, "claude")
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + "/usr/bin:/bin")
    repo, _, _ = _init_repo(tmp_path / "repo")
    root = repo / ".agent-swarm"
    real_run = web_actions._run

    def fail_spawn(argv, timeout=60):
        if web_actions._cmd_label(argv) == "spawn":
            raise ValueError("spawn failed")
        return real_run(argv, timeout=timeout)

    monkeypatch.setattr(web_actions, "_run", fail_spawn)
    with pytest.raises(web_actions.ActionError) as exc_info:
        web_actions.launch(root, {
            "objective": "fail wave", "done": "done",
            "workers": [{"role": "w1", "task": "t", "profile": "scout", "provider": "anthropic", "write": False}],
        })
    assert exc_info.value.status == 400
    missions = [e.mission_id for e in LedgerStore(root).events()]
    assert missions
    assert web.snapshot(root, missions[0], None)["aborted"] is True

    # Leftover base worktree with no mission recorded in ledger is removed by abort_launch.
    wt_root = cli._worktree_root(web_actions._config_for(root))
    assert wt_root is not None
    orphan_base = wt_root / "orphan-mission" / "base"
    _git(repo, "worktree", "add", "-f", "--detach", str(orphan_base), "HEAD")
    assert orphan_base.exists()
    web_actions.abort_launch(root, "orphan-mission", "start timed out")
    assert not orphan_base.exists()


def test_approve_does_not_resolve_other_roles_checklist_item(tmp_path, monkeypatch):
    ctx = _make_completed_mission(
        tmp_path, monkeypatch,
        role="worker-b",
        branch=None,
        claims=[{"claim_id": "c1", "summary": "unclear", "verdict": "INCONCLUSIVE", "evidence": None}],
        checklist=[{"id": "item-a", "role": "worker-a", "claim_id": "c1", "item": "Worker A item", "required": True}],
    )
    code, body = web_actions.ACTIONS["/api/approve"](ctx["root"], {
        "mission": "m1", "role": "worker-b", "launch": ctx["launch"],
        "head_sha": None, "claim_commands": {},
    })
    assert code == 200, body
    assert body["resolved"] == []
    item_a = next(c for c in web.snapshot(ctx["root"], "m1", None)["checks"] if c["id"] == "item-a")
    assert item_a["resolved"] is False


def test_deleted_merged_branch_approve_and_request_changes(tmp_path, monkeypatch):
    ctx = _make_completed_mission(
        tmp_path, monkeypatch,
        claims=[{
            "claim_id": "c1", "summary": "merged", "verdict": "VERIFIED",
            "evidence": {"command": "true", "mode": "REPLAY_VERIFIED", "exit_code": 0, "head_sha": None},
        }],
    )
    root, repo, store = ctx["root"], ctx["repo"], ctx["store"]
    # Record a CLAIM_VERIFIED carrying the real head_sha, then merge and delete the branch manually.
    store.append("m1", EventType.CLAIM_VERIFIED, {
        "claim_id": "c1", "verdict": "VERIFIED",
        "evidence": {"command": "true", "mode": "REPLAY_VERIFIED", "exit_code": 0, "head_sha": ctx["head_sha"]},
    }, "worker")
    _git(repo, "merge", "--no-edit", f"refs/heads/{ctx['branch']}")
    _git(repo, "worktree", "remove", "--force", str(ctx["work_dir"]))
    _git(repo, "branch", "-D", ctx["branch"])

    # request-changes on deleted branch gives clear 409 mentioning `asw decide`.
    code, body = web_actions.ACTIONS["/api/request-changes"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"], "feedback": "more",
    })
    assert code == 409 and "asw decide" in body["error"]

    # approve with head_sha=None finds last recorded head_sha, confirms ancestry, and approves!
    code, body = web_actions.ACTIONS["/api/approve"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": None, "claim_commands": {},
    })
    assert code == 200, body

    # Unmerged deleted branch with no recorded ancestor returns 409 mentioning `asw decide`.
    unmerged_dir = tmp_path / "unmerged"
    unmerged_dir.mkdir()
    ctx2 = _make_completed_mission(unmerged_dir, monkeypatch, claims=[])
    _git(ctx2["repo"], "worktree", "remove", "--force", str(ctx2["work_dir"]))
    _git(ctx2["repo"], "branch", "-D", ctx2["branch"])
    code, body = web_actions.ACTIONS["/api/approve"](ctx2["root"], {
        "mission": "m1", "role": "worker", "launch": ctx2["launch"],
        "head_sha": None, "claim_commands": {},
    })
    assert code == 409 and "asw decide" in body["error"]


def test_wave_spawn_error_after_active_still_starts_collector(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo, _, _ = _init_repo(tmp_path / "repo")
    root = repo / ".agent-swarm"
    bin_dir = tmp_path / "bin"
    _worker_stub(bin_dir, "claude")
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + "/usr/bin:/bin")

    real_run = web_actions._run
    collected = []
    monkeypatch.setattr(web_actions, "_start_collector", lambda r, m, role: collected.append((m, role)))

    def fail_after_spawning(argv, timeout=60):
        if web_actions._cmd_label(argv) == "spawn":
            mid = argv[argv.index("--mission-id") + 1]
            LedgerStore(root).append(mid, EventType.WORKER_SPAWNING, {"spawn_token": "a" * 32}, "first")
            raise ValueError("asw spawn timed out after 240s; the process group was stopped.")
        return real_run(argv, timeout=timeout)

    monkeypatch.setattr(web_actions, "_run", fail_after_spawning)
    result = web_actions.launch(root, {
        "objective": "timeout active",
        "done": "done",
        "workers": [{"role": "first", "task": "do work", "profile": "scout", "provider": "anthropic", "write": False}],
    })
    mission = result["mission"]
    assert collected == [(mission, "first")]
    assert any("timed out" in err for err in result["errors"])
    events = LedgerStore(root).events(mission)
    assert cli.mission_state(events).workers["first"]["state"] == "SPAWNING"
    assert not web_actions._is_aborted(events)[0]


def test_kill_active_replays_does_not_deadlock_when_sigterm_hits_active_lock():
    script = (
        "import os, signal\n"
        "from asw import verify\n"
        "verify.reset_replay_cancel()\n"
        "def handler(signum, _frame):\n"
        "    verify.kill_active_replays()\n"
        "    raise SystemExit(0)\n"
        "signal.signal(signal.SIGTERM, handler)\n"
        "with verify._ACTIVE_LOCK:\n"
        "    os.kill(os.getpid(), signal.SIGTERM)\n"
    )
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    done = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=5)
    assert done.returncode == 0, done.stderr


def test_restore_merge_files_uses_reset_merge_and_preserves_user_edits(tmp_path, monkeypatch):
    # Case 1: clean staged merge changes (modified + added) are safely rolled back.
    clean_dir = tmp_path / "clean"
    clean_dir.mkdir()
    ctx = _make_completed_mission(clean_dir, monkeypatch, claims=[])
    repo = ctx["repo"]
    work_dir = ctx["work_dir"]
    (work_dir / "added.txt").write_text("from worker\n")
    _git(work_dir, "add", "added.txt")
    _git(work_dir, "commit", "-q", "-m", "add file")
    worker_sha = _git(work_dir, "rev-parse", "HEAD")

    _git(repo, "read-tree", "-m", "-u", "HEAD", worker_sha)
    assert (repo / "added.txt").exists() and (repo / "app.txt").read_text() == "base\nchange\n"
    ok, refused = web_actions._restore_merge_files(repo)
    assert ok is True and refused == []
    assert (repo / "app.txt").read_text() == "base\n"
    assert not (repo / "added.txt").exists()

    # Case 2: user edit in a merge file makes git reset --merge refuse and leave everything in place.
    dirty_dir = tmp_path / "dirty"
    dirty_dir.mkdir()
    ctx2 = _make_completed_mission(dirty_dir, monkeypatch, claims=[])
    repo2 = ctx2["repo"]
    root2 = ctx2["root"]

    def fake_timeout_with_user_edit(project, *args, timeout=web_actions._MERGE_TIMEOUT):
        _git(project, "read-tree", "-m", "-u", "HEAD", ctx2["head_sha"])
        (project / "app.txt").write_text("USER SAVED EDIT\n")
        return None, True

    monkeypatch.setattr(web_actions, "_run_merge_git", fake_timeout_with_user_edit)
    code, body = web_actions.ACTIONS["/api/approve"](root2, {
        "mission": "m1", "role": "worker", "launch": ctx2["launch"],
        "head_sha": ctx2["head_sha"], "claim_commands": {},
    })
    assert code == 409
    assert "app.txt" in body["error"]
    assert "could not be rolled back" in body["error"].lower()
    assert "was rolled back" not in body["error"].lower()
    assert "app.txt" in body["conflicts"]
    assert (repo2 / "app.txt").read_text() == "USER SAVED EDIT\n"


def test_approve_timeout_scales_with_g3_timeout_and_claim_count(tmp_path, monkeypatch):
    claims = [
        {"claim_id": f"c{i}", "summary": f"claim {i}", "verdict": "VERIFIED",
         "evidence": {"command": "true", "mode": "REPLAY_VERIFIED", "exit_code": 0}}
        for i in range(5)
    ]
    ctx = _make_completed_mission(tmp_path, monkeypatch, claims=claims, g3_timeout=300.0)
    captured = []
    monkeypatch.setattr(web_actions, "_run_json", lambda argv, timeout=60: (captured.append((argv, timeout)), (0, {"ok": True, "results": []}))[1])
    code, body = web_actions.ACTIONS["/api/approve"](ctx["root"], {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": ctx["head_sha"],
        "claim_commands": {f"c{i}": "true" for i in range(5)},
    })
    assert code == 200, body
    argv, outer = captured[0]
    inner = float(argv[argv.index("--timeout") + 1])
    assert inner == 300.0
    assert outer == 2460.0


def test_failed_or_reaped_revision_returns_original_to_review(tmp_path, monkeypatch):
    ctx = _make_completed_mission(
        tmp_path, monkeypatch,
        branch=None,
        claims=[{"claim_id": "c1", "summary": "no cmd", "verdict": "VERIFIED", "evidence": None}],
    )
    root, store = ctx["root"], ctx["store"]
    # Request changes pointing to a revision that then FAILS.
    store.append("m1", EventType.DECISION, {
        "what": "changes requested", "why": "fix it", "evidence": "worker-r2", "result": "changes_requested",
    }, "worker")
    store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "b" * 32}, "worker-r2")
    store.append("m1", EventType.WORKER_FAIL, {"reason": "wall_timeout"}, "worker-r2")
    tasks = {t["id"]: t for t in web.snapshot(root, "m1", None)["tasks"]}
    assert tasks["worker"]["lane"] == "review" and tasks["worker"]["approved"] is False

    # Same when the revision is REAPED.
    store.append("m1", EventType.DECISION, {
        "what": "changes requested", "why": "try again", "evidence": "worker-r3", "result": "changes_requested",
    }, "worker")
    store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "c" * 32}, "worker-r3")
    store.append("m1", EventType.WORKER_REAP, {"reason": "stuck"}, "worker-r3")
    tasks = {t["id"]: t for t in web.snapshot(root, "m1", None)["tasks"]}
    assert tasks["worker"]["lane"] == "review"

    # Approving the original is allowed again AND supplying a command for its commandless VERIFIED claim replays it.
    (ctx["work_dir"] / "app.txt").write_text("base\nchange\n")
    _git(ctx["repo"], "add", "app.txt")
    _git(ctx["repo"], "commit", "-q", "-m", "change")
    code, body = web_actions.ACTIONS["/api/approve"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": None, "claim_commands": {"c1": "grep -q change app.txt"},
    })
    assert code == 200, body
    assert body["verified"] == ["c1"] and body["skipped_claims"] == []


def test_approve_rejects_uncommitted_changes_even_when_branch_merged_and_null_target_branch(tmp_path, monkeypatch):
    ctx = _make_completed_mission(
        tmp_path, monkeypatch,
        branch="m1/worker",
        claims=[{"claim_id": "c1", "summary": "edit", "verdict": "VERIFIED", "evidence": None}],
        checklist=[{"id": "worker", "item": "Do work", "required": True}],
    )
    root, repo, work_dir = ctx["root"], ctx["repo"], ctx["work_dir"]
    # Reset worker branch back to base_sha so it has 0 commits ahead (merged=True).
    base_sha = _git(repo, "rev-parse", "HEAD")
    _git(work_dir, "reset", "--hard", base_sha)
    merged_sha = base_sha
    (work_dir / "app.txt").write_text("uncommitted worker edit\n")
    # Resolve checklist and verify claim on dirty worktree: must NOT settle because dirty!
    ctx["store"].append("m1", EventType.CLAIM_VERIFIED, {
        "claim_id": "c1", "verdict": "VERIFIED",
        "evidence": {"command": "grep -q uncommitted app.txt", "mode": "REPLAY_VERIFIED", "exit_code": 0},
    }, "worker")
    ctx["store"].append("m1", EventType.CHECKLIST_RESOLVED, {"item_id": "worker", "why": "ok"}, "worker")
    task = next(t for t in web.snapshot(root, "m1", None)["tasks"] if t["id"] == "worker")
    assert task["branch_status"]["merged"] is True and task["branch_status"]["dirty"] is True
    assert task["lane"] == "review" and task["approved"] is False

    # Approve must reject dirty worktree even though merged=True.
    code, body = web_actions.ACTIONS["/api/approve"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": merged_sha, "claim_commands": {},
    })
    assert code == 409 and "uncommitted" in body["error"].lower()

    # Present-and-null target_branch returns 409 when a merge is needed and a branch is checked out now.
    _git(work_dir, "checkout", "--", "app.txt")
    (work_dir / "app.txt").write_text("new commit\n")
    _git(work_dir, "add", "app.txt")
    _git(work_dir, "commit", "-q", "-m", "commit")
    new_sha = _git(work_dir, "rev-parse", "HEAD")
    code, body = web_actions.ACTIONS["/api/approve"](root, {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": new_sha, "target_branch": None, "claim_commands": {},
    })
    assert code == 409 and "target branch" in body["error"].lower()


def test_approve_ignored_dirs_accept_ignored_and_post_replay_ignored_allowed(tmp_path, monkeypatch):
    ctx = _make_completed_mission(
        tmp_path, monkeypatch,
        file_name="app.txt",
        work_content="change\n",
        claims=[{
            "claim_id": "c1", "summary": "builds", "verdict": "VERIFIED",
            "evidence": {"command": "mkdir -p build && touch build/out.o && grep -q change app.txt",
                         "mode": "REPLAY_VERIFIED", "exit_code": 0},
        }],
    )
    root, work_dir = ctx["root"], ctx["work_dir"]
    exclude = Path(_git(work_dir, "rev-parse", "--git-path", "info/exclude"))
    if not exclude.is_absolute():
        exclude = work_dir / exclude
    exclude.parent.mkdir(parents=True, exist_ok=True)
    exclude.write_text("dist/\nbuild/\n")
    head_sha = _git(work_dir, "rev-parse", "HEAD")
    (work_dir / "dist").mkdir()
    (work_dir / "dist" / "bundle.js").write_text("js\n")
    (work_dir / "dist" / "map.js").write_text("map\n")

    req = {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": head_sha,
        "claim_commands": {"c1": "mkdir -p build && touch build/out.o && grep -q change app.txt"},
    }
    # Whole ignored directory listed as one path ending in '/'.
    code, body = web_actions.ACTIONS["/api/approve"](root, req)
    assert code == 409
    assert body["ignored_files"] == ["dist/"]

    # Confirming dist/ passes pre-replay; replay creates build/out.o which must NOT block merge.
    code, body = web_actions.ACTIONS["/api/approve"](root, {**req, "accept_ignored": ["dist/"]})
    assert code == 200, body
    assert (work_dir / "build" / "out.o").exists()


def test_restore_merge_files_refuses_unrelated_staged_and_checks_after_reset(tmp_path, monkeypatch):
    # Trigger 1: unrelated staged file is never reset.
    d1 = tmp_path / "staged"
    d1.mkdir()
    ctx1 = _make_completed_mission(d1, monkeypatch, claims=[])
    repo1 = ctx1["repo"]
    (repo1 / "unrelated.txt").write_text("keep staged\n")
    _git(repo1, "add", "unrelated.txt")
    ok, refused = web_actions._restore_merge_files(repo1, {"app.txt"})
    assert ok is False and refused == ["unrelated.txt"]
    assert "unrelated.txt" in _git(repo1, "diff", "--name-only", "--cached")

    # Trigger 2: half-written merge file while index == HEAD is NOT reported as rolled back.
    d2 = tmp_path / "half"
    d2.mkdir()
    ctx2 = _make_completed_mission(d2, monkeypatch, claims=[])
    repo2 = ctx2["repo"]

    def fake_half_written(project, *args, timeout=web_actions._MERGE_TIMEOUT):
        (project / "app.txt").write_text("half-written worker content\n")
        return None, True

    monkeypatch.setattr(web_actions, "_run_merge_git", fake_half_written)
    code, body = web_actions.ACTIONS["/api/approve"](ctx2["root"], {
        "mission": "m1", "role": "worker", "launch": ctx2["launch"],
        "head_sha": ctx2["head_sha"], "claim_commands": {},
    })
    assert code == 409
    assert "was rolled back" not in body["error"].lower()
    assert "app.txt" in body["conflicts"]


def test_start_and_finish_allowed_prefixes_blockers_and_outside_paths(tmp_path, monkeypatch):
    repo, base_sha, _ = _init_repo(tmp_path / "repo")
    (repo / ".gitignore").write_text(".agent-swarm/\n")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-q", "-m", "ignore swarm")
    base_sha = _git(repo, "rev-parse", "HEAD")
    root = repo / ".agent-swarm"
    bin_dir = tmp_path / "bin"
    _worker_stub(bin_dir, "claude")
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + "/usr/bin:/bin")
    monkeypatch.setenv("HOME", str(tmp_path))

    # start_args includes --allowed-prefix for both wave and lead.
    args = web_lead.start_args("done", "implement", [], "true", [], [], "obj", allowed_prefixes=["src/", "tests/"])
    assert "--allowed-prefix=src/" in args and "--allowed-prefix=tests/" in args

    # Finish 422 returns blockers and outside_paths; passing allowed_prefixes adds to recorded ones for this finish.
    wt_root = tmp_path / "wt"
    managed_base = wt_root / "m1" / "base"
    managed_base.parent.mkdir(parents=True)
    _git(repo, "worktree", "add", "-q", "--detach", str(managed_base), base_sha)
    (repo / "tests").mkdir()
    (repo / "tests" / "t.py").write_text("assert True\n")
    _git(repo, "add", "tests/t.py")
    _git(repo, "commit", "-q", "-m", "add test")

    store = LedgerStore.init(root)
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("m1", EventType.MISSION_PLAN, {"defaults": {
        "base_repo": str(repo),
        "base_dir": str(managed_base),
        "base_sha": base_sha,
        "worktree_root": str(wt_root),
        "g3_cmd": ["true"],
        "allowed_prefixes": ["src/"],
    }})
    code, body = web_actions.ACTIONS["/api/finish"](root, {"mission": "m1"})
    assert code == 422, body
    assert body["outside_paths"] == ["tests/t.py"]
    assert any("outside the allowed paths" in b and "tests/t.py" in b for b in body["blockers"])

    # Now allow tests/ for this finish -> passes, and ledger default stays ["src/"].
    code, body = web_actions.ACTIONS["/api/finish"](root, {"mission": "m1", "allowed_prefixes": ["tests/"]})
    assert code == 200, body
    state = cli._known_state("m1", store.events("m1"))
    assert state.defaults["allowed_prefixes"] == ["src/"]


