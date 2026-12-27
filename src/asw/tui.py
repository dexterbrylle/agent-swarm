"""Persistent, animated terminal dashboard for ``asw watch --render-tui`` (stdlib only)."""

from __future__ import annotations

import errno
import locale
import math
import os
import re
import select
import shutil
import signal
import sys
import termios
import time
import tty
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence, TextIO

from asw.cli import _watch_char_width, _watch_clip, redact_held_out
from asw.redact import redact_output, sensitive_env_values
from asw.schema import EventType, LedgerEvent, MissionState, WorkerRunState
from asw.store import active_workers, one_line
from asw.verify import evaluate_all_gates
from asw.watch_log import preview_line

_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")
_STOPS: tuple[tuple[float, tuple[int, int, int], int, str], ...] = (
    (0.00, (217, 112, 79), 173, "91"),   # #D9704F Coral
    (0.28, (244, 75, 105), 204, "91"),   # #F44B69 Rose
    (0.55, (119, 70, 238), 99, "95"),    # #7746EE Violet
    (0.80, (18, 117, 247), 33, "94"),    # #1275F7 Cobalt
    (1.00, (41, 184, 250), 39, "96"),    # #29B8FA Cyan
)
# role -> (rgb, 256-col, 16-col, idle_u, idle_a, frames_u, frames_a)
_ROLES: dict[str, tuple[tuple[int, int, int], int, str, str, str, tuple[str, ...], tuple[str, ...]]] = {
    "lead": ((147, 105, 239), 141, "95", " ◆ ", "<*>", (" ◈ ", " ◇ ", " ◆ ", " ◇ "), ("<*>", "(-)", "<+>", "(-)")),
    "worker": ((59, 155, 255), 75, "94", " ■ ", "[#]", (" ◰ ", " ◳ ", " ◲ ", " ◱ "), ("[|]", "[/]", "[-]", "[\\]")),
    "scout": ((41, 184, 250), 39, "96", " » ", "|o|", ("╲●╱", "─●─", "╱●╲", "─●─"), ("\\o/", "-o-", "/o\\", "-o-")),
    "challenger": ((244, 75, 105), 204, "91", " × ", "!X!", (" ╳ ", " ◇ ", " ✦ ", " ◇ "), (">!<", "-X-", "<!>", "-X-")),
    "reviewer": ((232, 141, 79), 209, "93", " ◎ ", "(o)", ("◉··", "·◉·", "··◉", "·◉·"), ("o..", ".o.", "..o", ".o.")),
    "judge": ((52, 211, 153), 78, "92", " § ", "=^=", ("╲▲╱", "═▲═", "╱▲╲", "═▲═"), ("\\^/", "=^=", "/^\\", "=^=")),
}
_HEURISTICS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("lead", "orchestrat"), "lead"),
    (("scout", "cartograph", "recon", "explor", "map"), "scout"),
    (("challeng", "adversar", "redteam", "attack"), "challenger"),
    (("review", "audit", "verify", "verif", "lens"), "reviewer"),
    (("judge", "arbit", "panel"), "judge"),
)
_EVENT_TAGS: dict[EventType, str] = {
    EventType.MISSION_INIT: "INIT", EventType.MISSION_PLAN: "PLAN",
    EventType.WORKER_SPAWNING: "SPAWN", EventType.WORKER_RUNNING: "RUN",
    EventType.WORKER_COMPLETE: "DONE", EventType.WORKER_FAIL: "FAIL",
    EventType.WORKER_REAP: "REAP", EventType.CLAIM_VERIFIED: "VERIFY",
    EventType.DECISION: "DECIDE", EventType.MISSION_FINISH: "FINISH",
    EventType.CHECKLIST_RESOLVED: "CHECK",
}
_SPLASH: tuple[str, ...] = (
    r"   /\     __ _  __ _  ___ _ __ | |_      _____      ____ _ _ __ _ __ ___  ",
    r" \/  \/  / _` |/ _` |/ _ \ '_ \| __|____/ __\ \ /\ / / _` | '__| '_ ` _ \ ",
    r"  \  /  | (_| | (_| |  __/ | | | ||_____\__ \\ V  V / (_| | |  | | | | | |",
    r"   \/    \__,_|\__, |\___|_| |_|\__|    |___/ \_/\_/ \__,_|_|  |_| |_| |_|",
    r"   ()          |___/                                                      ",
)
_EMBLEM_IDLE = ("|/\\ |", "|< >|", "  \\/ ")
_EMBLEM_U = (("\\^/^\\", " <●> ", "  v  "), (" /^\\ ", "─<●>─", "  v  "), (" /^\\ ", " <●> ", "/ v \\"), (" /^\\ ", "─<●>─", "  v  "))
_EMBLEM_A = (("\\^/^\\", " <o> ", "  v  "), (" /^\\ ", "-<o>-", "  v  "), (" /^\\ ", " <o> ", "/ v \\"), (" /^\\ ", "-<o>-", "  v  "))
_MUTED = ((140, 150, 168), 244, "90")
_CYAN = ((41, 184, 250), 39, "96")
_GREEN = ((52, 211, 153), 78, "92")
_ROSE = ((244, 75, 105), 204, "91")
_AMBER = ((232, 141, 79), 209, "93")
# One color per meaning, shared by the header tallies, the worker table and the event tags.
_STATE_SPECS = {"running": _CYAN, "done": _GREEN, "failed": _ROSE, "needs collect": _ROSE, "spawning": _AMBER}
_TAG_SPECS = {"RUN": _CYAN, "DONE": _GREEN, "FAIL": _ROSE, "SPAWN": _AMBER, "VERIFY": _GREEN, "FINISH": _GREEN}
_GATE_NAMES = {"G1": "liveness", "G2": "coverage", "G3": "integrity", "G4": "evidence"}
_LOG_LABEL_RE = re.compile(r"^\w+(?=  \S)")


@dataclass(frozen=True)
class WorkerRow:
    name: str
    role_kind: str
    state: str
    animating: bool
    model: str
    elapsed: str
    tokens: str
    key: str = field(default="", repr=False)


@dataclass(frozen=True)
class EventLine:
    timestamp: str
    role_kind: str
    role_name: str
    kind: str
    summary: str


@dataclass(frozen=True)
class TuiSnapshot:
    mode: str
    reason: str
    mission_id: str
    status: str
    playbook: str
    objective: str
    wave: int
    next_action: str
    checks_done: int
    checks_total: int
    gates: tuple[tuple[str, str], ...]
    workers: tuple[WorkerRow, ...]
    events: tuple[EventLine, ...]
    result_path: str
    result_ready: bool
    event_count: int
    has_running: bool
    elapsed: str = "—"


