"""Contract tests for the persistent terminal dashboard (``asw watch --render-tui``)."""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import io
import os
import pty
import re
import select
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
import unicodedata
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, tui
from asw.schema import EventType, LedgerEvent
from asw.store import LedgerStore

ROOT = Path(__file__).resolve().parents[1]
START = "2026-12-19T07:00:00Z"
NOW = "2026-12-19T07:00:05Z"

_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")
_ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_ROW_RE = re.compile(r"\x1b\[\d+;1H\x1b\[2K")


def _strip_sgr(text: str) -> str:
    return _SGR_RE.sub("", text)


def _plain(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _char_width(char: str) -> int:
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def _display_width(text: str) -> int:
    return sum(_char_width(c) for c in text)


def _painted_rows(raw: str) -> list[str]:
    return [_plain(part) for part in _ROW_RE.split(raw)[1:]]


def _painted_text(raw: str) -> str:
    return "\n".join(_painted_rows(raw))


class _FakeTTYOut:
    def __init__(self, tty: bool = True):
        self.tty = tty
        self._lock = threading.Lock()
        self._writes: list[tuple[float, str]] = []

    def isatty(self) -> bool:
        return self.tty

    def write(self, text: str) -> int:
        with self._lock:
            self._writes.append((time.monotonic(), text))
        return len(text)

    def flush(self) -> None:
        pass

    def writes(self) -> list[str]:
        with self._lock:
            return [text for _, text in self._writes]

    def raw_frames(self) -> list[str]:
        return [text for text in self.writes() if "\x1b[?2026h" in text]

    def frame_stamps(self) -> list[float]:
        with self._lock:
            return [stamp for stamp, text in self._writes if "\x1b[?2026h" in text]

    def latest_text(self) -> str:
        frames = self.raw_frames()
        return _painted_text(frames[-1]) if frames else ""


class _FakeTTYIn:
    def __init__(self, fd: int | None = None, tty: bool = True):
        self.fd = fd
        self.tty = tty

    def isatty(self) -> bool:
        return self.tty

    def fileno(self) -> int:
        if self.fd is None:
            raise OSError("no fd")
        return self.fd


class _FlagIO(io.StringIO):
    def __init__(self, tty: bool):
        super().__init__()
        self.tty = tty

    def isatty(self) -> bool:
        return self.tty


@pytest.fixture
def fake_termios(monkeypatch):
    calls = {"get": [], "set": [], "cbreak": []}
    monkeypatch.setattr(tui.termios, "tcgetattr", lambda fd: (calls["get"].append(fd) or ["old"]))
    monkeypatch.setattr(tui.termios, "tcsetattr",
                        lambda fd, when, attrs: calls["set"].append((fd, when, attrs)))
    monkeypatch.setattr(tui.tty, "setcbreak", lambda fd: calls["cbreak"].append(fd))
    return calls


def _wait_until(predicate, timeout: float, what: str):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.01)
    raise AssertionError(f"timed out after {timeout}s waiting for {what}")


def _start_driver(body):
    errors: list[BaseException] = []

    def target():
        try:
            body()
        except BaseException as exc:  # noqa: BLE001 - re-raised in the test thread
            errors.append(exc)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread, errors


def _join_driver(thread, errors):
    thread.join(timeout=5)
    assert not thread.is_alive(), "driver thread did not finish"
    if errors:
        raise errors[0]


def _worker(name, role_kind, *, animating=False, state="running", model="model-x"):
    return tui.WorkerRow(name=name, role_kind=role_kind, state=state, animating=animating,
                         model=model, elapsed="00:01", tokens="1.2k")


def _snapshot(*, workers=(), events=(), mode="active", mission_id="m1", status="ACTIVE",
              objective="Ship the mission", next_action="Next: asw finish", result_path="",
              result_ready=False, has_running=None):
    if has_running is None:
        has_running = any(w.animating for w in workers)
    return tui.TuiSnapshot(
        mode=mode, reason="", mission_id=mission_id, status=status, playbook="",
        objective=objective, wave=1, next_action=next_action, checks_done=0, checks_total=0,
        gates=(("G1", "ok"), ("G2", "ok"), ("G3", "pending"), ("G4", "ok")),
        workers=tuple(workers), events=tuple(events), result_path=result_path,
        result_ready=result_ready, event_count=1, has_running=has_running,
    )


def _events(*pairs):
    return tuple(tui.EventLine(timestamp="07:00:00", role_kind=kind, role_name=name,
                               kind="RUN", summary=text) for kind, name, text in pairs)


# --- I-TUI-1: poll / paint decoupling --------------------------------------


def test_itui1_animation_frames_do_not_poll(monkeypatch, fake_termios):
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    monkeypatch.setattr(tui.locale, "getpreferredencoding", lambda *_: "UTF-8")
    snap = _snapshot(workers=(_worker("coder", "worker", animating=True),))
    out = _FakeTTYOut()
    read_fd, write_fd = os.pipe()
    polls: list[float] = []

    def poll(_):
        polls.append(time.monotonic())
        return snap

    def driver():
        try:
            _wait_until(lambda: len(out.raw_frames()) >= 10, 8.0, "10 animation frames")
            assert len(polls) == 1, "animation tick polled the ledger"
        finally:
            os.write(write_fd, b"q")

    thread, errors = _start_driver(driver)
    try:
        code = tui.run_tui(squad_dir=".", mission_id=None, interval=30.0, once=False,
                           poll_fn=poll, env={"TERM": "xterm-256color"}, stdout=out,
                           stdin=_FakeTTYIn(read_fd))
    finally:
        os.close(read_fd)
        os.close(write_fd)
    _join_driver(thread, errors)
    assert code == 0
    assert len(polls) == 1
    frames = out.raw_frames()
    assert len(frames) >= 10
    cycle = (" ◰ ", " ◳ ", " ◲ ", " ◱ ")
    for idx in range(10):
        rows = _painted_rows(frames[idx])
        assert any(row.startswith(cycle[idx % 4]) for row in rows), (
            f"frame {idx} did not show working glyph {cycle[idx % 4]!r}: {rows!r}")
    assert len({glyph for glyph in cycle}) == 4
    assert all("\x1b[?2026h" in frame and frame.endswith("\x1b[?2026l") for frame in frames[:10])


def test_itui1_slow_poll_and_input_burst_do_not_add_polls(monkeypatch, fake_termios):
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    # Slow poll: the next poll is due one interval after the previous poll finished.
    snap = _snapshot(workers=(_worker("coder", "worker"),))
    out = _FakeTTYOut()
    read_fd, write_fd = os.pipe()
    polls: list[tuple[float, float]] = []

    def slow_poll(_):
        start = time.monotonic()
        time.sleep(0.15)
        polls.append((start, time.monotonic()))
        return snap

    def slow_driver():
        try:
            _wait_until(lambda: len(polls) >= 2, 3.0, "second slow poll")
        finally:
            os.write(write_fd, b"q")

    thread, errors = _start_driver(slow_driver)
    try:
        code = tui.run_tui(squad_dir=".", mission_id=None, interval=0.1, once=False,
                           poll_fn=slow_poll, env={"TERM": "xterm-256color"}, stdout=out,
                           stdin=_FakeTTYIn(read_fd))
    finally:
        os.close(read_fd)
        os.close(write_fd)
    _join_driver(thread, errors)
    assert code == 0
    assert polls[1][0] - polls[0][1] >= 0.08, "poll restarted before one interval after the last one"

    # Input burst: toggling events repaints, but does not trigger a poll before the interval.
    out2 = _FakeTTYOut()
    read_fd, write_fd = os.pipe()
    bursts = []

    def burst_poll(_):
        bursts.append(time.monotonic())
        return snap

    def burst_driver():
        try:
            _wait_until(lambda: len(out2.raw_frames()) >= 1, 1.0, "initial frame")
            os.write(write_fd, b"eeeeeeeeeeeeeeee")
            _wait_until(lambda: len(out2.raw_frames()) >= 2, 1.0, "burst repaint")
            assert len(bursts) == 1, "input burst triggered an extra poll"
        finally:
            os.write(write_fd, b"q")

    thread, errors = _start_driver(burst_driver)
    try:
        code = tui.run_tui(squad_dir=".", mission_id=None, interval=30.0, once=False,
                           poll_fn=burst_poll, env={"TERM": "xterm-256color"}, stdout=out2,
                           stdin=_FakeTTYIn(read_fd))
    finally:
        os.close(read_fd)
        os.close(write_fd)
    _join_driver(thread, errors)
    assert code == 0
    assert len(bursts) == 1


def test_itui1_cmd_watch_checks_liveness_and_ledger_once_per_poll(tmp_path, monkeypatch, fake_termios):
    monkeypatch.delenv("ASW_NO_ANIM", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    monkeypatch.setattr(tui.locale, "getpreferredencoding", lambda *_: "UTF-8")

    squad = tmp_path / "squad"
    store = LedgerStore.init(squad, clock=lambda: START)
    store.append("m1", EventType.MISSION_INIT, {"objective": "Live worker mission"})
    store.append("m1", EventType.WORKER_SPAWNING, {"model": "test-model"}, "coder")
    store.append("m1", EventType.WORKER_RUNNING, {"pid": os.getpid()}, "coder")
    (squad / "current").write_text("m1")

    counts = {"needs_collect": 0, "worker_exited": 0, "status_events": 0}
    real_needs_collect = cli._needs_collect
    real_worker_exited = cli.worker_exited
    real_status_events = LedgerStore.status_events

    def tracked_needs_collect(*args, **kwargs):
        counts["needs_collect"] += 1
        return real_needs_collect(*args, **kwargs)

    def tracked_worker_exited(*args, **kwargs):
        counts["worker_exited"] += 1
        return real_worker_exited(*args, **kwargs)

    def tracked_status_events(self, *args, **kwargs):
        counts["status_events"] += 1
        return real_status_events(self, *args, **kwargs)

    monkeypatch.setattr(cli, "_needs_collect", tracked_needs_collect)
    monkeypatch.setattr(cli, "worker_exited", tracked_worker_exited)
    monkeypatch.setattr(LedgerStore, "status_events", tracked_status_events)

    out = _FakeTTYOut()
    read_fd, write_fd = os.pipe()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stdin", _FakeTTYIn(read_fd))

    def driver():
        try:
            _wait_until(lambda: len(out.raw_frames()) >= 5, 5.0, "at least 4 animation frames")
        finally:
            os.write(write_fd, b"q")

    thread, errors = _start_driver(driver)
    try:
        code = cli.main(["watch", "--render-tui", "--squad-dir", str(squad), "--interval", "30"])
    finally:
        os.close(read_fd)
        os.close(write_fd)
    _join_driver(thread, errors)
    assert code == 0
    assert len(out.raw_frames()) >= 5
    assert counts["status_events"] == 1
    assert counts["needs_collect"] == 1
    assert counts["worker_exited"] == 1


# --- I-TUI-2: 0 FPS when idle ----------------------------------------------


def _track_empty_selects(monkeypatch, read_fd: int, polls: list[float]) -> list[tuple[float, float]]:
    real_select = tui.select.select
    empty_wakeups: list[tuple[float, float]] = []

    def wrapped(rlist, wlist, xlist, timeout=None):
        last_poll = polls[-1] if polls else time.monotonic()
        result = real_select(rlist, wlist, xlist, timeout)
        if read_fd in rlist and not (result[0] or result[1] or result[2]):
            empty_wakeups.append((time.monotonic(), last_poll))
        return result

    monkeypatch.setattr(tui.select, "select", wrapped)
    return empty_wakeups


def test_itui2_idle_worker_loop_has_no_animation_repaints(monkeypatch, fake_termios):
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    snap = _snapshot(workers=(_worker("coder", "worker", state="done"),), has_running=False)
    out = _FakeTTYOut()
    read_fd, write_fd = os.pipe()
    polls: list[float] = []
    empty_wakeups = _track_empty_selects(monkeypatch, read_fd, polls)
    seen = {}

    def poll(_):
        polls.append(time.monotonic())
        return snap

    def driver():
        try:
            _wait_until(lambda: len(out.raw_frames()) >= 1, 1.0, "initial paint")
            mid_deadline = time.monotonic() + 0.4
            while time.monotonic() < mid_deadline and len(out.raw_frames()) == 1:
                time.sleep(0.01)
            seen["mid_frames"] = len(out.raw_frames())
            seen["mid_polls"] = len(polls)
            _wait_until(lambda: len(polls) >= 2, 2.0, "second poll")
            _wait_until(lambda: len(out.raw_frames()) >= 2, 1.0, "second poll paint")
            seen["frames"] = len(out.raw_frames())
            seen["polls"] = len(polls)
            seen["stamps"] = out.frame_stamps()
        finally:
            os.write(write_fd, b"q")

    thread, errors = _start_driver(driver)
    try:
        code = tui.run_tui(squad_dir=".", mission_id=None, interval=0.6, once=False,
                           poll_fn=poll, env={"TERM": "xterm-256color"}, stdout=out,
                           stdin=_FakeTTYIn(read_fd))
    finally:
        os.close(read_fd)
        os.close(write_fd)
    _join_driver(thread, errors)
    assert code == 0
    assert seen["mid_frames"] == 1 and seen["mid_polls"] == 1
    assert seen["frames"] == seen["polls"] == 2
    assert seen["stamps"][1] - seen["stamps"][0] >= 0.45, "idle loop woke before the poll interval"
    assert all(ret - last_poll >= 0.6 - 0.05 for ret, last_poll in empty_wakeups), (
        f"idle loop had empty select wakeup before poll was due: {empty_wakeups}")


def test_itui2_paused_has_no_animation_repaints(monkeypatch, fake_termios):
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    snap = _snapshot(workers=(_worker("coder", "worker", animating=True),))
    out = _FakeTTYOut()
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b" ")
    polls: list[float] = []
    empty_wakeups = _track_empty_selects(monkeypatch, read_fd, polls)
    seen = {}

    def poll(_):
        polls.append(time.monotonic())
        return snap

    def driver():
        try:
            _wait_until(lambda: "[PAUSED]" in out.latest_text(), 1.0, "paused repaint")
            _wait_until(lambda: len(polls) >= 3 and len(out.raw_frames()) >= 4, 2.5, "polls while paused")
            seen["frames"] = len(out.raw_frames())
            seen["polls"] = len(polls)
        finally:
            os.write(write_fd, b"q")

    thread, errors = _start_driver(driver)
    try:
        code = tui.run_tui(squad_dir=".", mission_id=None, interval=0.4, once=False,
                           poll_fn=poll, env={"TERM": "xterm-256color"}, stdout=out,
                           stdin=_FakeTTYIn(read_fd))
    finally:
        os.close(read_fd)
        os.close(write_fd)
    _join_driver(thread, errors)
    assert code == 0
    assert seen["polls"] >= 3
    assert seen["frames"] == seen["polls"] + 1
    assert all(ret - last_poll >= 0.4 - 0.05 for ret, last_poll in empty_wakeups), (
        f"paused loop had empty select wakeup before poll was due: {empty_wakeups}")


def test_itui2_asw_no_anim_disables_animation_repaints(monkeypatch, fake_termios):
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    snap = _snapshot(workers=(_worker("coder", "worker", animating=True),))
    out = _FakeTTYOut()
    read_fd, write_fd = os.pipe()
    polls: list[float] = []
    empty_wakeups = _track_empty_selects(monkeypatch, read_fd, polls)
    seen = {}

    def poll(_):
        polls.append(time.monotonic())
        return snap

    def driver():
        try:
            _wait_until(lambda: len(out.raw_frames()) >= 1, 1.0, "initial paint")
            _wait_until(lambda: len(polls) >= 2, 2.0, "second poll")
            _wait_until(lambda: len(out.raw_frames()) >= 2, 1.0, "second paint")
            seen["frames"] = len(out.raw_frames())
            seen["polls"] = len(polls)
            seen["stamps"] = out.frame_stamps()
        finally:
            os.write(write_fd, b"q")

    thread, errors = _start_driver(driver)
    try:
        code = tui.run_tui(squad_dir=".", mission_id=None, interval=0.4, once=False,
                           poll_fn=poll, env={"TERM": "xterm-256color", "ASW_NO_ANIM": "1"},
                           stdout=out, stdin=_FakeTTYIn(read_fd))
    finally:
        os.close(read_fd)
        os.close(write_fd)
    _join_driver(thread, errors)
    assert code == 0
    assert seen["frames"] == seen["polls"] == 2
    assert seen["stamps"][1] - seen["stamps"][0] >= 0.3
    assert all(ret - last_poll >= 0.4 - 0.05 for ret, last_poll in empty_wakeups), (
        f"ASW_NO_ANIM loop had empty select wakeup before poll was due: {empty_wakeups}")


