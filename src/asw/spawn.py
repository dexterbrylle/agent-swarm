"""Write-ahead worker launcher, budgets, watchdogs, and live-process checks (stdlib only).

I2: ``WORKER_SPAWNING`` is committed before any process exists, so no worker can run
without a ledger row.
I9: spawn budgets are checked under the same write lock as that commit; ``wait_worker``
enforces the wall and no-output timeouts. The timeouts act only while something is
waiting: there is no background supervisor.
"""

from __future__ import annotations

import dataclasses
import json
import math
import os
import re
import signal
import stat
import subprocess
import sys
import time
import uuid
import weakref
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterable

from asw import herdr
from asw.fsutil import ledger_path, open_private_exclusive, private_mkdir, remove_tree, write_private_text
from asw.logfilter import filter_command, sanitized_tail, start_filtered, terminal_log_command
from asw.policy import (
    EnvPolicy,
    HarnessGuardArtifact,
    PI_READ_ONLY_TOOLS,
    PI_TOOLS,
    WorkerPolicy,
    build_isolated_env,
    compile_harness_guard,
    pi_tool_names,
    streams_output,
    system_helper_env,
    terminal_command,
    worker_env,
)
from asw.redact import (
    redact_data,
    redact_screen,
    redact_text,
    refuse_secret,
    refuse_secret_command,
    sensitive_env_values,
)
from asw.schema import (
    BudgetConfig,
    ClaimRecord,
    EnforcementGrade,
    EventType,
    EvidenceRecord,
    LedgerEvent,
    MissionState,
    WORKER_RESULT_JSON_SCHEMA,
    WorkerResult,
    WorkerRunState,
)
from asw.store import (
    BEFORE_MOVE_SUFFIX,
    LedgerStore,
    Transaction,
    active_workers,
    effective_spend,
    fold_events,
    one_line,
    validate_mission_id,
    validate_role,
)


DISPATCH_MODES = ("headless", "herdr-core")


class BudgetExceededError(RuntimeError):
    pass


class PremiseStopError(RuntimeError):
    """Attack the Premise: the same approach has failed too often to retry."""


class SimulatedCrashBeforeExec(RuntimeError):
    pass


@dataclass
class SpawnRecord:
    mission_id: str
    role: str
    spawn_token: str
    harness: str
    provider_family: str
    pid: int
    pgid: int
    command: tuple[str, ...]
    log_path: Path
    prompt_path: Path
    terminal_id: str | None = None
    dispatch_mode: str = "headless"  # in herdr-core mode pid and pgid are 0 when unknown
    streams_output: bool = True  # False: the harness is silent until it ends, so no stall check
    pid_start: str | None = None  # the leader's start time recorded at launch; a recycled pid differs
    effort: str | None = None  # the effort passed to the CLI; None under command_override


@dataclass
class WaitOutcome:
    role: str
    exit_code: int | None
    timed_out: bool
    stalled: bool
    elapsed_s: float
    log_path: Path
    ownership_unknown: bool = False
    budget_reason: str | None = None


# Children of this process, kept so that exited ones can be reaped (a zombie looks alive).
_CHILDREN: dict[int, subprocess.Popen] = {}
_CHILD_STARTS: weakref.WeakKeyDictionary[subprocess.Popen, str] = weakref.WeakKeyDictionary()


# --- ledger views -----------------------------------------------------------


def mission_state(events: list[LedgerEvent]) -> MissionState:
    """``fold_events`` plus the budget overrides recorded by ``MISSION_PLAN`` events."""
    state = fold_events(events)
    for event in sorted(events, key=lambda e: e.seq):
        if event.event_type is EventType.MISSION_PLAN and event.payload.get("budget"):
            state.budget = dataclasses.replace(state.budget, **event.payload["budget"])
    return state


def validate_budget(overrides: dict[str, Any]) -> dict[str, Any]:
    known = {field.name for field in dataclasses.fields(BudgetConfig)}
    for name, value in overrides.items():
        if name not in known:
            raise ValueError(f"Unknown budget field: {name}")
        kinds = (int, float) if name == "max_usd" else (int,)
        if isinstance(value, bool) or not isinstance(value, kinds) or not math.isfinite(value) or value <= 0:
            raise ValueError(f"Budget {name} must be a positive finite number, got {value!r}")
    return overrides


def recorded_processes(events: Iterable[LedgerEvent]) -> list[dict[str, Any]]:
    """Every process ever launched, including earlier attempts the fold no longer holds."""
    return [
        {
            "role": event.role,
            "pid": event.payload["pid"],
            "pgid": event.payload.get("pgid", event.payload["pid"]),
            "pid_start": event.payload.get("pid_start"),
            "spawn_token": event.payload.get("spawn_token"),
            "log_path": event.payload.get("log_path"),
        }
        for event in events
        if event.event_type is EventType.WORKER_RUNNING and event.payload.get("pid")
    ]


def uses_herdr(events: Iterable[LedgerEvent], role: str | None = None) -> bool:
    """True if any attempt (of ``role``) was dispatched to a herdr-core terminal."""
    return any(
        e.event_type is EventType.WORKER_SPAWNING
        and e.payload.get("dispatch_mode") == "herdr-core"
        and (role is None or e.role == role)
        for e in events
    )


def _spend(events: Iterable[LedgerEvent]) -> tuple[float, int]:
    """Total host-observed ``(cost_usd, tokens)``: the rule ``fold_events`` and ``asw audit`` also use.

    A failed worker (timeout, stall, no parseable result) can have spent too: ``asw collect``
    and ``asw collect --fail`` record what its CLI output showed on the ``WORKER_FAIL`` event.
    Each launch counts once (see ``effective_spend_by_launch``); retries are separate launches.
    """
    return effective_spend(events)


# --- processes --------------------------------------------------------------


def _reap_child(pid: int) -> None:
    if child := _CHILDREN.get(pid):
        child.poll()


