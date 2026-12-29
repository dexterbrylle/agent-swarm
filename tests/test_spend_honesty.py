"""Recorded spend is honest: partial streams count, unreported cost is null, lead spend is read."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import audit, cli, policy, spawn, web
from asw.schema import EventType
from asw.store import LedgerStore, effective_spend, effective_spend_detail


@pytest.fixture(autouse=True)
def _clear_lead_cache():
    web._LEAD_USAGE_CACHE.clear()
    yield
    web._LEAD_USAGE_CACHE.clear()


def _jsonl(*events):
    return "".join(json.dumps(event) + "\n" for event in events)


def _store(tmp_path, mission="m"):
    store = LedgerStore.init(tmp_path / ".agent-swarm")
    store.append(mission, EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    return store


def _spawning(store, role, harness, mission="m"):
    store.append(mission, EventType.WORKER_SPAWNING, {"harness": harness, "spawn_token": "a" * 32}, role)


def _complete(store, role, tokens, cost, mission="m"):
    store.append(mission, EventType.WORKER_COMPLETE, {"result": {
        "role": role, "status": "PASS", "summary": "ok", "claims": [], "artifacts": [],
        "tokens_used": tokens, "cost_usd": cost,
    }}, role)


def test_partial_spend_claude_stream_counts_each_message_id_once():
    assistant = lambda mid, tokens, out: {
        "type": "assistant", "message": {"id": mid, "role": "assistant", "usage": {
            "input_tokens": tokens, "output_tokens": out,
        }},
    }
    raw = _jsonl(
        {"type": "system", "subtype": "init"},
        assistant("msg_1", 100, 50),
        assistant("msg_1", 120, 60),  # same id: latest usage replaces, never adds
        assistant("msg_2", 10, 5),
    )
    result, tokens, cost = spawn.extract_host_result_and_usage("claude", raw)
    assert result is None and tokens == 195 and cost is None

    final = _jsonl(
        assistant("msg_1", 100, 50),
        {"type": "result", "result": "no worker json", "total_cost_usd": 0.5,
         "usage": {"input_tokens": 7, "output_tokens": 3}},
    )
    assert spawn.extract_host_result_and_usage("claude", final) == (None, 10, 0.5)


def test_partial_spend_agy_stream_counts_step_usage_latest_per_step():
    raw = _jsonl(
        {"event": "init"},
        {"event": "step_update", "step_update": {
            "step_index": 1, "state": "DONE", "usage": {"input_tokens": 10, "output_tokens": 5,
                                                        "cache_read_tokens": 2}}},
        {"event": "step_update", "step_update": {
            "step_index": 2, "state": "ACTIVE", "usage": {"input_tokens": 3, "output_tokens": 4}}},
        {"event": "step_update", "step_update": {
            "step_index": 2, "state": "DONE", "usage": {"input_tokens": 3, "output_tokens": 9}}},
    )
    assert spawn.extract_host_result_and_usage("agy", raw) == (None, 29, None)


def test_unreported_cost_is_null_in_status_audit_and_dashboard(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    store = _store(tmp_path)
    _spawning(store, "codexer", "codex")
    _complete(store, "codexer", 500, None)
    _spawning(store, "paid", "claude")
    _complete(store, "paid", 0, 0.0)  # a reported zero is not null

    state = spawn.mission_state(store.events("m"))
    assert state.workers["codexer"]["cost_usd"] is None
    assert state.workers["codexer"]["cost_incomplete"] is True
    assert state.workers["paid"]["cost_usd"] == 0.0
    assert state.unreported_cost == ["codexer"]

    report = audit.audit_ledger(store.db_path, as_of="2027-01-01T00:00:00Z")
    spend = report["missions"][0]["spend"]
    assert spend["effective_usd"] == 0.0 and spend["raw_usd"] == 0.0
    assert spend["cost_incomplete"] is True

    root = tmp_path / ".agent-swarm"
    rows = {row["id"]: row for row in web.snapshot(root, "m", None)["tasks"]}
    assert rows["codexer"]["cost_usd"] is None and rows["codexer"]["tokens_used"] == 500
    assert rows["paid"]["cost_usd"] == 0.0
    assert web.worker_detail(root, "m", "codexer")["cost_usd"] is None
    assert web.worker_detail(root, "m", "paid")["cost_usd"] == 0.0
    assert web.snapshot(root, "m", None)["kpis"]["spend"]["cost_complete"] is False

    assert cli.main(["status", "--squad-dir", str(root), "--mission-id", "m"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["workers"]["codexer"]["cost_usd"] is None
    assert status["unreported_cost"] == ["codexer"]


def test_legacy_codex_agy_zero_with_tokens_is_not_reported_and_never_rewritten(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    store = _store(tmp_path)
    _spawning(store, "oldcodex", "codex")
    _complete(store, "oldcodex", 100, 0.0)
    _spawning(store, "oldagy", "agy")
    store.append("m", EventType.WORKER_FAIL, {"reason": "timeout", "tokens_used": 50, "cost_usd": 0.0}, "oldagy")
    _spawning(store, "claude", "claude")
    _complete(store, "claude", 10, 0.5)

    before = [event.payload for event in store.events("m")]
    state = spawn.mission_state(store.events("m"))
    assert state.workers["oldcodex"]["cost_usd"] is None and state.workers["oldcodex"]["tokens_used"] == 100
    assert state.workers["oldagy"]["cost_usd"] is None and state.workers["oldagy"]["tokens_used"] == 50
    assert state.workers["claude"]["cost_usd"] == 0.5
    assert state.unreported_cost == ["oldagy", "oldcodex"]

    cost, tokens, incomplete = effective_spend_detail(store.events("m"))
    assert (cost, tokens, incomplete) == (0.5, 160, True)
    assert effective_spend(store.events("m")) == (0.5, 160)  # budgets sum None as zero
    assert [event.payload for event in store.events("m")] == before  # old events are untouched

    spend = audit.audit_ledger(store.db_path, as_of="2027-01-01T00:00:00Z")["missions"][0]["spend"]
    assert spend["effective_usd"] == 0.5 and spend["cost_incomplete"] is True
    rows = {row["id"]: row for row in web.snapshot(tmp_path / ".agent-swarm", "m", None)["tasks"]}
    assert rows["oldcodex"]["cost_usd"] is None and rows["oldagy"]["cost_usd"] is None


def test_mixed_launches_of_one_role_keep_reported_sum_and_mark_incomplete(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    store = _store(tmp_path)
    _spawning(store, "w", "claude")
    _complete(store, "w", 10, 0.4)
    _spawning(store, "w", "codex")
    _complete(store, "w", 20, None)
    state = spawn.mission_state(store.events("m"))
    worker = state.workers["w"]
    assert worker["cost_usd"] == pytest.approx(0.4) and worker["tokens_used"] == 30
    assert worker["cost_incomplete"] is True and state.unreported_cost == ["w"]
    spend = audit.audit_ledger(store.db_path, as_of="2027-01-01T00:00:00Z")["missions"][0]["spend"]
    assert spend["effective_usd"] == 0.4 and spend["cost_incomplete"] is True


def test_budget_limits_and_status_name_unreported_workers(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    store = _store(tmp_path)
    _spawning(store, "codexer", "codex")
    _complete(store, "codexer", 50, None)
    state = spawn.mission_state(store.events("m"))
    spawn.check_budgets_before_spawn(state, "next")  # None is zero for the sum, not a TypeError
    limits = cli._launch_limits(store, "m", None, "normal", events=store.events("m"))
    assert limits["unreported_cost"] == ["codexer"]
    block = policy.limits_block(limits)
    assert "Cost not reported by: codexer" in block and "max_usd" in block

    assert cli.main(["status", "--squad-dir", str(store.squad_dir), "--mission-id", "m"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["unreported_cost"] == ["codexer"]
    assert status["workers"]["codexer"]["cost_usd"] is None


def _lead_mission(tmp_path, log_text, harness="claude", token="a" * 32, mission="mlead"):
    root = tmp_path / ".agent-swarm"
    store = LedgerStore.init(root)
    store.append(mission, EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    logs = root / mission / "logs"
    logs.mkdir(parents=True)
    (logs / f"lead-{token}.log").write_text(log_text)
    record = {"pid": 99999999, "pgid": 99999999, "token": token, "harness": harness,
              "model": "lead-model", "started_at": "2027-01-01T00:00:00Z",
              "ended_at": "2027-01-01T00:10:00Z"}
    (root / mission / "lead.json").write_text(json.dumps(record))
    return root, mission


def _lead_claude_log(tokens_in=200, tokens_out=100, cost=1.5, include_cost=True):
    envelope = {"type": "result", "result": "done", "usage": {
        "input_tokens": tokens_in, "output_tokens": tokens_out,
    }}
    if include_cost:
        envelope["total_cost_usd"] = cost
    return _jsonl({"type": "assistant", "message": {"id": "m1", "usage": {
        "input_tokens": 1, "output_tokens": 1}}}, envelope)


def test_lead_spend_stopped_read_from_log_cached_bounded_and_totalled(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(web, "_lead_running", lambda record: False)
    root, mission = _lead_mission(tmp_path, _lead_claude_log())
    calls = []
    real = spawn.extract_host_result_and_usage

    def counted(harness, raw, **kwargs):
        calls.append(harness)
        return real(harness, raw, **kwargs)

    monkeypatch.setattr(web.spawn, "extract_host_result_and_usage", counted)
    view = web.snapshot(root, mission, "lead")
    lead_task = next(task for task in view["tasks"] if task["kind"] == "lead")
    assert lead_task["tokens_used"] == 300 and lead_task["cost_usd"] == 1.5
    spend = view["kpis"]["spend"]
    assert spend["tokens_used"] == 300 and spend["usd_used"] == 1.5 and spend["cost_complete"] is True
    detail = web.worker_detail(root, mission, "lead")
    assert detail["tokens_used"] == 300 and detail["cost_usd"] == 1.5
    assert len(calls) == 1  # one read, cached by launch token

    # Cache stays small across many launches.
    monkeypatch.setattr(web, "_LEAD_USAGE_CACHE_MAX", 2)
    for index in range(3):
        token = f"{index:032x}"
        sub = tmp_path / f"c{index}"
        r, m = _lead_mission(sub, _lead_claude_log(tokens_in=10, tokens_out=5, cost=0.1), token=token,
                             mission=f"m{index}")
        web.snapshot(r, m, "lead")
    assert len(web._LEAD_USAGE_CACHE) <= 2


def test_lead_running_or_missing_cost_marks_total_incomplete(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    root, mission = _lead_mission(tmp_path, _lead_claude_log(tokens_in=20, tokens_out=5, include_cost=False))
    monkeypatch.setattr(web, "_lead_running", lambda record: True)
    view = web.snapshot(root, mission, "lead")
    task = next(row for row in view["tasks"] if row["kind"] == "lead")
    assert task["tokens_used"] is None and task["cost_usd"] is None
    assert view["kpis"]["spend"]["cost_complete"] is False

    web._LEAD_USAGE_CACHE.clear()
    monkeypatch.setattr(web, "_lead_running", lambda record: False)
    view = web.snapshot(root, mission, "lead")
    task = next(row for row in view["tasks"] if row["kind"] == "lead")
    assert task["tokens_used"] == 25 and task["cost_usd"] is None
    spend = view["kpis"]["spend"]
    assert spend["tokens_used"] == 25 and spend["usd_used"] == 0.0 and spend["cost_complete"] is False
