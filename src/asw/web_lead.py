"""Lead-mode launch, process ownership, collector recovery, and strict command guard."""

from __future__ import annotations

import json
import os
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Callable, Mapping

from asw import cli, resources, spawn
from asw.fsutil import open_private_exclusive, private_mkdir, write_private_text
from asw.logfilter import start_filtered
from asw.policy import env_policy_from_config, worker_env
from asw.redact import redact_text, sensitive_env_values
from asw.resources import safe_python_env, stable_path
from asw.store import DB_NAME, utc_now, validate_mission_id

LEAD_PROVIDERS = {"claude": "anthropic", "codex": "openai", "agy": "google", "pi": "pi"}
_BUDGET_KEYS = ("max_spawns", "max_usd", "max_tokens", "max_waves", "wall_timeout_s")

_ASW_WRAPPER_BOOT = (
    "import sys; sys.path.append(sys.argv[1]); "
    "from asw.cli import main; raise SystemExit(main(sys.argv[2:]))"
)

_LEAD_HOOK = '''import json
import shlex
import sys
from pathlib import Path

POLICY_PATH = Path(__file__).with_name("policy.json")


def reject(reason):
    sys.stderr.write(reason + "\\n")
    raise SystemExit(2)


def main():
    policy = json.loads(POLICY_PATH.read_text(encoding="utf-8"))
    sys.path.insert(0, policy["package_parent"])
    from asw.web_lead import check_lead_command

    event = json.loads(sys.stdin.read())
    if not isinstance(event, dict):
        reject("Invalid tool event")
    tool = event.get("tool_name")
    if not isinstance(tool, str) or tool not in policy["allowed_tools"]:
        reject("Tool blocked by lead policy")
    if tool.casefold() == "bash":
        tool_input = event.get("tool_input")
        command = tool_input.get("command") if isinstance(tool_input, dict) else None
        allowed, reason = check_lead_command(
            command, policy["mission"], policy["squad_dir"], policy.get("project_dir")
        )
        if not allowed:
            reject(reason or "Bash command blocked by lead policy")
        wrapper_path = policy.get("wrapper_path")
        if isinstance(wrapper_path, str) and wrapper_path:
            rest = command.lstrip()[3:]
            updated = dict(tool_input)
            updated["command"] = shlex.quote(wrapper_path) + rest
            sys.stdout.write(json.dumps({
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "allow",
                    "updatedInput": updated,
                }
            }))


try:
    main()
except SystemExit:
    raise
except BaseException as exc:
    reject(f"lead hook error: {type(exc).__name__}")
'''

_LEAD_PI_GUARD = """import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";

const hook = fileURLToPath(new URL("./pre_tool_use.py", import.meta.url));

export default function (pi) {
  pi.on("tool_call", (event) => {
    try {
      const result = spawnSync(python, ["-I", hook], {
        input: JSON.stringify({ tool_name: String(event.toolName).toLowerCase(), tool_input: event.input }),
        encoding: "utf8",
        timeout: 2000,
      });
      if (result.status === 0) {
        if (String(event.toolName).toLowerCase() === "bash" && result.stdout?.trim()) {
          const parsed = JSON.parse(result.stdout);
          const nextCmd = parsed?.hookSpecificOutput?.updatedInput?.command;
          if (typeof nextCmd === "string" && event.input && typeof event.input === "object") {
            event.input.command = nextCmd;
          }
        }
        return;
      }
      return { block: true, reason: result.stderr?.trim() || "Lead policy check failed" };
    } catch {
      return { block: true, reason: "Lead policy check failed" };
    }
  });
}
"""

