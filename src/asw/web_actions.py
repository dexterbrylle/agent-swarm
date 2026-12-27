"""Dashboard mutations, shared projection helpers, and launch-option discovery."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Mapping

from asw import cli, resources, spawn, web_lead
from asw.evidence import claim_key, replayed_claims
from asw.logfilter import start_filtered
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
    _lead_identity,
    _lead_running,
    _read_lead_json,
    _start_collector,
    ensure_collectors,
    lead_options,
)

_BUDGET_KEYS = ("max_spawns", "max_usd", "max_tokens", "max_waves", "wall_timeout_s")
_REVISION_RE = re.compile(r"^(.+)-r([2-9]|[1-9]\d+)$")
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


def project_dir(root: Path) -> Path:
    """The repository the dashboard is anchored to, never the server's working directory."""
    root = Path(root)
    return cli.git_toplevel(root.parent) or root.parent.resolve()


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


def _role_item_rows(checklist_rows: list[dict[str, Any]], role: str, claim_ids: set[str]) -> list[dict[str, Any]]:
    return [row for row in checklist_rows if row["id"] == role or (row["claim_id"] and row["claim_id"] in claim_ids)]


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


def _completed_settlement(
    role: str,
    ctx: dict[str, Any],
    item_rows: list[dict[str, Any]],
    replayed: set[str],
    branch_status: dict | None,
) -> tuple[bool, bool, str | None]:
    """Return ``(settled, approved, settle_ts)`` for a completed worker."""
    complete_ev = ctx["complete_ev"]
    completion_seq = complete_ev.seq if complete_ev else 0
    settle_ts = complete_ev.timestamp if complete_ev else ctx["spawned_at"]
    decisions_after = [
        ev for ev in ctx["rev"]
        if ev.event_type is EventType.DECISION and ev.seq > completion_seq
        and isinstance(ev.payload, dict)
        and ev.payload.get("result") in ("approved", "changes_requested")
    ]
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
    branch_ok = branch_status is None or branch_status["merged"]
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


def abort_launch(root: Path, mission: str, reason: str) -> None:
    """Abort a mission in the ledger and record the aborted decision."""
    _run(_command(root, mission, "reap", "--abort", f"--reason={reason}"))
    _run(_command(
        root, mission, "decide",
        "--role=lead", "--what=mission aborted", f"--why={reason}",
        "--evidence=", "--result=aborted",
    ))


def _command_redacted(cmd: str, raw_cmd: str | None, clean: Callable[[Any], str]) -> bool:
    if REDACTED_SECRET in cmd or cli.HELD_OUT_PLACEHOLDER in cmd:
        return True
    if raw_cmd is not None:
        displayed = clean(raw_cmd)
        if displayed != raw_cmd and cmd == displayed:
            return True
    return False


def _verify_timeout(state: Any) -> float:
    raw = state.defaults.get("g3_timeout")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw) and raw > 0:
        g3 = max(120.0, float(raw))
    else:
        g3 = 120.0
    return g3 + 60.0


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
    return [sys.executable, "-m", "asw.cli", command, "--squad-dir", str(root), "--mission-id", mission, *args]


