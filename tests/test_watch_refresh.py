"""Dashboard refreshes track the selected mission without repeatedly folding its history."""

import os
import sqlite3
import stat
from unittest.mock import patch

import pytest

from _isolation import git_ceiling  # noqa: F401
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
            patch.object(cli.time, "sleep", tick):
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
    assert "second" in frames[2] and "third" in frames[3]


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
