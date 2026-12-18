"""``herdr-core`` client for worker terminals (stdlib only).

Every call goes through ``runner`` (``subprocess.run`` by default), so callers can
test command construction without a Herdr server. Terminals are always addressed by
``address`` and never by an empty value: ``herdr-core kill`` with no terminal can pick
the caller's own.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable, Mapping

from .policy import herdr_helper_env

BINARY = "herdr-core"
CALL_TIMEOUT_S = 30.0
SETTLE_TIMEOUT_S = 5

Runner = Callable[..., Any]
# Looked up at call time, so tests can replace it even when the call goes through the CLI.
_RUNNER: Runner = subprocess.run

_ADDRESS = re.compile(r"(?:[A-Za-z0-9][A-Za-z0-9_.-]*/)?t[0-9a-z]+")
_EXIT_KINDS = {3: "not_found", 11: "finished"}


class HerdrError(RuntimeError):
    def __init__(self, message: str, kind: str | None = None) -> None:
        super().__init__(message)
        self.kind = kind


def is_herdr_core_available(env: Mapping[str, str] | None = None) -> bool:
    env = os.environ if env is None else env
    return bool(env.get("HC_TERMINAL_SOCKET")) and shutil.which(BINARY) is not None


def sanitize_terminal_name(mission_id: str, role: str, spawn_token: str = "") -> str:
    """A valid ``--name``; the digest keeps truncated or folded names distinct.

    Live names are unique in herdr-core, so each attempt passes its own ``spawn_token``:
    a retry must not fail because an earlier terminal is still up.
    """
    digest = hashlib.sha256(f"{mission_id}\0{role}\0{spawn_token}".encode("utf-8")).hexdigest()[:6]
    slug = re.sub(r"[^a-z0-9_-]+", "-", f"{mission_id}-{role}".lower()).strip("-_")
    # "asw-" also keeps a name from looking like a terminal address such as "t14".
    return f"asw-{slug[:32 - 11].rstrip('-_')}-{digest}"


def _address(terminal_id: Any) -> str:
    if not isinstance(terminal_id, str) or not _ADDRESS.fullmatch(terminal_id):
        raise ValueError(f"Not a herdr-core terminal address: {terminal_id!r}")
    return terminal_id


def _invoke(args: list[str], runner: Runner | None, timeout_s: float = CALL_TIMEOUT_S) -> Any:
    try:
        return (runner or _RUNNER)(
            [BINARY, *args],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env=herdr_helper_env(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise HerdrError(f"herdr-core {args[0]} failed: {exc}") from exc


def _failure(command: str, done: Any) -> HerdrError:
    kind, message = None, (done.stderr or done.stdout or "").strip()
    try:
        error = json.loads(done.stderr)["error"]
        kind, message = error.get("kind"), error.get("message", message)
    except (ValueError, KeyError, TypeError, AttributeError):
        pass
    kind = kind or _EXIT_KINDS.get(done.returncode)
    return HerdrError(f"herdr-core {command} exited {done.returncode}: {message}", kind)


def _json(command: str, done: Any) -> Any:
    try:
        return json.loads(done.stdout)
    except (ValueError, TypeError) as exc:
        raise HerdrError(f"herdr-core {command} printed no JSON") from exc


def _call(args: list[str], runner: Runner | None) -> Any:
    done = _invoke(args, runner)
    if done.returncode != 0:
        raise _failure(args[0], done)
    return _json(args[0], done)


def _terminal_object(data: Any) -> dict[str, Any]:
    if isinstance(data, dict):
        for key in ("terminal", "result"):
            if isinstance(data.get(key), dict):
                return data[key]
        return data
    raise HerdrError("herdr-core returned an unexpected shape")


def _terminal_id(terminal: Mapping[str, Any]) -> Any:
    return terminal.get("address") or terminal.get("terminal_id") or terminal.get("id")


def get_terminal(terminal_id: str, *, runner: Runner | None = None) -> dict[str, Any] | None:
    """The full record (labels, pid), or None once the terminal is gone."""
    try:
        return _terminal_object(_call(["get", _address(terminal_id), "--json"], runner))
    except HerdrError as exc:
        if exc.kind == "not_found":
            return None
        raise


def run_worker_terminal(
    argv: list[str],
    *,
    cwd: Path,
    mission_id: str,
    role: str,
    spawn_token: str,
    auto_rm: bool = True,
    runner: Runner | None = None,
) -> dict[str, Any]:
    """Start ``argv`` in a background terminal.

    The terminal gets the login session's environment, not the caller's.
    """
    if not argv:
        raise ValueError("argv must not be empty")
    labels = launch_labels(mission_id, role, spawn_token)
    args = ["run", "--bg", *(["--rm"] if auto_rm else []), "--json",
            "--name", sanitize_terminal_name(mission_id, role, spawn_token), "--cwd", str(Path(cwd).resolve())]
    for key, value in labels.items():
        args += ["--label", f"{key}={value}"]
    raw = _call([*args, "--", *argv], runner)
    terminal = _terminal_object(raw)
    terminal_id = _terminal_id(terminal)
    if not isinstance(terminal_id, str) or not _ADDRESS.fullmatch(terminal_id):
        raise HerdrError(f"herdr-core run returned no terminal address: {terminal_id!r}")
    pid = terminal.get("pid")
    if pid is None:  # ``run`` prints a short record without it; the address may already be someone else's
        try:
            found = get_terminal(terminal_id, runner=runner)
        except HerdrError:
            found = None  # the terminal runs; an unknown pid must not fail the launch
        if found is not None and _labels_match(found, labels):
            pid = found.get("pid")
    return {"terminal_id": terminal_id, "pid": pid if isinstance(pid, int) and pid > 0 else None, "raw": raw}


def _labels_match(terminal: Mapping[str, Any], expected: Mapping[str, str]) -> bool:
    found = terminal.get("labels")
    return isinstance(found, dict) and all(key in found and found[key] == value for key, value in expected.items())


def list_mission_terminals(
    mission_id: str, *, include_finished: bool = False, runner: Runner | None = None
) -> list[dict[str, Any]]:
    """Terminals labelled with the mission. Raises rather than report none on bad output.

    ``ls`` filters by label but its rows omit labels and pid, so each row is looked up.
    """
    args = ["ls", "--json", *(["--all"] if include_finished else []), "--label", f"asw.mission={mission_id}"]
    data = _call(args, runner)
    rows = data.get("terminals") if isinstance(data, dict) else data
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise HerdrError("herdr-core ls returned an unexpected shape")
    terminals = []
    for row in rows:
        if "labels" not in row:
            full = get_terminal(_terminal_id(row), runner=runner)
            if full is None:  # gone since the listing
                continue
            row = full
        labels = row.get("labels") or {}
        if not isinstance(labels, dict) or labels.get("asw.mission") != mission_id:
            continue  # the address was reused by another mission's terminal
        status = row.get("status")
        state = row.get("state")
        terminals.append(
            {
                "terminal_id": _terminal_id(row),
                "role": labels.get("asw.role") or row.get("name") or str(_terminal_id(row)),
                "token": labels.get("asw.token"),
                "status": (status.get("state") if isinstance(status, dict) else status) or state,
                "pid": row.get("pid"),
                "live": state != "finished",  # an unknown state counts as live
            }
        )
    return terminals


def working_mission_roles(mission_id: str, *, runner: Runner | None = None) -> list[str]:
    """Roles with a live terminal, whatever status word the program reports."""
    return sorted({t["role"] for t in list_mission_terminals(mission_id, runner=runner) if t["live"]})


def wait_terminal(terminal_id: str, *, timeout_s: int = 180, runner: Runner | None = None) -> dict[str, Any]:
    """One ``herdr-core wait``. It may return before the program exits; check ``reason``.

    A terminal that is already gone (``--rm``) gives ``reason="not_found"``.
    """
    seconds = max(1, math.ceil(timeout_s))
    done = _invoke(["wait", _address(terminal_id), "--timeout", str(seconds), "--json"], runner, seconds + 30)
    # The exit code can be the waited program's own, so a wait result on stdout wins.
    try:
        data = json.loads(done.stdout)
    except (ValueError, TypeError):
        data = None
    if isinstance(data, dict) and "reason" in data:
        return data
    error = _failure("wait", done)
    if error.kind == "not_found":
        return {"terminal": terminal_id, "ended": True, "reason": "not_found", "exit_code": None}
    raise error


def read_terminal(
    terminal_id: str, *, lines: int = 80, runner: Runner | None = None, labels: Mapping[str, str] | None = None
) -> str:
    """The screen plus ``lines`` of history. Worker output: treat it as untrusted.

    With ``labels`` the terminal must still carry all of them, or the address was reused.
    """
    terminal_id = _address(terminal_id)
    if labels is not None:
        terminal = get_terminal(terminal_id, runner=runner)
        if terminal is None or not _labels_match(terminal, labels):
            raise HerdrError(f"herdr-core terminal {terminal_id} is not this launch's terminal", kind="not_found")
    data = _call(["read", terminal_id, "--lines", str(int(lines)), "--json"], runner)
    text = data.get("text") if isinstance(data, dict) else None
    if not isinstance(text, str):
        raise HerdrError("herdr-core read returned no text")
    return text


def label_terminal(
    terminal_id: str, labels: Mapping[str, str], *, runner: Runner | None = None
) -> dict[str, Any]:
    if not labels or any(not key or "=" in key or key.startswith("-") for key in labels):
        raise ValueError(f"Invalid labels: {dict(labels)!r}")
    pairs = [f"{key}={value}" for key, value in labels.items()]
    return _terminal_object(_call(["label", _address(terminal_id), *pairs, "--json"], runner))


def launch_labels(mission_id: str, role: str, spawn_token: str) -> dict[str, str]:
    """The labels that tie a terminal to one launch. An address alone does not: herdr may give it out again."""
    return {"asw.mission": mission_id, "asw.role": role, "asw.token": spawn_token}


LAUNCH_LABEL_KEYS = ("asw.mission", "asw.role", "asw.token")


def _require_launch_labels(labels: Mapping[str, str] | None) -> Mapping[str, str]:
    if not isinstance(labels, Mapping) or any(
        not isinstance(labels.get(key), str) or not labels.get(key) for key in LAUNCH_LABEL_KEYS
    ):
        raise ValueError(f"Terminal cleanup needs mission, role and token labels: {labels!r}")
    return labels


def _ownership(terminal_id: str, labels: Mapping[str, str], runner: Runner | None) -> str:
    """``ours``, ``gone`` or ``other`` as the terminal looks right now."""
    terminal = get_terminal(terminal_id, runner=runner)
    if terminal is None:
        return "gone"
    if not _labels_match(terminal, labels):
        return "other"
    return "ours"


def kill_and_remove_terminal(
    terminal_id: str, *, labels: Mapping[str, str] | None = None, runner: Runner | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """End the program and discard the terminal. Already ended or removed is success, so it can be repeated.

    ``labels`` must hold the launch's mission, role and token; the terminal is looked up before every
    kill and rm and left alone unless it still carries all of them. The caller's own terminal is never touched.
    """
    terminal_id = _address(terminal_id)
    env = os.environ if env is None else env
    report: dict[str, Any] = {"terminal_id": terminal_id, "killed": False, "removed": False}
    if terminal_id == env.get("HC_TERMINAL_ID"):
        return {**report, "skipped": "own terminal"}
    labels = _require_launch_labels(labels)
    ownership = _ownership(terminal_id, labels, runner)
    if ownership == "gone":
        return {**report, "skipped": "already removed"}
    if ownership == "other":
        return {**report, "skipped": "not this launch's terminal"}

    try:
        result = _call(["kill", terminal_id, "--json"], runner)
    except HerdrError as exc:
        if exc.kind not in ("not_found", "finished"):
            raise
        # Killing a live ``--rm`` terminal reports not_found "t7 was removed".
        if exc.kind == "not_found" and "was removed" in str(exc):
            return {**report, "killed": True, "removed": True}
    else:
        report["killed"] = True
        if isinstance(result, dict) and _terminal_object(result).get("state") == "live":
            wait_terminal(terminal_id, timeout_s=SETTLE_TIMEOUT_S, runner=runner)

    for attempt in (1, 2):
        ownership = _ownership(terminal_id, labels, runner)
        if ownership == "gone":
            report["removed"] = True
            break
        if ownership == "other":
            return {**report, "skipped": "not this launch's terminal"}
        try:
            _call(["rm", terminal_id, "--json"], runner)
        except HerdrError as exc:
            if exc.kind == "not_found":
                break
            if attempt == 2:
                raise
            wait_terminal(terminal_id, timeout_s=SETTLE_TIMEOUT_S, runner=runner)
        else:
            report["removed"] = True
            break
    return report
