"""Batch verification scales by ledger snapshots and publishes evidence atomically."""

import hashlib
import json
from datetime import datetime, timezone

import pytest

from asw import cli, store as ledger
from asw.schema import EventType
from asw.store import LedgerStore
from asw.verify import evaluate_g4_evidence, replayed_claims


@pytest.fixture
def batch(tmp_path):
    store = LedgerStore.init(tmp_path)
    store.append("m", EventType.MISSION_INIT)
    artifact = tmp_path / "rows"
    artifact.write_bytes(b"rows")
    argv = ["verify", "--squad-dir", str(tmp_path), "--mission-id", "m",
            "--artifact-hash", hashlib.sha256(artifact.read_bytes()).hexdigest(),
            "--t0", "2025-01-01T00:00:00Z", "--t1", "2025-01-02T00:00:00Z"]
    for role in ("bob", "alice"):
        claims = [{"claim_id": str(i), "summary": "rows", "verdict": "INCONCLUSIVE"} for i in range(8)]
        store.append("m", EventType.WORKER_COMPLETE, {
            "result": {"role": role, "status": "PASS", "summary": "query", "claims": claims},
        }, role=role)
        for claim in reversed(claims):
            argv.extend(["--claim", json.dumps({"role": role, "claim_id": claim["claim_id"],
                                               "command": "SELECT 1", "artifact": str(artifact)})])
    return store, argv


def test_batch_folds_a_constant_number_of_snapshots(batch, monkeypatch):
    store, argv = batch
    original = cli.mission_state
    folds = []

    def count(events):
        folds.append(len(events))
        return original(events)

    monkeypatch.setattr(cli, "mission_state", count)
    assert cli.main(argv) == 0
    assert len(folds) <= 3  # initial, fresh after replay, validate the entire batch
    events = [e for e in store.events("m") if e.event_type is EventType.CLAIM_VERIFIED]
    assert [(e.role, e.payload["claim_id"]) for e in events] == [
        (role, str(i)) for role in ("bob", "alice") for i in reversed(range(8))
    ]


def test_batch_records_verified_artifact_evidence_for_g4(batch):
    store, argv = batch
    assert cli.main(argv) == 0
    events = store.events("m")
    state = cli.mission_state(events)
    assert evaluate_g4_evidence(state, replayed=replayed_claims(events))["passed"]


def test_replaced_claim_invalidates_the_whole_batch(batch, monkeypatch, capsys):
    store, argv = batch
    original = cli.replay_claims_parallel

    def replace(*args, **kwargs):
        results = original(*args, **kwargs)
        store.append("m", EventType.WORKER_COMPLETE, {"result": {
            "role": "alice", "status": "PASS", "summary": "updated",
            "claims": [{"claim_id": "0", "summary": "changed", "verdict": "INCONCLUSIVE"}],
        }}, role="alice")
        return results

    monkeypatch.setattr(cli, "replay_claims_parallel", replace)
    assert cli.main(argv) == 2
    assert "alice:0 changed during replay" in capsys.readouterr().out
    assert not any(e.event_type is EventType.CLAIM_VERIFIED for e in store.events("m"))


def test_code_batch_checks_each_revision_once_before_and_once_after_replay(batch, tmp_path, monkeypatch):
    store, _ = batch
    base, head = tmp_path / "base", tmp_path / "head"
    base.mkdir()
    head.mkdir()
    (head / "fixed").touch()
    calls = []
    def revision(path):
        calls.append(path)
        return path.name

    monkeypatch.setattr(cli, "git_head", revision)
    claims = [(role, str(i)) for role in ("bob", "alice") for i in range(2)]
    argv = ["verify", "--squad-dir", str(tmp_path), "--mission-id", "m",
            "--base-dir", str(base), "--head-dir", str(head)]
    for role, claim_id in claims:
        argv.extend(["--claim", f"{role}:{claim_id}:test -f fixed"])
    for _ in range(2):
        calls.clear()
        assert cli.main(argv) == 0
        assert len(calls) <= 4
    events = [event for event in store.events("m") if event.event_type is EventType.CLAIM_VERIFIED]
    assert [(event.role, event.payload["claim_id"]) for event in events] == claims * 2
    for event in events:
        assert event.payload["evidence"]["base_sha"] == "base"
        assert event.payload["evidence"]["head_sha"] == "head"


def test_revision_change_during_replay_records_nothing(batch, tmp_path, monkeypatch):
    store, _ = batch
    base, head = tmp_path / "base", tmp_path / "head"
    base.mkdir()
    head.mkdir()
    (head / "fixed").touch()
    revisions = {base: "before", head: "before"}
    original = cli.replay_claims_parallel

    monkeypatch.setattr(cli, "git_head", lambda path: revisions[path])

    def replay(*args, **kwargs):
        result = original(*args, **kwargs)
        revisions[head] = "after"
        return result

    monkeypatch.setattr(cli, "replay_claims_parallel", replay)
    argv = ["verify", "--squad-dir", str(tmp_path), "--mission-id", "m",
            "--base-dir", str(base), "--head-dir", str(head),
            "--claim", "bob:0:test -f fixed"]
    assert cli.main(argv) == 2
    assert not any(e.event_type is EventType.CLAIM_VERIFIED for e in store.events("m"))


@pytest.mark.parametrize("micros", [0, 1, 123456])
def test_ledger_timestamp_always_includes_six_utc_fractional_digits(monkeypatch, micros):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz is timezone.utc
            return cls(2026, 1, 2, 3, 4, 5, micros, tzinfo=tz)

    monkeypatch.setattr(ledger, "datetime", Clock)
    assert ledger.utc_now() == f"2026-01-02T03:04:05.{micros:06d}Z"
