"""Regression tests for the six web dashboard release-review fixes."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import time
from pathlib import Path

from _isolation import git_ceiling  # noqa: F401
from asw import cli, verify, web, web_actions
from asw.fsutil import open_lock, private_mkdir
from asw.schema import EventType
from asw.store import LedgerStore


def _git(repo: Path, *args: str) -> str:
    return cli._git(repo, *args).stdout.strip()


def _init_repo(path: Path) -> tuple[Path, str, str]:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "user.email", "test@example.org")
    (path / "app.txt").write_text("base\n")
    _git(path, "add", "app.txt")
    _git(path, "commit", "-q", "-m", "base")
    return path, _git(path, "rev-parse", "HEAD"), _git(path, "symbolic-ref", "--short", "HEAD")


def _make_stub(directory: Path, name: str, script: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text("#!/bin/sh\n" + script)
    path.chmod(0o755)
    return path


def _make_mission(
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
    g3_cmd: list[str] | None = None,
    allowed_prefixes: list[str] | None = None,
    managed_worktree: bool = True,
    base_under_wt_root: bool = False,
):
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    repo, base, main = _init_repo(tmp_path / "repo")
    (repo / ".gitignore").write_text(".agent-swarm/\n")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-q", "-m", "ignore swarm")
    base = _git(repo, "rev-parse", "HEAD")

    wt_root = tmp_path / "wt-root"
    base_dir = (wt_root / mission / "base") if base_under_wt_root else (tmp_path / "base-wt")
    base_dir.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", "-f", "--detach", str(base_dir), base)

    work_dir = repo
    head_sha = None
    if branch is not None:
        work_dir = (wt_root / mission / role) if managed_worktree else (tmp_path / "work-wt")
        work_dir.parent.mkdir(parents=True, exist_ok=True)
        _git(repo, "worktree", "add", "-b", branch, str(work_dir), base)
        (work_dir / file_name).write_text(work_content)
        _git(work_dir, "add", file_name)
        _git(work_dir, "commit", "-q", "-m", "worker change")
        head_sha = _git(repo, "rev-parse", f"refs/heads/{branch}")

    root = repo / ".agent-swarm"
    store = LedgerStore.init(root)
    store.append(mission, EventType.MISSION_INIT, {
        "objective": "Ship fix", "done_predicate": "Gates pass", "playbook": "implement",
    })
    defaults: dict = {
        "base_repo": str(repo),
        "base_sha": base,
        "base_dir": str(base_dir),
        "worktree_root": str(wt_root),
        "g3_timeout": 120.0,
        "g3_cmd": g3_cmd,
    }
    if allowed_prefixes is not None:
        defaults["allowed_prefixes"] = allowed_prefixes
    plan: dict = {"defaults": defaults}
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
        details.update(branch=branch, managed_worktree=managed_worktree)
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
        "head_sha": head_sha, "launch": task["launch"], "wt_root": wt_root,
    }


def _wait_revision_done(root: Path, mission: str, role: str) -> dict:
    for _ in range(60):
        snap = web.snapshot(root, mission, None)
        task = next((t for t in snap["tasks"] if t["role"] == role), None)
        if task and task["state"] == "done":
            return task
        time.sleep(0.1)
    raise AssertionError(f"Revision {role} did not complete")


def test_revision_approve_supersede_dead_end(tmp_path, monkeypatch):
    # (a) Revision completing with claims: [] -> 409 before merge; stays in review; request-changes works.
    d_empty = tmp_path / "empty"
    _make_stub(d_empty / "bin", "claude", (
        "for arg do last=$arg; done\nname=${last##*/}\n"
        "printf '{\"role\":\"%s\",\"status\":\"PASS\",\"summary\":\"ok\",\"claims\":[],"
        "\"artifacts\":[],\"blocked_reason\":null,\"cost_usd\":0.1,\"tokens_used\":10}\\n' \"${name%.md}\"\n"
    ))
    monkeypatch.setenv("PATH", str(d_empty / "bin") + os.pathsep + "/usr/bin:/bin")
    ctx_e = _make_mission(
        d_empty, monkeypatch,
        claims=[{"claim_id": "c_orig", "summary": "orig", "verdict": "VERIFIED", "evidence": None}],
        checklist=[{"id": "worker", "item": "Build app", "required": True}],
    )
    code, body = web_actions.ACTIONS["/api/request-changes"](ctx_e["root"], {
        "mission": "m1", "role": "worker", "launch": ctx_e["launch"], "feedback": "Add claims",
    })
    assert code == 201 and body["role"] == "worker-r2"
    r2_e = _wait_revision_done(ctx_e["root"], "m1", "worker-r2")
    main_before = _git(ctx_e["repo"], "rev-parse", "HEAD")

    code, body = web_actions.ACTIONS["/api/approve"](ctx_e["root"], {
        "mission": "m1", "role": "worker-r2", "launch": r2_e["launch"],
        "head_sha": r2_e["branch_status"]["head_sha"], "claim_commands": {},
    })
    assert code == 409
    assert "command" in body["error"].lower() and "request changes" in body["error"].lower()
    assert _git(ctx_e["repo"], "rev-parse", "HEAD") == main_before
    assert not any(e.event_type is EventType.DECISION and e.role == "worker-r2"
                   for e in ctx_e["store"].events("m1"))
    code, rc_body = web_actions.ACTIONS["/api/request-changes"](ctx_e["root"], {
        "mission": "m1", "role": "worker-r2", "launch": r2_e["launch"], "feedback": "Need verified claim",
    })
    assert code == 201 and rc_body["role"] == "worker-r3"

    # (b) Revision with commandless VERIFIED claim -> 409 before merge; supplying command completes to finish.
    d_nocmd = tmp_path / "nocmd"
    _make_stub(d_nocmd / "bin", "claude", (
        "for arg do last=$arg; done\nname=${last##*/}\n"
        "printf '{\"role\":\"%s\",\"status\":\"PASS\",\"summary\":\"ok\","
        "\"claims\":[{\"claim_id\":\"r2c1\",\"summary\":\"fixed\",\"verdict\":\"VERIFIED\",\"evidence\":null}],"
        "\"artifacts\":[],\"blocked_reason\":null,\"cost_usd\":0.1,\"tokens_used\":10}\\n' \"${name%.md}\"\n"
    ))
    monkeypatch.setenv("PATH", str(d_nocmd / "bin") + os.pathsep + "/usr/bin:/bin")
    ctx_n = _make_mission(
        d_nocmd, monkeypatch,
        claims=[
            {"claim_id": "c_orig", "summary": "orig", "verdict": "VERIFIED", "evidence": None},
            {"claim_id": "c_inc", "summary": "inc", "verdict": "INCONCLUSIVE", "evidence": None},
        ],
        checklist=[{"id": "worker", "item": "Build app", "required": True}],
    )
    code, body = web_actions.ACTIONS["/api/request-changes"](ctx_n["root"], {
        "mission": "m1", "role": "worker", "launch": ctx_n["launch"], "feedback": "Provide command",
    })
    assert code == 201 and body["role"] == "worker-r2"
    r2_n = _wait_revision_done(ctx_n["root"], "m1", "worker-r2")
    main_before = _git(ctx_n["repo"], "rev-parse", "HEAD")

    code, body = web_actions.ACTIONS["/api/approve"](ctx_n["root"], {
        "mission": "m1", "role": "worker-r2", "launch": r2_n["launch"],
        "head_sha": r2_n["branch_status"]["head_sha"], "claim_commands": {},
    })
    assert code == 409
    assert "command" in body["error"].lower() and "request changes" in body["error"].lower()
    assert _git(ctx_n["repo"], "rev-parse", "HEAD") == main_before

    code, body = web_actions.ACTIONS["/api/approve"](ctx_n["root"], {
        "mission": "m1", "role": "worker-r2", "launch": r2_n["launch"],
        "head_sha": r2_n["branch_status"]["head_sha"],
        "claim_commands": {"r2c1": "grep -q change app.txt"},
    })
    assert code == 200, body
    assert any(e.event_type is EventType.CLAIM_SUPERSEDED and e.role == "worker"
               for e in ctx_n["store"].events("m1"))
    code, fin = web_actions.ACTIONS["/api/finish"](ctx_n["root"], {"mission": "m1"})
    assert code == 200, fin

    # (c) Already-stuck approved revision with unreplayed VERIFIED claim:
    # repeated Approve without command gives 409 (not 400); with command replays, supersedes, and finishes.
    d_stuck = tmp_path / "stuck"
    _make_stub(d_stuck / "bin", "claude", (
        "for arg do last=$arg; done\nname=${last##*/}\n"
        "printf '{\"role\":\"%s\",\"status\":\"PASS\",\"summary\":\"ok\","
        "\"claims\":[{\"claim_id\":\"s1\",\"summary\":\"fixed\",\"verdict\":\"VERIFIED\",\"evidence\":null}],"
        "\"artifacts\":[],\"blocked_reason\":null,\"cost_usd\":0.1,\"tokens_used\":10}\\n' \"${name%.md}\"\n"
    ))
    monkeypatch.setenv("PATH", str(d_stuck / "bin") + os.pathsep + "/usr/bin:/bin")
    ctx_s = _make_mission(
        d_stuck, monkeypatch,
        claims=[{"claim_id": "c_orig", "summary": "orig", "verdict": "VERIFIED", "evidence": None}],
        checklist=[{"id": "worker", "item": "Build app", "required": True}],
    )
    assert web_actions.ACTIONS["/api/request-changes"](ctx_s["root"], {
        "mission": "m1", "role": "worker", "launch": ctx_s["launch"], "feedback": "Redo",
    })[0] == 201
    r2_s = _wait_revision_done(ctx_s["root"], "m1", "worker-r2")
    ctx_s["store"].append("m1", EventType.CHECKLIST_RESOLVED, {
        "item_id": "worker", "why": "legacy approve", "evidence": "prior",
    }, "worker-r2")
    ctx_s["store"].append("m1", EventType.DECISION, {
        "what": "approved", "why": "legacy approve", "evidence": "prior", "result": "approved",
    }, "worker-r2")
    code, body = web_actions.ACTIONS["/api/approve"](ctx_s["root"], {
        "mission": "m1", "role": "worker-r2", "launch": r2_s["launch"],
        "head_sha": r2_s["branch_status"]["head_sha"], "claim_commands": {},
    })
    assert code == 409 and "s1" in body["error"]
    code, body = web_actions.ACTIONS["/api/approve"](ctx_s["root"], {
        "mission": "m1", "role": "worker-r2", "launch": r2_s["launch"],
        "head_sha": r2_s["branch_status"]["head_sha"],
        "claim_commands": {"s1": "grep -q change app.txt"},
    })
    assert code == 200, body
    assert any(e.event_type is EventType.CLAIM_SUPERSEDED and e.role == "worker"
               for e in ctx_s["store"].events("m1"))
    code, fin_s = web_actions.ACTIONS["/api/finish"](ctx_s["root"], {"mission": "m1"})
    assert code == 200, fin_s

    # (d) Already-stuck approved revision with claims: []: returns honest 409 with recovery steps.
    ctx_e["store"].append("m1", EventType.DECISION, {
        "what": "approved", "why": "legacy approve", "evidence": "prior", "result": "approved",
    }, "worker-r2")
    code, body = web_actions.ACTIONS["/api/approve"](ctx_e["root"], {
        "mission": "m1", "role": "worker-r2", "launch": r2_e["launch"],
        "head_sha": r2_e["branch_status"]["head_sha"], "claim_commands": {},
    })
    assert code == 409 and "no claims" in body["error"].lower()


def test_clean_unchecked_worktree_missing_branch(tmp_path, monkeypatch):
    ctx = _make_mission(
        tmp_path, monkeypatch,
        claims=[{
            "claim_id": "c1", "summary": "check", "verdict": "VERIFIED",
            "evidence": {"command": "true", "mode": "REPLAY_VERIFIED", "exit_code": 0},
        }],
        managed_worktree=True,
    )
    work_dir = ctx["work_dir"]
    # Worker renames its branch, leaves untracked work, and records head_sha == base (already in target).
    _git(work_dir, "branch", "-m", "renamed-branch")
    precious = work_dir / "precious.txt"
    precious.write_text("only copy\n")

    code, body = web_actions.ACTIONS["/api/approve"](ctx["root"], {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": ctx["base"],
        "claim_commands": {"c1": "true"},
    })
    assert code == 409, body
    assert "uncommitted changes" in body["error"].lower()
    assert precious.read_text() == "only copy\n"


def test_replay_tracked_edits_strand_worker(tmp_path, monkeypatch):
    ctx = _make_mission(
        tmp_path, monkeypatch,
        claims=[{
            "claim_id": "c1", "summary": "mutates", "verdict": "VERIFIED",
            "evidence": {"command": "echo dirty >> app.txt && touch stray.tmp",
                         "mode": "REPLAY_VERIFIED", "exit_code": 0},
        }],
        managed_worktree=True,
        base_under_wt_root=True,
    )
    work_dir = ctx["work_dir"]
    head_sha = ctx["head_sha"]

    # Command rewrites tracked file app.txt and adds stray.tmp -> 409 checkout changed, but worktree is restored.
    code, body = web_actions.ACTIONS["/api/approve"](ctx["root"], {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": head_sha,
        "claim_commands": {"c1": "echo dirty >> app.txt && touch stray.tmp"},
    })
    assert code == 409, body
    assert "checkout changed" in body["error"].lower()
    assert (work_dir / "app.txt").read_text() == "base\nchange\n"
    assert not (work_dir / "stray.tmp").exists()
    assert _git(work_dir, "status", "--porcelain") == ""

    # Editing the command on the card now succeeds without manual terminal cleanup.
    code, body = web_actions.ACTIONS["/api/approve"](ctx["root"], {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": head_sha,
        "claim_commands": {"c1": "grep -q change app.txt"},
    })
    assert code == 200, body

    # Request changes also works after a tracked-edit replay failure (no terminal cleanup needed).
    d_rc = tmp_path / "req-changes"
    _make_stub(d_rc / "bin", "claude", (
        "for arg do last=$arg; done\nname=${last##*/}\n"
        "printf '{\"role\":\"%s\",\"status\":\"PASS\",\"summary\":\"ok\",\"claims\":[],"
        "\"artifacts\":[],\"blocked_reason\":null,\"cost_usd\":0.1,\"tokens_used\":10}\\n' \"${name%.md}\"\n"
    ))
    monkeypatch.setenv("PATH", str(d_rc / "bin") + os.pathsep + "/usr/bin:/bin")
    ctx_rc = _make_mission(
        d_rc, monkeypatch,
        claims=[{
            "claim_id": "c1", "summary": "mutates", "verdict": "VERIFIED",
            "evidence": {"command": "echo dirty >> app.txt",
                         "mode": "REPLAY_VERIFIED", "exit_code": 0},
        }],
        checklist=[{"id": "worker", "item": "Build app", "required": True}],
        managed_worktree=True,
        base_under_wt_root=True,
    )
    code, body = web_actions.ACTIONS["/api/approve"](ctx_rc["root"], {
        "mission": "m1", "role": "worker", "launch": ctx_rc["launch"],
        "head_sha": ctx_rc["head_sha"],
        "claim_commands": {"c1": "echo dirty >> app.txt"},
    })
    assert code == 409, body
    assert _git(ctx_rc["work_dir"], "status", "--porcelain") == ""
    code, body = web_actions.ACTIONS["/api/request-changes"](ctx_rc["root"], {
        "mission": "m1", "role": "worker", "launch": ctx_rc["launch"], "feedback": "Stop mutating tracked files",
    })
    assert code == 201 and body["role"] == "worker-r2", body

    # Safety guard: if replay moves HEAD, cleanup MUST NOT reset or delete the commit or files.
    d2 = tmp_path / "moved-head"
    ctx2 = _make_mission(
        d2, monkeypatch,
        claims=[{
            "claim_id": "c1", "summary": "commits", "verdict": "VERIFIED",
            "evidence": {"command": "echo keep > new.txt && git add new.txt && git commit -q -m moved",
                         "mode": "REPLAY_VERIFIED", "exit_code": 0},
        }],
        managed_worktree=True,
        base_under_wt_root=True,
    )
    w2 = ctx2["work_dir"]
    code, body = web_actions.ACTIONS["/api/approve"](ctx2["root"], {
        "mission": "m1", "role": "worker", "launch": ctx2["launch"],
        "head_sha": ctx2["head_sha"],
        "claim_commands": {"c1": "git config user.name T && git config user.email t@e && "
                                 "echo keep > new.txt && git add new.txt && git commit -q -m moved"},
    })
    assert code == 409, body
    assert _git(w2, "rev-parse", "HEAD") != ctx2["head_sha"]
    assert (w2 / "new.txt").read_text() == "keep\n"

    # Worker worktree cleanup never uses -ff: an untracked nested repo survives replay cleanup.
    d3 = tmp_path / "nested-in-worker"
    ctx3 = _make_mission(
        d3, monkeypatch,
        claims=[{
            "claim_id": "c1", "summary": "nested", "verdict": "VERIFIED",
            "evidence": {"command": "mkdir -p sub && git -C sub init -q && echo work > sub/file.txt",
                         "mode": "REPLAY_VERIFIED", "exit_code": 0},
        }],
        managed_worktree=True,
        base_under_wt_root=True,
    )
    w3 = ctx3["work_dir"]
    web_actions.ACTIONS["/api/approve"](ctx3["root"], {
        "mission": "m1", "role": "worker", "launch": ctx3["launch"],
        "head_sha": ctx3["head_sha"],
        "claim_commands": {"c1": "mkdir -p sub && git -C sub init -q && echo work > sub/file.txt"},
    })
    assert (w3 / "sub" / "file.txt").read_text() == "work\n"


def test_base_clean_nested_repo(tmp_path, monkeypatch):
    ctx = _make_mission(tmp_path, monkeypatch, base_under_wt_root=True)
    base_dir, base_sha = ctx["base_dir"], ctx["base"]

    assert "clean -ffd" in verify.restore_command(base_dir, base_sha)

    # Case 1: HEAD matches base_sha, untracked nested git repo present.
    demo = base_dir / "demo"
    demo.mkdir()
    subprocess.run(["git", "-C", str(demo), "init", "-q"], check=True)
    (demo / "f.txt").write_text("nested\n")

    ok, restored, msg = verify.verify_base_worktree(base_dir, base_sha, managed=True)
    assert ok is True and restored is False and msg == "", msg
    assert not demo.exists()
    assert _git(base_dir, "status", "--porcelain") == ""

    # Case 2: HEAD drifted AND untracked nested git repo present.
    (base_dir / "app.txt").write_text("drifted\n")
    demo2 = base_dir / "demo2"
    demo2.mkdir()
    subprocess.run(["git", "-C", str(demo2), "init", "-q"], check=True)
    ok, restored, msg = verify.verify_base_worktree(base_dir, base_sha, managed=True)
    assert ok is True and restored is True, msg
    assert not demo2.exists()
    assert _git(base_dir, "status", "--porcelain") == ""


def test_g3_clean_ignores_base_lock(tmp_path, monkeypatch):
    ctx = _make_mission(
        tmp_path, monkeypatch,
        g3_cmd=["true"],
        base_under_wt_root=True,
    )
    root, base_dir = ctx["root"], ctx["base_dir"]
    lock_path = cli._mission_dir(ctx["store"], "m1") / ".worktree-base-replay.lock"
    private_mkdir(lock_path.parent)
    marker = base_dir / "active-replay.txt"
    marker.write_text("in use by asw verify\n")

    fd = open_lock(lock_path)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        t0 = time.monotonic()
        code, body = web_actions.ACTIONS["/api/finish"](root, {"mission": "m1"})
        elapsed = time.monotonic() - t0
        assert code == 422, body
        assert elapsed < 5.0
        assert "replay is running" in body["error"].lower()
        assert any("replay is running" in b.lower() for b in body["blockers"])
        # Active replay's untracked file must not be deleted.
        assert marker.read_text() == "in use by asw verify\n"
    finally:
        os.close(fd)

    # Once the replay lock is released, Finish cleans the base and succeeds.
    code, body = web_actions.ACTIONS["/api/finish"](root, {"mission": "m1"})
    assert code == 200, body
    assert not marker.exists()


def test_allow_paths_cannot_clear_runner_files(tmp_path, monkeypatch):
    ctx = _make_mission(
        tmp_path, monkeypatch,
        branch=None,
        g3_cmd=["true"],
        allowed_prefixes=["src/"],
        base_under_wt_root=True,
    )
    repo, root = ctx["repo"], ctx["root"]
    (repo / "tests").mkdir()
    (repo / "tests" / "t.py").write_text("assert True\n")
    (repo / "pyproject.toml").write_text("[tool.pytest]\n")
    (repo / "conftest.py").write_text("")
    (repo / "site.pth").write_text("/tmp\n")
    os.symlink("app.txt", repo / "evil_link")
    _git(repo, "add", "tests/t.py", "pyproject.toml", "conftest.py", "site.pth", "evil_link")
    _git(repo, "commit", "-q", "-m", "mixed changes")

    code, body = web_actions.ACTIONS["/api/finish"](root, {"mission": "m1"})
    assert code == 422, body
    assert body["outside_paths"] == ["tests/t.py"]
    assert body["protected_paths"] == ["conftest.py", "evil_link", "pyproject.toml", "site.pth"]
    assert any("outside the allowed paths" in b and "tests/t.py" in b for b in body["blockers"])
    assert any(
        "cannot be allowed" in b and "path override" in b
        and all(p in b for p in ("conftest.py", "evil_link", "pyproject.toml", "site.pth"))
        for b in body["blockers"]
    )

    # Legacy G3 dict without protected_paths still separates runner/.pth files from outside_paths.
    blockers, outside, protected = web_actions._finish_blockers({
        "G3": {
            "passed": False,
            "exit_code": 0,
            "tamper_detected": ["pyproject.toml", "conftest.py", "custom.pth", "docs/a.md"],
        },
    })
    assert outside == ["docs/a.md"]
    assert protected == ["pyproject.toml", "conftest.py", "custom.pth"]
    assert any("path override" in b and "pyproject.toml" in b for b in blockers)

    # Only protected files changed -> outside_paths is empty (override button hidden).
    d2 = tmp_path / "only-protected"
    ctx2 = _make_mission(
        d2, monkeypatch,
        branch=None,
        g3_cmd=["true"],
        allowed_prefixes=["src/"],
        base_under_wt_root=True,
    )
    (ctx2["repo"] / "pyproject.toml").write_text("[project]\nname='x'\n")
    _git(ctx2["repo"], "add", "pyproject.toml")
    _git(ctx2["repo"], "commit", "-q", "-m", "touch pyproject")
    code, body = web_actions.ACTIONS["/api/finish"](ctx2["root"], {"mission": "m1"})
    assert code == 422, body
    assert body["outside_paths"] == []
    assert body["protected_paths"] == ["pyproject.toml"]
    assert any("cannot be allowed" in b and "path override" in b and "pyproject.toml" in b
               for b in body["blockers"])
