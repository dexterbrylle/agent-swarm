"""``asw resolve``, plan amendments, the fold and G2 share one idea of what is resolved."""

from __future__ import annotations

import json
import random
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli
from asw.schema import EventType
from asw.store import LedgerStore, checklist_history


@pytest.fixture
def mission(tmp_path, capsys):
    flags = ["--mission-id", "m1", "--squad-dir", str(tmp_path / "squad")]
    assert cli.main(["start", "o", *flags, "--done", "d", "--base", str(tmp_path), "--check", "docs"]) == 0
    capsys.readouterr()
    return LedgerStore(tmp_path / "squad"), flags, lambda *argv: run(capsys, *argv)


def run(capsys, *argv):
    code = cli.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


def rows(store):
    return {row["id"]: row["resolved"] for row in cli.mission_state(store.events("m1")).checklist}


def g2(store):
    return cli.evaluate_gates(cli.mission_state(store.events("m1")))["G2"]["passed"]


def amend(flags, *checks, replace=False):
    return ["start", "--amend", *flags, *(["--replace-checklist"] if replace else []),
            *(part for check in checks for part in ("--check", check))]


def resolve(flags, item, why="read it", *extra):
    return ["resolve", *flags, item, "--why", why, *extra]


def test_adding_an_item_keeps_the_others_resolved(mission):
    store, flags, asw = mission
    assert asw(*resolve(flags, "docs"))[0] == 0
    assert asw(*amend(flags, "docs", "tests"))[0] == 0
    assert rows(store) == {"docs": True, "tests": False}
    code, out = asw(*resolve(flags, "docs"))  # a retry of the first resolve
    assert code == 0 and out["already_resolved"] and out["event"] is None
    assert asw(*resolve(flags, "tests"))[1]["already_resolved"] is False
    assert rows(store) == {"docs": True, "tests": True} and g2(store)


@pytest.mark.parametrize("between", [
    ["tests"],  # removed, then added again
    ['{"id": "docs", "item": "different text"}'],
    ["docs=c9"],
    ['{"id": "docs", "item": "docs", "required": false}'],
], ids=["removed", "text", "claim", "required"])
def test_a_changed_requirement_needs_a_new_resolution(mission, between):
    store, flags, asw = mission
    assert asw(*resolve(flags, "docs"))[0] == 0
    assert asw(*amend(flags, *between, replace=True))[0] == 0
    assert rows(store).get("docs") in (None, False)
    assert asw(*amend(flags, "docs", replace=True))[0] == 0
    assert rows(store) == {"docs": False} and not g2(store)
    code, out = asw(*resolve(flags, "docs"))  # the same words as before, for a new requirement
    assert code == 0 and out["already_resolved"] is False and out["event"] is not None
    assert rows(store) == {"docs": True} and g2(store)
    assert asw(*resolve(flags, "docs"))[1]["already_resolved"] is True


def test_changing_the_claim_association(mission):
    store, flags, asw = mission
    evidence = {"command": "pytest", "mode": "REPLAY_VERIFIED", "exit_code": 0}
    claims = [{"claim_id": c, "summary": "s", "verdict": "VERIFIED"} for c in ("a", "b")]
    assert asw(*amend(flags, "fix=a", replace=True))[0] == 0
    store.append("m1", EventType.WORKER_COMPLETE, {"result": {
        "role": "coder", "status": "PASS", "summary": "s", "claims": claims}}, "coder")
    store.append("m1", EventType.CLAIM_VERIFIED, {"claim_id": "a", "verdict": "VERIFIED", "evidence": evidence}, "coder")
    assert rows(store) == {"fix": True}
    before = store.events("m1")
    code, out = asw(*amend(flags, "fix=b"))
    assert code != 0 and "fix" in out["message"] and "--replace-checklist" in out["message"]
    assert store.events("m1") == before
    assert asw(*amend(flags, "fix=b", replace=True))[0] == 0
    assert rows(store) == {"fix": False} and not g2(store)
    store.append("m1", EventType.CLAIM_VERIFIED, {"claim_id": "b", "verdict": "VERIFIED", "evidence": evidence}, "coder")
    assert rows(store) == {"fix": True}


