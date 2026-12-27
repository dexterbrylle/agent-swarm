"""Tests for `asw supersede`, ClaimLedger supersede semantics, G2/G4, audit, and result.json."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli
from asw.audit import audit_ledger
from asw.evidence import claim_coverage, claim_key, replayed_claims, superseded_claims
from asw.schema import EventType
from asw.store import LedgerStore, fold_events, inconclusive_claims
from asw.verify import evaluate_all_gates


def _run_cli(monkeypatch, capsys, *argv: str) -> tuple[int, dict]:
    monkeypatch.setattr("sys.argv", ["asw", *argv])
    rc = cli.main(list(argv))
    out = capsys.readouterr().out.strip()
    return rc, json.loads(out) if out else {}


def _init_mission(tmp_path: Path, monkeypatch, *, mission: str = "m1", checklist: list[dict] | None = None):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    squad = tmp_path / ".agent-swarm"
    store = LedgerStore.init(squad)
    store.append(mission, EventType.MISSION_INIT, {
        "objective": "Ship supersede", "done_predicate": "Gates pass", "playbook": "implement",
    })
    plan: dict = {"defaults": {}}
    if checklist is not None:
        plan["checklist"] = checklist
    store.append(mission, EventType.MISSION_PLAN, plan)
    cli._write_current(squad, mission)
    return squad, store


def _complete(store: LedgerStore, mission: str, role: str, claims: list[dict]):
    store.append(mission, EventType.WORKER_SPAWNING, {"spawn_token": f"tok-{role}"}, role)
    store.append(mission, EventType.WORKER_COMPLETE, {"result": {
        "role": role, "status": "PASS", "summary": "done",
        "claims": claims, "artifacts": [], "blocked_reason": None,
        "cost_usd": 0.1, "tokens_used": 10,
    }}, role)


def _decide(store: LedgerStore, mission: str, role: str, result: str, evidence: str = "", why: str = "because"):
    store.append(mission, EventType.DECISION, {
        "what": result, "why": why, "evidence": evidence, "result": result,
    }, role)


def test_supersede_preconditions_and_rejections(tmp_path, monkeypatch, capsys):
    squad, store = _init_mission(tmp_path, monkeypatch)
    _complete(store, "m1", "worker", [
        {"claim_id": "c1", "summary": "unverified", "verdict": "VERIFIED", "evidence": None},
    ])

    # Self-supersede rejected
    rc, body = _run_cli(monkeypatch, capsys, "supersede", "--squad-dir", str(squad), "--mission-id", "m1",
                        "worker", "--by", "worker", "--why", "self")
    assert rc != 0

    # Revision does not exist / never completed
    rc, body = _run_cli(monkeypatch, capsys, "supersede", "--squad-dir", str(squad), "--mission-id", "m1",
                        "worker", "--by", "worker-r2", "--why", "nope")
    assert rc != 0 and "not completed" in body["message"].lower()

    # Empty --why rejected
    rc, _ = _run_cli(monkeypatch, capsys, "supersede", "--squad-dir", str(squad), "--mission-id", "m1",
                     "worker", "--by", "worker-r2", "--why", "   ")
    assert rc != 0

    # Approve worker-r2 (must carry a replayed claim), then supersede succeeds
    _decide(store, "m1", "worker", "changes_requested", evidence="worker-r2", why="fix c1")
    _complete(store, "m1", "worker-r2", [
        {"claim_id": "rc1", "summary": "verified fix", "verdict": "VERIFIED", "evidence": None},
    ])
    rc, body = _run_cli(monkeypatch, capsys, "supersede", "--squad-dir", str(squad), "--mission-id", "m1",
                        "worker", "--by", "worker-r2", "--why", "replaced")
    assert rc != 0 and "approved" in body["message"].lower()

    # Wrong revision name (no changes_requested pointing to worker-other)
    _complete(store, "m1", "worker-other", [
        {"claim_id": "oc1", "summary": "other", "verdict": "INCONCLUSIVE", "evidence": None},
    ])
    _decide(store, "m1", "worker-other", "approved")
    rc, body = _run_cli(monkeypatch, capsys, "supersede", "--squad-dir", str(squad), "--mission-id", "m1",
                        "worker", "--by", "worker-other", "--why", "wrong")
    assert rc != 0 and "changes_requested" in body["message"]

    # Approve worker-r2 with replayed evidence, then supersede succeeds
    store.append("m1", EventType.CLAIM_VERIFIED, {
        "claim_id": "rc1", "verdict": "VERIFIED",
        "evidence": {"command": "true", "mode": "REPLAY_VERIFIED", "exit_code": 0},
    }, "worker-r2")
    _decide(store, "m1", "worker-r2", "approved")
    rc, body = _run_cli(monkeypatch, capsys, "supersede", "--squad-dir", str(squad), "--mission-id", "m1",
                        "worker", "--by", "worker-r2", "--why", "r2 fixed c1")
    assert rc == 0 and body["ok"] is True
    assert body["superseded_claims"] == [claim_key("worker", "c1")]

    # If worker-r2 completes again after approved, further supersede is refused
    _complete(store, "m1", "worker-r2", [
        {"claim_id": "rc1", "summary": "again", "verdict": "INCONCLUSIVE", "evidence": None},
    ])
    rc, body = _run_cli(monkeypatch, capsys, "supersede", "--squad-dir", str(squad), "--mission-id", "m1",
                        "worker", "--by", "worker-r2", "--why", "again")
    assert rc != 0 and "approved" in body["message"].lower()


def test_supersede_multi_round_chain_and_finished_rejection(tmp_path, monkeypatch, capsys):
    squad, store = _init_mission(tmp_path, monkeypatch)
    _complete(store, "m1", "worker", [
        {"claim_id": "c1", "summary": "v1", "verdict": "VERIFIED", "evidence": None},
    ])
    _decide(store, "m1", "worker", "changes_requested", evidence="worker-r2", why="fb1")
    _complete(store, "m1", "worker-r2", [
        {"claim_id": "c2", "summary": "v2", "verdict": "INCONCLUSIVE", "evidence": None},
    ])
    _decide(store, "m1", "worker-r2", "changes_requested", evidence="worker-r3", why="fb2")
    _complete(store, "m1", "worker-r3", [
        {"claim_id": "c3", "summary": "v3", "verdict": "VERIFIED", "evidence": None},
    ])
    store.append("m1", EventType.CLAIM_VERIFIED, {
        "claim_id": "c3", "verdict": "VERIFIED",
        "evidence": {"command": "true", "mode": "REPLAY_VERIFIED", "exit_code": 0},
    }, "worker-r3")
    _decide(store, "m1", "worker-r3", "approved")

    rc, body = _run_cli(monkeypatch, capsys, "supersede", "--squad-dir", str(squad), "--mission-id", "m1",
                        "worker-r2", "--by", "worker-r3", "--why", "r3 replaced r2")
    assert rc == 0 and body["superseded_claims"] == [claim_key("worker-r2", "c2")]

    rc, body = _run_cli(monkeypatch, capsys, "supersede", "--squad-dir", str(squad), "--mission-id", "m1",
                        "worker", "--by", "worker-r3", "--why", "r3 replaced worker")
    assert rc == 0 and body["superseded_claims"] == [claim_key("worker", "c1")]

    # Finish succeeds now that G2 and G4 ignore both retired claims
    rc, fin = _run_cli(monkeypatch, capsys, "finish", "--squad-dir", str(squad), "--mission-id", "m1")
    assert rc == 0 and fin["ok"] is True

    # Supersede after finish is rejected
    rc, body = _run_cli(monkeypatch, capsys, "supersede", "--squad-dir", str(squad), "--mission-id", "m1",
                        "worker", "--by", "worker-r3", "--why", "too late")
    assert rc != 0 and "finished" in body["message"].lower()


def test_supersede_gates_checklist_recompletion_audit_and_result_json(tmp_path, monkeypatch, capsys):
    squad, store = _init_mission(tmp_path, monkeypatch, checklist=[
        {"id": "worker", "item": "Original item", "claim_id": "c_ver", "required": True},
    ])
    _complete(store, "m1", "worker", [
        {"claim_id": "c_ver", "summary": "self verified", "verdict": "VERIFIED", "evidence": None},
        {"claim_id": "c_inc", "summary": "inconclusive", "verdict": "INCONCLUSIVE", "evidence": None},
    ])
    events = store.events("m1")
    state = fold_events(events)
    gates = evaluate_all_gates(state, replayed=replayed_claims(events))
    assert gates["G2"]["passed"] is False and claim_key("worker", "c_inc") in gates["G2"]["inconclusive_claims"]
    assert gates["G4"]["passed"] is False and claim_key("worker", "c_ver") in gates["G4"]["unverified_claims"]

    _decide(store, "m1", "worker", "changes_requested", evidence="worker-r2", why="fix both")
    _complete(store, "m1", "worker-r2", [
        {"claim_id": "rc1", "summary": "r2 ok", "verdict": "VERIFIED", "evidence": None},
    ])
    store.append("m1", EventType.CLAIM_VERIFIED, {
        "claim_id": "rc1", "verdict": "VERIFIED",
        "evidence": {"command": "true", "mode": "REPLAY_VERIFIED", "exit_code": 0},
    }, "worker-r2")
    _decide(store, "m1", "worker-r2", "approved")

    rc, _ = _run_cli(monkeypatch, capsys, "supersede", "--squad-dir", str(squad), "--mission-id", "m1",
                     "worker", "--by", "worker-r2", "--why", "r2 fixed both issues")
    assert rc == 0

    events = store.events("m1")
    state = fold_events(events)
    retired = superseded_claims(events)
    assert retired == {claim_key("worker", "c_ver"), claim_key("worker", "c_inc")}
    assert inconclusive_claims(state) == []

    # Checklist item stays unresolved unless resolved explicitly
    gates = evaluate_all_gates(state, replayed=replayed_claims(events))
    assert gates["G4"]["passed"] is True
    assert gates["G2"]["inconclusive_claims"] == []
    assert gates["G2"]["passed"] is False  # unfilled checklist still blocks G2!
    assert [row["id"] for row in gates["G2"]["unfilled_checklist"]] == ["worker"]

    # CLAIM_VERIFIED after supersede is orphaned and does NOT un-supersede or resolve checklist
    store.append("m1", EventType.CLAIM_VERIFIED, {
        "claim_id": "c_ver", "verdict": "VERIFIED",
        "evidence": {"command": "true", "mode": "REPLAY_VERIFIED", "exit_code": 0},
    }, "worker")
    events_after_v = store.events("m1")
    assert claim_key("worker", "c_ver") in superseded_claims(events_after_v)
    assert claim_key("worker", "c_ver") not in replayed_claims(events_after_v)
    cov = claim_coverage(events_after_v)
    assert cov["superseded"] == 2
    assert cov["orphaned_verification_events"] == 1
    assert any(e["claim_id"] == "c_ver" and e["why"] == "r2 fixed both issues" and e["by"] == "worker-r2"
               for e in cov["superseded_claims"])

    # Re-verified in audit before finish (result.json is written on finish)
    audit = audit_ledger(squad / "ledger.db")
    mission_audit = audit["missions"][0]
    assert mission_audit["coverage"]["superseded"] == 2
    assert all(e["why"] == "r2 fixed both issues" for e in mission_audit["coverage"]["superseded_claims"])

    # If ROLE completes again after CLAIM_SUPERSEDED, its new claims count again!
    _complete(store, "m1", "worker", [
        {"claim_id": "c_ver", "summary": "re-reported", "verdict": "VERIFIED", "evidence": None},
    ])
    events_recomp = store.events("m1")
    state_recomp = fold_events(events_recomp)
    assert superseded_claims(events_recomp) == set()
    gates_recomp = evaluate_all_gates(state_recomp, replayed=replayed_claims(events_recomp))
    assert gates_recomp["G4"]["passed"] is False
    assert gates_recomp["G4"]["unverified_claims"] == [claim_key("worker", "c_ver")]


def test_supersede_result_json_lists_superseded_claims_on_finish(tmp_path, monkeypatch, capsys):
    squad, store = _init_mission(tmp_path, monkeypatch, checklist=[
        {"id": "worker", "item": "Original item", "claim_id": "c_ver", "required": True},
    ])
    _complete(store, "m1", "worker", [
        {"claim_id": "c_ver", "summary": "self verified", "verdict": "VERIFIED", "evidence": None},
    ])
    _decide(store, "m1", "worker", "changes_requested", evidence="worker-r2", why="fix")
    _complete(store, "m1", "worker-r2", [
        {"claim_id": "rc1", "summary": "r2 ok", "verdict": "VERIFIED", "evidence": None},
    ])
    store.append("m1", EventType.CLAIM_VERIFIED, {
        "claim_id": "rc1", "verdict": "VERIFIED",
        "evidence": {"command": "true", "mode": "REPLAY_VERIFIED", "exit_code": 0},
    }, "worker-r2")
    _decide(store, "m1", "worker-r2", "approved")
    assert _run_cli(monkeypatch, capsys, "resolve", "--squad-dir", str(squad), "--mission-id", "m1",
                    "--why", "covered by r2", "worker")[0] == 0
    assert _run_cli(monkeypatch, capsys, "supersede", "--squad-dir", str(squad), "--mission-id", "m1",
                    "worker", "--by", "worker-r2", "--why", "r2 fixed c_ver")[0] == 0
    rc, fin = _run_cli(monkeypatch, capsys, "finish", "--squad-dir", str(squad), "--mission-id", "m1")
    assert rc == 0 and fin["ok"] is True

    result_json = json.loads((squad / "m1" / "result.json").read_text())
    assert len(result_json["superseded_claims"]) == 1
    assert result_json["superseded_claims"][0]["why"] == "r2 fixed c_ver"
    assert result_json["evidence_coverage"]["superseded"] == 1
    assert result_json["evidence_coverage"]["superseded_claims"][0]["why"] == "r2 fixed c_ver"


def test_supersede_refuses_role_recompleted_after_changes_requested(tmp_path, monkeypatch, capsys):
    squad, store = _init_mission(tmp_path, monkeypatch)
    _complete(store, "m1", "worker", [
        {"claim_id": "c1", "summary": "v1", "verdict": "VERIFIED", "evidence": None},
    ])
    _decide(store, "m1", "worker", "changes_requested", evidence="worker-r2", why="fix")
    _complete(store, "m1", "worker-r2", [
        {"claim_id": "rc1", "summary": "r2 ok", "verdict": "VERIFIED", "evidence": None},
    ])
    store.append("m1", EventType.CLAIM_VERIFIED, {
        "claim_id": "rc1", "verdict": "VERIFIED",
        "evidence": {"command": "true", "mode": "REPLAY_VERIFIED", "exit_code": 0},
    }, "worker-r2")
    _decide(store, "m1", "worker-r2", "approved")
    _complete(store, "m1", "worker", [
        {"claim_id": "c2", "summary": "new", "verdict": "VERIFIED", "evidence": None},
    ])
    rc, body = _run_cli(monkeypatch, capsys, "supersede", "--squad-dir", str(squad), "--mission-id", "m1",
                        "worker", "--by", "worker-r2", "--why", "stale")
    assert rc != 0 and "changes_requested" in body["message"]


def test_supersede_requires_latest_approved_and_replayed_claims(tmp_path, monkeypatch, capsys):
    squad, store = _init_mission(tmp_path, monkeypatch)
    _complete(store, "m1", "worker", [
        {"claim_id": "c1", "summary": "v1", "verdict": "VERIFIED", "evidence": None},
    ])
    _decide(store, "m1", "worker", "changes_requested", evidence="worker-r2", why="fix")

    # No claims on revision -> refused.
    _complete(store, "m1", "worker-r2", [])
    _decide(store, "m1", "worker-r2", "approved")
    rc, body = _run_cli(monkeypatch, capsys, "supersede", "--squad-dir", str(squad), "--mission-id", "m1",
                        "worker", "--by", "worker-r2", "--why", "empty revision")
    assert rc != 0 and "no claims" in body["message"].lower()

    # Unreplayed VERIFIED claim on revision -> refused.
    _complete(store, "m1", "worker-r2", [
        {"claim_id": "rc1", "summary": "unreplayed", "verdict": "VERIFIED", "evidence": None},
    ])
    _decide(store, "m1", "worker-r2", "approved")
    rc, body = _run_cli(monkeypatch, capsys, "supersede", "--squad-dir", str(squad), "--mission-id", "m1",
                        "worker", "--by", "worker-r2", "--why", "unreplayed revision")
    assert rc != 0 and "unreplayed" in body["message"].lower()

    # Replay the claim, then add a later changes_requested -> refused.
    store.append("m1", EventType.CLAIM_VERIFIED, {
        "claim_id": "rc1", "verdict": "VERIFIED",
        "evidence": {"command": "true", "mode": "REPLAY_VERIFIED", "exit_code": 0},
    }, "worker-r2")
    _decide(store, "m1", "worker-r2", "changes_requested", evidence="worker-r3", why="more fixes")
    rc, body = _run_cli(monkeypatch, capsys, "supersede", "--squad-dir", str(squad), "--mission-id", "m1",
                        "worker", "--by", "worker-r2", "--why", "stale approval")
    assert rc != 0 and "latest decision" in body["message"].lower()
