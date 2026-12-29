"""Compile worker policies and assemble bounded mission context."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shlex
import sys
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Iterable, Mapping

from .fsutil import private_mkdir, write_private_text
from .redact import KNOWN_CREDENTIAL_ENV_VARS, is_proxy_env_name, is_sensitive_env_name, proxy_url_has_credentials
from .resources import default_config_text, stable_path
from .schema import EnforcementGrade, to_canonical_json

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    tomllib = None


_NATIVE_HARNESSES = {
    "anthropic": "claude",
    "openai": "codex",
    "google": "agy",
    "pi": "pi",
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


PI_READ_ONLY_TOOLS = {  # policy tool name (casefolded) -> pi's own tool name
    "read": "read", "view_file": "read", "glob": "find", "find": "find",
    "grep": "grep", "ls": "ls", "list_dir": "ls",
}
PI_TOOLS = {
    **PI_READ_ONLY_TOOLS,
    "edit": "edit", "write": "write", "bash": "bash",
}


def pi_tool_names(tools: Iterable[str], *, read_only: bool = False) -> tuple[str, ...]:
    """Map policy tool names to pi's own tool names, preserving order without duplicates."""
    mapping = PI_READ_ONLY_TOOLS if read_only else PI_TOOLS
    mapped_tools: list[str] = []
    for name in tools:
        mapped = mapping.get(name.casefold())
        if mapped is None:
            kind = "read-only pi" if read_only else "pi"
            raise ValueError(f"No {kind} tool for {name!r}")
        if mapped not in mapped_tools:
            mapped_tools.append(mapped)
    return tuple(mapped_tools)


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
import os
import shlex
import sys
from itertools import groupby
from pathlib import Path


SEPARATORS = ";&|()\n"
BOUNDARY_CHARS = frozenset(" \t\r\n/='\"<>:;,&|()")
PATH_STOP_CHARS = frozenset(" \t\r\n='\"<>:;,&|()")
GLOB_META = frozenset("*?[{}")
BLOCKED_VERBS = {
    "curl", "wget", "scp", "sftp", "rsync", "ssh", "nc", "ncat", "netcat", "mkfs", "dd",
}
FILE_PATH_TOOLS = {
    "read": ("file_path", "path"),
    "write": ("file_path", "path"),
    "edit": ("file_path", "path"),
    "multiedit": ("file_path", "path"),
    "notebookedit": ("notebook_path", "file_path", "path"),
    "notebookread": ("notebook_path", "file_path", "path"),
}
LIST_TOOLS = {"ls", "list_dir"}
GLOB_TOOLS = {"glob", "find"}
GREP_TOOLS = {"grep"}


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


def lex_shell(command):
    if not isinstance(command, str):
        return None
    command = command.replace("\\\n", "")
    # Expansion can introduce commands and separators after lexical inspection.
    if any(marker in command for marker in ("\x60", "$(", "${IFS}")):
        return None
    lexer = shlex.shlex(command, posix=True, punctuation_chars=SEPARATORS)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    # Materialize first so malformed quoting anywhere fails closed.
    return list(lexer)


def shell_blocked(tokens):
    if tokens is None:
        return True
    for separator, group in groupby(tokens, lambda token: bool(token) and all(c in SEPARATORS for c in token)):
        if not separator and segment_blocked(list(group)):
            return True
    return False


def fs_case_insensitive(path):
    if os.name == "nt" or sys.platform == "darwin":
        return True
    cur = path
    while cur and cur != os.sep:
        parent, name = os.path.split(cur.rstrip(os.sep))
        swapped = name.swapcase()
        if swapped and swapped != name and os.path.lexists(cur):
            try:
                alt = os.path.join(parent or os.sep, swapped)
                return os.path.exists(alt) and os.path.samefile(cur, alt)
            except OSError:
                return False
        if parent == cur:
            break
        cur = parent
    return False


def norm_key(path, ci):
    p = os.path.normpath(path)
    return p.casefold() if ci else p


def is_under(path, root, ci):
    p = norm_key(path, ci)
    r = norm_key(root, ci)
    if r == os.sep or (os.name == "nt" and r.endswith("\\")):
        return False
    return p == r or p.startswith(r + os.sep)


def resolve_variants(raw_path, work_dir):
    expanded = os.path.expanduser(raw_path)
    joined = expanded if os.path.isabs(expanded) else os.path.join(work_dir, expanded)
    return os.path.normpath(os.path.abspath(joined)), os.path.realpath(joined)


def stat_id(path, *, ignore_errors=False):
    try:
        st = os.stat(path)
        return (st.st_dev, st.st_ino)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        if ignore_errors:
            return None
        raise


def ancestor_ids(path, *, include_self=True, ignore_errors=False):
    cur = os.path.normpath(os.path.abspath(path))
    ids = set()
    first = True
    while True:
        if include_self or not first:
            fid = stat_id(cur, ignore_errors=ignore_errors)
            if fid is not None:
                ids.add(fid)
        first = False
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return ids


def rel_by_id(root, base_id):
    cur = os.path.normpath(os.path.abspath(root))
    parts = []
    while True:
        parent = os.path.dirname(cur)
        name = os.path.basename(cur)
        if parent == cur:
            return None
        parts.append(name)
        pid = stat_id(parent)
        if pid is not None and pid == base_id:
            return "/".join(reversed(parts))
        cur = parent