# --- I-TUI-3: strict sanitization -----------------------------------------


def _hostile_snapshot_fixture(tmp_path, monkeypatch):
    secret = "synthetic-first-part\nsynthetic-second-part"
    short_secret = "sec-9x8y"
    bundle = "/ho/b"
    monkeypatch.setenv("WATCH_API_KEY", secret)
    monkeypatch.setenv("WATCH_SHORT_TOKEN", short_secret)
    store = LedgerStore.init(tmp_path / "squad", clock=lambda: START)
    store.append("m", EventType.MISSION_INIT, {"objective": "baseline"})
    store.append("m", EventType.MISSION_PLAN, {"defaults": {
        "held_out_bundle": bundle, "g3_cmd": ["this-command-must-never-run"],
    }})
    store.append("m", EventType.WORKER_SPAWNING, {"model": "spawned"}, "coder")
    events = store.events("m")
    state = cli.mission_state(events)
    escape = "\x1b[2J\x1b]0;title\x07\r\n"
    wide = "界" * 40
    state.mission_id = f"m-{bundle}-{escape}{secret}{wide}"
    state.playbook = bundle
    state.objective = f"obj {bundle} {escape}{secret}{wide}"
    hostile_role = f"coder-{bundle}-{escape}{secret}{wide}"
    state.workers[hostile_role] = {
        "state": "RUNNING",
        "details": {"model": short_secret},
        "spawned_at": START,
        "tokens_used": 12345,
    }
    hostile_event = LedgerEvent(
        seq=events[-1].seq + 1, mission_id="m", event_type=EventType.DECISION,
        timestamp=START, payload={"what": f"event {bundle} {escape}{secret}{wide}"},
        role="lead",
    )
    all_events = [*events, hostile_event]
    spellings = cli.held_out_redactions(state, all_events)
    result_path = tmp_path / "unused.json"
    snap = tui.build_snapshot(
        state, NOW, set(), spellings=spellings, events=all_events,
        result_path=result_path, needs_collect_fn=cli._needs_collect,
        age_seconds_fn=cli._age_seconds,
    )
    return secret, short_secret, bundle, state, spellings, all_events, snap, escape


def test_itui3_untrusted_fields_are_redacted_and_clipped(tmp_path, monkeypatch):
    secret, short_secret, bundle, state, spellings, events, snap, _ = _hostile_snapshot_fixture(tmp_path, monkeypatch)
    hostile_worker = next(w for w in snap.workers if w.name.startswith("coder-"))
    for field in (snap.mission_id, snap.playbook, snap.objective, hostile_worker.name,
                  hostile_worker.model, snap.events[-1].summary):
        assert all(part not in field for part in secret.splitlines() if part)
        assert short_secret not in field
        assert bundle not in field
        assert "\x1b" not in field and "\x07" not in field and "\r" not in field and "\n" not in field
    for width in (20, 40, 60, 79, 80, 120):
        for height in (1, 6, 12, 24):
            frame = tui.render_tui_frame(
                snap, width=width, height=height, frame_idx=0,
                options=tui.TuiOptions(color_mode="truecolor", show_events=True),
            )
            stripped = _strip_sgr(frame)
            assert "\x1b" not in stripped, "untrusted escape leaked into the frame"
            assert "\x07" not in stripped and "\r" not in stripped
            assert all(c.isprintable() or c == "\n" for c in stripped)
            assert all(part not in stripped for part in secret.splitlines() if part)
            assert short_secret not in stripped
            assert bundle not in stripped
            lines = stripped.split("\n")
            assert len(lines) <= height
            assert all(_display_width(line) <= width for line in lines), (width, height, lines)
    width, height = 120, 24
    frame = tui.render_tui_frame(snap, width=width, height=height,
                                 options=tui.TuiOptions(color_mode="truecolor", show_events=True))
    stripped = _strip_sgr(frame)
    assert "obj" in stripped and "coder-" in stripped

    # FINISHED result path is untrusted too; it is displayed only when result.json exists.
    secret_escape = "\x1b[2J\x1b]0;title\x07\r\n"
    result_file = tmp_path / "res" / f"{secret}{secret_escape}{'界' * 5}result.json"
    result_file.parent.mkdir(parents=True)
    result_file.write_text("{}")
    finished = dataclasses.replace(state, status="FINISHED")
    finished_snap = tui.build_snapshot(
        finished, NOW, set(), spellings=spellings, events=events,
        result_path=result_file, needs_collect_fn=cli._needs_collect,
        age_seconds_fn=cli._age_seconds,
    )
    assert finished_snap.result_ready is True
    frame = tui.render_tui_frame(finished_snap, width=80, height=24,
                                 options=tui.TuiOptions(color_mode="truecolor"))
    stripped = _strip_sgr(frame)
    assert "\x1b" not in stripped and "\x07" not in stripped and "\r" not in stripped
    assert all(part not in stripped for part in secret.splitlines() if part)
    assert "FINISHED" in stripped and "result.json" in stripped
    assert all(_display_width(line) <= 80 for line in stripped.split("\n"))
    assert len(stripped.split("\n")) <= 24


def test_itui3_waiting_reason_is_sanitized(monkeypatch):
    secret = "synthetic-waiting-secret"
    monkeypatch.setenv("WATCH_API_KEY", secret)
    snap = tui.waiting_snapshot(
        f"boom \x1b[2J\x1b]0;title\x07\r\n{secret} {'界' * 60}"
    )
    frame = tui.render_tui_frame(snap, width=40, height=10,
                                 options=tui.TuiOptions(color_mode="truecolor"))
    stripped = _strip_sgr(frame)
    assert "\x1b" not in stripped
    assert "\x07" not in stripped and "\r" not in stripped
    assert secret not in stripped
    lines = stripped.split("\n")
    assert len(lines) <= 10 and all(_display_width(line) <= 40 for line in lines)


def test_itui3_error_message_redacted_through_cli(tmp_path, monkeypatch, capsys):
    secret = "synthetic-first-part\nsynthetic-second-part"
    short_secret = "sec-9x8y"
    bundle = "/ho/b"
    monkeypatch.setenv("WATCH_API_KEY", secret)
    monkeypatch.setenv("WATCH_SHORT_TOKEN", short_secret)
    store = LedgerStore.init(tmp_path / "squad", clock=lambda: START)
    store.append("m", EventType.MISSION_INIT, {"objective": "baseline"})
    store.append("m", EventType.MISSION_PLAN, {"defaults": {"held_out_bundle": bundle}})

    def exploding(*args, **kwargs):
        raise ValueError(f"fail {short_secret} {bundle} \x1b[2J\x1b]0;title\x07\r\n{secret} {'界' * 30}")

    monkeypatch.setattr(tui, "build_snapshot", exploding)
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    assert cli.main(["watch", "--render-tui", "--once", "--squad-dir", str(store.squad_dir)]) == 0
    out = capsys.readouterr().out
    assert "asw watch: waiting" in out
    assert all(part not in out for part in secret.splitlines())
    assert short_secret not in out
    assert bundle not in out
    assert "\x1b" not in out and "\x07" not in out and "\r" not in out
    assert all(c.isprintable() or c == "\n" for c in out)


# --- I-TUI-4: read-only lifecycle ------------------------------------------


def test_itui4_watch_lifecycle_holds_finished_and_honors_pin(tmp_path, monkeypatch, fake_termios):
    from asw import store as store_mod

    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    monkeypatch.setattr(tui.locale, "getpreferredencoding", lambda *_: "UTF-8")
    squad = tmp_path / "squad"
    current = squad / "current"
    out = _FakeTTYOut()
    read_fd, write_fd = os.pipe()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stdin", _FakeTTYIn(read_fd))
    checkpoints = {}

    watch_thread = threading.current_thread()
    watch_open_modes: list[str] = []
    real_open_database = store_mod._open_database

    def tracked_open_database(db_path: Path, mode: str, **kwargs):
        if threading.current_thread() is watch_thread:
            watch_open_modes.append(mode)
        return real_open_database(db_path, mode, **kwargs)

    monkeypatch.setattr(store_mod, "_open_database", tracked_open_database)

    def wait_for(needle, timeout=3.0):
        return _wait_until(lambda: needle in out.latest_text(), timeout, f"frame containing {needle!r}")

    def wait_polls(count, timeout=2.0):
        start = len(out.raw_frames())
        _wait_until(lambda: len(out.raw_frames()) >= start + count, timeout, f"{count} new polls")

    def driver():
        try:
            wait_for("asw watch: waiting")
            wait_for("no ledger yet")

            store = LedgerStore.init(squad, clock=lambda: START)
            store.append("m1", EventType.MISSION_INIT, {"objective": "First mission"})
            current.write_text("m1")
            wait_for("First mission")
            wait_for("[ACTIVE]")

            store.append("m1", EventType.MISSION_PLAN, {"wave": 2, "checklist": ["review"]})
            store.append("m1", EventType.WORKER_SPAWNING, {"model": "test-model"}, "coder")
            store.append("m1", EventType.WORKER_RUNNING, {}, "coder")
            wait_for("wave 2")
            wait_for("coder")
            wait_for("running")

            store.append("m1", EventType.WORKER_FAIL, {"reason": "boom"}, "coder")
            wait_for("Next: failed coder")

            store.append("m1", EventType.MISSION_FINISH)
            wait_for("[FINISHED]")
            wait_for("publishing result.json")

            mission_dir = squad / "m1"
            mission_dir.mkdir(exist_ok=True)
            (mission_dir / "result.json").write_text("{}")
            _wait_until(lambda: "publishing" not in out.latest_text()
                        and "result.json" in out.latest_text()
                        and "[FINISHED]" in out.latest_text(), 3.0, "published result")

            current.unlink()
            before_hold = store.db_path.read_bytes()
            held_from = len(out.raw_frames())
            _wait_until(lambda: len(out.raw_frames()) >= held_from + 3, 2.0, "held polls")
            held_frames = [_painted_text(f) for f in out.raw_frames()[held_from:]]
            assert all("[FINISHED]" in frame and "asw watch: waiting" not in frame for frame in held_frames)
            assert all("First mission" in frame for frame in held_frames)
            assert store.db_path.read_bytes() == before_hold

            store.append("m2", EventType.MISSION_INIT, {"objective": "Second mission"})
            current.write_text("m2")
            wait_for("Second mission")
            _wait_until(lambda: "First mission" not in out.latest_text(), 2.0, "switch to second mission")

            os.write(write_fd, b"m")
            wait_for("[PIN]")
            store.append("m3", EventType.MISSION_INIT, {"objective": "Third mission"})
            current.write_text("m3")
            before_pin = store.db_path.read_bytes()
            pinned_from = len(out.raw_frames())
            _wait_until(lambda: len(out.raw_frames()) >= pinned_from + 3, 2.0, "pinned polls")
            pinned_frames = [_painted_text(f) for f in out.raw_frames()[pinned_from:]]
            assert all("[PIN]" in frame for frame in pinned_frames)
            assert all("Second mission" in frame for frame in pinned_frames)
            assert all("Third mission" not in frame for frame in pinned_frames)
            assert store.db_path.read_bytes() == before_pin

            os.write(write_fd, b"m")
            wait_for("Third mission")
            _wait_until(lambda: "[PIN]" not in out.latest_text(), 2.0, "unpin")
            checkpoints["files"] = {p.name: p.read_bytes() for p in squad.iterdir() if p.is_file()}
            checkpoints["ledger"] = store.db_path.read_bytes()
            checkpoints["current"] = current.read_text()
        finally:
            os.write(write_fd, b"q")

    thread, errors = _start_driver(driver)
    try:
        code = cli.main(["watch", "--render-tui", "--squad-dir", str(squad), "--interval", "0.05"])
    finally:
        os.close(read_fd)
        os.close(write_fd)
    _join_driver(thread, errors)
    assert code == 0
    after_files = {p.name: p.read_bytes() for p in squad.iterdir() if p.is_file()}
    assert after_files == checkpoints["files"]
    assert squad.joinpath("ledger.db").read_bytes() == checkpoints["ledger"]
    assert current.read_text() == checkpoints["current"] == "m3"
    assert watch_open_modes, "watch never opened the ledger database"
    assert all(mode == "ro" for mode in watch_open_modes), (
        f"watch opened ledger with non-ro mode: {watch_open_modes!r}")


# --- I-TUI-5: terminal and signal hygiene ----------------------------------


def test_itui5_interactive_entry_paint_restore_and_sigwinch(monkeypatch, fake_termios):
    size = {"dims": (80, 24)}
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size(size["dims"]))
    snap = _snapshot(workers=(_worker("coder", "worker"),))
    out = _FakeTTYOut()
    read_fd, write_fd = os.pipe()
    watched = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGWINCH, signal.SIGTSTP, signal.SIGCONT)
    before_handlers = {sig: signal.getsignal(sig) for sig in watched}

    def driver():
        try:
            _wait_until(lambda: len(out.raw_frames()) >= 1, 2.0, "initial paint")
            size["dims"] = (60, 20)
            os.kill(os.getpid(), signal.SIGWINCH)
            _wait_until(lambda: len(out.raw_frames()) >= 2, 2.0, "SIGWINCH repaint")
        finally:
            os.write(write_fd, b"q")

    thread, errors = _start_driver(driver)
    try:
        code = tui.run_tui(squad_dir=".", mission_id=None, interval=5.0, once=False,
                           poll_fn=lambda _: snap, env={"TERM": "dumb"}, stdout=out,
                           stdin=_FakeTTYIn(read_fd))
        assert os.get_blocking(read_fd) is True, "stdin blocking mode not restored"
    finally:
        os.close(read_fd)
        os.close(write_fd)
    _join_driver(thread, errors)
    assert code == 0
    all_text = "".join(out.writes())
    assert "\x1b[?1049h\x1b[?25l" in all_text
    assert "\x1b[?25h\x1b[?1049l" in all_text
    assert all_text.index("\x1b[?1049h") < all_text.index("\x1b[?1049l")
    assert fake_termios["cbreak"] and len(fake_termios["get"]) == 1
    assert len(fake_termios["set"]) == 1 and fake_termios["set"][0][2] == ["old"]
    for sig in watched:
        assert signal.getsignal(sig) == before_handlers[sig]

    frames = out.raw_frames()
    assert len(frames) >= 2
    first = frames[0]
    assert first.startswith("\x1b[?2026h") and first.endswith("\x1b[?2026l")
    assert "\x1b[1;1H\x1b[2K" in first and "\n" not in first
    rows = _painted_rows(first)
    assert 0 < len(rows) <= 24
    assert first.count("\x1b[2K") == len(rows)
    assert all(_display_width(row) <= 80 for row in rows)

    stamps = out.frame_stamps()
    assert stamps[1] - stamps[0] < 1.5, "SIGWINCH did not repaint promptly"
    second_rows = _painted_rows(frames[1])
    assert len(second_rows) <= 20
    assert all(_display_width(row) <= 60 for row in second_rows)
    assert "[Spc] pause" in _painted_text(frames[1])


def test_itui5_render_never_exceeds_bounds():
    snap = _snapshot(
        mission_id="m-" + "界" * 30,
        objective="obj " + "界" * 30,
        workers=(_worker("coder-" + "界" * 10, "worker", animating=True),),
        events=(tui.EventLine("07:00:00", "lead", "lead", "RUN", "event " + "界" * 20),),
    )
    for width in (1, 10, 40, 59, 60, 79, 80, 120):
        for height in (1, 2, 5, 10, 24):
            for snapshot in (tui.waiting_snapshot("no ledger yet"), snap):
                frame = tui.render_tui_frame(
                    snapshot, width=width, height=height,
                    options=tui.TuiOptions(color_mode="truecolor"),
                )
                lines = _strip_sgr(frame).split("\n")
                assert len(lines) <= height
                assert all(_display_width(line) <= width for line in lines)


_PTY_CHILD = r"""
import sys
from asw import tui

SNAP = tui.TuiSnapshot(
    mode="active", reason="", mission_id="m1", status="ACTIVE", playbook="",
    objective="pty objective", wave=1, next_action="Next: asw finish",
    checks_done=0, checks_total=0, gates=(("G1", "ok"), ("G2", "ok")),
    workers=(tui.WorkerRow("coder", "worker", "running", False, "m", "00:01", "1k"),),
    events=(), result_path="", result_ready=False, event_count=1, has_running=False,
)


def poll(_):
    return SNAP


sys.exit(tui.run_tui(squad_dir=".", mission_id=None, interval=5.0, once=False, poll_fn=poll))
"""