def test_repeated_amendments_change_nothing(mission):
    store, flags, asw = mission
    assert asw(*resolve(flags, "docs"))[0] == 0
    assert asw(*amend(flags, "docs", "tests"))[1]["event"] is not None
    count = len(store.events("m1"))
    for _ in range(2):
        code, out = asw(*amend(flags, "docs", "tests"))
        assert code == 0 and out["already_applied"] is True
    assert len(store.events("m1")) == count and rows(store) == {"docs": True, "tests": False}


def test_a_resolution_is_amended_within_its_generation_only(mission):
    store, flags, asw = mission
    _, first = asw(*resolve(flags, "docs", "one", "--evidence", "commit 1"))
    assert asw(*resolve(flags, "docs", "two"))[0] == 2  # needs --amend
    _, second = asw(*resolve(flags, "docs", "two", "--amend"))
    assert second["event"]["payload"]["amends_seq"] == first["event"]["seq"]
    assert asw(*resolve(flags, "docs", "two", "--amend"))[1]["already_resolved"] is True
    _, third = asw(*resolve(flags, "docs", "one", "--amend", "--evidence", "commit 1"))  # back again is a change
    assert third["event"]["payload"]["amends_seq"] == second["event"]["seq"]
    # The history keeps all three; a new generation starts without any of them.
    assert asw(*amend(flags, "other", replace=True))[0] == 0 and asw(*amend(flags, "docs", replace=True))[0] == 0
    _, fresh = asw(*resolve(flags, "docs", "one", "--evidence", "commit 1"))
    assert "amends_seq" not in fresh["event"]["payload"]
    assert sum(e.event_type is EventType.CHECKLIST_RESOLVED for e in store.events("m1")) == 4


def test_concurrent_resolve_and_amend(mission, monkeypatch):
    """Either order is fine; what resolve reports must match the row it leaves behind."""
    store, flags, _ = mission
    for round_ in range(8):
        ready, checks = Barrier(2), ["docs", f"extra-{round_}"]

        def go(argv):
            ready.wait(timeout=10)
            return cli.main(argv)

        with ThreadPoolExecutor(max_workers=2) as pool:
            codes = list(pool.map(go, (resolve(flags, "docs", f"why {round_}", "--amend"),
                                       amend(flags, *checks, replace=True))))
        assert codes == [0, 0] and rows(store) == {"docs": True, f"extra-{round_}": False}


@pytest.mark.parametrize("seed", range(12))
def test_success_always_means_the_row_is_resolved(mission, seed):
    """Random amendments and resolutions: a zero exit and G2 never disagree."""
    store, flags, asw = mission
    rng = random.Random(seed)
    variants = ["docs", "docs=c1", '{"id": "docs", "item": "other"}', "tests", "tests=c1", "api"]
    for _ in range(14):
        if rng.random() < 0.5:
            picked = {v.split("=")[0] if v[0] != "{" else "docs": v for v in rng.sample(variants, rng.randint(1, 4))}
            replace = rng.random() < 0.5
            before = store.events("m1")
            current = {row["id"]: row for row in cli.mission_state(before).checklist}
            conflicts = [row["id"] for row in cli.checklist_rows(list(picked.values()))
                         if current.get(row["id"], {}).get("resolved")
                         and any(current[row["id"]].get(key) != row.get(key) for key in ("item", "claim_id"))]
            code, out = asw(*amend(flags, *picked.values(), replace=replace))
            if conflicts and not replace:
                assert code != 0 and "--replace-checklist" in out["message"]
                assert any(item in out["message"] for item in conflicts)
                assert store.events("m1") == before
            else:
                assert code == 0
        else:
            item = rng.choice(list(rows(store)))
            extra = ["--amend"] if rng.random() < 0.6 else []
            before = rows(store)[item]
            code, out = asw(*resolve(flags, item, rng.choice(["x", "y"]), *extra))
            if code == 0:
                assert rows(store)[item] is True and out["already_resolved"] is (out["event"] is None)
                assert before or out["event"] is not None  # never "already" for an open row
            else:
                assert before is True and not extra
        current = rows(store)
        assert g2(store) is all(current.values())
        standing = checklist_history(store.events("m1"))
        assert {item for item in current if standing.manual_resolution(item)} == {i for i, ok in current.items() if ok}


