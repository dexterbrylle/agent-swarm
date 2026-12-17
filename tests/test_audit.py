"""``asw audit``: read-only, deterministic, no model, no worker command run, no payload text printed."""

import hashlib
import json
import os
import sqlite3
import subprocess

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli
from asw.audit import audit_ledger, claim_coverage, safe_id
from asw.schema import EventType
from asw.store import LedgerStore

NOW = "2026-12-17T12:00:00Z"
EVIDENCE = {"command": "pytest", "mode": "REPLAY_VERIFIED", "exit_code": 0}


class Clock:
    def __init__(self, start="2026-12-16T00:00:00.000000Z"):
        self.value = start

    def __call__(self):
        return self.value


def claim(cid, verdict="VERIFIED"):
    return {"claim_id": cid, "summary": "SECRET SUMMARY /Users/someone/x a@b.example", "verdict": verdict, "evidence": None}


def complete(store, role, *claims, tokens=0, cost=0.0):
    result = {"role": role, "status": "PASS", "summary": "s", "claims": list(claims), "tokens_used": tokens, "cost_usd": cost}
    store.append("m1", EventType.WORKER_COMPLETE, {"result": result}, role)


@pytest.fixture
def store(tmp_path):
    store = LedgerStore.init(tmp_path / "squad", clock=Clock())
    store.append("m1", EventType.MISSION_INIT, {"objective": "ship /Users/someone/secret", "done_predicate": "d"})
    return store


def fingerprint(directory):
    out = {}
    for path in sorted(directory.rglob("*")):
        if path.is_file():
            info = path.stat()
            out[path.name] = (hashlib.sha256(path.read_bytes()).hexdigest(), info.st_mtime_ns, info.st_mode)
        else:
            out[path.name] = None
    return out


def test_self_reported_is_not_independently_verified(store):
    store.append("m1", EventType.WORKER_SPAWNING, {}, "coder")
    complete(store, "coder", claim("c1"), claim("c2"), claim("c3", "INCONCLUSIVE"), claim("c4", "NOT_VERIFIED"))
    store.append("m1", EventType.CLAIM_VERIFIED, {"claim_id": "c1", "verdict": "VERIFIED", "evidence": EVIDENCE}, "coder")
    cov = claim_coverage(store.events("m1"))
    assert (cov["claims_total"], cov["independently_verified"], cov["self_reported_verified"],
            cov["inconclusive"], cov["not_verified"]) == (4, 1, 1, 1, 1)
    assert cov["independent_coverage_pct"] == 25.0
    assert {(u["claim_id"], u["verdict"]) for u in cov["unresolved"]} == {("c3", "INCONCLUSIVE"), ("c4", "NOT_VERIFIED")}


def test_a_verified_row_without_evidence_and_a_later_completion_do_not_count(store):
    complete(store, "coder", claim("c1"), claim("c2"))
    store.append("m1", EventType.CLAIM_VERIFIED, {"claim_id": "c1", "verdict": "VERIFIED"}, "coder")  # no evidence
    store.append("m1", EventType.CLAIM_VERIFIED, {"claim_id": "c2", "verdict": "VERIFIED", "evidence": EVIDENCE}, "coder")
    assert claim_coverage(store.events("m1"))["independently_verified"] == 1
    complete(store, "coder", claim("c2"))  # the worker re-completes: the old replay is about an older claim
    cov = claim_coverage(store.events("m1"))
    # That result no longer reports c1, so c1 is gone with the rest of the earlier set.
    assert (cov["independently_verified"], cov["self_reported_verified"], cov["claims_total"]) == (0, 1, 1)


