"""Regressions for ledger review findings."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli
from asw.evidence import claim_coverage
from asw.schema import EventType
from asw.store import LedgerStore

SECRET = "sk-ant-FakeSecretToken1234567890"
MARKER = "[REDACTED_SECRET]"
BASIC_AUTH = "SyntheticPassword42"
WINDOW = ("2026-12-01T00:00:00Z", "2026-12-02T00:00:00Z")


@pytest.fixture
def mission(tmp_path, capsys):
    store = LedgerStore.init(tmp_path / "squad")

    def run(*args, mission_id="m1"):
        code = cli.main([*args, "--squad-dir", str(store.squad_dir), "--mission-id", mission_id])
        return code, json.loads(capsys.readouterr().out)

    assert run("start", "o", "--done", "d", "--base", str(tmp_path), "--check", "review")[0] == 0
    return store, run


def insert(store, kind, payload, role=None):
    with closing(sqlite3.connect(store.db_path)) as db, db:
        db.execute(
            "INSERT INTO events(mission_id,event_type,role,timestamp,payload_json) VALUES(?,?,?,?,?)",
            ("m1", kind.value, role, "2026-12-01T00:00:00Z", json.dumps(payload)),
        )


def result(*claim_ids):
    return {
        "role": "worker", "status": "PASS", "summary": "done",
        "claims": [{"claim_id": name, "verdict": "INCONCLUSIVE", "summary": "s"} for name in claim_ids],
    }


def test_claim_identity_legacy_claim_cannot_credit_another(mission, tmp_path):
    store, run = mission
    insert(store, EventType.WORKER_COMPLETE, {"result": result(SECRET, MARKER)}, "worker")
    artifact = tmp_path / "rows"
    artifact.write_bytes(b"rows")
    code, out = run(
        "verify", "worker", SECRET, "SELECT 1", "--artifact", str(artifact),
        "--artifact-hash", hashlib.sha256(b"rows").hexdigest(), "--t0", WINDOW[0], "--t1", WINDOW[1],
    )
    assert code == 2 and not out["ok"]
    coverage = claim_coverage(store.events("m1"))
    assert coverage["claims_total"] == 2 and coverage["independently_verified"] == 0


@pytest.mark.parametrize("kind,payload,role", [
    (EventType.CLAIM_VERIFIED, {"claim_id": SECRET, "verdict": "NOT_VERIFIED"}, "worker"),
    (EventType.WORKER_COMPLETE, {"result": result(SECRET)}, "worker"),
    (EventType.DECISION, {"what": "recorded"}, SECRET),
])
def test_claim_identity_append_refuses_identifiers(mission, kind, payload, role):
    store, _ = mission
    before = store.events("m1")
    refused = False
    try:
        store.append("m1", kind, payload, role)
    except ValueError:
        refused = True
    assert refused
    assert store.events("m1") == before


def test_claim_identity_collect_refuses_bad_result(mission, tmp_path):
    store, run = mission
    path = tmp_path / "result.json"
    path.write_text(json.dumps(result(SECRET)))
    before = store.events("m1")
    code, out = run("collect", "worker", "--result-file", str(path))
    assert code == 2 and not out["ok"]
    assert store.events("m1") == before


def test_claim_identity_verify_checks_effective_verdict(mission, tmp_path, monkeypatch):
    store, run = mission
    store.append("m1", EventType.WORKER_COMPLETE, {"result": result("claim")}, "worker")
    base, head = tmp_path / "base", tmp_path / "head"
    base.mkdir()
    head.mkdir()
    (head / "ok").touch()
    args = ("verify", "worker", "claim", "test -f ok", "--base-dir", str(base), "--head-dir", str(head))
    assert run(*args)[0] == 0
    monkeypatch.setenv("ASW_TEST_SERVICE_TOKEN", "claim_id")
    code, out = run(*args)
    assert code == 1 and not out["ok"]


@pytest.mark.parametrize("mode", ["start", "amend", "append", "claim link", "role link"])
def test_checklist_identity_refused_before_storage(mission, tmp_path, mode):
    store, run = mission
    rows = [{"id": SECRET, "item": "first"}, {"id": SECRET + "AB", "item": "second"}]
    if mode == "claim link":
        rows = [{"id": "first", "claim_id": SECRET}]
    elif mode == "role link":
        rows = [{"id": "first", "role": SECRET}]
    args = [flag for row in rows for flag in ("--check", json.dumps(row))]
    before = store.events()
    if mode in ("append", "role link"):
        refused = False
        try:
            store.append("m1", EventType.MISSION_PLAN, {"checklist": rows})
        except ValueError:
            refused = True
        assert refused
    else:
        if mode == "start":
            code, _ = run("start", "o", "--done", "d", "--base", str(tmp_path), *args, mission_id="m2")
        else:
            code, _ = run("start", "--amend", *args)
        assert code == 2
    assert store.events() == before


def test_checklist_identity_ambiguous_legacy_id(mission):
    store, run = mission
    insert(store, EventType.MISSION_PLAN, {"checklist": [
        {"id": MARKER, "item": "first"}, {"id": MARKER, "item": "second"},
    ]})
    before = store.events("m1")
    code, out = run("resolve", MARKER, "--why", "reviewed")
    assert code == 2 and "ambig" in out["message"].lower()
    assert store.events("m1") == before
    assert run("status")[0] == 0


@pytest.mark.parametrize("action", ["decide", "resolve", "verify"])
def test_secret_persisted_rejected_input_never_reaches_sqlite(mission, tmp_path, monkeypatch, action):
    store, run = mission
    opaque = "SyntheticOpaqueRole42"
    monkeypatch.setenv("ASW_TEST_SERVICE_TOKEN", opaque)
    if action == "decide":
        secret = SECRET
        code, _ = run("decide", "--role", secret, "--what", "w", "--why", "y", "--evidence", "e", "--result", "r")
    elif action == "resolve":
        secret = opaque
        code, _ = run("resolve", "review", "--role", secret, "--why", "done")
    else:
        secret = BASIC_AUTH
        store.append("m1", EventType.WORKER_COMPLETE, {"result": result("claim")}, "worker")
        artifact = tmp_path / "rows"
        artifact.write_bytes(b"rows")
        code, _ = run("verify", "worker", "claim", f"curl -u bob:{secret} https://example.invalid",
                      "--artifact", str(artifact))
    assert all(secret.encode() not in path.read_bytes() for path in store.squad_dir.glob("ledger.db*"))
    assert code != 0


@pytest.mark.parametrize("pragma", ["application_id", "user_version"])
@pytest.mark.parametrize("entry", ["init", "connect"])
def test_foreign_database_refused_without_mutation(tmp_path, pragma, entry):
    db_path = tmp_path / "ledger.db"
    with closing(sqlite3.connect(db_path)) as db:
        db.execute(f"PRAGMA {pragma}=123")
    before = db_path.read_bytes()
    refused = False
    try:
        if entry == "init":
            LedgerStore.init(tmp_path)
        else:
            with closing(LedgerStore(tmp_path).connect()):
                pass
    except ValueError:
        refused = True
    assert db_path.read_bytes() == before
    assert refused


def test_audit_consistency_bad_plan_budget(mission):
    store, run = mission
    insert(store, EventType.MISSION_PLAN, {"budget": {"unexpected": 1}})
    insert(store, EventType.MISSION_FINISH, {"status": "FINISHED"})
    assert run("status")[0] == 2
    code, audit = run("audit", "--as-of", WINDOW[1])
    assert code == 0 and not audit["ok"]
    assert audit["totals"]["malformed_payload_events"] == 1


def test_audit_consistency_bad_finish_status(mission):
    store, run = mission
    insert(store, EventType.MISSION_FINISH, {"status": "ACTIVE"})
    code, status = run("status")
    assert code == 0 and status["status"] == "FINISHED"
    code, audit = run("audit", "--as-of", WINDOW[1])
    assert code == 0 and not audit["ok"]
    assert audit["totals"]["malformed_payload_events"] == 1
    assert audit["missions"][0]["lifecycle"]["status"] != "FINISHED"
    assert audit["missions"][0]["lifecycle"]["has_finish_event"] is False
    code, finish = run("finish")
    assert code == 0 and finish["ok"] and finish["status"] == "FINISHED"
    assert (store.squad_dir / "m1" / "result.json").is_file()
    assert sum(e.event_type is EventType.MISSION_FINISH for e in store.events("m1")) == 1
