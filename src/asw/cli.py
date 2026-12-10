"""``asw`` control-plane CLI and the ``agent-swarm`` Herdr launcher (stdlib only)."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping

from asw import herdr, resources
from asw.guard import GUARD_ENFORCEMENT_NOTE, guard_worker_result, wrap_untrusted_output
from asw.policy import (
    _canonical_provider as canonical_provider,
    assert_cross_vendor,
    build_shared_prefix,
    build_worker_policy,
    build_worker_prompt,
    enforce_inline_caps,
    load_config,
    resolve_harness,
    resolve_role_model,
    strip_vendor_labels,
)
from asw.schema import (
    ClaimVerdict,
    EventType,
    EvidenceMode,
    EvidenceRecord,
    LedgerEvent,
    MissionState,
    to_canonical_json,
)
from asw.spawn import (
    BudgetExceededError,
    PremiseStopError,
    SpawnRecord,
    check_g1_liveness,
    collect_worker_result,
    host_usage,
    mission_state,
    model_effort_flags,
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
    assert_local_filesystem,
    active_workers,
    claim_key,
    one_line,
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
    '"artifacts": [str], "blocked_reason": str | null}. Print it as your final output; '
    "the host records it, along with the tokens and cost it observes."
)
DEFAULT_ALLOWED_PREFIXES = ("src/",)
DEFAULT_SESSION = "agent-swarm"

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


INLINE_PER_WORKER, INLINE_PER_WAVE = 2000, 6000


def _capped_status(state: MissionState, spill_dir: Path) -> dict[str, Any]:
    """The state as JSON with worker summaries held to 2,000 characters each and 6,000 together.

    Overflow goes to ``<spill_dir>/<role>.txt``; the row keeps the SHA-256 of the full text.
    """
    data = json.loads(to_canonical_json(state))
    summaries = {role: worker["summary"] for role, worker in data["workers"].items()
                 if isinstance(worker.get("summary"), str)}
    capped = enforce_inline_caps(
        summaries, spill_dir, per_worker_cap=INLINE_PER_WORKER, wave_cap=INLINE_PER_WAVE
    )
    for role, entry in capped.items():
        worker = data["workers"][role]
        worker["summary"] = entry["inline"]
        if entry["truncated"]:
            worker.update(summary_truncated=True, summary_spill_path=entry["spill_path"],
                          summary_sha256=entry["sha256"], summary_chars=entry["original_chars"])
    data["inline_caps"] = {"per_worker": INLINE_PER_WORKER, "per_wave": INLINE_PER_WAVE,
                           "spill_dir": str(spill_dir)}
    return data


def cmd_status(args: argparse.Namespace) -> int:
    store = LedgerStore(args.squad_dir)
    mission_id = _resolve_mission(store, args.mission_id)
    if args.write_resume:
        with store.transaction() as tx:  # lock held so an older snapshot cannot overwrite a newer one
            state = _state_in(tx, mission_id)
            write_resume_md(state, _mission_dir(store, mission_id) / "resume.md")
    else:
        state = mission_state(store.events(mission_id))
    if args.inline_caps or args.spill_dir:
        spill_dir = Path(args.spill_dir) if args.spill_dir else _mission_dir(store, mission_id) / "spills"
        _emit(_capped_status(state, spill_dir))
    else:
        _emit(state)
    return EXIT_OK


def cmd_scrub(args: argparse.Namespace) -> int:
    """Strip vendor names from text, so an ``arena`` judge scores answers blind."""
    if (args.file is None) == (args.text is None):
        raise ValueError("Give exactly one of --file or --text")
    text = Path(args.file).read_text(encoding="utf-8") if args.file is not None else args.text
    scrubbed = strip_vendor_labels(text)
    marker = strip_vendor_labels("OpenAI")
    redactions = scrubbed.count(marker) - text.count(marker)
    if args.out is None:
        _emit({"ok": True, "scrubbed": scrubbed, "redactions": redactions})
        return EXIT_OK
    out = Path(args.out)
    if args.file is not None and out.resolve() == Path(args.file).resolve():
        raise ValueError("--out must not overwrite --file")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(scrubbed, encoding="utf-8")
    _emit({"ok": True, "out": out.resolve(), "redactions": redactions})
    return EXIT_OK


def cmd_log(args: argparse.Namespace) -> int:
    _emit(LedgerStore(args.squad_dir).events(args.mission_id))
    return EXIT_OK


def cmd_complete(args: argparse.Namespace) -> int:
    """Record a worker's result.

    Without ``--result-file`` the host collects it from the worker's own output and writes
    ``results/<role>.json`` itself. Tokens and cost are always the host's own observation
    when the worker's CLI output has any; only a result with none keeps the file's numbers.
    """
    validate_role(args.role)

    def reject_constant(name: str) -> None:
        raise ValueError(f"Non-finite number in result file: {name}")

    store = LedgerStore(args.squad_dir)
    with store.transaction() as tx:
        if _state_in(tx, args.mission_id).status != "ACTIVE":
            raise ValueError(f"Mission already finished: {args.mission_id}")
    if args.result_file is None:
        _, data, _, _ = collect_worker_result(store, args.mission_id, args.role, squad_dir=args.squad_dir)
    else:
        data = json.loads(Path(args.result_file).read_text(encoding="utf-8"), parse_constant=reject_constant)
        tokens, cost = host_usage(store, args.mission_id, args.role)
        if isinstance(data, dict) and (tokens or cost):
            data = {**data, "tokens_used": tokens, "cost_usd": cost}
    result, flags = guard_worker_result(data)
    if result.role != args.role:
        raise ValueError(f"Result role {result.role!r} does not match --role {args.role!r}")
    extra: dict[str, Any] = {"anomaly_flags": flags}
    if flags:
        extra["guard_note"] = GUARD_ENFORCEMENT_NOTE
    return _append_worker_event(
        args, EventType.WORKER_COMPLETE, {"result": result, "anomaly_flags": flags}, extra,
        after_commit=lambda state: _discard_worker_terminal(state, args.role),
    )


def _discard_worker_terminal(state: MissionState, role: str) -> dict[str, Any]:
    """Best effort: the completion is already recorded, and G1 still sees a survivor."""
    details = state.workers.get(role, {}).get("details", {})
    if details.get("dispatch_mode") != "herdr-core" or not details.get("terminal_id"):
        return {}
    try:
        return {"herdr_cleanup": herdr.kill_and_remove_terminal(details["terminal_id"])}
    except (herdr.HerdrError, ValueError) as exc:
        return {"herdr_cleanup": {"terminal_id": details["terminal_id"], "error": str(exc)}}


def _fail_payload(store: LedgerStore, mission_id: str, role: str, reason: str) -> dict[str, Any]:
    """The failure reason plus any spend the worker's CLI output shows, so failed runs count too."""
    tokens, cost = host_usage(store, mission_id, role)
    return {"reason": reason, **({"tokens_used": tokens, "cost_usd": cost} if tokens or cost else {})}