@contextlib.contextmanager
def _pty_child(script: str = _PTY_CHILD):
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    before = termios.tcgetattr(slave)
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(ROOT / "src"), env.get("PYTHONPATH", "")) if p)
    env["NO_COLOR"] = "1"
    env["TERM"] = "xterm-256color"
    proc = subprocess.Popen(
        [sys.executable, "-c", script], stdin=slave, stdout=slave, stderr=slave,
        env=env, close_fds=True, process_group=0,
    )
    try:
        yield master, slave, before, proc
    finally:
        if proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        for fd in (master, slave):
            try:
                os.close(fd)
            except OSError:
                pass


def _read_until(fd: int, buf: bytearray, predicate, timeout: float, what: str):
    deadline = time.monotonic() + timeout
    while True:
        if predicate(buf):
            return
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
                if exc.errno == 5:  # EIO on macOS after slave closes
                    chunk = b""
                else:
                    raise
            if not chunk:
                raise AssertionError(f"pty closed while waiting for {what}; output={bytes(buf)[-500:]!r}")
            buf.extend(chunk)


def _normalized_termios(attrs):
    values = list(attrs)
    values[3] &= ~getattr(termios, "PENDIN", 0)
    return values


def _wait_exit(proc: subprocess.Popen, timeout: float) -> int:
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
        raise AssertionError("child did not exit before deadline")


def test_itui5_pty_enters_and_restores_on_exit_signals():
    cases = [
        ("q", lambda master, proc: os.write(master, b"q"), 0),
        ("KeyboardInterrupt", lambda master, proc: os.kill(proc.pid, signal.SIGINT), 0),
        ("SIGTERM", lambda master, proc: os.kill(proc.pid, signal.SIGTERM), 128 + signal.SIGTERM),
        ("SIGHUP", lambda master, proc: os.kill(proc.pid, signal.SIGHUP), 128 + signal.SIGHUP),
    ]
    for label, action, expected in cases:
        with _pty_child() as (master, slave, before, proc):
            buf = bytearray()
            _read_until(master, buf, lambda b: b"\x1b[?1049h" in b and b"\x1b[?25l" in b
                        and b"\x1b[?2026l" in b, 5.0, f"{label} entry")
            assert termios.tcgetattr(slave) != before, f"{label}: cbreak did not change termios"
            action(master, proc)
            _read_until(master, buf, lambda b: b"\x1b[?25h" in b and b"\x1b[?1049l" in b,
                        5.0, f"{label} restore")
            code = _wait_exit(proc, 5.0)
            assert code == expected, f"{label}: exit status {code} != {expected}"
            assert _normalized_termios(termios.tcgetattr(slave)) == _normalized_termios(before), (
                f"{label}: termios not restored")
            assert os.get_blocking(slave) is True, f"{label}: blocking mode not restored"


def test_itui5_pty_sigtstp_stops_restores_and_continues():
    with _pty_child() as (master, slave, before, proc):
        buf = bytearray()
        _read_until(master, buf, lambda b: b"\x1b[?1049h" in b and b"\x1b[?2026l" in b,
                    5.0, "entry")
        assert termios.tcgetattr(slave) != before
        os.kill(proc.pid, signal.SIGTSTP)
        _read_until(master, buf, lambda b: b"\x1b[?25h" in b and b"\x1b[?1049l" in b,
                    5.0, "SIGTSTP restore")
        deadline = time.monotonic() + 5.0
        stopped = None
        while time.monotonic() < deadline:
            pid, status = os.waitpid(proc.pid, os.WNOHANG | os.WUNTRACED)
            if pid == proc.pid:
                stopped = status
                break
            time.sleep(0.01)
        assert stopped is not None and os.WIFSTOPPED(stopped), "child did not actually stop on SIGTSTP"
        assert _normalized_termios(termios.tcgetattr(slave)) == _normalized_termios(before), (
            "termios not restored while suspended")
        entries = buf.count(b"\x1b[?1049h")
        quiet_deadline = time.monotonic() + 0.2
        while time.monotonic() < quiet_deadline:
            wait = max(0.0, quiet_deadline - time.monotonic())
            ready, _, _ = select.select([master], [], [], min(0.02, wait))
            if ready:
                try:
                    buf.extend(os.read(master, 65536))
                except OSError:
                    pass
            assert buf.count(b"\x1b[?1049h") == entries, "child re-entered the TUI while stopped"

        os.kill(proc.pid, signal.SIGCONT)
        _read_until(master, buf, lambda b: b.count(b"\x1b[?1049h") >= 2
                    and b.count(b"\x1b[?2026l") >= 2, 5.0, "SIGCONT re-entry")
        assert termios.tcgetattr(slave) != before
        os.write(master, b"q")
        _read_until(master, buf, lambda b: b.count(b"\x1b[?1049l") >= 2 and b.count(b"\x1b[?25h") >= 2,
                    5.0, "final restore")
        assert _wait_exit(proc, 5.0) == 0
        assert _normalized_termios(termios.tcgetattr(slave)) == _normalized_termios(before)
        assert os.get_blocking(slave) is True


# --- I-TUI-6: non-TTY and --once -------------------------------------------


def test_itui6_once_missing_ledger_prints_clean_waiting_frame(tmp_path, monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        pytest.fail("termios touched in --once mode")

    monkeypatch.setattr(tui.termios, "tcgetattr", forbidden)
    monkeypatch.setattr(tui.termios, "tcsetattr", forbidden)
    monkeypatch.setattr(tui.tty, "setcbreak", forbidden)
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    missing = tmp_path / "nonexistent-asw-check"
    assert cli.main(["watch", "--render-tui", "--once", "--squad-dir", str(missing)]) == 0
    out = capsys.readouterr().out
    assert "asw watch: waiting" in out
    assert "\x1b" not in out
    assert out.count("asw watch: waiting") == 1


def test_itui6_cli_smoke_once_subprocess(tmp_path):
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(ROOT / "src"), env.get("PYTHONPATH", "")) if p)
    missing = tmp_path / "nonexistent-asw-check"
    done = subprocess.run(
        [sys.executable, "-m", "asw.cli", "watch", "--render-tui", "--once", "--squad-dir", str(missing)],
        capture_output=True, text=True, env=env, timeout=15,
    )
    assert done.returncode == 0
    assert "asw watch: waiting" in done.stdout
    assert "\x1b[?1049h" not in done.stdout
    assert "\x1b[?25l" not in done.stdout


@pytest.mark.parametrize(("once", "out_tty", "in_tty", "env"), [
    (True, True, True, {"TERM": "dumb"}),
    (False, False, True, {"COLORTERM": "truecolor", "TERM": "xterm-256color"}),
    (False, True, False, {"TERM": "dumb"}),
])
def test_itui6_non_tty_or_once_prints_one_clean_frame(monkeypatch, once, out_tty, in_tty, env):
    def forbidden(*args, **kwargs):
        pytest.fail("termios touched in non-interactive mode")

    monkeypatch.setattr(tui.termios, "tcgetattr", forbidden)
    monkeypatch.setattr(tui.termios, "tcsetattr", forbidden)
    monkeypatch.setattr(tui.tty, "setcbreak", forbidden)
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    polls = []
    snap = _snapshot(mission_id="m1", objective="SINGLE_OBJECTIVE_MARKER")

    def poll(_):
        polls.append(time.monotonic())
        return snap

    out = _FlagIO(out_tty)
    inp = _FlagIO(in_tty)
    code = tui.run_tui(squad_dir=".", mission_id=None, interval=1.0, once=once, poll_fn=poll,
                       env=env, stdout=out, stdin=inp)
    assert code == 0 and len(polls) == 1
    text = out.getvalue()
    assert "SINGLE_OBJECTIVE_MARKER" in text
    assert text.count("SINGLE_OBJECTIVE_MARKER") == 1
    assert "\x1b[?1049h" not in text and "\x1b[?25l" not in text
    assert "\x1b[?2026h" not in text
    assert "\x1b" not in text


# --- Identity: roles, icons, animations, color modes ------------------------

_ROLE_SPECS = {
    "lead": ((147, 105, 239), 141, "95", " ◆ ", "<*>",
             (" ◈ ", " ◇ ", " ◆ ", " ◇ "), ("<*>", "(-)", "<+>", "(-)")),
    "worker": ((59, 155, 255), 75, "94", " ■ ", "[#]",
               (" ◰ ", " ◳ ", " ◲ ", " ◱ "), ("[|]", "[/]", "[-]", "[\\]")),
    "scout": ((41, 184, 250), 39, "96", " » ", "|o|",
              ("╲●╱", "─●─", "╱●╲", "─●─"), ("\\o/", "-o-", "/o\\", "-o-")),
    "challenger": ((244, 75, 105), 204, "91", " × ", "!X!",
                   (" ╳ ", " ◇ ", " ✦ ", " ◇ "), (">!<", "-X-", "<!>", "-X-")),
    "reviewer": ((232, 141, 79), 209, "93", " ◎ ", "(o)",
                 ("◉··", "·◉·", "··◉", "·◉·"), ("o..", ".o.", "..o", ".o.")),
    "judge": ((52, 211, 153), 78, "92", " § ", "=^=",
              ("╲▲╱", "═▲═", "╱▲╲", "═▲═"), ("\\^/", "=^=", "/^\\", "=^=")),
}


def _color_code(role: str, mode: str) -> str:
    rgb, c256, c16 = _ROLE_SPECS[role][:3]
    if mode == "truecolor":
        return f"\x1b[38;2;{rgb[0]};{rgb[1]};{rgb[2]}m"
    if mode == "256":
        return f"\x1b[38;5;{c256}m"
    return f"\x1b[{c16}m"


@pytest.mark.parametrize("ascii_only", [False, True])
@pytest.mark.parametrize("color_mode", ["truecolor", "256", "16"])
def test_identity_static_icons_and_distinct_colors(ascii_only, color_mode):
    workers = tuple(_worker(role, role) for role in _ROLE_SPECS)
    raw = tui.render_tui_frame(
        _snapshot(workers=workers), width=120, height=30,
        options=tui.TuiOptions(color_mode=color_mode, ascii_only=ascii_only, show_events=False),
    )
    plain_rows = [_plain(line) for line in raw.split("\n")]
    # Render each role separately to keep row-to-color pairing unambiguous.
    icons = []
    colors = []
    for role, spec in _ROLE_SPECS.items():
        idle = spec[4] if ascii_only else spec[3]
        icons.append(idle)
        assert _display_width(idle) == 3, (role, idle)
        role_raw = tui.render_tui_frame(
            _snapshot(workers=(_worker(role, role),)), width=120, height=30,
            options=tui.TuiOptions(color_mode=color_mode, ascii_only=ascii_only, show_events=False),
        )
        row = next(line for line in role_raw.split("\n") if idle in _strip_sgr(line))
        assert row.startswith(_color_code(role, color_mode)), (role, color_mode, row[:60])
        colors.append(_color_code(role, color_mode))
        assert any(_plain(line).startswith(idle) for line in role_raw.split("\n"))
        # The combined frame must also show this role's static icon.
        assert any(line.startswith(idle) for line in plain_rows), role
    assert len(set(icons)) == 6
    assert len(set(colors)) == 6


@pytest.mark.parametrize("ascii_only", [False, True])
def test_identity_working_animations_four_frames(ascii_only):
    workers = tuple(_worker(role, role, animating=True) for role in _ROLE_SPECS)
    for frame_idx in range(4):
        raw = tui.render_tui_frame(
            _snapshot(workers=workers), width=120, height=30, frame_idx=frame_idx,
            options=tui.TuiOptions(color_mode="none", ascii_only=ascii_only, show_events=False),
        )
        plain = _plain(raw)
        rows = plain.split("\n")
        for role, spec in _ROLE_SPECS.items():
            frames = spec[6] if ascii_only else spec[5]
            glyph = frames[frame_idx]
            assert _display_width(glyph) == 3, (role, glyph)
            assert any(row.startswith(glyph) for row in rows), (role, frame_idx, glyph, rows)
            assert any(_plain(line).startswith(glyph) for line in raw.split("\n"))


def test_identity_classify_role_heuristics():
    assert [tui.classify_role(role) for role in ("LEAD", "Worker", "Scout", "Challenger", "Reviewer", "Judge")] == [
        "lead", "worker", "scout", "challenger", "reviewer", "judge"]
    cases = {
        "mission-lead": "lead",
        "orchestrator": "lead",
        "cartographer": "scout",
        "recon-agent": "scout",
        "explorer": "scout",
        "mapper": "scout",
        "challenger-2": "challenger",
        "adversarial": "challenger",
        "redteam": "challenger",
        "attacker": "challenger",
        "reviewer": "reviewer",
        "auditor": "reviewer",
        "verify": "reviewer",
        "verifier": "reviewer",
        "lens": "reviewer",
        "judge-panel": "judge",
        "arbiter": "judge",
        "panel": "judge",
        "go-core": "worker",
        "tui-design": "worker",
        "coder": "worker",
    }
    for name, expected in cases.items():
        assert tui.classify_role(name) == expected, name


def test_identity_color_modes_and_no_color():
    assert tui.detect_color_mode({"NO_COLOR": "1", "COLORTERM": "truecolor", "TERM": "xterm-256color"},
                                 is_tty=True) == "none"
    assert tui.detect_color_mode({"NO_COLOR": "", "TERM": "xterm-256color"}, is_tty=True) == "256"
    assert tui.detect_color_mode({"TERM": "dumb"}, is_tty=True) == "none"
    assert tui.detect_color_mode({"COLORTERM": "truecolor"}, is_tty=False) == "none"
    assert tui.detect_color_mode({"COLORTERM": "truecolor"}, is_tty=True) == "truecolor"
    assert tui.detect_color_mode({"COLORTERM": "24bit", "TERM": "xterm"}, is_tty=True) == "truecolor"
    assert tui.detect_color_mode({"TERM": "xterm-256color"}, is_tty=True) == "256"
    assert tui.detect_color_mode({"TERM": "xterm"}, is_tty=True) == "16"

    mode = tui.detect_color_mode({"NO_COLOR": "1"}, is_tty=True)
    snap = _snapshot(workers=(_worker("coder", "worker", animating=True),),
                     events=_events(("lead", "lead", "event")))
    for snapshot in (tui.waiting_snapshot("no ledger yet"), snap):
        frame = tui.render_tui_frame(snapshot, width=100, height=24,
                                     options=tui.TuiOptions(color_mode=mode))
        assert "\x1b" not in frame


# --- Regression tests: F1..F5 ----------------------------------------------


def test_fix1_escape_sequences_ignored_and_plain_keys_work(monkeypatch, fake_termios):
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    monkeypatch.setattr(tui.locale, "getpreferredencoding", lambda *_: "UTF-8")
    snap = _snapshot(workers=(_worker("coder", "worker", state="done"),), has_running=False)
    out = _FakeTTYOut()
    read_fd, write_fd = os.pipe()

    def driver():
        try:
            _wait_until(lambda: len(out.raw_frames()) >= 1, 2.0, "initial paint")
            # CSI arrow, SGR mouse wheel, SS3, ESC+char, and several in one read followed by Space.
            os.write(write_fd, b"\x1b[A\x1b[<64;10;10M\x1bOA\x1bOP\x1ba\x1bm ")
            _wait_until(lambda: "[PAUSED]" in out.latest_text(), 2.0, "pause after escape burst")
            latest = out.latest_text()
            assert "[a] ascii" in latest, f"escape sequence toggled ASCII mode: {latest!r}"
            assert "[PIN]" not in latest, f"mouse wheel toggled pin: {latest!r}"
            # Plain 'q' immediately after a CSI sequence still quits.
            os.write(write_fd, b"\x1b[Bq")
        except BaseException:
            os.write(write_fd, b"q")
            raise

    thread, errors = _start_driver(driver)
    try:
        code = tui.run_tui(squad_dir=".", mission_id=None, interval=30.0, once=False,
                           poll_fn=lambda _: snap, env={"TERM": "xterm-256color"},
                           stdout=out, stdin=_FakeTTYIn(read_fd))
    finally:
        os.close(read_fd)
        os.close(write_fd)
    _join_driver(thread, errors)
    assert code == 0


