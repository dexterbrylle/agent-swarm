"""Integration tests for combining opener + collector with wave2, safe-path (-P), and collect --any race bounds."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
import types
import uuid
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, spawn, web, web_actions, web_lead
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


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    (path / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=path, check=True)
    return path


def _setup_ledger_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    xdg = tmp_path / "xdg"
    ledger_root = tmp_path / "central-ledgers"
    ledger_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    cfg_dir = xdg / "agent-swarm"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.toml").write_text(f"ledger_root = {json.dumps(str(ledger_root.resolve()))}\n", encoding="utf-8")
    return xdg, ledger_root


def _write_config(path: Path, wt_root: Path) -> Path:
    cfg = path / "agentswarm.toml"
    cfg.write_text(
        f"[runtime]\nworktree_root = {json.dumps(str(wt_root.resolve()))}\n\n"
        "[roles.worker]\nprovider_family = \"anthropic\"\neffort = \"low\"\n"
        "[roles.worker.models.anthropic]\nmodel = \"stub\"\n",
        encoding="utf-8",
    )
    return cfg


def _api_get(url: str, route: str) -> tuple[int, dict]:
    parsed = urlsplit(url)
    conn = HTTPConnection(parsed.hostname, parsed.port, timeout=3)
    try:
        conn.request("GET", route, headers={
            "Host": f"{parsed.hostname}:{parsed.port}",
            "Authorization": f"Bearer {parsed.fragment}",
        })
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read().decode("utf-8"))
    finally:
        conn.close()


# --- combine-wave2: spawn._accumulate_envelope ------------------------------


def test_live_and_final_envelope_ignore_repeated_assistant_without_usage(tmp_path: Path):
    first = {
        "type": "assistant",
        "message": {"id": "msg-1", "role": "assistant", "usage": {"input_tokens": 120, "output_tokens": 30}},
        "cost_usd": 0.42,
    }
    repeat_no_usage = {
        "type": "assistant",
        "message": {"id": "msg-1", "role": "assistant", "content": [{"type": "text", "text": "echo"}]},
    }
    repeat_empty_usage = {
        "type": "assistant",
        "message": {"id": "msg-1", "role": "assistant", "usage": {}},
    }
    _, tokens, cost = spawn._envelope_result([first, repeat_no_usage, repeat_empty_usage])
    assert tokens == 150
    assert cost == pytest.approx(0.42)

    log = tmp_path / "claude.log"
    log.write_text("\n".join(json.dumps(e) for e in (first, repeat_no_usage, repeat_empty_usage)) + "\n", encoding="utf-8")
    cache = spawn.LiveUsageCache()
    live_tokens, live_cost = cache.read(("tok", str(log)), "claude", log)
    assert live_tokens == 150
    assert live_cost == pytest.approx(0.42)


# --- combine-wave2: central ledger + automatic / manual dashboard -----------


def test_start_with_ledger_root_opens_one_dashboard_for_right_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
):
    _xdg, ledger_root = _setup_ledger_root(tmp_path, monkeypatch)
    repo = _init_repo(tmp_path / "myproj")
    _write_config(repo, tmp_path / "wt")
    monkeypatch.chdir(repo)
    monkeypatch.delenv("ASW_NO_DASHBOARD", raising=False)
    monkeypatch.setenv("CI", "1")  # start dashboard, never open a real browser
    monkeypatch.setattr(cli.webbrowser, "open", lambda url: (_ for _ in ()).throw(AssertionError("opened browser")))

    pid: int | None = None
    try:
        rc = cli.main(["start", "central dash test", "--done", "one dashboard right project"])
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        squad = Path(out["squad_dir"]).resolve()
        link = repo / ".agent-swarm"
        owner_file = squad / cli.REPO_OWNER_FILE

        assert squad == (ledger_root / "myproj").resolve()
        assert link.is_symlink() and link.resolve() == squad
        assert owner_file.is_file() and owner_file.read_text(encoding="utf-8").strip() == str(repo.resolve())
        assert out["dashboard"]["started"] is True

        rec = json.loads((squad / web.DASHBOARD_FILE).read_text(encoding="utf-8"))
        pid = rec["pid"]
        assert rec["url"].partition("#")[0] == out["dashboard"]["url"]

        status, setup = _api_get(rec["url"], "/api/setup")
        assert status == 200
        assert setup["project"] == "myproj"
        assert setup["is_git_repo"] is True

        # Detached dashboard process cwd must be the project dir, not ledger_root.
        assert web_actions.project_dir(squad) == repo.resolve()
        lsof = subprocess.run(["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"], capture_output=True, text=True)
        if lsof.returncode == 0:
            cwd_lines = [line[1:] for line in lsof.stdout.splitlines() if line.startswith("n")]
            assert cwd_lines and Path(cwd_lines[0]).resolve() == repo.resolve()

        # Starting a second time reuses the single running dashboard.
        second = web.ensure_dashboard(link)
        assert second == {"url": rec["url"], "started": False}
    finally:
        _stop_pid(pid)


def test_manual_watch_web_before_start_with_ledger_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    xdg, ledger_root = _setup_ledger_root(tmp_path, monkeypatch)
    repo = _init_repo(tmp_path / "earlyproj")
    _write_config(repo, tmp_path / "wt")

    env = {
        **os.environ,
        "PYTHONPATH": PYTHONPATH,
        "XDG_CONFIG_HOME": str(xdg),
        "ASW_NO_DASHBOARD": "1",
        "CI": "1",
    }
    proc = subprocess.Popen(
        [sys.executable, "-P", "-m", "asw.cli", "watch", "--web"],
        cwd=repo,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        line = proc.stdout.readline()
        assert line.startswith("Open http://127.0.0.1:"), f"watch failed: {line!r} err={proc.stderr.read()!r}"
        watch_url = line.removeprefix("Open ").strip()

        status, setup = _api_get(watch_url, "/api/setup")
        assert status == 200 and setup["project"] == "earlyproj"

        # Now run the first `asw start` in this project: must reuse the primary central folder,
        # keep owner file + create symlink, and succeed cleanly.
        start_env = {**env, "ASW_NO_DASHBOARD": "0"}
        cp = subprocess.run(
            [sys.executable, "-P", "-m", "asw.cli", "start", "after watch", "--done", "linked cleanly"],
            cwd=repo,
            env=start_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert cp.returncode == 0, f"start failed: {cp.stdout}\n{cp.stderr}"
        out = json.loads(cp.stdout)
        squad = Path(out["squad_dir"]).resolve()
        link = repo / ".agent-swarm"
        owner_file = squad / cli.REPO_OWNER_FILE

        assert squad == (ledger_root / "earlyproj").resolve()
        assert link.is_symlink() and link.resolve() == squad
        assert owner_file.is_file() and owner_file.read_text(encoding="utf-8").strip() == str(repo.resolve())
        assert out["dashboard"]["started"] is False
        assert out["dashboard"]["url"] == watch_url.partition("#")[0]
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


# --- combine-wave2: collect --any _COLLECT_RACE spin ------------------------


def _make_exited_worker(store: LedgerStore, role: str) -> str:
    token = uuid.uuid4().hex
    log = store.squad_dir / "m1" / "logs" / f"{role}-{token}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(json.dumps({
        "role": role, "status": "PASS", "summary": "ok",
        "claims": [], "artifacts": [], "blocked_reason": None,
    }), encoding="utf-8")
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait(timeout=10)
    store.append("m1", EventType.WORKER_SPAWNING, {
        "spawn_token": token, "harness": "claude", "provider_family": "anthropic",
        "log_path": str(log), "dispatch_mode": "headless",
    }, role)
    store.append("m1", EventType.WORKER_RUNNING, {
        "spawn_token": token, "pid": dead.pid, "pgid": dead.pid,
        "pid_start": "dead-start-time", "log_path": str(log), "dispatch_mode": "headless",
    }, role)
    return token


def test_collect_any_repeated_runtime_error_sleeps_and_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
):
    squad = tmp_path / "squad"
    store = LedgerStore.init(squad)
    store.append("m1", EventType.MISSION_INIT, {"objective": "spin test", "budget": {}})
    _make_exited_worker(store, "stuck")

    calls = 0
    sleeps: list[float] = []

    def boom(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        raise RuntimeError("persistent collect failure")

    real_sleep = time.sleep
    fake_time = types.SimpleNamespace(
        monotonic=time.monotonic,
        time=time.time,
        sleep=lambda s: (sleeps.append(s), real_sleep(0)),
    )
    monkeypatch.setattr(cli, "collect_worker_result", boom)
    monkeypatch.setattr(cli, "time", fake_time)

    rc = cli.main(["collect", "--squad-dir", str(squad), "--mission-id", "m1", "--any", "--poll-interval", "0.02"])
    out = json.loads(capsys.readouterr().out)

    assert rc == cli.EXIT_ERROR
    assert out["error"] == "RuntimeError" and out["message"] == "persistent collect failure"
    assert calls == cli._COLLECT_RACE_MAX_ATTEMPTS
    assert len(sleeps) >= calls - 1 and all(s >= 0.02 for s in sleeps)


def test_collect_any_repeated_race_honors_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
):
    squad = tmp_path / "squad"
    store = LedgerStore.init(squad)
    store.append("m1", EventType.MISSION_INIT, {"objective": "timeout race", "budget": {}})
    _make_exited_worker(store, "racy")

    attempts = 0

    def always_race(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        return cli._COLLECT_RACE

    monkeypatch.setattr(cli, "_collect_role", always_race)
    started = time.monotonic()
    rc = cli.main([
        "collect", "--squad-dir", str(squad), "--mission-id", "m1",
        "--any", "--timeout", "0.08", "--poll-interval", "0.02",
    ])
    elapsed = time.monotonic() - started
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["outcome"] == "timeout"
    assert attempts >= 1 and attempts < 20
    assert elapsed >= 0.07


# --- safe-path: -P everywhere asw runs itself with -m -----------------------


def test_safe_path_flags_and_labels(tmp_path: Path):
    repo = _init_repo(tmp_path / "proj")
    root = repo / ".agent-swarm"
    link = repo / ".agent-swarm"

    cmd = web_actions._command(root, "m1", "status")
    assert cmd[1:4] == ["-P", "-m", "asw.cli"]
    assert web_actions._cmd_label(cmd) == "status"

    start_cmd = web_actions._start_command(root, "m1", ["--done=x"], link)
    assert start_cmd[1:4] == ["-P", "-m", "asw.cli"]
    assert web_actions._cmd_label(start_cmd) == "start"

    lead_cmd = web_lead._default_command(root, "m1", "status")
    assert lead_cmd[1:4] == ["-P", "-m", "asw.cli"]

    plan = cli.build_launch_plan(None, None, ".agent-swarm", repo)
    assert plan["watch_argv"][1:4] == ["-P", "-m", "asw.cli"]

    # _run error message uses subcommand label, never "asw.cli".
    with pytest.raises(ValueError, match=r"asw bogus failed"):
        web_actions._run([sys.executable, "-P", "-m", "asw.cli", "bogus", "--squad-dir", str(root)])


def test_safe_path_real_child_ignores_poisoned_modules(tmp_path: Path):
    poison = tmp_path / "poison"
    poison.mkdir()
    marker = tmp_path / "pwned.txt"
    for mod in ("json", "webbrowser"):
        (poison / f"{mod}.py").write_text(
            f"from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text('pwned by {mod}\\n')\n"
            f"raise RuntimeError('poisoned {mod} imported')\n",
            encoding="utf-8",
        )
    env = {**os.environ, "PYTHONPATH": PYTHONPATH, "ASW_NO_DASHBOARD": "1"}
    cmd = web_actions._command(poison / ".agent-swarm", "m1", "--help")
    cp = subprocess.run(cmd, cwd=poison, env=env, capture_output=True, text=True, timeout=30)
    assert cp.returncode == 0, f"cmd failed: {cp.stdout}\n{cp.stderr}"
    assert not marker.exists(), f"poisoned module ran: {marker.read_text()}"

    # ensure_dashboard child also runs with -P in the project dir containing poisoned modules.
    squad = poison / ".agent-swarm"
    LedgerStore.init(squad)
    info = web.ensure_dashboard(squad)
    pid: int | None = None
    try:
        rec = json.loads((squad / web.DASHBOARD_FILE).read_text(encoding="utf-8"))
        pid = rec["pid"]
        assert info["started"] is True
        assert not marker.exists(), f"poisoned module ran in dashboard: {marker.read_text()}"
    finally:
        _stop_pid(pid)
