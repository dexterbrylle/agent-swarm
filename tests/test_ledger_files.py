"""Creating and opening ledger.db: exclusive, private, never through a link, safe when processes race."""

import os
import sqlite3
import stat
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import store as store_module
from asw.fsutil import LEDGER_COLUMNS, validate_remediation_scope
from asw.schema import EventType
from asw.store import LedgerStore

SRC = str(Path(store_module.__file__).resolve().parents[1])
SIDECARS = ("ledger.db-wal", "ledger.db-shm", "ledger.db-journal")
OPENERS = {
    "open": lambda squad, store: LedgerStore(squad),
    "init": lambda squad, store: LedgerStore.init(squad),
    "connect": lambda squad, store: store.connect().close(),
    "status_events": lambda squad, store: store.status_events("m"),
}


def mode(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


@pytest.fixture
def umask():
    old = os.umask(0o022)
    yield os.umask
    os.umask(old)


@pytest.fixture
def ledger(tmp_path):
    store = LedgerStore.init(tmp_path / "squad")
    store.append("m", EventType.MISSION_INIT)
    return store


# --- creation ---------------------------------------------------------------


@pytest.mark.parametrize("value", [0o000, 0o022, 0o077, 0o177, 0o777])
def test_new_ledger_and_its_sidecars_are_private_under_any_umask(tmp_path, umask, value):
    umask(value)
    squad = tmp_path / "a" / "squad"
    store = LedgerStore.init(squad)
    conn = store.connect()  # SQLite deletes the sidecars on the last close, so look while one is open
    try:
        conn.execute("INSERT INTO events (mission_id, event_type, timestamp, payload_json) VALUES ('m','x','t','{}')")
        assert [mode(p) for p in (tmp_path / "a", squad)] == [0o700, 0o700]
        assert {p.name: mode(p) for p in squad.iterdir()} == dict.fromkeys(
            ("ledger.db", "ledger.db-wal", "ledger.db-shm"), 0o600)
    finally:
        conn.close()


def test_the_loser_of_the_creation_race_never_changes_the_winners_mode(tmp_path):
    squad = tmp_path / "squad"
    squad.mkdir()
    real_open, fchmods = os.open, []

    def racing_open(path, flags, *args, **kwargs):
        if str(path).endswith("ledger.db") and flags & os.O_CREAT and not (squad / "ledger.db").exists():
            os.close(real_open(path, os.O_WRONLY | os.O_CREAT, 0o640))
            (squad / "ledger.db").chmod(0o640)
        return real_open(path, flags, *args, **kwargs)

    with patch.object(os, "open", racing_open), patch.object(os, "fchmod", lambda *a: fchmods.append(a)):
        LedgerStore.init(squad)
    assert mode(squad / "ledger.db") == 0o640 and fchmods == []


def test_an_existing_database_keeps_its_mode(ledger):
    ledger.db_path.chmod(0o640)
    LedgerStore.init(ledger.squad_dir).append("m", EventType.DECISION)
    assert mode(ledger.db_path) == 0o640


def test_init_recovers_from_a_crash_before_the_schema(tmp_path):
    squad = tmp_path / "squad"
    real_connect = sqlite3.connect
    with patch.object(store_module.sqlite3, "connect", side_effect=KeyboardInterrupt), pytest.raises(KeyboardInterrupt):
        LedgerStore.init(squad)
    assert (squad / "ledger.db").stat().st_size == 0 and mode(squad / "ledger.db") == 0o600
    assert sqlite3.connect is real_connect
    LedgerStore.init(squad).append("m", EventType.MISSION_INIT)
    assert len(LedgerStore(squad).events("m")) == 1


def test_separate_processes_can_initialize_at_once(tmp_path):
    squad = tmp_path / "new" / "squad"
    code = ("import sys; from asw.store import LedgerStore; from asw.schema import EventType\n"
            "print('ready', flush=True); sys.stdin.readline()\n"
            "LedgerStore.init(sys.argv[1]).append(sys.argv[2], EventType.MISSION_INIT)")
    workers = [subprocess.Popen([sys.executable, "-c", code, str(squad), f"m{n}"], text=True,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env={**os.environ, "PYTHONPATH": SRC}) for n in range(6)]
    try:
        assert all(w.stdout.readline() == "ready\n" for w in workers)  # every import is done: release them together
        for worker in workers:
            worker.stdin.write("go\n")
            worker.stdin.flush()
        results = [(w.communicate(timeout=60)[1], w.returncode) for w in workers]
    finally:
        for worker in workers:
            worker.kill()
    assert results == [("", 0)] * 6
    assert {e.mission_id for e in LedgerStore(squad).events()} == {f"m{n}" for n in range(6)}
    assert mode(squad) == 0o700 and mode(squad / "ledger.db") == 0o600


def test_threads_can_initialize_at_once(tmp_path):
    barrier, errors = threading.Barrier(8), []

    def work(n):
        barrier.wait()
        try:
            LedgerStore.init(tmp_path / "squad").append(f"m{n}", EventType.MISSION_INIT)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    assert errors == [] and len(LedgerStore(tmp_path / "squad").events()) == 8


# --- links and special files ------------------------------------------------


@pytest.mark.parametrize("opener", OPENERS)
@pytest.mark.parametrize("kind", ["symlink", "dangling", "hardlink", "directory", "fifo"])
def test_an_unsafe_database_is_rejected_before_sqlite_opens_it(ledger, tmp_path, opener, kind):
    moved, db = tmp_path / "moved.db", ledger.db_path
    db.rename(moved)
    if kind in ("symlink", "dangling"):
        db.symlink_to(moved if kind == "symlink" else tmp_path / "absent.db")
    elif kind == "hardlink":
        os.link(moved, db)
    else:
        db.mkdir() if kind == "directory" else os.mkfifo(db)
    before = moved.read_bytes()
    with patch.object(store_module.sqlite3, "connect", side_effect=AssertionError("SQLite opened it")), \
            pytest.raises(ValueError, match="ledger.db"):
        OPENERS[opener](ledger.squad_dir, ledger)
    assert moved.read_bytes() == before and not (tmp_path / "absent.db").exists()


@pytest.mark.parametrize("opener", OPENERS)
@pytest.mark.parametrize("name", SIDECARS)
def test_a_symlinked_sidecar_is_rejected_before_sqlite_opens_it(ledger, tmp_path, opener, name):
    outside = tmp_path / "outside"
    outside.write_text("mine")
    (ledger.squad_dir / name).symlink_to(outside)
    with patch.object(store_module.sqlite3, "connect", side_effect=AssertionError("SQLite opened it")), \
            pytest.raises(ValueError, match=name):
        OPENERS[opener](ledger.squad_dir, ledger)
    assert outside.read_text() == "mine"


def test_a_planted_sidecar_link_stops_creation(tmp_path):
    squad = tmp_path / "squad"
    squad.mkdir()
    (squad / "ledger.db-wal").symlink_to(tmp_path / "outside")
    with pytest.raises(ValueError, match="ledger.db-wal"):
        LedgerStore.init(squad)
    assert not (tmp_path / "outside").exists()


def test_a_missing_database_is_reported_and_never_recreated(ledger):
    ledger.db_path.unlink()
    with pytest.raises(FileNotFoundError):
        LedgerStore(ledger.squad_dir)
    for use in (ledger.connect, ledger.events, lambda: ledger.append("m", EventType.DECISION),
                lambda: ledger.status_events("m")):
        with pytest.raises(sqlite3.OperationalError):
            use()
    assert not ledger.db_path.exists()


def test_symlinked_ancestors_work(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "alias").symlink_to(tmp_path / "real")
    LedgerStore.init(tmp_path / "alias" / "squad").append("m", EventType.MISSION_INIT)
    assert len(LedgerStore(tmp_path / "real" / "squad").status_events("m")) == 1


def test_a_symlinked_ledger_directory_can_be_used_but_not_created_through(ledger, tmp_path):
    (tmp_path / "relocated").symlink_to(ledger.squad_dir)
    assert len(LedgerStore.init(tmp_path / "relocated").events("m")) == 1
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "planted").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(ValueError, match="symlink"):
        LedgerStore.init(tmp_path / "planted")
    assert list((tmp_path / "elsewhere").iterdir()) == []


@pytest.mark.parametrize("name", ["a b?c#d%20", "x&mode=memory", "naïve"])
def test_directory_names_are_not_read_as_uri_syntax(tmp_path, monkeypatch, name):
    monkeypatch.chdir(tmp_path)
    for squad in (Path(name), tmp_path / (name + "-abs")):
        LedgerStore.init(squad).append("m", EventType.MISSION_INIT)
        assert len(LedgerStore(squad).status_events("m")) == 1
        assert (squad / "ledger.db").stat().st_size > 0
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([name, name + "-abs"])


# --- fsutil recognizes what the store creates -------------------------------


def test_remediation_recognizes_exactly_the_schema_the_store_writes(ledger):
    conn = ledger.connect()
    try:
        columns = tuple((r[1], r[2], r[3], r[5]) for r in conn.execute("PRAGMA table_info(events)"))
    finally:
        conn.close()
    assert columns == LEDGER_COLUMNS
    assert validate_remediation_scope(ledger.squad_dir) == ledger.squad_dir.resolve()