# Exact option allowlists for the lead's asw shell guard. Abbreviated options are rejected.
_COMMAND_RULES: dict[str, tuple[frozenset[str], frozenset[str], tuple[int, ...]]] = {
    "spawn": (
        frozenset({
            "--squad-dir", "--mission-id", "--slice-file", "--domain", "--from",
            "--provider", "--model", "--effort", "--role-profile", "--reviewing",
            "--dispatch", "--slot-index", "--pace", "--wall-timeout",
        }),
        frozenset({"--write"}),
        (1, 2),
    ),
    "collect": (
        frozenset({
            "--squad-dir", "--mission-id", "--wall-timeout", "--stall",
            "--poll-interval", "--fail", "--timeout",
        }),
        frozenset({"--no-block", "--any"}),
        (0, 1),
    ),
    "status": (
        frozenset({"--squad-dir", "--mission-id", "--spill-dir"}),
        frozenset({"--events", "--write-resume", "--inline-caps", "--full"}),
        (0,),
    ),
    "decide": (
        frozenset({
            "--squad-dir", "--mission-id", "--role", "--what", "--why", "--evidence", "--result",
        }),
        frozenset(),
        (0,),
    ),
    "resolve": (
        frozenset({"--squad-dir", "--mission-id", "--role", "--why", "--evidence"}),
        frozenset(),
        (1,),
    ),
    "reap": (
        frozenset({"--squad-dir", "--mission-id", "--role", "--reason"}),
        frozenset(),
        (0,),
    ),
}

_UNQUOTED_FORBIDDEN = frozenset(";&|<>()`$\n\r{}*?[]")
_COLLECTORS: dict[tuple[str, str, str, str], tuple[subprocess.Popen[Any], float]] = {}
_COLLECTORS_LOCK = threading.Lock()
_COLLECTOR_RETRY_COOLDOWN_S = 5.0
_START_SPAWN_TIMEOUT = 240.0


def _start_timeout(test: str | None, held_out: list[str]) -> float:
    """``asw start`` with both also runs the test command once, for up to its --test-timeout default."""
    return _START_SPAWN_TIMEOUT + (120.0 if test is not None and held_out else 0.0)


_PROJECT_CONTEXT: ContextVar[Path | None] = ContextVar("asw_web_project", default=None)
_SQUAD_LINK_CONTEXT: ContextVar[Path | None] = ContextVar("asw_web_squad_link", default=None)


@contextmanager
def project_scope(project: Path | None, squad_link: Path | None = None):
    proj_token = _PROJECT_CONTEXT.set(Path(project).resolve()) if project is not None else None
    link_token = _SQUAD_LINK_CONTEXT.set(Path(squad_link)) if squad_link is not None else None
    try:
        yield
    finally:
        if link_token is not None:
            _SQUAD_LINK_CONTEXT.reset(link_token)
        if proj_token is not None:
            _PROJECT_CONTEXT.reset(proj_token)


def _project_dir(root: Path, project: Path | None = None) -> Path:
    if project is not None:
        base = Path(project)
        return cli.git_toplevel(base) or base.resolve()
    scoped = _PROJECT_CONTEXT.get()
    if scoped is not None:
        return cli.git_toplevel(scoped) or scoped.resolve()
    root = Path(root)
    owner = None if root.is_symlink() else cli._read_repo_owner(root)
    base = Path(owner) if owner else root.parent
    return cli.git_toplevel(base) or base.resolve()


def _config_for(root: Path) -> dict[str, Any]:
    base = _project_dir(root)
    local = base / "agentswarm.toml"
    return cli.load_config(local if local.is_file() else resources.default_config_path())


def _default_command(root: Path, mission: str, command: str, *args: str) -> list[str]:
    return [stable_path(sys.executable), "-P", "-m", "asw.cli", command, "--squad-dir", str(root), "--mission-id", mission, *args]


def start_args(
    done: str,
    playbook: str,
    checks: list[str],
    test: str | None,
    held_out: list[str],
    budget_flags: list[str],
    objective: str,
    *,
    allowed_prefixes: list[str] | None = None,
) -> list[str]:
    """Build common ``asw start`` arguments."""
    args = [f"--done={done}", "--playbook", playbook, *checks]
    if test is not None:
        args.append(f"--test={test}")
    for path in held_out:
        args.append(f"--held-out={path}")
    for prefix in allowed_prefixes or ():
        args.append(f"--allowed-prefix={prefix}")
    args.extend(budget_flags)
    args.extend(["--", objective])
    return args


