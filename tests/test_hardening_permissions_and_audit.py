"""Regression tests for filesystem permissions hardening and audit privacy/correctness."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import subprocess
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli
from asw.audit import audit_ledger
from asw.fsutil import fix_permissions, private_mkdir, scan_permissions, write_private_text
from asw.schema import EventType
from asw.store import LedgerStore


def mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


# --- Filesystem permissions -------------------------------------------------


@pytest.mark.parametrize("umask_val", [0o000, 0o022, 0o077, 0o177])
def test_private_mkdir_and_write_private_text_under_varied_umasks(tmp_path, umask_val):
    old = os.umask(umask_val)
    try:
        existing = tmp_path / "existing"
        existing.mkdir(mode=0o755)
        existing.chmod(0o755)

        nested = existing / "a" / "b"
        private_mkdir(nested)
        assert mode(existing) == 0o755  # pre-existing ancestor untouched
        assert mode(existing / "a") == 0o700
        assert mode(nested) == 0o700

        target = nested / "secret.txt"
        write_private_text(target, "hello", mode=0o600)
        assert mode(target) == 0o600
        assert target.read_text() == "hello"

        hook = nested / "hook.py"
        write_private_text(hook, "#!/bin/sh\n", mode=0o500)
        assert mode(hook) == 0o500
    finally:
        os.umask(old)


def test_write_private_text_replaces_symlink_atomically_without_touching_target(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("original")
    outside.chmod(0o644)
    link = tmp_path / "sub" / "file.txt"
    private_mkdir(link.parent)
    link.symlink_to(outside)

    write_private_text(link, "new-content")
    assert not link.is_symlink()
    assert link.read_text() == "new-content"
    assert mode(link) == 0o600
    assert outside.read_text() == "original"
    assert mode(outside) == 0o644


def test_interrupted_write_private_text_preserves_original_and_cleans_temp(tmp_path, monkeypatch):
    target = tmp_path / "sub" / "data.txt"
    write_private_text(target, "intact")

    def boom(*args, **kwargs):
        raise OSError("simulated disk error")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="simulated disk error"):
        write_private_text(target, "partial")

    assert target.read_text() == "intact"
    assert [p.name for p in target.parent.iterdir()] == ["data.txt"]


def test_fix_permissions_refuses_arbitrary_or_git_directories(tmp_path):
    project = tmp_path / "my-project"
    project.mkdir()
    (project / "app.py").write_text("print(1)")
    (project / "app.py").chmod(0o644)
    with pytest.raises(ValueError, match="ledger"):
        fix_permissions(project)
    assert mode(project / "app.py") == 0o644

    git_dir = tmp_path / ".agent-swarm"
    LedgerStore.init(git_dir)
    (git_dir / ".git").mkdir()
    with pytest.raises(ValueError, match="git repository"):
        fix_permissions(git_dir)


def test_fix_permissions_skips_hardlinks_and_symlinks_and_preserves_exec(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("shared")
    outside.chmod(0o644)

    squad = tmp_path / ".agent-swarm"
    LedgerStore.init(squad).append("m1", EventType.MISSION_INIT)
    (squad / "m1").mkdir()
    squad.chmod(0o755)
    (squad / "m1").chmod(0o755)

    db = squad / "ledger.db"
    db.chmod(0o644)

    hook = squad / "m1" / "hook.py"
    hook.write_text("#!/usr/bin/env python3\n")
    hook.chmod(0o755)

    hardlink = squad / "m1" / "hardlink.txt"
    os.link(outside, hardlink)

    symlink = squad / "m1" / "symlink.txt"
    symlink.symlink_to(outside)

    scan = scan_permissions(squad)
    assert scan["symlinks_skipped"] == 1
    assert scan["hardlinks_skipped"] == 1
    assert scan["insecure"] == 4  # ., m1, ledger.db, m1/hook.py

    result = fix_permissions(squad)
    assert result["changed"] == 4
    assert result["remaining"] == 0
    assert mode(squad) == 0o700
    assert mode(squad / "m1") == 0o700
    assert mode(db) == 0o600
    assert mode(hook) == 0o700  # owner execute preserved, group/other removed
    assert mode(outside) == 0o644  # neither symlink nor hardlink modified outside
    assert any(s["kind"] == "hardlink" for s in result["skipped"])
    assert any(s["kind"] == "symlink" for s in result["skipped"])

    second = fix_permissions(squad)
    assert second["changed"] == 0


def test_all_artifact_and_spill_paths_created_private(tmp_path, capsys):
    old = os.umask(0o000)
    try:
        squad = tmp_path / ".agent-swarm"
        flags = ["--squad-dir", str(squad), "--mission-id", "m1"]
        assert cli.main(["start", "o", *flags, "--done", "d", "--base", str(tmp_path)]) == 0
        capsys.readouterr()
        assert cli.main(["decide", *flags, "--role", "lead", "--what", "w", "--why", "y",
                         "--evidence", "e", "--result", "ok"]) == 0
        capsys.readouterr()
        res = tmp_path / "r.json"
        res.write_text(json.dumps({"role": "coder", "status": "PASS", "summary": "x" * 2500}))
        assert cli.main(["collect", *flags, "coder", "--result-file", str(res)]) == 0
        capsys.readouterr()
        assert cli.main(["status", *flags, "--inline-caps", "--write-resume"]) == 0
        capsys.readouterr()
        assert cli.main(["finish", *flags]) == 0
        capsys.readouterr()

        scan = scan_permissions(squad)
        assert scan["ok"] is True and scan["insecure"] == 0, scan
    finally:
        os.umask(old)


# --- Audit privacy & correctness --------------------------------------------


def test_audit_protects_pii_in_identifiers_timestamps_and_malformed_rows(tmp_path):
    squad = tmp_path / ".agent-swarm"
    store = LedgerStore.init(squad)
    pii_mission = "fix-jane.doe-acct_998877-billing"
    pii_role = "alice_smith"
    pii_claim = "bob.jones:claim-secret"

    store.append(pii_mission, EventType.MISSION_INIT, {
        "objective": "Investigate Alice Smith /Users/jdoe/private https://secret.corp.invalid",
        "done_predicate": "jane.doe@corp.invalid signed off",
    })
    store.append(pii_mission, EventType.WORKER_COMPLETE, {
        "result": {
            "role": pii_role,
            "status": "PASS",
            "summary": "Found /home/alice/key and https://private.invalid/token",
            "claims": [{"claim_id": pii_claim, "summary": "Alice Smith verified", "verdict": "INCONCLUSIVE"}],
        }
    }, pii_role)

    # Inject malformed historical rows directly into SQLite: bad timestamp, bad spend strings, unknown event type.
    with sqlite3.connect(store.db_path) as conn:
        conn.execute(
            "INSERT INTO events (mission_id, event_type, role, timestamp, payload_json) VALUES (?, ?, ?, ?, ?)",
            (pii_mission, "worker_fail", pii_role, "NOT_A_TIME /Users/alice/bad",
             json.dumps({"reason": "fail", "cost_usd": "bad-alice-cost", "tokens_used": "bad-jane-tokens"})),
        )
        conn.execute(
            "INSERT INTO events (mission_id, event_type, role, timestamp, payload_json) VALUES (?, ?, ?, ?, ?)",
            (pii_mission, "future_event", pii_role, "2026-12-16T00:00:00Z", "{bad json /Users/alice"),
        )
        conn.execute(
            "INSERT INTO events (mission_id, event_type, role, timestamp, payload_json) VALUES (?, ?, ?, ?, ?)",
            ("other-clean-mission", "mission_init", None, "2026-12-16T00:00:00Z", "{}"),
        )

    report = audit_ledger(store.db_path, as_of="2026-12-17T12:00:00+02:00")
    # Offset converted to UTC: 12:00+02:00 -> 10:00:00Z
    assert report["as_of"] == "2026-12-17T10:00:00Z"
    assert report["totals"]["missions"] == 2  # unrelated mission not aborted
    assert report["totals"]["unreadable_events"] == 1
    assert report["totals"]["malformed_timestamps"] == 1
    assert report["totals"]["malformed_spend_events"] == 1

    text = json.dumps(report)
    for banned in (
        "jane", "doe", "alice", "smith", "bob", "jones", "998877",
        "billing", "/Users", "/home", "secret.corp.invalid", "private.invalid",
        "NOT_A_TIME", "bad-alice-cost", "bad-jane-tokens", "other-clean-mission",
    ):
        assert banned.lower() not in text.lower(), f"Leaked {banned!r} in audit output"

    codes = {f["code"] for f in report["findings"]}
    assert {"UNREADABLE_EVENTS", "MALFORMED_HISTORICAL_DATA", "INCONCLUSIVE"} <= codes


def test_audit_threshold_validation_unrounded_age_and_token_only_double_count(tmp_path):
    squad = tmp_path / ".agent-swarm"
    store = LedgerStore.init(squad, clock=lambda: "2026-12-16T00:02:24Z")  # 23.96h before 2026-12-17T00:00:00Z
    store.append("m1", EventType.MISSION_INIT)
    store.append("m1", EventType.WORKER_SPAWNING, {}, "coder")
    store.append("m1", EventType.WORKER_FAIL, {"reason": "x", "tokens_used": 500, "cost_usd": 0.0}, "coder")
    store.append("m1", EventType.WORKER_COMPLETE, {
        "result": {"role": "coder", "status": "PASS", "summary": "ok", "tokens_used": 500, "cost_usd": 0.0}
    }, "coder")

    # 23.96 hours < 24.0 must stay ACTIVE (not round 23.96 -> 24.0 -> STALE).
    report = audit_ledger(store.db_path, as_of="2026-12-17T00:00:00Z", stale_hours=24.0, abandoned_hours=168.0)
    mission = report["missions"][0]
    assert mission["lifecycle"]["status"] == "ACTIVE"
    assert mission["lifecycle"]["idle_hours"] == 24.0
    assert mission["spend"]["raw_tokens"] == 1000
    assert mission["spend"]["effective_tokens"] == 500
    assert "RAW_SPEND_DOUBLE_COUNTS" in {f["code"] for f in report["findings"]}

    for bad_kw in (
        {"stale_hours": -1.0},
        {"stale_hours": float("nan")},
        {"abandoned_hours": float("inf")},
        {"stale_hours": True},
        {"stale_hours": 48.0, "abandoned_hours": 24.0},
    ):
        with pytest.raises(ValueError):
            audit_ledger(store.db_path, as_of="2026-12-17T00:00:00Z", **bad_kw)


def test_audit_error_output_does_not_leak_paths_or_sqlite_internals(tmp_path, capsys):
    secret_path = tmp_path / "Users_secret_project" / ".agent-swarm"
    secret_path.mkdir(parents=True)
    db = secret_path / "ledger.db"
    db.write_text("not a sqlite database /Users/jdoe/private")

    code = cli.main(["audit", "--squad-dir", str(secret_path), "--as-of", "2026-12-17T00:00:00Z"])
    assert code == 2
    out = capsys.readouterr().out
    assert "Users_secret_project" not in out
    assert str(secret_path) not in out
    assert "jdoe" not in out


def test_audit_wal_snapshot_and_readonly_fingerprint(tmp_path):
    squad = tmp_path / ".agent-swarm"
    store = LedgerStore.init(squad)
    store.append("m1", EventType.MISSION_INIT)

    # Keep an uncheckpointed WAL open while auditing.
    reader = sqlite3.connect(store.db_path)
    reader.execute("SELECT 1 FROM events").fetchall()
    store.append("m1", EventType.WORKER_COMPLETE, {
        "result": {"role": "coder", "status": "PASS", "summary": "ok",
                   "claims": [{"claim_id": "c1", "summary": "s", "verdict": "VERIFIED"}]}
    }, "coder")
    reader.close()

    before = {
        p.name: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns, p.stat().st_mode)
        for p in sorted(squad.iterdir()) if p.is_file()
    }
    report = audit_ledger(store.db_path, as_of="2026-12-17T12:00:00Z")
    after = {
        p.name: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns, p.stat().st_mode)
        for p in sorted(squad.iterdir()) if p.is_file()
    }
    assert before == after
    assert report["totals"]["claims"] == 1
