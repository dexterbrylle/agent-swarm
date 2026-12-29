"""Herdr workers that exit before the first screen read still keep their sanitized PTY output."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import select
import signal
import stat
import struct
import subprocess
import sys
import termios
import time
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


def test_pty_keeps_real_terminal_exit_code_signal_and_own_session(tmp_path):
    tlog = tmp_path / "pty.log"
    probe = (
        "import json, os, sys; "
        "print(json.dumps({'out_tty': sys.stdout.isatty(), 'err_tty': sys.stderr.isatty(), "
        "'pid': os.getpid(), 'pgid': os.getpgrp(), 'sid': os.getsid(0)}), flush=True); "
        "raise SystemExit(7)"
    )
    cmd = logfilter.terminal_log_command([sys.executable, "-c", probe], tlog)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            start_new_session=True)
    stdout, _ = proc.communicate(timeout=30)
    assert proc.returncode == 7
    seen = json.loads(stdout.strip())
    assert seen["out_tty"] is True and seen["err_tty"] is True
    assert seen["pgid"] == seen["sid"] == seen["pid"] != proc.pid
    assert stat.S_IMODE(tlog.stat().st_mode) == 0o600
    assert json.loads(tlog.read_text(encoding="utf-8").strip()) == seen

    sig_tlog = tmp_path / "sig.log"
    sig_cmd = logfilter.terminal_log_command(
        [sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"],
        sig_tlog,
    )
    sig_done = subprocess.run(sig_cmd, capture_output=True, timeout=30)
    assert sig_done.returncode == -signal.SIGTERM


def _run_in_real_pty(argv, on_ready, *, timeout=5.0):
    master, slave = os.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    before = termios.tcgetattr(slave)

    def setup():
        os.setsid()
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)

    proc = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave,
                            preexec_fn=setup, close_fds=True)
    os.close(slave)
    # Reopen slave? No, read attrs from master (same tty line settings on macOS/Linux).
    buf = b""
    fired = False
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            r, _, _ = select.select([master], [], [], 0.02)
            if r:
                try:
                    chunk = os.read(master, 65536)
                except OSError as exc:
                    if exc.errno != errno.EIO:
                        raise
                    chunk = b""
                if chunk:
                    buf += chunk
                elif proc.poll() is not None:
                    break
            if not fired and b"READY" in buf:
                fired = True
                on_ready(proc, master)
            if proc.poll() is not None and not r:
                break
        rc = proc.wait(timeout=max(0.1, deadline - time.monotonic()))
        after = termios.tcgetattr(master)
    finally:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.wait(timeout=2)
        os.close(master)
    return rc, buf.decode("utf-8", "replace"), before, after


_COUNT_SCRIPT = (
    "import os, signal, time; "
    "counts = {s.value: 0 for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}; "
    "done = False\n"
    "def h(n, _):\n"
    "    global done\n"
    "    counts[n] += 1\n"
    "    if n == int(os.environ.get('STOP_ON', '0')) or True:\n"
    "        done = True\n"
    "for s in counts: signal.signal(s, h)\n"
    "print('READY', flush=True)\n"
    "t0 = time.monotonic()\n"
    "while not done and time.monotonic() - t0 < 3.0: time.sleep(0.02)\n"
    "time.sleep(0.15)\n"
    "print(f'COUNT={counts[int(os.environ[\"WATCH_SIG\"])]}', flush=True)\n"
)


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
@pytest.mark.parametrize("mode", ["group", "wrapper"])
def test_pty_signal_delivery_count_is_exactly_one(tmp_path, monkeypatch, sig, mode):
    monkeypatch.setenv("WATCH_SIG", str(sig.value))
    tlog = tmp_path / f"{sig.name}-{mode}.log"
    argv = logfilter.terminal_log_command([sys.executable, "-c", _COUNT_SCRIPT], tlog)

    def send(proc, _master):
        if mode == "group":
            os.killpg(proc.pid, sig)
        else:
            os.kill(proc.pid, sig)

    rc, out, before, after = _run_in_real_pty(argv, send)
    assert rc == 0 and "COUNT=1" in out
    assert after == before


def test_pty_ctrl_c_ctrl_backslash_ctrl_z_winch_and_termios_restore(tmp_path, monkeypatch):
    # Ctrl+C gives a counting child exactly one SIGINT.
    monkeypatch.setenv("WATCH_SIG", str(signal.SIGINT.value))
    argv = logfilter.terminal_log_command(
        [sys.executable, "-c", _COUNT_SCRIPT], tmp_path / "ctrlc_count.log",
    )
    rc, out, before, after = _run_in_real_pty(argv, lambda _p, m: os.write(m, b"\x03"))
    assert rc == 0 and "COUNT=1" in out and after == before

    # Ctrl+C ends `sh -c "sleep 3"` immediately by signal 2 (and restores outer termios).
    sh_argv = logfilter.terminal_log_command(
        ["sh", "-c", "echo READY; sleep 3"], tmp_path / "ctrlc_sh.log",
    )
    t0 = time.monotonic()
    rc, _out, before, after = _run_in_real_pty(sh_argv, lambda _p, m: os.write(m, b"\x03"))
    assert rc == -signal.SIGINT and time.monotonic() - t0 < 2.0 and after == before

    # SIGTERM ending the child also restores outer termios.
    term_argv = logfilter.terminal_log_command(
        [sys.executable, "-c", "import time; print('READY', flush=True); time.sleep(3)"],
        tmp_path / "term_restore.log",
    )
    rc, _out, before, after = _run_in_real_pty(
        term_argv, lambda p, _m: os.kill(p.pid, signal.SIGTERM),
    )
    assert rc == -signal.SIGTERM and after == before

    # Ctrl+\ does not leave the wrapper hanging.
    quit_argv = logfilter.terminal_log_command(
        [sys.executable, "-c", "import time; print('READY', flush=True); time.sleep(3)"],
        tmp_path / "ctrl_bs.log",
    )
    t0 = time.monotonic()
    rc, _out, before, after = _run_in_real_pty(quit_argv, lambda _p, m: os.write(m, b"\x1c"))
    assert rc == 128 + signal.SIGQUIT and time.monotonic() - t0 < 2.0 and after == before

    # Ctrl+Z does not leave the wrapper hanging.
    susp_argv = logfilter.terminal_log_command(
        [sys.executable, "-c", "import time; print('READY', flush=True); time.sleep(0.2); print('DONE', flush=True)"],
        tmp_path / "ctrl_z.log",
    )
    rc, out, before, after = _run_in_real_pty(susp_argv, lambda _p, m: os.write(m, b"\x1a"))
    assert rc == 0 and "DONE" in out and after == before

    # Window size changes reach the child via SIGWINCH.
    win_script = (
        "import fcntl, signal, struct, termios, time; got = []\n"
        "def h(*_): got.append(struct.unpack('HHHH', fcntl.ioctl(1, termios.TIOCGWINSZ, b'\\0'*8))[:2])\n"
        "signal.signal(signal.SIGWINCH, h)\n"
        "print('READY', flush=True)\n"
        "t0 = time.monotonic()\n"
        "while not got and time.monotonic() - t0 < 2.0: time.sleep(0.02)\n"
        "print(f'SIZE={got[0]}' if got else 'SIZE=NONE', flush=True)\n"
    )
    win_argv = logfilter.terminal_log_command([sys.executable, "-c", win_script], tmp_path / "winch.log")
    rc, out, before, after = _run_in_real_pty(
        win_argv, lambda _p, m: fcntl.ioctl(m, termios.TIOCSWINSZ, struct.pack("HHHH", 42, 120, 0, 0)),
    )
    assert rc == 0 and "SIZE=(42, 120)" in out and after == before


def test_pty_sigkill_of_wrapper_ends_child_and_grandchild(tmp_path):
    script = (
        "import json, os, signal, subprocess, sys, time\n"
        "signal.signal(signal.SIGHUP, signal.SIG_IGN)\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "gc = subprocess.Popen([sys.executable, '-c', "
        "\"import signal, time; signal.signal(signal.SIGHUP, signal.SIG_IGN); "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(10)\"])\n"
        "print('PIDS=' + json.dumps([os.getpid(), gc.pid]), flush=True)\n"
        "time.sleep(10)\n"
    )
    argv = logfilter.terminal_log_command([sys.executable, "-c", script], tmp_path / "sigkill.log")
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True)
    line = proc.stdout.readline().decode("utf-8", "replace")
    assert line.startswith("PIDS="), line
    child_pid, gc_pid = json.loads(line.split("=", 1)[1])

    def alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        info = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
        return info.returncode == 0 and bool(info.stdout.strip()) and not info.stdout.strip().startswith("Z")

    assert alive(child_pid) and alive(gc_pid)
    os.kill(proc.pid, signal.SIGKILL)
    proc.wait(timeout=2)
    deadline = time.monotonic() + 2.0
    try:
        while time.monotonic() < deadline and (alive(child_pid) or alive(gc_pid)):
            time.sleep(0.05)
        assert not alive(child_pid) and not alive(gc_pid)
    finally:
        for pid in (child_pid, gc_pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def test_pty_log_write_error_stops_log_only(tmp_path):
    tlog = tmp_path / "full.log"
    boot = (
        "import errno, os, sys; sys.path.append(sys.argv[1]); import asw.logfilter as lf; "
        "real_write = os.write\n"
        "def fail_on_log(fd, data):\n"
        "    if lf._ACTIVE_LOG is not None and fd == lf._ACTIVE_LOG._fd:\n"
        "        raise OSError(errno.ENOSPC, 'No space left on device')\n"
        "    return real_write(fd, data)\n"
        "lf._ACTIVE_LOG = None\n"
        "orig_init = lf._TerminalLog.__init__\n"
        "def track_init(self, *a, **kw):\n"
        "    orig_init(self, *a, **kw); lf._ACTIVE_LOG = self\n"
        "lf._TerminalLog.__init__ = track_init\n"
        "os.write = fail_on_log\n"
        "raise SystemExit(lf.pty_main(sys.argv[2:]))"
    )
    pkg = str(Path(logfilter.__file__).resolve().parents[1])
    worker = "print('live-one', flush=True); print('live-two', flush=True); raise SystemExit(42)"
    cmd = [sys.executable, "-I", "-S", "-c", boot, pkg,
           json.dumps({"log_path": str(tlog)}), sys.executable, "-c", worker]
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    assert done.returncode == 42
    assert "live-one" in done.stdout and "live-two" in done.stdout
    assert tlog.read_bytes() == b""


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
