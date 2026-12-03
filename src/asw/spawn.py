"""Write-ahead worker launcher, budgets, watchdogs, and live-process checks (stdlib only).

I2: ``WORKER_SPAWNING`` is committed before any process exists, so no worker can run
without a ledger row.
I9: spawn budgets are checked under the same write lock as that commit; ``wait_worker``
enforces the wall and no-output timeouts. The timeouts act only while something is
waiting: there is no background supervisor.
"""

from __future__ import annotations

import dataclasses
import math
import os
import signal
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

from asw import herdr
from asw.policy import HarnessGuardArtifact, WorkerPolicy, build_isolated_env, compile_harness_guard
from asw.schema import (
    BudgetConfig,
    EnforcementGrade,
    EventType,
    LedgerEvent,
    MissionState,
    WorkerRunState,
)
from asw.store import (
    LedgerStore,
    Transaction,
    active_workers,
    fold_events,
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


@dataclass
class WaitOutcome:
    role: str
    exit_code: int | None
    timed_out: bool
    stalled: bool
    elapsed_s: float
    log_path: Path


# Children of this process, kept so that exited ones can be reaped (a zombie looks alive).
_CHILDREN: dict[int, subprocess.Popen] = {}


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
    """Total reported cost and tokens over every completion, retries included."""
    results = [e.payload["result"] for e in events if e.event_type is EventType.WORKER_COMPLETE]
    return (
        sum(max(0.0, float(r.get("cost_usd", 0.0))) for r in results),
        sum(max(0, int(r.get("tokens_used", 0))) for r in results),
    )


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
            capture_output=True, text=True, timeout=5, env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    parts = done.stdout.split(None, 1)
    return (parts[0], parts[1].strip()) if done.returncode == 0 and len(parts) == 2 else None


def owns_group(pid: int, pgid: int, pid_start: str | None) -> bool:
    """True while the process group we launched still has members.

    A pid cannot be recycled while a group still uses it as its id. So if the leader
    pid now belongs to a process with another start time or group, our group is gone.
    """
    if not is_group_alive(pgid):
        return False
    if is_pid_alive(pid):
        info = _process_info(pid)
        if info and pid_start and info[1] != pid_start:
            return False
        try:
            return os.getpgid(pid) == pgid
        except ProcessLookupError:  # exited leader not yet reaped; members may remain
            return True
    return True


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
        spent_usd = sum(w.get("cost_usd", 0.0) for w in workers)
    if spent_tokens is None:
        spent_tokens = sum(w.get("tokens_used", 0) for w in workers)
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


def build_headless_command(policy: WorkerPolicy, guard: HarnessGuardArtifact, prompt_path: Path) -> list[str]:
    base = {
        "claude": ["claude", "-p", "--output-format", "stream-json"],
        "codex": ["codex", "exec", "--json"],
        "pi": ["pi", "-p", "--mode", "json", "--no-session"],
        "agy": ["agy", "-p", "--output-format", "stream-json"],
    }.get(policy.harness)
    if base is None:
        raise ValueError(f"Unknown harness: {policy.harness}")
    return [*base, *guard.cli_flags, "--model", policy.model, f"Read and execute {prompt_path}"]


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
    with store.transaction() as tx:
        if _is_current_launch(mission_state(tx.events(mission_id)), role, token):
            tx.append(mission_id, EventType.WORKER_FAIL, {"reason": reason, "spawn_token": token}, role)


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
    inject_crash_before_exec: bool = False,
    dispatch_mode: str = "headless",
    herdr_runner: herdr.Runner | None = None,
) -> SpawnRecord:
    """Commit the intent to spawn, launch in a new process group, then record the pid.

    Per-spawn files live under ``<squad_dir>/<mission_id>/``. With ``command_override``
    the compiled guard is not on the command line, so the grade is recorded ADVISORY.
    """
    role = validate_role(policy.role)
    validate_mission_id(mission_id)
    if dispatch_mode not in DISPATCH_MODES:
        raise ValueError(f"Unknown dispatch mode: {dispatch_mode!r}")
    if command_override is not None and not (
        command_override and all(isinstance(part, str) for part in command_override)
    ):
        raise ValueError("command_override must be a non-empty list of strings")

    # Refuse before writing anything; re-checked authoritatively under the write lock.
    with store.transaction() as tx:
        _check_spawnable(tx, mission_id, role)

    token = uuid.uuid4().hex
    base = (Path(squad_dir or store.squad_dir) / mission_id).resolve()
    guard = compile_harness_guard(policy, base / "guards" / token)
    prompt_path = base / "briefs" / f"{role}.md"
    log_path = base / "logs" / f"{role}-{token}.log"
    command = list(command_override or build_headless_command(policy, guard, prompt_path))
    grade = EnforcementGrade.ADVISORY if command_override else guard.enforcement_grade

    with store.transaction() as tx:
        _check_spawnable(tx, mission_id, role)
        prompt_path.parent.mkdir(parents=True, exist_ok=True)
        prompt_path.write_text(prompt_text, encoding="utf-8")
        tx.append(
            mission_id,
            EventType.WORKER_SPAWNING,
            {
                "spawn_token": token,
                "harness": policy.harness,
                "provider_family": policy.provider_family,
                "model": policy.model,
                "enforcement_grade": grade.value,
                "prompt_path": str(prompt_path),
                "command_override": command_override is not None,
                "dispatch_mode": dispatch_mode,
            },
            role,
        )

    if inject_crash_before_exec:
        raise SimulatedCrashBeforeExec(f"Injected crash after SPAWNING commit for {role}")

    if dispatch_mode == "herdr-core":
        pid, terminal_id = _launch_in_terminal(
            store, mission_id, role, token, command, work_dir,
            slot_index=slot_index, base=base, log_path=log_path, runner=herdr_runner,
        )
        return SpawnRecord(
            mission_id=mission_id,
            role=role,
            spawn_token=token,
            harness=policy.harness,
            provider_family=policy.provider_family,
            pid=pid or 0,
            pgid=pid or 0,
            command=tuple(command),
            log_path=log_path,
            prompt_path=prompt_path,
            terminal_id=terminal_id,
            dispatch_mode=dispatch_mode,
        )

    try:
        env = {**os.environ, **build_isolated_env(mission_id, role, token, slot_index, base / "tmp")}
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "wb") as log:  # the child keeps its own descriptor
            proc = subprocess.Popen(
                command,
                cwd=work_dir,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
    except Exception as exc:
        _fail_launch(store, mission_id, role, token, f"launch_failed: {exc}")
        raise

    _CHILDREN[proc.pid] = proc
    try:
        info = _process_info(proc.pid)
        with store.transaction() as tx:
            if not _is_current_launch(mission_state(tx.events(mission_id)), role, token):
                raise RuntimeError(f"{role} was reaped or closed during launch; process killed")
            tx.append(
                mission_id,
                EventType.WORKER_RUNNING,
                {
                    "pid": proc.pid,
                    "pgid": proc.pid,
                    "pid_start": info[1] if info else None,
                    "spawn_token": token,
                    "log_path": str(log_path),
                },
                role,
            )
    except BaseException as exc:
        # An unrecorded process must not survive.
        kill_process_group(proc.pid)
        _fail_launch(store, mission_id, role, token, f"launch_failed: {exc}")
        raise

    return SpawnRecord(
        mission_id=mission_id,
        role=role,
        spawn_token=token,
        harness=policy.harness,
        provider_family=policy.provider_family,
        pid=proc.pid,
        pgid=proc.pid,
        command=tuple(command),
        log_path=log_path,
        prompt_path=prompt_path,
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


def _kill_terminals_by_token(mission_id: str, tokens: set[str], runner: herdr.Runner | None) -> None:
    for terminal in herdr.list_mission_terminals(mission_id, include_finished=True, runner=runner):
        if terminal["token"] in tokens:
            herdr.kill_and_remove_terminal(terminal["terminal_id"], runner=runner)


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
) -> tuple[int | None, str]:
    """Start the worker terminal and commit ``WORKER_RUNNING``; leave nothing unrecorded."""
    try:
        env = build_isolated_env(mission_id, role, token, slot_index, base / "tmp")
        # The terminal does not inherit our environment, so pass the isolation on the command.
        argv = ["/usr/bin/env", *(f"{key}={value}" for key, value in env.items()), *command]
        started = herdr.run_worker_terminal(
            argv, cwd=Path(work_dir), mission_id=mission_id, role=role, spawn_token=token,
            auto_rm=True, runner=runner,
        )
    except BaseException as exc:
        # The terminal may exist even though the call failed. Record FAIL only once we
        # know it is gone; otherwise the SPAWNING row stays and blocks G1 until reaped.
        try:
            _kill_terminals_by_token(mission_id, {token}, runner)
        except herdr.HerdrError:
            pass
        else:
            _fail_launch(store, mission_id, role, token, f"launch_failed: {exc}")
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
        herdr.kill_and_remove_terminal(terminal_id, runner=runner)
        _fail_launch(store, mission_id, role, token, f"launch_failed: {exc}")
        raise
    return pid, terminal_id


# --- watchdogs --------------------------------------------------------------


def _log_signature(path: Path) -> tuple[int, int] | None:
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return stat.st_size, stat.st_mtime_ns


def _wait_terminal_worker(
    record: SpawnRecord,
    *,
    wall_timeout_s: float,
    poll_interval_s: float,
    runner: herdr.Runner | None,
) -> WaitOutcome:
    """Wait for the terminal's program to exit. There is no log, so no stall detection.

    herdr-core owns the processes: no pid is signalled here, because the record carries
    no start time to tell the worker from a process that reused its number. G1 and
    ``reap_worker`` check recorded identities and catch survivors.
    """
    start = time.monotonic()
    exit_code, timed_out = None, False
    while True:
        remaining = wall_timeout_s - (time.monotonic() - start)
        if remaining <= 0:
            timed_out = True
            break
        try:
            result = herdr.wait_terminal(record.terminal_id, timeout_s=min(60.0, remaining), runner=runner)
        except herdr.HerdrError as exc:
            hung = isinstance(exc.__cause__, subprocess.TimeoutExpired)
            if not hung and time.monotonic() - start < wall_timeout_s:
                raise  # still within budget; the ledger keeps the worker active
            timed_out = True
            break
        if result["reason"] in ("exit", "not_found"):
            exit_code = result.get("exit_code")
            break
        remaining = wall_timeout_s - (time.monotonic() - start)
        # "status" (stopped working, still running) and "message" (one waiting for the
        # caller) can both return at once, so do not re-ask immediately.
        pause = max(poll_interval_s, 1.0) if result["reason"] in ("status", "message") else poll_interval_s
        time.sleep(max(0.0, min(pause, remaining)))
    herdr.kill_and_remove_terminal(record.terminal_id, runner=runner)  # raises if it may live
    return WaitOutcome(
        role=record.role,
        exit_code=exit_code,
        timed_out=timed_out,
        stalled=False,
        elapsed_s=time.monotonic() - start,
        log_path=record.log_path,
    )


def wait_worker(
    record: SpawnRecord,
    proc: subprocess.Popen[Any] | None = None,
    *,
    wall_timeout_s: float = 1800.0,
    no_output_stall_s: float = 300.0,
    poll_interval_s: float = 0.05,
    herdr_runner: herdr.Runner | None = None,
) -> WaitOutcome:
    """Block until the worker exits, stalls, or runs out of time; leave no group members.

    ``exit_code`` is None when this process did not launch the worker. A herdr-core
    worker gets the wall timeout only.
    """
    if record.dispatch_mode == "herdr-core" and record.terminal_id:
        return _wait_terminal_worker(
            record, wall_timeout_s=wall_timeout_s, poll_interval_s=poll_interval_s, runner=herdr_runner
        )
    proc = proc or _CHILDREN.get(record.pid)
    start = time.monotonic()
    initial = None if proc else _process_info(record.pid)
    pid_start = initial[1] if initial else None

    signature = _log_signature(record.log_path)
    # Silence before this call counts too: date the last output from the log's mtime.
    last_output = start - (max(0.0, time.time() - signature[1] / 1e9) if signature else 0.0)

    def exited() -> bool:
        if proc:
            return proc.poll() is not None
        info = _process_info(record.pid)
        if info:
            return info[0].startswith("Z") or (pid_start is not None and info[1] != pid_start)
        return not is_pid_alive(record.pid)

    timed_out = stalled = False
    while True:
        if exited():
            if owns_group(record.pid, record.pgid, pid_start):
                kill_process_group(record.pgid)  # children the worker left behind
            break
        now = time.monotonic()
        current = _log_signature(record.log_path)
        if current != signature:
            signature, last_output = current, now
        timed_out = now - start >= wall_timeout_s
        stalled = not timed_out and now - last_output >= no_output_stall_s
        if timed_out or stalled:
            kill_process_group(record.pgid)
            if proc:
                proc.wait(timeout=5)
            break
        time.sleep(poll_interval_s)

    return WaitOutcome(
        role=record.role,
        exit_code=proc.poll() if proc else None,
        timed_out=timed_out,
        stalled=stalled,
        elapsed_s=time.monotonic() - start,
        log_path=record.log_path,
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
                    killed = herdr.kill_and_remove_terminal(record.terminal_id, runner=herdr_runner)["killed"]
                except herdr.HerdrError as exc:
                    errors.append(f"{record.role}: {exc}")
        elif is_group_alive(record.pgid):
            kill_process_group(record.pgid)
            killed = True
        if killed:
            terminated.append(record.role)
    if errors:
        raise herdr.HerdrError("; ".join(errors))
    return terminated


def reap_worker(
    store: LedgerStore,
    mission_id: str,
    role: str,
    reason: str,
    *,
    pgid: int | None = None,
    herdr_runner: herdr.Runner | None = None,
) -> None:
    """Kill every process and terminal of ``role``, then record ``WORKER_REAP``."""
    validate_role(role)
    events = store.events(mission_id)
    if not any(e.event_type is EventType.MISSION_INIT for e in events):
        raise ValueError(f"Unknown mission: {mission_id}")
    state = mission_state(events)
    if state.status != "ACTIVE":
        raise ValueError(f"Mission already finished: {mission_id}")
    if role not in state.workers:
        raise ValueError(f"No such worker: {role}")

    if uses_herdr(events, role):
        # Recorded addresses, then the token labels: a crash between ``run`` and the
        # RUNNING commit leaves a terminal that only its label identifies.
        for event in events:
            if event.role == role and event.event_type is EventType.WORKER_RUNNING:
                if terminal_id := event.payload.get("terminal_id"):
                    herdr.kill_and_remove_terminal(terminal_id, runner=herdr_runner)
        tokens = {
            e.payload["spawn_token"] for e in events
            if e.role == role and e.event_type is EventType.WORKER_SPAWNING and e.payload.get("spawn_token")
        }
        _kill_terminals_by_token(mission_id, tokens, herdr_runner)

    mine = [p for p in recorded_processes(events) if p["role"] == role]
    for process in mine:
        if owns_group(process["pid"], process["pgid"], process["pid_start"]):
            kill_process_group(process["pgid"])
            if owns_group(process["pid"], process["pgid"], process["pid_start"]):
                raise RuntimeError(f"Process group {process['pgid']} survived SIGKILL; not reaped")
    if pgid is not None and pgid not in {p["pgid"] for p in mine} and is_group_alive(pgid):
        kill_process_group(pgid)

    with store.transaction() as tx:
        current = mission_state(tx.events(mission_id))
        if current.status != "ACTIVE":
            raise ValueError(f"Mission already finished: {mission_id}")
        # A new attempt started while we were killing the old one must not be marked reaped.
        if current.workers[role]["spawns"] != state.workers[role]["spawns"]:
            raise RuntimeError(f"{role} was respawned during reap; reap again")
        tx.append(mission_id, EventType.WORKER_REAP, {"reason": reason}, role)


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
                alive = owns_group(pid, process["pgid"], process["pid_start"])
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
