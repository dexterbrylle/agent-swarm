"""Dashboard mutations and launch-option discovery for the loopback server."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Mapping

from asw import cli, resources, spawn
from asw.policy import build_worker_policy
from asw.redact import redact_text, refuse_secret
from asw.store import validate_mission_id, validate_role

_LEAD_PROVIDERS = {"claude": "anthropic", "codex": "openai", "agy": "google", "pi": "pi"}
_BUDGET_KEYS = ("max_spawns", "max_usd", "max_tokens", "max_waves", "wall_timeout_s")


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


def lead_options(root: Path | str) -> list[dict]:
    """The four lead harnesses with what this machine can run headless with a tool allowlist."""
    config = _config_for(Path(root))
    roles = config.get("roles", {})
    lead_role = roles.get("lead", {}) if isinstance(roles, dict) and isinstance(roles.get("lead"), dict) else {}
    options = []
    for harness in cli.LEADS:
        provider = _LEAD_PROVIDERS[harness]
        model, effort = None, lead_role.get("effort")
        try:
            provider, model, effort = cli.resolve_role_model("lead", provider, config=config)
        except (ValueError, KeyError, TypeError):
            pass
        installed = bool(shutil.which(harness))
        if not installed:
            available, reason = False, f"{harness} is not installed."
        elif harness == "codex":
            available, reason = False, "Codex's sandbox denies network to child processes, so it cannot spawn workers."
        elif harness == "agy":
            available, reason = False, "agy has no headless tool allowlist flag."
        else:
            available, reason = True, ""
        options.append({
            "harness": harness,
            "provider": provider,
            "model": model or "",
            "effort": effort or "",
            "installed": installed,
            "available": available,
            "reason": reason,
        })
    return options


def _command(root: Path, mission: str, command: str, *args: str) -> list[str]:
    return [sys.executable, "-m", "asw.cli", command, "--squad-dir", str(root), "--mission-id", mission, *args]


def _run(argv: list[str], timeout: float = 60) -> None:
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
        out, _err = proc.communicate(timeout=timeout)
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
    if proc.returncode:
        try:
            reason = json.loads(out)["message"]
        except (KeyError, ValueError, TypeError):
            reason = f"asw {label} failed. Check asw status and asw doctor."
        raise ValueError(redact_text(str(reason)))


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


def _launch_wave(root: Path, data: Mapping[str, Any]) -> dict:
    base = project_dir(root)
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
        checks.extend(["--check", json.dumps({"id": role, "item": task})])
    writing = any(w["write"] for w in workers)
    if writing and cli.git_toplevel(base) is None:
        raise ValueError("Run the dashboard in a Git repository to use write access.")
    mission = f"web-{cli.mission_slug(objective) or 'mission'}-{secrets.token_hex(4)}"
    validate_mission_id(mission)
    start_args = ["--done=" + done, "--playbook", "implement" if writing else "investigate", *checks]
    if test is not None:
        start_args += ["--test", test]
    for path in held_out:
        start_args += ["--held-out", path]
    start_args += budget_flags
    start_args += ["--", objective]
    _run(_command(root, mission, "start", *start_args))
    errors, launched = [], 0
    for role, args in commands:
        try:
            _run(_command(root, mission, "spawn", *args))
            launched += 1
            # Collectors survive closing the page or stopping the dashboard.
            collector = subprocess.Popen(
                _command(root, mission, "collect", role), cwd=base, start_new_session=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            threading.Thread(target=collector.wait, daemon=True).start()
        except (ValueError, OSError) as exc:
            errors.append(f"{role}: {redact_text(str(exc))}")
    if not launched:
        try:
            _run(_command(root, mission, "reap", "--abort", "--reason", "Every worker failed to start."))
        except (ValueError, OSError) as exc:
            raise ActionError(
                f"Every worker failed to start, and rollback failed: {redact_text(str(exc))}",
                status=400, errors=errors,
            ) from exc
        raise ActionError("Every worker failed to start.", status=400, errors=errors)
    return {"mission": mission, "errors": errors}


def launch(root: Path | str, data: dict) -> dict:
    """Validate the entire team before start. Pass only explicit native CLI options."""
    if not isinstance(data, Mapping):
        raise ValueError("Invalid launch plan.")
    mode = data.get("mode", "wave")
    if mode == "wave":
        return _launch_wave(Path(root), data)
    if mode == "lead":
        raise ValueError("Lead launch is not implemented.")
    raise ValueError("Unknown launch mode.")


def _start_action(root: Path, data: dict) -> tuple[int, dict]:
    try:
        return 201, launch(root, data)
    except ActionError as exc:
        return exc.status, exc.body
    except (ValueError, OSError, RuntimeError, KeyError, TypeError, AttributeError) as exc:
        return 400, {"error": redact_text(str(exc))}


ACTIONS: dict[str, Callable[[Path, dict], tuple[int, dict]]] = {
    "/api/start": _start_action,
}
