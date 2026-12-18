"""Claim generations: coverage, replayed keys, active claims, checklist links and G4 always agree."""

from __future__ import annotations

import random

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw.audit import audit_ledger
from asw.evidence import claim_coverage, claim_generations, claim_key, evaluate_g4_evidence, replayed_claims
from asw.evidence import validate_evidence
from asw.schema import EventType, LedgerEvent
from asw.spawn import mission_state
from asw.store import LedgerStore, fold_events, unfilled_checklist
from asw.verify import evaluate_all_gates

WINDOW = ["2026-12-01T00:00:00Z", "2026-12-02T00:00:00+02:00"]
REPLAY = {"command": "pytest -q", "mode": "REPLAY_VERIFIED", "exit_code": 0}
ARTIFACT = {"command": "SELECT 1", "mode": "ARTIFACT_VERIFIED", "artifact_hash": "a" * 64, "time_window": WINDOW}


def history(*script) -> list[LedgerEvent]:
    """``(kind, role, payload)`` rows after a mission_init, with increasing seq."""
    rows = [(EventType.MISSION_INIT, None, {"objective": "o", "done_predicate": "d"}), *script]
    return [LedgerEvent(i, "m", kind, "2026-12-16T00:00:00Z", payload, role)
            for i, (kind, role, payload) in enumerate(rows, 1)]


def done(role, *claims):
    rows = [c if isinstance(c, dict) else {"claim_id": c, "summary": "s", "verdict": "VERIFIED"} for c in claims]
    return (EventType.WORKER_COMPLETE, role,
            {"result": {"role": role, "status": "PASS", "summary": "s", "claims": rows}})


def check(role, claim_id, verdict="VERIFIED", evidence=REPLAY):
    payload = {"claim_id": claim_id, "verdict": verdict}
    if evidence is not None:
        payload["evidence"] = evidence
    return (EventType.CLAIM_VERIFIED, role, payload)


def plan(*rows):
    return (EventType.MISSION_PLAN, None, {"checklist": list(rows)})


def manual(item_id):
    return (EventType.CHECKLIST_RESOLVED, "lead", {"item_id": item_id, "resolved_by": "lead", "why": "read it"})


def agree(events):
    """Every view of one history, asserted to say the same thing; returns (coverage, replayed, gates)."""
    state, coverage, replayed = fold_events(events), claim_coverage(events), replayed_claims(events)
    g4 = evaluate_g4_evidence(state, replayed=replayed)
    assert set(state.claims) == set(claim_generations(events))
    assert coverage["claims_total"] == len(state.claims)
    verdicts = [c.verdict.value for c in state.claims.values()]
    assert coverage["independently_verified"] == len(replayed)
    assert coverage["independently_verified"] + coverage["self_reported_verified"] == verdicts.count("VERIFIED")
    assert coverage["inconclusive"] == verdicts.count("INCONCLUSIVE")
    assert coverage["not_verified"] == verdicts.count("NOT_VERIFIED")
    for key in replayed:
        assert validate_evidence(state.claims[key].evidence, state.claims[key].verdict)[0]
    unverified = {k for k, c in state.claims.items() if c.verdict.value == "VERIFIED"} - replayed
    assert set(g4["unverified_claims"]) == unverified and g4["passed"] is (not unverified)
    return coverage, replayed, evaluate_all_gates(state, replayed=replayed)


# --- A: artifact evidence ---------------------------------------------------


@pytest.mark.parametrize("change", [
    {"time_window": None},
    {"time_window": []},
    {"time_window": ["2026-12-01T00:00:00Z"]},
    {"time_window": ["2026-12-01T00:00:00", "2026-12-02T00:00:00"]},  # no offset
    {"time_window": ["now-24h", "now"]},
    {"time_window": list(reversed(WINDOW))},
    {"time_window": [WINDOW[0], WINDOW[0]]},
    {"time_window": ["0001-01-01T00:00:00+14:00", WINDOW[1]]},  # overflows when normalized to UTC
    {"time_window": [1, 2]},
    {"time_window": {"a": 1, "b": 2}},
    {"artifact_hash": None},
    {"artifact_hash": "a" * 63},
    {"command": "  "},
    {"command": "--"},
    {"command": "curl -H [REDACTED_SECRET]"},
    {"mode": ["ARTIFACT_VERIFIED"]},
    {"mode": {"x": 1}},
    {"surprise": "field"},
])
def test_incomplete_artifact_evidence_never_counts(change):
    evidence = {**ARTIFACT, **change}
    if evidence["time_window"] is None:
        del evidence["time_window"]
    coverage, _, gates = agree(history(done("coder", "c1"), check("coder", "c1", evidence=evidence)))
    assert coverage["independently_verified"] == 0 and coverage["invalid_verification_events"] == 1
    assert gates["G4"]["passed"] is False


