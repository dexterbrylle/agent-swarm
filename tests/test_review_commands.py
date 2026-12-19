"""Regression tests for the command hardening: worktrees, abort/current races, collection and start paths."""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, herdr, spawn
from asw.fsutil import fix_permissions
from asw.schema import EventType
from asw.spawn import mission_state
from asw.store import LedgerStore
from test_spawn_and_invariants import FakeHerdr

REPO = Path(__file__).resolve().parents[1]
PYTHONPATH = str(Path(cli.__file__).resolve().parents[1])


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(repo), *args],
        check=True, capture_output=True, text=True,
    )
    return done.stdout.strip()


def make_repo(path: Path) -> Path:
    path.mkdir()
    git(path, "init", "-q")
    (path / "a.txt").write_text("hello\n", encoding="utf-8")
    git(path, "add", ".")
    git(path, "commit", "-qm", "init")
    return path


def write_config(tmp_path: Path, worktree_root: Path) -> Path:
    domains = "".join((REPO / "agentswarm.toml").read_text(encoding="utf-8").partition("\n[domains.")[1:])
    config = tmp_path / "agentswarm.toml"
    config.write_text(
        f'[runtime]\nworktree_root = "{worktree_root}"\n'
        '[roles.worker]\nprovider_family = "openai"\nmodel = "m"\n' + domains,
        encoding="utf-8",
    )
    return config


def start(repo: Path, config: Path, squad: Path, *extra: str) -> int:
    return cli.main(["start", "obj", "--done", "d", "--base", str(repo), "--config", str(config),
                     "--squad-dir", str(squad), "--mission-id", "m1", *extra])


def run_json(capsys, *argv: str) -> tuple[int, dict]:
    code = cli.main([str(arg) for arg in argv])
    return code, json.loads(capsys.readouterr().out)


# --- ignored files and worktrees --------------------------------------------


def test_leftover_worktree_keeps_ignored_and_untracked_content_but_not_caches(tmp_path, capsys):
    repo = make_repo(tmp_path / "repo")
    (repo / ".gitignore").write_text("private.cfg\n", encoding="utf-8")
    git(repo, "add", ".gitignore")
    git(repo, "commit", "-qm", "ignore")
    trees = tmp_path / "trees"
    config = write_config(tmp_path, trees)
    squad = tmp_path / "squad"
    assert start(repo, config, squad) == 0
    capsys.readouterr()

    tree = trees / "m1" / "w1"
    git(repo, "worktree", "add", "-q", "-b", "m1/w1", str(tree), "HEAD")
    precious = tree / "private.cfg"
    precious.write_text("keep me\n", encoding="utf-8")
    code, out = run_json(
        capsys, "spawn", "w1", "slice", "--write", "--mission-id", "m1", "--squad-dir", squad,
        "--command-json", '["/bin/echo", "hi"]',
    )
    assert precious.exists() and precious.read_text() == "keep me\n"
    assert code != 0 and "private.cfg" in out["message"] and "--work-dir" in out["message"]

    # A leftover tree that only holds disposable caches is still replaced.
    (tree / "__pycache__").mkdir()
    (tree / "__pycache__" / "old.pyc").write_text("cache\n", encoding="utf-8")
    precious.unlink()
    code, out = run_json(
        capsys, "spawn", "w1", "slice", "--write", "--mission-id", "m1", "--squad-dir", squad,
        "--command-json", '["/bin/echo", "hi"]',
    )
    assert code == 0, out
    assert not (tree / "__pycache__" / "old.pyc").exists()


