"""Herdr workers that exit before the first screen read still keep their sanitized PTY output."""

from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, herdr, logfilter, spawn
from asw.policy import build_worker_policy
from asw.redact import REDACTED_SECRET
from asw.schema import EventType
from asw.spawn import mission_state, spawn_worker, terminal_log_path_for
from asw.store import LedgerStore
from test_spawn_and_invariants import FakeHerdr

CONFIG = {
    "roles": {"worker": {"provider_family": "anthropic", "model": "claude-sonnet-5-5"}},
    "domains": {"code": {"read_only": True, "capabilities": ["read"]}},
}
SYNTH_SECRET = "sk-ant-" + "A" * 32


class FastExitHerdr(FakeHerdr):
    """Runs the exact launched argv to completion and removes the terminal before any read."""

    def __init__(self) -> None:
        super().__init__()
        self.live_outputs: list[str] = []
        self.exit_codes: list[int] = []

    def __call__(self, command, **kwargs):
        if command[1] == "run":
            argv = command[command.index("--") + 1:]
            done = subprocess.run(argv, capture_output=True, text=True, timeout=30)
            self.live_outputs.append(done.stdout)
            self.exit_codes.append(done.returncode)
            self.calls.append(["run", *command[2:]])
            self.started += 1
            return self.ok({"address": f"t{self.started}", "name": "fast", "state": "live"})
        return super().__call__(command, **kwargs)


def _setup_mission(tmp_path: Path, monkeypatch, runner: FakeHerdr):
    monkeypatch.setattr(herdr, "_RUNNER", runner)
    monkeypatch.setattr(herdr, "is_herdr_core_available", lambda env=None: True)
    store = LedgerStore.init(tmp_path / "squad")
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    return store


def _spawn_fast(store: LedgerStore, tmp_path: Path, script: str, role: str = "coder"):
    policy = build_worker_policy(role, "code", "anthropic", "claude-sonnet-5-5", config=CONFIG,
                                 role_profile="worker", worktree_path=tmp_path)
    return spawn_worker(
        store, "m1", policy, "brief", tmp_path,
        command_override=[sys.executable, "-c", script],
        dispatch_mode="herdr-core",
    )


def _collect(store: LedgerStore, capsys, *args: str) -> tuple[int, dict]:
    code = cli.main(["collect", "--squad-dir", str(store.squad_dir), "--mission-id", "m1", *args])
    return code, json.loads(capsys.readouterr().out)


def _result_json(role: str = "coder", summary: str = "finished instantly") -> str:
    return json.dumps({"role": role, "status": "PASS", "summary": summary})


@pytest.mark.parametrize("collect_args", [("coder",), ("--any", "--timeout", "5")])
def test_fast_exit_herdr_worker_keeps_result_for_both_collect_forms(
    tmp_path, capsys, monkeypatch, collect_args
):
    hc = FastExitHerdr()
    store = _setup_mission(tmp_path, monkeypatch, hc)
    record = _spawn_fast(store, tmp_path, f"print({_result_json()!r})")

    # The terminal vanished before the first screen read, and screen log was never written.
    assert hc.terminals == {} and not record.log_path.exists()
    tlog = terminal_log_path_for(record.log_path)
    assert tlog.is_file() and stat.S_IMODE(tlog.stat().st_mode) == 0o600
    assert "finished instantly" in hc.live_outputs[0]

    code, out = _collect(store, capsys, *collect_args)
    assert code == 0 and out["outcome"] == "complete" and out["state"] == "COMPLETED"
    stored = store.events("m1")[-1].payload["result"]
    assert stored["summary"] == "finished instantly" and stored["status"] == "PASS"


def test_partial_screen_falls_back_to_terminal_log_and_complete_screen_wins(tmp_path, capsys, monkeypatch):
    hc = FastExitHerdr()
    store = _setup_mission(tmp_path, monkeypatch, hc)
    record = _spawn_fast(store, tmp_path, f"print({_result_json(summary='from pty')!r})")
    record.log_path.write_text('{"role": "coder", "status": "PA', encoding="utf-8")

    code, out = _collect(store, capsys, "coder")
    assert code == 0 and store.events("m1")[-1].payload["result"]["summary"] == "from pty"

    # A complete result on the screen keeps winning over the terminal log.
    store2 = LedgerStore.init(tmp_path / "squad2")
    store2.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    record2 = _spawn_fast(store2, tmp_path, f"print({_result_json(summary='from pty')!r})")
    record2.log_path.write_text(_result_json(summary="from screen"), encoding="utf-8")
    code2, _ = _collect(store2, capsys, "coder")
    assert code2 == 0 and store2.events("m1")[-1].payload["result"]["summary"] == "from screen"