def build_id_info(roots, allowed_files, allowed_dirs):
    return {
        "root_ids": {root: stat_id(root) for root in roots},
        "root_strict_ancestors": {root: ancestor_ids(root, include_self=False) for root in roots},
        "allowed_file_ids": {fid for af in allowed_files if (fid := stat_id(af, ignore_errors=True)) is not None},
        "allowed_dir_ids": {ad: stat_id(ad, ignore_errors=True) for ad in allowed_dirs},
        "allowed_dir_strict_ancestors": {
            ad: ancestor_ids(ad, include_self=False, ignore_errors=True) for ad in allowed_dirs
        },
    }


def _strictly_under(inner, outer, outer_ci, id_info, inner_strict_ancestors):
    if is_under(inner, outer, outer_ci) and norm_key(inner, outer_ci) != norm_key(outer, outer_ci):
        return True
    outer_id = id_info["root_ids"][outer]
    if outer_id is not None and outer_id in inner_strict_ancestors:
        return True
    return False


def is_path_blocked(candidate, roots, allowed_files, allowed_dirs, ci_map, id_info=None):
    cand_ids = ancestor_ids(candidate, include_self=True) if id_info is not None else set()
    cand_self_id = stat_id(candidate) if id_info is not None else None
    matching = []
    for root in roots:
        if is_under(candidate, root, ci_map[root]):
            matching.append(root)
        elif id_info is not None:
            rid = id_info["root_ids"][root]
            if rid is not None and rid in cand_ids:
                matching.append(root)
    if not matching:
        return False
    if id_info is not None:
        most_specific = [
            root for root in matching
            if not any(
                other is not root and _strictly_under(
                    other, root, ci_map[root], id_info, id_info["root_strict_ancestors"][other],
                )
                for other in matching
            )
        ]
    else:
        deepest = max(matching, key=lambda root: len(norm_key(root, ci_map[root])))
        most_specific = [deepest]
    for deepest in most_specific:
        ci = ci_map[deepest]
        cand_key = norm_key(candidate, ci)
        if any(cand_key == norm_key(af, ci) for af in allowed_files):
            return False
        if id_info is not None and cand_self_id is not None and cand_self_id in id_info["allowed_file_ids"]:
            return False
        deepest_key = norm_key(deepest, ci)
        deepest_id = id_info["root_ids"][deepest] if id_info is not None else None
        for ad in allowed_dirs:
            if id_info is not None:
                ad_under_deepest = _strictly_under(
                    ad, deepest, ci, id_info, id_info["allowed_dir_strict_ancestors"][ad],
                )
                ad_id = id_info["allowed_dir_ids"][ad]
                if ad_id is not None and deepest_id is not None and ad_id == deepest_id:
                    continue
                if ad_under_deepest and (
                    is_under(candidate, ad, ci)
                    or (ad_id is not None and ad_id in cand_ids)
                ):
                    return False
            elif is_under(ad, deepest, ci) and norm_key(ad, ci) != deepest_key and is_under(candidate, ad, ci):
                return False
    return True


def is_any_blocked(raw_path, work_dir, roots, allowed_files, allowed_dirs, ci_map, id_info=None):
    lex, real = resolve_variants(raw_path, work_dir)
    return (
        is_path_blocked(lex, roots, allowed_files, allowed_dirs, ci_map, id_info)
        or is_path_blocked(real, roots, allowed_files, allowed_dirs, ci_map, id_info)
    )


def contained_blocked_roots(base_lex, base_real, roots, ci_map, id_info=None):
    found = []
    seen = set()
    for base in (base_lex, base_real):
        base_id = stat_id(base) if id_info is not None else None
        for root in roots:
            ci = ci_map[root]
            rel = None
            if is_under(root, base, ci) and norm_key(root, ci) != norm_key(base, ci):
                rel = os.path.relpath(root, base).replace(os.sep, "/")
            elif id_info is not None and base_id is not None and base_id in id_info["root_strict_ancestors"][root]:
                rid = id_info["root_ids"][root]
                if rid is None or rid != base_id:
                    rel = rel_by_id(root, base_id)
            if rel is not None and rel != ".":
                key = norm_key(rel, ci)
                if key not in seen:
                    seen.add(key)
                    found.append((base, root, rel, ci))
    # Keep only top-most contained roots (a parent root already covers nested ones).
    top = []
    for item in found:
        _, root, _, ci = item
        if any(
            other is not item and (
                (is_under(root, other[1], other[3]) and norm_key(root, ci) != norm_key(other[1], other[3]))
                or (
                    id_info is not None
                    and _strictly_under(root, other[1], other[3], id_info, id_info["root_strict_ancestors"][root])
                    and not (
                        id_info["root_ids"][root] is not None
                        and id_info["root_ids"][root] == id_info["root_ids"][other[1]]
                    )
                )
            )
            for other in found
        ):
            continue
        top.append(item)
    return top


def static_pattern_prefix(pattern):
    is_abs = pattern.startswith("/")
    norm_pat = pattern.replace("\\", "/") if os.name == "nt" else pattern
    parts = [p for p in norm_pat.split("/") if p != ""]
    prefix_parts = []
    hit_meta = False
    unsafe_dotdot = False
    for part in parts:
        if any(ch in part for ch in GLOB_META):
            hit_meta = True
            continue
        if hit_meta:
            if part == "..":
                unsafe_dotdot = True
            continue
        prefix_parts.append(part)
    # Single non-path segment (e.g. "*.py") only matches direct entries and does not descend.
    descends = len(parts) > 1 or "**" in parts
    if is_abs:
        prefix = "/" + "/".join(prefix_parts)
    else:
        prefix = "/".join(prefix_parts)
    return prefix, descends, unsafe_dotdot