def cmd_fail(args: argparse.Namespace) -> int:
    validate_role(args.role)
    return _append_worker_event(
        args, EventType.WORKER_FAIL, _fail_payload(LedgerStore(args.squad_dir), args.mission_id, args.role, args.reason)
    )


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


def _allowed_prefixes(given: list[str], config_path: str | None) -> tuple[str, ...]:
    """``--allowed-prefix`` flags, else ``[verify].allowed_diff_prefixes``, else ``src/``."""
    prefixes = given
    if not prefixes:
        try:
            configured = _config(config_path).get("verify", {}).get("allowed_diff_prefixes")
        except (OSError, ValueError):
            if config_path:
                raise
            configured = None
        if configured is not None and not (
            isinstance(configured, (list, tuple)) and all(isinstance(p, str) for p in configured)
        ):
            raise ValueError("[verify].allowed_diff_prefixes must be a list of strings")
        prefixes = list(configured or DEFAULT_ALLOWED_PREFIXES)
    normalized = []
    for prefix in prefixes:
        text = prefix.strip().replace("\\", "/")
        if not text.strip("/") or text.startswith("/") or ".." in text.split("/") or text in (".", "./"):
            raise ValueError(f"Unsafe --allowed-prefix: {prefix!r}")
        normalized.append(text.rstrip("/") + "/")
    return tuple(normalized)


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

    prefixes = _allowed_prefixes(args.allowed_prefix, args.config) if configured else DEFAULT_ALLOWED_PREFIXES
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


def _verdict_payload(claim_id: str, replay: Any, evidence: EvidenceRecord | None) -> dict[str, Any]:
    payload: dict[str, Any] = {"claim_id": claim_id, "verdict": replay.verdict, "reason": replay.reason}
    if evidence is not None:
        payload["evidence"] = evidence
    return json.loads(to_canonical_json(payload))


CLAIM_SPEC_KEYS = {"role", "claim_id", "command", "base_dir", "head_dir", "artifact", "artifact_hash",
                   "t0", "t1", "timeout"}


def _claim_specs(args: argparse.Namespace) -> list[dict[str, Any]]:
    """Each ``--claim`` as a full spec; ``--base-dir``, ``--head-dir`` and friends fill what it omits."""
    specs: list[dict[str, Any]] = []
    for raw in args.claim:
        text = raw.strip()
        if text.startswith("{"):
            data = json.loads(text)
            if not isinstance(data, dict) or set(data) - CLAIM_SPEC_KEYS:
                raise ValueError(f"--claim JSON may only have {sorted(CLAIM_SPEC_KEYS)}: {text}")
        else:
            parts = text.split(":", 2)
            if len(parts) != 3:
                raise ValueError(f"--claim must be a JSON object or ROLE:CLAIM_ID:COMMAND, got {raw!r}")
            data = dict(zip(("role", "claim_id", "command"), parts))
        for key in ("role", "claim_id", "command"):
            if not isinstance(data.get(key), str) or not data[key].strip():
                raise ValueError(f"--claim needs a non-empty {key}: {raw!r}")
        validate_role(data["role"])
        spec = {
            "role": data["role"], "claim_id": data["claim_id"], "command": data["command"],
            "base_dir": data.get("base_dir", args.base_dir), "head_dir": data.get("head_dir", args.head_dir),
            "artifact": data.get("artifact", args.artifact),
            "artifact_hash": data.get("artifact_hash", args.artifact_hash),
            "t0": data.get("t0", args.t0), "t1": data.get("t1", args.t1),
            "timeout": data.get("timeout", args.timeout),
        }
        if not isinstance(spec["timeout"], (int, float)) or isinstance(spec["timeout"], bool) \
                or not 0 < spec["timeout"] < float("inf"):
            raise ValueError(f"--claim timeout must be a positive number: {raw!r}")
        if any((s["role"], s["claim_id"]) == (spec["role"], spec["claim_id"]) for s in specs):
            raise ValueError(f"Claim given twice: {spec['role']}:{spec['claim_id']}")
        specs.append(spec)
    return specs


