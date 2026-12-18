"""Recovery and refusal at the filesystem boundaries of start and spawn."""

import json
import os
import select
import shutil
import sqlite3
import stat
import subprocess
import sys
from contextlib import ExitStack, closing
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, spawn, verify
from asw.schema import EventType
from asw.store import LedgerStore
from test_resource_ownership import git, project, worktrees  # noqa: F401


STOP_BEFORE_SCHEMA_COMMIT = """
import os
import sqlite3

connect = sqlite3.connect

class Connection(sqlite3.Connection):
    def execute(self, sql, *args):
        if sql == "COMMIT" and self.in_transaction:
            tables = super().execute("SELECT name FROM sqlite_master WHERE name = 'events'").fetchall()
            if tables == [('events',)]:
                os._exit(73)
        return super().execute(sql, *args)

def intercepted(*args, **kwargs):
    return connect(*args, factory=Connection, **kwargs)

sqlite3.connect = intercepted
"""

STOP_BEFORE_MISSION_RECORD = """
import os
from asw.schema import EventType
from asw.store import Transaction

append = Transaction.append

def intercepted(self, mission_id, event_type, *args, **kwargs):
    if event_type == EventType.MISSION_INIT:
        os._exit(73)
    return append(self, mission_id, event_type, *args, **kwargs)

Transaction.append = intercepted
"""

RUN_CLI = """
import sys
from asw.cli import main
raise SystemExit(main(sys.argv[1:]))
"""

WAIT_TO_REPAIR = r"""
import sqlite3
import sys

connect = sqlite3.connect
released = False

class Connection(sqlite3.Connection):
    def execute(self, sql, *args):
        global released
        if sql == "PRAGMA journal_mode=WAL" and not released:
            print("ready", flush=True)
            if sys.stdin.readline() != "go\n":
                sys.exit(74)
            released = True
        return super().execute(sql, *args)

def intercepted(*args, **kwargs):
    return connect(*args, factory=Connection, **kwargs)

sqlite3.connect = intercepted
"""


def start_args(project, *extra, mission="m1"):
    return ["start", "objective", "--done", "done", "--squad-dir", str(project / "squad"),
            "--mission-id", mission, "--config", str(project / "agentswarm.toml"), *extra]


def interpreter(script, args):
    # Keep child imports on the same revision, even though the fixture changes cwd.
    pythonpath = str(Path(cli.__file__).resolve().parents[1])
    return [sys.executable, "-c", script + RUN_CLI, *args], {**os.environ, "PYTHONPATH": pythonpath}


def interrupt(project, hook):
    command, env = interpreter(hook, start_args(project))
    stopped = subprocess.run(command, env=env, capture_output=True, text=True, timeout=30)
    assert stopped.returncode == 73, (stopped.stdout, stopped.stderr)


def assert_started(squad, mission="m1"):
    store = LedgerStore(squad)
    assert [e.event_type for e in store.events(mission)] == [EventType.MISSION_INIT, EventType.MISSION_PLAN]
    return store


@pytest.mark.parametrize("competing", [False, True], ids=["retry", "competing-retries"])
def test_init_killed(project, competing, monkeypatch):
    monkeypatch.chdir(project)  # isolate schema recovery from worktree recovery
    squad = project / "squad"
    interrupt(project, STOP_BEFORE_SCHEMA_COMMIT)
    assert (squad / "ledger.db").is_file()
    assert not (squad / "current").exists()

    if competing:
        with ExitStack() as children:
            def stop(proc):
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=10)

            workers = []
            for mission in ("m1", "m2"):
                command, env = interpreter(WAIT_TO_REPAIR, start_args(project, mission=mission))
                proc = children.enter_context(subprocess.Popen(
                    command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True))
                children.callback(stop, proc)
                workers.append(proc)
            for proc in workers:
                assert select.select([proc.stdout], [], [], 30)[0]
                assert proc.stdout.readline() == "ready\n"
            for proc in workers:
                proc.stdin.write("go\n")
                proc.stdin.flush()
            results = [proc.communicate(timeout=30) for proc in workers]
        assert [proc.returncode for proc in workers] == [0, 0], results
        assert_started(squad, "m2")
        assert (squad / "current").read_text().strip() in {"m1", "m2"}
    else:
        assert cli.main(start_args(project)) == 0
        assert (squad / "current").read_text().strip() == "m1"

    store = assert_started(squad)
    with closing(store.connect()) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert set(conn.execute("SELECT type, name FROM sqlite_master WHERE tbl_name = 'events'")) == {
            ("table", "events"), ("index", "events_mission"), ("index", "events_init"),
            ("trigger", "events_no_update"), ("trigger", "events_no_delete"),
        }
        assert {p.name: stat.S_IMODE(p.stat().st_mode) for p in squad.glob("ledger.db*")} == dict.fromkeys(
            ("ledger.db", "ledger.db-wal", "ledger.db-shm"), 0o600)
    assert stat.S_IMODE(squad.stat().st_mode) == 0o700