def safe_search_hint(search_root, roots, allowed_files, allowed_dirs, ci_map, id_info=None):
    safe = []
    try:
        with os.scandir(search_root) as entries:
            for entry in entries:
                name = entry.name
                if name == ".git":
                    continue
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                entry_path = os.path.join(search_root, name)
                if is_any_blocked(entry_path, search_root, roots, allowed_files, allowed_dirs, ci_map, id_info):
                    continue
                lex, real = resolve_variants(entry_path, search_root)
                if contained_blocked_roots(lex, real, roots, ci_map, id_info):
                    continue
                safe.append(name)
    except OSError:
        pass
    safe.sort()
    if safe:
        return "Cannot exclude protected directories from this search; search a subdirectory instead: " + ", ".join(safe[:8])
    return "Cannot exclude protected directories from this search; search a specific subdirectory instead."


def grep_exclude_glob(base_lex, base_real, raw_path, contained):
    rels = [item[2] for item in contained]
    if any(ch in rel for rel in rels for ch in GLOB_META) or any("," in rel for rel in rels):
        return None
    if raw_path is None or raw_path in ("", ".", "./"):
        if len(rels) == 1:
            return f"!{rels[0]}/**"
        return "!{" + ",".join(rels) + "}/**"
    # For explicit search paths, !**/rel/** also matches parent directories of search_root.
    for base, _, rel, ci in contained:
        first_seg = rel.split("/", 1)[0]
        first_cmp = first_seg.casefold() if ci else first_seg
        for candidate in (base_lex, base_real):
            segs = [s.casefold() if ci else s for s in candidate.split(os.sep) if s]
            if first_cmp in segs:
                return None
    if len(rels) == 1:
        return f"!**/{rels[0]}/**"
    return "!{" + ",".join(f"**/{rel}/**" for rel in rels) + "}"


def bash_path_blocked(command, tokens, policy):
    roots = policy.get("blocked_roots", ())
    if not roots:
        return False
    work_dir = policy.get("work_dir") or os.getcwd()
    allowed_files = policy.get("allowed_files", ())
    allowed_dirs = policy.get("allowed_dirs", ())
    ci_map = {root: fs_case_insensitive(root) for root in roots}
    id_info = build_id_info(roots, allowed_files, allowed_dirs)

    spellings = [(root, ci_map[root]) for root in roots]
    for root in roots:
        ci = ci_map[root]
        rel = os.path.relpath(root, work_dir)
        if rel not in ("", ".") and rel != ".." and not rel.startswith(".." + os.sep):
            spellings.append((rel, ci))
            posix_rel = rel.replace(os.sep, "/")
            if posix_rel != rel:
                spellings.append((posix_rel, ci))
    home = os.path.expanduser("~")
    if home and home != "~":
        for root in roots:
            ci = ci_map[root]
            if is_under(root, home, ci) and norm_key(root, ci) != norm_key(home, ci):
                spellings.append(("~" + os.sep + os.path.relpath(root, home), ci))

    spelling_keys = {(s.casefold() if ci else s, ci) for s, ci in spellings}
    for token in tokens:
        if token and all(c in SEPARATORS for c in token):
            continue
        candidates = [token]
        if "=" in token:
            candidates.append(token.split("=", 1)[1])
        stripped = token.lstrip("<>")
        if stripped != token:
            candidates.append(stripped)
        for cand in candidates:
            if not cand:
                continue
            is_exact = any((cand.casefold() if ci else cand) == key for key, ci in spelling_keys)
            if is_exact or "/" in cand or cand.startswith("~") or cand.startswith("."):
                if is_any_blocked(cand, work_dir, roots, allowed_files, allowed_dirs, ci_map, id_info):
                    return True

    cmd = command.replace("\\\n", "")
    for spelling, ci in spellings:
        hay = cmd.casefold() if ci else cmd
        needle = spelling.casefold() if ci else spelling
        start = 0
        while True:
            idx = hay.find(needle, start)
            if idx == -1:
                break
            start = idx + 1
            before = cmd[idx - 1] if idx > 0 else ""
            end_idx = idx + len(needle)
            after = cmd[end_idx] if end_idx < len(cmd) else ""
            if (before and before not in BOUNDARY_CHARS) or (after and after not in BOUNDARY_CHARS):
                continue
            tail_end = end_idx
            while tail_end < len(cmd) and cmd[tail_end] not in PATH_STOP_CHARS:
                tail_end += 1
            head_start = idx
            while head_start > 0 and cmd[head_start - 1] not in PATH_STOP_CHARS:
                head_start -= 1
            full_path = cmd[head_start:tail_end]
            parts = full_path.replace("\\", "/").split("/")
            if ".." in parts:
                return True
            if head_start < idx and not (os.path.isabs(full_path) or full_path.startswith("~")):
                return True
            if is_any_blocked(full_path, work_dir, roots, allowed_files, allowed_dirs, ci_map, id_info):
                return True
    return False


