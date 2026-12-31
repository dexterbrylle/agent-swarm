"""The redacted display fields of one mission, as the web dashboard serves them."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from asw.cli import redact_held_out
from asw.redact import redact_output, sensitive_env_values
from asw.schema import EventType, LedgerEvent, MissionState, WorkerRunState
from asw.store import active_workers, one_line
from asw.verify import evaluate_all_gates

_ROLE_KINDS = frozenset({"lead", "worker", "scout", "challenger", "reviewer", "judge"})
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


@dataclass(frozen=True)
class WorkerRow:
    name: str
    role_kind: str
    state: str
    animating: bool
    model: str
    elapsed: str
    tokens: str
    key: str = field(repr=False)  # the unredacted role: never serve or show it


@dataclass(frozen=True)
class EventLine:
    timestamp: str
    role_kind: str
    role_name: str
    kind: str
    summary: str


@dataclass(frozen=True)
class MissionView:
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
    result_ready: bool
    event_count: int
    has_running: bool
    elapsed: str


def classify_role(role_name: str) -> str:
    lower = str(role_name).strip().lower()
    if lower in _ROLE_KINDS:
        return lower
    for needles, canonical in _HEURISTICS:
        if any(n in lower for n in needles):
            return canonical
    return "worker"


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


def build_view(
    state: MissionState, now: str, replayed: set[str] | None, *, spellings: list[str],
    events: Sequence[LedgerEvent], result_path: Path,
    needs_collect_fn: Callable[[dict[str, Any], str], bool],
    age_seconds_fn: Callable[[str, str], float | None],
) -> MissionView:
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

    if finished:
        next_action = "Mission finished"
    elif failed:
        next_action = f"failed {clean(failed[0])}"
    elif exited:
        collect = [r for r in sorted(exited) if state.workers[r].get("details", {}).get("pid")]
        next_action = f"asw collect {clean(collect[0])}" if collect else f"asw reap --role {clean(min(exited))}"
    elif checks_done < checks_total:
        next_action = "resolve checklist"
    elif not gate_map["G2"]["passed"] or not gate_map["G4"]["passed"]:
        next_action = "asw verify / asw resolve"
    else:
        next_action = "wait for running workers" if live else "asw finish"

    worker_rows: list[WorkerRow] = []
    for role, w in items:
        det = w.get("details") if isinstance(w.get("details"), Mapping) else {}
        raw_st = clean(w.get("state", "")).lower()
        st_lbl = "needs collect" if role in exited else ("done" if raw_st == "completed" else (raw_st or "waiting"))
        anim = (not finished) and w.get("state") == WorkerRunState.RUNNING.value and role not in exited
        age = age_seconds_fn(w.get("spawned_at", ""), now) if role in live and role not in exited else None
        worker_rows.append(WorkerRow(
            name=clean(role), role_kind=classify_role(role), state=st_lbl, animating=anim,
            model=clean(det.get("model") or "—") or "—", elapsed=_fmt_elapsed(age),
            tokens=_fmt_tokens(w.get("tokens_used"), clean), key=role,
        ))

    ev_lines: list[EventLine] = []
    for ev in events[-200:]:
        ev_lines.append(EventLine(
            timestamp=clean(ev.timestamp),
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

    return MissionView(
        mode="finished" if finished else "active", reason="", mission_id=clean(state.mission_id),
        status=clean(state.status), playbook=clean(state.playbook), objective=clean(state.objective),
        wave=int(state.wave), next_action=next_action, checks_done=checks_done, checks_total=checks_total,
        gates=gates, workers=tuple(worker_rows), events=tuple(ev_lines),
        result_ready=result_ready, event_count=int(state.event_count), has_running=any(w.animating for w in worker_rows),
        elapsed=elapsed,
    )
