"""``asw`` control-plane CLI and the ``agent-swarm`` Herdr launcher (stdlib only)."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from importlib import resources
from pathlib import Path
from typing import Any, Callable, Mapping

from asw import herdr
from asw.doctor import install_skills, run_doctor
from asw.guard import GUARD_ENFORCEMENT_NOTE, guard_worker_result, wrap_untrusted_output
from asw.policy import (
    assert_cross_vendor,
    build_shared_prefix,
    build_worker_policy,
    build_worker_prompt,
    resolve_config,
    resolve_harness,
    enforce_inline_caps,
    resolve_role_model,
    strip_vendor_labels,
    validate_allowed_prefixes,
    verify_allowed_prefixes,
)
from asw.schema import (
    ClaimVerdict,
    EventType,
    EvidenceMode,
    EvidenceRecord,
    LedgerEvent,
    MissionState,
    WorkerRunState,
    to_canonical_json,
    to_dict,
    worker_result_from_dict,
)
from asw.spawn import (
    BudgetExceededError,
    PremiseStopError,
    SpawnRecord,
    check_g1_liveness,
    mission_state,
    owns_group,
    reap_worker,
    recorded_processes,
    spawn_worker,
    terminate_losers,
    uses_herdr,
    validate_budget,
    wait_worker,
)
from asw.store import (
    DB_NAME,
    LedgerStore,
    _write_atomic,
    active_workers,
    claim_key,
    one_line,
    unfilled_checklist,
    utc_now,
    validate_mission_id,
    validate_role,
    write_decisions_tsv,
    write_result_json,
    write_resume_md,
)
from asw.verify import (
    bundle_digest,
    evaluate_all_gates,
    git_head,
    lock_held_out_bundle,
    replay_claims_parallel,
    replay_code_evidence,
    replayed_claims,
    run_clean_base_g3,
    verify_query_evidence,
)

PLAYBOOKS = ("investigate", "implement", "arena", "interrogate")
LEADS = ("claude", "codex", "agy", "pi")
BUDGET_FLAGS = {
    "max_waves": int,
    "max_spawns": int,
    "max_retries_per_role": int,
    "max_usd": float,
    "max_tokens": int,
    "wall_timeout_s": int,
    "no_output_stall_s": int,
}
RESULT_CONTRACT = (
    'JSON object: {"role": str, "status": "PASS|ISSUES|BLOCKED", "summary": str, '
    '"claims": [{"claim_id": str, "summary": str, "verdict": "VERIFIED|NOT_VERIFIED|INCONCLUSIVE", '
    '"evidence": {"command": str, "mode": "REPLAY_VERIFIED|ARTIFACT_VERIFIED", "exit_code": int} | null}], '
    '"artifacts": [str], "blocked_reason": str | null}'
)
DEFAULT_SESSION = "agent-swarm"
CHECKLIST_ID_RE = re.compile(r"[A-Za-z0-9_.-]+")
REVIEWER_PROFILES = ("challenger", "judge")

EXIT_OK, EXIT_GATE_BLOCKED, EXIT_ERROR = 0, 1, 2
BUNDLE_PIN = "held_out_bundle_sha256"
G3_PERSISTED = (
    "passed", "exit_code", "reason", "tamper_detected", "manifest_ok", "manifest_sha256",
    "base_sha", "head_sha",
)


def _emit(data: Any) -> None:
    print(to_canonical_json(data), flush=True)


# --- shared helpers ---------------------------------------------------------


def _resolve_mission(store: LedgerStore, mission_id: str | None) -> str:
    """The given mission, or the most recently initialised one."""
    initialised = [e.mission_id for e in store.events(mission_id) if e.event_type is EventType.MISSION_INIT]
    if not initialised:
        raise ValueError(f"Unknown mission: {mission_id}" if mission_id else "No mission in this ledger")
    return initialised[-1]


def _state_in(tx: Any, mission_id: str) -> MissionState:
    events = tx.events(mission_id)
    if not any(e.event_type is EventType.MISSION_INIT for e in events):
        raise ValueError(f"Unknown mission: {mission_id}")
    return mission_state(events)


def _mission_dir(store: LedgerStore, mission_id: str) -> Path:
    # Ids are validated at init, but re-check: a ledger may be written by other code.
    return store.squad_dir / validate_mission_id(mission_id)


def _append_worker_event(
    args: argparse.Namespace,
    event_type: EventType,
    payload: dict[str, Any],
    extra_output: dict[str, Any] | None = None,
    after_commit: Callable[[MissionState], dict[str, Any]] | None = None,
) -> int:
    store = LedgerStore(args.squad_dir)
    with store.transaction() as tx:
        if _state_in(tx, args.mission_id).status != "ACTIVE":
            raise ValueError(f"Mission already finished: {args.mission_id}")
        event = tx.append(args.mission_id, event_type, payload, args.role)
        state = _state_in(tx, args.mission_id)
    followup = after_commit(state) if after_commit else {}
    _emit({"ok": True, "event": event, **(extra_output or {}), **followup})
    return EXIT_OK


def evaluate_gates(
    state: MissionState,
    processes: list[dict[str, Any]] | None = None,
    *,
    replayed: set[str] | None = None,
    g3_result: dict[str, Any] | None = None,
    herdr_roles: list[str] | None = None,
) -> dict[str, Any]:
    return evaluate_all_gates(
        state,
        g1_result=check_g1_liveness(
            state, processes=processes,
            herdr_working_roles_fn=None if herdr_roles is None else lambda: herdr_roles,
        ),
        g3_result=g3_result,
        replayed=replayed,
    )


def _pinned_bundle(events: list[LedgerEvent]) -> str | None:
    return next(
        (e.payload[BUNDLE_PIN] for e in events
         if e.event_type is EventType.MISSION_PLAN and e.payload.get(BUNDLE_PIN)),
        None,
    )


def _pin_bundle(tx: Any, mission_id: str, bundle: str) -> str:
    """Return the mission's pin, recording it only while no worker has run.

    A bundle first seen after dispatch may already have been rewritten by a worker, so
    it is never made authoritative. A pin can never be replaced.
    """
    digest = bundle_digest(Path(bundle))
    pinned = _pinned_bundle(tx.events(mission_id))
    if pinned is None:
        state = _state_in(tx, mission_id)
        if state.spawns_used or state.workers:
            raise ValueError(
                "No pre-dispatch pin for the held-out bundle: run `asw plan --held-out-bundle` "
                "before any worker is spawned"
            )
        tx.append(mission_id, EventType.MISSION_PLAN, {BUNDLE_PIN: digest})
    elif pinned != digest:
        raise ValueError("Held-out bundle differs from the one pinned for this mission")
    return digest


# --- commands ---------------------------------------------------------------


def cmd_init(args: argparse.Namespace) -> int:
    validate_mission_id(args.mission_id)
    if not args.objective.strip() or not args.done.strip():
        raise ValueError("--objective and --done must not be empty")
    store = LedgerStore.init(args.squad_dir)
    with store.transaction() as tx:
        if tx.events(args.mission_id):
            raise ValueError(f"Mission already exists: {args.mission_id}")
        event = tx.append(
            args.mission_id,
            EventType.MISSION_INIT,
            {"objective": args.objective, "done_predicate": args.done, "playbook": args.playbook},
        )
    _emit({"ok": True, "event": event, "ledger": store.db_path})
    return EXIT_OK


def cmd_status(args: argparse.Namespace) -> int:
    store = LedgerStore(args.squad_dir)
    mission_id = _resolve_mission(store, args.mission_id)
    if args.write_resume:
        with store.transaction() as tx:  # lock held so an older snapshot cannot overwrite a newer one
            state = _state_in(tx, mission_id)
            write_resume_md(state, _mission_dir(store, mission_id) / "resume.md")
    else:
        state = mission_state(store.events(mission_id))
    _emit({**to_dict(state), "worker_outputs": _worker_outputs(store, state)})
    return EXIT_OK


def _worker_outputs(store: LedgerStore, state: MissionState) -> dict[str, Any]:
    summaries = {
        role: worker.get("summary", "")
        for role, worker in state.workers.items()
        if worker["state"] == WorkerRunState.COMPLETED.value
    }
    spill = _mission_dir(store, state.mission_id).resolve() / "spill"
    return enforce_inline_caps(summaries, spill, per_worker_cap=2000, wave_cap=6000)


def cmd_log(args: argparse.Namespace) -> int:
    _emit(LedgerStore(args.squad_dir).events(args.mission_id))
    return EXIT_OK


def cmd_complete(args: argparse.Namespace) -> int:
    from asw.spawn import parse_agy_output, parse_harness_output

    validate_role(args.role)

    def reject_constant(name: str) -> None:
        raise ValueError(f"Non-finite number in result file: {name}")

    store = LedgerStore(args.squad_dir)
    path = _mission_dir(store, args.mission_id) / "results" / f"{args.role}.json"
    with store.transaction() as tx:
        state = _state_in(tx, args.mission_id)
        if state.status != "ACTIVE":
            raise ValueError(f"Mission already finished: {args.mission_id}")
        worker = state.workers.get(args.role, {})
        details = worker.get("details", {})
        harness = details.get("harness")
        prior = None
        if worker.get("state") == "COMPLETED" and details.get("log_path"):
            prior = next(
                event for event in reversed(tx.events(args.mission_id))
                if event.role == args.role and event.event_type is EventType.WORKER_COMPLETE
            )
        elif harness:
            for attempt_event in reversed(tx.events(args.mission_id)):
                if attempt_event.role != args.role:
                    continue
                if attempt_event.event_type is EventType.WORKER_SPAWNING:
                    break
                if attempt_event.event_type is EventType.WORKER_FAIL and "usage" in attempt_event.payload:
                    prior = attempt_event
                    break

        usage = {"input_tokens": 0, "output_tokens": 0, "cost_usd": None}
        data, denied, failure = None, False, None
        if prior is None and details.get("log_path") and harness:
            try:
                log_text = Path(details["log_path"]).read_text(encoding="utf-8", errors="replace")
            except FileNotFoundError:
                log_text = ""
            if harness == "agy":
                data, usage, denied = parse_agy_output(log_text, role=args.role)
            else:
                output_file = Path(details["output_path"]) if details.get("output_path") else None
                data, usage = parse_harness_output(harness, log_text, output_file, role=args.role)
        if args.result_file is not None:
            data = json.loads(Path(args.result_file).read_text(encoding="utf-8"), parse_constant=reject_constant)
        elif prior is not None:
            data = prior.payload.get("result")
            if prior.event_type is EventType.WORKER_FAIL:
                failure = prior.payload["reason"]
        elif denied:
            failure = "agy reported denied_actions"
        elif data is None and harness and details.get("log_path"):
            failure = f"{harness} reported no result"
        elif data is None:
            raise ValueError(f"No result found in the recorded worker output for {args.role!r}")

        if not failure:
            try:
                result, flags = guard_worker_result(data)
            except ValueError as exc:
                # A supplied file or a recorded event is a usage error; bad worker output is not.
                if args.result_file is not None or prior is not None or not harness:
                    raise
                failure = f"{harness} reported no result that fits the contract: {exc}"
        if failure:
            ended = worker.get("state") in (WorkerRunState.FAILED.value, WorkerRunState.REAPED.value)
            event = prior or tx.append(
                args.mission_id, EventType.WORKER_FAIL,
                {"reason": failure, "usage": usage, **({"usage_only": True} if ended else {})}, args.role,
            )
        else:
            if result.role != args.role:
                raise ValueError(f"Result role {result.role!r} does not match --role {args.role!r}")
            result_json = to_canonical_json(result)
            if prior is not None and to_canonical_json(prior.payload.get("result")) == result_json:
                event = prior
            else:
                event = tx.append(
                    args.mission_id, EventType.WORKER_COMPLETE,
                    {"result": result, "anomaly_flags": flags, "usage": usage}, args.role,
                )
            _write_atomic(path, result_json)

    if failure:
        _emit({"ok": False, "event": event, "message": failure, **_discard_worker_terminal(state, args.role)})
        return EXIT_GATE_BLOCKED
    extra: dict[str, Any] = {"anomaly_flags": flags, "result_path": path}
    if flags:
        extra["guard_note"] = GUARD_ENFORCEMENT_NOTE
    _emit({"ok": True, "event": event, **extra, **_discard_worker_terminal(state, args.role)})
    return EXIT_OK


def _discard_worker_terminal(state: MissionState, role: str) -> dict[str, Any]:
    """Best effort: the completion is already recorded, and G1 still sees a survivor."""
    details = state.workers.get(role, {}).get("details", {})
    if details.get("dispatch_mode") != "herdr-core" or not details.get("terminal_id"):
        return {}
    try:
        return {"herdr_cleanup": herdr.kill_and_remove_terminal(details["terminal_id"])}
    except (herdr.HerdrError, ValueError) as exc:
        return {"herdr_cleanup": {"terminal_id": details["terminal_id"], "error": str(exc)}}


def _recorded_result(events: list[LedgerEvent], role: str) -> dict[str, Any]:
    """The result of ``role``'s latest attempt, exactly as its worker reported it."""
    for event in reversed(events):
        if event.role != role:
            continue
        if event.event_type is EventType.WORKER_COMPLETE:
            return event.payload["result"]
        if event.event_type is EventType.WORKER_SPAWNING:
            break
    raise ValueError(f"No recorded result for role {role!r}")