def check_tool_paths(tool, tool_input, policy):
    roots = policy.get("blocked_roots", ())
    if not roots:
        return None
    work_dir = policy.get("work_dir") or os.getcwd()
    allowed_files = policy.get("allowed_files", ())
    allowed_dirs = policy.get("allowed_dirs", ())
    ci_map = {root: fs_case_insensitive(root) for root in roots}
    id_info = build_id_info(roots, allowed_files, allowed_dirs)
    tool_key = tool.casefold()

    if tool_key in FILE_PATH_TOOLS:
        present = [tool_input[key] for key in FILE_PATH_TOOLS[tool_key] if key in tool_input]
        if not present:
            reject("Path blocked by worker policy")
        for raw in present:
            if not isinstance(raw, str) or not raw:
                reject("Path blocked by worker policy")
            if is_any_blocked(raw, work_dir, roots, allowed_files, allowed_dirs, ci_map, id_info):
                reject("Path blocked by worker policy")
        return None

    if tool_key in LIST_TOOLS:
        raw = tool_input.get("path")
        if raw is None:
            raw = work_dir
        elif not isinstance(raw, str):
            reject("Path blocked by worker policy")
        if is_any_blocked(raw, work_dir, roots, allowed_files, allowed_dirs, ci_map, id_info):
            reject("Path blocked by worker policy")
        return None

    if tool_key in GLOB_TOOLS:
        raw_path = tool_input.get("path")
        if raw_path is None:
            base_raw = work_dir
        elif not isinstance(raw_path, str):
            reject("Path blocked by worker policy")
        else:
            base_raw = raw_path
        base_lex, base_real = resolve_variants(base_raw, work_dir)
        if (
            is_path_blocked(base_lex, roots, allowed_files, allowed_dirs, ci_map, id_info)
            or is_path_blocked(base_real, roots, allowed_files, allowed_dirs, ci_map, id_info)
        ):
            reject("Path blocked by worker policy")
        pattern = tool_input.get("pattern")
        if pattern is not None and not isinstance(pattern, str):
            reject("Path blocked by worker policy")
        if pattern:
            prefix, descends, unsafe_dotdot = static_pattern_prefix(pattern)
            if unsafe_dotdot:
                reject("Path blocked by worker policy")
            if prefix:
                eff_lex, eff_real = resolve_variants(prefix, base_lex)
                if (
                    is_path_blocked(eff_lex, roots, allowed_files, allowed_dirs, ci_map, id_info)
                    or is_path_blocked(eff_real, roots, allowed_files, allowed_dirs, ci_map, id_info)
                ):
                    reject("Path blocked by worker policy")
                if descends and contained_blocked_roots(eff_lex, eff_real, roots, ci_map, id_info):
                    reject(safe_search_hint(eff_lex, roots, allowed_files, allowed_dirs, ci_map, id_info))
            elif descends and contained_blocked_roots(base_lex, base_real, roots, ci_map, id_info):
                reject(safe_search_hint(base_lex, roots, allowed_files, allowed_dirs, ci_map, id_info))
        elif contained_blocked_roots(base_lex, base_real, roots, ci_map, id_info):
            reject(safe_search_hint(base_lex, roots, allowed_files, allowed_dirs, ci_map, id_info))
        return None

    if tool_key in GREP_TOOLS:
        raw_path = tool_input.get("path")
        if raw_path is None:
            base_raw = work_dir
        elif not isinstance(raw_path, str):
            reject("Path blocked by worker policy")
        else:
            base_raw = raw_path
        base_lex, base_real = resolve_variants(base_raw, work_dir)
        if (
            is_path_blocked(base_lex, roots, allowed_files, allowed_dirs, ci_map, id_info)
            or is_path_blocked(base_real, roots, allowed_files, allowed_dirs, ci_map, id_info)
        ):
            reject("Path blocked by worker policy")
        glob_filter = tool_input.get("glob")
        if glob_filter is not None and not isinstance(glob_filter, str):
            reject("Path blocked by worker policy")
        if glob_filter and not glob_filter.startswith("!"):
            prefix, _, unsafe_dotdot = static_pattern_prefix(glob_filter)
            if unsafe_dotdot:
                reject("Path blocked by worker policy")
            if prefix and is_any_blocked(prefix, base_lex, roots, allowed_files, allowed_dirs, ci_map, id_info):
                reject("Path blocked by worker policy")
        contained = contained_blocked_roots(base_lex, base_real, roots, ci_map, id_info)
        if contained:
            if glob_filter:
                reject(safe_search_hint(base_lex, roots, allowed_files, allowed_dirs, ci_map, id_info))
            exclude = grep_exclude_glob(base_lex, base_real, raw_path, contained)
            if exclude is None:
                reject(safe_search_hint(base_lex, roots, allowed_files, allowed_dirs, ci_map, id_info))
            updated = dict(tool_input)
            updated["glob"] = exclude
            return updated
        return None

    return None


def reject(reason):
    print(reason, file=sys.stderr)
    sys.exit(2)


def main():
    policy = json.loads(Path(__file__).with_name("policy.json").read_text(encoding="utf-8"))
    if not isinstance(policy, dict):
        reject("Invalid worker policy")
    allowed_tools = policy["allowed_tools"]
    denied_tools = policy["denied_tools"]
    read_only = policy["read_only"]
    if (
        not isinstance(allowed_tools, list) or not all(isinstance(x, str) for x in allowed_tools)
        or not isinstance(denied_tools, list) or not all(isinstance(x, str) for x in denied_tools)
        or not isinstance(read_only, bool)
    ):
        reject("Invalid worker policy")
    for key in ("blocked_roots", "allowed_files", "allowed_dirs"):
        value = policy.get(key, [])
        if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
            reject("Invalid worker policy")
    work_dir = policy.get("work_dir")
    if work_dir is not None and not isinstance(work_dir, str):
        reject("Invalid worker policy")

    event = json.load(sys.stdin)
    if not isinstance(event, dict):
        reject("Invalid tool event")
    tool = event["tool_name"]
    if not isinstance(tool, str) or tool not in allowed_tools or tool in denied_tools:
        reject("Tool blocked by worker policy")
    tool_input = event.get("tool_input")
    if not isinstance(tool_input, dict):
        reject("Invalid tool input")
    if tool.casefold() == "bash":
        command = tool_input["command"]
        tokens = lex_shell(command)
        if read_only or shell_blocked(tokens):
            reject("Bash command blocked by worker policy")
        if bash_path_blocked(command, tokens, policy):
            reject("Bash command blocked by worker policy")
        return
    updated = check_tool_paths(tool, tool_input, policy)
    if updated is not None:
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
    reject(f"hook error: {type(exc).__name__}")
