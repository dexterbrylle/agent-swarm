"""Dashboard mutations, shared projection helpers, and launch-option discovery."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping

from asw import cli, resources, spawn, web_lead
from asw.evidence import claim_key, evaluate_claims, replayed_claims, superseded_claims
from asw.logfilter import start_filtered
from asw.ownership import exclusive
from asw.policy import build_worker_policy, git_helper_env
from asw.redact import (
    REDACTED_SECRET,
    command_has_secret,
    redact_output,
    redact_text,
    refuse_secret,
    sensitive_env_values,
)
from asw.schema import EventType
from asw.store import DB_NAME, LedgerStore, validate_mission_id, validate_role
from asw.web_lead import (
    LEAD_PROVIDERS,
    _PROJECT_CONTEXT,
    _SQUAD_LINK_CONTEXT,
    _lead_identity,
    _lead_running,
    _project_dir,
    _read_lead_json,
    _start_collector,
    ensure_collectors,
    lead_options,
    project_scope,
)

_BUDGET_KEYS = ("max_spawns", "max_usd", "max_tokens", "max_waves", "wall_timeout_s")
_REVISION_RE = re.compile(r"^(.+)-r([2-9]|[1-9]\d+)$")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_START_SPAWN_TIMEOUT = web_lead._START_SPAWN_TIMEOUT
_VERIFY_PARALLELISM = 4  # matches max_workers=min(4, len(tasks)) in cli.cmd_verify
_MERGE_TIMEOUT = 600.0
_IGNORED_CACHE_PARTS = frozenset({
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".tox", ".nox", ".venv", "venv", "node_modules", ".cache", ".next",
})
_IGNORED_CACHE_FILES = frozenset({".DS_Store", ".coverage"})
_IGNORED_CACHE_SUFFIXES = (".pyc", ".pyo", ".pyd")
_IN_PROGRESS_GIT_MARKERS = (
    "MERGE_HEAD",
    "REBASE_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "BISECT_LOG",
    "rebase-merge",
    "rebase-apply",
)


class ActionError(ValueError):
    """An action failure with its HTTP status and JSON body."""

    def __init__(self, message: str, *, status: int = 400, **details: Any) -> None:
        super().__init__(message)
        self.status = status
        self.body = {"error": redact_text(str(message)), **details}


def project_dir(root: Path, project: Path | None = None) -> Path:
    """The repository the dashboard is anchored to, never the server's working directory."""
    return _project_dir(root, project)


def _config_for(root: Path) -> dict[str, Any]:
    base = project_dir(root)
    local = base / "agentswarm.toml"
    return cli.load_config(local if local.is_file() else resources.default_config_path())


# --- shared git, ledger, and lead helpers -----------------------------------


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


def _branch_ref(branch: Any) -> str | None:
    if not isinstance(branch, str):
        return None
    name = branch.strip()
    if not name or name.startswith("-") or "\0" in name:
        return None
    return f"refs/heads/{name}"


def _git_path_exists(cwd: Path, name: str) -> bool:
    rel = _git_text(cwd, "rev-parse", "--git-path", name)
    if not rel:
        return False
    path = Path(rel)
    if not path.is_absolute():
        path = cwd / path
    return path.exists()


def _git_in_progress(cwd: Path) -> bool:
    return any(_git_path_exists(cwd, marker) for marker in _IN_PROGRESS_GIT_MARKERS)


def _target_branch(project: Path) -> str | None:
    current = _git_text(project, "symbolic-ref", "--quiet", "--short", "HEAD")
    return current if current else None


def _branch_status(
    project: Path,
    base_sha: str | None,
    worker: dict[str, Any],
    clean: Any,
    *,
    toplevel: Path | None = None,
    target_branch: str | None = None,
    target_sha: str | None = None,
    branch_tips: dict[str, str] | None = None,
    skip_status: bool = False,
    stats_cache: dict[tuple[str, str, str, str], tuple[int, bool, int]] | None = None,
) -> dict | None:
    details = worker.get("details") if isinstance(worker.get("details"), dict) else {}
    raw_branch = details.get("branch")
    branch_ref = _branch_ref(raw_branch)
    if branch_ref is None:
        return None
    branch = raw_branch.strip()
    if toplevel is None:
        if cli.git_toplevel(project) is None:
            return None
    if target_branch is None and target_sha is None:
        target_branch = _target_branch(project)
    target_ref = f"refs/heads/{target_branch}" if target_branch else "HEAD"
    if branch_tips is not None:
        head_sha = branch_tips.get(branch_ref)
        if target_sha is None:
            target_sha = branch_tips.get(target_ref) if target_branch else _git_text(project, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    else:
        head_sha = _git_text(project, "rev-parse", "--verify", "--quiet", f"{branch_ref}^{{commit}}")
    ahead, merged, changed = 0, False, 0
    if head_sha:
        base_ref = base_sha or target_sha or target_ref
        cache_key = None
        if (stats_cache is not None and target_sha and len(target_sha) == 40
                and len(head_sha) == 40 and len(base_ref) == 40):
            cache_key = (str(project), base_ref, target_sha, head_sha)
        cached = stats_cache.get(cache_key) if cache_key is not None and stats_cache is not None else None
        if cached is not None:
            ahead, merged, changed = cached
        else:
            count = _git_text(project, "rev-list", "--count", f"{target_sha or target_ref}..{head_sha}")
            if count and count.isdigit():
                ahead = int(count)
            ancestry = _git_proc(project, "merge-base", "--is-ancestor", head_sha, target_sha or target_ref)
            merged = ancestry is not None and ancestry.returncode == 0
            names = _git_text(project, "diff", "--name-only", f"{base_ref}...{head_sha}", "--")
            if names is not None:
                changed = len([line for line in names.splitlines() if line.strip()])
            if cache_key is not None and stats_cache is not None:
                if len(stats_cache) > 512:
                    stats_cache.clear()
                stats_cache[cache_key] = (ahead, merged, changed)
    dirty = False
    if not skip_status:
        work_dir = details.get("work_dir")
        cwd = Path(work_dir) if isinstance(work_dir, str) and work_dir else project
        if cwd.is_dir():
            status = _git_text(cwd, "--no-optional-locks", "status", "--porcelain")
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


def _clean_for(state: Any, events: list[Any]) -> tuple[Callable[[Any], str], list[str], tuple[str, ...]]:
    spellings = cli.held_out_redactions(state, events)
    values = (*sensitive_env_values(), *spellings)

    def clean(value: Any) -> str:
        return cli.redact_held_out(redact_output(str(value), values), spellings)

    return clean, spellings, values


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


def _checklist_rows(state: Any) -> list[dict[str, Any]]:
    rows = []
    for row in state.checklist:
        rid = row.get("id")
        if not isinstance(rid, str) or not rid:
            continue
        rows.append({
            "id": rid,
            "item": row.get("item") if isinstance(row.get("item"), str) and row.get("item") else rid,
            "claim_id": row.get("claim_id") if isinstance(row.get("claim_id"), str) else None,
            "role": row.get("role") if isinstance(row.get("role"), str) else None,
            "resolved": bool(row.get("resolved")),
            "raw": row,
        })
    return rows


def _role_item_rows(
    checklist_rows: list[dict[str, Any]],
    role: str,
    claim_ids: set[str],
    *,
    allowed_roles: set[str] | None = None,
) -> list[dict[str, Any]]:
    permitted = {role} if allowed_roles is None else ({role} | allowed_roles)
    return [
        row for row in checklist_rows
        if (row["role"] is None or row["role"] in permitted)
        and (row["id"] == role or (row["claim_id"] and row["claim_id"] in claim_ids))
    ]


def _is_aborted(events: list[Any]) -> tuple[bool, str | None]:
    abort_events = [
        ev for ev in events
        if ev.event_type is EventType.DECISION and isinstance(ev.payload, dict)
        and ev.payload.get("what") == "mission aborted" and ev.payload.get("result") == "aborted"
    ]
    return (True, abort_events[-1].timestamp) if abort_events else (False, None)


def _launch_id(mission: str, role: str, spawn_seq: int, completion_mark: int) -> str:
    return hashlib.sha256(f"{mission}:{role}:{spawn_seq}:{completion_mark}".encode()).hexdigest()[:16]


def _worker_context(mission: str, state: Any, events: list[Any], role: str) -> dict[str, Any]:
    rev = [ev for ev in events if ev.role == role]
    spawn_ev = next((ev for ev in reversed(rev) if ev.event_type is EventType.WORKER_SPAWNING), None)
    spawn_seq = spawn_ev.seq if spawn_ev else 0
    spawned_at = state.workers[role].get("spawned_at") or (spawn_ev.timestamp if spawn_ev else None)
    last_complete = next((ev for ev in reversed(rev) if ev.event_type is EventType.WORKER_COMPLETE), None)
    complete_ev = last_complete if last_complete and last_complete.seq > spawn_seq else None
    fail_ev = next((ev for ev in reversed(rev) if ev.event_type is EventType.WORKER_FAIL
                    and ev.seq > spawn_seq), None)
    reap_ev = next((ev for ev in reversed(rev) if ev.event_type is EventType.WORKER_REAP
                    and ev.seq > spawn_seq), None)
    completion_mark = last_complete.seq if last_complete else 0
    claims = _claims_for_role(state, role)
    return {
        "rev": rev,
        "spawn_ev": spawn_ev,
        "spawn_seq": spawn_seq,
        "spawned_at": spawned_at,
        "last_complete": last_complete,
        "complete_ev": complete_ev,
        "fail_ev": fail_ev,
        "reap_ev": reap_ev,
        "launch": _launch_id(mission, role, spawn_seq, completion_mark),
        "claims": claims,
        "claim_ids": {cid for _, cid, _ in claims},
        "raw_state": state.workers[role].get("state") or "",
        "details": state.workers[role].get("details") if isinstance(state.workers[role].get("details"), dict) else {},
    }


def _effective_decisions_after(ctx: dict[str, Any], state: Any | None = None) -> list[Any]:
    """Return approved/changes_requested decisions after latest completion, ignoring failed/reaped revisions."""
    complete_ev = ctx["complete_ev"]
    completion_seq = complete_ev.seq if complete_ev else 0
    decisions: list[Any] = []
    for ev in ctx["rev"]:
        if ev.event_type is not EventType.DECISION or ev.seq <= completion_seq:
            continue
        if not isinstance(ev.payload, dict):
            continue
        result = ev.payload.get("result")
        if result not in ("approved", "changes_requested"):
            continue
        if result == "changes_requested" and state is not None:
            ev_role = ev.payload.get("evidence")
            if (isinstance(ev_role, str) and ev_role in state.workers
                    and state.workers[ev_role].get("state") in ("FAILED", "REAPED")):
                continue
        decisions.append(ev)
    return decisions


def _completed_settlement(
    role: str,
    ctx: dict[str, Any],
    item_rows: list[dict[str, Any]],
    replayed: set[str],
    branch_status: dict | None,
    *,
    state: Any | None = None,
) -> tuple[bool, bool, str | None]:
    """Return ``(settled, approved, settle_ts)`` for a completed worker."""
    complete_ev = ctx["complete_ev"]
    completion_seq = complete_ev.seq if complete_ev else 0
    settle_ts = complete_ev.timestamp if complete_ev else ctx["spawned_at"]
    decisions_after = _effective_decisions_after(ctx, state)
    if decisions_after:
        latest = max(decisions_after, key=lambda ev: ev.seq)
        return True, latest.payload.get("result") == "approved", latest.timestamp
    has_any = bool(ctx["claims"]) or bool(item_rows)
    result_payload = (complete_ev.payload.get("result")
                      if complete_ev is not None and isinstance(complete_ev.payload, dict) else None)
    reported = result_payload.get("claims", []) if isinstance(result_payload, dict) else []
    reported_verified = [
        claim.get("claim_id") for claim in reported
        if isinstance(claim, dict) and isinstance(claim.get("claim_id"), str)
        and claim.get("verdict") == "VERIFIED"
    ]
    verified_ok = all(claim_key(role, cid) in replayed for cid in reported_verified)
    branch_ok = branch_status is None or (branch_status["merged"] and not branch_status["dirty"])
    checklist_ok = all(row["resolved"] for row in item_rows)
    if has_any and verified_ok and branch_ok and checklist_ok:
        settle_seq = completion_seq
        claim_names = ctx["claim_ids"]
        item_names = {row["id"] for row in item_rows}
        for ev in ctx["rev"]:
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
        return True, True, settle_ts
    return False, False, settle_ts


def _stop_lead(root: Path, mission: str) -> None:
    try:
        web_lead._stop_lead(root, mission)
    except (spawn._UnknownOwner, RuntimeError) as exc:
        raise ActionError(str(exc), status=409) from exc


def _command_redacted(cmd: str, raw_cmd: str | None, clean: Callable[[Any], str]) -> bool:
    if REDACTED_SECRET in cmd or cli.HELD_OUT_PLACEHOLDER in cmd:
        return True
    if raw_cmd is not None:
        displayed = clean(raw_cmd)
        if displayed != raw_cmd and cmd == displayed:
            return True
    return False


def _claim_timeout(state: Any) -> float:
    """Per-run timeout for claim replay: at least 120s, or recorded g3_timeout."""
    raw = state.defaults.get("g3_timeout")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw) and raw > 0:
        return max(120.0, float(raw))
    return 120.0


