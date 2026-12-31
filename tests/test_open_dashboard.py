"""Automatic dashboard lifecycle, single-instance lock, idle stop, and off switches."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, spawn, web
from asw.schema import EventType
from asw.store import LedgerStore

REPO = Path(__file__).resolve().parents[1]
PYTHONPATH = str(REPO / "src")


def _stop_pid(pid: int | None) -> None:
    if not pid or pid <= 0:
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        with contextlib.suppress(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)  # our own child stays a zombie, "alive" to kill 0, until reaped
        try:
            os.kill(pid, 0)
        except OSError:
            return
        time.sleep(0.05)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _get_health(url: str) -> tuple[int, dict]:
    parsed = urlsplit(url)
    conn = HTTPConnection(parsed.hostname, parsed.port, timeout=3)
    try:
        conn.request("GET", "/api/health", headers={
            "Host": f"{parsed.hostname}:{parsed.port}",
            "Authorization": f"Bearer {parsed.fragment}",
        })
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read().decode("utf-8"))
    finally:
        conn.close()


def _config_file(tmp_path: Path, *, open_dashboard: bool | None = None) -> Path:
    cfg = tmp_path / "agentswarm.toml"
    runtime = f"open_dashboard = {'true' if open_dashboard else 'false'}\n" if open_dashboard is not None else ""
    cfg.write_text(
        f"[runtime]\nworktree_root = \"{(tmp_path / 'wt').as_posix()}\"\n{runtime}\n"
        "[roles.worker]\nprovider_family = \"anthropic\"\neffort = \"low\"\n"
        "[roles.worker.models.anthropic]\nmodel = \"stub\"\n",
        encoding="utf-8",
    )
    return cfg


def test_start_opens_detached_dashboard_and_protects_token(tmp_path, monkeypatch):
    monkeypatch.delenv("ASW_NO_DASHBOARD", raising=False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    squad = tmp_path / ".agent-swarm"
    cfg = _config_file(tmp_path)
    opened: list[str] = []
    monkeypatch.setattr(cli.webbrowser, "open", lambda url: opened.append(url) or True)

    pid = None
    try:
        # Subprocess proves the detached dashboard never holds stdout/stderr open.
        env = {
            **os.environ,
            "PYTHONPATH": PYTHONPATH,
            "PYTHONDONTWRITEBYTECODE": "1",
            "CI": "1",
        }
        env.pop("ASW_NO_DASHBOARD", None)
        done = subprocess.run(
            [
                sys.executable, "-m", "asw.cli",
                "start", "Ship opener", "--done", "Tests pass",
                "--mission-id", "m1", "--squad-dir", str(squad), "--config", str(cfg),
            ],
            cwd=str(tmp_path),
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert done.returncode == 0, done.stderr
        out = json.loads(done.stdout)
        dash = out["dashboard"]
        assert dash["started"] is True
        assert urlsplit(dash["url"]).fragment == ""

        record_path = squad / web.DASHBOARD_FILE
        assert record_path.is_file()
        assert stat.S_IMODE(record_path.stat().st_mode) == 0o600
        rec = _read_json(record_path)
        pid = rec["pid"]
        url = rec["url"]
        token = urlsplit(url).fragment
        assert len(token) >= 32
        assert dash["url"] == url.partition("#")[0]
        assert rec["pid_start"]
        assert rec["auto"] is True
        assert os.getsid(pid) == pid
        assert _get_health(url) == (200, {"ok": True, "auto": True})

        # URL/token never appears in ledger events, resume.md, logs, or briefs.
        store = LedgerStore(squad)
        events = store.events("m1")
        assert token not in json.dumps([e.payload for e in events])
        assert not (squad / "m1" / "resume.md").exists()
        for path in (squad / "m1").rglob("*"):
            if path.is_file():
                assert token not in path.read_text(encoding="utf-8", errors="ignore")

        # Not counted as a mission process by G1 or reap.
        g1 = spawn.check_g1_liveness(spawn.mission_state(events))
        assert g1["passed"] is True and pid not in g1["live_pids"]

        # Second start reuses the same dashboard.
        monkeypatch.setattr(cli.webbrowser, "open", lambda u: opened.append(u) or True)
        monkeypatch.chdir(tmp_path)  # without --base, start takes the cwd's repo
        code = cli.main([
            "start", "Second mission", "--done", "Done",
            "--mission-id", "m2", "--squad-dir", str(squad), "--config", str(cfg),
        ])
        assert code == 0
        assert opened == [url]
        assert _read_json(record_path)["pid"] == pid

        # Reap abort leaves the dashboard running.
        assert cli.main(["reap", "--abort", "--squad-dir", str(squad), "--mission-id", "m2"]) == 0
        assert _get_health(url)[0] == 200
    finally:
        _stop_pid(pid)


def test_start_does_not_redact_secret_like_dashboard_token(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)  # without --base, start takes the cwd's repo
    monkeypatch.delenv("ASW_NO_DASHBOARD", raising=False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    secret_like_url = "http://127.0.0.1:54321/#sk-ant-syntheticABCDEFGHIJ123456"
    monkeypatch.setenv("ASW_TEST_URL_SECRET", "sk-ant-syntheticABCDEFGHIJ123456")
    monkeypatch.setattr(web, "ensure_dashboard", lambda _root: {"url": secret_like_url, "started": True})
    monkeypatch.setattr(cli.webbrowser, "open", lambda _url: True)
    cfg = _config_file(tmp_path)
    code = cli.main([
        "start", "Obj", "--done", "Done",
        "--mission-id", "m-redact", "--squad-dir", str(tmp_path / ".agent-swarm"), "--config", str(cfg),
    ])
    assert code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dashboard"] == {"url": secret_like_url, "started": True}


def test_stale_and_concurrent_starts_end_with_one_dashboard(tmp_path, monkeypatch):
    monkeypatch.delenv("ASW_NO_DASHBOARD", raising=False)
    squad = tmp_path / ".agent-swarm"
    squad.mkdir()
    # Write a stale world-readable record first; it must be replaced.
    stale = squad / web.DASHBOARD_FILE
    stale.write_text(json.dumps({"pid": 999999, "pid_start": "old", "url": "http://127.0.0.1:1/#tok"}))
    stale.chmod(0o644)

    pid = None
    try:
        results: list[dict] = []
        errors: list[BaseException] = []
        barrier = threading.Barrier(2)

        def start_one() -> None:
            try:
                barrier.wait()
                results.append(web.ensure_dashboard(squad))
            except BaseException as exc:
                errors.append(exc)

        t1 = threading.Thread(target=start_one)
        t2 = threading.Thread(target=start_one)
        t1.start()
        t2.start()
        t1.join(timeout=20)
        t2.join(timeout=20)
        assert not errors
        assert len(results) == 2
        assert sorted(r["started"] for r in results) == [False, True]
        assert results[0]["url"] == results[1]["url"]
        assert stat.S_IMODE(stale.stat().st_mode) == 0o600
        pid = _read_json(stale)["pid"]
        assert _get_health(results[0]["url"]) == (200, {"ok": True, "auto": True})

        # Manual watch --web prints existing URL and exits without starting a second server.
        env = {**os.environ, "PYTHONPATH": PYTHONPATH, "PYTHONDONTWRITEBYTECODE": "1"}
        done = subprocess.run(
            [sys.executable, "-m", "asw.cli", "watch", "--web", "--squad-dir", str(squad)],
            cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=10,
        )
        assert done.returncode == 0
        assert results[0]["url"] in done.stdout
        assert _read_json(stale)["pid"] == pid
    finally:
        _stop_pid(pid)


def test_auto_dashboard_stops_when_idle_and_manual_does_not(tmp_path):
    squad = tmp_path / ".agent-swarm"
    store = LedgerStore.init(squad)
    old_ts = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    store.append("m-old", EventType.MISSION_INIT, {"objective": "old", "done_predicate": "d"})
    # Override timestamp to simulate an idle mission older than 30 minutes.
    assert web._project_is_active(squad, 1800.0) is True
    assert web._project_is_active(squad, 1800.0, now=time.time() + 3600.0) is False

    # Abandoned SPAWNING row without a live process or terminal must not keep project active.
    store.append("m-run", EventType.MISSION_INIT, {"objective": "run", "done_predicate": "d"})
    store.append("m-run", EventType.WORKER_SPAWNING, {"spawn_token": "a" * 32}, "coder")
    assert web._project_is_active(squad, 1800.0, now=time.time() + 3600.0) is False
    # A worker with a live process keeps project active even far in the future.
    me = spawn._process_info(os.getpid())
    assert me is not None
    store.append("m-run", EventType.WORKER_RUNNING, {
        "spawn_token": "a" * 32, "pid": os.getpid(), "pid_start": me[1], "dispatch_mode": "headless",
    }, "coder")
    assert web._project_is_active(squad, 1800.0, now=time.time() + 3600.0) is True
    store.append("m-run", EventType.WORKER_FAIL, {"reason": "done"}, "coder")
    assert web._project_is_active(squad, 1800.0, now=time.time() + 3600.0) is False
    _ = old_ts

    # Auto dashboard with empty/finished project stops itself after idle_timeout even when probed.
    idle_squad = tmp_path / "idle-squad"
    t = threading.Thread(
        target=lambda: web.serve(idle_squad, None, 1.0, auto=True, idle_timeout=0.35),
        daemon=True,
    )
    t.start()
    rec_path = idle_squad / web.DASHBOARD_FILE
    deadline = time.monotonic() + 5.0
    while not rec_path.is_file() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert rec_path.is_file()
    url = _read_json(rec_path)["url"]
    # Repeated health probes must not keep an idle auto dashboard alive.
    for _ in range(6):
        time.sleep(0.08)
        if not t.is_alive():
            break
        try:
            _get_health(url)
        except OSError:
            break
    t.join(timeout=3.0)
    assert not t.is_alive()
    assert not rec_path.exists()

    # Manual dashboard with small idle_timeout never stops itself.
    manual_squad = tmp_path / "manual-squad"
    mt = threading.Thread(
        target=lambda: web.serve(manual_squad, None, 1.0, auto=False, idle_timeout=0.2),
        daemon=True,
    )
    mt.start()
    mrec_path = manual_squad / web.DASHBOARD_FILE
    deadline = time.monotonic() + 5.0
    while not mrec_path.is_file() and time.monotonic() < deadline:
        time.sleep(0.02)
    mrec = _read_json(mrec_path)
    assert mrec["auto"] is False
    time.sleep(0.5)
    assert mt.is_alive()
    assert _get_health(mrec["url"]) == (200, {"ok": True, "auto": False})
    # Manual stop via signal is not needed in-process; test record cleanup with Dashboard shutdown via probe.
    # Leave cleanup via SIGTERM isn't safe in same PID, so just verify thread stayed alive past idle_timeout.


def test_off_switches_ci_ssh_amend_and_errors(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)  # without --base, start takes the cwd's repo
    calls: list[str] = []
    opened: list[str] = []
    monkeypatch.setattr(web, "ensure_dashboard", lambda _root: calls.append("start") or {"url": "http://127.0.0.1:9999/#tok", "started": True})
    monkeypatch.setattr(cli.webbrowser, "open", lambda url: opened.append(url) or True)

    cfg = _config_file(tmp_path)
    squad = tmp_path / ".agent-swarm"

    # --no-dashboard
    monkeypatch.delenv("ASW_NO_DASHBOARD", raising=False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    assert cli.main(["start", "o", "--done", "d", "--mission-id", "off1", "--squad-dir", str(squad), "--config", str(cfg), "--no-dashboard"]) == 0
    assert "dashboard" not in json.loads(capsys.readouterr().out)

    # ASW_NO_DASHBOARD=1
    monkeypatch.setenv("ASW_NO_DASHBOARD", "1")
    assert cli.main(["start", "o", "--done", "d", "--mission-id", "off2", "--squad-dir", str(squad), "--config", str(cfg)]) == 0
    assert "dashboard" not in json.loads(capsys.readouterr().out)
    monkeypatch.delenv("ASW_NO_DASHBOARD", raising=False)

    # [runtime] open_dashboard = false
    cfg_off = _config_file(tmp_path / "off", open_dashboard=False) if False else None
    (tmp_path / "off").mkdir()
    cfg_off = _config_file(tmp_path / "off", open_dashboard=False)
    assert cli.main(["start", "o", "--done", "d", "--mission-id", "off3", "--squad-dir", str(squad), "--config", str(cfg_off)]) == 0
    assert "dashboard" not in json.loads(capsys.readouterr().out)

    # --amend never triggers dashboard
    assert cli.main(["start", "--amend", "--check", "c1", "--mission-id", "off3", "--squad-dir", str(squad)]) == 0
    assert "dashboard" not in json.loads(capsys.readouterr().out)
    assert calls == [] and opened == []

    # CI suppresses browser open and omits the #token fragment from the JSON URL.
    monkeypatch.setenv("CI", "1")
    assert cli.main(["start", "o", "--done", "d", "--mission-id", "ci1", "--squad-dir", str(squad), "--config", str(cfg)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dashboard"] == {"url": "http://127.0.0.1:9999/", "started": True}
    assert len(calls) == 1 and opened == []

    # SSH_CONNECTION suppresses browser open
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("SSH_CONNECTION", "1.2.3.4 22 5.6.7.8 22")
    assert cli.main(["start", "o", "--done", "d", "--mission-id", "ssh1", "--squad-dir", str(squad), "--config", str(cfg)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dashboard"] == {"url": "http://127.0.0.1:9999/#tok", "started": True}
    assert len(calls) == 2 and opened == []

    # Start failure never fails asw start
    def boom(_root):
        raise RuntimeError("bind failed")

    monkeypatch.setattr(web, "ensure_dashboard", boom)
    assert cli.main(["start", "o", "--done", "d", "--mission-id", "err1", "--squad-dir", str(squad), "--config", str(cfg)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["dashboard"] == {"error": "bind failed"}

    # Browser open failure never fails asw start
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    monkeypatch.setattr(web, "ensure_dashboard", lambda _root: {"url": "http://127.0.0.1:9999/#tok", "started": False})

    def no_browser(_url):
        raise RuntimeError("no browser")

    monkeypatch.setattr(cli.webbrowser, "open", no_browser)
    assert cli.main(["start", "o", "--done", "d", "--mission-id", "err2", "--squad-dir", str(squad), "--config", str(cfg)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["dashboard"] == {"error": "no browser"}

    # Dashboard's own mission launches pass ASW_NO_DASHBOARD=1 in env.
    from asw import web_actions

    code, out_s, _ = web_actions._run_process(
        [sys.executable, "-c", "import os; print(os.environ.get('ASW_NO_DASHBOARD', ''))"]
    )
    assert code == 0 and out_s.strip() == "1"


def test_eval_start_passes_no_dashboard(tmp_path, monkeypatch):
    import importlib.util

    eval_path = Path(__file__).resolve().parents[1] / "examples" / "eval" / "run_eval.py"
    spec = importlib.util.spec_from_file_location("asw_run_eval_check", eval_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.modules.pop(spec.name, None)

    calls: list[tuple] = []

    def fake_asw(_repo, _row, _env, *args, **_kwargs):
        calls.append(args)
        if args[0] == "spawn":
            return {"work_dir": str(tmp_path)}
        if args[0] == "collect":
            return {"event": {"payload": {"result": {"tokens_used": 1, "cost_usd": 0.0}}}}
        return {"g3_output": {"stdout_tail": "ok"}}

    monkeypatch.setattr(mod, "asw", fake_asw)
    monkeypatch.setattr(mod, "git", lambda *_args, **_kwargs: "")
    monkeypatch.setattr(mod, "config_for", lambda row, _v: row / "agentswarm.toml")
    task = mod.Task("t", "Title", "easy", "stmt", "src/", 1, {}, {"test_a.py": ""}, {})
    mod.mission(task, "anthropic", "current", tmp_path, tmp_path / "row", {}, True)
    start_calls = [c for c in calls if c and c[0] == "start"]
    assert len(start_calls) == 1
    assert "--no-dashboard" in start_calls[0]


def test_isolation_sets_browser(tmp_path_factory, monkeypatch):
    import _isolation

    monkeypatch.setenv("BROWSER", "original-browser")
    gen = _isolation.git_ceiling.__wrapped__(tmp_path_factory)
    next(gen)
    assert os.environ.get("BROWSER") == "true"
    with pytest.raises(StopIteration):
        next(gen)
    assert os.environ.get("BROWSER") == "original-browser"


def test_ensure_and_serve_retry_slow_alive_dashboard_without_replacing(tmp_path, monkeypatch):
    squad = tmp_path / ".agent-swarm"
    squad.mkdir()
    me = spawn._process_info(os.getpid())
    assert me is not None
    rec = {"pid": os.getpid(), "pid_start": me[1], "url": "http://127.0.0.1:9/#tok", "origin": "http://127.0.0.1:9", "auto": True}
    web._write_dashboard_record(squad, rec)

    # Case 1: alive dashboard answers on the 3rd probe -> reused, never replaced.
    probes = [False, False, True]
    spawned: list[object] = []
    monkeypatch.setattr(web, "_probe_dashboard", lambda _rec, **_kw: probes.pop(0) if probes else True)
    monkeypatch.setattr(web.spawn, "_process_info", lambda _pid: ("S", me[1]))
    monkeypatch.setattr(web.subprocess, "Popen", lambda *a, **kw: spawned.append(a))
    assert web.ensure_dashboard(squad, timeout=1.0) == {"url": rec["url"], "started": False}
    assert spawned == []

    # Case 2: alive dashboard never answers -> raises clear error, keeps record, never spawns second.
    monkeypatch.setattr(web, "_probe_dashboard", lambda _rec, **_kw: False)
    with pytest.raises(RuntimeError, match="still running"):
        web.ensure_dashboard(squad, timeout=0.25)
    assert spawned == []
    assert (squad / web.DASHBOARD_FILE).is_file()

    # Case 3: serve also refuses to start a second dashboard while alive process is slow.
    monkeypatch.setattr(web, "_START_TIMEOUT", 0.25)
    with pytest.raises(RuntimeError, match="still running"):
        web.serve(squad, None, 1.0)


def test_project_is_active_requires_live_process_or_terminal(tmp_path, monkeypatch):
    from asw import herdr

    squad = tmp_path / ".agent-swarm"
    store = LedgerStore.init(squad)
    future = time.time() + 3600.0
    store.append("m-spawn", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("m-spawn", EventType.WORKER_SPAWNING, {"spawn_token": "s1"}, "coder")
    assert web._project_is_active(squad, 1800.0, now=future) is False

    # Exited PID must not keep dashboard active.
    store.append("m-spawn", EventType.WORKER_RUNNING, {
        "spawn_token": "s1", "pid": 999999, "pid_start": "dead", "dispatch_mode": "headless",
    }, "coder")
    assert web._project_is_active(squad, 1800.0, now=future) is False

    # Herdr terminal counts as active only while live.
    store.append("m-term", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("m-term", EventType.WORKER_SPAWNING, {"spawn_token": "t1", "dispatch_mode": "herdr-core"}, "coder")
    store.append("m-term", EventType.WORKER_RUNNING, {
        "spawn_token": "t1", "terminal_id": "term1", "dispatch_mode": "herdr-core",
    }, "coder")
    monkeypatch.setattr(herdr, "list_mission_terminals", lambda _m: [{"terminal_id": "term1", "token": "t1", "live": True}])
    assert web._project_is_active(squad, 1800.0, now=future) is True
    monkeypatch.setattr(herdr, "list_mission_terminals", lambda _m: [])
    assert web._project_is_active(squad, 1800.0, now=future) is False

