"""``asw`` control-plane CLI and the ``agent-swarm`` launcher (stdlib only)."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import webbrowser
from contextlib import contextmanager, nullcontext, suppress
from datetime import datetime, timedelta, timezone
from functools import cache
from pathlib import Path
from typing import Any, ContextManager, Iterable, Mapping

from asw import herdr, resources, schema
from asw.evidence import ClaimLedger, claim_coverage, claim_generations, evaluate_claims, event_time, replayed_claims, superseded_claims
from asw.guard import GUARD_ENFORCEMENT_NOTE, guard_worker_result, wrap_untrusted_output
from asw.audit import DEFAULT_ABANDONED_HOURS, DEFAULT_STALE_HOURS, LIST_CAP, audit_ledger
from asw.fsutil import fix_permissions, ledger_path, open_lock, private_mkdir, scan_permissions, write_private_text
from asw.ownership import OwnedDirectory, claimed_directory, exclusive
from asw.policy import (
    EnvPolicy,
    _canonical_provider as canonical_provider,
    _load_basic_toml,
    assert_cross_vendor,
    build_shared_prefix,
    build_worker_policy,
    build_worker_prompt,
    enforce_inline_caps,
    env_policy_from_config,
    git_helper_env,
    load_config,
    resolve_harness,
    resolve_role_model,
    strip_vendor_labels,
    tomllib,
)
from asw.projections import publish
from asw.redact import (
    command_has_secret,
    redact_data,
    redact_output,
    redact_screen,
    redact_text,
    refuse_secret,
    refuse_secret_command,
    sensitive_env_values,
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
)
from asw.spawn import (
    BudgetExceededError,
    GroupOwnership,
    LiveUsageCache,
    PremiseStopError,
    SCREEN_LINES,
    SCREEN_POLL_S,
    SpawnRecord,
    WaitOutcome,
    _check_spawnable,
    _log_signature,
    _spend,
    check_g1_liveness,
    codex_capture_path_for,
    collect_worker_result,
    discard_captures,
    discard_launch_capture,
    discard_mission_terminals,
    end_processes,
    group_ownership,
    host_usage,
    live_processes,
    mission_state,
    model_effort_flags,
    owns_group,
    reap_worker,
    record_labels,
    recorded_processes,
    spawn_worker,
    stop_worker,
    terminate_losers,
    uses_herdr,
    validate_budget,
    wait_worker,
    worker_exited,
)
from asw.store import (
    BEFORE_MOVE_SUFFIX,
    DB_NAME,
    LedgerStore,
    _check_files,
    _open_database,
    assert_local_filesystem,
    active_workers,
    checklist_history,
    claim_key,
    one_line,
    utc_now,
    validate_mission_id,
    validate_role,
)
from asw.verify import (
    DIRTY_REFUSAL,
    bundle_digest,
    check_held_out_on_base,
    evaluate_all_gates,
    git_head,
    kill_active_replays,
    publish_held_out_bundle,
    replay_claims_parallel,
    replay_code_evidence,
    reset_replay_cancel,
    run_clean_base_g3,
    track_own_untracked,
    verify_base_worktree,
    verify_query_evidence,
    worktree_fingerprint,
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
BASE_CHECK = "held_out_base_check"
G3_PERSISTED = (
    "passed", "exit_code", "reason", "tamper_detected", "protected_paths", "manifest_ok", "manifest_sha256",
    "held_out_bundle", "base_sha", "head_sha",
)


def _emit(data: Any) -> None:
    print(to_canonical_json(redact_data(to_dict(data))[0]), flush=True)


class _Parser(argparse.ArgumentParser):
    """Its errors quote the arguments, so they are redacted as well."""

    def error(self, message: str) -> Any:
        super().error(redact_text(message))


# --- shared helpers ---------------------------------------------------------


def _known_state(mission_id: str, events: list[LedgerEvent]) -> MissionState:
    if not any(e.event_type is EventType.MISSION_INIT for e in events):
        raise ValueError(f"Unknown mission: {mission_id}")
    return mission_state(events)


def _state_in(tx: Any, mission_id: str) -> MissionState:
    """The mission as ``tx`` sees it: a transaction, or a store for a lock-free read."""
    return _known_state(mission_id, tx.events(mission_id))


def _mission_dir(store: LedgerStore, mission_id: str, *parts: str) -> Path:
    # Ids are validated at init, but re-check: a ledger may be written by other code.
    return ledger_path(store.squad_dir, validate_mission_id(mission_id), *parts)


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


def _pin_bundle(tx: Any, mission_id: str, digest: str) -> str:
    """Check ``digest`` against the mission's pin, recording it only while no worker has run.

    A bundle first seen after dispatch may already have been rewritten by a worker, so
    it is never made authoritative. A pin can never be replaced.
    """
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


SQUAD = ".agent-swarm"
CURRENT = "current"
REPO_OWNER_FILE = ".asw-repo"
NO_MISSION = "No active mission: run asw start"
HELD_OUT_PLACEHOLDER = "[held-out bundle]"
RESERVED_WORKTREE_ROLES = frozenset({"base"})  # <worktree_root>/<mission>/base is the base worktree


def _ceilings() -> set[Path]:
    """``GIT_CEILING_DIRECTORIES``: asw, like git, never walks up into these."""
    return {Path(p).resolve() for p in os.environ.get("GIT_CEILING_DIRECTORIES", "").split(os.pathsep)
            if p and os.path.isabs(p)}


def find_squad_dir(start: Path | None = None) -> Path | None:
    """The first ``.agent-swarm`` directory at or above ``start`` (default: the cwd)."""
    return _search_squad_dir(start)[0]


def _is_repository_top(directory: Path) -> bool:
    """A ``.git`` directory with a HEAD, or the ``.git`` file of a worktree or submodule."""
    marker = directory / ".git"
    return marker.is_file() or (marker / "HEAD").is_file()


def _search_squad_dir(start: Path | None) -> tuple[Path | None, Path]:
    """``(the nearest ledger directory, where a new one belongs)``, from the file system alone.

    Never past the repository: an outer ``.agent-swarm`` belongs to another project. No process is
    started, so a read-only command or a dry run stays one.
    """
    here = Path(start or Path.cwd()).resolve()
    ceilings = _ceilings()
    for directory in (here, *here.parents):
        if directory != here and directory in ceilings:
            break
        if (directory / SQUAD).is_dir():
            return directory / SQUAD, directory / SQUAD
        if os.path.lexists(directory / f"{SQUAD}{BEFORE_MOVE_SUFFIX}"):
            return None, directory / SQUAD
        if _is_repository_top(directory):
            return None, directory / SQUAD
    return None, here / SQUAD


def user_config_path() -> Path:
    """``${XDG_CONFIG_HOME:-~/.config}/agent-swarm/config.toml``."""
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "agent-swarm" / "config.toml"


def _parse_toml_text(text: str) -> dict[str, Any]:
    return tomllib.loads(text) if tomllib is not None else _load_basic_toml(text)


def _validate_ledger_root(raw: Any, source: str, *, validate_fs: bool = False) -> Path:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"ledger_root in {source} must be a non-empty string")
    expanded = Path(os.path.expanduser(raw))
    if not expanded.is_absolute():
        raise ValueError(f"ledger_root in {source} must be an absolute path: {raw!r}")
    if validate_fs:
        assert_local_filesystem(expanded)
    return Path(os.path.abspath(expanded))


def read_ledger_root(*, validate_fs: bool = False) -> Path | None:
    """Configured ``ledger_root`` from user ``config.toml``, or None if file/key is absent."""
    cfg_path = user_config_path()
    if not os.path.lexists(cfg_path):
        return None
    if not cfg_path.is_file():
        raise ValueError(f"User config is not a regular file: {cfg_path}")
    data = load_config(cfg_path)
    if "ledger_root" not in data or data["ledger_root"] is None:
        return None
    return _validate_ledger_root(data["ledger_root"], str(cfg_path), validate_fs=validate_fs)


def _write_ledger_root(cfg_path: Path, root: Path) -> None:
    """Update top-level ``ledger_root`` in ``cfg_path`` while preserving other keys and tables."""
    encoded = json.dumps(str(root))
    new_line = f"ledger_root = {encoded}\n"
    if not os.path.lexists(cfg_path):
        new_text = new_line
    else:
        existing = cfg_path.read_text(encoding="utf-8")
        _parse_toml_text(existing)  # never overwrite a malformed config
        lines = existing.splitlines(keepends=True)
        table_idx = next(
            (i for i, line in enumerate(lines) if re.match(r"^\s*\[", line)),
            len(lines),
        )
        key_idx = next(
            (i for i in range(table_idx) if re.match(r"^\s*ledger_root\s*=", lines[i])),
            None,
        )
        if key_idx is not None:
            lines[key_idx] = new_line
        else:
            lines.insert(table_idx, new_line)
        new_text = "".join(lines)
    parsed = _parse_toml_text(new_text)
    if parsed.get("ledger_root") != str(root):
        raise ValueError(f"Failed to update ledger_root in {cfg_path}")
    write_private_text(cfg_path, new_text)


def _read_repo_owner(directory: Path) -> str | None:
    owner_file = directory / REPO_OWNER_FILE
    try:
        info = os.lstat(owner_file)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    try:
        text = owner_file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return text or None


def _is_central_link(squad_dir: Path) -> bool:
    """True when ``squad_dir`` is a symlink pointing to this repository's central ledger folder."""
    if not squad_dir.is_symlink():
        return False
    try:
        target = squad_dir.resolve(strict=True)
    except OSError:
        return False
    if not target.is_dir():
        return False
    return _read_repo_owner(target) == str(squad_dir.parent.resolve())


def _central_ledger_path(ledger_root: Path, repo_top: Path, *, allow_existing_owner: bool = True) -> Path:
    """Central folder for ``repo_top`` under ``ledger_root``, avoiding collisions across repos."""
    repo_key = str(repo_top.resolve())
    name = repo_top.name or "ledger"
    short = hashlib.sha256(repo_key.encode("utf-8")).hexdigest()[:8]
    primary = ledger_root / name
    hashed = ledger_root / f"{name}-{short}"

    def _owned_by_us(path: Path) -> bool:
        return path.is_dir() and not path.is_symlink() and _read_repo_owner(path) == repo_key

    if not os.path.lexists(primary):
        return primary
    if allow_existing_owner:
        if _owned_by_us(primary):
            return primary
    else:
        owner = _read_repo_owner(primary) if primary.is_dir() and not primary.is_symlink() else None
        if owner is None or owner == repo_key:
            raise ValueError(f"Target ledger directory already exists: {primary}")
    if not os.path.lexists(hashed):
        return hashed
    if allow_existing_owner and _owned_by_us(hashed):
        return hashed
    if allow_existing_owner:
        raise ValueError(f"Central ledger directory {hashed} already exists and does not belong to {repo_key}")
    raise ValueError(f"Target ledger directory already exists: {hashed}")


def _git_exclude_state(repo_top: Path, patterns: tuple[str, ...]) -> tuple[Path, str, list[str]] | None:
    if not _is_repository_top(repo_top):
        return None
    done = _git(repo_top, "rev-parse", "--git-path", "info/exclude", check=False)
    if done.returncode != 0 or not done.stdout.strip():
        return None
    raw = Path(done.stdout.strip())
    exclude = raw if raw.is_absolute() else repo_top / raw
    existing = exclude.read_text(encoding="utf-8", errors="replace") if exclude.is_file() else ""
    lines = set(existing.splitlines())
    missing = [p for p in patterns if p not in lines]
    return exclude, existing, missing


def _ensure_git_exclude(repo_top: Path, patterns: tuple[str, ...]) -> None:
    """Add missing ignore patterns to this repository's ``info/exclude`` file once."""
    state = _git_exclude_state(repo_top, patterns)
    if state is None:
        return
    exclude, existing, missing = state
    if not missing:
        return
    exclude.parent.mkdir(parents=True, exist_ok=True)
    prefix = "" if not existing or existing.endswith("\n") else "\n"
    with open(exclude, "a", encoding="utf-8") as handle:
        handle.write(prefix + "".join(f"{p}\n" for p in missing))


def _check_link_slot(squad: Path, link: Path) -> None:
    """Ensure ``link`` does not hold an unrelated entry before creating or linking a central ledger."""
    if squad.is_symlink():
        raise ValueError(f"Refusing to create a central ledger through a symlink: {squad}")
    if os.path.lexists(link):
        if link.is_symlink() and link.resolve(strict=False) == squad.resolve(strict=False):
            return
        raise ValueError(f"Refusing to replace existing path: {link}")


STRAY_SUFFIX = ".stray"
OUTDATED_SUFFIX = ".outdated"


def _free_sibling_path(path: Path, suffix: str) -> Path:
    """Return a free sibling path ``<path><suffix>``, ``<path><suffix>-2``, ..."""
    candidate = path.parent / f"{path.name}{suffix}"
    n = 2
    while os.path.lexists(candidate):
        candidate = path.parent / f"{path.name}{suffix}-{n}"
        n += 1
    return candidate


def _is_stray_dir(source: Path, backup: Path) -> bool:
    """True when ``source`` is a real folder without a ledger beside a ``.before-move`` ledger."""
    return (
        source.is_dir() and not source.is_symlink()
        and backup.is_dir() and not backup.is_symlink()
        and not _check_files(source / DB_NAME)
        and _check_files(backup / DB_NAME)
    )


def _refuse_if_before_move_exists(squad: Path, link: Path | None = None) -> None:
    """Refuse to start a new empty ledger beside a ``.before-move`` backup from an interrupted move."""
    for candidate in (link, squad):
        if candidate is None:
            continue
        backup = candidate.parent / f"{candidate.name}{BEFORE_MOVE_SUFFIX}"
        if not os.path.lexists(backup):
            continue
        if (
            not os.path.lexists(candidate)
            or (candidate.is_symlink() and not _check_files(candidate / DB_NAME))
            or _is_stray_dir(candidate, backup)
        ):
            raise ValueError(
                f"Incomplete move detected: {candidate} is missing and {backup} exists; "
                "rerun `asw move-ledger --to ROOT` instead of starting a new ledger"
            )


def _symlink_points_to(link: Path, target: Path) -> bool:
    if not link.is_symlink():
        return False
    try:
        return link.resolve(strict=False) == target.resolve(strict=False)
    except OSError:
        return False


def _prepare_central_squad(squad: Path, link: Path) -> None:
    """Create the central ledger folder (0700) and record its owning repository."""
    _refuse_if_before_move_exists(squad, link)
    _check_link_slot(squad, link)
    assert_local_filesystem(squad)
    repo_key = str(link.parent.resolve())
    if squad.exists():
        owner = _read_repo_owner(squad)
        if owner != repo_key:
            raise ValueError(f"Central ledger directory {squad} does not belong to {repo_key}")
    else:
        private_mkdir(squad)
    owner_file = squad / REPO_OWNER_FILE
    if not owner_file.exists():
        write_private_text(owner_file, repo_key + "\n")


def _finish_central_link(squad: Path, link: Path) -> None:
    """Create ``<repo>/.agent-swarm -> <central>`` and ignore the symlink in git."""
    if not os.path.lexists(link):
        os.symlink(squad.resolve(), link)
    elif not (link.is_symlink() and link.resolve(strict=False) == squad.resolve(strict=False)):
        raise ValueError(f"Refusing to replace existing path: {link}")
    _ensure_git_exclude(link.parent, (f"/{SQUAD}",))


def default_squad_dir(cwd: Path | None = None) -> Path:
    """Where this invocation's ledger lives: the nearest ``.agent-swarm``, else central or repo top.

    Outside a repository the directory itself. ``asw start`` and ``agent-swarm`` both use this, so a
    watch command and the mission it watches never disagree when launched from a subdirectory.
    """
    found, local = _search_squad_dir(cwd)
    if found is not None:
        return found
    ledger_root = read_ledger_root()
    if ledger_root is None:
        return local
    return _central_ledger_path(ledger_root, local.parent)


_LOCK_DEPTH = threading.local()


@contextmanager
def _locked(path: Path, busy: str, *, wait: bool = True) -> Any:
    """``exclusive`` with the same thread allowed to re-enter its own lock."""
    key = os.path.abspath(os.fspath(path))
    held = getattr(_LOCK_DEPTH, "held", None)
    if held is None:
        held = _LOCK_DEPTH.held = {}
    if held.get(key):
        held[key] += 1
        try:
            yield
        finally:
            held[key] -= 1
        return
    with exclusive(path, busy, wait=wait):
        held[key] = 1
        try:
            yield
        finally:
            held[key] = 0


def _current_lock(squad_dir: str | Path) -> Any:
    return _locked(Path(squad_dir) / ".current.lock",
                   "Another command is changing the current mission; try again", wait=True)


def _read_current_file(squad_dir: str | Path) -> str | None:
    path = Path(squad_dir) / CURRENT
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        data = os.read(fd, 65536)
    except OSError:
        return None
    finally:
        os.close(fd)
    try:
        text = data.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    return text or None


def read_current(squad_dir: str | Path) -> str | None:
    """The mission id in ``.agent-swarm/current``, or None."""
    return _read_current_file(squad_dir)


def _watch_selection(
    pinned: str | None, squad_dir: str | Path, shown: str | None, ignored_current: str | None = None,
) -> tuple[str | None, bool, str | None]:
    """Pick the mission to show, ignoring a recovered ``current`` until it changes value."""
    if pinned is not None:
        return pinned, False, ignored_current
    current = read_current(squad_dir)
    if current is not None and current != ignored_current:
        return current, False, None
    if shown is not None:
        return shown, True, ignored_current
    return None, False, ignored_current


def _watch_recovery(
    mission_id: str | None, pinned: str | None, sticky: bool, shown: str | None,
    ignored_current: str | None, exc: ValueError,
) -> tuple[bool, str | None]:
    """Whether an unknown mission falls back to the newest one, updating the ignored current."""
    if (pinned is None and (sticky or mission_id == shown)
            and str(exc).startswith("Unknown mission:")):
        return True, (ignored_current if sticky else mission_id)
    return False, ignored_current


def _write_current(squad_dir: str | Path, mission_id: str) -> None:
    with _current_lock(squad_dir):
        path = Path(squad_dir) / CURRENT
        write_private_text(path, mission_id + "\n")


def _clear_current(squad_dir: str | Path, mission_id: str) -> bool:
    with _current_lock(squad_dir):
        path = Path(squad_dir) / CURRENT
        try:
            before = os.stat(path, follow_symlinks=False)
        except OSError:
            return False
        if read_current(squad_dir) != mission_id:
            return False
        try:
            after = os.stat(path, follow_symlinks=False)
        except OSError:
            return False
        if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
            return False
        path.unlink(missing_ok=True)
        return True


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    done = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True, text=True, timeout=120, env=git_helper_env(),
    )
    if check and done.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {redact_text(one_line(done.stderr or done.stdout))}")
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
    # Redacted first: folding the case of a token would hide it from every later check.
    return re.sub(r"[^a-z0-9]+", "-", redact_text(objective).lower()).strip("-")[:40].rstrip("-")


def _worktree_root(config: dict[str, Any]) -> Path | None:
    root = config.get("runtime", {}).get("worktree_root")
    if root is None:
        return None
    if not isinstance(root, str) or not root.strip():
        raise ValueError("[runtime].worktree_root must be a non-empty string")
    return Path(os.path.abspath(os.path.expanduser(root)))


def _checked_base_dir(root: Path, mission_id: str) -> tuple[Path, Path]:
    """Return ``(resolved_root, base_dir)``, refusing a mission directory that is a link or escapes."""
    resolved_root = root.resolve()
    mission_root = root / mission_id
    if mission_root.is_symlink():
        raise ValueError(f"Mission worktree directory must not be a symlink: {mission_root}")
    if mission_root.exists() and not mission_root.is_dir():
        raise ValueError(f"Mission worktree path is not a directory: {mission_root}")
    resolved_mission = mission_root.resolve()
    if resolved_mission == resolved_root or not resolved_mission.is_relative_to(resolved_root):
        raise ValueError(f"Mission worktree directory must be below the worktree root: {mission_root}")
    base_dir = resolved_mission / "base"
    if base_dir.exists() or base_dir.is_symlink():
        raise ValueError(f"Base worktree path already exists: {base_dir}")
    return resolved_root, base_dir


def _base_is_below(root: Path, base_dir: Path) -> bool:
    resolved = base_dir.resolve()
    return resolved != root and resolved.is_relative_to(root)


def _start_config_path(given: str | None, base_repo: Path | None = None) -> str | None:
    """``--config`` made absolute, else ./agentswarm.toml, else repo-top agentswarm.toml, else None."""
    if given:
        return str(Path(given).resolve())
    local = Path("agentswarm.toml")
    if local.is_file():
        return str(local.resolve())
    if base_repo is not None:
        repo_cfg = base_repo / "agentswarm.toml"
        if repo_cfg.is_file():
            return str(repo_cfg.resolve())
    return None


def _resolve_mission_config(
    args: argparse.Namespace,
    defaults: Mapping[str, Any] | None = None,
) -> tuple[str | None, dict[str, Any], EnvPolicy]:
    """Resolve mission config consistently across subdirectories with explicit invocation-scoped EnvPolicy."""
    given = getattr(args, "config", None)
    if given:
        config_path: str | None = str(Path(given).resolve())
    elif defaults and defaults.get("config"):
        config_path = str(defaults["config"])
    else:
        local = Path("agentswarm.toml")
        if local.is_file():
            config_path = str(local.resolve())
        else:
            squad_dir = getattr(args, "squad_dir", None)
            repo_cfg = Path(squad_dir).resolve().parent / "agentswarm.toml" if squad_dir else None
            if repo_cfg is not None and repo_cfg.is_file():
                config_path = str(repo_cfg.resolve())
            else:
                top = git_toplevel(Path.cwd())
                top_cfg = top / "agentswarm.toml" if top else None
                config_path = str(top_cfg.resolve()) if top_cfg is not None and top_cfg.is_file() else None
    config = _config(config_path)
    return config_path, config, env_policy_from_config(config)


@contextmanager
def _sigterm_as_exit(on_signal: Any = None):
    """Turn SIGTERM into SystemExit so finally/rollback blocks clean up child worktrees and replays."""
    if threading.current_thread() is not threading.main_thread():  # only the main thread gets signals
        yield
        return
    previous = signal.getsignal(signal.SIGTERM)

    def _handler(signum: int, _frame: Any) -> None:
        if on_signal is not None:
            on_signal()
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, _handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def _roll_back(store: LedgerStore | None, mission_id: str, bundle: OwnedDirectory | None,
               base: OwnedDirectory | None, base_repo: Path | None) -> None:
    """Take back what a failed ``start`` made. Nothing recorded in the ledger is touched, whatever was raised:
    an interrupt can arrive after the commit. If the ledger cannot be read, everything stays."""
    defaults: Mapping[str, Any] = {}
    if store is not None:
        try:
            if events := store.events(mission_id):
                defaults = mission_state(events).defaults
        except (OSError, ValueError, sqlite3.Error):
            return
    if (base is not None and base.created and base_repo is not None
            and defaults.get("base_dir") != str(base.path) and base.is_ours()):
        _git(base_repo, "worktree", "remove", "--force", str(base.path), check=False)
        base.discard()  # git may have made nothing, or only part of it
    if bundle is not None and defaults.get("held_out_bundle") != str(bundle.path):
        bundle.discard()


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


def _lock_bundle(paths: list[str], root: Path, bundle_dir: Path) -> tuple[OwnedDirectory, str]:
    _, digest, owned = publish_held_out_bundle([Path(path) for path in paths], bundle_dir, repo_root=root)
    return owned, digest


def _ensure_squad(squad_dir: str | Path) -> LedgerStore:
    _refuse_if_before_move_exists(Path(squad_dir))
    store = LedgerStore.init(squad_dir)
    ignore = Path(squad_dir) / ".gitignore"
    if not ignore.exists():  # keep the ledger out of `git status` and out of G3's head listing
        write_private_text(ignore, "*\n")
    return store


def _open_dashboard(squad: Path) -> dict[str, Any]:
    try:
        from asw.web import ensure_dashboard

        info = ensure_dashboard(squad)
        url = info["url"]
        ci = bool(os.environ.get("CI"))
        if not (ci or os.environ.get("SSH_CONNECTION")):
            webbrowser.open(url)
        if ci:
            url = url.partition("#")[0]
        return {"url": url, "started": bool(info["started"])}
    except Exception as exc:
        return {"error": redact_text(str(exc))}