def test_abort_keeps_a_worktree_with_ignored_content(tmp_path, capsys):
    repo = make_repo(tmp_path / "repo")
    (repo / ".gitignore").write_text("private.cfg\n", encoding="utf-8")
    git(repo, "add", ".gitignore")
    git(repo, "commit", "-qm", "ignore")
    trees = tmp_path / "trees"
    config = write_config(tmp_path, trees)
    squad = tmp_path / "squad"
    assert start(repo, config, squad) == 0
    capsys.readouterr()
    code, spawned = run_json(
        capsys, "spawn", "coder", "slice", "--write", "--mission-id", "m1", "--squad-dir", squad,
        "--command-json", json.dumps([sys.executable, "-c", "import time; time.sleep(60)"]),
    )
    assert code == 0, spawned
    tree = Path(spawned["work_dir"])
    precious = tree / "private.cfg"
    precious.write_text("keep me\n", encoding="utf-8")
    try:
        code, out = run_json(capsys, "reap", "--abort", "--mission-id", "m1", "--squad-dir", squad)
        assert code == 0, out
        assert precious.exists() and precious.read_text() == "keep me\n"
        assert str(tree) not in out["pruned"]
        assert any(item["path"] == str(tree) and "private.cfg" in item["reason"]
                   for item in out["prune_skipped"])
        assert out["prune_errors"] == []
    finally:
        if tree.exists():
            cli.main(["reap", "--abort", "--mission-id", "m1", "--squad-dir", str(squad)])


def test_finish_reports_a_worktree_kept_for_an_ignored_file(tmp_path, capsys):
    repo = make_repo(tmp_path / "repo")
    (repo / ".gitignore").write_text("private.cfg\n", encoding="utf-8")
    git(repo, "add", ".gitignore")
    git(repo, "commit", "-qm", "ignore")
    trees = tmp_path / "trees"
    config = write_config(tmp_path, trees)
    squad = tmp_path / "squad"
    assert start(repo, config, squad) == 0
    capsys.readouterr()
    code, spawned = run_json(
        capsys, "spawn", "coder", "slice", "--write", "--mission-id", "m1", "--squad-dir", squad,
        "--command-json", json.dumps([sys.executable, "-c", "import time; time.sleep(60)"]),
    )
    assert code == 0, spawned
    tree = Path(spawned["work_dir"])
    (tree / "private.cfg").write_text("keep me\n", encoding="utf-8")
    code, failed = run_json(capsys, "collect", "coder", "--fail", "done",
                            "--mission-id", "m1", "--squad-dir", squad)
    assert code == 0, failed
    code, out = run_json(capsys, "finish", "--mission-id", "m1", "--squad-dir", squad)
    assert code == 0, out
    assert (tree / "private.cfg").exists()
    assert str(tree) not in out["pruned"]
    assert any(item["path"] == str(tree) and "private.cfg" in item["reason"]
               for item in out["prune_skipped"])
    assert out["prune_errors"] == []


