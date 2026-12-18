"""Regression tests for shared evidence validation, stale verification races, idempotency, and spend consistency."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, spawn
from asw.audit import audit_ledger
from asw.evidence import claim_coverage, evaluate_g4_evidence, replayed_claims
from asw.policy import build_worker_policy
from asw.redact import REDACTED_SECRET
from asw.schema import EventType
from asw.spawn import mission_state
from asw.store import LedgerStore, Transaction, effective_spend, raw_spend


def _complete(store: LedgerStore, role: str, *claims: dict, tokens: int = 0, cost: float = 0.0):
    store.append(
        "m1",
        EventType.WORKER_COMPLETE,
        {"result": {"role": role, "status": "PASS", "summary": "done", "claims": list(claims),
                    "tokens_used": tokens, "cost_usd": cost}},
        role,
    )


# --- Evidence validation parity & coverage ----------------------------------


@pytest.mark.parametrize(
    ("claim_verified_payload", "expected_indep", "expected_invalid", "expected_orphan"),
    [
        # Valid replay
        ({"claim_id": "c1", "verdict": "VERIFIED",
          "evidence": {"command": "pytest", "mode": "REPLAY_VERIFIED", "exit_code": 0}}, 1, 0, 0),
        # Valid artifact
        ({"claim_id": "c1", "verdict": "VERIFIED",
          "evidence": {"command": "SELECT 1", "mode": "ARTIFACT_VERIFIED", "artifact_hash": "a" * 64,
                       "time_window": ["2026-12-01T00:00:00Z", "2026-12-02T00:00:00Z"]}}, 1, 0, 0),
        # A hash without its pinned window says nothing about when the rows were read
        ({"claim_id": "c1", "verdict": "VERIFIED",
          "evidence": {"command": "SELECT 1", "mode": "ARTIFACT_VERIFIED", "artifact_hash": "a" * 64}}, 0, 1, 0),
        # Mode-only evidence
        ({"claim_id": "c1", "verdict": "VERIFIED", "evidence": {"mode": "REPLAY_VERIFIED"}}, 0, 1, 0),
        # Missing exit_code in raw payload
        ({"claim_id": "c1", "verdict": "VERIFIED",
          "evidence": {"command": "pytest", "mode": "REPLAY_VERIFIED"}}, 0, 1, 0),
        # Non-zero exit code
        ({"claim_id": "c1", "verdict": "VERIFIED",
          "evidence": {"command": "pytest", "mode": "REPLAY_VERIFIED", "exit_code": 1}}, 0, 1, 0),
        # Redacted command
        ({"claim_id": "c1", "verdict": "VERIFIED",
          "evidence": {"command": f"echo {REDACTED_SECRET}", "mode": "REPLAY_VERIFIED", "exit_code": 0}}, 0, 1, 0),
        # Invalid artifact hash
        ({"claim_id": "c1", "verdict": "VERIFIED",
          "evidence": {"command": "SELECT 1", "mode": "ARTIFACT_VERIFIED", "artifact_hash": "bad"}}, 0, 1, 0),
        # Unsupported mode
        ({"claim_id": "c1", "verdict": "VERIFIED",
          "evidence": {"command": "pytest", "mode": "MAGIC", "exit_code": 0}}, 0, 1, 0),
        # Orphan verification for claim never emitted by worker
        ({"claim_id": "orphan", "verdict": "VERIFIED",
          "evidence": {"command": "pytest", "mode": "REPLAY_VERIFIED", "exit_code": 0}}, 0, 0, 1),
    ],
)
def test_audit_and_g4_share_exact_evidence_validation(
    tmp_path, claim_verified_payload, expected_indep, expected_invalid, expected_orphan
):
    store = LedgerStore.init(tmp_path / ".agent-swarm")
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    _complete(store, "coder", {"claim_id": "c1", "summary": "s", "verdict": "VERIFIED"})
    store.append("m1", EventType.CLAIM_VERIFIED, claim_verified_payload, "coder")

    events = store.events("m1")
    cov = claim_coverage(events)
    audit = audit_ledger(store.db_path, as_of="2026-12-17T12:00:00Z")["missions"][0]["coverage"]
    g4 = evaluate_g4_evidence(mission_state(events), replayed=replayed_claims(events))

    assert cov["independently_verified"] == audit["independently_verified"] == expected_indep
    assert cov["invalid_verification_events"] == audit["invalid_verification_events"] == expected_invalid
    assert cov["orphaned_verification_events"] == audit["orphaned_verification_events"] == expected_orphan
    assert cov["claims_total"] == 1
    assert g4["passed"] is (expected_indep == 1)


def test_status_write_resume_preserves_evidence_coverage_after_finish(tmp_path, capsys):
    squad = tmp_path / ".agent-swarm"
    flags = ["--squad-dir", str(squad), "--mission-id", "m1"]
    assert cli.main(["start", "o", *flags, "--done", "d", "--base", str(tmp_path)]) == 0
    capsys.readouterr()

    base, head = tmp_path / "base", tmp_path / "head"
    base.mkdir()
    head.mkdir()
    (head / "ok").touch()

    res = tmp_path / "res.json"
    res.write_text(json.dumps({
        "role": "coder", "status": "PASS", "summary": "done",
        "claims": [{"claim_id": "c1", "summary": "fixed", "verdict": "VERIFIED"}],
    }))
    assert cli.main(["collect", *flags, "coder", "--result-file", str(res)]) == 0
    capsys.readouterr()
    assert cli.main(["verify", *flags, "coder", "c1", "test -f ok",
                     "--base-dir", str(base), "--head-dir", str(head)]) == 0
    capsys.readouterr()
    assert cli.main(["finish", *flags]) == 0
    finish_out = json.loads(capsys.readouterr().out)

    # Now run status --write-resume after mission completion: coverage must remain identical in resume.md!
    assert cli.main(["status", *flags, "--write-resume"]) == 0
    status_out = json.loads(capsys.readouterr().out)
    resume = (squad / "m1" / "resume.md").read_text()
    result_json = json.loads((squad / "m1" / "result.json").read_text())

    assert finish_out["evidence_coverage"] == status_out["evidence_coverage"] == result_json["evidence_coverage"]
    assert "## Evidence coverage" in resume
    assert "independently verified: 1 (100.0%)" in resume


# --- Stale verification races (single & batch) ------------------------------


def test_identical_replacement_claim_invalidates_stale_single_and_batch_verification(
    tmp_path, capsys, monkeypatch
):
    squad = tmp_path / ".agent-swarm"
    flags = ["--squad-dir", str(squad), "--mission-id", "m1"]
    assert cli.main(["start", "o", *flags, "--done", "d", "--base", str(tmp_path)]) == 0
    capsys.readouterr()
    store = LedgerStore(squad)
    identical_claim = {"claim_id": "c1", "summary": "fixed", "verdict": "VERIFIED"}
    _complete(store, "coder", identical_claim)

    base, head = tmp_path / "base", tmp_path / "head"
    base.mkdir()
    head.mkdir()
    (head / "ok").touch()

    real_single = cli.replay_code_evidence

    def recomplete_identical_single(*args, **kwargs):
        out = real_single(*args, **kwargs)
        _complete(store, "coder", identical_claim)  # exact same content, new seq!
        return out

    monkeypatch.setattr(cli, "replay_code_evidence", recomplete_identical_single)
    code = cli.main(["verify", *flags, "coder", "c1", "test -f ok",
                     "--base-dir", str(base), "--head-dir", str(head)])
    assert code == 2
    assert "claim changed" in json.loads(capsys.readouterr().out)["message"]
    assert not any(e.event_type is EventType.CLAIM_VERIFIED for e in store.events("m1"))

    # Batch verification: identical replacement on one claim invalidates the entire batch atomically.
    _complete(store, "coder", identical_claim, {"claim_id": "c2", "summary": "s2", "verdict": "VERIFIED"})
    real_batch = cli.replay_claims_parallel

    def recomplete_identical_batch(*args, **kwargs):
        out = real_batch(*args, **kwargs)
        _complete(store, "coder", identical_claim)
        return out

    monkeypatch.setattr(cli, "replay_claims_parallel", recomplete_identical_batch)
    code = cli.main([
        "verify", *flags,
        "--base-dir", str(base), "--head-dir", str(head),
        "--claim", "coder:c1:test -f ok",
        "--claim", "coder:c2:test -f ok",
    ])
    assert code == 2
    assert "changed during replay" in json.loads(capsys.readouterr().out)["message"]
    assert not any(e.event_type is EventType.CLAIM_VERIFIED for e in store.events("m1"))


# --- Manual resolution idempotency & amendment semantics --------------------


def test_resolve_sequential_concurrent_and_amendment_semantics(tmp_path, capsys):
    squad = tmp_path / ".agent-swarm"
    flags = ["--squad-dir", str(squad), "--mission-id", "m1"]
    assert cli.main(["start", "o", *flags, "--done", "d", "--check", "docs", "--base", str(tmp_path)]) == 0
    capsys.readouterr()

    # Concurrent identical resolves across independent subprocesses record exactly one CHECKLIST_RESOLVED.
    import subprocess
    src = str(Path(__file__).resolve().parents[1] / "src")
    proc_env = {**os.environ, "PYTHONPATH": src}
    procs = [
        subprocess.Popen(
            [sys.executable, "-m", "asw.cli", "resolve", *flags, "docs", "--role", "lead",
             "--why", "checked docs", "--evidence", "commit 111"],
            env=proc_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for _ in range(4)
    ]
    for proc in procs:
        out, err = proc.communicate(timeout=30)
        assert proc.returncode == 0, err
        assert json.loads(out)["ok"] is True

    store = LedgerStore(squad)
    resolved_events = [e for e in store.events("m1") if e.event_type is EventType.CHECKLIST_RESOLVED]
    assert len(resolved_events) == 1

    # Sequential identical retry is also idempotent and reports already_resolved=True, event=None.
    assert cli.main(["resolve", *flags, "docs", "--role", "lead",
                     "--why", "checked docs", "--evidence", "commit 111"]) == 0
    retry_out = json.loads(capsys.readouterr().out)
    assert retry_out["ok"] is True and retry_out["already_resolved"] is True and retry_out["event"] is None

    # Contradictory rationale or evidence without --amend is rejected.
    assert cli.main(["resolve", *flags, "docs", "--role", "lead",
                     "--why", "different reason", "--evidence", "commit 222"]) == 2
    assert "already resolved" in json.loads(capsys.readouterr().out)["message"]

    # Explicit --amend records amendment linking to prior seq, and retrying the amendment is idempotent.
    assert cli.main(["resolve", *flags, "docs", "--role", "lead",
                     "--why", "updated reason", "--evidence", "commit 222", "--amend"]) == 0
    amend_out = json.loads(capsys.readouterr().out)
    assert amend_out["event"]["payload"]["amend"] is True
    assert amend_out["event"]["payload"]["amends_seq"] == resolved_events[0].seq

    assert cli.main(["resolve", *flags, "docs", "--role", "lead",
                     "--why", "updated reason", "--evidence", "commit 222", "--amend"]) == 0
    amend_retry = json.loads(capsys.readouterr().out)
    assert amend_retry["already_resolved"] is True and amend_retry["event"] is None


# --- State-changing command idempotency & concurrency -----------------------


def test_concurrent_collect_and_reap_and_start_amend_idempotency(tmp_path, capsys):
    squad = tmp_path / ".agent-swarm"
    flags = ["--squad-dir", str(squad), "--mission-id", "m1"]
    assert cli.main(["start", "o", *flags, "--done", "d", "--check", "docs", "--base", str(tmp_path)]) == 0
    capsys.readouterr()

    # Resolve docs, then repeat start --amend --check docs: must remain resolved and not append duplicate plan!
    assert cli.main(["resolve", *flags, "docs", "--why", "done"]) == 0
    capsys.readouterr()
    store = LedgerStore(squad)
    before_count = len(store.events("m1"))
    assert cli.main(["start", "--amend", *flags, "--check", "docs"]) == 0
    amend_out = json.loads(capsys.readouterr().out)
    assert amend_out["already_applied"] is True and amend_out["event"] is None
    assert len(store.events("m1")) == before_count
    assert mission_state(store.events("m1")).checklist[0]["resolved"] is True

    # Concurrent waiters on the same running worker record exactly one WORKER_COMPLETE and both exit 0.
    pol = build_worker_policy("scout", "codebase_readonly", "anthropic", "claude-sonnet-5-5")
    res_json = json.dumps({"role": "scout", "status": "PASS", "summary": "done", "claims": []})
    script = f"import time; time.sleep(0.2); print({res_json!r})"
    spawn.spawn_worker(store, "m1", pol, "brief", tmp_path, command_override=[sys.executable, "-c", script])

    def wait_and_collect(_):
        return cli.main(["collect", *flags, "scout", "--poll-interval", "0.02"])

    with ThreadPoolExecutor(max_workers=2) as pool:
        codes = list(pool.map(wait_and_collect, range(2)))
    assert codes == [0, 0]
    capsys.readouterr()
    assert sum(1 for e in store.events("m1") if e.event_type is EventType.WORKER_COMPLETE) == 1

    # Sequential and concurrent reap on same worker records one WORKER_REAP.
    assert cli.main(["reap", *flags, "--role", "scout", "--reason", "cleanup"]) == 0
    assert cli.main(["reap", *flags, "--role", "scout", "--reason", "cleanup"]) == 0
    capsys.readouterr()
    assert sum(1 for e in store.events("m1") if e.event_type is EventType.WORKER_REAP) == 1


def test_start_cleans_up_bundle_and_worktree_on_commit_failure(tmp_path, monkeypatch):
    """A real repository and a bundle outside it, so that both exist when the commit fails.

    tests/test_resource_ownership.py covers every other step, interrupts and competing starts.
    """
    repo, squad, bundle = tmp_path / "repo", tmp_path / "squad", tmp_path / "bundle"
    trees = tmp_path / "trees"
    repo.mkdir()
    (repo / "held.txt").write_text("assert True\n")
    for args in (["init", "-q"], ["add", "."],
                 ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "one"]):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    config = tmp_path / "agentswarm.toml"
    config.write_text(f'[runtime]\nworktree_root = "{trees}"\n')
    existed = []
    real = Transaction.append

    def append(self, mission_id, event_type, payload=None, role=None):
        if event_type is EventType.MISSION_PLAN:
            existed.append((bundle / "manifest.json").is_file() and (trees / "m1" / "base" / "held.txt").is_file())
            raise OSError("injected commit failure")
        return real(self, mission_id, event_type, payload, role)

    monkeypatch.setattr(Transaction, "append", append)
    monkeypatch.chdir(repo)
    code = cli.main([
        "start", "o", "--mission-id", "m1", "--squad-dir", str(squad), "--done", "d", "--config", str(config),
        "--held-out", "held.txt", "--bundle-dir", str(bundle),
    ])
    assert code == 2 and existed == [True]
    assert not bundle.exists() and not (trees / "m1" / "base").exists()
    listing = subprocess.run(["git", "worktree", "list"], cwd=repo, check=True, capture_output=True, text=True).stdout
    assert len(listing.splitlines()) == 1
    assert LedgerStore(squad).events() == []


# --- Spend consistency ------------------------------------------------------


def test_spend_consistency_across_all_edge_cases(tmp_path):
    store = LedgerStore.init(tmp_path / ".agent-swarm")
    store.append("m1", EventType.MISSION_INIT)

    # 1. Fail -> complete on launch 1 of role a (token-only, zero cost)
    store.append("m1", EventType.WORKER_SPAWNING, {}, "a")
    store.append("m1", EventType.WORKER_FAIL, {"reason": "r1", "tokens_used": 400, "cost_usd": 0.0}, "a")
    _complete(store, "a", tokens=400, cost=0.0)

    # 2. Complete -> fail on launch 2 of role a (larger failure usage)
    store.append("m1", EventType.WORKER_SPAWNING, {}, "a")
    _complete(store, "a", tokens=100, cost=0.1)
    store.append("m1", EventType.WORKER_FAIL, {"reason": "r2", "tokens_used": 250, "cost_usd": 0.25}, "a")

    # 3. Interleaved role b + orphan completion without launch
    store.append("m1", EventType.WORKER_SPAWNING, {}, "b")
    _complete(store, "b", tokens=300, cost=0.3)
    _complete(store, "c", tokens=50, cost=0.05)

    # 4. Malformed historical spend (negative, NaN, string) does not crash or reduce valid spend
    store.append("m1", EventType.WORKER_FAIL, {"reason": "bad", "tokens_used": -10, "cost_usd": "bad"}, "b")

    events = store.events("m1")
    eff_usd, eff_tok = effective_spend(events)
    raw_usd, raw_tok = raw_spend(events)
    state = mission_state(events)
    audit = audit_ledger(store.db_path, as_of="2026-12-17T12:00:00Z")["missions"][0]["spend"]

    assert eff_usd == pytest.approx(0.6)  # 0.0 + 0.25 + 0.3 + 0.05
    assert eff_tok == 1000  # 400 + 250 + 300 + 50
    assert raw_usd == pytest.approx(0.7)  # 0.1 + 0.25 + 0.3 + 0.05
    assert raw_tok == 1500  # 400 + 400 + 100 + 250 + 300 + 50
    assert sum(w["cost_usd"] for w in state.workers.values()) == pytest.approx(eff_usd)
    assert sum(w["tokens_used"] for w in state.workers.values()) == eff_tok
    assert audit["effective_usd"] == pytest.approx(eff_usd)
    assert audit["effective_tokens"] == eff_tok
    assert audit["raw_usd"] == pytest.approx(raw_usd)
    assert audit["raw_tokens"] == raw_tok