def cmd_start(args: argparse.Namespace) -> int:
    """Record a mission (objective, plan, pinned bundle, defaults) and make it current."""
    if args.amend:
        return _start_amend(args)
    if args.replace_checklist:
        raise ValueError("--replace-checklist needs --amend")
    objective, done = args.objective, args.done
    if objective is None or not objective.strip():
        raise ValueError("asw start needs an OBJECTIVE")
    if done is None or not done.strip():
        raise ValueError("asw start needs a non-empty --done")
    refuse_secret("--mission-id", args.mission_id)
    refuse_secret("A path given to asw start", args.base, args.config, args.bundle_dir, args.held_out_root,
                  *(args.held_out or []), *(args.allowed_prefix or []))
    mission_id = args.mission_id or mission_slug(objective)
    try:
        validate_mission_id(mission_id)
    except ValueError as exc:
        if args.mission_id:
            raise
        raise ValueError(f"Cannot make a mission id from the objective ({exc}); pass --mission-id") from exc
    squad = Path(args.squad_dir)
    squad_link_raw = getattr(args, "squad_link", None)
    squad_link = Path(squad_link_raw) if squad_link_raw else None
    _refuse_if_before_move_exists(squad, squad_link)
    if squad_link is not None:
        _check_link_slot(squad, squad_link)
        assert_local_filesystem(squad)
    current = read_current(squad)
    if args.mission_id is None and current and (squad / DB_NAME).is_file():
        events = LedgerStore(squad).events(current)
        if events and mission_state(events).status == "ACTIVE":
            raise ValueError(f"Mission {current} is still active; finish it, or pass --mission-id to start another")

    if args.base is not None and not Path(args.base).is_dir():
        raise ValueError(f"--base is not a directory: {args.base}")
    base_repo = git_toplevel(Path(args.base or ".").resolve())
    config_path = _start_config_path(args.config, base_repo=base_repo)
    config = _config(config_path)
    env_policy = env_policy_from_config(config)
    root = _worktree_root(config)
    pairs = _parse_pairs(args.pair, config)
    budget = validate_budget({name: value for name in BUDGET_FLAGS if (value := getattr(args, name)) is not None})
    checklist = checklist_rows(args.check) if args.check else None
    prefixes = list(_allowed_prefixes(args.allowed_prefix, config_path))
    refuse_secret_command("--test", args.test)
    g3_cmd = shlex.split(args.test) if args.test is not None else None
    if g3_cmd is not None and not g3_cmd:
        raise ValueError("--test must not be empty")
    if not args.test_timeout > 0:
        raise ValueError("--test-timeout must be positive")
    held_root = Path(args.held_out_root).resolve() if args.held_out_root else base_repo or Path.cwd().resolve()
    if (squad / DB_NAME).is_file() and LedgerStore(squad).events(mission_id):
        raise ValueError(f"Mission already exists: {mission_id}")

    base_sha = base_dir = None
    base_identity = None
    if base_repo is not None:
        if root is None:
            raise ValueError("A base worktree needs [runtime].worktree_root in the config")
        base_sha = _git(base_repo, "rev-parse", "HEAD").stdout.strip()
        _, base_dir = _checked_base_dir(root, mission_id)
    given_bundle = pin = store = base_check = None
    bundle: OwnedDirectory | None = None
    base: OwnedDirectory | None = None
    try:
        with _sigterm_as_exit():
            if args.held_out:
                if args.bundle_dir is None and root is None:
                    raise ValueError("Give --bundle-dir, or set [runtime].worktree_root")
                given_bundle = args.bundle_dir or str(root / f"{mission_id}-held-out")
                if Path(given_bundle).is_symlink():
                    raise ValueError(f"Bundle directory must not be a symlink: {given_bundle}")
                bundle, pin = _lock_bundle(args.held_out, held_root, Path(given_bundle))
            if base_dir is not None:
                resolved_root, base_dir = _checked_base_dir(root, mission_id)  # again: the bundle lock took time
                with claimed_directory(base_dir) as base:  # the claim keeps another start from filling it too
                    if not _base_is_below(resolved_root, base.path):
                        raise ValueError(f"Mission worktree directory escapes the worktree root: {base_dir}")
                    _git(base_repo, "worktree", "add", "-f", "--detach", str(base_dir), base_sha)
                    if not _base_is_below(resolved_root, base.path):
                        raise ValueError(f"Mission worktree directory escapes the worktree root: {base_dir}")
                    base_identity = _path_identity(base_dir)
            if bundle is not None:
                base_check = check_held_out_on_base(base_dir, bundle.path, g3_cmd, timeout_s=args.test_timeout,
                                                    env_policy=env_policy)

            defaults = {
                "config": config_path,
                "base_repo": str(base_repo) if base_repo else None,
                "base_sha": base_sha,
                "base_dir": str(base_dir) if base_dir else None,
                "held_out_bundle": str(bundle.path) if bundle else None,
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
                plan[BASE_CHECK] = base_check
            if base_identity is not None:
                plan["worktree_identities"] = {str(base_dir): base_identity}
            if squad_link is not None:
                _prepare_central_squad(squad, squad_link)
            store = _ensure_squad(squad)
            if squad_link is not None:
                _finish_central_link(squad, squad_link)
            with store.transaction() as tx:
                if tx.events(mission_id):
                    raise ValueError(f"Mission already exists: {mission_id}")
                tx.append(
                    mission_id,
                    EventType.MISSION_INIT,
                    {
                        "objective": redact_text(objective),
                        "done_predicate": redact_text(done),
                        "playbook": args.playbook,
                    },
                )
                tx.append(mission_id, EventType.MISSION_PLAN, plan)
    except BaseException:
        _roll_back(store, mission_id, bundle, base, base_repo)
        raise
    _write_current(squad, mission_id)
    runtime = config.get("runtime", {})
    open_dashboard = runtime.get("open_dashboard", True) if isinstance(runtime, dict) else True
    dashboard: dict[str, Any] | None = None
    if open_dashboard is not False and not args.no_dashboard and os.environ.get("ASW_NO_DASHBOARD") != "1":
        dashboard = _open_dashboard(squad)
    payload = {"ok": True, "mission_id": mission_id, "squad_dir": squad.resolve(), "ledger": store.db_path.resolve(),
               "defaults": defaults, **({BUNDLE_PIN: pin, BASE_CHECK: base_check} if pin else {})}
    safe = redact_data(to_dict(payload))[0]
    if dashboard is not None:
        safe["dashboard"] = dashboard
    print(to_canonical_json(safe), flush=True)
    return EXIT_OK


def _start_amend(args: argparse.Namespace) -> int:
    """The old ``plan``: checklist, pairs, wave and budgets (which only tighten after a spawn)."""
    if args.objective is not None or args.done is not None:
        raise ValueError("--amend takes no OBJECTIVE or --done")
    if args.replace_checklist and not args.check:
        raise ValueError("--replace-checklist needs --check: the rows that replace the checklist")
    refuse_secret("A path given to asw start", args.bundle_dir, args.held_out_root, *(args.held_out or []))
    mission_id = args.mission_id or read_current(args.squad_dir)
    if mission_id is None:
        raise ValueError(NO_MISSION)
    store = LedgerStore(args.squad_dir)
    with _mission_lock(store, mission_id):
        with store.transaction() as tx:
            state = _state_in(tx, mission_id)
        _, config, env_policy = _resolve_mission_config(args, state.defaults)
        pairs = _parse_pairs(args.pair, config)
        budget = validate_budget({
            name: value for name in BUDGET_FLAGS if (value := getattr(args, name)) is not None
        })
        payload: dict[str, Any] = {}
        if pairs:
            payload["cross_vendor_pairs"] = pairs
        if budget:
            payload["budget"] = budget
        given_rows = checklist_rows(args.check) if args.check else None
        if args.wave is not None:
            payload["wave"] = args.wave
        if not payload and given_rows is None and not args.held_out:
            raise ValueError("Nothing to amend: give --check, --pair, --wave, a budget, or --held-out")
        bundle: OwnedDirectory | None = None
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
            try:
                with _sigterm_as_exit():
                    payload[BASE_CHECK] = check_held_out_on_base(
                        state.defaults.get("base_dir"), bundle.path, state.defaults.get("g3_cmd"),
                        timeout_s=state.defaults.get("g3_timeout") or 120.0, env_policy=env_policy)
            except BaseException:
                _roll_back(store, mission_id, bundle, None, None)
                raise
            payload.update({BUNDLE_PIN: pin, "held_out_bundle_given": given,
                            "defaults": {**state.defaults, "held_out_bundle": str(bundle.path)}})
        noop = False
        try:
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
                if given_rows is not None:  # merged under the lock, so a concurrent amend is never lost
                    checklist = checklist_history(tx.events(mission_id))
                    resolved = {row["id"] for row in state.checklist if row["resolved"]}
                    planned = (given_rows if args.replace_checklist
                               else _merge_checklist(checklist.planned_rows(), given_rows, resolved))
                    if not checklist.matches_plan(planned):
                        payload["checklist"] = planned
                if args.wave is not None:
                    limit = budget.get("max_waves", state.budget.max_waves)
                    if not state.wave <= args.wave <= limit:
                        raise ValueError(f"--wave must be between {state.wave} and {limit}")
                if not args.held_out and _amend_is_noop(state, payload):
                    noop = True
                else:
                    event = tx.append(mission_id, EventType.MISSION_PLAN, payload)
        except BaseException:
            _roll_back(store, mission_id, bundle, None, None)
            raise
        if noop:
            _emit({"ok": True, "mission_id": mission_id, "event": None, "already_applied": True})
            return EXIT_OK
        _emit({"ok": True, "mission_id": mission_id, "event": event,
               **({name: payload[name] for name in (BUNDLE_PIN, BASE_CHECK) if name in payload})})
        return EXIT_OK


def _amend_is_noop(state: MissionState, payload: Mapping[str, Any]) -> bool:
    if "wave" in payload and payload["wave"] != state.wave:
        return False
    if "budget" in payload and any(getattr(state.budget, k) != v for k, v in payload["budget"].items()):
        return False
    if "cross_vendor_pairs" in payload:
        normalized = [(p["author"], p["reviewer"]) for p in payload["cross_vendor_pairs"]]
        if normalized != state.cross_vendor_pairs:
            return False
    return "checklist" not in payload


def _merge_checklist(
    existing: list[dict[str, Any]], given: list[dict[str, Any]], resolved: set[str],
) -> list[dict[str, Any]]:
    """``existing`` with each ``given`` row replacing the row of its id in place, and new ids appended.

    No row is ever dropped: only ``--replace-checklist`` removes rows.
    """
    merged = {}
    for row in existing:
        if row["id"] in merged:
            raise ValueError(f"Ambiguous checklist id: {row['id']!r}. Use --replace-checklist to supply the full checklist")
        merged[row["id"]] = row
    for row in given:
        if row["id"] in resolved:
            before = merged[row["id"]]
            same_item = before.get("item") in (row["item"], redact_text(row["item"]))
            if not same_item or before.get("claim_id") != row.get("claim_id"):
                raise ValueError(f"Checklist row {row['id']!r} is resolved. Use --replace-checklist to change it")
            if before.get("required", True) == row["required"]:
                continue
        merged[row["id"]] = row
    return list(merged.values())


INLINE_PER_WORKER, INLINE_PER_WAVE = 2000, 6000
STATUS_TEXT_CAP = 200


def _truncate_status_text(text: str, limit: int = STATUS_TEXT_CAP) -> str:
    if len(text) <= limit:
        return text
    return f"{text[:limit]}... [truncated: {len(text)} chars; use asw status --full]"


def _capped_status(state: MissionState, spill_dir: Path | None = None) -> dict[str, Any]:
    """The state as JSON with bounded claims, tasks and worker summaries.

    With ``spill_dir`` the worker summary overflow goes to ``<spill_dir>/<role>.txt``; without it
    nothing is written and the printed JSON points to ``asw status --full``.
    """
    data = to_dict(state)
    data, _ = redact_data(data)
    cut = False
    for claim in data.get("claims", {}).values():
        if not isinstance(claim, dict):
            continue
        summary = claim.get("summary")
        if isinstance(summary, str) and len(summary) > STATUS_TEXT_CAP:
            claim.update(summary=_truncate_status_text(summary), summary_truncated=True,
                         summary_chars=len(summary))
            cut = True
        evidence = claim.get("evidence")
        if isinstance(evidence, dict):
            command = evidence.get("command")
            if isinstance(command, str) and len(command) > STATUS_TEXT_CAP:
                evidence.update(command=_truncate_status_text(command), command_truncated=True,
                                command_chars=len(command))
                cut = True
    for decision in data.get("decisions", []):
        if not isinstance(decision, dict):
            continue
        for field_name in ("what", "why", "evidence", "result"):
            text = decision.get(field_name)
            if isinstance(text, str) and len(text) > STATUS_TEXT_CAP:
                decision[field_name] = _truncate_status_text(text)
                decision[f"{field_name}_truncated"] = True
                decision[f"{field_name}_chars"] = len(text)
                cut = True
    for worker in data.get("workers", {}).values():
        if not isinstance(worker, dict):
            continue
        blocked_reason = worker.get("blocked_reason")
        if isinstance(blocked_reason, str) and len(blocked_reason) > STATUS_TEXT_CAP:
            worker.update(blocked_reason=_truncate_status_text(blocked_reason),
                          blocked_reason_truncated=True,
                          blocked_reason_chars=len(blocked_reason))
            cut = True
        details = worker.get("details")
        if isinstance(details, dict):
            task = details.get("task")
            if isinstance(task, str) and len(task) > STATUS_TEXT_CAP:
                details.update(task=_truncate_status_text(task), task_truncated=True,
                               task_chars=len(task))
                cut = True
    summaries = {role: worker["summary"] for role, worker in data["workers"].items()
                 if isinstance(worker.get("summary"), str)}
    capped = enforce_inline_caps(
        summaries, spill_dir or Path("."), per_worker_cap=INLINE_PER_WORKER,
        wave_cap=INLINE_PER_WAVE, write_spills=spill_dir is not None,
    )
    for role, entry in capped.items():
        worker = data["workers"][role]
        worker["summary"] = entry["inline"]
        if entry["truncated"]:
            cut = True
            worker.update(summary_truncated=True, summary_sha256=entry["sha256"],
                          summary_chars=entry["original_chars"])
            if entry["spill_path"] is not None:
                worker["summary_spill_path"] = entry["spill_path"]
            else:
                worker["summary_hint"] = "asw status --full"
    if spill_dir is not None:
        data["inline_caps"] = {"per_worker": INLINE_PER_WORKER, "per_wave": INLINE_PER_WAVE,
                               "spill_dir": str(spill_dir)}
    elif cut:
        data["full_hint"] = "asw status --full"
    return data


def cmd_status(args: argparse.Namespace) -> int:
    if args.watch:
        return cmd_watch(args)
    store = LedgerStore(args.squad_dir)
    mission_id = args.mission_id
    if args.write_resume and not args.events:
        _state_in(store, mission_id)  # an unknown mission must not gain a directory
        state, coverage = publish(store, mission_id)
    else:
        events = store.status_events(mission_id)
        if args.events:
            _emit(events)
            return EXIT_OK
        state = mission_state(events)
        coverage = claim_coverage(events)
    if args.full and not (args.inline_caps or args.spill_dir):
        data, _ = redact_data(to_dict(state))
    else:
        spill_dir = (Path(args.spill_dir) if args.spill_dir else
                     _mission_dir(store, mission_id, "spills") if args.inline_caps else None)
        data = _capped_status(state, spill_dir)
    _emit({**data, **_uncollected_view(state, data), "evidence_coverage": coverage})
    return EXIT_OK


def _uncollected_view(state: MissionState, data: dict[str, Any]) -> dict[str, Any]:
    """Flag each worker whose process ended but whose result nobody collected. Read-only: stored state is kept."""
    now = utc_now()
    uncollected, collect, reap = [], [], []
    for role, worker in sorted(state.workers.items()):
        gone = _needs_collect(worker, now)
        if role in data.get("workers", {}):
            data["workers"][role]["needs_collect"] = gone
        if gone:
            uncollected.append(role)
            (collect if worker.get("details", {}).get("pid") else reap).append(one_line(role))
    view: dict[str, Any] = {"uncollected": uncollected}
    advice = []
    if collect:
        advice.append("Worker process exited. Run `asw collect ROLE` for " + ", ".join(collect) + ".")
    if reap:
        advice.append("Worker launch did not record a PID. Run `asw reap --role ROLE` for " + ", ".join(reap) + ".")
    if advice:
        view["next_step"] = " ".join(advice)
    return view


def cmd_audit(args: argparse.Namespace) -> int:
    """Report evidence gaps in every mission of a ledger. Read-only, deterministic, no model, nothing run."""
    try:
        report = audit_ledger(
            Path(args.squad_dir) / DB_NAME, as_of=args.as_of,
            stale_hours=args.stale_after_hours, abandoned_hours=args.abandoned_after_hours,
            random_key=args.random_key,
        )
    except ValueError:
        raise
    except (OSError, sqlite3.Error) as exc:
        raise ValueError(f"Audit failed: {type(exc).__name__}") from exc
    _emit(report)
    if args.fail_on_findings and report["findings"]:
        return EXIT_GATE_BLOCKED
    return EXIT_OK


def cmd_scrub(args: argparse.Namespace) -> int:
    """Strip vendor names from text, so an ``arena`` judge scores answers blind."""
    if (args.file is None) == (args.text is None):
        raise ValueError("Give exactly one of --file or --text")
    text = Path(args.file).read_text(encoding="utf-8") if args.file is not None else args.text
    text = redact_text(text)
    scrubbed = strip_vendor_labels(text)
    marker = strip_vendor_labels("OpenAI")
    redactions = scrubbed.count(marker) - text.count(marker)
    if args.out is None:
        _emit({"ok": True, "scrubbed": scrubbed, "redactions": redactions})
        return EXIT_OK
    out = Path(args.out)
    if args.file is not None and out.resolve() == Path(args.file).resolve():
        raise ValueError("--out must not overwrite --file")
    write_private_text(out, scrubbed)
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
        if isinstance(data, dict) and (tokens or cost is not None):
            data = {**data, "tokens_used": tokens, "cost_usd": cost}
    result, flags = guard_worker_result(data)
    if result.role != args.role:
        raise ValueError(f"Result role {result.role!r} does not match role {args.role!r}")
    redacted_result, _ = redact_data(result)
    return redacted_result, flags


def _discard_worker_terminal(state: MissionState, role: str) -> dict[str, Any]:
    """Best effort: the outcome is already recorded, and G1 still sees a survivor. Collecting again retries."""
    details = state.workers.get(role, {}).get("details", {})
    if details.get("dispatch_mode") != "herdr-core" or not details.get("terminal_id"):
        return {}
    try:
        labels = herdr.launch_labels(state.mission_id, role, details.get("spawn_token", ""))
        return {"herdr_cleanup": herdr.kill_and_remove_terminal(details["terminal_id"], labels=labels)}
    except (herdr.HerdrError, ValueError) as exc:
        return {"herdr_cleanup": {"terminal_id": details["terminal_id"], "error": redact_text(str(exc))}}


def _fail_payload(store: LedgerStore, mission_id: str, role: str, reason: str) -> dict[str, Any]:
    """The failure reason plus any spend the worker's CLI output shows, so failed runs count too."""
    tokens, cost = host_usage(store, mission_id, role)
    return {"reason": redact_text(reason), **({"tokens_used": tokens, "cost_usd": cost} if tokens or cost is not None else {})}


def _is_managed_base(defaults: Mapping[str, Any], mission_id: str, path: Path) -> bool:
    base_dir = defaults.get("base_dir")
    worktree_root = defaults.get("worktree_root")
    if not isinstance(base_dir, str) or not base_dir or not isinstance(worktree_root, str) or not worktree_root:
        return False
    base_path = Path(base_dir)
    wt_root = Path(worktree_root)
    mission_root = wt_root / mission_id
    if base_path.is_symlink() or mission_root.is_symlink() or path.is_symlink():
        return False
    try:
        resolved = path.resolve()
        expected = base_path.resolve()
        m_resolved = mission_root.resolve()
        return (
            resolved == expected
            and expected.is_relative_to(m_resolved)
            and expected != m_resolved
            and expected.is_relative_to(wt_root.resolve())
        )
    except OSError:
        return False


def _revision_chain_ok(events: list[LedgerEvent], role: str, revision: str) -> tuple[bool, str]:
    """Check ROLE completed -> changes_requested -> ... -> REVISION completed -> approved with evidence."""
    ordered = sorted(events, key=lambda e: e.seq)

    def latest_complete(target: str) -> LedgerEvent | None:
        return next((e for e in reversed(ordered) if e.event_type is EventType.WORKER_COMPLETE and e.role == target), None)

    def latest_complete_seq(target: str) -> int | None:
        ev = latest_complete(target)
        return ev.seq if ev is not None else None

    if latest_complete_seq(role) is None:
        return False, f"Role {role!r} has not completed."
    rev_complete_ev = latest_complete(revision)
    if rev_complete_ev is None:
        return False, f"Revision {revision!r} has not completed."
    rev_complete = rev_complete_ev.seq
    rev_decisions = [
        e for e in ordered
        if e.event_type is EventType.DECISION and e.role == revision and e.seq > rev_complete
        and isinstance(e.payload, dict)
        and e.payload.get("result") in ("approved", "changes_requested")
    ]
    if not rev_decisions or rev_decisions[-1].payload.get("result") != "approved":
        return False, f"Revision {revision!r}'s latest decision after completion is not approved."
    rev_result = rev_complete_ev.payload.get("result") if isinstance(rev_complete_ev.payload, dict) else None
    rev_claims_raw = rev_result.get("claims", []) if isinstance(rev_result, dict) else []
    rev_claims = [c for c in rev_claims_raw if isinstance(c, dict) and isinstance(c.get("claim_id"), str)]
    if not rev_claims:
        return False, f"Revision {revision!r} has no claims in its latest completion."
    evaluated = evaluate_claims(ordered)
    replayed = evaluated["replayed_keys"]
    superseded = evaluated["superseded_keys"]
    unreplayed = sorted(
        c["claim_id"] for c in rev_claims
        if c.get("verdict") == ClaimVerdict.VERIFIED.value
        and claim_key(revision, c["claim_id"]) not in replayed
        and claim_key(revision, c["claim_id"]) not in superseded
    )
    if unreplayed:
        return False, f"Revision {revision!r} has unreplayed VERIFIED claims: {', '.join(unreplayed)}."
    seen = {role}
    queue = [role]
    while queue:
        current = queue.pop(0)
        comp_seq = latest_complete_seq(current)
        if comp_seq is None:
            continue
        for e in ordered:
            if (e.event_type is EventType.DECISION and e.role == current and e.seq > comp_seq
                    and isinstance(e.payload, dict) and e.payload.get("result") == "changes_requested"):
                nxt = e.payload.get("evidence")
                if nxt == revision:
                    return True, ""
                if isinstance(nxt, str) and nxt and nxt not in seen:
                    seen.add(nxt)
                    queue.append(nxt)
    return False, f"No changes_requested decision after {role!r}'s completion leads to {revision!r}."


def cmd_supersede(args: argparse.Namespace) -> int:
    refuse_secret("The role or --by", args.role, args.by)
    validate_role(args.role)
    validate_role(args.by)
    if args.role == args.by:
        raise ValueError("A role cannot supersede itself")
    if not isinstance(args.why, str) or not args.why.strip():
        raise ValueError("asw supersede needs a non-empty --why")
    refuse_secret("why", args.why)
    store = LedgerStore(args.squad_dir)
    with store.transaction() as tx:
        events = tx.events(args.mission_id)
        state = _state_in(tx, args.mission_id)
        if state.status != "ACTIVE":
            raise ValueError(f"Mission already finished: {args.mission_id}")
        ok, reason = _revision_chain_ok(events, args.role, args.by)
        if not ok:
            raise ValueError(reason)
        spellings = held_out_redactions(state, events)
        payload = {"by": args.by, "why": redact_held_out(redact_text(args.why.strip()), spellings)}
        event = tx.append(args.mission_id, EventType.CLAIM_SUPERSEDED, payload, args.role)
        updated = [*events, event]
    retired = sorted(
        key for key in superseded_claims(updated)
        if json.loads(key)[0] == args.role
    )
    report: dict[str, Any] = {"ok": True, "event": event, "superseded_claims": retired}
    try:
        publish(store, args.mission_id, resume=False)
    except (OSError, ValueError) as exc:
        report["projection_error"] = redact_text(str(exc))
    _emit(report)
    return EXIT_OK


def cmd_decide(args: argparse.Namespace) -> int:
    refuse_secret("The role", args.role)
    validate_role(args.role)
    store = LedgerStore(args.squad_dir)
    payload = {key: redact_text(getattr(args, key)) for key in ("what", "why", "evidence", "result")}
    with store.transaction() as tx:
        # A decision after finish would leave result.json and resume.md stale.
        if _state_in(tx, args.mission_id).status != "ACTIVE":
            raise ValueError(f"Mission already finished: {args.mission_id}")
        event = tx.append(args.mission_id, EventType.DECISION, payload, args.role)
    report = {"ok": True, "event": event, "decisions_tsv": _mission_dir(store, args.mission_id) / "decisions.tsv"}
    try:
        publish(store, args.mission_id, resume=False)
    except (OSError, ValueError) as exc:
        # The decision is recorded: failing here would invite a retry that records it twice.
        report["projection_error"] = (f"{redact_text(str(exc))}; the decision is recorded, and "
                                      "`asw status --write-resume` writes the file again")
    _emit(report)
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

    None only when no held-out bundle and no test command is recorded or given. Once either is,
    every part but the bundle must resolve: a configured G3 command always runs, bundle or not.
    """
    bundle = args.held_out_bundle or defaults.get("held_out_bundle")
    if args.test is not None and args.g3_cmd_json is not None:
        raise ValueError("Give --test or --g3-cmd-json, not both")
    refuse_secret_command("--test", args.test)
    refuse_secret_command("--g3-cmd-json", args.g3_cmd_json)
    if bundle is None and args.test is None and args.g3_cmd_json is None and not defaults.get("g3_cmd"):
        given = [flag for flag, value in (("--base-repo", args.base_repo), ("--head", args.head_repo))
                 if value is not None]
        if given:
            raise ValueError(f"{', '.join(given)} need a G3 test command (--test, or asw start --test)")
        return None
    if args.g3_cmd_json is not None:
        command = json.loads(args.g3_cmd_json)
        if not (isinstance(command, list) and command and all(isinstance(c, str) for c in command)):
            raise ValueError("--g3-cmd-json must be a non-empty JSON list of strings")
        refuse_secret_command("--g3-cmd-json", command)
    elif args.test is not None:
        command = shlex.split(args.test)
    else:
        command = defaults.get("g3_cmd")
        refuse_secret_command("The recorded test command", command)
    base = args.base_repo or defaults.get("base_dir")
    head = args.head_repo or str(git_toplevel(Path.cwd()) or Path.cwd().resolve())
    missing = [name for name, value in (("--base-repo", base), ("--test", command)) if not value]
    if missing:
        source = "the held-out bundle" if bundle is not None else "the test command"
        raise ValueError(f"G3 is configured by {source} but has no {' or '.join(missing)}")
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


_DISPOSABLE_CACHES = frozenset({"__pycache__", ".pytest_cache"})


def _worktree_entries(path: Path) -> tuple[bool, list[str], list[str]]:
    """Return ``(ok, kept, disposable)`` entries from ``git status`` for a worktree."""
    done = _git(path, "status", "--porcelain", "-z", "--untracked-files=all", "--ignored=traditional",
                check=False)
    if done.returncode != 0:
        return False, [], []
    kept: list[str] = []
    disposable: list[str] = []
    parts = done.stdout.split("\0")
    index = 0
    while index < len(parts):
        entry = parts[index]
        index += 1
        if not entry:
            continue
        code, name = entry[:2], entry[3:]
        if not code or len(entry) < 4:
            continue
        if "R" in code or "C" in code:
            index += 1  # the original path of a rename or copy follows
        # A cache directory is disposable only for what git calls untracked or ignored: a tracked,
        # modified, staged, deleted or renamed file there is work.
        if code in ("??", "!!") and any(part in _DISPOSABLE_CACHES for part in Path(name).parts):
            disposable.append(name)
            continue
        kept.append(name)
    return True, kept, disposable


def _worktree_content(path: Path) -> tuple[bool, list[str]]:
    """Entries in a worktree worth keeping (untracked, ignored or modified); caches are ignored."""
    ok, kept, _ = _worktree_entries(path)
    return ok, kept


def _remove_disposable_caches(path: Path) -> None:
    """Delete untracked/ignored disposable cache entries before non-forced ``git worktree remove``."""
    ok, kept, disposable = _worktree_entries(path)
    if not ok or kept or not disposable:
        return
    root = path.resolve()
    for name in disposable:
        rel = Path(name.rstrip("/"))
        if rel.is_absolute() or ".." in rel.parts or not rel.parts:
            continue
        parent = root
        safe = True
        for part in rel.parts[:-1]:
            parent = parent / part
            try:
                if not stat.S_ISDIR(os.lstat(parent).st_mode):
                    safe = False
                    break
            except OSError:
                safe = False
                break
        if not safe:
            continue
        target = parent / rel.parts[-1]
        try:
            mode = os.lstat(target).st_mode
            if stat.S_ISDIR(mode):
                shutil.rmtree(target)
            else:
                target.unlink()
        except OSError:
            pass


def _path_identity(path: Path) -> dict[str, int] | None:
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return {"dev": int(info.st_dev), "ino": int(info.st_ino)}


def _worktree_registrations(base_repo: Path) -> dict[Path, dict[str, Any]]:
    """The registered worktrees, keyed by resolved path, from ``git worktree list --porcelain``."""
    listing = _git(base_repo, "worktree", "list", "--porcelain", check=False).stdout
    entries: dict[Path, dict[str, Any]] = {}
    current: dict[str, Any] | None = None
    for line in listing.splitlines():
        if line.startswith("worktree "):
            path = Path(line[len("worktree "):]).resolve()
            current = entries.setdefault(path, {})
        elif current is not None:
            if line.startswith("HEAD "):
                current["head"] = line[len("HEAD "):]
            elif line.startswith("branch "):
                current["branch"] = line[len("branch "):]
            elif line == "detached":
                current["detached"] = True
            elif not line:
                current = None
    return entries


def _recorded_worktree_identities(events: list[LedgerEvent]) -> dict[str, dict[str, int]]:
    identities: dict[str, dict[str, int]] = {}
    for event in events:
        if event.event_type is EventType.MISSION_PLAN and isinstance(event.payload.get("worktree_identities"), dict):
            identities.update(event.payload["worktree_identities"])
    return identities


class _PruneResult:
    def __init__(self) -> None:
        self.removed: list[str] = []
        self.errors: list[dict[str, str]] = []
        self.skipped: list[dict[str, str]] = []


def _prune_worktrees(store: LedgerStore, mission_id: str) -> _PruneResult:
    """Remove the mission's managed worktrees (branches and the held-out bundle are kept)."""
    result = _PruneResult()
    events = store.events(mission_id)
    defaults = mission_state(events).defaults
    base_repo = defaults.get("base_repo")
    if not base_repo or not Path(base_repo).is_dir():
        return result
    root = defaults.get("worktree_root")
    if not root:
        return result
    mission_root = Path(root) / validate_mission_id(mission_id)
    if mission_root.is_symlink():  # asw makes no links there, so what it leads to is not asw's
        return result
    mission_root = mission_root.resolve()
    managed = [path for path in _managed_worktrees(events, defaults) if os.path.lexists(path)]
    if not managed:  # nothing left: a repeated finish or abort does no more work
        return result
    registered = _worktree_registrations(Path(base_repo))
    for path in managed:
        if Path(path).is_symlink():
            result.skipped.append({"path": path, "reason": "is a symlink; left in place"})
            continue
        resolved = Path(path).resolve()
        # Only worktrees under <worktree_root>/<mission> that git still knows: never a user's, never a plain dir.
        if not resolved.is_relative_to(mission_root) or resolved == mission_root or resolved not in registered:
            continue
        try:
            with _worktree_lock(store, mission_id, resolved.name):
                if Path(path).is_symlink():
                    result.skipped.append({"path": path, "reason": "is a symlink; left in place"})
                    continue
                latest = store.events(mission_id)  # the role may have been launched again by now
                state = mission_state(latest)
                latest_defaults = state.defaults
                if (state.status == "ACTIVE" and resolved.name in active_workers(state)
                        or live_processes(latest, resolved.name)):
                    continue
                # Identity, branch and registration all come from the ledger events read under the lock.
                base_path = latest_defaults.get("base_dir")
                base_resolved = Path(base_path).resolve() if base_path else None
                expected_workers: dict[Path, dict[str, Any]] = {}
                identities = _recorded_worktree_identities(latest)
                for event in latest:
                    if (event.event_type is EventType.WORKER_SPAWNING and event.payload.get("managed_worktree")
                            and event.payload.get("work_dir")):
                        worker_path = Path(event.payload["work_dir"]).resolve()
                        expected_workers[worker_path] = event.payload
                        if isinstance(event.payload.get("worktree_identity"), dict):
                            identities[str(worker_path)] = event.payload["worktree_identity"]
                entry = _worktree_registrations(Path(base_repo)).get(resolved)
                if resolved == base_resolved:
                    expected_branch = None
                    expected_head = latest_defaults.get("base_sha")
                else:
                    payload = expected_workers.get(resolved)
                    expected_branch = (payload or {}).get("branch") or f"{mission_id}/{resolved.name}"
                    expected_head = None
                if entry is None:
                    result.skipped.append({"path": path, "reason":
                        "is no longer registered as a worktree; left in place"})
                    continue
                if expected_branch is None:
                    branch_ok = bool(entry.get("detached")) and (expected_head is None
                                                                 or entry.get("head") == expected_head)
                else:
                    branch_ok = entry.get("branch") == f"refs/heads/{expected_branch}"
                if not branch_ok:
                    result.skipped.append({"path": path, "reason":
                        "is now a different worktree than asw created; left in place"})
                    continue
                recorded = identities.get(str(resolved)) or identities.get(path)
                observed = _path_identity(resolved)
                if recorded is None or observed is None or recorded != observed:
                    result.skipped.append({"path": path, "reason":
                        "worktree identity no longer matches what asw created; left in place"})
                    continue
                ok, kept = _worktree_content(resolved)
                if not ok:
                    result.errors.append({"path": path, "error": "could not check the worktree for changes"})
                    continue
                if kept:
                    result.skipped.append({"path": path, "reason":
                        f"contains untracked or ignored files ({kept[0]}); remove them or keep the worktree"})
                    continue
                _remove_disposable_caches(resolved)
                done = _git(Path(base_repo), "worktree", "remove", path, check=False)
                if done.returncode == 0:
                    result.removed.append(path)
                else:
                    detail = redact_text(one_line(done.stderr or done.stdout) or "git worktree remove failed")
                    ok_after, kept_after = _worktree_content(resolved)
                    if (ok_after and kept_after) or "contains modified or untracked files" in detail:
                        why = (f"contains untracked or ignored files ({kept_after[0]})"
                               if ok_after and kept_after else "contains modified or untracked files")
                        result.skipped.append({"path": path,
                                               "reason": f"{why}; remove them or keep the worktree"})
                    else:
                        result.errors.append({"path": path, "error": detail})
        except RuntimeError as exc:  # a spawn is using it at this moment
            result.errors.append({"path": path, "error": redact_text(str(exc))})
    _git(Path(base_repo), "worktree", "prune", check=False)
    return result


def _try_finish(args: argparse.Namespace, store: LedgerStore, state: MissionState) -> tuple[int | None, Any]:
    """Check the gates and append the mission's one ``MISSION_FINISH``.

    Returns ``(None, G3 output)`` once the mission is finished, by this call or by another one that
    got there first, else ``(exit code, None)`` after reporting why not. Hashing, G3, process and
    Herdr checks all run outside the write lock, on one snapshot. The event is appended only if the
    mission's last event is still that snapshot's, so a second finish, or one over a ledger that has
    moved on, cannot be committed.
    """
    defaults = state.defaults
    _, _, env_policy = _resolve_mission_config(args, defaults)
    settings = _g3_settings(args, defaults)
    digest = bundle_digest(Path(settings["bundle"])) if settings is not None and settings["bundle"] else None
    with store.transaction() as tx:
        state = _state_in(tx, args.mission_id)
        if state.status != "ACTIVE":
            return None, None
        if digest is not None:
            _pin_bundle(tx, args.mission_id, digest)
        events = tx.events(args.mission_id)
        pin = _pinned_bundle(events)
    snapshot = events[-1].seq
    # Only recorded herdr dispatches (or the flag) ask Herdr, and a failed query raises: G1 never
    # passes on an unanswered question.
    ask_herdr = args.check_herdr or uses_herdr(events)

    def herdr_roles() -> list[str] | None:
        return herdr.working_mission_roles(args.mission_id) if ask_herdr else None

    g3 = None
    g3_output: dict[str, Any] = {}
    if pin is not None and digest is None:
        g3 = {"passed": False, "status": "REQUIRED",
              "reason": "a held-out bundle is pinned to this mission; pass --held-out-bundle"}
    elif settings is not None:
        working = herdr_roles()
        g1 = check_g1_liveness(
            state, processes=recorded_processes(events),
            herdr_working_roles_fn=None if working is None else lambda: working,
        )
        # Clean-base G3 itself refuses to run anything unless G1 passed.
        recorded_base_dir = defaults.get("base_dir")
        recorded_base_sha = defaults.get("base_sha")
        base_path = Path(settings["base"])
        base_drift_reason = None
        use_recorded_base = (
            isinstance(recorded_base_dir, str) and recorded_base_dir
            and isinstance(recorded_base_sha, str) and recorded_base_sha
            and base_path.resolve() == Path(recorded_base_dir).resolve()
        )
        managed_base = _is_managed_base(defaults, args.mission_id, base_path) if use_recorded_base else False
        # Share the base replay lock so G3 never cleans or copies a managed base out from under `asw verify`.
        base_lock = (
            exclusive(
                _mission_dir(store, args.mission_id) / ".worktree-base-replay.lock",
                "A replay is running on the base worktree; try Finish again when it finishes.",
                wait=False,
            )
            if managed_base
            else nullcontext()
        )
        try:
            with base_lock:
                if use_recorded_base:
                    ok, _restored, msg = verify_base_worktree(base_path, recorded_base_sha, managed=managed_base)
                    if not ok:
                        base_drift_reason = msg
                if base_drift_reason is not None:
                    g3 = {"passed": False, "status": "FAIL", "reason": redact_text(base_drift_reason),
                          "tamper_detected": [], "exit_code": None}
                else:
                    full = run_clean_base_g3(
                        base_path, Path(settings["head"]),
                        Path(settings["bundle"]) if settings["bundle"] else None, settings["command"],
                        g1_result=g1, timeout_s=settings["timeout"], expected_manifest_sha256=pin,
                        allowed_diff_prefixes=settings["prefixes"], env_policy=env_policy,
                    )
                    g3, _ = redact_data({key: full[key] for key in G3_PERSISTED if key in full})
                    g3_output = {"g3_output": {  # test output comes from worker code: untrusted
                        name: wrap_untrusted_output(redact_text(full[name]))
                        for name in ("stdout_tail", "stderr_tail") if full.get(name)
                    }}
        except RuntimeError as exc:
            g3 = {"passed": False, "status": "FAIL", "reason": redact_text(str(exc)),
                  "tamper_detected": [], "exit_code": None}
    gates = evaluate_gates(  # G1 again: G3 may have taken minutes
        state, recorded_processes(events), replayed=replayed_claims(events), g3_result=g3,
        herdr_roles=herdr_roles(),
    )
    passed = all(gate["passed"] for gate in gates.values())
    if passed:  # fail while the mission is still ACTIVE if the artifact directory cannot exist
        private_mkdir(_mission_dir(store, args.mission_id))
    payload = {"status": "FINISHED", "gate_results": gates, "evidence_coverage": claim_coverage(events)}
    with store.transaction() as tx:
        current = tx.events(args.mission_id)
        if any(e.event_type is EventType.MISSION_FINISH and event_time(e) is not None for e in current):
            return None, None
        changed = current[-1].seq != snapshot
        if passed and not changed:
            tx.append(args.mission_id, EventType.MISSION_FINISH, payload)
    if changed:
        _emit({"ok": False, "mission_id": args.mission_id,
               "message": "ledger changed while the gates were checked; run finish again"})
        return EXIT_GATE_BLOCKED, None
    if not passed:
        _emit({"ok": False, "mission_id": args.mission_id, "gate_results": gates, **g3_output})
        return EXIT_GATE_BLOCKED, None
    return None, g3_output


def _capture_absent(path: Path) -> bool:
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False


def _capture_launches(events: Iterable[LedgerEvent],
                      roles: Iterable[str] | None = None) -> list[tuple[str, Any, str]]:
    """Unique ``(role, spawn_token, log_path)`` launches with captures in ``events``."""
    allowed = None if roles is None else set(roles)
    seen: set[tuple[str, Any, str]] = set()
    launches: list[tuple[str, Any, str]] = []
    for event in events:
        log = event.payload.get("log_path")
        if (event.event_type is EventType.WORKER_RUNNING and log and event.role
                and (allowed is None or event.role in allowed)):
            key = (event.role, event.payload.get("spawn_token"), str(log))
            if key not in seen:
                seen.add(key)
                launches.append(key)
    return launches


def _scoped_launches_after(events_before: list[LedgerEvent], events_after: list[LedgerEvent],
                           roles: Iterable[str],
                           target_tokens: Mapping[str, Any]) -> list[tuple[str, Any, str]]:
    """Launches seen before reap, plus a launch whose same ``spawn_token`` transitioned to running."""
    launches = _capture_launches(events_before, roles)
    seen = set(launches)
    for role, token, log in _capture_launches(events_after, roles):
        if token is not None and token == target_tokens.get(role) and (role, token, log) not in seen:
            seen.add((role, token, log))
            launches.append((role, token, log))
    return launches


def _capture_cleanup(events: list[LedgerEvent], roles: Iterable[str] | None = None, *,
                     launches: Iterable[tuple[str, Any, str]] | None = None,
                     retry_hint: str = "run reap again") -> dict[str, Any]:
    """Discard raw captures (of ``launches``, ``roles``, or all) and report the same shape as finish."""
    selected = None if roles is None else list(dict.fromkeys(roles))
    scoped = None if launches is None else list(dict.fromkeys(launches))
    error = None
    try:
        if scoped is not None:
            discarded = True
            for role, token, log in scoped:
                try:
                    if not discard_launch_capture(events, role, Path(log), spawn_token=token):
                        discarded = False
                except (OSError, RuntimeError, ValueError) as exc:
                    discarded = False
                    error = error or redact_text(str(exc))
        elif selected is None:
            discarded = discard_captures(events)
        else:
            discarded = True
            for role in selected:
                if not discard_captures(events, role):
                    discarded = False
    except (OSError, RuntimeError, ValueError) as exc:
        discarded = False
        error = redact_text(str(exc))
    cleanup: dict[str, Any] = {"discarded": discarded}
    if not discarded:
        target_launches = scoped if scoped is not None else _capture_launches(events, selected)
        candidates: list[str] = []
        remaining: list[str] = []
        for _role, _token, log in target_launches:
            capture_dir = codex_capture_path_for(Path(log)).parent
            text = str(capture_dir)
            if text not in candidates:
                candidates.append(text)
            if (os.path.lexists(capture_dir) or not _capture_absent(capture_dir)) and text not in remaining:
                remaining.append(text)
        cleanup["remaining"] = remaining or candidates
        cleanup["error"] = error or f"raw capture cleanup failed; {retry_hint}"
    return cleanup


def _finish_warnings(state: MissionState, events: list[LedgerEvent], coverage: Mapping[str, Any]) -> list[str]:
    """What passed the gates but should not be taken as proof. All from the ledger, so a retry repeats it."""
    warnings = []
    if state.gate_results.get("G3", {}).get("status") == "NOT_CONFIGURED":
        warnings.append("G3 is not configured: no test command was run on the finished work.")
    check = next((e.payload[BASE_CHECK] for e in reversed(events)
                  if e.event_type is EventType.MISSION_PLAN and e.payload.get(BASE_CHECK)), {})
    if check.get("status") == "passes_on_base":
        warnings.append("The held-out tests already passed on base, before any work: they may test nothing new.")
    if weak := coverage["weak_claims"]:
        names = ", ".join(f"{claim['role']}:{claim['claim_id']}" for claim in weak)
        more = coverage["weak_claims_truncated"]
        warnings.append(f"Weak evidence for {names}{f' and {more} more' if more else ''}: "
                        "each verify reason says why.")
    return warnings


def cmd_finish(args: argparse.Namespace) -> int:
    """Finish the mission once. On a finished one, complete what is left and report the same result."""
    store = LedgerStore(args.squad_dir)
    state = _state_in(store, args.mission_id)
    g3_output = None
    if state.status == "ACTIVE":
        code, g3_output = _try_finish(args, store, state)
        if code is not None:
            return code
    # The finish is committed. Everything below only follows from it, so a retry can repeat it.
    state, coverage = publish(store, args.mission_id)
    prune_result = _prune_worktrees(store, args.mission_id)
    events = store.events(args.mission_id)
    capture_cleanup = _capture_cleanup(events, retry_hint="run finish again")
    _clear_current(args.squad_dir, args.mission_id)
    out = _mission_dir(store, args.mission_id)
    report: dict[str, Any] = {
        "ok": True,
        "mission_id": args.mission_id,
        "status": state.status,
        "gate_results": state.gate_results,
        "evidence_coverage": coverage,
        "warnings": _finish_warnings(state, events, coverage),
        "artifacts": [out / "result.json", out / "resume.md", out / "decisions.tsv"],
        "pruned": prune_result.removed,
        "prune_errors": prune_result.errors,
        "prune_skipped": prune_result.skipped,
        "capture_cleanup": capture_cleanup,
        **(g3_output or {}),
    }
    _emit(report)
    return EXIT_OK


def _verdict_payload(claim_id: str, replay: Any, evidence: EvidenceRecord | None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "claim_id": claim_id,
        "verdict": replay.verdict,
        "reason": replay.reason,
        **{name: getattr(replay, name, None)
           for name in ("base_exit_code", "head_exit_code", "overlay_exit_code", "contrast")},
    }
    if evidence is not None:
        payload["evidence"] = evidence
    redacted, _ = redact_data(to_dict(payload))
    return redacted


CLAIM_SPEC_KEYS = {"role", "claim_id", "command", "base_dir", "head_dir", "artifact", "artifact_hash",
                   "t0", "t1", "timeout"}


def _replay_dirs(state: MissionState, role: str, base_dir: str | None, head_dir: str | None) -> tuple[Any, Any]:
    """The given directories, else the recorded base worktree and the role's recorded work_dir."""
    work_dir = state.workers.get(role, {}).get("details", {}).get("work_dir")
    return base_dir or state.defaults.get("base_dir"), head_dir or work_dir


def _raw_claim_specs(args: argparse.Namespace) -> list[dict[str, Any]]:
    """What the command line asks to verify: every ``--claim``, or the one ROLE CLAIM_ID COMMAND."""
    if not args.claim:
        return [{"role": args.role, "claim_id": args.claim_id, "command": args.command_line}]
    specs = []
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
        specs.append(data)
    return specs


def _claim_specs(args: argparse.Namespace, state: MissionState) -> list[dict[str, Any]]:
    """Each requested claim as a full spec; flags and then the ledger fill what it omits."""
    specs: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for data in _raw_claim_specs(args):
        for key in ("role", "command"):
            if not isinstance(data.get(key), str) or not data[key].strip():
                raise ValueError(f"A claim to verify needs a non-empty {key}")
        if not schema.valid_claim_id(data.get("claim_id")):
            raise ValueError("A claim to verify needs a non-empty claim_id")
        validate_role(data["role"])
        name = f"{data['role']}:{data['claim_id']}"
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
            raise ValueError(f"Claim {name}: timeout must be a positive number")
        key = (spec["role"], spec["claim_id"])
        if key in seen:
            raise ValueError(f"Claim given twice: {name}")
        seen.add(key)
        specs.append(spec)
    return specs


_LIFECYCLE_EVENTS = frozenset({
    EventType.WORKER_SPAWNING, EventType.WORKER_RUNNING, EventType.WORKER_COMPLETE,
    EventType.WORKER_FAIL, EventType.WORKER_REAP,
})


def _claim_basis(
    args: argparse.Namespace, events: list[LedgerEvent],
) -> tuple[MissionState, list[dict[str, Any]]]:
    """Everything each verification relies on, read from one view of the ledger.

    Two equal bases mean the same claim, reported by the same completion of the same launch, to be
    checked in the same directories under the same config. A claim that is not active is None.
    """
    state = _known_state(args.mission_id, events)
    if state.status != "ACTIVE":
        raise ValueError(f"Mission already finished: {args.mission_id}")
    generations = claim_generations(events)
    lifecycle: dict[str, int] = {}  # the latest lifecycle event of each role
    for event in events:
        if event.role is not None and event.event_type in _LIFECYCLE_EVENTS:
            lifecycle[event.role] = event.seq
    basis = []
    for spec in _claim_specs(args, state):
        refuse_secret("The role or claim id", spec["role"], spec["claim_id"])
        key = claim_key(spec["role"], spec["claim_id"])
        worker = state.workers.get(spec["role"], {})
        details = worker.get("details", {})
        basis.append({
            "spec": spec, "claim": state.claims.get(key), "generation": generations.get(key),
            "launch": (worker.get("spawns", 0), details.get("spawn_token"), details.get("work_dir")),
            "lifecycle_seq": lifecycle.get(spec["role"]),
            "config": state.defaults.get("config"),
        })
    return state, basis


def _replay_task(spec: dict[str, Any], claim: Any) -> dict[str, Any]:
    """The keyword arguments of ``verify_query_evidence`` or ``replay_code_evidence`` for one claim."""
    if spec["artifact"] is not None:
        reported = claim.evidence
        window = (spec["t0"], spec["t1"]) if spec["t0"] or spec["t1"] else (reported and reported.time_window)
        evidence = EvidenceRecord(
            command=spec["command"], mode=EvidenceMode.ARTIFACT_VERIFIED, time_window=window,
            artifact_hash=spec["artifact_hash"] or (reported and reported.artifact_hash),
        )
        return {"claim_id": spec["claim_id"], "role": spec["role"], "evidence": evidence,
                "artifact_path": Path(spec["artifact"])}
    for name in ("base_dir", "head_dir"):
        if spec[name] is None or not Path(spec[name]).is_dir():
            raise ValueError(f"Claim {spec['role']}:{spec['claim_id']} needs {name} to be a directory: give "
                             f"--{name.replace('_', '-')}, or --artifact for a query claim")
    return {"claim_id": spec["claim_id"], "role": spec["role"], "command": spec["command"],
            "base_dir": Path(spec["base_dir"]), "head_dir": Path(spec["head_dir"]), "timeout_s": spec["timeout"]}


@contextmanager
def _base_replay_session(
    store: LedgerStore,
    mission_id: str,
    base_dir: Path,
    base_sha: str,
    *,
    managed: bool,
) -> Any:
    """Coordinate managed-base cleanup across concurrent replays without deleting an active replay's files."""
    state: dict[str, str | None] = {"drifted_after": None}
    if not managed:
        ok_before, _restored, msg_before = verify_base_worktree(base_dir, base_sha, managed=False)
        if not ok_before:
            raise ValueError(msg_before)
        try:
            yield state
        finally:
            ok_after, restored_after, msg_after = verify_base_worktree(base_dir, base_sha, managed=False)
            if not ok_after or restored_after:
                state["drifted_after"] = msg_after or f"Base worktree {base_dir} changed during replay."
        return

    # Lone caller cleans/restores under LOCK_EX then atomically downgrades to LOCK_SH;
    # concurrent callers share LOCK_SH and only the last finisher cleans/restores.
    lock_path = _mission_dir(store, mission_id) / ".worktree-base-replay.lock"
    private_mkdir(lock_path.parent)
    fd = open_lock(lock_path)
    entered = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fcntl.flock(fd, fcntl.LOCK_SH)
            ok_before, _restored, msg_before = verify_base_worktree(base_dir, base_sha, managed=False)
            if not ok_before:
                raise ValueError(msg_before)
        else:
            ok_before, _restored, msg_before = verify_base_worktree(base_dir, base_sha, managed=True)
            if not ok_before:
                raise ValueError(msg_before)
            fcntl.flock(fd, fcntl.LOCK_SH)
        entered = True
        yield state
    finally:
        try:
            if entered:
                ok_check, _restored, msg_check = verify_base_worktree(base_dir, base_sha, managed=False)
                if not ok_check:
                    state["drifted_after"] = msg_check or f"Base worktree {base_dir} changed during replay."
                fcntl.flock(fd, fcntl.LOCK_UN)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    pass
                else:
                    ok_after, restored_after, msg_after = verify_base_worktree(base_dir, base_sha, managed=True)
                    if not ok_after or restored_after:
                        state["drifted_after"] = (
                            state["drifted_after"] or msg_after or f"Base worktree {base_dir} changed during replay."
                        )
        finally:
            os.close(fd)


def cmd_verify(args: argparse.Namespace) -> int:
    """Replay evidence for existing claims. Exit 0 if all are VERIFIED, 1 if not, 2 on a usage error.

    One claim and a ``--claim`` batch take the same path: read the basis, replay without any lock,
    then record every verdict in one transaction, or none if any basis changed meanwhile. Commands
    run unsandboxed in both directories; a batch replays in parallel and is recorded in the order given.
    """
    if args.claim:
        if any(value is not None for value in (args.role, args.claim_id, args.command_line, args.artifact)):
            raise ValueError("--claim cannot be combined with ROLE CLAIM_ID COMMAND or --artifact")
    else:
        missing = [name for name, value in
                   (("ROLE", args.role), ("CLAIM_ID", args.claim_id), ("COMMAND", args.command_line))
                   if value is None]
        if missing:
            raise ValueError(f"Missing {', '.join(missing)}: asw verify ROLE CLAIM_ID COMMAND (or give --claim)")
    store = LedgerStore(args.squad_dir)
    state, basis = _claim_basis(args, store.events(args.mission_id))
    for entry in basis:
        if entry["claim"] is None:
            raise ValueError(f"No claim {entry['spec']['claim_id']!r} from role {entry['spec']['role']!r}")
    _, _, env_policy = _resolve_mission_config(args, state.defaults)
    recorded_base_dir = state.defaults.get("base_dir")
    recorded_base_sha = state.defaults.get("base_sha")
    checkouts = {entry["spec"][name] for entry in basis if entry["spec"]["artifact"] is None
                 for name in ("base_dir", "head_dir") if entry["spec"][name]}
    uses_recorded_base = (
        isinstance(recorded_base_dir, str) and bool(recorded_base_dir)
        and isinstance(recorded_base_sha, str) and bool(recorded_base_sha)
        and any(Path(p).resolve() == Path(recorded_base_dir).resolve() for p in checkouts if Path(p).is_dir())
    )
    managed_base = (
        _is_managed_base(state.defaults, args.mission_id, Path(recorded_base_dir))
        if uses_recorded_base and isinstance(recorded_base_dir, str) else False
    )
    base_session = (
        _base_replay_session(
            store, args.mission_id, Path(recorded_base_dir), recorded_base_sha, managed=managed_base,
        )
        if uses_recorded_base and isinstance(recorded_base_dir, str) and isinstance(recorded_base_sha, str)
        else nullcontext({"drifted_after": None})
    )
    with base_session as base_state, track_own_untracked() as own_untracked:
        before_replay = {path: (git_head(Path(path)), worktree_fingerprint(Path(path)))
                         for path in checkouts if Path(path).is_dir()}
        tasks = [_replay_task(entry["spec"], entry["claim"]) for entry in basis]
        reset_replay_cancel()
        with _sigterm_as_exit(kill_active_replays):
            if args.claim:
                replays = replay_claims_parallel(tasks, max_workers=min(4, len(tasks)), env_policy=env_policy)
            elif "evidence" in tasks[0]:
                replays = [verify_query_evidence(**tasks[0])]
            else:
                replays = [replay_code_evidence(**tasks[0], env_policy=env_policy)]
    for replay in replays:
        if replay.reason.startswith(DIRTY_REFUSAL):
            raise ValueError(replay.reason)
    base_drifted_after = base_state["drifted_after"]

    # Read each checkout once after replay. Never share revisions across invocations.
    revision = cache(git_head)
    verdicts = []
    for entry, task, replay in zip(basis, tasks, replays):
        spec, evidence = entry["spec"], task.get("evidence")
        if evidence is None and replay.head_exit_code is not None:
            evidence = EvidenceRecord(
                command=spec["command"], mode=EvidenceMode.REPLAY_VERIFIED, exit_code=replay.head_exit_code,
                base_sha=revision(task["base_dir"]), head_sha=revision(task["head_dir"]),
            )
        if evidence is not None and command_has_secret(evidence.command):
            evidence = None
        verdicts.append((spec["role"], _verdict_payload(spec["claim_id"], replay, evidence)))
    if base_drifted_after is not None:
        raise RuntimeError(f"The checkout changed during replay, so nothing was recorded; verify again: {base_drifted_after}")
    if moved := sorted(
        path for path, (sha, fp) in before_replay.items()
        if revision(Path(path)) != sha
        or worktree_fingerprint(Path(path), ignore_untracked=own_untracked.get(Path(path).resolve(), ())) != fp
    ):
        raise RuntimeError(f"The checkout changed during replay, so nothing was recorded; verify again: {moved}")

    with store.transaction() as tx:
        history = tx.events(args.mission_id)
        stale, worker_moved = [], False
        for before, now in zip(basis, _claim_basis(args, history)[1]):
            if before != now:
                stale.append(f"{before['spec']['role']}:{before['spec']['claim_id']}")
                worker_moved |= (before["lifecycle_seq"], before["launch"]) != (now["lifecycle_seq"], now["launch"])
        if stale:
            raise RuntimeError(f"claim changed: {', '.join(stale)} changed during replay"
                               f"{' (the worker changed)' if worker_moved else ''}; verify again")
        # The ledger is append-only: check that the whole batch folds before appending any of it.
        mission_state([*history, *(
            LedgerEvent(seq=history[-1].seq + offset, mission_id=args.mission_id, timestamp="",
                        event_type=EventType.CLAIM_VERIFIED, payload=payload, role=role)
            for offset, (role, payload) in enumerate(verdicts, 1)
        )])
        events = [tx.append(args.mission_id, EventType.CLAIM_VERIFIED, payload, role) for role, payload in verdicts]
        claims = ClaimLedger()
        for event in (*history, *events):
            claims.apply(event)
        verified = all(claims.verified_after(entry["spec"]["claim_id"], entry["spec"]["role"], history[-1].seq)
                       for entry in basis)
    if args.claim:
        _emit({"ok": verified, "results": [
            {"role": entry["spec"]["role"], "claim_id": entry["spec"]["claim_id"], "replay": replay, "event": event}
            for entry, replay, event in zip(basis, replays, events)
        ]})
    else:
        _emit({"ok": verified, "replay": replays[0], "event": events[0]})
    return EXIT_OK if verified else EXIT_GATE_BLOCKED


def format_local_time(value: str) -> str:
    """Format an ISO 8601 timestamp as local date and time to the second with zone name."""
    if not isinstance(value, str) or not value:
        return ""
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return value
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local = dt.astimezone()
    zone = local.tzname() or local.strftime("%z")
    return f"{local.strftime('%Y-%m-%d %H:%M:%S')} {zone}"


def _age_seconds(since: str, now: str) -> float | None:
    try:
        start, end = (datetime.fromisoformat(v.replace("Z", "+00:00")) for v in (since, now))
        return (end - start).total_seconds()
    except (AttributeError, TypeError, ValueError):
        return None


def _needs_collect(worker: dict[str, Any], now: str) -> bool:
    if worker["state"] not in (WorkerRunState.SPAWNING.value, WorkerRunState.RUNNING.value):
        return False
    details = worker.get("details", {})
    if (worker["state"] == WorkerRunState.SPAWNING.value and not details.get("pid")
            and details.get("dispatch_mode", "headless") == "headless"):
        age = _age_seconds(worker.get("spawned_at", ""), now)
        return age is not None and age > 60
    return worker_exited(details)


def _watch_char_width(char: str) -> int:
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def _watch_clip(text: str, width: int) -> str:
    """Clip printable text by terminal columns."""
    remaining = width
    for index, char in enumerate(text):
        remaining -= _watch_char_width(char)
        if remaining < 0:
            return text[:index]
    return text


def render_dashboard(
    state: MissionState, now: str, replayed: set[str] | None = None, *, spellings: list[str] | None = None,
    width: int = 80, latest: LedgerEvent | None = None, result_path: Path = Path("result.json"),
) -> str:
    if spellings is None:
        spellings = held_out_redactions(state, [])
    # Match paths and environment secrets together so overlapping values are removed in full.
    secrets = (*sensitive_env_values(), *spellings)

    def field(value: Any) -> str:
        return one_line(redact_held_out(redact_output(str(value), secrets), spellings))

    gates = evaluate_gates(state, replayed=replayed)  # never runs G3
    wide = width >= 60
    width -= 1  # Keep clear-to-EOL off the last occupied cell in terminals with pending wrap.
    finished = state.status == "FINISHED"
    live = set(active_workers(state))
    workers = sorted(state.workers.items())
    exited = {role for role, worker in workers if _needs_collect(worker, now)}
    failed = [role for role, worker in workers if worker["state"] == WorkerRunState.FAILED.value]
    resolved = sum(bool(row.get("resolved")) for row in state.checklist)
    if finished:
        prefix = f"Next: {field(state.status)} "
        path = field(result_path)
        available = width - len(prefix)
        if _watch_clip(path, available) != path:
            path = "…" + _watch_clip(path[::-1], available - 1)[::-1]
        action = prefix + path
    elif failed:
        action = f"Next: failed {field(failed[0])}"
    elif exited:
        collect = [role for role in sorted(exited) if state.workers[role].get("details", {}).get("pid")]
        if collect:
            action = f"Next: asw collect {field(collect[0])}"
        else:
            action = f"Next: asw reap --role {field(min(exited))}"
    elif resolved < len(state.checklist):
        action = "Next: resolve checklist"
    elif not gates["G2"]["passed"] or not gates["G4"]["passed"]:
        action = "Next: asw verify / asw resolve"
    elif live:
        action = "Next: wait for running workers"
    else:
        action = "Next: asw finish"

    status = f"  [{field(state.status)}]"
    mission = _watch_clip(field(state.mission_id), width - len(status) - 5)
    lines = [
        action,
        f"asw  {mission}{status}  events={state.event_count}",
        f"checks: {resolved}/{len(state.checklist)}",
        f"objective: {field(state.objective)}",
    ]
    if wide:
        recorded = state.gate_results.get("G3", {})
        configured = (state.defaults.get("g3_cmd") or state.defaults.get("held_out_bundle")
                      or (recorded.get("passed") is True and recorded.get("status") != "NOT_CONFIGURED"))
        g3 = "off"
        if recorded.get("passed") is False or recorded.get("status") == "FAIL":
            g3 = "BLOCK"
        elif configured:
            g3 = "ok" if finished else "pending"
        marks = " ".join(
            f"{name}:{g3 if name == 'G3' else 'ok' if gate['passed'] else 'BLOCK'}"
            for name, gate in sorted(gates.items())
        )
        lines.append(f"gates: {marks}")
        if latest is not None:
            lines.append(f"latest: {field(format_local_time(latest.timestamp))} {field(latest.event_type.value)}")

    role_width = max(0, width - (45 if wide else 14))
    header = f"{'ROLE':<{role_width}} {'STATE':<13}"
    if wide:
        header += f" {'MODEL':<12} {'ELAPSED':>8} {'TOKENS':>8}"
    lines.append(header)
    for role, worker in workers:
        label = field(worker["state"]).lower()
        if role in exited:
            label = "needs collect"
        elif label == "completed":
            label = "done"
        row = f"{_watch_clip(field(role), role_width):<{role_width}} {label:<13}"
        if wide:
            details = worker.get("details", {})
            age = _age_seconds(worker.get("spawned_at", ""), now) if role in live and role not in exited else None
            elapsed = f"{max(0, int(age))}s" if age is not None else "—"
            model = field(details.get("model") or "—")
            # The ledger spend fold uses zero when no token usage was reported.
            tokens = worker.get("tokens_used") or "—"
            if isinstance(tokens, int) and tokens >= 100_000_000:
                tokens = f"{tokens:.2e}"
            tokens = _watch_clip(field(tokens), 8)
            # Size the model column by display width so wide glyphs leave room for the metrics.
            model = _watch_clip(model, 12)
            padding = 12 - sum(map(_watch_char_width, model))
            row += f" {model}{' ' * padding} {elapsed:>8} {tokens:>8}"
        lines.append(row.rstrip())
    if not workers:
        lines.append("(no workers yet)")
    return "\n".join(_watch_clip(line, width) for line in lines)


def _watch_tui(args: argparse.Namespace) -> int:
    from asw import tui

    path = Path(args.squad_dir) / DB_NAME
    identity = previous = store = None
    spellings: list[str] = []
    cached_mission = cached_state = cached_replayed = None
    cached_events: list[LedgerEvent] = []
    shown_mission: str | None = None
    ignored_current: str | None = None

    def reset() -> None:
        nonlocal previous, spellings, cached_mission, cached_state, cached_replayed, cached_events
        previous = None
        spellings = []
        cached_mission = cached_state = cached_replayed = None
        cached_events = []

    def poll_snapshot(pinned: str | None) -> Any:
        nonlocal identity, store, previous, spellings, cached_mission, cached_state, cached_replayed, cached_events
        nonlocal shown_mission, ignored_current
        rendering = False
        try:
            stat = path.stat()
            stamp = (stat.st_dev, stat.st_ino, stat.st_ctime_ns)
            if identity != stamp:
                store = LedgerStore(args.squad_dir)
                identity = stamp
                reset()
            requested, sticky, ignored_current = _watch_selection(
                pinned, args.squad_dir, shown_mission, ignored_current)
            if requested is not None and requested != cached_mission:
                reset()
            try:
                events = store.status_events(requested, previous)
            except ValueError as exc:
                fallback, ignored_current = _watch_recovery(
                    requested, pinned, sticky, shown_mission, ignored_current, exc)
                if not fallback:
                    raise
                requested = None
                reset()
                events = store.status_events(None, previous)
            if events:
                mission_id = events[-1].mission_id
                if mission_id != cached_mission:
                    reset()
                state = mission_state(events)
                replayed = replayed_claims(events)
                spellings = held_out_redactions(state, events)
                previous = (state.mission_id, events[-1].seq)
                cached_mission, cached_state, cached_replayed, cached_events = (
                    state.mission_id, state, replayed, events)
                shown_mission = state.mission_id
            if cached_state is None:
                return tui.waiting_snapshot("no mission events")
            rendering = True
            result_path = Path(args.squad_dir) / cached_state.mission_id / "result.json"
            return tui.build_snapshot(
                cached_state, utc_now(), cached_replayed, spellings=spellings, events=cached_events,
                result_path=result_path, needs_collect_fn=_needs_collect, age_seconds_fn=_age_seconds,
            )
        except (OSError, ValueError, sqlite3.DatabaseError, AttributeError, KeyError, TypeError) as exc:
            message = str(exc)
            if isinstance(exc, FileNotFoundError):
                reason = "no ledger yet"
            elif message.startswith("Unknown mission:"):
                reason = "Unknown mission"
                shown_mission = None
            elif message == "No mission in this ledger":
                reason = message
            elif rendering:
                secrets = (*sensitive_env_values(), *spellings)
                reason = one_line(redact_held_out(redact_output(message, secrets), spellings))
            else:
                reason = "cannot read ledger"
            identity = None
            reset()
            return tui.waiting_snapshot(reason)

    def read_log(index: int) -> tuple[str, ...]:
        from asw.watch_log import worker_tail

        state = cached_state
        roles = sorted(state.workers) if state is not None else []
        if not 0 <= index < len(roles):
            return ()
        # build_snapshot uses this same role order, before display redaction.
        role = roles[index]
        details = state.workers[role].get("details") or {}
        return worker_tail(Path(args.squad_dir), state.mission_id, role, details, spellings)

    return tui.run_tui(
        log_fn=read_log,
        squad_dir=args.squad_dir,
        mission_id=args.mission_id,
        interval=args.interval,
        once=args.once,
        poll_fn=poll_snapshot,
    )


def cmd_watch(args: argparse.Namespace) -> int:
    if not math.isfinite(args.interval) or args.interval <= 0:
        raise ValueError("--interval must be positive and finite")
    if getattr(args, "web", False):
        from asw.web import serve

        if args.once or args.render_tui is not None:
            raise ValueError("--web cannot be combined with --once or --[no-]render-tui")
        web_kwargs: dict[str, Any] = {}
        if getattr(args, "project_dir", None):
            web_kwargs["project"] = Path(args.project_dir)
        if getattr(args, "squad_link", None):
            web_kwargs["squad_link"] = Path(args.squad_link)
        if getattr(args, "auto", False) or getattr(args, "lock_held", False):
            web_kwargs["auto"] = bool(args.auto)
            web_kwargs["lock_held"] = bool(args.lock_held)
        return serve(Path(args.squad_dir).absolute(), args.mission_id, args.interval, **web_kwargs)
    tui = args.render_tui
    if tui is None:  # pipes and --once keep the plain text that scripts read
        tui = not args.once and sys.stdin.isatty() and sys.stdout.isatty()
    if tui:
        return _watch_tui(args)
    path = Path(args.squad_dir) / DB_NAME
    identity = previous = None
    spellings: list[str] = []
    shown_mission: str | None = None
    ignored_current: str | None = None
    tty = not args.once and sys.stdout.isatty()
    try:
        while True:
            width = shutil.get_terminal_size((80, 24)).columns
            # `asw watch` may start before `asw start`, so a missing ledger is not an error.
            rendering = False
            try:
                stat = path.stat()
                # A replacement can reuse sequence numbers. WAL appends can leave
                # the database file untouched, so still check the tail in SQLite.
                stamp = (stat.st_dev, stat.st_ino, stat.st_ctime_ns)
                if identity != stamp:
                    store = LedgerStore(args.squad_dir)
                    identity = stamp
                    previous = None
                    spellings = []
                mission_id, sticky, ignored_current = _watch_selection(
                    args.mission_id, args.squad_dir, shown_mission, ignored_current)
                try:
                    events = store.status_events(mission_id, previous)
                except ValueError as exc:
                    fallback, ignored_current = _watch_recovery(
                        mission_id, args.mission_id, sticky, shown_mission, ignored_current, exc)
                    if not fallback:
                        raise
                    mission_id, previous = None, None
                    events = store.status_events(None, previous)
                if events:
                    state, replayed = mission_state(events), replayed_claims(events)
                    spellings = held_out_redactions(state, events)
                    latest = events[-1]
                    previous = (state.mission_id, latest.seq)
                    shown_mission = state.mission_id
                # Elapsed time and process liveness can change without a ledger write.
                if previous is None:
                    frame = "asw watch: waiting (no mission events)"
                else:
                    rendering = True
                    result_path = Path(args.squad_dir) / state.mission_id / "result.json"
                    frame = render_dashboard(state, utc_now(), replayed, spellings=spellings,
                                             width=width, latest=latest, result_path=result_path)
            except (OSError, ValueError, sqlite3.DatabaseError, AttributeError, KeyError, TypeError) as exc:
                identity = previous = None
                message = str(exc)
                if isinstance(exc, FileNotFoundError):
                    reason = "no ledger yet"
                elif message.startswith("Unknown mission:"):
                    reason = "Unknown mission"
                    shown_mission = None
                elif message == "No mission in this ledger":
                    reason = message
                elif rendering:
                    secrets = (*sensitive_env_values(), *spellings)
                    reason = one_line(redact_held_out(redact_output(message, secrets), spellings))
                else:
                    reason = "cannot read ledger"
                frame = _watch_clip(f"asw watch: waiting ({reason})", width - 1)
            if args.once:
                print(frame, flush=True)
                return EXIT_OK
            if tty:
                frame = "\x1b[H" + "\x1b[K\n".join(frame.splitlines()) + "\x1b[K\x1b[J"
            print(frame, end="" if tty else "\n", flush=True)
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
            if not isinstance(required, bool) or not (claim_id is None or schema.valid_claim_id(claim_id)):
                raise ValueError(f"--checklist JSON has an invalid required or claim_id: {text}")
        elif linked := _CHECKLIST_LINK.match(text):
            row_id, claim_id = linked.groups()
            item = row_id
        else:
            item, row_id = text, None
        if row_id is None:
            row_id = re.sub(r"[^a-z0-9]+", "-", item.casefold()).strip("-")[:48] or f"item-{position}"
        refuse_secret("The checklist id or claim id", row_id, claim_id)
        if not _CHECKLIST_ID.match(row_id):
            raise ValueError(f"Invalid checklist id {row_id!r}: use letters, digits, '.', '_' or '-'")
        if any(row["id"] == row_id for row in rows):
            raise ValueError(f"Duplicate checklist id: {row_id!r}")
        rows.append({"id": row_id, "item": item, "required": required, **({"claim_id": claim_id} if claim_id else {})})
    return rows


def cmd_resolve(args: argparse.Namespace) -> int:
    """Resolve one planned checklist row, so Gate G2 can clear through the CLI.

    Idempotent on identical retries within a transaction. Materially different rationale or
    evidence requires ``--amend`` and records an explicit amendment linking to the prior row.
    """
    refuse_secret("The role or checklist id", args.role, args.item_id)
    role = validate_role(args.role) if args.role else None
    why = redact_text((args.why or "").strip())
    if not why:
        raise ValueError("asw resolve needs --why: the reason this row is done")
    if args.evidence is not None and not args.evidence.strip():
        raise ValueError("--evidence must not be empty when provided")
    evidence = redact_text((args.evidence or "").strip())
    store = LedgerStore(args.squad_dir)
    with store.transaction() as tx:
        events = tx.events(args.mission_id)
        if not any(e.event_type is EventType.MISSION_INIT for e in events):
            raise ValueError(f"Unknown mission: {args.mission_id}")
        state = mission_state(events)
        if state.status != "ACTIVE":
            raise ValueError(f"Mission already finished: {args.mission_id}")
        rows = {row.get("id"): row for row in state.checklist}
        if args.item_id not in rows:
            raise ValueError(f"No checklist item {args.item_id!r}; planned: {list(rows)}")
        if sum(row["id"] == args.item_id for row in state.checklist) > 1:
            raise ValueError(f"Ambiguous checklist id: {args.item_id!r}")

        # Only a resolution of the row as it is planned now counts, by the rule the fold and G2 use.
        latest = checklist_history(events).manual_resolution(args.item_id)
        payload: dict[str, Any] = {
            "item_id": args.item_id,
            "resolved_by": role,
            "why": why,
            **({"evidence": evidence} if evidence else {}),
        }
        if latest is not None:
            same = (
                latest.payload.get("resolved_by") == role
                and str(latest.payload.get("why") or "").strip() == why
                and str(latest.payload.get("evidence") or "").strip() == evidence
            )
            if same:
                _emit({
                    "ok": True,
                    "event": None,
                    "already_resolved": True,
                    "existing_seq": latest.seq,
                })
                return EXIT_OK
            if not args.amend:
                raise ValueError(
                    f"Checklist item {args.item_id!r} is already resolved; pass --amend to update rationale or evidence"
                )
            payload["amend"] = True
            payload["amends_seq"] = latest.seq
        elif rows[args.item_id].get("resolved") is True and not args.amend:
            raise ValueError(
                f"Checklist item {args.item_id!r} is already resolved; pass --amend to record a manual resolution"
            )
        event = tx.append(args.mission_id, EventType.CHECKLIST_RESOLVED, payload, role)
    _emit({"ok": True, "event": event, "already_resolved": False})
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


def _launch_limits(store: LedgerStore, mission_id: str, wall_timeout: int | None, pace: str,
                   *, events: list[LedgerEvent] | None = None) -> dict[str, Any]:
    """The deadline and remaining mission budget a worker is told at launch (and the ledger records).

    ``wall_timeout`` may only tighten the mission's ``wall_timeout_s``. Spend is counted as
    ``check_budgets_before_spawn`` counts it.
    """
    if events is None:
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
    limits = {
        "deadline": deadline.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "wall_timeout_s": int(wall),
        "remaining_usd": round(max(0.0, budget.max_usd - spent_usd), 2),
        "remaining_tokens": int(max(0, budget.max_tokens - spent_tokens)),
        "pace": pace,
    }
    if state.unreported_cost and budget.max_usd:
        limits["unreported_cost"] = list(state.unreported_cost)
    return limits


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


def _worktree_lock(store: LedgerStore, mission_id: str, role: str) -> ContextManager[None]:
    """Held from the last look at a worker's worktree until its launch is recorded, so nobody replaces it."""
    return exclusive(_mission_dir(store, mission_id) / f".worktree-{role.casefold()}.lock",
                     f"Another command is preparing the worktree of {role}; try again")


def _mission_lock(store: LedgerStore, mission_id: str, *, wait: bool = True) -> ContextManager[None]:
    """Orders a launch against abort's final check and removal of ``current``."""
    return _locked(_mission_dir(store, mission_id) / ".worktree-..mission.lock",
                   f"Another command is changing mission {mission_id}; try again", wait=wait)


def _make_worker_worktree(base_repo: Path, path: Path, branch: str, start_ref: str) -> None:
    """A fresh worktree on a new ``branch`` at ``start_ref``; an unused leftover one is replaced."""
    # The post-checkout hook runs inside ``git worktree add``, so record the identity it created even
    # when that command fails and leaves a registered worktree behind for rollback to check.
    start = _branch_tip(base_repo, start_ref)
    if start is None:
        raise ValueError(f"--from names no commit: {start_ref}")
    tip = _branch_tip(base_repo, f"refs/heads/{branch}")
    if tip is not None and tip != start:  # refuse before anything is removed
        raise ValueError(f"Branch {branch} already has commits of its own; pass --work-dir or delete it")
    for made in (path.parent, path):
        if made.is_symlink():
            raise ValueError(f"{made} is a symlink, which asw never makes; remove it or pass --work-dir")
    if path.exists():
        if _git(path, "symbolic-ref", "--quiet", "HEAD", check=False).stdout.strip() != f"refs/heads/{branch}":
            raise ValueError(f"{path} is not the worktree asw made for this role; pass --work-dir or move it")
        ok, kept = _worktree_content(path)
        if not ok:
            raise ValueError(f"{path} could not be checked for changes; pass --work-dir or move it")
        if kept or _branch_tip(path, "HEAD") != start:
            detail = f" ({kept[0]})" if kept else ""
            raise ValueError(f"{path} already exists with changes or commits of its own{detail}; "
                             f"pass --work-dir or clean it up")
        _git(base_repo, "worktree", "remove", "--force", str(path))
    _git(base_repo, "worktree", "prune", check=False)
    if tip is not None:
        _git(base_repo, "branch", "-D", branch)
    private_mkdir(path.parent)
    done = _git(base_repo, "worktree", "add", "-b", branch, str(path), start, check=False)
    identity = _path_identity(path)
    if done.returncode != 0:
        exc = RuntimeError(f"git worktree add -b {branch} {path} {start} failed: "
                           f"{redact_text(one_line(done.stderr or done.stdout))}")
        setattr(exc, "worktree_identity", identity)
        raise exc


def _rollback_worker_worktree(store: LedgerStore, mission_id: str, role: str, base_repo: Path,
                              path: Path, before_seq: int, *, expected_identity: dict[str, int] | None = None,
                              expected_head: str | None = None) -> str | None:
    """Remove a worktree this spawn made unless its launch was recorded after ``before_seq``.

    Returns ``path`` (as created) when the worktree was kept because ownership or content could not be
    proven, else None.
    """
    try:
        events = store.events(mission_id)
    except (OSError, ValueError, sqlite3.Error):
        return str(path) if os.path.lexists(path) else None
    if path.is_symlink():
        return str(path)
    resolved = path.resolve()
    for event in events:
        if (event.seq > before_seq and event.event_type is EventType.WORKER_SPAWNING
                and event.role == role and event.payload.get("work_dir")
                and Path(event.payload["work_dir"]).resolve() == resolved):
            return None
    entry = _worktree_registrations(base_repo).get(resolved)
    observed = _path_identity(resolved)
    removable = (
        entry is not None
        and entry.get("branch") == f"refs/heads/{mission_id}/{role}"
        and expected_head is not None and entry.get("head") == expected_head
        and expected_identity is not None and observed == expected_identity
    )
    if removable:
        ok, kept = _worktree_content(resolved)
        removable = ok and not kept
    if removable:
        _remove_disposable_caches(resolved)
        removed = _git(base_repo, "worktree", "remove", str(resolved), check=False)
        removable = removed.returncode == 0
    _git(base_repo, "worktree", "prune", check=False)
    return None if removable or not os.path.lexists(path) else str(path)


def cmd_spawn(args: argparse.Namespace) -> int:
    from asw.policy import prompt_overrides

    validate_role(args.role)
    refuse_secret("The role, --from or --work-dir", args.role, args.from_ref, args.work_dir)
    if (args.slice is None) == (args.slice_file is None):
        raise ValueError("Give exactly one of SLICE or --slice-file")
    if args.allow_provider_env and not args.command_json:
        raise ValueError("--allow-provider-env requires --command-json")
    store = LedgerStore(args.squad_dir)
    with store.transaction() as tx:
        state = _state_in(tx, args.mission_id)
        events = tx.events(args.mission_id)
    defaults = state.defaults
    config_path, config, env_policy = _resolve_mission_config(args, defaults)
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
        if not (isinstance(command, list) and command and all(isinstance(part, str) for part in command)):
            raise ValueError("--command-json must be a non-empty JSON list of strings")
        refuse_secret_command("--command-json", args.command_json, command)  # before a worktree is made for it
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
    worktree_lock = _worktree_lock(store, args.mission_id, args.role) if managed is not None else nullcontext()
    with _mission_lock(store, args.mission_id), worktree_lock:
        with store.transaction() as tx:  # refuse before creating a worktree; spawn_worker checks again
            _check_spawnable(tx, args.mission_id, args.role)
            locked_events = tx.events(args.mission_id)
        # Decided on the ledger as the lock holder sees it: a spawn that finished while this one waited counts.
        locked_state = _known_state(args.mission_id, locked_events)
        check_cross_vendor_spawn(
            locked_state, args.role, policy.provider_family,
            role_profile=role_profile,
            reviewing=args.reviewing,
        )
        # Every plan-dependent input comes from the locked ledger snapshot, not the pre-lock read.
        spellings = held_out_redactions(locked_state, locked_events)
        limits = _launch_limits(store, args.mission_id, args.wall_timeout, args.pace, events=locked_events)
        earlier = [e for e in locked_events if e.role == args.role]
        recorded_seq = locked_events[-1].seq if locked_events else 0
        if managed is not None:
            if live_processes(earlier, args.role):
                raise RuntimeError(f"An earlier process of {args.role} still runs in its worktree; run "
                                   f"`asw reap --role {args.role}` first")
            discard_mission_terminals(args.mission_id, earlier)
        worktree_before = _path_identity(work_dir) if managed is not None else None
        created_path = work_dir
        start_sha = (_branch_tip(Path(defaults["base_repo"]), managed["start"])
                     if managed is not None else None)
        created_identity: dict[str, int] | None = None
        created = False
        try:
            if managed is not None:
                try:
                    _make_worker_worktree(Path(defaults["base_repo"]), work_dir, managed["branch"],
                                          managed["start"])
                except BaseException as exc:
                    created_identity = getattr(exc, "worktree_identity", None)
                    raise
                created = True
                created_identity = _path_identity(created_path)
                work_dir = work_dir.resolve()
                policy = build_worker_policy(
                    args.role, domain, provider, model, config=config, role_profile=role_profile,
                    effort=effort, worktree_path=work_dir,
                )
            prefix = build_shared_prefix(
                doctrine,
                redact_held_out(locked_state.objective, spellings),
                redact_held_out(locked_state.done_predicate, spellings),
                RESULT_CONTRACT,
                to_canonical_json(config.get("domains", {})) if include_domains else None,
            )
            result_path = (_mission_dir(store, args.mission_id, "results") / f"{args.role}.json").resolve()
            private_mkdir(result_path.parent)
            prompt = build_worker_prompt(
                prefix, policy,
                f"{redact_held_out(slice_text, spellings)}\n\nPrint your result JSON as your final output. "
                f"Do not write result files: the host records it as {result_path.name}.",
                limits,
            )
            details: dict[str, Any] = {
                "work_dir": str(work_dir),
                "role_profile": role_profile,
                "task": redact_held_out(slice_text, spellings),
            }
            if managed is not None:
                details.update(managed_worktree=True, branch=managed["branch"])
                identity = _path_identity(work_dir)
                if identity is not None:
                    details["worktree_identity"] = identity
            record = spawn_worker(
                store, args.mission_id, policy, prompt, work_dir,
                slot_index=args.slot_index if args.slot_index is not None else locked_state.spawns_used,
                command_override=command,
                allow_provider_env=bool(args.allow_provider_env),
                env_policy=env_policy,
                dispatch_mode=dispatch, limits=limits, extra_details=details,
                held_out_roots=spellings,
            )
        except BaseException as exc:
            preserved = None
            if managed is not None and (created or _path_identity(work_dir) != worktree_before):
                preserved = _rollback_worker_worktree(
                    store, args.mission_id, args.role, Path(defaults["base_repo"]), created_path,
                    recorded_seq, expected_identity=created_identity, expected_head=start_sha)
            if preserved is not None:
                detail = redact_text(str(exc)) or type(exc).__name__
                raise RuntimeError(f"{detail}; preserved worktree {preserved}") from exc
            raise
    spawn_out = to_dict(record)
    if spawn_out.get("harness") == "agy":
        command = spawn_out.get("command")
        if isinstance(command, list) and len(command) >= 2 and command[-2] == "-p":
            command[-1] = "<brief omitted; see prompt_path>"
    _emit({"ok": True, "spawn": spawn_out, "result_path": result_path, "work_dir": work_dir})
    return EXIT_OK


def _worker_running(mission_id: str, details: dict[str, Any]) -> bool:
    # Checked against the recorded start time, so a recycled pid is never waited on or killed.
    if details.get("dispatch_mode") == "herdr-core":
        return any(t["live"] and t["terminal_id"] == details["terminal_id"] and t["token"] == details["spawn_token"]
                   for t in herdr.list_mission_terminals(mission_id))
    return owns_group(details["pid"], details["pgid"], details.get("pid_start"), details.get("spawn_token"))


BUDGET_CHECK_INTERVAL_S = 15.0
_COLLECT_RACE = object()
_COLLECT_RACE_MAX_ATTEMPTS = 3


def _parse_utc(ts: str | None) -> datetime | None:
    if not isinstance(ts, str) or not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _worker_ended_at(
    squad_dir: Path, mission_id: str, role: str, worker_details: Mapping[str, Any],
    spawned_at: str | None,
) -> str | None:
    """Last write time of the worker's log, clamped between launch and now."""
    from asw.watch_log import worker_log_mtime
    end_dt = _parse_utc(worker_log_mtime(squad_dir, mission_id, role, worker_details))
    now_dt = _parse_utc(utc_now())
    if end_dt is None or now_dt is None:
        return None
    start_dt = _parse_utc(spawned_at)
    if start_dt is not None and end_dt < start_dt:
        end_dt = start_dt
    if end_dt > now_dt:
        end_dt = now_dt
    return end_dt.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _live_budget_check(
    store: LedgerStore, mission_id: str, usage_cache: LiveUsageCache,
) -> tuple[str, str, str, int, float | None] | None:
    """Return ``(role, token, reason, tokens, cost)`` when recorded + live usage hits budget."""
    events = store.events(mission_id)
    state = mission_state(events)
    if state.status != "ACTIVE":
        return None
    active = active_workers(state)
    if not active:
        return None
    recorded_usd, recorded_tokens = _spend(events)
    live_usd = 0.0
    live_tokens = 0
    per_worker: list[tuple[str, str, int, float | None]] = []
    for role in active:
        worker = state.workers.get(role, {})
        details = worker.get("details", {})
        log_path = details.get("log_path")
        harness = details.get("harness", "")
        token = details.get("spawn_token") or ""
        tokens, cost = 0, None
        if log_path and harness:
            tokens, cost = usage_cache.read((token, str(log_path)), harness, Path(log_path))
        live_tokens += tokens
        if cost is not None:
            live_usd += cost
        in_terminal = details.get("dispatch_mode") == "herdr-core"
        if details.get("terminal_id") if in_terminal else details.get("pid"):
            per_worker.append((role, token, tokens, cost))
    if not per_worker:
        return None
    total_usd = recorded_usd + live_usd
    total_tokens = recorded_tokens + live_tokens
    budget = state.budget
    if total_usd >= budget.max_usd:
        reason = f"budget_exceeded: max_usd {total_usd:.4f}/{budget.max_usd}"
        culprit = max(per_worker, key=lambda item: (item[3] or 0.0, item[2], item[0]))
    elif total_tokens >= budget.max_tokens:
        reason = f"budget_exceeded: max_tokens {total_tokens}/{budget.max_tokens}"
        culprit = max(per_worker, key=lambda item: (item[2], item[3] or 0.0, item[0]))
    else:
        return None
    role, token, tokens, cost = culprit
    return role, token, reason, tokens, cost


def _record_if_current(
    store: LedgerStore, args: argparse.Namespace, token: str | None, event_type: EventType,
    payload: dict[str, Any], *, role: str | None = None,
) -> tuple[LedgerEvent | None, MissionState]:
    """Append only while that launch of the worker is still the active one."""
    target = args.role if role is None else role
    with store.transaction() as tx:
        current = _state_in(tx, args.mission_id)
        latest = current.workers.get(target, {})
        if (current.status == "ACTIVE" and target in active_workers(current)
                and latest.get("details", {}).get("spawn_token") == token):
            event = tx.append(args.mission_id, event_type, payload, target)
            return event, _state_in(tx, args.mission_id)
    return None, current


def _collect_limit(requested: float | None, budget: float) -> float:
    return budget if requested is None else min(requested, budget)  # may only tighten


def _collect_any(args: argparse.Namespace, store: LedgerStore) -> int:
    """Wait for the first active worker to exit or hit a limit, then record that launch."""
    from asw.watch_log import worker_log_mtime

    start_mono = time.monotonic()
    deadline_mono = (start_mono + args.timeout) if args.timeout is not None else None
    usage_cache = LiveUsageCache()
    last_budget_check: float | None = None
    watches: dict[tuple[str, str], dict[str, Any]] = {}
    race_counts: dict[tuple[str, str], int] = {}
    timeout_sentinel = object()

    def record_race(role: str, token: str, err: list[RuntimeError]) -> bool:
        """Track a ``_COLLECT_RACE``; raise once the same launch stays active too long."""
        latest = mission_state(store.events(args.mission_id))
        if latest.status != "ACTIVE" or role not in active_workers(latest):
            return False
        if latest.workers.get(role, {}).get("details", {}).get("spawn_token") != token:
            return False
        key = (role, token)
        attempts = race_counts.get(key, 0) + 1
        race_counts[key] = attempts
        if attempts >= _COLLECT_RACE_MAX_ATTEMPTS:
            if err:
                raise err[-1]
            if deadline_mono is None:
                raise RuntimeError(f"Worker {role} could not be collected after {attempts} attempts while still active")
        return True

    def sleep_or_timeout(now_s: float) -> bool:
        """Sleep up to ``poll_interval`` (capped to ``--timeout``); True if timed out."""
        if deadline_mono is not None:
            remaining = deadline_mono - now_s
            if remaining <= 0:
                return True
            time.sleep(max(0.0, min(args.poll_interval, remaining)))
            return time.monotonic() >= deadline_mono
        time.sleep(max(0.0, args.poll_interval))
        return False

    def sync_watch(role: str, worker: dict[str, Any], state: MissionState, now_mono: float) -> dict[str, Any]:
        details = worker.get("details", {})
        token = details.get("spawn_token") or ""
        key = (role, token)
        watch = watches.get(key)
        if watch is None:
            record = _spawn_record(args.mission_id, role, worker)
            spawned = _parse_utc(worker.get("spawned_at")) or _parse_utc(utc_now())
            age = (datetime.now(timezone.utc) - spawned).total_seconds() if spawned else 0.0
            wall_budget = (details.get("limits") or {}).get("wall_timeout_s", state.budget.wall_timeout_s)
            wall_limit_s = max(0.0, _collect_limit(args.wall_timeout, wall_budget) - age)
            stall_limit_s = (
                math.inf if not record.streams_output
                else _collect_limit(args.stall, state.budget.no_output_stall_s)
            )
            sig = _log_signature(record.log_path)
            last_output = now_mono - (max(0.0, time.time() - sig[1] / 1e9) if sig else 0.0)
            watch = {
                "role": role,
                "token": token,
                "worker": worker,
                "details": details,
                "record": record,
                "started_mono": now_mono,
                "wall_deadline": now_mono + wall_limit_s,
                "stall_limit_s": stall_limit_s,
                "last_sig": sig,
                "last_output": last_output,
                "last_screen_text": None,
                "last_screen_poll": now_mono - SCREEN_POLL_S,
            }
            watches[key] = watch
        else:
            watch["worker"] = worker
            watch["details"] = details
        return watch

    def is_launched(details: dict[str, Any]) -> bool:
        return bool(details.get("terminal_id") if details.get("dispatch_mode") == "herdr-core" else details.get("pid"))

    def is_exited(details: dict[str, Any], token: str, live_terminals: set[tuple[str, str]] | None) -> bool:
        if details.get("dispatch_mode") == "herdr-core":
            if live_terminals is not None and (details.get("terminal_id"), token) not in live_terminals:
                return True
            return worker_exited(details)
        return worker_exited(details)

    def current_live_terminals(state: MissionState, active: list[str]) -> set[tuple[str, str]] | None:
        if not any(
            (d := state.workers[r].get("details", {})).get("dispatch_mode") == "herdr-core" and d.get("terminal_id")
            for r in active
        ):
            return None
        return {(t["terminal_id"], t["token"]) for t in herdr.list_mission_terminals(args.mission_id) if t["live"]}

    def stop_and_record(watch: dict[str, Any], *, timed_out: bool = False, stalled: bool = False,
                        budget_reason: str | None = None,
                        race_error: list[RuntimeError] | None = None) -> int | object:
        # Re-check the ledger right before signalling so we never stop a replaced or exited launch.
        latest = mission_state(store.events(args.mission_id))
        if latest.status != "ACTIVE" or watch["role"] not in active_workers(latest):
            return _COLLECT_RACE
        latest_worker = latest.workers[watch["role"]]
        latest_details = latest_worker.get("details", {})
        if latest_details.get("spawn_token") != watch["token"]:
            return _COLLECT_RACE
        live_terms = current_live_terminals(latest, [watch["role"]])
        if is_exited(latest_details, watch["token"], live_terms):
            if budget_reason is not None:
                return _collect_role(
                    args, store, watch["role"], expected_token=watch["token"],
                    from_any=True, race_error=race_error,
                )
            return _COLLECT_RACE
        if deadline_mono is not None and time.monotonic() >= deadline_mono:
            return timeout_sentinel
        ownership_unknown = stop_worker(watch["record"])
        outcome = WaitOutcome(
            role=watch["role"],
            exit_code=None,
            timed_out=timed_out,
            stalled=stalled,
            elapsed_s=time.monotonic() - watch["started_mono"],
            log_path=watch["record"].log_path,
            ownership_unknown=ownership_unknown,
            budget_reason=budget_reason,
        )
        return _collect_role(
            args, store, watch["role"], expected_token=watch["token"],
            pre_outcome=outcome, from_any=True, race_error=race_error,
        )

    def finish_sort_key(watch: dict[str, Any]) -> tuple[float, str]:
        ts = worker_log_mtime(args.squad_dir, args.mission_id, watch["role"], watch["details"])
        dt = _parse_utc(ts) or _parse_utc(watch["worker"].get("spawned_at"))
        return (dt.timestamp() if dt else 0.0, watch["role"])

    def emit_idle(outcome: str, reason: str | None) -> int:
        _emit({"ok": True, "mission_id": args.mission_id, "role": None, "outcome": outcome,
               "reason": reason, "state": None, "wait": None, "event": None})
        return EXIT_OK

    while True:
        now_mono = time.monotonic()
        state = mission_state(store.events(args.mission_id))
        if state.status != "ACTIVE":
            raise ValueError(f"Mission already finished: {args.mission_id}")
        active = list(active_workers(state))
        if not active:
            return emit_idle("no_active_workers", "no active workers")
        live_terminals = current_live_terminals(state, active)
        active_keys: set[tuple[str, str]] = set()
        launched: list[dict[str, Any]] = []
        for role in active:
            worker = state.workers[role]
            details = worker.get("details", {})
            if not is_launched(details):
                continue
            watch = sync_watch(role, worker, state, now_mono)
            active_keys.add((role, watch["token"]))
            launched.append(watch)
        for key in list(watches):
            if key not in active_keys:
                del watches[key]
        for key in list(race_counts):
            if key not in active_keys:
                del race_counts[key]

        if not launched:
            now_iso = utc_now()
            if all(
                (age := _age_seconds(state.workers[r].get("spawned_at", ""), now_iso)) is not None and age > 60
                for r in active
            ):
                return emit_idle(
                    "unlaunched_workers",
                    f"active workers were never launched: {', '.join(active)}",
                )

        # 1. Exited workers come first, earliest finish time first.
        exited = [w for w in launched if is_exited(w["details"], w["token"], live_terminals)]
        if exited:
            exited.sort(key=finish_sort_key)
            for chosen in exited:
                err: list[RuntimeError] = []
                res = _collect_role(
                    args, store, chosen["role"], expected_token=chosen["token"],
                    from_any=True, race_error=err,
                )
                if res is not _COLLECT_RACE:
                    return res  # type: ignore[return-value]
                record_race(chosen["role"], chosen["token"], err)
            if sleep_or_timeout(time.monotonic()):
                return emit_idle("timeout", None)
            continue

        # 2. --timeout expires before killing any still-running worker.
        if deadline_mono is not None and now_mono >= deadline_mono:
            return emit_idle("timeout", None)

        # 3. Per-worker wall and stall limits.
        hit_limit: tuple[dict[str, Any], bool, bool] | None = None
        not_found_raced = False
        for watch in launched:
            record = watch["record"]
            if record.dispatch_mode == "herdr-core" and record.terminal_id:
                if now_mono - watch["last_screen_poll"] >= SCREEN_POLL_S:
                    watch["last_screen_poll"] = now_mono
                    try:
                        text = herdr.read_terminal(
                            record.terminal_id, lines=SCREEN_LINES, labels=record_labels(record),
                        )
                    except herdr.HerdrError as exc:
                        if exc.kind == "not_found":
                            err = []
                            res = _collect_role(
                                args, store, watch["role"], expected_token=watch["token"],
                                from_any=True, race_error=err,
                            )
                            if res is not _COLLECT_RACE:
                                return res  # type: ignore[return-value]
                            record_race(watch["role"], watch["token"], err)
                            not_found_raced = True
                            hit_limit = None
                            break
                        watch["last_output"] = now_mono
                    else:
                        if text != watch["last_screen_text"]:
                            watch["last_screen_text"] = text
                            watch["last_output"] = now_mono
                            if text.count("\n") >= SCREEN_LINES:
                                text = text.partition("\n")[2]
                            write_private_text(record.log_path, redact_screen(text), mode=0o600)
            else:
                sig = _log_signature(record.log_path)
                if sig != watch["last_sig"]:
                    watch["last_sig"], watch["last_output"] = sig, now_mono
            if now_mono >= watch["wall_deadline"]:
                hit_limit = (watch, True, False)
                break
            if now_mono - watch["last_output"] >= watch["stall_limit_s"]:
                hit_limit = (watch, False, True)
                break
        if not_found_raced:
            if sleep_or_timeout(time.monotonic()):
                return emit_idle("timeout", None)
            continue
        if hit_limit is not None:
            watch, timed_out, stalled = hit_limit
            err = []
            res = stop_and_record(watch, timed_out=timed_out, stalled=stalled, race_error=err)
            if res is timeout_sentinel:
                return emit_idle("timeout", None)
            if res is not _COLLECT_RACE:
                return res  # type: ignore[return-value]
            record_race(watch["role"], watch["token"], err)
            if sleep_or_timeout(time.monotonic()):
                return emit_idle("timeout", None)
            continue

        # 4. Live budget check across all active workers.
        if launched and (last_budget_check is None or now_mono - last_budget_check >= BUDGET_CHECK_INTERVAL_S):
            last_budget_check = now_mono
            hit = _live_budget_check(store, args.mission_id, usage_cache)
            if hit is not None:
                culprit_role, culprit_token, reason, _, _ = hit
                watch = watches.get((culprit_role, culprit_token))
                if watch is not None:
                    err = []
                    res = stop_and_record(watch, budget_reason=reason, race_error=err)
                    if res is timeout_sentinel:
                        return emit_idle("timeout", None)
                    if res is not _COLLECT_RACE:
                        return res  # type: ignore[return-value]
                    record_race(watch["role"], watch["token"], err)
                    if sleep_or_timeout(time.monotonic()):
                        return emit_idle("timeout", None)
                    continue

        sleep_s = args.poll_interval
        if deadline_mono is not None:
            sleep_s = min(sleep_s, deadline_mono - now_mono)
        for watch in launched:
            sleep_s = min(sleep_s, watch["wall_deadline"] - now_mono)
            if math.isfinite(watch["stall_limit_s"]):
                sleep_s = min(sleep_s, watch["stall_limit_s"] - (now_mono - watch["last_output"]))
        if launched and last_budget_check is not None:
            sleep_s = min(sleep_s, BUDGET_CHECK_INTERVAL_S - (now_mono - last_budget_check))
        time.sleep(max(0.0, sleep_s))


def cmd_collect(args: argparse.Namespace) -> int:
    """Wait for a worker, then record its result (``WORKER_COMPLETE``) or its failure (``WORKER_FAIL``)."""
    # Zero is a valid tightening ("do not wait"); NaN would silently disable a timeout.
    for flag, value, least in (("--wall-timeout", args.wall_timeout, 0), ("--stall", args.stall, 0),
                               ("--poll-interval", args.poll_interval, None),
                               ("--timeout", args.timeout, 0)):
        if value is not None and not (math.isfinite(value) and (value >= least if least is not None else value > 0)):
            kind = "non-negative" if least is not None else "positive"
            raise ValueError(f"{flag} must be a finite {kind} number of seconds, got {value}")
    if args.any:
        if args.role is not None:
            raise ValueError("--any cannot be combined with ROLE")
        if args.fail is not None or args.result_file is not None or args.no_block:
            raise ValueError("--any cannot be combined with --fail, --result-file or --no-block")
        store = LedgerStore(args.squad_dir)
        return _collect_any(args, store)
    if args.role is None:
        raise ValueError("ROLE is required unless --any is given")
    if args.timeout is not None:
        raise ValueError("--timeout can only be used with --any")
    validate_role(args.role)
    if sum(bool(x) for x in (args.fail is not None, args.result_file is not None, args.no_block)) > 1:
        raise ValueError("Give at most one of --fail, --result-file and --no-block")
    store = LedgerStore(args.squad_dir)
    return _collect_role(args, store, args.role)  # type: ignore[return-value]


def _collect_role(
    args: argparse.Namespace,
    store: LedgerStore,
    role: str,
    *,
    expected_token: str | None = None,
    pre_outcome: WaitOutcome | None = None,
    from_any: bool = False,
    race_error: list[RuntimeError] | None = None,
) -> int | object:
    """Wait for ``role`` and record its result (``WORKER_COMPLETE``) or failure (``WORKER_FAIL``)."""
    from asw.guard import AnomalyFlag
    from asw.spawn import discard_launch_capture, strip_unknown_result_keys
    with store.transaction() as tx:
        state = _state_in(tx, args.mission_id)
    if state.status != "ACTIVE":
        raise ValueError(f"Mission already finished: {args.mission_id}")
    worker = state.workers.get(role)
    if worker is None:
        refuse_secret("The role", role)
    if worker is None and args.result_file is None and args.fail is None:
        if from_any:
            return _COLLECT_RACE
        raise ValueError(f"No such worker: {role}")
    details = (worker or {}).get("details", {})
    start_token = details.get("spawn_token")
    start_log = details.get("log_path")
    spawned_at = (worker or {}).get("spawned_at")
    if from_any and (role not in active_workers(state) or start_token != expected_token):
        return _COLLECT_RACE
    report: dict[str, Any] = {"mission_id": args.mission_id, "role": role}
    capture_cleanup: dict[str, Any] | None = None

    def discard_started_capture() -> bool:
        nonlocal capture_cleanup
        if not start_log:
            return True
        try:
            done = discard_launch_capture(store.events(args.mission_id), role, Path(start_log),
                                          spawn_token=start_token)
        except (OSError, RuntimeError, ValueError) as exc:
            done, error = False, redact_text(str(exc))
        else:
            error = None
        if done:
            capture_cleanup = None
        else:
            capture_dir = codex_capture_path_for(Path(start_log)).parent
            capture_cleanup = {"discarded": False, "log_path": start_log, "remaining": [str(capture_dir)],
                               "error": error or "raw capture cleanup failed; run collect again"}
        return done

    def same_launch(found: dict[str, Any], token: Any, bound_log: Any) -> bool:
        return (found.get("spawn_token") == token
                and found.get("log_path") == (None if bound_log is None else str(bound_log)))

    def current_details() -> dict[str, Any]:
        return mission_state(store.events(args.mission_id)).workers.get(role, {}).get("details", {})

    def dropped_key_flags(names: list[str]) -> list[Any]:
        return [AnomalyFlag("unknown_key_dropped", "LOW",
                            "Worker result contained keys outside the contract; dropped.", name)
                for name in names]

    def guarded_result(token: Any, bound_log: Any) -> tuple[Any, list[str]]:
        def reject_constant(name: str) -> None:
            raise ValueError(f"Non-finite number in result file: {name}")

        dropped: list[str] = []
        if args.result_file is None:
            _, data, _, _ = collect_worker_result(
                store, args.mission_id, role, squad_dir=args.squad_dir,
                spawn_token=token, log_path=bound_log, dropped_keys=dropped)
        else:
            if not same_launch(current_details(), token, bound_log):
                raise RuntimeError(f"Worker {role} changed during collection; collect again")
            raw = json.loads(Path(args.result_file).read_text(encoding="utf-8"), parse_constant=reject_constant)
            data, dropped = strip_unknown_result_keys(raw) if isinstance(raw, dict) else (raw, [])
            tokens, cost = host_usage(store, args.mission_id, role, token, bound_log)
            if not same_launch(current_details(), token, bound_log):
                raise RuntimeError(f"Worker {role} changed during collection; collect again")
            if isinstance(data, dict) and (tokens or cost is not None):
                data = {**data, "tokens_used": tokens, "cost_usd": cost}
        result, flags = guard_worker_result(data)
        flags.extend(dropped_key_flags(dropped))
        if result.role != role:
            raise ValueError(f"Result role {result.role!r} does not match role {role!r}")
        redacted_result, _ = redact_data(result)
        return redacted_result, flags

    def fail_payload(reason: str, token: Any, bound_log: Any) -> dict[str, Any]:
        tokens, cost = 0, None
        ended_at: str | None = None
        latest = current_details()
        if same_launch(latest, token, bound_log):
            tokens, cost = host_usage(store, args.mission_id, role, token, bound_log)
            ended_at = _worker_ended_at(args.squad_dir, args.mission_id, role, latest, spawned_at)
            if not same_launch(current_details(), token, bound_log):
                tokens, cost, ended_at = 0, None, None
        return {"reason": redact_text(reason),
                **({"tokens_used": tokens, "cost_usd": cost} if tokens or cost is not None else {}),
                **({"ended_at": ended_at} if ended_at else {})}

    def emit(ok: bool, outcome: str, reason: str | None, current: MissionState, event: Any = None,
             wait: Any = None, **extra: Any) -> int:
        if capture_cleanup is not None and "capture_cleanup" not in extra:
            extra["capture_cleanup"] = capture_cleanup
        _emit({"ok": ok, **report, "outcome": outcome, "reason": reason,
               "state": current.workers[role]["state"], "wait": wait, "event": event, **extra})
        return EXIT_OK if ok else EXIT_GATE_BLOCKED

    def record_explicit(kind: EventType, payload: dict[str, Any]) -> tuple[LedgerEvent | None, MissionState]:
        """Retry a manual collection only if the worker is unchanged or another caller recorded it."""
        with store.transaction() as tx:
            events = tx.events(args.mission_id)
            # The ledger is append-only, so this suffix covers all changes during file and log reads.
            added = events[state.event_count:]
            if any(e.event_type is EventType.MISSION_FINISH and event_time(e) is not None for e in added):
                raise ValueError(f"Mission already finished: {args.mission_id}")

            # An intervening verification makes even an identical re-completion reset G4 evidence.
            worker_events = {
                EventType.WORKER_SPAWNING, EventType.WORKER_RUNNING, EventType.WORKER_REAP,
                EventType.WORKER_COMPLETE, EventType.WORKER_FAIL, EventType.CLAIM_VERIFIED,
            }

            def relevant(e: LedgerEvent) -> bool:
                return e.role == role and e.event_type in worker_events

            changes = [e for e in added if relevant(e)]
            previous = next((e for e in reversed(events) if relevant(e)), None)
            # A concurrent retry may have written the same event, but never skip a relaunch.
            if (len(changes) <= 1 and previous is not None and previous.event_type is kind
                    and previous.payload == to_dict(payload)):
                return None, mission_state(events)
            if changes:
                raise RuntimeError(f"Worker {role} changed during collection; collect again")
            event = tx.append(args.mission_id, kind, payload, role)
            return event, mission_state([*events, event])

    def herdr_terminal(state: MissionState, role: str) -> bool:
        details = state.workers.get(role, {}).get("details", {})
        return details.get("dispatch_mode") == "herdr-core" and bool(details.get("terminal_id"))

    def cleanup_error(cleanup: Mapping[str, Any]) -> str | None:
        report = cleanup.get("herdr_cleanup")
        if isinstance(report, Mapping) and report.get("error"):
            return redact_text(str(report["error"]))
        return None

    def complete(wait: Any = None, token: str | None = None, *, cleanup_processes: bool = False) -> int | object:
        """Record the result; with ``token``, only while that launch is still the active one."""
        bound_token = token if token is not None else details.get("spawn_token")
        result, flags = guarded_result(bound_token, details.get("log_path"))
        extra: dict[str, Any] = {"anomaly_flags": flags}
        if flags:
            extra["guard_note"] = GUARD_ENFORCEMENT_NOTE
        ended_at = _worker_ended_at(args.squad_dir, args.mission_id, role, details, spawned_at)
        payload = {"result": result, "anomaly_flags": flags, **({"ended_at": ended_at} if ended_at else {})}
        if token is not None:
            event, current = _record_if_current(store, args, token, EventType.WORKER_COMPLETE, payload, role=role)
            if event is None:
                if from_any:
                    return _COLLECT_RACE
                latest = current.workers.get(role, {})
                same_launch = latest.get("details", {}).get("spawn_token") == token
                if same_launch and latest.get("state") == "COMPLETED":
                    return emit(True, "complete", None, current, None, wait, **extra)
                if same_launch and latest.get("state") == "FAILED":
                    reason = (latest.get("fail_reasons") or ["FAILED"])[-1]
                    return emit(False, "failed", reason, current, None, wait)
                return emit(False, "failed", "superseded while collecting", current, None, wait)
        else:
            event, current = record_explicit(EventType.WORKER_COMPLETE, payload)
        if event is not None or herdr_terminal(current, role):
            extra.update(_discard_worker_terminal(current, role))
        terminal_error = cleanup_error(extra)
        error = terminal_error if cleanup_processes else None
        if cleanup_processes:
            try:
                end_processes(store.events(args.mission_id)[:state.event_count], role)
            except (RuntimeError, OSError, ValueError) as exc:
                error = error or redact_text(str(exc))
        if terminal_error is None and error is None:
            discard_started_capture()
        if error:
            extra["cleanup_error"] = error
        return emit(error is None, "complete", None, current, event, wait, **extra)

    if args.fail is not None:  # the lead records a failure itself
        if not args.fail.strip():
            raise ValueError("--fail needs a reason")
        safe_fail = redact_text(args.fail)
        payload = fail_payload(safe_fail, details.get("spawn_token"), details.get("log_path"))
        event, current = record_explicit(EventType.WORKER_FAIL, payload)
        error = None
        try:
            end_processes(store.events(args.mission_id)[:current.event_count], role)
        except (RuntimeError, OSError, ValueError) as exc:
            error = redact_text(str(exc))
        cleanup = (_discard_worker_terminal(current, role)
                   if event is not None or herdr_terminal(current, role) else {})
        error = error or cleanup_error(cleanup)
        if error is None:
            discard_started_capture()
        extra = dict(cleanup)
        if error:
            extra["cleanup_error"] = error
        return emit(error is None, "failed", safe_fail, current, event, **extra)
    if args.result_file is not None:
        # Recorded by hand, so the launch is over even if its process is not; emit once after cleanup.
        return complete(cleanup_processes=True)

    live = role in active_workers(state)
    if not live:  # already recorded: report it, record nothing more, finish a cleanup that failed earlier
        if from_any:
            return _COLLECT_RACE
        done = worker["state"] == "COMPLETED"
        extra = _discard_worker_terminal(state, role)
        terminal_error = cleanup_error(extra)
        error = None
        try:
            end_processes(store.events(args.mission_id)[:state.event_count], role)
        except (RuntimeError, OSError, ValueError) as exc:
            error = redact_text(str(exc))
        if error is None and terminal_error is None:
            discard_started_capture()
        if error:
            extra["cleanup_error"] = error
        return emit(done and error is None, "complete" if done else "failed",
                    None if done else (worker.get("fail_reasons") or [worker["state"]])[-1],
                    state, **extra)
    in_terminal = details.get("dispatch_mode") == "herdr-core"
    if not (details.get("terminal_id") if in_terminal else details.get("pid")):
        # SPAWNING without a pid: the launcher is mid-launch, or it crashed.
        return emit(False, "running", "not launched", state, launched=False)
    running = True if pre_outcome is not None else _worker_running(args.mission_id, details)
    if args.no_block:
        _emit({"ok": True, **report, "outcome": "running", "reason": None, "state": worker["state"],
               "wait": None, "event": None, "launched": True, "alive": running})
        return EXIT_OK

    outcome = pre_outcome
    if running:
        if outcome is None:
            record = _spawn_record(args.mission_id, role, worker)
            spawned = datetime.fromisoformat(worker["spawned_at"].replace("Z", "+00:00"))
            age = (datetime.fromisoformat(utc_now().replace("Z", "+00:00")) - spawned).total_seconds()
            # The deadline the worker was told at launch; older spawns recorded none.
            wall_budget = (details.get("limits") or {}).get("wall_timeout_s", state.budget.wall_timeout_s)
            usage_cache = LiveUsageCache()

            def budget_check() -> str | None:
                hit = _live_budget_check(store, args.mission_id, usage_cache)
                if hit is not None and hit[0] == role and hit[1] == (start_token or ""):
                    return hit[2]
                return None

            outcome = wait_worker(
                record,
                wall_timeout_s=max(0.0, _collect_limit(args.wall_timeout, wall_budget) - age),
                no_output_stall_s=_collect_limit(args.stall, state.budget.no_output_stall_s),
                poll_interval_s=args.poll_interval,
                budget_check=budget_check,
                budget_check_interval_s=BUDGET_CHECK_INTERVAL_S,
            )
        failure = ("wall_timeout" if outcome.timed_out else "no_output_stall" if outcome.stalled
                   else outcome.budget_reason)
        if failure:
            payload = fail_payload(failure, details.get("spawn_token"), details.get("log_path"))  # before locking
            event, current = _record_if_current(store, args, details.get("spawn_token"),
                                                EventType.WORKER_FAIL, payload, role=role)
            if event is None:
                if from_any:
                    return _COLLECT_RACE
                latest = current.workers.get(role, {})
                same_launch = latest.get("details", {}).get("spawn_token") == details.get("spawn_token")
                if same_launch and latest.get("state") == "COMPLETED":
                    return emit(True, "complete", None, current, None, outcome)
            if event is not None:
                discard_started_capture()
            return emit(False, "failed", failure, current, event, outcome)
    try:
        return complete(outcome, details.get("spawn_token"))
    except RuntimeError as exc:
        if from_any:
            if race_error is not None:
                race_error.append(exc)
            return _COLLECT_RACE
        raise
    except (ValueError, OSError, KeyError, TypeError) as exc:
        reason = f"bad_result: {redact_text(one_line(exc))[:300]}"
        payload = fail_payload(reason, details.get("spawn_token"), details.get("log_path"))
        event, current = _record_if_current(store, args, details.get("spawn_token"),
                                            EventType.WORKER_FAIL, payload, role=role)
        if event is None:
            if from_any:
                return _COLLECT_RACE
            latest = current.workers.get(role, {})
            same_launch = latest.get("details", {}).get("spawn_token") == details.get("spawn_token")
            if same_launch and latest.get("state") == "COMPLETED":
                return emit(True, "complete", None, current, None, outcome)
        if event is not None:
            discard_started_capture()
        return emit(False, "failed", reason, current, event, outcome)


def _abort_mission(args: argparse.Namespace) -> int:
    """Reap every active worker, remove the mission's worktrees, and forget the current mission."""
    store = LedgerStore(args.squad_dir)
    reaped: list[str] = []

    def reap_roles(roles: list[str]) -> None:
        errors = []
        for role in roles:
            try:
                reap_worker(store, args.mission_id, role, "aborted")
                reaped.append(role)
            except (RuntimeError, OSError) as exc:  # HerdrError included: end the others first
                errors.append(f"{role}: {exc}")
        if errors:  # the mission stays current, so the same command can be repeated
            raise RuntimeError(f"Not everything was ended ({'; '.join(errors)}); run reap --abort again")

    max_rounds = 8
    pruned: list[str] = []
    skipped: list[dict[str, str]] = []
    settled_events: list[LedgerEvent] = []
    settled_launches: list[tuple[str, Any, str]] = []
    for _ in range(max_rounds):
        events = store.events(args.mission_id)
        active = list(active_workers(_known_state(args.mission_id, events)))
        if active:
            reap_roles(active)
            continue  # a worker spawned while the others were being reaped is ended too
        try:  # left by workers that were recorded as ended
            end_processes(events)
            discard_mission_terminals(args.mission_id, events)
        except (RuntimeError, OSError, ValueError) as exc:
            raise RuntimeError(f"Not everything was ended ({exc}); run reap --abort again") from exc
        snapshot = store.events(args.mission_id)
        snapshot_seq = snapshot[-1].seq if snapshot else 0
        prune_result = _prune_worktrees(store, args.mission_id)
        if prune_result.errors:
            detail = "; ".join(f"{item['path']}: {item['error']}" for item in prune_result.errors)
            raise RuntimeError(f"Could not remove worktrees ({detail}); run reap --abort again")
        pruned.extend(prune_result.removed)
        skipped.extend(prune_result.skipped)
        with _mission_lock(store, args.mission_id, wait=True):
            latest = store.events(args.mission_id)
            state = _known_state(args.mission_id, latest)
            unsettled = bool(active_workers(state) or live_processes(latest))
            if not unsettled and uses_herdr(latest):
                tokens = {e.payload.get("spawn_token") for e in latest
                          if e.event_type is EventType.WORKER_SPAWNING and e.payload.get("spawn_token")}
                try:
                    remaining = herdr.list_mission_terminals(args.mission_id, include_finished=True)
                except herdr.HerdrError as exc:
                    raise RuntimeError(f"Not everything was ended ({exc}); run reap --abort again") from exc
                unsettled = any(terminal["token"] in tokens for terminal in remaining)
            if not unsettled:
                unsettled = any(
                    e.seq > snapshot_seq and e.event_type is EventType.WORKER_SPAWNING
                    and e.payload.get("managed_worktree") and Path(e.payload["work_dir"]).exists()
                    for e in latest)
            if not unsettled:
                settled_events = latest
                settled_launches = _capture_launches(latest)
                _clear_current(args.squad_dir, args.mission_id)
                break
    else:
        raise RuntimeError(f"Mission {args.mission_id} did not settle after {max_rounds} abort rounds; "
                           "workers kept appearing; run reap --abort again")
    capture_cleanup = _capture_cleanup(
        settled_events, launches=settled_launches, retry_hint="run reap --abort again")
    report: dict[str, Any] = {"ok": True, "mission_id": args.mission_id, "reaped": reaped,
                              "reason": "aborted", "pruned": pruned,
                              "prune_errors": [], "prune_skipped": skipped,
                              "capture_cleanup": capture_cleanup}
    _emit(report)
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
    store = LedgerStore(args.squad_dir)
    events_before = store.events(args.mission_id)
    state_before = mission_state(events_before)
    target_tokens = {args.role: state_before.workers.get(args.role, {}).get("details", {}).get("spawn_token")}
    reap_worker(store, args.mission_id, args.role, args.reason)
    events_after = store.events(args.mission_id)
    launches = _scoped_launches_after(events_before, events_after, [args.role], target_tokens)
    capture_cleanup = _capture_cleanup(events_after, [args.role], launches=launches)
    _emit({"ok": True, "mission_id": args.mission_id, "role": args.role, "reason": args.reason,
           "capture_cleanup": capture_cleanup})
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
        events_before = tx.events(args.mission_id)
        state = _known_state(args.mission_id, events_before)
    if state.status != "ACTIVE":
        raise ValueError(f"Mission already finished: {args.mission_id}")
    if args.winner not in state.workers:
        raise ValueError(f"No such worker: {args.winner}")
    losers = [role for role in active_workers(state) if role != args.winner]
    loser_roles = [role for role in state.workers if role != args.winner]
    target_tokens = {role: state.workers[role].get("details", {}).get("spawn_token") for role in loser_roles}
    terminated, reaped, failed = [], [], []
    for role in losers:
        try:
            record = _spawn_record(args.mission_id, role, state.workers[role])
            details = state.workers[role].get("details", {})
            # A recycled pid must never be signalled: only groups whose recorded start time still matches.
            if record.dispatch_mode == "herdr-core" or owns_group(
                    record.pid, record.pgid, details.get("pid_start"), record.spawn_token):
                terminated.extend(terminate_losers([record], args.winner))
            # Also finishes anything the quick kill missed, and appends WORKER_REAP.
            reap_worker(store, args.mission_id, role, "race_loser", spawn_token=record.spawn_token)
            reaped.append(role)
        except (RuntimeError, OSError, ValueError, sqlite3.Error) as exc:  # one loser must not stop the others
            failed.append({"role": role, "reason": redact_text(str(exc))})
    events_after = store.events(args.mission_id)
    launches = _scoped_launches_after(events_before, events_after, loser_roles, target_tokens)
    capture_cleanup = _capture_cleanup(events_after, loser_roles, launches=launches)
    out = {"ok": not failed, "mission_id": args.mission_id, "winner": args.winner,
           "terminated": terminated, "reaped": reaped, "reason": "race_loser",
           "capture_cleanup": capture_cleanup}
    if failed:
        out["failed"] = failed
        _emit(out)
        return EXIT_GATE_BLOCKED
    _emit(out)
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
    perm_target = Path(args.squad_dir).resolve() if _is_central_link(Path(args.squad_dir)) else args.squad_dir
    fixed = fix_permissions(perm_target) if args.fix_permissions else None
    ok = local_fs["ok"] and config["ok"] and len(available) >= 1 and (fixed is None or fixed["ok"])
    permissions = scan_permissions(perm_target)
    notes = []
    if permissions["insecure"]:
        notes.append(f"{permissions['insecure']} ledger entries can be read by other users: "
                     "run `asw doctor --fix-permissions` to make them owner-only.")
    if fixed is not None and not fixed["ok"]:
        notes.append("The permission fix is incomplete: some ledger entries are still exposed or could not be "
                     "checked. See failures and skipped in fixed_permissions. Hard-linked and special files are never "
                     "changed: delete the ones you do not need (often a finished worker's tmp), then run it again.")
    elif not permissions["complete"]:
        notes.append("The permission check is incomplete: see failures and skipped in permissions.")
    if not available:
        notes.append("No agent CLI (claude, codex, agy or pi) is on PATH.")
    elif len(available) < 2:
        notes.append("Only one agent CLI is on PATH: a cross-vendor review needs two.")
    if not any(found[name] for name in HERDR_CLIS):
        notes.append("Herdr is not installed: headless asw runs do not need it.")
    next_steps = []
    if not all(status["ok"] for status in skills.values()):
        notes.append("Run `asw install-skills` to link the skill into each CLI.")
        next_steps.append("asw install-skills")
    if config["ok"] and available:
        try:
            default_lead = _launch_runtime(_config(args.config).get("runtime", {}))["default_lead"]
        except (OSError, ValueError):
            pass  # The config may have changed since it was checked.
        else:
            if not shutil.which(default_lead):
                next_steps.append(f"Configured default_lead {default_lead!r} is unavailable. "
                                  f"Run agent-swarm --lead {available[0]}")
    if len(available) == 1:
        next_steps.append(f"Install a second agent CLI for cross-vendor review. Only {available[0]} is on PATH.")
    def _cap(report: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
        capped = dict(report)
        omitted = {key: len(report[key]) - LIST_CAP for key in keys if len(report[key]) > LIST_CAP}
        for key in omitted:
            capped[key] = report[key][:LIST_CAP]
        if omitted:
            capped["omitted"] = omitted
        return capped

    _emit({
        "ok": ok,
        "clis": found,
        "available_agent_clis": available,
        "two_cli_ready": len(available) >= 2,
        "herdr_available": any(found[name] for name in HERDR_CLIS),
        "local_fs": local_fs,
        "config": config,
        "skills": skills,
        "permissions": _cap(permissions, ("findings", "skipped", "failures")),
        **({"fixed_permissions": _cap(fixed, ("entries", "skipped", "failures"))} if fixed is not None else {}),
        "notes": notes,
        "next_steps": next_steps,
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


def _sha256_file(path: Path) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    digest = hashlib.sha256()
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as handle:
        while chunk := handle.read(256 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _acquire_existing_locks(source: Path) -> list[int]:
    """Take non-blocking exclusive locks on every existing ``*.lock`` file under ``source``."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    held: list[int] = []
    try:
        for dirpath, _, filenames in os.walk(source, followlinks=False):
            for name in sorted(filenames):
                if not name.endswith(".lock"):
                    continue
                lock_path = Path(dirpath) / name
                try:
                    info = os.lstat(lock_path)
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError(f"Lock file is not a regular single-link file: {lock_path}")
                fd = os.open(lock_path, flags)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    os.close(fd)
                    raise ValueError(f"Another asw command holds a lock: {lock_path}") from exc
                except BaseException:
                    os.close(fd)
                    raise
                held.append(fd)
    except BaseException:
        for fd in held:
            os.close(fd)
        raise
    return held


def _read_db_events_from_conn(conn: sqlite3.Connection) -> list[tuple[Any, ...]]:
    has_table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'events'"
    ).fetchone()
    if not has_table:
        return []
    return list(conn.execute(
        "SELECT seq, mission_id, event_type, role, timestamp, payload_json FROM events ORDER BY seq"
    ))


def _check_no_live_workers(source: Path, *, src_conn: sqlite3.Connection | None = None) -> None:
    """Refuse if any mission has a SPAWNING/RUNNING worker, live process, or running/unknown lead."""
    from asw import web_lead

    if src_conn is not None:
        events = [
            LedgerEvent(
                seq=seq, mission_id=mission, event_type=EventType(et),
                role=role, timestamp=ts, payload=json.loads(payload),
            )
            for seq, mission, et, role, ts, payload in _read_db_events_from_conn(src_conn)
        ]
    else:
        store = LedgerStore(source)
        events = store._read_ledger(lambda conn, ok: (
            [
                LedgerEvent(
                    seq=seq, mission_id=mission, event_type=EventType(et),
                    role=role, timestamp=ts, payload=json.loads(payload),
                )
                for seq, mission, et, role, ts, payload in conn.execute(
                    "SELECT seq, mission_id, event_type, role, timestamp, payload_json FROM events ORDER BY seq"
                )
            ] if ok else []
        ))
    by_mission: dict[str, list[LedgerEvent]] = {}
    for event in events:
        by_mission.setdefault(event.mission_id, []).append(event)
    for mission_id, mission_events in sorted(by_mission.items()):
        state = mission_state(mission_events)
        g1 = check_g1_liveness(state, processes=recorded_processes(mission_events))
        if not g1["passed"]:
            parts = []
            if g1["active_workers"]:
                parts.append(f"active workers: {', '.join(g1['active_workers'])}")
            if g1["live_pids"]:
                parts.append(f"live pids: {', '.join(str(p) for p in g1['live_pids'])}")
            if g1["herdr_working"]:
                parts.append(f"herdr working: {', '.join(g1['herdr_working'])}")
            raise ValueError(f"Mission {mission_id} is not idle ({'; '.join(parts)})")
    mission_ids = set(by_mission)
    with suppress(OSError):
        with os.scandir(source) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False) and os.path.lexists(source / entry.name / "lead.json"):
                    mission_ids.add(entry.name)
    for mission_id in sorted(mission_ids):
        record = web_lead._read_lead_json(source, mission_id)
        if record is None:
            continue
        identity = web_lead._lead_identity(record)
        if identity is None:
            continue
        try:
            ownership = group_ownership(*identity)
        except (OSError, ValueError, RuntimeError) as exc:
            raise ValueError(
                f"Mission {mission_id} has an autonomous lead with unknown ownership ({exc})"
            ) from exc
        if ownership is GroupOwnership.OWNED:
            raise ValueError(f"Mission {mission_id} is not idle (live autonomous lead pid {identity[0]})")
        if ownership is GroupOwnership.UNKNOWN:
            raise ValueError(
                f"Mission {mission_id} has an autonomous lead with unknown ownership (pid {identity[0]})"
            )


def _tree_stats_and_specials(source: Path) -> tuple[int, int, int, list[dict[str, str]]]:
    """Return ``(total_bytes, db_bytes, file_count, skipped_specials)`` without following symlinks."""
    total = db_bytes = files = 0
    skipped: list[dict[str, str]] = []
    seen_inodes: set[tuple[int, int]] = set()
    db_names = {DB_NAME, f"{DB_NAME}-wal", f"{DB_NAME}-shm", f"{DB_NAME}-journal"}
    for dirpath, dirnames, filenames in os.walk(source, followlinks=False):
        root = Path(dirpath)
        rel_dir = root.relative_to(source)
        # Do not descend into symlinked directories.
        dirnames[:] = [d for d in sorted(dirnames) if not (root / d).is_symlink()]
        for name in sorted(filenames):
            path = root / name
            rel = (rel_dir / name).as_posix()
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode):
                continue
            if stat.S_ISSOCK(info.st_mode):
                skipped.append({"path": rel, "kind": "socket"})
                continue
            if stat.S_ISFIFO(info.st_mode):
                skipped.append({"path": rel, "kind": "fifo"})
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            files += 1
            key = (info.st_dev, info.st_ino)
            if key not in seen_inodes:
                seen_inodes.add(key)
                total += info.st_size
                if rel in db_names:
                    db_bytes += info.st_size
    return total, db_bytes, files, skipped


def _backup_sqlite_db(source: Path, dst_db: Path) -> None:
    """Copy ``<source>/ledger.db`` (including WAL data) via SQLite's online backup API."""
    src_db = source / DB_NAME
    if not _check_files(src_db):
        raise ValueError(f"No ledger database at {src_db}")
    info = os.lstat(src_db)
    wal_exists = os.path.lexists(f"{src_db}-wal")
    shm_exists = os.path.lexists(f"{src_db}-shm")
    out_fd = os.open(dst_db, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    os.close(out_fd)

    def _run_backup(src_conn: sqlite3.Connection) -> None:
        dst_conn = sqlite3.connect(str(dst_db), isolation_level=None)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()

    if wal_exists and not shm_exists:
        with tempfile.TemporaryDirectory(prefix="asw-move-wal-") as scratch:
            scratch_db = Path(scratch) / DB_NAME
            shutil.copyfile(src_db, scratch_db)
            shutil.copyfile(f"{src_db}-wal", f"{scratch_db}-wal")
            src_conn = _open_database(scratch_db, "rw")
            try:
                _run_backup(src_conn)
            finally:
                src_conn.close()
    else:
        src_conn = _open_database(src_db, "ro")
        try:
            _run_backup(src_conn)
        finally:
            src_conn.close()
    os.chmod(dst_db, stat.S_IMODE(info.st_mode) & 0o777)
    os.utime(dst_db, ns=(info.st_atime_ns, info.st_mtime_ns))


def _copy_ledger_tree(
    source: Path, staging: Path, repo_key: str,
) -> tuple[dict[str, str], dict[str, str], list[dict[str, str]]]:
    """Copy ``source`` into ``staging``, preserving modes/times, links, and hard links."""
    db_sidecars = {f"{DB_NAME}-wal", f"{DB_NAME}-shm", f"{DB_NAME}-journal"}
    regular_hashes: dict[str, str] = {}
    symlinks: dict[str, str] = {}
    skipped: list[dict[str, str]] = []
    hardlinks: dict[tuple[int, int], tuple[Path, str]] = {}
    dir_meta: list[tuple[Path, int, int, int]] = []
    read_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    write_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)

    def _visit(src_dir: Path, dst_dir: Path, rel_base: Path) -> None:
        info = os.lstat(src_dir)
        dir_meta.append((dst_dir, stat.S_IMODE(info.st_mode) & 0o777, info.st_atime_ns, info.st_mtime_ns))
        with os.scandir(src_dir) as entries:
            ordered = sorted(entries, key=lambda e: e.name)
        for entry in ordered:
            name = entry.name
            src_path = src_dir / name
            dst_path = dst_dir / name
            rel = (rel_base / name).as_posix()
            if rel_base == Path(".") and name in db_sidecars:
                continue
            if rel_base == Path(".") and name == DB_NAME:
                _backup_sqlite_db(source, dst_path)
                continue
            st = os.lstat(src_path)
            if stat.S_ISLNK(st.st_mode):
                link_target = os.readlink(src_path)
                os.symlink(link_target, dst_path)
                if os.utime in os.supports_follow_symlinks:
                    os.utime(dst_path, ns=(st.st_atime_ns, st.st_mtime_ns), follow_symlinks=False)
                symlinks[rel] = link_target
            elif stat.S_ISSOCK(st.st_mode):
                skipped.append({"path": rel, "kind": "socket"})
            elif stat.S_ISFIFO(st.st_mode):
                skipped.append({"path": rel, "kind": "fifo"})
            elif stat.S_ISDIR(st.st_mode):
                dst_path.mkdir(mode=0o700)
                _visit(src_path, dst_path, rel_base / name)
            elif stat.S_ISREG(st.st_mode):
                key = (st.st_dev, st.st_ino)
                if st.st_nlink > 1 and key in hardlinks:
                    existing_dst, existing_hash = hardlinks[key]
                    os.link(existing_dst, dst_path)
                    regular_hashes[rel] = existing_hash
                    continue
                in_fd = os.open(src_path, read_flags)
                digest = hashlib.sha256()
                try:
                    if not stat.S_ISREG(os.fstat(in_fd).st_mode):
                        raise ValueError(f"Entry changed while copying: {src_path}")
                    out_fd = os.open(dst_path, write_flags, 0o600)
                    try:
                        while chunk := os.read(in_fd, 256 * 1024):
                            digest.update(chunk)
                            view = memoryview(chunk)
                            while view:
                                written = os.write(out_fd, view)
                                view = view[written:]
                        os.fchmod(out_fd, stat.S_IMODE(st.st_mode) & 0o777)
                    finally:
                        os.close(out_fd)
                finally:
                    os.close(in_fd)
                os.utime(dst_path, ns=(st.st_atime_ns, st.st_mtime_ns))
                hex_digest = digest.hexdigest()
                regular_hashes[rel] = hex_digest
                if st.st_nlink > 1:
                    hardlinks[key] = (dst_path, hex_digest)
            else:
                skipped.append({"path": rel, "kind": "special"})

    _visit(source, staging, Path("."))
    owner_file = staging / REPO_OWNER_FILE
    if not owner_file.exists():
        write_private_text(owner_file, repo_key + "\n")
    for dst_dir, mode, atime_ns, mtime_ns in reversed(dir_meta):
        os.chmod(dst_dir, mode)
        os.utime(dst_dir, ns=(atime_ns, mtime_ns))
    return regular_hashes, symlinks, skipped


MOVED_TRIGGER_NAME = "events_moved_no_insert"
MOVED_TRIGGER_MSG = "this ledger was moved; run the command again"


def _read_snapshot_events(directory: Path, *, check_integrity: bool = False) -> list[tuple[Any, ...]]:
    """Read event rows from a scratch copy of ``<directory>/ledger.db`` (and WAL) without mutating it."""
    db_path = directory / DB_NAME
    if not _check_files(db_path):
        raise ValueError(f"No regular ledger database at {db_path}")
    wal_path = Path(f"{db_path}-wal")
    has_wal = os.path.lexists(wal_path)
    with tempfile.TemporaryDirectory(prefix="asw-move-check-") as scratch:
        copy_db = Path(scratch) / DB_NAME
        shutil.copyfile(db_path, copy_db)
        if has_wal:
            shutil.copyfile(wal_path, f"{copy_db}-wal")
            conn = _open_database(copy_db, "rw")
        else:
            conn = _open_database(copy_db, "ro", immutable=True)
        try:
            if check_integrity:
                integrity = conn.execute("PRAGMA integrity_check").fetchall()
                if integrity != [("ok",)]:
                    raise ValueError(f"failed integrity_check: {integrity}")
            return _read_db_events_from_conn(conn)
        finally:
            conn.close()


def _verify_ledger_copy(
    source: Path, staging: Path, regular_hashes: dict[str, str], symlinks: dict[str, str],
    *, src_conn: sqlite3.Connection | None = None,
) -> None:
    """Verify SQLite integrity, identical event rows, symlink targets, and file SHA-256 digests."""
    if src_conn is not None:
        src_rows = _read_db_events_from_conn(src_conn)
    else:
        src_rows = LedgerStore(source)._read_ledger(
            lambda conn, ok: _read_db_events_from_conn(conn) if ok else []
        )
    dst_db = staging / DB_NAME
    dst_conn = _open_database(dst_db, "ro", immutable=True)
    try:
        integrity = dst_conn.execute("PRAGMA integrity_check").fetchall()
        if integrity != [("ok",)]:
            raise ValueError(f"Copied ledger failed integrity_check: {integrity}")
        dst_rows = _read_db_events_from_conn(dst_conn)
    finally:
        dst_conn.close()
    if dst_rows != src_rows:
        raise ValueError(f"Copied ledger event rows differ (source={len(src_rows)}, copy={len(dst_rows)})")
    for rel, expected in sorted(regular_hashes.items()):
        actual = _sha256_file(staging / rel)
        if actual != expected:
            raise ValueError(f"SHA-256 mismatch after copying {rel}")
    for rel, expected_target in sorted(symlinks.items()):
        link_path = staging / rel
        if not link_path.is_symlink() or os.readlink(link_path) != expected_target:
            raise ValueError(f"Symlink target mismatch after copying {rel}")


def _add_moved_trigger(conn: sqlite3.Connection) -> bool:
    """Install the insert-blocking trigger; return True only when this call created it."""
    has_events = bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'events'"
    ).fetchone())
    if not has_events:
        return False
    existed = bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'trigger' AND name = ?",
        (MOVED_TRIGGER_NAME,),
    ).fetchone())
    if existed:
        return False
    conn.execute(
        f"CREATE TRIGGER IF NOT EXISTS {MOVED_TRIGGER_NAME} BEFORE INSERT ON events "
        f"BEGIN SELECT RAISE(ABORT, '{MOVED_TRIGGER_MSG}'); END"
    )
    return True


def _compare_tree_with_backup(backup: Path, target: Path, *, allow_changed: bool = False) -> None:
    """Verify backup files and symlinks exist and match ``target`` (allowing changed files when ``allow_changed``)."""
    db_files = {DB_NAME, f"{DB_NAME}-wal", f"{DB_NAME}-shm", f"{DB_NAME}-journal"}
    missing: list[str] = []
    different: list[str] = []

    def _visit(src_dir: Path, dst_dir: Path, rel_base: Path) -> None:
        with os.scandir(src_dir) as entries:
            ordered = sorted(entries, key=lambda e: e.name)
        for entry in ordered:
            name = entry.name
            if rel_base == Path(".") and name in db_files:
                continue
            rel = (rel_base / name).as_posix()
            src_path = src_dir / name
            dst_path = dst_dir / name
            st = os.lstat(src_path)
            if stat.S_ISSOCK(st.st_mode) or stat.S_ISFIFO(st.st_mode):
                continue
            if stat.S_ISDIR(st.st_mode):
                if not os.path.lexists(dst_path):
                    missing.append(rel)
                    continue
                if os.path.islink(dst_path) or not dst_path.is_dir():
                    different.append(rel)
                    continue
                _visit(src_path, dst_path, rel_base / name)
            elif stat.S_ISLNK(st.st_mode):
                if not os.path.lexists(dst_path):
                    missing.append(rel)
                    continue
                if not os.path.islink(dst_path) or os.readlink(dst_path) != os.readlink(src_path):
                    different.append(rel)
            elif stat.S_ISREG(st.st_mode):
                if not os.path.lexists(dst_path):
                    missing.append(rel)
                    continue
                if os.path.islink(dst_path) or not dst_path.is_file():
                    different.append(rel)
                    continue
                if not allow_changed and _sha256_file(dst_path) != _sha256_file(src_path):
                    different.append(rel)

    _visit(backup, target, Path("."))
    parts = []
    if missing:
        parts.append("missing: " + ", ".join(missing))
    if different:
        parts.append("different: " + ", ".join(different))
    if parts:
        raise ValueError("; ".join(parts))


def _same_inode(path: Path, expected: tuple[int, int] | None) -> bool:
    if expected is None:
        return False
    try:
        st = os.lstat(path)
        return (st.st_dev, st.st_ino) == expected
    except OSError:
        return False


def _describe_move_state(source: Path, backup: Path, target: Path, target_root: Path) -> str:
    parts = []
    if source.is_symlink():
        with suppress(OSError):
            parts.append(f"{source} is a symlink to {os.readlink(source)}")
    elif os.path.lexists(source):
        parts.append(f"{source} exists")
    else:
        parts.append(f"{source} is missing")
    if os.path.lexists(backup):
        parts.append(f"{backup} exists")
    if os.path.lexists(target):
        parts.append(f"{target} exists")
    return (
        f"Move left in place ({'; '.join(parts)}). "
        f"Run `asw move-ledger --to ROOT` again (ROOT={shlex.quote(str(target_root))})."
    )


def _copy_verify_publish(
    source: Path,
    target_root: Path,
    target: Path,
    repo_key: str,
    src_conn: sqlite3.Connection,
    *,
    on_staging: Any = None,
) -> tuple[list[dict[str, str]], tuple[int, int]]:
    """Copy ``source`` through a staging folder under ``target_root``, verify it, and rename to ``target``."""
    staging = Path(tempfile.mkdtemp(prefix=f".{target.name}.move-", dir=target_root))
    st = os.lstat(staging)
    staging_id = (st.st_dev, st.st_ino)
    if on_staging is not None:
        on_staging(staging, staging_id)
    regular_hashes, symlinks, skipped = _copy_ledger_tree(source, staging, repo_key)
    _verify_ledger_copy(source, staging, regular_hashes, symlinks, src_conn=src_conn)
    os.rename(staging, target)
    return skipped, staging_id


def _find_outdated_siblings(target: Path, repo_key: str) -> list[Path]:
    """Return owned ``<target>.outdated*`` directories beside ``target``, oldest to newest."""
    prefix = f"{target.name}{OUTDATED_SUFFIX}"
    if not target.parent.is_dir():
        return []
    found: list[tuple[int, Path]] = []
    for entry in target.parent.iterdir():
        name = entry.name
        if name == prefix:
            order = 1
        elif name.startswith(prefix + "-") and name[len(prefix) + 1:].isdigit():
            order = int(name[len(prefix) + 1:])
        else:
            continue
        if entry.is_dir() and not entry.is_symlink() and _read_repo_owner(entry) == repo_key:
            found.append((order, entry))
    return [path for _, path in sorted(found)]


def _raise_post_rename_error(
    exc: BaseException, source: Path, backup: Path, target: Path, target_root: Path,
    *, outdated: Path | None = None,
) -> Any:
    state = _describe_move_state(source, backup, target, target_root)
    if outdated is not None:
        state = f"{state} Outdated copy left at {outdated}."
    detail = str(exc)
    msg = f"{detail}\n{state}" if detail else state
    if isinstance(exc, Exception):
        raise RuntimeError(msg) from exc
    if isinstance(exc, KeyboardInterrupt):
        raise KeyboardInterrupt(msg) from exc
    raise


def _symlink_target_or_ok(target: Path, source: Path) -> None:
    try:
        os.symlink(target.resolve(), source)
    except FileExistsError:
        if not _symlink_points_to(source, target):
            raise


def _finish_move_metadata(
    repo_top: Path, source: Path, backup: Path, target: Path, target_root: Path, save_root: bool,
) -> bool:
    try:
        _ensure_git_exclude(repo_top, (f"/{source.name}", f"/{backup.name}"))
        if save_root:
            _write_ledger_root(user_config_path(), target_root)
            return True
        return False
    except BaseException as exc:
        _raise_post_rename_error(exc, source, backup, target, target_root)


def _recover_interrupted_move(
    source: Path, backup: Path, target_root: Path, save_root: bool,
    *, stray: Path | None = None,
) -> int:
    """Finish or explain recovery when ``.agent-swarm`` is absent and ``.agent-swarm.before-move`` exists."""
    repo_top = source.parent
    repo_key = str(repo_top.resolve())
    drop_trigger_cmd = (
        f"sqlite3 {shlex.quote(str(source / DB_NAME))} "
        f"{shlex.quote(f'DROP TRIGGER IF EXISTS {MOVED_TRIGGER_NAME};')}"
    )
    restore_cmd = f"mv {shlex.quote(str(backup))} {shlex.quote(str(source))} && {drop_trigger_cmd}"
    target = _central_ledger_path(target_root, repo_top, allow_existing_owner=True)
    has_target = (
        target.is_dir() and not target.is_symlink()
        and _read_repo_owner(target) == repo_key and (target / DB_NAME).is_file()
    )
    outdated_siblings = (
        [] if os.path.lexists(target) else _find_outdated_siblings(target, repo_key)
    )
    if has_target or outdated_siblings:
        if not _check_files(backup / DB_NAME):
            raise ValueError(
                f"Recovery refused: backup ledger {backup} could not be read for comparison "
                f"(no regular ledger database at {backup / DB_NAME}). "
                f"Nothing was changed. Inspect both directories before retrying."
            )
        outdated: Path | None = None
        backup_conn = _open_database(backup / DB_NAME, "rw")
        try:
            try:
                backup_conn.execute("PRAGMA busy_timeout=5000")
                backup_conn.execute("BEGIN IMMEDIATE")
            except sqlite3.Error as exc:
                raise ValueError(
                    f"Recovery refused: backup ledger {backup} could not be locked for comparison ({exc}). "
                    f"Nothing was changed. Inspect both directories before retrying."
                ) from exc
            try:
                backup_rows = _read_db_events_from_conn(backup_conn)
            except (ValueError, OSError, sqlite3.Error) as exc:
                raise ValueError(
                    f"Recovery refused: backup ledger {backup} could not be read for comparison ({exc}). "
                    f"Nothing was changed. Inspect both directories before retrying."
                ) from exc
            if has_target:
                try:
                    target_rows = _read_snapshot_events(target, check_integrity=True)
                except (ValueError, OSError, sqlite3.Error) as exc:
                    raise ValueError(
                        f"Recovery refused: central ledger {target} could not be verified ({exc}). "
                        f"Nothing was changed. Inspect both directories before changing anything."
                    ) from exc
                target_has_all = target_rows[:len(backup_rows)] == backup_rows
                backup_has_all = backup_rows[:len(target_rows)] == target_rows
                is_prefix = len(backup_rows) < len(target_rows) and target_has_all
                is_outdated = len(target_rows) < len(backup_rows) and backup_has_all
                if is_outdated:
                    link_points_here = (
                        _symlink_points_to(source, target)
                        or (source != repo_top / SQUAD and _symlink_points_to(repo_top / SQUAD, target))
                    )
                    if link_points_here:
                        raise ValueError(
                            f"Recovery refused: event rows differ between central ledger {target} "
                            f"({len(target_rows)}) and backup {backup} ({len(backup_rows)}), and a symlink "
                            f"points to {target}. Nothing was changed. Inspect both directories."
                        )
                    outdated = _free_sibling_path(target, OUTDATED_SUFFIX)
                    os.rename(target, outdated)
                    _copy_verify_publish(backup, target_root, target, repo_key, backup_conn)
                else:
                    if target_rows != backup_rows and not is_prefix:
                        raise ValueError(
                            f"Recovery refused: event rows differ between central ledger {target} "
                            f"({len(target_rows)}) and backup {backup} ({len(backup_rows)}); both folders "
                            f"hold events the other lacks. Nothing was changed. Inspect both directories."
                        )
                    try:
                        if is_prefix:
                            _compare_tree_with_backup(backup, target, allow_changed=True)
                        else:
                            _compare_tree_with_backup(backup, target)
                    except (ValueError, OSError) as exc:
                        advice = (
                            f"Inspect both directories carefully before changing anything "
                            f"(central ledger {target} already has newer events than backup {backup})."
                            if is_prefix
                            else f"Inspect both directories, or restore the original ledger with `{restore_cmd}`."
                        )
                        raise ValueError(
                            f"Recovery refused: copied files differ between central ledger {target} and "
                            f"backup {backup} ({exc}). Nothing was changed. {advice}"
                        ) from exc
            else:
                prev = outdated_siblings[-1]
                try:
                    prev_rows = _read_snapshot_events(prev, check_integrity=True)
                except (ValueError, OSError, sqlite3.Error) as exc:
                    raise ValueError(
                        f"Recovery refused: outdated central ledger {prev} could not be verified ({exc}). "
                        f"Nothing was changed. Inspect both directories before changing anything."
                    ) from exc
                if not (len(prev_rows) < len(backup_rows) and backup_rows[:len(prev_rows)] == prev_rows):
                    raise ValueError(
                        f"Recovery refused: central ledger {target} is missing and outdated copy {prev} "
                        f"does not match a prefix of backup {backup}. Nothing was changed. "
                        f"Inspect both directories."
                    )
                outdated = prev
                _copy_verify_publish(backup, target_root, target, repo_key, backup_conn)
            _add_moved_trigger(backup_conn)
            backup_conn.execute("COMMIT")
            _symlink_target_or_ok(target, source)
        except BaseException as exc:
            if backup_conn.in_transaction:
                with suppress(sqlite3.Error):
                    backup_conn.execute("ROLLBACK")
            if isinstance(exc, ValueError) and str(exc).startswith("Recovery refused:"):
                raise
            _raise_post_rename_error(exc, source, backup, target, target_root, outdated=outdated)
        finally:
            backup_conn.close()
        saved = _finish_move_metadata(repo_top, source, backup, target, target_root, save_root)
        payload: dict[str, Any] = {
            "ok": True,
            "moved": False,
            "recovered": True,
            "source": source,
            "target": target.resolve(),
            "backup": backup,
            "ledger_root_saved": saved,
        }
        if stray is not None:
            payload["stray"] = stray
        if outdated is not None:
            payload["outdated"] = outdated
        _emit(payload)
        return EXIT_OK
    raise ValueError(
        f"Incomplete move detected: {source} is missing, {backup} exists, "
        f"and no matching central ledger was found at {target}. "
        f"Rerun `asw move-ledger --to ROOT` with the ROOT of the interrupted move to finish it, "
        f"or to cancel the move, restore the original ledger with `{restore_cmd}`."
    )


def cmd_move_ledger(args: argparse.Namespace) -> int:
    """Move this project's ``.agent-swarm`` into ``ledger_root`` and replace it with a symlink."""
    if args.squad_dir_explicit:
        source = Path(args.squad_dir)
    else:
        found, local = _search_squad_dir(None)
        source = found if found is not None else local
    backup = source.parent / f"{source.name}{BEFORE_MOVE_SUFFIX}"

    if args.to is not None:
        target_root = _validate_ledger_root(args.to, "--to", validate_fs=False)
        save_root = True
    else:
        target_root = read_ledger_root(validate_fs=False)
        save_root = False
    if target_root is None:
        raise ValueError("No ledger_root configured; pass --to ROOT or set ledger_root in config.toml")

    stray_detected = os.path.lexists(backup) and _is_stray_dir(source, backup)
    if (not os.path.lexists(source) and os.path.lexists(backup)) or stray_detected:
        if args.dry_run:
            if stray_detected:
                raise ValueError(
                    f"Incomplete move detected: {source} has no ledger database and {backup} exists; "
                    "rerun `asw move-ledger` without --dry-run to move the stray folder aside and recover"
                )
            raise ValueError(
                f"Incomplete move detected: {source} is missing and {backup} exists; "
                "rerun `asw move-ledger` without --dry-run to recover"
            )
        assert_local_filesystem(target_root)
        stray_path: Path | None = None
        if stray_detected:
            stray_path = _free_sibling_path(source, STRAY_SUFFIX)
            os.rename(source, stray_path)
        try:
            return _recover_interrupted_move(source, backup, target_root, save_root, stray=stray_path)
        except BaseException as exc:
            if stray_path is not None and isinstance(exc, (ValueError, RuntimeError)):
                raise type(exc)(f"{exc} (stray folder {source} moved to {stray_path})") from exc
            raise

    if source.is_symlink() and os.path.lexists(backup):
        repo_top = source.parent
        repo_key = str(repo_top.resolve())
        target = _central_ledger_path(target_root, repo_top, allow_existing_owner=True)
        try:
            points_here = (
                target.is_dir() and not target.is_symlink()
                and _read_repo_owner(target) == repo_key
                and source.resolve(strict=True) == target.resolve(strict=True)
            )
        except OSError:
            points_here = False
        if points_here:
            if args.dry_run:
                pending: list[str] = []
                exclude_state = _git_exclude_state(repo_top, (f"/{source.name}", f"/{backup.name}"))
                if exclude_state is not None and exclude_state[2]:
                    pending.append("git exclude")
                if save_root and read_ledger_root(validate_fs=False) != target_root:
                    pending.append("saved ledger_root")
                resolved_target = target.resolve()
                message = f"Ledger is already moved: {source} -> {resolved_target} (backup: {backup})"
                if pending:
                    message += f"; rerun `asw move-ledger` without --dry-run to complete {', '.join(pending)}"
                _emit({
                    "ok": True,
                    "moved": False,
                    "already_moved": True,
                    "dry_run": True,
                    "source": source,
                    "target": resolved_target,
                    "backup": backup,
                    "pending": pending,
                    "message": message,
                })
                return EXIT_OK
            saved = _finish_move_metadata(repo_top, source, backup, target, target_root, save_root)
            _emit({
                "ok": True,
                "moved": False,
                "recovered": True,
                "source": source,
                "target": target.resolve(),
                "backup": backup,
                "ledger_root_saved": saved,
            })
            return EXIT_OK

    if source.is_symlink():
        raise ValueError(f"Refusing to move {source}: it is already a symlink")
    if not source.is_dir():
        raise ValueError(f"No ledger directory at {source}")
    if os.path.lexists(backup):
        raise ValueError(f"Backup path already exists: {backup}; move it aside before running move-ledger")

    src_resolved = source.resolve()
    target_resolved_or_abs = target_root.resolve() if target_root.exists() else target_root
    if target_resolved_or_abs == src_resolved or src_resolved in target_resolved_or_abs.parents:
        raise ValueError(f"Target root {target_root} cannot be inside {source}")
    assert_local_filesystem(target_root)

    repo_top = src_resolved.parent
    repo_key = str(repo_top.resolve())
    # If an interrupted move left target in place while source still exists, reuse only an exact match.
    name = repo_top.name or "ledger"
    short = hashlib.sha256(repo_key.encode("utf-8")).hexdigest()[:8]
    primary = target_root / name
    hashed = target_root / f"{name}-{short}"
    primary_owner = _read_repo_owner(primary) if primary.is_dir() and not primary.is_symlink() else None
    if primary_owner == repo_key:
        existing_owned: Path | None = primary
    elif (
        primary_owner is not None
        and hashed.is_dir() and not hashed.is_symlink()
        and _read_repo_owner(hashed) == repo_key
    ):
        existing_owned = hashed
    else:
        existing_owned = None
    reuse_target = False
    if existing_owned is not None:
        if not args.dry_run and _check_files(existing_owned / DB_NAME):
            target = existing_owned
            reuse_target = True
        else:
            raise ValueError(
                f"Target ledger directory already exists and belongs to this repository: {existing_owned}. "
                f"If a previous move was interrupted, verify it or move {existing_owned} aside before retrying."
            )
    else:
        target = _central_ledger_path(target_root, repo_top, allow_existing_owner=False)

    total_bytes, db_bytes, file_count, skipped = _tree_stats_and_specials(source)
    probe = target_root
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    required = total_bytes + db_bytes + 1024 * 1024
    free = shutil.disk_usage(probe).free
    if free < required:
        raise ValueError(f"Not enough free space on {probe}: need {required} bytes, have {free} bytes")

    if not _check_files(source / DB_NAME):
        raise ValueError(f"No ledger database at {source / DB_NAME}")

    held_locks = _acquire_existing_locks(source)
    try:
        _check_no_live_workers(source)
        if args.dry_run:
            _emit({
                "ok": True,
                "moved": False,
                "dry_run": True,
                "source": source,
                "target": target,
                "backup": backup,
                "files": file_count,
                "bytes": total_bytes,
                "skipped": skipped,
                "ledger_root_saved": False,
            })
            return EXIT_OK

        private_mkdir(target_root)
        staging: Path | None = None
        staging_id: tuple[int, int] | None = None
        outdated: Path | None = None

        def _record_staging(path: Path, ident: tuple[int, int]) -> None:
            nonlocal staging, staging_id
            staging, staging_id = path, ident

        st_src = os.lstat(source)
        source_id = (st_src.st_dev, st_src.st_ino)
        src_conn = _open_database(source / DB_NAME, "rw")
        try:
            src_conn.execute("PRAGMA busy_timeout=5000")
            # Hold the write lock from before checking/copying until the guard trigger is committed.
            src_conn.execute("BEGIN IMMEDIATE")
            _check_no_live_workers(source, src_conn=src_conn)
            if reuse_target:
                try:
                    target_rows = _read_snapshot_events(target, check_integrity=True)
                    src_rows = _read_db_events_from_conn(src_conn)
                    link_points_here = (
                        _symlink_points_to(source, target)
                        or (source != repo_top / SQUAD and _symlink_points_to(repo_top / SQUAD, target))
                    )
                    need_recopy = False
                    if target_rows != src_rows:
                        if (
                            not link_points_here
                            and len(target_rows) < len(src_rows)
                            and src_rows[:len(target_rows)] == target_rows
                        ):
                            need_recopy = True
                        else:
                            raise ValueError("event rows differ")
                    else:
                        try:
                            _compare_tree_with_backup(source, target)
                        except ValueError:
                            if link_points_here:
                                raise
                            # Before source rename, source is authoritative even when only non-event files changed.
                            need_recopy = True
                    if need_recopy:
                        outdated = _free_sibling_path(target, OUTDATED_SUFFIX)
                        os.rename(target, outdated)
                        reuse_target = False
                except (ValueError, OSError, sqlite3.Error) as exc:
                    raise ValueError(
                        f"Target ledger directory already exists and belongs to this repository: {target} ({exc}). "
                        f"If a previous move was interrupted, verify it or move {target} aside before retrying."
                    ) from exc
            if not reuse_target:
                skipped, staging_id = _copy_verify_publish(
                    source, target_root, target, repo_key, src_conn, on_staging=_record_staging,
                )
            _check_no_live_workers(source, src_conn=src_conn)
            os.rename(source, backup)
            _add_moved_trigger(src_conn)
            src_conn.execute("COMMIT")
            _symlink_target_or_ok(target, source)
        except BaseException as exc:
            if src_conn.in_transaction:
                with suppress(sqlite3.Error):
                    src_conn.execute("ROLLBACK")
            # Decide from disk state, not Python flags, because an interrupt can land before flag assignment.
            before_source_rename = (
                not os.path.lexists(backup) and not source.is_symlink() and _same_inode(source, source_id)
            )
            if before_source_rename:
                if staging is not None and os.path.lexists(staging):
                    shutil.rmtree(staging, ignore_errors=True)
                if (
                    os.path.lexists(target)
                    and not _symlink_points_to(source, target)
                    and _same_inode(target, staging_id)
                ):
                    shutil.rmtree(target, ignore_errors=True)
                raise
            _raise_post_rename_error(exc, source, backup, target, target_root, outdated=outdated)
        finally:
            src_conn.close()
    finally:
        for fd in held_locks:
            os.close(fd)

    saved = _finish_move_metadata(repo_top, source, backup, target, target_root, save_root)
    payload: dict[str, Any] = {
        "ok": True,
        "moved": True,
        "dry_run": False,
        "source": source,
        "target": target.resolve(),
        "backup": backup,
        "skipped": skipped,
        "ledger_root_saved": saved,
    }
    if outdated is not None:
        payload["outdated"] = outdated
    _emit(payload)
    return EXIT_OK


VISIBLE_COMMANDS = ("start", "spawn", "collect", "verify", "resolve", "supersede", "finish", "status", "decide", "reap",
                    "doctor", "audit", "install-skills", "watch", "move-ledger")


def _build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="asw", description="agent-swarm control plane")
    parser.add_argument("--version", action="version", version=f"%(prog)s {resources.package_version()}")
    commands = parser.add_subparsers(dest="command", required=True, metavar="{" + ",".join(VISIBLE_COMMANDS) + "}")

    def add(name: str, handler: Any, summary: str | None, *, mission: str = "current",
            squad: str = "find") -> argparse.ArgumentParser:
        # Only commands added with a help line are listed.
        sub = commands.add_parser(name, help=summary) if summary else commands.add_parser(name)
        sub.set_defaults(handler=handler, mission_policy=mission, squad_policy=squad)
        sub.add_argument("--squad-dir", help="default: the nearest .agent-swarm at or above the cwd")
        sub.add_argument("--mission-id", help="default: the mission in .agent-swarm/current"
                         if mission != "none" else "accepted and ignored: this command takes no mission")
        return sub

    start = add("start", cmd_start, "record a mission and make it current", mission="given", squad="create")
    start.add_argument("objective", nargs="?", metavar="OBJECTIVE")
    start.add_argument("--done", help="the falsifiable done predicate (required)")
    start.add_argument("--amend", action="store_true",
                       help="update the active mission's checklist, pairs, wave or budgets")
    start.add_argument("--replace-checklist", action="store_true",
                       help="with --amend: replace the whole checklist with the --check rows given "
                            "(default: add them, updating rows whose id already exists)")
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
    start.add_argument("--test", metavar="CMD",
                       help="the test command G3 runs at finish, with the held-out bundle if there is one "
                            "(refused if it contains a credential)")
    start.add_argument("--test-timeout", type=float, default=120.0, metavar="S")
    start.add_argument("--allowed-prefix", action="append", default=[],
                       help="directory prefix or exact file path G3 takes from the head "
                            "(repeatable; default: [verify] or src/)")
    start.add_argument("--no-dashboard", action="store_true",
                       help="do not start or open the web dashboard")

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
    spawn.add_argument("--allow-provider-env", action="store_true",
                       help="explicitly allow --command-json to receive the worker harness's credentials")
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
    collect.add_argument("role", nargs="?", metavar="ROLE")
    collect.add_argument("--any", action="store_true",
                         help="wait for the first active worker to finish or hit a limit")
    collect.add_argument("--timeout", type=float,
                         help="with --any: return outcome timeout after this many seconds")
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
    resolve.add_argument("--why", help="why this row is done (required; recorded in the ledger)")
    resolve.add_argument("--evidence", help="what supports it: a path, commit, or note (text only; never run)")
    resolve.add_argument("--amend", action="store_true",
                         help="record an explicit amendment when updating an already-resolved item")

    supersede = add("supersede", cmd_supersede, "retire a replaced worker's claims after its revision is approved")
    supersede.add_argument("role", metavar="ROLE")
    supersede.add_argument("--by", required=True, metavar="REVISION", help="the approved revision role")
    supersede.add_argument("--why", required=True, metavar="REASON", help="why the claims are superseded")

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
    status.add_argument("--render-tui", action=argparse.BooleanOptionalAction,
                        help="with --watch, use the animated TUI (default in a terminal)")
    status.add_argument("--write-resume", action="store_true")
    status.add_argument("--full", action="store_true", help="print full text without the default caps")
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
    doctor.add_argument("--fix-permissions", action="store_true",
                        help="remove group and other access from the ledger directory and a legacy .squad "
                             "beside it (never done unless asked; repeating it changes nothing)")

    audit = add("audit", cmd_audit, "report evidence gaps across every mission (read-only)", mission="none")
    audit.add_argument("--as-of", help="ISO-8601 time to judge staleness against (default: now; echoed back)")
    audit.add_argument("--stale-after-hours", type=float, default=DEFAULT_STALE_HOURS)
    audit.add_argument("--abandoned-after-hours", type=float, default=DEFAULT_ABANDONED_HOURS)
    audit.add_argument("--random-key", action="store_true", help="pseudonymize identifiers with a fresh random HMAC key for this report")
    audit.add_argument("--fail-on-findings", action="store_true", help="exit 1 when any finding is reported, unreadable or damaged events included")

    install = add("install-skills", cmd_install_skills, "link the skill into each agent CLI", mission="none",
                  squad="lenient")
    install.add_argument("--home", help="home directory to install into (default: yours)")
    install.add_argument("--targets", help=f"comma-separated subset of {','.join(SKILL_DIRS)}")
    install.add_argument("--dry-run", action="store_true", help="show what would be linked; change nothing")

    watch = add("watch", cmd_watch, "show a live dashboard", mission="given", squad="lenient")
    watch.add_argument("--interval", type=float, default=1.0)
    watch.add_argument("--once", action="store_true")
    watch.add_argument("--web", action="store_true", help="serve a local dashboard with swarm launch controls")
    watch.add_argument("--auto", action="store_true", help=argparse.SUPPRESS)
    watch.add_argument("--lock-held", action="store_true", help=argparse.SUPPRESS)
    watch.add_argument("--render-tui", action=argparse.BooleanOptionalAction,
                       help="interactive dashboard (default in a terminal). Use Up/Down to select a worker and Enter for logs")

    move = add("move-ledger", cmd_move_ledger, "move the ledger into the central folder", mission="none",
               squad="lenient")
    move.add_argument("--to", metavar="ROOT", help="central ledger root directory (also saved as ledger_root)")
    move.add_argument("--dry-run", action="store_true", help="check and report what would move; change nothing")

    scrub = add("scrub", cmd_scrub, None, mission="none", squad="lenient")
    scrub.add_argument("--file")
    scrub.add_argument("--text")
    scrub.add_argument("--out")
    return parser