def _verify_timeout(state: Any, claim_count: int = 1) -> float:
    """Outer timeout sized from claim count and ``asw verify`` parallelism so it never fires first.

    A claim takes up to four runs: base, head, head's tests on base, and the control on a copy of head.
    """
    per_run = _claim_timeout(state)
    batches = max(1, (max(1, claim_count) + _VERIFY_PARALLELISM - 1) // _VERIFY_PARALLELISM)
    return batches * 4.0 * per_run + 60.0


def _revision_ancestors(events: list[Any], role: str) -> list[str]:
    ancestors: list[str] = []
    seen = {role}
    queue = [role]
    while queue:
        current = queue.pop(0)
        for ev in events:
            if (ev.event_type is EventType.DECISION and ev.role and ev.role not in seen
                    and isinstance(ev.payload, dict)
                    and ev.payload.get("result") == "changes_requested"
                    and ev.payload.get("evidence") == current):
                seen.add(ev.role)
                ancestors.append(ev.role)
                queue.append(ev.role)
    return ancestors


def _load_mission(root: Path, mission: str) -> tuple[LedgerStore, list[Any], Any]:
    if not (root / DB_NAME).is_file():
        raise ValueError(f"Unknown mission: {mission}")
    store = LedgerStore(root)
    events = store.events(mission)
    state = cli._known_state(mission, events)
    return store, events, state


def _require_active(events: list[Any], state: Any, mission: str) -> None:
    if _is_aborted(events)[0]:
        raise ActionError(f"Mission was aborted: {mission}", status=409)
    if state.status != "ACTIVE":
        raise ActionError(f"Mission already finished: {mission}", status=409)


# --- launch options and subprocess runner -----------------------------------


def launch_options(root: Path | str) -> list[dict]:
    """Every configured read/write worker option, with the write policy built per option."""
    config = _config_for(Path(root))
    options = []
    for profile, settings in config.get("roles", {}).items():
        if profile == "lead" or not isinstance(settings, dict):
            continue
        providers = [settings.get("provider_family"), *settings.get("models", {})]
        for family in dict.fromkeys(filter(None, providers)):
            policy = build_worker_policy(profile, "codebase_readonly", family, config=config)
            if not policy.read_only:
                raise ValueError("codebase_readonly must be read-only")
            can_write, write_error = True, ""
            try:
                write_policy = build_worker_policy(profile, "codebase_write", family, config=config)
                if write_policy.read_only:
                    raise ValueError("codebase_write must allow writes")
            except Exception as exc:
                can_write, write_error = False, redact_text(str(exc)) or "Write policy is unavailable."
            options.append({
                "profile": profile,
                "provider": policy.provider_family,
                "harness": policy.harness,
                "model": policy.model,
                "effort": policy.effort,
                "installed": bool(shutil.which(policy.harness)),
                "can_write": can_write,
                "write_error": write_error,
            })
    return options


def _command(root: Path, mission: str, command: str, *args: str) -> list[str]:
    return [sys.executable, "-P", "-m", "asw.cli", command, "--squad-dir", str(root), "--mission-id", mission, *args]


def _cmd_label(argv: list[str]) -> str:
    if len(argv) > 4 and argv[1] == "-P" and argv[2] == "-m":
        return argv[4]
    return argv[3] if len(argv) > 3 else (argv[0] if argv else "command")


def _run_process(argv: list[str], timeout: float = 60) -> tuple[int, str, str]:
    label = _cmd_label(argv)
    cwd = _PROJECT_CONTEXT.get()
    if cwd is not None:
        cwd = cli.git_toplevel(cwd) or cwd.resolve()
    elif "--squad-dir" in argv:
        try:
            cwd = project_dir(Path(argv[argv.index("--squad-dir") + 1]))
        except (IndexError, OSError, ValueError):
            cwd = None
    proc = subprocess.Popen(
        argv, cwd=cwd, env={**resources.safe_python_env(), "ASW_NO_DASHBOARD": "1"},
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            if proc.pid > 1 and proc.pid != os.getpgrp():
                spawn.kill_process_group(proc.pid)
            else:
                proc.kill()
        except (OSError, ValueError, RuntimeError):
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        raise ValueError(f"asw {label} timed out after {timeout:g}s; the process group was stopped.")
    return proc.returncode, out, err


def _run(argv: list[str], timeout: float = 60) -> None:
    label = _cmd_label(argv)
    code, out, _err = _run_process(argv, timeout=timeout)
    if code:
        try:
            reason = json.loads(out)["message"]
        except (KeyError, ValueError, TypeError):
            reason = f"asw {label} failed. Check asw status and asw doctor."
        raise ValueError(redact_text(str(reason)))


def _run_json(argv: list[str], timeout: float = 60) -> tuple[int, dict[str, Any]]:
    label = _cmd_label(argv)
    code, out, _err = _run_process(argv, timeout=timeout)
    try:
        payload = json.loads(out) if out.strip() else {}
    except (ValueError, TypeError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    if code == 2:
        reason = payload.get("message") or f"asw {label} failed. Check asw status and asw doctor."
        raise ValueError(redact_text(str(reason)))
    if code not in (0, 1):
        reason = payload.get("message") or f"asw {label} failed. Check asw status and asw doctor."
        raise ValueError(redact_text(str(reason)))
    return code, payload


def _field(data: Mapping[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError(f"Enter a valid {key}.")
    refuse_secret(key, value)
    return value.strip()


def _budget_flags(data: Mapping[str, Any]) -> list[str]:
    budget = data.get("budget")
    if budget is None:
        return []
    if not isinstance(budget, dict):
        raise ValueError("Budget must be an object.")
    unknown = sorted(set(budget) - set(_BUDGET_KEYS))
    if unknown:
        raise ValueError(f"Unknown budget field: {unknown[0]}")
    checked = cli.validate_budget(dict(budget))
    flags: list[str] = []
    for key in _BUDGET_KEYS:
        if key in checked:
            flags += [f"--{key.replace('_', '-')}", str(checked[key])]
    return flags


def _allowed_prefix_list(data: Mapping[str, Any]) -> list[str]:
    raw = data.get("allowed_prefixes")
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(
        isinstance(p, str) and p.strip() and "\0" not in p for p in raw
    ):
        raise ValueError("allowed_prefixes must be a list of paths.")
    prefixes = [p.strip() for p in raw]
    for p in prefixes:
        refuse_secret("An allowed prefix", p)
    if prefixes:
        cli._allowed_prefixes(prefixes, None)
    return prefixes


def _common_start_inputs(data: Mapping[str, Any]) -> tuple[str, str, str | None, list[str], list[str]]:
    objective, done = _field(data, "objective"), _field(data, "done")
    test = _field(data, "test") if data.get("test") is not None else None
    held_out = data.get("held_out", [])
    if not isinstance(held_out, list) or not all(
        isinstance(path, str) and path.strip() and "\0" not in path for path in held_out
    ):
        raise ValueError("held_out must be a list of paths.")
    for path in held_out:
        refuse_secret("A held-out path", path)
    budget_flags = _budget_flags(data)
    return objective, done, test, held_out, budget_flags


# --- /api/start -------------------------------------------------------------


def abort_launch(root: Path, mission: str, reason: str) -> None:
    """Abort a failed launch: reap & record aborted if in the ledger, else clean up its base worktree."""
    root = Path(root)
    safe_reason = redact_text(str(reason)) or "Launch failed."
    has_mission = False
    if (root / DB_NAME).is_file():
        try:
            has_mission = bool(LedgerStore(root).events(mission))
        except (OSError, ValueError):
            has_mission = False
    if has_mission:
        _run(_command(root, mission, "reap", "--abort", f"--reason={safe_reason}"), timeout=_START_SPAWN_TIMEOUT)
        _run(_command(
            root, mission, "decide",
            "--role=lead", "--what=mission aborted", f"--why={safe_reason}",
            "--evidence=", "--result=aborted",
        ))
        return
    # Mission was never committed (e.g. `asw start` timed out while creating the base worktree).
    try:
        wt_root = cli._worktree_root(_config_for(root))
    except (OSError, ValueError):
        wt_root = None
    if wt_root is None:
        return
    project = project_dir(root)
    mission_root = wt_root / mission
    base_dir = mission_root / "base"
    if mission_root.is_symlink() or base_dir.is_symlink():
        return
    try:
        if not base_dir.resolve().is_relative_to(wt_root.resolve()):
            return
    except OSError:
        return
    if base_dir.exists() and cli.git_toplevel(project) is not None:
        _git_proc(project, "worktree", "remove", "--force", str(base_dir))
        _git_proc(project, "worktree", "prune")
    if base_dir.is_dir():
        shutil.rmtree(base_dir, ignore_errors=True)
    try:
        mission_root.rmdir()
    except OSError:
        pass


def _worker_is_active(root: Path, mission: str, role: str) -> bool:
    if not (root / DB_NAME).is_file():
        return False
    try:
        events = LedgerStore(root).events(mission)
        state = cli._known_state(mission, events)
    except (OSError, ValueError):
        return False
    return state.workers.get(role, {}).get("state") in ("SPAWNING", "RUNNING")


def _start_command(root: Path, mission: str, start_args: list[str], squad_link: Path | None) -> list[str]:
    link = squad_link if squad_link is not None else _SQUAD_LINK_CONTEXT.get()
    if link is not None and not (root / DB_NAME).is_file():
        return [sys.executable, "-P", "-m", "asw.cli", "start", "--mission-id", mission, *start_args]
    return _command(root, mission, "start", *start_args)


def _launch_wave(
    root: Path, data: Mapping[str, Any], *, project: Path | None = None, squad_link: Path | None = None,
) -> dict:
    with project_scope(project):
        base = project_dir(root)
        objective, done, test, held_out, budget_flags = _common_start_inputs(data)
        allowed_prefixes = _allowed_prefix_list(data)
        workers = data.get("workers")
        if not isinstance(workers, list) or not 1 <= len(workers) <= 20:
            raise ValueError("Choose 1 to 20 workers.")
        options = launch_options(root)
        by_key = {(o["profile"], o["provider"]): o for o in options}
        roles, authors, reviewers = set(), set(), set()
        commands = []
        checks = []
        for worker in workers:
            if not isinstance(worker, dict) or type(worker.get("write")) is not bool:
                raise ValueError("Invalid worker settings.")
            role = validate_role(_field(worker, "role"))
            task, profile = _field(worker, "task"), _field(worker, "profile")
            if role.casefold() in roles or role.casefold() in cli.RESERVED_WORKTREE_ROLES:
                raise ValueError(f"Choose a unique, non-reserved role for {role}.")
            roles.add(role.casefold())
            provider = _field(worker, "provider")
            option = by_key.get((profile, provider))
            if option is None or not option["installed"]:
                raise ValueError(f"Check the configuration and installed CLI for {profile}.")
            if worker["write"] and not option["can_write"]:
                raise ValueError(option["write_error"] or f"Write access is unavailable for {profile}.")
            review = cli._reviewer_like(role) or cli._reviewer_like(profile)
            (reviewers if review else authors).add(provider)
            if authors & reviewers:
                raise ValueError("Reviewers and authors must use different providers.")
            flags = ["--role-profile", profile, "--provider", provider, "--dispatch", "headless"]
            if worker["write"]:
                flags.append("--write")
            commands.append((role, [*flags, "--", role, task]))
            checks.extend([f"--check={json.dumps({'id': role, 'item': task})}"])
        writing = any(w["write"] for w in workers)
        if writing and cli.git_toplevel(base) is None:
            raise ValueError("Run the dashboard in a Git repository to use write access.")
        mission = f"web-{cli.mission_slug(objective) or 'mission'}-{secrets.token_hex(4)}"
        validate_mission_id(mission)
        start_args = web_lead.start_args(
            done, "implement" if writing else "investigate", checks, test, held_out, budget_flags, objective,
            allowed_prefixes=allowed_prefixes,
        )
        try:
            _run(_start_command(root, mission, start_args, squad_link), timeout=web_lead._start_timeout(test, held_out))
        except (ValueError, OSError) as exc:
            detail = redact_text(str(exc))
            try:
                abort_launch(root, mission, f"Start failed: {detail}")
            except (ValueError, OSError) as abort_exc:
                raise ActionError(
                    f"Mission start failed, and rollback failed: {redact_text(str(abort_exc))}",
                    status=400, errors=[detail],
                ) from abort_exc
            raise ActionError(f"Mission start failed: {detail}", status=400, errors=[detail]) from exc
        errors, launched = [], 0
        for role, args in commands:
            try:
                _run(_command(root, mission, "spawn", *args), timeout=_START_SPAWN_TIMEOUT)
                launched += 1
                # Collectors survive closing the page or stopping the dashboard.
                _start_collector(root, mission, role)
            except (ValueError, OSError) as exc:
                errors.append(f"{role}: {redact_text(str(exc))}")
                # If spawn committed the worker as active before failing/timing out, collect it.
                if _worker_is_active(root, mission, role):
                    launched += 1
                    _start_collector(root, mission, role)
        if not launched:
            try:
                abort_launch(root, mission, "Every worker failed to start.")
            except (ValueError, OSError) as exc:
                raise ActionError(
                    f"Every worker failed to start, and rollback failed: {redact_text(str(exc))}",
                    status=400, errors=errors,
                ) from exc
            raise ActionError("Every worker failed to start.", status=400, errors=errors)
        return {"mission": mission, "errors": errors}


def _launch_lead(
    root: Path, data: Mapping[str, Any], *, project: Path | None = None, squad_link: Path | None = None,
) -> dict:
    def command_fn(r: Path, m: str, cmd: str, *args: str) -> list[str]:
        if cmd == "start":
            return _start_command(r, m, list(args), squad_link)
        return _command(r, m, cmd, *args)

    with project_scope(project):
        try:
            return web_lead._launch_lead(
                root,
                data,
                common=_common_start_inputs(data),
                field_fn=_field,
                refuse_secret_fn=refuse_secret,
                command_fn=command_fn,
                run_fn=_run,
                abort_fn=abort_launch,
                start_filtered_fn=start_filtered,
                allowed_prefixes=_allowed_prefix_list(data),
            )
        except RuntimeError as exc:
            raise ActionError(str(exc), status=400, errors=[redact_text(str(exc))]) from exc


def launch(
    root: Path | str, data: dict, *, project: Path | None = None, squad_link: Path | None = None,
) -> dict:
    """Validate the entire team before start. Pass only explicit native CLI options."""
    if not isinstance(data, Mapping):
        raise ValueError("Invalid launch plan.")
    mode = data.get("mode", "wave")
    if mode == "wave":
        return _launch_wave(Path(root), data, project=project, squad_link=squad_link)
    if mode == "lead":
        return _launch_lead(Path(root), data, project=project, squad_link=squad_link)
    raise ValueError("Unknown launch mode.")


# --- POST action handlers ---------------------------------------------------


def _start_action(
    root: Path, data: dict, *, project: Path | None = None, squad_link: Path | None = None,
) -> tuple[int, dict]:
    try:
        return 201, launch(root, data, project=project, squad_link=squad_link)
    except ActionError as exc:
        return exc.status, exc.body
    except (ValueError, OSError, RuntimeError, KeyError, TypeError, AttributeError) as exc:
        return 400, {"error": redact_text(str(exc))}


def _is_ignored_cache(path: str) -> bool:
    posix = PurePosixPath(path)
    if _IGNORED_CACHE_PARTS.intersection(posix.parts):
        return True
    name = posix.name
    return name in _IGNORED_CACHE_FILES or name.endswith(_IGNORED_CACHE_SUFFIXES)


def _worktree_dirty_status(cwd: Path, role: str, *, include_untracked: bool = True) -> bool:
    """Fail closed: missing directory or failed git status raises 409."""
    if not cwd.is_dir():
        raise ActionError(f"Worker worktree for {role} is missing.", status=409)
    untracked = "--untracked-files=all" if include_untracked else "--untracked-files=no"
    proc = _git_proc(cwd, "status", "--porcelain=v1", "-z", untracked)
    if proc is None or proc.returncode != 0:
        raise ActionError(f"Could not read git status for worker worktree {role}.", status=409)
    return bool(proc.stdout)


def _is_managed_worktree(
    defaults: Mapping[str, Any], mission_id: str, details: Mapping[str, Any], path: Path,
) -> bool:
    """True only for non-symlink worker worktrees created by asw under ``<worktree_root>/<mission>``."""
    if details.get("managed_worktree") is not True:
        return False
    worktree_root = defaults.get("worktree_root")
    if not isinstance(worktree_root, str) or not worktree_root:
        return False
    wt_root = Path(worktree_root)
    mission_root = wt_root / mission_id
    if mission_root.is_symlink() or path.is_symlink():
        return False
    try:
        resolved = path.resolve()
        m_resolved = mission_root.resolve()
        base_dir = defaults.get("base_dir")
        if isinstance(base_dir, str) and base_dir and resolved == Path(base_dir).resolve():
            return False
        return (
            resolved.is_relative_to(m_resolved)
            and resolved != m_resolved
            and resolved.is_relative_to(wt_root.resolve())
        )
    except OSError:
        return False


def _check_worktree_for_replay(
    cwd: Path,
    branch_ref: str,
    head_sha: str,
    role: str,
    *,
    check_ignored: bool = True,
    check_untracked: bool = True,
    accept_ignored: frozenset[str] = frozenset(),
) -> None:
    """Require worktree HEAD to match the recorded branch tip, clean, and (if requested) no unaccepted ignored files."""
    if not cwd.is_dir():
        raise ActionError(f"Worker worktree for {role} is missing.", status=409)
    wt_head = _git_text(cwd, "rev-parse", "--verify", "--quiet", "HEAD")
    if wt_head != head_sha:
        raise ActionError(
            f"Worker worktree HEAD for {role} does not match recorded branch commit {head_sha[:12]}.",
            status=409,
        )
    wt_branch = _git_text(cwd, "symbolic-ref", "--quiet", "HEAD")
    if wt_branch != branch_ref:
        raise ActionError(
            f"Worker worktree for {role} is not on recorded branch {branch_ref}.",
            status=409,
        )
    if _worktree_dirty_status(cwd, role, include_untracked=check_untracked):
        raise ActionError(f"Worker worktree for {role} has uncommitted changes.", status=409)
    if not check_ignored:
        return
    ignored_proc = _git_proc(
        cwd, "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z",
    )
    if ignored_proc is None or ignored_proc.returncode != 0:
        raise ActionError(f"Could not check ignored files in worker worktree {role}.", status=409)
    ignored = sorted(
        path for path in ignored_proc.stdout.split("\0")
        if path and not _is_ignored_cache(path)
    )
    unaccepted = [path for path in ignored if path not in accept_ignored]
    if unaccepted:
        ordered = list(dict.fromkeys([*unaccepted, *ignored]))
        raise ActionError(
            f"Worker worktree for {role} has ignored files that may affect replay: "
            + ", ".join(redact_text(p) for p in unaccepted[:10]),
            status=409,
            ignored_files=[redact_text(p) for p in ordered[:50]],
        )


def _repo_merge_lock(project: Path) -> Path:
    common = _git_text(project, "rev-parse", "--git-common-dir")
    if common:
        common_path = Path(common)
        if not common_path.is_absolute():
            common_path = project / common_path
        return common_path.resolve() / "asw" / "merge.lock"
    return project.resolve() / ".git" / "asw" / "merge.lock"


def _last_recorded_head_sha(ctx: dict[str, Any], events: list[Any], role: str) -> str | None:
    candidates: list[str] = []
    for ev in reversed(events):
        if ev.role != role or not isinstance(ev.payload, dict):
            continue
        if ev.event_type is EventType.CLAIM_VERIFIED:
            evidence = ev.payload.get("evidence")
            sha = evidence.get("head_sha") if isinstance(evidence, dict) else None
            if isinstance(sha, str) and _COMMIT_SHA_RE.fullmatch(sha.strip()):
                candidates.append(sha.strip())
        elif ev.event_type is EventType.WORKER_COMPLETE:
            result = ev.payload.get("result")
            claims = result.get("claims", []) if isinstance(result, dict) else []
            if isinstance(claims, list):
                for claim in reversed(claims):
                    if not isinstance(claim, dict):
                        continue
                    evidence = claim.get("evidence")
                    sha = evidence.get("head_sha") if isinstance(evidence, dict) else None
                    if isinstance(sha, str) and _COMMIT_SHA_RE.fullmatch(sha.strip()):
                        candidates.append(sha.strip())
    det_sha = ctx["details"].get("head_sha")
    if isinstance(det_sha, str) and _COMMIT_SHA_RE.fullmatch(det_sha.strip()):
        candidates.append(det_sha.strip())
    return candidates[0] if candidates else None


def _is_ancestor_of(project: Path, commit_sha: str, target_ref: str) -> str | None:
    resolved = _git_text(project, "rev-parse", "--verify", "--quiet", f"{commit_sha}^{{commit}}")
    if not resolved:
        return None
    anc = _git_proc(project, "merge-base", "--is-ancestor", resolved, target_ref)
    return resolved if anc is not None and anc.returncode == 0 else None


def _find_merge_commit(project: Path, head_sha: str) -> str | None:
    current = _git_text(project, "rev-parse", "--verify", "--quiet", "HEAD")
    if current == head_sha:
        return head_sha
    merges = _git_text(project, "rev-list", "--merges", "--ancestry-path", "--first-parent", f"{head_sha}..HEAD")
    if merges:
        lines = [line.strip() for line in merges.splitlines() if line.strip()]
        if lines:
            return lines[-1]
    return head_sha


def _run_merge_git(
    project: Path, *args: str, timeout: float = _MERGE_TIMEOUT,
) -> tuple[subprocess.CompletedProcess[str] | None, bool]:
    """Run git merge with a generous timeout and graceful SIGTERM before SIGKILL."""
    try:
        proc = subprocess.Popen(
            ["git", "-C", str(project), *args],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, start_new_session=True, env=cli.git_helper_env(),
        )
    except OSError:
        return None, False
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            if proc.pid > 1 and proc.pid != os.getpgrp():
                os.killpg(proc.pid, signal.SIGTERM)
            else:
                proc.terminate()
        except OSError:
            pass
        try:
            proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                if proc.pid > 1 and proc.pid != os.getpgrp():
                    spawn.kill_process_group(proc.pid)
                else:
                    proc.kill()
            except (OSError, ValueError, RuntimeError):
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        return None, True
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err), False


def _porcelain_paths(output: str) -> list[str]:
    paths: list[str] = []
    parts = output.split("\0")
    i = 0
    while i < len(parts):
        entry = parts[i]
        i += 1
        if len(entry) < 4:
            continue
        code, path = entry[:2], entry[3:]
        paths.append(path)
        if ("R" in code or "C" in code) and i < len(parts):
            if parts[i]:
                paths.append(parts[i])
            i += 1
    return paths


def _restore_merge_files(project: Path, merge_files: set[str] = frozenset()) -> tuple[bool, list[str]]:
    """Use ``git reset --merge`` to roll back an interrupted merge without overwriting user edits."""
    staged_proc = _git_proc(project, "diff", "--name-only", "-z", "--cached")
    if staged_proc is None or staged_proc.returncode != 0:
        return False, []
    if merge_files:
        staged_outside = sorted({p for p in staged_proc.stdout.split("\0") if p} - merge_files)
        if staged_outside:
            return False, [redact_text(p) for p in staged_outside]
    proc = _git_proc(project, "reset", "--merge")
    if proc is not None and proc.returncode == 0:
        if merge_files:
            status_proc = _git_proc(project, "status", "--porcelain=v1", "-z", "--untracked-files=all")
            if status_proc is None or status_proc.returncode != 0:
                return False, []
            dirty_merge = sorted(set(_porcelain_paths(status_proc.stdout)) & merge_files)
            if dirty_merge:
                return False, [redact_text(p) for p in dirty_merge]
        return True, []
    detail = (proc.stderr or proc.stdout or "") if proc is not None else ""
    refused = re.findall(r"Entry '([^']+)' not uptodate", detail)
    if not refused:
        staged = [p for p in staged_proc.stdout.split("\0") if p]
        unstaged = (_git_text(project, "diff", "--name-only", "-z") or "").split("\0")
        refused = sorted({path for path in (*staged, *unstaged) if path})
    return False, [redact_text(p) for p in dict.fromkeys(refused)]


def _abort_our_merge(
    project: Path,
    head_sha: str,
    pre_merge_head: str,
    *,
    timed_out: bool = False,
    merge_files: set[str] = frozenset(),
) -> tuple[bool, bool, list[str], list[str]]:
    """Abort only when MERGE_HEAD equals head_sha and HEAD equals pre_merge_head.

    Returns ``(aborted_ours, foreign_merge_present, conflicts, refused_files)``.
    """
    merge_head = _git_text(project, "rev-parse", "--verify", "--quiet", "MERGE_HEAD")
    current_head = _git_text(project, "rev-parse", "--verify", "--quiet", "HEAD")
    if merge_head is not None:
        if merge_head == head_sha and current_head == pre_merge_head:
            conflicts = [
                path for path in (_git_text(project, "diff", "--name-only", "--diff-filter=U", "-z") or "").split("\0")
                if path
            ]
            abort_proc = _git_proc(project, "merge", "--abort")
            aborted = abort_proc is not None and abort_proc.returncode == 0
            return aborted, False, conflicts, []
        return False, True, [], []
    if timed_out and current_head == pre_merge_head and merge_files:
        ok, refused = _restore_merge_files(project, merge_files)
        return ok, False, [], refused
    return False, False, [], []


def _decision_settlement(ctx: dict[str, Any], state: Any | None = None) -> tuple[bool, bool]:
    """Return ``(has_decision, is_approved)`` for decisions after the worker's latest completion."""
    decisions_after = _effective_decisions_after(ctx, state)
    if not decisions_after:
        return False, False
    latest = max(decisions_after, key=lambda ev: ev.seq)
    return True, latest.payload.get("result") == "approved"


def _un_superseded_ancestors(
    events: list[Any], state: Any, role: str, superseded: set[str],
) -> list[str]:
    out: list[str] = []
    for ancestor in _revision_ancestors(events, role):
        if ancestor not in state.workers:
            continue
        actx = _worker_context(state.mission_id, state, events, ancestor)
        if actx["complete_ev"] is None:
            continue
        if any(key not in superseded for key, _, _ in actx["claims"]):
            out.append(ancestor)
    return out


def _supersede_ancestors(
    root: Path, mission: str, role: str, why: str, ancestors: list[str],
) -> None:
    for ancestor in ancestors:
        _run(_command(
            root, mission, "supersede", ancestor,
            f"--by={role}", f"--why={why}",
        ))


def _latest_completion_claims(ctx: dict[str, Any]) -> list[dict[str, Any]]:
    """Valid claim dicts from the worker's latest completion, matching ``cli._revision_chain_ok``."""
    complete_ev = ctx.get("complete_ev")
    result = complete_ev.payload.get("result") if complete_ev is not None and isinstance(complete_ev.payload, dict) else None
    raw = result.get("claims", []) if isinstance(result, dict) else []
    return [c for c in raw if isinstance(c, dict) and isinstance(c.get("claim_id"), str)]


def _validate_claim_commands(
    worker_claims: dict[str, tuple[str, Any]],
    replayed: set[str],
    claim_commands: dict[str, Any],
    clean: Callable[[Any], str],
) -> tuple[dict[str, str], list[dict[str, str]]]:
    normalized: dict[str, str] = {}
    for cid, cmd in claim_commands.items():
        if not isinstance(cid, str) or not isinstance(cmd, str) or "\0" in cmd:
            raise ValueError("claim_commands must map claim IDs to command strings.")
        if cid not in worker_claims:
            raise ValueError(f"Unknown claim: {cid}")
        key, _ = worker_claims[cid]
        if key in replayed:
            raise ValueError(f"Claim {cid} is already verified.")
        if not cmd.strip():
            raise ValueError(f"Enter a valid command for claim {cid}.")
        normalized[cid] = cmd
    redacted_failed: list[dict[str, str]] = []
    for cid in sorted(normalized):
        cmd = normalized[cid]
        _, claim = worker_claims[cid]
        raw_cmd = claim.evidence.command if claim.evidence is not None else None
        if _command_redacted(cmd, raw_cmd, clean):
            redacted_failed.append({
                "id": cid,
                "reason": "Command was changed by redaction; run a manual replay before approving.",
            })
        elif command_has_secret(cmd):
            redacted_failed.append({
                "id": cid,
                "reason": "Command appears to contain a secret; run a manual replay instead.",
            })
    return normalized, redacted_failed


def _replay_claim_commands(
    root: Path,
    mission: str,
    role: str,
    state: Any,
    ctx: dict[str, Any],
    work_dir: Path | None,
    has_worktree: bool,
    proved_clean: tuple[str, str] | None,
    normalized_commands: dict[str, str],
) -> tuple[int, dict[str, Any]]:
    managed_wt = (
        has_worktree
        and proved_clean is not None
        and work_dir is not None
        and _is_managed_worktree(state.defaults, mission, ctx["details"], work_dir)
    )
    claim_ids_sorted = sorted(normalized_commands)
    claim_timeout = _claim_timeout(state)
    timeout = _verify_timeout(state, len(claim_ids_sorted))
    claim_flags = [
        f"--claim={json.dumps({'role': role, 'claim_id': cid, 'command': normalized_commands[cid]})}"
        for cid in claim_ids_sorted
    ]
    try:
        rc, body = _run_json(
            _command(root, mission, "verify", "--timeout", str(claim_timeout), *claim_flags),
            timeout=timeout,
        )
    except ValueError as exc:
        message = redact_text(str(exc))
        if any(marker in message.lower() for marker in ("claim changed", "checkout changed", "worker changed", "dirty checkout")):
            raise ActionError(message, status=409) from exc
        return 422, {
            "error": message,
            "failed_claims": [{"id": cid, "reason": message} for cid in claim_ids_sorted],
        }
    finally:
        # Only reset/clean a managed worker worktree this request proved clean, and never -ff (nested repo may be work).
        if (
            managed_wt
            and proved_clean is not None
            and work_dir is not None
            and work_dir.is_dir()
            and not work_dir.is_symlink()
        ):
            clean_branch, clean_head = proved_clean
            if (
                _git_text(work_dir, "rev-parse", "--verify", "--quiet", "HEAD") == clean_head
                and _git_text(work_dir, "symbolic-ref", "--quiet", "HEAD") == clean_branch
            ):
                _git_proc(work_dir, "reset", "--hard", clean_head)
                _git_proc(work_dir, "clean", "-fd")
    if rc != 0:
        failed_claims = []
        for entry in body.get("results", []) if isinstance(body.get("results"), list) else []:
            if not isinstance(entry, dict):
                continue
            replay = entry.get("replay") if isinstance(entry.get("replay"), dict) else {}
            if replay.get("verdict") != "VERIFIED":
                failed_claims.append({
                    "id": redact_text(str(entry.get("claim_id", ""))),
                    "reason": redact_text(str(replay.get("reason") or "Replay failed.")),
                })
        if not failed_claims:
            reason = redact_text(str(body.get("message") or "Replay failed."))
            failed_claims = [{"id": cid, "reason": reason} for cid in claim_ids_sorted]
        return 422, {"error": "One or more claims failed replay.", "failed_claims": failed_claims}
    return 200, {"verified_ids": claim_ids_sorted}


def _approve_action(root: Path, data: dict) -> tuple[int, dict]:
    mission = validate_mission_id(_field(data, "mission"))
    role = validate_role(_field(data, "role"))
    expected_launch = _field(data, "launch")
    expected_head_sha = data.get("head_sha")
    if expected_head_sha is not None and (
        not isinstance(expected_head_sha, str) or not expected_head_sha.strip() or "\0" in expected_head_sha
    ):
        raise ValueError("Enter a valid head_sha.")
    if isinstance(expected_head_sha, str):
        refuse_secret("head_sha", expected_head_sha)
        expected_head_sha = expected_head_sha.strip()
    target_branch_given = "target_branch" in data
    expected_target_branch = data.get("target_branch")
    if expected_target_branch is not None and (
        not isinstance(expected_target_branch, str) or not expected_target_branch.strip()
        or "\0" in expected_target_branch
    ):
        raise ValueError("Enter a valid target_branch.")
    if isinstance(expected_target_branch, str):
        refuse_secret("target_branch", expected_target_branch)
        expected_target_branch = expected_target_branch.strip()
    accept_ignored_raw = data.get("accept_ignored", [])
    if not isinstance(accept_ignored_raw, list) or not all(
        isinstance(p, str) and p.strip() and "\0" not in p for p in accept_ignored_raw
    ):
        raise ValueError("accept_ignored must be a list of paths.")
    for p in accept_ignored_raw:
        refuse_secret("accept_ignored", p)
    accept_ignored = frozenset(p.strip() for p in accept_ignored_raw)
    claim_commands = data.get("claim_commands", {})
    if not isinstance(claim_commands, dict):
        raise ValueError("claim_commands must be an object.")
    why_raw = data.get("why")
    if why_raw is not None:
        if not isinstance(why_raw, str) or "\0" in why_raw:
            raise ValueError("Enter a valid why.")
        refuse_secret("why", why_raw)
        why = why_raw.strip() or "approved in dashboard"
    else:
        why = "approved in dashboard"

    store, events, state = _load_mission(root, mission)
    _require_active(events, state, mission)
    if role not in state.workers:
        raise ValueError(f"Unknown role: {role}")
    clean, _, _ = _clean_for(state, events)
    evaluated = evaluate_claims(events)
    replayed = evaluated["replayed_keys"]
    superseded = evaluated["superseded_keys"]
    ctx = _worker_context(mission, state, events, role)
    if ctx["raw_state"] != "COMPLETED":
        raise ActionError(f"Worker {role} is not completed.", status=409)
    project = project_dir(root)
    base_sha = state.defaults.get("base_sha") if isinstance(state.defaults.get("base_sha"), str) else None
    branch_status = _branch_status(project, base_sha, state.workers[role], clean)
    worker_claims = {cid: (key, claim) for key, cid, claim in ctx["claims"]}
    raw_branch = ctx["details"].get("branch")
    branch_ref = _branch_ref(raw_branch)
    work_dir_raw = ctx["details"].get("work_dir")
    work_dir = Path(work_dir_raw) if isinstance(work_dir_raw, str) and work_dir_raw else None
    has_worktree = branch_ref is not None and work_dir is not None and work_dir.is_dir()

    has_decision, is_approved = _decision_settlement(ctx, state)
    if has_decision:
        if not is_approved:
            raise ActionError(f"Worker {role} is already settled.", status=409)
        pending_supersede = _un_superseded_ancestors(events, state, role, superseded)
        if not pending_supersede:
            raise ActionError(f"Worker {role} is already approved.", status=409)
        rev_claims = _latest_completion_claims(ctx)
        if not rev_claims:
            raise ActionError(
                f"Revision {role} is already approved with no claims, so it cannot supersede earlier claims. "
                "Replay or resolve the earlier revision's claims, or record a changes_requested decision "
                "and spawn a new revision from the CLI.",
                status=409,
            )
        unreplayed = sorted(
            c["claim_id"] for c in rev_claims
            if c.get("verdict") == "VERIFIED"
            and claim_key(role, c["claim_id"]) not in replayed
            and claim_key(role, c["claim_id"]) not in superseded
        )
        verified_retry: list[str] = []
        if unreplayed:
            if not claim_commands:
                raise ActionError(
                    f"Revision {role} is already approved, but cannot supersede earlier claims until these "
                    f"VERIFIED claims are replayed ({', '.join(unreplayed)}). Give each claim a command "
                    "and approve again, or run `asw verify`.",
                    status=409,
                )
            if expected_launch != ctx["launch"]:
                raise ActionError("Worker launch changed; refresh and try again.", status=409)
            normalized_retry, redacted_retry = _validate_claim_commands(
                worker_claims, replayed, claim_commands, clean,
            )
            missing_retry = [cid for cid in unreplayed if cid not in normalized_retry]
            if missing_retry:
                raise ActionError(
                    f"Revision {role} needs a replay command for these VERIFIED claims before superseding: "
                    f"{', '.join(missing_retry)}. Give each claim a command and approve again, or run `asw verify`.",
                    status=409,
                )
            if redacted_retry:
                return 422, {
                    "error": "A displayed command was changed by redaction and needs a manual replay.",
                    "failed_claims": redacted_retry,
                }
            proved_clean_retry: tuple[str, str] | None = None
            if has_worktree and branch_status is not None and branch_status["head_sha"] is not None:
                _check_worktree_for_replay(
                    work_dir, branch_ref, branch_status["head_sha"], role, accept_ignored=accept_ignored,
                )
                proved_clean_retry = (branch_ref, branch_status["head_sha"])
            elif has_worktree and _worktree_dirty_status(work_dir, role):
                raise ActionError(f"Worker worktree for {role} has uncommitted changes.", status=409)
            rc_retry, body_retry = _replay_claim_commands(
                root, mission, role, state, ctx, work_dir, has_worktree, proved_clean_retry, normalized_retry,
            )
            if rc_retry != 200:
                return rc_retry, body_retry
            verified_retry = body_retry["verified_ids"]
            events = store.events(mission)
            state = cli._known_state(mission, events)
            superseded = evaluate_claims(events)["superseded_keys"]
            pending_supersede = _un_superseded_ancestors(events, state, role, superseded)
        if pending_supersede:
            _supersede_ancestors(root, mission, role, why, pending_supersede)
        return 200, {
            "ok": True,
            "merged_sha": None,
            "verified": verified_retry,
            "skipped_claims": [],
            "resolved": [],
        }
    if expected_launch != ctx["launch"]:
        raise ActionError("Worker launch changed; refresh and try again.", status=409)

    saved_target_branch = _target_branch(project)
    if expected_target_branch is not None and expected_target_branch != saved_target_branch:
        raise ActionError("Target branch changed; refresh and try again.", status=409)

    deleted_merged_sha: str | None = None
    head_sha = branch_status["head_sha"] if branch_status is not None else None
    if branch_status is not None and branch_status["head_sha"] is None and not branch_status["merged"]:
        target_ref = f"refs/heads/{saved_target_branch}" if saved_target_branch else "HEAD"
        candidate = expected_head_sha or _last_recorded_head_sha(ctx, events, role)
        if candidate and _COMMIT_SHA_RE.fullmatch(candidate):
            deleted_merged_sha = _is_ancestor_of(project, candidate, target_ref)
        if deleted_merged_sha is None:
            raise ActionError(
                "The recorded worker branch was deleted and cannot be verified as merged; "
                "record a decision with `asw decide`.",
                status=409,
            )
        head_sha = deleted_merged_sha
    elif expected_head_sha != head_sha:
        raise ActionError("Worker branch changed; refresh and try again.", status=409)

    normalized_commands, redacted_failed = _validate_claim_commands(
        worker_claims, replayed, claim_commands, clean,
    )

    skipped_claims: list[str] = []
    for key, cid, claim in ctx["claims"]:
        if claim.verdict.value != "VERIFIED" or key in replayed or key in superseded:
            continue
        raw_cmd = claim.evidence.command if claim.evidence is not None else None
        if isinstance(raw_cmd, str) and raw_cmd.strip():
            if cid not in normalized_commands:
                raise ActionError(
                    f"Missing command for pending claim {cid}; refresh and try again.",
                    status=409,
                )
        elif cid not in normalized_commands:
            skipped_claims.append(cid)

    if _un_superseded_ancestors(events, state, role, superseded):
        rev_claims = _latest_completion_claims(ctx)
        if not rev_claims:
            raise ActionError(
                f"Revision {role} has no claims to supersede earlier claims; "
                "give a claim a command or request changes.",
                status=409,
            )
        if skipped_claims:
            raise ActionError(
                f"Revision {role} has VERIFIED claims without a command ({', '.join(skipped_claims)}), "
                "so it cannot supersede earlier claims; give the claim a command, or request changes.",
                status=409,
            )

    if redacted_failed:
        return 422, {
            "error": "A displayed command was changed by redaction and needs a manual replay.",
            "failed_claims": redacted_failed,
        }

    needs_merge = (
        branch_status is not None and not branch_status["merged"] and deleted_merged_sha is None
    )
    if target_branch_given and expected_target_branch is None and needs_merge and saved_target_branch is not None:
        raise ActionError("Target branch changed; refresh and try again.", status=409)
    proved_clean: tuple[str, str] | None = None
    if needs_merge:
        if branch_ref is None or head_sha is None:
            raise ActionError("The recorded worker branch is missing or invalid.", status=409)
        if cli.git_toplevel(project) is None:
            raise ActionError("This project is not a Git repository.", status=409)
        if work_dir is None:
            raise ActionError(f"Worker worktree for {role} is missing.", status=409)
        _check_worktree_for_replay(work_dir, branch_ref, head_sha, role, accept_ignored=accept_ignored)
        proved_clean = (branch_ref, head_sha)
        if saved_target_branch is None:
            raise ActionError("Cannot merge into a detached HEAD. Check out a branch first.", status=409)
        target_ref = f"refs/heads/{saved_target_branch}"
        if _git_in_progress(project):
            raise ActionError(
                "A merge, rebase, or cherry-pick is already in progress in the repository.",
                status=409,
            )
        merge_base = _git_text(project, "merge-base", target_ref, head_sha)
        if not merge_base:
            raise ActionError("Cannot find a common ancestor for this worker branch.", status=409)
        merge_files = {
            path for path in (_git_text(project, "diff", "--name-only", "-z", f"{merge_base}...{head_sha}", "--") or "").split("\0")
            if path
        }
        dirty_staged = (_git_text(project, "diff", "--name-only", "-z", "--cached") or "").split("\0")
        dirty_unstaged = (_git_text(project, "diff", "--name-only", "-z") or "").split("\0")
        dirty_files = {path for path in (*dirty_staged, *dirty_unstaged) if path}
        overlap = sorted(dirty_files & merge_files)
        if overlap:
            return 409, {
                "error": "Tracked uncommitted changes overlap the files to merge.",
                "conflicts": overlap,
            }
    elif has_worktree and branch_status is not None and branch_status["head_sha"] is not None:
        _check_worktree_for_replay(
            work_dir, branch_ref, branch_status["head_sha"], role, accept_ignored=accept_ignored,
        )
        proved_clean = (branch_ref, branch_status["head_sha"])
    elif has_worktree and _worktree_dirty_status(work_dir, role):
        raise ActionError(f"Worker worktree for {role} has uncommitted changes.", status=409)

    verified_ids: list[str] = []
    if normalized_commands:
        rc_replay, body_replay = _replay_claim_commands(
            root, mission, role, state, ctx, work_dir, has_worktree, proved_clean, normalized_commands,
        )
        if rc_replay != 200:
            return rc_replay, body_replay
        verified_ids = body_replay["verified_ids"]

    # Re-check staleness after replay before mutating the checked-out branch.
    events = store.events(mission)
    state = cli._known_state(mission, events)
    _require_active(events, state, mission)
    ctx_after = _worker_context(mission, state, events, role)
    if ctx_after["launch"] != expected_launch:
        raise ActionError("Worker was relaunched during verification; refresh and try again.", status=409)
    target_after_replay = _target_branch(project)
    if target_after_replay != saved_target_branch or (
        expected_target_branch is not None and target_after_replay != expected_target_branch
    ):
        raise ActionError("Target branch changed during verification; refresh and try again.", status=409)
    branch_status_after = _branch_status(project, base_sha, state.workers[role], clean)
    needs_merge = (
        branch_status_after is not None and not branch_status_after["merged"] and deleted_merged_sha is None
    )
    if target_branch_given and expected_target_branch is None and needs_merge and target_after_replay is not None:
        raise ActionError("Target branch changed during verification; refresh and try again.", status=409)
    if not needs_merge and has_worktree and branch_status_after is not None and branch_status_after["head_sha"] is not None:
        _check_worktree_for_replay(
            work_dir, branch_ref, branch_status_after["head_sha"], role,
            check_ignored=False, check_untracked=False,
        )

    merged_sha: str | None = None
    if needs_merge:
        if branch_ref is None or head_sha is None:
            raise ActionError("The recorded worker branch is missing or invalid.", status=409)
        if work_dir is None:
            raise ActionError(f"Worker worktree for {role} is missing.", status=409)
        try:
            lock_cm = exclusive(
                _repo_merge_lock(project),
                "Another merge is in progress for this repository.",
                wait=False,
            )
            with lock_cm:
                target_locked = _target_branch(project)
                if target_locked is None:
                    raise ActionError("Cannot merge into a detached HEAD. Check out a branch first.", status=409)
                if target_locked != saved_target_branch or (
                    expected_target_branch is not None and target_locked != expected_target_branch
                ):
                    raise ActionError("Target branch changed during verification; refresh and try again.", status=409)
                branch_locked = _branch_status(project, base_sha, state.workers[role], clean)
                if branch_locked is None or branch_locked["head_sha"] != head_sha:
                    raise ActionError("Worker branch changed during verification; refresh and try again.", status=409)
                if not branch_locked["merged"]:
                    _check_worktree_for_replay(
                        work_dir, branch_ref, head_sha, role, check_ignored=False, check_untracked=False,
                    )
                    if _git_in_progress(project):
                        raise ActionError(
                            "A merge, rebase, or cherry-pick is already in progress in the repository.",
                            status=409,
                        )
                    target_ref = f"refs/heads/{target_locked}"
                    merge_base = _git_text(project, "merge-base", target_ref, head_sha)
                    if not merge_base:
                        raise ActionError("Cannot find a common ancestor for this worker branch.", status=409)
                    merge_files = {
                        path for path in (
                            _git_text(project, "diff", "--name-only", "-z", f"{merge_base}...{head_sha}", "--") or ""
                        ).split("\0")
                        if path
                    }
                    dirty_staged = (_git_text(project, "diff", "--name-only", "-z", "--cached") or "").split("\0")
                    dirty_unstaged = (_git_text(project, "diff", "--name-only", "-z") or "").split("\0")
                    overlap = sorted({path for path in (*dirty_staged, *dirty_unstaged) if path} & merge_files)
                    if overlap:
                        return 409, {
                            "error": "Tracked uncommitted changes overlap the files to merge.",
                            "conflicts": overlap,
                        }
                    pre_merge_head = _git_text(project, "rev-parse", "--verify", "--quiet", "HEAD")
                    if not pre_merge_head:
                        raise ActionError("Cannot resolve repository HEAD before merge.", status=409)
                    branch_label = raw_branch.strip() if isinstance(raw_branch, str) else head_sha[:12]
                    merge_proc, timed_out = _run_merge_git(
                        project, "merge", "--no-edit", "--commit", "--no-squash",
                        "-m", f"Merge branch '{branch_label}'", head_sha,
                        timeout=_MERGE_TIMEOUT,
                    )
                    if merge_proc is None or merge_proc.returncode != 0:
                        aborted, foreign, conflicts, refused = _abort_our_merge(
                            project, head_sha, pre_merge_head,
                            timed_out=timed_out, merge_files=merge_files,
                        )
                        if conflicts and aborted:
                            return 409, {"error": "Merge conflict; the merge was aborted.", "conflicts": conflicts}
                        if foreign:
                            return 409, {
                                "error": "Merge failed; a different merge is in progress and was left untouched.",
                                "conflicts": [],
                            }
                        if timed_out:
                            if not aborted and refused:
                                return 409, {
                                    "error": f"Merge timed out after {_MERGE_TIMEOUT:g}s and could not be rolled "
                                             f"back safely; local changes were left in place: {', '.join(refused)}.",
                                    "conflicts": refused,
                                }
                            if not aborted and merge_files:
                                return 409, {
                                    "error": f"Merge timed out after {_MERGE_TIMEOUT:g}s and rollback failed; "
                                             "the repository was left in place.",
                                    "conflicts": [],
                                }
                            return 409, {
                                "error": f"Merge timed out after {_MERGE_TIMEOUT:g}s and was rolled back.",
                                "conflicts": [],
                            }
                        detail = ""
                        if merge_proc is not None:
                            detail = redact_text((merge_proc.stderr or merge_proc.stdout or "").strip())
                        return 409, {
                            "error": detail or "Merge failed; no commit was created.",
                            "conflicts": conflicts,
                        }
                    candidate_head = _git_text(project, "rev-parse", "--verify", "--quiet", "HEAD")
                    anc = (
                        _git_proc(project, "merge-base", "--is-ancestor", head_sha, candidate_head)
                        if candidate_head else None
                    )
                    if not candidate_head or anc is None or anc.returncode != 0:
                        _abort_our_merge(project, head_sha, pre_merge_head, merge_files=merge_files)
                        return 409, {
                            "error": "Merge did not create a commit containing the worker branch; "
                                     "nothing was resolved or approved.",
                            "conflicts": [],
                        }
                    merged_sha = candidate_head
        except RuntimeError as exc:
            raise ActionError(str(exc), status=409) from exc

    events = store.events(mission)
    state = cli._known_state(mission, events)
    evaluated_now = evaluate_claims(events)
    replayed_now = evaluated_now["replayed_keys"]
    superseded_now = evaluated_now["superseded_keys"]

    parts = []
    if merged_sha:
        parts.append(f"merge {merged_sha}")
    elif (branch_status_after is not None and branch_status_after["merged"] and head_sha) or deleted_merged_sha:
        prior_sha = deleted_merged_sha or head_sha
        if prior_sha:
            parts.append(f"merge {_find_merge_commit(project, prior_sha) or prior_sha}")
    if verified_ids:
        parts.append(f"replayed claims: {', '.join(verified_ids)}")
    else:
        prior_verified = sorted(
            cid for key, cid, _ in ctx_after["claims"]
            if key in replayed_now and key not in superseded_now
        )
        if prior_verified:
            parts.append(f"replayed claims: {', '.join(prior_verified)}")
    evidence_text = "; ".join(parts) if parts else "approved in dashboard"

    # Resolve unresolved checklist items for this worker and any earlier revisions it supersedes.
    checklist_rows = _checklist_rows(state)
    target_roles = [role, *_revision_ancestors(events, role)]
    allowed_roles = set(target_roles)
    item_ids: list[str] = []
    seen_items: set[str] = set()
    for target_role in target_roles:
        if target_role not in state.workers:
            continue
        tctx = _worker_context(mission, state, events, target_role)
        for row in _role_item_rows(checklist_rows, target_role, tctx["claim_ids"], allowed_roles=allowed_roles):
            if not row["resolved"] and row["id"] not in seen_items:
                seen_items.add(row["id"])
                item_ids.append(row["id"])

    resolved_ids: list[str] = []
    for item_id in item_ids:
        _run(_command(
            root, mission, "resolve",
            f"--role={role}", f"--why={why}", f"--evidence={evidence_text}",
            "--", item_id,
        ))
        resolved_ids.append(item_id)

    _run(_command(
        root, mission, "decide",
        f"--role={role}", "--what=approved", f"--why={why}",
        f"--evidence={evidence_text}", "--result=approved",
    ))

    to_supersede = _un_superseded_ancestors(events, state, role, superseded_now)
    _supersede_ancestors(root, mission, role, why, to_supersede)

    return 200, {
        "ok": True,
        "merged_sha": merged_sha,
        "verified": verified_ids,
        "skipped_claims": skipped_claims,
        "resolved": resolved_ids,
    }


def _next_revision_role(state: Any, role: str) -> str:
    match = _REVISION_RE.match(role)
    if match:
        base_name, num = match.group(1), int(match.group(2)) + 1
    else:
        base_name, num = role, 2
    existing = {name.casefold() for name in state.workers}
    while True:
        candidate = f"{base_name}-r{num}"
        if candidate.casefold() not in existing:
            return validate_role(candidate)
        num += 1


def _revision_original_task(
    events: list[Any], state: Any, role: str, checklist_rows: list[dict[str, Any]],
) -> str:
    """Recover the full original task plus earlier feedback for a revision request."""
    own_details = state.workers[role].get("details")
    if isinstance(own_details, dict):
        own_task = own_details.get("task")
        if isinstance(own_task, str) and own_task.strip():
            return own_task.strip()

    chain = [role, *_revision_ancestors(events, role)]
    base_task: str | None = None
    found_idx = -1
    for idx, candidate in enumerate(chain):
        worker = state.workers.get(candidate, {})
        det = worker.get("details") if isinstance(worker.get("details"), dict) else {}
        stored = det.get("task") if isinstance(det, dict) else None
        if isinstance(stored, str) and stored.strip():
            base_task = stored.strip()
            found_idx = idx
            break
    if base_task is None:
        for idx, candidate in enumerate(chain):
            item = next((row["item"] for row in checklist_rows if row["id"] == candidate), None)
            if isinstance(item, str) and item.strip():
                base_task = item.strip()
                found_idx = idx
                break
    if base_task is None:
        raise ActionError(
            f"Could not find the original task for {role}; cannot start a revision without losing it.",
            status=409,
        )

    # Append earlier changes_requested feedback along the chain from the source role forward.
    parts = [base_task]
    for idx in range(found_idx, 0, -1):
        prev_role = chain[idx]
        next_role = chain[idx - 1]
        fb = next(
            (ev.payload.get("why") for ev in reversed(events)
             if ev.event_type is EventType.DECISION and ev.role == prev_role
             and isinstance(ev.payload, dict)
             and ev.payload.get("result") == "changes_requested"
             and ev.payload.get("evidence") == next_role
             and isinstance(ev.payload.get("why"), str) and ev.payload.get("why").strip()),
            None,
        )
        if fb:
            parts.append(f"Requested changes (from review of {prev_role}):\n{fb.strip()}")
    return "\n\n".join(parts)


def _request_changes_action(root: Path, data: dict) -> tuple[int, dict]:
    mission = validate_mission_id(_field(data, "mission"))
    role = validate_role(_field(data, "role"))
    expected_launch = _field(data, "launch")
    feedback = _field(data, "feedback")
    provider_override = _field(data, "provider") if data.get("provider") is not None else None
    profile_override = _field(data, "profile") if data.get("profile") is not None else None

    _, events, state = _load_mission(root, mission)
    _require_active(events, state, mission)
    if role not in state.workers:
        raise ValueError(f"Unknown role: {role}")
    clean, _, _ = _clean_for(state, events)
    replayed = replayed_claims(events)
    ctx = _worker_context(mission, state, events, role)
    if ctx["raw_state"] != "COMPLETED":
        raise ActionError(f"Worker {role} is not completed.", status=409)
    checklist_rows = _checklist_rows(state)
    item_rows = _role_item_rows(checklist_rows, role, ctx["claim_ids"])
    project = project_dir(root)
    base_sha = state.defaults.get("base_sha") if isinstance(state.defaults.get("base_sha"), str) else None
    branch_status = _branch_status(project, base_sha, state.workers[role], clean)
    settled, _, _ = _completed_settlement(role, ctx, item_rows, replayed, branch_status, state=state)
    if settled:
        raise ActionError(f"Worker {role} is already settled.", status=409)
    if expected_launch != ctx["launch"]:
        raise ActionError("Worker launch changed; refresh and try again.", status=409)

    details = ctx["details"]
    provider = provider_override or details.get("provider_family") or details.get("provider")
    model = details.get("model")
    recorded_profile = details.get("role_profile")
    profile = profile_override or (recorded_profile if isinstance(recorded_profile, str) and recorded_profile.strip() else None)
    effort = details.get("effort") if profile_override is None and provider_override is None else None
    options = launch_options(root)
    if profile is None:
        matched = next(
            (opt for opt in options if opt["provider"] == provider and (not model or opt["model"] == model)),
            None,
        )
        if matched is None:
            matched = next((opt for opt in options if opt["provider"] == provider), None)
        profile = matched["profile"] if matched is not None else None

    branch_ref = _branch_ref(details.get("branch"))
    if branch_ref is not None:
        if not _git_text(project, "rev-parse", "--verify", "--quiet", f"{branch_ref}^{{commit}}"):
            raise ActionError(
                "The recorded worker branch was deleted; if it is already merged, approve it, "
                "otherwise run `asw decide`.",
                status=409,
            )
        work_dir_raw = details.get("work_dir")
        if isinstance(work_dir_raw, str) and work_dir_raw:
            if _worktree_dirty_status(Path(work_dir_raw), role):
                raise ActionError(f"Worker worktree for {role} has uncommitted changes.", status=409)
    if profile and provider:
        option = next((opt for opt in options if opt["profile"] == profile and opt["provider"] == provider), None)
        if option is not None:
            if not option["installed"]:
                raise ValueError(f"Check the configuration and installed CLI for {profile}.")
            if branch_ref is not None and not option["can_write"]:
                raise ValueError(option["write_error"] or f"Write access is unavailable for {profile}.")

    new_role = _next_revision_role(state, role)
    original_task = _revision_original_task(events, state, role, checklist_rows)
    revision_task = f"{original_task}\n\nRequested changes (from review of {role}):\n{feedback}"

    spawn_flags = ["--dispatch", "headless"]
    if profile:
        spawn_flags.append(f"--role-profile={profile}")
    if provider:
        spawn_flags.append(f"--provider={provider}")
    if isinstance(effort, str) and effort.strip():
        spawn_flags.append(f"--effort={effort.strip()}")
    if branch_ref is not None:
        spawn_flags += ["--write", f"--from={branch_ref}"]
    _run(_command(root, mission, "spawn", *spawn_flags, "--", new_role, revision_task), timeout=_START_SPAWN_TIMEOUT)
    try:
        _run(_command(
            root, mission, "decide",
            f"--role={role}", "--what=changes requested", f"--why={feedback}",
            f"--evidence={new_role}", "--result=changes_requested",
        ))
    finally:
        _start_collector(root, mission, new_role)
    return 201, {"ok": True, "role": new_role}


def _resolve_action(root: Path, data: dict) -> tuple[int, dict]:
    mission = validate_mission_id(_field(data, "mission"))
    item_id = _field(data, "item_id")
    why = _field(data, "why")
    evidence_raw = data.get("evidence")
    evidence = None
    if evidence_raw is not None:
        if not isinstance(evidence_raw, str) or "\0" in evidence_raw:
            raise ValueError("Enter a valid evidence.")
        if evidence_raw.strip():
            refuse_secret("evidence", evidence_raw)
            evidence = evidence_raw.strip()

    _, events, state = _load_mission(root, mission)
    _require_active(events, state, mission)
    args = [f"--why={why}"]
    if evidence is not None:
        args.append(f"--evidence={evidence}")
    _run(_command(root, mission, "resolve", *args, "--", item_id))
    return 200, {"ok": True}


def _reap_action(root: Path, data: dict) -> tuple[int, dict]:
    mission = validate_mission_id(_field(data, "mission"))
    reason = _field(data, "reason") if data.get("reason") is not None else None
    has_role = data.get("role") is not None
    lead_raw = data.get("lead", False)
    abort_raw = data.get("abort", False)
    if type(lead_raw) is not bool or type(abort_raw) is not bool:
        raise ValueError("lead and abort must be booleans.")
    has_lead = lead_raw is True
    has_abort = abort_raw is True
    if sum((has_role, has_lead, has_abort)) != 1:
        raise ValueError("Specify exactly one of role, lead, or abort.")
    if data.get("launch") is not None and not has_role:
        raise ValueError("launch only applies when reaping a role.")

    if has_role:
        role = validate_role(_field(data, "role"))
        _, events, state = _load_mission(root, mission)
        if role not in state.workers:
            raise ValueError(f"Unknown role: {role}")
        if data.get("launch") is not None:
            expected_launch = _field(data, "launch")
            if _worker_context(mission, state, events, role)["launch"] != expected_launch:
                raise ActionError("Worker launch changed; refresh and try again.", status=409)
        args = [f"--role={role}"]
        if reason is not None:
            args.append(f"--reason={reason}")
        _run(_command(root, mission, "reap", *args))
        return 200, {"ok": True}

    if has_lead:
        _, _, state = _load_mission(root, mission)
        _stop_lead(root, mission)
        ensure_collectors(root, mission, state, command_fn=_command)
        return 200, {"ok": True}

    _, events, state = _load_mission(root, mission)
    _require_active(events, state, mission)
    lead_error: ActionError | None = None
    try:
        _stop_lead(root, mission)
    except ActionError as exc:
        lead_error = exc
    abort_reason = reason or "aborted in dashboard"
    abort_launch(root, mission, abort_reason)
    if lead_error is not None:
        raise lead_error
    return 200, {"ok": True}


def _short_finish_result(body: dict[str, Any], gates: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    short_gates: dict[str, Any] = {}
    for name, value in gates.items():
        if isinstance(value, dict):
            short_gates[name] = {k: v for k, v in value.items() if k != "g3_output"}
        else:
            short_gates[name] = value
    short_body = {
        k: v for k, v in body.items()
        if k not in ("g3_output", "gate_results")
    }
    short_body["gate_results"] = short_gates
    return short_body, short_gates


def _finish_blockers(gates: dict[str, Any]) -> tuple[list[str], list[str], list[str]]:
    from asw.verify import is_protected_path

    blockers: list[str] = []
    g3 = gates.get("G3") if isinstance(gates.get("G3"), dict) else {}
    raw_tamper = g3.get("tamper_detected")
    raw_protected = g3.get("protected_paths")
    protected_set = (
        {p for p in raw_protected if isinstance(p, str)}
        if isinstance(raw_protected, list) else set()
    )
    if isinstance(raw_tamper, list):
        protected_paths = [
            redact_text(p) for p in raw_tamper
            if isinstance(p, str) and (p in protected_set or is_protected_path(p))
        ]
        outside_paths = [
            redact_text(p) for p in raw_tamper
            if isinstance(p, str) and p not in protected_set and not is_protected_path(p)
        ]
    else:
        protected_paths = [redact_text(p) for p in sorted(protected_set)]
        outside_paths = []
    for name in sorted(gates):
        gate = gates.get(name)
        if not isinstance(gate, dict) or gate.get("passed") is True:
            continue
        if name == "G1":
            active = gate.get("active_workers") or gate.get("live_processes") or gate.get("herdr_working") or []
            if isinstance(active, list) and active:
                items = ", ".join(redact_text(str(x)) for x in active[:10])
                blockers.append(f"G1: Workers are still running ({items}).")
            else:
                reason = redact_text(str(gate.get("reason") or "")).strip().rstrip(".")
                blockers.append(f"G1: {reason}." if reason else "G1: Liveness check did not pass.")
        elif name == "G2":
            parts = []
            inc = gate.get("inconclusive_claims")
            if isinstance(inc, list) and inc:
                parts.append(f"open claims need resolution ({', '.join(redact_text(str(x)) for x in inc[:10])})")
            unfilled = gate.get("unfilled_checklist")
            if isinstance(unfilled, list) and unfilled:
                ids = [
                    redact_text(str(row.get("id") if isinstance(row, dict) else row))
                    for row in unfilled[:10]
                ]
                parts.append(f"checklist items are unresolved ({', '.join(ids)})")
            detail = " and ".join(parts)
            blockers.append(f"G2: {detail.capitalize()}." if detail else "G2: Checklist or claims gate did not pass.")
        elif name == "G3":
            exit_code = g3.get("exit_code")
            if outside_paths or protected_paths:
                if outside_paths:
                    listed = ", ".join(outside_paths[:10])
                    if exit_code == 0:
                        blockers.append(
                            f"G3: Tests passed, but changed files are outside the allowed paths: {listed}."
                        )
                    elif exit_code is not None:
                        blockers.append(
                            f"G3: Tests failed (exit {exit_code}), and changed files are outside the allowed paths: {listed}."
                        )
                    else:
                        blockers.append(f"G3: Changed files are outside the allowed paths: {listed}.")
                elif exit_code is not None and exit_code != 0:
                    blockers.append(f"G3: Tests failed (exit {exit_code}).")
                if protected_paths:
                    listed_protected = ", ".join(protected_paths[:10])
                    blockers.append(
                        f"G3: Protected files cannot be allowed with a path override: {listed_protected}."
                    )
            else:
                reason = redact_text(str(g3.get("reason") or "")).strip().rstrip(".")
                blockers.append(f"G3: {reason}." if reason else "G3: Test gate did not pass.")
        elif name == "G4":
            unverified = gate.get("unverified_claims")
            if isinstance(unverified, list) and unverified:
                items = ", ".join(redact_text(str(x)) for x in unverified[:10])
                blockers.append(f"G4: VERIFIED claims need replay: {items}.")
            else:
                blockers.append("G4: Evidence gate did not pass.")
        else:
            reason = redact_text(str(gate.get("reason") or "")).strip().rstrip(".")
            blockers.append(f"{name}: {reason}." if reason else f"{name}: Gate did not pass.")
    return blockers, outside_paths, protected_paths


def _finish_action(root: Path, data: dict) -> tuple[int, dict]:
    mission = validate_mission_id(_field(data, "mission"))
    extra_prefixes = _allowed_prefix_list(data)
    _, events, state = _load_mission(root, mission)
    _require_active(events, state, mission)
    timeout = _claim_timeout(state) + 60.0
    defaults = state.defaults if isinstance(state.defaults, dict) else {}
    finish_args: list[str] = []
    if defaults.get("g3_cmd") or defaults.get("held_out_bundle"):
        finish_args.append(f"--head={project_dir(root)}")
    if extra_prefixes:
        recorded_raw = defaults.get("allowed_prefixes")
        if isinstance(recorded_raw, list) and recorded_raw:
            recorded = [p for p in recorded_raw if isinstance(p, str)]
        else:
            recorded = list(cli._allowed_prefixes([], defaults.get("config")))
        combined = list(dict.fromkeys([*recorded, *extra_prefixes]))
        cli._allowed_prefixes(combined, None)
        finish_args.extend(f"--allowed-prefix={p}" for p in combined)
    try:
        rc, body = _run_json(
            _command(root, mission, "finish", *finish_args),
            timeout=timeout,
        )
    except ValueError as exc:
        msg = redact_text(str(exc))
        return 422, {"error": msg, "gates": {}, "blockers": [msg], "outside_paths": [], "protected_paths": []}
    raw_gates = body.get("gate_results") if isinstance(body.get("gate_results"), dict) else {}
    short_body, gates = _short_finish_result(body, raw_gates)
    if rc != 0:
        blockers, outside_paths, protected_paths = _finish_blockers(gates)
        msg = body.get("message") or (blockers[0] if blockers else "One or more finish gates did not pass.")
        return 422, {
            "error": redact_text(str(msg)),
            "gates": gates,
            "blockers": blockers,
            "outside_paths": outside_paths,
            "protected_paths": protected_paths,
        }
    try:
        _stop_lead(root, mission)
    except ActionError:
        pass
    return 200, {"ok": True, "gates": gates, "result": short_body}


def _wrap_action(fn: Callable[[Path, dict], tuple[int, dict]]) -> Callable[[Path, dict], tuple[int, dict]]:
    def wrapped(root: Path, data: dict) -> tuple[int, dict]:
        try:
            return fn(root, data)
        except ActionError as exc:
            return exc.status, exc.body
        except (ValueError, OSError, RuntimeError, KeyError, TypeError, AttributeError) as exc:
            return 400, {"error": redact_text(str(exc))}

    return wrapped


ACTIONS: dict[str, Callable[[Path, dict], tuple[int, dict]]] = {
    "/api/start": _start_action,
    "/api/approve": _wrap_action(_approve_action),
    "/api/request-changes": _wrap_action(_request_changes_action),
    "/api/resolve": _wrap_action(_resolve_action),
    "/api/reap": _wrap_action(_reap_action),
    "/api/finish": _wrap_action(_finish_action),
}
