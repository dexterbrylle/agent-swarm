"""CLI regressions for checklist resolution and recording replay evidence."""

from __future__ import annotations

import hashlib
import json
import subprocess

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli
from asw.redact import REDACTED_SECRET
from asw.schema import EventType
from asw.store import LedgerStore

MISSION = "boundary"
WINDOW = ("2026-12-16T00:00:00Z", "2026-12-17T00:00:00Z")


@pytest.fixture
def mission(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "agentswarm.toml").write_text("[env]\n", encoding="utf-8")
    squad = tmp_path / "squad"
    store = LedgerStore.init(squad)
    store.append(MISSION, EventType.MISSION_INIT, {"objective": "check boundaries", "done_predicate": "checked"})

    def run(command, *args):
        code = cli.main([command, "--squad-dir", str(squad), "--mission-id", MISSION, *args])
        return code, json.loads(capsys.readouterr().out)

    return store, run


def complete(store, *claims):
    store.append(MISSION, EventType.WORKER_COMPLETE, {"result": {
        "role": "coder", "status": "PASS", "summary": "done",
        "claims": [{"claim_id": claim, "summary": claim, "verdict": "VERIFIED"} for claim in claims],
    }}, "coder")


def artifact_args(tmp_path):
    artifact = tmp_path / "result.txt"
    data = b"synthetic query result\n"
    artifact.write_bytes(data)
    return ["--artifact", str(artifact), "--artifact-hash", hashlib.sha256(data).hexdigest(),
            "--t0", WINDOW[0], "--t1", WINDOW[1]]


def assert_only_named_row_resolved(run):
    code, result = run("finish")
    assert code != 0
    g2 = result["gate_results"]["G2"]
    assert g2["passed"] is False
    assert [row["id"] for row in g2["unfilled_checklist"]] == ["foreign"]
    code, status = run("status")
    assert code == 0
    assert {row["id"]: row["resolved"] for row in status["checklist"]} == {"shared": True, "foreign": False}


@pytest.mark.parametrize("foreign_first", [False, True], ids=["id-first", "text-first"])
def test_resolve_prefers_id_over_another_rows_text(mission, foreign_first):
    store, run = mission
    rows = [{"id": "shared", "item": "named row"}, {"id": "foreign", "item": "shared"}]
    store.append(MISSION, EventType.MISSION_PLAN, {"checklist": rows[::-1] if foreign_first else rows})
    complete(store, "unreplayed")  # G4 keeps finish read-only even if the G2 regression returns.
    assert run("resolve", "shared", "--why", "checked the named row")[0] == 0
    assert_only_named_row_resolved(run)


def test_resolve_accepts_early_rows_with_only_item_text(mission):
    store, run = mission
    store.append(MISSION, EventType.MISSION_PLAN, {"checklist": [{"item": "early requirement"}]})
    assert run("resolve", "early requirement", "--why", "checked the early row")[0] == 0
    code, status = run("status")
    assert code == 0
    assert status["checklist"][0]["resolved"] is True


def test_claim_verification_does_not_resolve_foreign_row(mission, tmp_path):
    store, run = mission
    store.append(MISSION, EventType.MISSION_PLAN, {"checklist": [
        {"id": "shared", "item": "named row", "role": "coder"},
        {"id": "foreign", "item": "shared", "claim_id": "shared", "role": "reviewer"},
    ]})
    complete(store, "shared")
    code, result = run("verify", "coder", "shared", "SELECT 1", *artifact_args(tmp_path))
    assert code == 0 and result["ok"] is True, result
    assert_only_named_row_resolved(run)


def git(directory, *args):
    return subprocess.run(["git", *args], cwd=directory, check=True, capture_output=True, text=True,
                          timeout=10).stdout.strip()


@pytest.fixture
def checkouts(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    base, head = tmp_path / "base", tmp_path / "head"
    for path in (base, head):
        path.mkdir()
        git(path, "init", "-q")
        if path is head:
            (path / "pass").touch()
            git(path, "add", "pass")
        for message in ("original", "replay destination"):
            git(path, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit",
                "--allow-empty", "-qm", message)
        git(path, "branch", "replay-target")
        git(path, "switch", "-q", "--detach", "HEAD^")
    return base, head


@pytest.mark.parametrize("moving_side", ["base", "head"])
@pytest.mark.parametrize("batch", [False, True], ids=["single", "batch"])
def test_verify_refuses_moved_checkout_then_succeeds(mission, checkouts, moving_side, batch):
    store, run = mission
    claims = ("c1", "c2") if batch else ("c1",)
    complete(store, *claims)
    base, head = checkouts
    moving, stationary = (base, head) if moving_side == "base" else (head, base)
    starting_sha = git(moving, "rev-parse", "HEAD")
    destination_sha = git(moving, "rev-parse", "replay-target")
    stationary_sha = git(stationary, "rev-parse", "HEAD")
    contrast = "test -f pass"
    move_and_test = (
        f'if test "$(basename "$PWD")" = {moving.name}; then '
        f'git switch -q --detach replay-target || exit 99; fi; {contrast}'
    )
    flags = ["--base-dir", str(base), "--head-dir", str(head), "--timeout", "10"]

    def verify(command):
        args = ["--claim", f"coder:c1:{command}", "--claim", f"coder:c2:{contrast}"] if batch else [
            "coder", "c1", command,
        ]
        return run("verify", *flags, *args)

    before = store.events(MISSION)
    code, result = verify(move_and_test)
    assert git(moving, "rev-parse", "HEAD") == destination_sha != starting_sha
    assert git(stationary, "rev-parse", "HEAD") == stationary_sha
    assert code != 0 and result["ok"] is False
    assert "verify again" in result["message"]
    assert store.events(MISSION) == before

    code, result = verify(contrast)
    assert code == 0 and result["ok"] is True
    recorded = store.events(MISSION)[len(before):]
    assert tuple(event.payload["claim_id"] for event in recorded) == claims
    for event in recorded:
        assert event.event_type is EventType.CLAIM_VERIFIED
        assert event.payload["verdict"] == "VERIFIED"
        evidence = event.payload["evidence"]
        assert evidence["base_sha"] == git(base, "rev-parse", "HEAD")
        assert evidence["head_sha"] == git(head, "rev-parse", "HEAD")


def test_verify_reports_evidence_as_recorded_after_redaction(mission, tmp_path, monkeypatch):
    store, run = mission
    complete(store, "c1")
    args = artifact_args(tmp_path)
    # The digest is valid during replay, but is also the value of a synthetic credential.
    monkeypatch.setenv("OPENAI_API_KEY", args[3])
    code, result = run("verify", "coder", "c1", "SELECT 1", *args)
    recorded = store.events(MISSION)[-1]
    assert recorded.event_type is EventType.CLAIM_VERIFIED
    assert recorded.payload["evidence"]["artifact_hash"] == REDACTED_SECRET
    assert result["event"]["payload"] == recorded.payload

    status_code, status = run("status")
    assert status_code == 0
    coverage = status["evidence_coverage"]
    assert coverage["independently_verified"] == 0
    assert coverage["invalid_verification_events"] == 1
    finish_code, finish = run("finish")
    assert finish_code != 0
    assert finish["gate_results"]["G4"]["passed"] is False
    assert code != 0 and result["ok"] is False
