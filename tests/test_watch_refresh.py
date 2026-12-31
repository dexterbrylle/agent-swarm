"""Dashboard refreshes track the selected mission without repeatedly folding its history."""

import os
import sqlite3
import stat
from unittest.mock import patch

import pytest

from _isolation import git_ceiling  # noqa: F401
from _sleep import loop_sleep
from asw import cli
from asw.schema import EventType
from asw.store import LedgerStore


def watch(squad, *steps, mission=None):
    frames = []
    changes = iter(steps)

    def tick(_):
        change = next(changes, None)
        if change is None:
            raise KeyboardInterrupt
        change()

    flags = ["--mission-id", mission] if mission else []
    with patch("builtins.print", side_effect=lambda text, **kw: frames.append(text)), \
            patch.object(cli.time, "sleep", loop_sleep(tick)):
        assert cli.main(["status", "--watch", "--squad-dir", str(squad), *flags]) == 0
    return frames


def test_idle_refresh_keeps_clock_and_liveness_live(tmp_path):
    store = LedgerStore.init(tmp_path, clock=lambda: "2026-01-01T00:00:00Z")
    store.append("m", EventType.MISSION_INIT)
    store.append("m", EventType.WORKER_SPAWNING, {}, "coder")
    times = [f"2026-01-01T00:00:0{n}Z" for n in (1, 2, 3)]
    with patch.object(cli, "mission_state", wraps=cli.mission_state) as fold, \
            patch.object(cli, "evaluate_gates", wraps=cli.evaluate_gates) as gates, \
            patch.object(cli, "utc_now", side_effect=times):
        first, second, third = watch(tmp_path, lambda: None,
                                     lambda: store.append("m", EventType.WORKER_FAIL, {}, "coder"))
    assert "1s" in first and "2s" in second and "Next: failed coder" in third
    assert gates.call_count == 3
    assert fold.call_count == 2


def test_watch_follows_current_and_falls_back_to_latest_init(tmp_path):
    store = LedgerStore.init(tmp_path)
    store.append("a", EventType.MISSION_INIT, {"objective": "first"})
    store.append("b", EventType.MISSION_INIT, {"objective": "second"})
    store.append("a", EventType.DECISION)
    current = tmp_path / "current"
    current.write_text("a")
    frames = watch(tmp_path, lambda: current.write_text("missing"), current.unlink,
                   lambda: store.append("c", EventType.MISSION_INIT, {"objective": "third"}))
    assert "first" in frames[0] and "Unknown mission" in frames[1]
    assert "second" in frames[2] and "second" in frames[3]


@pytest.mark.parametrize("in_place", [True, False])
def test_replaced_ledger_with_identical_sequence_requires_fresh_snapshot(tmp_path, in_place):
    store = LedgerStore.init(tmp_path / "squad")
    other = LedgerStore.init(tmp_path / "other")
    store.append("m", EventType.MISSION_INIT, {"objective": "original"})
    other.append("m", EventType.MISSION_INIT, {"objective": "replacement"})

    def replace():
        if in_place:
            store.db_path.write_bytes(other.db_path.read_bytes())
        else:
            other.db_path.replace(store.db_path)

    first, second = watch(store.squad_dir, replace, mission="m")
    assert "original" in first and "replacement" in second


@pytest.mark.parametrize("flags", [[], ["--events"]])
def test_status_decodes_each_event_only_once(tmp_path, capsys, flags):
    store = LedgerStore.init(tmp_path)
    store.append("m", EventType.MISSION_INIT)
    store.append("m", EventType.DECISION)
    store.append("another", EventType.MISSION_INIT)
    with patch("asw.store.json.loads", wraps=cli.json.loads) as decode:
        assert cli.main(["status", "--squad-dir", str(tmp_path), "--mission-id", "m", *flags]) == 0
    assert "another" not in capsys.readouterr().out
    assert decode.call_count == 2


