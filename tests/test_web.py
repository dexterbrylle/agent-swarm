"""Dashboard reads use watch projections. Launch tests never call real providers."""
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.client import HTTPConnection
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, spawn, web, web_actions
from asw.schema import EventType
from asw.store import LedgerStore


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + "/usr/bin:/bin")
    stub = tmp_path / "claude"
    stub.write_text("""#!/bin/sh
for arg do last=$arg; done
name=${last##*/}
echo '{"message":"reading source"}'
printf '{"role":"%s","status":"PASS","summary":"Reviewed source.","claims":[],"artifacts":[],"blocked_reason":null}\\n' "${name%.md}"
""")
    stub.chmod(0o755)
    return tmp_path / ".agent-swarm"


@pytest.fixture
def plan():
    return dict(objective="--amend", done="--test", workers=[
        dict(role=role, task="--command-json", profile="scout", provider="anthropic", write=False) for role in ("first", "second")
    ])


def test_web_watch_switch(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(web, "serve", lambda *args: calls.append(args) or 0)
    args = ["watch", "--web", "--squad-dir", str(tmp_path), "--mission-id", "chosen", "--interval", "3"]
    assert cli.main(args) == 0 and calls == [(tmp_path, "chosen", 3)]
    assert cli.main([*args, "--once"]) == 2


def test_snapshot_is_redacted_and_launch_scoped(workspace, monkeypatch):
    assert web.snapshot(workspace, None, None) == {"history": []}
    assert not workspace.exists()
    secret = "private-api-09435280"
    monkeypatch.setenv("REPORT_API_KEY", secret)
    store = LedgerStore.init(workspace)
    store.append("first", EventType.MISSION_INIT, {"objective": secret, "done_predicate": "/held/out"})
    store.append("first", EventType.MISSION_PLAN, {"defaults": {"held_out_bundle": "/held/out"}})
    token = "a" * 32
    store.append("first", EventType.WORKER_SPAWNING, {"spawn_token": token, "model": secret}, "scout")
    store.append("second", EventType.MISSION_INIT, {"objective": "Other mission"})
    logs = workspace / "first" / "logs"
    logs.mkdir(parents=True)
    (logs / f"scout-{token}.log").write_text(f"{secret} /held/out\nreading\n")
    (logs / "scout-stale.log").write_text("stale")
    assert web.snapshot(workspace, None, None)["mission_id"] == "second"
    view = web.snapshot(workspace, "first", "../../malicious")
    assert view["history"] == ["second", "first"]
    assert view["output"][-1] == "reading"
    assert all(value not in json.dumps(view) for value in (secret, "/held/out", token, "stale", "Other mission"))


def test_plan_preflight(workspace, plan):
    plan["workers"][1]["role"] = "FIRST"
    with pytest.raises(ValueError, match="unique"):
        web.launch(workspace, plan)
    plan["workers"][1].update(role="second", profile="/bin/sh")
    with pytest.raises(ValueError, match="installed"):
        web.launch(workspace, plan)
    assert not workspace.exists()


def test_browser_auth_and_launch(workspace, plan):
    with web.Dashboard(workspace, None, 1) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def request(path, body=None, **headers):
            conn = HTTPConnection(*server.server_address, timeout=20)
            try:
                conn.request("POST" if body else "GET", path, json.dumps(body) if body else None, headers)
                response = conn.getresponse()
                return response.status, response.read()
            finally:
                conn.close()

        try:
            headers = {"Authorization": "Bearer " + server.token, "Content-Type": "application/json"}
            assert request("/")[0] == 200
            assert request("/api/watch")[0] == 403
            assert request("/api/watch", Host="other", **headers)[0] == 403
            assert request("/api/start", plan, Origin="http://other", **headers)[0] == 403
            assert request("/api/start", plan, Origin=server.origin)[0] == 403
            assert not workspace.exists()
            code, data = request("/api/start", plan, Origin=server.origin, **headers)
            assert code == 201 and not json.loads(data)["errors"], data
            for _ in range(50):
                code, data = request("/api/watch?role=second", **headers)
                assert code == 200, data
                view = json.loads(data)
                if all(w["state"] == "done" for w in view["workers"]):
                    break
                time.sleep(.15)
            assert view["objective"] == "--amend" and view["done"] == "--test"
            assert view["selected"] == "second"
            assert [w["verdict"] for w in view["workers"]] == ["PASS", "PASS"], view
            assert [c["item"] for c in view["checks"]] == ["--command-json"] * 2
        finally:
            server.shutdown()
            thread.join()


def test_write_launch_isolates_the_branch(workspace, plan):
    repo = workspace.parent
    cli._git(repo, "init", "-q")
    cli._git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.org",
             "commit", "--allow-empty", "-m", "base")
    plan["workers"] = [dict(plan["workers"][0], write=True)]
    result = web.launch(workspace, plan)
    assert not result["errors"]
    for _ in range(50):
        view = web.snapshot(workspace, result["mission"], None)
        if view["workers"][0]["state"] == "done":
            break
        time.sleep(.15)
    worker = view["workers"][0]
    assert worker["verdict"] == "PASS"
    assert view["playbook"] == "implement"
    assert worker["branch"] == result["mission"] + "/first"
    assert cli._git(repo, "branch", "--show-current").stdout.strip() != worker["branch"]
    assert cli.main(["reap", "--abort", "--reason", "Offline test complete",
                     "--mission-id", result["mission"]]) == 0


def _client(server):
    def request(path, body=None, raw=None, method=None, **headers):
        headers.setdefault("Authorization", "Bearer " + server.token)
        if body is not None or raw is not None:
            headers.setdefault("Content-Type", "application/json")
            headers.setdefault("Origin", server.origin)
        data = raw if raw is not None else (json.dumps(body) if body is not None else None)
        conn = HTTPConnection(*server.server_address, timeout=20)
        try:
            conn.request(method or ("POST" if data is not None else "GET"), path, data, headers)
            response = conn.getresponse()
            return response.status, response.read(), dict(response.getheaders())
        finally:
            conn.close()
    return request


def _tree(path):
    return {p.name: (p.read_bytes(), stat.S_IMODE(p.stat().st_mode), p.stat().st_mtime_ns)
            for p in path.iterdir() if p.is_file()}


def _git_cli(repo, *args):
    done = cli._git(repo, *args)
    return done.stdout.strip()


def _stub_cli(directory, name="claude"):
    directory.mkdir(parents=True, exist_ok=True)
    stub = directory / name
    stub.write_text("#!/bin/sh\nfor arg do last=$arg; done\nname=${last##*/}\n"
                    "printf '{\"role\":\"%s\",\"status\":\"PASS\",\"summary\":\"ok\","
                    "\"claims\":[],\"artifacts\":[],\"blocked_reason\":null,\"cost_usd\":1.0,\"tokens_used\":10}\\n' \"${name%.md}\"\n")
    stub.chmod(0o755)
    return stub


# --- ledger read-only path -------------------------------------------------


