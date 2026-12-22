import hashlib
import json
import shlex
import shutil
import stat
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401  (suite isolation: git/asw never walk above the temp root)

import asw.policy as policy_module
from asw.policy import (
    assert_cross_vendor,
    build_isolated_env,
    build_shared_prefix,
    build_worker_policy,
    build_worker_prompt,
    compile_harness_guard,
    enforce_inline_caps,
    load_config,
    resolve_harness,
    resolve_role_model,
    strip_vendor_labels,
)
from asw.schema import EnforcementGrade

ROOT = Path(__file__).resolve().parents[1]


def test_config_fallback_matches_standard_parser(monkeypatch):
    path = ROOT / "agentswarm.toml"
    tomllib = pytest.importorskip("tomllib")
    expected = tomllib.loads(path.read_text(encoding="utf-8"))
    monkeypatch.setattr(policy_module, "tomllib", None)
    assert load_config(path) == expected
    assert expected["domains"]["review"]["read_only"] is True


@pytest.mark.parametrize("role", ["lead", "scout", "worker", "challenger", "judge"])
@pytest.mark.parametrize("provider", ["anthropic", "openai", "google", "pi"])
def test_resolve_role_model_uses_provider_settings(role, provider):
    config = load_config(ROOT / "agentswarm.toml")
    settings = config["roles"][role]["models"][provider]
    assert resolve_role_model(role, f" {provider.upper()} ", config=config) == (
        provider, settings["model"], settings.get("effort", config["roles"][role]["effort"]),
    )