def _verify_claims(args: argparse.Namespace) -> int:
    """Replay several claims at once; the verdicts are appended in the order given.

    Exit 0 only if every claim is VERIFIED. Runs the commands unsandboxed, like single replay.
    """
    specs = _claim_specs(args)
    store = LedgerStore(args.squad_dir)

    def current_claim(tx: Any, spec: dict[str, Any]) -> Any:
        state = _state_in(tx, args.mission_id)
        if state.status != "ACTIVE":
            raise ValueError(f"Mission already finished: {args.mission_id}")
        key = claim_key(spec["role"], spec["claim_id"])
        if key not in state.claims:
            raise ValueError(f"No claim {spec['claim_id']!r} from role {spec['role']!r}")
        return state.claims[key]

    with store.transaction() as tx:
        claims = [current_claim(tx, spec) for spec in specs]

    tasks = []
    for spec, claim in zip(specs, claims):
        if spec["artifact"] is not None:
            reported = claim.evidence
            window = (spec["t0"], spec["t1"]) if spec["t0"] or spec["t1"] else (reported and reported.time_window)
            evidence = EvidenceRecord(
                command=spec["command"], mode=EvidenceMode.ARTIFACT_VERIFIED, time_window=window,
                artifact_hash=spec["artifact_hash"] or (reported and reported.artifact_hash),
            )
            tasks.append({"claim_id": spec["claim_id"], "role": spec["role"], "evidence": evidence,
                          "artifact_path": Path(spec["artifact"])})
        else:
            for name in ("base_dir", "head_dir"):
                if spec[name] is None or not Path(spec[name]).is_dir():
                    raise ValueError(f"Claim {spec['role']}:{spec['claim_id']} needs {name} to be a directory")
            tasks.append({"claim_id": spec["claim_id"], "role": spec["role"], "command": spec["command"],
                          "base_dir": Path(spec["base_dir"]), "head_dir": Path(spec["head_dir"]),
                          "timeout_s": spec["timeout"]})
    replays = replay_claims_parallel(tasks, max_workers=min(4, len(tasks)))

    payloads = []
    for spec, replay in zip(specs, replays):
        evidence = None
        if spec["artifact"] is None and replay.head_exit_code is not None:
            evidence = EvidenceRecord(
                command=spec["command"], mode=EvidenceMode.REPLAY_VERIFIED, exit_code=replay.head_exit_code,
                base_sha=git_head(Path(spec["base_dir"])), head_sha=git_head(Path(spec["head_dir"])),
            )
        payloads.append(_verdict_payload(spec["claim_id"], replay, evidence))

    events = []
    with store.transaction() as tx:
        for spec, claim in zip(specs, claims):
            if current_claim(tx, spec) != claim:  # re-completed meanwhile: that replay is about the old claim
                raise RuntimeError(f"claim {spec['role']}:{spec['claim_id']} changed during replay; verify again")
        for spec, payload in zip(specs, payloads):
            candidate = LedgerEvent(
                seq=sys.maxsize, mission_id=args.mission_id, event_type=EventType.CLAIM_VERIFIED,
                timestamp="", payload=payload, role=spec["role"],
            )
            mission_state([*tx.events(args.mission_id), candidate])  # never write an event that would not fold
            events.append(tx.append(args.mission_id, EventType.CLAIM_VERIFIED, payload, spec["role"]))
    verified = all(replay.verdict is ClaimVerdict.VERIFIED for replay in replays)
    _emit({"ok": verified, "results": [
        {"role": spec["role"], "claim_id": spec["claim_id"], "replay": replay, "event": event}
        for spec, replay, event in zip(specs, replays, events)
    ]})
    return EXIT_OK if verified else EXIT_GATE_BLOCKED


