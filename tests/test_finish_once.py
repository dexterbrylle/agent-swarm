"""Exactly one MISSION_FINISH, and projections that only ever show committed events."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, projections
from asw.schema import EventType
from asw.store import LedgerStore
from asw.verify import lock_held_out_bundle

ARTIFACTS = ("result.json", "resume.md", "decisions.tsv")


@pytest.fixture
def mission(tmp_path, capsys):
    flags = ["--mission-id", "m1", "--squad-dir", str(tmp_path / "squad")]
    assert cli.main(["start", "o", *flags, "--done", "d", "--base", str(tmp_path)]) == 0
    capsys.readouterr()
    return LedgerStore(tmp_path / "squad"), flags


@pytest.fixture
def g3(mission, tmp_path, capsys):
    """G3 flags for a pinned bundle whose command passes; returns (flags, count of real runs)."""
    _, flags = mission
    for name in ("base", "head"):
        (tmp_path / name / "src").mkdir(parents=True)
        (tmp_path / name / "t.py").write_text("")
    assert cli.main(["start", "--amend", *flags, "--held-out", "t.py", "--held-out-root", str(tmp_path / "base"),
                     "--bundle-dir", str(tmp_path / "bundle")]) == 0
    capsys.readouterr()
    ran = tmp_path / "ran"
    command = [sys.executable, "-c", f"open({str(ran)!r}, 'a').write('x')"]
    return (["--base-repo", str(tmp_path / "base"), "--head", str(tmp_path / "head"),
             "--held-out-bundle", str(tmp_path / "bundle"), "--g3-cmd-json", json.dumps(command)],
            lambda: len(ran.read_text()) if ran.exists() else 0)


def finishes(store):
    return [e for e in store.events("m1") if e.event_type is EventType.MISSION_FINISH]


def consistent(store):
    """Every artifact says what the committed ledger says."""
    out = store.squad_dir / "m1"
    result = json.loads((out / "result.json").read_text())
    state = cli.mission_state(store.events("m1"))
    assert result["status"] == state.status == "FINISHED" and result["event_count"] == state.event_count
    assert "- Status: FINISHED" in (out / "resume.md").read_text()
    assert len((out / "decisions.tsv").read_text().splitlines()) == 1 + len(state.decisions)


def both(call):
    with ThreadPoolExecutor(max_workers=2) as pool:
        return [f.result(timeout=60) for f in [pool.submit(call, i) for i in range(2)]]


def meet_after(monkeypatch, owner, name, barrier):
    """Both callers stop right after ``owner.name`` returns, so each has seen the same state."""
    real = getattr(owner, name)

    def wrapped(*args, **kwargs):
        out = real(*args, **kwargs)
        try:
            barrier.wait(timeout=10)
        except Exception:
            pass  # a later call by one of them
        return out

    monkeypatch.setattr(owner, name, wrapped)


def test_two_callers_that_both_saw_an_active_mission(mission, monkeypatch):
    store, flags = mission
    meet_after(monkeypatch, cli, "_g3_settings", Barrier(2))
    assert both(lambda _: cli.main(["finish", *flags])) == [0, 0]
    assert len(finishes(store)) == 1
    consistent(store)


def test_a_caller_whose_gates_passed_before_the_other_committed(mission, monkeypatch):
    store, flags = mission
    meet_after(monkeypatch, cli, "evaluate_gates", Barrier(2))
    assert both(lambda _: cli.main(["finish", *flags])) == [0, 0]
    assert len(finishes(store)) == 1
    consistent(store)


def test_finished_by_another_caller_before_this_ones_snapshot(mission, g3, capsys, monkeypatch):
    """The second caller read ACTIVE, then lost the race before its snapshot: no G3 run, no second event."""
    store, flags = mission
    g3_flags, runs = g3
    real, nested = cli._g3_settings, []

    def finish_first(*args, **kwargs):
        settings = real(*args, **kwargs)
        if not nested:
            nested.append(None)
            nested[0] = cli.main(["finish", *flags, *g3_flags])
            capsys.readouterr()
        return settings

    monkeypatch.setattr(cli, "_g3_settings", finish_first)
    assert cli.main(["finish", *flags, *g3_flags]) == 0
    out = json.loads(capsys.readouterr().out)
    assert nested == [0] and len(finishes(store)) == 1 and runs() == 1
    assert out["status"] == "FINISHED" and out["gate_results"]["G3"]["status"] == "PASS"
    consistent(store)


def test_concurrent_g3_runs_commit_one_finish(mission, g3, capsys, monkeypatch):
    store, flags = mission
    g3_flags, runs = g3
    meet_after(monkeypatch, cli, "run_clean_base_g3", Barrier(2))
    assert both(lambda _: cli.main(["finish", *flags, *g3_flags])) == [0, 0]
    assert len(finishes(store)) == 1 and runs() == 2
    consistent(store)


def test_a_failing_g3_never_undoes_or_repeats_a_finish(mission, g3, capsys, monkeypatch):
    store, flags = mission
    g3_flags, _ = g3
    real = cli.run_clean_base_g3

    def overtaken(*args, **kwargs):
        monkeypatch.setattr(cli, "run_clean_base_g3", real)
        assert cli.main(["finish", *flags, *g3_flags]) == 0
        capsys.readouterr()
        return {**real(*args, **kwargs), "passed": False}

    monkeypatch.setattr(cli, "run_clean_base_g3", overtaken)
    assert cli.main(["finish", *flags, *g3_flags]) == 0  # the mission is finished, by the other caller
    assert json.loads(capsys.readouterr().out)["gate_results"]["G3"]["passed"] is True
    assert len(finishes(store)) == 1


def test_a_state_change_during_g3_is_never_committed_over(mission, g3, capsys, monkeypatch):
    store, flags = mission
    g3_flags, _ = g3
    real = cli.run_clean_base_g3

    def changed(*args, **kwargs):
        out = real(*args, **kwargs)
        store.append("m1", EventType.DECISION, {"what": "w"}, "lead")
        return out

    monkeypatch.setattr(cli, "run_clean_base_g3", changed)
    assert cli.main(["finish", *flags, *g3_flags]) == 1
    assert "ledger changed" in capsys.readouterr().out and not finishes(store)


def test_g3_and_process_checks_hold_no_write_lock(mission, g3, monkeypatch):
    store, flags = mission
    g3_flags, _ = g3
    unlocked = []

    def probe(owner, name):
        real = getattr(owner, name)

        def wrapped(*args, **kwargs):
            conn = sqlite3.connect(store.db_path, isolation_level=None, timeout=0)
            try:
                conn.execute("BEGIN IMMEDIATE")  # raises if anyone holds the write lock
                conn.execute("ROLLBACK")
                unlocked.append(name)
            finally:
                conn.close()
            return real(*args, **kwargs)

        monkeypatch.setattr(owner, name, wrapped)

    for name in ("run_clean_base_g3", "evaluate_gates", "bundle_digest", "_prune_worktrees"):
        probe(cli, name)
    probe(projections, "write_result_json")
    assert cli.main(["finish", *flags, *g3_flags]) == 0
    assert set(unlocked) == {"run_clean_base_g3", "evaluate_gates", "bundle_digest", "_prune_worktrees",
                             "write_result_json"}


def test_a_retry_after_success_reports_the_same_result(mission, g3, capsys, monkeypatch):
    store, flags = mission
    g3_flags, runs = g3
    assert cli.main(["finish", *flags, *g3_flags]) == 0
    first = json.loads(capsys.readouterr().out)
    events = store.events("m1")
    text = {name: (store.squad_dir / "m1" / name).read_text() for name in ARTIFACTS}
    monkeypatch.setattr(cli, "_git", lambda *a, **k: pytest.fail("nothing is left to clean up"))
    for extra in (g3_flags, []):  # with or without the flags
        assert cli.main(["finish", *flags, *extra]) == 0
        again = json.loads(capsys.readouterr().out)
        assert again["gate_results"] == first["gate_results"] and again["status"] == "FINISHED"
    assert store.events("m1") == events and runs() == 1
    assert text == {name: (store.squad_dir / "m1" / name).read_text() for name in ARTIFACTS}


@pytest.mark.parametrize("broken", ["write_result_json", "write_resume_md", "write_decisions_tsv"])
def test_interruption_while_publishing_is_repaired_by_a_retry(mission, capsys, monkeypatch, broken):
    store, flags = mission
    with monkeypatch.context() as patch:
        patch.setattr(projections, broken, lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt):
            cli.main(["finish", *flags])
    assert len(finishes(store)) == 1  # committed: the ledger decides, the files follow
    assert cli.main(["finish", *flags]) == 0
    assert len(finishes(store)) == 1
    consistent(store)


def test_a_failed_commit_publishes_nothing(mission, capsys, monkeypatch):
    store, flags = mission
    before = sorted(p.name for p in (store.squad_dir / "m1").iterdir()) if (store.squad_dir / "m1").exists() else []
    refuse_commits(monkeypatch)
    assert cli.main(["finish", *flags]) == 2
    monkeypatch.undo()
    assert not finishes(store)
    after = sorted(p.name for p in (store.squad_dir / "m1").iterdir()) if (store.squad_dir / "m1").exists() else []
    assert not set(after) - set(before) & set(ARTIFACTS)


# --- projections ------------------------------------------------------------


def refuse_commits(monkeypatch):
    """Every COMMIT fails, as with a full disk, through the real transaction code."""
    real = LedgerStore.connect

    class Conn:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, *args):
            if sql == "COMMIT":
                raise sqlite3.OperationalError("disk I/O error")
            return self._conn.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    monkeypatch.setattr(LedgerStore, "connect", lambda self: Conn(real(self)))


def decide(flags, what="ship"):
    return cli.main(["decide", *flags, "--role", "lead", "--what", what, "--why", "y", "--evidence", "e",
                     "--result", "r"])


def tsv(store):
    return [line.split("\t")[3] for line in (store.squad_dir / "m1" / "decisions.tsv").read_text().splitlines()[1:]]


def test_a_rolled_back_decision_is_never_published(mission, capsys, monkeypatch):
    store, flags = mission
    assert decide(flags, "one") == 0
    with monkeypatch.context() as patch:
        refuse_commits(patch)
        assert decide(flags, "two") == 2
    assert tsv(store) == ["one"]
    assert [e.payload["what"] for e in store.events("m1") if e.event_type is EventType.DECISION] == ["one"]


def test_a_failed_publish_keeps_the_decision_and_says_so(mission, capsys, monkeypatch):
    """The decision is committed, so failing the command would invite a retry that records it twice."""
    store, flags = mission
    with monkeypatch.context() as patch:
        patch.setattr(projections, "write_decisions_tsv",
                      lambda *a, **k: (_ for _ in ()).throw(OSError("no space")))
        assert decide(flags, "one") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["event"]["payload"]["what"] == "one" and "no space" in out["projection_error"]
    assert not (store.squad_dir / "m1" / "decisions.tsv").exists()
    assert cli.main(["status", *flags, "--write-resume"]) == 0  # the documented repair
    assert tsv(store) == ["one"]


def test_repeated_decisions_are_kept(mission):
    store, flags = mission
    assert [decide(flags, "same") for _ in range(2)] == [0, 0]
    assert tsv(store) == ["same", "same"]


def test_concurrent_decisions_never_lose_a_row(mission, tmp_path):
    store, flags = mission
    src = str(Path(cli.__file__).resolve().parents[1])
    procs = [subprocess.Popen(
        [sys.executable, "-m", "asw.cli", "decide", *flags, "--role", "lead", "--what", f"d{i}", "--why", "y",
         "--evidence", "e", "--result", "r"],
        env={**os.environ, "PYTHONPATH": src}, stdout=subprocess.DEVNULL) for i in range(6)]
    assert [p.wait(timeout=60) for p in procs] == [0] * 6
    assert sorted(tsv(store)) == [f"d{i}" for i in range(6)]
    assert tsv(store) == [e.payload["what"] for e in store.events("m1") if e.event_type is EventType.DECISION]


def test_an_older_snapshot_never_overwrites_a_newer_one(mission, monkeypatch):
    """The first publisher stalls after rendering; a later decision must still end up in the file."""
    store, flags = mission
    rendered, resume = Event(), Event()
    real, calls = projections.write_decisions_tsv, []

    def stalled(*args, **kwargs):
        calls.append(None)
        if len(calls) == 1:
            rendered.set()
            assert resume.wait(timeout=10)
        return real(*args, **kwargs)

    monkeypatch.setattr(projections, "write_decisions_tsv", stalled)
    with ThreadPoolExecutor(max_workers=2) as pool:
        slow = pool.submit(decide, flags, "old")
        assert rendered.wait(timeout=10)
        fast = pool.submit(decide, flags, "new")
        while len([e for e in store.events("m1") if e.event_type is EventType.DECISION]) < 2:
            pass  # the second decision commits without waiting for the first one's files
        resume.set()
        assert (slow.result(timeout=10), fast.result(timeout=10)) == (0, 0)
    assert tsv(store) == ["old", "new"]


def test_status_rebuilds_missing_files(mission, capsys):
    store, flags = mission
    assert decide(flags) == 0 and cli.main(["finish", *flags]) == 0
    out = store.squad_dir / "m1"
    text = {name: (out / name).read_text() for name in ARTIFACTS}
    for name in ARTIFACTS:
        (out / name).unlink()
    for _ in range(2):
        assert cli.main(["status", *flags, "--write-resume"]) == 0
        assert text == {name: (out / name).read_text() for name in ARTIFACTS}
