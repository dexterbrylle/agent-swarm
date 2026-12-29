"""Regressions for revocation by damaged historical events."""

import json

import pytest

from asw import cli
from asw.audit import audit_ledger
from asw.evidence import claim_key, evaluate_g4_evidence, replayed_claims
from asw.spawn import mission_state
from asw.store import LedgerStore
from test_audit_resilience import CLAIM, GOOD, NOW, complete, ledger, row

REPLAY = {"mode": "REPLAY_VERIFIED", "command": "pytest", "exit_code": 0}
OTHER = {**CLAIM, "claim_id": "c2"}


def verified(role, claim=CLAIM, *, mission="m1", timestamp=GOOD, evidence=REPLAY):
    return row("claim_verified", {"claim_id": claim["claim_id"], "verdict": "VERIFIED", "evidence": evidence},
               role, mission, timestamp)


def status_and_g4(path, capsys):
    assert cli.main(["status", "--squad-dir", str(path.parent), "--mission-id", "m1"]) == 0
    status = json.loads(capsys.readouterr().out)
    events = LedgerStore(path.parent).events("m1")
    replayed = replayed_claims(events)
    return status, evaluate_g4_evidence(mission_state(events), replayed=replayed), replayed


@pytest.mark.parametrize("completion", [False, True], ids=["verification", "completion"])
def test_s9_malformed_payload_revokes_credit(tmp_path, capsys, completion):
    bad = (complete(CLAIM, {**OTHER, "evidence": []}) if completion else verified("a", evidence=[]))
    path = ledger(tmp_path / "squad", row("mission_init"), complete(CLAIM, OTHER), complete(CLAIM, role="b"),
                  verified("a"), verified("a", OTHER), verified("b"), bad)

    report = audit_ledger(path, as_of=NOW)
    mission = report["missions"][0]
    assert mission["malformed_payload_events"] == 1
    assert mission["coverage"]["independently_verified"] == (1 if completion else 2)
    status, g4, replayed = status_and_g4(path, capsys)
    assert replayed == ({claim_key("b", "c1")} if completion else {claim_key("b", "c1"), claim_key("a", "c2")})
    assert g4 == {"passed": False, "unverified_claims": [claim_key("a", "c1")]}
    coverage = status["evidence_coverage"]
    assert mission["coverage"] | {"unresolved": coverage["unresolved"]} == coverage
    if not completion:
        assert "INVALID_VERIFICATION_EVIDENCE" in {finding["code"] for finding in report["findings"]}


@pytest.mark.parametrize("bad", ["not-a-time", "9999-12-31T00:00:00Z"])
def test_s11_bad_timestamps_revoke_credit_without_adding_spend_or_finishing(tmp_path, capsys, bad):
    launch_spend = {"cost_usd": 2, "tokens_used": 20}
    damaged = [
        row("mission_init"),
        complete(CLAIM, OTHER), verified("a"), verified("a", OTHER),
        verified("a", timestamp=bad),
        verified("a", OTHER, timestamp=bad, evidence=[]),  # both counters record this row
        complete(CLAIM, OTHER, role="b"), verified("b"),
        ("m1", "worker_complete", "b", bad, complete(CLAIM, OTHER, role="b", cost_usd=99, tokens_used=99)[4]),
        verified("b", OTHER, timestamp=bad),  # otherwise valid evidence cannot grant new credit
        row("worker_spawning", role="c", timestamp=bad),
        row("worker_fail", launch_spend, "c"),
        complete(role="c", **launch_spend),
        row("worker_fail", {"cost_usd": 99, "tokens_used": 99}, "c", timestamp=bad),
        row("mission_finish", timestamp=bad),
    ]
    healthy = [row("mission_init", mission="m2"), complete(CLAIM, mission="m2", **launch_spend),
               verified("a", mission="m2"), row("mission_finish", mission="m2")]
    path = ledger(tmp_path / "squad", *damaged, *healthy)
    mission, control = audit_ledger(path, as_of=GOOD)["missions"]

    assert mission["malformed_timestamps"] == 7
    assert mission["malformed_payload_events"] == 1
    assert mission["lifecycle"]["status"] == "ACTIVE"
    assert not mission["lifecycle"]["has_finish_event"] and mission["lifecycle"]["finish_events"] == 0
    assert mission["coverage"]["independently_verified"] == 0
    assert mission["spend"] == {"raw_usd": 4, "raw_tokens": 40, "effective_usd": 2, "effective_tokens": 20,
                                "cost_incomplete": True}
    status, g4, replayed = status_and_g4(path, capsys)
    assert status["status"] == "ACTIVE" and not replayed
    assert status["evidence_coverage"] == mission["coverage"]
    assert status["workers"]["c"]["tokens_used"] == 20
    assert g4 == {"passed": False, "unverified_claims": sorted([
        claim_key("a", "c1"), claim_key("a", "c2"), claim_key("b", "c1"), claim_key("b", "c2"),
    ])}
    assert control["malformed_timestamps"] == 0 and control["lifecycle"]["status"] == "FINISHED"
    assert control["coverage"]["independently_verified"] == 1
    assert control["spend"] == {"raw_usd": 2, "raw_tokens": 20, "effective_usd": 2, "effective_tokens": 20}