"""

_PI_GUARD = """import { spawnSync } from "node:child_process";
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
        if (result.stdout?.trim()) {
          const parsed = JSON.parse(result.stdout);
          const updated = parsed?.hookSpecificOutput?.updatedInput;
          if (updated && typeof updated === "object" && event.input && typeof event.input === "object") {
            Object.assign(event.input, updated);
          }
        }
        return;
      }
      return { block: true, reason: result.stderr?.trim() || "Worker policy check failed" };
    } catch {
      return { block: true, reason: "Worker policy check failed" };
    }
  });
}
"""


def _expand_path_spellings(paths: Iterable[Path | str]) -> tuple[str, ...]:
    expanded: list[str] = []
    seen: set[str] = set()
    for raw in paths:
        if not raw:
            continue
        text = os.path.expanduser(str(raw))
        if not text:
            continue
        for candidate in (os.path.abspath(text), os.path.realpath(text)):
            if candidate in (os.sep, ".") or (os.name == "nt" and candidate.endswith("\\")):
                continue
            if candidate not in seen:
                seen.add(candidate)
                expanded.append(candidate)
    return tuple(expanded)


def compile_harness_guard(
    policy: WorkerPolicy,
    out_dir: Path,
    *,
    blocked_roots: Iterable[Path | str] = (),
    allowed_files: Iterable[Path | str] = (),
    allowed_dirs: Iterable[Path | str] = (),
    work_dir: Path | str | None = None,
) -> HarnessGuardArtifact:
    harness = policy.harness
    if harness not in SUPPORTED_HARNESSES:
        raise ValueError(f"Unknown harness: {harness}")
    if policy.read_only:
        _check_read_only_tools(policy.allowed_tools)
    tools = pi_tool_names(policy.allowed_tools, read_only=policy.read_only) if harness == "pi" else policy.allowed_tools
    directory = out_dir.resolve() / _role_component(policy.role)
    if directory.is_symlink():
        raise ValueError(f"Guard directory is a symlink: {directory}")
    private_mkdir(directory)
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
        config_path = write_private_text(directory / "settings.json", "{}", mode=0o400)
        flags = ("--mode", mode_flag, "--sandbox", "--settings", str(config_path))
        return HarnessGuardArtifact(harness, grade, flags, config_path)

    denied_tools = (
        tuple(dict.fromkeys(PI_TOOLS.get(name.casefold(), name.casefold()) for name in policy.denied_tools))
        if harness == "pi" else policy.denied_tools
    )
    resolved_work_dir = (
        os.path.abspath(os.path.expanduser(str(work_dir)))
        if work_dir is not None
        else (os.path.abspath(os.path.expanduser(str(policy.worktree_path))) if policy.worktree_path is not None else None)
    )
    metadata = {
        "allowed_tools": tools,
        "denied_tools": denied_tools,
        "read_only": policy.read_only,
        "blocked_roots": _expand_path_spellings(blocked_roots),
        "allowed_files": _expand_path_spellings(allowed_files),
        "allowed_dirs": _expand_path_spellings(allowed_dirs),
        "work_dir": resolved_work_dir,
    }
    policy_path = write_private_text(directory / "policy.json", to_canonical_json(metadata), mode=0o400)
    hook_path = write_private_text(directory / "pre_tool_use.py", _TOOL_HOOK, mode=0o500)
    python = stable_path(sys.executable)
    if harness == "pi":
        extension = f"const python = {to_canonical_json(python)};\n\n{_PI_GUARD}"
        extension_path = write_private_text(directory / "guard.mjs", extension, mode=0o400)
        return HarnessGuardArtifact(
            harness, grade, ("-e", str(extension_path)), hook_path=extension_path, policy_path=policy_path,
        )
    command = shlex.join((python, "-I", str(hook_path)))
    settings = {"hooks": {"PreToolUse": [{"matcher": "", "hooks": [
        {"type": "command", "command": command},
    ]}]}}
    config_path = write_private_text(directory / "settings.json", to_canonical_json(settings), mode=0o400)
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
    unreported = limits.get("unreported_cost")
    cost_note = (
        f"- Cost not reported by: {', '.join(unreported)}; max_usd does not include their spend.\n"
        if isinstance(unreported, list) and unreported else ""
    )
    return (
        "## Limits\n"
        f"- Deadline: {limits['deadline']} ({int(limits['wall_timeout_s']):,} s from launch). "
        "asw stops you after this.\n"
        f"- Mission budget remaining at launch: ${float(limits['remaining_usd']):,.2f} "
        f"and {int(limits['remaining_tokens']):,} tokens.\n"
        f"{cost_note}"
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
    write_spills: bool = True,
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
        if truncated and write_spills:
            private_mkdir(spill_dir)
            path = write_private_text(spill_dir / f"{role}.txt", output, mode=0o600)
            spill_path = str(path)
        results[role] = {
            "inline": inline,
            "truncated": truncated,
            "spill_path": spill_path,
            "sha256": hashlib.sha256(encoded).hexdigest(),
            "original_chars": len(output),
        }
    return results


# --- worker and verification environment -------------------------------------
#
# A child gets an allowlist, never the host environment. Logins kept under HOME (keychain, config
# files) keep working because HOME passes. Variables are named here, never valued: nothing in this
# module writes an environment value anywhere.

BASE_ENV_NAMES = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "COLORTERM", "TZ", "TMPDIR", "LANG", "LANGUAGE",
    "__CF_USER_TEXT_ENCODING", "DEVELOPER_DIR", "SDKROOT", "GIT_CEILING_DIRECTORIES", "VIRTUAL_ENV",
    "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL",
    "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM",
    "HOMEBREW_PREFIX", "HOMEBREW_CELLAR", "HOMEBREW_REPOSITORY", "NVM_DIR", "NVM_BIN", "NVM_INC",
    "PNPM_HOME", "BUN_INSTALL", "PYENV_ROOT", "CARGO_HOME", "RUSTUP_HOME", "GOPATH", "GOROOT", "JAVA_HOME",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy",
})
BASE_ENV_PREFIXES = ("LC_", "XDG_")  # never enough to admit a credential name such as LC_API_KEY
PROXY_ENV_NAMES = frozenset({
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy",
})
WORKER_ONLY_ENV_NAMES: frozenset[str] = frozenset()
# Credentials and endpoint settings, forwarded only to the harness that reads them.
HARNESS_ENV_NAMES: dict[str, frozenset[str]] = {
    "claude": frozenset({
        "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL",
        "ANTHROPIC_VERTEX_PROJECT_ID", "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLOUD_ML_REGION",
    }),
    "codex": frozenset({
        "OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_ORG_ID", "OPENAI_PROJECT", "CODEX_HOME",
    }),
    "agy": frozenset({
        "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_CLOUD_PROJECT",
        "GOOGLE_CLOUD_LOCATION", "GOOGLE_APPLICATION_CREDENTIALS",
    }),
    "pi": frozenset({
        "DEEPSEEK_API_KEY", "OPENROUTER_API_KEY", "PI_CODING_AGENT_DIR", "PI_API_KEY", "PI_BASE_URL",
    }),
}
# Cloud credentials claude reads only when it is switched to that cloud, so only then do they pass.
CLAUDE_CLOUD_ENV_NAMES: dict[str, frozenset[str]] = {
    "CLAUDE_CODE_USE_BEDROCK": frozenset({
        "AWS_PROFILE", "AWS_REGION", "AWS_DEFAULT_REGION", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN", "AWS_BEARER_TOKEN_BEDROCK", "AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE",
        "AWS_WEB_IDENTITY_TOKEN_FILE",
    }),
    "CLAUDE_CODE_USE_VERTEX": frozenset({"GOOGLE_APPLICATION_CREDENTIALS"}),
}
ALL_HARNESS_ENV_NAMES: frozenset[str] = frozenset().union(
    *HARNESS_ENV_NAMES.values(), *CLAUDE_CLOUD_ENV_NAMES.values(), KNOWN_CREDENTIAL_ENV_VARS,
)
INTERPRETER_STARTUP_ENV_NAMES = frozenset({
    "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONINSPECT", "PYTHONUSERBASE",
    "PYTHONEXECUTABLE", "PYTHONWARNINGS",
    "NODE_OPTIONS", "NODE_PATH",
    "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT",
    "DYLD_INSERT_LIBRARIES", "DYLD_LIBRARY_PATH", "DYLD_FRAMEWORK_PATH", "DYLD_FALLBACK_LIBRARY_PATH",
    "BASH_ENV", "ENV", "CDPATH", "GLOBIGNORE", "PS4", "PROMPT_COMMAND", "ZDOTDIR", "IFS",
    "RUBYOPT", "RUBYLIB", "PERL5OPT", "PERL5LIB",
    "PYTEST_ADDOPTS", "PYTEST_PLUGINS",
})
# Who a sensitive name outside the tables above belongs to, by its prefix: a harness, or no worker at all.
_CREDENTIAL_PREFIX_OWNERS: dict[str, frozenset[str]] = {
    "ANTHROPIC_": frozenset({"claude"}), "CLAUDE_": frozenset({"claude"}), "AWS_": frozenset({"claude"}),
    "OPENAI_": frozenset({"codex"}), "CODEX_": frozenset({"codex"}),
    "GEMINI_": frozenset({"agy"}), "GOOGLE_": frozenset({"agy"}),
    "DEEPSEEK_": frozenset({"pi"}), "OPENROUTER_": frozenset({"pi"}), "PI_": frozenset({"pi"}),
    **dict.fromkeys(("GITHUB_", "GH_", "GITLAB_", "NPM_", "PYPI_", "DOCKER_", "AZURE_", "HF_"), frozenset()),
}
_INTERPRETER_RESERVED_PREFIXES = ("PYTHON", "LD_", "DYLD_", "PYTEST_")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# Names the host's own session uses; forwarding one would hand a worker the host's control channel.
_ENV_RESERVED = ("ASW_", "CLAUDE_CODE_MESSAGING", "HC_TERMINAL", "HERDR_")
_TRUE_SWITCH_VALUES = frozenset({"1", "true", "yes"})


def _is_reserved_or_startup(name: str) -> bool:
    upper = name.upper()
    return (
        upper.startswith(_ENV_RESERVED)
        or upper in INTERPRETER_STARTUP_ENV_NAMES
        or upper.startswith(_INTERPRETER_RESERVED_PREFIXES)
    )


def _is_credential(name: str) -> bool:
    return name.upper() in ALL_HARNESS_ENV_NAMES or is_sensitive_env_name(name)


def _credential_owners(name: str) -> frozenset[str] | None:
    """The harnesses a credential name belongs to; empty for a generic service, ``None`` when unknown."""
    upper = name.upper()
    owners = {harness for harness, names in HARNESS_ENV_NAMES.items() if upper in names}
    if any(upper in extra for extra in CLAUDE_CLOUD_ENV_NAMES.values()):
        owners.add("claude")
    if owners or upper in KNOWN_CREDENTIAL_ENV_VARS:
        return frozenset(owners)
    return next((own for prefix, own in _CREDENTIAL_PREFIX_OWNERS.items() if upper.startswith(prefix)), None)


def _cloud_switch(harness: str, name: str) -> str | None:
    """The switch that must be on in the child's environment before ``harness`` may see ``name``."""
    if harness != "claude" or not _is_credential(name):
        return None
    upper = name.upper()
    listed = next((switch for switch, extra in CLAUDE_CLOUD_ENV_NAMES.items() if upper in extra), None)
    return listed or ("CLAUDE_CODE_USE_BEDROCK" if upper.startswith("AWS_") else None)


