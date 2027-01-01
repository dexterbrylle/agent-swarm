"""Regression tests for PR #1 fourth-review items RB, RP and PY.

Every item test fails on 97924d5. No real home, repo-root agentswarm.toml or agent CLI is used:
HOME and XDG_CONFIG_HOME are temp dirs, --config names a temp TOML, workers are fake python commands,
and the only credentials are synthetic.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from _helpers import git, make_repo, quick, run, sandbox, write_config  # noqa: F401
from _isolation import git_ceiling  # noqa: F401
from asw import cli, spawn
from asw.schema import EventType
from asw.store import LedgerStore


@pytest.fixture
def readonly_tree(tmp_path):
    locked: list[Path] = []

    def lock(path: Path, mode: int = 0o500) -> Path:
        os.chmod(path, mode)
        locked.append(path)
        return path

    yield lock
    for path in locked:
        if path.exists():
            os.chmod(path, 0o700)


def start_mission(capsys, tmp_path, repo, config):
    squad = tmp_path / "squad"
    code, out = run(capsys, "start", "obj", "--done", "d", "--base", repo, "--config", config,
                    "--squad-dir", squad, "--mission-id", "m1")
    assert code == 0, out
    return squad


# --- RB: failed-spawn rollback never deletes unsaved files --------------------------------------


def test_rb_failed_spawn_rollback_preserves_scratch_and_reports_created_path(tmp_path, capsys):
    repo = make_repo(tmp_path / "repo")
    real_trees = tmp_path / "real-trees"
    real_trees.mkdir()
    trees = tmp_path / "trees-link"
    trees.symlink_to(real_trees, target_is_directory=True)
    config = write_config(tmp_path, trees)
    squad = start_mission(capsys, tmp_path, repo, config)
    tree = trees / "m1" / "coder"
    hook = repo / ".git" / "hooks" / "post-checkout"
    hook.write_text(
        f"#!/bin/sh\nprintf 'scratch\\n' > {str(tree / 'scratch.txt')!r}\nexit 1\n",
        encoding="utf-8",
    )
    hook.chmod(0o755)

    code, out = run(capsys, "spawn", "coder", "do it", "--write", "--provider", "anthropic",
                    "--model", "m", "--command-json", quick(), "--squad-dir", squad,
                    "--mission-id", "m1", "--config", config)
    assert code != 0, out
    assert out["ok"] is False
    assert (tree / "scratch.txt").read_text(encoding="utf-8") == "scratch\n"
    message = out["message"]
    assert str(tree) in message, message
    assert str(real_trees / "m1" / "coder") not in message, message
    listing = git(repo, "worktree", "list", "--porcelain")
    assert str((real_trees / "m1" / "coder").resolve()) in listing


def test_rb_rollback_does_not_force_remove_after_content_snapshot(tmp_path, capsys, monkeypatch):
    repo = make_repo(tmp_path / "repo")
    real_trees = tmp_path / "real-trees"
    real_trees.mkdir()
    trees = tmp_path / "trees-link"
    trees.symlink_to(real_trees, target_is_directory=True)
    config = write_config(tmp_path, trees)
    squad = start_mission(capsys, tmp_path, repo, config)
    tree = trees / "m1" / "coder"

    real_content = cli._worktree_content
    created_after_snapshot = []

    def dirty_after_snapshot(path):
        result = real_content(path)
        if Path(path).resolve() == tree.resolve() and not created_after_snapshot:
            created_after_snapshot.append(True)
            (Path(path) / "concurrent.txt").write_text("keep me\n", encoding="utf-8")
        return result

    monkeypatch.setattr(cli, "_worktree_content", dirty_after_snapshot)
    monkeypatch.setattr(cli, "spawn_worker", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))

    code, out = run(capsys, "spawn", "coder", "do it", "--write", "--provider", "anthropic",
                    "--model", "m", "--command-json", quick(), "--squad-dir", squad,
                    "--mission-id", "m1", "--config", config)
    assert created_after_snapshot
    assert code != 0, out
    assert out["ok"] is False
    assert (tree / "concurrent.txt").read_text(encoding="utf-8") == "keep me\n"
    assert str(tree) in out["message"], out["message"]
    assert str(real_trees / "m1" / "coder") not in out["message"], out["message"]
    assert str((real_trees / "m1" / "coder").resolve()) in git(repo, "worktree", "list", "--porcelain")


def test_rb_prune_does_not_force_remove_after_content_snapshot(tmp_path, capsys, monkeypatch):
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

    real_content = cli._worktree_content
    created_after_snapshot = []

    def dirty_after_snapshot(path):
        result = real_content(path)
        if Path(path).resolve() == tree.resolve() and not created_after_snapshot:
            created_after_snapshot.append(True)
            (Path(path) / "concurrent.txt").write_text("keep me\n", encoding="utf-8")
        return result

    monkeypatch.setattr(cli, "_worktree_content", dirty_after_snapshot)
    code, aborted = run(capsys, "reap", "--abort", "--squad-dir", squad, "--mission-id", "m1")
    assert created_after_snapshot
    assert code == 0, aborted
    assert (tree / "concurrent.txt").read_text(encoding="utf-8") == "keep me\n"
    assert str(tree) not in aborted["pruned"]
    assert any(item["path"] == str(tree) for item in aborted["prune_skipped"]), aborted
    assert aborted["prune_errors"] == []
    assert str(tree.resolve()) in git(repo, "worktree", "list", "--porcelain")


def test_rb_prune_removes_disposable_bytecode_worktree(tmp_path, capsys):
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

    cache = tree / "pkg" / "__pycache__"
    cache.mkdir(parents=True)
    (cache / "generated.pyc").write_text("disposable\n", encoding="utf-8")
    pytest_cache = tree / ".pytest_cache" / "v" / "cache"
    pytest_cache.mkdir(parents=True)
    (pytest_cache / "nodeids").write_text("[]\n", encoding="utf-8")
    external = tmp_path / "external"
    external.mkdir()
    (external / "keep.txt").write_text("safe\n", encoding="utf-8")
    (tree / "__pycache__").symlink_to(external, target_is_directory=True)
    assert cli._worktree_content(tree) == (True, [])

    code, aborted = run(capsys, "reap", "--abort", "--squad-dir", squad, "--mission-id", "m1")
    assert code == 0, aborted
    assert str(tree) in aborted["pruned"], aborted
    assert aborted["prune_skipped"] == []
    assert aborted["prune_errors"] == []
    assert not tree.exists()
    assert str(tree.resolve()) not in git(repo, "worktree", "list", "--porcelain")
    assert (external / "keep.txt").read_text(encoding="utf-8") == "safe\n"


def test_rb_rollback_removes_disposable_bytecode_worktree(tmp_path, capsys):
    repo = make_repo(tmp_path / "repo")
    trees = tmp_path / "trees"
    config = write_config(tmp_path, trees)
    squad = start_mission(capsys, tmp_path, repo, config)
    tree = trees / "m1" / "coder"
    hook = repo / ".git" / "hooks" / "post-checkout"
    hook.write_text(
        f"#!/bin/sh\nmkdir -p {str(tree / '__pycache__')!r}\n"
        f"printf 'disposable\\n' > {str(tree / '__pycache__' / 'generated.pyc')!r}\nexit 1\n",
        encoding="utf-8",
    )
    hook.chmod(0o755)

    code, out = run(capsys, "spawn", "coder", "do it", "--write", "--provider", "anthropic",
                    "--model", "m", "--command-json", quick(), "--squad-dir", squad,
                    "--mission-id", "m1", "--config", config)
    assert code != 0, out
    assert out["ok"] is False
    assert not tree.exists()
    assert str(tree.resolve()) not in git(repo, "worktree", "list", "--porcelain")


# --- RP: reap reports raw-capture cleanup failures ----------------------------------------------


def capture_mission(tmp_path, roles: tuple[str, ...]):
    squad = tmp_path / "squad"
    store = LedgerStore.init(squad)
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    captures: dict[str, Path] = {}
    for index, role in enumerate(roles):
        log = squad / "m1" / "logs" / f"{role}-t{index}.log"
        capture = spawn.codex_capture_path_for(log)
        capture.parent.mkdir(parents=True)
        capture.write_text("synthetic raw output", encoding="utf-8")
        captures[role] = capture
        store.append("m1", EventType.WORKER_SPAWNING,
                     {"spawn_token": f"t{index}", "harness": "codex", "dispatch_mode": "headless"}, role)
        store.append("m1", EventType.WORKER_RUNNING,
                     {"spawn_token": f"t{index}", "pid": 0, "pgid": 0, "log_path": str(log),
                      "harness": "codex"}, role)
    return squad, captures


def assert_blocked(cleanup: dict, capture: Path) -> None:
    assert cleanup["discarded"] is False
    assert any(str(capture.parent) in str(item) for item in cleanup["remaining"])
    assert cleanup["error"]
    assert capture.is_file()


def test_rp_reap_role_reports_blocked_capture_and_retries(tmp_path, capsys, readonly_tree):
    squad, captures = capture_mission(tmp_path, ("coder",))
    capture = captures["coder"]
    readonly_tree(capture.parent)
    code, out = run(capsys, "reap", "--role", "coder", "--squad-dir", squad, "--mission-id", "m1")
    assert code in (0, 1, 2)
    assert_blocked(out["capture_cleanup"], capture)
    os.chmod(capture.parent, 0o700)
    code, out = run(capsys, "reap", "--role", "coder", "--squad-dir", squad, "--mission-id", "m1")
    assert code == 0, out
    assert out["capture_cleanup"]["discarded"] is True
    assert not capture.parent.exists()


def test_rp_reap_abort_reports_blocked_capture_and_later_reap_role_retries(
        tmp_path, capsys, readonly_tree):
    squad, captures = capture_mission(tmp_path, ("coder",))
    capture = captures["coder"]
    readonly_tree(capture.parent)
    code, out = run(capsys, "reap", "--abort", "--squad-dir", squad, "--mission-id", "m1")
    assert code in (0, 1, 2)
    assert_blocked(out["capture_cleanup"], capture)
    os.chmod(capture.parent, 0o700)
    code, out = run(capsys, "reap", "--role", "coder", "--squad-dir", squad, "--mission-id", "m1")
    assert code == 0, out
    assert out["capture_cleanup"]["discarded"] is True
    assert not capture.parent.exists()


def test_rp_reap_winner_reports_blocked_capture_and_retries(tmp_path, capsys, readonly_tree):
    squad, captures = capture_mission(tmp_path, ("winner", "loser"))
    capture = captures["loser"]
    readonly_tree(capture.parent)
    code, out = run(capsys, "reap", "--winner", "winner", "--squad-dir", squad,
                    "--mission-id", "m1")
    assert code in (0, 1, 2)
    assert_blocked(out["capture_cleanup"], capture)
    os.chmod(capture.parent, 0o700)
    code, out = run(capsys, "reap", "--winner", "winner", "--squad-dir", squad,
                    "--mission-id", "m1")
    assert code == 0, out
    assert out["capture_cleanup"]["discarded"] is True
    assert not capture.parent.exists()


@pytest.mark.parametrize("mode", ["reap_role", "reap_abort", "reap_winner", "collect", "finish"])
def test_rp_nonsearchable_parent_still_lists_capture_in_remaining(tmp_path, capsys, readonly_tree, mode):
    roles = ("winner", "loser") if mode == "reap_winner" else ("coder",)
    squad, captures = capture_mission(tmp_path, roles)
    target_role = "loser" if mode == "reap_winner" else "coder"
    capture = captures[target_role]
    if mode == "reap_winner":
        # Only the target capture sits under a non-searchable directory; winner's capture is removed.
        winner_capture = captures["winner"]
        winner_capture.unlink()
        winner_capture.parent.rmdir()
    if mode == "finish":
        code, collected = run(capsys, "collect", target_role, "--fail", "done",
                              "--squad-dir", squad, "--mission-id", "m1")
        assert code == 0, collected
        # Re-create the capture so finish has to discard it while the parent lacks search permission.
        capture.parent.mkdir(parents=True, exist_ok=True)
        capture.write_text("synthetic raw output", encoding="utf-8")

    logs_dir = capture.parent.parent
    readonly_tree(logs_dir, mode=0o600)
    assert not os.path.lexists(capture.parent)

    argv = {
        "reap_role": ("reap", "--role", "coder"),
        "reap_abort": ("reap", "--abort"),
        "reap_winner": ("reap", "--winner", "winner"),
        "collect": ("collect", "coder", "--fail", "done"),
        "finish": ("finish",),
    }[mode]
    code, out = run(capsys, *argv, "--squad-dir", squad, "--mission-id", "m1")
    assert code in (0, 1, 2)
    cleanup = out["capture_cleanup"]
    assert cleanup["discarded"] is False
    assert cleanup["remaining"] == [str(capture.parent)], cleanup
    assert cleanup["error"]

    os.chmod(logs_dir, 0o700)
    assert capture.is_file()
    retry_argv = ("reap", "--role", "coder") if mode == "reap_abort" else argv
    code, retried = run(capsys, *retry_argv, "--squad-dir", squad, "--mission-id", "m1")
    assert code == 0, retried
    if mode == "collect":
        assert "capture_cleanup" not in retried
    else:
        assert retried["capture_cleanup"]["discarded"] is True
    assert not capture.parent.exists()


def test_rp_remaining_keeps_only_unconfirmed_captures_when_other_already_gone(tmp_path):
    squad, captures = capture_mission(tmp_path, ("gone", "blocked"))
    gone_capture = captures["gone"]
    gone_capture.unlink()
    gone_capture.parent.rmdir()
    blocked_capture = captures["blocked"]
    blocked_parent = tmp_path / "isolated_logs"
    blocked_parent.mkdir()
    blocked_dir = blocked_parent / blocked_capture.parent.name
    blocked_capture.parent.rename(blocked_dir)
    store = LedgerStore(squad)
    store.append("m1", EventType.WORKER_RUNNING,
                 {"spawn_token": "t1b", "pid": 0, "pgid": 0,
                  "log_path": str(blocked_parent / "blocked-t1.log"), "harness": "codex"}, "blocked")
    os.chmod(blocked_parent, 0o600)
    try:
        cleanup = cli._capture_cleanup(store.events("m1"))
    finally:
        os.chmod(blocked_parent, 0o700)
    assert cleanup["discarded"] is False
    assert cleanup["remaining"] == [str(blocked_dir)], cleanup
    assert str(gone_capture.parent) not in cleanup["remaining"]


def test_rp_remaining_never_empty_when_discard_fails_with_lexists_false(tmp_path, monkeypatch):
    squad, captures = capture_mission(tmp_path, ("coder",))
    capture = captures["coder"]
    events = LedgerStore(squad).events("m1")
    monkeypatch.setattr(cli, "discard_captures", lambda *a, **kw: False)
    monkeypatch.setattr(cli.os.path, "lexists", lambda *a, **kw: False)
    cleanup = cli._capture_cleanup(events, ["coder"])
    assert cleanup["discarded"] is False
    assert cleanup["remaining"] == [str(capture.parent)], cleanup


def test_rp_reap_role_keeps_newer_launch_capture_after_respawn(tmp_path, capsys, monkeypatch):
    squad = tmp_path / "squad"
    store = LedgerStore.init(squad)
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    old_log = squad / "m1" / "logs" / "coder-old.log"
    old_capture = spawn.codex_capture_path_for(old_log)
    old_capture.parent.mkdir(parents=True)
    old_capture.write_text("old launch evidence", encoding="utf-8")
    store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "old"}, "coder")
    store.append("m1", EventType.WORKER_RUNNING, {
        "spawn_token": "old", "pid": 0, "pgid": 0, "log_path": str(old_log), "harness": "codex",
    }, "coder")

    new_log = squad / "m1" / "logs" / "coder-new.log"
    new_capture = spawn.codex_capture_path_for(new_log)

    def reap_then_respawn(*_args, **_kwargs):
        store.append("m1", EventType.WORKER_REAP, {"reason": "done"}, "coder")
        store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "new"}, "coder")
        store.append("m1", EventType.WORKER_RUNNING, {
            "spawn_token": "new", "pid": 12345, "pgid": 12345,
            "log_path": str(new_log), "pid_start": "synthetic",
        }, "coder")
        new_capture.parent.mkdir(parents=True, exist_ok=True)
        new_capture.write_text("new launch evidence", encoding="utf-8")

    monkeypatch.setattr(cli, "reap_worker", reap_then_respawn)
    monkeypatch.setattr(spawn, "owns_group", lambda *a, **kw: False)
    code, out = run(capsys, "reap", "--role", "coder", "--squad-dir", squad, "--mission-id", "m1")
    assert code == 0, out
    assert out["capture_cleanup"]["discarded"] is True
    assert not old_capture.parent.exists()
    assert new_capture.is_file()


def test_rp_reap_role_without_prior_running_keeps_newer_launch_capture(tmp_path, capsys, monkeypatch):
    squad = tmp_path / "squad"
    store = LedgerStore.init(squad)
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "old"}, "coder")

    new_log = squad / "m1" / "logs" / "coder-new.log"
    new_capture = spawn.codex_capture_path_for(new_log)

    def reap_then_respawn(*_args, **_kwargs):
        store.append("m1", EventType.WORKER_REAP, {"reason": "done"}, "coder")
        store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "new"}, "coder")
        store.append("m1", EventType.WORKER_RUNNING, {
            "spawn_token": "new", "pid": 12345, "pgid": 12345,
            "log_path": str(new_log), "pid_start": "synthetic",
        }, "coder")
        new_capture.parent.mkdir(parents=True, exist_ok=True)
        new_capture.write_text("new launch evidence", encoding="utf-8")

    monkeypatch.setattr(cli, "reap_worker", reap_then_respawn)
    monkeypatch.setattr(spawn, "owns_group", lambda *a, **kw: False)
    code, out = run(capsys, "reap", "--role", "coder", "--squad-dir", squad, "--mission-id", "m1")
    assert code == 0, out
    assert out["capture_cleanup"]["discarded"] is True
    assert new_capture.is_file()


def test_rp_reap_winner_keeps_newer_launch_capture(tmp_path, capsys, monkeypatch):
    squad, captures = capture_mission(tmp_path, ("winner", "loser"))
    store = LedgerStore(squad)
    winner_capture = captures["winner"]
    old_loser_capture = captures["loser"]
    new_log = squad / "m1" / "logs" / "loser-new.log"
    new_capture = spawn.codex_capture_path_for(new_log)

    def reap_then_respawn(*_args, **_kwargs):
        store.append("m1", EventType.WORKER_REAP, {"reason": "race_loser"}, "loser")
        store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "new"}, "loser")
        store.append("m1", EventType.WORKER_RUNNING, {
            "spawn_token": "new", "pid": 12345, "pgid": 12345,
            "log_path": str(new_log), "pid_start": "synthetic",
        }, "loser")
        new_capture.parent.mkdir(parents=True, exist_ok=True)
        new_capture.write_text("new launch evidence", encoding="utf-8")

    monkeypatch.setattr(cli, "reap_worker", reap_then_respawn)
    monkeypatch.setattr(spawn, "owns_group", lambda *a, **kw: False)
    code, out = run(capsys, "reap", "--winner", "winner", "--squad-dir", squad, "--mission-id", "m1")
    assert code == 0, out
    assert out["capture_cleanup"]["discarded"] is True
    assert not old_loser_capture.parent.exists()
    assert winner_capture.is_file()
    assert new_capture.is_file()


def test_rp_reap_abort_does_not_reread_newer_launch_after_settlement(tmp_path, capsys, monkeypatch):
    squad, captures = capture_mission(tmp_path, ("coder",))
    store = LedgerStore(squad)
    old_capture = captures["coder"]
    new_log = squad / "m1" / "logs" / "coder-new.log"
    new_capture = spawn.codex_capture_path_for(new_log)
    real_clear_current = cli._clear_current

    def clear_then_spawn(squad_dir, mission_id):
        real_clear_current(squad_dir, mission_id)
        store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "new"}, "coder")
        store.append("m1", EventType.WORKER_RUNNING, {
            "spawn_token": "new", "pid": 12345, "pgid": 12345,
            "log_path": str(new_log), "pid_start": "synthetic",
        }, "coder")
        new_capture.parent.mkdir(parents=True, exist_ok=True)
        new_capture.write_text("new launch evidence", encoding="utf-8")

    monkeypatch.setattr(cli, "_clear_current", clear_then_spawn)
    monkeypatch.setattr(spawn, "owns_group", lambda *a, **kw: False)
    code, out = run(capsys, "reap", "--abort", "--squad-dir", squad, "--mission-id", "m1")
    assert code == 0, out
    assert out["capture_cleanup"]["discarded"] is True
    assert not old_capture.parent.exists()
    assert new_capture.is_file()
