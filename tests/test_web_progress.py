"""Worker progress parsing, watch additions, and the /api/worker contract."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.client import HTTPConnection
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import spawn, web, worker_progress
from asw.schema import EventType
from asw.store import LedgerStore


def _client(server):
    def request(path, body=None, **headers):
        headers.setdefault("Authorization", "Bearer " + server.token)
        if body is not None:
            headers.setdefault("Content-Type", "application/json")
            headers.setdefault("Origin", server.origin)
        data = json.dumps(body) if body is not None else None
        conn = HTTPConnection(*server.server_address, timeout=20)
        try:
            conn.request("POST" if data is not None else "GET", path, data, headers)
            response = conn.getresponse()
            raw = response.read()
            return response.status, json.loads(raw) if raw else None, dict(response.getheaders())
        finally:
            conn.close()
    return request


def _mission(tmp_path, monkeypatch, *, mission="m1"):
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / ".agent-swarm"
    store = LedgerStore.init(root)
    store.append(mission, EventType.MISSION_INIT, {"objective": "obj", "done_predicate": "done"})
    return root, store


def _running_worker(root, store, role="w", *, harness="pi", details=None, mission="m1"):
    token = "a" * 32
    work_dir = root.parent / "work"
    work_dir.mkdir(exist_ok=True)
    payload = {
        "spawn_token": token,
        "harness": harness,
        "provider_family": "deepseek",
        "model": "model-x",
        "effort": "high",
        "work_dir": str(work_dir),
        "streams_output": True,
    }
    if details:
        payload.update(details)
    store.append(mission, EventType.WORKER_SPAWNING, payload, role)
    store.append(mission, EventType.WORKER_RUNNING, {
        "pid": os.getpid(), "pgid": os.getpgid(0), "spawn_token": payload["spawn_token"],
    }, role)
    logs = root / mission / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    log = logs / f"{role}-{payload['spawn_token']}.log"
    return token, work_dir, log


def _detail(root, role="w", mission="m1"):
    return web.worker_detail(root, mission, role)


def test_codex_log_steps_statuses_current_and_files(tmp_path, monkeypatch):
    root, store = _mission(tmp_path, monkeypatch)
    token, work_dir, log = _running_worker(root, store, harness="codex")
    lines = [
        {"type": "thread.started", "thread_id": "t"},
        {"type": "item.completed", "item": {
            "id": "i0", "type": "error", "severity": "warning", "message": "deprecated feature"}},
        {"type": "item.started", "item": {"id": "i1", "type": "tool_call", "tool": "exec"}},
        {"type": "item.started", "item": {
            "id": "i2", "type": "command_execution",
            "command": '/bin/zsh -lc "npm run test"',
            "aggregated_output": "", "exit_code": None, "status": "in_progress"}},
        {"type": "item.completed", "item": {
            "id": "i2", "type": "command_execution",
            "command": '/bin/zsh -lc "npm run test"',
            "aggregated_output": "ok", "exit_code": 0, "status": "completed"}},
        {"type": "item.started", "item": {
            "id": "i3", "type": "command_execution",
            "command": "/bin/zsh -lc 'false'", "status": "in_progress"}},
        {"type": "item.completed", "item": {
            "id": "i3", "type": "command_execution",
            "command": "/bin/zsh -lc 'false'", "aggregated_output": "boom",
            "exit_code": 1, "status": "completed"}},
        {"type": "item.started", "item": {
            "id": "i4", "type": "file_change",
            "changes": [{"path": str(work_dir / "src/web.py")}]}},
        {"type": "item.completed", "item": {
            "id": "i4", "type": "file_change",
            "changes": [{"path": str(work_dir / "src/web.py")}]}},
        {"type": "item.completed", "item": {
            "id": "i5", "type": "agent_message", "text": "Checking the layout at 390 px"}},
        {"type": "item.started", "item": {
            "id": "i6", "type": "command_execution",
            "command": '/bin/zsh -lc "pytest -q"', "status": "in_progress"}},
    ]
    log.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
    view = _detail(root)
    assert [step["kind"] for step in view["steps"]] == [
        "command", "command", "edit", "message", "command",
    ]
    assert [step["status"] for step in view["steps"]] == [
        "ok", "failed", "ok", "ok", "running",
    ]
    assert view["steps"][0]["label"] == "Running npm run test"
    assert view["steps"][0]["detail"] == "npm run test"
    assert view["steps"][2]["label"] == "Editing src/web.py"
    assert view["steps"][3]["detail"] == "Checking the layout at 390 px"
    assert view["current"]["label"] == "Running pytest -q"
    assert view["files"] == [{"path": "src/web.py", "action": "edit", "count": 1}]
    assert view["counts"] == {
        "command": 3, "read": 0, "edit": 1, "search": 0,
        "message": 1, "tool": 0, "error": 0,
    }


def test_agy_log_steps_statuses_current_and_files(tmp_path, monkeypatch):
    root, store = _mission(tmp_path, monkeypatch)
    token, work_dir, log = _running_worker(root, store, harness="agy")
    lines = [
        {"event": "init", "conversation_id": "c"},
        {"event": "step_update", "step_update": {
            "step_index": 0, "state": "DONE", "step_type": "user_input"}},
        {"event": "step_update", "step_update": {
            "step_index": 1, "state": "ACTIVE", "step_type": "tool", "tool_name": "read_file",
            "tool_info": {"name": "read_file", "parameters": {"Path": str(work_dir / "README.md")}}}},
        {"event": "step_update", "step_update": {
            "step_index": 1, "state": "DONE", "step_type": "tool", "tool_name": "read_file",
            "duration_seconds": 1.5,
            "tool_info": {"parameters": {"Path": str(work_dir / "README.md")}, "output": "10 lines"}}},
        {"event": "step_update", "step_update": {
            "step_index": 2, "state": "ACTIVE", "step_type": "tool", "tool_name": "run_command",
            "tool_info": {"parameters": {"CommandLine": "ls -la"}}}},
        {"event": "step_update", "step_update": {
            "step_index": 2, "state": "DONE", "step_type": "tool", "tool_name": "run_command",
            "duration_seconds": 0.25,
            "tool_info": {"parameters": {"CommandLine": "ls -la"}, "output": "a\nb"}}},
        {"event": "step_update", "step_update": {
            "step_index": 3, "state": "ACTIVE", "step_type": "tool",
            "tool_name": "replace_file_content",
            "tool_info": {"parameters": {"Path": str(work_dir / "src/a.py")}}}},
    ]
    log.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
    view = _detail(root)
    assert [step["kind"] for step in view["steps"]] == ["read", "command", "edit"]
    assert [step["status"] for step in view["steps"]] == ["ok", "ok", "running"]
    assert view["steps"][0]["label"] == "Reading README.md"
    assert view["steps"][0]["detail"] == "10 lines"
    assert view["steps"][0]["duration_s"] == 1.5
    assert view["steps"][1]["label"] == "Running ls -la"
    assert view["current"]["label"] == "Editing src/a.py"
    assert view["files"] == [
        {"path": "src/a.py", "action": "edit", "count": 1},
        {"path": "README.md", "action": "read", "count": 1},
    ]


def test_pi_log_steps_statuses_current_and_files(tmp_path, monkeypatch):
    root, store = _mission(tmp_path, monkeypatch)
    token, work_dir, log = _running_worker(root, store, harness="pi")
    lines = [
        {"type": "message_update", "assistantMessageEvent": {"delta": "x"}},
        {"type": "message_end", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "Looking at the parser"}]}},
        {"type": "tool_execution_start", "toolCallId": "c1", "toolName": "bash",
         "args": {"command": "/bin/zsh -lc 'pytest -q'"}},
        {"type": "tool_execution_end", "toolCallId": "c1", "toolName": "bash",
         "result": {"content": [{"type": "text", "text": "1 passed"}]}},
        {"type": "tool_execution_start", "toolCallId": "c2", "toolName": "read",
         "args": {"path": str(work_dir / "src/a.py")}},
        {"type": "tool_execution_end", "toolCallId": "c2", "toolName": "read",
         "result": {"content": [{"type": "text", "text": "file body"}]}},
        {"type": "tool_execution_start", "toolCallId": "c3", "toolName": "edit",
         "args": {"path": str(work_dir / "src/a.py")}},
    ]
    log.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
    view = _detail(root)
    assert [step["kind"] for step in view["steps"]] == ["message", "command", "read", "edit"]
    assert [step["status"] for step in view["steps"]] == ["ok", "ok", "ok", "running"]
    assert view["steps"][0]["detail"] == "Looking at the parser"
    assert view["steps"][1]["label"] == "Running pytest -q"
    assert view["steps"][2]["label"] == "Reading src/a.py"
    assert view["steps"][2]["detail"] == "file body"
    assert view["current"]["kind"] == "edit" and view["current"]["label"] == "Editing src/a.py"
    assert view["files"] == [
        {"path": "src/a.py", "action": "edit", "count": 1},
        {"path": "src/a.py", "action": "read", "count": 1},
    ]


def test_claude_log_steps_statuses_current_and_files(tmp_path, monkeypatch):
    root, store = _mission(tmp_path, monkeypatch)
    token, work_dir, log = _running_worker(root, store, harness="claude")
    lines = [
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "Starting the audit"},
            {"type": "tool_use", "id": "t1", "name": "Bash",
             "input": {"command": '/bin/zsh -lc "npm run typecheck"'}},
        ]}},
        {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "all good"}]}},
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "t2", "name": "Read",
             "input": {"file_path": str(work_dir / "src/a.ts")}},
        ]}},
        {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t2", "is_error": True,
             "content": [{"type": "text", "text": "permission denied"}]}]}},
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "t3", "name": "Edit",
             "input": {"file_path": str(work_dir / "src/a.ts")}},
        ]}},
    ]
    log.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
    view = _detail(root)
    assert [step["kind"] for step in view["steps"]] == ["message", "command", "read", "edit"]
    assert [step["status"] for step in view["steps"]] == ["ok", "ok", "failed", "running"]
    assert view["steps"][1]["label"] == "Running npm run typecheck"
    assert view["steps"][2]["detail"] == "permission denied"
    assert view["current"]["kind"] == "edit" and view["current"]["label"] == "Editing src/a.ts"
    assert view["files"] == [
        {"path": "src/a.ts", "action": "edit", "count": 1},
        {"path": "src/a.ts", "action": "read", "count": 1},
    ]


def test_redaction_secret_held_out_crossing_cut_and_task(tmp_path, monkeypatch):
    monkeypatch.setenv("REPORT_API_KEY", "private-api-09435280")
    root, store = _mission(tmp_path, monkeypatch)
    held = str(tmp_path / "held" / "bundle.py")
    store.append("m1", EventType.MISSION_PLAN, {"defaults": {"held_out_bundle": held}})
    secret = "private-api-09435280"
    token, work_dir, log = _running_worker(root, store, details={
        "task": f"Do not show {secret} or {held}",
    })
    # Secret starts near the cut boundary of the untruncated detail.
    output = "a" * 1990 + secret + "b" * 200
    lines = [
        {"type": "tool_execution_start", "toolCallId": "c1", "toolName": "bash",
         "args": {"command": f'cat {held} && echo {secret}'}},
        {"type": "tool_execution_start", "toolCallId": "c2", "toolName": "read",
         "args": {"path": held}},
        {"type": "tool_execution_end", "toolCallId": "c2", "toolName": "read",
         "result": {"content": [{"type": "text", "text": output + f" {held}"}]}},
    ]
    log.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
    view = _detail(root)
    dumped = json.dumps(view)
    assert secret not in dumped
    assert held not in dumped
    assert "[REDACTED_SECRET]" in dumped
    assert len(view["steps"][0]["label"]) <= 200
    assert len(view["steps"][1]["detail"]) <= 2000
    assert "b" * 100 in view["steps"][1]["detail"]


def test_partial_first_record_and_oversize_record(tmp_path, monkeypatch):
    root, store = _mission(tmp_path, monkeypatch)
    token, work_dir, log = _running_worker(root, store)
    huge = {"type": "tool_execution_start", "toolCallId": "c1", "toolName": "bash",
            "args": {"command": "x" * (140 * 1024)}}
    good = {"type": "tool_execution_start", "toolCallId": "c2", "toolName": "read",
            "args": {"path": str(work_dir / "later.py")}}
    log.write_text(json.dumps(huge) + "\n" + json.dumps(good) + "\n")
    snap = web.snapshot(root, "m1", None)
    task = next(t for t in snap["tasks"] if t["id"] == "w")
    assert task["current_step"] == {"kind": "read", "label": "Reading later.py"}

    # One record larger than the whole worker window: notice, never an error.
    token2 = "b" * 32
    giant = {"type": "tool_execution_start", "toolCallId": "c9", "toolName": "bash",
             "args": {"command": "y" * (worker_progress.WORKER_WINDOW + 1024)}}
    (logs := root / "m1" / "logs").mkdir(parents=True, exist_ok=True)
    (logs / f"w-{token2}.log").write_text(json.dumps(giant) + "\n")
    analysis = worker_progress.analyze(
        root, "m1", "w", {"spawn_token": token2},
        window=worker_progress.WORKER_WINDOW, running=False,
    )
    assert analysis["steps"] == [] and "exceeds" in analysis["notice"]
    assert "error" not in analysis["notice"].lower()


def test_symlinked_wrong_token_and_unreadable_log_are_safe(tmp_path, monkeypatch):
    root, store = _mission(tmp_path, monkeypatch)
    token, work_dir, log = _running_worker(root, store)
    outside = tmp_path / "outside.log"
    outside.write_text(json.dumps({
        "type": "tool_execution_start", "toolCallId": "c1", "toolName": "bash",
        "args": {"command": "OUTSIDE-SECRET"},
    }) + "\n")
    log.write_text("placeholder\n")
    log.unlink()
    log.symlink_to(outside)
    view = _detail(root)
    assert "OUTSIDE-SECRET" not in json.dumps(view)
    assert view["steps"] == [] and view["notice"]

    # A log name that is not bound to the recorded spawn token is never opened.
    root2, store2 = _mission(tmp_path / "two", monkeypatch)
    token2 = "c" * 32
    store2.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": token2, "harness": "pi"}, "w")
    logs2 = root2 / "m1" / "logs"
    logs2.mkdir(parents=True)
    (logs2 / f"w-{'d' * 32}.log").write_text(json.dumps({
        "type": "tool_execution_start", "toolCallId": "c1", "toolName": "bash",
        "args": {"command": "WRONG-TOKEN-SECRET"},
    }) + "\n")
    view2 = web.worker_detail(root2, "m1", "w")
    assert "WRONG-TOKEN-SECRET" not in json.dumps(view2)
    assert view2["steps"] == []


def test_http_worker_auth_errors_art_and_watch_rows(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / ".agent-swarm"
    store = LedgerStore.init(root)
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("m1", EventType.MISSION_PLAN, {
        "defaults": {}, "checklist": [{"id": "check-1", "item": "Verify", "required": True}],
    })
    token, work_dir, log = _running_worker(root, store)
    log.write_text(json.dumps({
        "type": "tool_execution_start", "toolCallId": "c1", "toolName": "bash",
        "args": {"command": "echo hi"},
    }) + "\n")
    monkeypatch.setitem(web.ASSETS, "/art-missing.png", ("no-such-art.png", "image/png"))
    with web.Dashboard(root, "m1", 1) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        request = _client(server)
        try:
            code, body, _ = request("/api/worker?mission=m1&role=w")
            assert code == 200 and body["role"] == "w" and body["steps"][0]["label"] == "Running echo hi"
            no_auth = HTTPConnection(*server.server_address, timeout=20)
            try:
                no_auth.request("GET", "/api/worker?mission=m1&role=w")
                response = no_auth.getresponse()
                assert response.status == 403
            finally:
                no_auth.close()
            assert request("/api/worker?mission=missing&role=w")[0] == 400
            assert request("/api/worker?mission=m1&role=missing")[0] == 400
            assert request("/api/worker?mission=m1")[0] == 400
            art = HTTPConnection(*server.server_address, timeout=20)
            try:
                art.request("GET", "/art-missing.png")
                response = art.getresponse()
                assert response.status == 404
            finally:
                art.close()
            code, snap, _ = request("/api/watch?mission=m1")
            assert code == 200
            rows = {row["id"]: row for row in snap["tasks"]}
            for row in rows.values():
                assert {"first_began_s", "current_step", "last_activity_at", "tokens_used", "cost_usd", "effort"} <= set(row)
            assert rows["w"]["current_step"] == {"kind": "command", "label": "Running echo hi"}
            assert rows["w"]["effort"] == "high"
            assert rows["check-1"]["current_step"] is None
            assert rows["check-1"]["first_began_s"] is None
            assert rows["check-1"]["last_activity_at"] is None
            assert rows["check-1"]["tokens_used"] is None
            assert rows["check-1"]["cost_usd"] is None
            assert rows["check-1"]["effort"] == ""
        finally:
            server.shutdown()
            thread.join()


def test_unreported_cost_is_null_and_reported_cost_is_kept(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / ".agent-swarm"
    store = LedgerStore.init(root)
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("m1", EventType.WORKER_SPAWNING, {
        "spawn_token": "a" * 32, "harness": "pi", "effort": "low",
    }, "free")
    store.append("m1", EventType.WORKER_COMPLETE, {"result": {
        "role": "free", "status": "PASS", "summary": "ok", "claims": [], "artifacts": [],
    }}, "free")
    store.append("m1", EventType.WORKER_SPAWNING, {
        "spawn_token": "b" * 32, "harness": "pi", "effort": "high",
    }, "paid")
    store.append("m1", EventType.WORKER_COMPLETE, {"result": {
        "role": "paid", "status": "PASS", "summary": "ok", "claims": [], "artifacts": [],
        "cost_usd": 1.25, "tokens_used": 42,
    }}, "paid")
    free = web.worker_detail(root, "m1", "free")
    assert free["cost_usd"] is None and free["tokens_used"] is None
    paid = web.worker_detail(root, "m1", "paid")
    assert paid["cost_usd"] == 1.25 and paid["tokens_used"] == 42
    rows = {row["id"]: row for row in web.snapshot(root, "m1", None)["tasks"]}
    assert rows["free"]["cost_usd"] is None and rows["free"]["tokens_used"] is None
    assert rows["paid"]["cost_usd"] == 1.25 and rows["paid"]["tokens_used"] == 42


def test_unchanged_log_is_not_parsed_twice_and_finished_worker_is_cached(tmp_path, monkeypatch):
    root, store = _mission(tmp_path, monkeypatch)
    token, work_dir, log = _running_worker(root, store)
    log.write_text(json.dumps({
        "type": "tool_execution_start", "toolCallId": "c1", "toolName": "bash",
        "args": {"command": "echo one"},
    }) + "\n")
    calls = []
    original = worker_progress._parse_text

    def counting(text):
        calls.append(text)
        return original(text)

    monkeypatch.setattr(worker_progress, "_parse_text", counting)
    web.snapshot(root, "m1", None)
    web.snapshot(root, "m1", None)
    assert len(calls) == 1
    log.write_text(log.read_text() + json.dumps({
        "type": "tool_execution_start", "toolCallId": "c2", "toolName": "bash",
        "args": {"command": "echo two"},
    }) + "\n")
    web.snapshot(root, "m1", None)
    assert len(calls) == 2

    # Finished workers are served from the terminal cache without touching the file again.
    finished_root = tmp_path / "finished" / ".agent-swarm"
    finished_store = LedgerStore.init(finished_root)
    finished_store.append("m2", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    finished_store.append("m2", EventType.WORKER_SPAWNING, {
        "spawn_token": "e" * 32, "harness": "pi", "streams_output": True,
    }, "done")
    finished_store.append("m2", EventType.WORKER_COMPLETE, {"result": {
        "role": "done", "status": "PASS", "summary": "ok", "claims": [], "artifacts": [],
        "cost_usd": 0.5, "tokens_used": 5,
    }}, "done")
    logs = finished_root / "m2" / "logs"
    logs.mkdir(parents=True)
    (logs / f"done-{'e' * 32}.log").write_text(json.dumps({
        "type": "tool_execution_start", "toolCallId": "c1", "toolName": "bash",
        "args": {"command": "echo done"},
    }) + "\n")
    web.snapshot(finished_root, "m2", None)
    opens = []
    real_open = worker_progress._log_file

    def counting_open(*args, **kwargs):
        opens.append(args)
        return real_open(*args, **kwargs)

    monkeypatch.setattr(worker_progress, "_log_file", counting_open)
    snap = web.snapshot(finished_root, "m2", None)
    assert opens == []
    task = next(row for row in snap["tasks"] if row["id"] == "done")
    assert task["current_step"] is None
    assert task["last_activity_at"]


def test_lead_row_and_worker_named_lead_audit_fix(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / ".agent-swarm"
    store = LedgerStore.init(root)
    store.append("m1", EventType.MISSION_INIT, {"objective": "Lead objective", "done_predicate": "d"})
    lead_token = "f" * 32
    logs = root / "m1" / "logs"
    logs.mkdir(parents=True)
    (logs / f"lead-{lead_token}.log").write_text(json.dumps({
        "type": "message_end", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "lead step"}]}},
    ) + "\n")
    lead_json = root / "m1" / "lead.json"
    sleeper = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True,
    )
    try:
        info = spawn._process_info(sleeper.pid)
        lead_json.write_text(json.dumps({
            "pid": sleeper.pid, "pgid": sleeper.pid, "token": lead_token,
            "harness": "pi", "model": "lead-model", "started_at": "2026-01-01T00:00:10Z",
            "pid_start": info[1] if info else None,
        }))
        lead_json.chmod(0o600)
        view = web.worker_detail(root, "m1", "lead")
        assert view["kind"] == "lead" and view["running"] is True
        assert view["steps"][0]["detail"] == "lead step"
    finally:
        sleeper.kill()
        sleeper.wait(timeout=5)

    # A registry worker named lead is always kind worker, even when lead.json also exists.
    worker_token = "1" * 32
    store.append("m1", EventType.WORKER_SPAWNING, {
        "spawn_token": worker_token, "harness": "pi", "streams_output": True,
    }, "lead")
    (logs / f"lead-{worker_token}.log").write_text(json.dumps({
        "type": "message_end", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "worker step"}]}},
    ) + "\n")
    snap = web.snapshot(root, "m1", "lead")
    rows = [row for row in snap["tasks"] if row["id"] == "lead"]
    assert len(rows) == 1 and rows[0]["kind"] == "worker"
    assert snap["selected"] == "lead" and snap["output"] == ["assistant  worker step"]
    detail = web.worker_detail(root, "m1", "lead")
    assert detail["kind"] == "worker" and detail["steps"][0]["detail"] == "worker step"
    assert not any(row["kind"] == "lead" for row in snap["tasks"] if row["id"] == "lead")


def _reset_cache():
    with worker_progress._CACHE_LOCK:
        worker_progress._CACHE.clear()
        worker_progress._CACHE_BYTES = 0


def test_growing_log_keeps_one_cache_entry_and_cache_is_byte_bounded(tmp_path, monkeypatch):
    _reset_cache()
    root, store = _mission(tmp_path, monkeypatch)
    token, work_dir, log = _running_worker(root, store)
    log.write_text(json.dumps({
        "type": "tool_execution_start", "toolCallId": "c0", "toolName": "bash",
        "args": {"command": "echo 0"},
    }) + "\n")
    for index in range(1, 41):
        with log.open("a") as handle:
            handle.write(json.dumps({
                "type": "tool_execution_start", "toolCallId": f"c{index}", "toolName": "bash",
                "args": {"command": f"echo {index}"},
            }) + "\n")
        view = _detail(root)
        assert view["steps"][-1]["label"] == f"Running echo {index}"
    keys = [
        key for key in worker_progress._CACHE
        if key[0] == "log" and key[1] == str(root) and key[2] == "m1"
    ]
    assert len(keys) == 1
    assert keys[0][4] == worker_progress.WORKER_WINDOW
    assert worker_progress._CACHE_BYTES <= worker_progress.MAX_CACHE_BYTES

    _reset_cache()
    monkeypatch.setattr(worker_progress, "MAX_CACHE_BYTES", 12_000)
    for index in range(6):
        sub = tmp_path / f"bounded-{index}"
        sub.mkdir()
        sub_root, sub_store = _mission(sub, monkeypatch)
        _token, _work_dir, sub_log = _running_worker(sub_root, sub_store)
        sub_log.write_text(json.dumps({
            "type": "tool_execution_start", "toolCallId": "c1", "toolName": "bash",
            "args": {"command": "x" * 1000},
        }) + "\n")
        _detail(sub_root)
        assert worker_progress._CACHE_BYTES <= 12_000
    assert 0 < len(worker_progress._CACHE) < 6
    assert worker_progress._CACHE_BYTES <= 12_000


def test_projection_cache_keys_on_redaction_values_and_work_dir(tmp_path, monkeypatch):
    _reset_cache()
    root, store = _mission(tmp_path, monkeypatch)
    token, work_dir, log = _running_worker(root, store)
    log.write_text(json.dumps({
        "type": "tool_execution_start", "toolCallId": "c1", "toolName": "read",
        "args": {"path": str(work_dir / "a.py")},
    }) + "\n")
    details = {"spawn_token": token, "work_dir": str(work_dir)}
    calls = []

    def clean(value):
        calls.append(str(value))
        return str(value)

    first = worker_progress.detail_progress(
        root, "m1", "w", details, clean, running=True, redaction_values=("one",),
    )
    count = len(calls)
    assert count > 0
    second = worker_progress.detail_progress(
        root, "m1", "w", details, clean, running=True, redaction_values=("one",),
    )
    assert second == first and len(calls) == count
    worker_progress.detail_progress(
        root, "m1", "w", details, clean, running=True, redaction_values=("two",),
    )
    assert len(calls) > count
    count = len(calls)
    other_details = {**details, "work_dir": str(tmp_path / "other")}
    worker_progress.detail_progress(
        root, "m1", "w", other_details, clean, running=True, redaction_values=("two",),
    )
    assert len(calls) > count

    first_watch = worker_progress.watch_progress(
        root, "m1", "w", details, clean, running=True, redaction_values=("one",),
    )
    count = len(calls)
    second_watch = worker_progress.watch_progress(
        root, "m1", "w", details, clean, running=True, redaction_values=("one",),
    )
    assert second_watch == first_watch and len(calls) == count


def test_held_out_normalised_paths_are_redacted(tmp_path, monkeypatch):
    root, store = _mission(tmp_path, monkeypatch)
    held = "tests/held_out.py"
    store.append("m1", EventType.MISSION_PLAN, {"defaults": {"held_out_bundle": held}})
    token, work_dir, log = _running_worker(root, store)
    log.write_text("\n".join(json.dumps(line) for line in [
        {"type": "tool_execution_start", "toolCallId": "c1", "toolName": "read",
         "args": {"path": "tests//held_out.py"}},
        {"type": "tool_execution_start", "toolCallId": "c2", "toolName": "edit",
         "args": {"path": f"{work_dir}/tests/./held_out.py"}},
    ]) + "\n")
    view = _detail(root)
    dumped = json.dumps(view)
    assert held not in dumped
    assert "tests//held_out.py" not in dumped
    placeholder = "[REDACTED_SECRET]"
    assert view["steps"][0]["label"] == f"Reading {placeholder}"
    assert view["steps"][1]["label"] == f"Editing {placeholder}"
    assert view["current"]["label"] == f"Editing {placeholder}"
    assert {row["path"] for row in view["files"]} == {placeholder}


def test_finished_worker_running_step_projects_unknown(tmp_path, monkeypatch):
    root, store = _mission(tmp_path, monkeypatch)
    token, work_dir, log = _running_worker(root, store)
    log.write_text(json.dumps({
        "type": "tool_execution_start", "toolCallId": "c1", "toolName": "bash",
        "args": {"command": "sleep 100"},
    }) + "\n")
    store.append("m1", EventType.WORKER_REAP, {"reason": "stopped"}, "w")
    view = _detail(root)
    assert view["running"] is False and view["current"] is None
    assert view["steps"][0]["status"] == "unknown"
    row = next(t for t in web.snapshot(root, "m1", None)["tasks"] if t["id"] == "w")
    assert row["current_step"] is None


def test_codex_failed_file_change_and_tool_call_are_failed(tmp_path, monkeypatch):
    root, store = _mission(tmp_path, monkeypatch)
    token, work_dir, log = _running_worker(root, store, harness="codex")
    lines = [
        {"type": "item.started", "item": {
            "id": "f1", "type": "file_change", "changes": [{"path": str(work_dir / "src/a.py")}]}},
        {"type": "item.completed", "item": {
            "id": "f1", "type": "file_change", "status": "failed",
            "changes": [{"path": str(work_dir / "src/a.py")}]}},
        {"type": "item.started", "item": {
            "id": "t1", "type": "tool_call", "name": "read",
            "arguments": {"path": str(work_dir / "src/b.py")}}},
        {"type": "item.completed", "item": {
            "id": "t1", "type": "tool_call", "name": "read", "status": "failed",
            "arguments": {"path": str(work_dir / "src/b.py")}}},
    ]
    log.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
    view = _detail(root)
    assert [step["status"] for step in view["steps"]] == ["failed", "failed"]
    assert [step["label"] for step in view["steps"]] == ["Editing src/a.py", "Reading src/b.py"]
    assert all(not (row["path"] == "src/a.py" and row["action"] == "edit") for row in view["files"])


def test_untrusted_step_ids_are_hashed_and_short(tmp_path, monkeypatch):
    monkeypatch.setenv("REPORT_API_KEY", "private-id-secret")
    root, store = _mission(tmp_path, monkeypatch)
    token, work_dir, log = _running_worker(root, store)
    pi_id = "pi-private-id-secret-" + "x" * 500
    codex_id = "codex-private-id-secret-" + "y" * 500
    claude_id = "claude-private-id-secret-" + "z" * 500
    lines = [
        {"type": "tool_execution_start", "toolCallId": pi_id, "toolName": "bash",
         "args": {"command": "echo pi"}},
        {"type": "tool_execution_end", "toolCallId": pi_id, "toolName": "bash",
         "result": {"content": [{"type": "text", "text": "pi"}]}},
        {"type": "item.started", "item": {
            "id": codex_id, "type": "command_execution", "command": "echo codex"}},
        {"type": "item.completed", "item": {
            "id": codex_id, "type": "command_execution", "command": "echo codex",
            "aggregated_output": "codex", "exit_code": 0, "status": "completed"}},
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": claude_id, "name": "Bash",
             "input": {"command": "echo claude"}}]}},
        {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": claude_id, "content": "claude"}]}},
    ]
    log.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
    view = _detail(root)
    dumped = json.dumps(view)
    assert "private-id-secret" not in dumped
    ids = [step["id"] for step in view["steps"]]
    assert len(ids) == 3
    assert all(len(step_id) <= 32 for step_id in ids)
    assert len(set(ids)) == 3
    assert [step["id"] for step in _detail(root)["steps"]] == ids


def test_message_verbs_and_final_report_label(tmp_path, monkeypatch):
    root, store = _mission(tmp_path, monkeypatch)
    token, work_dir, log = _running_worker(root, store)
    report = {"role": "w", "status": "PASS", "summary": "Everything green", "claims": []}
    lines = [
        {"type": "tool_execution_start", "toolCallId": "s1", "toolName": "grep",
         "args": {"pattern": "needle", "path": "src"}},
        {"type": "tool_execution_start", "toolCallId": "c1", "toolName": "bash",
         "args": {"command": "npm run test"}},
        {"type": "tool_execution_start", "toolCallId": "r1", "toolName": "read",
         "args": {"path": str(work_dir / "a.py")}},
        {"type": "tool_execution_start", "toolCallId": "e1", "toolName": "edit",
         "args": {"path": str(work_dir / "b.py")}},
        {"type": "message_end", "message": {"role": "assistant", "content": [
            {"type": "text", "text": json.dumps(report)}]}},
    ]
    log.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
    view = _detail(root)
    assert [step["label"] for step in view["steps"]] == [
        "Searching src",
        "Running npm run test",
        "Reading a.py",
        "Editing b.py",
        "Final report: PASS",
    ]
    assert view["steps"][-1]["kind"] == "message"
    assert view["steps"][-1]["detail"] == "Everything green"


def test_final_report_with_trailing_text(tmp_path, monkeypatch):
    root, store = _mission(tmp_path, monkeypatch)
    token, work_dir, log = _running_worker(root, store)
    report = {"role": "w", "status": "PASS", "summary": "Everything green", "claims": []}
    report_text = json.dumps(report)
    lines = [
        {"type": "message_end", "message": {"role": "assistant", "content": [
            {"type": "text", "text": report_text + "\n\nSkipped: real-browser verification."}]}},
    ]
    log.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
    view = _detail(root)
    assert view["steps"][-1]["label"] == "Final report: PASS"
    assert view["steps"][-1]["detail"] == "Everything green"

    fenced = [
        {"type": "message_end", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "```json\n" + report_text + "\n```\nDone."}]}},
    ]
    log.write_text("\n".join(json.dumps(line) for line in fenced) + "\n")
    view = _detail(root)
    assert view["steps"][-1]["label"] == "Final report: PASS"
    assert view["steps"][-1]["detail"] == "Everything green"

    middle = [
        {"type": "message_end", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "The report JSON is " + report_text}]}},
    ]
    log.write_text("\n".join(json.dumps(line) for line in middle) + "\n")
    view = _detail(root)
    assert view["steps"][-1]["label"] != "Final report: PASS"


def test_watch_first_began_s_is_unchanged_by_respawn(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    times = iter([
        "2026-01-01T00:00:00Z", "2026-01-01T00:00:10Z", "2026-01-01T00:00:20Z",
        "2026-01-01T00:00:30Z", "2026-01-01T00:00:35Z",
    ])
    root = tmp_path / ".agent-swarm"
    store = LedgerStore.init(root, clock=lambda: next(times))
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("m1", EventType.WORKER_SPAWNING, {
        "spawn_token": "a" * 32, "harness": "pi", "streams_output": True,
    }, "w")
    store.append("m1", EventType.WORKER_FAIL, {"reason": "broke"}, "w")
    store.append("m1", EventType.WORKER_SPAWNING, {
        "spawn_token": "b" * 32, "harness": "pi", "streams_output": True,
    }, "w")
    store.append("m1", EventType.WORKER_RUNNING, {
        "pid": os.getpid(), "pgid": os.getpgid(0), "spawn_token": "b" * 32,
    }, "w")
    monkeypatch.setattr(web, "utc_now", lambda: "2026-01-01T00:00:50Z")
    view = web.snapshot(root, "m1", None)
    task = next(row for row in view["tasks"] if row["id"] == "w")
    assert task["first_began_s"] == 10
    assert task["work_began_s"] == 30
