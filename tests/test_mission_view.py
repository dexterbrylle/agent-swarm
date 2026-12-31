"""The mission view behind the web dashboard: redaction, summaries, roles and limits."""

from __future__ import annotations

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, mission_view
from asw.schema import EventType, LedgerEvent, MissionState
from asw.store import LedgerStore

START = "2026-12-19T07:00:00Z"
NOW = "2026-12-19T07:00:05Z"


def build(state, events, tmp_path, now=NOW):
    return mission_view.build_view(
        state, now, set(), spellings=cli.held_out_redactions(state, events), events=events,
        result_path=tmp_path / "result.json", needs_collect_fn=cli._needs_collect,
        age_seconds_fn=cli._age_seconds,
    )


def ledger(tmp_path, *entries, name="squad", clock=lambda: START):
    store = LedgerStore.init(tmp_path / name, clock=clock)
    for entry in entries:
        store.append("m", *entry)
    events = store.events("m")
    return cli.mission_state(events), events


def test_untrusted_fields_are_redacted_and_printable(tmp_path, monkeypatch):
    secret = "synthetic-first-part\nsynthetic-second-part"
    short_secret = "sec-9x8y"
    bundle = "/ho/b"
    monkeypatch.setenv("WATCH_API_KEY", secret)
    monkeypatch.setenv("WATCH_SHORT_TOKEN", short_secret)
    state, events = ledger(
        tmp_path,
        (EventType.MISSION_INIT, {"objective": "baseline"}),
        (EventType.MISSION_PLAN, {"defaults": {"held_out_bundle": bundle}}),
    )
    hostile = f"\x1b[2J\x1b]0;title\x07\r\n{secret}"
    state.mission_id = f"m-{bundle}-{hostile}"
    state.playbook = bundle
    state.objective = f"obj {bundle} {hostile}"
    role = f"coder-{bundle}-{hostile}"
    state.workers[role] = {"state": "RUNNING", "details": {"model": short_secret},
                           "spawned_at": START, "tokens_used": 12345}
    events = [*events, LedgerEvent(seq=events[-1].seq + 1, mission_id="m", event_type=EventType.DECISION,
                                   timestamp=START, payload={"what": f"event {bundle} {hostile}"}, role=role)]

    view = build(state, events, tmp_path)

    row, event = view.workers[0], view.events[-1]
    assert row.key == role  # used to find the log; web.snapshot pops it
    for value in (view.mission_id, view.playbook, view.objective, view.next_action, row.name, row.model,
                  event.role_name, event.summary, repr(view)):
        assert all(part not in value for part in (*secret.splitlines(), short_secret, bundle)), value
        assert value.isprintable(), value
    assert "obj" in view.objective and row.name.startswith("coder-")


def test_checklist_resolved_event_prefers_item_id_then_id(tmp_path):
    state, events = ledger(
        tmp_path,
        (EventType.MISSION_INIT, {"objective": "Checklist test"}),
        (EventType.CHECKLIST_RESOLVED, {"item_id": "chk-item-42"}, "lead"),
        (EventType.CHECKLIST_RESOLVED, {"item_id": "chk-preferred", "id": "chk-ignored"}, "lead"),
        (EventType.CHECKLIST_RESOLVED, {"id": "chk-legacy-7"}, "lead"),
        (EventType.CHECKLIST_RESOLVED, {}, "lead"),
    )
    summaries = [ev.summary for ev in build(state, events, tmp_path).events if ev.kind == "CHECK"]
    assert summaries == ["chk-item-42", "chk-preferred", "chk-legacy-7", "checklist resolved"]


def test_mission_elapsed_runs_while_active_and_freezes_when_finished(tmp_path):
    state, events = ledger(tmp_path, (EventType.MISSION_INIT, {"objective": "elapsed"}))
    assert build(state, events, tmp_path).elapsed == "00:05"
    times = iter([START, "2026-12-19T08:01:05Z"])
    state, events = ledger(tmp_path, (EventType.MISSION_INIT, {"objective": "done"}), (EventType.MISSION_FINISH,),
                           name="done", clock=lambda: next(times))
    view = build(state, events, tmp_path, now="2026-12-19T09:30:00Z")
    assert view.elapsed == "01:01:05"
    assert view.next_action == "Mission finished"


def test_view_keeps_only_newest_200_events(tmp_path):
    state, events = ledger(
        tmp_path, (EventType.MISSION_INIT, {"objective": "many events"}),
        *((EventType.DECISION, {"what": f"EVT-{index:03d}"}) for index in range(1, 250)),
    )
    view = build(state, events, tmp_path)
    assert view.event_count == 250
    assert len(view.events) == 200
    assert view.events[0].summary == "EVT-050" and view.events[-1].summary == "EVT-249"


def test_secret_role_is_only_in_the_hidden_key(tmp_path, monkeypatch):
    secret = "topsecretkey"
    role = f"worker-{secret}"
    monkeypatch.setattr(mission_view, "sensitive_env_values", lambda: (secret,))
    state = MissionState("m1", "Watch roles", "done", "", workers={
        role: {"state": "running", "details": {"model": "MODEL_X"}},
    })
    view = build(state, [], tmp_path)
    assert view.workers[0].key == role
    assert secret not in repr(view)


@pytest.mark.parametrize("name,kind", [
    ("Lead", "lead"), ("orchestrator", "lead"), ("scout", "scout"), ("cartographer", "scout"),
    ("recon-2", "scout"), ("challenger", "challenger"), ("red-redteam", "challenger"),
    ("code-reviewer", "reviewer"), ("auditor", "reviewer"), ("verifier", "reviewer"),
    ("judge", "judge"), ("arbiter", "judge"), ("panelist", "judge"), ("coder", "worker"), ("", "worker"),
])
def test_classify_role(name, kind):
    assert mission_view.classify_role(name) == kind