def test_fix1_split_sequences_and_lone_esc_no_idle_wakeup(monkeypatch, fake_termios):
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    monkeypatch.setattr(tui.locale, "getpreferredencoding", lambda *_: "UTF-8")
    snap = _snapshot(workers=(_worker("coder", "worker", state="done"),), has_running=False)
    out = _FakeTTYOut()
    read_fd, write_fd = os.pipe()
    polls: list[float] = []

    def poll(_):
        polls.append(time.monotonic())
        return snap

    def driver():
        try:
            _wait_until(lambda: len(out.raw_frames()) >= 1, 2.0, "initial paint")
            # Split CSI across two reads: ESC then [A.
            os.write(write_fd, b"\x1b")
            time.sleep(0.01)
            os.write(write_fd, b"[A")
            # Split SGR mouse wheel across two reads.
            os.write(write_fd, b"\x1b[<64;")
            time.sleep(0.01)
            os.write(write_fd, b"10;10M")
            # Split SS3 across two reads.
            os.write(write_fd, b"\x1bO")
            time.sleep(0.01)
            os.write(write_fd, b"A")
            # Lone ESC must not add idle wakeups and must not swallow a later 'q'.
            os.write(write_fd, b"\x1b")
            quiet_until = time.monotonic() + 0.25
            while time.monotonic() < quiet_until:
                time.sleep(0.01)
            assert len(out.raw_frames()) == 1, "escape/lone-ESC caused unexpected repaint"
            assert len(polls) == 1, "lone ESC caused extra poll"
            os.write(write_fd, b"q")
        except BaseException:
            os.write(write_fd, b"q")
            raise

    thread, errors = _start_driver(driver)
    try:
        code = tui.run_tui(squad_dir=".", mission_id=None, interval=30.0, once=False,
                           poll_fn=poll, env={"TERM": "xterm-256color"},
                           stdout=out, stdin=_FakeTTYIn(read_fd))
    finally:
        os.close(read_fd)
        os.close(write_fd)
    _join_driver(thread, errors)
    assert code == 0
    assert len(out.raw_frames()) == 1
    assert len(polls) == 1


def test_fix2_ascii_stream_subprocess_and_placeholders(tmp_path):
    squad = tmp_path / "squad"
    store = LedgerStore.init(squad, clock=lambda: START)
    store.append("m1", EventType.MISSION_INIT, {"objective": "Ship café 界"})
    store.append("m1", EventType.WORKER_SPAWNING, {}, "coder")
    (squad / "current").write_text("m1")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(ROOT / "src"), env.get("PYTHONPATH", "")) if p)
    env["PYTHONIOENCODING"] = "ascii"
    done = subprocess.run(
        [sys.executable, "-m", "asw.cli", "watch", "--render-tui", "--once", "--squad-dir", str(squad)],
        capture_output=True, text=True, env=env, timeout=15,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert all(ord(c) < 128 for c in done.stdout), f"non-ASCII leaked: {done.stdout!r}"
    assert "Ship caf? ?" in done.stdout
    assert "—" not in done.stdout
    assert "[#]" in done.stdout
    # Worker row with empty model/elapsed/tokens uses "-" placeholders in ASCII mode.
    coder_row = next(line for line in done.stdout.splitlines() if "coder" in line and "[#]" in line)
    assert coder_row.count(" -") >= 2, coder_row


def test_fix2_stream_encoding_and_painting_path_and_width_bounds(monkeypatch, fake_termios):
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size((60, 14)))
    combining_text = "e\u0301" * 70 + " café 界"
    snap = _snapshot(
        objective=combining_text,
        workers=(tui.WorkerRow("coder", "worker", "done", False, "—", "—", "—"),),
        events=(tui.EventLine("07:00:00", "lead", "lead", "RUN", combining_text),),
        mode="finished", status="FINISHED",
        result_path="/very/long/path/" + ("a" * 80) + "/result.json", result_ready=True,
        has_running=False,
    )

    class _EncodedTTYOut(_FakeTTYOut):
        def __init__(self, encoding: str, tty: bool = True):
            super().__init__(tty=tty)
            self.encoding = encoding

        def write(self, text: str) -> int:
            # Enforce strict stream encoding just like a real TextIOWrapper.
            text.encode(self.encoding)
            return super().write(text)

    # 1. Stream encoding="ascii" overrides UTF-8 locale in both one-shot and interactive painting.
    monkeypatch.setattr(tui.locale, "getpreferredencoding", lambda *_: "UTF-8")
    once_out = _EncodedTTYOut("ascii", tty=False)
    assert tui.run_tui(squad_dir=".", mission_id=None, interval=1.0, once=True,
                       poll_fn=lambda _: snap, env={"TERM": "dumb"},
                       stdout=once_out, stdin=_FakeTTYIn(tty=False)) == 0
    once_text = "".join(once_out.writes())
    assert "—" not in once_text and "…" not in once_text and "..." in once_text
    assert "?" in once_text
    assert all(_display_width(line) <= 60 for line in once_text.rstrip("\n").split("\n"))

    tty_out = _EncodedTTYOut("ascii", tty=True)
    read_fd, write_fd = os.pipe()

    def driver():
        try:
            _wait_until(lambda: len(tty_out.raw_frames()) >= 1, 2.0, "initial ascii paint")
            # Toggle 'a' (unicode mode) on an ASCII stream: must still not raise UnicodeEncodeError.
            os.write(write_fd, b"a")
            _wait_until(lambda: len(tty_out.raw_frames()) >= 2, 2.0, "toggled paint on ascii stream")
        finally:
            os.write(write_fd, b"q")

    thread, errors = _start_driver(driver)
    try:
        code = tui.run_tui(squad_dir=".", mission_id=None, interval=30.0, once=False,
                           poll_fn=lambda _: snap, env={"TERM": "xterm-256color"},
                           stdout=tty_out, stdin=_FakeTTYIn(read_fd))
    finally:
        os.close(read_fd)
        os.close(write_fd)
    _join_driver(thread, errors)
    assert code == 0
    for frame in tty_out.raw_frames():
        rows = _painted_rows(frame)
        assert all(_display_width(row) <= 60 for row in rows)

    # 2. Stream encoding="utf-8" overrides ascii locale and stays byte-identical to UTF-8 render.
    monkeypatch.setattr(tui.locale, "getpreferredencoding", lambda *_: "ascii")
    utf_out = _EncodedTTYOut("utf-8", tty=False)
    assert tui.run_tui(squad_dir=".", mission_id=None, interval=1.0, once=True,
                       poll_fn=lambda _: snap, env={"TERM": "dumb"},
                       stdout=utf_out, stdin=_FakeTTYIn(tty=False)) == 0
    expected = tui.render_tui_frame(
        snap, width=60, height=14, frame_idx=0,
        options=tui.TuiOptions(color_mode="none", ascii_only=False),
    ) + "\n"
    assert "".join(utf_out.writes()) == expected


@pytest.mark.parametrize("width", [60, 80, 100])
@pytest.mark.parametrize("count", [1, 3])
def test_fix3_one_row_worker_budget_shows_more_instead_of_header(width, count):
    workers = tuple(_worker(f"coder-{i}", "worker", state="running") for i in range(count))
    snap = _snapshot(workers=workers)
    frame = tui.render_tui_frame(
        snap, width=width, height=7, frame_idx=0,
        options=tui.TuiOptions(color_mode="none", show_events=False),
    )
    lines = frame.split("\n")
    assert len(lines) <= 7
    assert all(_display_width(line) <= width for line in lines)
    assert f"+{count} more" in frame, f"missing +{count} more in {width}x7 frame:\n{frame}"
    assert "Worker " not in frame, f"header shown instead of +{count} more:\n{frame}"


def test_fix4_pty_sigstop_shell_reset_sigcont_reenters_and_quits():
    with _pty_child() as (master, slave, before, proc):
        buf = bytearray()
        _read_until(master, buf, lambda b: b"\x1b[?1049h" in b and b"\x1b[?25l" in b
                    and b"\x1b[?2026l" in b, 5.0, "entry")
        assert termios.tcgetattr(slave) != before

        # External SIGSTOP (uncatchable) + shell resetting terminal back to line mode.
        os.kill(proc.pid, signal.SIGSTOP)
        deadline = time.monotonic() + 5.0
        stopped = None
        while time.monotonic() < deadline:
            pid, status = os.waitpid(proc.pid, os.WNOHANG | os.WUNTRACED)
            if pid == proc.pid:
                stopped = status
                break
            time.sleep(0.01)
        assert stopped is not None and os.WIFSTOPPED(stopped), "child did not stop on SIGSTOP"

        termios.tcsetattr(slave, termios.TCSADRAIN, before)
        assert _normalized_termios(termios.tcgetattr(slave)) == _normalized_termios(before)

        os.kill(proc.pid, signal.SIGCONT)
        _read_until(
            master, buf,
            lambda b: b.count(b"\x1b[?1049h") >= 2
            and b.count(b"\x1b[?25l") >= 2
            and b.count(b"\x1b[?2026l") >= 2,
            5.0, "SIGCONT re-entry after SIGSTOP",
        )
        assert termios.tcgetattr(slave) != before, "cbreak not re-entered after SIGCONT"

        # Single 'q' (no newline) must quit immediately in cbreak mode and restore original termios.
        os.write(master, b"q")
        _read_until(master, buf, lambda b: b"\x1b[?25h" in b and b"\x1b[?1049l" in b,
                    5.0, "exit restore")
        assert _wait_exit(proc, 5.0) == 0
        assert _normalized_termios(termios.tcgetattr(slave)) == _normalized_termios(before)


def test_fix5_checklist_resolved_event_prefers_item_id_then_id(tmp_path):
    store = LedgerStore.init(tmp_path / "squad", clock=lambda: START)
    store.append("m1", EventType.MISSION_INIT, {"objective": "Checklist test"})
    store.append("m1", EventType.CHECKLIST_RESOLVED, {"item_id": "chk-item-42"}, "lead")
    store.append("m1", EventType.CHECKLIST_RESOLVED, {"item_id": "chk-preferred", "id": "chk-ignored"}, "lead")
    store.append("m1", EventType.CHECKLIST_RESOLVED, {"id": "chk-legacy-7"}, "lead")
    store.append("m1", EventType.CHECKLIST_RESOLVED, {}, "lead")
    events = store.events("m1")
    state = cli.mission_state(events)
    snap = tui.build_snapshot(
        state, NOW, set(), spellings=[], events=events,
        result_path=tmp_path / "result.json",
        needs_collect_fn=cli._needs_collect,
        age_seconds_fn=cli._age_seconds,
    )
    check_summaries = [ev.summary for ev in snap.events if ev.kind == "CHECK"]
    assert check_summaries == ["chk-item-42", "chk-preferred", "chk-legacy-7", "checklist resolved"]
    frame = tui.render_tui_frame(
        snap, width=100, height=24, frame_idx=0,
        options=tui.TuiOptions(color_mode="none", show_events=True),
    )
    assert "chk-item-42" in frame
    assert "chk-preferred" in frame
    assert "chk-legacy-7" in frame


# --- Regression tests: G1 (FIX6) and G2 (FIX7) -----------------------------


_PTY_POLLING_CHILD = r"""
import sys
from asw import tui

count = 0


def poll(_):
    global count
    count += 1
    return tui.TuiSnapshot(
        mode="active", reason="", mission_id="m1", status="ACTIVE", playbook="",
        objective=f"POLL_MARKER_{count}", wave=count, next_action="Next: asw finish",
        checks_done=0, checks_total=0, gates=(("G1", "ok"), ("G2", "ok")),
        workers=(tui.WorkerRow("coder", "worker", "done", False, "m", "00:01", "1k"),),
        events=(), result_path="", result_ready=False, event_count=count, has_running=False,
    )


sys.exit(tui.run_tui(squad_dir=".", mission_id=None, interval=0.1, once=False, poll_fn=poll))
"""


def test_fix6_pty_sigstop_queued_key_sigcont_does_not_freeze():
    with _pty_child(_PTY_POLLING_CHILD) as (master, slave, before, proc):
        buf = bytearray()
        _read_until(master, buf, lambda b: b"\x1b[?1049h" in b and b"POLL_MARKER_1" in b
                    and b"\x1b[?2026l" in b, 5.0, "initial poll and paint")
        assert termios.tcgetattr(slave) != before

        # Stop the child, queue a key on the master, reset the terminal, then resume.
        os.kill(proc.pid, signal.SIGSTOP)
        deadline = time.monotonic() + 5.0
        stopped = None
        while time.monotonic() < deadline:
            pid, status = os.waitpid(proc.pid, os.WNOHANG | os.WUNTRACED)
            if pid == proc.pid:
                stopped = status
                break
            time.sleep(0.01)
        assert stopped is not None and os.WIFSTOPPED(stopped), "child did not stop on SIGSTOP"

        os.write(master, b"x")
        termios.tcsetattr(slave, termios.TCSADRAIN, before)
        assert _normalized_termios(termios.tcgetattr(slave)) == _normalized_termios(before)

        entries_before = buf.count(b"\x1b[?1049h")
        paints_before = buf.count(b"\x1b[?2026l")
        polls_before = max(int(m) for m in re.findall(rb"POLL_MARKER_(\d+)", buf))

        os.kill(proc.pid, signal.SIGCONT)

        # Must repaint promptly and keep polling without any further key.
        _read_until(
            master, buf,
            lambda b: b.count(b"\x1b[?1049h") > entries_before
            and b.count(b"\x1b[?2026l") > paints_before,
            2.0, "prompt repaint after SIGCONT with queued key",
        )
        target_poll = f"POLL_MARKER_{polls_before + 2}".encode("ascii")
        _read_until(master, buf, lambda b: target_poll in b, 3.0,
                    "continued polling after SIGCONT without further key")
        assert termios.tcgetattr(slave) != before

        os.write(master, b"q")
        _read_until(master, buf, lambda b: b"\x1b[?25h" in b and b"\x1b[?1049l" in b,
                    5.0, "exit restore")
        assert _wait_exit(proc, 5.0) == 0
        assert _normalized_termios(termios.tcgetattr(slave)) == _normalized_termios(before)


def test_fix6_stale_readable_stdin_does_not_block_loop(monkeypatch, fake_termios):
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    snap = _snapshot(workers=(_worker("coder", "worker", state="done"),), has_running=False)
    out = _FakeTTYOut()
    read_fd, write_fd = os.pipe()
    real_select = tui.select.select
    injected = {"done": False}
    polls: list[float] = []

    def poll(_):
        polls.append(time.monotonic())
        return snap

    def spurious_select(rlist, wlist, xlist, timeout=None):
        if read_fd in rlist and not injected["done"]:
            injected["done"] = True
            return ([read_fd], [], [])
        return real_select(rlist, wlist, xlist, timeout)

    monkeypatch.setattr(tui.select, "select", spurious_select)

    def driver():
        try:
            _wait_until(lambda: len(polls) >= 2, 2.0, "second poll after stale readable stdin")
        finally:
            os.write(write_fd, b"q")

    thread, errors = _start_driver(driver)
    try:
        code = tui.run_tui(squad_dir=".", mission_id=None, interval=0.1, once=False,
                           poll_fn=poll, env={"TERM": "xterm-256color"},
                           stdout=out, stdin=_FakeTTYIn(read_fd))
    finally:
        os.close(read_fd)
        os.close(write_fd)
    _join_driver(thread, errors)
    assert code == 0
    assert injected["done"] is True
    assert len(polls) >= 2


def test_fix7_incomplete_csi_and_ss3_expire_without_swallowing_later_key():
    # Cut-off CSI expires after ~0.5s; a key 30s later is not swallowed.
    parser = tui._KeyParser()
    assert parser.feed(b"\x1b[", 10.0) == []
    assert parser.feed(b"q", 40.0) == ["q"]

    parser = tui._KeyParser()
    assert parser.feed(b"\x1b[1;5", 10.0) == []
    assert parser.feed(b"q", 10.6) == ["q"]

    # Cut-off SS3 expires after ~0.5s; a key 30s later is not swallowed.
    parser = tui._KeyParser()
    assert parser.feed(b"\x1bO", 10.0) == []
    assert parser.feed(b"q", 40.0) == ["q"]

    parser = tui._KeyParser()
    assert parser.feed(b"\x1bO", 10.0) == []
    assert parser.feed(b"q", 10.6) == ["q"]

    # Sequences split across slow reads within 0.5s still parse as escape sequences.
    parser = tui._KeyParser()
    assert parser.feed(b"\x1b[", 10.0) == []
    assert parser.feed(b"1;5", 10.25) == []
    assert parser.feed(b"A", 10.45) == []
    assert parser.feed(b"q", 10.46) == ["q"]

    parser = tui._KeyParser()
    assert parser.feed(b"\x1bO", 10.0) == []
    assert parser.feed(b"P", 10.3) == []
    assert parser.feed(b"q", 10.31) == ["q"]