def _prepare(args: argparse.Namespace) -> None:
    """Fill in ``--squad-dir`` (the nearest ``.agent-swarm``) and ``--mission-id`` (``.agent-swarm/current``)."""
    watching = args.squad_policy == "lenient" or (args.squad_policy == "status" and args.watch)
    args.squad_dir_explicit = args.squad_dir is not None
    args.squad_link = None
    args.project_dir = None
    if args.squad_dir is None:
        found, local = _search_squad_dir(None)
        if found is not None:
            args.squad_dir = str(found)
            args.project_dir = str(found.parent.resolve())
        elif args.squad_policy == "create":
            _refuse_if_before_move_exists(local)
            args.project_dir = str(local.parent.resolve())
            ledger_root = read_ledger_root()
            if ledger_root is not None:
                args.squad_dir = str(_central_ledger_path(ledger_root, local.parent))
                args.squad_link = str(local)
            else:
                args.squad_dir = str(local)
        elif watching:  # watch looks where start will create it
            args.project_dir = str(local.parent.resolve())
            ledger_root = read_ledger_root()
            if ledger_root is not None:
                args.squad_dir = str(_central_ledger_path(ledger_root, local.parent))
                args.squad_link = str(local)
            else:
                args.squad_dir = str(local)
        else:
            raise ValueError("No .agent-swarm directory here or in any parent directory: run asw start")
    if args.mission_policy in ("current", "status") and args.mission_id is None and not watching:
        args.mission_id = read_current(args.squad_dir)
        if args.mission_id is None:
            raise ValueError(NO_MISSION)


