"""New data is private; ``asw doctor`` finds old exposed data and fixes it only when asked."""

import errno
import json
import os
import sqlite3
import stat
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli
from asw import fsutil
from asw.audit import LIST_CAP
from asw.fsutil import fix_permissions, private_mkdir, scan_permissions, validate_remediation_scope
from asw.schema import EventType
from asw.store import LedgerStore


def mode(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


def doctor(capsys, squad, *extra):
    cli.main(["doctor", "--squad-dir", str(squad), "--home", str(squad.parent / "home"), *extra])
    return json.loads(capsys.readouterr().out)


def expose(root):
    """Give every directory and file under ``root`` the old world-readable defaults."""
    for path in (root, *root.rglob("*")):
        if not path.is_symlink():
            path.chmod(0o755 if path.is_dir() else 0o644)


def make_ledger(root, *missions):
    """A real ledger; each mission has a log."""
    store = LedgerStore.init(root)
    for mission in missions or ("m1",):
        store.append(mission, EventType.MISSION_INIT)
        (root / mission / "logs").mkdir(parents=True)
        (root / mission / "logs" / "w.log").write_text("log")
    expose(root)
    return root


def modes(root):
    return {str(p.relative_to(root)): mode(p) for p in (root, *root.rglob("*"))}


def skipped(report):
    return {(s["path"], s["kind"]) for s in report["skipped"]}


def within(seconds, call):
    """Run ``call`` in a thread, so that a blocking open fails the test instead of hanging the suite."""
    out = []

    def work():
        try:
            out.append(call())
        except Exception as exc:
            out.append(exc)

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(seconds)
    assert out, "call blocked"
    return out[0]


@pytest.fixture
def exposed(tmp_path):
    """A pre-existing ledger written with the old, world-readable defaults, plus a legacy .squad."""
    for name in (".agent-swarm", ".squad"):
        make_ledger(tmp_path / name)
    return tmp_path / ".agent-swarm"


def test_new_ledger_is_private_all_the_way_down(tmp_path, capsys):
    squad = tmp_path / "repo" / ".agent-swarm"
    assert cli.main(["start", "o", "--mission-id", "m1", "--squad-dir", str(squad), "--done", "d",
                     "--base", str(tmp_path)]) == 0
    capsys.readouterr()
    store = LedgerStore(squad)
    store.append("m1", EventType.DECISION, {"what": "x"}, "scout")
    assert mode(squad) == 0o700 and mode(squad / "ledger.db") == 0o600
    assert mode(squad / ".gitignore") == 0o600 and mode(squad / "current") == 0o600
    assert scan_permissions(squad)["findings"] == []


def test_private_mkdir_makes_every_missing_level_0700(tmp_path):
    private_mkdir(tmp_path / "a" / "b" / "c")
    assert [mode(tmp_path / p) for p in ("a", "a/b", "a/b/c")] == [0o700] * 3


def test_doctor_reports_exposed_entries_and_legacy_without_changing_them(exposed, capsys):
    before = {p: mode(p) for p in exposed.rglob("*")}
    report = doctor(capsys, exposed)["permissions"]
    assert report["insecure"] == 10 and report["legacy_squad_present"] is True
    assert {f["root"] for f in report["findings"]} == {"ledger", "legacy"}
    assert {p: mode(p) for p in exposed.rglob("*")} == before
    assert mode(exposed.parent / ".squad") == 0o755


def test_report_has_only_relative_paths_modes_and_kinds(exposed, capsys):
    text = json.dumps(doctor(capsys, exposed)["permissions"])
    assert str(exposed.parent) not in text and '"log"' not in text  # no absolute paths, no file contents


def test_fix_permissions_is_explicit_idempotent_and_covers_the_legacy_directory(exposed, capsys):
    first = doctor(capsys, exposed, "--fix-permissions")
    assert first["fixed_permissions"]["changed"] == 10 and first["permissions"]["insecure"] == 0
    assert mode(exposed) == 0o700 and mode(exposed / "ledger.db") == 0o600
    assert mode(exposed.parent / ".squad") == 0o700
    second = doctor(capsys, exposed, "--fix-permissions")
    assert second["fixed_permissions"]["changed"] == 0


def test_fix_never_follows_or_changes_symlinks(exposed, tmp_path):
    outside = tmp_path / "outside"
    outside.write_text("x")
    outside.chmod(0o644)
    for link in (exposed / "link", exposed / "m1" / "link", exposed / "resume.md"):
        link.symlink_to(outside)
    report = fix_permissions(exposed)
    assert mode(outside) == 0o644
    assert {("link", "unowned"), ("m1/link", "symlink"), ("resume.md", "symlink")} <= skipped(report)


@pytest.fixture
def ready(monkeypatch):
    """A machine where doctor's other checks pass, so its exit code shows only the permission result."""
    monkeypatch.setattr(cli.shutil, "which", lambda name: f"/bin/{name}")


def doctor_exit(capsys, squad, *extra):
    code = cli.main(["doctor", "--squad-dir", str(squad), "--home", str(squad.parent / "home"), *extra])
    return code, json.loads(capsys.readouterr().out)


def test_doctor_exit_code_ignores_exposed_entries_but_not_a_failed_fix(exposed, capsys, ready):
    assert doctor_exit(capsys, exposed)[0] == 0
    with patch.object(os, "fchmod", side_effect=PermissionError(errno.EPERM, "no")):
        code, out = doctor_exit(capsys, exposed, "--fix-permissions")
    assert code != 0 and out["ok"] is False
    assert out["fixed_permissions"]["ok"] is False and out["fixed_permissions"]["complete"] is False
    assert out["fixed_permissions"]["failures"] and any("incomplete" in note for note in out["notes"])
    code, out = doctor_exit(capsys, exposed, "--fix-permissions")
    assert code == 0 and out["ok"] is True and out["fixed_permissions"]["complete"] is True


def test_doctor_fix_on_an_unrecognized_directory_is_an_error(tmp_path, capsys, ready):
    (tmp_path / "plain").mkdir()
    (tmp_path / "plain" / "current").write_text("m1")
    code, out = doctor_exit(capsys, tmp_path / "plain", "--fix-permissions")
    assert code != 0 and out["ok"] is False and "ledger" in out["message"]


def test_doctor_fix_without_any_ledger_has_nothing_to_do(tmp_path, capsys, ready):
    code, out = doctor_exit(capsys, tmp_path / ".agent-swarm", "--fix-permissions")
    assert code == 0 and out["fixed_permissions"]["changed"] == 0


# --- what counts as a ledger ------------------------------------------------


def foreign_database(path):
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE photos (id INTEGER PRIMARY KEY)")
    conn.close()


def lookalike(path, ddl, triggers=True):
    conn = sqlite3.connect(path)
    conn.execute(ddl)
    for verb in ("update", "delete") if triggers else ():
        conn.execute(f"CREATE TRIGGER events_no_{verb} BEFORE {verb.upper()} ON events "
                     "BEGIN SELECT RAISE(ABORT, 'events is append-only'); END")
    conn.commit()
    conn.close()


EVENTS = ("CREATE TABLE events (seq INTEGER PRIMARY KEY AUTOINCREMENT, mission_id TEXT NOT NULL, "
          "event_type TEXT NOT NULL, role TEXT, timestamp TEXT NOT NULL, payload_json TEXT NOT NULL{})")
NOT_LEDGERS = {
    "only_current": lambda d: (d / "current").write_text("m1\n"),
    "unrelated_sqlite": lambda d: foreign_database(d / "ledger.db"),
    "text": lambda d: (d / "ledger.db").write_text("not a database"),
    "empty": lambda d: (d / "ledger.db").touch(),
    "truncated": lambda d: (d / "ledger.db").write_bytes(b"SQLite format 3\0" + b"\1" * 500),
    "extra_column": lambda d: lookalike(d / "ledger.db", EVENTS.format(", extra TEXT")),
    "no_triggers": lambda d: lookalike(d / "ledger.db", EVENTS.format(""), triggers=False),
    "directory": lambda d: (d / "ledger.db").mkdir(),
}


@pytest.mark.parametrize("name", ["project", ".agent-swarm", ".squad"])
@pytest.mark.parametrize("content", NOT_LEDGERS)
def test_a_directory_that_is_not_a_ledger_is_refused_and_untouched(tmp_path, name, content):
    root = tmp_path / name
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("x")
    NOT_LEDGERS[content](root)
    expose(root)
    before = modes(root)
    with pytest.raises(ValueError, match="ledger"):
        fix_permissions(root)
    scan = scan_permissions(root)
    assert modes(root) == before
    assert scan["findings"] == [] and scan["ok"] is False and scan["complete"] is False and scan["failures"]


def test_a_dedicated_directory_without_a_database_is_never_fixed(tmp_path):
    # Reversed for PR #1 (P2P): the README promises that only a directory holding a real ledger.db is changed.
    root = tmp_path / ".agent-swarm"
    root.mkdir()
    expose(root)
    with pytest.raises(ValueError, match="ledger"):
        fix_permissions(root)
    assert modes(root) == {".": 0o755}
    (root / ".gitignore").write_text("*\n")
    (root / "current").write_text("m1\n")
    expose(root)
    with pytest.raises(ValueError, match="ledger"):
        fix_permissions(root)
    assert all(mode & 0o077 for mode in modes(root).values())


def test_a_custom_named_ledger_is_recognized_without_optional_indexes(tmp_path):
    root = tmp_path / "records"
    root.mkdir()
    lookalike(root / "ledger.db", EVENTS.format(""))
    expose(root)
    assert fix_permissions(root)["changed"] == 2 and modes(root) == {".": 0o700, "ledger.db": 0o600}


def test_a_schema_that_is_only_in_the_wal_is_recognized(tmp_path):
    root = tmp_path / "records"
    root.mkdir()
    writer = sqlite3.connect(root / "ledger.db", isolation_level=None)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute(EVENTS.format(""))
    for verb in ("update", "delete"):
        writer.execute(f"CREATE TRIGGER events_no_{verb} BEFORE {verb.upper()} ON events "
                       "BEGIN SELECT RAISE(ABORT, 'events is append-only'); END")
    writer.execute("INSERT INTO events (mission_id, event_type, timestamp, payload_json) "
                   "VALUES ('m1', 'mission_init', 't', '{}')")
    (root / "m1").mkdir()
    (tmp_path / "bare.db").write_bytes((root / "ledger.db").read_bytes())
    bare = sqlite3.connect(tmp_path / "bare.db")
    assert bare.execute("SELECT * FROM sqlite_master").fetchall() == []  # nothing is checkpointed yet
    bare.close()
    expose(root)
    try:
        report = fix_permissions(root)
        assert report["complete"] is True
        assert modes(root) == {".": 0o700, "m1": 0o700,
                               **dict.fromkeys(("ledger.db", "ledger.db-wal", "ledger.db-shm"), 0o600)}
    finally:
        writer.close()


@pytest.mark.parametrize("link", ["symlink", "hardlink"])
def test_a_linked_database_does_not_identify_a_directory(tmp_path, link):
    real = make_ledger(tmp_path / "real")
    root = tmp_path / "other"
    root.mkdir()
    (os.symlink if link == "symlink" else os.link)(real / "ledger.db", root / "ledger.db")
    root.chmod(0o755)
    before = modes(real)
    with pytest.raises(ValueError, match="ledger"):
        fix_permissions(root)
    assert modes(real) == before and mode(root) == 0o755


@pytest.mark.parametrize("git", ["directory", "file", "dangling"])
def test_a_repository_is_refused_even_with_a_real_ledger(tmp_path, git):
    root = make_ledger(tmp_path / "repo")
    marker = root / ".git"
    {"directory": marker.mkdir, "file": lambda: marker.write_text("gitdir: x"),
     "dangling": lambda: marker.symlink_to("gone")}[git]()
    before = mode(root)
    with pytest.raises(ValueError, match="git repository"):
        fix_permissions(root)
    assert mode(root) == before


def test_home_its_ancestors_and_root_are_refused_even_with_a_real_ledger(tmp_path, monkeypatch):
    users = make_ledger(tmp_path / "users")
    home = make_ledger(users / "me")
    monkeypatch.setenv("HOME", str(home))
    for target in (home, users, Path("/")):
        with pytest.raises(ValueError, match="home"):
            fix_permissions(target)
    assert mode(home) == 0o755 and mode(users) == 0o755


def test_a_symlinked_target_is_refused_and_a_symlinked_parent_is_resolved(tmp_path):
    root = make_ledger(tmp_path / "real" / ".agent-swarm")
    (tmp_path / "link").symlink_to(root)
    with pytest.raises(ValueError, match="symlink"):
        fix_permissions(tmp_path / "link")
    assert scan_permissions(tmp_path / "link")["ok"] is False and mode(root) == 0o755
    (tmp_path / "alias").symlink_to(tmp_path / "real")
    assert validate_remediation_scope(tmp_path / "alias" / ".agent-swarm") == root.resolve()
    assert fix_permissions(tmp_path / "alias" / ".agent-swarm")["complete"] is True and mode(root) == 0o700


def test_the_current_directory_is_not_its_own_legacy_neighbour(tmp_path, monkeypatch):
    root = make_ledger(tmp_path / "work" / "records")
    (root / ".squad").mkdir()
    (root / ".squad" / "mine").write_text("x")
    monkeypatch.chdir(root)
    assert {f["root"] for f in scan_permissions(".")["findings"]} == {"ledger"}


# --- all targets are validated before any change ----------------------------


def make_bad_legacy(kind, legacy, tmp_path):
    if kind == "unrelated":
        legacy.mkdir()
        (legacy / "notes.txt").write_text("x")
    elif kind == "file":
        legacy.write_text("x")
    elif kind == "symlink":
        legacy.symlink_to(make_ledger(tmp_path / "far" / "ledger"))
    else:
        legacy.symlink_to(tmp_path / "gone")


@pytest.mark.parametrize("kind", ["unrelated", "file", "symlink", "dangling"])
def test_an_unrecognizable_legacy_directory_stops_everything(tmp_path, kind):
    root = make_ledger(tmp_path / ".agent-swarm")
    make_bad_legacy(kind, tmp_path / ".squad", tmp_path)
    before = modes(root)
    with pytest.raises(ValueError, match=r"\.squad"):
        fix_permissions(root)
    assert modes(root) == before


def test_a_legacy_link_to_the_ledger_itself_is_the_same_target(tmp_path):
    root = make_ledger(tmp_path / ".agent-swarm")
    (tmp_path / ".squad").symlink_to(root)
    assert fix_permissions(root)["complete"] is True and scan_permissions(root)["legacy_squad_present"] is False


def test_a_directory_substituted_after_validation_is_not_changed(tmp_path, monkeypatch):
    root = make_ledger(tmp_path / ".agent-swarm")
    victim = tmp_path / "victim"
    victim.mkdir()
    expose(victim)
    identify = fsutil._identify

    def swap(*args):
        found = identify(*args)
        root.rename(tmp_path / "aside")
        victim.rename(root)
        return found

    monkeypatch.setattr(fsutil, "_identify", swap)
    with pytest.raises(ValueError, match="changed"):
        fix_permissions(root)
    assert mode(root) == 0o755 and mode(tmp_path / "aside") == 0o755


# --- only ledger entries are touched ----------------------------------------


def test_a_mixed_directory_keeps_everything_that_is_not_the_ledgers(tmp_path):
    root = make_ledger(tmp_path / "project", "m1", "m2")
    (root / "src").mkdir()
    (root / "briefs").mkdir()
    for name in ("src/app.py", "README.md", "ledger.db.bak", "briefs/w.md", "resume.md", "decisions.tsv"):
        (root / name).write_text("x")
    (root / ".gitignore").write_text("build/\n")
    (root / "current").write_text("not a mission\n")
    expose(root)
    report = fix_permissions(root)
    assert report["ok"] is True and report["remaining"] == 0
    after = modes(root)
    # The last three were the old layout's names, but only ever in a directory called .squad.
    unowned = {".", "src", "README.md", "ledger.db.bak", ".gitignore", "current", "briefs", "resume.md", "decisions.tsv"}
    assert skipped(report) == {(name, "unowned") for name in unowned}
    assert {k for k, v in after.items() if v & 0o077} == unowned | {"src/app.py", "briefs/w.md"}
    assert scan_permissions(root)["insecure"] == 0
    (root / ".gitignore").write_text("*\n")
    (root / "current").write_text("m2\n")
    assert {e["path"] for e in fix_permissions(root)["entries"]} == {".gitignore", "current"}


def test_a_sidecar_that_vanishes_during_the_walk_does_not_make_the_directory_shared(tmp_path):
    root = make_ledger(tmp_path / "records")
    real_listdir = os.listdir
    with patch.object(os, "listdir", lambda fd: [*(names := real_listdir(fd)),
                                                        *(["ledger.db-wal"] if "ledger.db" in names else [])]):
        report = fix_permissions(root)
    assert report["complete"] is True and report["skipped"] == [] and mode(root) == 0o700


def test_mission_ids_in_the_ledger_cannot_name_other_places(tmp_path):
    root = make_ledger(tmp_path / ".agent-swarm")
    (root / ".hidden").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    conn = sqlite3.connect(root / "ledger.db")
    for mission in ("..", "../outside", ".hidden", "", str(outside), b"\xff"):
        conn.execute("INSERT INTO events (mission_id, event_type, timestamp, payload_json) "
                     "VALUES (?, 'mission_init', 't', '{}')", (mission,))
    conn.commit()
    conn.close()
    expose(root)
    outside.chmod(0o755)
    report = fix_permissions(root)
    assert (".hidden", "unowned") in skipped(report)
    assert mode(outside) == mode(root / ".hidden") == 0o755 and mode(root / "m1") == 0o700


def test_a_reserved_mission_id_cannot_hide_the_ledgers_own_files(tmp_path):
    root = make_ledger(tmp_path / ".agent-swarm")
    (root / "resume.md").write_text("x")
    conn = sqlite3.connect(root / "ledger.db")
    for mission in ("ledger.db", "resume.md", "current"):
        conn.execute("INSERT INTO events (mission_id, event_type, timestamp, payload_json) "
                     "VALUES (?, 'mission_init', 't', '{}')", (mission,))
    conn.commit()
    conn.close()
    expose(root)
    assert fix_permissions(root)["complete"] is True
    assert mode(root / "ledger.db") == mode(root / "resume.md") == 0o600


def test_owner_bits_survive_and_a_second_run_changes_nothing(exposed):
    tool = exposed / "m1" / "guard.py"
    tool.write_text("x")
    tool.chmod(0o555)
    assert fix_permissions(exposed)["complete"] is True and mode(tool) == 0o500
    before = modes(exposed)
    second = fix_permissions(exposed)
    assert second["changed"] == 0 and second["entries"] == [] and modes(exposed) == before


def test_links_and_special_files_inside_a_mission_are_reported(tmp_path):
    root = make_ledger(tmp_path / ".agent-swarm")
    outside = tmp_path / "outside"
    (outside / "deep").mkdir(parents=True)
    (outside / "file").write_text("x")
    expose(outside)
    (root / "m1" / "dir-link").symlink_to(outside)
    os.link(outside / "file", root / "m1" / "hard")
    os.mkfifo(root / "m1" / "fifo")
    (root / "m1" / "fifo").chmod(0o600)
    report = within(30, lambda: fix_permissions(root))
    assert {("m1/dir-link", "symlink"), ("m1/hard", "hardlink"), ("m1/fifo", "special")} <= skipped(report)
    assert set(modes(outside).values()) == {0o755, 0o644}
    assert report["ok"] is False and report["complete"] is False  # m1/hard is still readable by others
    (root / "m1" / "hard").unlink()
    assert within(30, lambda: fix_permissions(root))["complete"] is True


def test_a_fifo_never_blocks_identification(tmp_path):
    root = tmp_path / ".agent-swarm"
    root.mkdir()
    for name in ("ledger.db", "current"):
        os.mkfifo(root / name)
        assert isinstance(within(30, lambda: fix_permissions(root)), ValueError)
        assert within(30, lambda: scan_permissions(root))["ok"] is False
        (root / name).unlink()


def test_a_file_swapped_for_a_fifo_or_link_is_not_followed(tmp_path):
    for swap in ("fifo", "symlink", "file"):
        root = make_ledger(tmp_path / swap / ".agent-swarm")
        outside = tmp_path / swap / "outside"
        outside.write_text("x")
        outside.chmod(0o644)
        log, real_open, swapped = root / "m1" / "logs" / "w.log", os.open, []

        def racing(path, flags, *args, **kwargs):
            if path == "w.log" and not swapped:
                swapped.append(log.unlink())
                if swap == "file":
                    outside.rename(log)
                else:
                    os.mkfifo(log) if swap == "fifo" else log.symlink_to(outside)
            return real_open(path, flags, *args, **kwargs)

        with patch.object(os, "open", racing):
            report = within(30, lambda: fix_permissions(root))
        assert ("m1/logs/w.log", "changed") in skipped(report) and report["complete"] is False
        assert mode(log if swap == "file" else outside) == 0o644


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read everything")
def test_an_unreadable_entry_is_reported_not_claimed(exposed):
    log = exposed / "m1" / "logs" / "w.log"
    log.chmod(0o044)
    report = fix_permissions(exposed)
    assert ("m1/logs/w.log", "unreadable") in skipped(report)
    assert report["complete"] is False and report["remaining"] == 1 and mode(log) == 0o044
    log.chmod(0o600)
    assert fix_permissions(exposed)["complete"] is True


# --- crashes and concurrency ------------------------------------------------


def test_every_interruption_point_is_completed_by_a_rerun(tmp_path):
    real = os.fchmod
    for stop in range(1, 6):
        root = make_ledger(tmp_path / str(stop) / ".agent-swarm")
        calls = []

        def crash(fd, value):
            calls.append(fd)
            if len(calls) == stop:
                raise KeyboardInterrupt
            real(fd, value)

        with patch.object(os, "fchmod", crash), pytest.raises(KeyboardInterrupt):
            fix_permissions(root)
        assert sum(1 for v in modes(root).values() if v & 0o077) == 6 - stop
        again = fix_permissions(root)
        assert again["complete"] is True and again["changed"] == 6 - stop
        assert scan_permissions(root)["insecure"] == 0


def test_concurrent_remediation_converges(tmp_path):
    root = make_ledger(tmp_path / ".agent-swarm", *(f"m{n}" for n in range(20)))
    barrier, reports = threading.Barrier(4), []

    def work():
        barrier.wait()
        reports.append(fix_permissions(root))

    threads = [threading.Thread(target=work) for _ in range(4)]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    assert [r["complete"] for r in reports] == [True] * 4
    assert not any(v & 0o077 for v in modes(root).values())
    assert fix_permissions(root)["changed"] == 0


def fingerprint(root):
    return {str(p.relative_to(root)): (p.lstat().st_mtime_ns, p.lstat().st_size, p.lstat().st_mode,
                                       p.read_bytes() if p.is_file() else None) for p in (root, *root.rglob("*"))}


@pytest.mark.parametrize("live", [False, True])
def test_scan_leaves_bytes_times_and_listing_unchanged(tmp_path, live):
    root = make_ledger(tmp_path / ".agent-swarm")
    conn = LedgerStore(root).connect()
    conn.execute("INSERT INTO events (mission_id, event_type, timestamp, payload_json) "
                 "VALUES ('m1', 'decision', 't', '{}')")
    if not live:
        conn.close()
    before = fingerprint(root)
    assert scan_permissions(root)["complete"] is True
    assert fingerprint(root) == before and ((root / "ledger.db-wal") in root.iterdir()) is live
    conn.close()


def test_doctor_caps_large_permission_lists_and_fixes_all_entries(tmp_path, capsys, ready):
    root = make_ledger(tmp_path / ".agent-swarm")
    for n in range(LIST_CAP + 15):
        (root / "m1" / "logs" / f"w{n}.log").write_text("log")
    expose(root)
    full = scan_permissions(root)
    total = full["insecure"]
    assert total > LIST_CAP and len(full["findings"]) == total

    code, out = doctor_exit(capsys, root)
    perms = out["permissions"]
    assert code == 0 and perms["scanned"] == full["scanned"] and perms["insecure"] == total
    assert perms["ok"] is False and perms["complete"] is True
    assert len(perms["findings"]) == LIST_CAP
    assert perms["omitted"] == {"findings": total - LIST_CAP}
    assert perms["skipped"] == [] and perms["failures"] == []

    code, fixed_out = doctor_exit(capsys, root, "--fix-permissions")
    fixed = fixed_out["fixed_permissions"]
    assert code == 0 and fixed["ok"] is True and fixed["complete"] is True
    assert fixed["changed"] == total and fixed["remaining"] == 0
    assert len(fixed["entries"]) == LIST_CAP
    assert fixed["omitted"] == {"entries": total - LIST_CAP}
    assert fixed_out["permissions"]["insecure"] == 0
    assert "omitted" not in fixed_out["permissions"]
    assert not any(v & 0o077 for v in modes(root).values())


def test_doctor_has_no_omitted_key_on_small_run(exposed, capsys, ready):
    code, before = doctor_exit(capsys, exposed)
    assert code == 0 and "omitted" not in before["permissions"]
    code, after = doctor_exit(capsys, exposed, "--fix-permissions")
    assert code == 0 and "omitted" not in after["permissions"] and "omitted" not in after["fixed_permissions"]


def test_doctor_caps_skipped_and_failures_under_both_sections(tmp_path, capsys, ready, monkeypatch):
    def fake_scan(_):
        return {
            "ok": False, "complete": False, "scanned": 310, "insecure": LIST_CAP,
            "symlinks_skipped": LIST_CAP + 2, "hardlinks_skipped": 0, "legacy_squad_present": False,
            "findings": [{"path": f"f{i}"} for i in range(LIST_CAP)],
            "skipped": [{"path": f"s{i}"} for i in range(LIST_CAP + 2)],
            "failures": [{"path": f"x{i}"} for i in range(LIST_CAP + 3)],
        }

    def fake_fix(_):
        return {
            "ok": False, "complete": False, "changed": LIST_CAP + 4, "remaining": 1,
            "entries": [{"path": f"e{i}"} for i in range(LIST_CAP + 4)],
            "skipped": [{"path": f"s{i}"} for i in range(LIST_CAP + 1)],
            "failures": [{"path": f"x{i}"} for i in range(LIST_CAP + 5)],
        }

    monkeypatch.setattr(cli, "scan_permissions", fake_scan)
    monkeypatch.setattr(cli, "fix_permissions", fake_fix)
    _, out = doctor_exit(capsys, tmp_path / ".agent-swarm", "--fix-permissions")
    perms, fixed = out["permissions"], out["fixed_permissions"]
    assert len(perms["findings"]) == len(perms["skipped"]) == len(perms["failures"]) == LIST_CAP
    assert perms["omitted"] == {"skipped": 2, "failures": 3}
    assert perms["scanned"] == 310 and perms["insecure"] == LIST_CAP
    assert len(fixed["entries"]) == len(fixed["skipped"]) == len(fixed["failures"]) == LIST_CAP
    assert fixed["omitted"] == {"entries": 4, "skipped": 1, "failures": 5}
    assert fixed["changed"] == LIST_CAP + 4 and fixed["remaining"] == 1

