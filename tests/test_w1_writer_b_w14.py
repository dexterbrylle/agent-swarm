"""W1.4: Gate G2 checklist rows can be resolved from the CLI."""

from __future__ import annotations

import json

import pytest

from asw.cli import main
from asw.schema import EventType
from asw.store import LedgerStore, fold_events, unfilled_checklist


@pytest.fixture
def squad(tmp_path, capsys):
    path = str(tmp_path / ".squad")
    assert main(["init", "--squad-dir", path, "--mission-id", "m1", "--objective", "o", "--done", "d"]) == 0
    capsys.readouterr()
    return path


def run(capsys, squad, command, *args):
    code = main([command, "--squad-dir", squad, "--mission-id", "m1", *args])
    return code, json.loads(capsys.readouterr().out)


def plan(capsys, squad, *rows):
    return run(capsys, squad, "plan", *(part for row in rows for part in ("--checklist", row)))


def verdict(squad, claim_id, value, role="w"):
    LedgerStore(squad).append("m1", EventType.CLAIM_VERIFIED, {"claim_id": claim_id, "verdict": value}, role)


def open_ids(squad):
    return [row["id"] for row in unfilled_checklist(fold_events(LedgerStore(squad).events("m1")))]


def test_plan_assigns_ids_and_links(squad, capsys):
    assert plan(capsys, squad, "first", "W1.4=a = b", "has space=x", "empty=")[0] == 0
    code, out = run(capsys, squad, "checklist")
    assert code == 0
    assert out["checklist"] == [
        {"id": "c1", "item": "first", "required": True},
        {"id": "W1.4", "item": "a = b", "required": True, "claim_id": "W1.4"},
        {"id": "c2", "item": "has space=x", "required": True},
        {"id": "c3", "item": "empty=", "required": True},
    ]
    assert out["unfilled"] == out["checklist"]


def test_duplicate_ids_are_rejected(squad, capsys):
    code, out = plan(capsys, squad, "first", "c1=other")
    assert (code, out["ok"]) == (2, False)


def test_manual_resolve_and_unknown_id(squad, capsys):
    plan(capsys, squad, "first", "second")
    code, out = run(capsys, squad, "checklist", "--resolve", "c1")
    assert code == 0 and [row["id"] for row in out["unfilled"]] == ["c2"]
    assert open_ids(squad) == ["c2"]

    before = len(LedgerStore(squad).events("m1"))
    code, out = run(capsys, squad, "checklist", "--resolve", "nope")
    assert (code, out["ok"]) == (2, False)
    assert len(LedgerStore(squad).events("m1")) == before


def test_verdicts_resolve_and_reopen_linked_rows(squad, capsys):
    plan(capsys, squad, "A=a holds", "plain")
    verdict(squad, "A", "INCONCLUSIVE")
    assert open_ids(squad) == ["A", "c1"]
    verdict(squad, "A", "VERIFIED")
    assert open_ids(squad) == ["c1"]
    verdict(squad, "A", "NOT_VERIFIED")
    assert open_ids(squad) == ["A", "c1"]
    events = LedgerStore(squad).events("m1")
    assert fold_events(events) == fold_events(list(reversed(events)))


def test_verdict_recorded_before_the_plan_still_applies(squad, capsys):
    verdict(squad, "A", "VERIFIED")
    plan(capsys, squad, "A=a holds")
    assert open_ids(squad) == []


def test_asw_verify_resolves_the_row_and_g2_passes(squad, capsys, tmp_path):
    plan(capsys, squad, "A=marker exists")
    result = tmp_path / "result.json"
    result.write_text(json.dumps({
        "role": "w", "status": "PASS", "summary": "s",
        "claims": [{"claim_id": "A", "summary": "s", "verdict": "VERIFIED", "evidence": None}],
    }))
    assert run(capsys, squad, "complete", "--role", "w", "--result-file", str(result))[0] == 0
    assert open_ids(squad) == ["A"]  # a self-reported verdict resolves nothing

    base, head = tmp_path / "base", tmp_path / "head"
    base.mkdir()
    head.mkdir()
    (head / "marker").write_text("x")
    code, _ = run(capsys, squad, "verify", "--role", "w", "--claim-id", "A", "--command", "test -f marker",
                  "--base-dir", str(base), "--head-dir", str(head))
    assert code == 0 and open_ids(squad) == []
    code, out = run(capsys, squad, "finish")
    assert code == 0 and out["gate_results"]["G2"]["passed"]

    code, out = run(capsys, squad, "checklist", "--resolve", "A")
    assert (code, out["ok"]) == (2, False)  # finished missions are closed
