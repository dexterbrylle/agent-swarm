"""Tests for collect --any, live budget enforcement, and real finish times (ended_at)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from asw import cli, spawn, web, web_lead
from asw.schema import EventType
from asw.store import LedgerStore, active_workers
from asw.watch_log import worker_log_mtime
from _isolation import git_ceiling  # noqa: F401


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _result_json(role: str, summary: str = "ok") -> str:
    return json.dumps({
        "role": role, "status": "PASS", "summary": summary,
        "claims": [], "artifacts": [], "blocked_reason": None,
    })


def _pi_line(tokens: int, cost: float, text: str = "") -> str:
    return json.dumps({
        "type": "message_end",
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": text}] if text else [],
            "usage": {"input": tokens, "output": 0, "cacheRead": 0, "cacheWrite": 0,
                      "cost": {"total": cost}},
        },
    }) + "\n"


def _init_mission(tmp_path: Path, **budget: object) -> tuple[LedgerStore, list[str]]:
    squad = tmp_path / "squad"
    store = LedgerStore.init(squad)
    store.append("m1", EventType.MISSION_INIT, {"objective": "test", "budget": budget})
    return store, ["--mission-id", "m1", "--squad-dir", str(squad)]


def _log_path(store: LedgerStore, role: str, token: str) -> Path:
    path = store.squad_dir / "m1" / "logs" / f"{role}-{token}.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _append(
    store: LedgerStore, event_type: EventType, payload: dict[str, object],
    role: str | None = None, *, ts: str | None = None,
) -> None:
    if ts is None:
        store.append("m1", event_type, payload, role)
        return
    prev = store.clock
    store.clock = lambda: ts
    try:
        store.append("m1", event_type, payload, role)
    finally:
        store.clock = prev


def _launch_stub(
    store: LedgerStore, role: str, script: str, *, harness: str = "pi",
    streams_output: bool = True, spawned_at: str | None = None,
    limits: dict[str, object] | None = None,
) -> tuple[str, Path, subprocess.Popen[bytes]]:
    token = uuid.uuid4().hex
    log = _log_path(store, role, token)
    log.write_text("", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-u", "-c", script, str(log)],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    info = spawn._process_info(proc.pid)
    pid_start = info[1] if info else None
    spawning = {
        "spawn_token": token,
        "harness": harness,
        "provider_family": "pi",
        "log_path": str(log),
        "prompt_path": str(log.with_suffix(".prompt")),
        "dispatch_mode": "headless",
        "streams_output": streams_output,
        **({"limits": limits} if limits else {}),
    }
    _append(store, EventType.WORKER_SPAWNING, spawning, role, ts=spawned_at)
    _append(store, EventType.WORKER_RUNNING, {
        "spawn_token": token, "pid": proc.pid, "pgid": os.getpgid(proc.pid),
        "pid_start": pid_start, "log_path": str(log), "dispatch_mode": "headless",
        "streams_output": streams_output,
    }, role, ts=spawned_at)
    return token, log, proc


def _add_exited_worker(
    store: LedgerStore, role: str, *, mtime: float | None, content: str,
    harness: str = "claude", spawned_at: str | None = None,
) -> tuple[str, Path | None]:
    token = uuid.uuid4().hex
    log: Path | None = None
    if mtime is not None:
        log = _log_path(store, role, token)
        log.write_text(content, encoding="utf-8")
        os.utime(log, (mtime, mtime))
    _append(store, EventType.WORKER_SPAWNING, {
        "spawn_token": token, "harness": harness, "provider_family": harness,
        "log_path": str(log) if log else "", "dispatch_mode": "headless",
    }, role, ts=spawned_at)
    # Use a guaranteed-dead pid via a short exited process.
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait(timeout=10)
    _append(store, EventType.WORKER_RUNNING, {
        "spawn_token": token, "pid": dead.pid, "pgid": dead.pid,
        "pid_start": "dead-start-time", "log_path": str(log) if log else "",
        "dispatch_mode": "headless",
    }, role, ts=spawned_at)
    return token, log


def _run_json(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict]:
    code = cli.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


# --- collect-any ------------------------------------------------------------


def test_collect_any_flags_and_validation(tmp_path, capsys):
    _store, flags = _init_mission(tmp_path)
    for bad in (
        ("collect", *flags, "--any", "w1"),
        ("collect", *flags, "--any", "--fail", "x"),
        ("collect", *flags, "--any", "--result-file", str(tmp_path / "r.json")),
        ("collect", *flags, "--any", "--no-block"),
        ("collect", *flags),
        ("collect", *flags, "w1", "--timeout", "1"),
        ("collect", *flags, "--any", "--timeout", "-1"),
        ("collect", *flags, "--any", "--timeout", "nan"),
    ):
        code, out = _run_json(capsys, *bad)
        assert code != 0, f"expected failure for {bad}: {out}"


def test_collect_any_no_active_workers(tmp_path, capsys):
    _store, flags = _init_mission(tmp_path)
    code, out = _run_json(capsys, "collect", *flags, "--any")
    assert code == 0 and out["ok"] is True
    assert out["outcome"] == "no_active_workers" and out["role"] is None


def test_collect_any_timeout_records_nothing(tmp_path, capsys):
    store, flags = _init_mission(tmp_path)
    _, _, proc = _launch_stub(store, "slow", "import time; time.sleep(10)")
    try:
        code, out = _run_json(capsys, "collect", *flags, "--any", "--timeout", "0.1", "--poll-interval", "0.02")
        assert code == 0 and out["ok"] is True
        assert out["outcome"] == "timeout" and out["role"] is None
        assert not [e for e in store.events("m1")
                    if e.event_type in (EventType.WORKER_COMPLETE, EventType.WORKER_FAIL)]
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_collect_any_exited_first_in_finish_order(tmp_path, capsys):
    store, flags = _init_mission(tmp_path)
    now = time.time()
    spawned = _iso(datetime.fromtimestamp(now - 60, timezone.utc))
    _add_exited_worker(store, "later", mtime=now - 10, content=_result_json("later"), spawned_at=spawned)
    _add_exited_worker(store, "first", mtime=now - 30, content=_result_json("first"), spawned_at=spawned)
    _, _, proc = _launch_stub(store, "running", "import time; time.sleep(10)")
    try:
        code, out = _run_json(capsys, "collect", *flags, "--any", "--poll-interval", "0.02")
        assert code == 0 and out["role"] == "first" and out["outcome"] == "complete"
        code, out = _run_json(capsys, "collect", *flags, "--any", "--poll-interval", "0.02")
        assert code == 0 and out["role"] == "later" and out["outcome"] == "complete"
        assert active_workers(spawn.mission_state(store.events("m1"))) == ["running"]
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_collect_any_keeps_per_worker_limits_and_rebinds_token(tmp_path, capsys):
    store, flags = _init_mission(tmp_path)
    _, _, slow = _launch_stub(store, "silent_ok", "import time; time.sleep(10)", streams_output=False)
    # Write a fresh timestamp so fast_stall starts silent right now and hits stall=0.2 first.
    _, _, stalled = _launch_stub(store, "fast_stall", "import time; time.sleep(10)", streams_output=True)
    try:
        code, out = _run_json(
            capsys, "collect", *flags, "--any", "--stall", "0.2", "--wall-timeout", "5", "--poll-interval", "0.02",
        )
        assert code != 0 and out["role"] == "fast_stall" and out["reason"] == "no_output_stall"
        assert active_workers(spawn.mission_state(store.events("m1"))) == ["silent_ok"]
    finally:
        for p in (slow, stalled):
            p.kill()
            p.wait(timeout=5)


def test_collect_any_concurrent_calls_record_each_launch_once(tmp_path):
    store, flags = _init_mission(tmp_path)
    script = (
        "import json, sys, time; p = sys.argv[1]; "
        "time.sleep(0.15); "
        "open(p, 'w').write(sys.argv[2])"
    )
    procs = []
    for role in ("w1", "w2"):
        token = uuid.uuid4().hex
        log = _log_path(store, role, token)
        log.write_text("", encoding="utf-8")
        proc = subprocess.Popen(
            [sys.executable, "-c", script, str(log), _result_json(role)],
            start_new_session=True,
        )
        info = spawn._process_info(proc.pid)
        store.append("m1", EventType.WORKER_SPAWNING, {
            "spawn_token": token, "harness": "claude", "provider_family": "anthropic",
            "log_path": str(log), "dispatch_mode": "headless",
        }, role)
        store.append("m1", EventType.WORKER_RUNNING, {
            "spawn_token": token, "pid": proc.pid, "pgid": os.getpgid(proc.pid),
            "pid_start": info[1] if info else None, "log_path": str(log),
            "dispatch_mode": "headless",
        }, role)
        procs.append(proc)

    def run_one(_: int) -> tuple[int, dict]:
        # Run as subprocess so stdout capture is thread-safe.
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
        cp = subprocess.run(
            [sys.executable, "-c", "import sys; from asw.cli import main; raise SystemExit(main(sys.argv[1:]))",
             "collect", *flags, "--any", "--poll-interval", "0.02"],
            env=env, capture_output=True, text=True, timeout=30,
        )
        assert cp.stdout.strip(), f"empty stdout (rc={cp.returncode}): {cp.stderr}"
        return cp.returncode, json.loads(cp.stdout)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(run_one, range(2)))
        assert [code for code, _ in results] == [0, 0]
        assert sorted(out["role"] for _, out in results) == ["w1", "w2"]
        completes = [e for e in store.events("m1") if e.event_type is EventType.WORKER_COMPLETE]
        assert sorted(e.role for e in completes) == ["w1", "w2"]
    finally:
        for p in procs:
            p.wait(timeout=5)


def test_collect_any_rechooses_if_spawn_token_changes(tmp_path, capsys, monkeypatch):
    store, flags = _init_mission(tmp_path)
    now = time.time()
    spawned = _iso(datetime.fromtimestamp(now - 60, timezone.utc))
    old_tok, _ = _add_exited_worker(store, "w1", mtime=now - 30, content=_result_json("w1"), spawned_at=spawned)
    _add_exited_worker(store, "w2", mtime=now - 10, content=_result_json("w2"), spawned_at=spawned)
    real_collect_role = cli._collect_role
    swapped = False

    def swap_once(args, st, role, **kwargs):
        nonlocal swapped
        if not swapped and role == "w1" and kwargs.get("expected_token") == old_tok:
            swapped = True
            new_tok = uuid.uuid4().hex
            new_log = _log_path(st, "w1", new_tok)
            new_log.write_text(_result_json("w1", "relaunched"), encoding="utf-8")
            os.utime(new_log, (now - 5, now - 5))
            st.append("m1", EventType.WORKER_REAP, {"reason": "retry"}, "w1")
            st.append("m1", EventType.WORKER_SPAWNING, {
                "spawn_token": new_tok, "harness": "claude", "provider_family": "anthropic",
                "log_path": str(new_log), "dispatch_mode": "headless",
            }, "w1")
            dead = subprocess.Popen([sys.executable, "-c", "pass"])
            dead.wait(timeout=10)
            st.append("m1", EventType.WORKER_RUNNING, {
                "spawn_token": new_tok, "pid": dead.pid, "pgid": dead.pid,
                "pid_start": "dead-start-time", "log_path": str(new_log),
                "dispatch_mode": "headless",
            }, "w1")
        return real_collect_role(args, st, role, **kwargs)

    monkeypatch.setattr(cli, "_collect_role", swap_once)
    code, out = _run_json(capsys, "collect", *flags, "--any", "--poll-interval", "0.02")
    assert swapped is True
    assert code == 0 and out["role"] == "w2" and out["outcome"] == "complete"


def test_collect_any_web_lead_rules(tmp_path):
    project = tmp_path / "repo"
    squad = project / ".agent-swarm"
    squad.mkdir(parents=True)
    for ok_cmd in (
        "asw collect --mission-id m --any",
        "asw collect --mission-id m --any --timeout 30",
        "asw collect --mission-id m w1",
    ):
        allowed, reason = web_lead.check_lead_command(ok_cmd, "m", str(squad), str(project))
        assert allowed, f"{ok_cmd!r} refused: {reason}"
    for bad_cmd in (
        "asw collect --mission-id m",
        "asw collect --mission-id m --any w1",
        "asw collect --mission-id m --any --fail x",
        "asw collect --mission-id m --any --no-block",
        "asw collect --mission-id m w1 --timeout 30",
    ):
        allowed, _ = web_lead.check_lead_command(bad_cmd, "m", str(squad), str(project))
        assert not allowed, f"{bad_cmd!r} unexpectedly allowed"


# --- live-budget ------------------------------------------------------------


def test_live_budget_stops_single_collect(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "BUDGET_CHECK_INTERVAL_S", 0.05)
    store, flags = _init_mission(tmp_path, max_tokens=100, max_usd=10.0)
    # Write usage after launch so worker is still running when budget triggers.
    script = (
        "import sys, time; "
        f"open(sys.argv[1], 'a').write({_pi_line(150, 0.25)!r}); "
        "time.sleep(10)"
    )
    _, _, proc = _launch_stub(store, "burner", script, harness="pi")
    try:
        code, out = _run_json(capsys, "collect", *flags, "burner", "--poll-interval", "0.02")
        assert code != 0 and out["outcome"] == "failed"
        assert out["reason"].startswith("budget_exceeded: max_tokens")
        fail_ev = [e for e in store.events("m1") if e.event_type is EventType.WORKER_FAIL][-1]
        assert fail_ev.payload["tokens_used"] == 150
        assert fail_ev.payload["cost_usd"] == 0.25
        assert proc.wait(timeout=5) is not None
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_live_budget_any_stops_highest_spender(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "BUDGET_CHECK_INTERVAL_S", 0.05)
    store, flags = _init_mission(tmp_path, max_usd=1.0, max_tokens=100_000)
    low_script = f"import sys, time; open(sys.argv[1], 'a').write({_pi_line(50, 0.40)!r}); time.sleep(10)"
    high_script = f"import sys, time; open(sys.argv[1], 'a').write({_pi_line(50, 0.80)!r}); time.sleep(10)"
    _, low_log, low = _launch_stub(store, "low", low_script, harness="pi")
    _, high_log, high = _launch_stub(store, "high", high_script, harness="pi")
    # Wait until both logs have been written so the test isn't racing startup.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and (low_log.stat().st_size == 0 or high_log.stat().st_size == 0):
        time.sleep(0.02)
    try:
        code, out = _run_json(capsys, "collect", *flags, "--any", "--poll-interval", "0.02")
        assert code != 0 and out["role"] == "high"
        assert out["reason"].startswith("budget_exceeded: max_usd")
        assert active_workers(spawn.mission_state(store.events("m1"))) == ["low"]
        assert high.wait(timeout=5) is not None
        assert low.poll() is None
    finally:
        for p in (low, high):
            if p.poll() is None:
                p.kill()
                p.wait(timeout=5)


def test_live_budget_exited_worker_completes_when_over_budget(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "BUDGET_CHECK_INTERVAL_S", 0.01)
    store, flags = _init_mission(tmp_path, max_usd=0.5, max_tokens=100)
    store.append("m1", EventType.WORKER_COMPLETE, {
        "result": {"role": "prior", "status": "PASS", "summary": "s", "tokens_used": 200, "cost_usd": 1.0},
    }, "prior")
    _add_exited_worker(store, "done_ok", mtime=time.time() - 5, content=_result_json("done_ok"))
    code, out = _run_json(capsys, "collect", *flags, "done_ok", "--poll-interval", "0.02")
    assert code == 0 and out["outcome"] == "complete" and out["state"] == "COMPLETED"


def test_live_usage_cache_incremental_and_fault_tolerant(tmp_path):
    cache = spawn.LiveUsageCache()
    log = tmp_path / "worker.log"
    log.write_text(_pi_line(10, 0.1), encoding="utf-8")
    assert cache.read(("t", str(log)), "pi", log) == (10, 0.1)

    # Unchanged file must not be reopened.
    with patch.object(Path, "open", side_effect=AssertionError("should not reopen unchanged log")):
        assert cache.read(("t", str(log)), "pi", log) == (10, 0.1)

    # Appended line is read incrementally; partial trailing line is deferred until finished.
    partial = _pi_line(20, 0.2)
    with log.open("a", encoding="utf-8") as fh:
        fh.write(partial[:15])
    assert cache.read(("t", str(log)), "pi", log) == (10, 0.1)
    with log.open("a", encoding="utf-8") as fh:
        fh.write(partial[15:])
    assert cache.read(("t", str(log)), "pi", log) == (30, pytest.approx(0.3))

    # Missing/unreadable log returns (0, None) and never raises.
    assert cache.read(("t2", "missing"), "pi", tmp_path / "nope.log") == (0, None)
    with patch.object(Path, "open", side_effect=PermissionError("denied")):
        assert cache.read(("t", str(log)), "pi", tmp_path / "other.log") == (0, None)

    # agy streams step_update tokens without USD cost; codex emits only on turn.completed.
    agy_log = tmp_path / "agy.log"
    agy_log.write_text(json.dumps({
        "event": "step_update", "step_update": {"step_index": 1, "usage": {"input_tokens": 12, "output_tokens": 3}},
    }) + "\n", encoding="utf-8")
    assert cache.read(("a", str(agy_log)), "agy", agy_log) == (15, None)
    with agy_log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "event": "step_update", "step_update": {"step_index": 1, "usage": {"input_tokens": 12, "output_tokens": 8}},
        }) + "\n")
    assert cache.read(("a", str(agy_log)), "agy", agy_log) == (20, None)

    codex_log = tmp_path / "codex.log"
    codex_log.write_text(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "hi"}}) + "\n")
    assert cache.read(("c", str(codex_log)), "codex", codex_log) == (0, None)
    with codex_log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 40, "output_tokens": 10}}) + "\n")
    assert cache.read(("c", str(codex_log)), "codex", codex_log) == (50, None)


# --- ended-at ---------------------------------------------------------------


def test_ended_at_clamped_and_omitted_without_log(tmp_path, capsys):
    store, flags = _init_mission(tmp_path)
    base = datetime.now(timezone.utc) - timedelta(seconds=120)
    mid = base + timedelta(seconds=30)
    # Normal: mtime between launch and now -> recorded as ended_at.
    tok_mid, log_mid = _add_exited_worker(
        store, "mid", mtime=mid.timestamp(), content=_result_json("mid"), spawned_at=_iso(base),
    )
    assert run_json_ok(capsys, "collect", *flags, "mid")["outcome"] == "complete"
    ev_mid = [e for e in store.events("m1") if e.role == "mid" and e.event_type is EventType.WORKER_COMPLETE][-1]
    assert ev_mid.payload["ended_at"] == worker_log_mtime(
        store.squad_dir, "m1", "mid", {"spawn_token": tok_mid},
    )

    # Clamped below to spawned_at when log mtime precedes launch.
    _add_exited_worker(
        store, "early", mtime=(base - timedelta(seconds=60)).timestamp(),
        content=_result_json("early"), spawned_at=_iso(base),
    )
    assert run_json_ok(capsys, "collect", *flags, "early")["outcome"] == "complete"
    ev_early = [e for e in store.events("m1") if e.role == "early" and e.event_type is EventType.WORKER_COMPLETE][-1]
    assert ev_early.payload["ended_at"] == _iso(base)

    # Clamped above to now when log mtime is in the future.
    future = datetime.now(timezone.utc) + timedelta(hours=1)
    _add_exited_worker(
        store, "future", mtime=future.timestamp(), content=_result_json("future"), spawned_at=_iso(base),
    )
    before = datetime.now(timezone.utc)
    assert run_json_ok(capsys, "collect", *flags, "future")["outcome"] == "complete"
    after = datetime.now(timezone.utc)
    ev_future = [e for e in store.events("m1") if e.role == "future" and e.event_type is EventType.WORKER_COMPLETE][-1]
    got = datetime.fromisoformat(ev_future.payload["ended_at"].replace("Z", "+00:00"))
    assert before <= got <= after

    # No log -> ended_at omitted.
    result_file = tmp_path / "manual.json"
    result_file.write_text(_result_json("nolog"), encoding="utf-8")
    _add_exited_worker(store, "nolog", mtime=None, content="", spawned_at=_iso(base))
    assert run_json_ok(capsys, "collect", *flags, "nolog", "--result-file", str(result_file))["outcome"] == "complete"
    ev_nolog = [e for e in store.events("m1") if e.role == "nolog" and e.event_type is EventType.WORKER_COMPLETE][-1]
    assert "ended_at" not in ev_nolog.payload
    assert log_mid is not None


def run_json_ok(capsys: pytest.CaptureFixture[str], *argv: str) -> dict:
    code, out = _run_json(capsys, *argv)
    assert code == 0, out
    return out


def test_web_uses_ended_at_and_falls_back(tmp_path, capsys, monkeypatch):
    store, flags = _init_mission(tmp_path)
    base = datetime.now(timezone.utc) - timedelta(seconds=120)
    finished = base + timedelta(seconds=25)
    tok, _ = _add_exited_worker(
        store, "late", mtime=finished.timestamp(), content=_result_json("late"), spawned_at=_iso(base),
    )
    # Before collecting, needs_collect reports work_s based on log mtime.
    monkeypatch.setattr(cli, "_needs_collect", lambda w, now: w.get("details", {}).get("spawn_token") == tok)
    before_view = web.snapshot(store.squad_dir, "m1", None)
    before_task = next(t for t in before_view["tasks"] if t["role"] == "late")
    before_work = before_task["work_s"]

    # After collecting late, work_s stays the same and worker_detail/role_end_ts use ended_at.
    assert run_json_ok(capsys, "collect", *flags, "late")["outcome"] == "complete"
    after_view = web.snapshot(store.squad_dir, "m1", None)
    after_task = next(t for t in after_view["tasks"] if t["role"] == "late")
    assert after_task["work_s"] == pytest.approx(before_work, abs=0.01)
    assert after_task["wait_s"] > 50  # waited ~95s from finish to now

    detail = web.worker_detail(store.squad_dir, "m1", "late")
    expected_end = worker_log_mtime(store.squad_dir, "m1", "late", {"spawn_token": tok})
    assert detail["ended_at"] == expected_end
    assert web._role_end_ts(store.events("m1"), "late", _iso(datetime.now(timezone.utc))) == expected_end

    # Legacy event without ended_at falls back to event.timestamp.
    legacy_ts = _iso(base + timedelta(seconds=40))
    _append(store, EventType.WORKER_SPAWNING, {"spawn_token": "oldtok", "harness": "claude"}, "legacy", ts=_iso(base))
    _append(store, EventType.WORKER_COMPLETE, {
        "result": {"role": "legacy", "status": "PASS", "summary": "ok"},
    }, "legacy", ts=legacy_ts)
    assert web._role_end_ts(store.events("m1"), "legacy", _iso(datetime.now(timezone.utc))) == legacy_ts
    assert web.worker_detail(store.squad_dir, "m1", "legacy")["ended_at"] == legacy_ts


def test_collect_any_stale_unlaunched_spawning_workers_returns_outcome(tmp_path, capsys):
    store, flags = _init_mission(tmp_path)
    old_ts = _iso(datetime.now(timezone.utc) - timedelta(seconds=120))
    _append(store, EventType.WORKER_SPAWNING, {"spawn_token": "tok1", "harness": "claude"}, "w1", ts=old_ts)
    _append(store, EventType.WORKER_SPAWNING, {"spawn_token": "tok2", "harness": "claude"}, "w2", ts=old_ts)

    # Without --timeout, must return promptly with an outcome naming the unlaunched workers.
    code, out = _run_json(capsys, "collect", *flags, "--any", "--poll-interval", "0.02")
    assert code == 0 and out["ok"] is True
    assert out["outcome"] == "unlaunched_workers"
    assert "w1" in out["reason"] and "w2" in out["reason"]

    # If a fresh (< 60s) unlaunched SPAWNING worker exists, wait until --timeout instead.
    fresh_ts = _iso(datetime.now(timezone.utc) - timedelta(seconds=5))
    _append(store, EventType.WORKER_SPAWNING, {"spawn_token": "tok3", "harness": "claude"}, "w3", ts=fresh_ts)
    code, out = _run_json(capsys, "collect", *flags, "--any", "--timeout", "0.08", "--poll-interval", "0.02")
    assert code == 0 and out["outcome"] == "timeout"
