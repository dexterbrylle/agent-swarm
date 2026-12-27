"""Loopback-only browser view over the same ledger and commands as the terminal."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
from contextlib import ExitStack
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from asw import cli, spawn, tui, web_actions
from asw.policy import build_worker_policy, git_helper_env
from asw.redact import redact_output, redact_text, refuse_secret, sensitive_env_values
from asw.schema import EventType
from asw.evidence import claim_key
from asw.store import DB_NAME, LedgerStore, utc_now, validate_mission_id, validate_role
from asw.watch_log import preview_line, worker_log_mtime, worker_tail
from asw.web_actions import ActionError, ACTIONS, launch, launch_options, lead_options, project_dir

_INITIAL_ACTIONS = web_actions.ACTIONS

ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/web.css": ("web.css", "text/css"),
    "/web.js": ("web.js", "text/javascript"),
    "/scout.svg": ("scout.svg", "image/svg+xml"),
    "/geist.woff2": ("geist-latin-wght-normal.woff2", "font/woff2"),
    "/geist-mono.woff2": ("geist-mono-latin-wght-normal.woff2", "font/woff2"),
}

DIFF_LIMIT = 256 * 1024
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_BINARY_RE = re.compile(r"^Binary files (.+) and (.+) differ$")
_LEAD_PROVIDERS = {"claude": "anthropic", "codex": "openai", "agy": "google", "pi": "pi"}


def _sec(start: str | None, ts: str | None) -> float | None:
    if not start or not ts:
        return None
    age = cli._age_seconds(start, ts)
    return max(0.0, age) if age is not None else None


def _dur(begin: str | None, end: str | None) -> float | None:
    if not begin or not end:
        return None
    age = cli._age_seconds(begin, end)
    return max(0.0, age) if age is not None else None


def _claims_for_role(state: Any, role: str) -> list[tuple[str, str, Any]]:
    out = []
    for key, claim in state.claims.items():
        try:
            owner, claim_id = json.loads(key)
        except (ValueError, TypeError):
            continue
        if owner == role and isinstance(claim_id, str):
            out.append((key, claim_id, claim))
    out.sort(key=lambda item: item[1])
    return out


def _git_proc(cwd: Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return cli._git(cwd, *args, check=False)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return None


def _git_bytes(cwd: Path, *args: str) -> subprocess.CompletedProcess[bytes] | None:
    try:
        return subprocess.run(
            ["git", "-C", str(cwd), *args], capture_output=True, timeout=120, env=git_helper_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _git_text(cwd: Path, *args: str) -> str | None:
    done = _git_proc(cwd, *args)
    return done.stdout.strip() if done is not None and done.returncode == 0 else None


def _branch_status(project: Path, base_sha: str | None, worker: dict[str, Any], clean: Any) -> dict | None:
    details = worker.get("details") if isinstance(worker.get("details"), dict) else {}
    branch = details.get("branch")
    if not isinstance(branch, str) or not branch.strip() or branch.startswith("-"):
        return None
    branch = branch.strip()
    if cli.git_toplevel(project) is None:
        return None
    target = _git_text(project, "rev-parse", "--abbrev-ref", "HEAD")
    target_branch = target if target and target != "HEAD" else None
    target_ref = target_branch or "HEAD"
    head_sha = _git_text(project, "rev-parse", "--verify", branch)
    ahead, merged, changed = 0, False, 0
    if head_sha:
        count = _git_text(project, "rev-list", "--count", f"{target_ref}..{branch}")
        if count and count.isdigit():
            ahead = int(count)
        ancestry = _git_proc(project, "merge-base", "--is-ancestor", branch, target_ref)
        merged = ancestry is not None and ancestry.returncode == 0
        base_ref = base_sha or target_ref
        names = _git_text(project, "diff", "--name-only", f"{base_ref}...{branch}")
        if names is not None:
            changed = len([line for line in names.splitlines() if line.strip()])
    dirty = False
    work_dir = details.get("work_dir")
    cwd = Path(work_dir) if isinstance(work_dir, str) and work_dir else project
    if cwd.is_dir():
        status = _git_text(cwd, "status", "--porcelain")
        dirty = bool(status) if status is not None else False
    return {
        "branch": clean(branch),
        "target_branch": clean(target_branch) if target_branch else None,
        "head_sha": head_sha,
        "ahead_commits": ahead,
        "merged": merged,
        "dirty": dirty,
        "changed_files": changed,
    }


def _read_lead_json(root: Path, mission: str) -> dict[str, Any] | None:
    try:
        with ExitStack() as stack:
            directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            stack.callback(os.close, directory)
            directory = os.open(mission, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            stack.callback(os.close, directory)
            fd = os.open("lead.json", os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 65536:
                return None
            data = os.read(fd, 65536)
    except (OSError, ValueError):
        return None
    try:
        record = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return record if isinstance(record, dict) else None


def _lead_running(record: dict[str, Any]) -> bool:
    pid = record.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    pgid = record.get("pgid", pid)
    if isinstance(pgid, bool) or not isinstance(pgid, int) or pgid <= 0:
        pgid = pid
    token = record.get("token") if isinstance(record.get("token"), str) else None
    start = record.get("pid_start") or record.get("start_identity") or record.get("start")
    start = start if isinstance(start, str) and start else None
    try:
        if spawn.group_ownership(pid, pgid, start, token) is spawn.GroupOwnership.OWNED:
            return True
    except (OSError, ValueError, RuntimeError):
        pass
    if start:
        info = spawn._process_info(pid)
        if info is not None and not info[0].startswith("Z") and info[1] == start:
            try:
                return os.getpgid(pid) == pgid
            except OSError:
                return False
    return False


def _lead_info(root: Path, mission: str, spellings: list[str], clean: Any) -> tuple[dict | None, dict | None]:
    record = _read_lead_json(root, mission)
    if record is None:
        return None, None
    token = record.get("token")
    lines = worker_tail(root, mission, "lead", {"spawn_token": token} if isinstance(token, str) else {}, spellings)
    info = {
        "running": _lead_running(record),
        "harness": clean(record.get("harness") or ""),
        "model": clean(record.get("model") or ""),
        "started_at": clean(record.get("started_at") or ""),
        "output": [preview_line(line) for line in lines],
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
    spellings = cli.held_out_redactions(state, events)
    values = (*sensitive_env_values(), *spellings)
    replayed = cli.replayed_claims(events)

    def clean(value: Any) -> str:
        return cli.redact_held_out(redact_output(str(value), values), spellings)

    finish_events = [ev for ev in events if ev.event_type is EventType.MISSION_FINISH]
    finish_ts = finish_events[-1].timestamp if finish_events and state.status == "FINISHED" else None
    abort_events = [
        ev for ev in events
        if ev.event_type is EventType.DECISION and isinstance(ev.payload, dict)
        and ev.payload.get("what") == "mission aborted" and ev.payload.get("result") == "aborted"
    ]
    abort_ts = abort_events[-1].timestamp if abort_events else None
    aborted = abort_ts is not None
    clock_end = finish_ts or abort_ts or now

    view = tui.build_snapshot(
        state, now, replayed, spellings=spellings, events=events,
        result_path=root / requested / "result.json", needs_collect_fn=cli._needs_collect,
        age_seconds_fn=cli._age_seconds,
    )
    result = asdict(view)
    del result["result_path"]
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
    result["aborted"] = aborted
    result["lead"] = lead
    result["decisions"] = [
        {"timestamp": clean(d.timestamp), "role": clean(d.role), "what": clean(d.what),
         "why": clean(d.why), "result": clean(d.result)}
        for d in reversed(state.decisions)
    ][:50]
    result.update(_task_projection(root, requested, state, events, clean, replayed, start, clock_end,
                                    lead_record, lead, aborted, finish_ts, now))

    selected_lead = selected == "lead" and "lead" not in state.workers and lead is not None
    if selected_lead:
        result["selected"] = "lead"
        result["output"] = lead["output"]
    elif view.workers:
        focus = next((w for w in view.workers if w.name == selected), None)
        focus = focus or next((w for w in view.workers if w.animating), view.workers[0])
        lines = worker_tail(root, requested, focus.key, state.workers[focus.key].get("details", {}), spellings)
        result["selected"] = focus.name
        result["output"] = [preview_line(line) for line in lines]
    return result


def _role_end_ts(events: list[Any], role: str, clock_end: str) -> str:
    end = clock_end
    for event in events:
        if event.role != role:
            continue
        if event.event_type is EventType.WORKER_SPAWNING:
            end = clock_end
        elif event.event_type in (EventType.WORKER_COMPLETE, EventType.WORKER_FAIL, EventType.WORKER_REAP):
            end = event.timestamp
    return end


def _task_projection(root: Path, mission: str, state: Any, events: list[Any], clean: Any,
                     replayed: set[str], start: str, clock_end: str, lead_record: dict | None,
                     lead: dict | None, aborted: bool, finish_ts: str | None, now: str) -> dict:
    role_events: dict[str, list[Any]] = {}
    for ev in events:
        if ev.role:
            role_events.setdefault(ev.role, []).append(ev)
    base_sha = state.defaults.get("base_sha") if isinstance(state.defaults.get("base_sha"), str) else None
    project = None
    if any(isinstance((state.workers[r].get("details") or {}).get("branch"), str)
           and (state.workers[r].get("details") or {}).get("branch")
           for r in state.workers):
        project = project_dir(root)

    checklist_rows = []
    for row in state.checklist:
        rid = row.get("id")
        if not isinstance(rid, str) or not rid:
            continue
        checklist_rows.append({
            "id": rid,
            "item": row.get("item") if isinstance(row.get("item"), str) and row.get("item") else rid,
            "claim_id": row.get("claim_id") if isinstance(row.get("claim_id"), str) else None,
            "role": row.get("role") if isinstance(row.get("role"), str) else None,
            "resolved": bool(row.get("resolved")),
            "raw": row,
        })

    worker_claims: dict[str, list[tuple[str, str, Any]]] = {}
    worker_claim_ids: dict[str, set[str]] = {}
    for role in state.workers:
        claims = _claims_for_role(state, role)
        worker_claims[role] = claims
        worker_claim_ids[role] = {cid for _, cid, _ in claims}

    item_ids: dict[str, list[str]] = {role: [] for role in state.workers}
    item_rows: dict[str, list[dict]] = {role: [] for role in state.workers}
    covered: set[str] = set()
    for row in checklist_rows:
        for role in state.workers:
            if row["id"] == role or (row["claim_id"] and row["claim_id"] in worker_claim_ids[role]):
                item_ids[role].append(row["id"])
                item_rows[role].append(row)
                covered.add(row["id"])

    tasks: list[dict] = []
    worker_tasks: list[dict] = []
    for role, worker in sorted(state.workers.items()):
        details = worker.get("details") if isinstance(worker.get("details"), dict) else {}
        rev = role_events.get(role, [])
        spawn_ev = next((ev for ev in reversed(rev) if ev.event_type is EventType.WORKER_SPAWNING), None)
        spawn_seq = spawn_ev.seq if spawn_ev else 0
        spawned_at = worker.get("spawned_at") or (spawn_ev.timestamp if spawn_ev else None)
        last_complete = next((ev for ev in reversed(rev) if ev.event_type is EventType.WORKER_COMPLETE), None)
        complete_ev = last_complete if last_complete and last_complete.seq > spawn_seq else None
        fail_ev = next((ev for ev in reversed(rev) if ev.event_type is EventType.WORKER_FAIL
                        and ev.seq > spawn_seq), None)
        reap_ev = next((ev for ev in reversed(rev) if ev.event_type is EventType.WORKER_REAP
                        and ev.seq > spawn_seq), None)
        raw_state = worker.get("state") or ""
        needs_collect = (raw_state in ("SPAWNING", "RUNNING") and cli._needs_collect(worker, now))
        claims_out = []
        for key, claim_id, claim in worker_claims[role]:
            replay = "verified" if key in replayed else "pending"
            if replay != "verified":
                generation = last_complete.seq if last_complete else 0
                if any(ev.event_type is EventType.CLAIM_VERIFIED and ev.seq > generation
                       and ev.payload.get("claim_id") == claim_id for ev in rev):
                    replay = "failed"
            evidence = claim.evidence
            command = evidence.command if evidence is not None else None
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
        branch_status = _branch_status(project, base_sha, worker, clean) if project is not None else None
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
            work_end_ts = complete_ev.timestamp if complete_ev else spawned_at
            wait_begin_ts = work_end_ts
            settled, settle_ts = False, work_end_ts
            completion_seq = complete_ev.seq if complete_ev else 0
            approvals = [
                ev for ev in rev
                if ev.event_type is EventType.DECISION and ev.seq > completion_seq
                and isinstance(ev.payload, dict) and ev.payload.get("result") == "approved"
            ]
            if approvals:
                settled, approved = True, True
                settle_ts = max(approvals, key=lambda ev: ev.seq).timestamp
            else:
                has_any = bool(worker_claims[role]) or bool(item_rows[role])
                result_payload = (complete_ev.payload.get("result")
                                  if complete_ev is not None and isinstance(complete_ev.payload, dict) else None)
                reported = result_payload.get("claims", []) if isinstance(result_payload, dict) else []
                reported_verified = [
                    claim.get("claim_id") for claim in reported
                    if isinstance(claim, dict) and isinstance(claim.get("claim_id"), str)
                    and claim.get("verdict") == "VERIFIED"
                ]
                verified_ok = all(claim_key(role, cid) in replayed for cid in reported_verified)
                branch_ok = branch_status is None or branch_status["merged"]
                checklist_ok = all(row["resolved"] for row in item_rows[role])
                if has_any and verified_ok and branch_ok and checklist_ok:
                    settled, approved = True, True
                    settle_seq = completion_seq
                    claim_names = {cid for _, cid, _ in worker_claims[role]}
                    item_names = set(item_ids[role])
                    for ev in rev:
                        if ev.seq <= completion_seq:
                            continue
                        if (ev.event_type is EventType.CLAIM_VERIFIED
                                and ev.payload.get("claim_id") in claim_names
                                and ev.payload.get("verdict") == "VERIFIED"
                                and claim_key(role, ev.payload.get("claim_id")) in replayed):
                            if ev.seq > settle_seq:
                                settle_seq, settle_ts = ev.seq, ev.timestamp
                        elif ev.event_type is EventType.CHECKLIST_RESOLVED and (
                            ev.payload.get("item_id", ev.payload.get("id")) in item_names
                        ):
                            if ev.seq > settle_seq:
                                settle_seq, settle_ts = ev.seq, ev.timestamp
            lane = "done" if settled else "review"
            wait_end_ts = settle_ts if settled else clock_end
        elif raw_state == "FAILED":
            lane, state_label = "review", "failed"
            work_end_ts = fail_ev.timestamp if fail_ev else spawned_at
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
        completion_mark = last_complete.seq if last_complete else 0
        launch = hashlib.sha256(f"{mission}:{role}:{spawn_seq}:{completion_mark}".encode()).hexdigest()[:16]
        title = next((row["item"] for row in item_rows[role] if row["id"] == role), None)
        if title is None and item_rows[role]:
            title = item_rows[role][0]["item"]
        summary_raw = (worker.get("blocked_reason") or worker.get("summary")
                       or (worker["fail_reasons"][-1] if raw_state == "FAILED" and worker.get("fail_reasons") else ""))
        task = {
            "id": clean(role),
            "kind": "lead" if role == "lead" else "worker",
            "role": clean(role),
            "title": clean(title or role),
            "lane": lane,
            "state": state_label,
            "provider": clean(details.get("provider_family") or details.get("provider") or ""),
            "harness": clean(details.get("harness") or ""),
            "model": clean(details.get("model") or ""),
            "work_began_s": _sec(start, work_begin_ts),
            "work_ended_s": _sec(start, work_end_ts),
            "wait_began_s": _sec(start, wait_begin_ts),
            "wait_ended_s": _sec(start, wait_end_ts),
            "work_s": _dur(work_begin_ts, work_end_ts) or 0.0,
            "wait_s": _dur(wait_begin_ts, wait_end_ts) or 0.0,
            "summary": clean(summary_raw),
            "verdict": clean(worker.get("result_status", "")),
            "launch": launch,
            "claims": claims_out,
            "artifacts": artifacts,
            "branch_status": branch_status,
            "checklist_item_ids": [clean(rid) for rid in item_ids[role]],
            "approved": approved,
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
        tasks.append({
            "id": "lead",
            "kind": "lead",
            "role": "lead",
            "title": "Lead",
            "lane": "in_progress" if running else "done",
            "state": "running" if running else "stopped",
            "provider": _LEAD_PROVIDERS.get(lead["harness"], ""),
            "harness": lead["harness"],
            "model": lead["model"],
            "work_began_s": _sec(start, started),
            "work_ended_s": _sec(start, work_end),
            "wait_began_s": None,
            "wait_ended_s": None,
            "work_s": _dur(started, work_end) or 0.0,
            "wait_s": 0.0,
            "summary": "",
            "verdict": "",
            "launch": hashlib.sha256(launch_seed.encode()).hexdigest()[:16],
            "claims": [],
            "artifacts": [],
            "branch_status": None,
            "checklist_item_ids": [],
            "approved": False,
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
        })

    review = [task for task in tasks if task["lane"] == "review"]
    work_values = [task["work_s"] for task in tasks
                   if task["kind"] != "checklist" and task["work_s"] is not None]
    wait_values = [task["wait_s"] for task in tasks
                   if task["kind"] != "checklist" and task["wait_began_s"] is not None
                   and task["wait_s"] is not None]
    usd_used = sum(float(worker.get("cost_usd") or 0) for worker in state.workers.values())
    tokens_used = sum(int(worker.get("tokens_used") or 0) for worker in state.workers.values())
    cost_complete = True
    for ev in events:
        if ev.event_type is not EventType.WORKER_COMPLETE:
            continue
        result_payload = ev.payload.get("result") if isinstance(ev.payload, dict) else None
        if not isinstance(result_payload, dict) or "cost_usd" not in result_payload \
                or result_payload.get("cost_usd") is None:
            cost_complete = False
            break
        cost = result_payload.get("cost_usd")
        tokens = result_payload.get("tokens_used", 0)
        if isinstance(cost, bool) or not isinstance(cost, (int, float)) or cost < 0:
            cost_complete = False
            break
        if cost == 0 and (isinstance(tokens, bool) or not isinstance(tokens, int) or tokens == 0):
            cost_complete = False
            break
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
    for line in text.splitlines():
        if line.startswith("diff --git "):
            current = {"path": None, "old_path": None, "status": "modified", "additions": 0,
                       "deletions": 0, "binary": False, "hunks": []}
            files.append(current)
            hunk = None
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
            hunk = None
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
            hunk = {"header": line, "lines": []}
            current["hunks"].append(hunk)
            old_line, new_line = int(match.group(1)), int(match.group(2))
            continue
        if hunk is None:
            continue
        if line.startswith("\\"):
            continue
        if line.startswith("+"):
            hunk["lines"].append({"kind": "add", "old": None, "new": new_line, "text": line[1:]})
            new_line += 1
            current["additions"] += 1
        elif line.startswith("-"):
            hunk["lines"].append({"kind": "del", "old": old_line, "new": None, "text": line[1:]})
            old_line += 1
            current["deletions"] += 1
        elif line.startswith(" ") or line == "":
            hunk["lines"].append({
                "kind": "context", "old": old_line, "new": new_line,
                "text": line[1:] if line.startswith(" ") else "",
            })
            old_line += 1
            new_line += 1
    for item in files:
        if item["path"] is None:
            item["path"] = item.get("_header_b") or item.get("_minus") or ""
        item.pop("_header_b", None)
        item.pop("_minus", None)
    return files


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
    spellings = cli.held_out_redactions(state, events)
    values = (*sensitive_env_values(), *spellings)

    def clean(value: Any) -> str:
        return cli.redact_held_out(redact_output(str(value), values), spellings)

    base_sha = state.defaults.get("base_sha") if isinstance(state.defaults.get("base_sha"), str) else None
    branch = details.get("branch") if isinstance(details.get("branch"), str) else None
    empty = {
        "role": clean(role), "base_sha": clean(base_sha) if base_sha else None,
        "head_sha": None, "stat": "", "truncated": False, "files": [],
    }
    if not branch or not branch.strip() or branch.startswith("-"):
        return empty
    branch = branch.strip()
    project = project_dir(root)
    if cli.git_toplevel(project) is None:
        raise ValueError("This project is not a Git repository.")
    head_sha = _git_text(project, "rev-parse", "--verify", branch)
    if base_sha is None:
        base_sha = _git_text(project, "merge-base", branch, "HEAD")
    if not base_sha or not head_sha:
        raise ValueError("Cannot read this worker branch.")
    patch = _git_bytes(
        project, "-c", "core.quotePath=false", "-c", "color.ui=false", "-c", "diff.external=",
        "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--find-renames", "-U3",
        f"{base_sha}...{branch}",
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
        item["path"] = clean(item["path"])
        item["old_path"] = clean(item["old_path"]) if item["old_path"] else None
        for hunk in item["hunks"]:
            hunk["header"] = clean(hunk["header"])
            for line in hunk["lines"]:
                line["text"] = clean(line["text"])
    stat_proc = _git_proc(
        project, "-c", "core.quotePath=false", "-c", "color.ui=false", "-c", "diff.external=",
        "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--find-renames", "--stat",
        f"{base_sha}...{branch}",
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


def _setup(root: Path, mission: str | None, interval: float) -> dict:
    project = project_dir(root)
    top = cli.git_toplevel(root.parent)
    is_repo = top is not None
    branch = None
    dirty = False
    if is_repo:
        current = _git_text(project, "rev-parse", "--abbrev-ref", "HEAD")
        branch = current if current and current != "HEAD" else None
        status = _git_text(project, "status", "--porcelain")
        dirty = bool(status) if status is not None else False
    return {
        "project": redact_text(project.name),
        "mission": redact_text(mission or ""),
        "interval": interval,
        "is_git_repo": is_repo,
        "branch": redact_text(branch) if branch else None,
        "dirty": dirty,
        "leads": lead_options(root),
    }


class Dashboard(ThreadingHTTPServer):
    def __init__(self, root: Path, mission: str | None, interval: float):
        super().__init__(("127.0.0.1", 0), Handler)
        self.origin = f"http://127.0.0.1:{self.server_port}"
        self.token = secrets.token_urlsafe(32)
        self.root, self.mission, self.interval = root, mission, interval
        self.launch_lock = threading.Lock()
        self._mission_locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    def mission_lock(self, mission: str) -> threading.Lock:
        with self._locks_guard:
            return self._mission_locks.setdefault(mission, threading.Lock())


class Handler(BaseHTTPRequestHandler):
    server: Dashboard
    timeout = 10

    def log_message(self, *args):
        pass  # Never log URLs or request bodies.

    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError):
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
        except (BrokenPipeError, ConnectionResetError):
            return

    def do_GET(self):
        try:
            self.route(post=False)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        try:
            self.route(post=True)
        except (BrokenPipeError, ConnectionResetError):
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
            return self.send_body(200, files("asw").joinpath("data", "web", name).read_bytes(), mime)
        auth = self.headers.get("Authorization", "")
        if not secrets.compare_digest(auth.encode(), f"Bearer {server.token}".encode()) or (
            post and self.headers.get("Origin") != server.origin
        ):
            return self.send_body(403, {"error": "Open the private URL printed by asw watch --web."})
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
            if not post and url.path == "/api/diff":
                params = parse_qs(url.query, keep_blank_values=True)
                mission = params.get("mission", [None])[0]
                role = params.get("role", [None])[0]
                if not mission or not role:
                    raise ValueError("Give a mission and role.")
                return self.send_body(200, diff(server.root, mission, role))
            if post:
                actions = web_actions.ACTIONS if web_actions.ACTIONS is not _INITIAL_ACTIONS else ACTIONS
                action = actions.get(url.path)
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
                else:
                    mission = data.get("mission")
                    lock = server.mission_lock(mission) if isinstance(mission, str) and mission.strip() else None
                    if lock is not None and not lock.acquire(blocking=False):
                        return self.send_body(409, {"error": "Another change is in progress for this mission."})
                    try:
                        code, body = action(server.root, data)
                    finally:
                        if lock is not None:
                            lock.release()
                return self.send_body(code, cli.redact_data(body)[0])
            self.send_body(404, {"error": "Unknown route."})
        except ActionError as exc:
            self.send_body(exc.status, exc.body)
        except (ValueError, OSError, sqlite3.Error, RuntimeError, KeyError, TypeError, AttributeError) as exc:
            message = redact_text(str(exc)) if url.path != "/api/watch" else "Cannot read this mission. Check asw status."
            self.send_body(400, {"error": message})


def serve(root: Path, mission: str | None, interval: float) -> int:
    with Dashboard(root, mission, interval) as server:
        print(f"Open {server.origin}/#{server.token}\nKeep this URL private. Press Ctrl+C to stop serving.", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0
