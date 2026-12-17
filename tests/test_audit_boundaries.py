"""Audit coverage when historical ledger rows are malformed or predate current writers."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli
from asw.audit import audit_ledger
from asw.schema import EventType
from asw.store import LedgerStore

AS_OF = "2027-01-02T00:00:00Z"
TIMESTAMP = "2026-12-16T00:00:00Z"
MARKER = "synthetic-unreadable-marker"


def start(store, mission):
    store.append(mission, EventType.MISSION_INIT, {"objective": "check audit", "done_predicate": "reported"})


def finish(store, mission):
    store.append(mission, EventType.MISSION_FINISH, {"status": "FINISHED"})


def audit_cli(store, capsys, *args):
    code = cli.main(["audit", "--squad-dir", str(store.db_path.parent), "--as-of", AS_OF, *args])
    output = capsys.readouterr()
    assert MARKER not in output.out and MARKER not in output.err
    return code, json.loads(output.out)


def test_fold_refusal_is_a_malformed_event(tmp_path, capsys):
    store = LedgerStore.init(tmp_path / "squad")
    start(store, "damaged")
    store.append("damaged", EventType.MISSION_PLAN, {"cross_vendor_pairs": {"invalid": "pair"}})
    finish(store, "damaged")
    start(store, "healthy")
    finish(store, "healthy")

    code = cli.main(["status", "--mission-id", "damaged", "--squad-dir", str(store.db_path.parent)])
    status = json.loads(capsys.readouterr().out)
    assert code != 0 and "cross_vendor_pairs" in status["message"]
    code, report = audit_cli(store, capsys, "--fail-on-findings")
    damaged, healthy = report["missions"]
    assert (damaged["malformed_payload_events"], healthy["malformed_payload_events"]) == (1, 0)
    assert report["totals"]["malformed_payload_events"] == 1
    assert report["ok"] is False and code != 0
    assert healthy["events"] == 2 and healthy["lifecycle"]["status"] == "FINISHED"
    findings = report["findings"]
    assert [(f["code"], f["count"], f["missions"]) for f in findings] == [
        ("MALFORMED_HISTORICAL_DATA", 1, [damaged["mission_id"]]),
    ]


@pytest.mark.parametrize("column", ["payload_json", "role", "timestamp"])
def test_non_utf8_in_one_column_isolates_only_that_row(tmp_path, capsys, column):
    store = LedgerStore.init(tmp_path / "squad")
    start(store, "damaged")
    # CAST stores malformed TEXT rather than a BLOB, so SQLite's text decoding path is exercised.
    values = {"role": "coder", "timestamp": TIMESTAMP, "payload_json": '{"cost_usd": 1}'}
    values[column] = MARKER.encode("ascii") + b"\xff"
    with closing(sqlite3.connect(store.db_path)) as conn, conn:
        conn.execute(
            "INSERT INTO events (mission_id, event_type, role, timestamp, payload_json) "
            "VALUES ('damaged', 'worker_fail', CAST(? AS TEXT), CAST(? AS TEXT), CAST(? AS TEXT))",
            tuple(values.values()),
        )
    finish(store, "damaged")
    start(store, "healthy")
    finish(store, "healthy")

    code, report = audit_cli(store, capsys)
    assert code == 0
    assert report["ok"] is False and report["totals"]["unreadable_events"] == 1
    damaged, healthy = report["missions"]
    assert (damaged["unreadable_events"], healthy["unreadable_events"]) == (1, 0)
    assert (damaged["events"], healthy["events"]) == (2, 2)
    assert all(mission["lifecycle"]["status"] == "FINISHED" for mission in (damaged, healthy))
    assert damaged["launches"]["failed"] == 0
    assert [finding["code"] for finding in report["findings"]] == ["UNREADABLE_EVENTS"]


@pytest.mark.parametrize("row", ["text requirement", {"item": "item-only requirement"}], ids=["text", "item-only"])
def test_early_checklist_rows_are_healthy(tmp_path, row):
    store = LedgerStore.init(tmp_path / "squad")
    start(store, "early")
    store.append("early", EventType.MISSION_PLAN, {"checklist": [row]})
    finish(store, "early")

    report = audit_ledger(store.db_path, as_of=AS_OF)
    assert report["ok"] is True
    assert report["totals"]["malformed_payload_events"] == 0
    assert report["totals"]["events"] == 3
    assert report["findings"] == []


def test_duplicate_finish_is_one_finding_for_only_the_affected_mission(tmp_path):
    store = LedgerStore.init(tmp_path / "squad")
    start(store, "duplicate")
    finish(store, "duplicate")
    finish(store, "duplicate")
    start(store, "single")
    finish(store, "single")

    report = audit_ledger(store.db_path, as_of=AS_OF)
    assert report["ok"] is True
    assert report["totals"]["events"] == 5
    duplicate, single = report["missions"]
    assert (duplicate["events"], single["events"]) == (3, 2)
    assert all(mission["lifecycle"]["status"] == "FINISHED" for mission in (duplicate, single))
    findings = report["findings"]
    assert [finding["code"] for finding in findings] == ["DUPLICATE_FINISH_EVENTS"]
    assert findings[0]["count"] == 1
    assert findings[0]["missions"] == [duplicate["mission_id"]]
    assert findings[0]["next_step"].strip()