def _tokenize_simple_command(command: str) -> tuple[list[str] | None, str]:
    """Tokenize one simple POSIX command, refusing operators, expansions, and unclosed quotes."""
    if not isinstance(command, str):
        return None, "Command must be a string."
    if "\0" in command:
        return None, "Command must not contain NUL bytes."
    stripped = command.strip()
    if not stripped:
        return None, "Command is empty."
    first_raw = stripped.split(None, 1)[0]
    if first_raw != "asw":
        return None, "Only bare `asw` commands are allowed."

    tokens: list[str] = []
    buf: list[str] = []
    in_word = False
    state = "normal"
    i = 0
    length = len(stripped)
    while i < length:
        ch = stripped[i]
        if state == "normal":
            if ch in (" ", "\t"):
                if in_word:
                    tokens.append("".join(buf))
                    buf.clear()
                    in_word = False
            elif ch == "'":
                state = "single"
                in_word = True
            elif ch == '"':
                state = "double"
                in_word = True
            elif ch == "\\":
                if i + 1 >= length:
                    return None, "Trailing backslash is not allowed."
                nxt = stripped[i + 1]
                if nxt in ("\n", "\r"):
                    return None, "Line continuations are not allowed."
                buf.append(nxt)
                in_word = True
                i += 1
            elif ch in _UNQUOTED_FORBIDDEN:
                return None, "Shell operators, newlines, globs, and expansions are not allowed."
            elif ch == "#" and not in_word:
                return None, "Shell comments are not allowed."
            elif ch == "~" and not in_word:
                return None, "Tilde expansion is not allowed."
            else:
                buf.append(ch)
                in_word = True
        elif state == "single":
            if ch == "'":
                state = "normal"
            else:
                buf.append(ch)
        else:  # double quotes
            if ch == '"':
                state = "normal"
            elif ch == "\\":
                if i + 1 >= length:
                    return None, "Trailing backslash in double quotes is not allowed."
                nxt = stripped[i + 1]
                if nxt in ("\n", "\r"):
                    return None, "Line continuations are not allowed."
                if nxt in ('"', "\\", "$", "`"):
                    buf.append(nxt)
                else:
                    buf.append("\\")
                    buf.append(nxt)
                i += 1
            elif ch in ("$", "`"):
                return None, "Variable or command expansion inside double quotes is not allowed."
            else:
                buf.append(ch)
        i += 1

    if state != "normal":
        return None, "Unclosed quote in command."
    if in_word:
        tokens.append("".join(buf))
    return tokens, ""


def _resolve_dir(raw: str, base: str | None) -> Path:
    path = Path(raw)
    if not path.is_absolute() and base:
        path = Path(base) / path
    return path.resolve()


def check_lead_command(
    command: Any,
    mission: str,
    squad_dir: str,
    project_dir: str | None = None,
) -> tuple[bool, str]:
    """Allow only one simple ``asw`` command scoped to ``mission`` and ``squad_dir``."""
    tokens, err = _tokenize_simple_command(command)
    if tokens is None:
        return False, err
    if len(tokens) < 2 or tokens[0] != "asw":
        return False, "Only bare `asw` commands with a subcommand are allowed."
    subcommand = tokens[1]
    rule = _COMMAND_RULES.get(subcommand)
    if rule is None:
        return False, f"Subcommand `asw {subcommand}` is not allowed for the lead."

    value_opts, flag_opts, pos_counts = rule
    expected_squad = Path(squad_dir).resolve()
    mission_ids: list[str] = []
    roles: list[str] = []
    results: list[str] = []
    positionals: list[str] = []
    used_flags: set[str] = set()
    used_opts: set[str] = set()

    i = 2
    end_opts = False
    while i < len(tokens):
        tok = tokens[i]
        if not end_opts and tok == "--":
            end_opts = True
            i += 1
            continue
        if not end_opts and tok.startswith("-") and tok != "-":
            opt, has_eq, eq_val = tok.partition("=")
            if opt in flag_opts:
                if has_eq:
                    return False, f"Option `{opt}` does not take a value."
                used_flags.add(opt)
                i += 1
                continue
            if opt not in value_opts:
                return False, f"Option `{opt}` is not allowed for `asw {subcommand}`."
            used_opts.add(opt)
            if has_eq:
                val = eq_val
            else:
                if i + 1 >= len(tokens):
                    return False, f"Option `{opt}` requires a value."
                i += 1
                val = tokens[i]
            if opt == "--mission-id":
                mission_ids.append(val)
            elif opt == "--squad-dir":
                try:
                    resolved = _resolve_dir(val, project_dir)
                except (OSError, ValueError):
                    return False, "Invalid `--squad-dir` path."
                if resolved != expected_squad:
                    return False, "`--squad-dir` must match this mission's ledger."
            elif opt == "--role":
                roles.append(val)
            elif opt == "--result":
                results.append(val)
            i += 1
            continue
        positionals.append(tok)
        i += 1

    if not mission_ids or any(mid != mission for mid in mission_ids):
        return False, f"Every lead command must pass `--mission-id {mission}`."
    if len(positionals) not in pos_counts:
        return False, f"Unexpected argument count for `asw {subcommand}`."
    if subcommand == "collect":
        if "--any" in used_flags and (positionals or "--fail" in used_opts or "--no-block" in used_flags):
            return False, "`asw collect --any` cannot be combined with a role, `--fail`, or `--no-block`."
        if "--any" not in used_flags and (len(positionals) != 1 or "--timeout" in used_opts):
            return False, "`asw collect` needs one role unless `--any` is given (and `--timeout` requires `--any`)."
    if subcommand == "reap" and (not roles or any(not r.strip() for r in roles)):
        return False, "`asw reap` requires `--role`."
    if subcommand == "decide" and any(
        r.strip().casefold() in ("aborted", "approved", "changes_requested") for r in results
    ):
        return False, "The lead cannot record approved, changes_requested, or aborted decisions."
    return True, ""