@pytest.mark.parametrize("prefix", [b"\x1b[", b"\x1bO"])
def test_fix7_incomplete_escape_in_run_tui_adds_no_wakeup_and_quits_later(monkeypatch, fake_termios, prefix):
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    snap = _snapshot(workers=(_worker("coder", "worker", state="done"),), has_running=False)
    out = _FakeTTYOut()
    read_fd, write_fd = os.pipe()
    real_select = tui.select.select
    empty_wakeups: list[float] = []

    def tracking_select(rlist, wlist, xlist, timeout=None):
        res = real_select(rlist, wlist, xlist, timeout)
        if read_fd in rlist and not (res[0] or res[1] or res[2]):
            empty_wakeups.append(time.monotonic())
        return res

    monkeypatch.setattr(tui.select, "select", tracking_select)

    def driver():
        try:
            _wait_until(lambda: len(out.raw_frames()) >= 1, 2.0, "initial paint")
            os.write(write_fd, prefix)
            time.sleep(0.6)
            assert empty_wakeups == [], f"incomplete escape {prefix!r} caused idle wakeup"
            os.write(write_fd, b"q")
        except BaseException:
            os.write(write_fd, b"q")
            raise

    thread, errors = _start_driver(driver)
    try:
        code = tui.run_tui(squad_dir=".", mission_id=None, interval=30.0, once=False,
                           poll_fn=lambda _: snap, env={"TERM": "xterm-256color"},
                           stdout=out, stdin=_FakeTTYIn(read_fd))
    finally:
        os.close(read_fd)
        os.close(write_fd)
    _join_driver(thread, errors)
    assert code == 0
    assert empty_wakeups == []


# --- Regression tests: REV-1 (FIX9), REV-2 (FIX10), REV-3 (FIX11) ---------


def _has_unread(fd: int) -> bool:
    return bool(select.select([fd], [], [], 0.0)[0])


def _drain_available(fd: int, buf: bytearray) -> None:
    while True:
        ready, _, _ = select.select([fd], [], [], 0.0)
        if not ready:
            return
        try:
            chunk = os.read(fd, 65536)
        except OSError:
            return
        if not chunk:
            return
        buf.extend(chunk)


# A Linux pty never blocks in TCSADRAIN, so the child may exit before the second signal;
# the exit code and restored terminal are still checked there.
PTY_HOLDS_DRAIN = sys.platform == "darwin"


def test_fix9_pty_sigwinch_during_drain_restores_termios():
    with _pty_child() as (master, slave, before, proc):
        buf = bytearray()
        _read_until(master, buf, lambda b: b"\x1b[?1049h" in b and b"\x1b[?25l" in b
                    and b"\x1b[?2026l" in b, 5.0, "entry")
        _drain_available(master, buf)
        assert termios.tcgetattr(slave) != before

        # Stop reading master so tcsetattr(TCSADRAIN) blocks waiting for the leave escape to drain.
        os.write(master, b"q")
        _wait_until(lambda: _has_unread(master), 5.0, "leave bytes queued on pty")
        time.sleep(0.05)
        assert proc.poll() is None or not PTY_HOLDS_DRAIN, "child exited before drain completed"

        proc.send_signal(signal.SIGWINCH)
        time.sleep(0.05)
        assert proc.poll() is None or not PTY_HOLDS_DRAIN, "SIGWINCH interrupted tcsetattr(TCSADRAIN)"

        _read_until(master, buf, lambda b: b"\x1b[?25h" in b and b"\x1b[?1049l" in b,
                    5.0, "leave restore after SIGWINCH")
        assert _wait_exit(proc, 5.0) == 0
        assert _normalized_termios(termios.tcgetattr(slave)) == _normalized_termios(before)
        assert os.get_blocking(slave) is True


def test_fix9_pty_second_sigint_during_exit_restores_terminal():
    with _pty_child() as (master, slave, before, proc):
        buf = bytearray()
        _read_until(master, buf, lambda b: b"\x1b[?1049h" in b and b"\x1b[?25l" in b
                    and b"\x1b[?2026l" in b, 5.0, "entry")
        _drain_available(master, buf)
        assert termios.tcgetattr(slave) != before

        # First SIGINT starts exit; stop reading master so child holds in _leave()'s tcsetattr(TCSADRAIN).
        os.kill(proc.pid, signal.SIGINT)
        _wait_until(lambda: _has_unread(master), 5.0, "leave bytes queued after first SIGINT")
        time.sleep(0.05)
        assert proc.poll() is None or not PTY_HOLDS_DRAIN, "child exited before drain completed"

        # Second SIGINT during exit must not abort _leave() or raise KeyboardInterrupt out of run_tui.
        proc.send_signal(signal.SIGINT)
        time.sleep(0.05)
        assert proc.poll() is None or not PTY_HOLDS_DRAIN, "second SIGINT aborted tcsetattr(TCSADRAIN)"

        _read_until(master, buf, lambda b: b"\x1b[?25h" in b and b"\x1b[?1049l" in b,
                    5.0, "leave restore after double SIGINT")
        assert _wait_exit(proc, 5.0) == 0
        assert b"KeyboardInterrupt" not in buf
        assert _normalized_termios(termios.tcgetattr(slave)) == _normalized_termios(before)
        assert os.get_blocking(slave) is True


_PTY_SLOW_POLL_CHILD = r"""
import sys, time
from asw import tui

SNAP = tui.TuiSnapshot(
    mode="active", reason="", mission_id="m1", status="ACTIVE", playbook="",
    objective="slow poll", wave=1, next_action="Next: asw finish",
    checks_done=0, checks_total=0, gates=(("G1", "ok"), ("G2", "ok")),
    workers=(tui.WorkerRow("coder", "worker", "running", False, "m", "00:01", "1k"),),
    events=(), result_path="", result_ready=False, event_count=1, has_running=False,
)
calls = 0


def poll(_):
    global calls
    calls += 1
    if calls == 2:
        sys.stdout.write("IN_SLOW_POLL")
        sys.stdout.flush()
        time.sleep(5.0)
    return SNAP


sys.exit(tui.run_tui(squad_dir=".", mission_id=None, interval=0.05, once=False, poll_fn=poll))
"""


def test_fix9_pty_sigint_quits_promptly_during_poll():
    with _pty_child(_PTY_SLOW_POLL_CHILD) as (master, slave, before, proc):
        buf = bytearray()
        _read_until(master, buf, lambda b: b"IN_SLOW_POLL" in b, 5.0, "slow poll entry")
        started = time.monotonic()
        os.kill(proc.pid, signal.SIGINT)
        _read_until(master, buf, lambda b: b"\x1b[?25h" in b and b"\x1b[?1049l" in b,
                    2.0, "prompt restore on SIGINT during poll")
        assert _wait_exit(proc, 2.0) == 0
        assert time.monotonic() - started < 2.0, "SIGINT did not interrupt slow poll promptly"
        assert _normalized_termios(termios.tcgetattr(slave)) == _normalized_termios(before)
        assert os.get_blocking(slave) is True


def test_fix9_sigint_handler_and_mask_restored_on_exit(monkeypatch, fake_termios):
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    snap = _snapshot(workers=(_worker("coder", "worker", state="done"),), has_running=False)
    out = _FakeTTYOut()
    read_fd, write_fd = os.pipe()
    prev_sigint = signal.getsignal(signal.SIGINT)
    prev_mask = signal.pthread_sigmask(signal.SIG_BLOCK, set()) if hasattr(signal, "pthread_sigmask") else None

    def driver():
        try:
            _wait_until(lambda: len(out.raw_frames()) >= 1, 2.0, "initial paint")
        finally:
            os.write(write_fd, b"q")

    thread, errors = _start_driver(driver)
    try:
        code = tui.run_tui(squad_dir=".", mission_id=None, interval=5.0, once=False,
                           poll_fn=lambda _: snap, env={"TERM": "dumb"},
                           stdout=out, stdin=_FakeTTYIn(read_fd))
    finally:
        os.close(read_fd)
        os.close(write_fd)
    _join_driver(thread, errors)
    assert code == 0
    assert signal.getsignal(signal.SIGINT) == prev_sigint
    if prev_mask is not None:
        assert signal.pthread_sigmask(signal.SIG_BLOCK, set()) == prev_mask


def test_fix10_read_nonblocking_restores_blocking_on_interrupt_after_set_blocking(monkeypatch):
    read_fd, write_fd = os.pipe()
    real_set_blocking = os.set_blocking

    def interrupting_set_blocking(fd: int, blocking: bool) -> None:
        real_set_blocking(fd, blocking)
        if fd == read_fd and not blocking:
            raise KeyboardInterrupt

    monkeypatch.setattr(tui.os, "set_blocking", interrupting_set_blocking)
    try:
        assert os.get_blocking(read_fd) is True
        with pytest.raises(KeyboardInterrupt):
            tui._read_nonblocking(read_fd, 4096)
        assert os.get_blocking(read_fd) is True, "O_NONBLOCK was not restored after interrupt"
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_fix11_large_escape_burst_does_not_toggle_ascii(monkeypatch, fake_termios):
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    monkeypatch.setattr(tui.locale, "getpreferredencoding", lambda *_: "UTF-8")
    snap = _snapshot(workers=(_worker("coder", "worker", state="done"),), has_running=False)
    out = _FakeTTYOut()
    read_fd, write_fd = os.pipe()
    polls = {"count": 0}

    def slow_poll(_):
        polls["count"] += 1
        if polls["count"] == 2:
            # 22 up-arrows = 66 bytes: a 64-byte read ends on ESC, then the next poll sleeps 80ms.
            os.write(write_fd, b"\x1b[A" * 22)
        elif polls["count"] >= 3:
            time.sleep(0.08)
        return snap

    def driver():
        try:
            _wait_until(lambda: polls["count"] >= 5, 2.0, "polls after escape burst")
        finally:
            os.write(write_fd, b"q")

    thread, errors = _start_driver(driver)
    try:
        code = tui.run_tui(squad_dir=".", mission_id=None, interval=0.0001, once=False,
                           poll_fn=slow_poll, env={"TERM": "xterm-256color"},
                           stdout=out, stdin=_FakeTTYIn(read_fd))
    finally:
        os.close(read_fd)
        os.close(write_fd)
    _join_driver(thread, errors)
    assert code == 0
    assert "[a] ascii" in out.latest_text()
    assert all("[a] unicode" not in _painted_text(f) for f in out.raw_frames()), (
        "escape burst split across reads and toggled ASCII mode")


# --- Review fixes: B1-B8 ----------------------------------------------------


@contextlib.contextmanager
def _orphan_pty_child(script: str = _PTY_CHILD):
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(ROOT / "src"), env.get("PYTHONPATH", "")) if p)
    env["NO_COLOR"] = "1"
    env["TERM"] = "xterm-256color"
    proc = subprocess.Popen(
        [sys.executable, "-c", script], stdin=slave, stdout=slave, stderr=slave,
        env=env, close_fds=True, start_new_session=True,
    )
    try:
        yield master, slave, proc
    finally:
        if proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        for fd in (master, slave):
            try:
                os.close(fd)
            except OSError:
                pass


def test_b1_orphaned_watcher_ignores_sigstp_and_keeps_repainting():
    with _orphan_pty_child(_PTY_POLLING_CHILD) as (master, slave, proc):
        buf = bytearray()
        _read_until(master, buf, lambda b: b"\x1b[?1049h" in b and b"POLL_MARKER_1" in b
                    and b"\x1b[?2026l" in b, 5.0, "orphan entry and first paint")
        entries, leaves = buf.count(b"\x1b[?1049h"), buf.count(b"\x1b[?1049l")
        os.kill(proc.pid, signal.SIGTSTP)
        os.kill(proc.pid, signal.SIGCONT)
        _read_until(master, buf, lambda b: b"POLL_MARKER_3" in b, 3.0,
                    "repainting after ignored SIGTSTP")
        assert os.waitpid(proc.pid, os.WNOHANG | os.WUNTRACED)[0] == 0, "child stopped on SIGTSTP"
        assert buf.count(b"\x1b[?1049h") == entries, "orphaned watcher re-entered alternate screen"
        assert buf.count(b"\x1b[?1049l") == leaves, "orphaned watcher left alternate screen"
        os.write(master, b"q")
        _read_until(master, buf, lambda b: b.count(b"\x1b[?1049l") > leaves, 5.0, "final leave")
        assert _wait_exit(proc, 5.0) == 0
        assert os.get_blocking(slave) is True


def test_b2_sigwinch_repaints_last_snapshot_during_slow_poll(monkeypatch, fake_termios):
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size(size["dims"]))
    monkeypatch.setattr(tui.locale, "getpreferredencoding", lambda *_: "UTF-8")
    size = {"dims": (80, 24)}
    snap = _snapshot(objective="RESIZE_SNAPSHOT", workers=(_worker("coder", "worker"),))
    out = _FakeTTYOut()
    read_fd, write_fd = os.pipe()
    polls = {"count": 0}
    result: dict = {}

    def slow_poll(_):
        polls["count"] += 1
        if polls["count"] == 2:
            time.sleep(3.0)
        return snap

    def driver():
        try:
            deadline = time.monotonic() + 3.0
            while polls["count"] < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            before = len(out.raw_frames())
            size["dims"] = (60, 20)
            started = time.monotonic()
            os.kill(os.getpid(), signal.SIGWINCH)
            deadline = started + 0.3
            while len(out.raw_frames()) <= before and time.monotonic() < deadline:
                time.sleep(0.005)
            result["delay"] = time.monotonic() - started if len(out.raw_frames()) > before else None
            result["rows"] = _painted_rows(out.raw_frames()[-1]) if out.raw_frames() else []
        finally:
            os.kill(os.getpid(), signal.SIGINT)

    thread, errors = _start_driver(driver)
    try:
        code = tui.run_tui(squad_dir=".", mission_id=None, interval=0.05, once=False,
                           poll_fn=slow_poll, env={"TERM": "xterm-256color"}, stdout=out,
                           stdin=_FakeTTYIn(read_fd))
    finally:
        os.close(read_fd)
        os.close(write_fd)
    _join_driver(thread, errors)
    assert code == 0
    assert result["delay"] is not None and result["delay"] < 0.3, (
        f"no prompt resize repaint during slow poll: {result}")
    assert all(_display_width(row) <= 60 for row in result["rows"])
    assert any("RESIZE_SNAPSHOT" in row for row in result["rows"])


@pytest.mark.parametrize(("sig", "expected"), [
    (signal.SIGINT, 0), (signal.SIGTERM, 128 + signal.SIGTERM), (signal.SIGHUP, 128 + signal.SIGHUP),
])
def test_b2_stop_signals_quit_promptly_during_slow_poll(sig, expected):
    with _pty_child(_PTY_SLOW_POLL_CHILD) as (master, slave, before, proc):
        buf = bytearray()
        _read_until(master, buf, lambda b: b"IN_SLOW_POLL" in b, 5.0, "slow poll entry")
        started = time.monotonic()
        os.kill(proc.pid, sig)
        _read_until(master, buf, lambda b: b"\x1b[?25h" in b and b"\x1b[?1049l" in b,
                    1.0, "prompt restore during slow poll")
        code = _wait_exit(proc, 1.0)
        assert time.monotonic() - started < 1.0
        assert code == expected
        assert _normalized_termios(termios.tcgetattr(slave)) == _normalized_termios(before)
        assert os.get_blocking(slave) is True


def test_b3_tui_view_keeps_shown_mission_when_current_removed(tmp_path, monkeypatch, fake_termios):
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    monkeypatch.setattr(tui.locale, "getpreferredencoding", lambda *_: "UTF-8")
    squad = tmp_path / "squad"
    store = LedgerStore.init(squad, clock=lambda: START)
    store.append("a", EventType.MISSION_INIT, {"objective": "Mission A"})
    store.append("b", EventType.MISSION_INIT, {"objective": "Mission B newer"})
    current = squad / "current"
    current.write_text("a")
    out = _FakeTTYOut()
    read_fd, write_fd = os.pipe()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stdin", _FakeTTYIn(read_fd))

    def driver():
        try:
            _wait_until(lambda: "Mission A" in out.latest_text(), 3.0, "mission A")
            current.unlink()
            _wait_until(lambda: "Mission B newer" in out.latest_text(), 1.0, "stale switch to B")
        except AssertionError:
            pass
        finally:
            os.write(write_fd, b"q")

    thread, errors = _start_driver(driver)
    try:
        code = cli.main(["watch", "--render-tui", "--squad-dir", str(squad), "--interval", "0.05"])
    finally:
        os.close(read_fd)
        os.close(write_fd)
    _join_driver(thread, errors)
    assert code == 0
    frames = [_painted_text(f) for f in out.raw_frames()]
    after_a = frames[next(i for i, f in enumerate(frames) if "Mission A" in f):]
    assert all("Mission A" in f and "Mission B newer" not in f for f in after_a)


def test_b5_no_color_when_either_stream_is_not_a_tty():
    snap = _snapshot(mission_id="m1", objective="NO_COLOR_MARKER")
    for out_tty, in_tty in ((True, False), (False, True)):
        out, inp = _FlagIO(out_tty), _FlagIO(in_tty)
        code = tui.run_tui(squad_dir=".", mission_id=None, interval=1.0, once=False,
                           poll_fn=lambda _: snap, stdout=out, stdin=inp,
                           env={"TERM": "xterm-256color", "COLORTERM": "truecolor"})
        assert code == 0
        text = out.getvalue()
        assert "NO_COLOR_MARKER" in text
        assert "\x1b" not in text