def cmd_verify(args: argparse.Namespace) -> int:
    """Replay evidence for an existing claim. Exit 0 VERIFIED, 1 not, 2 usage error.

    Runs the command unsandboxed in both directories.
    """
    if args.claim:
        if any(value is not None for value in (args.role, args.claim_id, args.command_line, args.artifact)):
            raise ValueError("--claim cannot be combined with --role, --claim-id, --command or --artifact")
        return _verify_claims(args)
    missing = [flag for flag, value in
               (("--role", args.role), ("--claim-id", args.claim_id), ("--command", args.command_line))
               if value is None]
    if missing:
        raise ValueError(f"Missing {', '.join(missing)} (or give --claim)")
    validate_role(args.role)
    artifact_mode = args.artifact is not None
    if not artifact_mode:
        if args.base_dir is None or args.head_dir is None:
            raise ValueError("Give --base-dir and --head-dir, or --artifact for a query claim")
        for directory in (args.base_dir, args.head_dir):
            if not Path(directory).is_dir():
                raise ValueError(f"Not a directory: {directory}")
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
        evidence = None
        if replay.head_exit_code is not None:
            evidence = EvidenceRecord(
                command=args.command_line,
                mode=EvidenceMode.REPLAY_VERIFIED,
                exit_code=replay.head_exit_code,
                base_sha=git_head(Path(args.base_dir)),
                head_sha=git_head(Path(args.head_dir)),
            )
    payload = _verdict_payload(args.claim_id, replay, evidence)

    with store.transaction() as tx:
        if current_claim(tx) != claim:  # re-completed meanwhile: this replay is about the old claim
            raise RuntimeError("claim changed during replay; verify again")
        # The ledger is append-only: never write an event that would not fold.
        candidate = LedgerEvent(
            seq=sys.maxsize, mission_id=args.mission_id, event_type=EventType.CLAIM_VERIFIED,
            timestamp="", payload=payload, role=args.role,
        )
        mission_state([*tx.events(args.mission_id), candidate])
        event = tx.append(args.mission_id, EventType.CLAIM_VERIFIED, payload, args.role)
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
        f"{'ROLE':<16} {'STATE':<10} {'RESULT':<8} {'HARNESS':<8} {'VENDOR':<10} {'ELAPSED':>8} {'TOKENS':>8}",
    ]
    live = set(active_workers(state))
    for role, worker in sorted(state.workers.items()):
        details = worker.get("details", {})
        elapsed = _elapsed(worker["spawned_at"], now) if role in live and "spawned_at" in worker else "-"
        lines.append(
            f"{one_line(role)[:16]:<16} {worker['state']:<10} {worker.get('result_status', '-'):<8} "
            f"{one_line(details.get('harness', '-'))[:8]:<8} "
            f"{one_line(details.get('provider_family', '-'))[:10]:<10} "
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
    """``--config``, else agentswarm.toml in the cwd, else the defaults bundled with asw."""
    return load_config(Path(path) if path else None)


_CHECKLIST_LINK = re.compile(r"^([A-Za-z0-9_.-]+)=([A-Za-z0-9_.:-]+)$")
_CHECKLIST_ID = re.compile(r"^[A-Za-z0-9_.-]+$")
_CHECKLIST_KEYS = {"id", "item", "claim_id", "required"}


def checklist_rows(items: list[str]) -> list[dict[str, Any]]:
    """Normalize ``--checklist`` values to rows with a stable ``id`` and an optional ``claim_id``.

    A value is plain text (the id is its slug), ``ID=CLAIM_ID``, or a JSON object with
    ``id``, ``item``, ``claim_id`` and ``required``.
    """
    rows: list[dict[str, Any]] = []
    for position, raw in enumerate(items, 1):
        text = raw.strip()
        if not text:
            raise ValueError("--checklist item must not be empty")
        required, claim_id = True, None
        if text.startswith("{"):
            data = json.loads(text)
            if not isinstance(data, dict) or set(data) - _CHECKLIST_KEYS:
                raise ValueError(f"--checklist JSON may only have {sorted(_CHECKLIST_KEYS)}: {text}")
            item = data.get("item") or data.get("id")
            row_id = data.get("id")
            claim_id = data.get("claim_id")
            required = data.get("required", True)
            if not isinstance(item, str) or not item.strip():
                raise ValueError(f"--checklist JSON needs an item or id: {text}")
            if not isinstance(required, bool) or not (claim_id is None or isinstance(claim_id, str) and claim_id):
                raise ValueError(f"--checklist JSON has an invalid required or claim_id: {text}")
        elif linked := _CHECKLIST_LINK.match(text):
            row_id, claim_id = linked.groups()
            item = row_id
        else:
            item, row_id = text, None
        if row_id is None:
            row_id = re.sub(r"[^a-z0-9]+", "-", item.casefold()).strip("-")[:48] or f"item-{position}"
        if not _CHECKLIST_ID.match(row_id):
            raise ValueError(f"Invalid checklist id {row_id!r}: use letters, digits, '.', '_' or '-'")
        if any(row["id"] == row_id for row in rows):
            raise ValueError(f"Duplicate checklist id: {row_id!r}")
        rows.append({"id": row_id, "item": item, "required": required, **({"claim_id": claim_id} if claim_id else {})})
    return rows


def cmd_checklist(args: argparse.Namespace) -> int:
    """Resolve one planned checklist row, so Gate G2 can clear through the CLI."""
    role = validate_role(args.role) if args.role else None
    store = LedgerStore(args.squad_dir)
    with store.transaction() as tx:
        state = _state_in(tx, args.mission_id)
        if state.status != "ACTIVE":
            raise ValueError(f"Mission already finished: {args.mission_id}")
        known = [row.get("id") for row in state.checklist]
        if args.resolve not in known:
            raise ValueError(f"No checklist item {args.resolve!r}; planned: {known}")
        event = tx.append(
            args.mission_id, EventType.CHECKLIST_RESOLVED,
            {"item_id": args.resolve, "resolved_by": role}, role,
        )
    _emit({"ok": True, "event": event})
    return EXIT_OK


def cmd_bundle_lock(args: argparse.Namespace) -> int:
    """Copy held-out files out of the repository into a read-only, hashed bundle."""
    manifest = lock_held_out_bundle(
        [Path(path) for path in args.paths], Path(args.out), repo_root=Path(args.repo_root)
    )
    bundle = Path(args.out).resolve()
    _emit({
        "ok": True,
        "bundle_dir": bundle,
        "manifest_sha256": bundle_digest(bundle),
        "file_count": len(manifest["files"]),
    })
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
        payload["checklist"] = checklist_rows(args.checklist)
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


def _resolve_spawn_model(args: argparse.Namespace, config: dict[str, Any]) -> tuple[str, str, str | None]:
    """``(provider, model, effort)`` from the flags, constrained to the role profile's configured models."""
    roles = config.get("roles", {})
    profile = args.role_profile or (args.role if args.role in roles else "worker")
    if args.role_profile and args.role_profile not in roles:
        raise ValueError(f"Unknown role profile: {args.role_profile!r}")
    provider, configured_model, effort = resolve_role_model(
        profile, args.provider, config=config, effort_override=args.effort
    )
    if args.model:
        defaults = roles.get(profile, {})
        allowed = {configured_model}
        if provider == defaults.get("provider_family") and defaults.get("model"):
            allowed.add(defaults["model"])
        if args.model not in allowed:
            raise ValueError(
                f"Model {args.model!r} is not allowed for role profile {profile!r} and provider {provider!r}; "
                f"configured: {', '.join(sorted(allowed))}"
            )
        return provider, args.model, effort
    return provider, configured_model, effort


REVIEWER_PREFIXES = ("challenger", "judge", "reviewer")


def _reviewer_like(name: str | None) -> bool:
    return bool(name) and name.casefold().startswith(REVIEWER_PREFIXES)


def check_cross_vendor_spawn(
    state: MissionState, role: str, provider_family: str, *, role_profile: str | None, reviewing: str | None
) -> None:
    """Refuse, before anything launches, a reviewer on the same provider as the work it reviews (I7).

    A worker is a reviewer when it is spawned ``--reviewing`` someone, or when its role or
    role profile starts with challenger, judge or reviewer. It must differ from the provider of
    ``--reviewing``, or else of every author (every other non-reviewer worker); and when the
    mission planned ``--pair AUTHOR:REVIEWER`` it must be the planned reviewer of that author.
    Before any author exists, it may not use a planned author family unless that family is
    also a planned reviewer. The check is symmetric: an author (any other role) may not use
    the provider of a reviewer-like worker that already exists.
    """
    provider = provider_family.strip().casefold()
    pairs = [tuple(pair) for pair in state.cross_vendor_pairs]

    def provider_of(name: str) -> str | None:
        family = state.workers.get(name, {}).get("details", {}).get("provider_family")
        return family.strip().casefold() if isinstance(family, str) else None

    if not (reviewing or _reviewer_like(role) or _reviewer_like(role_profile)):
        # An author spawned after its reviewer: the order must not matter.
        for name in state.workers:
            family = provider_of(name)
            if name != role and _reviewer_like(name) and family:
                try:
                    assert_cross_vendor(provider, family)
                except ValueError as exc:
                    raise ValueError(f"{exc}: {role} ({provider}) would be reviewed by {name} ({family})") from exc
        return

    if reviewing is not None:
        validate_role(reviewing)
        if reviewing not in state.workers:
            raise ValueError(f"--reviewing names no such worker: {reviewing}")
        authors = {reviewing: provider_of(reviewing)}
        if authors[reviewing] is None:
            raise ValueError(f"No provider recorded for {reviewing}; cannot check cross-vendor independence")
    else:
        authors = {name: provider_of(name) for name in state.workers
                   if name != role and not _reviewer_like(name) and provider_of(name)}
    for author, family in authors.items():
        try:
            assert_cross_vendor(family, provider)
        except ValueError as exc:
            raise ValueError(f"{exc}: {role} ({provider}) would review {author} ({family})") from exc
        planned = [reviewer for planned_author, reviewer in pairs if planned_author == family]
        if planned and provider not in planned:
            raise ValueError(
                f"Planned pairs give {family} the reviewer(s) {', '.join(planned)}, not {provider} ({role})"
            )
    if not authors and pairs:
        author_families = {author for author, _ in pairs}
        reviewer_families = {reviewer for _, reviewer in pairs}
        if provider in author_families and provider not in reviewer_families:
            raise ValueError(f"{role} ({provider}) is on a planned author family; planned reviewers: "
                             f"{', '.join(sorted(reviewer_families))}")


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
    policy = build_worker_policy(
        args.role, args.domain, provider, model, config=config,
        role_profile=args.role_profile or (args.role if args.role in config.get("roles", {}) else "worker"),
        effort=effort, worktree_path=work_dir,
    )
    slice_text = args.slice if args.slice is not None else Path(args.slice_file).read_text(encoding="utf-8")

    store = LedgerStore(args.squad_dir)
    with store.transaction() as tx:
        state = _state_in(tx, args.mission_id)
    check_cross_vendor_spawn(
        state, args.role, policy.provider_family,
        role_profile=args.role_profile or (args.role if args.role in config.get("roles", {}) else None),
        reviewing=args.reviewing,
    )
    prefix = build_shared_prefix(
        resources.default_doctrine_text("worker.md"),
        state.objective,
        state.done_predicate,
        RESULT_CONTRACT,
        to_canonical_json(config.get("domains", {})),
    )
    result_path = (_mission_dir(store, args.mission_id) / "results" / f"{args.role}.json").resolve()
    result_path.parent.mkdir(parents=True, exist_ok=True)
    prompt = build_worker_prompt(
        prefix, policy,
        f"{slice_text}\n\nPrint your result JSON as your final output. Do not write result files: "
        f"the host records it as {result_path.name}.",
    )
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
        effort=details.get("effort"),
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
    failed = _fail_payload(store, args.mission_id, args.role, failure) if failure else None  # read before locking
    with store.transaction() as tx:
        current = _state_in(tx, args.mission_id)
        latest = current.workers[args.role]
        if (
            failure
            and current.status == "ACTIVE"
            and args.role in active_workers(current)
            and latest["details"].get("spawn_token") == record.spawn_token
        ):
            tx.append(args.mission_id, EventType.WORKER_FAIL, failed, args.role)
            current = _state_in(tx, args.mission_id)
    _emit({"ok": failure is None, **report, "state": current.workers[args.role]["state"], "outcome": outcome})
    return EXIT_GATE_BLOCKED if failure else EXIT_OK


def cmd_reap(args: argparse.Namespace) -> int:
    if args.winner is not None:
        if args.role is not None:
            raise ValueError("Give --role or --winner, not both")
        return _reap_race_losers(args)
    if args.role is None:
        raise ValueError("Give --role, or --winner to end the losers of a race")
    reap_worker(LedgerStore(args.squad_dir), args.mission_id, args.role, args.reason)
    _emit({"ok": True, "mission_id": args.mission_id, "role": args.role, "reason": args.reason})
    return EXIT_OK


def _spawn_record(mission_id: str, role: str, worker: dict[str, Any]) -> SpawnRecord:
    details = worker.get("details", {})
    return SpawnRecord(
        mission_id=mission_id, role=role, spawn_token=details.get("spawn_token", ""),
        harness=details.get("harness", ""), provider_family=details.get("provider_family", ""),
        pid=details.get("pid") or 0, pgid=details.get("pgid") or 0, command=(),
        log_path=Path(details.get("log_path", "")), prompt_path=Path(details.get("prompt_path", "")),
        terminal_id=details.get("terminal_id"), dispatch_mode=details.get("dispatch_mode", "headless"),
        effort=details.get("effort"),
    )


def _reap_race_losers(args: argparse.Namespace) -> int:
    """End every active worker but the winner, then record a ``race_loser`` reap for each."""
    validate_role(args.winner)
    store = LedgerStore(args.squad_dir)
    with store.transaction() as tx:
        state = _state_in(tx, args.mission_id)
    if state.status != "ACTIVE":
        raise ValueError(f"Mission already finished: {args.mission_id}")
    if args.winner not in state.workers:
        raise ValueError(f"No such worker: {args.winner}")
    losers = [role for role in active_workers(state) if role != args.winner]
    records = []
    for role in losers:
        record = _spawn_record(args.mission_id, role, state.workers[role])
        details = state.workers[role].get("details", {})
        # A recycled pid must never be signalled: only groups whose recorded start time still matches.
        if record.dispatch_mode == "herdr-core" or owns_group(record.pid, record.pgid, details.get("pid_start")):
            records.append(record)
    terminated = terminate_losers(records, args.winner)
    for role in losers:  # also finishes anything the quick kill missed, and appends WORKER_REAP
        reap_worker(store, args.mission_id, role, "race_loser")
    _emit({"ok": True, "mission_id": args.mission_id, "winner": args.winner,
           "terminated": terminated, "reaped": losers, "reason": "race_loser"})
    return EXIT_OK


AGENT_CLIS = ("claude", "codex", "agy", "pi")
HERDR_CLIS = ("herdr", "herdr-core")
SKILL_NAME = "agent-swarm-skill"
SKILL_DIRS = {  # target -> skills directory under the home directory
    "claude": ".claude/skills",
    "codex": ".codex/skills",
    "agy": ".gemini/config/skills",
    "pi": ".pi/agent/skills",
}
SKILL_FILES = ("SKILL.md", "playbooks/implement.md")


def _check_local_fs(squad_dir: Path) -> dict[str, Any]:
    probe = Path(squad_dir).resolve()
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent  # the ledger directory need not exist yet
    try:
        assert_local_filesystem(probe)
    except ValueError as exc:
        return {"ok": False, "path": probe, "error": str(exc)}
    return {"ok": True, "path": probe}


def _check_config_provider(value: Any, field: str) -> None:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a provider name")
    try:
        canonical_provider(value)
    except ValueError as exc:
        raise ValueError(f"{field}: {exc}") from exc


def _check_model_fields(entry: dict[str, Any], section: str, *, require_model: bool = False) -> None:
    for field in ("model", "effort"):
        if field in entry or (field == "model" and require_model):
            value = entry.get(field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"[{section}].{field} must be a non-empty string")


def _check_config(config_arg: str | None) -> dict[str, Any]:
    local = Path("agentswarm.toml")
    source = Path(config_arg) if config_arg else local if local.is_file() else "bundled"
    try:
        config = load_config(Path(config_arg) if config_arg else None)
        root = config.get("runtime", {}).get("worktree_root")
        expanded = None
        if root is not None:
            if not isinstance(root, str) or not root.strip():
                raise ValueError("[runtime].worktree_root must be a non-empty string")
            expanded = Path(os.path.expanduser(root))
            if not expanded.is_absolute():
                raise ValueError(f"[runtime].worktree_root does not expand to an absolute path: {root!r}")
        for name in ("roles", "domains", "harnesses"):
            if not isinstance(config.get(name, {}), dict):
                raise ValueError(f"[{name}] must be a table")
        for provider, harness in config.get("harnesses", {}).items():
            if not isinstance(harness, str) or not harness.strip():
                raise ValueError(f"[harnesses].{provider} must be a non-empty harness name")
            try:
                resolve_harness(provider, harness_override=harness)
            except ValueError as exc:
                raise ValueError(f"[harnesses].{provider}: {exc}") from exc
        for name, role in config.get("roles", {}).items():
            section = f"roles.{name}"
            if not isinstance(role, dict):
                raise ValueError(f"[{section}] must be a table")
            if "provider_family" in role:
                _check_config_provider(role["provider_family"], f"[{section}].provider_family")
            if "harness" in role:
                harness = role["harness"]
                if not isinstance(harness, str) or not harness.strip():
                    raise ValueError(f"[{section}].harness must be a non-empty harness name")
                try:
                    resolve_harness(role.get("provider_family") or "anthropic", harness_override=harness)
                except ValueError as exc:
                    raise ValueError(f"[{section}].harness: {exc}") from exc
            _check_model_fields(role, section)
            models = role.get("models", {})
            if not isinstance(models, dict):
                raise ValueError(f"[{section}.models] must be a table")
            for provider, entry in models.items():
                model_section = f"{section}.models.{provider}"
                _check_config_provider(provider, f"[{model_section}]")
                if not isinstance(entry, dict):
                    raise ValueError(f"[{model_section}] must be a table")
                _check_model_fields(entry, model_section, require_model=True)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {"ok": False, "source": source, "error": f"{type(exc).__name__}: {exc}"}
    return {"ok": True, "source": source, "worktree_root": expanded,
            "dispatch_mode": config.get("runtime", {}).get("dispatch_mode")}


def _skill_status(link: Path) -> dict[str, Any]:
    """Whether ``link`` is a symlink through which ``SKILL.md`` and the playbooks can be read."""
    if link.is_symlink():
        reachable = link.exists()
        missing = [name for name in SKILL_FILES if not (link / name).is_file()] if reachable else list(SKILL_FILES)
        state = "ok" if not missing else "dangling" if not reachable else "incomplete"
        return {"ok": not missing, "state": state, "path": link, "points_to": os.readlink(link),
                **({"missing": missing} if missing else {})}
    if link.exists():
        return {"ok": False, "state": "not_a_symlink", "path": link}
    return {"ok": False, "state": "missing", "path": link}


def cmd_doctor(args: argparse.Namespace) -> int:
    """Check that this machine can run a mission. Exit 0 when the ledger, config and one agent CLI work."""
    home = Path(args.home) if args.home else Path.home()
    found = {name: shutil.which(name) for name in (*AGENT_CLIS, *HERDR_CLIS)}
    available = [name for name in AGENT_CLIS if found[name]]
    local_fs, config = _check_local_fs(Path(args.squad_dir)), _check_config(args.config)
    skills = {target: _skill_status(home / relative / SKILL_NAME) for target, relative in SKILL_DIRS.items()}
    ok = local_fs["ok"] and config["ok"] and len(available) >= 1
    notes = []
    if not available:
        notes.append("No agent CLI (claude, codex, agy or pi) is on PATH.")
    elif len(available) < 2:
        notes.append("Only one agent CLI is on PATH: a cross-vendor review needs two.")
    if not any(found[name] for name in HERDR_CLIS):
        notes.append("Herdr is not installed: headless asw runs do not need it.")
    if not all(status["ok"] for status in skills.values()):
        notes.append("Run `asw install-skills` to link the skill into each CLI.")
    _emit({
        "ok": ok,
        "clis": found,
        "available_agent_clis": available,
        "two_cli_ready": len(available) >= 2,
        "herdr_available": any(found[name] for name in HERDR_CLIS),
        "local_fs": local_fs,
        "config": config,
        "skills": skills,
        "notes": notes,
    })
    return EXIT_OK if ok else EXIT_GATE_BLOCKED


def cmd_install_skills(args: argparse.Namespace) -> int:
    """Symlink the bundled skill into each CLI's skills directory. Real directories are never replaced."""
    names = list(SKILL_DIRS) if args.targets is None else [n.strip() for n in args.targets.split(",") if n.strip()]
    unknown = [name for name in names if name not in SKILL_DIRS]
    if unknown or not names:
        raise ValueError(f"--targets must be from {', '.join(SKILL_DIRS)}; got {args.targets!r}")
    source = resources.default_skill_dir()
    absent = [name for name in SKILL_FILES if not (source / name).is_file()]
    if absent:
        raise ValueError(f"Skill source {source} lacks {', '.join(absent)}")
    home = Path(args.home) if args.home else Path.home()
    plan = []
    for name in dict.fromkeys(names):
        link = home / SKILL_DIRS[name] / SKILL_NAME
        if link.exists() and not link.is_symlink():
            raise ValueError(f"{link} exists and is not a symlink; remove it yourself to install the skill")
        action = "relink" if link.is_symlink() else "link"
        plan.append((name, link, action))
    if not args.dry_run:
        for _, link, _ in plan:
            link.parent.mkdir(parents=True, exist_ok=True)
            if link.is_symlink():
                link.unlink()
            link.symlink_to(source, target_is_directory=True)
    _emit({
        "ok": True,
        "source": source,
        "installed": [{"target": name, "path": link, "action": action} for name, link, action in plan],
        "dry_run": bool(args.dry_run),
    })
    return EXIT_OK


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

    status = add("status", cmd_status, "optional")
    status.add_argument("--write-resume", action="store_true")
    status.add_argument("--inline-caps", action="store_true",
                        help="cap worker summaries at 2,000 characters each and 6,000 in all; spill the rest")
    status.add_argument("--spill-dir", help="where capped text goes (implies --inline-caps)")

    scrub = add("scrub", cmd_scrub, None)
    scrub.add_argument("--file")
    scrub.add_argument("--text")
    scrub.add_argument("--out")
    add("log", cmd_log, "optional")

    complete = add("complete", cmd_complete)
    complete.add_argument("--role", required=True)
    complete.add_argument("--result-file", help="default: collect the worker's own output")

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
    finish.add_argument("--allowed-prefix", action="append", default=[],
                        help="source prefix G3 takes from the head (repeatable; default: [verify] or src/)")
    finish.add_argument("--config")
    finish.add_argument("--check-herdr", action="store_true", help="also require no live herdr-core terminal")

    verify = add("verify", cmd_verify)
    verify.add_argument("--role")
    verify.add_argument("--claim-id")
    # dest differs because "command" already names the subcommand
    verify.add_argument("--command", dest="command_line")
    verify.add_argument("--claim", action="append", default=[],
                        help="repeatable: JSON object or ROLE:CLAIM_ID:COMMAND; replayed in parallel")
    for flag in ("--base-dir", "--head-dir", "--artifact", "--artifact-hash", "--t0", "--t1"):
        verify.add_argument(flag)
    verify.add_argument("--timeout", type=float, default=60.0)

    plan = add("plan", cmd_plan)
    plan.add_argument("--pair", action="append", default=[], help="AUTHOR_FAMILY:REVIEWER_FAMILY")
    plan.add_argument("--checklist", action="append", default=[], help="required row; repeat for more")
    plan.add_argument("--wave", type=int)
    plan.add_argument("--config")
    plan.add_argument("--held-out-bundle")
    for name, kind in BUDGET_FLAGS.items():
        plan.add_argument("--" + name.replace("_", "-"), type=kind)

    checklist = add("checklist", cmd_checklist)
    checklist.add_argument("--resolve", required=True, metavar="ITEM_ID")
    checklist.add_argument("--role")

    bundle = commands.add_parser("bundle")
    bundle_commands = bundle.add_subparsers(dest="bundle_command", required=True)
    lock = bundle_commands.add_parser("lock")
    lock.set_defaults(handler=cmd_bundle_lock)
    lock.add_argument("--repo-root", required=True)
    lock.add_argument("--out", required=True)
    lock.add_argument("paths", nargs="+")

    spawn = add("spawn", cmd_spawn)
    spawn.add_argument("--role", required=True)
    spawn.add_argument("--domain", default="codebase_readonly")
    slice_source = spawn.add_mutually_exclusive_group(required=True)
    slice_source.add_argument("--slice")
    slice_source.add_argument("--slice-file")
    for flag in ("--provider", "--model", "--effort", "--config", "--command-json"):
        spawn.add_argument(flag)
    spawn.add_argument("--role-profile")
    spawn.add_argument("--reviewing", metavar="ROLE",
                       help="the author this worker reviews; its provider must differ (default for "
                            "challenger/judge/reviewer roles: every author)")
    spawn.add_argument("--dispatch", choices=("headless", "herdr-core"))
    spawn.add_argument("--work-dir", default=".")
    spawn.add_argument("--slot-index", type=int)

    wait = add("wait", cmd_wait)
    wait.add_argument("--role", required=True)
    wait.add_argument("--wall-timeout", type=float)
    wait.add_argument("--stall", type=float)
    wait.add_argument("--poll-interval", type=float, default=0.2)
    wait.add_argument("--no-block", action="store_true")

    doctor = add("doctor", cmd_doctor, None)
    doctor.add_argument("--config")
    doctor.add_argument("--home", help="home directory to look for skill links in (default: yours)")

    install = add("install-skills", cmd_install_skills, None)
    install.add_argument("--home", help="home directory to install into (default: yours)")
    install.add_argument("--targets", help=f"comma-separated subset of {','.join(SKILL_DIRS)}")
    install.add_argument("--dry-run", action="store_true", help="show what would be linked; change nothing")

    reap = add("reap", cmd_reap)
    reap.add_argument("--role")
    reap.add_argument("--winner", help="race mode: end every other active worker as a race_loser")
    reap.add_argument("--reason", default="reaped by lead")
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


def _runtime_config(cwd: Path) -> dict[str, str]:
    """``[runtime]`` from agentswarm.toml in ``cwd`` (else the bundled defaults), over defaults.

    Read with ``load_config``, so it also works on Python 3.10, which has no TOML module.
    """
    local = Path(cwd) / "agentswarm.toml"
    try:
        runtime = load_config(local if local.is_file() else None).get("runtime", {})
    except (OSError, ValueError):
        runtime = {}
    return _launch_runtime(runtime)


def _launch_runtime(runtime: dict[str, Any]) -> dict[str, str]:
    config = {"herdr_session": DEFAULT_SESSION, "default_lead": "claude"}
    config.update({key: runtime[key] for key in config if isinstance(runtime.get(key), str)})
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
    """Describe the launch without touching anything but agentswarm.toml."""
    local = cwd / "agentswarm.toml"
    config = load_config(local if local.is_file() else resources.default_config_path())
    roles = config.get("roles", {})
    harnesses = config.get("harnesses", {})
    if not isinstance(roles, dict):
        raise ValueError("[roles] must be a table")
    if not isinstance(harnesses, dict):
        raise ValueError("[harnesses] must be a table")
    lead_role = roles.get("lead", {})
    if not isinstance(lead_role, dict):
        raise ValueError("[roles.lead] must be a table")
    models = lead_role.get("models", {})
    if not isinstance(models, dict):
        raise ValueError("[roles.lead.models] must be a table")
    runtime = _launch_runtime(config.get("runtime", {}))
    lead = lead or runtime["default_lead"]
    mode = detect_mode(env)
    session = runtime["herdr_session"]
    squad_path = str((cwd / squad_dir).resolve())
    # The new pane may not inherit this environment, so name the interpreter that has asw installed.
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
    lead_argv = [lead]
    if lead in LEADS and "lead" in roles:
        family = lead_role.get("provider_family")
        if "provider_family" in lead_role:
            _check_config_provider(family, "[roles.lead].provider_family")
        if not family or resolve_harness(family, config=config, harness_override=lead_role.get("harness")) != lead:
            family = next(
                (canonical_provider(provider) for provider, harness in harnesses.items()
                 if isinstance(harness, str) and harness.strip().casefold() == lead),
                {"claude": "anthropic", "codex": "openai", "agy": "google", "pi": "deepseek"}[lead],
            )
        if not isinstance(models.get(canonical_provider(family), {}), dict):
            raise ValueError(f"[roles.lead.models.{family}] must be a table")
        _, model, effort = resolve_role_model("lead", family, config=config)
        lead_argv.extend(model_effort_flags(lead, model, effort))
    if lead == "agy":
        lead_argv.append("-i")
    lead_argv.append(first_message)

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
    parser.add_argument("--lead", help="lead executable")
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
