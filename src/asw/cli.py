"""``asw`` control-plane CLI and the ``agent-swarm`` Herdr launcher (stdlib only)."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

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
    _check_spawnable,
    _spend,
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
                "No pre-dispatch pin for the held-out bundle: lock it with `asw start --held-out` "
                "before any worker is spawned"
            )
        tx.append(mission_id, EventType.MISSION_PLAN, {BUNDLE_PIN: digest})
    elif pinned != digest:
        raise ValueError("Held-out bundle differs from the one pinned for this mission")
    return digest


# --- commands ---------------------------------------------------------------


SQUAD = ".squad"
CURRENT = "current"
NO_MISSION = "No active mission: run asw start"
HELD_OUT_PLACEHOLDER = "[held-out bundle]"
RESERVED_WORKTREE_ROLES = frozenset({"base"})  # <worktree_root>/<mission>/base is the base worktree


def _ceilings() -> set[Path]:
    """``GIT_CEILING_DIRECTORIES``: asw, like git, never walks up into these."""
    return {Path(p).resolve() for p in os.environ.get("GIT_CEILING_DIRECTORIES", "").split(os.pathsep)
            if p and os.path.isabs(p)}


def find_squad_dir(start: Path | None = None) -> Path | None:
    """The first ``.squad`` directory at or above ``start`` (default: the cwd)."""
    here = Path(start or Path.cwd()).resolve()
    ceilings = _ceilings()
    top = git_toplevel(here)  # never past the repository: an outer .squad belongs to another project
    for directory in (here, *here.parents):
        if directory != here and directory in ceilings:
            break
        if (directory / SQUAD).is_dir():
            return directory / SQUAD
        if directory == top:
            break
    return None


def read_current(squad_dir: str | Path) -> str | None:
    """The mission id in ``.squad/current``, or None."""
    try:
        text = (Path(squad_dir) / CURRENT).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return text or None


def _write_current(squad_dir: str | Path, mission_id: str) -> None:
    path = Path(squad_dir) / CURRENT
    scratch = path.with_name(f".{CURRENT}.{os.getpid()}")
    scratch.write_text(mission_id + "\n", encoding="utf-8")
    os.replace(scratch, path)


def _clear_current(squad_dir: str | Path, mission_id: str) -> bool:
    if read_current(squad_dir) != mission_id:
        return False
    (Path(squad_dir) / CURRENT).unlink(missing_ok=True)
    return True


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("GIT_") or key == "GIT_CEILING_DIRECTORIES"}
    done = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=120, env=env)
    if check and done.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {one_line(done.stderr or done.stdout)}")
    return done


def git_toplevel(path: Path) -> Path | None:
    """The git toplevel that contains ``path``, or None outside a repository."""
    try:
        done = _git(Path(path), "rev-parse", "--show-toplevel", check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    top = done.stdout.strip()
    return Path(top).resolve() if done.returncode == 0 and top else None


def mission_slug(objective: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", objective.lower()).strip("-")[:40].rstrip("-")


def _worktree_root(config: dict[str, Any]) -> Path | None:
    root = config.get("runtime", {}).get("worktree_root")
    if root is None:
        return None
    if not isinstance(root, str) or not root.strip():
        raise ValueError("[runtime].worktree_root must be a non-empty string")
    return Path(os.path.abspath(os.path.expanduser(root)))


def _start_config_path(given: str | None) -> str | None:
    """``--config`` made absolute, else ./agentswarm.toml if present, else None (bundled defaults)."""
    if given:
        return str(Path(given).resolve())
    local = Path("agentswarm.toml")
    return str(local.resolve()) if local.is_file() else None


def _parse_pairs(values: list[str], config: dict[str, Any]) -> list[dict[str, str]]:
    pairs = []
    for pair in values:
        author, separator, reviewer = pair.partition(":")
        if not separator:
            raise ValueError(f"--pair must be AUTHOR_FAMILY:REVIEWER_FAMILY, got {pair!r}")
        resolve_harness(author, config)  # rejects unknown (for example misspelled) families
        resolve_harness(reviewer, config)
        assert_cross_vendor(author, reviewer)
        pairs.append({"author": author.strip().casefold(), "reviewer": reviewer.strip().casefold()})
    return pairs


def _lock_bundle(paths: list[str], root: Path, bundle_dir: Path) -> tuple[Path, str]:
    lock_held_out_bundle([Path(path) for path in paths], bundle_dir, repo_root=root)
    bundle = bundle_dir.resolve()
    return bundle, bundle_digest(bundle)


def _ensure_squad(squad_dir: str | Path) -> LedgerStore:
    store = LedgerStore.init(squad_dir)
    ignore = Path(squad_dir) / ".gitignore"
    if not ignore.exists():  # keep the ledger out of `git status` and out of G3's head listing
        ignore.write_text("*\n", encoding="utf-8")
    return store


def cmd_start(args: argparse.Namespace) -> int:
    """Record a mission (objective, plan, pinned bundle, defaults) and make it current."""
    if args.amend:
        return _start_amend(args)
    objective, done = args.objective, args.done
    if objective is None or not objective.strip():
        raise ValueError("asw start needs an OBJECTIVE")
    if done is None or not done.strip():
        raise ValueError("asw start needs a non-empty --done")
    mission_id = args.mission_id or mission_slug(objective)
    try:
        validate_mission_id(mission_id)
    except ValueError as exc:
        if args.mission_id:
            raise
        raise ValueError(f"Cannot make a mission id from the objective ({exc}); pass --mission-id") from exc
    squad = Path(args.squad_dir)
    current = read_current(squad)
    if args.mission_id is None and current and (squad / DB_NAME).is_file():
        events = LedgerStore(squad).events(current)
        if events and mission_state(events).status == "ACTIVE":
            raise ValueError(f"Mission {current} is still active; finish it, or pass --mission-id to start another")

    config_path = _start_config_path(args.config)
    config = _config(config_path)
    root = _worktree_root(config)
    pairs = _parse_pairs(args.pair, config)
    budget = validate_budget({name: value for name in BUDGET_FLAGS if (value := getattr(args, name)) is not None})
    checklist = checklist_rows(args.check) if args.check else None
    prefixes = list(_allowed_prefixes(args.allowed_prefix, config_path))
    g3_cmd = shlex.split(args.test) if args.test is not None else None
    if g3_cmd is not None and not g3_cmd:
        raise ValueError("--test must not be empty")
    if not args.test_timeout > 0:
        raise ValueError("--test-timeout must be positive")
    if args.base is not None and not Path(args.base).is_dir():
        raise ValueError(f"--base is not a directory: {args.base}")
    base_repo = git_toplevel(Path(args.base or ".").resolve())
    held_root = Path(args.held_out_root).resolve() if args.held_out_root else base_repo or Path.cwd().resolve()
    if (squad / DB_NAME).is_file() and LedgerStore(squad).events(mission_id):
        raise ValueError(f"Mission already exists: {mission_id}")

    base_sha = base_dir = None
    if base_repo is not None:
        if root is None:
            raise ValueError("A base worktree needs [runtime].worktree_root in the config")
        base_sha = _git(base_repo, "rev-parse", "HEAD").stdout.strip()
        base_dir = root / mission_id / "base"
        if base_dir.exists():
            raise ValueError(f"Base worktree path already exists: {base_dir}")
    bundle = given_bundle = pin = None
    if args.held_out:
        if args.bundle_dir is None and root is None:
            raise ValueError("Give --bundle-dir, or set [runtime].worktree_root")
        given_bundle = args.bundle_dir or str(root / f"{mission_id}-held-out")
        bundle, pin = _lock_bundle(args.held_out, held_root, Path(given_bundle))
    if base_dir is not None:
        base_dir.parent.mkdir(parents=True, exist_ok=True)
        _git(base_repo, "worktree", "add", "--detach", str(base_dir), base_sha)
        base_dir = base_dir.resolve()

    defaults = {
        "config": config_path,
        "base_repo": str(base_repo) if base_repo else None,
        "base_sha": base_sha,
        "base_dir": str(base_dir) if base_dir else None,
        "held_out_bundle": str(bundle) if bundle else None,
        "g3_cmd": g3_cmd,
        "g3_timeout": args.test_timeout,
        "allowed_prefixes": prefixes,
        "worktree_root": str(root) if root else None,
    }
    plan: dict[str, Any] = {"defaults": defaults}
    if checklist is not None:
        plan["checklist"] = checklist
    if pairs:
        plan["cross_vendor_pairs"] = pairs
    if budget:
        plan["budget"] = budget
    if pin:
        plan[BUNDLE_PIN] = pin
        plan["held_out_bundle_given"] = given_bundle
    store = _ensure_squad(squad)
    with store.transaction() as tx:
        if tx.events(mission_id):
            raise ValueError(f"Mission already exists: {mission_id}")
        tx.append(mission_id, EventType.MISSION_INIT,
                  {"objective": objective, "done_predicate": done, "playbook": args.playbook})
        tx.append(mission_id, EventType.MISSION_PLAN, plan)
    _write_current(squad, mission_id)
    _emit({"ok": True, "mission_id": mission_id, "squad_dir": squad.resolve(), "ledger": store.db_path.resolve(),
           "defaults": defaults, **({BUNDLE_PIN: pin} if pin else {})})
    return EXIT_OK


def _start_amend(args: argparse.Namespace) -> int:
    """The old ``plan``: checklist, pairs, wave and budgets (which only tighten after a spawn)."""
    if args.objective is not None or args.done is not None:
        raise ValueError("--amend takes no OBJECTIVE or --done")
    mission_id = args.mission_id or read_current(args.squad_dir)
    if mission_id is None:
        raise ValueError(NO_MISSION)
    store = LedgerStore(args.squad_dir)
    with store.transaction() as tx:
        state = _state_in(tx, mission_id)
    config_path = str(Path(args.config).resolve()) if args.config else state.defaults.get("config")
    config = _config(config_path)
    pairs = _parse_pairs(args.pair, config)
    budget = validate_budget({name: value for name in BUDGET_FLAGS if (value := getattr(args, name)) is not None})
    payload: dict[str, Any] = {}
    if pairs:
        payload["cross_vendor_pairs"] = pairs
    if budget:
        payload["budget"] = budget
    if args.check:
        payload["checklist"] = checklist_rows(args.check)
    if args.wave is not None:
        payload["wave"] = args.wave
    if not payload and not args.held_out:
        raise ValueError("Nothing to amend: give --check, --pair, --wave, a budget, or --held-out")
    if args.held_out:
        if state.spawns_used or state.workers:
            raise ValueError("Cannot lock a held-out bundle after the first spawn: pins never move")
        if _pinned_bundle(store.events(mission_id)):
            raise ValueError("This mission already has a pinned held-out bundle: pins never move")
        root = state.defaults.get("worktree_root") or _worktree_root(config)
        if args.bundle_dir is None and root is None:
            raise ValueError("Give --bundle-dir, or set [runtime].worktree_root")
        given = args.bundle_dir or str(Path(root) / f"{mission_id}-held-out")
        held_root = (Path(args.held_out_root).resolve() if args.held_out_root
                     else Path(state.defaults.get("base_repo") or Path.cwd()).resolve())
        bundle, pin = _lock_bundle(args.held_out, held_root, Path(given))
        payload.update({BUNDLE_PIN: pin, "held_out_bundle_given": given,
                        "defaults": {**state.defaults, "held_out_bundle": str(bundle)}})
    with store.transaction() as tx:
        state = _state_in(tx, mission_id)
        if state.status != "ACTIVE":
            raise ValueError(f"Mission already finished: {mission_id}")
        if state.spawns_used:  # budgets may only tighten once workers have run
            raised = [name for name, value in budget.items() if value > getattr(state.budget, name)]
            if raised:
                raise ValueError(f"Cannot raise budgets after the first spawn: {', '.join(raised)}")
            if args.held_out:
                raise ValueError("Cannot lock a held-out bundle after the first spawn: pins never move")
        if args.held_out:  # checked again here: another amend may have pinned, or a worker run, meanwhile
            if state.workers:
                raise ValueError("Cannot lock a held-out bundle after the first spawn: pins never move")
            if _pinned_bundle(tx.events(mission_id)):
                raise ValueError("This mission already has a pinned held-out bundle: pins never move")
        if args.wave is not None:
            limit = budget.get("max_waves", state.budget.max_waves)
            if not state.wave <= args.wave <= limit:
                raise ValueError(f"--wave must be between {state.wave} and {limit}")
        event = tx.append(mission_id, EventType.MISSION_PLAN, payload)
    _emit({"ok": True, "mission_id": mission_id, "event": event,
           **({BUNDLE_PIN: payload[BUNDLE_PIN]} if BUNDLE_PIN in payload else {})})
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
    if args.watch:
        return cmd_watch(args)
    store = LedgerStore(args.squad_dir)
    mission_id = _resolve_mission(store, args.mission_id)
    if args.events:
        _emit(store.events(mission_id))
        return EXIT_OK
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


def _guarded_result(store: LedgerStore, args: argparse.Namespace) -> tuple[Any, list[str]]:
    """The worker's result, from ``--result-file`` or from its own output, checked by the guard.

    Tokens and cost are always the host's own observation when the worker's CLI output has
    any; only a result file with none keeps the file's numbers.
    """
    def reject_constant(name: str) -> None:
        raise ValueError(f"Non-finite number in result file: {name}")

    if args.result_file is None:
        _, data, _, _ = collect_worker_result(store, args.mission_id, args.role, squad_dir=args.squad_dir)
    else:
        data = json.loads(Path(args.result_file).read_text(encoding="utf-8"), parse_constant=reject_constant)
        tokens, cost = host_usage(store, args.mission_id, args.role)
        if isinstance(data, dict) and (tokens or cost):
            data = {**data, "tokens_used": tokens, "cost_usd": cost}
    result, flags = guard_worker_result(data)
    if result.role != args.role:
        raise ValueError(f"Result role {result.role!r} does not match role {args.role!r}")
    return result, flags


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
    """``--allowed-prefix`` flags, else ``[verify].allowed_diff_prefixes``, else ``src/``.

    Each entry is a directory prefix or an exact file path: G3 takes ``src/`` and everything under it,
    and ``README.md`` (stored as ``README.md/``) as exactly that file.
    """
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


def _g3_settings(args: argparse.Namespace, defaults: Mapping[str, Any]) -> dict[str, Any] | None:
    """Base, head, bundle, command, timeout and prefixes for G3: the flags, else the mission's defaults.

    None when no held-out bundle is recorded or given. Once one is, every part must resolve.
    """
    bundle = args.held_out_bundle or defaults.get("held_out_bundle")
    if args.test is not None and args.g3_cmd_json is not None:
        raise ValueError("Give --test or --g3-cmd-json, not both")
    if bundle is None:
        given = [flag for flag, value in (("--base-repo", args.base_repo), ("--head", args.head_repo),
                                          ("--test", args.test), ("--g3-cmd-json", args.g3_cmd_json))
                 if value is not None]
        if given:
            raise ValueError(f"{', '.join(given)} need a held-out bundle (--held-out-bundle or asw start --held-out)")
        return None
    if args.g3_cmd_json is not None:
        command = json.loads(args.g3_cmd_json)
        if not (isinstance(command, list) and command and all(isinstance(c, str) for c in command)):
            raise ValueError("--g3-cmd-json must be a non-empty JSON list of strings")
    elif args.test is not None:
        command = shlex.split(args.test)
    else:
        command = defaults.get("g3_cmd")
    base = args.base_repo or defaults.get("base_dir")
    head = args.head_repo or str(git_toplevel(Path.cwd()) or Path.cwd().resolve())
    missing = [name for name, value in (("--base-repo", base), ("--test", command)) if not value]
    if missing:
        raise ValueError(f"G3 is configured by the held-out bundle but has no {' or '.join(missing)}")
    # --allowed-prefix, else [verify] of a --config given here, else as recorded at start.
    if args.allowed_prefix or args.config or not defaults.get("allowed_prefixes"):
        prefixes = _allowed_prefixes(args.allowed_prefix, args.config or defaults.get("config"))
    else:
        prefixes = _allowed_prefixes(list(defaults["allowed_prefixes"]), None)
    timeout = args.g3_timeout if args.g3_timeout is not None else defaults.get("g3_timeout") or 120.0
    return {"base": base, "head": head, "bundle": bundle, "command": command, "timeout": float(timeout),
            "prefixes": prefixes}


def _managed_worktrees(events: list[LedgerEvent], defaults: Mapping[str, Any]) -> list[str]:
    """Every worktree asw created for the mission: the workers' (newest last) and the base."""
    paths = [e.payload["work_dir"] for e in events
             if e.event_type is EventType.WORKER_SPAWNING and e.payload.get("managed_worktree")
             and e.payload.get("work_dir")]
    if defaults.get("base_dir"):
        paths.append(defaults["base_dir"])
    return list(dict.fromkeys(paths))


