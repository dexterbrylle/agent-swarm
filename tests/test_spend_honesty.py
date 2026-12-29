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


def _running_worker(tmp_path, store, role, log_text, *, harness="claude", token="b" * 32, mission="m"):
    log_path = tmp_path / f"{role}.log"
    log_path.write_text(log_text)
    store.append(mission, EventType.WORKER_SPAWNING, {"harness": harness, "spawn_token": token}, role)
    store.append(mission, EventType.WORKER_RUNNING, {
        "spawn_token": token, "log_path": str(log_path), "pid": 99999999, "pgid": 99999999,
    }, role)


def test_reap_records_and_folds_usage_for_role_abort_and_winner(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(spawn, "end_processes", lambda events, role=None: None)
    monkeypatch.setattr(spawn, "discard_captures", lambda events, role=None: True)
    monkeypatch.setattr(cli, "end_processes", lambda events, role=None: None)
    monkeypatch.setattr(cli, "discard_mission_terminals", lambda mission_id, events: None)
    monkeypatch.setattr(cli, "owns_group", lambda *args, **kwargs: False)

    partial = _jsonl({"type": "assistant", "message": {
        "id": "m1", "role": "assistant", "usage": {"input_tokens": 120, "output_tokens": 30},
    }})
    priced = _jsonl({"type": "result", "result": "done", "total_cost_usd": 0.4,
                     "usage": {"input_tokens": 60, "output_tokens": 40}})

    # reap --role records partial usage, feeds budgets, and marks missing cost unreported.
    store = _store(tmp_path)
    store.append("m", EventType.MISSION_INIT, {
        "objective": "o", "done_predicate": "d", "budget": {"max_tokens": 100},
    })
    _running_worker(tmp_path, store, "r1", partial, token="1" * 32)
    assert cli.main(["reap", "--squad-dir", str(store.squad_dir), "--mission-id", "m",
                     "--role", "r1", "--reason", "stopped"]) == 0
    reap_ev = [e for e in store.events("m") if e.event_type is EventType.WORKER_REAP][-1]
    assert reap_ev.payload["tokens_used"] == 150 and reap_ev.payload["cost_usd"] is None
    assert effective_spend(store.events("m")) == (0.0, 150)
    state = spawn.mission_state(store.events("m"))
    assert state.workers["r1"]["tokens_used"] == 150 and state.unreported_cost == ["r1"]
    with pytest.raises(spawn.BudgetExceededError):
        spawn.check_budgets_before_spawn(state, "next")

    # reap --winner records loser usage via the terminate_losers path.
    sub_w = tmp_path / "winner"
    store_w = _store(sub_w)
    _running_worker(sub_w, store_w, "win", priced, token="2" * 32)
    _running_worker(sub_w, store_w, "lose", priced, token="3" * 32)
    assert cli.main(["reap", "--squad-dir", str(store_w.squad_dir), "--mission-id", "m",
                     "--winner", "win"]) == 0
    lose_reap = [e for e in store_w.events("m") if e.event_type is EventType.WORKER_REAP and e.role == "lose"][-1]
    assert lose_reap.payload["tokens_used"] == 100 and lose_reap.payload["cost_usd"] == 0.4
    assert effective_spend(store_w.events("m")) == (0.4, 100)

    # reap --abort records usage for active workers.
    sub_a = tmp_path / "abort"
    store_a = _store(sub_a)
    _running_worker(sub_a, store_a, "ab", priced, token="4" * 32)
    monkeypatch.setattr(cli, "_prune_worktrees",
                        lambda *a, **kw: type("R", (), {"removed": [], "skipped": [], "errors": []})())
    assert cli.main(["reap", "--squad-dir", str(store_a.squad_dir), "--mission-id", "m", "--abort"]) == 0
    ab_reap = [e for e in store_a.events("m") if e.event_type is EventType.WORKER_REAP and e.role == "ab"][-1]
    assert ab_reap.payload["tokens_used"] == 100 and ab_reap.payload["cost_usd"] == 0.4
    assert effective_spend(store_a.events("m")) == (0.4, 100)


def test_reap_fold_dedups_per_launch_and_ignores_old_or_unlaunched_reaps(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    store = _store(tmp_path)
    _spawning(store, "both", "claude")
    _complete(store, "both", 100, 0.5)
    store.append("m", EventType.WORKER_REAP, {"reason": "cleanup", "tokens_used": 100, "cost_usd": 0.5}, "both")

    _spawning(store, "old_reap", "claude")
    store.append("m", EventType.WORKER_REAP, {"reason": "crashed before exec"}, "old_reap")
    store.append("m", EventType.WORKER_REAP, {"reason": "never launched"}, "ghost")

    _spawning(store, "codex_reap", "codex")
    store.append("m", EventType.WORKER_REAP, {"reason": "stopped", "tokens_used": 40, "cost_usd": 0.0}, "codex_reap")

    cost, tokens, incomplete = effective_spend_detail(store.events("m"))
    assert (cost, tokens, incomplete) == (0.5, 140, True)
    state = spawn.mission_state(store.events("m"))
    assert state.workers["both"]["tokens_used"] == 100 and state.workers["both"]["cost_usd"] == 0.5
    assert state.unreported_cost == ["codex_reap"]
    assert "old_reap" not in state.unreported_cost and "ghost" not in state.unreported_cost
    from asw.store import malformed_spend_count
    assert malformed_spend_count(store.events("m")) == 0


def test_repeated_assistant_message_id_without_usage_keeps_earlier_usage():
    raw = _jsonl(
        {"type": "assistant", "message": {
            "id": "msg_1", "role": "assistant", "usage": {"input_tokens": 100, "output_tokens": 50},
        }},
        {"type": "assistant", "message": {"id": "msg_1", "role": "assistant", "content": []}},
        {"type": "assistant", "message": {"id": "msg_1", "role": "assistant", "usage": {}}},
        {"type": "assistant", "message": {"id": "msg_1", "role": "assistant", "usage": None}},
    )
    assert spawn.extract_host_result_and_usage("claude", raw) == (None, 150, None)


def test_web_reported_zero_from_pricing_cli_is_complete(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    store = _store(tmp_path)
    _spawning(store, "paid_zero", "claude")
    _complete(store, "paid_zero", 500, 0.0)
    view = web.snapshot(store.squad_dir, "m", None)
    assert view["kpis"]["spend"]["cost_complete"] is True
    assert view["kpis"]["spend"]["usd_used"] == 0.0
    assert view["kpis"]["spend"]["tokens_used"] == 500


def test_lead_usage_truncated_log_shows_partial_and_marks_incomplete(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(web, "_lead_running", lambda record: False)
    earlier = json.dumps({"type": "assistant", "message": {
        "id": "m0", "usage": {"input_tokens": 900, "output_tokens": 100},
    }}) + "\n"
    tail = _lead_claude_log(tokens_in=200, tokens_out=100, cost=1.5)
    monkeypatch.setattr(web, "_LEAD_USAGE_BYTES", len(tail.encode("utf-8")) + 10)
    root, mission = _lead_mission(tmp_path, earlier + tail)
    view = web.snapshot(root, mission, "lead")
    lead_task = next(task for task in view["tasks"] if task["kind"] == "lead")
    assert lead_task["tokens_used"] == 300 and lead_task["cost_usd"] == 1.5
    spend = view["kpis"]["spend"]
    assert spend["tokens_used"] == 300 and spend["usd_used"] == 1.5 and spend["cost_complete"] is False