@dataclass
class TuiOptions:
    color_mode: str = "truecolor"
    ascii_only: bool = False
    paused: bool = False
    show_events: bool = True
    pinned_mission: str | None = None
    interval: float = 1.0
    anim_fps: float = 4.0
    selected: int = 0
    expanded: bool = False
    scroll: int = 0
    log: tuple[str, ...] = ()
    preview: tuple[str, ...] = ()


def detect_color_mode(env: Mapping[str, str], *, is_tty: bool) -> str:
    if not is_tty or env.get("NO_COLOR") or env.get("TERM") == "dumb":
        return "none"
    ct = env.get("COLORTERM", "").lower()
    if "truecolor" in ct or "24bit" in ct:
        return "truecolor"
    return "256" if "256color" in env.get("TERM", "").lower() else "16"


def classify_role(role_name: str, details: Mapping[str, Any] | None = None) -> str:
    _ = details
    lower = str(role_name).strip().lower()
    if lower in _ROLES:
        return lower
    for needles, canonical in _HEURISTICS:
        if any(n in lower for n in needles):
            return canonical
    return "worker"


def _fg(spec: tuple[tuple[int, int, int], int, str], mode: str, *, bold: bool = False) -> str:
    if mode == "none":
        return ""
    rgb, c256, c16 = spec
    pre = "1;" if bold else ""
    if mode == "truecolor":
        return f"\x1b[{pre}38;2;{rgb[0]};{rgb[1]};{rgb[2]}m"
    return f"\x1b[{pre}38;5;{c256}m" if mode == "256" else f"\x1b[{pre}{c16}m"


def _style(text: str, spec: tuple[tuple[int, int, int], int, str], mode: str, *, bold: bool = False) -> str:
    code = _fg(spec, mode, bold=bold)
    return f"{code}{text}\x1b[0m" if code else text


def _bold(text: str, mode: str) -> str:
    """Emphasis in the terminal's own text color, so it reads on light and dark backgrounds."""
    return text if mode == "none" else f"\x1b[1m{text}\x1b[0m"


def _gradient(text: str, mode: str, *, bold: bool = False) -> str:
    if mode == "none" or not text:
        return text
    span = max(1, len(text) - 1)
    out: list[str] = []
    for i, ch in enumerate(text):
        if ch == " ":
            out.append(ch)
            continue
        t = i / span
        for j in range(len(_STOPS) - 1):
            t0, rgb0, c256_0, c16_0 = _STOPS[j]
            t1, rgb1, c256_1, c16_1 = _STOPS[j + 1]
            if t <= t1 or j == len(_STOPS) - 2:
                frac = 0.0 if t1 == t0 else (t - t0) / (t1 - t0)
                if mode == "truecolor":
                    rgb = (round(rgb0[0] + (rgb1[0] - rgb0[0]) * frac),
                           round(rgb0[1] + (rgb1[1] - rgb0[1]) * frac),
                           round(rgb0[2] + (rgb1[2] - rgb0[2]) * frac))
                    spec = (rgb, c256_0, c16_0)
                else:
                    spec = (rgb0, c256_0, c16_0) if frac < 0.5 else (rgb1, c256_1, c16_1)
                out.append(f"{_fg(spec, mode, bold=bold)}{ch}")
                break
    return "".join(out) + "\x1b[0m"


def _cols(text: str) -> int:
    return sum(map(_watch_char_width, text))


def _fit(text: str, width: int, ascii_only: bool) -> str:
    """Clip to ``width`` columns and mark the cut with an ellipsis."""
    dots = "..." if ascii_only else "…"
    if _cols(text) <= width or width <= len(dots):
        return _watch_clip(text, max(0, width))
    return _watch_clip(text, width - len(dots)).rstrip() + dots


def _pad(text: str, width: int, ascii_only: bool, *, right: bool = False) -> str:
    fitted = _fit(text, width, ascii_only)
    gap = " " * max(0, width - _cols(fitted))
    return gap + fitted if right else fitted + gap


def _clip_ansi(line: str, width: int) -> str:
    """Clip a possibly SGR-styled line to ``width`` display columns, closing any open SGR."""
    if width <= 0:
        return ""
    out: list[str] = []
    rem, styled, pos = width, False, 0
    for match in _SGR_RE.finditer(line):
        for ch in line[pos:match.start()]:
            cw = _watch_char_width(ch)
            if rem - cw < 0:
                return "".join(out) + ("\x1b[0m" if styled else "")
            out.append(ch)
            rem -= cw
        seq = match.group(0)
        out.append(seq)
        styled = seq != "\x1b[0m"
        pos = match.end()
    for ch in line[pos:]:
        cw = _watch_char_width(ch)
        if rem - cw < 0:
            return "".join(out) + ("\x1b[0m" if styled else "")
        out.append(ch)
        rem -= cw
    return "".join(out) + ("\x1b[0m" if styled else "")