def _write_asw_wrapper(mission_dir: Path) -> Path:
    wrapper_dir = mission_dir / "lead-bin"
    if wrapper_dir.is_symlink():
        raise ValueError(f"Wrapper directory is a symlink: {wrapper_dir}")
    private_mkdir(wrapper_dir)
    package_parent = stable_path(str(Path(__file__).resolve().parents[1]))
    python = stable_path(sys.executable)
    script = (
        "#!/bin/sh\n"
        f"exec {shlex.quote(python)} -I -S -c {shlex.quote(_ASW_WRAPPER_BOOT)} "
        f"{shlex.quote(package_parent)} \"$@\"\n"
    )
    wrapper_path = wrapper_dir / "asw"
    write_private_text(wrapper_path, script, mode=0o700)
    return wrapper_dir


def _write_lead_guard(
    mission_dir: Path,
    harness: str,
    mission: str,
    root: Path,
    base: Path,
) -> Path:
    guard_dir = mission_dir / "lead-guard"
    if guard_dir.is_symlink():
        raise ValueError(f"Lead guard directory is a symlink: {guard_dir}")
    private_mkdir(guard_dir)
    allowed_tools = (
        ["Bash", "Read", "Grep", "Glob"] if harness == "claude"
        else ["bash", "read", "grep", "find", "ls"]
    )
    package_parent = stable_path(str(Path(__file__).resolve().parents[1]))
    policy = {
        "mission": mission,
        "squad_dir": str(root.resolve()),
        "project_dir": str(base.resolve()),
        "package_parent": package_parent,
        "wrapper_path": str((mission_dir / "lead-bin" / "asw").resolve()),
        "allowed_tools": allowed_tools,
    }
    write_private_text(guard_dir / "policy.json", json.dumps(policy, sort_keys=True), mode=0o400)
    hook_path = write_private_text(guard_dir / "pre_tool_use.py", _LEAD_HOOK, mode=0o500)
    python = stable_path(sys.executable)
    if harness == "pi":
        extension = f"const python = {json.dumps(python)};\n\n{_LEAD_PI_GUARD}"
        return write_private_text(guard_dir / "guard.mjs", extension, mode=0o400)
    command = shlex.join((python, "-I", str(hook_path)))
    settings = {"hooks": {"PreToolUse": [{"matcher": "", "hooks": [
        {"type": "command", "command": command},
    ]}]}}
    return write_private_text(guard_dir / "settings.json", json.dumps(settings, sort_keys=True), mode=0o400)


