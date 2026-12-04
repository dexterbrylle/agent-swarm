import pytest

from asw.policy import (
    assert_cross_vendor,
    build_worker_policy,
    build_worker_prompt,
    compile_harness_guard,
    load_config,
    resolve_harness,
)
from asw.schema import EnforcementGrade
from asw.spawn import build_headless_command


NATIVE_HARNESSES = (("anthropic", "claude"), ("openai", "codex"), ("google", "agy"), ("deepseek", "pi"))


@pytest.mark.parametrize(("family", "harness"), NATIVE_HARNESSES)
@pytest.mark.parametrize("effort", [None, "medium", "max"])
def test_w23_headless_effort_flags(tmp_path, family, harness, effort):
    policy = build_worker_policy("scout", "review", family, "model", effort=effort)
    guard = compile_harness_guard(policy, tmp_path)
    command = build_headless_command(policy, guard, tmp_path / "brief.md")
    assert command[0] == harness
    if effort is None:
        assert not {"--effort", "--thinking", "-c"}.intersection(command)
    elif harness == "codex":
        value = "xhigh" if effort == "max" else effort
        assert command[command.index("-c") + 1] == f'model_reasoning_effort="{value}"'
    else:
        flag = "--thinking" if harness == "pi" else "--effort"
        assert command[command.index(flag) + 1] == effort


@pytest.mark.parametrize("domain", ["codebase_readonly", "review", "codebase_write", "tests", "docs"])
def test_w23_pi_containment_flags_follow_domain(tmp_path, domain):
    policy = build_worker_policy("scout", domain, "deepseek", "model")
    guard = compile_harness_guard(policy, tmp_path)
    command = build_headless_command(policy, guard, tmp_path / "brief.md")
    expected = ("-e", str(guard.hook_path))
    if domain in ("codebase_readonly", "review"):
        expected += ("--tools", "read,grep,find,ls", "--no-mcp")
    else:
        assert "--tools" not in command and "--no-mcp" not in command
    assert guard.cli_flags == expected
    assert tuple(command[5:5 + len(expected)]) == expected


@pytest.mark.parametrize("domain", ["codebase_readonly", "review", "codebase_write", "tests", "docs"])
@pytest.mark.parametrize(("family", "harness"), NATIVE_HARNESSES)
def test_w24_grades_and_agy_flags(tmp_path, family, harness, domain):
    read_only = domain in ("codebase_readonly", "review")
    expected = {
        "claude": EnforcementGrade.HOOK,
        "codex": EnforcementGrade.OS_SANDBOX,
        "agy": EnforcementGrade.HOOK if read_only else EnforcementGrade.ADVISORY,
        "pi": EnforcementGrade.HOOK if read_only else EnforcementGrade.ADVISORY,
    }[harness]
    policy = build_worker_policy("scout", domain, family, "model")
    artifact = compile_harness_guard(policy, tmp_path)
    assert policy.enforcement_grade is artifact.enforcement_grade is expected
    if harness == "agy":
        assert artifact.cli_flags == (("--mode", "plan", "--sandbox") if read_only else ("--sandbox",))
        assert artifact.config_path is None
        brief = build_worker_prompt("prefix", policy, "Read the spec.")
        assert ("Plan mode denies shell commands." in brief) is read_only


@pytest.mark.parametrize(("family", "native"), NATIVE_HARNESSES)
@pytest.mark.parametrize("configured_harness", ["claude", "codex", "agy", "pi", "other"])
def test_w25_families_route_only_to_native_or_pi(family, native, configured_harness):
    assert resolve_harness(family, {}) == native
    config = {"harnesses": {family: configured_harness}}
    if configured_harness in (native, "pi"):
        assert resolve_harness(family, config) == configured_harness
    else:
        with pytest.raises(ValueError, match=f"{family}.*{configured_harness}"):
            resolve_harness(family, config)


def test_w25_role_profile_overrides_provider_route():
    config = load_config()
    config["harnesses"]["anthropic"] = "pi"
    config["roles"]["scout"]["harness"] = "claude"
    default = build_worker_policy("author", "codebase_write", "anthropic", "model", config=config)
    override = build_worker_policy("reader", "review", "anthropic", role_profile="scout", config=config)
    assert (default.provider_family, default.harness) == ("anthropic", "pi")
    assert (override.provider_family, override.harness) == ("anthropic", "claude")
    config["roles"]["scout"]["harness"] = "codex"
    with pytest.raises(ValueError, match="anthropic.*codex"):
        build_worker_policy("scout", "review", "anthropic", "model", config=config)


def test_w25_cross_vendor_check_uses_family_for_pi_routes():
    config = load_config()
    config["harnesses"]["anthropic"] = "pi"
    config["harnesses"]["openai"] = "pi"
    author = build_worker_policy("author", "codebase_write", "anthropic", "model", config=config)
    reviewer = build_worker_policy("reviewer", "review", "openai", "model", config=config)
    assert author.harness == reviewer.harness == "pi"
    assert_cross_vendor(author.provider_family, reviewer.provider_family)
    with pytest.raises(ValueError, match="different provider families"):
        assert_cross_vendor(author.provider_family, "anthropic")