def test_watch_neutralizes_terminal_controls(tmp_path):
    store = LedgerStore.init(tmp_path)
    escape = "\x1b[2J\x9b\r"
    store.append("m", EventType.MISSION_INIT, {"objective": escape, "budget": {"max_spawns": escape}})
    store.append("m", EventType.WORKER_SPAWNING, {"harness": escape, "provider_family": escape}, "coder")
    frame, = watch(tmp_path)
    assert all(c.isprintable() or c == "\n" for c in frame)


def test_b3_unpinned_watch_keeps_shown_mission_until_current_changes(tmp_path):
    store = LedgerStore.init(tmp_path)
    store.append("a", EventType.MISSION_INIT, {"objective": "mission A"})
    store.append("b", EventType.MISSION_INIT, {"objective": "mission B newer"})
    current = tmp_path / "current"
    current.write_text("a")
    frames = watch(tmp_path, current.unlink,
                   lambda: store.append("a", EventType.DECISION),
                   lambda: current.write_text("b"))
    assert "mission A" in frames[0]
    assert "mission A" in frames[1] and "mission B newer" not in frames[1]
    assert "mission A" in frames[2] and "mission B newer" not in frames[2]
    assert "mission B newer" in frames[3] and "mission A" not in frames[3]


@pytest.mark.parametrize("remove_current", [True, False])
def test_b3_watch_recovers_when_replacement_lacks_shown_mission(tmp_path, remove_current):
    store = LedgerStore.init(tmp_path / "squad")
    store.append("a", EventType.MISSION_INIT, {"objective": "old A"})
    (store.squad_dir / "current").write_text("a")
    other = LedgerStore.init(tmp_path / "other")
    other.append("x", EventType.MISSION_INIT, {"objective": "replacement X"})

    def replace():
        other.db_path.replace(store.db_path)

    first = (lambda: (store.squad_dir / "current").unlink()) if remove_current else (lambda: None)
    frames = watch(store.squad_dir, first, replace)
    assert "old A" in frames[0] and "old A" in frames[1]
    assert "replacement X" in frames[2] and "Unknown mission" not in frames[2]


def test_e2_pin_after_recovery_remembers_ignored_current(tmp_path, monkeypatch):
    squad = tmp_path / "squad"
    store = LedgerStore.init(squad, clock=lambda: "2026-01-01T00:00:00Z")
    store.append("a", EventType.MISSION_INIT, {"objective": "old A"})
    (squad / "current").write_text("a")
    other = LedgerStore.init(tmp_path / "other", clock=lambda: "2026-01-01T00:00:00Z")
    other.append("b", EventType.MISSION_INIT, {"objective": "recovered B"})

    from asw import tui

    snaps = []

    def fake_run(**kwargs):
        poll = kwargs["poll_fn"]
        snaps.append(poll(None))
        other.db_path.replace(store.db_path)
        snaps.append(poll(None))
        snaps.append(poll("b"))
        snaps.append(poll(None))
        store.append("c", EventType.MISSION_INIT, {"objective": "mission C"})
        (squad / "current").write_text("c")
        snaps.append(poll(None))
        return 0

    monkeypatch.setattr(tui, "run_tui", fake_run)
    assert cli.main(["watch", "--render-tui", "--squad-dir", str(squad), "--interval", "0.01"]) == 0
    assert snaps[0].mission_id == "a" and "old A" in snaps[0].objective
    assert snaps[1].mission_id == "b" and "recovered B" in snaps[1].objective
    assert snaps[2].mission_id == "b" and "recovered B" in snaps[2].objective
    assert snaps[3].mission_id == "b" and "recovered B" in snaps[3].objective
    assert "Unknown mission" not in snaps[3].reason
    assert snaps[4].mission_id == "c" and "mission C" in snaps[4].objective