@pytest.mark.parametrize("kind", ["foreign", "damaged"])
def test_init_killed_refuses_unrelated_or_damaged_database(project, kind, capsys):
    squad = project / "squad"
    squad.mkdir()
    db = squad / "ledger.db"
    if kind == "foreign":
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("CREATE TABLE unrelated(value)")
    else:
        store = LedgerStore.init(squad)
        with closing(store.connect()) as conn:
            conn.execute("DROP TRIGGER events_no_delete")
    before = db.read_bytes()

    assert cli.main(start_args(project)) == 2
    assert "ledger" in json.loads(capsys.readouterr().out)["message"].lower()
    assert {p.name: p.read_bytes() for p in squad.iterdir()} == {"ledger.db": before}
    assert worktrees(project) == []
    with pytest.raises(ValueError, match="ledger"):
        LedgerStore.init(squad)
    assert db.read_bytes() == before


@pytest.mark.parametrize("remove", [True, False], ids=["deleted", "still-present"])
def test_start_killed_base_removed(project, remove, capsys):
    base = project / "trees" / "m1" / "base"
    squad = project / "squad"
    interrupt(project, STOP_BEFORE_MISSION_RECORD)
    assert (base / ".git").is_file()
    assert worktrees(project) == [str(base)]
    assert LedgerStore(squad).events() == []

    if remove:
        shutil.rmtree(base)
        assert worktrees(project) == [str(base)]
        assert cli.main(start_args(project)) == 0
        events = assert_started(squad).events("m1")
        assert events[-1].payload["defaults"]["base_dir"] == str(base)
        assert worktrees(project) == [str(base)]
        assert git("rev-parse", "HEAD", cwd=base) == git("rev-parse", "HEAD", cwd=project / "repo")
    else:
        kept = base / "user-file"
        kept.write_bytes(b"keep this")
        inode = base.stat().st_ino
        gitfile = (base / ".git").read_bytes()
        assert cli.main(start_args(project)) == 2
        assert str(base) in json.loads(capsys.readouterr().out)["message"]
        assert kept.read_bytes() == b"keep this"
        assert base.stat().st_ino == inode and (base / ".git").read_bytes() == gitfile
        assert worktrees(project) == [str(base)]
        assert LedgerStore(squad).events() == []


@pytest.mark.parametrize("kind", ["empty", "nonempty", "symlink"])
def test_empty_bundle_dir(project, kind):
    bundle = project / "bundle"
    target = project / "outside" / "empty" if kind == "symlink" else bundle
    target.mkdir(parents=True)
    if kind == "symlink":
        bundle.symlink_to(target, target_is_directory=True)
    if kind == "nonempty":
        (target / "user-file").write_bytes(b"keep this")
    inode = target.stat().st_ino
    squad = project / "squad"

    try:
        status = cli.main(start_args(project, "--held-out", "tests", "--bundle-dir", str(bundle)))
        if kind == "empty":
            assert status == 0
            plan = assert_started(squad).events("m1")[-1].payload
            assert plan["defaults"]["held_out_bundle"] == str(bundle)
            assert verify.verify_held_out_manifest(bundle, plan[cli.BUNDLE_PIN]) == (True, [])
        else:
            assert status == 2
            assert target.stat().st_ino == inode
            assert not squad.exists()
            if kind == "symlink":
                assert bundle.readlink() == target and list(target.iterdir()) == []
            else:
                assert {p.name: p.read_bytes() for p in target.iterdir()} == {"user-file": b"keep this"}
    finally:
        if (target / "manifest.json").is_file():
            for directory, _, _ in os.walk(target):
                os.chmod(directory, 0o700)


@pytest.mark.parametrize("location", ["ledger", "work-dir", "resolved-work-dir"])
def test_secret_path(project, location, monkeypatch, capsys):
    token = "ghp_" + "A1" * 18
    squad = project / (token if location == "ledger" else "squad")
    work = project / "work"
    # The archived source alone has no checkout-level doctrine.
    (project / "worker.md").write_text("Worker doctrine for this fixture.\n")
    with (project / "agentswarm.toml").open("a") as config:
        config.write('\n[prompts]\nworker_doctrine = "worker.md"\n')
    assert cli.main(start_args(project)) == 0
    if location == "ledger":
        (project / "squad").rename(squad)
    else:
        (project / token).mkdir()
        if location == "resolved-work-dir":
            work.symlink_to(project / token, target_is_directory=True)
        else:
            work = project / token
    if location == "ledger":
        work.mkdir()
    store = LedgerStore(squad)
    before = store.events()
    capsys.readouterr()

    launches = []

    def prevent_launch(*args, **kwargs):
        launches.append(True)
        raise OSError("test stopped a launch attempt")

    monkeypatch.setattr(spawn, "start_filtered", prevent_launch)
    code = cli.main(["spawn", "worker", "slice", "--squad-dir", str(squad), "--mission-id", "m1",
                     "--work-dir", str(work), "--dispatch", "headless",
                     "--command-json", json.dumps([sys.executable, "-c", "pass"])])
    out, err = capsys.readouterr()
    assert token not in out + err
    assert not any(token.encode() in p.read_bytes() for p in project.rglob("*") if p.is_file())
    assert launches == []
    assert code == 2 and "credential material" in json.loads(out)["message"]
    assert store.events() == before
    for name in ("briefs", "logs", "guards"):
        assert not list((squad / "m1" / name).glob("**/*"))