_MOVE_LOCK_WAIT_S = 5.0
_COMMAND_LOCK_WAIT_S = 60.0


def _ledger_lock_dir(args: argparse.Namespace) -> Path:
    """Folder containing ``.agent-swarm`` for locking (never follows a symlink at ``--squad-dir``)."""
    if args.squad_dir is not None:
        squad = Path(os.path.abspath(args.squad_dir))
        owner = None if squad.is_symlink() else _read_repo_owner(squad)
        if owner:
            return Path(owner)
        return squad.parent
    found, local = _search_squad_dir(None)
    return (found if found is not None else local).parent


@contextmanager
def _project_move_lock(directory: Path, *, exclusive: bool, require_lock: bool, wait_s: float):
    """Hold a directory ``flock`` (no lock file, non-inheritable) for the duration of a CLI command."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(directory, flags)
    except OSError as exc:
        if require_lock:
            raise ValueError(f"Cannot lock project directory {directory}: {exc}") from exc
        yield None
        return
    try:
        os.set_inheritable(fd, False)
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        deadline = time.monotonic() + max(0.0, wait_s)
        delay = 0.01
        while True:
            try:
                fcntl.flock(fd, mode | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if exclusive:
                        raise ValueError(
                            f"Cannot move ledger in {directory}: another asw command holds the project lock. "
                            "Wait for running asw commands to finish and close this project's dashboard or watcher, "
                            "then rerun `asw move-ledger`."
                        ) from None
                    raise ValueError(
                        f"Timed out waiting for a running `asw move-ledger` on {directory}. "
                        "Wait for the move to finish and rerun the command."
                    ) from None
                time.sleep(min(delay, remaining))
                delay = min(delay * 1.5, 0.05)
            except OSError as exc:
                if require_lock:
                    raise ValueError(f"Cannot lock project directory {directory}: {exc}") from exc
                yield None
                return
        yield fd
    finally:
        os.close(fd)


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    try:
        if args.command in ("install-skills", "scrub"):
            _prepare(args)
            return args.handler(args)
        is_move = args.command == "move-ledger"
        exclusive = is_move and not args.dry_run
        wait_s = _MOVE_LOCK_WAIT_S if exclusive else _COMMAND_LOCK_WAIT_S
        lock_dir = _ledger_lock_dir(args)
        with _project_move_lock(lock_dir, exclusive=exclusive, require_lock=is_move, wait_s=wait_s):
            _prepare(args)
            return args.handler(args)
    except (BudgetExceededError, PremiseStopError) as exc:
        _emit({"ok": False, "error": type(exc).__name__, "message": redact_text(str(exc))})
        return EXIT_GATE_BLOCKED
    except (ValueError, OSError, RuntimeError, sqlite3.Error, KeyError, TypeError) as exc:
        _emit({"ok": False, "error": type(exc).__name__, "message": redact_text(str(exc))})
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


def build_launch_plan(
    prompt: str | None,
    lead: str | None,
    squad_dir: str | None,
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
    session = runtime["herdr_session"]
    squad_path = str((cwd / squad_dir).resolve() if squad_dir else default_squad_dir(cwd))
    # The watch command may not inherit this environment, so name the interpreter that has asw installed.
    watch_argv = [
        resources.stable_path(sys.executable),
        "-P",
        "-m",
        "asw.cli",
        "watch",
        "--render-tui",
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
                {"claude": "anthropic", "codex": "openai", "agy": "google", "pi": "pi"}[lead],
            )
        if not isinstance(models.get(canonical_provider(family), {}), dict):
            raise ValueError(f"[roles.lead.models.{family}] must be a table")
        _, model, effort = resolve_role_model("lead", family, config=config)
        lead_argv.extend(model_effort_flags(lead, model, effort))
    if lead == "agy":
        lead_argv.append("-i")
    lead_argv.append(first_message)

    plan: dict[str, Any] = {
        "session": session,
        "lead": lead,
        "prompt": prompt,
        "cwd": str(cwd),
        "watch_argv": watch_argv,
        "lead_argv": lead_argv,
        "steps": [{"id": "lead", "argv": lead_argv, "exec": True}],
    }
    return plan


def _execute_plan(plan: dict[str, Any]) -> int:
    watch_argv = plan["watch_argv"]
    hint = ["asw", *watch_argv[4:]] if shutil.which("asw") else watch_argv
    print(shlex.join(hint), file=sys.stderr)
    argv = plan["steps"][-1]["argv"]
    sys.stdout.flush()
    sys.stderr.flush()
    os.execvp(argv[0], argv)  # replaces this process
    return EXIT_OK


def agent_swarm_main(argv: list[str] | None = None) -> int:
    parser = _Parser(prog="agent-swarm", description="Start a lead agent for an agent-swarm mission")
    parser.add_argument("--version", action="version", version=f"%(prog)s {resources.package_version()}")
    parser.add_argument("prompt", nargs="?")
    parser.add_argument("--lead", help="lead executable")
    parser.add_argument("--squad-dir", help="default: the nearest .agent-swarm, else one at the repository top")
    parser.add_argument("--dry-run", action="store_true", help="print the launch plan; change nothing")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    try:
        plan = build_launch_plan(args.prompt, args.lead, args.squad_dir, Path.cwd())
        if args.dry_run:
            _emit(plan)
            return EXIT_OK
        return _execute_plan(plan)
    except (ValueError, OSError, EOFError) as exc:
        _emit({"ok": False, "error": type(exc).__name__, "message": redact_text(str(exc))})
        return EXIT_ERROR
    except KeyboardInterrupt:
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