@pytest.mark.parametrize("case", ["modified", "staged", "renamed", "untracked", "ignored", "cache_only"])
def test_worktree_content_reads_porcelain_status_with_spaces(tmp_path, case):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "a file.txt").write_text("hello\n", encoding="utf-8")
    (repo / ".gitignore").write_text("ignored file.cfg\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "init")
    expected = {
        "modified": ["a file.txt"],
        "staged": ["a file.txt"],
        "renamed": ["b file.txt"],
        "untracked": ["new file.txt"],
        "ignored": ["ignored file.cfg"],
        "cache_only": [],
    }[case]
    if case in ("modified", "staged"):
        (repo / "a file.txt").write_text("changed\n", encoding="utf-8")
        if case == "staged":
            git(repo, "add", "a file.txt")
    elif case == "renamed":
        git(repo, "mv", "a file.txt", "b file.txt")
    elif case == "untracked":
        (repo / "new file.txt").write_text("new\n", encoding="utf-8")
    elif case == "ignored":
        (repo / "ignored file.cfg").write_text("secret\n", encoding="utf-8")
    else:
        (repo / "__pycache__").mkdir()
        (repo / "__pycache__" / "cache file.pyc").write_bytes(b"cache")
    ok, kept = cli._worktree_content(repo)
    assert ok is True and kept == expected


def test_doctor_recognizes_every_asw_name_after_a_real_mission(tmp_path, capsys):
    repo = make_repo(tmp_path / "repo")
    trees = tmp_path / "trees"
    config = write_config(tmp_path, trees)
    squad = tmp_path / "squad"
    assert start(repo, config, squad) == 0
    capsys.readouterr()
    code, spawned = run_json(
        capsys, "spawn", "coder", "slice", "--write", "--mission-id", "m1", "--squad-dir", squad,
        "--command-json", json.dumps([sys.executable, "-c", "import time; time.sleep(60)"]),
    )
    assert code == 0, spawned
    code, failed = run_json(capsys, "collect", "coder", "--fail", "done",
                            "--mission-id", "m1", "--squad-dir", squad)
    assert code == 0, failed
    code, aborted = run_json(capsys, "reap", "--abort", "--mission-id", "m1", "--squad-dir", squad)
    assert code == 0, aborted
    assert (squad / ".current.lock").exists()
    report = fix_permissions(squad)
    assert report["complete"] is True and report["ok"] is True
    assert report["skipped"] == [] and report["failures"] == []


def test_amend_emits_after_the_write_transaction_is_released(tmp_path, capsys, monkeypatch):
    repo = make_repo(tmp_path / "repo")
    trees = tmp_path / "trees"
    config = write_config(tmp_path, trees)
    squad = tmp_path / "squad"
    assert start(repo, config, squad) == 0
    capsys.readouterr()
    amend = ["start", "--amend", "--mission-id", "m1", "--squad-dir", str(squad),
             "--config", str(config), "--check", "docs"]
    assert run_json(capsys, *amend)[0] == 0
    real_emit = cli._emit

    def emit_while_committing(payload):
        conn = sqlite3.connect(squad / "ledger.db", isolation_level=None, timeout=0)
        try:
            conn.execute("PRAGMA busy_timeout=0")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO events (mission_id, event_type, role, timestamp, payload_json) VALUES (?, ?, ?, ?, ?)",
                ("m1", EventType.DECISION.value, None, "2026-01-01T00:00:00Z", "{}"),
            )
            conn.execute("COMMIT")
        finally:
            conn.close()
        real_emit(payload)

    monkeypatch.setattr(cli, "_emit", emit_while_committing)
    code, out = run_json(capsys, *amend)
    assert code == 0 and out["already_applied"] is True


# --- abort races and locked worktrees ---------------------------------------


def _alive(pid: int) -> bool:
    if not pid:
        return False
    return spawn.is_pid_alive(pid)


def _kill(pid: int) -> None:
    if not pid:
        return
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    child = spawn._CHILDREN.get(pid)
    if child is not None:
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def test_abort_reaps_a_worker_spawned_while_it_was_reaping(tmp_path, capsys, monkeypatch):
    repo = make_repo(tmp_path / "repo")
    trees = tmp_path / "trees"
    config = write_config(tmp_path, trees)
    squad = tmp_path / "squad"
    assert start(repo, config, squad) == 0
    capsys.readouterr()
    code, first = run_json(
        capsys, "spawn", "a", "slice", "--write", "--mission-id", "m1", "--squad-dir", squad,
        "--command-json", json.dumps([sys.executable, "-c", "import time; time.sleep(60)"]),
    )
    assert code == 0, first
    pid_file = tmp_path / "pid_b"
    argv_b = [sys.executable, "-c",
              f"import os, time; open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(60)"]
    spawned = []
    real_reap = cli.reap_worker

    def reap_and_spawn(*args, **kwargs):
        if not spawned:
            spawned.append(True)
            code_b, out_b = run_json(
                capsys, "spawn", "b", "slice", "--write", "--mission-id", "m1", "--squad-dir", squad,
                "--command-json", json.dumps(argv_b),
            )
            assert code_b == 0, out_b
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not (pid_file.exists() and pid_file.read_text().strip()):
                time.sleep(0.02)
        return real_reap(*args, **kwargs)

    monkeypatch.setattr(cli, "reap_worker", reap_and_spawn)
    pid_b = 0
    try:
        code, out = run_json(capsys, "reap", "--abort", "--mission-id", "m1", "--squad-dir", squad)
        pid_b = int(pid_file.read_text().strip()) if pid_file.exists() and pid_file.read_text().strip() else 0
        assert code == 0, out
        assert not _alive(pid_b), f"worker b (pid={pid_b}) survived abort"
        assert cli.read_current(squad) is None
    finally:
        _kill(pid_b)
        _kill(first["spawn"]["pid"])