def test_load_config_uses_bundled_defaults_outside_the_repo(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert not (tmp_path / "agentswarm.toml").exists()
    config = load_config()
    assert config["runtime"]["worktree_root"] == "~/.local/share/agent-swarm/worktrees"
    assert config["roles"]["worker"]["models"]["pi"]["model"] == "default"


def test_two_vendor_panels_parse_with_the_python_310_fallback(tmp_path, monkeypatch):
    (tmp_path / "agentswarm.toml").write_text(
        '[panels]\narena = ["anthropic", "openai"]\ninterrogate = ["openai", "google"]\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(policy_module, "tomllib", None)
    assert load_config()["panels"] == {
        "arena": ["anthropic", "openai"],
        "interrogate": ["openai", "google"],
    }


def test_resolve_role_model_overrides_take_precedence():
    assert resolve_role_model("worker", "openai", model_override="custom", effort_override="") == (
        "openai", "custom", "",
    )
    assert resolve_role_model("worker", "openai", effort_override="max") == ("openai", "gpt-6.2-sol", "max")
    assert resolve_role_model("worker", "openai", model_override="custom") == ("openai", "custom", "low")


def test_resolve_role_model_supports_legacy_role_defaults():
    config = {"roles": {"worker": {"provider_family": "anthropic", "model": "sonnet", "effort": "high"}}}
    assert resolve_role_model("worker", config=config) == ("anthropic", "sonnet", "high")
    assert resolve_role_model("coder", "openai", config=config, model_override="custom") == (
        "openai", "custom", "high",
    )
    with pytest.raises(ValueError, match="Unknown role profile"):
        resolve_role_model("coder", "openai", config=config)
    with pytest.raises(ValueError, match="No model configured for role 'worker' and provider 'openai'"):
        resolve_role_model("worker", "openai", config=config)


def test_resolve_role_model_allows_a_decoupled_harness_but_rejects_unknown_ones():
    config = load_config(ROOT / "agentswarm.toml")
    config["harnesses"]["openai"] = "pi"
    assert resolve_role_model("worker", "openai", config=config) == ("openai", "gpt-6.2-sol", "low")
    config["harnesses"]["openai"] = "bogus"
    with pytest.raises(ValueError, match="Unknown harness: bogus"):
        resolve_role_model("worker", "openai", config=config)


def test_build_worker_policy_resolves_configured_model_and_effort():
    policy = build_worker_policy("worker", "codebase_write", "openai", model=None)
    assert (policy.provider_family, policy.harness, policy.model, policy.effort) == (
        "openai", "codex", "gpt-6.2-sol", "low",
    )
    policy = build_worker_policy("coder", "codebase_write", "google", role_profile="worker", effort="max")
    assert (policy.role, policy.model, policy.effort) == ("coder", "gemini-4-neon-high", "max")


def test_strip_vendor_labels_redacts_configured_models():
    config = load_config(ROOT / "agentswarm.toml")
    for role in config["roles"].values():
        for settings in role["models"].values():
            model = settings["model"]
            if model != "default":
                assert set(strip_vendor_labels(model).split("/")) == {"[REDACTED_VENDOR]"}
    assert strip_vendor_labels("default") == "default"
    assert strip_vendor_labels("deepseek/deepseek-v4-pro") == "[REDACTED_VENDOR]/[REDACTED_VENDOR]"


@pytest.mark.parametrize(("family", "harness"), [
    ("anthropic", "claude"), ("openai", "codex"), ("google", "agy"), ("pi", "pi"),
])
def test_native_harness_resolution(family, harness):
    assert resolve_harness(f" {family.upper()} ", load_config()) == harness


def test_harness_resolution_routes_any_family_through_any_supported_cli():
    assert resolve_harness("openai", {"harnesses": {"openai": "pi"}}) == "pi"
    assert resolve_harness("anthropic", {"harnesses": {"anthropic": "codex"}}) == "codex"
    assert resolve_harness("anthropic", None, harness_override=" Pi ") == "pi"
    for bad_provider in ("unknown", "deepseek"):
        with pytest.raises(ValueError, match="Unknown provider"):
            resolve_harness(bad_provider)
    for bad in ("bogus", " "):
        with pytest.raises(ValueError, match="Unknown harness"):
            resolve_harness("anthropic", {"harnesses": {"anthropic": bad}})
    with pytest.raises(ValueError, match=r"\[harnesses\] must be a table"):
        resolve_harness("anthropic", {"harnesses": ["pi"]})


@pytest.mark.parametrize("tool", ["Bash", " bash ", "Bash(ls:*)"])
def test_read_only_policy_rejects_shell_tools(tool):
    with pytest.raises(ValueError, match="Read-only"):
        build_worker_policy("scout", "codebase_readonly", "anthropic", "haiku", allowed_tools=[tool])


@pytest.mark.parametrize("tool", ["NotebookEdit", "MultiEdit", "Write", "Edit", "mcp__example__read"])
def test_read_only_policy_rejects_tools_outside_positive_allowlist(tool):
    with pytest.raises(ValueError, match="Read-only"):
        build_worker_policy("scout", "review", "anthropic", "haiku", allowed_tools=[tool])


def test_claude_hook_blocks_disallowed_tools_and_commands(tmp_path):
    policy = build_worker_policy("coder", "codebase_write", "anthropic", "sonnet")
    artifact = compile_harness_guard(policy, tmp_path / "guard files")
    assert policy.enforcement_grade is artifact.enforcement_grade is EnforcementGrade.ADVISORY
    assert artifact.cli_flags == (
        "--allowedTools", ",".join((*policy.allowed_tools, "StructuredOutput")),
        "--settings", str(artifact.config_path),
        "--permission-mode", "dontAsk",
    )
    assert stat.S_IMODE(artifact.hook_path.stat().st_mode) == 0o500
    for path in (artifact.config_path, artifact.policy_path):
        assert stat.S_IMODE(path.stat().st_mode) == 0o400

    settings = json.loads(artifact.config_path.read_text())
    command = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    for tool, tool_input, exit_code in [
        ("Read", {"file_path": "app.py"}, 0),
        ("Bash", {"command": "python -m pytest"}, 0),
        ("WebFetch", {}, 2),
        ("Bash", {"command": "rm  -rf build"}, 2),
        ("Bash", {"command": "curl https://example.test"}, 2),
        ("Bash", {}, 2),
    ]:
        check = subprocess.run(
            shlex.split(command),
            input=json.dumps({"tool_name": tool, "tool_input": tool_input}),
            text=True, capture_output=True, timeout=5,
        )
        assert check.returncode == exit_code, check.stderr
        if exit_code:
            assert check.stderr


def test_claude_hook_blocks_bash_for_read_only_workers(tmp_path):
    policy = build_worker_policy("scout", "review", "anthropic", "haiku")
    artifact = compile_harness_guard(policy, tmp_path)
    for tool, expected in [("Read", 0), ("Bash", 2)]:
        check = subprocess.run(
            [str(artifact.hook_path)],
            input=json.dumps({"tool_name": tool, "tool_input": {"command": "ls"}}),
            text=True, capture_output=True, timeout=5,
        )
        assert check.returncode == expected, check.stderr
    with pytest.raises(ValueError, match="Bash"):
        compile_harness_guard(replace(policy, allowed_tools=("Bash",)), tmp_path)


def test_claude_hook_allows_structured_output_on_read_only_workers(tmp_path):
    policy = build_worker_policy("scout", "review", "anthropic", "haiku")
    artifact = compile_harness_guard(policy, tmp_path)
    assert "StructuredOutput" in artifact.cli_flags[1].split(",")
    assert "StructuredOutput" in json.loads(artifact.policy_path.read_text())["allowed_tools"]
    for tool, tool_input, expected in [
        ("StructuredOutput", {"role": "scout", "status": "PASS", "summary": "ok"}, 0),
        ("Write", {"file_path": "x"}, 2),
        ("Edit", {"file_path": "x", "old_string": "a", "new_string": "b"}, 2),
        ("Bash", {"command": "ls"}, 2),
    ]:
        check = subprocess.run(
            [str(artifact.hook_path)],
            input=json.dumps({"tool_name": tool, "tool_input": tool_input}),
            text=True, capture_output=True, timeout=5,
        )
        assert check.returncode == expected, (tool, check.stderr)


@pytest.mark.parametrize(("domain", "mode"), [
    ("codebase_readonly", "read-only"), ("codebase_write", "workspace-write"),
])
def test_codex_sandbox_flags(tmp_path, domain, mode):
    codex = compile_harness_guard(build_worker_policy("coder", domain, "openai", "codex"), tmp_path)
    assert codex.cli_flags == ("--sandbox", mode)
    assert codex.enforcement_grade is EnforcementGrade.OS_SANDBOX


def test_agy_read_only_uses_plan_mode_and_sandbox_without_invented_settings(tmp_path):
    agy = compile_harness_guard(build_worker_policy("scout", "codebase_readonly", "google", "gemini"), tmp_path)
    assert agy.cli_flags == ("--mode", "plan", "--sandbox", "--settings", str(agy.config_path))
    assert agy.enforcement_grade is EnforcementGrade.HOOK
    assert json.loads(agy.config_path.read_text()) == {}
    assert stat.S_IMODE(agy.config_path.stat().st_mode) == 0o400


def test_agy_write_is_sandboxed_but_not_os_isolated(tmp_path):
    agy = compile_harness_guard(build_worker_policy("coder", "codebase_write", "google", "gemini"), tmp_path)
    assert agy.cli_flags == ("--mode", "auto", "--sandbox", "--settings", str(agy.config_path))
    assert agy.enforcement_grade is EnforcementGrade.ADVISORY
    assert json.loads(agy.config_path.read_text()) == {}


def test_agy_write_without_bash_uses_accept_edits_mode(tmp_path):
    docs = build_worker_policy("writer", "docs", "google", "gemini")
    assert "Bash" not in docs.allowed_tools
    agy = compile_harness_guard(docs, tmp_path)
    assert agy.cli_flags[:2] == ("--mode", "accept-edits")


@pytest.mark.parametrize(("domain", "expected"), [
    ("codebase_readonly", EnforcementGrade.HOOK),
    ("codebase_write", EnforcementGrade.ADVISORY),
])
def test_containment_grades_match_real_enforcement(domain, expected):
    for family, model in (("anthropic", "haiku"), ("pi", "deepseek-v4"), ("google", "gemini")):
        assert build_worker_policy("reviewer", domain, family, model).enforcement_grade is expected


def test_pi_emits_tool_call_extension(tmp_path):
    policy = build_worker_policy("challenger", "review", "pi", "deepseek-v4")
    artifact = compile_harness_guard(policy, tmp_path)
    assert artifact.hook_path.name == "guard.mjs"
    assert artifact.cli_flags == ("-e", str(artifact.hook_path))
    assert artifact.enforcement_grade is EnforcementGrade.HOOK
    assert stat.S_IMODE(artifact.hook_path.stat().st_mode) == 0o400
    assert 'pi.on("tool_call", ' in artifact.hook_path.read_text()
    data = json.loads(artifact.policy_path.read_text())
    assert data["allowed_tools"] == ["read", "find", "grep"]
    assert data["denied_tools"] == ["bash", "edit", "write"]


def test_pi_guard_rejects_unknown_and_denied_mapped_tools(tmp_path):
    unknown = build_worker_policy("coder", "codebase_write", "pi", "deepseek-v4", allowed_tools=["WebFetch"])
    with pytest.raises(ValueError, match="No pi tool for 'WebFetch'"):
        compile_harness_guard(unknown, tmp_path)
    assert not (tmp_path / "coder").exists()

    denied = replace(
        build_worker_policy("coder", "codebase_write", "pi", "deepseek-v4", allowed_tools=["Read", "Glob"]),
        denied_tools=("Glob",),
    )
    artifact = compile_harness_guard(denied, tmp_path)
    assert json.loads(artifact.policy_path.read_text())["denied_tools"] == ["find"]
    check = subprocess.run(
        [str(artifact.hook_path.with_name("pre_tool_use.py"))],
        input=json.dumps({"tool_name": "find", "tool_input": {}}),
        text=True, capture_output=True, timeout=5,
    )
    assert check.returncode == 2
    assert "Tool blocked by worker policy" in check.stderr


def test_role_harness_and_override_route_the_cli():
    config = load_config(ROOT / "agentswarm.toml")
    config["roles"]["worker"]["harness"] = "pi"
    policy = build_worker_policy("worker", "codebase_write", "openai", config=config)
    assert (policy.provider_family, policy.harness) == ("openai", "pi")
    override = build_worker_policy("worker", "codebase_write", "openai", config=config, harness_override="claude")
    assert override.harness == "claude"
    config["harnesses"]["openai"] = "agy"
    routed = build_worker_policy(
        "coder", "codebase_write", "openai", "gpt", config=config, role_profile="worker",
    )
    assert routed.harness == "pi"


def test_cross_vendor_stays_strict_when_harnesses_are_routed():
    config = load_config(ROOT / "agentswarm.toml")
    config["harnesses"]["openai"] = "pi"
    author = build_worker_policy("author", "codebase_write", "openai", "gpt", config=config)
    reviewer = build_worker_policy(
        "reviewer", "review", "openai", "gpt", config=config, harness_override="codex",
    )
    assert (author.harness, reviewer.harness) == ("pi", "codex")
    with pytest.raises(ValueError, match="different provider families"):
        assert_cross_vendor(author.provider_family, reviewer.provider_family)


def test_cross_vendor_check_compares_provider_families_not_harnesses():
    author = build_worker_policy("author", "codebase_write", "anthropic", "sonnet")
    reviewer = replace(author, role="reviewer", provider_family=" AnThRoPiC ", harness="pi")
    assert reviewer.harness != author.harness
    with pytest.raises(ValueError, match="different provider families"):
        assert_cross_vendor(author.provider_family, reviewer.provider_family)
    assert_cross_vendor("anthropic", "pi")


def test_strip_vendor_labels_matches_models_and_preserves_other_words():
    labels = (
        "Claude-Opus-4.6 Anthropic Opus Sonnet Haiku OpenAI GPT-5.4 Codex Google "
        "Gemini2 Gemini-Flash Antigravity Agy DeepSeek-V4 Pi"
    )
    assert strip_vendor_labels(labels).split() == ["[REDACTED_VENDOR]"] * len(labels.split())
    assert strip_vendor_labels("pilot and pipeline") == "pilot and pipeline"


def test_prompt_prefix_is_byte_identical_across_disjoint_workers():
    prefix = build_shared_prefix("Read the brief.", "Audit café", "Checks pass", "WorkerResult", "Global domains")
    scout = build_worker_policy("scout", "review", "anthropic", "haiku", allowed_tools=["Read"])
    coder = build_worker_policy("coder", "tests", "openai", "codex", allowed_tools=["Edit"])
    prompt_a = build_worker_prompt(prefix, scout, "Read the API.")
    prompt_b = build_worker_prompt(prefix, coder, "Edit the tests.")
    assert prompt_a[:len(prefix)] == prompt_b[:len(prefix)] == prefix
    assert prompt_a.encode().startswith(prefix.encode())
    assert prompt_b.encode().startswith(prefix.encode())
    assert "Read the API." in prompt_a[len(prefix):]
    assert "Edit the tests." in prompt_b[len(prefix):]
    assert "Allowed tools: Read" in prompt_a[len(prefix):]
    assert "Allowed tools: Edit" in prompt_b[len(prefix):]


def test_inline_caps_spill_full_output_and_preserve_hash(tmp_path):
    outputs = {f"worker-{index}": ("é" + str(index)) * 2450 for index in reversed(range(6))}
    results = enforce_inline_caps(outputs, tmp_path)
    assert list(results) == sorted(outputs)
    assert [len(item["inline"]) for item in results.values()] == [2000, 2000, 2000, 0, 0, 0]
    for role, item in results.items():
        original = outputs[role]
        assert item == {
            "inline": original[:len(item["inline"])],
            "truncated": True,
            "spill_path": str(tmp_path / f"{role}.txt"),
            "sha256": hashlib.sha256(original.encode()).hexdigest(),
            "original_chars": 4900,
        }
        assert Path(item["spill_path"]).read_bytes() == original.encode()


def test_inline_caps_leave_fitting_output_inline(tmp_path):
    result = enforce_inline_caps({"first": "abc", "second": "xy"}, tmp_path, per_worker_cap=3, wave_cap=4)
    assert result["first"]["inline"] == "abc"
    assert result["first"]["spill_path"] is None
    assert result["first"]["truncated"] is False
    assert result["second"]["inline"] == "x"


def test_isolated_env_assigns_separate_temporary_paths_and_ports(tmp_path):
    first = build_isolated_env("mission", "first", "token-1", 0, tmp_path)
    second = build_isolated_env("mission", "second", "token-2", 1, tmp_path)
    assert first == {
        "ASW_MISSION_ID": "mission", "ASW_ROLE": "first", "ASW_SPAWN_TOKEN": "token-1",
        "TMPDIR": str(tmp_path / "first"), "PORT_OFFSET": "0",
    }
    assert second["ASW_SPAWN_TOKEN"] == "token-2"
    assert second["TMPDIR"] == str(tmp_path / "second")
    assert second["PORT_OFFSET"] == "100"
    assert Path(first["TMPDIR"]).is_dir() and Path(second["TMPDIR"]).is_dir()


BLOCKED_COMMANDS = [
    "rm -fr /", "rm -r build", "rm -R build", "rm -f file", "rm -r -f build",
    "rm --recursive build", "rm --force file", "git push origin main --force",
    "git push origin main", "git -C . push origin main", "git reset --hard",
    "git clean -fd", "curl${IFS}http://x", "find / -delete", "find . -exec rm {} +",
    "echo ok; rm -fr build", "true && git push origin main", "false || rm -f file",
    "echo ok | curl http://x", "true\nrm -R build", "echo $(rm -fr build)",
    'echo "\x60rm -fr build\x60"', 'echo "unclosed',
    *[f"{verb} example.test" for verb in (
        "curl", "wget", "scp", "sftp", "rsync", "ssh", "nc", "ncat", "netcat", "mkfs", "dd",
    )],
]


def test_claude_hook_inspects_shell_segments(tmp_path):
    policy = build_worker_policy("coder", "codebase_write", "anthropic", "sonnet")
    hook_path = compile_harness_guard(policy, tmp_path).hook_path

    def check(payload):
        return subprocess.run(
            [str(hook_path)], input=payload, text=True, capture_output=True, timeout=5,
        )

    results = [
        (command, check(json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})))
        for command in BLOCKED_COMMANDS
    ]
    assert [(command, result.returncode) for command, result in results if result.returncode != 2] == []


