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


# --- I-TUI-2: 0 FPS when idle ----------------------------------------------


def test_itui2_idle_worker_loop_has_no_animation_repaints(monkeypatch, fake_termios):
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    snap = _snapshot(workers=(_worker("coder", "worker", state="done"),), has_running=False)
    out = _FakeTTYOut()
    read_fd, write_fd = os.pipe()
    polls: list[float] = []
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


def test_itui2_paused_has_no_animation_repaints(monkeypatch, fake_termios):
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    snap = _snapshot(workers=(_worker("coder", "worker", animating=True),))
    out = _FakeTTYOut()
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b" ")
    polls: list[float] = []
    seen = {}

    def poll(_):
        polls.append(time.monotonic())
        return snap

    def driver():
        try:
            _wait_until(lambda: "[PAUSED]" in out.latest_text(), 1.0, "paused repaint")
            mid_deadline = time.monotonic() + 0.5
            while time.monotonic() < mid_deadline and len(out.raw_frames()) == 2:
                time.sleep(0.01)
            seen["frames"] = len(out.raw_frames())
            seen["polls"] = len(polls)
        finally:
            os.write(write_fd, b"q")

    thread, errors = _start_driver(driver)
    try:
        code = tui.run_tui(squad_dir=".", mission_id=None, interval=1.5, once=False,
                           poll_fn=poll, env={"TERM": "xterm-256color"}, stdout=out,
                           stdin=_FakeTTYIn(read_fd))
    finally:
        os.close(read_fd)
        os.close(write_fd)
    _join_driver(thread, errors)
    assert code == 0
    assert seen["frames"] == 2 and seen["polls"] == 1


def test_itui2_asw_no_anim_disables_animation_repaints(monkeypatch, fake_termios):
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    snap = _snapshot(workers=(_worker("coder", "worker", animating=True),))
    out = _FakeTTYOut()
    read_fd, write_fd = os.pipe()
    polls: list[float] = []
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


# --- I-TUI-3: strict sanitization -----------------------------------------


def _hostile_snapshot_fixture(tmp_path, monkeypatch):
    secret = "synthetic-first-part\nsynthetic-second-part"
    bundle = str(tmp_path / "held-out-bundle")
    monkeypatch.setenv("WATCH_API_KEY", secret)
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
    state.mission_id = f"m-{escape}{secret}{bundle}{wide}"
    state.objective = f"obj {escape}{secret}{bundle}{wide}"
    hostile_role = f"coder-{escape}{secret}{bundle}{wide}"
    state.workers[hostile_role] = {
        "state": "RUNNING",
        "details": {"model": f"model {escape}{secret}{bundle}{wide}"},
        "spawned_at": START,
        "tokens_used": 12345,
    }
    hostile_event = LedgerEvent(
        seq=events[-1].seq + 1, mission_id="m", event_type=EventType.DECISION,
        timestamp=START, payload={"what": f"event {escape}{secret}{bundle}{wide}"},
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
    return secret, bundle, state, spellings, all_events, snap, escape


def test_itui3_untrusted_fields_are_redacted_and_clipped(tmp_path, monkeypatch):
    secret, bundle, state, spellings, events, snap, _ = _hostile_snapshot_fixture(tmp_path, monkeypatch)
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
    bundle = str(tmp_path / "held-out-bundle")
    monkeypatch.setenv("WATCH_API_KEY", secret)
    store = LedgerStore.init(tmp_path / "squad", clock=lambda: START)
    store.append("m", EventType.MISSION_INIT, {"objective": "baseline"})
    store.append("m", EventType.MISSION_PLAN, {"defaults": {"held_out_bundle": bundle}})

    def exploding(*args, **kwargs):
        raise ValueError(f"render failed \x1b[2J\x1b]0;title\x07\r\n{secret} {bundle} {'界' * 30}")

    monkeypatch.setattr(tui, "build_snapshot", exploding)
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    assert cli.main(["watch", "--render-tui", "--once", "--squad-dir", str(store.squad_dir)]) == 0
    out = capsys.readouterr().out
    assert "asw watch: waiting" in out
    assert all(part not in out for part in secret.splitlines())
    assert bundle not in out
    assert "\x1b" not in out and "\x07" not in out and "\r" not in out
    assert all(c.isprintable() or c == "\n" for c in out)


# --- I-TUI-4: read-only lifecycle ------------------------------------------


def test_itui4_watch_lifecycle_holds_finished_and_honors_pin(tmp_path, monkeypatch, fake_termios):
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size((80, 24)))
    monkeypatch.setattr(tui.locale, "getpreferredencoding", lambda *_: "UTF-8")
    squad = tmp_path / "squad"
    current = squad / "current"
    out = _FakeTTYOut()
    read_fd, write_fd = os.pipe()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stdin", _FakeTTYIn(read_fd))
    checkpoints = {}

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


# --- I-TUI-5: terminal and signal hygiene ----------------------------------


def test_itui5_interactive_entry_paint_restore_and_sigwinch(monkeypatch, fake_termios):
    size = {"dims": (80, 24)}
    monkeypatch.setattr(tui.shutil, "get_terminal_size", lambda *_: os.terminal_size(size["dims"]))
    snap = _snapshot(workers=(_worker("coder", "worker"),))
    out = _FakeTTYOut()
    read_fd, write_fd = os.pipe()
    watched = (signal.SIGTERM, signal.SIGHUP, signal.SIGWINCH, signal.SIGTSTP, signal.SIGCONT)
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
    assert "[Spc]pause" in _painted_text(frames[1])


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
def _pty_child():
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    before = termios.tcgetattr(slave)
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(ROOT / "src"), env.get("PYTHONPATH", "")) if p)
    env["NO_COLOR"] = "1"
    env["TERM"] = "xterm-256color"
    proc = subprocess.Popen(
        [sys.executable, "-c", _PTY_CHILD], stdin=slave, stdout=slave, stderr=slave,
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
    assert "ROLE" not in frame, f"header shown instead of +{count} more:\n{frame}"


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

