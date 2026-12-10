"""Compile worker policies and assemble bounded mission context."""

from __future__ import annotations

import ast
import hashlib
import json
import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from .resources import default_config_text
from .schema import EnforcementGrade, to_canonical_json

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    tomllib = None


_NATIVE_HARNESSES = {
    "anthropic": "claude",
    "openai": "codex",
    "google": "agy",
    "deepseek": "pi",
}
SUPPORTED_HARNESSES = frozenset({"claude", "codex", "agy", "pi"})
# Whether a harness's headless mode writes to its log while it works. Only for those that do
# can silence mean a stall; a harness that prints once at the end is held to the wall timeout.
HARNESS_STREAMS_OUTPUT: dict[str, bool] = {
    "claude": True,  # --output-format stream-json
    "codex": True,  # exec --json
    "agy": True,  # --output-format stream-json
    "pi": True,  # --mode json
}


def streams_output(harness: str) -> bool:
    """True when ``harness`` streams while it works; read at call time, unknown harnesses stream."""
    return HARNESS_STREAMS_OUTPUT.get(harness, True)


def _grade_for(harness: str, read_only: bool) -> EnforcementGrade:
    """Only Codex isolates with an OS sandbox; hooks and plan mode stop at the CLI."""
    if harness == "codex":
        return EnforcementGrade.OS_SANDBOX
    return EnforcementGrade.HOOK if read_only else EnforcementGrade.ADVISORY


_VENDOR_LABEL = re.compile(
    r"(?<![^\W_])(?:claude|anthropic|opus|sonnet|haiku|openai|gpt(?:[ \t]*\d+\w*|(?=[-_]))|"
    r"codex|google|gemini\w*|antigravity|agy|deepseek\w*|pi|o[13]|chatgpt|llama|"
    r"mistral|qwen|grok)(?:[-._][\w]+)*(?![^\W_])",
    re.IGNORECASE,
)
DESTRUCTIVE_COMMAND_PATTERNS: tuple[str, ...] = (
    "rm -rf", "git push --force", "git push -f", "git reset --hard",
    "curl ", "wget ", "mkfs", "dd if=",
)


@dataclass(frozen=True)
class WorkerPolicy:
    role: str
    domain: str
    provider_family: str
    harness: str
    model: str
    read_only: bool
    allowed_tools: tuple[str, ...]
    denied_tools: tuple[str, ...] = ()
    enforcement_grade: EnforcementGrade = EnforcementGrade.ADVISORY
    effort: str | None = None
    worktree_path: Path | None = None


@dataclass(frozen=True)
class HarnessGuardArtifact:
    harness: str
    enforcement_grade: EnforcementGrade
    cli_flags: tuple[str, ...]
    config_path: Path | None = None
    hook_path: Path | None = None
    policy_path: Path | None = None


def _load_basic_toml(text: str) -> dict[str, Any]:
    """Read the config's subset of TOML on Python 3.10."""
    result: dict[str, Any] = {}
    table = result
    for number, raw in enumerate(text.splitlines(), 1):
        line = re.sub(
            r"""("(?:[^"\\]|\\.)*"|'[^']*')|#.*""",
            lambda item: item.group(1) or "",
            raw,
        ).strip()
        if not line:
            continue
        header = re.fullmatch(r"\[([\w-]+(?:\.[\w-]+)*)\]", line)
        if header:
            table = result
            for part in header[1].split("."):
                table = table.setdefault(part, {})
            continue
        entry = re.fullmatch(r"([\w-]+)\s*=\s*(.+)", line)
        if not entry or entry[1] in table:
            raise ValueError(f"Invalid config entry on line {number}")
        key, value = entry.groups()
        try:
            if value in ("true", "false"):
                table[key] = value == "true"
            else:
                table[key] = ast.literal_eval(value)
        except (SyntaxError, ValueError) as exc:
            raise ValueError(f"Unsupported config value on line {number}") from exc
    return result


def load_config(config_path: Path | None = None) -> dict[str, Any]:
    """Read a config path, else ``./agentswarm.toml``, else the bundled defaults."""
    if config_path is None:
        local = Path("agentswarm.toml")
        source = local.read_text(encoding="utf-8") if local.is_file() else default_config_text()
    else:
        source = Path(config_path).read_text(encoding="utf-8")
    return tomllib.loads(source) if tomllib is not None else _load_basic_toml(source)


