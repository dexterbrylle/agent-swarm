"""Behavioural guards for protections that survived mutation testing."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import sys
import types
from pathlib import Path
from urllib.parse import quote

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import audit, cli, fsutil, herdr, logfilter, ownership, spawn
from asw.evidence import ClaimLedger, validate_evidence
from asw.fsutil import fix_permissions, write_private_text
from asw.logfilter import StreamSanitizer
from asw.redact import REDACTED_SECRET, redact_text, sensitive_env_values
from asw.schema import EventType, LedgerEvent
from asw.spawn import mission_state
from asw.store import LedgerStore, Transaction, fold_events


# --- redact -----------------------------------------------------------------


def test_percent_encoded_spelling_of_a_known_secret_is_redacted():
    secret = "synthetic/secret+value=42"
    encoded = quote(secret, safe="")
    assert encoded != secret
    out = redact_text(f"token {encoded} end", env={"SYNTH_SERVICE_TOKEN": secret})
    assert encoded not in out and secret not in out and REDACTED_SECRET in out


def test_gitlab_pat_is_redacted():
    token = "glpat-" + "a1B2c3D4e5F6g7H8i9J0"
    out = redact_text(f"seen {token} here", env={})
    assert token not in out and REDACTED_SECRET in out


def test_aws_access_key_ids_are_redacted():
    for token in ("AKIA" + "ABCDEFGHIJKLMNOP", "ASIA" + "QRSTUVWXYZABCDEF"):
        out = redact_text(f"seen {token} here", env={})
        assert token not in out and REDACTED_SECRET in out


def test_jwt_is_redacted():
    token = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJzeW50aGV0aWMifQ.c2lnbmF0dXJlMTIzNDU2Nzg5MA"
    out = redact_text(f"seen {token} here", env={})
    assert token not in out and REDACTED_SECRET in out


def test_environment_secret_cache_notices_changed_values(monkeypatch):
    name = "MUTANT_GUARD_SERVICE_TOKEN"
    first, second = "synthetic-first-value-1111", "synthetic-second-value-2222"
    monkeypatch.setenv(name, first)
    assert first in sensitive_env_values()
    monkeypatch.setenv(name, second)
    values = sensitive_env_values()
    assert second in values and first not in values
    redacted = redact_text(f"x {second} y")
    assert second not in redacted and REDACTED_SECRET in redacted
    monkeypatch.delenv(name)
    values = sensitive_env_values()
    assert first not in values and second not in values


# --- logfilter --------------------------------------------------------------


def test_finish_redacts_a_secret_cut_off_at_the_end():
    secret = "synthetic-secret-value-12345"
    sanitizer = StreamSanitizer((secret,))
    text = (sanitizer.feed(b"kept text " + secret[:10].encode()) + sanitizer.finish()).decode()
    assert text == f"kept text {REDACTED_SECRET}"


def test_overlong_line_cut_skips_a_cut_through_a_secret(monkeypatch):
    monkeypatch.setattr(logfilter, "MAX_LINE", 1000)
    monkeypatch.setattr(logfilter, "OVERLAP", 10)
    secret = "synthetic-secret-abcd"
    prefix = 1100
    total = prefix + 2 * len(secret) + len(secret) // 2  # first candidate cut is inside the secret
    tail = "y" * (total - prefix - len(secret))
    text = "x" * prefix + secret + tail
    sanitizer = StreamSanitizer((secret,))
    out = (sanitizer.feed(text.encode()) + sanitizer.finish()).decode()
    assert out == "x" * prefix + REDACTED_SECRET + tail
    assert secret not in out and secret[:10] not in out


def test_overlong_line_with_no_safe_cut_releases_nothing_raw(monkeypatch):
    monkeypatch.setattr(logfilter, "MAX_LINE", 100)
    monkeypatch.setattr(logfilter, "OVERLAP", 10)
    secret = "s" * 20
    sanitizer = StreamSanitizer((secret,))
    out = (sanitizer.feed((secret * 20 + "x").encode()) + sanitizer.finish()).decode()
    assert out == REDACTED_SECRET and secret not in out


def test_log_keeps_interleaved_streams_line_atomic(tmp_path):
    path = tmp_path / "log"
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        log = logfilter._Log(fd)
        log.write("out", b"first ")
        log.write("err", b"error\n")
        log.write("out", b"line\n")
        log.close()
    finally:
        os.close(fd)
    assert path.read_bytes() == b"first line\nerror\n"


def test_sidecar_enforces_its_size_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(logfilter, "MAX_SIDECAR", 8)
    raw = tmp_path / "capture" / "last-message"
    published = tmp_path / "out"
    sidecar = logfilter._Sidecar(raw, published)
    try:
        os.write(sidecar._writer, b"abcdabcd")
        assert sidecar.receive()
        assert bytes(sidecar.data) == b"abcdabcd"
        assert not sidecar.oversized
        os.write(sidecar._writer, b"e")
        assert sidecar.receive()
        assert sidecar.oversized and not sidecar.data
        os.write(sidecar._writer, b"more")
        assert sidecar.receive()
        assert not sidecar.receive() and not sidecar.data
        sidecar.publish(())
        assert not published.exists() and not raw.exists()
    finally:
        sidecar.discard()


# --- fsutil -----------------------------------------------------------------


def test_fix_permissions_does_not_cross_a_mount_boundary(tmp_path, monkeypatch):
    root = tmp_path / ".agent-swarm"
    LedgerStore.init(root).append("m1", EventType.MISSION_INIT)
    sub = root / "m1" / "sub"
    sub.mkdir(parents=True)
    for directory in (root, root / "m1", sub):
        directory.chmod(0o755)
    real_stat = fsutil.os.stat

    def fake_stat(path, *args, **kwargs):
        info = real_stat(path, *args, **kwargs)
        if path == "sub" and kwargs.get("dir_fd") is not None:
            return types.SimpleNamespace(st_mode=info.st_mode, st_dev=info.st_dev + 1,
                                         st_ino=info.st_ino, st_nlink=info.st_nlink)
        return info

    monkeypatch.setattr(fsutil.os, "stat", fake_stat)
    report = fix_permissions(root)
    assert ("m1/sub", "mount") in {(s["path"], s["kind"]) for s in report["skipped"]}
    assert report["ok"] is False and stat.S_IMODE(sub.stat().st_mode) == 0o755


def test_fix_permissions_refuses_a_torn_ledger_copy(tmp_path, monkeypatch):
    root = tmp_path / ".agent-swarm"
    LedgerStore.init(root).append("m1", EventType.MISSION_INIT)
    real_copy = fsutil.shutil.copyfileobj
    database = root / "ledger.db"

    def changing_copy(source, out, *args):
        real_copy(source, out, *args)
        info = database.stat()
        os.utime(database, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000))

    monkeypatch.setattr(fsutil.shutil, "copyfileobj", changing_copy)
    with pytest.raises(ValueError, match="kept changing"):
        fix_permissions(root)


def test_fix_permissions_reports_a_filesystem_that_ignores_chmod(tmp_path, monkeypatch):
    root = tmp_path / ".agent-swarm"
    LedgerStore.init(root).append("m1", EventType.MISSION_INIT)
    (root / "m1").mkdir()
    root.chmod(0o755)
    (root / "m1").chmod(0o755)
    monkeypatch.setattr(fsutil.os, "fchmod", lambda *args, **kwargs: None)
    report = fix_permissions(root)
    assert report["ok"] is False and report["complete"] is False
    assert any(f["error"] == "PermissionsIgnored" for f in report["failures"])
    assert report["changed"] == 0 and stat.S_IMODE((root / "m1").stat().st_mode) == 0o755


def test_write_private_text_fsyncs_only_when_asked(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(fsutil.os, "fsync", lambda fd: calls.append(fd))
    write_private_text(tmp_path / "a.txt", "hello", fsync=True)
    assert len(calls) == 1
    calls.clear()
    write_private_text(tmp_path / "b.txt", "hello", fsync=False)
    assert calls == []


# --- evidence / store -------------------------------------------------------


def test_bool_replay_exit_code_is_invalid():
    for code in (False, True):
        ok, reason = validate_evidence(
            {"command": "pytest", "mode": "REPLAY_VERIFIED", "exit_code": code}, "VERIFIED")
        assert not ok and reason == "invalid replay exit_code"


def test_verification_at_the_same_sequence_is_not_after_it():
    events = [
        LedgerEvent(1, "m", EventType.WORKER_COMPLETE, "2026-12-16T00:00:00Z",
                    {"result": {"role": "coder", "status": "PASS", "summary": "s",
                                "claims": [{"claim_id": "c1", "summary": "s", "verdict": "VERIFIED"}]}}, "coder"),
        LedgerEvent(2, "m", EventType.CLAIM_VERIFIED, "2026-12-16T00:00:00Z",
                    {"claim_id": "c1", "verdict": "VERIFIED",
                     "evidence": {"command": "pytest", "mode": "REPLAY_VERIFIED", "exit_code": 0}}, "coder"),
    ]
    ledger = ClaimLedger()
    for event in events:
        ledger.apply(event)
    assert ledger.verified_after("c1", "coder", 1) is True
    assert ledger.verified_after("c1", "coder", 2) is False


def test_verification_before_a_changed_checklist_row_does_not_resolve_it():
    rows = [
        (EventType.MISSION_INIT, None, {"objective": "o", "done_predicate": "d"}),
        (EventType.MISSION_PLAN, None, {"checklist": [{"id": "fix", "item": "fix", "claim_id": "a"}]}),
        (EventType.WORKER_COMPLETE, "coder", {"result": {
            "role": "coder", "status": "PASS", "summary": "s",
            "claims": [{"claim_id": "a", "summary": "s", "verdict": "VERIFIED"}]}}),
        (EventType.CLAIM_VERIFIED, "coder", {
            "claim_id": "a", "verdict": "VERIFIED",
            "evidence": {"command": "pytest", "mode": "REPLAY_VERIFIED", "exit_code": 0}}),
        (EventType.MISSION_PLAN, None, {"checklist": [{"id": "fix", "item": "fix changed", "claim_id": "a"}]}),
    ]
    events = [LedgerEvent(i, "m", kind, "2026-12-16T00:00:00Z", payload, role)
              for i, (kind, role, payload) in enumerate(rows, 1)]
    assert fold_events(events).checklist[0]["resolved"] is False


def test_unchanged_checklist_row_keeps_its_since_across_plan_amendment():
    row = {"id": "fix", "item": "fix", "claim_id": "a"}
    rows = [
        (EventType.MISSION_INIT, None, {"objective": "o", "done_predicate": "d"}),
        (EventType.MISSION_PLAN, None, {"checklist": [row]}),
        (EventType.WORKER_COMPLETE, "coder", {"result": {
            "role": "coder", "status": "PASS", "summary": "s",
            "claims": [{"claim_id": "a", "summary": "s", "verdict": "VERIFIED"}]}}),
        (EventType.CLAIM_VERIFIED, "coder", {
            "claim_id": "a", "verdict": "VERIFIED",
            "evidence": {"command": "pytest", "mode": "REPLAY_VERIFIED", "exit_code": 0}}),
        (EventType.MISSION_PLAN, None, {"checklist": [row]}),
    ]
    events = [LedgerEvent(i, "m", kind, "2026-12-16T00:00:00Z", payload, role)
              for i, (kind, role, payload) in enumerate(rows, 1)]
    assert fold_events(events).checklist[0]["resolved"] is True


# --- ownership / spawn / herdr ---------------------------------------------


def test_discard_restores_a_directory_swapped_in_before_the_rename(tmp_path, monkeypatch):
    path = tmp_path / "mine"
    path.mkdir()
    owned = ownership.OwnedDirectory(path, ownership._identity(path))
    real_rename, calls = os.rename, []

    def rename(src, dst):
        calls.append((src, dst))
        if len(calls) == 1:
            os.rmdir(path)
            path.mkdir()
            (path / "theirs").write_text("x")
        return real_rename(src, dst)

    monkeypatch.setattr(ownership.os, "rename", rename)
    assert owned.discard() is False
    assert (path / "theirs").read_text() == "x"


def test_reap_discards_the_codex_capture_directory(tmp_path):
    store = LedgerStore.init(tmp_path / "squad")
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    log = tmp_path / "squad" / "m1" / "logs" / "coder.log"
    capture = spawn.codex_capture_path_for(log)
    capture.parent.mkdir(parents=True)
    capture.write_text("raw")
    store.append("m1", EventType.WORKER_SPAWNING, {"log_path": str(log)}, "coder")
    store.append("m1", EventType.WORKER_RUNNING, {"log_path": str(log)}, "coder")
    spawn.reap_worker(store, "m1", "coder", "cleanup")
    assert not capture.parent.exists()


def test_kill_leaves_a_terminal_with_other_labels_alone():
    calls = []

    def runner(cmd, **kwargs):
        calls.append(cmd)
        if cmd[1] == "get":
            return types.SimpleNamespace(returncode=0, stderr="", stdout=json.dumps({
                "address": "t1", "labels": {"asw.mission": "m1", "asw.role": "r", "asw.token": "old"}}))
        if cmd[1] in ("kill", "rm"):
            return types.SimpleNamespace(returncode=0, stderr="", stdout="{}")
        raise AssertionError(cmd)

    out = herdr.kill_and_remove_terminal(
        "t1", labels=herdr.launch_labels("m1", "r", "new"), runner=runner, env={})
    assert out == {"terminal_id": "t1", "killed": False, "removed": False,
                   "skipped": "not this launch's terminal"}
    assert [cmd[1] for cmd in calls] == ["get"]


# --- cli --------------------------------------------------------------------


def test_rollback_keeps_resources_when_the_ledger_is_unreadable(tmp_path, monkeypatch):
    repo, squad, bundle = tmp_path / "repo", tmp_path / "squad", tmp_path / "bundle"
    trees = tmp_path / "trees"
    repo.mkdir()
    (repo / "held.txt").write_text("assert True\n")
    for args in (["init", "-q"], ["add", "."],
                 ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "one"]):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    config = tmp_path / "agentswarm.toml"
    config.write_text(f'[runtime]\nworktree_root = "{trees}"\n')
    real_append = Transaction.append

    def fail_after_plan(self, mission_id, event_type, payload=None, role=None):
        if event_type is EventType.MISSION_PLAN:
            raise OSError("injected commit failure")
        return real_append(self, mission_id, event_type, payload, role)

    def unreadable(self, mission_id, *args, **kwargs):
        raise sqlite3.OperationalError("unreadable ledger")

    monkeypatch.setattr(Transaction, "append", fail_after_plan)
    monkeypatch.setattr(LedgerStore, "events", unreadable)
    monkeypatch.chdir(repo)
    code = cli.main([
        "start", "o", "--mission-id", "m1", "--squad-dir", str(squad), "--done", "d", "--config", str(config),
        "--held-out", "held.txt", "--bundle-dir", str(bundle),
    ])
    assert code == 2
    assert (bundle / "manifest.json").is_file() and (trees / "m1" / "base" / "held.txt").is_file()


def test_verify_rejects_a_config_change_during_replay(tmp_path, monkeypatch, capsys):
    squad = tmp_path / "squad"
    flags = ["--squad-dir", str(squad), "--mission-id", "m1"]
    assert cli.main(["start", "o", *flags, "--done", "d", "--base", str(tmp_path)]) == 0
    capsys.readouterr()
    store = LedgerStore(squad)
    for name in ("base", "head"):
        (tmp_path / name).mkdir()
    (tmp_path / "head" / "ok").touch()
    store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "t1", "work_dir": str(tmp_path / "head")}, "coder")
    store.append("m1", EventType.WORKER_COMPLETE, {"result": {
        "role": "coder", "status": "PASS", "summary": "s",
        "claims": [{"claim_id": "c1", "summary": "s", "verdict": "VERIFIED"}]}}, "coder")
    real = cli.replay_code_evidence

    def changed_config(*args, **kwargs):
        out = real(*args, **kwargs)
        defaults = mission_state(store.events("m1")).defaults
        store.append("m1", EventType.MISSION_PLAN, {"defaults": {**defaults, "config": str(tmp_path / "other.toml")}})
        return out

    monkeypatch.setattr(cli, "replay_code_evidence", changed_config)
    code = cli.main([
        "verify", *flags, "coder", "c1", "test -f ok",
        "--base-dir", str(tmp_path / "base"), "--head-dir", str(tmp_path / "head"),
    ])
    out = json.loads(capsys.readouterr().out)
    assert code == 2 and "claim changed" in out["message"]
    assert not any(e.event_type is EventType.CLAIM_VERIFIED for e in store.events("m1"))


# --- audit ------------------------------------------------------------------


def test_audit_refuses_a_report_that_leaks_a_path_or_secret():
    for report in ({"mission_id": "/Users/alice/private"}, {"summary": "sk-ant-synthetic0123456789"}):
        with pytest.raises(ValueError, match="privacy"):
            audit._assert_clean(report)


def test_audit_scope_key_differs_between_different_ledgers(tmp_path):
    now = "2026-12-17T00:00:00Z"
    first = LedgerStore.init(tmp_path / "a")
    first.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    second = LedgerStore.init(tmp_path / "b")
    second.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    second.append("m2", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    a = audit.audit_ledger(first.db_path, as_of=now)
    b = audit.audit_ledger(second.db_path, as_of=now)
    assert a["missions"][0]["mission_id"] != b["missions"][0]["mission_id"]


def test_audit_refuses_an_unstable_snapshot(tmp_path, monkeypatch):
    store = LedgerStore.init(tmp_path / "squad")
    store.append("m1", EventType.MISSION_INIT)
    real_copy = audit._copy_private_file

    def torn(src, dst):
        real_copy(src, dst)
        if Path(src).name == "ledger.db":
            info = os.stat(src)
            os.utime(src, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000))

    monkeypatch.setattr(audit, "_copy_private_file", torn)
    with pytest.raises(ValueError, match="ConcurrentWrite"):
        audit.audit_ledger(store.db_path, as_of="2026-12-17T00:00:00Z")


def test_audit_stale_boundary_is_inclusive(tmp_path):
    store = LedgerStore.init(tmp_path / "squad", clock=lambda: "2026-12-16T00:00:00Z")
    store.append("m1", EventType.MISSION_INIT)
    report = audit.audit_ledger(
        store.db_path, as_of="2026-12-17T00:00:00Z", stale_hours=24.0, abandoned_hours=168.0)
    assert report["missions"][0]["lifecycle"]["status"] == "STALE"