def test_abort_reports_a_locked_worktree_and_keeps_current(tmp_path, capsys):
    repo = make_repo(tmp_path / "repo")
    trees = tmp_path / "trees"
    config = write_config(tmp_path, trees)
    squad = tmp_path / "squad"
    assert start(repo, config, squad) == 0
    capsys.readouterr()
    code, spawned = run_json(
        capsys, "spawn", "coder", "slice", "--write", "--mission-id", "m1", "--squad-dir", squad,
        "--command-json", json.dumps([sys.executable, "-c", "import time; time.sleep(60)"]),
    )
    assert code == 0, spawned
    lock = squad / "m1" / ".worktree-coder.lock"
    script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from asw.ownership import exclusive\n"
        "with exclusive(Path(sys.argv[1]), 'busy', wait=True):\n"
        "    print('locked', flush=True)\n"
        "    sys.stdin.readline()\n"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", script, str(lock)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        env={**os.environ, "PYTHONPATH": PYTHONPATH, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    try:
        assert holder.stdout.readline() == "locked\n"
        code, out = run_json(capsys, "reap", "--abort", "--mission-id", "m1", "--squad-dir", squad)
        assert code != 0 and "worktree" in out["message"].lower() and str(trees / "m1" / "coder") in out["message"]
        assert cli.read_current(squad) == "m1"
    finally:
        holder.stdin.write("\n")
        holder.stdin.flush()
        holder.wait(timeout=10)
        _kill(spawned["spawn"]["pid"])
        cli.main(["reap", "--abort", "--mission-id", "m1", "--squad-dir", str(squad)])
        capsys.readouterr()


# --- current pointer race and path safety -----------------------------------


def test_clear_current_does_not_remove_a_pointer_written_meanwhile(tmp_path, monkeypatch):
    squad = tmp_path / "squad"
    squad.mkdir()
    cli._write_current(squad, "m1")
    original = cli.read_current
    swapped = []

    def interleaved_read(directory):
        value = original(directory)
        if not swapped:
            swapped.append(True)
            cli._write_current(directory, "m2")
        return value

    monkeypatch.setattr(cli, "read_current", interleaved_read)
    assert cli._clear_current(squad, "m1") is False
    assert original(squad) == "m2"


def test_start_refuses_a_symlinked_mission_worktree_directory(tmp_path):
    repo = make_repo(tmp_path / "repo")
    trees = tmp_path / "trees"
    trees.mkdir()
    config = write_config(tmp_path, trees)
    outside = tmp_path / "outside"
    outside.mkdir()
    (trees / "m1").symlink_to(outside)
    code = cli.main(["start", "obj", "--done", "d", "--base", str(repo), "--config", str(config),
                     "--squad-dir", str(tmp_path / "squad"), "--mission-id", "m1"])
    assert code != 0
    assert not (outside / "base").exists()


