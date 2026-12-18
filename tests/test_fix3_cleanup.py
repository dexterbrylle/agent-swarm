"""PR #1 fix3 RM: raw-capture deletion failures are reported and surfaced, never silent."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import fsutil, logfilter, spawn
from asw.redact import REDACTED_SECRET
from asw.schema import EventType
from asw.store import LedgerStore


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    home, config = tmp_path / "home", tmp_path / "xdg"
    home.mkdir(exist_ok=True)
    config.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))


@pytest.fixture
def readonly_tree(tmp_path):
    """Directories made read-only, always restored in teardown so pytest can clean tmp_path."""
    locked: list[Path] = []

    def lock(path: Path, mode: int = 0o500) -> Path:
        os.chmod(path, mode)
        locked.append(path)
        return path

    yield lock
    for path in locked:
        if path.exists():
            os.chmod(path, 0o700)


def capture_with_raw(tmp_path: Path) -> tuple[Path, Path]:
    log = tmp_path / "squad" / "m1" / "logs" / "coder.log"
    capture = spawn.codex_capture_path_for(log)
    capture.parent.mkdir(parents=True)
    capture.write_text("synthetic raw output")
    return log, capture


def test_discard_capture_reports_false_while_raw_file_remains_and_true_after_retry(
    tmp_path, readonly_tree
):
    log, capture = capture_with_raw(tmp_path)
    readonly_tree(capture.parent)
    assert spawn.discard_capture(log, (), ended=True) is False
    assert capture.is_file(), "raw output was reported discarded while its file remained"
    os.chmod(capture.parent, 0o700)
    assert spawn.discard_capture(log, (), ended=True) is True
    assert not capture.parent.exists()
    assert spawn.discard_capture(log, (), ended=True) is True  # already gone is success


def test_discard_captures_reports_failure_and_retries_after_permissions_restored(
    tmp_path, readonly_tree
):
    store = LedgerStore.init(tmp_path / "squad")
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    log, capture = capture_with_raw(tmp_path)
    store.append("m1", EventType.WORKER_SPAWNING,
                 {"spawn_token": "t1", "harness": "claude", "dispatch_mode": "headless"}, "coder")
    store.append("m1", EventType.WORKER_RUNNING,
                 {"spawn_token": "t1", "pid": None, "pgid": None, "log_path": str(log),
                  "harness": "claude"}, "coder")
    store.append("m1", EventType.WORKER_REAP, {"reason": "cleanup"}, "coder")
    events = store.events("m1")
    readonly_tree(capture.parent)
    assert spawn.discard_launch_capture(events, "coder", log, spawn_token="t1") is False
    assert spawn.discard_captures(events, "coder") is False
    assert capture.is_file()
    os.chmod(capture.parent, 0o700)
    assert spawn.discard_captures(events, "coder") is True
    assert not capture.parent.exists()


def test_reap_worker_keeps_a_blocked_capture_without_crashing_and_a_later_reap_retries(
    tmp_path, readonly_tree
):
    store = LedgerStore.init(tmp_path / "squad")
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    log, capture = capture_with_raw(tmp_path)
    store.append("m1", EventType.WORKER_SPAWNING,
                 {"spawn_token": "t1", "harness": "claude", "dispatch_mode": "headless"}, "coder")
    store.append("m1", EventType.WORKER_RUNNING,
                 {"spawn_token": "t1", "pid": None, "pgid": None, "log_path": str(log),
                  "harness": "claude"}, "coder")
    readonly_tree(capture.parent)
    spawn.reap_worker(store, "m1", "coder", "cleanup")
    assert capture.is_file(), "reap claimed to discard a capture whose raw file remains"
    assert any(e.event_type is EventType.WORKER_REAP for e in store.events("m1"))
    os.chmod(capture.parent, 0o700)
    spawn.reap_worker(store, "m1", "coder", "cleanup")
    assert not capture.parent.exists()


def test_remove_tree_treats_missing_as_success_and_reports_a_blocked_directory(tmp_path, readonly_tree):
    missing = tmp_path / "missing"
    assert fsutil.remove_tree(missing) is True
    blocked = tmp_path / "blocked"
    blocked.mkdir()
    (blocked / "raw").write_text("synthetic raw output")
    readonly_tree(blocked)
    assert fsutil.remove_tree(blocked) is False
    assert (blocked / "raw").is_file()
    os.chmod(blocked, 0o700)
    assert fsutil.remove_tree(blocked) is True
    assert not blocked.exists()


def test_sidecar_discard_failure_is_surfaced_and_sanitized_output_is_still_published(
    tmp_path, readonly_tree, capsys
):
    raw = tmp_path / "capture" / "last-message"
    published = tmp_path / "last-message.json"
    secret = "synthetic-" + "sidecar-value-12345"
    sidecar = logfilter._Sidecar(raw, published)
    os.write(sidecar._writer, f'{{"result": "uses {secret}"}}\n'.encode())
    readonly_tree(raw.parent)
    sidecar.publish((secret,))
    assert published.is_file()
    text = published.read_text(encoding="utf-8")
    assert secret not in text and REDACTED_SECRET in text
    assert raw.exists(), "raw capture was reported discarded while its file remained"
    err = capsys.readouterr().err
    assert "cleanup failed" in err or str(raw.parent) in err
    os.chmod(raw.parent, 0o700)
    assert sidecar.discard() is True
    assert not raw.parent.exists()


@pytest.mark.parametrize("mode", [0o600, 0o000])
def test_remove_tree_and_capture_discard_report_a_nonsearchable_parent(
    tmp_path, readonly_tree, mode
):
    store = LedgerStore.init(tmp_path / "squad")
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    log, capture = capture_with_raw(tmp_path)
    store.append("m1", EventType.WORKER_SPAWNING,
                 {"spawn_token": "t1", "harness": "codex", "dispatch_mode": "headless"}, "coder")
    store.append("m1", EventType.WORKER_RUNNING,
                 {"spawn_token": "t1", "pid": None, "pgid": None, "log_path": str(log),
                  "harness": "codex"}, "coder")
    store.append("m1", EventType.WORKER_REAP, {"reason": "cleanup"}, "coder")
    events = store.events("m1")
    readonly_tree(log.parent, mode)
    try:
        assert fsutil.remove_tree(capture.parent) is False
        assert spawn.discard_capture(log, (), ended=True) is False
        assert spawn.discard_captures(events, "coder") is False
    finally:
        os.chmod(log.parent, 0o700)
    assert capture.is_file() and "synthetic raw output" in capture.read_text(encoding="utf-8")
    assert spawn.discard_captures(events, "coder") is True
    assert not capture.parent.exists()


def test_sidecar_discard_reports_a_nonsearchable_grandparent(tmp_path, readonly_tree, capsys):
    logs = tmp_path / "logs"
    raw = logs / "coder.capture" / "last-message"
    published = logs / "coder.last-message.json"
    sidecar = logfilter._Sidecar(raw, published)
    os.write(sidecar._writer, b'{"result": "synthetic raw output"}\n')
    readonly_tree(logs, 0o600)
    try:
        assert sidecar.discard() is False
        err = capsys.readouterr().err
        assert "cleanup failed" in err and str(raw.parent) in err
    finally:
        os.chmod(logs, 0o700)
    assert raw.exists()
    assert sidecar.discard() is True
    assert not raw.parent.exists()


def test_sidecar_publish_guards_broken_stderr_and_writes_sanitized_output(
    tmp_path, readonly_tree, monkeypatch
):
    raw = tmp_path / "capture" / "last-message"
    published = tmp_path / "last-message.json"
    secret = "synthetic-" + "sidecar-broken-stderr-98765"
    sidecar = logfilter._Sidecar(raw, published)
    os.write(sidecar._writer, f'{{"result": "uses {secret}"}}\n'.encode())
    readonly_tree(raw.parent, 0o500)

    class BrokenStderr:
        def write(self, text: str) -> int:
            raise BrokenPipeError(32, "Broken pipe")

        def flush(self) -> None:
            raise BrokenPipeError(32, "Broken pipe")

    monkeypatch.setattr(sys, "stderr", BrokenStderr())
    try:
        sidecar.publish((secret,))
        assert published.is_file()
        text = published.read_text(encoding="utf-8")
        assert secret not in text and REDACTED_SECRET in text
        assert raw.exists()
    finally:
        monkeypatch.undo()
        os.chmod(raw.parent, 0o700)
    assert sidecar.discard() is True
    assert not raw.parent.exists()


def test_reap_path_reports_a_blocked_capture_and_a_later_reap_retries(
    tmp_path, readonly_tree
):
    store = LedgerStore.init(tmp_path / "squad")
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    log, capture = capture_with_raw(tmp_path)
    store.append("m1", EventType.WORKER_SPAWNING,
                 {"spawn_token": "t1", "harness": "claude", "dispatch_mode": "headless"}, "coder")
    store.append("m1", EventType.WORKER_RUNNING,
                 {"spawn_token": "t1", "pid": None, "pgid": None, "log_path": str(log),
                  "harness": "claude"}, "coder")
    readonly_tree(log.parent, 0o600)
    try:
        spawn.reap_worker(store, "m1", "coder", "cleanup")
    finally:
        os.chmod(log.parent, 0o700)
    assert capture.is_file(), "reap claimed to discard a capture whose raw file remains"
    readonly_tree(log.parent, 0o600)
    try:
        assert spawn.discard_captures(store.events("m1"), "coder") is False
    finally:
        os.chmod(log.parent, 0o700)
    spawn.reap_worker(store, "m1", "coder", "cleanup")
    assert not capture.parent.exists()
    assert spawn.discard_captures(store.events("m1"), "coder") is True
