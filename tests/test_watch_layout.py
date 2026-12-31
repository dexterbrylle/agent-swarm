"""The watch contract through the CLI, with fixed time and terminal size."""

import os
import pty
import select
import signal
import subprocess
import sys
import time
from io import StringIO
from pathlib import Path
from unicodedata import east_asian_width

import pytest

from _isolation import git_ceiling  # noqa: F401
from _sleep import loop_sleep
from _signals import reset_signals
from asw import cli
from asw.schema import EventType
from asw.store import DB_NAME, LedgerStore

START = "2026-12-19T07:00:00Z"
NOW = "2026-12-19T07:00:05Z"
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    store = LedgerStore.init(tmp_path / "squad", clock=lambda: START)
    store.append("m", EventType.MISSION_INIT, {"objective": "Ship it"})
    monkeypatch.setattr(cli, "utc_now", lambda: NOW)
    monkeypatch.setattr(cli.shutil, "get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    return store


def frame(store, capsys):
    assert cli.main(["watch", "--once", "--squad-dir", str(store.squad_dir)]) == 0
    return capsys.readouterr().out


@pytest.mark.parametrize("tty,once", [(True, False), (False, False), (True, True)])
def test_w1_terminal_frames(ledger, monkeypatch, tty, once):
    class Output(StringIO):
        def isatty(self):
            return tty

    out = Output()
    monkeypatch.setattr(cli.sys, "stdout", out)
    widths = iter((80, 40))
    monkeypatch.setattr(cli.shutil, "get_terminal_size", lambda *args: os.terminal_size((next(widths) if args else 80, 24)))
    ticks = iter((None,))

    def tick(_):
        if next(ticks, False) is False:
            raise KeyboardInterrupt

    monkeypatch.setattr(cli.time, "sleep", loop_sleep(tick))
    assert cli.main(["watch", "--no-render-tui", "--squad-dir", str(ledger.squad_dir),
                     *(["--once"] if once else [])]) == 0
    output = out.getvalue()
    if tty and not once:
        assert output.count("\x1b[H") == output.count("\x1b[J") == 2
        assert output.startswith("\x1b[H") and output.endswith("\x1b[J")
        first, second = (chunk.removeprefix("\x1b[H") for chunk in output.split("\x1b[J")[:-1])
        assert all(line.endswith("\x1b[K") for chunk in (first, second) for line in chunk.splitlines())
        assert "\x1b[2J" not in output
        assert "G1:" in first and "G1:" not in second
    else:
        assert "\x1b" not in output
        assert output.count("asw  m") == (1 if once else 2)


@pytest.mark.parametrize("width", [40, 80])
def test_w2_fits_terminal(ledger, capsys, monkeypatch, width):
    monkeypatch.setattr(cli.shutil, "get_terminal_size", lambda *_: os.terminal_size((width, 24)))
    ledger.append("m", EventType.MISSION_INIT, {"objective": "界" * 100})
    ledger.append("m", EventType.WORKER_SPAWNING, {"model": "界" * 25}, "coder-" + "x" * 55)
    out = frame(ledger, capsys)
    assert all(sum(2 if east_asian_width(c) in ("W", "F") else 1 for c in line) <= width
               for line in out.splitlines())
    assert any(line.startswith("coder-") and "spawning" in line for line in out.splitlines())


def test_w3_action_priority(ledger, capsys, monkeypatch):
    monkeypatch.setattr(cli.shutil, "get_terminal_size", lambda *_: os.terminal_size((40, 24)))
    monkeypatch.setattr(cli, "worker_exited", lambda details: details.get("pid") == 123)
    assert "Next: asw finish" in frame(ledger, capsys)
    ledger.append("m", EventType.WORKER_RUNNING, {}, "live")
    out = frame(ledger, capsys)
    assert "Next: wait for running workers" in out
    assert out.index("Next:") < out.index("\nlive ")
    ledger.append("m", EventType.MISSION_PLAN, {"checklist": ["review"]})
    assert "Next: resolve checklist" in frame(ledger, capsys)
    ledger.append("m", EventType.WORKER_RUNNING, {"pid": 123}, "exited")
    assert "Next: asw collect exited" in frame(ledger, capsys)
    ledger.append("m", EventType.WORKER_FAIL, {}, "broken")
    assert "Next: failed broken" in frame(ledger, capsys)


def test_w3_verification_and_finished(ledger, capsys, monkeypatch):
    ledger.append("m", EventType.WORKER_COMPLETE, {"result": {
        "role": "coder", "status": "PASS", "summary": "", "claims": [{
            "claim_id": "c1", "summary": "fixed", "verdict": "VERIFIED",
            "evidence": {"command": "true", "mode": "REPLAY_VERIFIED", "exit_code": 0},
        }],
    }}, "coder")
    assert "Next: asw verify" in frame(ledger, capsys)
    # Use a separate mission with no outstanding work for the final frame.
    ledger.append("done", EventType.MISSION_INIT)
    ledger.append("done", EventType.MISSION_FINISH)
    monkeypatch.setattr(cli.shutil, "get_terminal_size", lambda *_: os.terminal_size((200, 24)))
    assert f"Next: FINISHED {ledger.squad_dir / 'done' / 'result.json'}" in frame(ledger, capsys)
    monkeypatch.setattr(cli.shutil, "get_terminal_size", lambda *_: os.terminal_size((40, 24)))
    next_line = next(line for line in frame(ledger, capsys).splitlines() if line.startswith("Next:"))
    assert next_line.startswith("Next: FINISHED ") and next_line.endswith("result.json")


@pytest.mark.parametrize("width", [40, 60, 80])
def test_w4_worker_labels_and_columns(ledger, capsys, monkeypatch, width):
    monkeypatch.setattr(cli.shutil, "get_terminal_size", lambda *_: os.terminal_size((width, 24)))
    monkeypatch.setattr(cli, "worker_exited", lambda details: details.get("pid") == 0)
    ledger.append("m", EventType.MISSION_PLAN, {"checklist": ["review"]})
    for role, kind, payload in (
        ("live", EventType.WORKER_RUNNING, {}),
        ("exited", EventType.WORKER_RUNNING, {"pid": 0}),
        ("broken", EventType.WORKER_FAIL, {}),
        ("complete", EventType.WORKER_COMPLETE, {
            "result": {"role": "complete", "status": "PASS", "summary": "", "tokens_used": 123},
        }),
        ("cleaned", EventType.WORKER_REAP, {}),
    ):
        ledger.append("m", EventType.WORKER_SPAWNING, {"model": "sample-model"}, role)
        ledger.append("m", kind, payload, role)
    ledger.append("m", EventType.WORKER_SPAWNING, {}, "starting")
    out = frame(ledger, capsys)
    rows = {line.split()[0]: line.split()[1:] for line in out.splitlines() if line.split()}
    assert "m" in out and "[ACTIVE]" in out and "checks: 0/1" in out
    assert rows["exited"][:2] == ["needs", "collect"]
    assert [rows[r][0] for r in ("live", "broken", "complete", "cleaned", "starting")] == [
        "running", "failed", "done", "reaped", "spawning",
    ]
    if width == 40:
        assert rows["live"] == ["running"]
        assert "gates:" not in out and "latest:" not in out
    else:
        assert rows["live"] == ["running", "sample-model", "5s", "—"]
        assert rows["complete"] == ["done", "sample-model", "—", "123"]
        assert all(f"G{gate}:" in out for gate in range(1, 5))
        assert f"latest: {cli.format_local_time(START)} worker_spawning" in out


@pytest.mark.parametrize("settings", [{"g3_cmd": ["test"]}, {"held_out_bundle": "/private/bundle"}])
def test_w5_g3_lifecycle(ledger, capsys, settings):
    assert "G3:off" in frame(ledger, capsys)
    ledger.append("m", EventType.MISSION_PLAN, {"defaults": settings})
    assert "G3:pending" in frame(ledger, capsys)
    ledger.append("m", EventType.MISSION_FINISH)
    assert "G3:ok" in frame(ledger, capsys)


def test_w5_recorded_g3_failure(ledger, capsys):
    ledger.append("m", EventType.MISSION_FINISH, {"gate_results": {"G3": {"passed": False}}})
    assert "G3:BLOCK" in frame(ledger, capsys)


def test_w6_missing_and_corrupt_ledgers(tmp_path, capsys):
    flags = ["watch", "--once", "--squad-dir", str(tmp_path)]
    assert cli.main(flags) == 0
    missing = capsys.readouterr().out
    assert "waiting" in missing and "no ledger yet" in missing
    (tmp_path / DB_NAME).write_bytes(b"not a database")
    assert cli.main(flags) == 0
    corrupt = capsys.readouterr().out
    assert "cannot read ledger" in corrupt and "no ledger yet" not in corrupt


def test_w7_redacts_new_fields_and_leaves_ledger_alone(ledger, capsys, monkeypatch):
    secret = "synthetic-first-part\nsynthetic-second-part"
    bundle = "/private/held-out-bundle"
    monkeypatch.setenv("WATCH_API_KEY", secret)
    ledger.append("m", EventType.MISSION_PLAN, {"defaults": {
        "held_out_bundle": bundle, "g3_cmd": ["this-command-must-never-run"],
    }})
    ledger.append("m", EventType.WORKER_SPAWNING, {"model": "example " + secret + bundle + "\x1b[2J"}, "coder")
    ledger.append("m", EventType.DECISION, {"result": "raw-worker-output"})

    def no_g3(*args, **kwargs):
        pytest.fail("watch ran G3")

    monkeypatch.setattr(cli, "run_clean_base_g3", no_g3)
    before = ledger.db_path.read_bytes()
    out = frame(ledger, capsys)
    assert f"latest: {cli.format_local_time(START)} decision" in out and "example" in out
    assert all(part not in out for part in (*secret.splitlines(), bundle, "raw-worker-output"))
    assert all(c.isprintable() or c == "\n" for c in out)
    assert ledger.db_path.read_bytes() == before


def test_r1_reap_orphan_and_prioritize_collect(ledger, capsys, monkeypatch):
    monkeypatch.setattr(cli, "utc_now", lambda: "2026-12-19T07:01:01Z")
    monkeypatch.setattr(cli, "worker_exited", lambda details: bool(details.get("pid")))
    ledger.append("m", EventType.WORKER_SPAWNING, {"dispatch_mode": "headless"}, "a-orphan")
    assert "Next: asw reap --role a-orphan" in frame(ledger, capsys)
    ledger.append("m", EventType.WORKER_RUNNING, {"pid": 123}, "z-exited")
    assert "Next: asw collect z-exited" in frame(ledger, capsys)


@pytest.mark.parametrize("width", range(1, 16))
def test_r2_narrow_terminal(ledger, width):
    ledger.append("m", EventType.WORKER_SPAWNING, {}, "worker")
    out = cli.render_dashboard(cli.mission_state(ledger.events("m")), NOW, width=width)
    assert all(sum(cli._watch_char_width(c) for c in line) <= width for line in out.splitlines())


def _read_pipe_or_pty(fd, buf, predicate, timeout, what):
    deadline = time.monotonic() + timeout
    while not predicate(buf):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError(f"timed out waiting for {what}; output={bytes(buf)[-500:]!r}")
        try:
            ready, _, _ = select.select([fd], [], [], min(0.05, remaining))
        except OSError:
            ready = []
        if ready:
            try:
                chunk = os.read(fd, 65536)
            except OSError as exc:
                if exc.errno == 5:
                    chunk = b""
                else:
                    raise
            if not chunk:
                raise AssertionError(f"stream closed while waiting for {what}; output={bytes(buf)[-500:]!r}")
            buf.extend(chunk)


@pytest.mark.parametrize("command", [["watch"], ["status", "--watch"]])
@pytest.mark.parametrize("flags,out_tty,in_tty,tui", [
    ([], True, True, True),
    ([], False, True, False),
    ([], True, False, False),
    ([], False, False, False),
    (["--once"], True, True, False),
    (["--once"], False, False, False),
    (["--no-render-tui"], True, True, False),
    (["--render-tui", "--once"], False, False, True),
])
def test_tui_real_processes_default_pty_and_pipes(ledger, command, flags, out_tty, in_tty, tui):
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(ROOT / "src"), env.get("PYTHONPATH", "")) if p)
    env["NO_COLOR"] = "1"
    env["TERM"] = "xterm-256color"
    argv = [sys.executable, "-m", "asw.cli", *command, *flags,
            "--squad-dir", str(ledger.squad_dir), "--interval", "0.05"]
    opened = []
    master = master_in = master_out = None
    proc = None
    buf = bytearray()
    try:
        if out_tty and in_tty:
            master, slave = pty.openpty()
            opened.append(master)
            proc = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave,
                                    env=env, close_fds=True, process_group=0,
                                    preexec_fn=reset_signals)
            os.close(slave)
            fd = master
        elif out_tty:
            master_out, slave_out = pty.openpty()
            opened.append(master_out)
            proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=slave_out, stderr=slave_out,
                                    env=env, close_fds=True, process_group=0,
                                    preexec_fn=reset_signals)
            os.close(slave_out)
            fd = master_out
        elif in_tty:
            master_in, slave_in = pty.openpty()
            opened.append(master_in)
            proc = subprocess.Popen(argv, stdin=slave_in, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    env=env, close_fds=True, process_group=0,
                                    preexec_fn=reset_signals)
            os.close(slave_in)
            fd = proc.stdout.fileno()
        else:
            proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    env=env, close_fds=True, process_group=0,
                                    preexec_fn=reset_signals)
            fd = proc.stdout.fileno()

        if tui and "--once" not in flags:
            _read_pipe_or_pty(fd, buf, lambda b: b"\x1b[?1049h" in b and b"\x1b[?2026l" in b,
                              5.0, "alternate screen entry")
            os.write(master, b"q")
            _read_pipe_or_pty(fd, buf, lambda b: b"\x1b[?1049l" in b, 5.0, "alternate screen leave")
            assert proc.wait(timeout=5.0) == 0
        elif tui:
            deadline = time.monotonic() + 5.0
            while proc.poll() is None and time.monotonic() < deadline:
                ready, _, _ = select.select([fd], [], [], 0.05)
                if ready:
                    try:
                        buf.extend(os.read(fd, 65536))
                    except OSError:
                        break
            assert proc.wait(timeout=5.0) == 0
            assert b"\x1b[?1049h" not in buf
            assert b"agent-swarm" in buf
        elif "--once" in flags:
            deadline = time.monotonic() + 5.0
            while proc.poll() is None and time.monotonic() < deadline:
                ready, _, _ = select.select([fd], [], [], 0.05)
                if ready:
                    try:
                        buf.extend(os.read(fd, 65536))
                    except OSError:
                        break
            assert proc.wait(timeout=5.0) == 0
            assert b"\x1b[?1049h" not in buf
            assert b"asw  m" in buf and b"Next:" in buf, bytes(buf)
            assert b"agent-swarm" not in buf and b"elapsed:" not in buf, bytes(buf)
        else:
            _read_pipe_or_pty(fd, buf, lambda b: b"asw  m" in b, 5.0, "plain frame")
            assert b"\x1b[?1049h" not in buf
            assert b"agent-swarm" not in buf and b"elapsed:" not in buf
            os.kill(proc.pid, signal.SIGINT)
            assert proc.wait(timeout=5.0) == 0
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                pass
        for fd in opened:
            try:
                os.close(fd)
            except OSError:
                pass


