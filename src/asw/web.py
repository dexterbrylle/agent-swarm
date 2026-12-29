"""Loopback-only browser view over the same ledger and commands as the terminal."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import unicodedata
from contextlib import ExitStack
from dataclasses import asdict
from datetime import datetime
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from asw import cli, evidence, spawn, tui, web_actions, worker_progress
from asw.fsutil import private_mkdir, write_private_text
from asw.ownership import exclusive
from asw.redact import PEM_BEGIN_RE, PEM_END_RE, REDACTED_SECRET, redact_text
from asw.resources import safe_python_env, stable_path
from asw.schema import BudgetConfig, EventType
from asw.store import DB_NAME, LedgerStore, _select_events, utc_now, validate_mission_id, validate_role
from asw.watch_log import _log_file, preview_line, worker_log_mtime, worker_tail
from asw.web_actions import (
    ActionError,
    LEAD_PROVIDERS,
    _branch_ref,
    _branch_status,
    _checklist_rows,
    _clean_for,
    _completed_settlement,
    _git_bytes,
    _git_proc,
    _git_text,
    _is_aborted,
    _lead_running,
    _read_lead_json,
    _role_item_rows,
    _target_branch,
    _worker_context,
    ensure_collectors,
    launch,
    launch_options,
    lead_options,
    project_dir,
    project_scope,
)

ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/web.css": ("web.css", "text/css"),
    "/web.js": ("web.js", "text/javascript"),
    "/scout.svg": ("scout.svg", "image/svg+xml"),
    "/geist.woff2": ("geist-latin-wght-normal.woff2", "font/woff2"),
    "/geist-mono.woff2": ("geist-mono-latin-wght-normal.woff2", "font/woff2"),
    "/art-claude.png": ("art-claude.png", "image/png"),
    "/art-codex.png": ("art-codex.png", "image/png"),
    "/art-agy.png": ("art-agy.png", "image/png"),
    "/art-pi.png": ("art-pi.png", "image/png"),
    "/art-lead.png": ("art-lead.png", "image/png"),
}

DIFF_LIMIT = 256 * 1024
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_BINARY_RE = re.compile(r"^Binary files (.+) and (.+) differ$")
_BASE64_LINE_RE = re.compile(r"^[A-Za-z0-9+/=]{40,}$")
_BRANCH_STATS_CACHE: dict[tuple[str, str, str, str], tuple[int, bool, int]] = {}


def _elapsed(start: str | None, end: str | None) -> float | None:
    if not start or not end:
        return None
    age = cli._age_seconds(start, end)
    return max(0.0, age) if age is not None else None


def _visible_controls(text: str) -> str:
    """Replace control and format characters (except tab) with visible symbols."""
    out = []
    changed = False
    for ch in text:
        code = ord(ch)
        if code < 32 and ch != "\t":
            out.append(chr(0x2400 + code))
            changed = True
        elif code == 0x7F:
            out.append("\u2421")
            changed = True
        elif 0x80 <= code <= 0x9F or code in (0x2028, 0x2029) or unicodedata.category(ch) == "Cf":
            out.append(f"\\u{code:04x}")
            changed = True
        else:
            out.append(ch)
    return "".join(out) if changed else text


def _preview_lines(lines: tuple[str, ...] | list[str]) -> list[str]:
    return [line for raw in lines if (line := preview_line(raw))]


_LEAD_USAGE_CACHE: dict[tuple[str, str, str], tuple[int | None, float | None, bool]] = {}
_LEAD_USAGE_CACHE_MAX = 64
_LEAD_USAGE_BYTES = 32 * 1024 * 1024


def _lead_usage(
    root: Path, mission: str, record: dict[str, Any], running: bool,
) -> tuple[int | None, float | None, bool]:
    if running:
        return None, None, False
    token = record.get("token") if isinstance(record.get("token"), str) else ""
    harness = record.get("harness") if isinstance(record.get("harness"), str) else ""
    if not re.fullmatch(r"[0-9a-f]{32}", token) or harness not in ("claude", "codex", "agy", "pi"):
        return None, None, False
    key = (str(root), mission, token)
    cached = _LEAD_USAGE_CACHE.pop(key, None)
    if cached is not None:
        _LEAD_USAGE_CACHE[key] = cached
        return cached
    try:
        with _log_file(Path(root), mission, f"lead-{token}.log") as (fd, info):
            offset = max(0, info.st_size - _LEAD_USAGE_BYTES)
            data = os.pread(fd, _LEAD_USAGE_BYTES, offset)
    except (ValueError, OSError):
        return None, None, False
    if offset:
        data = data.partition(b"\n")[2]
    try:
        _, tokens, cost = spawn.extract_host_result_and_usage(harness, data.decode("utf-8", "replace"))
    except (ValueError, OSError):
        return None, None, False
    value = (tokens, cost, offset > 0)
    _LEAD_USAGE_CACHE[key] = value
    while len(_LEAD_USAGE_CACHE) > _LEAD_USAGE_CACHE_MAX:
        _LEAD_USAGE_CACHE.pop(next(iter(_LEAD_USAGE_CACHE)))
    return value


def _lead_info(root: Path, mission: str, spellings: list[str], clean: Any) -> tuple[dict | None, dict | None]:
    record = _read_lead_json(root, mission)
    if record is None:
        return None, None
    token = record.get("token")
    lines = worker_tail(root, mission, "lead", {"spawn_token": token} if isinstance(token, str) else {}, spellings)
    running = _lead_running(record)
    tokens, cost, partial = _lead_usage(root, mission, record, running)
    info = {
        "running": running,
        "harness": clean(record.get("harness") or ""),
        "model": clean(record.get("model") or ""),
        "started_at": clean(record.get("started_at") or ""),
        "tokens_used": tokens,
        "cost_usd": cost,
        "usage_partial": partial,
        "output": _preview_lines(lines),
    }
    return record, info


def snapshot(root: Path, mission: str | None, selected: str | None) -> dict:
    """Project only display fields. Raw ledger payloads include paths, prompts and launch tokens."""
    root = Path(root)
    if not (root / DB_NAME).is_file():
        return {"history": []}
    store = LedgerStore(root)
    history = store.recent_missions()
    if not history:
        return {"history": []}
    current = cli.read_current(root)
    if isinstance(current, str) and current not in history:
        try:
            validate_mission_id(current)
            store.status_events(current)
        except (ValueError, OSError, sqlite3.Error):
            pass
        else:
            history = (history[:49] if len(history) >= 50 else history) + [current]
    if mission is not None:
        requested = validate_mission_id(mission)
    else:
        requested = current if current in history else history[0]
    try:
        events = store.status_events(requested)
    except ValueError as exc:
        if str(exc).startswith("Unknown mission:"):
            return {"mode": "waiting", "requested_mission": redact_text(requested),
                    "history": [redact_text(mid) for mid in history]}
        raise
    state = cli.mission_state(events)
    now = utc_now()
    clean, spellings, redaction_values = _clean_for(state, events)
    evaluated = evidence.evaluate_claims(events)
    replayed = evaluated["replayed_keys"]
    superseded = evaluated["superseded_keys"]

    finish_events = [ev for ev in events if ev.event_type is EventType.MISSION_FINISH]
    finish_ts = finish_events[-1].timestamp if finish_events and state.status == "FINISHED" else None
    aborted, abort_ts = _is_aborted(events)
    clock_end = finish_ts or abort_ts or now

    needs_collect_by_worker: dict[int, bool] = {}
    for worker in state.workers.values():
        if worker.get("state") in ("SPAWNING", "RUNNING"):
            needs_collect_by_worker[id(worker)] = bool(cli._needs_collect(worker, now))

    view = tui.build_snapshot(
        state, now, replayed, spellings=spellings, events=events,
        result_path=root / requested / "result.json",
        needs_collect_fn=lambda w, _now: needs_collect_by_worker.get(id(w), False),
        age_seconds_fn=cli._age_seconds,
    )
    result = asdict(view)
    del result["result_path"]
    for row, ev in zip(result["events"], events[-200:]):
        row["timestamp"] = clean(ev.timestamp)
    result["history"] = [clean(mid) for mid in history]
    result["done"] = clean(state.done_predicate)
    result["checks"] = [{"id": clean(c["id"]), "item": clean(c["item"]), "resolved": bool(c.get("resolved"))}
                        for c in state.checklist]
    result["next_action"] = "Mission finished" if view.mode == "finished" else view.next_action.removeprefix("Next: ")
    start = events[0].timestamp
    result["seconds"] = cli._age_seconds(start, clock_end) or 0
    for row in result["workers"]:
        role = row.pop("key")
        worker = state.workers[role]
        details = worker.get("details", {})
        row.update(
            began=cli._age_seconds(start, worker.get("spawned_at")) or 0,
            ended=cli._age_seconds(start, _role_end_ts(events, role, clock_end)) or 0,
            harness=clean(details.get("harness", "")),
            branch=clean(details.get("branch", "")),
            verdict=clean(worker.get("result_status", "")),
            summary=clean(worker.get("blocked_reason") or worker.get("summary") or
                          (worker["fail_reasons"][-1] if row["state"] == "failed" and worker["fail_reasons"] else "")),
        )

    lead_record, lead = _lead_info(root, requested, spellings, clean)
    if (lead_record is not None and lead is not None and not lead["running"]
            and state.status == "ACTIVE" and not aborted):
        ensure_collectors(root, requested, state, command_fn=web_actions._command, dedupe=True)
    result["aborted"] = aborted
    result["lead"] = lead
    result["decisions"] = [
        {"timestamp": clean(d.timestamp), "role": clean(d.role), "what": clean(d.what),
         "why": clean(d.why), "result": clean(d.result)}
        for d in reversed(state.decisions)
    ][:50]
    result.update(_task_projection(
        root, requested, state, events, clean, replayed, superseded, needs_collect_by_worker,
        start, clock_end, lead_record, lead, aborted, finish_ts, now,
        redaction_values=redaction_values,
    ))

    selected_lead = selected == "lead" and "lead" not in state.workers and lead is not None
    if selected_lead:
        result["selected"] = "lead"
        result["output"] = lead["output"]
    elif view.workers:
        focus = next((w for w in view.workers if w.name == selected), None)
        focus = focus or next((w for w in view.workers if w.animating), view.workers[0])
        lines = worker_tail(root, requested, focus.key, state.workers[focus.key].get("details", {}), spellings)
        result["selected"] = focus.name
        result["output"] = _preview_lines(lines)
    return result



def _reported_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def _reported_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return float(value)


def _iso_or_none(value: Any, clean: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return clean(value)


def _worker_detail_lane(root: Path, role: str, ctx: dict[str, Any], state: Any, worker: dict[str, Any],
                        events: list[Any], clean: Any, replayed: set[str], now: str, aborted: bool) -> tuple[str, bool, str, str]:
    raw_state = ctx["raw_state"]
    needs_collect = raw_state in ("SPAWNING", "RUNNING") and bool(cli._needs_collect(worker, now))
    if raw_state in ("SPAWNING", "RUNNING"):
        if needs_collect:
            lane, state_label = "review", "needs collect"
        else:
            lane, state_label = "in_progress", raw_state.lower()
    elif raw_state == "COMPLETED":
        state_label = "done"
        item_rows = _role_item_rows(_checklist_rows(state), role, ctx["claim_ids"])
        branch_status = None
        details = ctx["details"]
        if isinstance(details.get("branch"), str) and details.get("branch"):
            project = project_dir(root)
            toplevel = cli.git_toplevel(project)
            if toplevel is not None:
                base_sha = state.defaults.get("base_sha") if isinstance(state.defaults.get("base_sha"), str) else None
                target_branch = _target_branch(project)
                branch_tips = _branch_tips(project)
                target_ref = f"refs/heads/{target_branch}" if target_branch else None
                target_sha = (branch_tips.get(target_ref) if target_ref is not None
                              else _git_text(project, "rev-parse", "--verify", "--quiet", "HEAD^{commit}"))
                branch_status = _branch_status(
                    project, base_sha, worker, clean, toplevel=toplevel,
                    target_branch=target_branch, target_sha=target_sha,
                    branch_tips=branch_tips, skip_status=state.status == "FINISHED" or aborted,
                    stats_cache=_BRANCH_STATS_CACHE,
                )
        settled, _, _ = _completed_settlement(role, ctx, item_rows, replayed, branch_status, state=state)
        lane = "done" if settled else "review"
    elif raw_state == "FAILED":
        lane, state_label = "review", "failed"
    elif raw_state == "REAPED":
        lane, state_label = "done", "reaped"
    else:
        lane, state_label = "review", (raw_state.lower() or "waiting")
    if lane == "review" and (state.status == "FINISHED" or aborted):
        lane = "done"
    return raw_state, needs_collect, lane, state_label


def worker_detail(root: Path, mission: str, role: str) -> dict:
    root = Path(root)
    mission = validate_mission_id(mission)
    role = validate_role(role)
    if not (root / DB_NAME).is_file():
        raise ValueError(f"Unknown mission: {mission}")
    store = LedgerStore(root)
    events = store.status_events(mission)
    state = cli.mission_state(events)
    clean, _spellings, redaction_values = _clean_for(state, events)
    now = utc_now()
    aborted, _abort_ts = _is_aborted(events)
    replayed = evidence.evaluate_claims(events)["replayed_keys"]
    lead_record = _read_lead_json(root, mission)

    if role in state.workers:
        worker = state.workers[role]
        ctx = _worker_context(mission, state, events, role)
        details = ctx["details"]
        raw_state, needs_collect, lane, state_label = _worker_detail_lane(
            root, role, ctx, state, worker, events, clean, replayed, now, aborted,
        )
        running = raw_state in ("SPAWNING", "RUNNING") and not needs_collect
        ended_at = None
        if raw_state == "COMPLETED" and ctx["complete_ev"] is not None:
            ended_at = _iso_or_none(_event_end_ts(ctx["complete_ev"]), clean)
        elif raw_state == "FAILED" and ctx["fail_ev"] is not None:
            ended_at = _iso_or_none(_event_end_ts(ctx["fail_ev"]), clean)
        elif raw_state == "REAPED" and ctx["reap_ev"] is not None:
            ended_at = _iso_or_none(ctx["reap_ev"].timestamp, clean)
        task_raw = details.get("task")
        task, task_truncated = worker_progress.redact_task(task_raw if isinstance(task_raw, str) else "", clean)
        progress = worker_progress.detail_progress(
            root, mission, role, details, clean, running=running, redaction_values=redaction_values,
        )
        return {
            "mission": clean(mission),
            "role": clean(role),
            "launch": clean(ctx["launch"]),
            "kind": "worker",
            "harness": clean(str(details.get("harness") or "")),
            "provider": clean(str(details.get("provider_family") or details.get("provider") or "")),
            "model": clean(str(details.get("model") or "")),
            "effort": clean(str(details.get("effort") or "")),
            "state": state_label,
            "lane": lane,
            "running": running,
            "started_at": _iso_or_none(ctx["spawned_at"], clean),
            "ended_at": ended_at,
            "last_activity_at": progress["last_activity_at"],
            "tokens_used": _reported_int(worker.get("tokens_used")),
            "cost_usd": _reported_float(worker.get("cost_usd")),
            "task": task,
            "task_truncated": task_truncated,
            "current": progress["current"],
            "steps": progress["steps"],
            "steps_truncated": progress["steps_truncated"],
            "counts": progress["counts"],
            "files": progress["files"],
            "notice": progress["notice"],
        }

    if role == "lead" and lead_record is not None:
        token = lead_record.get("token") if isinstance(lead_record.get("token"), str) else ""
        running = _lead_running(lead_record)
        lead_tokens, lead_cost, _ = _lead_usage(root, mission, lead_record, running)
        started = lead_record.get("started_at") if isinstance(lead_record.get("started_at"), str) else None
        harness = clean(str(lead_record.get("harness") or ""))
        provider = clean(str(lead_record.get("provider") or LEAD_PROVIDERS.get(str(lead_record.get("harness") or ""), "")))
        launch_seed = f"{mission}:lead:{token}:{started or ''}"
        launch = hashlib.sha256(launch_seed.encode()).hexdigest()[:16]
        details = {"spawn_token": token}
        task_raw = lead_record.get("task") if isinstance(lead_record.get("task"), str) else state.objective
        task, task_truncated = worker_progress.redact_task(task_raw if isinstance(task_raw, str) else "", clean)
        progress = worker_progress.detail_progress(
            root, mission, "lead", details, clean, running=running, redaction_values=redaction_values,
        )
        return {
            "mission": clean(mission),
            "role": "lead",
            "launch": launch,
            "kind": "lead",
            "harness": harness,
            "provider": provider,
            "model": clean(str(lead_record.get("model") or "")),
            "effort": clean(str(lead_record.get("effort") or "")),
            "state": "running" if running else "stopped",
            "lane": "in_progress" if running else "done",
            "running": running,
            "started_at": _iso_or_none(started, clean),
            "ended_at": None if running else _iso_or_none(lead_record.get("ended_at"), clean),
            "last_activity_at": progress["last_activity_at"],
            "tokens_used": _reported_int(lead_tokens),
            "cost_usd": _reported_float(lead_cost),
            "task": task,
            "task_truncated": task_truncated,
            "current": progress["current"],
            "steps": progress["steps"],
            "steps_truncated": progress["steps_truncated"],
            "counts": progress["counts"],
            "files": progress["files"],
            "notice": progress["notice"],
        }
    raise ValueError(f"Unknown role: {role}")

def _event_end_ts(event: Any) -> str:
    payload = event.payload if isinstance(event.payload, dict) else {}
    ended = payload.get("ended_at")
    if isinstance(ended, str) and ended and cli._age_seconds(ended, ended) is not None:
        return ended
    return event.timestamp


def _role_end_ts(events: list[Any], role: str, clock_end: str) -> str:
    end = clock_end
    for event in events:
        if event.role != role:
            continue
        if event.event_type is EventType.WORKER_SPAWNING:
            end = clock_end
        elif event.event_type in (EventType.WORKER_COMPLETE, EventType.WORKER_FAIL, EventType.WORKER_REAP):
            end = _event_end_ts(event) if event.event_type is not EventType.WORKER_REAP else event.timestamp
    return end


def _branch_tips(project: Path) -> dict[str, str]:
    out = _git_text(project, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads")
    tips: dict[str, str] = {}
    if not out:
        return tips
    for line in out.splitlines():
        parts = line.split(" ", 1)
        if len(parts) == 2 and parts[0] and parts[1]:
            tips[parts[0]] = parts[1].strip()
    return tips


def _task_projection(root: Path, mission: str, state: Any, events: list[Any], clean: Any,
                     replayed: set[str], superseded: set[str], needs_collect_by_worker: dict[int, bool],
                     start: str, clock_end: str, lead_record: dict | None,
                     lead: dict | None, aborted: bool, finish_ts: str | None, now: str,
                     redaction_values: Any = ()) -> dict:
    base_sha = state.defaults.get("base_sha") if isinstance(state.defaults.get("base_sha"), str) else None
    project = None
    toplevel = None
    target_branch = None
    target_sha = None
    branch_tips: dict[str, str] | None = None
    mission_over = state.status == "FINISHED" or aborted
    if any(isinstance((state.workers[r].get("details") or {}).get("branch"), str)
           and (state.workers[r].get("details") or {}).get("branch")
           for r in state.workers):
        project = project_dir(root)
        toplevel = cli.git_toplevel(project)
        if toplevel is not None:
            target_branch = _target_branch(project)
            branch_tips = _branch_tips(project)
            target_ref = f"refs/heads/{target_branch}" if target_branch else None
            target_sha = (
                branch_tips.get(target_ref) if target_ref is not None
                else _git_text(project, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
            )

    checklist_rows = _checklist_rows(state)

    contexts: dict[str, dict[str, Any]] = {}
    item_ids: dict[str, list[str]] = {}
    item_rows: dict[str, list[dict]] = {}
    covered: set[str] = set()
    for role in state.workers:
        ctx = _worker_context(mission, state, events, role)
        contexts[role] = ctx
        rows = _role_item_rows(checklist_rows, role, ctx["claim_ids"])
        item_rows[role] = rows
        item_ids[role] = [row["id"] for row in rows]
        covered.update(item_ids[role])

    tasks: list[dict] = []
    worker_tasks: list[dict] = []
    for role, worker in sorted(state.workers.items()):
        ctx = contexts[role]
        details = ctx["details"]
        rev = ctx["rev"]
        spawned_at = ctx["spawned_at"]
        last_complete = ctx["last_complete"]
        complete_ev = ctx["complete_ev"]
        fail_ev = ctx["fail_ev"]
        reap_ev = ctx["reap_ev"]
        raw_state = ctx["raw_state"]
        needs_collect = needs_collect_by_worker.get(id(worker), False)
        claims_out = []
        for key, claim_id, claim in ctx["claims"]:
            if key in superseded:
                replay = "superseded"
            elif key in replayed:
                replay = "verified"
            else:
                replay = "pending"
                generation = last_complete.seq if last_complete else 0
                if any(ev.event_type is EventType.CLAIM_VERIFIED and ev.seq > generation
                       and ev.payload.get("claim_id") == claim_id for ev in rev):
                    replay = "failed"
            ev_rec = claim.evidence
            command = ev_rec.command if ev_rec is not None else None
            claims_out.append({
                "id": clean(claim_id),
                "summary": clean(claim.summary),
                "verdict": clean(claim.verdict.value),
                "replay": replay,
                "command": clean(command) if command is not None else None,
            })
        artifacts = []
        if complete_ev is not None:
            result_payload = complete_ev.payload.get("result") if isinstance(complete_ev.payload, dict) else None
            raw_artifacts = result_payload.get("artifacts") if isinstance(result_payload, dict) else None
            if isinstance(raw_artifacts, list):
                artifacts = [clean(a) for a in raw_artifacts if isinstance(a, str)]
        branch_status = (
            _branch_status(
                project, base_sha, worker, clean,
                toplevel=toplevel,
                target_branch=target_branch,
                target_sha=target_sha,
                branch_tips=branch_tips,
                skip_status=mission_over,
                stats_cache=_BRANCH_STATS_CACHE,
            )
            if project is not None and toplevel is not None else None
        )
        work_begin_ts = spawned_at
        work_end_ts: str | None = None
        wait_begin_ts: str | None = None
        wait_end_ts: str | None = None
        approved = False
        if raw_state in ("SPAWNING", "RUNNING"):
            if needs_collect:
                lane, state_label = "review", "needs collect"
                work_end_ts = worker_log_mtime(root, mission, role, details) or spawned_at
                wait_begin_ts, wait_end_ts = work_end_ts, clock_end
            else:
                lane, state_label = "in_progress", raw_state.lower()
                work_end_ts = clock_end
        elif raw_state == "COMPLETED":
            state_label = "done"
            work_end_ts = _event_end_ts(complete_ev) if complete_ev else spawned_at
            wait_begin_ts = work_end_ts
            settled, approved, settle_ts = _completed_settlement(
                role, ctx, item_rows[role], replayed, branch_status, state=state,
            )
            lane = "done" if settled else "review"
            wait_end_ts = settle_ts if settled else clock_end
        elif raw_state == "FAILED":
            lane, state_label = "review", "failed"
            work_end_ts = _event_end_ts(fail_ev) if fail_ev else spawned_at
            wait_begin_ts, wait_end_ts = work_end_ts, clock_end
        elif raw_state == "REAPED":
            lane, state_label = "done", "reaped"
            work_end_ts = reap_ev.timestamp if reap_ev else spawned_at
        else:
            lane, state_label = "review", (raw_state.lower() or "waiting")
            work_end_ts = clock_end
            wait_begin_ts, wait_end_ts = work_end_ts, clock_end
        if lane == "review" and (state.status == "FINISHED" or aborted):
            lane = "done"
        launch = ctx["launch"]
        title = next((row["item"] for row in item_rows[role] if row["id"] == role), None)
        if title is None and item_rows[role]:
            title = item_rows[role][0]["item"]
        summary_raw = (worker.get("blocked_reason") or worker.get("summary")
                       or (worker["fail_reasons"][-1] if raw_state == "FAILED" and worker.get("fail_reasons") else ""))
        running = raw_state in ("SPAWNING", "RUNNING") and not needs_collect
        progress = worker_progress.watch_progress(
            root, mission, role, details, clean, running=running, redaction_values=redaction_values,
        )
        first_spawned_at = next(
            (ev.timestamp for ev in ctx["rev"] if ev.event_type is EventType.WORKER_SPAWNING),
            spawned_at,
        )
        task = {
            "id": clean(role),
            "kind": "worker",
            "role": clean(role),
            "title": clean(title or role),
            "lane": lane,
            "state": state_label,
            "provider": clean(details.get("provider_family") or details.get("provider") or ""),
            "harness": clean(details.get("harness") or ""),
            "model": clean(details.get("model") or ""),
            "first_began_s": _elapsed(start, first_spawned_at),
            "work_began_s": _elapsed(start, work_begin_ts),
            "work_ended_s": _elapsed(start, work_end_ts),
            "wait_began_s": _elapsed(start, wait_begin_ts),
            "wait_ended_s": _elapsed(start, wait_end_ts),
            "work_s": _elapsed(work_begin_ts, work_end_ts) or 0.0,
            "wait_s": _elapsed(wait_begin_ts, wait_end_ts) or 0.0,
            "summary": clean(summary_raw),
            "verdict": clean(worker.get("result_status", "")),
            "launch": launch,
            "claims": claims_out,
            "artifacts": artifacts,
            "branch_status": branch_status,
            "checklist_item_ids": [clean(rid) for rid in item_ids[role]],
            "approved": approved,
            "current_step": progress["current_step"],
            "last_activity_at": progress["last_activity_at"],
            "tokens_used": _reported_int(worker.get("tokens_used")),
            "cost_usd": _reported_float(worker.get("cost_usd")),
            "effort": clean(str(details.get("effort") or "")),
        }
        tasks.append(task)
        worker_tasks.append(task)

    if lead_record is not None and lead is not None and not any(t["id"] == "lead" for t in worker_tasks):
        token = lead_record.get("token") if isinstance(lead_record.get("token"), str) else ""
        started = lead_record.get("started_at") if isinstance(lead_record.get("started_at"), str) else None
        running = lead["running"]
        work_end = clock_end if running else (
            worker_log_mtime(root, mission, "lead", {"spawn_token": token}) or started or clock_end
        )
        launch_seed = f"{mission}:lead:{token}:{started or ''}"
        lead_progress = worker_progress.watch_progress(
            root, mission, "lead", {"spawn_token": token}, clean, running=running,
            redaction_values=redaction_values,
        )
        lead_tokens, lead_cost = lead.get("tokens_used"), lead.get("cost_usd")
        tasks.append({
            "id": "lead",
            "kind": "lead",
            "role": "lead",
            "title": "Lead",
            "lane": "in_progress" if running else "done",
            "state": "running" if running else "stopped",
            "provider": LEAD_PROVIDERS.get(lead["harness"], ""),
            "harness": lead["harness"],
            "model": lead["model"],
            "first_began_s": _elapsed(start, started),
            "work_began_s": _elapsed(start, started),
            "work_ended_s": _elapsed(start, work_end),
            "wait_began_s": None,
            "wait_ended_s": None,
            "work_s": _elapsed(started, work_end) or 0.0,
            "wait_s": 0.0,
            "summary": "",
            "verdict": "",
            "launch": hashlib.sha256(launch_seed.encode()).hexdigest()[:16],
            "claims": [],
            "artifacts": [],
            "branch_status": None,
            "checklist_item_ids": [],
            "approved": False,
            "current_step": lead_progress["current_step"],
            "last_activity_at": lead_progress["last_activity_at"],
            "tokens_used": _reported_int(lead_tokens),
            "cost_usd": _reported_float(lead_cost),
            "effort": clean(str(lead_record.get("effort") or "")),
        })

    for row in checklist_rows:
        if row["id"] in covered:
            continue
        resolved = row["resolved"]
        tasks.append({
            "id": clean(row["id"]),
            "kind": "checklist",
            "role": clean(row["role"]) if row["role"] else None,
            "title": clean(row["item"]),
            "lane": "done" if resolved else "todo",
            "state": "resolved" if resolved else "unresolved",
            "provider": "",
            "harness": "",
            "model": "",
            "first_began_s": None,
            "work_began_s": None,
            "work_ended_s": None,
            "wait_began_s": None,
            "wait_ended_s": None,
            "work_s": 0.0,
            "wait_s": 0.0,
            "summary": "",
            "verdict": "",
            "launch": None,
            "claims": [],
            "artifacts": [],
            "branch_status": None,
            "checklist_item_ids": [clean(row["id"])],
            "approved": False,
            "current_step": None,
            "last_activity_at": None,
            "tokens_used": None,
            "cost_usd": None,
            "effort": "",
        })

    review = [task for task in tasks if task["lane"] == "review"]
    work_values = [task["work_s"] for task in worker_tasks
                   if task["state"] == "done" and task["work_s"] is not None]
    wait_values = [task["wait_s"] for task in tasks
                   if task["kind"] != "checklist" and task["wait_began_s"] is not None
                   and task["wait_s"] is not None]
    usd_used = sum(float(worker.get("cost_usd") or 0) for worker in state.workers.values())
    tokens_used = sum(int(worker.get("tokens_used") or 0) for worker in state.workers.values())
    cost_complete = not state.unreported_cost
    for worker in state.workers.values():
        if worker.get("cost_usd") is None and worker.get("tokens_used") is not None:
            cost_complete = False
    if lead is not None:
        if lead.get("running"):
            cost_complete = False
        else:
            lead_tokens, lead_cost = lead.get("tokens_used"), lead.get("cost_usd")
            tokens_used += int(lead_tokens or 0)
            if lead_cost is None or lead.get("usage_partial"):
                cost_complete = False
            if lead_cost is not None:
                usd_used += float(lead_cost)
    return {
        "tasks": tasks,
        "kpis": {
            "waiting_on_you": {
                "count": len(review),
                "oldest_wait_s": max((task["wait_s"] or 0 for task in review), default=0),
            },
            "avg_work_seconds": sum(work_values) / len(work_values) if work_values else None,
            "avg_wait_seconds": sum(wait_values) / len(wait_values) if wait_values else None,
            "spend": {
                "usd_used": usd_used,
                "max_usd": state.budget.max_usd,
                "tokens_used": tokens_used,
                "max_tokens": state.budget.max_tokens,
                "spawns_used": state.spawns_used,
                "max_spawns": state.budget.max_spawns,
                "cost_complete": cost_complete,
            },
        },
        "wait_by_author": [
            {"role": task["role"], "provider": task["provider"],
             "work_s": task["work_s"], "wait_s": task["wait_s"]}
            for task in worker_tasks
        ],
    }


def _diff_path(raw: str) -> str | None:
    text = raw.strip()
    if text == "/dev/null":
        return None
    if text.startswith("a/") or text.startswith("b/"):
        return text[2:]
    return text


def _parse_patch(text: str) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    hunk: dict[str, Any] | None = None
    old_line = new_line = 0
    old_rem = new_rem = 0
    raw_lines = text.split("\n")
    if raw_lines and raw_lines[-1] == "":
        raw_lines.pop()
    for line in raw_lines:
        if hunk is not None and (old_rem > 0 or new_rem > 0):
            if line.startswith("\\"):
                continue
            if line.startswith("+"):
                hunk["lines"].append({"kind": "add", "old": None, "new": new_line, "text": line[1:]})
                new_line += 1
                new_rem -= 1
                current["additions"] += 1
            elif line.startswith("-"):
                hunk["lines"].append({"kind": "del", "old": old_line, "new": None, "text": line[1:]})
                old_line += 1
                old_rem -= 1
                current["deletions"] += 1
            elif line.startswith(" ") or line == "":
                hunk["lines"].append({
                    "kind": "context", "old": old_line, "new": new_line,
                    "text": line[1:] if line.startswith(" ") else "",
                })
                old_line += 1
                new_line += 1
                old_rem -= 1
                new_rem -= 1
            else:
                hunk["lines"].append({"kind": "context", "old": old_line, "new": new_line, "text": line})
                old_line += 1
                new_line += 1
                old_rem -= 1
                new_rem -= 1
            if old_rem <= 0 and new_rem <= 0:
                hunk = None
            continue
        hunk = None
        if line.startswith("diff --git "):
            current = {
                "path": None, "old_path": None, "status": "modified",
                "additions": 0, "deletions": 0, "binary": False, "mode_change": None, "hunks": [],
            }
            files.append(current)
            rest = line[len("diff --git "):]
            if " b/" in rest:
                current["_header_b"] = rest.split(" b/", 1)[1]
            continue
        if current is None:
            continue
        if line.startswith("new file mode "):
            current["status"] = "added"
            continue
        if line.startswith("deleted file mode "):
            current["status"] = "deleted"
            continue
        if line.startswith("old mode "):
            current["_old_mode"] = line[len("old mode "):].strip()
            continue
        if line.startswith("new mode "):
            new_mode = line[len("new mode "):].strip()
            old_mode = current.pop("_old_mode", None)
            current["mode_change"] = f"{old_mode} -> {new_mode}" if old_mode else new_mode
            continue
        if line.startswith("rename from "):
            current["old_path"] = line[len("rename from "):]
            current["status"] = "renamed"
            continue
        if line.startswith("rename to "):
            current["path"] = line[len("rename to "):]
            current["status"] = "renamed"
            continue
        if line.startswith("Binary files "):
            match = _BINARY_RE.match(line)
            if match:
                path = _diff_path(match.group(2))
                if path is not None:
                    current["path"] = path
                old = _diff_path(match.group(1))
                if current["status"] == "renamed" and current.get("old_path") is None and old is not None:
                    current["old_path"] = old
            current["binary"] = True
            continue
        if line.startswith("--- "):
            path = _diff_path(line[4:])
            if path is not None:
                current["_minus"] = path
                if current["status"] == "deleted" or current["path"] is None:
                    current["path"] = path
            continue
        if line.startswith("+++ "):
            path = _diff_path(line[4:])
            if path is not None:
                current["path"] = path
            continue
        if line.startswith("@@ "):
            match = _HUNK_RE.match(line)
            if match is None:
                continue
            old_line = int(match.group(1))
            old_rem = int(match.group(2)) if match.group(2) is not None else 1
            new_line = int(match.group(3))
            new_rem = int(match.group(4)) if match.group(4) is not None else 1
            hunk = {"header": line, "lines": [], "_old_start": old_line, "_new_start": new_line}
            current["hunks"].append(hunk)
            if old_rem == 0 and new_rem == 0:
                hunk = None
            continue
    for item in files:
        if item["path"] is None:
            item["path"] = item.get("_header_b") or item.get("_minus") or ""
        item.pop("_header_b", None)
        item.pop("_minus", None)
        item.pop("_old_mode", None)
    return files


def _starts_inside_pem(project: Path, ref: str | None, path: str | None, line_no: int) -> bool:
    if not ref or not path or line_no <= 1:
        return False
    proc = _git_bytes(project, "show", f"{ref}:{path}")
    if proc is None or proc.returncode != 0:
        return False
    prefix = proc.stdout.decode("utf-8", "replace").split("\n")[:line_no - 1]
    in_pem = False
    for text in prefix:
        if PEM_BEGIN_RE.search(text):
            in_pem = True
        if PEM_END_RE.search(text):
            in_pem = False
    return in_pem


def _redact_side(
    originals: list[str],
    clean: Any,
    *,
    project: Path,
    ref: str | None,
    path: str | None,
    start_line: int,
    in_pem: bool,
) -> tuple[list[str], bool]:
    if not originals:
        return [], in_pem
    out = list(originals)
    joined = "\n".join(originals)
    cleaned = clean(joined)
    if cleaned != joined:
        parts = cleaned.split("\n")
        if len(parts) != len(originals):
            out = [REDACTED_SECRET] * len(originals)
        else:
            out = parts

    # Handle keys cut by hunk boundaries or the 256 KiB patch cap.
    has_end = any(PEM_END_RE.search(text) for text in originals)
    has_begin = any(PEM_BEGIN_RE.search(text) for text in originals)
    if not in_pem and ((has_end and not has_begin) or any(_BASE64_LINE_RE.match(t.strip()) for t in originals)):
        if _starts_inside_pem(project, ref, path, start_line):
            in_pem = True
    if in_pem:
        for i, orig in enumerate(originals):
            out[i] = REDACTED_SECRET
            if PEM_END_RE.search(orig):
                in_pem = False
    elif has_begin and not has_end:
        seen_begin = False
        for i, orig in enumerate(originals):
            if PEM_BEGIN_RE.search(orig):
                seen_begin = True
            if seen_begin:
                out[i] = REDACTED_SECRET
        in_pem = True
    else:
        for i, orig in enumerate(originals):
            if PEM_BEGIN_RE.search(orig):
                in_pem = True
                out[i] = REDACTED_SECRET
            elif in_pem:
                out[i] = REDACTED_SECRET
            if PEM_END_RE.search(orig):
                in_pem = False
    return out, in_pem


def diff(root: Path, mission: str, role: str) -> dict:
    """Read-only diff for one worker branch recorded in the ledger."""
    root = Path(root)
    mission = validate_mission_id(mission)
    role = validate_role(role)
    store = LedgerStore(root)
    events = store.status_events(mission)
    state = cli.mission_state(events)
    if role not in state.workers:
        raise ValueError(f"Unknown role: {role}")
    worker = state.workers[role]
    details = worker.get("details") if isinstance(worker.get("details"), dict) else {}
    clean, _, _ = _clean_for(state, events)

    base_sha = state.defaults.get("base_sha") if isinstance(state.defaults.get("base_sha"), str) else None
    raw_branch = details.get("branch") if isinstance(details.get("branch"), str) else None
    empty = {
        "role": clean(role), "base_sha": clean(base_sha) if base_sha else None,
        "head_sha": None, "stat": "", "truncated": False, "files": [],
    }
    branch_ref = _branch_ref(raw_branch)
    if branch_ref is None:
        return empty
    project = project_dir(root)
    if cli.git_toplevel(project) is None:
        raise ValueError("This project is not a Git repository.")
    head_sha = _git_text(project, "rev-parse", "--verify", "--quiet", f"{branch_ref}^{{commit}}")
    if base_sha is None:
        base_sha = _git_text(project, "merge-base", branch_ref, "HEAD")
    if not base_sha or not head_sha:
        raise ValueError("Cannot read this worker branch.")
    patch = _git_bytes(
        project, "-c", "core.quotePath=false", "-c", "color.ui=false", "-c", "diff.external=",
        "-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false",
        "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--find-renames",
        "--src-prefix=a/", "--dst-prefix=b/", "-U3",
        f"{base_sha}...{branch_ref}", "--",
    )
    if patch is None or patch.returncode != 0:
        raise ValueError("Cannot read this worker branch.")
    data, truncated = patch.stdout, False
    if len(data) > DIFF_LIMIT:
        truncated = True
        cut = data[:DIFF_LIMIT]
        end = cut.rfind(b"\n")
        data = cut[:end + 1] if end >= 0 else b""
    files = _parse_patch(data.decode("utf-8", "replace"))
    for item in files:
        raw_path = item["path"]
        raw_old_path = item["old_path"]
        old_in_pem = False
        new_in_pem = False
        for hunk in item["hunks"]:
            old_start = hunk.pop("_old_start", 1)
            new_start = hunk.pop("_new_start", 1)
            hlines = hunk["lines"]
            old_indices = [idx for idx, entry in enumerate(hlines) if entry["kind"] in ("context", "del")]
            new_indices = [idx for idx, entry in enumerate(hlines) if entry["kind"] in ("context", "add")]
            # Snapshot both sides before either mutates shared context lines.
            old_originals = [hlines[idx]["text"] for idx in old_indices]
            new_originals = [hlines[idx]["text"] for idx in new_indices]
            old_started_in_pem = old_in_pem
            new_started_in_pem = new_in_pem
            old_redacted, old_in_pem = _redact_side(
                old_originals, clean,
                project=project, ref=base_sha, path=raw_old_path or raw_path,
                start_line=old_start, in_pem=old_in_pem,
            )
            new_redacted, new_in_pem = _redact_side(
                new_originals, clean,
                project=project, ref=head_sha, path=raw_path,
                start_line=new_start, in_pem=new_in_pem,
            )
            for idx, orig, new_text in zip(old_indices, old_originals, old_redacted):
                if new_text != orig:
                    hlines[idx]["text"] = new_text
            for idx, orig, new_text in zip(new_indices, new_originals, new_redacted):
                if new_text != orig:
                    hlines[idx]["text"] = new_text
            raw_header = hunk["header"]
            hmatch = _HUNK_RE.match(raw_header)
            if hmatch is not None:
                hprefix = hmatch.group(0)
                trailing = raw_header[len(hprefix):].strip()
                if trailing and (
                    _BASE64_LINE_RE.match(trailing)
                    or old_started_in_pem
                    or new_started_in_pem
                    or _starts_inside_pem(project, base_sha, raw_old_path or raw_path, old_start)
                    or _starts_inside_pem(project, head_sha, raw_path, new_start)
                ):
                    raw_header = hprefix
            hunk["header"] = _visible_controls(clean(raw_header))
            for entry in hlines:
                entry["text"] = _visible_controls(entry["text"])
        item["path"] = _visible_controls(clean(raw_path))
        item["old_path"] = _visible_controls(clean(raw_old_path)) if raw_old_path else None
    stat_proc = _git_proc(
        project, "-c", "core.quotePath=false", "-c", "color.ui=false", "-c", "diff.external=",
        "-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false",
        "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--find-renames",
        "--src-prefix=a/", "--dst-prefix=b/", "--stat",
        f"{base_sha}...{branch_ref}", "--",
    )
    stat = clean(stat_proc.stdout.strip()) if stat_proc is not None and stat_proc.returncode == 0 else ""
    return {
        "role": clean(role),
        "base_sha": clean(base_sha),
        "head_sha": head_sha,
        "stat": stat,
        "truncated": truncated,
        "files": files,
    }


def _mission_spellings(root: Path, mission: str | None) -> list[str]:
    if not isinstance(mission, str) or not mission.strip():
        return []
    try:
        mid = validate_mission_id(mission.strip())
    except ValueError:
        return []
    if not (root / DB_NAME).is_file():
        return []
    try:
        store = LedgerStore(root)
        events = store.status_events(mid)
        state = cli.mission_state(events)
        return cli.held_out_redactions(state, events)
    except (ValueError, OSError, sqlite3.Error):
        return []


def _clean_post_body(root: Path, mission: str | None, value: Any) -> Any:
    redacted = cli.redact_data(value)[0]
    spellings = _mission_spellings(root, mission)
    if not spellings:
        return redacted

    def walk(node: Any) -> Any:
        if isinstance(node, str):
            return cli.redact_held_out(redact_text(node), spellings)
        if isinstance(node, list):
            return [walk(item) for item in node]
        if isinstance(node, dict):
            return {walk(k) if isinstance(k, str) else k: walk(v) for k, v in node.items()}
        return node

    return walk(redacted)


def _setup(root: Path, mission: str | None, interval: float) -> dict:
    project = project_dir(root)
    top = cli.git_toplevel(project)
    is_repo = top is not None
    branch = None
    dirty = False
    if is_repo:
        branch = _target_branch(project)
        status = _git_text(project, "--no-optional-locks", "status", "--porcelain")
        dirty = bool(status) if status is not None else False
    defaults = BudgetConfig()
    try:
        local_cfg = project / "agentswarm.toml"
        cfg_path = str(local_cfg) if local_cfg.is_file() else None
        default_allowed = list(cli._allowed_prefixes([], cfg_path))
    except (OSError, ValueError):
        default_allowed = list(cli.DEFAULT_ALLOWED_PREFIXES)
    return {
        "project": redact_text(project.name),
        "mission": redact_text(mission or ""),
        "interval": interval,
        "default_budget": {
            "max_spawns": defaults.max_spawns,
            "max_usd": defaults.max_usd,
            "max_tokens": defaults.max_tokens,
            "max_waves": defaults.max_waves,
            "wall_timeout_s": defaults.wall_timeout_s,
        },
        "default_allowed_prefixes": [redact_text(p) for p in default_allowed],
        "is_git_repo": is_repo,
        "branch": redact_text(branch) if branch else None,
        "dirty": dirty,
        "leads": lead_options(root),
    }


DASHBOARD_FILE = ".dashboard.json"
DASHBOARD_LOCK = ".dashboard.lock"
_IDLE_TIMEOUT = 1800.0
_IDLE_CHECK_INTERVAL = 30.0
_HEALTH_TIMEOUT = 1.5
_START_TIMEOUT = 10.0
_DASHBOARD_URL_RE = re.compile(r"^http://127\.0\.0\.1:(\d+)/#([A-Za-z0-9_-]+)$")


class Dashboard(ThreadingHTTPServer):
    def __init__(
        self,
        root: Path,
        mission: str | None,
        interval: float,
        *,
        project: Path | None = None,
        squad_link: Path | None = None,
        auto: bool = False,
        idle_timeout: float = _IDLE_TIMEOUT,
    ):
        super().__init__(("127.0.0.1", 0), Handler)
        self.origin = f"http://127.0.0.1:{self.server_port}"
        self.token = secrets.token_urlsafe(32)
        self.root, self.mission, self.interval = root, mission, interval
        self.project = Path(project).resolve() if project is not None else None
        self.squad_link = Path(squad_link) if squad_link is not None else None
        self.auto = bool(auto)
        self.idle_timeout = idle_timeout
        self.last_request = time.monotonic()
        self._stop_event = threading.Event()
        self.launch_lock = threading.Lock()
        self._mission_locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    def mission_lock(self, mission: str) -> threading.Lock:
        with self._locks_guard:
            if len(self._mission_locks) > 256:
                for key in list(self._mission_locks):
                    if key != mission and not self._mission_locks[key].locked():
                        self._mission_locks.pop(key, None)
            return self._mission_locks.setdefault(mission, threading.Lock())


class Handler(BaseHTTPRequestHandler):
    server: Dashboard
    timeout = 10

    def log_message(self, *args):
        pass  # Never log URLs or request bodies.

    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass

    def send_body(self, code, data, mime="application/json"):
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            return

    def do_GET(self):
        try:
            self.route(post=False)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass

    def do_POST(self):
        try:
            self.route(post=True)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass

    def _json_body(self) -> dict:
        size = int(self.headers.get("Content-Length", "0"))
        if self.headers.get_content_type() != "application/json" or not 0 < size <= 65536:
            raise ValueError("Send a JSON body up to 64 KiB.")
        data = json.loads(self.rfile.read(size))
        if not isinstance(data, dict):
            raise ValueError("Invalid request body.")
        return data

    def route(self, *, post: bool):
        server = self.server
        if self.headers.get("Host") != server.origin[7:]:
            return self.send_body(403, {"error": "Invalid host."})
        url = urlsplit(self.path)
        if not post and url.path in ASSETS:
            name, mime = ASSETS[url.path]
            try:
                data = files("asw").joinpath("data", "web", name).read_bytes()
            except (OSError, ValueError):
                return self.send_body(404, {"error": "Not found."})
            return self.send_body(200, data, mime)
        auth = self.headers.get("Authorization", "")
        if not secrets.compare_digest(auth.encode(), f"Bearer {server.token}".encode()) or (
            post and self.headers.get("Origin") != server.origin
        ):
            return self.send_body(403, {"error": "Open the private URL printed by asw watch --web."})
        if not post and url.path == "/api/health":
            return self.send_body(200, {"ok": True, "auto": server.auto})
        server.last_request = time.monotonic()
        post_mission: str | None = None
        with project_scope(server.project, server.squad_link):
            try:
                if not post and url.path == "/api/setup":
                    return self.send_body(200, cli.redact_data(_setup(server.root, server.mission, server.interval))[0])
                if not post and url.path == "/api/options":
                    return self.send_body(200, cli.redact_data(launch_options(server.root))[0])
                if not post and url.path == "/api/watch":
                    params = parse_qs(url.query, keep_blank_values=True)
                    requested = params["mission"][0] if "mission" in params else server.mission
                    safe = snapshot(server.root, requested, params.get("role", [None])[0])
                    return self.send_body(200, safe)
                if not post and url.path == "/api/worker":
                    params = parse_qs(url.query, keep_blank_values=True)
                    mission = params.get("mission", [None])[0]
                    role = params.get("role", [None])[0]
                    if not mission or not role:
                        raise ValueError("Give a mission and role.")
                    return self.send_body(200, worker_detail(server.root, mission, role))
                if not post and url.path == "/api/diff":
                    params = parse_qs(url.query, keep_blank_values=True)
                    mission = params.get("mission", [None])[0]
                    role = params.get("role", [None])[0]
                    if not mission or not role:
                        raise ValueError("Give a mission and role.")
                    return self.send_body(200, diff(server.root, mission, role))
                if post:
                    action = web_actions.ACTIONS.get(url.path)
                    if action is None:
                        return self.send_body(404, {"error": "Unknown route."})
                    data = self._json_body()
                    if url.path == "/api/start":
                        if not server.launch_lock.acquire(blocking=False):
                            return self.send_body(409, {"error": "A launch is already in progress."})
                        try:
                            code, body = action(server.root, data)
                        finally:
                            server.launch_lock.release()
                        post_mission = body.get("mission") if isinstance(body, dict) and isinstance(body.get("mission"), str) else None
                    else:
                        raw_mission = data.get("mission")
                        lock = None
                        if isinstance(raw_mission, str) and raw_mission.strip():
                            post_mission = validate_mission_id(raw_mission.strip())
                            lock = server.mission_lock(post_mission)
                        if lock is not None and not lock.acquire(blocking=False):
                            return self.send_body(409, {"error": "Another change is in progress for this mission."})
                        try:
                            code, body = action(server.root, data)
                        finally:
                            if lock is not None:
                                lock.release()
                    return self.send_body(code, _clean_post_body(server.root, post_mission, body))
                self.send_body(404, {"error": "Unknown route."})
            except ActionError as exc:
                body = _clean_post_body(server.root, post_mission, exc.body) if post else exc.body
                self.send_body(exc.status, body)
            except (ValueError, OSError, sqlite3.Error, RuntimeError, KeyError, TypeError, AttributeError) as exc:
                message = redact_text(str(exc)) if url.path != "/api/watch" else "Cannot read this mission. Check asw status."
                body = _clean_post_body(server.root, post_mission, {"error": message}) if post else {"error": message}
                self.send_body(400, body)


def _parse_dashboard_url(url: Any) -> tuple[int, str] | None:
    if not isinstance(url, str):
        return None
    match = _DASHBOARD_URL_RE.fullmatch(url)
    if match is None:
        return None
    port = int(match.group(1))
    if not 1 <= port <= 65535:
        return None
    return port, match.group(2)


def _read_dashboard_record(root: Path) -> dict[str, Any] | None:
    try:
        with ExitStack() as stack:
            dir_fd = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            stack.callback(os.close, dir_fd)
            flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(DASHBOARD_FILE, flags, dir_fd=dir_fd)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 65536:
                return None
            if (info.st_mode & 0o077) != 0:
                return None
            if hasattr(os, "getuid") and info.st_uid != os.getuid():
                return None
            data = os.read(fd, 65536)
    except (OSError, ValueError):
        return None
    try:
        record = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(record, dict):
        return None
    pid = record.get("pid")
    pid_start = record.get("pid_start")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    if not isinstance(pid_start, str) or not pid_start:
        return None
    if _parse_dashboard_url(record.get("url")) is None:
        return None
    return record


def _write_dashboard_record(root: Path, record: dict[str, Any]) -> Path:
    return write_private_text(root / DASHBOARD_FILE, json.dumps(record), mode=0o600)


def _remove_dashboard_record(root: Path, *, pid: int, pid_start: str, url: str) -> None:
    current = _read_dashboard_record(root)
    if current is None:
        return
    if current.get("pid") == pid and current.get("pid_start") == pid_start and current.get("url") == url:
        try:
            (root / DASHBOARD_FILE).unlink(missing_ok=True)
        except OSError:
            pass


def _dashboard_process_alive(record: dict[str, Any]) -> bool:
    pid = record.get("pid")
    pid_start = record.get("pid_start")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0 or not isinstance(pid_start, str):
        return False
    info = spawn._process_info(pid)
    return info is not None and not info[0].startswith("Z") and info[1] == pid_start


def _probe_dashboard(record: dict[str, Any], *, timeout: float = _HEALTH_TIMEOUT) -> bool:
    parsed = _parse_dashboard_url(record.get("url"))
    if parsed is None:
        return False
    port, token = parsed
    if not _dashboard_process_alive(record):
        return False
    conn: HTTPConnection | None = None
    try:
        conn = HTTPConnection("127.0.0.1", port, timeout=timeout)
        conn.request("GET", "/api/health", headers={
            "Host": f"127.0.0.1:{port}",
            "Authorization": f"Bearer {token}",
        })
        resp = conn.getresponse()
        body = resp.read(1024)
        if resp.status != 200:
            return False
        data = json.loads(body.decode("utf-8"))
        return isinstance(data, dict) and data.get("ok") is True
    except (OSError, ValueError, UnicodeDecodeError):
        return False
    finally:
        if conn is not None:
            conn.close()


def _wait_existing_dashboard(record: dict[str, Any], *, timeout: float | None = None) -> bool:
    """True if ``record`` answers health; False if its process exited; raise if alive but unresponsive."""
    wait_s = _START_TIMEOUT if timeout is None else timeout
    deadline = time.monotonic() + wait_s
    while True:
        if _probe_dashboard(record):
            return True
        if not _dashboard_process_alive(record):
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(
                f"Dashboard process {record['pid']} is still running but did not answer /api/health in time."
            )
        time.sleep(min(0.1, remaining))


def _worker_alive(worker: dict[str, Any], live_terminals: set[tuple[str, str]] | None) -> bool:
    details = worker.get("details", {})
    if details.get("dispatch_mode") == "herdr-core":
        terminal_id = details.get("terminal_id")
        if not terminal_id:
            return False
        token = details.get("spawn_token") or ""
        if live_terminals is not None:
            return (terminal_id, token) in live_terminals
        pid = details.get("pid")
        return isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 and not spawn.worker_exited(details)
    pid = details.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    return not spawn.worker_exited(details)


def _mission_has_live_worker(mission_id: str, state: Any) -> bool:
    active = spawn.active_workers(state)
    if not active:
        return False
    live_terminals: set[tuple[str, str]] | None = None
    if any(
        (d := state.workers.get(r, {}).get("details", {})).get("dispatch_mode") == "herdr-core"
        and d.get("terminal_id")
        for r in active
    ):
        from asw import herdr

        try:
            live_terminals = {
                (t["terminal_id"], t.get("token") or "")
                for t in herdr.list_mission_terminals(mission_id)
                if t.get("live")
            }
        except herdr.HerdrError:
            live_terminals = None
    return any(_worker_alive(state.workers.get(r, {}), live_terminals) for r in active)


def _parse_iso_ts(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
        return dt.timestamp()
    except ValueError:
        return None


def _project_is_active(root: Path, idle_seconds: float, *, now: float | None = None) -> bool:
    if not (root / DB_NAME).is_file():
        return False
    current = time.time() if now is None else now
    try:
        def _read(conn: sqlite3.Connection, initialized: bool) -> bool:
            if not initialized:
                return False
            rows = conn.execute(
                "SELECT DISTINCT mission_id FROM events WHERE event_type = 'mission_init'"
            ).fetchall()
            for (mission_id,) in rows:
                events = _select_events(conn, mission_id)
                if not any(ev.event_type is EventType.MISSION_INIT for ev in events):
                    continue
                state = spawn.mission_state(events)
                if state.status != "ACTIVE" or _is_aborted(events)[0]:
                    continue
                if _mission_has_live_worker(mission_id, state):
                    return True
                lead_rec = _read_lead_json(root, mission_id)
                if lead_rec is not None and _lead_running(lead_rec):
                    return True
                last_ev_ts = _parse_iso_ts(events[-1].timestamp)
                if last_ev_ts is not None and (current - last_ev_ts) < idle_seconds:
                    return True
                for role, worker in state.workers.items():
                    mtime = worker_log_mtime(root, mission_id, role, worker.get("details", {}))
                    mtime_ts = _parse_iso_ts(mtime)
                    if mtime_ts is not None and (current - mtime_ts) < idle_seconds:
                        return True
            return False

        return LedgerStore(root)._read_ledger(_read)
    except (sqlite3.Error, OSError, ValueError):
        return True


def ensure_dashboard(root: Path, *, timeout: float = _START_TIMEOUT) -> dict[str, Any]:
    """Ensure one detached dashboard is running for ``root`` and return ``{"url", "started"}``."""
    root = Path(root).resolve()
    private_mkdir(root)
    with exclusive(root / DASHBOARD_LOCK, "Dashboard start in progress.", wait=True):
        existing = _read_dashboard_record(root)
        if existing is not None:
            if _wait_existing_dashboard(existing, timeout=timeout):
                return {"url": existing["url"], "started": False}
            try:
                (root / DASHBOARD_FILE).unlink(missing_ok=True)
            except OSError:
                pass
        cmd = [
            stable_path(sys.executable),
            "-P",
            "-m", "asw.cli",
            "watch", "--web", "--auto", "--lock-held",
            "--squad-dir", str(root),
            "--interval", "1.0",
        ]
        cwd = project_dir(root)
        if not cwd.is_dir():
            cwd = root.parent if root.parent.is_dir() else root
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=safe_python_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"Dashboard process exited with status {proc.returncode}.")
            rec = _read_dashboard_record(root)
            if rec is not None and rec.get("pid") == proc.pid and _probe_dashboard(rec):
                return {"url": rec["url"], "started": True}
            time.sleep(0.05)
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            try:
                proc.kill()
            except OSError:
                pass
        raise RuntimeError("Dashboard did not become ready in time.")


def serve(
    root: Path,
    mission: str | None,
    interval: float,
    *,
    project: Path | None = None,
    squad_link: Path | None = None,
    auto: bool = False,
    lock_held: bool = False,
    idle_timeout: float = _IDLE_TIMEOUT,
) -> int:
    root = Path(root).resolve()
    if squad_link is not None:
        cli._prepare_central_squad(root, squad_link)
    else:
        private_mkdir(root)
    with ExitStack() as lock_stack:
        if not lock_held:
            lock_stack.enter_context(exclusive(root / DASHBOARD_LOCK, "Dashboard start in progress.", wait=True))
            existing = _read_dashboard_record(root)
            if existing is not None and _wait_existing_dashboard(existing):
                print(
                    f"Open {existing['url']}\nKeep this URL private. Dashboard is already running for this project.",
                    flush=True,
                )
                return 0
        pid = os.getpid()
        info = spawn._process_info(pid)
        if info is None:
            raise RuntimeError("Cannot determine dashboard process start time.")
        pid_start = info[1]
        with Dashboard(
            root, mission, interval,
            project=project, squad_link=squad_link, auto=auto, idle_timeout=idle_timeout,
        ) as server:
            url = f"{server.origin}/#{server.token}"
            _write_dashboard_record(root, {
                "pid": pid,
                "pid_start": pid_start,
                "url": url,
                "origin": server.origin,
                "auto": bool(auto),
            })
            lock_stack.close()
            if auto:
                def _watch_idle() -> None:
                    check_every = min(_IDLE_CHECK_INTERVAL, max(0.05, idle_timeout / 4))
                    while not server._stop_event.wait(check_every):
                        if (
                            (time.monotonic() - server.last_request) >= idle_timeout
                            and not _project_is_active(root, idle_timeout)
                        ):
                            server.shutdown()
                            return

                threading.Thread(target=_watch_idle, daemon=True).start()
            else:
                print(f"Open {url}\nKeep this URL private. Press Ctrl+C to stop serving.", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                server._stop_event.set()
                _remove_dashboard_record(root, pid=pid, pid_start=pid_start, url=url)
    return 0