def test_b6_mission_elapsed_in_header_and_frozen_when_finished(tmp_path):
    squad = tmp_path / "squad"
    times = iter(["2026-12-19T07:00:00Z", "2026-12-19T07:00:05Z", "2026-12-19T07:00:05Z"])
    store = LedgerStore.init(squad, clock=lambda: next(times))
    store.append("m", EventType.MISSION_INIT, {"objective": "elapsed"})
    store.append("m", EventType.MISSION_PLAN, {"wave": 2})
    events = store.events("m")
    state = cli.mission_state(events)
    snap = tui.build_snapshot(state, NOW, set(), spellings=[], events=events,
                              result_path=tmp_path / "result.json",
                              needs_collect_fn=cli._needs_collect, age_seconds_fn=cli._age_seconds)
    frame = tui.render_tui_frame(snap, width=60, height=12,
                                 options=tui.TuiOptions(color_mode="none", show_events=False))
    line = frame.split("\n")[1]
    assert line.rstrip().endswith("wave 2 elapsed: 00:05  0 running  0 done  0 failed"), line

    finished_times = iter(["2026-12-19T07:00:00Z", "2026-12-19T08:01:05Z"])
    done = LedgerStore.init(tmp_path / "done", clock=lambda: next(finished_times))
    done.append("m", EventType.MISSION_INIT, {"objective": "finished"})
    done.append("m", EventType.MISSION_FINISH)
    done_events = done.events("m")
    done_state = cli.mission_state(done_events)
    done_snap = tui.build_snapshot(done_state, "2026-12-19T09:30:00Z", set(), spellings=[],
                                   events=done_events, result_path=tmp_path / "result.json",
                                   needs_collect_fn=cli._needs_collect, age_seconds_fn=cli._age_seconds)
    done_frame = tui.render_tui_frame(done_snap, width=60, height=12,
                                      options=tui.TuiOptions(color_mode="none", show_events=False))
    assert "elapsed: 01:01:05" in done_frame.split("\n")[1]


def test_b7_events_fill_pane_and_more_counts_every_ledger_event(tmp_path):
    store = LedgerStore.init(tmp_path / "squad", clock=lambda: START)
    store.append("m", EventType.MISSION_INIT, {"objective": "events"})
    for index in range(1, 13):
        store.append("m", EventType.DECISION, {"what": f"EVT-{index:02d}"})
    events = store.events("m")
    state = cli.mission_state(events)
    snap = tui.build_snapshot(state, NOW, set(), spellings=[], events=events,
                              result_path=tmp_path / "result.json",
                              needs_collect_fn=cli._needs_collect, age_seconds_fn=cli._age_seconds)
    tall = tui.render_tui_frame(snap, width=80, height=30,
                                options=tui.TuiOptions(color_mode="none", show_events=True))
    assert all(f"EVT-{index:02d}" in tall for index in range(1, 13))
    short = tui.render_tui_frame(snap, width=80, height=14,
                                 options=tui.TuiOptions(color_mode="none", show_events=True))
    lines = short.split("\n")
    assert len(lines) <= 14 and all(_display_width(line) <= 80 for line in lines)
    shown = [index for index in range(1, 13) if f"EVT-{index:02d}" in short]
    assert shown and max(shown) == 12
    assert f"+{len(events) - len(shown)} more" in short, short


# --- Review fix defects D3-D6 and D8 ----------------------------------------


def test_d3_nested_sigwinch_repaints_with_newest_size(monkeypatch, fake_termios):
    size = {"dims": (80, 24)}
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size(size["dims"]))
    monkeypatch.setattr(tui.locale, "getpreferredencoding", lambda *_: "UTF-8")
    snap = _snapshot(objective="RESIZE_NEST " + "x" * 60, workers=(_worker("coder", "worker"),))
    out = _FakeTTYOut()
    read_fd, write_fd = os.pipe()
    polls = {"count": 0}
    painted = {"nested": False}
    real_paint_tty = tui._paint_tty
    result: dict = {}

    def paint_tty(out_stream, frame, rows):
        if polls["count"] == 2 and not painted["nested"] and "RESIZE_NEST" in frame:
            painted["nested"] = True
            size["dims"] = (60, 20)
            os.kill(os.getpid(), signal.SIGWINCH)
        return real_paint_tty(out_stream, frame, rows)

    monkeypatch.setattr(tui, "_paint_tty", paint_tty)

    def slow_poll(_):
        polls["count"] += 1
        if polls["count"] == 2:
            time.sleep(1.0)
        return snap

    def driver():
        try:
            _wait_until(lambda: polls["count"] >= 2, 3.0, "slow poll entry")
            before = len(out.raw_frames())
            os.kill(os.getpid(), signal.SIGWINCH)
            deadline = time.monotonic() + 0.4
            while len(out.raw_frames()) < before + 2 and time.monotonic() < deadline:
                time.sleep(0.005)
            time.sleep(0.02)
            frames = out.raw_frames()
            result["count"] = len(frames) - before
            result["rows"] = _painted_rows(frames[-1]) if frames else []
        finally:
            os.kill(os.getpid(), signal.SIGINT)

    thread, errors = _start_driver(driver)
    try:
        code = tui.run_tui(squad_dir=".", mission_id=None, interval=0.05, once=False,
                           poll_fn=slow_poll, env={"TERM": "xterm-256color"}, stdout=out,
                           stdin=_FakeTTYIn(read_fd))
    finally:
        os.close(read_fd)
        os.close(write_fd)
    _join_driver(thread, errors)
    assert code == 0
    assert result["count"] >= 2 and result["rows"]
    assert all(_display_width(row) <= 60 for row in result["rows"]), result["rows"]
    assert any("RESIZE_NEST" in row for row in result["rows"])


def test_d4_stop_signal_before_poll_starts_does_not_call_poll(monkeypatch, fake_termios):
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    monkeypatch.setattr(tui.locale, "getpreferredencoding", lambda *_: "UTF-8")
    snap = _snapshot(workers=(_worker("coder", "worker"),))
    out = _FakeTTYOut()
    read_fd, write_fd = os.pipe()
    calls = []

    def stop_during_entry(_fd):
        os.kill(os.getpid(), signal.SIGINT)

    monkeypatch.setattr(tui.tty, "setcbreak", stop_during_entry)
    try:
        code = tui.run_tui(squad_dir=".", mission_id=None, interval=5.0, once=False,
                           poll_fn=lambda _: calls.append(1) or snap,
                           env={"TERM": "xterm-256color"}, stdout=out, stdin=_FakeTTYIn(read_fd))
    finally:
        os.close(read_fd)
        os.close(write_fd)
    assert code == 0
    assert calls == [], "poll ran after a stop signal arrived during terminal entry"
    assert out.raw_frames() == []


def test_d5_stop_during_suspend_restore_exits_without_stopping(monkeypatch, fake_termios):
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    monkeypatch.setattr(tui.locale, "getpreferredencoding", lambda *_: "UTF-8")
    snap = _snapshot(workers=(_worker("coder", "worker"),))
    out = _FakeTTYOut()
    read_fd, write_fd = os.pipe()
    real_kill = os.kill
    sent = []
    fired = {"tc": False}

    def fake_kill(pid, sig):
        sent.append(sig)
        return 0

    def interrupting_tcsetattr(fd, when, attrs):
        if not fired["tc"]:
            fired["tc"] = True
            # Aimed at this thread, so it pends behind _leave's mask. A process-wide kill can land on
            # another thread and reach the handler only after run_tui has checked for it.
            signal.raise_signal(signal.SIGINT)

    monkeypatch.setattr(tui, "_job_control_orphaned", lambda: False)
    monkeypatch.setattr(tui.os, "kill", fake_kill)
    monkeypatch.setattr(tui.termios, "tcsetattr", interrupting_tcsetattr)

    def driver():
        try:
            _wait_until(lambda: len(out.raw_frames()) >= 1, 2.0, "initial paint")
            signal.pthread_kill(threading.main_thread().ident, signal.SIGTSTP)
            _wait_until(lambda: fired["tc"], 2.0, "suspend restore")  # an early q would skip the suspend
        finally:
            os.write(write_fd, b"q")

    thread, errors = _start_driver(driver)
    try:
        code = tui.run_tui(squad_dir=".", mission_id=None, interval=5.0, once=False,
                           poll_fn=lambda _: snap, env={"TERM": "xterm-256color"},
                           stdout=out, stdin=_FakeTTYIn(read_fd))
        _join_driver(thread, errors)  # before the close: its q is still on the way
    finally:
        os.close(read_fd)
        os.close(write_fd)
    assert code == 0
    assert signal.SIGTSTP not in sent, "process sent itself SIGTSTP after a stop arrived during restore"


def test_d6_ctrl_z_under_same_group_wrapper_restores_and_stops():
    import shlex

    script = r"""
import os, sys
from asw import tui

print(f"WATCHER_PID={os.getpid()}", flush=True)
polls = 0


def poll(_):
    global polls
    polls += 1
    return tui.TuiSnapshot(
        mode="active", reason="", mission_id="m1", status="ACTIVE", playbook="",
        objective=f"WRAPPED_POLL_{polls}", wave=polls, next_action="Next: asw finish",
        checks_done=0, checks_total=0, gates=(("G1", "ok"), ("G2", "ok")),
        workers=(tui.WorkerRow("coder", "worker", "done", False, "m", "00:01", "1k"),),
        events=(), result_path="", result_ready=False, event_count=polls, has_running=False,
    )


sys.exit(tui.run_tui(squad_dir=".", mission_id=None, interval=0.1, once=False, poll_fn=poll))
"""
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    before = termios.tcgetattr(slave)
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(ROOT / "src"), env.get("PYTHONPATH", "")) if p)
    env["NO_COLOR"] = "1"
    env["TERM"] = "xterm-256color"
    wrapper = f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}; :"
    proc = subprocess.Popen(["/bin/sh", "-c", wrapper], stdin=slave, stdout=slave, stderr=slave,
                            env=env, close_fds=True, process_group=0)
    buf = bytearray()
    try:
        _read_until(master, buf, lambda b: b"WATCHER_PID=" in b and b"\x1b[?2026l" in b,
                    5.0, "wrapped watcher entry")
        watcher_pid = int(re.search(rb"WATCHER_PID=(\d+)", buf).group(1))
        entries = buf.count(b"\x1b[?1049h")
        os.kill(watcher_pid, signal.SIGTSTP)
        _read_until(master, buf, lambda b: b.count(b"\x1b[?1049l") > 0, 2.0,
                    "screen restore on Ctrl-Z under wrapper")
        deadline = time.monotonic() + 2.0
        state = ""
        while time.monotonic() < deadline:
            state = subprocess.run(["ps", "-o", "stat=", "-p", str(watcher_pid)],
                                   capture_output=True, text=True, check=False).stdout.strip()
            if state.startswith("T"):
                break
            time.sleep(0.02)
        assert state.startswith("T"), f"wrapped watcher was not stopped by Ctrl-Z: state={state!r}"
        assert _normalized_termios(termios.tcgetattr(slave)) == _normalized_termios(before)
        os.kill(watcher_pid, signal.SIGCONT)
        _read_until(master, buf, lambda b: b.count(b"\x1b[?1049h") > entries
                    and b.count(b"\x1b[?2026l") >= 2, 2.0, "resume after Ctrl-Z")
        os.write(master, b"q")
        _read_until(master, buf, lambda b: b.count(b"\x1b[?1049l") >= 2, 2.0, "final leave")
        assert proc.wait(timeout=5.0) == 0
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        if proc.poll() is None:
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                pass
        for fd in (master, slave):
            try:
                os.close(fd)
            except OSError:
                pass


def test_e1_ctrl_z_then_fg_under_wrapper_reenters(tmp_path):
    import shlex
    import shutil

    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is required for the interactive wrapper regression")
    squad = tmp_path / "squad"
    store = LedgerStore.init(squad)
    store.append("fixture", EventType.MISSION_INIT, {"objective": "foreground test"})

    prompt, enter, leave, paint = (
        b"REVIEW_PROMPT> ", b"\x1b[?1049h", b"\x1b[?1049l", b"\x1b[?2026l")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (str(ROOT / "src"), env.get("PYTHONPATH", "")) if p)
    env.update({"PS1": prompt.decode(), "TERM": "xterm-256color", "NO_COLOR": "1"})
    shell_pid, master = pty.fork()
    if shell_pid == 0:
        os.environ.update(env)
        os.execl(bash, "bash", "--noprofile", "--norc", "-i")
    fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    output = bytearray()

    def expect(token, start, timeout=3.0):
        _read_until(master, output, lambda data: token in data[start:], timeout, repr(token))

    def find_watcher():
        rows = subprocess.run(["ps", "-ww", "-eo", "pid=,command="],
                              capture_output=True, text=True, check=False).stdout
        for line in rows.splitlines():
            parts = line.strip().split(None, 1)
            if (len(parts) == 2 and str(squad) in parts[1]
                    and "-m asw.cli watch" in parts[1] and "/bin/sh -c" not in parts[1]):
                return int(parts[0])
        return None

    try:
        expect(prompt, 0)
        argv = [sys.executable, "-m", "asw.cli", "watch", "--squad-dir", str(squad),
                "--interval", "0.1"]
        job = "/bin/sh -c " + shlex.quote(shlex.join(argv) + "; :")
        os.write(master, (job + "\n").encode())
        expect(paint, 0)
        expect(enter, 0)
        watcher_pid = find_watcher()
        assert watcher_pid is not None, "could not find the wrapped watcher process"

        for _ in range(2):
            start = len(output)
            os.write(master, b"\x1a")
            expect(prompt, start)
            expect(leave, start)
            deadline = time.monotonic() + 2.0
            state = ""
            while time.monotonic() < deadline:
                state = subprocess.run(["ps", "-o", "stat=", "-p", str(watcher_pid)],
                                       capture_output=True, text=True, check=False).stdout.strip()
                if state.startswith("T"):
                    break
                time.sleep(0.02)
            assert state.startswith("T"), f"wrapped watcher was not stopped by Ctrl-Z: {state!r}"
            time.sleep(0.15)
            resume = len(output)
            os.write(master, b"fg\n")
            expect(b"/bin/sh -c ", resume)
            expect(enter, resume, 2.0)
            expect(paint, resume, 2.0)

        start = len(output)
        os.write(master, b"q")
        expect(leave, start)
        expect(prompt, start)
    finally:
        try:
            os.close(master)
        except OSError:
            pass
        try:
            os.kill(shell_pid, signal.SIGHUP)
        except OSError:
            pass
        rows = subprocess.run(["ps", "-ww", "-eo", "pid=,command="],
                              capture_output=True, text=True, check=False).stdout
        for line in rows.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) == 2 and str(squad) in parts[1]:
                try:
                    os.kill(int(parts[0]), signal.SIGKILL)
                except OSError:
                    pass
        deadline = time.monotonic() + 3.0
        while True:
            try:
                pid, _ = os.waitpid(shell_pid, os.WNOHANG)
            except ChildProcessError:
                break
            if pid == shell_pid:
                break
            if time.monotonic() >= deadline:
                try:
                    os.kill(shell_pid, signal.SIGKILL)
                except OSError:
                    pass
                try:
                    os.waitpid(shell_pid, 0)
                except OSError:
                    pass
                break
            time.sleep(0.02)


def test_d8_snapshot_builds_only_newest_200_event_lines(tmp_path):
    store = LedgerStore.init(tmp_path / "squad", clock=lambda: START)
    store.append("m", EventType.MISSION_INIT, {"objective": "many events"})
    for index in range(1, 250):
        store.append("m", EventType.DECISION, {"what": f"EVT-{index:03d}"})
    events = store.events("m")
    state = cli.mission_state(events)
    snap = tui.build_snapshot(state, NOW, set(), spellings=[], events=events,
                              result_path=tmp_path / "result.json",
                              needs_collect_fn=cli._needs_collect, age_seconds_fn=cli._age_seconds)
    assert snap.event_count == 250
    assert len(snap.events) == 200
    assert snap.events[0].summary == "EVT-050" and snap.events[-1].summary == "EVT-249"
    frame = tui.render_tui_frame(snap, width=80, height=14,
                                 options=tui.TuiOptions(color_mode="none", show_events=True))
    shown = sum(f"EVT-{index:03d}" in frame for index in range(1, 250))
    assert shown > 0
    assert f"+{250 - shown} more" in frame, frame