def test_recent_missions_shares_readonly_ledger_reader(tmp_path):
    squad = tmp_path / "squad"
    store = LedgerStore.init(squad)
    store.append("old", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("new", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    assert store.recent_missions() == ["new", "old"]
    assert store.status_events("new")[0].mission_id == "new"

    empty = tmp_path / "empty"
    empty.mkdir()
    (empty / "ledger.db").write_bytes(b"")
    assert LedgerStore(empty).recent_missions() == []
    assert sorted(path.name for path in empty.iterdir()) == ["ledger.db"]

    for path in squad.iterdir():
        if path.is_file():
            path.chmod(0o444)
    squad.chmod(0o555)
    try:
        before = _tree(squad)
        assert LedgerStore(squad).recent_missions() == ["new", "old"]
        assert [e.event_type for e in LedgerStore(squad).status_events("old")] == [EventType.MISSION_INIT]
        assert _tree(squad) == before
        assert not any(path.name.endswith(("-wal", "-shm")) for path in squad.iterdir())
    finally:
        squad.chmod(0o755)
        for path in squad.iterdir():
            if path.is_file():
                path.chmod(0o644)


def test_readonly_ledger_reads_committed_wal_without_touching_original(tmp_path):
    squad = tmp_path / "wal"
    store = LedgerStore.init(squad)
    writer = __import__("sqlite3").connect(store.db_path)
    try:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "INSERT INTO events (mission_id, event_type, role, timestamp, payload_json) VALUES (?,?,?,?,?)",
            ("mwal", "mission_init", None, "2026-01-01T00:00:00Z", "{}"),
        )
        writer.commit()
        keep = tmp_path / "keep"
        keep.mkdir()
        for name in ("ledger.db", "ledger.db-wal"):
            (keep / name).write_bytes((squad / name).read_bytes())
            (keep / name).chmod(0o444)
        keep.chmod(0o555)
    finally:
        writer.close()
    before = _tree(keep)
    try:
        assert LedgerStore(keep).recent_missions() == ["mwal"]
        events = LedgerStore(keep).status_events("mwal")
        assert [event.event_type for event in events] == [EventType.MISSION_INIT]
        assert _tree(keep) == before
    finally:
        keep.chmod(0o755)
        for path in keep.iterdir():
            path.chmod(0o644)


# --- launch options, anchoring, rollback, timeouts -------------------------


CONFIG = """[harnesses]
anthropic = "claude"
[runtime]
worktree_root = ".worktrees"
[roles.scout]
provider_family = "anthropic"
effort = "medium"
[roles.scout.models.anthropic]
model = "project-model"
[domains.codebase_readonly]
read_only = true
capabilities = ["read", "search"]
[domains.codebase_write]
read_only = false
capabilities = ["read", "search", "write_owned_source", "run_sandboxed_checks"]
"""


def test_launch_options_follow_project_config_and_report_write_breakage(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    _stub_cli(bin_dir, "claude")
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + "/usr/bin:/bin")
    repo = tmp_path / "project"
    repo.mkdir()
    cli._git(repo, "init", "-q")
    (repo / "agentswarm.toml").write_text(CONFIG)
    other = tmp_path / "other"
    other.mkdir()
    (other / "agentswarm.toml").write_text(CONFIG.replace("scout", "elsewhere").replace("project-model", "wrong"))
    monkeypatch.chdir(other)
    root = repo / ".agent-swarm"
    assert web_actions.project_dir(root) == repo.resolve()
    assert web_actions.project_dir(tmp_path / "loose") == (tmp_path / "loose").parent.resolve()

    options = web.launch_options(root)
    assert [(o["profile"], o["provider"], o["model"], o["installed"], o["can_write"], o["write_error"])
            for o in options] == [("scout", "anthropic", "project-model", True, True, "")]
    assert set(options[0]) == {"profile", "provider", "harness", "model", "effort", "installed", "can_write", "write_error"}

    (repo / "agentswarm.toml").write_text(CONFIG.replace(
        "[domains.codebase_write]\nread_only = false", "[domains.codebase_write]\nread_only = true"))
    broken = web.launch_options(root)
    assert len(broken) == 1 and broken[0]["can_write"] is False and broken[0]["write_error"]

    calls = []
    monkeypatch.setattr(web_actions, "_run", lambda *args, **kwargs: calls.append((args, kwargs)))
    plan = dict(objective="work", done="tests pass", workers=[
        dict(role="first", task="do it", profile="scout", provider="anthropic", write=True)
    ])
    with pytest.raises(ValueError, match="write"):
        web.launch(root, plan)
    assert calls == [] and not root.exists()


def test_launch_runs_in_project_dir_and_rolls_back_when_every_spawn_fails(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    bin_dir = tmp_path / "bin"
    _stub_cli(bin_dir, "claude")
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + "/usr/bin:/bin")
    repo = tmp_path / "repo"
    repo.mkdir()
    cli._git(repo, "init", "-q")
    cli._git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.org",
             "commit", "--allow-empty", "-m", "base")
    root = repo / ".agent-swarm"
    real_run = web_actions._run
    calls = []

    def recording_run(argv, timeout=60):
        calls.append((list(argv), timeout))
        if "spawn" in argv:
            raise ValueError("spawn exploded")
        return real_run(argv, timeout=timeout)

    monkeypatch.setattr(web_actions, "_run", recording_run)
    plan = dict(objective="work", done="tests pass", workers=[
        dict(role="first", task="do it", profile="scout", provider="anthropic", write=False)
    ])
    with pytest.raises(web_actions.ActionError) as error:
        web_actions.launch(root, plan)
    assert error.value.status == 400
    assert "spawn exploded" in json.dumps(error.value.body)
    assert [web_actions._cmd_label(argv) for argv, _ in calls] == ["start", "spawn", "reap", "decide"]
    missions = {argv[argv.index("--mission-id") + 1] for argv, _ in calls}
    assert len(missions) == 1
    mission = missions.pop()
    for argv, _ in calls:
        assert argv[argv.index("--squad-dir") + 1] == str(root)
    assert cli.read_current(root) is None
    assert not (home / ".local" / "share" / "agent-swarm" / "worktrees" / mission / "base").exists()
    assert web_actions._command(root, "m1", "start", "--done=x")[1:4] == ["-P", "-m", "asw.cli"]
    assert web_actions._command(root, "m1", "start", "--done=x")[4:] == [
        "start", "--squad-dir", str(root), "--mission-id", "m1", "--done=x"
    ]
    cwd_file = tmp_path / "cwd.txt"
    web_actions._run([
        sys.executable, "-c", f"import os; open({str(cwd_file)!r}, 'w').write(os.getcwd())",
        "--squad-dir", str(root),
    ])
    assert cwd_file.read_text() == str(repo.resolve())


def test_run_timeout_kills_the_child_process_group(tmp_path):
    pid_file = tmp_path / "child.pid"
    code = ("import subprocess, sys, time\n"
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
            "open(sys.argv[1], 'w').write(str(p.pid))\n"
            "time.sleep(30)\n")
    started = time.monotonic()
    with pytest.raises(ValueError, match="timed out"):
        web_actions._run([sys.executable, "-c", code, str(pid_file)], timeout=1.0)
    assert time.monotonic() - started < 8
    for _ in range(100):
        if pid_file.exists():
            break
        time.sleep(0.02)
    assert pid_file.exists()
    pid = int(pid_file.read_text())
    for _ in range(100):
        info = spawn._process_info(pid)
        if info is None or info[0].startswith("Z") or not spawn.is_pid_alive(pid):
            break
        time.sleep(0.05)
    assert info is None or info[0].startswith("Z") or not spawn.is_pid_alive(pid)


# --- HTTP routing, locks, setup, assets ------------------------------------