def _prune_worktrees(store: LedgerStore, mission_id: str) -> list[str]:
    """Remove the mission's managed worktrees (branches and the held-out bundle are kept)."""
    events = store.events(mission_id)
    defaults = mission_state(events).defaults
    base_repo = defaults.get("base_repo")
    if not base_repo or not Path(base_repo).is_dir():
        return []
    root = defaults.get("worktree_root")
    if not root:
        return []
    mission_root = (Path(root) / validate_mission_id(mission_id)).resolve()
    listing = _git(Path(base_repo), "worktree", "list", "--porcelain", check=False).stdout
    registered = {Path(line[len("worktree "):]).resolve() for line in listing.splitlines()
                  if line.startswith("worktree ")}
    removed = []
    for path in _managed_worktrees(events, defaults):
        resolved = Path(path).resolve()
        # Only worktrees under <worktree_root>/<mission> that git still knows: never a user's, never a plain dir.
        if not resolved.is_relative_to(mission_root) or resolved == mission_root or resolved not in registered:
            continue
        if _git(Path(base_repo), "worktree", "remove", "--force", path, check=False).returncode == 0:
            removed.append(path)
    _git(Path(base_repo), "worktree", "prune", check=False)
    return removed


def cmd_finish(args: argparse.Namespace) -> int:
    store = LedgerStore(args.squad_dir)
    with store.transaction() as tx:
        defaults = _state_in(tx, args.mission_id).defaults
        active = _state_in(tx, args.mission_id).status == "ACTIVE"
    out = _mission_dir(store, args.mission_id)
    g3_output: dict[str, Any] | None = None
    if active:
        settings = _g3_settings(args, defaults)
        configured = settings is not None
        # 1. Snapshot under the lock. G3 can run for minutes, so it must not hold it.
        with store.transaction() as tx:
            state = _state_in(tx, args.mission_id)
            pin = _pin_bundle(tx, args.mission_id, settings["bundle"]) if configured else None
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
                Path(settings["base"]), Path(settings["head"]), Path(settings["bundle"]), settings["command"],
                g1_result=g1, timeout_s=settings["timeout"], expected_manifest_sha256=pin,
                allowed_diff_prefixes=settings["prefixes"],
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
    pruned = _prune_worktrees(store, args.mission_id) if state.status == "FINISHED" else []
    if state.status == "FINISHED":
        _clear_current(args.squad_dir, args.mission_id)
    _emit(
        {
            "ok": True,
            "mission_id": args.mission_id,
            "status": state.status,
            "gate_results": state.gate_results,
            "artifacts": [out / "result.json", out / "resume.md", out / "decisions.tsv"],
            "pruned": pruned,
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


def _replay_dirs(state: MissionState, role: str, base_dir: str | None, head_dir: str | None) -> tuple[Any, Any]:
    """The given directories, else the recorded base worktree and the role's recorded work_dir."""
    work_dir = state.workers.get(role, {}).get("details", {}).get("work_dir")
    return base_dir or state.defaults.get("base_dir"), head_dir or work_dir


def _claim_specs(args: argparse.Namespace, state: MissionState) -> list[dict[str, Any]]:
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
        base_dir, head_dir = _replay_dirs(state, data["role"], data.get("base_dir", args.base_dir),
                                          data.get("head_dir", args.head_dir))
        spec = {
            "role": data["role"], "claim_id": data["claim_id"], "command": data["command"],
            "base_dir": base_dir, "head_dir": head_dir,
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
    store = LedgerStore(args.squad_dir)
    with store.transaction() as tx:
        specs = _claim_specs(args, _state_in(tx, args.mission_id))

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
            raise ValueError("--claim cannot be combined with ROLE CLAIM_ID COMMAND or --artifact")
        return _verify_claims(args)
    missing = [name for name, value in
               (("ROLE", args.role), ("CLAIM_ID", args.claim_id), ("COMMAND", args.command_line))
               if value is None]
    if missing:
        raise ValueError(f"Missing {', '.join(missing)}: asw verify ROLE CLAIM_ID COMMAND (or give --claim)")
    validate_role(args.role)
    store = LedgerStore(args.squad_dir)
    artifact_mode = args.artifact is not None
    if not artifact_mode:
        with store.transaction() as tx:
            args.base_dir, args.head_dir = _replay_dirs(
                _state_in(tx, args.mission_id), args.role, args.base_dir, args.head_dir)
        if args.base_dir is None or args.head_dir is None:
            raise ValueError("No recorded base or work directory: give --base-dir and --head-dir, "
                             "or --artifact for a query claim")
        for directory in (args.base_dir, args.head_dir):
            if not Path(directory).is_dir():
                raise ValueError(f"Not a directory: {directory}")
    if not args.command_line.strip():
        raise ValueError("COMMAND must not be empty")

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
            # The watch pane starts before `asw start`, so a missing ledger is not an error.
            try:
                if not (Path(args.squad_dir) / DB_NAME).is_file():
                    raise ValueError("no ledger yet")
                store = LedgerStore(args.squad_dir)
                mission_id = args.mission_id or read_current(args.squad_dir)
                events = store.events(_resolve_mission(store, mission_id))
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


def cmd_resolve(args: argparse.Namespace) -> int:
    """Resolve one planned checklist row, so Gate G2 can clear through the CLI."""
    role = validate_role(args.role) if args.role else None
    store = LedgerStore(args.squad_dir)
    with store.transaction() as tx:
        state = _state_in(tx, args.mission_id)
        if state.status != "ACTIVE":
            raise ValueError(f"Mission already finished: {args.mission_id}")
        known = [row.get("id") for row in state.checklist]
        if args.item_id not in known:
            raise ValueError(f"No checklist item {args.item_id!r}; planned: {known}")
        event = tx.append(
            args.mission_id, EventType.CHECKLIST_RESOLVED,
            {"item_id": args.item_id, "resolved_by": role}, role,
        )
    _emit({"ok": True, "event": event})
    return EXIT_OK


def _resolve_spawn_model(
    args: argparse.Namespace, config: dict[str, Any], profile: str,
) -> tuple[str, str, str | None]:
    """``(provider, model, effort)`` from the flags, constrained to the role profile's configured models."""
    roles = config.get("roles", {})
    if args.role_profile and args.role_profile not in roles:
        raise ValueError(f"Unknown role profile: {args.role_profile!r}")
    # A custom command does not use model flags and may run with a domains-only config.
    if args.command_json and not roles and args.provider and args.model:
        return canonical_provider(args.provider), args.model, args.effort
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


def _launch_limits(store: LedgerStore, mission_id: str, wall_timeout: int | None, pace: str) -> dict[str, Any]:
    """The deadline and remaining mission budget a worker is told at launch (and the ledger records).

    ``wall_timeout`` may only tighten the mission's ``wall_timeout_s``. Spend is counted as
    ``check_budgets_before_spawn`` counts it.
    """
    with store.transaction() as tx:
        events = tx.events(mission_id)
    state = mission_state(events)
    budget = state.budget
    wall = budget.wall_timeout_s
    if wall_timeout is not None:
        if wall_timeout <= 0:
            raise ValueError(f"--wall-timeout must be positive, got {wall_timeout}")
        if wall_timeout > wall:
            raise ValueError(f"--wall-timeout may only tighten the mission's wall_timeout_s ({wall}), "
                             f"got {wall_timeout}")
        wall = wall_timeout
    spent_usd, spent_tokens = _spend(events)
    deadline = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=wall)
    return {
        "deadline": deadline.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "wall_timeout_s": int(wall),
        "remaining_usd": round(max(0.0, budget.max_usd - spent_usd), 2),
        "remaining_tokens": int(max(0, budget.max_tokens - spent_tokens)),
        "pace": pace,
    }


def held_out_redactions(state: MissionState, events: list[LedgerEvent]) -> list[str]:
    """Every spelling of the mission's held-out bundle path, longest first."""
    spellings: set[str] = set()
    recorded = state.defaults.get("held_out_bundle")
    given = next((e.payload["held_out_bundle_given"] for e in reversed(events)
                  if e.event_type is EventType.MISSION_PLAN and e.payload.get("held_out_bundle_given")), None)
    for path in (recorded, given):
        if path:
            spellings.update({str(path), os.path.abspath(path), str(Path(path).resolve())})
    return sorted((s for s in spellings if s and s not in ("/", ".")), key=len, reverse=True)


def redact_held_out(text: str, spellings: list[str]) -> str:
    for spelling in spellings:
        text = text.replace(spelling, HELD_OUT_PLACEHOLDER)
    return text


def _branch_tip(repo: Path, ref: str) -> str | None:
    done = _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
    return done.stdout.strip() if done.returncode == 0 else None


def _make_worker_worktree(base_repo: Path, path: Path, branch: str, start_ref: str) -> None:
    """A fresh worktree on a new ``branch`` at ``start_ref``; an unused leftover one is replaced."""
    start = _branch_tip(base_repo, start_ref)
    if start is None:
        raise ValueError(f"--from names no commit: {start_ref}")
    tip = _branch_tip(base_repo, f"refs/heads/{branch}")
    if tip is not None and tip != start:  # refuse before anything is removed
        raise ValueError(f"Branch {branch} already has commits of its own; pass --work-dir or delete it")
    if path.exists():
        dirty = _git(path, "status", "--porcelain", check=False)
        if dirty.returncode != 0 or dirty.stdout.strip() or _branch_tip(path, "HEAD") != start:
            raise ValueError(f"{path} already exists with changes or commits of its own; "
                             f"pass --work-dir or clean it up")
        _git(base_repo, "worktree", "remove", "--force", str(path))
    _git(base_repo, "worktree", "prune", check=False)
    if tip is not None:
        _git(base_repo, "branch", "-D", branch)
    path.parent.mkdir(parents=True, exist_ok=True)
    _git(base_repo, "worktree", "add", "-b", branch, str(path), start)


def cmd_spawn(args: argparse.Namespace) -> int:
    from asw.policy import prompt_overrides

    validate_role(args.role)
    if (args.slice is None) == (args.slice_file is None):
        raise ValueError("Give exactly one of SLICE or --slice-file")
    store = LedgerStore(args.squad_dir)
    with store.transaction() as tx:
        state = _state_in(tx, args.mission_id)
        events = tx.events(args.mission_id)
    defaults = state.defaults
    config_path = args.config or defaults.get("config")
    config = _config(config_path)
    doctrine_path, include_domains = prompt_overrides(config, Path(config_path) if config_path else None)
    doctrine = (doctrine_path.read_text(encoding="utf-8") if doctrine_path
                else resources.default_doctrine_text("worker.md"))
    roles = config.get("roles", {})
    role_profile = args.role_profile or (args.role if args.role in roles else "worker")
    provider, model, effort = _resolve_spawn_model(args, config, role_profile)
    configured = config.get("runtime", {}).get("dispatch_mode")
    dispatch = args.dispatch or ("herdr-core" if configured == "herdr-core" else "headless")
    if dispatch == "herdr-core" and not herdr.is_herdr_core_available():
        raise ValueError("herdr-core dispatch needs HC_TERMINAL_SOCKET and herdr-core on PATH")
    command = None
    if args.command_json:
        command = json.loads(args.command_json)
        if not isinstance(command, list):
            raise ValueError("--command-json must be a JSON list of strings")
    domain = args.domain or ("codebase_write" if args.write else "codebase_readonly")
    managed = None
    if args.work_dir is not None:
        work_dir = Path(args.work_dir).resolve()
    elif args.write:
        if not defaults.get("base_repo") or not defaults.get("worktree_root"):
            raise ValueError("--write needs a mission started in a git repository (with "
                             "[runtime].worktree_root), or --work-dir")
        if args.role.casefold() in RESERVED_WORKTREE_ROLES:
            raise ValueError(f"Role {args.role!r} names the mission's base worktree; pick another role "
                             f"or pass --work-dir")
        work_dir = Path(defaults["worktree_root"]) / args.mission_id / args.role
        managed = {"branch": f"{args.mission_id}/{args.role}",
                   "start": args.from_ref or defaults.get("base_sha") or "HEAD"}
    else:
        work_dir = Path.cwd().resolve()
    if args.from_ref is not None and managed is None:
        raise ValueError("--from only applies to a worktree asw creates (--write without --work-dir)")
    policy = build_worker_policy(
        args.role, domain, provider, model, config=config,
        role_profile=role_profile,
        effort=effort, worktree_path=work_dir,
    )
    slice_text = args.slice if args.slice is not None else Path(args.slice_file).read_text(encoding="utf-8")
    spellings = held_out_redactions(state, events)
    check_cross_vendor_spawn(
        state, args.role, policy.provider_family,
        role_profile=role_profile,
        reviewing=args.reviewing,
    )
    limits = _launch_limits(store, args.mission_id, args.wall_timeout, args.pace)
    with store.transaction() as tx:  # refuse before creating a worktree; spawn_worker checks again
        _check_spawnable(tx, args.mission_id, args.role)
    if managed is not None:
        _make_worker_worktree(Path(defaults["base_repo"]), work_dir, managed["branch"], managed["start"])
        work_dir = work_dir.resolve()
        policy = build_worker_policy(
            args.role, domain, provider, model, config=config, role_profile=role_profile,
            effort=effort, worktree_path=work_dir,
        )
    prefix = build_shared_prefix(
        doctrine,
        redact_held_out(state.objective, spellings),
        redact_held_out(state.done_predicate, spellings),
        RESULT_CONTRACT,
        to_canonical_json(config.get("domains", {})) if include_domains else None,
    )
    result_path = (_mission_dir(store, args.mission_id) / "results" / f"{args.role}.json").resolve()
    result_path.parent.mkdir(parents=True, exist_ok=True)
    prompt = build_worker_prompt(
        prefix, policy,
        f"{redact_held_out(slice_text, spellings)}\n\nPrint your result JSON as your final output. "
        f"Do not write result files: the host records it as {result_path.name}.",
        limits,
    )
    details: dict[str, Any] = {"work_dir": str(work_dir)}
    if managed is not None:
        details.update(managed_worktree=True, branch=managed["branch"])
    record = spawn_worker(
        store, args.mission_id, policy, prompt, work_dir,
        slot_index=args.slot_index if args.slot_index is not None else state.spawns_used,
        command_override=command, dispatch_mode=dispatch, limits=limits, extra_details=details,
    )
    _emit({"ok": True, "spawn": record, "result_path": result_path, "work_dir": work_dir})
    return EXIT_OK


def _worker_running(mission_id: str, details: dict[str, Any]) -> bool:
    # Checked against the recorded start time, so a recycled pid is never waited on or killed.
    if details.get("dispatch_mode") == "herdr-core":
        return any(t["live"] and t["terminal_id"] == details["terminal_id"]
                   for t in herdr.list_mission_terminals(mission_id))
    return owns_group(details["pid"], details["pgid"], details.get("pid_start"))


def _record_if_current(
    store: LedgerStore, args: argparse.Namespace, token: str | None, event_type: EventType, payload: dict[str, Any],
) -> tuple[LedgerEvent | None, MissionState]:
    """Append only while that launch of the worker is still the active one."""
    with store.transaction() as tx:
        current = _state_in(tx, args.mission_id)
        latest = current.workers[args.role]
        if (current.status == "ACTIVE" and args.role in active_workers(current)
                and latest.get("details", {}).get("spawn_token") == token):
            event = tx.append(args.mission_id, event_type, payload, args.role)
            return event, _state_in(tx, args.mission_id)
    return None, current


def cmd_collect(args: argparse.Namespace) -> int:
    """Wait for a worker, then record its result (``WORKER_COMPLETE``) or its failure (``WORKER_FAIL``)."""
    validate_role(args.role)
    if sum(bool(x) for x in (args.fail is not None, args.result_file is not None, args.no_block)) > 1:
        raise ValueError("Give at most one of --fail, --result-file and --no-block")
    # Zero is a valid tightening ("do not wait"); NaN would silently disable a timeout.
    for flag, value, least in (("--wall-timeout", args.wall_timeout, 0), ("--stall", args.stall, 0),
                               ("--poll-interval", args.poll_interval, None)):
        if value is not None and not (math.isfinite(value) and (value >= least if least is not None else value > 0)):
            kind = "non-negative" if least is not None else "positive"
            raise ValueError(f"{flag} must be a finite {kind} number of seconds, got {value}")
    store = LedgerStore(args.squad_dir)
    with store.transaction() as tx:
        state = _state_in(tx, args.mission_id)
    if state.status != "ACTIVE":
        raise ValueError(f"Mission already finished: {args.mission_id}")
    worker = state.workers.get(args.role)
    if worker is None and args.result_file is None and args.fail is None:
        raise ValueError(f"No such worker: {args.role}")
    details = (worker or {}).get("details", {})
    report: dict[str, Any] = {"mission_id": args.mission_id, "role": args.role}

    def emit(ok: bool, outcome: str, reason: str | None, current: MissionState, event: Any = None,
             wait: Any = None, **extra: Any) -> int:
        _emit({"ok": ok, **report, "outcome": outcome, "reason": reason,
               "state": current.workers[args.role]["state"], "wait": wait, "event": event, **extra})
        return EXIT_OK if ok else EXIT_GATE_BLOCKED

    def complete(wait: Any = None, token: str | None = None) -> int:
        """Record the result; with ``token``, only while that launch is still the active one."""
        result, flags = _guarded_result(store, args)
        extra: dict[str, Any] = {"anomaly_flags": flags}
        if flags:
            extra["guard_note"] = GUARD_ENFORCEMENT_NOTE
        payload = {"result": result, "anomaly_flags": flags}
        if token is not None:
            event, current = _record_if_current(store, args, token, EventType.WORKER_COMPLETE, payload)
            if event is None:  # reaped or relaunched meanwhile: that result is stale
                return emit(False, "failed", "superseded while collecting", current, None, wait)
        else:
            with store.transaction() as tx:
                if _state_in(tx, args.mission_id).status != "ACTIVE":
                    raise ValueError(f"Mission already finished: {args.mission_id}")
                event = tx.append(args.mission_id, EventType.WORKER_COMPLETE, payload, args.role)
                current = _state_in(tx, args.mission_id)
        extra.update(_discard_worker_terminal(current, args.role))
        return emit(True, "complete", None, current, event, wait, **extra)

    if args.fail is not None:  # the lead records a failure itself
        if not args.fail.strip():
            raise ValueError("--fail needs a reason")
        payload = _fail_payload(store, args.mission_id, args.role, args.fail)
        with store.transaction() as tx:
            if _state_in(tx, args.mission_id).status != "ACTIVE":
                raise ValueError(f"Mission already finished: {args.mission_id}")
            event = tx.append(args.mission_id, EventType.WORKER_FAIL, payload, args.role)
            current = _state_in(tx, args.mission_id)
        _emit({"ok": True, **report, "outcome": "failed", "reason": args.fail,
               "state": current.workers[args.role]["state"], "wait": None, "event": event})
        return EXIT_OK
    if args.result_file is not None:
        return complete()

    live = args.role in active_workers(state)
    if not live:  # already recorded: report it, record nothing more
        done = worker["state"] == "COMPLETED"
        return emit(done, "complete" if done else "failed",
                    None if done else (worker.get("fail_reasons") or [worker["state"]])[-1], state)
    in_terminal = details.get("dispatch_mode") == "herdr-core"
    if not (details.get("terminal_id") if in_terminal else details.get("pid")):
        # SPAWNING without a pid: the launcher is mid-launch, or it crashed.
        return emit(False, "running", "not launched", state, launched=False)
    running = _worker_running(args.mission_id, details)
    if args.no_block:
        _emit({"ok": True, **report, "outcome": "running", "reason": None, "state": worker["state"],
               "wait": None, "event": None, "launched": True, "alive": running})
        return EXIT_OK

    outcome = None
    if running:
        def limit(requested: float | None, budget: float) -> float:
            return budget if requested is None else min(requested, budget)  # may only tighten

        record = _spawn_record(args.mission_id, args.role, worker)
        spawned = datetime.fromisoformat(worker["spawned_at"].replace("Z", "+00:00"))
        age = (datetime.fromisoformat(utc_now().replace("Z", "+00:00")) - spawned).total_seconds()
        # The deadline the worker was told at launch; older spawns recorded none.
        wall_budget = (details.get("limits") or {}).get("wall_timeout_s", state.budget.wall_timeout_s)
        outcome = wait_worker(
            record,
            wall_timeout_s=max(0.0, limit(args.wall_timeout, wall_budget) - age),
            no_output_stall_s=limit(args.stall, state.budget.no_output_stall_s),
            poll_interval_s=args.poll_interval,
        )
        failure = "wall_timeout" if outcome.timed_out else "no_output_stall" if outcome.stalled else None
        if failure:
            payload = _fail_payload(store, args.mission_id, args.role, failure)  # read before locking
            event, current = _record_if_current(store, args, details.get("spawn_token"),
                                                EventType.WORKER_FAIL, payload)
            return emit(False, "failed", failure, current, event, outcome)
    try:
        return complete(outcome, details.get("spawn_token"))
    except (ValueError, OSError, KeyError, TypeError) as exc:
        reason = f"bad_result: {one_line(exc)[:300]}"
        payload = _fail_payload(store, args.mission_id, args.role, reason)
        event, current = _record_if_current(store, args, details.get("spawn_token"), EventType.WORKER_FAIL, payload)
        return emit(False, "failed", reason, current, event, outcome)


def _abort_mission(args: argparse.Namespace) -> int:
    """Reap every active worker, remove the mission's worktrees, and forget the current mission."""
    store = LedgerStore(args.squad_dir)
    with store.transaction() as tx:
        state = _state_in(tx, args.mission_id)
    reaped = []
    for role in active_workers(state):
        reap_worker(store, args.mission_id, role, "aborted")
        reaped.append(role)
    pruned = _prune_worktrees(store, args.mission_id)
    _clear_current(args.squad_dir, args.mission_id)
    _emit({"ok": True, "mission_id": args.mission_id, "reaped": reaped, "reason": "aborted", "pruned": pruned})
    return EXIT_OK


def cmd_reap(args: argparse.Namespace) -> int:
    if args.abort:
        if args.role is not None or args.winner is not None:
            raise ValueError("--abort takes no --role or --winner")
        return _abort_mission(args)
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
        streams_output=details.get("streams_output", True), pid_start=details.get("pid_start"),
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


VISIBLE_COMMANDS = ("start", "spawn", "collect", "verify", "resolve", "finish", "status", "decide", "reap",
                    "doctor", "install-skills")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="asw", description="agent-swarm control plane")
    commands = parser.add_subparsers(dest="command", required=True, metavar="{" + ",".join(VISIBLE_COMMANDS) + "}")

    def add(name: str, handler: Any, summary: str | None, *, mission: str = "current",
            squad: str = "find") -> argparse.ArgumentParser:
        # Only commands added with a help line are listed; watch and scrub stay callable but hidden.
        sub = commands.add_parser(name, help=summary) if summary else commands.add_parser(name)
        sub.set_defaults(handler=handler, mission_policy=mission, squad_policy=squad)
        sub.add_argument("--squad-dir", help="default: the nearest .squad at or above the cwd")
        sub.add_argument("--mission-id", help="default: the mission in .squad/current"
                         if mission != "none" else "accepted and ignored: this command takes no mission")
        return sub

    start = add("start", cmd_start, "record a mission and make it current", mission="given", squad="create")
    start.add_argument("objective", nargs="?", metavar="OBJECTIVE")
    start.add_argument("--done", help="the falsifiable done predicate (required)")
    start.add_argument("--amend", action="store_true",
                       help="update the active mission's checklist, pairs, wave or budgets")
    start.add_argument("--playbook", choices=PLAYBOOKS, default="investigate")
    start.add_argument("--check", action="append", default=[], metavar="ROW",
                       help="required checklist row: text, ID=CLAIM_ID or JSON (repeatable)")
    start.add_argument("--pair", action="append", default=[], help="AUTHOR_FAMILY:REVIEWER_FAMILY")
    start.add_argument("--wave", type=int, help="with --amend: the wave to move to")
    for name, kind in BUDGET_FLAGS.items():
        start.add_argument("--" + name.replace("_", "-"), type=kind)
    start.add_argument("--config")
    start.add_argument("--base", metavar="PATH", help="repository to work on (default: the cwd)")
    start.add_argument("--held-out", action="append", default=[], metavar="PATH",
                       help="held-out file or directory to lock and pin (repeatable)")
    start.add_argument("--held-out-root", metavar="DIR", help="what --held-out paths are relative to")
    start.add_argument("--bundle-dir", metavar="DIR", help="where the locked bundle goes")
    start.add_argument("--test", metavar="CMD", help="the held-out test command G3 runs")
    start.add_argument("--test-timeout", type=float, default=120.0, metavar="S")
    start.add_argument("--allowed-prefix", action="append", default=[],
                       help="directory prefix or exact file path G3 takes from the head "
                            "(repeatable; default: [verify] or src/)")

    spawn = add("spawn", cmd_spawn, "launch a worker")
    spawn.add_argument("role", metavar="ROLE")
    spawn.add_argument("slice", nargs="?", metavar="SLICE")
    spawn.add_argument("--slice-file")
    spawn.add_argument("--domain")
    spawn.add_argument("--write", action="store_true",
                       help="codebase_write, in a new git worktree and branch <mission>/<role>")
    spawn.add_argument("--from", dest="from_ref", metavar="REF", help="start the --write branch here")
    for flag in ("--provider", "--model", "--effort", "--config", "--command-json"):
        spawn.add_argument(flag)
    spawn.add_argument("--role-profile")
    spawn.add_argument("--reviewing", metavar="ROLE",
                       help="the author this worker reviews; its provider must differ (default for "
                            "challenger/judge/reviewer roles: every author)")
    spawn.add_argument("--dispatch", choices=("headless", "herdr-core"))
    spawn.add_argument("--work-dir")
    spawn.add_argument("--slot-index", type=int)
    spawn.add_argument("--pace", choices=("normal", "fast"), default="normal",
                       help="the pace line of the brief's Limits block")
    spawn.add_argument("--wall-timeout", type=int, metavar="S",
                       help="tighten this worker's wall timeout below the mission's wall_timeout_s")

    collect = add("collect", cmd_collect, "wait for a worker and record its result or failure")
    collect.add_argument("role", metavar="ROLE")
    collect.add_argument("--wall-timeout", type=float)
    collect.add_argument("--stall", type=float)
    collect.add_argument("--poll-interval", type=float, default=0.2)
    collect.add_argument("--no-block", action="store_true")
    collect.add_argument("--result-file", help="record this file instead of the worker's own output")
    collect.add_argument("--fail", metavar="REASON", help="record the worker as failed")

    verify = add("verify", cmd_verify, "replay a claim's evidence on base and head")
    verify.add_argument("role", nargs="?", metavar="ROLE")
    verify.add_argument("claim_id", nargs="?", metavar="CLAIM_ID")
    # dest differs because "command" already names the subcommand
    verify.add_argument("command_line", nargs="?", metavar="COMMAND")
    verify.add_argument("--claim", action="append", default=[],
                        help="repeatable: JSON object or ROLE:CLAIM_ID:COMMAND; replayed in parallel")
    for flag in ("--base-dir", "--head-dir", "--artifact", "--artifact-hash", "--t0", "--t1"):
        verify.add_argument(flag)
    verify.add_argument("--timeout", type=float, default=60.0)

    resolve = add("resolve", cmd_resolve, "resolve a checklist row")
    resolve.add_argument("item_id", metavar="ITEM_ID")
    resolve.add_argument("--role")

    finish = add("finish", cmd_finish, "check the four gates and close the mission")
    finish.add_argument("--base-repo")
    finish.add_argument("--head", "--head-repo", dest="head_repo")
    finish.add_argument("--held-out-bundle")
    finish.add_argument("--test", metavar="CMD")
    finish.add_argument("--g3-cmd-json")
    finish.add_argument("--g3-timeout", type=float)
    finish.add_argument("--allowed-prefix", action="append", default=[],
                        help="directory prefix or exact file path G3 takes from the head "
                             "(repeatable; default: as recorded)")
    finish.add_argument("--config")
    finish.add_argument("--check-herdr", action="store_true", help="also require no live herdr-core terminal")

    status = add("status", cmd_status, "show the mission, its events, or a live dashboard", mission="status",
                 squad="status")
    status.add_argument("--events", action="store_true", help="the event list")
    status.add_argument("--watch", action="store_true", help="a live dashboard")
    status.add_argument("--interval", type=float, default=1.0)
    status.add_argument("--once", action="store_true")
    status.add_argument("--write-resume", action="store_true")
    status.add_argument("--inline-caps", action="store_true",
                        help="cap worker summaries at 2,000 characters each and 6,000 in all; spill the rest")
    status.add_argument("--spill-dir", help="where capped text goes (implies --inline-caps)")

    decide = add("decide", cmd_decide, "record a lead decision")
    for flag in ("--role", "--what", "--why", "--evidence", "--result"):
        decide.add_argument(flag, required=True)

    reap = add("reap", cmd_reap, "end a worker, a race's losers, or the whole mission")
    reap.add_argument("--role")
    reap.add_argument("--winner", help="race mode: end every other active worker as a race_loser")
    reap.add_argument("--abort", action="store_true",
                      help="reap every active worker, remove the mission's worktrees, clear the current mission")
    reap.add_argument("--reason", default="reaped by lead")

    doctor = add("doctor", cmd_doctor, "check that this machine can run a mission", mission="none",
                 squad="lenient")
    doctor.add_argument("--config")
    doctor.add_argument("--home", help="home directory to look for skill links in (default: yours)")

    install = add("install-skills", cmd_install_skills, "link the skill into each agent CLI", mission="none",
                  squad="lenient")
    install.add_argument("--home", help="home directory to install into (default: yours)")
    install.add_argument("--targets", help=f"comma-separated subset of {','.join(SKILL_DIRS)}")
    install.add_argument("--dry-run", action="store_true", help="show what would be linked; change nothing")

    watch = add("watch", cmd_watch, None, mission="given", squad="lenient")  # alias of status --watch
    watch.add_argument("--interval", type=float, default=1.0)
    watch.add_argument("--once", action="store_true")

    scrub = add("scrub", cmd_scrub, None, mission="none", squad="lenient")
    scrub.add_argument("--file")
    scrub.add_argument("--text")
    scrub.add_argument("--out")
    return parser


def _prepare(args: argparse.Namespace) -> None:
    """Fill in ``--squad-dir`` (the nearest ``.squad``) and ``--mission-id`` (``.squad/current``)."""
    watching = args.squad_policy == "lenient" or (args.squad_policy == "status" and args.watch)
    if args.squad_dir is None:
        found = find_squad_dir()
        if found is not None:
            args.squad_dir = str(found)
        elif args.squad_policy == "create" or watching:  # watch looks where start will create it
            args.squad_dir = str((git_toplevel(Path.cwd()) or Path.cwd().resolve()) / SQUAD)
        else:
            raise ValueError("No .squad directory here or in any parent directory: run asw start")
    if args.mission_policy in ("current", "status") and args.mission_id is None and not watching:
        args.mission_id = read_current(args.squad_dir)
        if args.mission_id is None:
            raise ValueError(NO_MISSION)


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    try:
        _prepare(args)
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