_PTY_STALE_CONT_CHILD = r"""
import sys, time
from asw import tui

SNAP = tui.TuiSnapshot(
    mode="active", reason="", mission_id="m1", status="ACTIVE", playbook="",
    objective="stale cont", wave=1, next_action="Next: asw finish",
    checks_done=0, checks_total=0, gates=(("G1", "ok"), ("G2", "ok")),
    workers=(tui.WorkerRow("coder", "worker", "running", False, "m", "00:01", "1k"),),
    events=(), result_path="", result_ready=False, event_count=1, has_running=False,
)
calls = 0


def poll(_):
    global calls
    calls += 1
    if calls == 2:
        sys.stdout.write("IN_SLOW_POLL")
        sys.stdout.flush()
        time.sleep(1.5)
    return SNAP


sys.exit(tui.run_tui(squad_dir=".", mission_id=None, interval=0.05, once=False, poll_fn=poll))
"""


def test_g1_sigcont_before_ctrl_z_during_slow_poll_still_stops():
    with _pty_child(_PTY_STALE_CONT_CHILD) as (master, slave, before, proc):
        buf = bytearray()
        _read_until(master, buf, lambda b: b"IN_SLOW_POLL" in b and b"\x1b[?1049h" in b
                    and b"\x1b[?2026l" in b, 5.0, "slow poll entry")
        entries = buf.count(b"\x1b[?1049h")
        leaves = buf.count(b"\x1b[?1049l")
        paints = buf.count(b"\x1b[?2026l")
        os.kill(proc.pid, signal.SIGCONT)
        time.sleep(0.2)
        os.kill(proc.pid, signal.SIGTSTP)

        deadline = time.monotonic() + 4.0
        stopped = None
        while time.monotonic() < deadline:
            pid, status = os.waitpid(proc.pid, os.WNOHANG | os.WUNTRACED)
            if pid == proc.pid:
                stopped = status
                break
            ready, _, _ = select.select([master], [], [], 0.02)
            if ready:
                try:
                    chunk = os.read(master, 65536)
                except OSError:
                    chunk = b""
                if chunk:
                    buf.extend(chunk)
        assert stopped is not None and os.WIFSTOPPED(stopped), (
            "child did not stop on Ctrl-Z after a stale SIGCONT during a slow poll")

        drain_deadline = time.monotonic() + 0.3
        while time.monotonic() < drain_deadline:
            ready, _, _ = select.select([master], [], [], 0.05)
            if not ready:
                continue
            try:
                chunk = os.read(master, 65536)
            except OSError:
                break
            if not chunk:
                break
            buf.extend(chunk)
        assert buf.count(b"\x1b[?1049l") > leaves, "screen was not restored before stopping"
        assert buf.count(b"\x1b[?1049h") == entries, (
            "child re-entered the alternate screen instead of stopping after Ctrl-Z")
        assert _normalized_termios(termios.tcgetattr(slave)) == _normalized_termios(before)
        stop_leaves = buf.count(b"\x1b[?1049l")

        os.kill(proc.pid, signal.SIGCONT)
        _read_until(master, buf, lambda b: b.count(b"\x1b[?1049h") > entries
                    and b.count(b"\x1b[?2026l") > paints, 3.0, "re-entry after SIGCONT")
        os.write(master, b"q")
        _read_until(master, buf, lambda b: b.count(b"\x1b[?1049l") > stop_leaves, 5.0,
                    "final leave")
        assert _wait_exit(proc, 5.0) == 0


# --- Worker log viewer (redesign, PR 20) ---


def test_worker_log_follow_navigation_and_history(tmp_path, monkeypatch, fake_termios):
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size((90, 18)))
    root = tmp_path / "squad"
    store = LedgerStore.init(root, clock=lambda: START)
    store.append("m1", EventType.MISSION_INIT, {"objective": "Follow workers"})
    (root / "current").write_text("m1")
    logs = root / "m1" / "logs"
    logs.mkdir(parents=True)
    for name in ("alpha", "beta"):
        token = name[0] * 32
        path = logs / f"{name}-{token}.log"
        path.write_text(f"{name} output\n")
        store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": token}, name)
        store.append("m1", EventType.WORKER_RUNNING,
                     {"pid": os.getpid(), "spawn_token": token, "log_path": str(path)}, name)

    read_fd, write_fd = os.pipe()
    out = _FakeTTYOut()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stdin", _FakeTTYIn(read_fd))
    monkeypatch.setenv("ASW_NO_ANIM", "1")

    def wait_for(marker):
        _wait_until(lambda: marker in out.latest_text(), 2, marker)

    def driver():
        try:
            wait_for("alpha output")
            os.write(write_fd, b"\x1b[B")
            wait_for("beta output")
            assert "alpha output" not in out.latest_text()
            path.write_text("".join(f"record {n:02d}\n" for n in range(30)))
            wait_for("record 29")
            os.write(write_fd, b"\r")
            wait_for("[Enter] back")
            os.write(write_fd, b"k")
            wait_for("History log")
            assert "record 29" not in out.latest_text()
            path.write_text("replacement output")
            os.write(write_fd, b"g")
            wait_for("replacement output")
            os.write(write_fd, b"\t")
            wait_for("alpha output")
            os.write(write_fd, b"\r")
            wait_for("Follow workers")
        finally:
            os.write(write_fd, b"q")

    thread, errors = _start_driver(driver)
    try:
        assert cli.main(["watch", "--squad-dir", str(root), "--interval", "0.05"]) == 0
    finally:
        os.close(read_fd)
        os.close(write_fd)
    _join_driver(thread, errors)


def test_worker_tail_is_confined_bounded_and_redacted(tmp_path, monkeypatch):
    from asw.watch_log import TAIL_BYTES, worker_tail

    token = "a" * 32
    logs = tmp_path / "mission" / "logs"
    logs.mkdir(parents=True)
    path = logs / f"coder-{token}.log"
    outside = tmp_path / "outside"
    outside.write_text("private")
    monkeypatch.setenv("ASW_TEST_SECRET_TOKEN", "never-display-this-secret")

    def read():
        return worker_tail(tmp_path, "mission", "coder",
                           {"spawn_token": token, "log_path": str(outside)}, ["hidden/path"])

    path.symlink_to(outside)
    assert read() == ("Log unavailable.",)
    path.unlink()
    path.write_text("x" * TAIL_BYTES + "\n\x1b[31mvisible\x1b[0m\x07\nnever-display-this-secret hidden/path")
    text = "\n".join(read())
    assert "visible" in text and len(text) < 100
    for value in ("private", "never-display-this-secret", "hidden/path", "\x1b", "\x07"):
        assert value not in text


def test_selected_worker_stays_visible_in_compact_table():
    workers = tuple(_worker(f"agent-{n}", "worker") for n in range(25))
    for width in (40, 60, 80, 144):
        opts = tui.TuiOptions(color_mode="none", selected=24, log=("界" * 100 + " last",))
        frame = tui.render_tui_frame(_snapshot(workers=workers), width=width, height=20, options=opts)
        assert "> agent-24" in frame and "last" in frame
        assert all(_display_width(line) <= width for line in frame.splitlines())
        assert len(frame.splitlines()) <= 20


@pytest.mark.parametrize(("line", "expected"), [
    ('{"item":{"type":"command_execution","command":"pytest -q"}}', "command_execution  pytest -q"),
    ('{"message":{"role":"assistant","content":[{"text":"Checking tests"}]}}', "assistant  Checking tests"),
    ('{"type":"result","result":"ok\\u001b[2J"}', "result  ok [2J"),
    ('{"type":"partial"', '{"type":"partial"'),
    ("  indented text", "  indented text"),
])
def test_worker_preview_preserves_unknown_records_and_strips_controls(line, expected):
    from asw.watch_log import preview_line

    assert preview_line(line) == expected


# --- Merge: worker-log viewer with the signal and mission-following fixes ---


def _slow_log_run(monkeypatch, driver_body, *, slow_seconds=3.0):
    """Run run_tui with a log_fn whose second call (Enter opens the viewer) is slow."""
    size = {"dims": (80, 24)}
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size(size["dims"]))
    monkeypatch.setattr(tui.locale, "getpreferredencoding", lambda *_: "UTF-8")
    snap = _snapshot(objective="LOG_SIGNAL",
                     workers=(_worker("alpha", "worker"), _worker("beta", "worker")))
    out = _FakeTTYOut()
    read_fd, write_fd = os.pipe()
    state = {"log_calls": 0, "result": {}}

    def log_fn(index):
        state["log_calls"] += 1
        if state["log_calls"] == 2:
            time.sleep(slow_seconds)
        return (f"LOG_LINE for worker {index}",)

    def driver():
        try:
            _wait_until(lambda: "LOG_LINE" in out.latest_text(), 3.0, "first log paint")
            os.write(write_fd, b"\r")
            _wait_until(lambda: state["log_calls"] == 2, 3.0, "slow log read start")
            time.sleep(0.05)
            driver_body(out, size, state, write_fd)
        finally:
            if not state.get("done"):
                os.kill(os.getpid(), signal.SIGINT)

    thread, errors = _start_driver(driver)
    try:
        code = tui.run_tui(squad_dir=".", mission_id=None, interval=30.0, once=False,
                           log_fn=log_fn, poll_fn=lambda _: snap,
                           env={"TERM": "xterm-256color", "ASW_NO_ANIM": "1"},
                           stdout=out, stdin=_FakeTTYIn(read_fd))
    finally:
        os.close(read_fd)
        os.close(write_fd)
    state["done"], state["ended"] = True, time.monotonic()
    _join_driver(thread, errors)
    return code, out, state


def test_log_viewer_sigwinch_during_slow_log_repaints_without_nesting_or_reading(monkeypatch, fake_termios):
    depth = {"now": 0, "max": 0}
    real_paint_tty = tui._paint_tty

    def paint_tty(out_stream, frame, rows):
        depth["now"] += 1
        depth["max"] = max(depth["max"], depth["now"])
        try:
            time.sleep(0.02)
            real_paint_tty(out_stream, frame, rows)
        finally:
            depth["now"] -= 1

    monkeypatch.setattr(tui, "_paint_tty", paint_tty)

    def body(out, size, state, _write_fd):
        before = len(out.raw_frames())
        size["dims"] = (60, 20)
        os.kill(os.getpid(), signal.SIGWINCH)
        size["dims"] = (50, 16)
        started = time.monotonic()
        os.kill(os.getpid(), signal.SIGWINCH)
        _wait_until(lambda: len(out.raw_frames()) > before
                    and all(_display_width(r) <= 50 for r in _painted_rows(out.raw_frames()[-1])),
                    0.3, "repaint at the newest size")
        state["result"] = {
            "delay": time.monotonic() - started,
            "rows": _painted_rows(out.raw_frames()[-1]),
            "log_calls": state["log_calls"],
        }

    code, _out, state = _slow_log_run(monkeypatch, body)
    result = state["result"]
    assert code == 0
    assert result["delay"] < 0.3 and len(result["rows"]) <= 16
    assert any("LOG_LINE" in row for row in result["rows"]), result["rows"]
    assert result["log_calls"] == 2, "the SIGWINCH repaint read a log"
    assert depth["max"] == 1, "paints nested"


@pytest.mark.parametrize(("sig", "expected"), [
    (signal.SIGINT, 0), (signal.SIGTERM, 128 + signal.SIGTERM), (signal.SIGHUP, 128 + signal.SIGHUP),
])
def test_log_viewer_stop_signals_quit_promptly_during_slow_log(monkeypatch, fake_termios, sig, expected):
    marks = {}

    def body(_out, _size, state, _write_fd):
        marks["sent"] = time.monotonic()
        os.kill(os.getpid(), sig)
        _wait_until(lambda: state.get("done"), 3.0, "run_tui to return")

    code, _out, state = _slow_log_run(monkeypatch, body)
    assert code == expected
    assert state["ended"] - marks["sent"] < 1.0, "run_tui waited for the slow log read"


def test_log_viewer_follows_mission_switch_with_worker_selected(tmp_path, monkeypatch, fake_termios):
    import asw.watch_log as watch_log

    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size((90, 18)))
    root = tmp_path / "squad"
    store = LedgerStore.init(root, clock=lambda: START)
    for mission, names in (("a", ("alpha", "beta", "cedar")), ("b", ("delta",))):
        store.append(mission, EventType.MISSION_INIT, {"objective": f"Mission {mission.upper()}"})
        logs = root / mission / "logs"
        logs.mkdir(parents=True)
        for name in names:
            token = name[0] * 32
            (logs / f"{name}-{token}.log").write_text(f"{name} output\n")
            store.append(mission, EventType.WORKER_SPAWNING, {"spawn_token": token}, name)
            store.append(mission, EventType.WORKER_RUNNING,
                         {"pid": os.getpid(), "spawn_token": token}, name)
    current = root / "current"
    current.write_text("a")

    calls: list[tuple[str, str]] = []
    real_tail = watch_log.worker_tail

    def recording_tail(squad, mission, role, details, spellings):
        calls.append((mission, role))
        return real_tail(squad, mission, role, details, spellings)

    monkeypatch.setattr(watch_log, "worker_tail", recording_tail)
    read_fd, write_fd = os.pipe()
    out = _FakeTTYOut()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stdin", _FakeTTYIn(read_fd))
    monkeypatch.setenv("ASW_NO_ANIM", "1")
    marks: dict = {}

    def wait_for(marker):
        _wait_until(lambda: marker in out.latest_text(), 3, marker)

    def driver():
        try:
            wait_for("alpha output")
            os.write(write_fd, b"\x1b[B")
            wait_for("beta output")
            os.write(write_fd, b"\x1b[B")
            wait_for("cedar output")
            os.write(write_fd, b"\r")
            wait_for("[Enter] back")
            marks["switch_at"] = len(calls)
            current.write_text("b")
            wait_for("delta output")
            wait_for("Mission B")
            time.sleep(0.3)
            marks["final"] = out.latest_text()
        finally:
            os.write(write_fd, b"q")

    thread, errors = _start_driver(driver)
    try:
        assert cli.main(["watch", "--squad-dir", str(root), "--interval", "0.05"]) == 0
    finally:
        os.close(read_fd)
        os.close(write_fd)
    _join_driver(thread, errors)
    after = calls[marks["switch_at"]:]
    assert after and ("b", "delta") in after
    assert all(call in {("a", "cedar"), ("b", "delta")} for call in after), after
    assert calls[calls.index(("b", "delta")):] == [("b", "delta")] * len(calls[calls.index(("b", "delta")):])
    assert "> delta" in marks["final"] and "Traceback" not in marks["final"]


def _log_switch_run(monkeypatch, snaps, log_fn, driver_body, keys=b""):
    size = {"dims": (80, 24)}
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size(size["dims"]))
    monkeypatch.setattr(tui.locale, "getpreferredencoding", lambda *_: "UTF-8")
    out = _FakeTTYOut()
    read_fd, write_fd = os.pipe()
    state = {"done": False}

    def driver():
        try:
            driver_body(out, size, state, write_fd)
        finally:
            os.kill(os.getpid(), signal.SIGINT)

    thread, errors = _start_driver(driver)
    try:
        code = tui.run_tui(squad_dir=".", mission_id=None, interval=0.1, once=False,
                           log_fn=log_fn, poll_fn=snaps, env={"TERM": "xterm-256color", "ASW_NO_ANIM": "1"},
                           stdout=out, stdin=_FakeTTYIn(read_fd))
    finally:
        os.close(read_fd)
        os.close(write_fd)
    _join_driver(thread, errors)
    return code, out, state


def test_m1_resize_during_log_read_never_paints_old_mission_log(monkeypatch, fake_termios):
    state = {"switch": False, "reading": False}
    snap_a = _snapshot(mission_id="mission-a", objective="OBJ_A", workers=(_worker("alpha", "worker"),))
    snap_b = _snapshot(mission_id="mission-b", objective="OBJ_B", workers=(_worker("alpha", "worker"),))

    def poll(_):
        return snap_b if state["switch"] else snap_a

    def log_fn(_index):
        if state["switch"]:
            state["reading"] = True
            time.sleep(1.0)
            return ("LOG_OF_B",)
        return ("LOG_OF_A",)

    def body(out, size, _state, _write_fd):
        _wait_until(lambda: "LOG_OF_A" in out.latest_text(), 3.0, "mission A log")
        state["switch"] = True
        _wait_until(lambda: state["reading"], 3.0, "slow read of B")
        before = len(out.raw_frames())
        size["dims"] = (70, 20)
        os.kill(os.getpid(), signal.SIGWINCH)
        _wait_until(lambda: len(out.raw_frames()) > before, 0.5, "resize repaint")
        state["frame"] = out.latest_text()

    code, _out, _s = _log_switch_run(monkeypatch, poll, log_fn, body)
    assert code == 0
    assert "OBJ_B" in state["frame"] and "LOG_OF_A" not in state["frame"], state["frame"]


