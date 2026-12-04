"""Compile worker policies and assemble bounded mission context."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shlex
import sys
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Mapping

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
_READ_ONLY_GRADES = {
    "claude": EnforcementGrade.HOOK,
    "codex": EnforcementGrade.OS_SANDBOX,
    "pi": EnforcementGrade.HOOK,
    "agy": EnforcementGrade.HOOK,
}
_PI_READ_ONLY_TOOLS = ("read", "grep", "find", "ls")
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
    directory: Path | None = None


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


def _parse_toml(source: str) -> dict[str, Any]:
    return tomllib.loads(source) if tomllib is not None else _load_basic_toml(source)


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Tables merge key by key; any other value (arrays included) replaces."""
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def resolve_config(
    cwd: Path, explicit: Path | None = None, env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """The bundled default under ``explicit``, or else under the user file then ``cwd``'s."""
    bundled = resources.files("asw") / "data" / "agentswarm.toml"
    config = _parse_toml(bundled.read_text(encoding="utf-8"))
    if explicit is not None:
        layers = [Path(explicit)]
    else:
        env = os.environ if env is None else env
        xdg = env.get("XDG_CONFIG_HOME")
        base = Path(xdg) if xdg else Path(env.get("HOME") or Path.home()) / ".config"
        optional = (base / "agent-swarm" / "agentswarm.toml", Path(cwd) / "agentswarm.toml")
        layers = [path for path in optional if path.is_file()]
    for path in layers:
        config = _deep_merge(config, _parse_toml(path.read_text(encoding="utf-8")))
    _validate_panels(config)
    return config


def load_config(config_path: Path | None = None) -> dict[str, Any]:
    """One file as written, or the resolved layered config when no path is given."""
    if config_path is None:
        return resolve_config(Path.cwd())
    config = _parse_toml(config_path.read_text(encoding="utf-8"))
    _validate_panels(config)
    return config


def _validate_panels(config: dict[str, Any]) -> None:
    panels = config.get("panels", {})
    if not isinstance(panels, dict):
        raise ValueError("[panels] must be a table")
    for name, families in panels.items():
        if not isinstance(families, list) or any(
            not isinstance(family, str) or family not in _NATIVE_HARNESSES for family in families
        ):
            raise ValueError(f"[panels] {name} must be a list of known provider families")
        if len(set(families)) < 2:
            raise ValueError(f"[panels] {name} must contain at least two distinct provider families")
    if "arena_judge" in panels and not set(panels["arena_judge"]).difference(panels.get("arena", [])):
        raise ValueError("[panels] arena_judge must contain a provider family outside arena")


def verify_allowed_prefixes(config: dict[str, Any]) -> tuple[str, ...] | None:
    """``[verify] allowed_prefixes``, or None when the config does not set it."""
    table = config.get("verify", {})
    if not isinstance(table, dict):
        raise ValueError("[verify] must be a table")
    if "allowed_prefixes" not in table:
        return None
    prefixes = table["allowed_prefixes"]
    if not (isinstance(prefixes, list) and prefixes and all(isinstance(p, str) and p for p in prefixes)):
        raise ValueError("[verify] allowed_prefixes must be a non-empty list of strings")
    return validate_allowed_prefixes(tuple(prefixes))


def validate_allowed_prefixes(prefixes: tuple[str, ...]) -> tuple[str, ...]:
    for path in prefixes:
        if not path or path.startswith("/") or path.rstrip("/") == "." or ".." in path:
            raise ValueError(f"Unsafe allowed_prefixes entry: {path!r}")
    return prefixes


def _canonical_provider(provider_family: str) -> str:
    family = provider_family.strip().casefold()
    if family not in _NATIVE_HARNESSES:
        raise ValueError(f"Unknown provider family: {provider_family}")
    return family


def resolve_harness(
    provider_family: str, config: dict[str, Any] | None = None, *, role_profile: str | None = None,
) -> str:
    family = _canonical_provider(provider_family)
    native = _NATIVE_HARNESSES[family]
    config = {} if config is None else config
    role_config = config.get("roles", {}).get(role_profile, {})
    harness = role_config.get("harness", config.get("harnesses", {}).get(family, native))
    if harness not in (native, "pi"):
        raise ValueError(f"Provider family {family!r} cannot use harness {harness!r}")
    return harness


def resolve_role_model(
    role_profile: str,
    provider_family: str | None = None,
    *,
    config: dict[str, Any] | None = None,
    model_override: str | None = None,
    effort_override: str | None = None,
) -> tuple[str, str, str | None]:
    """Resolve a role's model and effort for a provider family."""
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
    resolve_harness(provider, config, role_profile=role_profile)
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


def _enforcement_grade(harness: str, read_only: bool) -> EnforcementGrade:
    if harness not in _READ_ONLY_GRADES:
        raise ValueError(f"Unknown harness: {harness}")
    if not read_only and harness in ("agy", "pi"):
        return EnforcementGrade.ADVISORY
    return _READ_ONLY_GRADES[harness]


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
    allowed_tools: list[str] | tuple[str, ...] | None = None,
) -> WorkerPolicy:
    config = load_config() if config is None else config
    if model is None:
        provider_family, model, effort = resolve_role_model(
            role_profile or role, provider_family, config=config, effort_override=effort,
        )
    roles = config.get("roles", {})
    profile_name = role_profile or (role if role in roles else "worker")
    harness = resolve_harness(provider_family, config, role_profile=profile_name)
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
        allowed_tools = _PI_READ_ONLY_TOOLS if harness == "pi" and read_only else defaults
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
        enforcement_grade=_enforcement_grade(harness, read_only),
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
    grade = _enforcement_grade(harness, policy.read_only)
    if policy.read_only:
        _check_read_only_tools(policy.allowed_tools)
    directory = out_dir.resolve() / _role_component(policy.role)
    if directory.is_symlink():
        raise ValueError(f"Guard directory is a symlink: {directory}")
    directory.mkdir(parents=True, exist_ok=True)
    if harness == "codex":
        mode = "read-only" if policy.read_only else "workspace-write"
        sandbox_flags = ("--sandbox", mode)
        return HarnessGuardArtifact(harness, grade, sandbox_flags, directory=directory)
    if harness == "agy":
        flags = ("--mode", "plan", "--sandbox") if policy.read_only else ("--sandbox",)
        return HarnessGuardArtifact(harness, grade, flags, directory=directory)

    tools = policy.allowed_tools
    if harness == "claude" and "StructuredOutput" not in tools:
        tools += ("StructuredOutput",)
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
        flags = ("-e", str(extension_path))
        if policy.read_only:
            flags += ("--tools", ",".join(_PI_READ_ONLY_TOOLS), "--no-mcp")
        return HarnessGuardArtifact(harness, grade, flags, hook_path=extension_path, policy_path=policy_path)
    command = shlex.join((sys.executable, str(hook_path)))
    settings = {"hooks": {"PreToolUse": [{"matcher": "", "hooks": [
        {"type": "command", "command": command},
    ]}]}}
    config_path = _write_text_atomic(directory / "settings.json", to_canonical_json(settings), 0o444)
    flags = ("--allowedTools", ",".join(tools), "--settings", str(config_path))
    return HarnessGuardArtifact(harness, grade, flags, config_path, hook_path, policy_path)


def build_shared_prefix(
    worker_doctrine: str,
    mission_objective: str,
    done_predicate: str,
    schema_contract: str,
    domain_table: str,
) -> str:
    return (
        f"{worker_doctrine}\n\n"
        f"## Mission\n{mission_objective}\n\n"
        f"## Done predicate\n{done_predicate}\n\n"
        f"## Result schema\n{schema_contract}\n\n"
        f"## Domains\n{domain_table}\n"
    )


def build_worker_prompt(shared_prefix: str, policy: WorkerPolicy, slice_instructions: str) -> str:
    plan_note = ""
    if policy.harness == "agy" and policy.read_only:
        plan_note = "Plan mode denies shell commands. Complete the slice using file and search tools.\n"
    return (
        f"{shared_prefix}\n## Worker\n"
        f"Role: {policy.role}\n"
        f"Domain: {policy.domain}\n"
        f"Allowed tools: {', '.join(policy.allowed_tools)}\n"
        f"{plan_note}"
        f"\n## Assigned slice\n{slice_instructions}\n"
    )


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
