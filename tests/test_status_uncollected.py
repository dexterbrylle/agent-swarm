"""``asw status`` flags a worker whose process exited but whose result nobody collected.

Status stays read-only: the stored state is kept and the ledger gets no event.
"""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, spawn
from asw.schema import EventType
from asw.store import LedgerStore


@pytest.fixture
def mission(tmp_path):
    store = LedgerStore.init(tmp_path / "squad")
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    return store


@pytest.fixture
def procs():
    started: list[subprocess.Popen] = []
    yield started
    for proc in started:
        proc.kill()
        proc.wait(timeout=10)


def launch(procs, script: str) -> subprocess.Popen:
    proc = subprocess.Popen([sys.executable, "-c", script], start_new_session=True,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    procs.append(proc)
    return proc


def record(store, role: str, proc: subprocess.Popen, pid_start: str | None = None, *,
           dispatch_mode: str = "headless") -> None:
    token = f"tok-{role}"
    store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": token, "dispatch_mode": dispatch_mode}, role)
    store.append("m1", EventType.WORKER_RUNNING,
                 {"pid": proc.pid, "pgid": proc.pid, "spawn_token": token,
                  "pid_start": pid_start or spawn._process_info(proc.pid)[1]}, role)


def status(store, capsys) -> dict:
    capsys.readouterr()
    assert cli.main(["status", "--mission-id", "m1", "--squad-dir", str(store.squad_dir)]) == 0
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("dispatch_mode", ["headless", "herdr-core"])
def test_exited_worker_needs_collect(mission, procs, capsys, dispatch_mode):
    proc = launch(procs, "pass")
    record(mission, "coder", proc, dispatch_mode=dispatch_mode)
    proc.wait(timeout=10)  # exited and reaped: the pid is gone
    out = status(mission, capsys)
    assert out["workers"]["coder"]["state"] == "RUNNING"  # stored state is kept
    assert out["workers"]["coder"]["needs_collect"] is True
    assert out["uncollected"] == ["coder"]
    assert "asw collect" in out["next_step"]


def test_exited_but_unreaped_zombie_needs_collect(mission, procs, capsys):
    proc = launch(procs, "pass")
    record(mission, "coder", proc)
    while spawn._process_info(proc.pid) and not spawn._process_info(proc.pid)[0].startswith("Z"):
        pass  # the parent (this test) has not waited, so the exited child is a zombie
    out = status(mission, capsys)
    assert out["workers"]["coder"]["needs_collect"] is True
    assert out["uncollected"] == ["coder"]


def test_live_worker_does_not_need_collect(mission, procs, capsys):
    proc = launch(procs, "import time; time.sleep(30)")
    record(mission, "coder", proc)
    out = status(mission, capsys)
    assert out["workers"]["coder"]["state"] == "RUNNING"
    assert out["workers"]["coder"]["needs_collect"] is False
    assert out["uncollected"] == []
    assert "asw collect" not in out.get("next_step", "")


def test_recycled_pid_counts_as_exited(mission, procs, capsys):
    proc = launch(procs, "import time; time.sleep(30)")
    record(mission, "coder", proc, pid_start="Mon Jan  1 00:00:00 2001")  # same pid, other start time
    out = status(mission, capsys)
    assert out["workers"]["coder"]["needs_collect"] is True
    assert out["uncollected"] == ["coder"]


def test_mixed_workers_list_only_the_exited(mission, procs, capsys):
    gone, live = launch(procs, "pass"), launch(procs, "import time; time.sleep(30)")
    record(mission, "gone", gone)
    record(mission, "live", live)
    gone.wait(timeout=10)
    out = status(mission, capsys)
    assert out["uncollected"] == ["gone"]
    assert out["workers"]["live"]["needs_collect"] is False


def test_status_writes_no_ledger_events(mission, procs, capsys):
    proc = launch(procs, "pass")
    record(mission, "coder", proc)
    proc.wait(timeout=10)
    before = mission.events("m1")
    status(mission, capsys)
    status(mission, capsys)
    assert mission.events("m1") == before