@pytest.mark.parametrize("view", ["plain", "tui"])
@pytest.mark.parametrize("mode", ["once", "continuous"])
def test_b4_clean_closed_ledger_reads_create_no_files(tmp_path, capsys, monkeypatch, view, mode):
    squad = tmp_path / "squad"
    store = LedgerStore.init(squad, clock=lambda: "2026-01-01T00:00:00Z")
    store.append("m", EventType.MISSION_INIT, {"objective": "read only"})
    before = store.db_path.read_bytes()
    flags = ["watch", *(["--render-tui"] if view == "tui" else []), "--squad-dir", str(squad)]
    if mode == "once":
        assert cli.main([*flags, "--once"]) == 0
    elif view == "tui":
        from asw import tui

        def fake_run(**kwargs):
            for _ in range(2):
                kwargs["poll_fn"](kwargs.get("mission_id"))
            return 0

        monkeypatch.setattr(tui, "run_tui", fake_run)
        assert cli.main([*flags, "--interval", "0.01"]) == 0
    else:
        calls = []

        def stop(_):
            calls.append(1)
            if len(calls) >= 2:
                raise KeyboardInterrupt

        monkeypatch.setattr(cli.time, "sleep", loop_sleep(stop, 0.01))
        assert cli.main([*flags, "--interval", "0.01"]) == 0
    capsys.readouterr()
    assert sorted(path.name for path in squad.iterdir()) == ["ledger.db"]
    assert store.db_path.read_bytes() == before


def test_b4_continuous_watch_sees_open_wal_and_checkpointed_events(tmp_path):
    store = LedgerStore.init(tmp_path / "squad", clock=lambda: "2026-01-01T00:00:00Z")
    store.append("m", EventType.MISSION_INIT, {"objective": "wal"})
    writer = {}

    def open_writer():
        conn = store.connect()
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO events (mission_id, event_type, role, timestamp, payload_json) VALUES (?,?,?,?,?)",
            ("m", "worker_spawning", "coder", "2026-01-01T00:00:01Z", '{"model":"wal-open"}'),
        )
        conn.execute("COMMIT")
        writer["conn"] = conn
        assert (store.db_path.parent / "ledger.db-wal").exists()

    def close_writer():
        writer["conn"].close()
        assert not (store.db_path.parent / "ledger.db-wal").exists()

    frames = watch(store.squad_dir, open_writer, close_writer,
                   lambda: store.append("m", EventType.WORKER_FAIL, {"reason": "closed"}, "coder"))
    assert "wal-open" in frames[1]
    assert "wal-open" in frames[2]
    assert "Next: failed coder" in frames[3]


def test_viewer_never_recreates_disappearing_database(tmp_path):
    store = LedgerStore.init(tmp_path)
    store.db_path.rename(tmp_path / "moved")
    with pytest.raises(sqlite3.OperationalError):
        store.status_events("m")
    assert not store.db_path.exists()


@pytest.mark.skipif(os.name != "posix", reason="Unix directory permissions")
def test_new_ledger_directory_is_private_and_existing_modes_are_preserved(tmp_path):
    new = tmp_path / "new"
    existing = tmp_path / "existing"
    existing.mkdir()
    existing.chmod(0o750)
    LedgerStore.init(new)
    LedgerStore.init(existing)
    assert stat.S_IMODE(new.stat().st_mode) == 0o700
    assert stat.S_IMODE(existing.stat().st_mode) == 0o750


def test_d1_busy_writer_never_retries_a_locked_read(tmp_path, monkeypatch):
    from asw import store as store_module

    store = LedgerStore.init(tmp_path / "squad", clock=lambda: "2026-01-01T00:00:00Z")
    store.append("m", EventType.MISSION_INIT, {"objective": "busy"})
    writer = store.connect()
    try:
        writer.execute(
            "INSERT INTO events (mission_id, event_type, role, timestamp, payload_json) VALUES (?,?,?,?,?)",
            ("m", "worker_spawning", "coder", "2026-01-01T00:00:01Z", '{"model":"open-wal"}'),
        )
        assert (store.squad_dir / "ledger.db-wal").exists()
        real_open = store_module._open_database
        calls = []

        def racing_open(db_path, mode, **kwargs):
            calls.append((mode, kwargs.get("immutable")))
            if len(calls) > 3:
                raise AssertionError("status_events retried a normal locked read")
            stat = store.db_path.stat()
            os.utime(store.db_path, ns=(stat.st_atime_ns, stat.st_mtime_ns + len(calls)))
            return real_open(db_path, mode, **kwargs)

        monkeypatch.setattr(store_module, "_open_database", racing_open)
        events = store.status_events("m")
    finally:
        writer.close()
    assert [event.event_type for event in events] == [EventType.MISSION_INIT, EventType.WORKER_SPAWNING]
    assert len(calls) == 1


