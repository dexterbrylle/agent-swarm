"""asw never deletes, changes or writes anything outside the ledger, bundle or worktree it made."""

from __future__ import annotations

import errno
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, ownership
from asw.fsutil import fix_permissions, scan_permissions
from asw.schema import EventType
from asw.store import _SCHEMA, LedgerStore
from test_permissions import expose, make_ledger, mode, modes, skipped
from test_resource_ownership import git, project, start, worktrees  # noqa: F401


def command(squad, *args):
    return cli.main([args[0], "--squad-dir", str(squad), *args[1:]])


# --- a planted rollback journal ---------------------------------------------


def plant_super_journal(squad: Path, victim: Path) -> None:
    """A ledger beside a hot journal that names ``victim`` as its super-journal."""
    squad.mkdir(exist_ok=True)
    database = squad / "ledger.db"
    if not database.exists():
        with sqlite3.connect(database) as conn:
            for statement in _SCHEMA:
                conn.execute(statement)
        conn.close()
    page = 4096
    magic, name = bytes.fromhex("d9d505f920a163d7"), os.fsencode(victim)
    header = (magic + b"".join(n.to_bytes(4, "big") for n in (0, 0, database.stat().st_size // page, 512, page)))
    checksum = sum(b if b < 128 else b - 256 for b in name) & 0xFFFFFFFF
    (squad / "ledger.db-journal").write_bytes(
        header.ljust(512, b"\0") + (0x40000000 // page + 1).to_bytes(4, "big") + name
        + len(name).to_bytes(4, "big") + checksum.to_bytes(4, "big") + magic)


def test_the_planted_journal_would_really_delete_the_file(tmp_path):
    """Without this, the tests below could pass because the journal is malformed."""
    victim = tmp_path / "victim"
    victim.write_text("precious")
    plant_super_journal(tmp_path / "squad", victim)
    conn = sqlite3.connect(tmp_path / "squad" / "ledger.db")
    conn.execute("SELECT count(*) FROM events").fetchall()
    conn.close()
    if victim.exists():
        pytest.skip(f"SQLite {sqlite3.sqlite_version} on {sys.platform} does not act on a planted super-journal, "
                    "so the boundary tests below cannot fail here")


@pytest.mark.parametrize("args", [
    ("doctor",), ("doctor", "--fix-permissions"), ("finish", "--mission-id", "m1"), ("audit",),
    ("status", "--mission-id", "m1"), ("decide", "--mission-id", "m1", "--decision", "d", "--reason", "r"),
    ("start", "o", "--done", "d", "--mission-id", "m1"),
], ids=lambda a: " ".join(a[:2]))
@pytest.mark.parametrize("real_ledger", [False, True])
def test_no_command_lets_sqlite_delete_a_file_named_by_a_planted_journal(tmp_path, monkeypatch, args, real_ledger):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    victim, squad = tmp_path / "victim", tmp_path / ".agent-swarm"
    victim.write_text("precious")
    if real_ledger:
        make_ledger(squad)
    plant_super_journal(squad, victim)
    try:
        command(squad, *args)
    except SystemExit:
        pass
    assert victim.read_text() == "precious"


def test_an_ordinary_leftover_journal_is_still_recovered(tmp_path):
    squad = tmp_path / "squad"
    LedgerStore.init(squad).append("m1", EventType.MISSION_INIT)
    (squad / "ledger.db-journal").write_bytes(b"\0" * 512)
    assert len(LedgerStore(squad).events("m1")) == 1


# --- links planted under the ledger or the worktree root --------------------


@pytest.mark.parametrize("link", ["m1", "m1/results", "m1/logs", "m1/guards", "m1/briefs", "m1/tmp"])
def test_spawn_never_writes_through_a_link_in_the_ledger(tmp_path, monkeypatch, capsys, link):
    monkeypatch.chdir(tmp_path)
    squad, outside = tmp_path / "squad", tmp_path / "outside"
    LedgerStore.init(squad).append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    outside.mkdir()
    (squad / link).parent.mkdir(exist_ok=True)
    (squad / link).symlink_to(outside)
    assert command(squad, "spawn", "w1", "x", "--mission-id", "m1", "--command-json", '["/bin/echo","hi"]') != 0
    assert list(outside.iterdir()) == []
    assert "symlink" in capsys.readouterr().out
    assert [e.event_type for e in LedgerStore(squad).events("m1")] == [EventType.MISSION_INIT]


@pytest.mark.parametrize("args", [("status", "--write-resume"), ("status", "--inline-caps"),
                                  ("decide", "--decision", "d", "--reason", "r")], ids=lambda a: a[-1])
def test_reports_are_never_written_through_a_linked_mission_directory(tmp_path, monkeypatch, args):
    monkeypatch.chdir(tmp_path)
    squad, outside = tmp_path / "squad", tmp_path / "outside"
    LedgerStore.init(squad).append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    outside.mkdir()
    (outside / "resume.md").write_text("mine")
    (squad / "m1").symlink_to(outside)
    assert command(squad, args[0], "--mission-id", "m1", *args[1:]) != 0
    assert [p.name for p in outside.iterdir()] == ["resume.md"] and (outside / "resume.md").read_text() == "mine"


@pytest.mark.parametrize("kind", ["role link", "mission link", "other branch"])
def test_spawn_never_replaces_a_worktree_it_did_not_make(project, capsys, kind):  # noqa: F811
    assert start(project) == 0
    repo, trees = project / "repo", project / "trees"
    if kind == "mission link":
        (project / "elsewhere").mkdir()
        mine = project / "elsewhere" / "w1"
        os.rename(trees / "m1", trees / "m1-moved")
        (trees / "m1").symlink_to(project / "elsewhere")
    else:
        mine = project / "mine" if kind == "role link" else trees / "m1" / "w1"
    git("worktree", "add", "-q", "--detach", str(mine), cwd=repo)
    (repo / ".git" / "info" / "exclude").write_text(".env\n")
    (mine / ".env").write_text("my ignored file")
    if kind == "role link":
        (trees / "m1" / "w1").symlink_to(mine)
    capsys.readouterr()
    assert command(project / "squad", "spawn", "w1", "x", "--write", "--mission-id", "m1",
                   "--command-json", '["/bin/echo","hi"]') != 0
    assert (mine / ".env").read_text() == "my ignored file"
    assert str(mine) in worktrees(project)


def test_pruning_never_follows_a_linked_mission_directory(project):  # noqa: F811
    assert start(project) == 0
    trees, elsewhere = project / "trees", project / "elsewhere"
    elsewhere.mkdir()
    os.rename(trees / "m1", trees / "m1-moved")
    (trees / "m1").symlink_to(elsewhere)
    git("worktree", "add", "-q", "-f", "--detach", str(elsewhere / "base"), cwd=project / "repo")
    assert command(project / "squad", "reap", "--abort", "--mission-id", "m1", "--reason", "r") == 0
    assert (elsewhere / "base").is_dir()


# --- remediation scope ------------------------------------------------------


def test_a_shared_directory_keeps_its_own_results_and_repositories(tmp_path):
    root = make_ledger(tmp_path / "project", "m1", "app")
    for name in ("results/data.csv", "briefs/note.md", "app/run.sh", "app/.git/config", "app/src/a.py"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("x")
    for name in ("resume.md", "decisions.tsv"):
        (root / name).write_text("x")
    expose(root)
    before = modes(root)
    report = fix_permissions(root)
    after = modes(root)
    changed = {name for name in before if before[name] != after[name]}
    assert changed == {"ledger.db", "m1", "m1/logs", "m1/logs/w.log"} | {
        n for n in before if n.startswith("ledger.db-")}
    assert ("app", "ambiguous") in skipped(report)
    assert report["ok"] is False  # the mission's log in app is still exposed, and the report says so


def test_a_directory_named_for_ledgers_still_covers_the_old_layout(tmp_path):
    root = make_ledger(tmp_path / ".squad")
    for name in ("results/w.json", "briefs/w.md", "m1/notes/lead.md"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("x")
    expose(root)
    assert fix_permissions(root)["ok"] is True
    assert not any(m & 0o077 for m in modes(root).values())


def test_a_very_deep_tree_is_reported_instead_of_crashing(tmp_path):
    root = make_ledger(tmp_path / ".agent-swarm")
    fd = os.open(root / "m1" / "logs", os.O_RDONLY)
    for _ in range(1200):
        os.mkdir("d", 0o755, dir_fd=fd)
        below = os.open("d", os.O_RDONLY, dir_fd=fd)
        os.close(fd)
        fd = below
    os.close(fd)
    try:
        for check in (scan_permissions, fix_permissions):
            report = check(root)
            assert report["ok"] is False and [f["error"] for f in report["failures"]] == ["TooDeep"]
        assert mode(root / "m1") == 0o700
    finally:
        subprocess.run(["rm", "-rf", str(root / "m1")], check=True)


# --- staging and locks ------------------------------------------------------


@pytest.mark.parametrize("error", [errno.EMFILE, errno.ENOTSUP])
def test_staging_gives_up_and_cleans_up_when_the_system_refuses(tmp_path, monkeypatch, error):
    def refuse(*_):
        raise OSError(error, os.strerror(error))

    monkeypatch.setattr(ownership.fcntl, "flock", refuse)
    with pytest.raises(OSError) as caught, ownership.staged_directory(tmp_path / "bundle"):
        pass
    assert caught.value.errno == error and list(tmp_path.iterdir()) == []


def test_staging_stops_after_losing_every_race(tmp_path, monkeypatch):
    made = []

    def lose(*_):
        made.append(1)
        assert len(made) < 1000, "endless"
        raise BlockingIOError(errno.EWOULDBLOCK, "held")

    monkeypatch.setattr(ownership.fcntl, "flock", lose)
    with pytest.raises(RuntimeError, match="staging"), ownership.staged_directory(tmp_path / "bundle"):
        pass


def test_deleting_a_tree_leaves_what_took_its_place_alone(tmp_path):
    ours, theirs = tmp_path / "ours", tmp_path / "theirs"
    ours.mkdir()
    (theirs / "sub").mkdir(parents=True)
    theirs.chmod(0o755)
    identity = ownership._identity(ours)
    ours.rmdir()
    for replace in (lambda: ours.symlink_to(theirs), lambda: theirs.rename(ours)):
        if ours.is_symlink():
            ours.unlink()
        replace()
        ownership._delete_tree(ours, identity)
        assert mode(ours.resolve()) == 0o755 and (ours / "sub").is_dir()


@pytest.mark.parametrize("umask", [0o022, 0o200, 0o777])
def test_locks_staging_and_bundle_parents_do_not_depend_on_the_umask(tmp_path, umask):
    script = ("import os,sys; from pathlib import Path; from asw.ownership import exclusive, staged_directory, publish\n"
              "base=Path(sys.argv[1]); os.umask(int(sys.argv[2]))\n"
              "for _ in range(2):\n    with exclusive(base/'l.lock','busy'): pass\n"
              "with staged_directory(base/'new'/'bundle') as s: publish(s, base/'new'/'bundle')\n")
    done = subprocess.run([sys.executable, "-c", script, str(tmp_path), str(umask)], capture_output=True, text=True,
                          timeout=30, env={**os.environ, "PYTHONPATH": str(Path(cli.__file__).parents[1])})
    assert done.returncode == 0, done.stderr
    assert mode(tmp_path / "l.lock") == 0o600
    assert mode(tmp_path / "new") == mode(tmp_path / "new" / "bundle") == 0o700


def test_start_leaves_another_programs_database_as_it_was(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    squad = tmp_path / "squad"
    squad.mkdir()
    with sqlite3.connect(squad / "ledger.db") as conn:
        conn.execute("CREATE TABLE accounts (id)")
    conn.close()
    before = (squad / "ledger.db").read_bytes()
    assert command(squad, "start", "o", "--done", "d", "--mission-id", "m1") != 0
    assert (squad / "ledger.db").read_bytes() == before