def test_complete_artifact_evidence_counts():
    coverage, _, gates = agree(history(done("coder", "c1"), check("coder", "c1", evidence=ARTIFACT)))
    assert coverage["independently_verified"] == 1 and gates["G4"]["passed"]


def test_audit_applies_the_same_window_rule(tmp_path):
    store = LedgerStore.init(tmp_path / "squad")
    for kind, role, payload in (
        (EventType.MISSION_INIT, None, {"objective": "o", "done_predicate": "d"}),
        done("coder", "c1"),
        check("coder", "c1", evidence={k: v for k, v in ARTIFACT.items() if k != "time_window"}),
    ):
        store.append("m", kind, payload, role)
    audit = audit_ledger(store.db_path, as_of="2026-12-17T00:00:00Z")["missions"][0]["coverage"]
    assert audit["independently_verified"] == 0 and audit["invalid_verification_events"] == 1


# --- B: the latest verification wins ----------------------------------------


@pytest.mark.parametrize("later, invalid, gate", [
    (check("coder", "c1", evidence={"mode": "REPLAY_VERIFIED"}), 1, "G4"),
    (check("coder", "c1", evidence=None), 1, "G4"),
    (check("coder", "c1", evidence={**REPLAY, "exit_code": 1}), 1, "G4"),
    (check("coder", "c1", verdict="SURE"), 1, "G4"),
    (check("coder", "c1", verdict=["VERIFIED"]), 1, "G4"),
    (check("coder", "c1", verdict="NOT_VERIFIED", evidence="text"), 1, "G4"),
    (check("coder", "c1", verdict="INCONCLUSIVE", evidence=None), 0, "G2"),
    (check("coder", "c1", verdict="NOT_VERIFIED", evidence={**REPLAY, "exit_code": 1}), 0, None),
])
def test_a_later_verification_supersedes_an_earlier_pass(later, invalid, gate):
    first = [done("coder", "c1"), check("coder", "c1")]
    assert agree(history(*first))[0]["independently_verified"] == 1
    coverage, replayed, gates = agree(history(*first, later))
    assert not replayed and coverage["independently_verified"] == 0
    assert coverage["invalid_verification_events"] == invalid
    if gate:
        assert gates[gate]["passed"] is False
    # A later valid replay restores the credit.
    coverage, _, gates = agree(history(*first, later, check("coder", "c1")))
    assert coverage["independently_verified"] == 1 and gates["G4"]["passed"] and gates["G2"]["passed"]


@pytest.mark.parametrize("reported", ["VERIFIED", "INCONCLUSIVE", "NOT_VERIFIED"])
@pytest.mark.parametrize("earlier", [None, "VERIFIED", "INCONCLUSIVE", "NOT_VERIFIED"])
def test_an_invalid_verification_always_blocks_finish(reported, earlier):
    script = [done("coder", {"claim_id": "c1", "summary": "s", "verdict": reported})]
    if earlier:
        script.append(check("coder", "c1", verdict=earlier))
    _, _, gates = agree(history(*script, check("coder", "c1", evidence={"mode": "REPLAY_VERIFIED"})))
    assert not (gates["G2"]["passed"] and gates["G4"]["passed"])


# --- C: a completion replaces the role's whole claim set --------------------


def test_claim_a_replaced_by_claim_b():
    coverage, replayed, gates = agree(history(done("coder", "a"), check("coder", "a"), done("coder", "b")))
    assert coverage["claims_total"] == 1 and not replayed and coverage["stale_verification_events"] == 1
    assert gates["G4"]["unverified_claims"] == [claim_key("coder", "b")]


def test_replaced_by_a_result_with_no_claims():
    coverage, replayed, gates = agree(history(
        done("coder", "a", {"claim_id": "open", "summary": "s", "verdict": "INCONCLUSIVE"}),
        check("coder", "a"), done("coder")))
    assert coverage["claims_total"] == 0 and not replayed and gates["G2"]["passed"] and gates["G4"]["passed"]


def test_identical_recompletion_needs_a_new_replay_and_other_roles_keep_theirs():
    events = history(done("coder", "a"), done("tester", "a"), check("coder", "a"), check("tester", "a"),
                     done("coder", "a"))
    _, replayed, gates = agree(events)
    assert replayed == {claim_key("tester", "a")}
    assert gates["G4"]["unverified_claims"] == [claim_key("coder", "a")]
    assert claim_generations(events)[claim_key("coder", "a")] == events[-1].seq


def test_orphaned_and_stale_verifications_create_no_claim():
    coverage, _, _ = agree(history(check("coder", "a"), done("coder", "b"), check("coder", "a"),
                                   check(None, "b")))
    assert coverage["claims_total"] == 1 and coverage["independently_verified"] == 0
    assert (coverage["orphaned_verification_events"], coverage["invalid_verification_events"]) == (2, 1)