def _passthrough_problem(name: str, harness: str | None) -> str | None:
    """Why ``name`` may not be passed to every child (``harness=None``) or to the workers of ``harness``."""
    if _is_reserved_or_startup(name):
        return "is a host control or interpreter startup variable and cannot be passed"
    if not _is_credential(name):
        return None
    if harness is None:
        return "is a credential variable and cannot be set in global passthrough"
    owners = _credential_owners(name)
    if owners is not None and harness not in owners:
        return f"belongs to another harness or service and cannot be passed to {harness}"
    return None  # its own, or an unknown name the project owner authorized for this harness


def validate_env_names(
    names: Any, where: str, *, allowed_harness: str | None = None,
) -> tuple[str, ...]:
    """Variable *names* for a passthrough list. ``NAME=VALUE`` is rejected so no value sits in config."""
    if names is None:
        return ()
    if not isinstance(names, (list, tuple)):
        raise ValueError(f"{where} must be a list of variable names")
    for name in names:
        if not isinstance(name, str) or not _ENV_NAME.fullmatch(name):
            raise ValueError(f"{where} entries must be variable names, not values or patterns")
        problem = _passthrough_problem(name, allowed_harness)
        if problem:
            raise ValueError(f"{where}: {name} {problem}")
    return tuple(dict.fromkeys(names))