def _canonical_provider(provider_family: str) -> str:
    family = provider_family.strip().casefold()
    if family not in _NATIVE_HARNESSES:
        raise ValueError(f"Unknown provider family: {provider_family}")
    return family


def resolve_harness(
    provider_family: str,
    config: dict[str, Any] | None = None,
    *,
    harness_override: str | None = None,
) -> str:
    """Resolve a provider family's CLI, letting config route any supported harness."""
    family = _canonical_provider(provider_family)
    configured = (config or {}).get("harnesses", {})
    if not isinstance(configured, dict):
        raise ValueError("[harnesses] must be a table")
    harness = harness_override or configured.get(family) or _NATIVE_HARNESSES[family]
    if not isinstance(harness, str) or not harness.strip():
        raise ValueError(f"Unknown harness: {harness!r}")
    harness = harness.strip().casefold()
    if harness not in SUPPORTED_HARNESSES:
        raise ValueError(f"Unknown harness: {harness}")
    return harness


def resolve_role_model(
    role_profile: str,
    provider_family: str | None = None,
    *,
    config: dict[str, Any] | None = None,
    model_override: str | None = None,
    effort_override: str | None = None,
) -> tuple[str, str, str | None]:
    """Resolve a role's model and effort for a native provider."""
    config = load_config() if config is None else config
    roles = config.get("roles", {})
    role_config = roles.get(role_profile)
    if role_config is None:
        if not (provider_family and model_override):
            raise ValueError(f"Unknown role profile: {role_profile!r}")
        role_config = roles.get("worker", {})

    default_provider = role_config.get("provider_family")
    selected_provider = provider_family or default_provider
    if not selected_provider:
        raise ValueError(f"No provider configured for role {role_profile!r}")
    provider = _canonical_provider(selected_provider)
    resolve_harness(provider, config)
    provider_model = role_config.get("models", {}).get(provider, {})
    default_model = role_config.get("model") if provider == default_provider else None
    model = model_override or provider_model.get("model") or default_model
    if not model:
        raise ValueError(f"No model configured for role {role_profile!r} and provider {provider!r}")

    effort = provider_model.get("effort", role_config.get("effort"))
    if effort_override is not None:
        effort = effort_override
    return provider, model, effort


def assert_cross_vendor(author_provider_family: str, reviewer_provider_family: str) -> None:
    author = _canonical_provider(author_provider_family)
    reviewer = _canonical_provider(reviewer_provider_family)
    if author == reviewer:
        raise ValueError("Author and reviewer must use different provider families")


def strip_vendor_labels(text: str) -> str:
    return _VENDOR_LABEL.sub("[REDACTED_VENDOR]", text)


def _role_component(role: str) -> str:
    if role in ("", ".", "..") or "/" in role or "\\" in role or "\x00" in role:
        raise ValueError(f"Invalid role path component: {role!r}")
    return role


def _reject_case_collision(name: str, other: str) -> None:
    if name != other and name.casefold() == other.casefold():
        raise ValueError(f"Case-colliding role names: {name!r} and {other!r}")


def _check_read_only_tools(tools: tuple[str, ...]) -> None:
    allowed = {"read", "glob", "grep", "ls", "find", "view_file", "list_dir"}
    for tool in tools:
        if tool.casefold() not in allowed:
            raise ValueError(f"Read-only domains cannot allow tool {tool!r}")


def build_worker_policy(
    role: str,
    domain: str,
    provider_family: str,
    model: str | None = None,
    *,
    role_profile: str | None = None,
    config: dict[str, Any] | None = None,
    effort: str | None = None,
    worktree_path: Path | None = None,
    harness_override: str | None = None,
    allowed_tools: list[str] | tuple[str, ...] | None = None,
) -> WorkerPolicy:
    config = load_config() if config is None else config
    if model is None:
        provider_family, model, effort = resolve_role_model(
            role_profile or role, provider_family, config=config, effort_override=effort,
        )
    profiles = config.get("roles", {})
    role_config = profiles.get(role_profile or role) if isinstance(profiles, dict) else None
    configured_harness = role_config.get("harness") if isinstance(role_config, dict) else None
    harness = resolve_harness(
        provider_family, config, harness_override=harness_override or configured_harness,
    )
    try:
        profile = config["domains"][domain]
    except KeyError as exc:
        raise ValueError(f"Unknown domain: {domain}") from exc
    read_only = profile.get("read_only")
    if not isinstance(read_only, bool):
        raise ValueError(f"Domain {domain} requires a boolean read_only")
    if allowed_tools is None:
        capabilities = profile.get("capabilities", [])
        defaults = ["Read", "Glob", "Grep"]
        if not read_only:
            defaults.extend(["Edit", "Write"])
            if "run_sandboxed_checks" in capabilities:
                defaults.append("Bash")
        allowed_tools = defaults
    tools = tuple(allowed_tools)
    if read_only:
        _check_read_only_tools(tools)
    return WorkerPolicy(
        role=_role_component(role),
        domain=domain,
        provider_family=provider_family.strip().casefold(),
        harness=harness,
        model=model,
        read_only=read_only,
        allowed_tools=tools,
        denied_tools=("Bash", "Edit", "Write") if read_only else (),
        enforcement_grade=_grade_for(harness, read_only),
        effort=effort,
        worktree_path=worktree_path,
    )