def test_pty_keeps_real_terminal_exit_code_signal_and_process_group(tmp_path):
    tlog = tmp_path / "pty.log"
    probe = (
        "import json, os, sys; "
        "print(json.dumps({'out_tty': sys.stdout.isatty(), 'err_tty': sys.stderr.isatty(), "
        "'pgid': os.getpgrp()}), flush=True); "
        "raise SystemExit(7)"
    )
    cmd = logfilter.terminal_log_command([sys.executable, "-c", probe], tlog)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            start_new_session=True)
    stdout, _ = proc.communicate(timeout=30)
    assert proc.returncode == 7
    seen = json.loads(stdout.strip())
    assert seen["out_tty"] is True and seen["err_tty"] is True and seen["pgid"] == proc.pid
    assert stat.S_IMODE(tlog.stat().st_mode) == 0o600
    assert json.loads(tlog.read_text(encoding="utf-8").strip()) == seen

    sig_tlog = tmp_path / "sig.log"
    sig_cmd = logfilter.terminal_log_command(
        [sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"],
        sig_tlog,
    )
    sig_done = subprocess.run(sig_cmd, capture_output=True, timeout=30)
    assert sig_done.returncode == -signal.SIGTERM


def test_pty_log_redacts_secrets_and_stays_size_bounded_keeping_tail(tmp_path):
    tlog = tmp_path / "bounded.log"
    result = _result_json(summary="tail survived")
    script = (
        f"print('noise ' * 300); "
        f"print('leak={SYNTH_SECRET}'); "
        f"print({result!r})"
    )
    # Run with a small cap so compaction executes inside the child wrapper.
    boot = (
        "import sys; sys.path.append(sys.argv[1]); import asw.logfilter as lf; "
        "lf.MAX_TERMINAL_LOG = 1024; raise SystemExit(lf.pty_main(sys.argv[2:]))"
    )
    pkg = str(Path(logfilter.__file__).resolve().parents[1])
    cmd = [sys.executable, "-I", "-S", "-c", boot, pkg,
           json.dumps({"log_path": str(tlog)}), sys.executable, "-c", script]
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0
    assert tlog.stat().st_size <= 1024
    assert stat.S_IMODE(tlog.stat().st_mode) == 0o600
    text = tlog.read_text(encoding="utf-8")
    assert SYNTH_SECRET not in text and "tail survived" in text

    # Secret redaction works on normal-sized output too (not dropped by compaction).
    sec_tlog = tmp_path / "secret.log"
    sec_cmd = logfilter.terminal_log_command(
        [sys.executable, "-c", f"print('token={SYNTH_SECRET}')"], sec_tlog,
    )
    subprocess.run(sec_cmd, capture_output=True, text=True, timeout=30, check=True)
    sec_text = sec_tlog.read_text(encoding="utf-8")
    assert SYNTH_SECRET not in sec_text and REDACTED_SECRET in sec_text


def test_fast_exit_without_result_fails_with_redacted_output_tail(tmp_path, capsys, monkeypatch):
    hc = FastExitHerdr()
    store = _setup_mission(tmp_path, monkeypatch, hc)
    _spawn_fast(
        store, tmp_path,
        "s = 'sk-' + 'ant-' + 'A' * 32; print('starting up'); print(f'fatal token={s} missing config')",
    )
    code, out = _collect(store, capsys, "coder")
    assert code == 1 and out["outcome"] == "failed" and out["state"] == "FAILED"
    reason = out["reason"]
    assert reason.startswith("bad_result: ") and "No WorkerResult JSON" in reason
    assert "missing config" in reason and SYNTH_SECRET not in reason
    assert mission_state(store.events("m1")).workers["coder"]["state"] == "FAILED"


def test_terminal_log_enforces_schema_and_refuses_symlinks(tmp_path, capsys, monkeypatch):
    hc = FastExitHerdr()
    store = _setup_mission(tmp_path, monkeypatch, hc)
    bad = json.dumps({"role": "other", "status": "PASS", "summary": "wrong role"})
    _spawn_fast(store, tmp_path, f"print({bad!r})")
    code, out = _collect(store, capsys, "coder")
    assert code == 1 and out["outcome"] == "failed" and "does not match role" in out["reason"]

    # A symlinked terminal log is refused on read.
    store2 = LedgerStore.init(tmp_path / "squad2")
    store2.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    record = _spawn_fast(store2, tmp_path, "pass")
    target = tmp_path / "outside.json"
    target.write_text(_result_json(summary="symlinked"), encoding="utf-8")
    tlog = terminal_log_path_for(record.log_path)
    tlog.unlink()
    os.symlink(target, tlog)
    code2, out2 = _collect(store2, capsys, "coder")
    assert code2 == 1 and out2["outcome"] == "failed"