def is_pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:  # 0 and negatives address whole groups
        return False
    _reap_child(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def is_group_alive(pgid: int) -> bool:
    if not isinstance(pgid, int) or pgid <= 1:
        return False
    _reap_child(pgid)
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _process_info(pid: int) -> tuple[str, str] | None:
    """``(state, start time)`` from ps, or None when the pid is gone or ps fails."""
    try:
        done = subprocess.run(
            ["ps", "-o", "stat=", "-o", "lstart=", "-p", str(pid)],
            capture_output=True, text=True, timeout=5, env=system_helper_env(extra={"LC_ALL": "C"}),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    parts = done.stdout.split(None, 1)
    return (parts[0], parts[1].strip()) if done.returncode == 0 and len(parts) == 2 else None


class _UnknownOwner(RuntimeError):
    """The group may still be live, but signalling it would be unsafe."""


class GroupOwnership(str, Enum):
    OWNED = "owned"
    FOREIGN = "foreign"
    UNKNOWN = "unknown"


def _group_member_pids(pgid: int) -> list[int] | None:
    try:
        done = subprocess.run(["ps", "-A", "-o", "pid=", "-o", "pgid="], capture_output=True, text=True, timeout=5,
                              env=system_helper_env(extra={"LC_ALL": "C"}))
        if done.returncode != 0:
            return None
        members = []
        for line in done.stdout.splitlines():
            parts = line.split()
            if len(parts) == 2 and int(parts[1]) == pgid:
                members.append(int(parts[0]))
        return members
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _member_env(pid: int) -> tuple[bool, str]:
    try:
        if sys.platform.startswith("linux"):
            text = Path(f"/proc/{pid}/environ").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
            return True, text
        done = subprocess.run(["ps", "-E", "-ww", "-o", "command=", "-p", str(pid)], capture_output=True,
                              text=True, errors="replace", timeout=5, env=system_helper_env(extra={"LC_ALL": "C"}))
        if done.returncode != 0:
            return False, ""
        text = done.stdout
        return " PATH=" in f" {text}", text
    except (OSError, subprocess.SubprocessError):
        return False, ""


def _spawn_tokens_in(text: str) -> list[str]:
    return re.findall(r"(?:^|\s)ASW_SPAWN_TOKEN=([^\s]*)", text)


def _members_ownership(pgid: int, token: str | None, *, leader_pid: int | None, leader_alive: bool) -> GroupOwnership:
    if not is_group_alive(pgid):
        return GroupOwnership.FOREIGN
    members = _group_member_pids(pgid)
    if members is None:
        return GroupOwnership.UNKNOWN  # failed inspection
    if not members:
        return GroupOwnership.FOREIGN  # the group disappeared during the lookup
    saw_other, leader_lacks, live_member = False, False, False
    for member in members:
        info = _process_info(member)
        if info is not None and info[0].startswith("Z"):
            continue  # a zombie is not a live member
        if info is None and not is_pid_alive(member):
            continue
        live_member = True
        readable, text = _member_env(member)
        if not readable:
            continue
        tokens = _spawn_tokens_in(text)
        if token is not None and token in tokens:
            return GroupOwnership.OWNED
        if token is not None and any(value and value != token for value in tokens):
            saw_other = True
        if leader_alive and member == leader_pid and token is not None and token not in tokens:
            leader_lacks = True
    if not live_member:
        return GroupOwnership.FOREIGN  # only zombies remain in the group
    if saw_other or leader_lacks:
        return GroupOwnership.FOREIGN
    return GroupOwnership.FOREIGN if not is_group_alive(pgid) else GroupOwnership.UNKNOWN


def group_ownership(pid: int, pgid: int, pid_start: str | None, token: str | None = None) -> GroupOwnership:
    """Owned, foreign, or unknown; unknown and no-group-leader are never signalled."""
    pid_start = pid_start or None
    token = token or None
    if not is_group_alive(pgid):
        return GroupOwnership.FOREIGN
    if pid != pgid:
        return GroupOwnership.UNKNOWN
    if is_pid_alive(pid):
        info = _process_info(pid)
        if info is not None and info[0].startswith("Z"):
            pass  # the leader is a zombie; any live member still decides below
        elif info is not None:
            start = info[1]
            if pid_start is not None and start != pid_start:
                return GroupOwnership.FOREIGN
            try:
                if os.getpgid(pid) != pgid:
                    return GroupOwnership.FOREIGN
            except ProcessLookupError:  # the leader exited during ps; children may remain
                pass
            except OSError:
                return GroupOwnership.UNKNOWN
            else:
                if pid_start is not None:
                    return GroupOwnership.OWNED
                if token is None:
                    return GroupOwnership.UNKNOWN  # an old row with neither start time nor token
                return _members_ownership(pgid, token, leader_pid=pid, leader_alive=True)
        else:
            if not is_pid_alive(pid):
                pass  # exited during the lookup
            elif pid_start is None:
                if token is None:
                    return GroupOwnership.UNKNOWN  # an old row with neither start time nor token
                return GroupOwnership.UNKNOWN  # inspection failed
            else:
                child = _CHILDREN.get(pid)
                if child is not None and child.poll() is None and _CHILD_STARTS.get(child) == pid_start:
                    return GroupOwnership.OWNED
                return GroupOwnership.UNKNOWN
    if pid_start is None and token is None:
        return GroupOwnership.UNKNOWN
    return _members_ownership(pgid, token, leader_pid=None, leader_alive=False)


def worker_exited(details: dict[str, Any]) -> bool:
    """True when the recorded worker process is gone, a zombie, or a recycled PID.

    Herdr workers require a recorded process identity for this read-only check.
    """
    pid = details.get("pid")
    pid_start = details.get("pid_start") or None
    if not isinstance(pid, int) or pid <= 0:
        return False
    if details.get("dispatch_mode") == "herdr-core" and pid_start is None:
        return False
    info = _process_info(pid)
    if info is not None:
        return info[0].startswith("Z") or (pid_start is not None and info[1] != pid_start)
    return not is_pid_alive(pid)


def owns_group(pid: int, pgid: int, pid_start: str | None, token: str | None = None) -> bool:
    """True only while the group is provably ours; unknown identity raises rather than signalling."""
    state = group_ownership(pid, pgid, pid_start, token)
    if state is GroupOwnership.OWNED:
        return True
    if state is GroupOwnership.FOREIGN:
        return False
    if pid != pgid:
        raise _UnknownOwner(
            f"PID {pid} is not the recorded group leader for {pgid}; cannot confirm identity of "
            f"process group {pgid}; inspect and end it by hand")
    raise _UnknownOwner(f"Cannot confirm identity of process group {pgid}; inspect and end it by hand")


def live_processes(events: list[LedgerEvent], role: str | None = None) -> list[dict[str, Any]]:
    """The recorded processes (of ``role``) whose groups still run, or may: an unknown owner counts."""
    live = []
    for process in recorded_processes(events):
        if role in (None, process["role"]):
            try:
                if owns_group(process["pid"], process["pgid"], process["pid_start"], process["spawn_token"]):
                    live.append(process)
            except _UnknownOwner:
                live.append(process)
    return live


def end_processes(events: list[LedgerEvent], role: str | None = None) -> None:
    """Kill every process group these launches left, then report any that failed or are unknown."""
    errors: list[str] = []

    def record(message: str) -> None:
        if message not in errors:
            errors.append(message)

    for process in recorded_processes(events):
        if role not in (None, process["role"]):
            continue
        identity = (process["pid"], process["pgid"], process["pid_start"], process["spawn_token"])
        try:
            owned = owns_group(*identity)
        except _UnknownOwner as exc:
            record(str(exc))
            continue
        if not owned:
            continue
        try:
            kill_process_group(process["pgid"])
        except (OSError, ValueError, RuntimeError) as exc:
            record(redact_text(str(exc)))
            continue
        try:
            survived = owns_group(*identity)
        except _UnknownOwner as exc:
            record(str(exc))
            continue
        if survived:
            record(f"Process group {process['pgid']} survived SIGKILL; not reaped")
    if errors:
        raise RuntimeError("; ".join(errors))


def _signal_group(pgid: int, signum: int) -> bool:
    try:
        os.killpg(pgid, signum)
    except ProcessLookupError:
        return False
    except PermissionError:  # macOS reports this for a group holding only zombies
        pass
    return True


def _wait_group_gone(pgid: int, timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while is_group_alive(pgid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)
    return True


def kill_process_group(pgid: int, grace_s: float = 0.5) -> None:
    """SIGTERM the group, then SIGKILL whatever is left after ``grace_s``."""
    if not isinstance(pgid, int) or pgid <= 1 or pgid == os.getpgrp():
        raise ValueError(f"Refusing to signal process group {pgid!r}")
    if not _signal_group(pgid, signal.SIGTERM) or _wait_group_gone(pgid, grace_s):
        return
    if _signal_group(pgid, signal.SIGKILL):
        _wait_group_gone(pgid, 2.0)


# --- budgets ----------------------------------------------------------------


def check_budgets_before_spawn(
    state: MissionState,
    role: str,
    *,
    gate: str | None = None,
    spent_usd: float | None = None,
    spent_tokens: int | None = None,
) -> None:
    """Raise if one more spawn of ``role`` is not allowed.

    Without ``gate`` every failure of the role counts, whatever its wording, so that
    slightly different error messages cannot dodge the premise stop. With ``gate``,
    only reasons equal to it or starting ``"<gate>:"`` count.

    ``spent_*`` override the totals in ``state``, which keep only each role's latest
    completion.
    """
    budget = state.budget
    workers = state.workers.values()
    if spent_usd is None:
        spent_usd = sum(float(w.get("cost_usd") or 0.0) for w in workers)
    if spent_tokens is None:
        spent_tokens = sum(int(w.get("tokens_used") or 0) for w in workers)
    if state.spawns_used >= budget.max_spawns:
        raise BudgetExceededError(f"max_spawns reached: {state.spawns_used}/{budget.max_spawns}")
    if state.wave > budget.max_waves:
        raise BudgetExceededError(f"max_waves exceeded: wave {state.wave}/{budget.max_waves}")
    if spent_usd >= budget.max_usd:
        raise BudgetExceededError(f"max_usd reached: {spent_usd:.4f}/{budget.max_usd}")
    if spent_tokens >= budget.max_tokens:
        raise BudgetExceededError(f"max_tokens reached: {spent_tokens}/{budget.max_tokens}")

    reasons = state.workers.get(role, {}).get("fail_reasons", [])
    if gate is not None:
        reasons = [r for r in reasons if r == gate or r.startswith(f"{gate}:")]
    if len(reasons) >= budget.max_retries_per_role:
        raise PremiseStopError(
            f"PREMISE_STOP: {role} failed {len(reasons)} times"
            f"{f' on gate {gate}' if gate else ''}. Attack the Premise before retrying."
        )


# --- spawn ------------------------------------------------------------------


_EFFORT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
STDIN_PROMPT_HARNESSES = ("codex", "pi")  # read the brief from stdin: zero .agent-swarm access for the worker
SCHEMA_FILE = "result_schema.json"


def codex_output_path_for(log_path: Path) -> Path:
    """Where ``codex exec -o`` leaves the final message for the worker that logs to ``log_path``."""
    return log_path.with_name(f"{log_path.stem}.last-message.json")


def terminal_log_path_for(log_path: Path) -> Path:
    """Where a herdr-core terminal command records sanitized PTY output while the worker runs."""
    return log_path.with_name(f"{log_path.stem}.terminal.log")


def codex_capture_path_for(log_path: Path) -> Path:
    """The path ``codex exec -o`` is given: a FIFO the output filter reads, alone in a directory of its own."""
    return log_path.with_name(f"{log_path.stem}.capture") / "last-message"


def _capture_processes(
    events: Iterable[LedgerEvent], role: str, log_path: Path, spawn_token: Any = None
) -> list[dict[str, Any]]:
    log = str(Path(log_path))
    return [process for process in recorded_processes(events)
            if process["role"] == role and process.get("log_path") == log
            and (spawn_token is None or process.get("spawn_token") == spawn_token)]


def discard_capture(
    log_path: Path, processes: Iterable[dict[str, Any]] = (), *, ended: bool = False
) -> bool:
    """Delete one launch's raw capture, and only once its process group is confirmed gone.

    A launch with no recorded process is kept unless a terminal lifecycle event recorded it as ended.
    """
    processes = list(processes)
    if not processes and not ended:
        return False
    for process in processes:
        pid = process.get("pid")
        pgid = process.get("pgid", pid)
        if not isinstance(pgid, int) or pgid <= 1:
            return False
        try:
            if owns_group(pid, pgid, process.get("pid_start"), process.get("spawn_token")):
                return False
        except (_UnknownOwner, OSError, ValueError):
            return False
    return remove_tree(codex_capture_path_for(Path(log_path)).parent)


def _ended_launch_tokens(events: Iterable[LedgerEvent]) -> set[tuple[str | None, Any]]:
    """``(role, spawn_token)`` pairs that recorded a terminal lifecycle event."""
    ended: set[tuple[str | None, Any]] = set()
    current: dict[str | None, Any] = {}
    for event in sorted(events, key=lambda e: e.seq):
        payload = event.payload if isinstance(event.payload, dict) else {}
        token = payload.get("spawn_token")
        if event.event_type is EventType.WORKER_SPAWNING:
            current[event.role] = token
        elif event.event_type is EventType.WORKER_RUNNING:
            if token is not None:
                current[event.role] = token
        elif event.event_type in (EventType.WORKER_COMPLETE, EventType.WORKER_FAIL, EventType.WORKER_REAP):
            ended.add((event.role, token if token is not None else current.get(event.role)))
    return ended


def discard_launch_capture(
    events: Iterable[LedgerEvent], role: str, log_path: Path, *, spawn_token: Any = None
) -> bool:
    """The one raw-capture cleanup for a launch found in ``events``."""
    events = list(events)
    processes = _capture_processes(events, role, log_path, spawn_token)
    ended = (role, spawn_token) in _ended_launch_tokens(events)
    return discard_capture(log_path, processes, ended=ended)


def discard_captures(events: Iterable[LedgerEvent], role: str | None = None) -> bool:
    """Discard every recorded launch capture (of ``role``) whose group is gone; False if one remains."""
    events = list(events)
    seen: set[tuple[str, str, Any]] = set()
    discarded = True
    for event in events:
        log = event.payload.get("log_path")
        if event.event_type is not EventType.WORKER_RUNNING or not log or role not in (None, event.role):
            continue
        token = event.payload.get("spawn_token")
        key = (event.role, str(log), token)
        if key in seen:
            continue
        seen.add(key)
        if not discard_launch_capture(events, event.role, Path(log), spawn_token=token):
            discarded = False
    return discarded


def write_result_schema(directory: Path) -> Path:
    """Write the strict worker-result JSON schema, read-only, under a spawn's guard directory."""
    text = json.dumps(WORKER_RESULT_JSON_SCHEMA, separators=(",", ":"))
    return write_private_text(Path(directory) / SCHEMA_FILE, text, mode=0o400)


def _effort_flags(harness: str, effort: str | None, role: str | None = None) -> list[str]:
    """The reasoning-effort flag of ``harness``, checked against each installed CLI's --help.

    ``claude --effort``, ``agy --effort``, ``pi --thinking`` and ``codex -c model_reasoning_effort=``.
    The CLI itself rejects a level it does not know.
    """
    if effort is None:
        return []
    if not isinstance(effort, str) or not _EFFORT.match(effort):
        raise ValueError(f"Invalid effort for {role or harness}: {effort!r}")
    return {
        "claude": ["--effort", effort],
        "agy": ["--effort", effort],
        "pi": ["--thinking", effort],
        "codex": ["-c", f"model_reasoning_effort={effort}"],
    }[harness]


def _model_flag(model: str | None) -> list[str]:
    """``--model`` for ``model``; "default" (or nothing) lets the CLI choose its own, so no flag."""
    return [] if (model or "").strip().lower() in ("", "default") else ["--model", model]


def model_effort_flags(harness: str, model: str | None, effort: str | None) -> list[str]:
    """The effort flags of ``harness`` followed by ``--model``, as ``spawn`` would pass them."""
    return [*_effort_flags(harness, effort), *_model_flag(model)]


def _pi_tool_flags(policy: WorkerPolicy) -> list[str]:
    """Pi's own tool allowlist, mapped from the policy's tool names, with MCP/skills/templates disabled."""
    if policy.harness != "pi":
        return []
    tools = pi_tool_names(policy.allowed_tools, read_only=policy.read_only)
    return [
        *(["--tools", ",".join(tools)] if tools else ["--no-tools"]),
        "--no-mcp", "--no-skills", "--no-prompt-templates",
    ]


def build_headless_command(
    policy: WorkerPolicy,
    guard: HarnessGuardArtifact,
    prompt_path: Path,
    *,
    schema_path: Path | None = None,
    codex_output_path: Path | None = None,
    briefs_dir: Path | None = None,
    prompt_text: str | None = None,
) -> list[str]:
    """The headless command for ``policy.harness``.

    The worker prints its ``WorkerResult`` as structured output and the host collects it:
    nothing is written under ``.agent-swarm``. ``codex`` and ``pi`` read the brief from stdin, so
    ``spawn_worker`` pipes ``prompt_path`` into them. ``claude`` reads it from ``briefs_dir``,
    given with ``--add-dir`` and ``--tools`` before non-variadic flags so neither can swallow the
    prompt. ``agy`` has no stdin prompt and ``-p`` takes the prompt as its value (so ``-p`` goes
    last, never before another flag); with ``prompt_text`` the brief is inlined and nothing under
    ``.agent-swarm`` is added to its workspace.
    """
    harness = policy.harness
    model_flag = _model_flag(policy.model)
    effort, pi_tools = _effort_flags(harness, policy.effort, policy.role), _pi_tool_flags(policy)
    instruction = f"Read and execute {prompt_path}"
    inline_schema = json.dumps(WORKER_RESULT_JSON_SCHEMA, separators=(",", ":"))
    add_dir = ["--add-dir", str(briefs_dir)] if briefs_dir is not None else []
    # claude and agy stream NDJSON while they work, so a long healthy run is never silent.
    if harness == "claude":
        tools = ",".join(dict.fromkeys(t for t in policy.allowed_tools if t != "StructuredOutput"))
        return ["claude", "-p", "--output-format", "stream-json", "--verbose", "--json-schema", inline_schema,
                *effort, *guard.cli_flags, *add_dir,
                "--tools", tools, "--strict-mcp-config", "--disable-slash-commands",
                *model_flag, instruction]
    if harness == "agy":
        return ["agy", "--output-format", "stream-json",
                "--json-schema", str(schema_path) if schema_path else inline_schema,
                *effort, *guard.cli_flags, *([] if prompt_text is not None else add_dir), *model_flag,
                "-p", prompt_text if prompt_text is not None else instruction]
    if harness == "codex":
        extra = ["--output-schema", str(schema_path)] if schema_path else []
        extra += ["-o", str(codex_output_path)] if codex_output_path else []
        # The brief arrives on stdin, so nobody can answer a prompt: never ask for approval on a write
        # domain, and let a fresh directory outside a trusted git repo run. Read-only stays sandboxed.
        headless = ["--skip-git-repo-check"]
        if not policy.read_only:
            headless += ["-c", 'approval_policy="never"']
        return ["codex", "exec", "--json", *headless, *effort, *guard.cli_flags, *model_flag, *extra, "-"]
    if harness == "pi":
        return ["pi", "-p", "--mode", "json", "--no-session", *effort, *guard.cli_flags, *pi_tools,
                *model_flag]
    raise ValueError(f"Unknown harness: {harness}")


# --- host-observed results and spend ----------------------------------------


def _reject_constant(name: str) -> None:
    raise ValueError(f"Non-finite number in worker output: {name}")


_OBJECT_START = re.compile(r"^[ \t]*\{", re.MULTILINE)
_FENCE = re.compile(r"^```[A-Za-z0-9_-]*\s*\n(.*?)\n```\s*$", re.DOTALL)
_RESULT_KEYS = ("role", "status", "summary")
_RESULT_SCHEMA_KEYS = frozenset(item.name for item in dataclasses.fields(WorkerResult))
_CLAIM_SCHEMA_KEYS = frozenset(item.name for item in dataclasses.fields(ClaimRecord))
_EVIDENCE_SCHEMA_KEYS = frozenset(item.name for item in dataclasses.fields(EvidenceRecord))


class _ResultDict(dict):
    """A result dict that remembers the unknown keys removed from what the worker wrote."""

    def __init__(self, *args: Any, dropped_keys: Iterable[str] = (), **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.dropped_keys = list(dropped_keys)


def strip_unknown_result_keys(data: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Drop keys outside the WorkerResult/ClaimRecord/EvidenceRecord contract; return their paths."""
    dropped: list[str] = []

    def keep(mapping: dict[str, Any], allowed: frozenset[str], path: str) -> dict[str, Any]:
        clean = {}
        for key, value in mapping.items():
            if key not in allowed:
                dropped.append(f"{path}{key}")
                continue
            clean[key] = value
        return clean

    clean = keep(data, _RESULT_SCHEMA_KEYS, "")
    claims = clean.get("claims")
    if isinstance(claims, list):
        cleaned_claims = []
        for index, claim in enumerate(claims):
            if not isinstance(claim, dict):
                cleaned_claims.append(claim)
                continue
            claim_path = f"claims[{index}]."
            clean_claim = keep(claim, _CLAIM_SCHEMA_KEYS, claim_path)
            evidence = clean_claim.get("evidence")
            if isinstance(evidence, dict):
                clean_claim["evidence"] = keep(evidence, _EVIDENCE_SCHEMA_KEYS, f"{claim_path}evidence.")
            cleaned_claims.append(clean_claim)
        clean["claims"] = cleaned_claims
    return clean, dropped


def _json_objects(text: str, *, anywhere: bool = False) -> list[dict[str, Any]]:
    """Every JSON object that starts a line: JSONL, one pretty-printed object, or both with noise.

    ``anywhere`` also accepts objects that follow other text on the same line (screen text
    whose line breaks were removed).
    """
    decoder, found, end = json.JSONDecoder(parse_constant=_reject_constant), [], 0
    starts = (m.start() for m in re.finditer(r"\{", text)) if anywhere else (
        m.end() - 1 for m in _OBJECT_START.finditer(text))
    for start in starts:
        if start < end:
            continue
        try:
            value, end = decoder.raw_decode(text, start)
        except ValueError:
            continue
        if isinstance(value, dict):
            found.append(value)
    return found


def _result_dict(value: Any) -> dict[str, Any] | None:
    """A ``WorkerResult``-shaped dict from a dict, or from JSON text (fenced, or inside prose).

    Keys outside the result schema are dropped here, keeping only their paths for anomaly flags.
    """
    if isinstance(value, dict):
        if not all(key in value for key in _RESULT_KEYS):
            return None
        clean, dropped = strip_unknown_result_keys(value)
        return _ResultDict(clean, dropped_keys=dropped)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if fenced := _FENCE.match(text):
        text = fenced.group(1).strip()
    decoder, found, start = json.JSONDecoder(parse_constant=_reject_constant), None, text.find("{")
    while start != -1:
        try:
            parsed, end = decoder.raw_decode(text, start)
        except ValueError:
            start = text.find("{", start + 1)
            continue
        if isinstance(parsed, dict) and all(key in parsed for key in _RESULT_KEYS):
            clean, dropped = strip_unknown_result_keys(parsed)
            found = _ResultDict(clean, dropped_keys=dropped)
        start = text.find("{", end)
    return found


def _number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return 0.0
    return max(0.0, float(value))


def _tokens(*values: Any) -> int:
    return int(sum(_number(v) for v in values))


def _cost_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return float(value)


def _usage_tokens(usage: dict[str, Any]) -> int:
    return _tokens(
        usage.get("input_tokens", usage.get("inputTokens")),
        usage.get("output_tokens", usage.get("outputTokens")),
        usage.get("cache_creation_input_tokens"),
        usage.get("cache_read_input_tokens", usage.get("cache_read_tokens")),
    )


def _usage_cost(source: dict[str, Any], usage: dict[str, Any]) -> float | None:
    cost = _cost_number(source.get("total_cost_usd", source.get("cost_usd")))
    if cost is None and isinstance(usage.get("cost"), dict):
        cost = _cost_number(usage["cost"].get("total"))
    return cost


def _accumulate_envelope(
    envelope: dict[str, Any],
    index: int,
    streamed: dict[Any, tuple[int, float | None]],
    final_tokens: int | None,
    final_cost: float | None,
) -> tuple[dict[str, Any] | None, int | None, float | None]:
    """Fold one ``claude``/``agy`` envelope into streamed/final usage state."""
    if _result_dict(envelope) is not None:  # a bare WorkerResult: its own numbers are not the host's
        return None, final_tokens, final_cost
    inner = envelope.get("result")
    if envelope.get("event") == "result" and isinstance(inner, dict) and _result_dict(inner) is None:
        envelope = inner  # unwrap only an inner envelope, never the WorkerResult itself
    found = next(
        (r for key in ("structured_output", "result", "response") if (r := _result_dict(envelope.get(key)))),
        None,
    )
    message = envelope.get("message") if isinstance(envelope.get("message"), dict) else None
    step = envelope.get("step_update") if isinstance(envelope.get("step_update"), dict) else None
    is_assistant = envelope.get("type") in ("assistant", "message_end") or envelope.get("event") == "assistant"
    if message is not None and is_assistant and message.get("role", "assistant") == "assistant":
        usage = message.get("usage") if isinstance(message.get("usage"), dict) else {}
        if usage:
            key = message.get("id")
            key = key if isinstance(key, str) and key else ("message", index)
            streamed[key] = (_usage_tokens(usage), _usage_cost(envelope, usage))
        return found, final_tokens, final_cost
    if envelope.get("event") == "step_update" and step is not None:
        usage = step.get("usage") if isinstance(step.get("usage"), dict) else {}
        if usage:
            step_index = step.get("step_index")
            key = ("step", step_index) if isinstance(step_index, int) else ("step", index)
            streamed[key] = (_usage_tokens(usage), _usage_cost(step, usage))
        return found, final_tokens, final_cost
    usage = envelope.get("usage") if isinstance(envelope.get("usage"), dict) else {}
    if usage:
        final_tokens = _usage_tokens(usage)
        final_cost = _usage_cost(envelope, usage)
    return found, final_tokens, final_cost


def _envelope_result(envelopes: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, int, float | None]:
    """``claude`` and ``agy`` envelopes, single or stream-json.

    A killed worker never writes its final result envelope, so usage is accumulated from its
    streamed assistant messages (one entry per message id/step, latest usage wins). Once a final
    envelope with usage exists, only that envelope's usage counts. agy's stream-json wraps its
    final envelope as ``{"event": "result", "result": {...}}``.
    """
    result, final_tokens, final_cost = None, None, None
    streamed: dict[Any, tuple[int, float | None]] = {}
    for index, envelope in enumerate(envelopes):
        found, final_tokens, final_cost = _accumulate_envelope(
            envelope, index, streamed, final_tokens, final_cost,
        )
        result = found or result
    if final_tokens is not None:
        return result, final_tokens, final_cost
    tokens = sum(tokens for tokens, _ in streamed.values())
    costs = [cost for _, cost in streamed.values() if cost is not None]
    return result, tokens, (sum(costs) if costs else None)


def _codex_result(
    events: list[dict[str, Any]], codex_output_path: Path | None
) -> tuple[dict[str, Any] | None, int, float | None]:
    tokens, cost, saw_cost, message = 0, 0.0, False, None
    for event in events:
        kind = event.get("type")
        if kind == "turn.completed" and isinstance(event.get("usage"), dict):
            usage = event["usage"]
            tokens += _tokens(usage.get("input_tokens"), usage.get("output_tokens"))
            reported = _cost_number(event.get("cost_usd", usage.get("cost_usd")))
            if reported is not None:
                saw_cost = True
                cost += reported
        elif kind == "item.completed" and isinstance(event.get("item"), dict):
            item = event["item"]
            if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                message = item["text"]
    result = None
    if codex_output_path is not None:
        try:
            result = _result_dict(Path(codex_output_path).read_text(encoding="utf-8"))
        except OSError:
            result = None
    return result or _result_dict(message), tokens, (cost if saw_cost else None)


def _pi_result(events: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, int, float | None]:
    """Usage is on the assistant message of ``message_end``; ``turn_end`` repeats it, so use it only as a fallback."""

    def assistant(kind: str) -> list[dict[str, Any]]:
        return [
            e["message"] for e in events
            if e.get("type") == kind and isinstance(e.get("message"), dict)
            and e["message"].get("role", "assistant") == "assistant"
        ]

    messages = assistant("message_end") or assistant("turn_end")
    tokens, cost, saw_cost, result = 0, 0.0, False, None
    for message in messages:
        usage = message.get("usage") if isinstance(message.get("usage"), dict) else {}
        tokens += _tokens(
            usage.get("input"), usage.get("output"), usage.get("cacheRead"), usage.get("cacheWrite")
        )
        reported = _cost_number(usage["cost"].get("total")) if isinstance(usage.get("cost"), dict) else None
        if reported is not None:
            saw_cost = True
            cost += reported
        content = message.get("content")
        text = content if isinstance(content, str) else "".join(
            part.get("text", "") for part in content or []
            if isinstance(part, dict) and part.get("type") == "text"
        )
        result = _result_dict(text) or result
    return result, tokens, (cost if saw_cost else None)


def extract_host_result_and_usage(
    harness: str, raw_stdout: str, *, codex_output_path: Path | None = None
) -> tuple[dict[str, Any] | None, int, float | None]:
    """``(result, tokens_used, cost_usd)`` from a worker's own CLI output.

    Spend is what the host observed in the CLI envelope, never what the worker wrote:
    ``tokens_used`` and ``cost_usd`` are stripped from the worker's result and replaced.
    Plain ``WorkerResult`` JSON on stdout (a ``--command-json`` test command) has no spend.
    """
    if harness not in ("claude", "agy", "codex", "pi"):
        raise ValueError(f"Unknown harness: {harness}")

    def parse(objects: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, int, float | None]:
        if harness == "codex":
            result, tokens, cost = _codex_result(objects, codex_output_path)
        elif harness == "pi":
            result, tokens, cost = _pi_result(objects)
        else:
            result, tokens, cost = _envelope_result(objects)
        if result is None:  # raw WorkerResult JSON
            result = next((o for o in reversed(objects) if _result_dict(o) is not None), None)
        return result, tokens, cost

    result, tokens, cost = parse(_json_objects(raw_stdout))
    if result is None and "\n" in raw_stdout:
        # Terminal screens wrap long lines, which splits JSON strings: try again with the breaks gone.
        joined = raw_stdout.replace("\r", "").replace("\n", "")
        retry, retry_tokens, retry_cost = parse(_json_objects(joined, anywhere=True))
        if retry is not None:
            result, tokens, cost = retry, retry_tokens, retry_cost
    if result is None:
        return None, tokens, cost
    return _result_with_host_usage(result, tokens, cost), tokens, cost


def _result_with_host_usage(result: dict[str, Any], tokens: int, cost: float | None) -> dict[str, Any]:
    dropped = list(getattr(result, "dropped_keys", ()))
    clean = {k: v for k, v in result.items() if k not in ("tokens_used", "cost_usd")}
    return _ResultDict({**clean, "tokens_used": tokens, "cost_usd": cost}, dropped_keys=dropped)


# Pi repeats large snapshots in its compact JSONL progress events. Only completed
# assistant messages count toward spend. turn_end is a fallback for older streams.
_PI_PROGRESS = (
    b'{"type":"message_update",', b'{"type":"message_start",',
    b'{"type":"tool_execution_', b'{"type":"agent_end",', b'{"type":"turn_end",',
    b'{"type":"message_end","message":{"role":"toolResult",',
)
# Live usage keeps compact turn_end lines because older Pi streams omit message_end.
_PI_LIVE_SKIP = tuple(p for p in _PI_PROGRESS if p != b'{"type":"turn_end",')


def _pi_messages(path: Path) -> list[dict[str, Any]]:
    """Stream compact Pi logs. An empty list delegates to the general decoder."""
    messages = []
    with path.open("rb", buffering=256 * 1024) as stream:
        for line in stream:
            if line.startswith(_PI_PROGRESS) or b"{" not in line:
                continue
            try:
                event = json.loads(line.decode("utf-8", errors="replace"), parse_constant=_reject_constant)
            except ValueError:
                return []  # wrapped terminal output or pretty-printed JSON
            if not isinstance(event, dict) or _result_dict(event) is not None:
                return []  # raw result from a command override
            if event.get("type") == "message_end":
                message = event.get("message")
                if isinstance(message, dict) and message.get("role", "assistant") == "assistant":
                    messages.append(event)
    return messages


def _read_host_output(harness: str, path: Path) -> tuple[dict[str, Any] | None, int, float | None]:
    if harness == "pi" and (messages := _pi_messages(path)):
        result, tokens, cost = _pi_result(messages)
        if result is not None:
            result = _result_with_host_usage(result, tokens, cost)
        return result, tokens, cost
    return extract_host_result_and_usage(
        harness, path.read_text(encoding="utf-8", errors="replace"),
        codex_output_path=codex_output_path_for(path),
    )


def _open_regular_nofollow(path: Path) -> int:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError(f"Not a regular file: {path}")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read_terminal_log(
    harness: str, path: Path, codex_file: Path
) -> tuple[dict[str, Any] | None, int, float | None]:
    with os.fdopen(_open_regular_nofollow(path), "r", encoding="utf-8", errors="replace") as stream:
        text = redact_screen(stream.read())
    return extract_host_result_and_usage(harness, text, codex_output_path=codex_file)


def _output_tail_reason(paths: list[Path], limit: int = 160) -> str:
    for path in paths:
        try:
            fd = _open_regular_nofollow(path)
            with os.fdopen(fd, "rb") as stream:
                tail = sanitized_tail(stream, limit)
        except OSError:
            continue
        tail = one_line(redact_screen(tail)).strip()
        if tail:
            return tail[-limit:]
    return ""


_UNSET = object()


def collect_worker_result(
    store: LedgerStore, mission_id: str, role: str, *, squad_dir: Path | None = None,
    spawn_token: Any = _UNSET, log_path: Any = _UNSET, dropped_keys: list[str] | None = None,
) -> tuple[Path, dict[str, Any], int, float | None]:
    """Read ``role``'s recorded output, and write ``<mission>/results/<role>.json`` from this process.

    Bound to the launch current when collection starts: a relaunch yields an error instead of
    touching the newer launch's output or capture.
    """
    validate_role(role)
    validate_mission_id(mission_id)
    events = store.events(mission_id)
    if not any(e.event_type is EventType.MISSION_INIT for e in events):
        raise ValueError(f"Unknown mission: {mission_id}")
    worker = mission_state(events).workers.get(role)
    if worker is None:
        raise ValueError(f"No such worker: {role}")
    details = worker.get("details", {})
    current_token = details.get("spawn_token")
    current_log = str(details.get("log_path") or "")
    if spawn_token is not _UNSET and current_token != spawn_token:
        raise RuntimeError(f"Worker {role} changed during collection; collect again")
    if log_path is not _UNSET and current_log != str(log_path):
        raise RuntimeError(f"Worker {role} changed during collection; collect again")
    bound_token = current_token if spawn_token is _UNSET else spawn_token
    if not current_log:
        raise ValueError(f"{role} has no recorded output; pass --result-file")
    bound_log, harness = Path(current_log), details.get("harness", "")
    codex_file = codex_output_path_for(bound_log)
    terminal_log = terminal_log_path_for(bound_log) if details.get("dispatch_mode") == "herdr-core" else None

    def still_current() -> bool:
        latest = mission_state(store.events(mission_id)).workers.get(role, {}).get("details", {})
        return latest.get("spawn_token") == bound_token and latest.get("log_path") == str(bound_log)

    if not still_current():
        raise RuntimeError(f"Worker {role} changed during collection; collect again")
    try:
        result: dict[str, Any] | None = None
        tokens, cost = 0, None
        read_error: OSError | None = None
        try:
            result, tokens, cost = _read_host_output(harness, bound_log)
        except OSError as exc:
            read_error = exc
        if result is None and terminal_log is not None and terminal_log.is_file():
            try:
                result, tokens, cost = _read_terminal_log(harness, terminal_log, codex_file)
                read_error = None
            except OSError as exc:
                read_error = read_error or exc
        if result is None and harness == "codex" and codex_file.is_file():
            # codex leaves its final message in the -o file even when the log is missing or empty.
            result, tokens, cost = extract_host_result_and_usage(harness, "", codex_output_path=codex_file)
            read_error = None
        if result is None and read_error is not None:
            raise ValueError(f"Cannot read output of {role}: {read_error}; pass --result-file") from read_error
        if result is None:
            tail = _output_tail_reason([p for p in (terminal_log, bound_log) if p is not None])
            suffix = f" (end: {tail})" if tail else ""
            raise ValueError(f"No WorkerResult JSON found in the output of {role}; pass --result-file{suffix}")
        dropped = list(getattr(result, "dropped_keys", ()))
        result, more_dropped = strip_unknown_result_keys(result)
        dropped.extend(more_dropped)
        if dropped_keys is not None:
            dropped_keys.extend(dropped)
        result, _ = redact_data(result)
        path = ledger_path(squad_dir or store.squad_dir, mission_id, "results") / f"{role}.json"
        # Hold the ledger write lock across the current-launch check and publication, so a relaunch
        # either commits before the check (this collector fails) or waits until after the write.
        with store.transaction() as tx:
            latest = mission_state(tx.events(mission_id)).workers.get(role, {}).get("details", {})
            if latest.get("spawn_token") != bound_token or latest.get("log_path") != str(bound_log):
                raise RuntimeError(f"Worker {role} changed during collection; collect again")
            write_private_text(path, json.dumps(result, sort_keys=True, indent=1), mode=0o600)
        return path, result, tokens, cost
    finally:
        if still_current():
            discard_launch_capture(store.events(mission_id), role, bound_log, spawn_token=bound_token)


@dataclass
class _LiveLogState:
    harness: str
    inode: int = -1
    sig: tuple[int, int] | None = None
    offset: int = 0
    index: int = 0
    streamed: dict[Any, tuple[int, float | None]] = field(default_factory=dict)
    final_tokens: int | None = None
    final_cost: float | None = None
    pi_tokens: int = 0
    pi_cost: float = 0.0
    pi_saw_cost: bool = False
    pi_saw_msg: bool = False
    pi_turn_tokens: int = 0
    pi_turn_cost: float = 0.0
    pi_turn_saw_cost: bool = False
    codex_tokens: int = 0
    codex_cost: float = 0.0
    codex_saw_cost: bool = False
    usage: tuple[int, float | None] = (0, None)

    def reset(self, inode: int) -> None:
        self.inode = inode
        self.offset = 0
        self.index = 0
        self.streamed.clear()
        self.final_tokens = None
        self.final_cost = None
        self.pi_tokens = self.pi_turn_tokens = self.codex_tokens = 0
        self.pi_cost = self.pi_turn_cost = self.codex_cost = 0.0
        self.pi_saw_cost = self.pi_turn_saw_cost = self.codex_saw_cost = False
        self.pi_saw_msg = False
        self.usage = (0, None)

    def apply(self, event: dict[str, Any]) -> None:
        idx = self.index
        self.index += 1
        if self.harness == "codex":
            if event.get("type") == "turn.completed" and isinstance(event.get("usage"), dict):
                usage = event["usage"]
                self.codex_tokens += _tokens(usage.get("input_tokens"), usage.get("output_tokens"))
                reported = _cost_number(event.get("cost_usd", usage.get("cost_usd")))
                if reported is not None:
                    self.codex_saw_cost = True
                    self.codex_cost += reported
        elif self.harness == "pi":
            kind = event.get("type")
            msg = event.get("message") if isinstance(event.get("message"), dict) else None
            if kind in ("message_end", "turn_end") and msg is not None and msg.get("role", "assistant") == "assistant":
                usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
                tok = _tokens(usage.get("input"), usage.get("output"), usage.get("cacheRead"), usage.get("cacheWrite"))
                reported = _cost_number(usage["cost"].get("total")) if isinstance(usage.get("cost"), dict) else None
                if kind == "message_end":
                    self.pi_saw_msg = True
                    self.pi_tokens += tok
                    if reported is not None:
                        self.pi_saw_cost = True
                        self.pi_cost += reported
                else:
                    self.pi_turn_tokens += tok
                    if reported is not None:
                        self.pi_turn_saw_cost = True
                        self.pi_turn_cost += reported
        else:
            _, self.final_tokens, self.final_cost = _accumulate_envelope(
                event, idx, self.streamed, self.final_tokens, self.final_cost,
            )

    def current_usage(self) -> tuple[int, float | None]:
        if self.harness == "codex":
            return self.codex_tokens, (self.codex_cost if self.codex_saw_cost else None)
        if self.harness == "pi":
            if self.pi_saw_msg:
                return self.pi_tokens, (self.pi_cost if self.pi_saw_cost else None)
            return self.pi_turn_tokens, (self.pi_turn_cost if self.pi_turn_saw_cost else None)
        if self.final_tokens is not None:
            return self.final_tokens, self.final_cost
        tokens = sum(t for t, _ in self.streamed.values())
        costs = [c for _, c in self.streamed.values() if c is not None]
        return tokens, (sum(costs) if costs else None)


class LiveUsageCache:
    """Incrementally parse active workers' logs without re-reading unchanged or parsed bytes."""

    def __init__(self) -> None:
        self._entries: dict[tuple[Any, str], _LiveLogState] = {}

    def read(self, key: tuple[Any, str], harness: str, path: Path) -> tuple[int, float | None]:
        try:
            st = os.stat(path)
        except OSError:
            return 0, None
        if not stat.S_ISREG(st.st_mode):
            return 0, None
        sig = (st.st_size, st.st_mtime_ns)
        entry = self._entries.get(key)
        if entry is not None and entry.sig == sig and entry.inode == st.st_ino and entry.harness == harness:
            return entry.usage
        if entry is None or entry.harness != harness:
            entry = _LiveLogState(harness=harness, inode=st.st_ino)
            self._entries[key] = entry
        elif entry.inode != st.st_ino or st.st_size < entry.offset or st.st_size == entry.offset:
            entry.reset(st.st_ino)
        try:
            with path.open("rb") as fh:
                fh.seek(entry.offset)
                raw = fh.read(max(0, st.st_size - entry.offset))
        except OSError:
            return 0, None
        if not raw:
            entry.sig = sig
            return entry.usage
        lines = raw.splitlines(keepends=True)
        consumed = 0
        for i, line in enumerate(lines):
            complete = line.endswith((b"\n", b"\r"))
            if not complete and i == len(lines) - 1:
                try:
                    event = json.loads(line.decode("utf-8", errors="replace"), parse_constant=_reject_constant)
                except (ValueError, RecursionError):
                    break  # partial line still being written; retry from here next check
                if isinstance(event, dict):
                    entry.apply(event)
                consumed += len(line)
                break
            consumed += len(line)
            if harness == "pi" and line.startswith(_PI_LIVE_SKIP):
                continue
            if b"{" not in line:
                continue
            try:
                event = json.loads(line.decode("utf-8", errors="replace"), parse_constant=_reject_constant)
            except (ValueError, RecursionError):
                continue
            if isinstance(event, dict):
                entry.apply(event)
        entry.offset += consumed
        entry.sig = sig
        entry.usage = entry.current_usage()
        return entry.usage


def host_usage(
    store: LedgerStore, mission_id: str, role: str, spawn_token: Any = _UNSET, log_path: Any = _UNSET
) -> tuple[int, float | None]:
    """Spend observed in ``role``'s CLI output; ``(0, None)`` when there is none to read."""
    try:
        details = mission_state(store.events(mission_id)).workers[role].get("details", {})
        if spawn_token is not _UNSET and details.get("spawn_token") != spawn_token:
            return 0, None
        if log_path is not _UNSET and str(details.get("log_path") or "") != str(log_path):
            return 0, None
        bound_log = Path(details["log_path"])
        harness = details["harness"]
    except (KeyError, ValueError):
        return 0, None
    tokens, cost = 0, None
    try:
        _, tokens, cost = _read_host_output(harness, bound_log)
    except (OSError, ValueError):
        pass
    if details.get("dispatch_mode") == "herdr-core":
        terminal_log = terminal_log_path_for(bound_log)
        if terminal_log.is_file():
            try:
                _, term_tokens, term_cost = _read_terminal_log(harness, terminal_log, codex_output_path_for(bound_log))
            except (OSError, ValueError):
                pass
            else:
                if term_tokens > tokens or (term_tokens == tokens and cost is None and term_cost is not None):
                    tokens, cost = term_tokens, term_cost
    return tokens, cost


def _check_spawnable(tx: Transaction, mission_id: str, role: str) -> MissionState:
    events = tx.events(mission_id)
    if not any(e.event_type is EventType.MISSION_INIT for e in events):
        raise ValueError(f"Unknown mission: {mission_id}")
    state = mission_state(events)
    if state.status != "ACTIVE":
        raise ValueError(f"Mission already finished: {mission_id}")
    # Briefs and results are named by role, and the default macOS filesystem ignores case.
    if clash := next((r for r in state.workers if r != role and r.casefold() == role.casefold()), None):
        raise ValueError(f"Role {role!r} differs only by case from existing worker {clash!r}")
    if role in active_workers(state):
        raise ValueError(f"Worker {role} is already active; wait for it or reap it first")
    usd, tokens = _spend(events)
    check_budgets_before_spawn(state, role, spent_usd=usd, spent_tokens=tokens)
    return state


def _is_current_launch(state: MissionState, role: str, token: str) -> bool:
    worker = state.workers.get(role, {})
    return (
        state.status == "ACTIVE"
        and worker.get("state") == WorkerRunState.SPAWNING.value
        and worker.get("details", {}).get("spawn_token") == token
    )


def _fail_launch(store: LedgerStore, mission_id: str, role: str, token: str, reason: str) -> None:
    safe_reason = redact_text(reason)
    with store.transaction() as tx:
        state = mission_state(tx.events(mission_id))
        worker = state.workers.get(role, {})
        if (state.status == "ACTIVE" and worker.get("details", {}).get("spawn_token") == token
                and worker.get("state") in (WorkerRunState.SPAWNING.value, WorkerRunState.RUNNING.value)):
            tx.append(mission_id, EventType.WORKER_FAIL, {"reason": safe_reason, "spawn_token": token}, role)


def spawn_worker(
    store: LedgerStore,
    mission_id: str,
    policy: WorkerPolicy,
    prompt_text: str,
    work_dir: Path,
    *,
    squad_dir: Path | None = None,
    slot_index: int = 0,
    command_override: list[str] | None = None,
    allow_provider_env: bool = False,
    env_policy: EnvPolicy | None = None,
    inject_crash_before_exec: bool = False,
    dispatch_mode: str = "headless",
    herdr_runner: herdr.Runner | None = None,
    limits: dict[str, Any] | None = None,
    extra_details: dict[str, Any] | None = None,
    held_out_roots: Iterable[Path | str] = (),
) -> SpawnRecord:
    """Commit the intent to spawn, launch in a new process group, then record the pid.

    Per-spawn files live under ``<squad_dir>/<mission_id>/``. With ``command_override``
    the compiled guard is not on the command line, so the grade is recorded ADVISORY
    and provider credentials are withheld unless ``allow_provider_env=True``.
    ``limits`` (the brief's deadline and budget numbers) and ``extra_details`` (the work
    directory) are recorded with the spawn.
    """
    role = validate_role(policy.role)
    validate_mission_id(mission_id)
    refuse_secret("The role", role)
    if dispatch_mode not in DISPATCH_MODES:
        raise ValueError(f"Unknown dispatch mode: {dispatch_mode!r}")
    if command_override is not None and not (
        command_override and all(isinstance(part, str) for part in command_override)
    ):
        raise ValueError("command_override must be a non-empty list of strings")
    refuse_secret_command("The worker command", command_override)

    # Refuse before writing anything; re-checked authoritatively under the write lock.
    with store.transaction() as tx:
        state = _check_spawnable(tx, mission_id, role)
        all_events = tx.events(mission_id)
        earlier = [e for e in all_events if e.role == role]
    if live_processes(earlier, role):
        raise RuntimeError(f"An earlier process of {role} still runs; run `asw reap --role {role}` first")

    token = uuid.uuid4().hex
    squad_root = Path(squad_dir or store.squad_dir)
    for name in ("guards", "briefs", "logs", "results", "tmp"):
        ledger_path(squad_root, mission_id, name)
    base = ledger_path(squad_root, mission_id).resolve()
    # These paths are recorded and read back, so they cannot be redacted.
    refuse_secret("The path of the ledger or the work directory", base, work_dir)
    bundle_roots: list[Path | str] = list(held_out_roots)
    if recorded_bundle := state.defaults.get("held_out_bundle"):
        bundle_roots.append(recorded_bundle)
    if given_bundle := next(
        (e.payload["held_out_bundle_given"] for e in reversed(all_events)
         if e.event_type is EventType.MISSION_PLAN and e.payload.get("held_out_bundle_given")),
        None,
    ):
        bundle_roots.append(given_bundle)
    prompt_path = base / "briefs" / f"{role}.md"
    worker_tmp_dir = (base / "tmp").resolve() / role
    raw_brief = squad_root / mission_id / "briefs" / f"{role}.md"
    raw_tmp = squad_root / mission_id / "tmp" / role
    before_move: list[Path] = []
    if squad_root.name:
        before_move.append(squad_root.with_name(f"{squad_root.name}{BEFORE_MOVE_SUFFIX}"))
    if base_repo := state.defaults.get("base_repo"):
        before_move.append(Path(base_repo) / f".agent-swarm{BEFORE_MOVE_SUFFIX}")
    work_path = Path(os.path.abspath(os.path.expanduser(str(work_dir))))
    ceilings = {
        Path(p).resolve() for p in os.environ.get("GIT_CEILING_DIRECTORIES", "").split(os.pathsep)
        if p and os.path.isabs(p)
    }
    for directory in (work_path, *work_path.parents):
        if directory != work_path and directory.resolve() in ceilings:
            break
        if (os.path.lexists(directory / ".agent-swarm")
                or os.path.lexists(directory / f".agent-swarm{BEFORE_MOVE_SUFFIX}")):
            before_move.append(directory / f".agent-swarm{BEFORE_MOVE_SUFFIX}")
        if os.path.lexists(directory / ".git"):
            break
    guard = compile_harness_guard(
        policy, base / "guards" / token,
        blocked_roots=[squad_root, *before_move, *bundle_roots],
        allowed_files=[prompt_path, raw_brief],
        allowed_dirs=[worker_tmp_dir, raw_tmp, work_dir],
        work_dir=work_dir,
    )
    schema_path = write_result_schema(base / "guards" / token)
    log_path = base / "logs" / f"{role}-{token}.log"
    safe_prompt = redact_text(prompt_text)  # before any command is built: agy takes the brief as an argument
    command = list(
        command_override
        or build_headless_command(
            policy, guard, prompt_path,
            schema_path=schema_path, codex_output_path=codex_capture_path_for(log_path),
            briefs_dir=prompt_path.parent, prompt_text=safe_prompt,
        )
    )
    sidecar = ((codex_capture_path_for(log_path), codex_output_path_for(log_path))
               if command_override is None and policy.harness == "codex" else None)
    # The brief goes to the process on stdin only where the CLI reads it there.
    stdin_prompt = command_override is None and policy.harness in STDIN_PROMPT_HARNESSES
    include_credentials = command_override is None or allow_provider_env
    grade = EnforcementGrade.ADVISORY if command_override else guard.enforcement_grade
    streams = streams_output(policy.harness)
    effective_effort = None if command_override is not None else policy.effort

    safe_details, _ = redact_data(extra_details or {})
    safe_command, _ = redact_data(tuple(command))  # what callers print
    with store.transaction() as tx:
        _check_spawnable(tx, mission_id, role)
        earlier = [e for e in tx.events(mission_id) if e.role == role]
    if live_processes(earlier, role):
        raise RuntimeError(f"An earlier process of {role} still runs; run `asw reap --role {role}` first")
    with store.transaction() as tx:
        _check_spawnable(tx, mission_id, role)
        if [e for e in tx.events(mission_id) if e.role == role] != earlier:
            raise RuntimeError(f"Launches of {role} changed while spawning; retry")
        write_private_text(prompt_path, safe_prompt, mode=0o600)
        tx.append(
            mission_id,
            EventType.WORKER_SPAWNING,
            {
                "spawn_token": token,
                "harness": policy.harness,
                "provider_family": policy.provider_family,
                "model": policy.model,
                "effort": effective_effort,
                "enforcement_grade": grade.value,
                "prompt_path": str(prompt_path),
                "command_override": command_override is not None,
                "dispatch_mode": dispatch_mode,
                "streams_output": streams,
                "null_unreported_cost": True,
                **({"limits": limits} if limits is not None else {}),
                **safe_details,
            },
            role,
        )

    if inject_crash_before_exec:
        raise SimulatedCrashBeforeExec(f"Injected crash after SPAWNING commit for {role}")

    if dispatch_mode == "herdr-core":
        pid, terminal_id = _launch_in_terminal(
            store, mission_id, role, token, command, work_dir,
            slot_index=slot_index, base=base, log_path=log_path, runner=herdr_runner,
            stdin_path=prompt_path if stdin_prompt else None, harness=policy.harness,
            env_policy=env_policy, include_credentials=include_credentials, sidecar=sidecar,
        )
        return SpawnRecord(
            mission_id=mission_id,
            role=role,
            spawn_token=token,
            harness=policy.harness,
            provider_family=policy.provider_family,
            pid=pid or 0,
            pgid=pid or 0,
            command=safe_command,
            log_path=log_path,
            prompt_path=prompt_path,
            terminal_id=terminal_id,
            dispatch_mode=dispatch_mode,
            streams_output=streams,
            effort=effective_effort,
        )

    pid_start: str | None = None

    def record_running(started: subprocess.Popen[Any]) -> None:
        """Commit the process while it still waits to start the worker."""
        nonlocal pid_start
        _CHILDREN[started.pid] = started
        info = _process_info(started.pid)
        if info:
            _CHILD_STARTS[started] = pid_start = info[1]
        with store.transaction() as tx:
            if not _is_current_launch(mission_state(tx.events(mission_id)), role, token):
                raise RuntimeError(f"{role} was reaped or closed during launch; the worker was not started")
            tx.append(
                mission_id,
                EventType.WORKER_RUNNING,
                {
                    "pid": started.pid,
                    "pgid": started.pid,
                    "pid_start": pid_start,
                    "spawn_token": token,
                    "log_path": str(log_path),
                },
                role,
            )

    try:
        env = {
            **worker_env(policy.harness, env_policy=env_policy, include_credentials=include_credentials),
            **build_isolated_env(mission_id, role, token, slot_index, base / "tmp"),
        }
        private_mkdir(log_path.parent)
        stdin = open(prompt_path, "rb") if stdin_prompt else None
        try:
            # Create the token-specific log privately, refusing any existing file or symlink.
            log_fd = open_private_exclusive(log_path, 0o600)
            with os.fdopen(log_fd, "wb") as log:
                # The filter leads the new group and runs the worker in it, so it outlives this process.
                proc = start_filtered(
                    command, secrets=sensitive_env_values(), sidecar=sidecar, popen=subprocess.Popen,
                    before_start=record_running, cwd=work_dir, env=env, stdin=stdin or subprocess.DEVNULL,
                    stdout=log, start_new_session=True,
                )
        finally:
            if stdin:
                stdin.close()
    except Exception as exc:
        _fail_launch(store, mission_id, role, token, f"launch_failed: {exc}")
        try:
            discard_launch_capture(store.events(mission_id), role, log_path, spawn_token=token)
        except (RuntimeError, OSError, ValueError):
            pass
        raise

    return SpawnRecord(
        mission_id=mission_id,
        role=role,
        spawn_token=token,
        harness=policy.harness,
        provider_family=policy.provider_family,
        pid=proc.pid,
        pgid=proc.pid,
        command=safe_command,
        log_path=log_path,
        prompt_path=prompt_path,
        streams_output=streams,
        pid_start=pid_start,
        effort=effective_effort,
    )


def _group_leader_start(pid: int | None) -> str | None:
    """The start time of ``pid`` if it leads its own group; only then may we signal it."""
    if not pid:
        return None
    info = _process_info(pid)
    try:
        return info[1] if info and os.getpgid(pid) == pid else None
    except OSError:
        return None


def _launch_tokens(events: list[LedgerEvent], role: str | None = None) -> set[str]:
    return {e.payload["spawn_token"] for e in events
            if e.event_type is EventType.WORKER_SPAWNING and e.payload.get("spawn_token")
            and role in (None, e.role)}


def _launch_identities(events: list[LedgerEvent], role: str | None = None) -> set[tuple[str, str]]:
    return {(e.role, e.payload["spawn_token"]) for e in events
            if e.event_type is EventType.WORKER_SPAWNING and e.payload.get("spawn_token") and e.role
            and role in (None, e.role)}


def _kill_terminals_by_token(
    mission_id: str, launches: set[tuple[str, str]], runner: herdr.Runner | None
) -> None:
    """Discard every terminal of these launches, found by label. Each is looked up again just before it is
    killed: an earlier kill can take seconds, and herdr may give an address out again meanwhile. One failure
    does not stop the others; it is raised at the end."""
    errors = []
    for terminal in herdr.list_mission_terminals(mission_id, include_finished=True, runner=runner):
        if (terminal.get("role"), terminal.get("token")) in launches:
            labels = herdr.launch_labels(mission_id, terminal["role"], terminal["token"])
            try:
                herdr.kill_and_remove_terminal(terminal["terminal_id"], labels=labels, runner=runner)
            except herdr.HerdrError as exc:
                errors.append(str(exc))
    if errors:
        raise herdr.HerdrError("; ".join(errors))


def discard_mission_terminals(
    mission_id: str, events: list[LedgerEvent], *, herdr_runner: herdr.Runner | None = None,
) -> bool:
    """Discard the terminals and raw captures of every launch in ``events``, including those whose cleanup
    failed earlier. A launch made since ``events`` was read is not among them."""
    if uses_herdr(events):
        _kill_terminals_by_token(mission_id, _launch_identities(events), herdr_runner)
    return discard_captures(events)


def record_labels(record: SpawnRecord) -> dict[str, str]:
    return herdr.launch_labels(record.mission_id, record.role, record.spawn_token)


def _record_processes(record: SpawnRecord) -> list[dict[str, Any]]:
    if not record.pid or not record.pgid:
        return []
    return [{"pid": record.pid, "pgid": record.pgid, "pid_start": record.pid_start,
             "spawn_token": record.spawn_token}]


def _launch_in_terminal(
    store: LedgerStore,
    mission_id: str,
    role: str,
    token: str,
    command: list[str],
    work_dir: Path,
    *,
    slot_index: int,
    base: Path,
    log_path: Path,
    runner: herdr.Runner | None,
    stdin_path: Path | None = None,
    harness: str,
    env_policy: EnvPolicy | None = None,
    include_credentials: bool = True,
    sidecar: tuple[Path, Path] | None = None,
) -> tuple[int | None, str]:
    """Start the worker terminal and commit ``WORKER_RUNNING``; leave nothing unrecorded."""
    try:
        env = build_isolated_env(mission_id, role, token, slot_index, base / "tmp")
        if sidecar is not None:
            private_mkdir(log_path.parent)
            command = filter_command(command, sidecar=sidecar, capture_output=False)
        if stdin_path is not None:  # a terminal has no stdin to give: redirect the brief in
            command = ["/bin/sh", "-c", 'exec "$@" < "$0"', str(stdin_path), *command]
        if os.name == "posix":
            private_mkdir(log_path.parent)
            command = terminal_log_command(command, terminal_log_path_for(log_path))
        # The terminal starts with herdr's environment, not ours: filter it to this harness's allowlist and add
        # the isolation values. Only names travel on the command line, never a credential value.
        argv = terminal_command(
            harness, env, command, env_policy=env_policy, include_credentials=include_credentials,
        )
        started = herdr.run_worker_terminal(
            argv, cwd=Path(work_dir), mission_id=mission_id, role=role, spawn_token=token,
            auto_rm=True, runner=runner,
        )
    except BaseException as exc:
        # The terminal may exist even though the call failed. Record FAIL only once we
        # know it is gone; otherwise the SPAWNING row stays and blocks G1 until reaped.
        try:
            _kill_terminals_by_token(mission_id, {(role, token)}, runner)
        except herdr.HerdrError:
            pass
        else:
            _fail_launch(store, mission_id, role, token, f"launch_failed: {exc}")
            try:
                discard_launch_capture(store.events(mission_id), role, log_path, spawn_token=token)
            except (RuntimeError, OSError, ValueError):
                pass
        raise

    terminal_id = started["terminal_id"]
    try:
        pid_start = _group_leader_start(started["pid"])
        pid = started["pid"] if pid_start else None
        with store.transaction() as tx:
            if not _is_current_launch(mission_state(tx.events(mission_id)), role, token):
                raise RuntimeError(f"{role} was reaped or closed during launch; terminal killed")
            tx.append(
                mission_id,
                EventType.WORKER_RUNNING,
                {
                    "pid": pid,
                    "pgid": pid,
                    "pid_start": pid_start,
                    "spawn_token": token,
                    "log_path": str(log_path),
                    "terminal_id": terminal_id,
                    "dispatch_mode": "herdr-core",
                },
                role,
            )
    except BaseException as exc:
        herdr.kill_and_remove_terminal(terminal_id, labels=herdr.launch_labels(mission_id, role, token), runner=runner)
        _fail_launch(store, mission_id, role, token, f"launch_failed: {exc}")
        try:
            discard_launch_capture(store.events(mission_id), role, log_path, spawn_token=token)
        except (RuntimeError, OSError, ValueError):
            pass
        raise
    return pid, terminal_id


# --- watchdogs --------------------------------------------------------------


def _log_signature(path: Path) -> tuple[int, int] | None:
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return stat.st_size, stat.st_mtime_ns


SCREEN_LINES = 200  # history lines read with the screen
SCREEN_POLL_S = 2.0  # longest single herdr wait, so the screen is read often enough to see output change


def stop_worker(record: SpawnRecord, *, herdr_runner: herdr.Runner | None = None) -> bool:
    """Stop a worker's process group or herdr terminal; returns ``ownership_unknown``."""
    if record.dispatch_mode == "herdr-core" and record.terminal_id:
        herdr.kill_and_remove_terminal(record.terminal_id, labels=record_labels(record), runner=herdr_runner)
        return False
    proc = _CHILDREN.get(record.pid)
    try:
        owned = owns_group(record.pid, record.pgid, record.pid_start, record.spawn_token)
    except _UnknownOwner:
        if record.pid_start is None and not record.spawn_token:
            return True
        raise
    if owned:
        kill_process_group(record.pgid)
        if proc:
            proc.wait(timeout=5)
    return False


def _wait_terminal_worker(
    record: SpawnRecord,
    *,
    wall_timeout_s: float,
    no_output_stall_s: float,
    poll_interval_s: float,
    runner: herdr.Runner | None,
    budget_check: Callable[[], str | None] | None = None,
    budget_check_interval_s: float = 15.0,
) -> WaitOutcome:
    """Wait for the terminal's program to exit, reading its screen to detect silence.

    The screen text is written to ``record.log_path`` whenever it changes, so
    ``collect_worker_result`` works for terminal workers too; if the text does not change
    for ``no_output_stall_s`` the worker is stalled and its terminal discarded. A terminal
    that is removed on exit cannot be read afterwards, so output printed between the last
    read and the exit is not captured. A read that fails counts as activity: an
    unreadable screen must never get a healthy worker killed.

    herdr-core owns the processes: no pid is signalled here, because the record carries
    no start time to tell the worker from a process that reused its number. G1 and
    ``reap_worker`` check recorded identities and catch survivors.
    """
    if not record.streams_output:  # silent until the end by design: only the wall timeout applies
        no_output_stall_s = math.inf
    start = time.monotonic()
    exit_code, timed_out, stalled, gone = None, False, False, False
    budget_reason: str | None = None
    last_text: str | None = None
    last_change = start
    last_budget_check: float | None = None

    def capture() -> None:
        nonlocal last_text, last_change, gone
        try:
            text = herdr.read_terminal(record.terminal_id, lines=SCREEN_LINES, runner=runner,
                                       labels=record_labels(record))
        except herdr.HerdrError as exc:
            if exc.kind == "not_found":
                gone = True  # the terminal exited or its address now belongs to someone else
                return
            last_change = time.monotonic()
            return
        if text != last_text:
            last_text, last_change = text, time.monotonic()
            # Sanitized before it is written: the raw screen is never on disk.
            if text.count("\n") >= SCREEN_LINES:  # the oldest line may be the rest of a wrapped one
                text = text.partition("\n")[2]
            write_private_text(record.log_path, redact_screen(text), mode=0o600)

    while True:
        now = time.monotonic()
        remaining = wall_timeout_s - (now - start)
        if remaining <= 0:
            timed_out = True
            break
        silent_for = now - last_change
        if silent_for >= no_output_stall_s:
            stalled = True
            break
        if budget_check is not None and (
            last_budget_check is None or now - last_budget_check >= budget_check_interval_s
        ):
            last_budget_check = now
            budget_reason = budget_check()
            if budget_reason:
                try:
                    terminal = herdr.get_terminal(record.terminal_id, runner=runner)
                except herdr.HerdrError:
                    terminal = {"state": "unknown"}
                if terminal is None or not herdr._labels_match(terminal, record_labels(record)):
                    budget_reason = None
                    capture()
                elif terminal.get("state") == "finished":
                    budget_reason = None
                    exit_code = terminal.get("exit_code")
                    capture()
                break
        try:
            wait_cap = min(SCREEN_POLL_S, remaining, max(1.0, no_output_stall_s - silent_for))
            if budget_check is not None:
                budget_left = max(0.05, budget_check_interval_s - (now - (last_budget_check or now)))
                wait_cap = min(wait_cap, budget_left)
            result = herdr.wait_terminal(
                record.terminal_id,
                timeout_s=wait_cap,
                runner=runner,
            )
        except herdr.HerdrError as exc:
            hung = isinstance(exc.__cause__, subprocess.TimeoutExpired)
            if not hung and time.monotonic() - start < wall_timeout_s:
                raise  # still within budget; the ledger keeps the worker active
            timed_out = True
            break
        if result["reason"] in ("exit", "not_found"):
            exit_code = result.get("exit_code")
        capture()
        if gone or result["reason"] in ("exit", "not_found"):
            break
        remaining = wall_timeout_s - (time.monotonic() - start)
        # "status" (stopped working, still running) and "message" (one waiting for the
        # caller) can both return at once, so do not re-ask immediately.
        pause = max(poll_interval_s, 1.0) if result["reason"] in ("status", "message") else poll_interval_s
        time.sleep(max(0.0, min(pause, remaining)))
    try:
        herdr.kill_and_remove_terminal(record.terminal_id, labels=record_labels(record), runner=runner)
    except herdr.HerdrError:
        if timed_out or stalled or budget_reason:  # it may still run, so it may not be recorded as ended
            raise
        # The program has ended: that its terminal is still there must not hide the result. Collecting retries.
    discard_capture(record.log_path, _record_processes(record))
    return WaitOutcome(
        role=record.role,
        exit_code=exit_code,
        timed_out=timed_out,
        stalled=stalled,
        elapsed_s=time.monotonic() - start,
        log_path=record.log_path,
        budget_reason=budget_reason,
    )


def wait_worker(
    record: SpawnRecord,
    proc: subprocess.Popen[Any] | None = None,
    *,
    wall_timeout_s: float = 1800.0,
    no_output_stall_s: float = 600.0,
    poll_interval_s: float = 0.05,
    herdr_runner: herdr.Runner | None = None,
    budget_check: Callable[[], str | None] | None = None,
    budget_check_interval_s: float = 15.0,
) -> WaitOutcome:
    """Block until the worker exits, stalls, or runs out of time; leave no group members.

    ``exit_code`` is None when this process did not launch the worker. A herdr-core
    worker is judged on its screen text instead of its log file. A worker whose harness does
    not stream (``record.streams_output`` False) gets no silence check, only the wall timeout.
    """
    if not record.streams_output:
        no_output_stall_s = math.inf
    if record.dispatch_mode == "herdr-core" and record.terminal_id:
        return _wait_terminal_worker(
            record, wall_timeout_s=wall_timeout_s, no_output_stall_s=no_output_stall_s,
            poll_interval_s=poll_interval_s, runner=herdr_runner,
            budget_check=budget_check, budget_check_interval_s=budget_check_interval_s,
        )
    proc = proc or _CHILDREN.get(record.pid)
    start = time.monotonic()
    pid_start = record.pid_start
    ownership_unknown = False

    signature = _log_signature(record.log_path)
    # Silence before this call counts too: date the last output from the log's mtime.
    last_output = start - (max(0.0, time.time() - signature[1] / 1e9) if signature else 0.0)
    last_budget_check: float | None = None

    def exited() -> bool:
        if proc:
            return proc.poll() is not None
        info = _process_info(record.pid)
        if info:
            return info[0].startswith("Z") or (pid_start is not None and info[1] != pid_start)
        return not is_pid_alive(record.pid)

    def group_owned() -> bool:
        nonlocal ownership_unknown
        try:
            return owns_group(record.pid, record.pgid, pid_start, record.spawn_token)
        except _UnknownOwner:
            if pid_start is None and not record.spawn_token:
                ownership_unknown = True  # legacy row: no identity to check; leave it alone
                return False
            raise

    timed_out = stalled = False
    budget_reason: str | None = None
    while True:
        if exited():
            if group_owned():
                kill_process_group(record.pgid)  # children the worker left behind
            break
        now = time.monotonic()
        current = _log_signature(record.log_path)
        if current != signature:
            signature, last_output = current, now
        timed_out = now - start >= wall_timeout_s
        stalled = not timed_out and now - last_output >= no_output_stall_s
        if timed_out or stalled:
            if group_owned():
                kill_process_group(record.pgid)
                if proc:
                    proc.wait(timeout=5)
            break
        if budget_check is not None and (
            last_budget_check is None or now - last_budget_check >= budget_check_interval_s
        ):
            last_budget_check = now
            budget_reason = budget_check()
            if budget_reason:
                if exited():
                    budget_reason = None
                    if group_owned():
                        kill_process_group(record.pgid)
                    break
                if group_owned():
                    kill_process_group(record.pgid)
                    if proc:
                        proc.wait(timeout=5)
                break
        time.sleep(poll_interval_s)

    discard_capture(record.log_path, _record_processes(record))
    return WaitOutcome(
        role=record.role,
        exit_code=proc.poll() if proc else None,
        timed_out=timed_out,
        stalled=stalled,
        elapsed_s=time.monotonic() - start,
        log_path=record.log_path,
        ownership_unknown=ownership_unknown,
        budget_reason=budget_reason,
    )


def terminate_losers(
    records: list[SpawnRecord], winner_role: str, *, herdr_runner: herdr.Runner | None = None
) -> list[str]:
    """Kill every non-winner still running. The caller records the ledger events.

    A herdr-core loser's terminal is discarded even if its program already ended, and
    its pgid is never signalled: once the terminal is gone the number may belong to an
    unrelated process. One failure does not stop the others; it is raised at the end.
    """
    terminated, errors = [], []
    for record in records:
        if record.role == winner_role:
            continue
        killed = False
        if record.terminal_id or record.dispatch_mode == "herdr-core":
            if record.terminal_id:
                try:
                    killed = herdr.kill_and_remove_terminal(
                        record.terminal_id, labels=record_labels(record), runner=herdr_runner)["killed"]
                except herdr.HerdrError as exc:
                    errors.append(f"{record.role}: {exc}")
        elif owns_group(record.pid, record.pgid, record.pid_start, record.spawn_token):
            kill_process_group(record.pgid)
            killed = True
        if killed:
            terminated.append(record.role)
    if errors:
        raise herdr.HerdrError("; ".join(errors))
    return terminated


_KEEP_LAUNCH = object()


def reap_worker(
    store: LedgerStore,
    mission_id: str,
    role: str,
    reason: str,
    *,
    pgid: int | None = None,
    herdr_runner: herdr.Runner | None = None,
    spawn_token: Any = _KEEP_LAUNCH,
) -> None:
    """Kill every process and terminal of ``role``, then record ``WORKER_REAP``.

    Repeating it is safe: what is already gone is skipped, only launches recorded before the call are
    touched, and the event is appended once per launch. A completed worker stays completed: the event
    then records the cleanup.
    """
    validate_role(role)
    events = store.events(mission_id)
    if not any(e.event_type is EventType.MISSION_INIT for e in events):
        raise ValueError(f"Unknown mission: {mission_id}")
    state = mission_state(events)
    if state.status != "ACTIVE":
        raise ValueError(f"Mission already finished: {mission_id}")
    if role not in state.workers:
        raise ValueError(f"No such worker: {role}")
    launch_token = state.workers[role].get("details", {}).get("spawn_token") or None
    if spawn_token is not _KEEP_LAUNCH:
        incoming = spawn_token or None
        if launch_token != incoming:
            raise RuntimeError(f"{role} was respawned during reap; reap again")
        launch_token = incoming

    if uses_herdr(events, role):
        # By label, not by recorded address: a crash between ``run`` and the RUNNING commit leaves a
        # terminal with no recorded address, and an address may belong to someone else by now.
        _kill_terminals_by_token(mission_id, _launch_identities(events, role), herdr_runner)

    try:
        end_processes(events, role)
    except RuntimeError:
        # Discard what is confirmed gone before reporting the group whose ownership is unknown.
        discard_captures(events, role)
        raise
    reap_payload: dict[str, Any] = {"reason": redact_text(reason)}
    prior_latest = next((e.event_type for e in reversed(events) if e.role == role and e.event_type in (
        EventType.WORKER_SPAWNING, EventType.WORKER_REAP)), None)
    if prior_latest is not EventType.WORKER_REAP:
        tokens, cost = host_usage(
            store, mission_id, role,
            spawn_token=state.workers[role].get("details", {}).get("spawn_token", _UNSET),
        )
        if tokens or cost is not None:
            reap_payload["tokens_used"] = tokens
            reap_payload["cost_usd"] = cost
    cleanup_events = None
    with store.transaction() as tx:
        recorded = tx.events(mission_id)
        current = mission_state(recorded)
        if current.status != "ACTIVE":
            raise ValueError(f"Mission already finished: {mission_id}")
        # A new attempt started while we were killing the old one must not be marked reaped.
        if current.workers[role]["spawns"] != state.workers[role]["spawns"]:
            raise RuntimeError(f"{role} was respawned during reap; reap again")
        started = any(
            e.event_type is EventType.WORKER_RUNNING and e.role == role for e in recorded[len(events):])
        latest = next((e.event_type for e in reversed(recorded) if e.role == role and e.event_type in (
            EventType.WORKER_SPAWNING, EventType.WORKER_REAP)), None)
        if not started:
            if latest is not EventType.WORKER_REAP:
                cleanup_events = [*recorded, tx.append(
                    mission_id, EventType.WORKER_REAP, reap_payload, role)]
            else:
                cleanup_events = recorded
    if cleanup_events is not None:
        discard_captures(cleanup_events, role)
        return
    # The launch was recorded as running after this call had looked: end it, too.
    reap_worker(store, mission_id, role, reason, pgid=pgid, herdr_runner=herdr_runner,
                spawn_token=launch_token)


# --- G1 ---------------------------------------------------------------------


def check_g1_liveness(
    state: MissionState,
    *,
    is_alive_fn: Callable[[int], bool] = is_pid_alive,
    herdr_working_roles_fn: Callable[[], Iterable[str]] | None = None,
    processes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """G1: no SPAWNING/RUNNING row, no live recorded process, no working Herdr agent.

    ``processes`` (from ``recorded_processes``) adds earlier attempts that ``state``
    no longer holds. With the default ``is_alive_fn`` a recycled pid is ignored and
    children that outlived their group leader are caught.
    """
    known = [
        {
            "role": role,
            "pid": details["pid"],
            "pgid": details.get("pgid", details["pid"]),
            "pid_start": details.get("pid_start"),
            "spawn_token": details.get("spawn_token"),
        }
        for role, worker in state.workers.items()
        if (details := worker.get("details", {})).get("pid")
    ]
    real = is_alive_fn is is_pid_alive
    live: set[tuple[str, int]] = set()
    for process in [*known, *(processes or [])]:
        pid = process["pid"]
        if real:
            if is_group_alive(process["pgid"]):
                try:
                    alive = owns_group(pid, process["pgid"], process["pid_start"], process.get("spawn_token"))
                except _UnknownOwner:
                    alive = True
            else:
                alive = is_pid_alive(pid) and (
                    not process["pid_start"]
                    or (_process_info(pid) or ("", process["pid_start"]))[1] == process["pid_start"]
                )
        else:
            alive = is_alive_fn(pid)
        if alive:
            live.add((process["role"], pid))

    active = active_workers(state)
    working = sorted(herdr_working_roles_fn()) if herdr_working_roles_fn else []
    return {
        "passed": not active and not live and not working,
        "active_workers": active,
        "live_pids": sorted(pid for _, pid in live),
        "live_roles": sorted({role for role, _ in live}),
        "herdr_working": working,
    }