def test_audit_reads_a_legacy_ledger_without_touching_it(tmp_path):
    squad = tmp_path / "legacy"
    squad.mkdir()
    db = squad / "ledger.db"
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""CREATE TABLE events (seq INTEGER PRIMARY KEY AUTOINCREMENT, mission_id TEXT NOT NULL,
        event_type TEXT NOT NULL, role TEXT, timestamp TEXT NOT NULL, payload_json TEXT NOT NULL)""")
    conn.execute("INSERT INTO events (mission_id,event_type,role,timestamp,payload_json) VALUES "
                 "('old','mission_init',NULL,'2026-12-01T00:00:00Z','{}')")
    conn.commit()
    conn.close()
    before = fingerprint(squad)
    report = audit_ledger(db, as_of=NOW)
    assert fingerprint(squad) == before  # same files, bytes, mtimes and modes: no -shm, no new index
    with sqlite3.connect(db) as check:
        assert check.execute("SELECT name FROM sqlite_master WHERE name='events_init'").fetchone() is None
    assert report["missions"][0]["lifecycle"]["status"] == "ABANDONED"


def test_audit_includes_uncheckpointed_wal_rows(store):
    conn = sqlite3.connect(store.db_path)  # keep a reader open so the WAL is not folded away
    conn.execute("SELECT 1 FROM events").fetchall()
    complete(store, "coder", claim("c1"))
    assert audit_ledger(store.db_path, as_of=NOW)["totals"]["claims"] == 1
    conn.close()


def test_output_is_deterministic_and_echoes_as_of(store):
    complete(store, "coder", claim("c1"))
    first = json.dumps(audit_ledger(store.db_path, as_of=NOW), sort_keys=True)
    assert first == json.dumps(audit_ledger(store.db_path, as_of=NOW), sort_keys=True)
    assert json.loads(first)["as_of"] == NOW


def test_lifecycle_classes_follow_the_as_of_time(store):
    last = "2026-12-16T00:00:00Z"
    for as_of, expected in (("2026-12-16T05:00:00Z", "ACTIVE"), ("2026-12-17T12:00:00Z", "STALE"),
                            ("2026-12-30T00:00:00Z", "ABANDONED")):
        assert audit_ledger(store.db_path, as_of=as_of)["missions"][0]["lifecycle"]["status"] == expected, last
    store.append("m1", EventType.MISSION_FINISH, {"status": "FINISHED"})
    life = audit_ledger(store.db_path, as_of="2026-12-30T00:00:00Z")["missions"][0]["lifecycle"]
    assert life["status"] == "FINISHED" and life["has_finish_event"]


def test_report_never_contains_payload_text_paths_or_addresses(store):
    complete(store, "coder", claim("c1"), claim("weird id /Users/x/y a@b.example", "INCONCLUSIVE"))
    store.append("m1", EventType.CHECKLIST_RESOLVED, {"item_id": "docs", "why": "see /Users/someone/notes", "evidence": "a@b.example"})
    store.append("m1", EventType.DECISION, {"what": "SECRET SUMMARY", "why": "x"}, "lead")
    text = json.dumps(audit_ledger(store.db_path, as_of=NOW))
    for banned in ("SECRET", "someone", "/Users", "a@b", "ship"):
        assert banned not in text
    assert "h:" in text  # the unsafe claim id became a short hash


def test_ids_are_always_pseudonymized_deterministically():
    assert safe_id("c1").startswith("h:") and safe_id("c1") != "c1"
    assert safe_id("jane.doe").startswith("h:") and "jane" not in safe_id("jane.doe")
    assert safe_id("a b") == safe_id("a b") and safe_id("a b") != safe_id("a c")
    assert safe_id("c1", scope_key=b"k1") != safe_id("c1", scope_key=b"k2")


def test_unknown_event_types_are_counted_not_fatal(store):
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("INSERT INTO events (mission_id,event_type,role,timestamp,payload_json) "
                     "VALUES ('m1','from_the_future',NULL,'2026-12-16T00:00:00Z','{}')")
    assert audit_ledger(store.db_path, as_of=NOW)["missions"][0]["unreadable_events"] == 1


def test_audit_runs_nothing(store, monkeypatch):
    complete(store, "coder", claim("c1"))
    def forbidden(*a, **k):
        raise AssertionError("audit must not start a process")
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(os, "system", forbidden)
    assert audit_ledger(store.db_path, as_of=NOW)["read_only"] is True


def test_raw_spend_double_count_is_reported_and_effective_is_not(store):
    store.append("m1", EventType.WORKER_SPAWNING, {}, "coder")
    store.append("m1", EventType.WORKER_FAIL, {"reason": "x", "tokens_used": 10, "cost_usd": 0.5}, "coder")
    complete(store, "coder", tokens=10, cost=0.5)
    spend = audit_ledger(store.db_path, as_of=NOW)["missions"][0]["spend"]
    assert (spend["raw_usd"], spend["effective_usd"]) == (1.0, 0.5)
    codes = {f["code"] for f in audit_ledger(store.db_path, as_of=NOW)["findings"]}
    assert "RAW_SPEND_DOUBLE_COUNTS" in codes


def test_manual_resolution_rationale_is_counted(store):
    store.append("m1", EventType.CHECKLIST_RESOLVED, {"item_id": "a", "resolved_by": None})
    store.append("m1", EventType.CHECKLIST_RESOLVED, {"item_id": "b", "why": "read it", "evidence": "commit 1"})
    checklist = audit_ledger(store.db_path, as_of=NOW)["missions"][0]["checklist"]
    assert checklist == {
        "manual_resolutions": 2,
        "with_rationale": 1,
        "without_rationale": 1,
        "with_evidence": 1,
        "without_evidence": 1,
    }


def test_cli_audit_json_and_exit_codes(store, capsys):
    complete(store, "coder", claim("c1", "INCONCLUSIVE"))
    flags = ["audit", "--squad-dir", str(store.squad_dir), "--as-of", NOW]
    assert cli.main(flags) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["totals"]["inconclusive"] == 1 and out["findings"]
    assert cli.main([*flags, "--fail-on-findings"]) == 1
    capsys.readouterr()
    assert cli.main(["audit", "--squad-dir", str(store.squad_dir / "nope"), "--as-of", NOW]) == 2


def test_status_and_finish_report_evidence_coverage(tmp_path, capsys):
    flags = ["--mission-id", "m1", "--squad-dir", str(tmp_path / "squad")]
    assert cli.main(["start", "o", *flags, "--done", "d", "--base", str(tmp_path)]) == 0
    capsys.readouterr()
    assert cli.main(["status", *flags]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["evidence_coverage"]["claims_total"] == 0 and status["mission_id"] == "m1"
    assert cli.main(["finish", *flags]) == 0
    finished = json.loads(capsys.readouterr().out)
    assert finished["evidence_coverage"]["independent_coverage_pct"] is None
    events = LedgerStore(tmp_path / "squad").events("m1")
    assert "evidence_coverage" in events[-1].payload
    squad = tmp_path / "squad"
    result = json.loads((squad / "m1" / "result.json").read_text())
    assert result["evidence_coverage"]["claims_total"] == 0 and result["mission_id"] == "m1"
    assert "## Evidence coverage" in (squad / "m1" / "resume.md").read_text()