def _fmt_elapsed(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    hours, rem = divmod(max(0, int(seconds)), 3600)
    mins, secs = divmod(rem, 60)
    return f"{hours:02d}:{mins:02d}:{secs:02d}" if hours else f"{mins:02d}:{secs:02d}"


def _fmt_tokens(value: Any, clean: Callable[[Any], str]) -> str:
    if value in (None, "", 0) or isinstance(value, bool):
        return "—"
    if isinstance(value, int):
        if value >= 1_000_000_000:
            return f"{value:.1e}"
        if value >= 1_000_000:
            return f"{value / 1_000_000:.1f}M"
        return f"{value / 1_000:.1f}k" if value >= 1_000 else str(value)
    return clean(value) or "—"


def _event_summary(ev: LedgerEvent, clean: Callable[[Any], str]) -> str:
    p = ev.payload if isinstance(ev.payload, Mapping) else {}
    et = ev.event_type
    if et is EventType.MISSION_INIT:
        raw = p.get("objective") or "mission initialized"
    elif et is EventType.MISSION_PLAN:
        raw = f"wave {p['wave']}" if "wave" in p else "plan updated"
    elif et is EventType.WORKER_SPAWNING:
        raw = p.get("model") or p.get("harness") or "spawning"
    elif et is EventType.WORKER_RUNNING:
        raw = f"pid {p['pid']}" if "pid" in p else "running"
    elif et is EventType.WORKER_COMPLETE:
        res = p.get("result") if isinstance(p.get("result"), Mapping) else {}
        raw = res.get("summary") or res.get("status") or "completed"
    elif et in (EventType.WORKER_FAIL, EventType.WORKER_REAP):
        raw = p.get("reason") or ("failed" if et is EventType.WORKER_FAIL else "reaped")
    elif et is EventType.CLAIM_VERIFIED:
        raw = f"{p.get('claim_id', '')} {p.get('verdict', '')}".strip() or "claim verified"
    elif et is EventType.DECISION:
        raw = p.get("what") or "decision"
    elif et is EventType.CHECKLIST_RESOLVED:
        raw = p.get("item_id") or p.get("id") or "checklist resolved"
    else:
        raw = "mission finished" if et is EventType.MISSION_FINISH else getattr(et, "value", str(et))
    return clean(raw)


def waiting_snapshot(reason: str) -> TuiSnapshot:
    cleaned = one_line(redact_output(str(reason), sensitive_env_values()))
    return TuiSnapshot(
        mode="waiting", reason=cleaned or "waiting", mission_id="", status="", playbook="",
        objective="", wave=0, next_action="Next: asw start", checks_done=0, checks_total=0,
        gates=(), workers=(), events=(), result_path="", result_ready=False, event_count=0, has_running=False,
    )


def build_snapshot(
    state: MissionState, now: str, replayed: set[str] | None, *, spellings: list[str],
    events: Sequence[LedgerEvent], result_path: Path,
    needs_collect_fn: Callable[[dict[str, Any], str], bool],
    age_seconds_fn: Callable[[str, str], float | None],
) -> TuiSnapshot:
    secrets = (*sensitive_env_values(), *spellings)

    def clean(v: Any) -> str:
        return one_line(redact_held_out(redact_output(str(v), secrets), spellings))

    finished = state.status == "FINISHED"
    gate_map = evaluate_all_gates(state, replayed=replayed)
    rec = state.gate_results.get("G3", {})
    cfg = state.defaults.get("g3_cmd") or state.defaults.get("held_out_bundle") or (
        rec.get("passed") is True and rec.get("status") != "NOT_CONFIGURED"
    )
    g3 = "BLOCK" if rec.get("passed") is False or rec.get("status") == "FAIL" else (("ok" if finished else "pending") if cfg else "off")
    gates = tuple((n, g3 if n == "G3" else ("ok" if g["passed"] else "BLOCK")) for n, g in sorted(gate_map.items()))

    live = set(active_workers(state))
    items = sorted(state.workers.items())
    exited = {r for r, w in items if needs_collect_fn(w, now)}
    failed = [r for r, w in items if w.get("state") == WorkerRunState.FAILED.value]
    checks_done, checks_total = sum(bool(r.get("resolved")) for r in state.checklist), len(state.checklist)
    try:
        result_ready = finished and result_path.is_file()
    except OSError:
        result_ready = False

    status_c, result_c = clean(state.status), clean(result_path)
    if finished:
        next_action = f"Next: {status_c} {result_c}" if result_ready else f"Next: {status_c} (publishing result.json...)"
    elif failed:
        next_action = f"Next: failed {clean(failed[0])}"
    elif exited:
        collect = [r for r in sorted(exited) if state.workers[r].get("details", {}).get("pid")]
        next_action = f"Next: asw collect {clean(collect[0])}" if collect else f"Next: asw reap --role {clean(min(exited))}"
    elif checks_done < checks_total:
        next_action = "Next: resolve checklist"
    elif not gate_map["G2"]["passed"] or not gate_map["G4"]["passed"]:
        next_action = "Next: asw verify / asw resolve"
    else:
        next_action = "Next: wait for running workers" if live else "Next: asw finish"

    worker_rows: list[WorkerRow] = []
    for role, w in items:
        det = w.get("details") if isinstance(w.get("details"), Mapping) else {}
        raw_st = clean(w.get("state", "")).lower()
        st_lbl = "needs collect" if role in exited else ("done" if raw_st == "completed" else (raw_st or "waiting"))
        anim = (not finished) and w.get("state") == WorkerRunState.RUNNING.value and role not in exited
        age = age_seconds_fn(w.get("spawned_at", ""), now) if role in live and role not in exited else None
        worker_rows.append(WorkerRow(
            name=clean(role), role_kind=classify_role(role, det), state=st_lbl, animating=anim,
            model=clean(det.get("model") or "—") or "—", elapsed=_fmt_elapsed(age),
            tokens=_fmt_tokens(w.get("tokens_used"), clean), key=role,
        ))

    def _local_hms(value: str) -> str:
        if not isinstance(value, str) or not value:
            return ""
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value.split("T", 1)[1][:8] if "T" in value else value[:8]
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone().strftime("%H:%M:%S")

    ev_lines: list[EventLine] = []
    for ev in events[-200:]:
        ts = clean(ev.timestamp)
        ev_lines.append(EventLine(
            timestamp=_local_hms(ts),
            role_kind=classify_role(ev.role or "lead"), role_name=clean(ev.role or "lead"),
            kind=_EVENT_TAGS.get(ev.event_type, clean(getattr(ev.event_type, "value", ev.event_type)).upper()[:8]),
            summary=_event_summary(ev, clean),
        ))

    if events:
        finish_ts = next(
            (ev.timestamp for ev in reversed(events) if ev.event_type is EventType.MISSION_FINISH), now
        ) if finished else now
        elapsed = _fmt_elapsed(age_seconds_fn(events[0].timestamp, finish_ts))
    else:
        elapsed = "—"

    return TuiSnapshot(
        mode="finished" if finished else "active", reason="", mission_id=clean(state.mission_id),
        status=status_c, playbook=clean(state.playbook), objective=clean(state.objective),
        wave=int(state.wave), next_action=next_action, checks_done=checks_done, checks_total=checks_total,
        gates=gates, workers=tuple(worker_rows), events=tuple(ev_lines), result_path=result_c,
        result_ready=result_ready, event_count=int(state.event_count), has_running=any(w.animating for w in worker_rows),
        elapsed=elapsed,
    )


def _footer(width: int, opts: TuiOptions, *, waiting: bool = False) -> str:
    move = "j/k" if opts.ascii_only else "↑↓"
    pause = ("Spc", "resume" if opts.paused else "pause")
    if waiting:
        keys = [("q", "quit")]
    elif opts.expanded:
        keys = [("q", "quit"), ("Enter", "back"), (move, "scroll"), ("g", "live"), ("Tab", "next worker"), pause]
    else:
        keys = [("q", "quit"), (move, "worker"), ("Enter", "log"), pause, ("e", "events"),
                ("m", "unpin" if opts.pinned_mission else "pin"), ("a", "unicode" if opts.ascii_only else "ascii")]
    parts: list[str] = []
    room = width
    for key, label in keys:  # most useful first; the rest drop off whole on narrow screens
        room -= len(key) + len(label) + 3 + 2 * bool(parts)
        if room < 0:
            break
        parts.append(f"{_bold(f'[{key}]', opts.color_mode)} {_style(label, _MUTED, opts.color_mode)}")
    return "  ".join(parts)


def _rule(title: str, width: int, opts: TuiOptions, *, spec: tuple[tuple[int, int, int], int, str] | None = None,
          note: str = "") -> str:
    """Section heading: a bold title on a quiet rule, with an optional note at the right end."""
    m, dash = opts.color_mode, "-" if opts.ascii_only else "─"
    tail = f" {note} {dash * 2}" if note else ""
    title = _fit(title, width - 4 - len(tail), opts.ascii_only)
    fill = dash * max(0, width - 4 - _cols(title) - len(tail))
    head = _style(title, spec, m, bold=True) if spec else _bold(title, m)
    return f"{_style(dash * 2, _MUTED, m)} {head} {_style(fill + tail, _MUTED, m)}"


def _render_waiting(snap: TuiSnapshot, width: int, height: int, opts: TuiOptions) -> list[str]:
    wait_l = f"asw watch: waiting ({one_line(snap.reason) or 'waiting'})"
    next_l = one_line(snap.next_action) or "Next: asw start"
    lines: list[str] = []
    if width >= 80 and height >= 9:
        lines.extend(_gradient(_watch_clip(r, width), opts.color_mode, bold=True) for r in _SPLASH)
        lines.extend(["", _style(_watch_clip(wait_l, width), _AMBER, opts.color_mode, bold=True),
                      _style(_watch_clip(next_l, width), _CYAN, opts.color_mode)])
    else:
        if height >= 4:
            lines.append(_gradient(_watch_clip(r"\<>/ agent-swarm [STANDBY]", width), opts.color_mode, bold=True))
        lines.append(_style(_watch_clip(wait_l, width), _AMBER, opts.color_mode))
        if height >= 2:
            lines.append(_style(_watch_clip(next_l, width), _CYAN, opts.color_mode))
    if height >= len(lines) + 2:
        lines.append("")
    if height >= len(lines) + 1 and height >= 4:
        lines.append(_footer(width, opts, waiting=True))
    return lines[:height]


def _placeholder(value: str, ascii_only: bool) -> str:
    return "-" if ascii_only and value == "—" else value


def _render_workers(workers: Sequence[WorkerRow], w: int, budget: int, frame: int, anim: bool, opts: TuiOptions) -> list[str]:
    if budget <= 0:
        return []
    m, asc = opts.color_mode, opts.ascii_only
    # The role column repeats the icon and usually the name, so it is the first to go.
    table, show_model, show_role = w >= 60, w >= 80, w >= 100
    if table and budget == 1 and workers:
        return [_style(f"+{len(workers)} more", _MUTED, m)]
    lines: list[str] = []
    if table:
        longest = max((_cols(one_line(row.name)) for row in workers), default=0)
        name_w = max(14, min(longest, 30, w - (57 if show_model else 36)))
        hdr = f"     {'Worker':<{name_w}}  {'State':<13} {'Elapsed':>7} {'Tokens':>7}"
        if show_role:
            hdr += f"  {'Role':<10}"
        if show_model:
            hdr += "  Model"
        model_w = w - len(hdr) + len("Model")
        lines.append(_style(hdr, _MUTED, m, bold=True))
        rb = budget - 1
    else:
        rb, state_w = budget, min(13, max(4, w // 3))
        name_w = max(1, w - 6 - state_w)
    if rb <= 0:
        return lines[:budget]
    if not workers:
        lines.append(_style("     (no workers yet)", _MUTED, m))
        return lines[:budget]
    over = max(0, len(workers) - rb)
    count = max(1, rb - int(bool(over)))
    start = max(0, opts.selected - count + 1)
    show = workers[start:start + count]
    for index, row in enumerate(show, start):
        kind = classify_role(row.role_kind)
        rgb, c256, c16, iu, ia, fu, fa = _ROLES[kind]
        spec = (rgb, c256, c16)
        w_anim = row.animating and anim
        glyph = (fa if asc else fu)[frame % 4] if w_anim else (ia if asc else iu)
        icon = _style(glyph, spec, m, bold=w_anim)
        selected = index == opts.selected
        marker = _style("> " if selected else "  ", _CYAN, m, bold=True)
        name = _pad(one_line(row.name), name_w, asc)
        prefix = icon + marker + (_style(name, _CYAN, m, bold=True) if selected else name)
        st = one_line(row.state)
        state = _pad(st, 13 if table else state_w, asc)
        line = f"{prefix}{'  ' if table else ' '}{_style(state, _STATE_SPECS.get(st, _MUTED), m, bold=st in ('running', 'failed', 'needs collect'))}"
        if table:
            for value in (one_line(row.elapsed), one_line(row.tokens)):
                cell = _pad(_placeholder(value, asc), 7, asc, right=True)
                line += " " + (_style(cell, _MUTED, m) if value == "—" else cell)
        if show_role:
            line += "  " + _style(_pad(kind, 10, asc), spec, m)
        if show_model:
            line += "  " + _fit(_placeholder(one_line(row.model), asc), model_w, asc)
        lines.append(line)
    if over:
        lines.append(_style(f"     +{len(workers) - len(show)} more   selected {opts.selected + 1}/{len(workers)}", _MUTED, m))
    return lines[:budget]


def _render_events(events: Sequence[EventLine], w: int, budget: int, opts: TuiOptions,
                   total: int | None = None) -> list[str]:
    if budget <= 0:
        return []
    m, asc = opts.color_mode, opts.ascii_only
    total = max(len(events), total or 0)
    show = events[-(budget - 1):] if budget > 1 else ()
    older = total - len(show)
    lines = [_rule("Events", w, opts, note=f"+{older} more" if older else "")]
    if not total:
        lines.append(_style("(no events)", _MUTED, m))
    role_w = min(24, max(10, w // 5), max((_cols(one_line(ev.role_name)) for ev in show), default=0))
    for ev in show:
        tag = one_line(ev.kind)
        lines.append(" ".join((
            _style(_pad(one_line(ev.timestamp), 8, asc), _MUTED, m),
            _style(_pad(tag, 6, asc), _TAG_SPECS.get(tag, _MUTED), m, bold=tag == "FAIL"),
            _style(_pad(one_line(ev.role_name), role_w, asc), _ROLES[classify_role(ev.role_kind)][:3], m) + " ",
            _fit(one_line(ev.summary), max(0, w - 18 - role_w), asc),
        )))
    return lines[:budget]


def _render_log(worker: WorkerRow, width: int, height: int, opts: TuiOptions) -> list[str]:
    mode = "Paused" if opts.paused else ("History" if opts.scroll else "Live")
    title = f"{mode} log  /  {one_line(worker.name)}  /  {one_line(worker.state)}  /  {one_line(worker.model)}"
    lines = [_rule(title, width, opts, spec=_AMBER if opts.paused or opts.scroll else _CYAN)]
    records = opts.log if opts.expanded else opts.preview or opts.log
    if not opts.expanded:  # one raw JSON record must not fill the preview; the expanded log wraps it in full
        records = tuple(_fit(line, width, opts.ascii_only) if line.startswith("{") else line for line in records)
    rows = _wrapped_tail(records, width, height - 1 + opts.scroll)
    offset = min(opts.scroll, max(0, len(rows) - height + 1))
    shown = rows[offset:offset + height - 1][::-1]
    if not opts.expanded:  # quiet the repeated "assistant" / "command" labels so the message stands out
        shown = [_LOG_LABEL_RE.sub(lambda label: _style(label[0], _MUTED, opts.color_mode), row) for row in shown]
    return lines + shown


def _wrapped_tail(records: tuple[str, ...], width: int, limit: int) -> list[str]:
    """Newest row first, wrapping by display cells and preserving indentation."""
    rows = []
    for line in reversed(records):
        chunks = []
        start = used = 0
        for i, char in enumerate(line):
            cells = _watch_char_width(char)
            if used + cells > width and i > start:
                chunks.append(line[start:i])
                start, used = i, 0
            used += cells
        chunks.append(line[start:])
        rows.extend(reversed(chunks))
        if len(rows) >= limit:
            break
    return rows


def render_tui_frame(
    snapshot: TuiSnapshot, *, width: int, height: int, frame_idx: int = 0, options: TuiOptions | None = None,
) -> str:
    w, h = max(1, int(width)), max(1, int(height))
    opts = options if options is not None else TuiOptions()
    if snapshot.mode == "waiting":
        return "\n".join(_clip_ansi(line, w) for line in _render_waiting(snapshot, w, h, opts)[:h])

    m = opts.color_mode
    anim = snapshot.has_running and not opts.paused and opts.anim_fps > 0
    status, mission, objective = one_line(snapshot.status) or "ACTIVE", one_line(snapshot.mission_id), one_line(snapshot.objective)
    asc = opts.ascii_only
    badge = f"[{status}]"
    badge_spec = _GREEN if snapshot.mode == "finished" else _CYAN
    flags = "".join(f"{flag} " for flag, on in (("[PAUSED]", opts.paused), ("[PIN]", opts.pinned_mission)) if on)
    flag_text = _style(flags, _AMBER, m, bold=True) if flags else ""
    if w < 60:
        header = [f"{_gradient(_watch_clip(r'\<>/ agent-swarm', max(1, w - len(badge) - 1)), m, bold=True)} {_style(badge, badge_spec, m, bold=True)}"]
        if h >= 10:
            header.extend([flag_text + _bold(_fit(mission, w - len(flags), asc), m),
                           _fit(objective, w, asc)])
    else:
        emb = (_EMBLEM_A if asc else _EMBLEM_U)[frame_idx % 4] if anim else _EMBLEM_IDLE
        bw = max(1, w - 7)
        states = [row.state for row in snapshot.workers]
        tallies = [("running", sum(row.animating for row in snapshot.workers)),
                   ("done", states.count("done")), ("failed", states.count("failed"))]
        meta = f"wave {snapshot.wave} elapsed: {_placeholder(snapshot.elapsed or '—', asc)}"
        used = len(meta) + sum(len(f"  {n} {label}") for label, n in tallies)
        if (waiting := states.count("needs collect")) and used + len(f"  {waiting} needs collect") <= bw:
            tallies.append(("needs collect", waiting))
        sep = "  " if used <= bw else " "
        meta = sep.join([meta, *(_style(f"{n} {label}", _STATE_SPECS[label] if n else _MUTED, m) for label, n in tallies)])
        header = [
            f"{_gradient(emb[0], m, bold=True)}  {_gradient('agent-swarm', m, bold=True)}  {_bold(_fit(mission, max(0, bw - 16 - len(badge) - len(flags)), asc), m)}  {_style(badge, badge_spec, m, bold=True)}{' ' + flag_text if flags else ''}",
            f"{_gradient(emb[1], m, bold=True)}  {meta}",
            f"{_gradient(emb[2], m, bold=True)}  {_style('Objective:', _MUTED, m)} {_fit(objective, bw - 11, asc)}",
        ]
    if opts.expanded and opts.log and snapshot.workers and h >= 3:
        lines = _render_log(snapshot.workers[opts.selected], w, h - 1, opts)
        lines.extend([""] * (h - 1 - len(lines)))
        lines.append(_footer(w, opts))
        return "\n".join(_clip_ansi(line, w) for line in lines)
    if h < len(header) + 3 and len(header) > 1:
        header = header[:1]

    done, total = snapshot.checks_done, snapshot.checks_total
    named = w >= 80  # room for gate names; the checklist tally then sits beside the next action
    tally = f"checks {done}/{total}" if named and total else ""
    act, act_w = one_line(snapshot.next_action), w - (len(tally) + 2 if tally else 0)
    if snapshot.mode == "finished" and snapshot.result_ready and snapshot.result_path:
        pre, rp = f"Next: {status} ", one_line(snapshot.result_path)
        avail = max(1, act_w - _cols(pre))
        if _cols(rp) > avail:
            ell = "..." if asc else "…"
            rp = ell + _watch_clip(rp[::-1], max(0, avail - len(ell)))[::-1]
        act = pre + rp
    head, colon, rest = _fit(act, act_w, asc).partition(":")
    action = _style(head + colon, _CYAN, m, bold=True) + (_bold(rest, m) if rest else "")
    if tally:
        action += " " * (w - _cols(head + colon + rest) - len(tally)) + _style(tally, _GREEN if done == total else _AMBER, m)

    g_parts = []
    for name, value in snapshot.gates:
        name, value = one_line(name), one_line(value)
        # An unmet gate is normal while workers run; only a failed G3 is already a problem then.
        alarm = value == "BLOCK" and (name == "G3" or not snapshot.has_running)
        spec = _ROSE if alarm else {"ok": _GREEN, "BLOCK": _AMBER, "pending": _AMBER}.get(value, _MUTED)
        if named:
            g_parts.append(f"{name} {_GATE_NAMES.get(name, '')} {_style(value, spec, m, bold=value == 'BLOCK')}")
        else:
            g_parts.append(_style(f"{name}:{value}", spec, m, bold=value == "BLOCK"))
    gates = ("  " if named else " ").join(g_parts)
    if total and not named:
        gates += f"  checks: {done}/{total}" if w >= 60 else f" {done}/{total}"

    below = 3 if h >= len(header) + 3 else max(0, h - len(header))
    gap = int(h >= 18)
    body = max(0, h - len(header) - below - gap)
    log_budget = 0
    if opts.log and snapshot.workers and body >= 5:
        log_budget = max(3, body // 3)
        body -= log_budget
    w_need, e_need = 1 + max(1, len(snapshot.workers)), 1 + min(7, max(1, len(snapshot.events)))
    if opts.show_events and w >= 60 and body >= 5:
        w_budget = min(w_need, max(3, body - min(e_need, max(2, body // 3))))
        e_budget = body - w_budget
        spare = e_budget - e_need
    else:
        w_budget, e_budget = body, 0
        spare = w_budget - w_need
    # Tall screens separate the sections, but never at the cost of a worker row.
    roomy = h >= 28 and spare >= 2
    if roomy:
        w_budget, e_budget = (w_budget, e_budget - 2) if e_budget else (w_budget - 2, 0)

    lines = list(header)
    if roomy:
        lines.append("")
    if below >= 1:
        lines.append(action)
    if below >= 2:
        lines.append(gates)
    lines.extend([""] * gap)
    lines.extend(_render_workers(snapshot.workers, w, w_budget, frame_idx, anim, opts))
    if e_budget > 0:
        lines.extend([""] * roomy)
        lines.extend(_render_events(snapshot.events, w, e_budget, opts, snapshot.event_count))
    if log_budget:
        lines.extend([""] * roomy)
        lines.extend(_render_log(snapshot.workers[opts.selected], w, h - len(lines) - 1, opts))
    if below >= 3:
        lines.extend([""] * (h - len(lines) - 1))
        lines.append(_footer(w, opts))
    return "\n".join(_clip_ansi(line, w) for line in lines[:h])


def _term_size(out: TextIO) -> tuple[int, int]:
    try:
        if getattr(out, "isatty", lambda: False)():
            sz = os.get_terminal_size(out.fileno())
            return max(1, sz.columns), max(1, sz.lines)
    except (OSError, ValueError, AttributeError):
        pass
    sz = shutil.get_terminal_size((80, 24))
    return max(1, sz.columns), max(1, sz.lines)


def _paint_tty(out: TextIO, frame: str, rows: int) -> None:
    lines = frame.split("\n")[:rows]
    # Erase each line BEFORE writing so full-width lines never lose their last cell on pending wrap.
    buf = ["\x1b[?2026h", *(f"\x1b[{i};1H\x1b[2K{line}" for i, line in enumerate(lines, 1))]
    if len(lines) < rows:
        buf.append(f"\x1b[{len(lines) + 1};1H\x1b[J")
    buf.append("\x1b[?2026l")
    out.write("".join(buf))
    out.flush()


_ESC_TIMEOUT = 0.05
_SEQ_TIMEOUT = 0.5


class _KeyParser:
    def __init__(self) -> None:
        self._state = "normal"
        self._esc_at = 0.0
        self._modified = False

    def feed(self, data: bytes, now: float) -> list[str]:
        keys: list[str] = []
        for byte in data:
            if byte == 0x03:
                self._state = "normal"
                keys.append("\x03")
                continue
            if self._state == "esc" and now - self._esc_at > _ESC_TIMEOUT:
                self._state = "normal"
            elif self._state in ("csi", "ss3") and now - self._esc_at > _SEQ_TIMEOUT:
                self._state = "normal"
            if self._state == "normal":
                if byte == 0x1B:
                    self._state = "esc"
                    self._esc_at = now
                else:
                    keys.append(chr(byte))
            elif self._state == "esc":
                if byte == 0x5B:  # '[' -> CSI
                    self._state = "csi"
                    self._modified = False
                    self._esc_at = now
                elif byte == 0x4F:  # 'O' -> SS3
                    self._state = "ss3"
                    self._esc_at = now
                elif byte == 0x1B:
                    self._esc_at = now
                else:
                    self._state = "normal"
            elif self._state == "ss3":
                if byte == 0x1B:
                    self._state = "esc"
                    self._esc_at = now
                else:
                    self._state = "normal"
                    if byte in (65, 66):
                        keys.append("k" if byte == 65 else "j")
            elif self._state == "csi":
                if 0x40 <= byte <= 0x7E:
                    if not self._modified and byte in (65, 66):
                        keys.append("k" if byte == 65 else "j")
                    self._state = "normal"
                elif 0x20 <= byte <= 0x3F:
                    self._modified = True
                    self._esc_at = now
                elif byte == 0x1B:
                    self._state = "esc"
                    self._esc_at = now
                else:
                    self._state = "normal"
        return keys


def _read_nonblocking(fd: int, size: int = 4096) -> bytes | None:
    """Read up to ``size`` bytes without blocking; return None on EAGAIN/EINTR, b'' on EOF."""
    was_blocking = os.get_blocking(fd)
    try:
        if was_blocking:
            os.set_blocking(fd, False)
        return os.read(fd, size)
    except (BlockingIOError, InterruptedError):
        return None
    except OSError as exc:
        if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
            return None
        raise
    finally:
        if was_blocking:
            try:
                os.set_blocking(fd, True)
            except OSError:
                pass


def _stream_encoding(out: TextIO) -> str:
    enc = getattr(out, "encoding", None)
    if isinstance(enc, str) and enc.strip():
        return enc.strip()
    return locale.getpreferredencoding(False) or ""


def _job_control_orphaned() -> bool:
    """Whether this process group is the session leader's group, so no shell could resume it."""
    try:
        return os.getpgrp() == os.getsid(0)
    except (AttributeError, OSError):
        return False


def _encode_safe(frame: str, encoding: str | None, width: int) -> str:
    if not encoding:
        return frame
    try:
        frame.encode(encoding)
        return frame
    except UnicodeEncodeError:
        safe = frame.encode(encoding, errors="replace").decode(encoding, errors="replace")
        return "\n".join(_clip_ansi(line, width) for line in safe.split("\n"))
    except LookupError:
        return frame


def run_tui(
    *, squad_dir: str | Path, mission_id: str | None, interval: float, once: bool,
    log_fn: Callable[[int], tuple[str, ...]] | None = None,
    poll_fn: Callable[[str | None], TuiSnapshot], env: Mapping[str, str] | None = None,
    stdout: TextIO | None = None, stdin: TextIO | None = None,
) -> int:
    if not math.isfinite(interval) or interval <= 0:
        raise ValueError("--interval must be positive and finite")
    _ = squad_dir
    environ = os.environ if env is None else env
    out, inp = (sys.stdout if stdout is None else stdout), (sys.stdin if stdin is None else stdin)
    out_tty, in_tty = bool(getattr(out, "isatty", lambda: False)()), bool(getattr(inp, "isatty", lambda: False)())
    no_anim = environ.get("ASW_NO_ANIM") == "1"
    out_encoding = _stream_encoding(out)
    opts = TuiOptions(
        color_mode=detect_color_mode(environ, is_tty=out_tty and in_tty),
        ascii_only=(environ.get("ASW_ASCII") == "1") or ("utf" not in out_encoding.lower()),
        pinned_mission=mission_id, interval=float(interval), anim_fps=0.0 if no_anim else 4.0,
    )

    if once or not (out_tty and in_tty):
        cols, rows = _term_size(out)
        frame = _encode_safe(
            render_tui_frame(poll_fn(opts.pinned_mission), width=cols, height=rows, frame_idx=0, options=opts),
            out_encoding, cols,
        )
        out.write(frame + "\n")
        out.flush()
        return 0

    fd = inp.fileno()
    old_termios = termios.tcgetattr(fd)
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)
    sig_state: dict[str, Any] = {"stop": None, "resize": False, "suspend": False, "resume": False,
                                "in_poll": False, "painting": False}
    prev_handlers: dict[int, Any] = {}
    sigint = getattr(signal, "SIGINT", None)
    last_painted: dict[str, Any] = {"snap": None, "fidx": 0, "owner": None}

    class _PollInterrupted(BaseException):
        pass

    def _wake() -> None:
        try:
            os.write(wake_w, b"\x00")
        except OSError:
            pass

    def _stop_code(signum: int) -> int:
        return 0 if signum == sigint else 128 + int(signum)

    def _set_flag(key: str, val: Any) -> Callable[[int, Any], None]:
        def _handler(signum: int, _frame: Any) -> None:
            sig_state[key] = signum if val is None else val
            _wake()
        return _handler

    def _on_stop(signum: int, _frame: Any) -> None:
        sig_state["stop"] = signum
        _wake()
        if sig_state["in_poll"]:
            sig_state["in_poll"] = False
            raise _PollInterrupted

    def _call_slow(fn: Callable[[], Any]) -> Any:
        """Run slow work (poll or log read) so stop signals interrupt it and SIGWINCH repaints during it."""
        sig_state["in_poll"] = True
        try:
            if sig_state["stop"] is not None:
                raise _PollInterrupted
            return fn()
        finally:
            sig_state["in_poll"] = False

    def _call_poll() -> TuiSnapshot:
        return _call_slow(lambda: poll_fn(opts.pinned_mission))

    def _on_tstp(signum: int, _frame: Any) -> None:
        sig_state["resume"] = False
        _set_flag("suspend", True)(signum, _frame)

    orphaned = _job_control_orphaned()
    on_tstp: Any = signal.SIG_IGN if orphaned else _on_tstp

    def _enter() -> None:
        tty.setcbreak(fd)
        out.write("\x1b[?1049h\x1b[?25l")
        out.flush()

    def _leave() -> None:
        old_mask = None
        if prev_handlers and hasattr(signal, "pthread_sigmask"):
            old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, prev_handlers)
        try:
            for fn in (lambda: (out.write("\x1b[?25h\x1b[?1049l"), out.flush()),
                       lambda: termios.tcsetattr(fd, termios.TCSADRAIN, old_termios)):
                try:
                    fn()
                except (OSError, termios.error):
                    pass
        finally:
            if old_mask is not None:
                signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)

    def _owner(snap: TuiSnapshot) -> tuple[str, str] | None:
        if not snap.workers:
            return None
        index = min(max(0, opts.selected), len(snap.workers) - 1)
        row = snap.workers[index]
        return (snap.mission_id, row.key or row.name)

    def _sync_log_owner(snap: TuiSnapshot) -> None:
        owner = _owner(snap)
        if owner != last_painted["owner"]:
            last_painted["owner"], opts.log, opts.preview = owner, (), ()

    def _paint(snap: TuiSnapshot, fidx: int) -> None:
        _sync_log_owner(snap)
        last_painted["snap"], last_painted["fidx"] = snap, fidx
        cols, rows = _term_size(out)
        if opts.scroll and opts.log:
            visible = max(1, rows - 2)
            available = len(_wrapped_tail(opts.log, cols, visible + opts.scroll))
            opts.scroll = min(opts.scroll, max(0, available - visible))
        frame = _encode_safe(
            render_tui_frame(snap, width=cols, height=rows, frame_idx=fidx, options=opts),
            out_encoding, cols,
        )
        _paint_tty(out, frame, rows)

    def _on_sigwinch(signum: int, _frame: Any) -> None:
        sig_state["resize"] = True
        _wake()
        # While polling, the main thread is inside poll_fn, so painting the last frame here cannot collide.
        if not sig_state["in_poll"] or sig_state["painting"]:
            return
        sig_state["painting"] = True
        try:
            while sig_state["resize"] and sig_state["in_poll"]:
                sig_state["resize"] = False
                snap = last_painted["snap"]
                if snap is None:
                    break
                try:
                    _paint(snap, last_painted["fidx"])
                except Exception:
                    break
        finally:
            sig_state["painting"] = False
        if sig_state["resize"] and sig_state["in_poll"]:
            _on_sigwinch(signum, _frame)

    def refresh_log() -> None:
        if snapshot.workers:
            opts.selected = min(max(0, opts.selected), len(snapshot.workers) - 1)
        _sync_log_owner(snapshot)
        if not log_fn or not snapshot.workers:
            tail: tuple[str, ...] = ()
        else:
            # A signal while the log is read must repaint this snapshot, never one from before the switch.
            last_painted["snap"] = snapshot
            tail = _call_slow(lambda: log_fn(opts.selected))
        if tail != opts.log:
            opts.log = tail
            opts.preview = tuple(map(preview_line, tail))
        if not tail:
            opts.scroll = 0

    key_parser = _KeyParser()
    handlers = [("SIGINT", _on_stop), ("SIGTERM", _on_stop), ("SIGHUP", _on_stop),
                ("SIGWINCH", _on_sigwinch), ("SIGTSTP", on_tstp)]
    if not orphaned:
        handlers.append(("SIGCONT", _set_flag("resume", True)))

    try:
        for name, handler in handlers:
            if (sig := getattr(signal, name, None)) is not None:
                prev_handlers[sig] = signal.signal(sig, handler)

        _enter()
        snapshot = _call_poll()
        if sig_state["stop"] is not None:
            return _stop_code(int(sig_state["stop"]))
        now = time.monotonic()
        next_poll, frame_idx = now + opts.interval, 0
        anim_step = (1.0 / opts.anim_fps) if opts.anim_fps > 0 else 0.25
        animating = snapshot.has_running and not opts.paused and opts.anim_fps > 0
        next_anim: float | None = (now + anim_step) if animating else None
        refresh_log()
        _paint(snapshot, frame_idx)

        while True:
            if sig_state["stop"] is not None:
                return _stop_code(int(sig_state["stop"]))
            if sig_state["suspend"]:
                sig_state["suspend"] = False
                _leave()
                if sig_state["stop"] is not None:
                    return _stop_code(int(sig_state["stop"]))
                if not sig_state["resume"] and (tstp := getattr(signal, "SIGTSTP", None)) is not None:
                    signal.signal(tstp, signal.SIG_DFL)
                    os.kill(os.getpid(), tstp)
                    signal.signal(tstp, on_tstp)
                if sig_state["stop"] is not None:
                    return _stop_code(int(sig_state["stop"]))
                sig_state["resume"] = False
                _enter()
                _paint(snapshot, frame_idx)
                now = time.monotonic()
                next_poll = now + opts.interval
                next_anim = (now + anim_step) if animating else None
                continue

            now = time.monotonic()
            deadline = next_poll if next_anim is None else min(next_poll, next_anim)
            try:
                readable, _, _ = select.select([fd, wake_r], [], [], max(0.0, deadline - now))
            except OSError as exc:
                if exc.errno != errno.EINTR:
                    raise
                readable = []

            if wake_r in readable:
                try:
                    os.read(wake_r, 64)
                except OSError:
                    pass
            if sig_state["stop"] is not None:
                return _stop_code(int(sig_state["stop"]))
            if sig_state["suspend"]:
                continue

            dirty = False
            if sig_state["resume"]:
                sig_state["resume"] = False
                _enter()
                dirty = True
            if sig_state["resize"]:
                sig_state["resize"] = False
                dirty = True

            read_tail = False
            if fd in readable:
                data = _read_nonblocking(fd, 4096)
                if data == b"":
                    return 0
                if data:
                    for ch in key_parser.feed(data, time.monotonic()):
                        if ch in ("q", "Q", "\x03"):
                            return 0
                        if ch in ("j", "k", "\t") and snapshot.workers:
                            if opts.expanded and ch != "\t":
                                if opts.log:
                                    opts.scroll = max(0, opts.scroll + (1 if ch == "k" else -1))
                                if not opts.scroll and not opts.paused:
                                    read_tail = True
                                dirty = True
                            elif len(snapshot.workers) > 1:
                                opts.selected = (opts.selected + (-1 if ch == "k" else 1)) % len(snapshot.workers)
                                opts.scroll = 0
                                read_tail = True
                                dirty = True
                        elif ch in ("\r", "\n") and opts.log:
                            opts.expanded = not opts.expanded
                            opts.scroll = 0
                            if not opts.paused:
                                read_tail = True
                            dirty = True
                        elif ch == "g" and opts.expanded:
                            opts.scroll, opts.paused = 0, False
                            read_tail = True
                            dirty = True
                        elif ch == " ":
                            opts.paused, dirty = not opts.paused, True
                            if not opts.paused:
                                opts.scroll = 0
                                read_tail = True
                        elif ch in ("a", "A"):
                            opts.ascii_only, dirty = not opts.ascii_only, True
                        elif ch in ("e", "E"):
                            opts.show_events, dirty = not opts.show_events, True
                        elif ch in ("m", "M"):
                            opts.pinned_mission = None if opts.pinned_mission is not None else (snapshot.mission_id or None)
                            dirty = True
                    animating = snapshot.has_running and not opts.paused and opts.anim_fps > 0
                    next_anim = (time.monotonic() + anim_step) if (animating and next_anim is None) else (next_anim if animating else None)

            now = time.monotonic()
            if now >= next_poll:
                previous = snapshot
                snapshot = _call_poll()
                old_index = opts.selected
                old_row = previous.workers[old_index] if old_index < len(previous.workers) else None
                old_key = (old_row.key or old_row.name) if old_row is not None else None
                keys = [row.key or row.name for row in snapshot.workers]
                if previous.mission_id != snapshot.mission_id or old_key is None or old_key not in keys:
                    opts.selected, opts.expanded, opts.scroll = 0, False, 0
                    read_tail = True
                else:
                    opts.selected = keys.index(old_key)
                    if not opts.paused and (not opts.scroll or not opts.log):
                        read_tail = True
                if sig_state["stop"] is not None:
                    return _stop_code(int(sig_state["stop"]))
                now = time.monotonic()
                next_poll = now + opts.interval
                animating = snapshot.has_running and not opts.paused and opts.anim_fps > 0
                if animating and (next_anim is None or now >= next_anim):
                    frame_idx += 1
                    next_anim = now + anim_step
                elif not animating:
                    next_anim = None
                dirty = True
            elif next_anim is not None and now >= next_anim:
                frame_idx += 1
                next_anim = now + anim_step
                dirty = True

            if read_tail:
                refresh_log()
            if dirty:
                _paint(snapshot, frame_idx)
    except _PollInterrupted:
        return _stop_code(int(sig_state["stop"]))
    except KeyboardInterrupt:
        return 0
    finally:
        _leave()
        for sig, prev in prev_handlers.items():
            try:
                signal.signal(sig, prev)
            except (OSError, ValueError):
                pass
        for pfd in (wake_r, wake_w):
            try:
                os.close(pfd)
            except OSError:
                pass