def test_d1_stale_immutable_read_is_retried_when_sidecars_race(tmp_path, monkeypatch):
    from asw import store as store_module

    store = LedgerStore.init(tmp_path / "squad", clock=lambda: "2026-01-01T00:00:00Z")
    store.append("m", EventType.MISSION_INIT, {"objective": "init"})
    writer1 = store.connect()
    assert (store.squad_dir / "ledger.db-wal").exists()
    real_open = store_module._open_database
    state = {}

    def racing_open(db_path, mode, **kwargs):
        if not state:
            writer1.close()
            conn = real_open(db_path, mode, **kwargs)
            writer2 = real_open(db_path, "rw")
            writer2.execute(
                "INSERT INTO events (mission_id, event_type, role, timestamp, payload_json) VALUES (?,?,?,?,?)",
                ("m", "decision", None, "2026-01-01T00:00:01Z", '{"what":"committed during open"}'),
            )
            state["conn"], state["writer2"] = conn, writer2
            return conn
        raise AssertionError("unexpected second open")

    monkeypatch.setattr(store_module, "_open_database", racing_open)
    try:
        events = store.status_events("m")
    finally:
        state["writer2"].close()
    assert any(event.event_type is EventType.DECISION
               and event.payload.get("what") == "committed during open" for event in events)


def test_d2_keyboard_interrupt_is_not_swallowed_by_retry(tmp_path, monkeypatch):
    from asw import store as store_module

    store = LedgerStore.init(tmp_path / "squad", clock=lambda: "2026-01-01T00:00:00Z")
    store.append("m", EventType.MISSION_INIT, {"objective": "init"})
    real_select = store_module._select_events
    fired = []

    def interrupting_select(conn, mission_id):
        events = real_select(conn, mission_id)
        if not fired:
            fired.append(1)
            store.append("m", EventType.DECISION, {"what": "changed during read"})
            raise KeyboardInterrupt
        return events

    monkeypatch.setattr(store_module, "_select_events", interrupting_select)
    with pytest.raises(KeyboardInterrupt):
        store.status_events("m")


@pytest.mark.parametrize("view", ["plain", "tui"])
def test_d7_recovered_mission_stays_until_current_changes(tmp_path, monkeypatch, view):
    squad = tmp_path / "squad"
    store = LedgerStore.init(squad, clock=lambda: "2026-01-01T00:00:00Z")
    store.append("a", EventType.MISSION_INIT, {"objective": "old A"})
    (squad / "current").write_text("a")
    other = LedgerStore.init(tmp_path / "other", clock=lambda: "2026-01-01T00:00:00Z")
    other.append("x", EventType.MISSION_INIT, {"objective": "replacement X"})
    other.append("y", EventType.MISSION_INIT, {"objective": "newest Y"})

    def replace():
        other.db_path.replace(store.db_path)

    def noop():
        pass

    def switch_current():
        (squad / "current").write_text("x")

    steps = [replace, noop, noop, switch_current]
    if view == "plain":
        frames = watch(squad, *steps)
        assert "old A" in frames[0]
        assert all("newest Y" in frame and "Unknown mission" not in frame for frame in frames[1:4])
        assert "replacement X" in frames[4] and "newest Y" not in frames[4]
    else:
        from asw import tui

        snaps = []

        def fake_run(**kwargs):
            poll = kwargs["poll_fn"]
            mission = kwargs.get("mission_id")
            snaps.append(poll(mission))
            for step in steps:
                step()
                snaps.append(poll(mission))
            return 0

        monkeypatch.setattr(tui, "run_tui", fake_run)
        assert cli.main(["watch", "--render-tui", "--squad-dir", str(squad), "--interval", "0.01"]) == 0
        assert snaps[0].mission_id == "a"
        assert all(snap.mission_id == "y" and "Unknown mission" not in snap.reason for snap in snaps[1:4])
        assert snaps[4].mission_id == "x"