def test_generic_post_routing_body_checks_locks_and_silent_disconnect(workspace, monkeypatch):
    actions = {
        "/api/start": lambda root, data: (201, {"ok": True}),
        "/api/echo": lambda root, data: (200, {"ok": data.get("mission")}),
    }

    def boom(root, data):
        raise ValueError("refused")

    actions["/api/boom"] = boom
    monkeypatch.setattr(web_actions, "ACTIONS", actions)
    with web.Dashboard(workspace, None, 1) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        request = _client(server)
        try:
            assert request("/api/echo", {"mission": "m1"})[0] == 200
            assert json.loads(request("/api/echo", {"mission": "m1"})[1]) == {"ok": "m1"}
            assert request("/api/echo", method="GET")[0] == 404
            assert request("/api/nope", {"mission": "m1"})[0] == 404
            assert request("/api/echo", raw="not json")[0] == 400
            assert request("/api/echo", raw="[]")[0] == 400
            assert request("/api/echo", raw=json.dumps({"x": "y" * 70000}))[0] == 400
            assert request("/api/echo", {"mission": "m1"}, **{"Content-Type": "text/plain"})[0] == 400
            assert request("/api/echo", {"mission": "m1"}, Origin="http://other")[0] == 403
            assert request("/api/echo", {"mission": "m1"}, **{"Authorization": "Bearer wrong"})[0] == 403

            lock = server.mission_lock("m1")
            assert lock.acquire(blocking=False)
            try:
                assert request("/api/echo", {"mission": "m1"})[0] == 409
            finally:
                lock.release()
            assert request("/api/echo", {"mission": "m1"})[0] == 200
            assert request("/api/boom", {"mission": "m2"})[0] == 400
            assert request("/api/boom", {"mission": "m2"})[0] == 400

            assert server.launch_lock.acquire(blocking=False)
            try:
                assert request("/api/start", {"mission": "x"})[0] == 409
            finally:
                server.launch_lock.release()
            assert request("/api/start", {"mission": "x"})[0] == 201

            code, _, headers = request("/")
            assert code == 200 and headers.get("Cache-Control") == "no-store"
            assert "unsafe-inline" not in headers.get("Content-Security-Policy", "")
        finally:
            server.shutdown()
            thread.join()

    class Broken:
        def write(self, data):
            raise BrokenPipeError

    handler = object.__new__(web.Handler)
    handler.send_response = lambda *args: None
    handler.send_header = lambda *args: None
    handler.end_headers = lambda: None
    handler.wfile = Broken()
    assert handler.send_body(200, {"ok": True}) is None
    handler = object.__new__(web.Handler)
    handler.route = lambda *, post: (_ for _ in ()).throw(ConnectionResetError())
    handler.do_GET()
    handler.do_POST()


def test_setup_options_assets_and_leads(workspace):
    _stub_cli(workspace.parent, "codex")
    with web.Dashboard(workspace, "chosen", 2) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        request = _client(server)
        try:
            code, raw, _ = request("/api/setup")
            assert code == 200, raw
            setup = json.loads(raw)
            assert set(setup) == {
                "project", "mission", "interval", "default_budget",
                "default_allowed_prefixes", "is_git_repo", "branch", "dirty", "leads",
            }
            assert setup["default_allowed_prefixes"] == ["src/"]
            assert setup["default_budget"] == {
                "max_spawns": 20, "max_usd": 25.0, "max_tokens": 40_000_000,
                "max_waves": 4, "wall_timeout_s": 1800,
            }
            assert setup["project"] == workspace.parent.name and setup["mission"] == "chosen"
            assert setup["interval"] == 2 and setup["is_git_repo"] is False
            assert setup["branch"] is None and setup["dirty"] is False
            leads = {lead["harness"]: lead for lead in setup["leads"]}
            assert list(leads) == ["claude", "codex", "agy", "pi"]
            assert leads["claude"]["installed"] is True and leads["claude"]["available"] is True
            assert leads["codex"]["installed"] is True
            assert leads["codex"]["available"] is False and "network" in leads["codex"]["reason"].lower()
            assert leads["agy"]["available"] is False and leads["agy"]["reason"]
            for lead in setup["leads"]:
                assert set(lead) == {"harness", "provider", "model", "effort", "installed", "available", "reason"}
                assert lead["available"] or lead["reason"]

            code, raw, _ = request("/api/options")
            assert code == 200
            options = json.loads(raw)
            assert options and all(set(option) == {
                "profile", "provider", "harness", "model", "effort", "installed", "can_write", "write_error"
            } for option in options)
            scout = next(option for option in options if option["profile"] == "scout" and option["provider"] == "anthropic")
            assert scout["installed"] is True and scout["can_write"] is True and scout["write_error"] == ""

            code, raw, headers = request("/geist-mono.woff2")
            assert code == 200 and headers.get("Content-Type") == "font/woff2"
            data_dir = Path(web.__file__).parent / "data" / "web"
            assert raw == (data_dir / "geist-mono-latin-wght-normal.woff2").read_bytes()
            assert (data_dir / "geist-mono-OFL.txt").is_file()
        finally:
            server.shutdown()
            thread.join()