@dataclass(frozen=True)
class EnvPolicy:
    """Project passthrough: ``[env].passthrough`` for every child, ``[env.harness].<name>`` for one worker CLI.

    Validated here, so every instance is, and read-only afterwards. The filter checks the names again.
    """

    passthrough: tuple[str, ...] = ()
    by_harness: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.by_harness, Mapping):
            raise ValueError("[env.harness] must be a table")
        unknown = sorted(str(name) for name in self.by_harness if name not in SUPPORTED_HARNESSES)
        if unknown:
            raise ValueError(f"[env.harness] has unknown harnesses: {', '.join(unknown)}")
        by_harness = {
            name: validate_env_names(names, f"[env.harness].{name}", allowed_harness=name)
            for name, names in self.by_harness.items()
        }
        object.__setattr__(self, "passthrough", validate_env_names(self.passthrough, "[env].passthrough"))
        object.__setattr__(self, "by_harness", MappingProxyType(by_harness))


_NO_PASSTHROUGH = EnvPolicy()


def env_policy_from_config(config: dict[str, Any] | None) -> EnvPolicy:
    section = (config or {}).get("env", {})
    if not isinstance(section, dict):
        raise ValueError("[env] must be a table")
    return EnvPolicy(passthrough=section.get("passthrough"), by_harness=section.get("harness", {}))


def _filter_env(
    source: Mapping[str, str],
    allowed_names: Iterable[str],
    allowed_prefixes: tuple[str, ...] = BASE_ENV_PREFIXES,
    *,
    credentials: Iterable[str] = (),
    host_names: frozenset[str] = frozenset(),
) -> dict[str, str]:
    """The only place a child's variables are chosen, whoever starts the child.

    A credential passes only when ``credentials`` names it, never by prefix or by ``allowed_names``. Host
    control and startup names pass only through ``host_names``, and a proxy URL never with userinfo.
    """
    names, credentials = set(allowed_names), set(credentials)
    out: dict[str, str] = {}
    for key, value in source.items():
        if key not in host_names:
            if _is_reserved_or_startup(key):
                continue
            if _is_credential(key):
                if key not in credentials:
                    continue
            elif key not in names and not key.startswith(allowed_prefixes):
                if key.upper() not in PROXY_ENV_NAMES & names:  # Http_Proxy is as good as HTTP_PROXY
                    continue
        if is_proxy_env_name(key) and proxy_url_has_credentials(value):
            continue
        out[key] = value
    return out


def verification_env(
    source: Mapping[str, str] | None = None,
    *,
    env_policy: EnvPolicy | None = None,
) -> dict[str, str]:
    """The environment for replay, G3 and held-out runs: base names and project passthrough, no credentials."""
    source = os.environ if source is None else source
    policy = env_policy or _NO_PASSTHROUGH
    return _filter_env(source, BASE_ENV_NAMES | frozenset(policy.passthrough))


def _switched_on(source: Mapping[str, str], conditional: Mapping[str, Iterable[str]]) -> set[str]:
    """The conditional names whose switch is on in ``source``."""
    return {
        name
        for switch, extra in conditional.items()
        if source.get(switch, "").strip().lower() in _TRUE_SWITCH_VALUES
        for name in extra
    }


