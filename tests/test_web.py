"""Dashboard reads use watch projections. Launch tests never call real providers."""
import json
import os
import threading
import time
from http.client import HTTPConnection

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, web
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