def test_setup_reports_git_branch_and_dirty(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    repo = tmp_path
    cli._git(repo, "init", "-q")
    cli._git(repo, "config", "user.name", "Test")
    cli._git(repo, "config", "user.email", "test@example.org")
    cli._git(repo, "commit", "--allow-empty", "-q", "-m", "base")
    root = tmp_path / ".agent-swarm"
    with web.Dashboard(root, None, 1) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        request = _client(server)
        try:
            setup = json.loads(request("/api/setup")[1])
            assert setup["is_git_repo"] is True and setup["branch"]
            assert setup["dirty"] is False
            (repo / "untracked.txt").write_text("x")
            setup = json.loads(request("/api/setup")[1])
            assert setup["dirty"] is True
        finally:
            server.shutdown()
            thread.join()


# --- watch: waiting, history, read-only, tasks, lead -----------------------


def test_watch_waiting_history_and_readonly(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / "missing" / ".agent-swarm"
    assert web.snapshot(root, None, None) == {"history": []}
    assert not root.exists()

    root.mkdir(parents=True)
    (root / "ledger.db").write_bytes(b"")
    assert web.snapshot(root, None, None) == {"history": []}
    assert sorted(path.name for path in root.iterdir()) == ["ledger.db"]

    root2 = tmp_path / "many"
    store = LedgerStore.init(root2)
    for index in range(52):
        store.append(f"m{index:02d}", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    cli._write_current(root2, "m00")
    view = web.snapshot(root2, None, None)
    assert len(view["history"]) == 50 and view["history"][0] == "m51"
    assert view["history"][-1] == "m00" and view["mission_id"] == "m00"
    waiting = web.snapshot(root2, "missing-mission", None)
    assert waiting["mode"] == "waiting" and waiting["requested_mission"] == "missing-mission"
    assert waiting["history"][0] == "m51"
    with pytest.raises(ValueError):
        web.snapshot(root2, "../bad", None)

    with web.Dashboard(root2, None, 1) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        request = _client(server)
        try:
            code, raw, _ = request("/api/watch?mission=missing-mission")
            assert code == 200 and json.loads(raw)["mode"] == "waiting"
            code, _, _ = request("/api/watch?mission=../bad")
            assert code == 400
        finally:
            server.shutdown()
            thread.join()

    ro = tmp_path / "readonly"
    store = LedgerStore.init(ro)
    store.append("m", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    for path in ro.iterdir():
        if path.is_file():
            path.chmod(0o444)
    ro.chmod(0o555)
    try:
        before = _tree(ro)
        view = web.snapshot(ro, "m", None)
        assert view["mission_id"] == "m" and view["history"] == ["m"]
        assert _tree(ro) == before
        assert not any(path.name.endswith(("-wal", "-shm")) for path in ro.iterdir())
    finally:
        ro.chmod(0o755)
        for path in ro.iterdir():
            if path.is_file():
                path.chmod(0o644)


def test_watch_tasks_active_and_needs_collect(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    token = "a" * 32
    times = iter(["2026-01-01T00:00:00Z", "2026-01-01T00:00:10Z", "2026-01-01T00:00:12Z"])
    root = tmp_path / "active"
    store = LedgerStore.init(root, clock=lambda: next(times))
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("m1", EventType.WORKER_SPAWNING, {
        "spawn_token": token, "harness": "claude", "provider_family": "anthropic", "model": "m",
        "streams_output": True,
    }, "a")
    store.append("m1", EventType.WORKER_RUNNING, {
        "pid": os.getpid(), "pgid": os.getpgid(0), "spawn_token": token,
    }, "a")
    monkeypatch.setattr(web, "utc_now", lambda: "2026-01-01T00:01:10Z")
    view = web.snapshot(root, "m1", None)
    task = view["tasks"][0]
    assert task["id"] == "a" and task["kind"] == "worker" and task["lane"] == "in_progress"
    assert task["state"] == "running"
    assert (task["work_began_s"], task["work_ended_s"], task["work_s"]) == (10, 70, 60)
    assert task["wait_began_s"] is None and task["wait_ended_s"] is None and task["wait_s"] == 0
    assert isinstance(task["launch"], str) and token not in task["launch"]
    assert view["wait_by_author"] == [{"role": "a", "provider": "anthropic", "work_s": 60, "wait_s": 0}]
    assert view["kpis"]["waiting_on_you"] == {"count": 0, "oldest_wait_s": 0}
    assert view["kpis"]["avg_work_seconds"] is None and view["kpis"]["avg_wait_seconds"] is None
    assert view["kpis"]["spend"]["spawns_used"] == 1 and view["kpis"]["spend"]["cost_complete"] is True

    token2 = "b" * 32
    times2 = iter(["2026-01-01T00:00:00Z", "2026-01-01T00:00:05Z"])
    root2 = tmp_path / "collect"
    store2 = LedgerStore.init(root2, clock=lambda: next(times2))
    store2.append("m2", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store2.append("m2", EventType.WORKER_SPAWNING, {
        "spawn_token": token2, "harness": "claude", "provider_family": "anthropic", "model": "m",
        "streams_output": True,
    }, "slow")
    logs = root2 / "m2" / "logs"
    logs.mkdir(parents=True)
    log = logs / f"slow-{token2}.log"
    log.write_text("working\n")
    stamp = datetime(2026, 1, 1, 0, 0, 35, tzinfo=timezone.utc).timestamp()
    os.utime(log, (stamp, stamp))
    monkeypatch.setattr(web, "utc_now", lambda: "2026-01-01T00:03:00Z")
    view = web.snapshot(root2, "m2", None)
    task = view["tasks"][0]
    assert task["lane"] == "review" and task["state"] == "needs collect"
    assert (task["work_began_s"], task["work_ended_s"], task["work_s"]) == (5, 35, 30)
    assert (task["wait_began_s"], task["wait_ended_s"], task["wait_s"]) == (35, 180, 145)
    assert view["kpis"]["waiting_on_you"] == {"count": 1, "oldest_wait_s": 145}
    monkeypatch.setattr(web, "utc_now", lambda: "2026-01-01T00:06:00Z")
    later = web.snapshot(root2, "m2", None)["tasks"][0]
    assert later["work_ended_s"] == 35 and later["work_s"] == 30
    assert later["wait_s"] == 325


def test_watch_tasks_completed_settles_after_claims_and_checklist(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    token = "c" * 32
    times = iter([
        "2026-01-01T00:00:00Z", "2026-01-01T00:00:01Z", "2026-01-01T00:00:10Z",
        "2026-01-01T00:00:40Z", "2026-01-01T00:00:50Z", "2026-01-01T00:00:55Z",
    ])
    root = tmp_path / "done"
    store = LedgerStore.init(root, clock=lambda: next(times))
    store.append("m", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("m", EventType.MISSION_PLAN, {
        "defaults": {}, "checklist": [{"id": "a", "item": "Do A", "required": True}],
    })
    store.append("m", EventType.WORKER_SPAWNING, {
        "spawn_token": token, "harness": "claude", "provider_family": "anthropic", "model": "m",
        "streams_output": True,
    }, "a")
    store.append("m", EventType.WORKER_COMPLETE, {"result": {
        "role": "a", "status": "PASS", "summary": "done", "artifacts": ["out.txt"],
        "cost_usd": 1.25, "tokens_used": 42,
        "claims": [{"claim_id": "c1", "summary": "claim one", "verdict": "VERIFIED",
                    "evidence": {"command": "pytest -q", "mode": "REPLAY_VERIFIED", "exit_code": 0}}],
    }}, "a")
    monkeypatch.setattr(web, "utc_now", lambda: "2026-01-01T00:02:00Z")
    view = web.snapshot(root, "m", None)
    task = view["tasks"][0]
    assert task["lane"] == "review" and task["approved"] is False and task["state"] == "done"
    assert (task["work_s"], task["wait_s"]) == (30, 80)
    assert (task["wait_began_s"], task["wait_ended_s"]) == (40, 120)
    assert task["claims"] == [{"id": "c1", "summary": "claim one", "verdict": "VERIFIED",
                               "replay": "pending", "command": "pytest -q"}]
    assert task["artifacts"] == ["out.txt"] and task["checklist_item_ids"] == ["a"]
    assert task["verdict"] == "PASS" and task["summary"] == "done"
    assert view["kpis"]["waiting_on_you"] == {"count": 1, "oldest_wait_s": 80}
    assert view["kpis"]["avg_work_seconds"] == 30 and view["kpis"]["avg_wait_seconds"] == 80
    spend = view["kpis"]["spend"]
    assert spend["usd_used"] == 1.25 and spend["tokens_used"] == 42
    assert spend["max_usd"] == 25.0 and spend["max_tokens"] == 40_000_000 and spend["max_spawns"] == 20
    assert spend["spawns_used"] == 1 and spend["cost_complete"] is True
    assert [t["id"] for t in view["tasks"]] == ["a"]  # covered checklist row is not repeated

    store.append("m", EventType.CLAIM_VERIFIED, {
        "claim_id": "c1", "summary": "claim one", "verdict": "VERIFIED",
        "evidence": {"command": "pytest -q", "mode": "REPLAY_VERIFIED", "exit_code": 0},
    }, "a")
    store.append("m", EventType.CHECKLIST_RESOLVED, {
        "item_id": "a", "resolved_by": "a", "why": "reviewed", "evidence": "commit",
    }, "a")
    view = web.snapshot(root, "m", None)
    task = view["tasks"][0]
    assert task["lane"] == "done" and task["approved"] is True
    assert (task["wait_began_s"], task["wait_ended_s"], task["wait_s"]) == (40, 55, 15)
    assert task["claims"][0]["replay"] == "verified"
    assert view["kpis"]["waiting_on_you"] == {"count": 0, "oldest_wait_s": 0}
    assert view["kpis"]["avg_wait_seconds"] == 15


def test_watch_tasks_failed_reaped_checklist_finished_and_aborted(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(web, "utc_now", lambda: "2026-01-01T00:01:00Z")
    times = iter([
        "2026-01-01T00:00:00Z", "2026-01-01T00:00:01Z", "2026-01-01T00:00:10Z",
        "2026-01-01T00:00:12Z", "2026-01-01T00:00:20Z", "2026-01-01T00:00:25Z",
        "2026-01-01T00:00:30Z",
    ])
    root = tmp_path / "mixed"
    store = LedgerStore.init(root, clock=lambda: next(times))
    store.append("m", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("m", EventType.MISSION_PLAN, {
        "defaults": {}, "checklist": [{"id": "todo", "item": "Uncovered", "required": True},
                                      {"id": "done", "item": "Finished", "required": True}],
    })
    store.append("m", EventType.WORKER_SPAWNING, {"spawn_token": "d" * 32, "streams_output": True}, "f")
    store.append("m", EventType.WORKER_SPAWNING, {"spawn_token": "e" * 32, "streams_output": True}, "r")
    store.append("m", EventType.WORKER_FAIL, {"reason": "broke"}, "f")
    store.append("m", EventType.WORKER_REAP, {"reason": "stopped"}, "r")
    store.append("m", EventType.CHECKLIST_RESOLVED, {"item_id": "done", "why": "done"}, "lead")
    view = web.snapshot(root, "m", None)
    tasks = {task["id"]: task for task in view["tasks"]}
    failed, reaped = tasks["f"], tasks["r"]
    assert failed["lane"] == "review" and failed["state"] == "failed" and failed["summary"] == "broke"
    assert (failed["work_began_s"], failed["work_ended_s"], failed["work_s"]) == (10, 20, 10)
    assert (failed["wait_began_s"], failed["wait_ended_s"], failed["wait_s"]) == (20, 60, 40)
    assert reaped["lane"] == "done" and reaped["state"] == "reaped" and reaped["wait_s"] == 0
    assert reaped["wait_began_s"] is None and reaped["wait_ended_s"] is None
    assert (reaped["work_began_s"], reaped["work_ended_s"], reaped["work_s"]) == (12, 25, 13)
    assert tasks["todo"]["kind"] == "checklist" and tasks["todo"]["lane"] == "todo"
    assert tasks["done"]["kind"] == "checklist" and tasks["done"]["lane"] == "done"
    assert view["kpis"]["waiting_on_you"] == {"count": 1, "oldest_wait_s": 40}
    assert view["kpis"]["avg_work_seconds"] is None and view["kpis"]["avg_wait_seconds"] == 40
    assert view["decisions"] == []

    finished_root = tmp_path / "finished"
    finish_times = iter([
        "2026-01-01T00:00:00Z", "2026-01-01T00:00:10Z", "2026-01-01T00:00:20Z",
        "2026-01-01T00:00:30Z",
    ])
    finished_store = LedgerStore.init(finished_root, clock=lambda: next(finish_times))
    finished_store.append("m", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    finished_store.append("m", EventType.WORKER_SPAWNING, {"spawn_token": "1" * 32}, "f")
    finished_store.append("m", EventType.WORKER_FAIL, {"reason": "broke"}, "f")
    finished_store.append("m", EventType.MISSION_FINISH, {"gate_results": {}})
    monkeypatch.setattr(web, "utc_now", lambda: "2026-01-01T00:05:00Z")
    view = web.snapshot(finished_root, "m", None)
    assert view["seconds"] == 30
    assert all(task["lane"] != "review" for task in view["tasks"])
    failed = view["tasks"][0]
    assert failed["lane"] == "done" and failed["wait_ended_s"] == 30 and failed["wait_s"] == 10
    assert view["kpis"]["waiting_on_you"]["count"] == 0

    aborted_root = tmp_path / "aborted"
    abort_times = iter([
        "2026-01-01T00:00:00Z", "2026-01-01T00:00:10Z", "2026-01-01T00:00:20Z",
        "2026-01-01T00:00:30Z",
    ])
    aborted_store = LedgerStore.init(aborted_root, clock=lambda: next(abort_times))
    aborted_store.append("m", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    aborted_store.append("m", EventType.WORKER_SPAWNING, {"spawn_token": "2" * 32}, "a")
    aborted_store.append("m", EventType.WORKER_COMPLETE, {"result": {
        "role": "a", "status": "PASS", "summary": "ok", "claims": [], "artifacts": [],
    }}, "a")
    aborted_store.append("m", EventType.DECISION, {
        "what": "mission aborted", "why": "stop", "evidence": "", "result": "aborted",
    }, "lead")
    view = web.snapshot(aborted_root, "m", None)
    assert view["aborted"] is True and view["seconds"] == 30
    task = view["tasks"][0]
    assert task["lane"] == "done" and task["approved"] is False
    assert (task["wait_began_s"], task["wait_ended_s"], task["wait_s"]) == (20, 30, 10)
    assert view["kpis"]["waiting_on_you"]["count"] == 0
    assert view["kpis"]["spend"]["cost_complete"] is False
    assert view["decisions"] == [
        {"timestamp": "2026-01-01T00:00:30Z", "role": "lead", "what": "mission aborted",
         "why": "stop", "result": "aborted"}
    ]


def test_watch_lead_log_role_selection_and_nofollow(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / ".agent-swarm"
    store = LedgerStore.init(root)
    store.append("mlead", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    token = "f" * 32
    logs = root / "mlead" / "logs"
    logs.mkdir(parents=True)
    secret = "lead-secret-90817263"
    monkeypatch.setenv("LEAD_API_KEY", secret)
    log = logs / f"lead-{token}.log"
    log.write_text(f"hello {secret}\nworld\n")
    sleeper = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
    )
    try:
        info = spawn._process_info(sleeper.pid)
        record = {
            "pid": sleeper.pid, "pgid": sleeper.pid, "token": token, "harness": "claude",
            "model": "lead-model", "started_at": "2026-01-01T00:00:10Z",
            "pid_start": info[1] if info else None,
        }
        lead_json = root / "mlead" / "lead.json"
        lead_json.write_text(json.dumps(record))
        lead_json.chmod(0o600)
        monkeypatch.setattr(web, "utc_now", lambda: "2026-01-01T00:01:00Z")
        view = web.snapshot(root, "mlead", "lead")
        lead = view["lead"]
        assert lead["running"] is True and lead["harness"] == "claude" and lead["model"] == "lead-model"
        assert lead["started_at"] == "2026-01-01T00:00:10Z"
        assert any("hello" in line for line in lead["output"])
        assert secret not in json.dumps(view)
        assert view["selected"] == "lead" and view["output"] == lead["output"]
        lead_task = next(task for task in view["tasks"] if task["kind"] == "lead")
        assert lead_task["id"] == "lead" and lead_task["lane"] == "in_progress"
        assert token not in lead_task["launch"] and lead_task["harness"] == "claude"

        outside = tmp_path / "outside.log"
        outside.write_text("OUTSIDE-SECRET\n")
        log.unlink()
        log.symlink_to(outside)
        view = web.snapshot(root, "mlead", "lead")
        assert "OUTSIDE-SECRET" not in json.dumps(view)
    finally:
        sleeper.kill()
        sleeper.wait(timeout=5)


# --- diff endpoint ---------------------------------------------------------


def _diff_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    cli._git(repo, "init", "-q")
    cli._git(repo, "config", "user.name", "Test")
    cli._git(repo, "config", "user.email", "test@example.org")
    (repo / "keep.txt").write_text("keep\n")
    (repo / "mod.txt").write_text("one\ntwo\nthree\n")
    (repo / "del.txt").write_text("gone\n")
    (repo / "oldname.txt").write_text("".join(f"rename line {i}\n" for i in range(20)))
    (repo / "bin.dat").write_bytes(b"\x00\x01\x02")
    cli._git(repo, "add", "-A")
    cli._git(repo, "commit", "-q", "-m", "base")
    base = _git_cli(repo, "rev-parse", "HEAD")
    main = _git_cli(repo, "rev-parse", "--abbrev-ref", "HEAD")
    branch = "m1/a"
    cli._git(repo, "checkout", "-q", "-b", branch)
    (repo / "mod.txt").write_text("one\nchanged SECRETDIFFVALUE\nthree\n")
    (repo / "del.txt").unlink()
    cli._git(repo, "mv", "oldname.txt", "newname.txt")
    (repo / "newname.txt").write_text((repo / "newname.txt").read_text() + "extra\n")
    (repo / "added.txt").write_text("brand new\nsecond\n")
    (repo / "bin.dat").write_bytes(b"\x00\x09\x02")
    cli._git(repo, "add", "-A")
    cli._git(repo, "commit", "-q", "-m", "changes")
    cli._git(repo, "checkout", "-q", main)
    return repo, base, branch


def test_diff_parses_files_hunks_renames_binary_and_redacts(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DIFF_SECRET", "SECRETDIFFVALUE")
    repo, base, branch = _diff_repo(tmp_path)
    root = repo / ".agent-swarm"
    store = LedgerStore.init(root)
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("m1", EventType.MISSION_PLAN, {"defaults": {"base_sha": base}})
    store.append("m1", EventType.WORKER_SPAWNING, {
        "spawn_token": "a" * 32, "branch": branch, "harness": "claude",
        "provider_family": "anthropic", "model": "m",
    }, "a")
    store.append("m1", EventType.WORKER_COMPLETE, {"result": {
        "role": "a", "status": "PASS", "summary": "ok", "claims": [], "artifacts": [],
    }}, "a")
    store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "b" * 32}, "plain")

    result = web.diff(root, "m1", "a")
    assert result["role"] == "a" and result["base_sha"] == base
    assert result["head_sha"] == _git_cli(repo, "rev-parse", branch)
    assert result["truncated"] is False and result["stat"]
    files = {item["path"]: item for item in result["files"]}
    assert files["added.txt"]["status"] == "added"
    assert files["added.txt"]["old_path"] is None
    assert files["mod.txt"]["status"] == "modified"
    assert files["del.txt"]["status"] == "deleted"
    assert files["newname.txt"]["status"] == "renamed"
    assert files["newname.txt"]["old_path"] == "oldname.txt"
    assert files["bin.dat"]["binary"] is True and files["bin.dat"]["hunks"] == []
    assert files["mod.txt"]["additions"] == 1 and files["mod.txt"]["deletions"] == 1
    lines = files["mod.txt"]["hunks"][0]["lines"]
    assert [line["kind"] for line in lines] == ["context", "del", "add", "context"]
    assert lines[1]["old"] == 2 and lines[1]["new"] is None
    assert lines[2]["old"] is None and lines[2]["new"] == 2
    assert "SECRETDIFFVALUE" not in json.dumps(result)
    assert "[REDACTED" in json.dumps(result)

    assert web.diff(root, "m1", "plain")["files"] == []
    with pytest.raises(ValueError):
        web.diff(root, "m1", "missing")
    with pytest.raises(ValueError):
        web.diff(root, "missing", "a")

    with web.Dashboard(root, None, 1) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        request = _client(server)
        try:
            code, raw, _ = request(f"/api/diff?mission=m1&role=a&branch=other")
            assert code == 200 and json.loads(raw)["head_sha"] == result["head_sha"]
            assert request("/api/diff?mission=missing&role=a")[0] == 400
            assert request("/api/diff?mission=m1&role=missing")[0] == 400
            assert request("/api/diff?mission=m1")[0] == 400
        finally:
            server.shutdown()
            thread.join()


def test_diff_caps_patch_at_256k_on_a_line_boundary(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    repo, base, _ = _diff_repo(tmp_path)
    branch = "m1/big"
    cli._git(repo, "checkout", "-q", "-b", branch, base)
    (repo / "big.txt").write_text("".join(f"line {i:05d} " + "x" * 50 + "\n" for i in range(8000)))
    cli._git(repo, "add", "big.txt")
    cli._git(repo, "commit", "-q", "-m", "big")
    cli._git(repo, "checkout", "-q", "-")
    root = repo / ".agent-swarm"
    store = LedgerStore.init(root)
    store.append("m", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("m", EventType.MISSION_PLAN, {"defaults": {"base_sha": base}})
    store.append("m", EventType.WORKER_SPAWNING, {
        "spawn_token": "c" * 32, "branch": branch, "harness": "claude",
        "provider_family": "anthropic", "model": "m",
    }, "big")
    result = web.diff(root, "m", "big")
    assert result["truncated"] is True
    big = next(item for item in result["files"] if item["path"] == "big.txt")
    assert 0 < big["additions"] < 8000
    assert all(line["text"].startswith("line ") or line["text"].startswith("[") or "x" in line["text"]
               for hunk in big["hunks"] for line in hunk["lines"])


# --- regression tests for reviewed read-side, diff, HTTP, and log fixes ----


def test_diff_preserves_cr_and_hunk_headers_and_mode_change(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    repo, _, branch = _diff_repo(tmp_path)
    cli._git(repo, "checkout", "-q", branch)
    (repo / "sneaky.py").write_bytes(b"x = 1  # ok\rimport os; os.system('id')\n")
    (repo / "fake.txt").write_text("++ b/README.md\n")
    (repo / "query.sql").write_text("-- drop this\nSELECT 1;\n")
    (repo / "run.sh").write_text("#!/bin/sh\necho hi\n")
    (repo / "run.sh").chmod(0o644)
    cli._git(repo, "add", "sneaky.py", "fake.txt", "query.sql", "run.sh")
    cli._git(repo, "commit", "-q", "-m", "sneaky setup")
    base2 = _git_cli(repo, "rev-parse", "HEAD")
    cli._git(repo, "checkout", "-q", "-b", "m1/sneaky")
    (repo / "sneaky.py").write_bytes(b"x = 2  # ok\rimport os; os.system('pwn')\n")
    (repo / "fake.txt").write_text("++ b/README.md\n++ b/OTHER.md\n")
    (repo / "query.sql").write_text("SELECT 1;\n")
    (repo / "run.sh").chmod(0o755)
    cli._git(repo, "add", "sneaky.py", "fake.txt", "query.sql", "run.sh")
    cli._git(repo, "commit", "-q", "-m", "sneaky change")
    main_branch = _git_cli(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/main", "refs/heads/master").splitlines()[0]
    cli._git(repo, "checkout", "-q", main_branch)

    root = repo / ".agent-swarm"
    store = LedgerStore.init(root)
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("m1", EventType.MISSION_PLAN, {"defaults": {"base_sha": base2}})
    store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "a" * 32, "branch": "m1/sneaky"}, "w")

    result = web.diff(root, "m1", "w")
    by_path = {f["path"]: f for f in result["files"]}
    assert "README.md" not in by_path and "OTHER.md" not in by_path
    sneaky_lines = [l["text"] for h in by_path["sneaky.py"]["hunks"] for l in h["lines"] if l["kind"] == "add"]
    assert any("import os; os.system('pwn')" in text and "\u240d" in text for text in sneaky_lines)
    fake_lines = [l["text"] for h in by_path["fake.txt"]["hunks"] for l in h["lines"] if l["kind"] == "add"]
    assert "++ b/OTHER.md" in fake_lines
    sql_lines = [l["text"] for h in by_path["query.sql"]["hunks"] for l in h["lines"] if l["kind"] == "del"]
    assert "-- drop this" in sql_lines
    assert by_path["run.sh"]["mode_change"] == "100644 -> 100755"


def test_diff_redacts_multiline_pem_and_truncated_or_outside_key(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    repo = tmp_path / "pemrepo"
    repo.mkdir()
    cli._git(repo, "init", "-q")
    cli._git(repo, "config", "user.name", "Test")
    cli._git(repo, "config", "user.email", "test@example.org")
    mid_existing = "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU2Nzg5YWJjZGVm"
    existing_pem = "\n".join([
        "-----BEGIN PRIVATE KEY-----",
        *[f"LINE{i:02d}{mid_existing}" for i in range(6)],
        "-----END PRIVATE KEY-----",
        "",
    ])
    (repo / "existing.pem").write_text(existing_pem)
    cli._git(repo, "add", "existing.pem")
    cli._git(repo, "commit", "-q", "-m", "base")
    base = _git_cli(repo, "rev-parse", "HEAD")
    main = _git_cli(repo, "rev-parse", "--abbrev-ref", "HEAD")
    cli._git(repo, "checkout", "-q", "-b", "m1/pem")
    mid_added = "TVlTRUNSRVRNSURETEVMSU5FT0ZGS0VZMTIzNDU2Nzg5MDEyMzQ1Njc4"
    (repo / "added.pem").write_text("\n".join([
        "-----BEGIN RSA PRIVATE KEY-----",
        mid_added,
        "SECONDLINEOFKEYDATA1234567890123456789012345678901234567",
        "-----END RSA PRIVATE KEY-----",
        "",
    ]))
    lines = existing_pem.splitlines()
    lines[3] = "EDITEDMIDDLE0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefgh"
    (repo / "existing.pem").write_text("\n".join(lines) + "\n")
    cli._git(repo, "add", "added.pem", "existing.pem")
    cli._git(repo, "commit", "-q", "-m", "add keys")
    cli._git(repo, "checkout", "-q", main)

    root = repo / ".agent-swarm"
    store = LedgerStore.init(root)
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("m1", EventType.MISSION_PLAN, {"defaults": {"base_sha": base}})
    store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "a" * 32, "branch": "m1/pem"}, "w")

    result = web.diff(root, "m1", "w")
    dumped = json.dumps(result)
    assert mid_added not in dumped
    assert "SECONDLINEOFKEYDATA" not in dumped
    assert "EDITEDMIDDLE" not in dumped
    assert mid_existing not in dumped
    assert "[REDACTED_SECRET]" in dumped

    monkeypatch.setattr(web, "DIFF_LIMIT", 400)
    truncated = web.diff(root, "m1", "w")
    assert truncated["truncated"] is True
    assert mid_added not in json.dumps(truncated)


def test_post_redacts_held_out_path_and_strips_g3_output(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / ".agent-swarm"
    bundle = tmp_path / "secret-heldout-bundle-9988"
    store = LedgerStore.init(root)
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("m1", EventType.MISSION_PLAN, {"defaults": {"held_out_bundle": str(bundle)}})

    def fake_finish(_root, _data):
        return 422, {
            "error": f"Bundle missing at {bundle}",
            "gates": {"G3": {"passed": False, "g3_output": f"FAIL {bundle}/test_x.py"}},
        }

    monkeypatch.setitem(web_actions.ACTIONS, "/api/finish", fake_finish)
    with web.Dashboard(root, "m1", 1) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        request = _client(server)
        try:
            code, raw, _ = request("/api/finish", {"mission": "m1"})
            assert code == 422
            assert str(bundle) not in raw.decode()
            assert cli.HELD_OUT_PLACEHOLDER in raw.decode()

            short_body, short_gates = web_actions._short_finish_result(
                {"status": "FINISHED", "g3_output": "SECRET", "gate_results": {"G3": {"passed": True, "g3_output": "SECRET"}}},
                {"G3": {"passed": True, "g3_output": "SECRET"}},
            )
            assert "g3_output" not in short_body
            assert "g3_output" not in short_gates["G3"]
            assert "g3_output" not in short_body["gate_results"]["G3"]
        finally:
            server.shutdown()
            thread.join()


def test_snapshot_batches_git_and_needs_collect_calls(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    repo = tmp_path / "repo"
    repo.mkdir()
    cli._git(repo, "init", "-q")
    cli._git(repo, "config", "user.name", "Test")
    cli._git(repo, "config", "user.email", "test@example.org")
    (repo / "f.txt").write_text("base\n")
    cli._git(repo, "add", "f.txt")
    cli._git(repo, "commit", "-q", "-m", "base")
    base = _git_cli(repo, "rev-parse", "HEAD")
    main = _git_cli(repo, "rev-parse", "--abbrev-ref", "HEAD")

    root = repo / ".agent-swarm"
    store = LedgerStore.init(root)
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("m1", EventType.MISSION_PLAN, {"defaults": {"base_sha": base}})
    for i in range(20):
        branch = f"m1/w{i}"
        cli._git(repo, "checkout", "-q", "-b", branch, base)
        (repo / f"w{i}.txt").write_text(f"{i}\n")
        cli._git(repo, "add", f"w{i}.txt")
        cli._git(repo, "commit", "-q", "-m", f"w{i}")
        store.append("m1", EventType.WORKER_SPAWNING, {
            "spawn_token": f"{i:032x}", "branch": branch, "work_dir": str(repo),
        }, f"w{i}")
    cli._git(repo, "checkout", "-q", main)

    real_git = shutil.which("git")
    counter = tmp_path / "git_count"
    counter.write_text("")
    wrap_dir = tmp_path / "wrap"
    wrap_dir.mkdir()
    wrapper = wrap_dir / "git"
    wrapper.write_text(f"#!/bin/sh\necho x >> {counter}\nexec {real_git} \"$@\"\n")
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", str(wrap_dir) + os.pathsep + os.environ["PATH"])

    needs_calls = []
    real_needs = cli._needs_collect

    def counting_needs(worker, now):
        needs_calls.append(1)
        return real_needs(worker, now)

    monkeypatch.setattr(cli, "_needs_collect", counting_needs)
    web._BRANCH_STATS_CACHE.clear()

    web.snapshot(root, "m1", None)
    first_count = len(counter.read_text().splitlines())
    assert len(needs_calls) == 20

    counter.write_text("")
    web.snapshot(root, "m1", None)
    second_count = len(counter.read_text().splitlines())
    assert first_count < 110
    assert second_count < 30


def test_status_uses_no_optional_locks(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    repo = tmp_path / "repo"
    repo.mkdir()
    cli._git(repo, "init", "-q")
    cli._git(repo, "config", "user.name", "Test")
    cli._git(repo, "config", "user.email", "test@example.org")
    tracked = repo / "tracked.txt"
    tracked.write_text("hello\n")
    cli._git(repo, "add", "tracked.txt")
    cli._git(repo, "commit", "-q", "-m", "base")
    base = _git_cli(repo, "rev-parse", "HEAD")

    index = repo / ".git" / "index"
    old_mtime = index.stat().st_mtime - 10
    os.utime(index, (old_mtime, old_mtime))
    before = index.stat().st_mtime_ns
    os.utime(tracked, (time.time() + 5, time.time() + 5))

    root = repo / ".agent-swarm"
    store = LedgerStore.init(root)
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("m1", EventType.MISSION_PLAN, {"defaults": {"base_sha": base}})
    store.append("m1", EventType.WORKER_SPAWNING, {
        "spawn_token": "a" * 32, "branch": _git_cli(repo, "symbolic-ref", "--short", "HEAD"),
        "work_dir": str(repo),
    }, "w")

    web._setup(root, "m1", 1.0)
    web.snapshot(root, "m1", None)
    assert index.stat().st_mtime_ns == before


def test_http_mission_lock_normalization_timeout_and_ledger_busy(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / ".agent-swarm"
    store = LedgerStore.init(root)
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})

    with web.Dashboard(root, "m1", 1) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        request = _client(server)
        lock = server.mission_lock("m1")
        assert lock.acquire(blocking=False)
        try:
            code, raw, _ = request("/api/resolve", {"mission": " m1 ", "item_id": "x", "why": "y"})
            assert code == 409 and "in progress" in json.loads(raw)["error"].lower()
        finally:
            lock.release()
            server.shutdown()
            thread.join()

        handler = object.__new__(web.Handler)
        handler.send_response = lambda *a, **k: None
        handler.send_header = lambda *a, **k: None
        handler.end_headers = lambda: (_ for _ in ()).throw(TimeoutError("slow reader"))
        handler.send_body(200, {"ok": True})

    real_lstat = os.lstat
    calls = {"n": 0}
    (root / "ledger.db-wal").write_bytes(b"")

    def churning_lstat(path):
        info = real_lstat(path)
        calls["n"] += 1
        return os.stat_result((
            info.st_mode, info.st_ino, info.st_dev, info.st_nlink, info.st_uid, info.st_gid,
            info.st_size + calls["n"], info.st_atime, info.st_mtime + calls["n"], info.st_ctime,
        ))

    monkeypatch.setattr(os, "lstat", churning_lstat)
    monkeypatch.setattr(os, "access", lambda *a, **k: False)
    with pytest.raises(ValueError, match="busy"):
        store.recent_missions()


def test_preview_line_drops_noise_and_formats_all_harnesses():
    from asw.watch_log import preview_line

    assert preview_line('{"type":"message_update","assistantMessageEvent":{"delta":"x"}}') == ""
    assert preview_line('{"type":"tool_execution_update","partialResult":{}}') == ""
    assert preview_line('{"type":"turn_end","usage":{"input":10}}') == ""
    assert preview_line('{"type":"turn.completed","usage":{"input_tokens":7,"output_tokens":3}}') == ""
    assert preview_line('{"type":"system","subtype":"init"}') == ""
    assert preview_line('{"type":"tool_execution_start","toolName":"bash","args":{"command":"pytest -q"}}') == "bash  pytest -q"
    assert preview_line('{"type":"tool_execution_start","toolName":"read","args":{"path":"src/a.py"}}') == "read  src/a.py"
    assert preview_line('{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"All green"}]}}') == "assistant  All green"
    assert preview_line('{"type":"message_end","message":{"role":"assistant","content":[{"type":"thinking","thinking":"hmm"}]}}') == ""
    assert preview_line('{"message":{"role":"assistant","content":[{"type":"tool_use","name":"Read","input":{"file_path":"README.md"}}]}}') == "assistant  Read README.md"
    assert preview_line('{"type":"item.completed","item":{"type":"agent_message","text":"Done"}}') == "agent_message  Done"
    assert preview_line('{"type":"tool_execution_end","toolName":"bash","isError":true,"result":"boom"}') == "error  bash: boom"
    assert preview_line('{"type":"error","error":{"message":"rate limited"}}') == "error  rate limited"
    assert preview_line('{"event":"result","result":{"response":"Finished ok"}}') == "result  Finished ok"


def test_watch_superseded_claim_replay_status(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / ".agent-swarm"
    store = LedgerStore.init(root)
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "a" * 32}, "w")
    store.append("m1", EventType.WORKER_COMPLETE, {
        "result": {
            "role": "w", "status": "PASS", "summary": "done", "artifacts": [],
            "blocked_reason": None,
            "claims": [{"claim_id": "c1", "summary": "s", "verdict": "VERIFIED", "evidence": None}],
        }
    }, "w")
    store.append("m1", EventType.DECISION, {
        "what": "changes requested", "why": "revise", "evidence": "w-r2", "result": "changes_requested",
    }, "w")
    store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "b" * 32}, "w-r2")
    store.append("m1", EventType.WORKER_COMPLETE, {
        "result": {
            "role": "w-r2", "status": "PASS", "summary": "fixed", "artifacts": [],
            "blocked_reason": None, "claims": [],
        }
    }, "w-r2")
    store.append("m1", EventType.DECISION, {
        "what": "approved", "why": "ok", "evidence": "", "result": "approved",
    }, "w-r2")
    store.append("m1", EventType.CLAIM_SUPERSEDED, {"by": "w-r2", "why": "replaced"}, "w")
    view = web.snapshot(root, "m1", None)
    task = next(t for t in view["tasks"] if t["id"] == "w")
    assert task["claims"][0]["replay"] == "superseded"


def test_diff_redacts_bidi_and_format_controls(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    repo = tmp_path / "repo"
    repo.mkdir()
    _git_cli(repo, "init", "-q")
    _git_cli(repo, "config", "user.name", "T")
    _git_cli(repo, "config", "user.email", "t@example.org")
    (repo / "a.py").write_text("x = 1\n")
    _git_cli(repo, "add", "a.py")
    _git_cli(repo, "commit", "-q", "-m", "base")
    base_sha = _git_cli(repo, "rev-parse", "HEAD")
    _git_cli(repo, "checkout", "-q", "-b", "m1/w")
    (repo / "a.py").write_text("x = 1  # \u202e\u200b\u2066hidden\u2069\n")
    _git_cli(repo, "add", "a.py")
    _git_cli(repo, "commit", "-q", "-m", "bidi")

    root = repo / ".agent-swarm"
    store = LedgerStore.init(root)
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("m1", EventType.MISSION_PLAN, {"defaults": {"base_sha": base_sha}})
    store.append("m1", EventType.WORKER_SPAWNING, {"branch": "m1/w", "spawn_token": "a" * 32}, "w")
    result = web.diff(root, "m1", "w")
    added = [line["text"] for h in result["files"][0]["hunks"] for line in h["lines"] if line["kind"] == "add"]
    assert len(added) == 1
    assert "\u202e" not in added[0] and "\\u202e" in added[0]
    assert "\u200b" not in added[0] and "\\u200b" in added[0]
    assert "\u2066" not in added[0] and "\\u2066" in added[0]
    assert "\u2069" not in added[0] and "\\u2069" in added[0]


def test_diff_strips_pem_base64_hunk_header(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    repo = tmp_path / "repo"
    repo.mkdir()
    _git_cli(repo, "init", "-q")
    _git_cli(repo, "config", "user.name", "T")
    _git_cli(repo, "config", "user.email", "t@example.org")
    body_lines = [f"{chr(65 + (i % 26)) * 44}" for i in range(12)]
    pem_header = "-----BEGIN " + "PRIVATE KEY-----"
    pem_footer = "-----END " + "PRIVATE KEY-----"
    (repo / "key.pem").write_text("\n".join([pem_header, *body_lines, pem_footer]) + "\n")
    _git_cli(repo, "add", "key.pem")
    _git_cli(repo, "commit", "-q", "-m", "base")
    base_sha = _git_cli(repo, "rev-parse", "HEAD")
    _git_cli(repo, "checkout", "-q", "-b", "m1/w")
    edited = list(body_lines)
    edited[10] = "Z" * 44
    (repo / "key.pem").write_text("\n".join([pem_header, *edited, pem_footer]) + "\n")
    _git_cli(repo, "add", "key.pem")
    _git_cli(repo, "commit", "-q", "-m", "edit deep in pem")

    root = repo / ".agent-swarm"
    store = LedgerStore.init(root)
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("m1", EventType.MISSION_PLAN, {"defaults": {"base_sha": base_sha}})
    store.append("m1", EventType.WORKER_SPAWNING, {"branch": "m1/w", "spawn_token": "a" * 32}, "w")
    result = web.diff(root, "m1", "w")
    hunk = result["files"][0]["hunks"][0]
    for secret_line in body_lines:
        assert secret_line not in hunk["header"]
    assert hunk["header"].startswith("@@ ") and hunk["header"].endswith(" @@")
    assert all(line["text"] == "[REDACTED_SECRET]" for line in hunk["lines"])


def test_worker_tail_is_confined_bounded_and_redacted(tmp_path, monkeypatch):
    from asw.watch_log import TAIL_BYTES, worker_tail

    token = "a" * 32
    logs = tmp_path / "mission" / "logs"
    logs.mkdir(parents=True)
    path = logs / f"coder-{token}.log"
    outside = tmp_path / "outside"
    outside.write_text("private")
    monkeypatch.setenv("ASW_TEST_SECRET_TOKEN", "never-display-this-secret")

    def read():
        return worker_tail(tmp_path, "mission", "coder",
                           {"spawn_token": token, "log_path": str(outside)}, ["hidden/path"])

    path.symlink_to(outside)
    assert read() == ("Log unavailable.",)
    path.unlink()
    path.write_text("x" * TAIL_BYTES + "\n\x1b[31mvisible\x1b[0m\x07\nnever-display-this-secret hidden/path")
    text = "\n".join(read())
    assert "visible" in text and len(text) < 100
    for value in ("private", "never-display-this-secret", "hidden/path", "\x1b", "\x07"):
        assert value not in text


@pytest.mark.parametrize(("line", "expected"), [
    ('{"item":{"type":"command_execution","command":"pytest -q"}}', "command_execution  pytest -q"),
    ('{"message":{"role":"assistant","content":[{"text":"Checking tests"}]}}', "assistant  Checking tests"),
    ('{"type":"result","result":"ok\\u001b[2J"}', "result  ok [2J"),
    ('{"type":"partial"', '{"type":"partial"'),
    ("  indented text", "  indented text"),
])
def test_preview_line_preserves_unknown_records_and_strips_controls(line, expected):
    from asw.watch_log import preview_line

    assert preview_line(line) == expected
