"""Automated invariant-based tests across security, integrity, idempotency, and determinism."""

from __future__ import annotations

import hashlib
import json
import os
import random
from pathlib import Path

from _isolation import git_ceiling  # noqa: F401
from asw import cli
from asw.audit import audit_ledger
from asw.evidence import claim_coverage, evaluate_g4_evidence, replayed_claims, validate_evidence
from asw.fsutil import fix_permissions
from asw.policy import (
    ALL_HARNESS_ENV_NAMES,
    HARNESS_ENV_NAMES,
    SUPPORTED_HARNESSES,
    verification_env,
    worker_env,
)
from asw.redact import contains_secret, redact_data
from asw.schema import ClaimVerdict, EventType, LedgerEvent
from asw.spawn import mission_state
from asw.store import LedgerStore, effective_spend, fold_events, raw_spend, write_result_json, write_resume_md


def _synthetic_source_env() -> dict[str, str]:
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/tmp/fake-home",
        "LANG": "en_US.UTF-8",
        "PYTHONPATH": "/evil/pythonpath",
        "LD_PRELOAD": "/evil/preload.so",
        "HTTP_PROXY": "http://user:pass@proxy.internal:8080",
        "HTTPS_PROXY": "http://proxy.internal:8443",
        "AWS_SECRET_ACCESS_KEY": "synth-aws-secret-1234",
        "CLAUDE_CODE_USE_BEDROCK": "0",
    }
    for harness, names in HARNESS_ENV_NAMES.items():
        for idx, name in enumerate(sorted(names)):
            env[name] = f"synth-{harness}-{idx}-secretvalue"
    return env


def test_invariant_no_unauthorized_credential_reaches_child_env():
    source = _synthetic_source_env()
    ver = verification_env(source)
    assert not (set(ver) & ALL_HARNESS_ENV_NAMES)
    assert "PYTHONPATH" not in ver and "LD_PRELOAD" not in ver and "HTTP_PROXY" not in ver

    for harness in sorted(SUPPORTED_HARNESSES):
        allowed = HARNESS_ENV_NAMES[harness]
        env_with = worker_env(harness, source, include_credentials=True)
        env_without = worker_env(harness, source, include_credentials=False)
        for key in env_with:
            if key in ALL_HARNESS_ENV_NAMES:
                assert key in allowed, f"{harness} received unauthorized credential {key}"
        assert not (set(env_without) & ALL_HARNESS_ENV_NAMES)


def test_invariant_no_synthetic_credential_persists_in_newly_written_events_or_reports(tmp_path, monkeypatch, capsys):
    secret = "sk-ant-synthetic-invariant-987654321"
    monkeypatch.setenv("ANTHROPIC_API_KEY", secret)
    squad = tmp_path / ".agent-swarm"
    flags = ["--squad-dir", str(squad), "--mission-id", "m1"]
    assert cli.main(["start", f"fix {secret}", *flags, "--done", "done", "--check", "item1", "--base", str(tmp_path)]) == 0
    capsys.readouterr()

    for i in range(5):
        rf = tmp_path / f"r{i}.json"
        rf.write_text(json.dumps({
            "role": f"w{i}", "status": "PASS", "summary": f"summary {secret}",
            "claims": [{"claim_id": f"c{i}", "summary": f"claim {secret}", "verdict": "VERIFIED",
                        "evidence": {"command": f"echo {secret}", "mode": "REPLAY_VERIFIED", "exit_code": 0}}],
        }))
        assert cli.main(["collect", *flags, f"w{i}", "--result-file", str(rf)]) == 0
        assert cli.main(["decide", *flags, "--role", f"w{i}", "--what", secret, "--why", secret,
                         "--evidence", secret, "--result", secret]) == 0
    assert cli.main(["resolve", *flags, "item1", "--why", f"why {secret}", "--evidence", f"ev {secret}"]) == 0
    assert cli.main(["finish", *flags]) == 1  # G4 blocks because claims were not independently verified
    capsys.readouterr()

    for path in squad.rglob("*"):
        if path.is_file():
            raw = path.read_text(encoding="utf-8", errors="replace")
            assert secret not in raw and not contains_secret(raw), f"Secret leaked in {path}"


def test_invariant_audit_never_exposes_pii_across_generated_missions(tmp_path):
    rng = random.Random(42)
    store = LedgerStore.init(tmp_path / ".agent-swarm")
    pii_tokens = [
        "Alice_Henderson", "bob.miller@corp.invalid", "acct_88442211",
        "/Users/ahenderson/secret_repo", "https://intranet.corp.invalid/token=abc",
    ]
    for m_idx in range(6):
        mid = f"mission-{m_idx}-{pii_tokens[m_idx % len(pii_tokens)].split('@')[0].replace('/', '_')}"
        mid = "".join(c if c.isalnum() or c in "._-" else "-" for c in mid).strip("-")
        store.append(mid, EventType.MISSION_INIT, {"objective": " ".join(pii_tokens), "done_predicate": "d"})
        for r_idx in range(3):
            role = f"user_{m_idx}_{r_idx}"
            claims = [
                {"claim_id": f"claim_{r_idx}_{k}", "summary": rng.choice(pii_tokens),
                 "verdict": rng.choice(["VERIFIED", "INCONCLUSIVE", "NOT_VERIFIED"])}
                for k in range(3)
            ]
            store.append(mid, EventType.WORKER_COMPLETE, {
                "result": {"role": role, "status": "PASS", "summary": rng.choice(pii_tokens), "claims": claims}
            }, role)
    report = audit_ledger(store.db_path, as_of="2026-12-17T12:00:00Z")
    text = json.dumps(report)
    for token in ("alice", "henderson", "miller", "88442211", "/users", "intranet", "mission-0", "user_0_0", "claim_0_0"):
        assert token not in text.lower()


