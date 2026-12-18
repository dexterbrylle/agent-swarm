"""Regression tests for PR #1 third-review items WT, HO and OR.

Every test fails on a37e8bf. No real home, repo-root agentswarm.toml or agent CLI is used: HOME
and XDG_CONFIG_HOME are temp dirs, --config names a temp TOML, and workers are fake python commands.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli
from asw.schema import EventType
from asw.spawn import mission_state
from asw.store import LedgerStore


@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch):
    for name, sub in (("HOME", "home"), ("XDG_CONFIG_HOME", "xdg")):
        (tmp_path / sub).mkdir()
        monkeypatch.setenv(name, str(tmp_path / sub))
    monkeypatch.delenv("HC_TERMINAL_SOCKET", raising=False)


def git(repo: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
               GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
    done = subprocess.run(["git", "-C", str(repo), *args], env=env, check=True, capture_output=True, text=True)
    return done.stdout.strip()


def make_repo(path: Path) -> Path:
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    (path / "held.txt").write_text("held\n", encoding="utf-8")
    git(path, "add", ".")
    git(path, "commit", "-qm", "init")
    return path


def write_config(tmp_path: Path, worktree_root: Path) -> Path:
    config = tmp_path / "asw.toml"
    config.write_text(
        f'[runtime]\nworktree_root = "{worktree_root}"\n'
        '[roles.worker]\nprovider_family = "anthropic"\nmodel = "m"\n'
        '[domains.codebase_write]\nread_only = false\n'
        'capabilities = ["read", "search", "write_owned_source", "run_sandboxed_checks"]\n'
        '[domains.codebase_readonly]\nread_only = true\ncapabilities = ["read", "search"]\n',
        encoding="utf-8",
    )
    return config


def run(capsys, *argv):
    code = cli.main([str(a) for a in argv])
    out = capsys.readouterr().out
    return code, json.loads(out) if out.strip() else None


def quick():
    return json.dumps([sys.executable, "-c", "pass"])


def start_mission(capsys, tmp_path, repo, config, objective="obj", done="d", *extra):
    squad = tmp_path / "squad"
    code, out = run(capsys, "start", objective, "--done", done, "--base", repo, "--config", config,
                    "--squad-dir", squad, "--mission-id", "m1", *extra)
    assert code == 0, out
    return squad


# --- WT: cleanup never deletes a replacement worktree ------------------------------------------


def test_wt_prune_skips_a_replacement_worktree_at_the_managed_path(tmp_path, capsys):
    repo = make_repo(tmp_path / "repo")
    trees = tmp_path / "trees"
    config = write_config(tmp_path, trees)
    squad = start_mission(capsys, tmp_path, repo, config)
    code, spawned = run(capsys, "spawn", "coder", "do it", "--write", "--provider", "anthropic",
                        "--model", "m", "--command-json", quick(), "--squad-dir", squad,
                        "--mission-id", "m1", "--config", config)
    assert code == 0, spawned
    tree = Path(spawned["work_dir"])
    code, collected = run(capsys, "collect", "coder", "--fail", "done", "--squad-dir", squad,
                          "--mission-id", "m1")
    assert code == 0, collected

    # Replace the managed worktree with an unrelated branch at the same path.
    git(repo, "worktree", "remove", "--force", str(tree))
    git(repo, "worktree", "add", "-b", "unrelated", str(tree), "main")
    (tree / "replacement.txt").write_text("keep me\n", encoding="utf-8")
    git(tree, "add", "replacement.txt")
    git(tree, "commit", "-qm", "replacement")

    code, finished = run(capsys, "finish", "--squad-dir", squad, "--mission-id", "m1")
    assert code == 0 and finished["status"] == "FINISHED", finished
    assert (tree / "replacement.txt").read_text() == "keep me\n"
    assert str(tree) in finished["prune_skipped"] or any(
        item["path"] == str(tree) for item in finished["prune_skipped"])
    assert str(tree) not in finished["pruned"]
    assert finished["prune_errors"] == []


# --- HO: spawn uses locked plan state for every plan-dependent input ----------------------------


def test_ho_spawn_recomputes_held_out_redactions_and_limits_from_locked_state(
        tmp_path, capsys, monkeypatch):
    repo = make_repo(tmp_path / "repo")
    trees = tmp_path / "trees"
    config = write_config(tmp_path, trees)
    bundle_dir = tmp_path / "bundles" / "held-out"
    objective = f"Check {bundle_dir} carefully"
    done = f"done when {bundle_dir} passes"
    squad = start_mission(capsys, tmp_path, repo, config, objective, done, "--max-usd", "100")

    real_lock = cli._mission_lock
    injected = []

    def lock_with_amendment(store, mission_id, **kwargs):
        if not injected:
            injected.append(True)
            _, pin = cli._lock_bundle(["held.txt"], repo.resolve(), bundle_dir)
            with store.transaction() as tx:
                state = mission_state(tx.events(mission_id))
                tx.append(mission_id, EventType.MISSION_PLAN, {
                    cli.BUNDLE_PIN: pin,
                    "held_out_bundle_given": str(bundle_dir),
                    "defaults": {**state.defaults, "held_out_bundle": str(bundle_dir)},
                    "budget": {"max_usd": 1.0},
                })
        return real_lock(store, mission_id, **kwargs)

    monkeypatch.setattr(cli, "_mission_lock", lock_with_amendment)
    seen: dict[str, object] = {}
    real_spawn = cli.spawn_worker

    def capture(store, mission_id, policy, prompt, work_dir, **kwargs):
        seen["prompt"] = prompt
        seen["limits"] = kwargs.get("limits")
        return real_spawn(store, mission_id, policy, prompt, work_dir, **kwargs)

    monkeypatch.setattr(cli, "spawn_worker", capture)
    code, out = run(capsys, "spawn", "coder", f"look at {bundle_dir}", "--work-dir", tmp_path,
                    "--provider", "anthropic", "--model", "m", "--command-json", quick(),
                    "--squad-dir", squad, "--mission-id", "m1", "--config", config)
    assert injected, "amendment hook did not run"
    try:
        assert code == 0, out
        assert str(bundle_dir) not in str(seen["prompt"])
        brief = Path(mission_state(LedgerStore(squad).events("m1")).workers["coder"]["details"]["prompt_path"])
        assert str(bundle_dir) not in brief.read_text(encoding="utf-8")
        assert seen["limits"]["remaining_usd"] <= 1.0, seen["limits"]
    finally:
        run(capsys, "collect", "coder", "--fail", "done", "--squad-dir", squad, "--mission-id", "m1")


# --- OR: concurrent finish cannot orphan a writer worktree -------------------------------------


def test_or_spawn_write_rolls_back_a_worktree_when_finish_commits_first(
        tmp_path, capsys, monkeypatch):
    repo = make_repo(tmp_path / "repo")
    trees = tmp_path / "trees"
    config = write_config(tmp_path, trees)
    squad = start_mission(capsys, tmp_path, repo, config)

    real_prompt = cli.build_worker_prompt
    fired = []

    def finish_mid_spawn(*args, **kwargs):
        if not fired:
            fired.append(True)
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                assert cli.main(["finish", "--squad-dir", str(squad), "--mission-id", "m1"]) == 0
        return real_prompt(*args, **kwargs)

    monkeypatch.setattr(cli, "build_worker_prompt", finish_mid_spawn)
    code, out = run(capsys, "spawn", "coder", "do it", "--write", "--provider", "anthropic",
                    "--model", "m", "--command-json", quick(), "--squad-dir", squad,
                    "--mission-id", "m1", "--config", config)
    assert fired, "finish hook did not run"
    assert code != 0, out
    tree = trees / "m1" / "coder"
    assert not tree.exists()
    listing = git(repo, "worktree", "list", "--porcelain")
    assert str(tree.resolve()) not in listing and str(tree) not in listing