def worker_env_spec(
    harness: str,
    *,
    env_policy: EnvPolicy | None = None,
    source: Mapping[str, str] | None = None,
    include_credentials: bool = True,
) -> dict[str, Any]:
    """The names (and prefixes) a worker of ``harness`` may see: no values, so it can sit on a command line.

    Without ``source`` the cloud credentials stay under ``conditional``, for ``env_from_spec`` to decide
    in the environment the worker really starts in.
    """
    policy = env_policy or _NO_PASSTHROUGH
    names = BASE_ENV_NAMES | WORKER_ONLY_ENV_NAMES
    names |= {name for name in policy.passthrough if _passthrough_problem(name, None) is None}
    conditional: dict[str, set[str]] = {}
    if include_credentials:
        own = {name for name in policy.by_harness.get(harness, ()) if _passthrough_problem(name, harness) is None}
        own |= HARNESS_ENV_NAMES.get(harness, frozenset())
        if harness == "claude":
            conditional = {switch: set(extra) for switch, extra in CLAUDE_CLOUD_ENV_NAMES.items()}
        for name in own:
            switch = _cloud_switch(harness, name)  # naming a cloud credential does not switch that cloud on
            if switch:
                conditional[switch].add(name)
            else:
                names |= {name}
    if source is not None:
        names |= _switched_on(source, conditional)
        conditional = {}
    spec: dict[str, Any] = {"names": sorted(names), "prefixes": list(BASE_ENV_PREFIXES)}
    if conditional:
        spec["conditional"] = {switch: sorted(extra) for switch, extra in conditional.items()}
    return spec


def env_from_spec(spec: Mapping[str, Any], source: Mapping[str, str]) -> dict[str, str]:
    """Apply a ``worker_env_spec`` to the environment the worker starts in; its cloud switches count there."""
    names = {*spec["names"], *_switched_on(source, spec.get("conditional", {}))}
    return _filter_env(source, names, tuple(spec["prefixes"]), credentials=names)


def worker_env(
    harness: str,
    source: Mapping[str, str] | None = None,
    *,
    env_policy: EnvPolicy | None = None,
    include_credentials: bool = True,
) -> dict[str, str]:
    """The environment of a headless worker: verification set plus its own harness's credentials when authorized."""
    source = os.environ if source is None else source
    return env_from_spec(
        worker_env_spec(harness, env_policy=env_policy, include_credentials=include_credentials), source,
    )


# What a terminal runs: import asw from the directory named in the first argument (on the path only for
# that import, so nothing beside asw shadows the standard library) and hand over to ``exec_from_spec``.
ENV_SHIM = (
    "import sys;sys.path.insert(0,sys.argv[1]);import asw;del sys.path[0];"
    "from asw.policy import exec_from_spec;exec_from_spec(sys.argv[2],sys.argv[4:])"
)


def exec_from_spec(spec_json: str, command: list[str]) -> None:
    """Become ``command`` with this process's environment filtered by the spec, plus its isolation values."""
    spec = json.loads(spec_json)
    os.execvpe(command[0], command, {**env_from_spec(spec, os.environ), **spec["set"]})


def terminal_command(
    harness: str,
    isolation: Mapping[str, str],
    command: list[str],
    *,
    env_policy: EnvPolicy | None = None,
    include_credentials: bool = True,
) -> list[str]:
    """``command`` wrapped so a herdr-core terminal gives the worker the same allowlist as a headless spawn.

    The command line holds names and asw's own isolation values, never a value from the environment.
    """
    spec = {
        **worker_env_spec(harness, env_policy=env_policy, include_credentials=include_credentials),
        "set": dict(isolation),
    }
    package_parent = stable_path(Path(__file__).resolve().parents[1])
    return [stable_path(sys.executable), "-I", "-c", ENV_SHIM, package_parent,
            json.dumps(spec, sort_keys=True), "--", *command]


_HELPER_BASE_NAMES = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "TMPDIR", "TZ", "LANG", "LANGUAGE",
    "DEVELOPER_DIR", "SDKROOT", "SYSTEMROOT", "COMSPEC",
})


def system_helper_env(
    source: Mapping[str, str] | None = None,
    *,
    extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Minimal environment for system utilities like ``ps`` and ``mount`` (no credentials)."""
    source = os.environ if source is None else source
    env = _filter_env(source, _HELPER_BASE_NAMES, ("LC_",))
    if extra:
        env.update(extra)
    return env


def git_helper_env(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """Minimal environment for git helper subprocesses (no credentials, no prompt, no startup hijacks)."""
    source = os.environ if source is None else source
    # SSH_AUTH_SOCK is a live signing capability, kept on purpose: git may need it for SSH remotes and signed
    # commits. These are asw's own git calls; no worker, replay or G3 child gets it by default.
    git_names = _HELPER_BASE_NAMES | {
        "GIT_CEILING_DIRECTORIES", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM",
        "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL",
        "SSL_CERT_FILE", "SSL_CERT_DIR", "SSH_AUTH_SOCK",
    }
    env = _filter_env(source, git_names, ("LC_",))
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    return env


def herdr_helper_env(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """Minimal environment for ``herdr-core`` control calls (control socket only, no provider credentials)."""
    source = os.environ if source is None else source
    return _filter_env(
        source, _HELPER_BASE_NAMES | {"TERM", "COLORTERM"},
        host_names=frozenset({"HC_TERMINAL_SOCKET", "HC_TERMINAL_ID", "HERDR_ENV"}),
    )


def build_isolated_env(
    mission_id: str, role: str, spawn_token: str, slot_index: int, tmp_root: Path,
) -> dict[str, str]:
    directory = tmp_root.resolve() / _role_component(role)
    private_mkdir(directory.parent)
    for existing in directory.parent.iterdir():
        _reject_case_collision(role, existing.name)
    if directory.is_symlink():
        raise ValueError(f"Worker temporary directory is a symlink: {directory}")
    private_mkdir(directory)
    for existing in directory.parent.iterdir():
        _reject_case_collision(role, existing.name)
    return {
        "ASW_MISSION_ID": mission_id,
        "ASW_ROLE": role,
        "ASW_SPAWN_TOKEN": spawn_token,
        "TMPDIR": str(directory),
        "PORT_OFFSET": str(slot_index * 100),
    }