def test_invariant_coverage_g4_and_spend_across_random_histories():
    rng = random.Random(1337)
    for trial in range(25):
        events: list[LedgerEvent] = [
            LedgerEvent(seq=1, mission_id="m", event_type=EventType.MISSION_INIT,
                        timestamp="2026-12-16T00:00:00Z", payload={"objective": "o", "done_predicate": "d"}),
        ]
        seq = 2
        roles = ["r0", "r1", "r2"]
        for _ in range(30):
            role = rng.choice(roles)
            choice = rng.choice(["spawn", "complete", "fail", "verify_ok", "verify_bad", "verify_orphan"])
            if choice == "spawn":
                events.append(LedgerEvent(seq, "m", EventType.WORKER_SPAWNING, "2026-12-16T00:01:00Z", {}, role))
            elif choice == "complete":
                cid = f"c{rng.randint(0, 3)}"
                verdict = rng.choice(["VERIFIED", "INCONCLUSIVE", "NOT_VERIFIED"])
                events.append(LedgerEvent(
                    seq, "m", EventType.WORKER_COMPLETE, "2026-12-16T00:02:00Z",
                    {"result": {"role": role, "status": "PASS", "summary": "s",
                                "tokens_used": rng.randint(0, 500), "cost_usd": round(rng.random(), 4),
                                "claims": [{"claim_id": cid, "summary": "s", "verdict": verdict}]}},
                    role,
                ))
            elif choice == "fail":
                events.append(LedgerEvent(
                    seq, "m", EventType.WORKER_FAIL, "2026-12-16T00:02:00Z",
                    {"reason": "err", "tokens_used": rng.randint(0, 500), "cost_usd": round(rng.random(), 4)},
                    role,
                ))
            elif choice == "verify_ok":
                cid = f"c{rng.randint(0, 3)}"
                events.append(LedgerEvent(
                    seq, "m", EventType.CLAIM_VERIFIED, "2026-12-16T00:03:00Z",
                    {"claim_id": cid, "verdict": "VERIFIED",
                     "evidence": {"command": "pytest", "mode": "REPLAY_VERIFIED", "exit_code": 0}},
                    role,
                ))
            elif choice == "verify_bad":
                cid = f"c{rng.randint(0, 3)}"
                events.append(LedgerEvent(
                    seq, "m", EventType.CLAIM_VERIFIED, "2026-12-16T00:03:00Z",
                    {"claim_id": cid, "verdict": "VERIFIED", "evidence": {"mode": "REPLAY_VERIFIED"}},
                    role,
                ))
            else:
                events.append(LedgerEvent(
                    seq, "m", EventType.CLAIM_VERIFIED, "2026-12-16T00:03:00Z",
                    {"claim_id": "never_claimed", "verdict": "VERIFIED",
                     "evidence": {"command": "pytest", "mode": "REPLAY_VERIFIED", "exit_code": 0}},
                    role,
                ))
            seq += 1

        # Invariant 1: Replay determinism
        s1 = fold_events(events)
        s2 = fold_events(list(reversed(events)))
        assert s1 == s2

        # Invariant 2: Coverage reconciles and <= 100%
        cov = claim_coverage(events)
        assert (
            cov["independently_verified"]
            + cov["self_reported_verified"]
            + cov["inconclusive"]
            + cov["not_verified"]
        ) == cov["claims_total"]
        assert cov["independently_verified"] <= cov["claims_total"]
        if cov["independent_coverage_pct"] is not None:
            assert 0.0 <= cov["independent_coverage_pct"] <= 100.0

        # Invariant 3: Every independently verified claim passes the shared validator
        replayed = replayed_claims(events)
        assert len(replayed) == cov["independently_verified"]
        for key in replayed:
            claim = s1.claims[key]
            assert claim.verdict is ClaimVerdict.VERIFIED
            assert validate_evidence(claim.evidence, claim.verdict)[0] is True
        g4 = evaluate_g4_evidence(s1, replayed=replayed)
        assert all(key not in g4["unverified_claims"] for key in replayed)

        # Invariant 4: Effective spend never exceeds valid raw spend
        eff_usd, eff_tok = effective_spend(events)
        raw_usd, raw_tok = raw_spend(events)
        assert eff_usd <= raw_usd + 1e-9
        assert eff_tok <= raw_tok


def test_invariant_permission_remediation_never_modifies_unrelated_files_and_report_repeatability(tmp_path):
    unrelated = tmp_path / "unrelated.txt"
    unrelated.write_text("keep")
    unrelated.chmod(0o644)

    squad = tmp_path / ".agent-swarm"
    store = LedgerStore.init(squad)
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    os.chmod(squad, 0o755)

    fix_permissions(squad)
    assert (unrelated.stat().st_mode & 0o777) == 0o644

    # Repeated report generation produces identical semantic content.
    events = store.events("m1")
    state = mission_state(events)
    cov = claim_coverage(events)
    r1 = write_result_json(state, tmp_path / "r1.json", cov)
    r2 = write_result_json(state, tmp_path / "r2.json", cov)
    m1 = write_resume_md(state, tmp_path / "m1.md", cov)
    m2 = write_resume_md(state, tmp_path / "m2.md", cov)
    assert r1 == r2 and m1 == m2