_TOOL_HOOK = r"""#!/usr/bin/env python3
import json
import shlex
import sys
from itertools import groupby
from pathlib import Path


SEPARATORS = ";&|()\n"
BLOCKED_VERBS = {
    "curl", "wget", "scp", "sftp", "rsync", "ssh", "nc", "ncat", "netcat", "mkfs", "dd",
}


def short_flag(args, letters):
    return any(
        arg.startswith("-") and not arg.startswith("--") and any(flag in arg[1:] for flag in letters)
        for arg in args
    )


def segment_blocked(words):
    names = [word.rsplit("/", 1)[-1].casefold() for word in words]
    for index, name in enumerate(names):
        args = words[index + 1:]
        if name in BLOCKED_VERBS or name.startswith("mkfs."):
            return True
        if name == "rm" and (
            short_flag(args, "rRf") or {"--recursive", "--force"}.intersection(args)
        ):
            return True
        if name == "git" and (
            "push" in args
            or ("reset" in args and "--hard" in args)
            or ("clean" in args and (short_flag(args, "f") or "--force" in args))
        ):
            return True
        if name == "find" and (
            "-delete" in args
            or any(flag in ("-exec", "-execdir") and command == "rm"
                   for flag, command in zip(args, names[index + 2:]))
        ):
            return True
    return False


def shell_blocked(command):
    if not isinstance(command, str):
        return True
    command = command.replace("\\\n", "")
    # Expansion can introduce commands and separators after lexical inspection.
    if any(marker in command for marker in ("\x60", "$(", "${IFS}")):
        return True
    lexer = shlex.shlex(command, posix=True, punctuation_chars=SEPARATORS)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    # Materialize first so malformed quoting anywhere fails closed.
    tokens = list(lexer)
    for separator, group in groupby(tokens, lambda token: bool(token) and all(c in SEPARATORS for c in token)):
        if not separator and segment_blocked(list(group)):
            return True
    return False


def reject(reason):
    print(reason, file=sys.stderr)
    sys.exit(2)


def main():
    policy = json.loads(Path(__file__).with_name("policy.json").read_text(encoding="utf-8"))
    event = json.load(sys.stdin)
    tool = event["tool_name"]
    if tool not in policy["allowed_tools"] or tool in policy["denied_tools"]:
        reject("Tool blocked by worker policy")
    if tool.casefold() == "bash":
        command = event["tool_input"]["command"]
        if policy["read_only"] or shell_blocked(command):
            reject("Bash command blocked by worker policy")


try:
    main()
except SystemExit:
    raise
except BaseException as exc:
    reject(f"hook error: {type(exc).__name__}")
"""

_PI_GUARD = """import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";

const hook = fileURLToPath(new URL("./pre_tool_use.py", import.meta.url));

export default function (pi) {
  pi.on("tool_call", (event) => {
    try {
      const result = spawnSync(python, [hook], {
        input: JSON.stringify({ tool_name: String(event.toolName).toLowerCase(), tool_input: event.input }),
        encoding: "utf8",
        timeout: 2000,
      });
      if (result.status === 0) return;
      return { block: true, reason: result.stderr?.trim() || "Worker policy check failed" };
    } catch {
      return { block: true, reason: "Worker policy check failed" };
    }
  });
}
"""