def _read_lead_json(root: Path, mission: str) -> dict[str, Any] | None:
    try:
        with ExitStack() as stack:
            directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            stack.callback(os.close, directory)
            directory = os.open(mission, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            stack.callback(os.close, directory)
            fd = os.open("lead.json", os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 65536:
                return None
            data = os.read(fd, 65536)
    except (OSError, ValueError):
        return None
    try:
        record = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return record if isinstance(record, dict) else None


def _lead_identity(record: dict[str, Any]) -> tuple[int, int, str | None, str | None] | None:
    pid = record.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    pgid = record.get("pgid", pid)
    if isinstance(pgid, bool) or not isinstance(pgid, int) or pgid <= 0:
        pgid = pid
    token = record.get("token") if isinstance(record.get("token"), str) else None
    start = record.get("pid_start")
    start = start if isinstance(start, str) and start else None
    return pid, pgid, start, token


def _lead_running(record: dict[str, Any]) -> bool:
    identity = _lead_identity(record)
    if identity is None:
        return False
    try:
        return spawn.group_ownership(*identity) is spawn.GroupOwnership.OWNED
    except (OSError, ValueError, RuntimeError):
        return False


def _stop_lead(root: Path, mission: str) -> None:
    """Stop the mission's lead process group if ownership is proven.

    Raises ``spawn._UnknownOwner`` when ownership cannot be confirmed and ``RuntimeError``
    if the group survives SIGKILL.
    """
    record = _read_lead_json(root, mission)
    if record is None:
        return
    identity = _lead_identity(record)
    if identity is None:
        return
    pid, pgid, start, token = identity
    if not spawn.owns_group(pid, pgid, start, token):
        return
    spawn.kill_process_group(pgid)
    if spawn.owns_group(pid, pgid, start, token):
        raise RuntimeError(f"Lead process group {pgid} survived SIGKILL.")


def _start_collector(
    root: Path,
    mission: str,
    role: str,
    *,
    command_fn: Callable[..., list[str]] | None = None,
) -> subprocess.Popen[Any]:
    cmd = (command_fn or _default_command)(root, mission, "collect", role)
    collector = subprocess.Popen(
        cmd, cwd=_project_dir(root), env=safe_python_env(), start_new_session=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    threading.Thread(target=collector.wait, daemon=True).start()
    return collector


def ensure_collectors(
    root: Path,
    mission: str,
    state: Any | None = None,
    *,
    command_fn: Callable[..., list[str]] | None = None,
    dedupe: bool = False,
) -> list[str]:
    """Start a collector for every SPAWNING/RUNNING worker in an active mission."""
    root = Path(root)
    if not os.access(root, os.W_OK) or not (root / DB_NAME).is_file() or not os.access(root / DB_NAME, os.W_OK):
        return []
    if state is None:
        from asw.store import LedgerStore

        store = LedgerStore(root)
        events = store.status_events(mission)
        state = cli.mission_state(events)
    if state.status != "ACTIVE":
        return []
    started: list[str] = []
    root_key = str(root.resolve())
    now_mono = time.monotonic()
    for role, worker in state.workers.items():
        if worker.get("state") not in ("SPAWNING", "RUNNING"):
            continue
        details = worker.get("details") if isinstance(worker.get("details"), dict) else {}
        if dedupe and not details.get("pid") and not details.get("terminal_id"):
            continue
        token = details.get("spawn_token") if isinstance(details.get("spawn_token"), str) else ""
        key = (root_key, mission, role, token)
        if dedupe:
            with _COLLECTORS_LOCK:
                existing = _COLLECTORS.get(key)
                if existing is not None:
                    proc, last_ts = existing
                    if proc.poll() is None or (now_mono - last_ts) < _COLLECTOR_RETRY_COOLDOWN_S:
                        continue
                proc = _start_collector(root, mission, role, command_fn=command_fn)
                _COLLECTORS[key] = (proc, now_mono)
                if len(_COLLECTORS) > 256:
                    stale = [k for k, (p, ts) in _COLLECTORS.items()
                             if p.poll() is not None and (now_mono - ts) >= _COLLECTOR_RETRY_COOLDOWN_S]
                    for k in stale:
                        _COLLECTORS.pop(k, None)
        else:
            proc = _start_collector(root, mission, role, command_fn=command_fn)
            with _COLLECTORS_LOCK:
                _COLLECTORS[key] = (proc, now_mono)
        started.append(role)
    return started


def lead_options(root: Path | str) -> list[dict]:
    """The four lead harnesses with what this machine can run headless with a tool allowlist."""
    config = _config_for(Path(root))
    roles = config.get("roles", {})
    lead_role = roles.get("lead", {}) if isinstance(roles, dict) and isinstance(roles.get("lead"), dict) else {}
    options = []
    for harness in cli.LEADS:
        provider = LEAD_PROVIDERS[harness]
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


def _lead_prompt(
    mission: str,
    objective: str,
    done: str,
    playbook: str,
    checks: list[str],
    budget: Mapping[str, Any] | None,
) -> str:
    if playbook not in cli.PLAYBOOKS or Path(playbook).name != playbook:
        raise ValueError(f"Unknown playbook: {playbook}")
    skill_dir = resources.default_skill_dir()
    skill_text = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    playbook_text = (skill_dir / "playbooks" / f"{playbook}.md").read_text(encoding="utf-8")
    lines = [
        f"You are the lead for agent-swarm mission {mission}.",
        "The user confirmed this mission and its limits in the dashboard.",
        "Do not run `asw start` again; the mission is already started and recorded in the ledger.",
        "",
        f"Playbook: {playbook}",
        f"Objective: {objective}",
        f"Done: {done}",
    ]
    if checks:
        lines.append("Checklist:")
        lines.extend(f"- {item}" for item in checks)
    if budget:
        limits = ", ".join(f"{k}={budget[k]}" for k in _BUDGET_KEYS if k in budget)
        if limits:
            lines.append(f"Limits: {limits}")
    lines.extend([
        "",
        "## Bundled Agent Swarm Skill",
        skill_text.strip(),
        "",
        f"## Playbook: {playbook}",
        playbook_text.strip(),
        "",
        "## Dashboard Override Rules (these override the skill and playbook above)",
        "- This mission is already confirmed and started. Do not wait for confirmation and do not run `asw start` or `asw start --amend`.",
        f"- Always pass `--mission-id {mission}` to every `asw` command.",
        "- Never merge, finish, abort, amend, verify, or write a summary page.",
        "- The user approves, replays claims, merges branches, and finishes the mission in the dashboard.",
        "- Only run `asw` subcommands `spawn`, `collect`, `status`, `decide`, `resolve`, and `reap --role`.",
        "- Never run `asw decide` with `--result` `approved`, `changes_requested`, or `aborted`; those decisions belong to the user in the dashboard.",
        "- Do not pass `--command-json`, `--allow-provider-env`, `--config`, `--work-dir`, `--abort`, or a different `--squad-dir`.",
        "- Run `asw collect` again if the shell tool times out while waiting on a worker.",
        "- End your turn once only user approvals remain.",
    ])
    return "\n".join(lines)


def _lead_argv(
    harness: str,
    model: str | None,
    effort: str | None,
    guard_path: Path | None = None,
) -> list[str]:
    model_effort = spawn.model_effort_flags(harness, model or None, effort or None)
    if harness == "claude":
        argv = [
            "claude", "-p", "--output-format", "stream-json", "--verbose",
            *model_effort,
            "--tools", "Bash,Read,Grep,Glob",
            "--allowedTools", "Bash(asw *),Read,Grep,Glob",
            "--permission-mode", "dontAsk",
        ]
        if guard_path is not None:
            argv.extend(["--settings", str(guard_path)])
        argv.extend(["--strict-mcp-config", "--disable-slash-commands"])
        return argv
    if harness == "pi":
        argv = [
            "pi", "-p", "--mode", "json", "--no-session",
            *model_effort,
            "--tools", "bash,read,grep,find,ls",
        ]
        if guard_path is not None:
            argv.extend(["-e", str(guard_path)])
        argv.extend(["--no-extensions", "--no-mcp", "--no-skills", "--no-prompt-templates"])
        return argv
    raise ValueError(f"{harness} cannot run as a headless lead with an explicit tool allowlist.")


def _launch_lead(
    root: Path,
    data: Mapping[str, Any],
    *,
    common: tuple[str, str, str | None, list[str], list[str]],
    field_fn: Callable[[Mapping[str, Any], str], str],
    refuse_secret_fn: Callable[[str, str], Any],
    command_fn: Callable[..., list[str]],
    run_fn: Callable[..., None],
    abort_fn: Callable[[Path, str, str], None],
    start_filtered_fn: Callable[..., Any] = start_filtered,
    allowed_prefixes: list[str] | None = None,
) -> dict:
    base = _project_dir(root)
    objective, done, test, held_out, budget_flags = common
    lead = field_fn(data, "lead")
    if lead not in cli.LEADS:
        raise ValueError(f"Unknown lead harness: {lead}")
    playbook = field_fn(data, "playbook")
    if playbook not in cli.PLAYBOOKS:
        raise ValueError(f"Unknown playbook: {playbook}")
    checks_raw = data.get("checks", [])
    if checks_raw is None:
        checks_raw = []
    if not isinstance(checks_raw, list) or not all(
        isinstance(item, str) and item.strip() and "\0" not in item for item in checks_raw
    ):
        raise ValueError("checks must be a list of non-empty strings.")
    checks = [item.strip() for item in checks_raw]
    for item in checks:
        refuse_secret_fn("A checklist item", item)
    options = {opt["harness"]: opt for opt in lead_options(root)}
    option = options.get(lead)
    if option is None or not option["available"]:
        reason = option["reason"] if option and option.get("reason") else f"{lead} is not available."
        raise ValueError(reason)
    config = _config_for(root)
    env_policy = env_policy_from_config(config)
    model = option.get("model") or None
    effort = option.get("effort") or None
    mission = f"web-{cli.mission_slug(objective) or 'mission'}-{secrets.token_hex(4)}"
    validate_mission_id(mission)
    prompt = _lead_prompt(mission, objective, done, playbook, checks, data.get("budget"))

    s_args = start_args(
        done, playbook, [f"--check={item}" for item in checks], test, held_out, budget_flags, objective,
        allowed_prefixes=allowed_prefixes,
    )
    try:
        run_fn(command_fn(root, mission, "start", *s_args), timeout=_start_timeout(test, held_out))
    except (ValueError, OSError) as exc:
        detail = redact_text(str(exc))
        try:
            abort_fn(root, mission, f"Start failed: {detail}")
        except (ValueError, OSError) as abort_exc:
            raise RuntimeError(
                f"Mission start failed, and rollback failed: {redact_text(str(abort_exc))}"
            ) from abort_exc
        raise RuntimeError(f"Mission start failed: {detail}") from exc

    token = secrets.token_hex(16)
    mission_dir = root / mission
    log_path = mission_dir / "logs" / f"lead-{token}.log"
    lead_json = mission_dir / "lead.json"
    wrote_lead = False
    stdin_path = mission_dir / "briefs" / f"lead-{token}.md"
    stdin_file = None
    try:
        private_mkdir(log_path.parent)
        private_mkdir(stdin_path.parent)
        write_private_text(stdin_path, prompt, mode=0o600)
        wrapper_dir = _write_asw_wrapper(mission_dir)
        guard_path = _write_lead_guard(mission_dir, lead, mission, root, base)
        argv = _lead_argv(lead, model, effort, guard_path)
        stdin_file = open(stdin_path, "rb")
        env = worker_env(lead, env_policy=env_policy)
        env["ASW_SPAWN_TOKEN"] = token
        env["ASW_NO_DASHBOARD"] = "1"
        env["PATH"] = str(wrapper_dir) + os.pathsep + env.get("PATH", os.defpath)

        def record_lead(started: subprocess.Popen[Any]) -> None:
            nonlocal wrote_lead
            info = spawn._process_info(started.pid)
            record = {
                "pid": started.pid,
                "pgid": started.pid,
                "token": token,
                "harness": lead,
                "model": model or "",
                "started_at": utc_now(),
                "pid_start": info[1] if info else None,
            }
            write_private_text(lead_json, json.dumps(record), mode=0o600)
            wrote_lead = True

        log_fd = open_private_exclusive(log_path, 0o600)
        with os.fdopen(log_fd, "wb") as log:
            start_filtered_fn(
                argv, secrets=sensitive_env_values(), popen=subprocess.Popen,
                before_start=record_lead, cwd=base, env=env,
                stdin=stdin_file, stdout=log, start_new_session=True,
            )
    except Exception as exc:
        reason = redact_text(str(exc)) or type(exc).__name__
        if wrote_lead:
            existing = _read_lead_json(root, mission)
            if existing is not None and existing.get("token") == token:
                lead_json.unlink(missing_ok=True)
        try:
            abort_fn(root, mission, f"Lead failed to start: {reason}")
        except (ValueError, OSError) as abort_exc:
            raise RuntimeError(
                f"Lead failed to start, and rollback failed: {redact_text(str(abort_exc))}"
            ) from abort_exc
        raise RuntimeError(f"Lead failed to start: {reason}") from exc
    finally:
        if stdin_file is not None:
            stdin_file.close()
    return {"mission": mission, "errors": []}