def _run_process(argv: list[str], timeout: float = 60) -> tuple[int, str, str]:
    label = argv[3] if len(argv) > 3 else (argv[0] if argv else "command")
    cwd = None
    if "--squad-dir" in argv:
        try:
            cwd = project_dir(Path(argv[argv.index("--squad-dir") + 1]))
        except (IndexError, OSError, ValueError):
            cwd = None
    proc = subprocess.Popen(
        argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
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
    label = argv[3] if len(argv) > 3 else (argv[0] if argv else "command")
    code, out, _err = _run_process(argv, timeout=timeout)
    if code:
        try:
            reason = json.loads(out)["message"]
        except (KeyError, ValueError, TypeError):
            reason = f"asw {label} failed. Check asw status and asw doctor."
        raise ValueError(redact_text(str(reason)))


def _run_json(argv: list[str], timeout: float = 60) -> tuple[int, dict[str, Any]]:
    label = argv[3] if len(argv) > 3 else (argv[0] if argv else "command")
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


def _launch_wave(root: Path, data: Mapping[str, Any]) -> dict:
    base = project_dir(root)
    objective, done, test, held_out, budget_flags = _common_start_inputs(data)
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
    start_args = [f"--done={done}", "--playbook", "implement" if writing else "investigate", *checks]
    if test is not None:
        start_args += [f"--test={test}"]
    for path in held_out:
        start_args += [f"--held-out={path}"]
    start_args += budget_flags
    start_args += ["--", objective]
    _run(_command(root, mission, "start", *start_args))
    errors, launched = [], 0
    for role, args in commands:
        try:
            _run(_command(root, mission, "spawn", *args))
            launched += 1
            # Collectors survive closing the page or stopping the dashboard.
            _start_collector(root, mission, role)
        except (ValueError, OSError) as exc:
            errors.append(f"{role}: {redact_text(str(exc))}")
    if not launched:
        try:
            _run(_command(root, mission, "reap", "--abort", "--reason=Every worker failed to start."))
        except (ValueError, OSError) as exc:
            raise ActionError(
                f"Every worker failed to start, and rollback failed: {redact_text(str(exc))}",
                status=400, errors=errors,
            ) from exc
        raise ActionError("Every worker failed to start.", status=400, errors=errors)
    return {"mission": mission, "errors": errors}


def _launch_lead(root: Path, data: Mapping[str, Any]) -> dict:
    try:
        return web_lead._launch_lead(
            root,
            data,
            common=_common_start_inputs(data),
            field_fn=_field,
            refuse_secret_fn=refuse_secret,
            command_fn=_command,
            run_fn=_run,
            abort_fn=abort_launch,
            start_filtered_fn=start_filtered,
        )
    except RuntimeError as exc:
        raise ActionError(str(exc), status=400, errors=[redact_text(str(exc))]) from exc


def launch(root: Path | str, data: dict) -> dict:
    """Validate the entire team before start. Pass only explicit native CLI options."""
    if not isinstance(data, Mapping):
        raise ValueError("Invalid launch plan.")
    mode = data.get("mode", "wave")
    if mode == "wave":
        return _launch_wave(Path(root), data)
    if mode == "lead":
        return _launch_lead(Path(root), data)
    raise ValueError("Unknown launch mode.")


# --- POST action handlers ---------------------------------------------------


def _start_action(root: Path, data: dict) -> tuple[int, dict]:
    try:
        return 201, launch(root, data)
    except ActionError as exc:
        return exc.status, exc.body
    except (ValueError, OSError, RuntimeError, KeyError, TypeError, AttributeError) as exc:
        return 400, {"error": redact_text(str(exc))}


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
    replayed = replayed_claims(events)
    ctx = _worker_context(mission, state, events, role)
    if ctx["raw_state"] != "COMPLETED":
        raise ActionError(f"Worker {role} is not completed.", status=409)
    checklist_rows = _checklist_rows(state)
    item_rows = _role_item_rows(checklist_rows, role, ctx["claim_ids"])
    project = project_dir(root)
    base_sha = state.defaults.get("base_sha") if isinstance(state.defaults.get("base_sha"), str) else None
    branch_status = _branch_status(project, base_sha, state.workers[role], clean)
    settled, approved, _ = _completed_settlement(role, ctx, item_rows, replayed, branch_status)
    if settled:
        msg = f"Worker {role} is already approved." if approved else f"Worker {role} is already settled."
        raise ActionError(msg, status=409)
    if expected_launch != ctx["launch"]:
        raise ActionError("Worker launch changed; refresh and try again.", status=409)
    head_sha = branch_status["head_sha"] if branch_status is not None else None
    if expected_head_sha != head_sha:
        raise ActionError("Worker branch changed; refresh and try again.", status=409)

    worker_claims = {cid: (key, claim) for key, cid, claim in ctx["claims"]}
    normalized_commands: dict[str, str] = {}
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
        normalized_commands[cid] = cmd

    skipped_claims: list[str] = []
    for key, cid, claim in ctx["claims"]:
        if claim.verdict.value != "VERIFIED" or key in replayed:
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

    redacted_failed: list[dict[str, str]] = []
    for cid in sorted(normalized_commands):
        cmd = normalized_commands[cid]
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
    if redacted_failed:
        return 422, {
            "error": "A displayed command was changed by redaction and needs a manual replay.",
            "failed_claims": redacted_failed,
        }

    raw_branch = ctx["details"].get("branch")
    branch_ref = _branch_ref(raw_branch)
    needs_merge = branch_status is not None and not branch_status["merged"]
    if needs_merge:
        if branch_ref is None or head_sha is None:
            raise ActionError("The recorded worker branch is missing or invalid.", status=409)
        if cli.git_toplevel(project) is None:
            raise ActionError("This project is not a Git repository.", status=409)
        if branch_status["dirty"]:
            raise ActionError(f"Worker worktree for {role} has uncommitted changes.", status=409)
        target_branch = _target_branch(project)
        if target_branch is None:
            raise ActionError("Cannot merge into a detached HEAD. Check out a branch first.", status=409)
        target_ref = f"refs/heads/{target_branch}"
        if _git_in_progress(project):
            raise ActionError(
                "A merge, rebase, or cherry-pick is already in progress in the repository.",
                status=409,
            )
        merge_base = _git_text(project, "merge-base", target_ref, branch_ref)
        if not merge_base:
            raise ActionError("Cannot find a common ancestor for this worker branch.", status=409)
        merge_files = {
            path for path in (_git_text(project, "diff", "--name-only", "-z", f"{merge_base}...{branch_ref}", "--") or "").split("\0")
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

    verified_ids: list[str] = []
    if normalized_commands:
        timeout = _verify_timeout(state)
        claim_timeout = max(120.0, timeout - 60.0)
        claim_ids_sorted = sorted(normalized_commands)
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
            if any(marker in message.lower() for marker in ("claim changed", "checkout changed", "worker changed")):
                raise ActionError(message, status=409) from exc
            return 422, {
                "error": message,
                "failed_claims": [{"id": cid, "reason": message} for cid in claim_ids_sorted],
            }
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
        verified_ids = claim_ids_sorted

    # Re-check staleness after replay before mutating the checked-out branch.
    events = store.events(mission)
    state = cli._known_state(mission, events)
    _require_active(events, state, mission)
    ctx_after = _worker_context(mission, state, events, role)
    if ctx_after["launch"] != expected_launch:
        raise ActionError("Worker was relaunched during verification; refresh and try again.", status=409)
    branch_status_after = _branch_status(project, base_sha, state.workers[role], clean)
    needs_merge = branch_status_after is not None and not branch_status_after["merged"]
    if needs_merge:
        if branch_ref is None:
            raise ActionError("The recorded worker branch is missing or invalid.", status=409)
        head_after = branch_status_after["head_sha"]
        if head_after != head_sha:
            raise ActionError("Worker branch changed during verification; refresh and try again.", status=409)
        if branch_status_after["dirty"]:
            raise ActionError(f"Worker worktree for {role} has uncommitted changes.", status=409)
        if _target_branch(project) is None:
            raise ActionError("Cannot merge into a detached HEAD. Check out a branch first.", status=409)
        if _git_in_progress(project):
            raise ActionError(
                "A merge, rebase, or cherry-pick is already in progress in the repository.",
                status=409,
            )

    merged_sha: str | None = None
    if needs_merge and branch_ref is not None:
        merge_proc = _git_proc(project, "merge", "--no-edit", branch_ref)
        if merge_proc is None or merge_proc.returncode != 0:
            # Only abort when this request started a merge (we checked _git_in_progress right above).
            conflicts: list[str] = []
            if _git_path_exists(project, "MERGE_HEAD"):
                conflicts = [
                    path for path in (_git_text(project, "diff", "--name-only", "--diff-filter=U", "-z") or "").split("\0")
                    if path
                ]
                _git_proc(project, "merge", "--abort")
            if conflicts:
                return 409, {"error": "Merge conflict; the merge was aborted.", "conflicts": conflicts}
            detail = ""
            if merge_proc is not None:
                detail = redact_text((merge_proc.stderr or merge_proc.stdout or "").strip())
            return 409, {
                "error": detail or "Merge failed; no commit was created.",
                "conflicts": [],
            }
        merged_sha = _git_text(project, "rev-parse", "HEAD")

    parts = []
    if merged_sha:
        parts.append(f"merge {merged_sha}")
    if verified_ids:
        parts.append(f"replayed claims: {', '.join(verified_ids)}")
    evidence_text = "; ".join(parts) if parts else "approved in dashboard"

    # Resolve unresolved checklist items for this worker and any earlier revisions it supersedes.
    events = store.events(mission)
    state = cli._known_state(mission, events)
    checklist_rows = _checklist_rows(state)
    target_roles = [role, *_revision_ancestors(events, role)]
    item_ids: list[str] = []
    seen_items: set[str] = set()
    for target_role in target_roles:
        if target_role not in state.workers:
            continue
        tctx = _worker_context(mission, state, events, target_role)
        for row in _role_item_rows(checklist_rows, target_role, tctx["claim_ids"]):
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
    settled, _, _ = _completed_settlement(role, ctx, item_rows, replayed, branch_status)
    if settled:
        raise ActionError(f"Worker {role} is already settled.", status=409)
    if expected_launch != ctx["launch"]:
        raise ActionError("Worker launch changed; refresh and try again.", status=409)

    details = ctx["details"]
    provider = provider_override or details.get("provider_family") or details.get("provider")
    model = details.get("model")
    profile = profile_override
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
            raise ActionError("The recorded worker branch no longer exists.", status=409)
    if profile and provider:
        option = next((opt for opt in options if opt["profile"] == profile and opt["provider"] == provider), None)
        if option is not None:
            if not option["installed"]:
                raise ValueError(f"Check the configuration and installed CLI for {profile}.")
            if branch_ref is not None and not option["can_write"]:
                raise ValueError(option["write_error"] or f"Write access is unavailable for {profile}.")

    new_role = _next_revision_role(state, role)
    original_task = next((row["item"] for row in item_rows if row["id"] == role), None) or f"Revise {role}"
    revision_task = f"{original_task}\n\nRequested changes (from review of {role}):\n{feedback}"

    _run(_command(
        root, mission, "decide",
        f"--role={role}", "--what=changes requested", f"--why={feedback}",
        f"--evidence={new_role}", "--result=changes_requested",
    ))

    spawn_flags = ["--dispatch", "headless"]
    if profile:
        spawn_flags.append(f"--role-profile={profile}")
    if provider:
        spawn_flags.append(f"--provider={provider}")
    if branch_ref is not None:
        spawn_flags += ["--write", f"--from={branch_ref}"]
    _run(_command(root, mission, "spawn", *spawn_flags, "--", new_role, revision_task))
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


def _finish_action(root: Path, data: dict) -> tuple[int, dict]:
    mission = validate_mission_id(_field(data, "mission"))
    _, events, state = _load_mission(root, mission)
    _require_active(events, state, mission)
    timeout = _verify_timeout(state)
    defaults = state.defaults if isinstance(state.defaults, dict) else {}
    finish_args = (f"--head={project_dir(root)}",) if (defaults.get("g3_cmd") or defaults.get("held_out_bundle")) else ()
    try:
        rc, body = _run_json(
            _command(root, mission, "finish", *finish_args),
            timeout=timeout,
        )
    except ValueError as exc:
        return 422, {"error": redact_text(str(exc)), "gates": {}}
    raw_gates = body.get("gate_results") if isinstance(body.get("gate_results"), dict) else {}
    short_body, gates = _short_finish_result(body, raw_gates)
    if rc != 0:
        msg = body.get("message") or "One or more finish gates did not pass."
        return 422, {"error": redact_text(str(msg)), "gates": gates}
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