def test_amend_adds_rows_and_keeps_the_others(mission):
    """Issue #4: ``--amend --check`` never drops a planned row, resolved or not."""
    store, flags, asw = mission
    assert asw(*amend(flags, "A=first", "B=second", replace=True))[0] == 0
    assert asw(*resolve(flags, "A"))[0] == 0
    assert asw(*amend(flags, "C=third"))[0] == 0
    assert rows(store) == {"A": True, "B": False, "C": False}
    assert [row["id"] for row in cli.mission_state(store.events("m1")).checklist] == ["A", "B", "C"]
    code, out = asw(*resolve(flags, "A"))
    assert code == 0 and out["already_resolved"] is True


def test_amend_carries_forward_legacy_plan_fields(mission):
    store, flags, asw = mission
    legacy = {"id": "legacy", "item": "legacy", "role": "reviewer", "resolved": True}
    store.append("m1", EventType.MISSION_PLAN, {"checklist": [legacy]})

    code, out = asw(*amend(flags, "tests"))
    assert code == 0
    carried = out["event"]["payload"]["checklist"][0]
    assert carried["role"] == "reviewer" and carried["resolved"] is True
    assert rows(store) == {"legacy": True, "tests": False}
    assert asw(*amend(flags, "tests"))[1]["already_applied"] is True


def test_amend_rejects_ambiguous_historical_checklist(mission):
    store, flags, asw = mission
    duplicate = [{"id": "docs", "item": "required docs"},
                 {"id": "docs", "item": "optional docs", "required": False}]
    store.append("m1", EventType.MISSION_PLAN, {"checklist": duplicate})
    before = store.events("m1")
    assert not g2(store)

    code, out = asw(*amend(flags, '{"id": "notes", "item": "notes", "required": false}'))
    assert code == 2 and "Ambiguous checklist id" in out["message"]
    assert store.events("m1") == before and not g2(store)
    assert asw(*amend(flags, "docs", replace=True))[0] == 0


def test_amend_updates_a_row_in_place(mission):
    store, flags, asw = mission
    assert asw(*amend(flags, "tests", "api"))[0] == 0
    assert asw(*resolve(flags, "tests"))[0] == 0
    assert asw(*amend(flags, '{"id": "docs", "item": "new text"}'))[0] == 0
    planned = cli.mission_state(store.events("m1")).checklist
    assert [(row["id"], row["item"]) for row in planned] == [("docs", "new text"), ("tests", "tests"), ("api", "api")]
    assert rows(store) == {"docs": False, "tests": True, "api": False}


def test_replace_checklist_needs_amend_and_rows(mission, tmp_path):
    store, flags, asw = mission
    code, out = asw("start", "o", "--mission-id", "m2", "--squad-dir", str(tmp_path / "squad"), "--done", "d",
                    "--replace-checklist", "--check", "x")
    assert code == 2 and "--replace-checklist needs --amend" in out["message"]
    code, out = asw("start", "--amend", *flags, "--replace-checklist", "--max-usd", "5")
    assert code == 2 and "--replace-checklist needs --check" in out["message"]
    assert rows(store) == {"docs": False}


def test_concurrent_amends_keep_every_row(mission):
    store, flags, _ = mission
    for round_ in range(6):
        ready = Barrier(2)

        def go(argv):
            ready.wait(timeout=10)
            return cli.main(argv)

        with ThreadPoolExecutor(max_workers=2) as pool:
            codes = list(pool.map(go, (amend(flags, f"a-{round_}"), amend(flags, f"b-{round_}"))))
        assert codes == [0, 0]
    assert set(rows(store)) == {"docs", *(f"{side}-{n}" for side in "ab" for n in range(6))}