# --- checklist --------------------------------------------------------------


def resolved(events):
    return {row["id"]: row["resolved"] for row in mission_state(events).checklist}


def test_claim_linked_resolution_follows_the_claim():
    row = {"id": "fix", "item": "fix", "claim_id": "a"}
    script = [plan(row), done("coder", "a"), check("coder", "a")]
    assert resolved(history(*script)) == {"fix": True}
    for later in (done("coder", "b"), done("coder"), done("coder", "a"),
                  check("coder", "a", verdict="NOT_VERIFIED"), check("coder", "a", evidence=None)):
        events = history(*script, later)
        assert resolved(events) == {"fix": False}, later
        assert not agree(events)[2]["G2"]["passed"]
    assert resolved(history(*script, done("coder", "a"), check("coder", "a"))) == {"fix": True}


def test_an_invalid_verification_never_resolves_a_linked_row():
    row = {"id": "fix", "item": "fix", "claim_id": "a"}
    for evidence in (None, {"mode": "REPLAY_VERIFIED"}):
        events = history(plan(row), done("coder", "a"), check("coder", "a", evidence=evidence))
        assert resolved(events) == {"fix": False}


def test_independent_manual_resolution_survives_claim_changes():
    rows = [{"id": "fix", "item": "fix", "claim_id": "a"}, {"id": "docs", "item": "docs"}]
    script = [plan(*rows), done("coder", "a"), check("coder", "a"), manual("fix"), manual("docs")]
    for later in (done("coder", "b"), done("coder"), check("coder", "a", verdict="INCONCLUSIVE")):
        assert resolved(history(*script, later)) == {"fix": True, "docs": True}


# --- every view agrees on every history -------------------------------------


def oracle(events):
    """A deliberately naive second implementation: for each role, only its last completion counts."""
    out, last = {}, {}
    for event in events:
        if event.event_type is EventType.WORKER_COMPLETE:
            last[event.role] = event
    for role, event in last.items():
        for claim in event.payload["result"]["claims"]:
            later = [e for e in events if e.seq > event.seq and e.event_type is EventType.CLAIM_VERIFIED
                     and e.role == role and e.payload.get("claim_id") == claim["claim_id"]]
            final = later[-1].payload if later else None
            good = bool(final) and final["verdict"] == "VERIFIED" and final.get("evidence") in (REPLAY, ARTIFACT)
            out[claim_key(role, claim["claim_id"])] = good
    return out


@pytest.mark.parametrize("seed", range(60))
def test_every_view_agrees_on_generated_histories(seed):
    rng = random.Random(seed)
    evidence = [REPLAY, ARTIFACT, None, {"mode": "REPLAY_VERIFIED"}, {**REPLAY, "exit_code": 2},
                {k: v for k, v in ARTIFACT.items() if k != "time_window"},
                {**ARTIFACT, "time_window": WINDOW[::-1]}]
    roles, ids = ["r0", "r1", "r2"], ["a", "b", "c"]
    rows = [{"id": "ra", "item": "ra", "claim_id": "a"}, {"id": "rb", "item": "rb", "claim_id": "b", "role": "r1"},
            {"id": "free", "item": "free"}]
    script = [plan(*rows)]
    for _ in range(rng.randint(5, 40)):
        role = rng.choice(roles)
        move = rng.random()
        if move < 0.15:
            script.append((EventType.WORKER_SPAWNING, role, {}))
        elif move < 0.4:
            script.append(done(role, *({"claim_id": c, "summary": "s", "verdict": rng.choice(
                ["VERIFIED", "NOT_VERIFIED", "INCONCLUSIVE"])} for c in rng.sample(ids, rng.randint(0, 3)))))
        elif move < 0.95:
            script.append(check(role, rng.choice(ids), rng.choice(["VERIFIED"] * 3 + ["NOT_VERIFIED", "INCONCLUSIVE"]),
                                rng.choice(evidence)))
        else:
            script.append(manual("free"))
    events = history(*script)
    for end in range(2, len(events) + 1):  # every prefix is a history too
        prefix = events[:end]
        _, replayed, gates = agree(prefix)
        expected = oracle(prefix)
        assert set(mission_state(prefix).claims) == set(expected)
        assert replayed == {key for key, good in expected.items() if good}
        rows_now = resolved(prefix)
        assert rows_now["ra"] is any(expected.get(claim_key(r, "a")) is True for r in roles)
        assert rows_now["rb"] is (expected.get(claim_key("r1", "b")) is True)
        assert gates["G2"]["passed"] is (not gates["G2"]["inconclusive_claims"]
                                         and not unfilled_checklist(mission_state(prefix)))