def test_watch_shows_local_time_with_zone_name(tmp_path):
    from asw import tui

    root = tmp_path / "squad"
    store = LedgerStore.init(root, clock=lambda: "2026-12-19T07:00:05Z")
    store.append("m", EventType.MISSION_INIT, {"objective": "Ship it", "done_predicate": "done"})
    env = {**os.environ, "TZ": "Asia/Tokyo", "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    done = subprocess.run(
        [sys.executable, "-m", "asw.cli", "status", "--watch", "--once", "--no-render-tui",
         "--squad-dir", str(root), "--mission-id", "m"],
        capture_output=True, text=True, env=env, timeout=15,
    )
    assert done.returncode == 0, done.stderr
    assert "latest: 2026-12-19 16:00:05 JST mission_init" in done.stdout
    assert "2026-12-19T07:00:05Z" not in done.stdout

    # Check tui.build_snapshot EventLine.timestamp also uses local HH:MM:SS.
    check_tui = (
        "from pathlib import Path; from asw.store import LedgerStore; from asw import tui, cli; "
        f"s = LedgerStore({str(root)!r}); ev = s.events('m'); "
        "snap = tui.build_snapshot(cli.mission_state(ev), '2026-12-19T07:00:10Z', set(), "
        "spellings=[], events=ev, result_path=Path('r.json'), "
        "needs_collect_fn=lambda w, n: False, age_seconds_fn=cli._age_seconds); "
        "print(snap.events[0].timestamp)"
    )
    done_tui = subprocess.run([sys.executable, "-c", check_tui], capture_output=True, text=True, env=env, timeout=15)
    assert done_tui.returncode == 0, done_tui.stderr
    assert done_tui.stdout.strip() == "16:00:05"