def _write_text_atomic(path: Path, contents: str, mode: int) -> Path:
    with NamedTemporaryFile(dir=path.parent, encoding="utf-8", mode="w", delete=False) as temp:
        staged = Path(temp.name)
        try:
            temp.write(contents)
            temp.flush()
            staged.chmod(mode)
            staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)
    return path


def compile_harness_guard(policy: WorkerPolicy, out_dir: Path) -> HarnessGuardArtifact:
    harness = policy.harness
    if harness not in SUPPORTED_HARNESSES:
        raise ValueError(f"Unknown harness: {harness}")
    if policy.read_only:
        _check_read_only_tools(policy.allowed_tools)
    directory = out_dir.resolve() / _role_component(policy.role)
    if directory.is_symlink():
        raise ValueError(f"Guard directory is a symlink: {directory}")
    directory.mkdir(parents=True, exist_ok=True)
    tools = policy.allowed_tools
    if harness == "claude":
        # Claude's --json-schema returns through a synthetic tool; it only formats the final JSON.
        tools = tuple(dict.fromkeys((*tools, "StructuredOutput")))
    grade = _grade_for(harness, policy.read_only)
    mode = "read-only" if policy.read_only else "workspace-write"
    if harness == "codex":
        return HarnessGuardArtifact(harness, grade, ("--sandbox", mode))
    if harness == "agy":
        if policy.read_only:
            mode_flag = "plan"
        elif "Bash" in policy.allowed_tools:
            mode_flag = "auto"
        else:
            mode_flag = "accept-edits"
        config_path = _write_text_atomic(directory / "settings.json", "{}", 0o444)
        flags = ("--mode", mode_flag, "--sandbox", "--settings", str(config_path))
        return HarnessGuardArtifact(harness, grade, flags, config_path)

    metadata = {
        "allowed_tools": tools,
        "denied_tools": policy.denied_tools,
        "read_only": policy.read_only,
        "destructive_patterns": DESTRUCTIVE_COMMAND_PATTERNS,
    }
    if harness == "pi":
        for key in ("allowed_tools", "denied_tools"):
            metadata[key] = tuple(name.casefold() for name in metadata[key])
    policy_path = _write_text_atomic(directory / "policy.json", to_canonical_json(metadata), 0o444)
    hook_path = _write_text_atomic(directory / "pre_tool_use.py", _TOOL_HOOK, 0o555)
    if harness == "pi":
        extension = f"const python = {to_canonical_json(sys.executable)};\n\n{_PI_GUARD}"
        extension_path = _write_text_atomic(directory / "guard.mjs", extension, 0o444)
        return HarnessGuardArtifact(
            harness, grade, ("-e", str(extension_path)), hook_path=extension_path, policy_path=policy_path,
        )
    command = shlex.join((sys.executable, str(hook_path)))
    settings = {"hooks": {"PreToolUse": [{"matcher": "", "hooks": [
        {"type": "command", "command": command},
    ]}]}}
    config_path = _write_text_atomic(directory / "settings.json", to_canonical_json(settings), 0o444)
    flags = (
        "--allowedTools", ",".join(tools),
        "--settings", str(config_path),
        "--permission-mode", "dontAsk",
    )
    return HarnessGuardArtifact(harness, grade, flags, config_path, hook_path, policy_path)


def build_shared_prefix(
    worker_doctrine: str,
    mission_objective: str,
    done_predicate: str,
    schema_contract: str,
    domain_table: str | None,
) -> str:
    """The brief text every worker of a mission shares; ``domain_table=None`` omits ``## Domains``."""
    prefix = (
        f"{worker_doctrine}\n\n"
        f"## Mission\n{mission_objective}\n\n"
        f"## Done predicate\n{done_predicate}\n\n"
        f"## Result schema\n{schema_contract}\n"
    )
    return prefix if domain_table is None else f"{prefix}\n## Domains\n{domain_table}\n"


_PROMPT_KEYS = {"worker_doctrine", "include_domains"}