def test_start_does_not_hang_on_a_fifo_current(tmp_path):
    squad = tmp_path / ".agent-swarm"
    squad.mkdir()
    os.mkfifo(squad / "current")
    timed_out = False
    try:
        subprocess.run(
            [sys.executable, "-m", "asw.cli", "start", "obj", "--done", "d", "--mission-id", "m1",
             "--squad-dir", str(squad)],
            cwd=tmp_path, env={**os.environ, "PYTHONPATH": PYTHONPATH, "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True, text=True, timeout=5,
        )
    except subprocess.TimeoutExpired:
        timed_out = True
    assert not timed_out, "asw start hung on a FIFO at current"


# --- collect retry and single JSON output -----------------------------------


class _FlakyKill:
    def __init__(self, fake: FakeHerdr) -> None:
        self.fake = fake
        self.fail_kill = True

    def __call__(self, cmd, **kwargs):
        if len(cmd) >= 2 and cmd[1] == "kill" and self.fail_kill:
            return subprocess.CompletedProcess(cmd, 1, "", "herdr daemon busy")
        return self.fake(cmd, **kwargs)


def _spawn_herdr(repo: Path, squad: Path, capsys) -> None:
    code, out = run_json(
        capsys, "spawn", "a", "slice", "--dispatch", "herdr-core", "--command-json", '["prog"]',
        "--work-dir", repo, "--mission-id", "m1", "--squad-dir", squad,
    )
    assert code == 0, out


@pytest.mark.parametrize("mode", ["fail", "result"])
def test_collect_retries_cleanup_after_a_reported_herdr_error(tmp_path, capsys, monkeypatch, mode):
    repo = make_repo(tmp_path / "repo")
    trees = tmp_path / "trees"
    config = write_config(tmp_path, trees)
    squad = tmp_path / "squad"
    assert start(repo, config, squad) == 0
    capsys.readouterr()
    fake = FakeHerdr()
    flaky = _FlakyKill(fake)
    monkeypatch.setattr(herdr, "is_herdr_core_available", lambda env=None: True)
    monkeypatch.setattr(herdr, "_RUNNER", flaky)
    _spawn_herdr(repo, squad, capsys)
    argv = (["collect", "a", "--fail", "manual-stop"] if mode == "fail"
            else ["collect", "a", "--result-file", str(_result_file(tmp_path, "a"))])
    code1, out1 = run_json(capsys, *argv, "--mission-id", "m1", "--squad-dir", squad)
    state1 = mission_state(LedgerStore(squad).events("m1")).workers["a"]["state"]
    flags = [s for s in fake.terminals]
    assert code1 != 0 and out1["ok"] is False and flags
    assert out1["herdr_cleanup"]["error"] and state1 == ("FAILED" if mode == "fail" else "COMPLETED")
    flaky.fail_kill = False
    code2, out2 = run_json(capsys, *argv, "--mission-id", "m1", "--squad-dir", squad)
    assert code2 == 0 and out2["ok"] is True
    assert not fake.terminals, f"terminal survived retry: {out2}"
    assert out2["event"] is None
    kinds = [e.event_type for e in LedgerStore(squad).events("m1") if e.role == "a"]
    assert kinds.count(EventType.WORKER_FAIL if mode == "fail" else EventType.WORKER_COMPLETE) == 1


def _result_file(tmp_path: Path, role: str) -> Path:
    path = tmp_path / f"{role}.json"
    path.write_text(json.dumps({"role": role, "status": "PASS", "summary": "s"}), encoding="utf-8")
    return path


def _plain_mission(tmp_path: Path) -> Path:
    squad = tmp_path / "squad"
    store = LedgerStore.init(squad)
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    return squad


def _parse_one_json(text: str) -> dict:
    decoder = json.JSONDecoder()
    value, end = decoder.raw_decode(text.strip())
    assert not text.strip()[end:].strip(), f"more than one JSON document: {text!r}"
    return value


@pytest.mark.parametrize("command", ["collect-fail", "collect-result", "reap-role", "reap-abort"])
def test_state_changing_commands_emit_one_json_when_cleanup_fails(tmp_path, capsys, monkeypatch, command):
    squad = _plain_mission(tmp_path)
    store = LedgerStore(squad)
    if command in ("collect-result", "reap-role"):
        store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "t"}, "coder")
        store.append("m1", EventType.WORKER_RUNNING,
                     {"pid": 40001, "pgid": 40001, "pid_start": "recorded", "spawn_token": "t"}, "coder")

    def broken(*args, **kwargs):
        raise RuntimeError("cleanup failed")

    monkeypatch.setattr(cli, "end_processes", broken, raising=False)
    monkeypatch.setattr(spawn, "end_processes", broken, raising=False)
    monkeypatch.setattr(cli, "live_processes", lambda *a, **k: [], raising=False)
    monkeypatch.setattr(spawn, "owns_group", lambda *a, **k: False, raising=False)
    if command == "collect-fail":
        argv = ["collect", "coder", "--fail", "stop"]
    elif command == "collect-result":
        argv = ["collect", "coder", "--result-file", str(_result_file(tmp_path, "coder"))]
    elif command == "reap-role":
        argv = ["reap", "--role", "coder"]
    else:
        argv = ["reap", "--abort"]
    code = cli.main([*argv, "--mission-id", "m1", "--squad-dir", str(squad)])
    out = _parse_one_json(capsys.readouterr().out)
    assert isinstance(out, dict) and code != 0
    if command == "collect-result":
        assert mission_state(store.events("m1")).workers["coder"]["state"] == "COMPLETED"