def test_m2_resize_during_next_worker_log_read_keeps_queued_scroll(monkeypatch, fake_termios):
    state = {"slow": False, "reading": False}
    snap = _snapshot(workers=(_worker("alpha", "worker"), _worker("beta", "worker")))

    def log_fn(index):
        if index == 1:
            if state["slow"]:
                state["reading"] = True
                time.sleep(1.0)
            return tuple(f"BETA_LINE_{n}" for n in range(60))
        return ("ALPHA_ONLY",)

    def body(out, size, _state, write_fd):
        _wait_until(lambda: "ALPHA_ONLY" in out.latest_text(), 3.0, "alpha log")
        os.write(write_fd, b"\r")
        _wait_until(lambda: "[Enter] back" in out.latest_text(), 3.0, "expanded log")
        state["slow"] = True
        os.write(write_fd, b"\tk")
        _wait_until(lambda: state["reading"], 3.0, "slow read of beta")
        before = len(out.raw_frames())
        size["dims"] = (70, 16)
        os.kill(os.getpid(), signal.SIGWINCH)
        _wait_until(lambda: len(out.raw_frames()) > before, 0.5, "resize repaint")
        _wait_until(lambda: "BETA_LINE_59" in out.latest_text() or "History" in out.latest_text(), 3.0, "beta log")
        state["frame"] = out.latest_text()

    code, _out, _s = _log_switch_run(monkeypatch, lambda _: snap, log_fn, body)
    assert code == 0
    assert "History" in state["frame"], state["frame"]


def test_m3_many_events_do_not_push_a_worker_out_of_the_table():
    workers = tuple(_worker(f"w{n:02d}", "worker") for n in range(25))
    events = _events(*[("worker", "w00", f"event {n}") for n in range(200)])
    snap = dataclasses.replace(_snapshot(workers=workers, events=events), event_count=200)
    frame = _plain(tui.render_tui_frame(snap, width=100, height=36, options=tui.TuiOptions()))
    assert "w18" in frame, frame


def test_m4_second_header_line_fits_at_width_60_with_long_elapsed():
    workers = (_worker("a", "worker", animating=True), _worker("b", "worker", state="done"),
               _worker("c", "worker", state="failed"))
    snap = dataclasses.replace(_snapshot(workers=workers), elapsed="01:01:05")
    rows = _plain(tui.render_tui_frame(snap, width=60, height=24, options=tui.TuiOptions())).splitlines()
    assert rows[1].rstrip().endswith("1 failed"), rows[1]


def _fake_log_session(monkeypatch, poll, log, actions, *, interval=10, size=(80, 24)):
    tick = 0
    out = _FakeTTYOut()
    read_fd, write_fd = os.pipe()

    def select_ready(reads, _writes, _errors, _timeout):
        nonlocal tick
        advance, keys = next(actions)
        tick += advance
        if keys:
            os.write(write_fd, keys)
        ready = [reads[1]]
        if keys:
            ready.append(read_fd)
        return ready, [], []

    try:
        monkeypatch.setattr(tui.time, "monotonic", lambda: tick)
        monkeypatch.setattr(tui.select, "select", select_ready)
        monkeypatch.setattr(tui, "_job_control_orphaned", lambda: True)
        monkeypatch.setattr(tui, "_term_size", lambda _: size)
        monkeypatch.setattr(tui.termios, "tcgetattr", lambda _: [])
        monkeypatch.setattr(tui.termios, "tcsetattr", lambda *_: None)
        monkeypatch.setattr(tui.tty, "setcbreak", lambda _: None)
        monkeypatch.setattr(tui.locale, "getpreferredencoding", lambda *_: "UTF-8")
        code = tui.run_tui(squad_dir=".", mission_id=None, interval=interval, once=False,
                           log_fn=lambda index: log(index, out), poll_fn=lambda _: poll(out),
                           env={"TERM": "dumb", "ASW_NO_ANIM": "1"}, stdout=out,
                           stdin=_FakeTTYIn(read_fd))
    finally:
        os.close(read_fd)
        os.close(write_fd)
    return code, out


def test_q1_empty_expanded_log_stays_live_after_queued_scroll(monkeypatch):
    snap = _snapshot(workers=(_worker("alpha", "worker"), _worker("beta", "worker")))
    polls, available, reads = 0, False, []

    def poll(_):
        nonlocal polls
        polls += 1
        return snap

    def log(index, _out):
        reads.append((index, available))
        if index == 0:
            return ("ALPHA_TEXT",)
        return ("BETA_TEXT",) if available else ()

    def actions():
        nonlocal available
        yield 0, b"\r"
        yield 0, b"\tk"
        available = True
        yield 10, b""
        yield 10, b""
        yield 0, b"q"

    code, out = _fake_log_session(monkeypatch, poll, log, actions())
    assert code == 0
    assert polls == 3 and (1, False) in reads
    assert (1, True) in reads, reads
    assert "BETA_TEXT" in out.latest_text(), out.latest_text()


def test_q2_resize_during_poll_after_tab_never_paints_previous_log(monkeypatch):
    snap = _snapshot(workers=(_worker("alpha", "worker"), _worker("beta", "worker")))
    frames = []

    def poll(out):
        if out.raw_frames():
            before = len(out.raw_frames())
            signal.raise_signal(signal.SIGWINCH)
            assert len(out.raw_frames()) == before + 1
            frames.append(out.latest_text())
        return snap

    def log(index, _out):
        return (("ALPHA_TEXT", "BETA_TEXT")[index],)

    code, _out = _fake_log_session(monkeypatch, poll, log, iter([(10, b"\t"), (0, b"q")]))
    assert code == 0 and frames
    assert "ALPHA_TEXT" not in frames[0], frames[0]


def test_q3_redacted_workers_are_distinct_log_owners(monkeypatch):
    from asw.schema import MissionState

    roles = ("worker-demoalpha", "worker-demobeta")
    state = MissionState("m1", "Watch roles", "done", "", workers={
        roles[0]: {"state": "running", "details": {"model": "FIRST_MODEL"}},
        roles[1]: {"state": "running", "details": {"model": "SECOND_MODEL"}},
    })
    monkeypatch.setattr(tui, "sensitive_env_values", lambda: ("demoalpha", "demobeta"))
    snap = tui.build_snapshot(state, "2026-12-19T07:00:00Z", set(), spellings=[], events=[],
                              result_path=Path("result.json"), needs_collect_fn=lambda *_: False,
                              age_seconds_fn=lambda *_: None)
    assert snap.workers[0].name == snap.workers[1].name
    frames = []

    def log(index, out):
        if index == 1:
            before = len(out.raw_frames())
            signal.raise_signal(signal.SIGWINCH)
            assert len(out.raw_frames()) == before + 1
            frames.append(out.latest_text())
        return (("FIRST_WORKER_TEXT", "SECOND_WORKER_TEXT")[index],)

    code, out = _fake_log_session(monkeypatch, lambda _: snap, log, iter([(0, b"\t"), (0, b"q")]))
    assert code == 0 and frames
    assert "FIRST_WORKER_TEXT" not in frames[0], frames[0]
    assert "SECOND_WORKER_TEXT" in out.latest_text()


def test_q4_header_fits_two_digit_wave_at_width_60():
    workers = (_worker("a", "worker", animating=True), _worker("b", "worker", state="done"),
               _worker("c", "worker", state="failed"))
    snap = dataclasses.replace(_snapshot(workers=workers), elapsed="01:01:05", wave=10)
    rows = _plain(tui.render_tui_frame(snap, width=60, height=24, options=tui.TuiOptions())).splitlines()
    assert rows[1].rstrip().endswith("1 failed"), rows[1]
    assert _display_width(rows[1]) <= 60


def _s1_redacted_snapshot(roles, models, order=None):
    from asw.schema import MissionState

    state = MissionState("m1", "Watch roles", "done", "", workers={
        role: {"state": "running", "details": {"model": models[role]}} for role in roles
    })
    snap = tui.build_snapshot(state, "2026-12-19T07:00:00Z", set(), spellings=[], events=[],
                              result_path=Path("result.json"), needs_collect_fn=lambda *_: False,
                              age_seconds_fn=lambda *_: None)
    if order is not None:
        by_model = {row.model: row for row in snap.workers}
        snap = dataclasses.replace(snap, workers=tuple(by_model[models[role]] for role in order))
    return snap


def _s1_log_title(text):
    return next((line for line in text.splitlines() if "log  /" in line), "")


def test_s1_removed_duplicate_name_worker_never_shows_previous_log(monkeypatch):
    secrets = ("demoalpha", "demobeta")
    monkeypatch.setattr(tui, "sensitive_env_values", lambda: secrets)
    roles = ("worker-demoalpha", "worker-demobeta")
    models = {roles[0]: "MODEL_ALPHA", roles[1]: "MODEL_BETA"}
    current = {"roles": roles, "polls": 0, "after_poll": False, "raised": False}
    frames = []

    def poll(out):
        current["polls"] += 1
        if current["polls"] > 1:
            if out.raw_frames():
                before = len(out.raw_frames())
                signal.raise_signal(signal.SIGWINCH)
                assert len(out.raw_frames()) == before + 1
                frames.append(("poll", out.latest_text()))
            current["roles"] = (roles[0],)
            current["after_poll"] = True
        snap = _s1_redacted_snapshot(current["roles"], models)
        if len(snap.workers) > 1:
            assert snap.workers[0].name == snap.workers[1].name
        return snap

    def log(index, out):
        role = sorted(current["roles"])[index]
        if current["after_poll"] and not current["raised"]:
            current["raised"] = True
            before = len(out.raw_frames())
            signal.raise_signal(signal.SIGWINCH)
            assert len(out.raw_frames()) == before + 1
            frames.append(("read", out.latest_text()))
        return (f"{models[role]}_LOG",)

    code, out = _fake_log_session(
        monkeypatch, poll, log, iter([(0, b"\t"), (10, b""), (0, b"q")]))
    assert code == 0
    poll_frames = [text for kind, text in frames if kind == "poll"]
    read_frames = [text for kind, text in frames if kind == "read"]
    assert poll_frames and "MODEL_BETA" in _s1_log_title(poll_frames[0])
    assert "MODEL_BETA_LOG" in poll_frames[0] and "MODEL_ALPHA_LOG" not in poll_frames[0]
    assert read_frames and "MODEL_BETA_LOG" not in read_frames[0], read_frames[0]
    final = out.latest_text()
    assert "MODEL_ALPHA" in _s1_log_title(final) and "MODEL_ALPHA_LOG" in final, final
    assert "MODEL_BETA_LOG" not in final, final


def test_s1_reordered_duplicate_name_workers_keep_selected_log(monkeypatch):
    secrets = ("demoalpha", "demobeta")
    monkeypatch.setattr(tui, "sensitive_env_values", lambda: secrets)
    roles = ("worker-demoalpha", "worker-demobeta")
    models = {roles[0]: "MODEL_ALPHA", roles[1]: "MODEL_BETA"}
    current = {"order": list(roles), "polls": 0, "after_poll": False, "raised": False}
    frames = []

    def poll(out):
        current["polls"] += 1
        if current["polls"] > 1:
            if out.raw_frames():
                before = len(out.raw_frames())
                signal.raise_signal(signal.SIGWINCH)
                assert len(out.raw_frames()) == before + 1
                frames.append(("poll", out.latest_text()))
            current["order"] = [roles[1], roles[0]]
            current["after_poll"] = True
        snap = _s1_redacted_snapshot(roles, models, current["order"])
        assert snap.workers[0].name == snap.workers[1].name
        return snap

    def log(index, out):
        role = current["order"][index]
        if current["after_poll"] and not current["raised"]:
            current["raised"] = True
            before = len(out.raw_frames())
            signal.raise_signal(signal.SIGWINCH)
            assert len(out.raw_frames()) == before + 1
            frames.append(("read", out.latest_text()))
        return (f"{models[role]}_LOG",)

    code, out = _fake_log_session(
        monkeypatch, poll, log, iter([(0, b"\t"), (10, b""), (0, b"q")]))
    assert code == 0
    poll_frames = [text for kind, text in frames if kind == "poll"]
    read_frames = [text for kind, text in frames if kind == "read"]
    assert poll_frames and "MODEL_BETA" in _s1_log_title(poll_frames[0])
    assert "MODEL_BETA_LOG" in poll_frames[0]
    assert read_frames and "MODEL_BETA" in _s1_log_title(read_frames[0]), read_frames[0]
    assert "MODEL_BETA_LOG" in read_frames[0] and "MODEL_ALPHA_LOG" not in read_frames[0]
    final = out.latest_text()
    assert "MODEL_BETA" in _s1_log_title(final), final
    assert "MODEL_BETA_LOG" in final and "MODEL_ALPHA_LOG" not in final, final


def test_key_with_secret_is_never_rendered_or_repr(monkeypatch):
    from asw.schema import MissionState

    secret = "topsecretkey"
    role = f"worker-{secret}"
    monkeypatch.setattr(tui, "sensitive_env_values", lambda: (secret,))
    state = MissionState("m1", "Watch roles", "done", "", workers={
        role: {"state": "running", "details": {"model": "MODEL_X"}},
    })
    snap = tui.build_snapshot(state, "2026-12-19T07:00:00Z", set(), spellings=[], events=[],
                              result_path=Path("result.json"), needs_collect_fn=lambda *_: False,
                              age_seconds_fn=lambda *_: None)
    assert snap.workers[0].key == role
    assert secret not in repr(snap)
    for opts in (tui.TuiOptions(color_mode="none"),
                 tui.TuiOptions(color_mode="none", expanded=True, log=("hello",))):
        frame = tui.render_tui_frame(snap, width=100, height=24, options=opts)
        assert secret not in frame, frame


# --- Watch screen design -----------------------------------------------------


@pytest.mark.parametrize("ascii_only", [False, True])
@pytest.mark.parametrize(("width", "height"), [(44, 20), (60, 18), (80, 24), (120, 34)])
def test_design_cut_text_is_marked_and_footer_stays_on_the_last_row(width, height, ascii_only):
    name = "adversarial-reviewer-for-the-ledger-parser"
    snap = _snapshot(workers=(_worker(name, "reviewer"),), objective="Ship " + "every part " * 30)
    rows = tui.render_tui_frame(snap, width=width, height=height, options=tui.TuiOptions(
        color_mode="none", ascii_only=ascii_only, log=("tail",))).split("\n")
    dots = "..." if ascii_only else "…"
    assert next(row for row in rows if "Ship every" in row).endswith(dots)
    assert dots in next(row for row in rows if "adversarial" in row)
    assert len(rows) == height and rows[-1].startswith("[q] quit")
    assert all(_display_width(row) <= width for row in rows)


def test_design_small_screen_shows_the_newest_event_and_counts_the_rest():
    workers = tuple(_worker(f"w{n}", "worker") for n in range(6))
    events = _events(*[("worker", "w0", f"event {n}") for n in range(12)])
    snap = dataclasses.replace(_snapshot(workers=workers, events=events), event_count=47)
    rows = tui.render_tui_frame(snap, width=64, height=18, options=tui.TuiOptions(
        color_mode="none", log=("tail",))).split("\n")
    assert any("event 11" in row for row in rows), rows
    title = next(row for row in rows if "Events" in row)
    shown = sum("event " in row for row in rows)
    assert f"+{47 - shown} more" in title


def test_design_block_is_red_only_when_someone_must_act():
    amber, red = tui._fg(tui._AMBER, "256", bold=True), tui._fg(tui._ROSE, "256", bold=True)

    def gate_row(gate, animating):
        snap = dataclasses.replace(
            _snapshot(workers=(_worker("coder", "worker", animating=animating),)), gates=((gate, "BLOCK"),))
        frame = tui.render_tui_frame(snap, width=100, height=24, options=tui.TuiOptions(color_mode="256"))
        return next(row for row in frame.split("\n") if "BLOCK" in row)

    assert f"{amber}BLOCK" in gate_row("G1", True)
    assert f"{red}BLOCK" in gate_row("G1", False)
    assert f"{red}BLOCK" in gate_row("G3", True)


def test_design_raw_json_record_takes_one_preview_row_and_wraps_when_expanded():
    log = ("assistant  Checking the parser", '{"type":"result","blob":"' + "x" * 900 + 'TAIL"}')
    snap = _snapshot(workers=(_worker("coder", "worker"),))

    def frame(expanded):
        return tui.render_tui_frame(snap, width=80, height=24, options=tui.TuiOptions(
            color_mode="none", log=log, preview=log, expanded=expanded))

    assert "Checking the parser" in frame(False) and "TAIL" not in frame(False)
    assert "TAIL" in frame(True)
