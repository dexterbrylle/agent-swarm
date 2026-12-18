"""Regression tests for the PR #1 review items P1B, P1C, P1E, P2P and CI.

Every test fails on e0754ed. Nothing here reads the real home, the repo's agentswarm.toml or a real
agent CLI: HOME and XDG_CONFIG_HOME are temp dirs, ``--config`` names a temp TOML, workers are fake
python commands, and the only secrets are built at run time.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli
from asw import spawn as spawn_module
from asw.fsutil import fix_permissions, scan_permissions
from asw.schema import EventType
from asw.spawn import mission_state
from asw.store import LedgerStore

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch):
    for name, sub in (("HOME", "home"), ("XDG_CONFIG_HOME", "xdg")):
        (tmp_path / sub).mkdir()
        monkeypatch.setenv(name, str(tmp_path / sub))
    monkeypatch.delenv("HC_TERMINAL_SOCKET", raising=False)


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "asw.toml"
    path.write_text(
        f'[runtime]\nworktree_root = "{tmp_path / "wt"}"\n'
        '[domains.codebase_readonly]\nread_only = true\ncapabilities = ["read", "search"]\n'
        '[domains.codebase_write]\nread_only = false\ncapabilities = ["read", "search", "write_owned_source"]\n'
    )
    return path


def asw(capsys, *argv):
    code = cli.main([str(a) for a in argv])
    out = capsys.readouterr().out
    return code, json.loads(out) if out.strip() else None


def git(repo, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
               GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
    done = subprocess.run(["git", "-C", str(repo), *args], env=env, check=True, capture_output=True, text=True)
    return done.stdout.strip()


def quick(script="pass"):
    return json.dumps([sys.executable, "-c", script])


def start(capsys, tmp_path, config, base):
    flags = ["--mission-id", "m1", "--squad-dir", str(tmp_path / "squad")]
    code, out = asw(capsys, "start", "obj", *flags, "--done", "d", "--base", base, "--config", config)
    assert code == 0, out
    return LedgerStore(tmp_path / "squad"), flags


def spawn(capsys, flags, config, role, *extra, script="pass"):
    return asw(capsys, "spawn", *flags, role, "do it", "--config", config, "--command-json", quick(script),
               "--provider", extra[0] if extra else "anthropic", "--model", "m", *extra[1:])


def state(store):
    return mission_state(store.events("m1"))


# --- P1E: worktree cleanup never discards tracked changes --------------------------------------


@pytest.fixture
def cache_repo(tmp_path):
    repo = tmp_path / "repo"
    (repo / "pkg" / "__pycache__").mkdir(parents=True)
    (repo / "pkg" / "__pycache__" / "mod.pyc").write_text("compiled\n")
    (repo / "pkg" / "__pycache__" / "other.pyc").write_text("other\n")
    (repo / "pkg" / "code.py").write_text("x = 1\n")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-f", ".")
    git(repo, "commit", "-q", "-m", "base")
    return repo


def _change(repo, how):
    cached = repo / "pkg" / "__pycache__"
    if how == "modified":
        (cached / "mod.pyc").write_text("changed\n")
    elif how == "staged":
        (cached / "mod.pyc").write_text("changed\n")
        git(repo, "add", "-f", "pkg/__pycache__/mod.pyc")
    elif how == "deleted":
        (cached / "mod.pyc").unlink()
    elif how == "staged-deleted":
        git(repo, "rm", "-q", "pkg/__pycache__/mod.pyc")
    elif how == "renamed":
        git(repo, "mv", "-f", "pkg/__pycache__/mod.pyc", "pkg/__pycache__/moved.pyc")
    elif how == "renamed-out":
        git(repo, "mv", "-f", "pkg/__pycache__/mod.pyc", "pkg/moved.txt")


@pytest.mark.parametrize("how", ["modified", "staged", "deleted", "staged-deleted", "renamed", "renamed-out"])
def test_p1e_a_tracked_change_in_a_cache_directory_is_kept(cache_repo, how):
    _change(cache_repo, how)
    ok, kept = cli._worktree_content(cache_repo)
    assert ok and kept, how


def test_p1e_untracked_and_ignored_cache_files_stay_disposable(cache_repo):
    (cache_repo / ".gitignore").write_text(".pytest_cache/\n")
    git(cache_repo, "add", ".gitignore")
    git(cache_repo, "commit", "-q", "-m", "ignore")
    (cache_repo / "pkg" / "__pycache__" / "new.pyc").write_text("fresh\n")  # untracked
    (cache_repo / ".pytest_cache").mkdir()
    (cache_repo / ".pytest_cache" / "v").write_text("1\n")  # ignored
    assert cli._worktree_content(cache_repo) == (True, [])
    (cache_repo / "pkg" / "scratch.txt").write_text("keep\n")  # outside a cache: still kept
    assert cli._worktree_content(cache_repo) == (True, ["pkg/scratch.txt"])


def test_p1e_prune_keeps_a_worktree_with_a_tracked_cache_change(tmp_path, config, capsys, cache_repo):
    store, flags = start(capsys, tmp_path, config, cache_repo)
    code, out = spawn(capsys, flags, config, "coder", "anthropic", "--write")
    assert code == 0, out
    work = Path(out["work_dir"])
    tracked = work / "pkg" / "__pycache__" / "mod.pyc"
    assert tracked.is_file()
    for _ in range(100):  # the fake worker exits at once; collect it so the role is not active
        if asw(capsys, "collect", *flags, "coder", "--fail", "done")[0] == 0:
            break
    tracked.write_text("edited by the worker\n")
    result = cli._prune_worktrees(store, "m1")
    assert work.is_dir() and tracked.read_text() == "edited by the worker\n"
    assert str(work) not in result.removed and any(item["path"] == str(work) for item in result.skipped), \
        (result.removed, result.skipped, result.errors)


# --- P2P: permission remediation matches the README --------------------------------------------


def test_p2p_a_database_free_directory_is_never_fixed(tmp_path):
    squad = tmp_path / ".agent-swarm"
    squad.mkdir(mode=0o755)
    for name, text in ((".gitignore", "*\n"), ("current", "some-mission\n")):
        (squad / name).write_text(text)
        (squad / name).chmod(0o644)
    squad.chmod(0o755)
    with pytest.raises(ValueError):
        fix_permissions(squad)
    assert squad.stat().st_mode & 0o777 == 0o755 and (squad / "current").stat().st_mode & 0o777 == 0o644
    report = scan_permissions(squad)
    assert report["complete"] is False and report["insecure"] == 0


def test_p2p_the_readme_states_the_ledger_db_requirement():
    text = (REPO / "README.md").read_text()
    assert "the directory must hold a real asw `ledger.db`" in text
    assert "a directory without one is refused" in text


def test_p2p_a_real_ledger_is_still_fixed(tmp_path):
    squad = tmp_path / ".agent-swarm"
    store = LedgerStore.init(squad)
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    squad.chmod(0o755)
    assert fix_permissions(squad)["ok"] is True
    assert squad.stat().st_mode & 0o077 == 0


# --- CI ----------------------------------------------------------------------------------------


def test_ci_workflow_runs_the_suite_on_both_oses_with_uv():
    workflow = REPO / ".github" / "workflows" / "ci.yml"
    assert workflow.is_file()
    text = workflow.read_text()
    for needle in ("push:", "pull_request:", "ubuntu-latest", "macos-latest", "astral-sh/setup-uv",
                   "pytest", "examples/benchmark_verify.py --claims 512"):
        assert needle in text, needle
    assert "pyproject.toml" in text  # the Python version comes from the project file, not a literal
    assert "python-version-file" in text
    assert "PYTHONPATH" in text or "uv run" in text


# --- P1B: verification does not survive an intervening worker failure ---------------------------


CHECK = shlex.quote(sys.executable) + " -c " + shlex.quote("import os, sys; sys.exit(not os.path.exists('marker'))")


def _verified_claim_setup(capsys, tmp_path, config):
    base = tmp_path / "base"
    base.mkdir()
    store, flags = start(capsys, tmp_path, config, base)
    assert spawn(capsys, flags, config, "alice", "anthropic", "--work-dir", base)[0] == 0
    result = tmp_path / "alice.json"
    result.write_text(json.dumps({"role": "alice", "status": "PASS", "summary": "s", "claims": [
        {"claim_id": "c1", "summary": "ok", "verdict": "VERIFIED", "evidence": None}]}))
    code, out = asw(capsys, "collect", *flags, "alice", "--result-file", result)
    assert code == 0, out
    head = tmp_path / "head"
    head.mkdir()
    (head / "marker").write_text("fixed\n")
    return store, flags, ["--base-dir", base, "--head-dir", head]


@pytest.mark.parametrize("kind", [EventType.WORKER_FAIL, EventType.WORKER_REAP, EventType.WORKER_RUNNING])
def test_p1b_a_lifecycle_event_during_replay_blocks_the_verdict(tmp_path, config, capsys, monkeypatch, kind):
    store, flags, dirs = _verified_claim_setup(capsys, tmp_path, config)
    real = cli.replay_code_evidence

    def replay_then_fail(**kwargs):
        done = real(**kwargs)
        store.append("m1", kind, {"reason": "late"}, "alice")
        return done

    monkeypatch.setattr(cli, "replay_code_evidence", replay_then_fail)
    before = [e.event_type for e in store.events("m1")]
    code, out = asw(capsys, "verify", *flags, "alice", "c1", CHECK, *dirs)
    assert code != 0 and out["ok"] is False
    assert "worker changed" in out["message"]
    added = [e.event_type for e in store.events("m1")][len(before):]
    assert EventType.CLAIM_VERIFIED not in added


def test_p1b_the_basis_includes_the_roles_latest_lifecycle_sequence(tmp_path, config, capsys):
    store, flags, dirs = _verified_claim_setup(capsys, tmp_path, config)
    args = cli._build_parser().parse_args(
        ["verify", *flags, "alice", "c1", CHECK, *map(str, dirs)])
    first = cli._claim_basis(args, store.events("m1"))[1]
    store.append("m1", EventType.WORKER_FAIL, {"reason": "late"}, "alice")
    second = cli._claim_basis(args, store.events("m1"))[1]
    assert first != second
    store.append("m1", EventType.DECISION, {"what": "w", "why": "y", "result": "r"}, "bob")
    assert cli._claim_basis(args, store.events("m1"))[1] == second  # other roles' events do not matter


def test_p1b_an_unchanged_worker_still_verifies(tmp_path, config, capsys):
    store, flags, dirs = _verified_claim_setup(capsys, tmp_path, config)
    code, out = asw(capsys, "verify", *flags, "alice", "c1", CHECK, *dirs)
    assert code == 0 and out["replay"]["verdict"] == "VERIFIED"


# --- P1C: concurrent spawns cannot bypass vendor independence or share a slot -------------------


def _race(capsys, monkeypatch, tmp_path, config, flags, specs):
    """Run the given ``cmd_spawn`` argv lists in threads, all held at the point where the old code
    had already read its state, so each one decides on the same stale view."""
    gate = threading.Barrier(len(specs), timeout=20)
    real = cli._launch_limits

    def held(*args, **kwargs):
        try:
            gate.wait()
        except threading.BrokenBarrierError:
            pass
        return real(*args, **kwargs)

    monkeypatch.setattr(cli, "_launch_limits", held)
    codes = [None] * len(specs)
    outs: list[str] = [""] * len(specs)

    def run(index, argv):
        args = cli._build_parser().parse_args(argv)
        try:
            codes[index] = cli.cmd_spawn(args)
        except (ValueError, RuntimeError) as exc:
            codes[index], outs[index] = 2, str(exc)

    threads = [threading.Thread(target=run, args=(i, argv)) for i, argv in enumerate(specs)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    capsys.readouterr()
    return codes, outs


def _spawn_argv(flags, config, role, tmp_path, *extra):
    return ["spawn", *flags, role, "do it", "--config", str(config), "--command-json", quick("pass"),
            "--work-dir", str(tmp_path), *extra]


def test_p1c_two_concurrent_same_provider_author_and_reviewer_admit_exactly_one(
        tmp_path, config, capsys, monkeypatch):
    store, flags = start(capsys, tmp_path, config, tmp_path)
    specs = [
        _spawn_argv(flags, config, "coder", tmp_path, "--provider", "anthropic", "--model", "m"),
        _spawn_argv(flags, config, "judge", tmp_path, "--provider", "anthropic", "--model", "m"),
    ]
    codes, outs = _race(capsys, monkeypatch, tmp_path, config, flags, specs)
    assert sorted(codes) == [0, 2], (codes, outs)
    refused = outs[codes.index(2)]
    assert "different provider families" in refused
    assert len(state(store).workers) == 1


def test_p1c_two_concurrent_spawns_never_share_a_slot(tmp_path, config, capsys, monkeypatch):
    store, flags = start(capsys, tmp_path, config, tmp_path)
    slots: list[int] = []
    real_env = spawn_module.build_isolated_env

    def recording(mission_id, role, token, slot_index, base):
        slots.append(slot_index)
        return real_env(mission_id, role, token, slot_index, base)

    monkeypatch.setattr(spawn_module, "build_isolated_env", recording)
    specs = [_spawn_argv(flags, config, role, tmp_path, "--provider", "anthropic", "--model", "m")
             for role in ("coder-a", "coder-b")]
    codes, outs = _race(capsys, monkeypatch, tmp_path, config, flags, specs)
    assert codes == [0, 0], (codes, outs)
    assert len(slots) == 2 and len(set(slots)) == 2, slots