def test_claude_hook_fails_closed_on_recursion_error(tmp_path):
    policy = build_worker_policy("coder", "codebase_write", "anthropic", "sonnet")
    hook_path = compile_harness_guard(policy, tmp_path).hook_path
    nested = subprocess.run(
        [str(hook_path)], input="[" * 200_000 + "]" * 200_000,
        text=True, capture_output=True, timeout=5,
    )
    assert nested.returncode == 2, nested.stderr
    assert "hook error: RecursionError" in nested.stderr


def test_pi_hook_inspects_shell_commands(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Pi extension runtime requires Node")
    policy = build_worker_policy("coder", "codebase_write", "pi", "deepseek-v4")
    extension = compile_harness_guard(policy, tmp_path).hook_path
    script = """
import fs from "node:fs";
let check;
const { default: guard } = await import(process.argv[1]);
guard({ on: (name, handler) => { if (name === "tool_call") check = handler; } });
const commands = JSON.parse(fs.readFileSync(0, "utf8"));
const blocked = commands.map(command => check({ toolName: "bash", input: { command } })?.block === true);
console.log(JSON.stringify(blocked));
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", script, str(extension)],
        input=json.dumps(["python -m pytest", "git status && echo ok", *BLOCKED_COMMANDS]),
        text=True, capture_output=True, check=True, timeout=15,
    )
    assert json.loads(result.stdout) == [False, False, *([True] * len(BLOCKED_COMMANDS))]


@pytest.mark.parametrize(("author", "reviewer"), [
    ("claude", "pi"), ("anthropic", "deepseek"), ("deepseek", "anthropic"), ("anthropic", "anthropic\u200b"),
])
def test_cross_vendor_rejects_unknown_provider_labels(author, reviewer):
    with pytest.raises(ValueError, match="Unknown provider"):
        assert_cross_vendor(author, reviewer)


def test_extended_vendor_redaction():
    labels = [
        "claude_opus", "o1", "o1-preview", "o1-mini", "o3", "o3-mini", "gpt4o",
        "gpt 5", "chatgpt", "llama", "mistral", "qwen", "grok",
    ]
    assert strip_vendor_labels(", ".join(labels)) == ", ".join(["[REDACTED_VENDOR]"] * len(labels))
    assert strip_vendor_labels("blooming pilot goggles") == "blooming pilot goggles"


def test_spills_reject_case_collisions_before_writing(tmp_path):
    with pytest.raises(ValueError, match="Case-colliding role names"):
        enforce_inline_caps({"Worker": "A", "worker": "B"}, tmp_path, per_worker_cap=0)
    assert list(tmp_path.iterdir()) == []


def test_isolated_env_rejects_case_collisions(tmp_path):
    build_isolated_env("mission", "Worker", "token-1", 0, tmp_path)
    with pytest.raises(ValueError, match="Case-colliding role names"):
        build_isolated_env("mission", "worker", "token-2", 1, tmp_path)
    assert [path.name for path in tmp_path.iterdir()] == ["Worker"]