def _scrub(value: Any) -> Any:
    if isinstance(value, str):
        return strip_vendor_labels(value)
    if isinstance(value, dict):
        return {key: _scrub(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_scrub(item) for item in value]
    return value


def cmd_scrub(args: argparse.Namespace) -> int:
    validate_role(args.role)
    store = LedgerStore(args.squad_dir)
    path = _mission_dir(store, args.mission_id) / "results" / f"{args.role}.anon.json"
    with store.transaction() as tx:
        _state_in(tx, args.mission_id)
        result = _scrub(_recorded_result(tx.events(args.mission_id), args.role))
        _write_atomic(path, to_canonical_json(result))
    _emit({"ok": True, "path": path, "result": result})
    return EXIT_OK


def cmd_fail(args: argparse.Namespace) -> int:
    validate_role(args.role)
    return _append_worker_event(args, EventType.WORKER_FAIL, {"reason": args.reason})


def cmd_decide(args: argparse.Namespace) -> int:
    validate_role(args.role)
    store = LedgerStore(args.squad_dir)
    payload = {key: getattr(args, key) for key in ("what", "why", "evidence", "result")}
    with store.transaction() as tx:
        # A decision after finish would leave result.json and resume.md stale.
        if _state_in(tx, args.mission_id).status != "ACTIVE":
            raise ValueError(f"Mission already finished: {args.mission_id}")
        event = tx.append(args.mission_id, EventType.DECISION, payload, args.role)
    path = _mission_dir(store, args.mission_id) / "decisions.tsv"
    with store.transaction() as tx:  # projection is written only from committed events
        write_decisions_tsv(_state_in(tx, args.mission_id), path)
    _emit({"ok": True, "event": event, "decisions_tsv": path})
    return EXIT_OK


def cmd_finish(args: argparse.Namespace) -> int:
    g3_flags = (args.base_repo, args.head_repo, args.held_out_bundle, args.g3_cmd_json)
    configured = all(flag is not None for flag in g3_flags)
    if not configured and any(flag is not None for flag in g3_flags):
        raise ValueError("G3 needs all of --base-repo, --head-repo, --held-out-bundle, --g3-cmd-json")
    command = None
    if configured:
        command = json.loads(args.g3_cmd_json)
        if not (isinstance(command, list) and command and all(isinstance(c, str) for c in command)):
            raise ValueError("--g3-cmd-json must be a non-empty JSON list of strings")
        prefixes = (
            validate_allowed_prefixes(tuple(args.allowed_prefix)) if args.allowed_prefix
            else verify_allowed_prefixes(_config(args.config)) or ("src/",)
        )

    store = LedgerStore(args.squad_dir)
    out = _mission_dir(store, args.mission_id)
    g3_output: dict[str, Any] | None = None
    with store.transaction() as tx:
        active = _state_in(tx, args.mission_id).status == "ACTIVE"
    if active:
        # 1. Snapshot under the lock. G3 can run for minutes, so it must not hold it.
        with store.transaction() as tx:
            state = _state_in(tx, args.mission_id)
            pin = _pin_bundle(tx, args.mission_id, args.held_out_bundle) if configured else None
            events = tx.events(args.mission_id)
            snapshot = events[-1].seq
        # Herdr is asked outside the lock. Only recorded herdr dispatches (or the flag)
        # ask, and a failed query raises: G1 never passes on an unanswered question.
        ask_herdr = args.check_herdr or uses_herdr(events)

        def herdr_roles() -> list[str] | None:
            return herdr.working_mission_roles(args.mission_id) if ask_herdr else None

        working = herdr_roles()
        g1 = check_g1_liveness(
            state, processes=recorded_processes(events),
            herdr_working_roles_fn=None if working is None else lambda: working,
        )
        # 2. Clean-base G3, which itself refuses to run anything unless G1 passed.
        g3 = None
        if configured:
            full = run_clean_base_g3(
                Path(args.base_repo), Path(args.head_repo), Path(args.held_out_bundle), command,
                g1_result=g1, timeout_s=args.g3_timeout, expected_manifest_sha256=pin,
                allowed_diff_prefixes=prefixes,
            )
            g3 = {key: full[key] for key in G3_PERSISTED if key in full}
            g3_output = {  # test output comes from worker code: untrusted
                name: wrap_untrusted_output(full[name])
                for name in ("stdout_tail", "stderr_tail") if full.get(name)
            }
        elif _pinned_bundle(events):
            g3 = {"passed": False, "status": "REQUIRED",
                  "reason": "a held-out bundle is pinned to this mission; pass the G3 flags"}
        # 3. Gate check and finish event share one write lock, on an unchanged ledger.
        working = herdr_roles()  # again: G3 may have taken minutes
        with store.transaction() as tx:
            state = _state_in(tx, args.mission_id)
            events = tx.events(args.mission_id)
            if events[-1].seq != snapshot:
                _emit({"ok": False, "mission_id": args.mission_id,
                       "message": "ledger changed while G3 ran; run finish again"})
                return EXIT_GATE_BLOCKED
            gates = evaluate_gates(
                state, recorded_processes(events), replayed=replayed_claims(events), g3_result=g3,
                herdr_roles=working,
            )
            if not all(gate["passed"] for gate in gates.values()):
                _emit({"ok": False, "mission_id": args.mission_id, "gate_results": gates,
                       **({"g3_output": g3_output} if g3_output else {})})
                return EXIT_GATE_BLOCKED
            # Fail while the mission is still ACTIVE if the artifact directory cannot exist.
            out.mkdir(parents=True, exist_ok=True)
            tx.append(args.mission_id, EventType.MISSION_FINISH, {"status": "FINISHED", "gate_results": gates})
    with store.transaction() as tx:
        state = _state_in(tx, args.mission_id)
        write_result_json(state, out / "result.json")
        write_resume_md(state, out / "resume.md")
        write_decisions_tsv(state, out / "decisions.tsv")
    _emit(
        {
            "ok": True,
            "mission_id": args.mission_id,
            "status": state.status,
            "gate_results": state.gate_results,
            "artifacts": [out / "result.json", out / "resume.md", out / "decisions.tsv"],
            **({"g3_output": g3_output} if g3_output else {}),
        }
    )
    return EXIT_OK


def _require_directories(args: argparse.Namespace) -> None:
    if args.base_dir is None or args.head_dir is None:
        raise ValueError("Give --base-dir and --head-dir, or --artifact for a query claim")
    for directory in (args.base_dir, args.head_dir):
        if not Path(directory).is_dir():
            raise ValueError(f"Not a directory: {directory}")


def _replay_record(args: argparse.Namespace, command: str, replay: Any) -> EvidenceRecord | None:
    if replay.head_exit_code is None:
        return None
    return EvidenceRecord(
        command=command,
        mode=EvidenceMode.REPLAY_VERIFIED,
        exit_code=replay.head_exit_code,
        base_sha=git_head(Path(args.base_dir)),
        head_sha=git_head(Path(args.head_dir)),
    )


def _append_verdict(
    tx: Any, mission_id: str, role: str, replay: Any, evidence: EvidenceRecord | None
) -> LedgerEvent:
    payload: dict[str, Any] = {"claim_id": replay.claim_id, "verdict": replay.verdict, "reason": replay.reason}
    if evidence is not None:
        payload["evidence"] = evidence
    payload = json.loads(to_canonical_json(payload))
    # The ledger is append-only: never write an event that would not fold.
    candidate = LedgerEvent(
        seq=sys.maxsize, mission_id=mission_id, event_type=EventType.CLAIM_VERIFIED,
        timestamp="", payload=payload, role=role,
    )
    mission_state([*tx.events(mission_id), candidate])
    return tx.append(mission_id, EventType.CLAIM_VERIFIED, payload, role)


def _verify_claims(args: argparse.Namespace) -> int:
    """Replay each ``--claim ROLE:CLAIM_ID`` with the command its own worker reported."""
    single = ("command_line", "role", "claim_id", "artifact", "artifact_hash", "t0", "t1")
    if any(getattr(args, name) is not None for name in single):
        raise ValueError(
            "--claim cannot be combined with --command, --role, --claim-id or artifact flags"
        )
    _require_directories(args)
    wanted: list[tuple[str, str]] = []
    for entry in args.claim:
        role, separator, claim_id = entry.partition(":")
        if not (separator and claim_id):
            raise ValueError(f"--claim must be ROLE:CLAIM_ID, got {entry!r}")
        if (validate_role(role), claim_id) in wanted:
            raise ValueError(f"Duplicate --claim: {entry}")
        wanted.append((role, claim_id))

    store = LedgerStore(args.squad_dir)

    def reported(tx: Any) -> list[Any]:
        if _state_in(tx, args.mission_id).status != "ACTIVE":
            raise ValueError(f"Mission already finished: {args.mission_id}")
        events = tx.events(args.mission_id)
        claims = []
        for role, claim_id in wanted:
            result = worker_result_from_dict(_recorded_result(events, role))
            matches = [claim for claim in result.claims if claim.claim_id == claim_id]
            if not matches:
                raise ValueError(f"No claim {claim_id!r} from role {role!r}")
            claims.append(matches[-1])
        return claims

    with store.transaction() as tx:
        claims = reported(tx)
    commands = [claim.evidence.command if claim.evidence else "" for claim in claims]
    replays = replay_claims_parallel([
        {"claim_id": claim_id, "role": role, "command": command, "base_dir": Path(args.base_dir),
         "head_dir": Path(args.head_dir), "timeout_s": args.timeout}
        for (role, claim_id), command in zip(wanted, commands)
    ])
    records = [_replay_record(args, command, replay) for command, replay in zip(commands, replays)]
    with store.transaction() as tx:
        if reported(tx) != claims:
            raise RuntimeError("claim changed during replay; verify again")
        for (role, _), replay, evidence in zip(wanted, replays, records):
            _append_verdict(tx, args.mission_id, role, replay, evidence)
    verified = all(replay.verdict is ClaimVerdict.VERIFIED for replay in replays)
    _emit({"ok": verified, "replays": replays})
    return EXIT_OK if verified else EXIT_GATE_BLOCKED


def cmd_verify(args: argparse.Namespace) -> int:
    """Replay evidence for existing claims. Exit 0 VERIFIED, 1 not, 2 usage error.

    Runs the commands unsandboxed in both directories. With ``--claim`` the commands
    come from worker results, so they are untrusted input.
    """
    if args.claim:
        return _verify_claims(args)
    if args.role is None or args.claim_id is None or args.command_line is None:
        raise ValueError("Give --role, --claim-id and --command, or --claim ROLE:CLAIM_ID")
    validate_role(args.role)
    artifact_mode = args.artifact is not None
    if not artifact_mode:
        _require_directories(args)
    if not args.command_line.strip():
        raise ValueError("--command must not be empty")

    store = LedgerStore(args.squad_dir)
    key = claim_key(args.role, args.claim_id)

    def current_claim(tx: Any) -> Any:
        state = _state_in(tx, args.mission_id)
        if state.status != "ACTIVE":
            raise ValueError(f"Mission already finished: {args.mission_id}")
        if key not in state.claims:
            raise ValueError(f"No claim {args.claim_id!r} from role {args.role!r}")
        return state.claims[key]

    with store.transaction() as tx:
        claim = current_claim(tx)

    if artifact_mode:
        reported = claim.evidence
        window = (args.t0, args.t1) if args.t0 or args.t1 else (reported and reported.time_window)
        evidence = EvidenceRecord(
            command=args.command_line,
            mode=EvidenceMode.ARTIFACT_VERIFIED,
            time_window=window,
            artifact_hash=args.artifact_hash or (reported and reported.artifact_hash),
        )
        replay = verify_query_evidence(
            args.claim_id, args.role, evidence, artifact_path=Path(args.artifact)
        )
    else:
        replay = replay_code_evidence(
            args.claim_id, args.role, args.command_line,
            base_dir=Path(args.base_dir), head_dir=Path(args.head_dir), timeout_s=args.timeout,
        )
        evidence = _replay_record(args, args.command_line, replay)

    with store.transaction() as tx:
        if current_claim(tx) != claim:  # re-completed meanwhile: this replay is about the old claim
            raise RuntimeError("claim changed during replay; verify again")
        event = _append_verdict(tx, args.mission_id, args.role, replay, evidence)
    verified = replay.verdict is ClaimVerdict.VERIFIED
    _emit({"ok": verified, "replay": replay, "event": event})
    return EXIT_OK if verified else EXIT_GATE_BLOCKED


def _elapsed(since: str, now: str) -> str:
    try:
        start, end = (datetime.fromisoformat(v.replace("Z", "+00:00")) for v in (since, now))
    except ValueError:
        return "-"
    return f"{max(0, int((end - start).total_seconds()))}s"


def render_dashboard(state: MissionState, now: str, replayed: set[str] | None = None) -> str:
    gates = evaluate_gates(state, replayed=replayed)  # never runs G3
    marks = " ".join(
        f"{name}:{'-' if gate.get('status') == 'NOT_CONFIGURED' else 'ok' if gate['passed'] else 'BLOCK'}"
        for name, gate in sorted(gates.items())
    )
    lines = [
        f"asw  {one_line(state.mission_id)}  [{one_line(state.status)}]  "
        f"{one_line(state.playbook)}  events={state.event_count}",
        f"objective: {one_line(state.objective)[:100]}",
        f"gates: {marks}  spawns: {state.spawns_used}/{state.budget.max_spawns}",
        f"{'ROLE':<16} {'STATE':<10} {'RESULT':<8} {'HARNESS':<8} {'VENDOR':<10} "
        f"{'MODEL':<24} {'EFFORT':<8} {'ELAPSED':>8} {'TOKENS':>8}",
    ]
    live = set(active_workers(state))
    for role, worker in sorted(state.workers.items()):
        details = worker.get("details", {})
        elapsed = _elapsed(worker["spawned_at"], now) if role in live and "spawned_at" in worker else "-"
        lines.append(
            f"{one_line(role)[:16]:<16} {worker['state']:<10} {worker.get('result_status', '-'):<8} "
            f"{one_line(details.get('harness', '-'))[:8]:<8} "
            f"{one_line(details.get('provider_family', '-'))[:10]:<10} "
            f"{one_line(details.get('model') or '-'):<24} "
            f"{one_line(details.get('effort') or '-'):<8} "
            f"{elapsed:>8} {worker.get('tokens_used', '-'):>8}"
        )
    if not state.workers:
        lines.append("(no workers yet)")
    return "\n".join(lines)


def cmd_watch(args: argparse.Namespace) -> int:
    if not args.interval > 0:
        raise ValueError("--interval must be positive")
    try:
        while True:
            # The watch pane starts before `asw init`, so a missing ledger is not an error.
            try:
                if not (Path(args.squad_dir) / DB_NAME).is_file():
                    raise ValueError("no ledger yet")
                store = LedgerStore(args.squad_dir)
                events = store.events(_resolve_mission(store, args.mission_id))
                frame = render_dashboard(mission_state(events), utc_now(), replayed_claims(events))
            except (ValueError, sqlite3.OperationalError) as exc:
                frame = f"asw watch: waiting ({one_line(exc)})"
            if args.once:
                print(frame, flush=True)
                return EXIT_OK
            prefix = "\x1b[H\x1b[2J" if sys.stdout.isatty() else ""
            print(prefix + frame, flush=True)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return EXIT_OK


def _config(path: str | None) -> dict[str, Any]:
    """The layered config; ``path`` is ``--config``."""
    return resolve_config(Path.cwd(), Path(path) if path else None)


def _checklist_rows(entries: list[str]) -> list[dict[str, Any]]:
    """``ID=TEXT`` links a row to claim ID; any other entry gets the next c1, c2, ... id."""
    rows: list[dict[str, Any]] = []
    auto = 0
    for entry in entries:
        row_id, separator, text = entry.partition("=")
        if separator and text and CHECKLIST_ID_RE.fullmatch(row_id):
            rows.append({"id": row_id, "item": text, "required": True, "claim_id": row_id})
        else:
            auto += 1
            rows.append({"id": f"c{auto}", "item": entry, "required": True})
    ids = [row["id"] for row in rows]
    if duplicates := sorted({row_id for row_id in ids if ids.count(row_id) > 1}):
        raise ValueError(f"Duplicate checklist id: {', '.join(duplicates)}")
    return rows


def cmd_checklist(args: argparse.Namespace) -> int:
    store = LedgerStore(args.squad_dir)
    with store.transaction() as tx:
        state = _state_in(tx, args.mission_id)
        if args.resolve is not None:
            if state.status != "ACTIVE":
                raise ValueError(f"Mission already finished: {args.mission_id}")
            if args.resolve not in [row.get("id") for row in state.checklist]:
                raise ValueError(f"Unknown checklist id: {args.resolve!r}")
            tx.append(args.mission_id, EventType.CHECKLIST_RESOLVED, {"id": args.resolve})
            state = _state_in(tx, args.mission_id)
    _emit({"ok": True, "mission_id": args.mission_id, "checklist": state.checklist,
           "unfilled": unfilled_checklist(state)})
    return EXIT_OK


def cmd_bundle(args: argparse.Namespace) -> int:
    out = Path(args.out).resolve()
    manifest = lock_held_out_bundle(
        [Path(path) for path in args.paths], out, repo_root=Path(args.repo_root)
    )
    _emit({"ok": True, "bundle": out, "manifest": manifest, "manifest_sha256": bundle_digest(out)})
    return EXIT_OK


def cmd_plan(args: argparse.Namespace) -> int:
    config = _config(args.config)
    pairs = []
    for pair in args.pair:
        author, separator, reviewer = pair.partition(":")
        if not separator:
            raise ValueError(f"--pair must be AUTHOR_FAMILY:REVIEWER_FAMILY, got {pair!r}")
        resolve_harness(author, config)  # rejects unknown (for example misspelled) families
        resolve_harness(reviewer, config)
        assert_cross_vendor(author, reviewer)
        pairs.append({"author": author.strip().casefold(), "reviewer": reviewer.strip().casefold()})
    budget = validate_budget(
        {name: value for name in BUDGET_FLAGS if (value := getattr(args, name)) is not None}
    )
    payload: dict[str, Any] = {}
    if pairs:
        payload["cross_vendor_pairs"] = pairs
    if budget:
        payload["budget"] = budget
    if args.checklist:
        payload["checklist"] = _checklist_rows(args.checklist)
    if args.wave is not None:
        payload["wave"] = args.wave
    if not payload and not args.held_out_bundle:
        raise ValueError("Nothing to plan: give --pair, --checklist, --wave, a budget, or a bundle flag")

    store = LedgerStore(args.squad_dir)
    with store.transaction() as tx:
        state = _state_in(tx, args.mission_id)
        if state.status != "ACTIVE":
            raise ValueError(f"Mission already finished: {args.mission_id}")
        if state.spawns_used:  # budgets may only tighten once workers have run
            raised = [name for name, value in budget.items() if value > getattr(state.budget, name)]
            if raised:
                raise ValueError(f"Cannot raise budgets after the first spawn: {', '.join(raised)}")
        if args.wave is not None:
            limit = budget.get("max_waves", state.budget.max_waves)
            if not state.wave <= args.wave <= limit:
                raise ValueError(f"--wave must be between {state.wave} and {limit}")
        pin = _pin_bundle(tx, args.mission_id, args.held_out_bundle) if args.held_out_bundle else None
        event = tx.append(args.mission_id, EventType.MISSION_PLAN, payload) if payload else None
    _emit({"ok": True, "event": event, **({BUNDLE_PIN: pin} if pin else {})})
    return EXIT_OK


def _role_profile(args: argparse.Namespace, config: dict[str, Any]) -> str:
    return args.role_profile or (args.role if args.role in config.get("roles", {}) else "worker")


def _is_reviewer(role: str, profile: str | None) -> bool:
    return profile in REVIEWER_PROFILES or role.casefold().startswith(REVIEWER_PROFILES)


def _is_author(role: str, profile: str | None) -> bool:
    # An event with no recorded role profile counts as an author, so the check fails closed.
    return not _is_reviewer(role, profile) and profile != "scout"


def _check_cross_vendor(events: list[LedgerEvent], role: str, family: str, *, reviewing: bool) -> None:
    """Refuse a reviewer or author that may not share a mission with an already-spawned counterpart."""
    others = sorted({
        event.payload["provider_family"]
        for event in events
        if event.event_type is EventType.WORKER_SPAWNING
        and event.payload.get("provider_family")
        and (
            _is_author(event.role, event.payload.get("role_profile"))
            if reviewing else _is_reviewer(event.role, event.payload.get("role_profile"))
        )
    })
    kind, other_kind = ("reviewer", "author") if reviewing else ("author", "reviewer")
    if family in others:
        raise ValueError(
            f"Cross-vendor violation: {kind} {role} family {family} equals {other_kind} family {family}"
        )
    pairs = mission_state(events).cross_vendor_pairs
    for other in others:
        author, reviewer = (other, family) if reviewing else (family, other)
        if pairs and {"author": author, "reviewer": reviewer} not in pairs:
            raise ValueError(
                f"Cross-vendor violation: no recorded pair {author}:{reviewer} for author family "
                f"{author} and reviewer family {reviewer}"
            )


def _resolve_spawn_model(args: argparse.Namespace, config: dict[str, Any]) -> tuple[str, str, str | None]:
    """``(provider, model, effort)`` from the flags, filled in from the role profile."""
    roles = config.get("roles", {})
    profile = _role_profile(args, config)
    if args.role_profile and args.role_profile not in roles:
        raise ValueError(f"Unknown role profile: {args.role_profile!r}")
    if not args.model:
        return resolve_role_model(profile, args.provider, config=config, effort_override=args.effort)
    defaults = roles.get(profile, {})
    provider = args.provider or defaults.get("provider_family")
    if not provider:
        raise ValueError(f"No provider configured for {args.role}; give --provider")
    return provider, args.model, args.effort or defaults.get("effort")


def cmd_spawn(args: argparse.Namespace) -> int:
    validate_role(args.role)
    config = _config(args.config)
    provider, model, effort = _resolve_spawn_model(args, config)
    configured = config.get("runtime", {}).get("dispatch_mode")
    dispatch = args.dispatch or ("herdr-core" if configured == "herdr-core" else "headless")
    if dispatch == "herdr-core" and not herdr.is_herdr_core_available():
        raise ValueError("herdr-core dispatch needs HC_TERMINAL_SOCKET and herdr-core on PATH")
    command = None
    if args.command_json:
        command = json.loads(args.command_json)
        if not isinstance(command, list):
            raise ValueError("--command-json must be a JSON list of strings")
    work_dir = Path(args.work_dir).resolve()
    profile = _role_profile(args, config)
    policy = build_worker_policy(
        args.role, args.domain, provider, model, role_profile=profile, config=config,
        effort=effort, worktree_path=work_dir,
    )
    slice_text = args.slice if args.slice is not None else Path(args.slice_file).read_text(encoding="utf-8")

    def spawn_check(events: list[LedgerEvent]) -> dict[str, Any]:
        reviewing = _is_reviewer(args.role, profile)
        if reviewing or _is_author(args.role, profile):
            _check_cross_vendor(events, args.role, policy.provider_family, reviewing=reviewing)
        return {"role_profile": profile, "domain": policy.domain}

    store = LedgerStore(args.squad_dir)
    with store.transaction() as tx:
        state = _state_in(tx, args.mission_id)
        spawn_check(tx.events(args.mission_id))  # refuse before writing any file
    store.spawn_check = spawn_check  # and again under the lock that records the spawn
    doctrine = resources.files("asw") / "data" / "doctrine" / "worker.md"
    prefix = build_shared_prefix(
        doctrine.read_text(encoding="utf-8"),
        state.objective,
        state.done_predicate,
        RESULT_CONTRACT,
        to_canonical_json(config.get("domains", {})),
    )
    result_path = (_mission_dir(store, args.mission_id) / "results" / f"{args.role}.json").resolve()
    result_path.parent.mkdir(parents=True, exist_ok=True)
    prompt = build_worker_prompt(prefix, policy, slice_text)
    record = spawn_worker(
        store, args.mission_id, policy, prompt, work_dir,
        slot_index=args.slot_index if args.slot_index is not None else state.spawns_used,
        command_override=command, dispatch_mode=dispatch,
    )
    _emit({"ok": True, "spawn": record, "result_path": result_path})
    return EXIT_OK


def cmd_wait(args: argparse.Namespace) -> int:
    validate_role(args.role)
    store = LedgerStore(args.squad_dir)
    with store.transaction() as tx:
        state = _state_in(tx, args.mission_id)
    worker = state.workers.get(args.role)
    if worker is None:
        raise ValueError(f"No such worker: {args.role}")
    details = worker.get("details", {})
    report = {"mission_id": args.mission_id, "role": args.role, "state": worker["state"]}
    in_terminal = details.get("dispatch_mode") == "herdr-core"
    if not (details.get("terminal_id") if in_terminal else details.get("pid")):
        # SPAWNING without a pid: the launcher is mid-launch, or it crashed.
        _emit({"ok": False, **report, "launched": False})
        return EXIT_GATE_BLOCKED

    # Checked against the recorded start time, so a recycled pid is never waited on or killed.
    if in_terminal:
        running = any(
            t["live"] and t["terminal_id"] == details["terminal_id"]
            for t in herdr.list_mission_terminals(args.mission_id)
        )
    else:
        running = owns_group(details["pid"], details["pgid"], details.get("pid_start"))
    if args.no_block or not running:
        _emit({"ok": True, **report, "launched": True, "alive": running})
        return EXIT_OK

    def limit(requested: float | None, budget: int) -> float:
        return budget if requested is None else min(requested, budget)  # may only tighten

    record = SpawnRecord(
        mission_id=args.mission_id, role=args.role, spawn_token=details["spawn_token"],
        harness=details.get("harness", ""), provider_family=details.get("provider_family", ""),
        pid=details.get("pid") or 0, pgid=details.get("pgid") or 0, command=(),
        log_path=Path(details["log_path"]), prompt_path=Path(details.get("prompt_path", "")),
        terminal_id=details.get("terminal_id"), dispatch_mode=details.get("dispatch_mode", "headless"),
    )
    spawned = datetime.fromisoformat(worker["spawned_at"].replace("Z", "+00:00"))
    age = (datetime.fromisoformat(utc_now().replace("Z", "+00:00")) - spawned).total_seconds()
    outcome = wait_worker(
        record,
        wall_timeout_s=max(0.0, limit(args.wall_timeout, state.budget.wall_timeout_s) - age),
        no_output_stall_s=limit(args.stall, state.budget.no_output_stall_s),
        poll_interval_s=args.poll_interval,
    )
    failure = "wall_timeout" if outcome.timed_out else "no_output_stall" if outcome.stalled else None
    with store.transaction() as tx:
        current = _state_in(tx, args.mission_id)
        latest = current.workers[args.role]
        if (
            failure
            and current.status == "ACTIVE"
            and args.role in active_workers(current)
            and latest["details"].get("spawn_token") == record.spawn_token
        ):
            tx.append(args.mission_id, EventType.WORKER_FAIL, {"reason": failure}, args.role)
            current = _state_in(tx, args.mission_id)
    _emit({"ok": failure is None, **report, "state": current.workers[args.role]["state"], "outcome": outcome})
    return EXIT_GATE_BLOCKED if failure else EXIT_OK


def _loser_record(mission_id: str, role: str, details: dict[str, Any]) -> SpawnRecord:
    # terminate_losers signals any live pgid, so pass one only if the group is still ours.
    pid, pgid = details.get("pid"), details.get("pgid")
    ours = bool(pid and pgid) and owns_group(pid, pgid, details.get("pid_start"))
    return SpawnRecord(
        mission_id=mission_id, role=role, spawn_token=details.get("spawn_token", ""),
        harness=details.get("harness", ""), provider_family=details.get("provider_family", ""),
        pid=pid if ours else 0, pgid=pgid if ours else 0, command=(),
        log_path=Path(details.get("log_path", "")), prompt_path=Path(details.get("prompt_path", "")),
        terminal_id=details.get("terminal_id"), dispatch_mode=details.get("dispatch_mode", "headless"),
    )


def _reap_losers(store: LedgerStore, mission_id: str, winner: str) -> int:
    with store.transaction() as tx:
        state = _state_in(tx, mission_id)
    if state.status != "ACTIVE":
        raise ValueError(f"Mission already finished: {mission_id}")
    if winner not in state.workers:
        raise ValueError(f"No such worker: {winner}")
    reaped, errors = [], []
    for role in active_workers(state):
        if role == winner:
            continue
        try:  # one stuck loser must not leave the others running
            record = _loser_record(mission_id, role, state.workers[role].get("details", {}))
            terminate_losers([record], winner)
            reap_worker(store, mission_id, role, "loser")  # confirms the kill, then records it
        except (herdr.HerdrError, OSError, RuntimeError, ValueError) as exc:
            errors.append(f"{role}: {exc}")
        else:
            reaped.append(role)
    if errors:
        raise RuntimeError(f"Reaped {reaped}; failed: {'; '.join(errors)}")
    _emit({"ok": True, "winner": winner, "reaped": reaped})
    return EXIT_OK


def cmd_reap(args: argparse.Namespace) -> int:
    if (args.role is None) == (args.winner is None):
        raise ValueError("Give exactly one of --role and --winner")
    if args.winner is not None:
        return _reap_losers(LedgerStore(args.squad_dir), args.mission_id, validate_role(args.winner))
    reason = "reaped by lead" if args.reason is None else args.reason
    reap_worker(LedgerStore(args.squad_dir), args.mission_id, args.role, reason)
    _emit({"ok": True, "mission_id": args.mission_id, "role": args.role, "reason": reason})
    return EXIT_OK


def cmd_doctor(args: argparse.Namespace) -> int:
    report = run_doctor(args.config)
    _emit(report)
    return EXIT_OK if report["ok"] else EXIT_GATE_BLOCKED


def cmd_install_skills(args: argparse.Namespace) -> int:
    report = install_skills(args.target, dry_run=args.dry_run)
    _emit(report)
    return EXIT_OK if report["ok"] else EXIT_GATE_BLOCKED


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="asw", description="agent-swarm control plane")
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name: str, handler: Any, mission: str | None = "required") -> argparse.ArgumentParser:
        sub = commands.add_parser(name)
        sub.set_defaults(handler=handler)
        sub.add_argument("--squad-dir", default=".squad")
        if mission:
            sub.add_argument("--mission-id", required=mission == "required")
        return sub

    init = add("init", cmd_init)
    init.add_argument("--objective", required=True)
    init.add_argument("--done", required=True)
    init.add_argument("--playbook", choices=PLAYBOOKS, default="investigate")

    add("status", cmd_status, "optional").add_argument("--write-resume", action="store_true")
    add("log", cmd_log, "optional")

    complete = add("complete", cmd_complete)
    complete.add_argument("--role", required=True)
    complete.add_argument("--result-file")

    fail = add("fail", cmd_fail)
    fail.add_argument("--role", required=True)
    fail.add_argument("--reason", required=True)

    decide = add("decide", cmd_decide)
    for flag in ("--role", "--what", "--why", "--evidence", "--result"):
        decide.add_argument(flag, required=True)

    watch = add("watch", cmd_watch, "optional")
    watch.add_argument("--interval", type=float, default=1.0)
    watch.add_argument("--once", action="store_true")

    finish = add("finish", cmd_finish)
    for flag in ("--base-repo", "--head-repo", "--held-out-bundle", "--g3-cmd-json"):
        finish.add_argument(flag)
    finish.add_argument("--g3-timeout", type=float, default=120.0)
    finish.add_argument("--check-herdr", action="store_true", help="also require no live herdr-core terminal")
    finish.add_argument("--allowed-prefix", action="append", help="file path or directory prefix G3 may apply")
    finish.add_argument("--config")

    verify = add("verify", cmd_verify)
    verify.add_argument("--role")
    verify.add_argument("--claim-id")
    # dest differs because "command" already names the subcommand
    verify.add_argument("--command", dest="command_line")
    verify.add_argument("--claim", action="append", metavar="ROLE:CLAIM_ID",
                        help="replay the claim's own evidence command; repeat for more")
    for flag in ("--base-dir", "--head-dir", "--artifact", "--artifact-hash", "--t0", "--t1"):
        verify.add_argument(flag)
    verify.add_argument("--timeout", type=float, default=60.0)

    plan = add("plan", cmd_plan)
    plan.add_argument("--pair", action="append", default=[], help="AUTHOR_FAMILY:REVIEWER_FAMILY")
    plan.add_argument("--checklist", action="append", default=[],
                      help="required row, TEXT or CLAIM_ID=TEXT; repeat for more")
    plan.add_argument("--wave", type=int)
    plan.add_argument("--config")
    plan.add_argument("--held-out-bundle")
    for name, kind in BUDGET_FLAGS.items():
        plan.add_argument("--" + name.replace("_", "-"), type=kind)

    checklist = add("checklist", cmd_checklist)
    checklist.add_argument("--resolve", metavar="ID")

    bundle = add("bundle", cmd_bundle, None)
    bundle.add_argument("action", choices=("lock",))
    bundle.add_argument("--repo-root", required=True)
    bundle.add_argument("--out", required=True)
    bundle.add_argument("paths", nargs="+", metavar="PATH")

    spawn = add("spawn", cmd_spawn)
    spawn.add_argument("--role", required=True)
    spawn.add_argument("--domain", default="codebase_readonly")
    slice_source = spawn.add_mutually_exclusive_group(required=True)
    slice_source.add_argument("--slice")
    slice_source.add_argument("--slice-file")
    for flag in ("--provider", "--model", "--effort", "--config", "--command-json"):
        spawn.add_argument(flag)
    spawn.add_argument("--role-profile")
    spawn.add_argument("--dispatch", choices=("headless", "herdr-core"))
    spawn.add_argument("--work-dir", default=".")
    spawn.add_argument("--slot-index", type=int)

    wait = add("wait", cmd_wait)
    wait.add_argument("--role", required=True)
    wait.add_argument("--wall-timeout", type=float)
    wait.add_argument("--stall", type=float)
    wait.add_argument("--poll-interval", type=float, default=0.2)
    wait.add_argument("--no-block", action="store_true")

    reap = add("reap", cmd_reap)
    reap.add_argument("--role")
    reap.add_argument("--winner", help="reap every other active worker, reason 'loser'")
    reap.add_argument("--reason")

    scrub = add("scrub", cmd_scrub)
    scrub.add_argument("--role", required=True)

    doctor = commands.add_parser("doctor")
    doctor.set_defaults(handler=cmd_doctor)
    doctor.add_argument("--config")

    install = commands.add_parser("install-skills")
    install.set_defaults(handler=cmd_install_skills)
    install.add_argument("--target", action="extend", nargs="+", metavar="DIR")
    install.add_argument("--dry-run", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    try:
        return args.handler(args)
    except (BudgetExceededError, PremiseStopError) as exc:
        _emit({"ok": False, "error": type(exc).__name__, "message": str(exc)})
        return EXIT_GATE_BLOCKED
    except (ValueError, OSError, RuntimeError, sqlite3.Error, KeyError, TypeError) as exc:
        _emit({"ok": False, "error": type(exc).__name__, "message": str(exc)})
        return EXIT_ERROR


# --- agent-swarm launcher ---------------------------------------------------


def _runtime_config(cwd: Path, env: Mapping[str, str] | None = None) -> dict[str, str]:
    """``[runtime]`` from the layered config, over defaults."""
    config = {"herdr_session": DEFAULT_SESSION, "default_lead": "claude"}
    runtime = resolve_config(cwd, env=env).get("runtime", {})
    config.update({key: runtime[key] for key in config if key in runtime})
    return config


def detect_mode(env: Mapping[str, str]) -> str:
    if env.get("HERDR_ENV") == "1":
        return "herdr"
    if env.get("HC_TERMINAL_SOCKET"):
        return "herdr-core"
    return "outside"


def build_launch_plan(
    prompt: str | None,
    lead: str | None,
    squad_dir: str,
    env: Mapping[str, str],
    cwd: Path,
) -> dict[str, Any]:
    """Describe the launch without touching anything but the config files."""
    config = _runtime_config(cwd, env)
    lead = lead or config["default_lead"]
    if lead not in LEADS:
        raise ValueError(f"Unsupported lead {lead!r}; choose one of {', '.join(LEADS)}")
    mode = detect_mode(env)
    session = config["herdr_session"]
    squad_path = str((cwd / squad_dir).resolve())
    # The new pane may not inherit this environment, so name the interpreter.
    watch_argv = [
        sys.executable,
        "-m",
        "asw.cli",
        "watch",
        "--squad-dir",
        squad_path,
    ]
    first_message = "Use the agent-swarm-skill skill to lead an agent-swarm mission."
    if prompt:
        first_message += f" Objective: {prompt}"
    lead_argv = [lead, "-i", first_message] if lead == "agy" else [lead, first_message]

    plan: dict[str, Any] = {
        "mode": mode,
        "session": session,
        "lead": lead,
        "prompt": prompt,
        "cwd": str(cwd),
        "watch_argv": watch_argv,
        "lead_argv": lead_argv,
    }
    if mode == "herdr":
        plan["steps"] = [
            {"id": "split", "argv": ["herdr", "pane", "split", "--current", "--direction", "right",
                                     "--cwd", str(cwd), "--no-focus"]},
            {"id": "watch", "argv": ["herdr", "pane", "run", "<watch_pane_id>", shlex.join(watch_argv)]},
            {"id": "lead", "argv": lead_argv, "exec": True},
        ]
    elif mode == "herdr-core":
        split = {"argv": watch_argv, "folder": str(cwd), "place": "right"}
        plan["steps"] = [
            {"id": "watch", "argv": ["herdr-app", "do", "terminal.open", to_canonical_json(split)]},
            {"id": "lead", "argv": lead_argv, "exec": True},
        ]
    else:
        plan["steps"] = [{"id": "attach", "argv": ["herdr", "--session", session], "exec": True}]
        plan["note"] = "Outside Herdr: attaches to the session; run agent-swarm again inside it."
    return plan


def _execute_plan(plan: dict[str, Any]) -> int:
    pane_id = ""
    if "note" in plan:
        print(plan["note"], file=sys.stderr)
        if plan["prompt"]:
            print(f"Prompt not forwarded: {plan['prompt']}", file=sys.stderr)
        input("Press Enter to attach... ")
    for step in plan["steps"]:
        argv = [pane_id if part == "<watch_pane_id>" else part for part in step["argv"]]
        if step.get("exec"):
            sys.stdout.flush()
            os.execvp(argv[0], argv)  # replaces this process
        try:
            done = subprocess.run(argv, capture_output=True, text=True, check=True, timeout=30)
            if step["id"] == "split":
                pane_id = json.loads(done.stdout)["result"]["pane"]["pane_id"]
        except (OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
            # The dashboard is optional; the lead still starts.
            print(f"agent-swarm: could not open the watch pane ({exc})", file=sys.stderr)
            return _execute_plan({**plan, "steps": plan["steps"][-1:]})
    return EXIT_OK


def agent_swarm_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent-swarm", description="Open a lead + ledger-watch layout")
    parser.add_argument("prompt", nargs="?")
    parser.add_argument("--lead", choices=LEADS)
    parser.add_argument("--squad-dir", default=".squad")
    parser.add_argument("--dry-run", action="store_true", help="print the launch plan; change nothing")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    try:
        plan = build_launch_plan(args.prompt, args.lead, args.squad_dir, os.environ, Path.cwd())
        if args.dry_run:
            _emit(plan)
            return EXIT_OK
        return _execute_plan(plan)
    except (ValueError, OSError, EOFError) as exc:
        _emit({"ok": False, "error": type(exc).__name__, "message": str(exc)})
        return EXIT_ERROR
    except KeyboardInterrupt:
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