def prompt_overrides(config: dict[str, Any], config_path: Path | None) -> tuple[Path | None, bool]:
    """The optional ``[prompts]`` table: ``(worker_doctrine file or None, include_domains)``.

    ``worker_doctrine`` replaces the bundled ``worker.md``; a relative path is read from the
    config file's directory (the cwd when no config file was given). ``include_domains = false``
    leaves ``## Domains`` out of the brief. Without the table the brief is unchanged.
    """
    table = config.get("prompts", {})
    if not isinstance(table, dict):
        raise ValueError("[prompts] must be a table")
    if unknown := sorted(set(table) - _PROMPT_KEYS):
        raise ValueError(f"Unknown [prompts] keys: {', '.join(unknown)}")
    include = table.get("include_domains", True)
    if not isinstance(include, bool):
        raise ValueError("[prompts].include_domains must be true or false")
    doctrine = table.get("worker_doctrine")
    if doctrine is None:
        return None, include
    if not isinstance(doctrine, str) or not doctrine.strip():
        raise ValueError("[prompts].worker_doctrine must be a file path")
    path = Path(doctrine).expanduser()
    if not path.is_absolute():
        path = (Path(config_path).expanduser().resolve().parent if config_path else Path.cwd()) / path
    if not path.is_file():
        raise ValueError(f"[prompts].worker_doctrine is not a file: {path}")
    return path.resolve(), include


PACE_LINES = {
    "normal": "use the time you need, and print your result before the deadline.",
    "fast": "the lead wants this slice finished quickly; keep the scope tight and print your result early.",
}


def limits_block(limits: dict[str, Any]) -> str:
    """The brief's ``## Limits`` section, from the ``limits`` dict recorded at spawn."""
    pace = limits.get("pace", "normal")
    if pace not in PACE_LINES:
        raise ValueError(f"Unknown pace: {pace!r}")
    return (
        "## Limits\n"
        f"- Deadline: {limits['deadline']} ({int(limits['wall_timeout_s']):,} s from launch). "
        "asw stops you after this.\n"
        f"- Mission budget remaining at launch: ${float(limits['remaining_usd']):,.2f} "
        f"and {int(limits['remaining_tokens']):,} tokens.\n"
        f"- Pace: {PACE_LINES[pace]}\n"
    )


def build_worker_prompt(
    shared_prefix: str,
    policy: WorkerPolicy,
    slice_instructions: str,
    limits: dict[str, Any] | None = None,
) -> str:
    prompt = (
        f"{shared_prefix}\n## Worker\n"
        f"Role: {policy.role}\n"
        f"Domain: {policy.domain}\n"
        f"Allowed tools: {', '.join(policy.allowed_tools)}\n"
        f"\n## Assigned slice\n{slice_instructions}\n"
    )
    return prompt if limits is None else f"{prompt}\n{limits_block(limits)}"


def enforce_inline_caps(
    outputs: dict[str, str],
    spill_dir: Path,
    *,
    per_worker_cap: int = 2000,
    wave_cap: int = 6000,
) -> dict[str, dict[str, Any]]:
    if per_worker_cap < 0 or wave_cap < 0:
        raise ValueError("Inline caps must be non-negative")
    spellings: dict[str, str] = {}
    for role in outputs:
        _role_component(role)
        first = spellings.setdefault(role.casefold(), role)
        _reject_case_collision(role, first)
    remaining = wave_cap
    results = {}
    for role, output in sorted(outputs.items()):
        inline = output[:min(per_worker_cap, remaining)]
        remaining -= len(inline)
        encoded = output.encode("utf-8")
        truncated = len(inline) < len(output)
        spill_path = None
        if truncated:
            spill_dir.mkdir(parents=True, exist_ok=True)
            path = _write_text_atomic(spill_dir / f"{role}.txt", output, 0o600)
            spill_path = str(path)
        results[role] = {
            "inline": inline,
            "truncated": truncated,
            "spill_path": spill_path,
            "sha256": hashlib.sha256(encoded).hexdigest(),
            "original_chars": len(output),
        }
    return results


def build_isolated_env(
    mission_id: str, role: str, spawn_token: str, slot_index: int, tmp_root: Path,
) -> dict[str, str]:
    directory = tmp_root.resolve() / _role_component(role)
    directory.parent.mkdir(parents=True, exist_ok=True)
    for existing in directory.parent.iterdir():
        _reject_case_collision(role, existing.name)
    if directory.is_symlink():
        raise ValueError(f"Worker temporary directory is a symlink: {directory}")
    directory.mkdir(exist_ok=True)
    for existing in directory.parent.iterdir():
        _reject_case_collision(role, existing.name)
    return {
        "ASW_MISSION_ID": mission_id,
        "ASW_ROLE": role,
        "ASW_SPAWN_TOKEN": spawn_token,
        "TMPDIR": str(directory),
        "PORT_OFFSET": str(slot_index * 100),
    }
