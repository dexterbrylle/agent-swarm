"""Tests for untracked-file handling in `asw verify` and Approve."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

from asw import cli, web, web_actions
from asw.evidence import claim_coverage
from asw.schema import EventType
from asw.store import LedgerStore


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True, text=True, check=True, timeout=30,
    )
    return done.stdout.strip()


def _init_repo(repo: Path) -> tuple[str, str]:
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "T")
    _git(repo, "config", "user.email", "t@example.org")
    (repo / "app.txt").write_text("base\n")
    (repo / ".gitignore").write_text("keep.ignored\n")
    _git(repo, "add", "app.txt", ".gitignore")
    _git(repo, "commit", "-q", "-m", "base")
    base_sha = _git(repo, "rev-parse", "HEAD")
    branch = _git(repo, "symbolic-ref", "--short", "HEAD")
    return base_sha, branch


def _setup_verify_mission(tmp_path: Path, *, managed_base: bool = True, head_managed: bool = True) -> dict:
    repo = tmp_path / "repo"
    wt_root = tmp_path / "wt-root"
    base_sha, main_branch = _init_repo(repo)
    base_dir = (wt_root / "m1" / "base") if managed_base else (tmp_path / "unmanaged-base")
    base_dir.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", "-q", "--detach", str(base_dir), base_sha)
    (base_dir / "keep.ignored").write_text("ignore me\n")

    head_dir = (wt_root / "m1" / "worker") if head_managed else (tmp_path / "unmanaged-head")
    head_dir.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", "-q", "-b", "m1/worker", str(head_dir), base_sha)
    (head_dir / "feature.txt").write_text("done\n")
    _git(head_dir, "add", "feature.txt")
    _git(head_dir, "commit", "-q", "-m", "feature")
    (head_dir / "keep.ignored").write_text("ignore head\n")

    squad = repo / ".agent-swarm"
    store = LedgerStore.init(squad)
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("m1", EventType.MISSION_PLAN, {"defaults": {
        "base_repo": str(repo),
        "base_dir": str(base_dir),
        "base_sha": base_sha,
        "worktree_root": str(wt_root),
    }})
    details: dict = {"work_dir": str(head_dir), "branch": "m1/worker"}
    if head_managed:
        details["managed_worktree"] = True
    store.append("m1", EventType.WORKER_SPAWNING, details, "worker")
    store.append("m1", EventType.WORKER_COMPLETE, {"result": {
        "role": "worker", "status": "PASS", "summary": "ok",
        "claims": [
            {"claim_id": "c1", "summary": "s1", "verdict": "VERIFIED", "evidence": None},
            {"claim_id": "c2", "summary": "s2", "verdict": "VERIFIED", "evidence": None},
        ],
    }}, "worker")
    return {
        "repo": repo, "wt_root": wt_root, "squad": squad, "store": store,
        "base_dir": base_dir, "head_dir": head_dir, "base_sha": base_sha, "main": main_branch,
    }


def _run_verify(capsys, squad: Path, claim_id: str, command: str) -> tuple[int, dict]:
    code = cli.main(["verify", "--squad-dir", str(squad), "--mission-id", "m1", "worker", claim_id, command])
    return code, json.loads(capsys.readouterr().out)


def _setup_approve_mission(tmp_path: Path, monkeypatch, *, managed_worker: bool) -> dict:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    repo = tmp_path / "repo"
    wt_root = tmp_path / "wt-root"
    base_sha, main_branch = _init_repo(repo)
    base_dir = wt_root / "m1" / "base"
    base_dir.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", "-q", "--detach", str(base_dir), base_sha)
    (base_dir / "keep.ignored").write_text("base ignored\n")

    work_dir = (wt_root / "m1" / "worker") if managed_worker else (tmp_path / "unmanaged-worker")
    work_dir.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", "-q", "-b", "m1/worker", str(work_dir), base_sha)
    (work_dir / "feature.txt").write_text("done\n")
    _git(work_dir, "add", "feature.txt")
    _git(work_dir, "commit", "-q", "-m", "feature")
    (work_dir / "keep.ignored").write_text("worker ignored\n")
    head_sha = _git(repo, "rev-parse", "refs/heads/m1/worker")

    root = repo / ".agent-swarm"
    store = LedgerStore.init(root)
    store.append("m1", EventType.MISSION_INIT, {
        "objective": "Ship feature", "done_predicate": "Tests pass", "playbook": "implement",
    })
    store.append("m1", EventType.MISSION_PLAN, {"defaults": {
        "base_repo": str(repo),
        "base_dir": str(base_dir),
        "base_sha": base_sha,
        "worktree_root": str(wt_root),
    }})
    cli._write_current(root, "m1")
    details: dict = {
        "spawn_token": "a" * 32,
        "harness": "claude",
        "provider_family": "anthropic",
        "model": "claude-test",
        "work_dir": str(work_dir),
        "branch": "m1/worker",
    }
    if managed_worker:
        details["managed_worktree"] = True
    store.append("m1", EventType.WORKER_SPAWNING, details, "worker")
    store.append("m1", EventType.WORKER_COMPLETE, {"result": {
        "role": "worker", "status": "PASS", "summary": "ok",
        "claims": [{"claim_id": "c1", "summary": "s", "verdict": "VERIFIED", "evidence": None}],
        "artifacts": ["feature.txt"], "blocked_reason": None,
        "cost_usd": 0.1, "tokens_used": 10,
    }}, "worker")
    snap = web.snapshot(root, "m1", None)
    task = next(t for t in snap["tasks"] if t["role"] == "worker")
    return {
        "repo": repo, "root": root, "store": store, "base_dir": base_dir, "work_dir": work_dir,
        "base_sha": base_sha, "head_sha": head_sha, "launch": task["launch"], "main": main_branch,
    }


def test_verify_cleans_managed_base_and_refuses_untracked_head_and_unmanaged_base(tmp_path, capsys):
    ctx = _setup_verify_mission(tmp_path, managed_base=True, head_managed=False)
    # Managed base keeps its own cleaning; ignored files never block.
    (ctx["base_dir"] / "leftover.log").write_text("stale\n")
    code, out = _run_verify(capsys, ctx["squad"], "c1", "test -f feature.txt")
    assert code == 0 and out["ok"] is True, out
    assert not (ctx["base_dir"] / "leftover.log").exists()
    assert (ctx["base_dir"] / "keep.ignored").read_text() == "ignore me\n"

    # Pre-existing untracked file in the head checkout refuses without deleting it.
    (ctx["head_dir"] / "stray.log").write_text("dirty\n")
    code, out = _run_verify(capsys, ctx["squad"], "c2", "test -f feature.txt")
    assert code == 2 and "stray.log" in out["message"] and "commit or remove" in out["message"].lower(), out
    assert (ctx["head_dir"] / "stray.log").exists()
    assert claim_coverage(ctx["store"].events("m1"))["independently_verified"] == 1

    # Unmanaged base refuses untracked files too and leaves them untouched.
    ctx2 = _setup_verify_mission(tmp_path / "u", managed_base=False, head_managed=False)
    (ctx2["base_dir"] / "stray.log").write_text("dirty\n")
    code2, out2 = _run_verify(capsys, ctx2["squad"], "c1", "test -f feature.txt")
    assert code2 == 2 and "stray.log" in out2["message"], out2
    assert (ctx2["base_dir"] / "stray.log").exists()
    assert (ctx2["head_dir"] / "stray.log").exists() is False


def test_verify_still_refuses_head_move_tracked_edit_and_index_change(tmp_path, capsys):
    ctx = _setup_verify_mission(tmp_path, managed_base=True, head_managed=True)
    # Prepare another commit to move HEAD to.
    (ctx["repo"] / "other.txt").write_text("other\n")
    _git(ctx["repo"], "add", "other.txt")
    _git(ctx["repo"], "commit", "-q", "-m", "other")
    other_sha = _git(ctx["repo"], "rev-parse", "HEAD")

    # 1. Moved HEAD in managed base is refused and restored.
    code, out = _run_verify(
        capsys, ctx["squad"], "c1",
        f'[ "$(basename "$PWD")" != base ] || git checkout -q --detach {other_sha}; test -f feature.txt',
    )
    assert code == 2 and "changed during replay" in out["message"].lower(), out
    assert _git(ctx["base_dir"], "rev-parse", "HEAD") == ctx["base_sha"]

    # 2. Tracked content edit in managed base is refused and restored.
    code, out = _run_verify(
        capsys, ctx["squad"], "c1",
        '[ "$(basename "$PWD")" != base ] || echo dirty > app.txt; test -f feature.txt',
    )
    assert code == 2 and "changed during replay" in out["message"].lower(), out
    assert (ctx["base_dir"] / "app.txt").read_text() == "base\n"

    # 3. Index change (staged untracked file) in managed base is refused and restored.
    code, out = _run_verify(
        capsys, ctx["squad"], "c1",
        '[ "$(basename "$PWD")" != base ] || { echo staged > s.txt; git add s.txt; }; test -f feature.txt',
    )
    assert code == 2 and "changed during replay" in out["message"].lower(), out
    assert not (ctx["base_dir"] / "s.txt").exists()
    assert _git(ctx["base_dir"], "status", "--porcelain=v1") == ""

    # 4. Tracked edit in head checkout is refused.
    code, out = _run_verify(
        capsys, ctx["squad"], "c1",
        '[ "$(basename "$PWD")" = base ] || echo dirty > app.txt; test -f feature.txt',
    )
    assert code == 2 and "changed during replay" in out["message"].lower(), out
    assert claim_coverage(ctx["store"].events("m1"))["independently_verified"] == 0


def test_verify_cleans_leftover_untracked_files_before_replay(tmp_path, capsys):
    ctx = _setup_verify_mission(tmp_path, managed_base=True, head_managed=True)
    (ctx["base_dir"] / "leftover.txt").write_text("stale\n")
    (ctx["base_dir"] / "leftover_dir").mkdir()
    (ctx["base_dir"] / "leftover_dir" / "a.tmp").write_text("stale\n")

    cmd = (
        '[ "$(basename "$PWD")" != base ] || { ! test -e leftover.txt && ! test -e leftover_dir || exit 99; }; '
        'test -f feature.txt'
    )
    code, out = _run_verify(capsys, ctx["squad"], "c1", cmd)
    assert code == 0 and out["ok"] is True, out
    assert out["replay"]["base_exit_code"] == 1
    assert not (ctx["base_dir"] / "leftover.txt").exists()
    assert not (ctx["base_dir"] / "leftover_dir").exists()
    assert (ctx["base_dir"] / "keep.ignored").read_text() == "ignore me\n"


def test_concurrent_verify_does_not_clean_active_replays_files(tmp_path):
    ctx = _setup_verify_mission(tmp_path, managed_base=True, head_managed=True)
    markers = tmp_path / "markers"
    markers.mkdir()
    a_ready = markers / "a_ready"
    b_done = markers / "b_done"
    env = {"PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    import os
    proc_env = {**os.environ, **env}

    cmd_a = (
        '[ "$(basename "$PWD")" = base ] && { '
        'touch active_a.tmp; '
        f'touch {str(a_ready)!r}; '
        f'i=0; while [ ! -f {str(b_done)!r} ] && [ $i -lt 200 ]; do sleep 0.05; i=$((i+1)); done; '
        'test -f active_a.tmp || exit 99; '
        '}; test -f feature.txt'
    )
    cmd_b = '[ "$(basename "$PWD")" = base ] && touch active_b.tmp; test -f feature.txt'

    proc_a = subprocess.Popen(
        [sys.executable, "-m", "asw.cli", "verify", "--squad-dir", str(ctx["squad"]),
         "--mission-id", "m1", "worker", "c1", cmd_a],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=proc_env,
    )
    deadline = time.monotonic() + 10
    while not a_ready.exists():
        assert time.monotonic() < deadline and proc_a.poll() is None, proc_a.stderr.read()
        time.sleep(0.02)

    proc_b = subprocess.run(
        [sys.executable, "-m", "asw.cli", "verify", "--squad-dir", str(ctx["squad"]),
         "--mission-id", "m1", "worker", "c2", cmd_b],
        capture_output=True, text=True, env=proc_env, timeout=30,
    )
    assert proc_b.returncode == 2, proc_b.stdout + proc_b.stderr
    res_b = json.loads(proc_b.stdout)
    assert "active_a.tmp" in res_b["message"] and "commit or remove" in res_b["message"].lower(), res_b
    assert (ctx["base_dir"] / "active_a.tmp").exists()  # the active replay's file is not deleted
    b_done.write_text("done\n")
    out_a, err_a = proc_a.communicate(timeout=30)
    assert proc_a.returncode == 0, out_a + err_a
    res_a = json.loads(out_a)
    assert res_a["ok"] is True and res_a["replay"]["base_exit_code"] == 1, res_a
    assert not (ctx["base_dir"] / "active_a.tmp").exists()
    assert not (ctx["base_dir"] / "active_b.tmp").exists()
    assert (ctx["base_dir"] / "keep.ignored").read_text() == "ignore me\n"


def test_approve_strict_before_allows_untracked_after_and_cleans_only_managed(tmp_path, monkeypatch):
    # Managed worker worktree
    ctx = _setup_approve_mission(tmp_path / "m", monkeypatch, managed_worker=True)
    req = {
        "mission": "m1", "role": "worker", "launch": ctx["launch"],
        "head_sha": ctx["head_sha"], "target_branch": ctx["main"], "claim_commands": {},
        "accept_ignored": ["keep.ignored"],
    }
    # 1. Strict before replay: pre-existing untracked file refuses with 409.
    (ctx["work_dir"] / "pre.txt").write_text("dirty\n")
    code, body = web_actions.ACTIONS["/api/approve"](ctx["root"], req)
    assert code == 409 and "uncommitted changes" in body["error"].lower(), body
    (ctx["work_dir"] / "pre.txt").unlink()

    # 2. Failed replay leaves untracked files in managed worktree -> cleaned so retry succeeds.
    code, body = web_actions.ACTIONS["/api/approve"](ctx["root"], {
        **req,
        "claim_commands": {"c1": "touch run.log; mkdir -p __pycache__; touch __pycache__/x.pyc; exit 1"},
    })
    assert code == 422, body
    assert not (ctx["work_dir"] / "run.log").exists()
    assert not (ctx["work_dir"] / "__pycache__").exists()
    assert (ctx["work_dir"] / "keep.ignored").read_text() == "worker ignored\n"

    # 3. Retry with passing command leaving untracked file succeeds, merges, and cleans managed worktree.
    code, body = web_actions.ACTIONS["/api/approve"](ctx["root"], {
        **req,
        "claim_commands": {"c1": "touch run2.log; test -f feature.txt"},
    })
    assert code == 200 and body["ok"] is True, body
    assert not (ctx["work_dir"] / "run2.log").exists()
    assert (ctx["work_dir"] / "keep.ignored").read_text() == "worker ignored\n"

    # 4. Unmanaged worker worktree: Approve succeeds and leaves untracked files untouched.
    ctx_u = _setup_approve_mission(tmp_path / "u", monkeypatch, managed_worker=False)
    code_u, body_u = web_actions.ACTIONS["/api/approve"](ctx_u["root"], {
        "mission": "m1", "role": "worker", "launch": ctx_u["launch"],
        "head_sha": ctx_u["head_sha"], "target_branch": ctx_u["main"],
        "accept_ignored": ["keep.ignored"],
        "claim_commands": {"c1": "touch user_artifact.log; test -f feature.txt"},
    })
    assert code_u == 200 and body_u["ok"] is True, body_u
    assert (ctx_u["work_dir"] / "user_artifact.log").exists()
    assert (ctx_u["work_dir"] / "keep.ignored").read_text() == "worker ignored\n"

    # 5. Tracked edit during replay still refuses Approve with 409.
    ctx_t = _setup_approve_mission(tmp_path / "t", monkeypatch, managed_worker=True)
    code_t, body_t = web_actions.ACTIONS["/api/approve"](ctx_t["root"], {
        "mission": "m1", "role": "worker", "launch": ctx_t["launch"],
        "head_sha": ctx_t["head_sha"], "target_branch": ctx_t["main"],
        "accept_ignored": ["keep.ignored"],
        "claim_commands": {"c1": '[ "$(basename "$PWD")" = base ] || echo dirty > app.txt; test -f feature.txt'},
    })
    assert code_t == 409, body_t


def test_batch_verify_ignores_own_untracked_and_serializes_shared_checkouts(tmp_path, capsys):
    from asw.schema import ClaimVerdict
    from asw.verify import replay_claims_parallel

    ctx = _setup_verify_mission(tmp_path, managed_base=True, head_managed=True)
    # Add a second claim c2 on the same worker/base/head.
    ctx["store"].append(
        "m1", EventType.WORKER_COMPLETE,
        {"result": {"role": "worker", "status": "PASS", "summary": "done", "claims": [
            {"claim_id": "c1", "summary": "one", "verdict": "VERIFIED"},
            {"claim_id": "c2", "summary": "two", "verdict": "VERIFIED"},
        ]}},
        role="worker",
    )
    # c1 leaves untracked files in both base and head; c2 runs on the same checkouts and must still verify.
    claim1 = json.dumps({
        "role": "worker", "claim_id": "c1",
        "command": "echo a > batch_artifact_1.tmp; test -f feature.txt",
    })
    claim2 = json.dumps({
        "role": "worker", "claim_id": "c2",
        "command": "echo b > batch_artifact_2.tmp; test -f feature.txt",
    })
    code = cli.main(["verify", "--squad-dir", str(ctx["squad"]), "--mission-id", "m1",
                     "--claim", claim1, "--claim", claim2])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["ok"] is True, out
    assert [r["replay"]["verdict"] for r in out["results"]] == ["VERIFIED", "VERIFIED"]

    # Clean leftover files from head before testing replay_claims_parallel concurrency directly.
    for p in ("batch_artifact_1.tmp", "batch_artifact_2.tmp"):
        target = ctx["head_dir"] / p
        if target.exists():
            target.unlink()
        base_target = ctx["base_dir"] / p
        if base_target.exists():
            base_target.unlink()

    # Two tasks sharing the same base/head run sequentially without racing on untracked files.
    marker = tmp_path / "running.lock"
    race_cmd = (
        f'if [ -e {str(marker)!r} ]; then exit 77; fi; '
        f'touch {str(marker)!r}; echo x > race_$$.tmp; sleep 0.15; rm -f {str(marker)!r}; test -f feature.txt'
    )
    tasks = [
        {"claim_id": "s1", "role": "worker", "command": race_cmd, "base_dir": ctx["base_dir"], "head_dir": ctx["head_dir"]},
        {"claim_id": "s2", "role": "worker", "command": race_cmd, "base_dir": ctx["base_dir"], "head_dir": ctx["head_dir"]},
    ]
    replays = replay_claims_parallel(tasks, max_workers=2)
    assert [r.verdict for r in replays] == [ClaimVerdict.VERIFIED, ClaimVerdict.VERIFIED], replays
