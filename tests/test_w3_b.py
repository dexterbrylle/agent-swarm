"""W3.3 portable defaults, panel validation, and harness model selection."""

import json

import pytest

from asw import cli
from asw.policy import (
    build_worker_policy,
    compile_harness_guard,
    load_config,
    resolve_config,
    strip_vendor_labels,
)
from asw.schema import BudgetConfig
from asw.spawn import build_headless_command


@pytest.mark.parametrize("panels", [
    {"interrogate": ["anthropic", "openai"]},
    {"arena": ["anthropic", "openai", "deepseek"], "arena_judge": ["google", "anthropic"]},
])
def test_valid_panels(tmp_path, panels):
    path = tmp_path / "override.toml"
    entries = "".join(f"{name} = {json.dumps(families)}\n" for name, families in panels.items())
    path.write_text("[panels]\n" + entries)
    assert load_config(path)["panels"] == panels
    resolved = resolve_config(tmp_path, explicit=path)
    assert {name: resolved["panels"][name] for name in panels} == panels


@pytest.mark.parametrize("contents", [
    '[panels]\narena = ["anthropic"]\n',
    '[panels]\narena = ["anthropic", "anthropic"]\n',
    '[panels]\narena = ["anthropic", "unknown"]\n',
    '[panels]\narena = ["anthropic", ["openai"]]\n',
    '[panels]\narena = "anthropic"\n',
    'panels = []\n',
    '[panels]\narena = ["anthropic", "openai", "google"]\narena_judge = ["google", "anthropic"]\n',
])
def test_invalid_panels(tmp_path, contents):
    path = tmp_path / "override.toml"
    path.write_text(contents)
    with pytest.raises(ValueError, match="panels"):
        load_config(path)
    with pytest.raises(ValueError, match="panels"):
        resolve_config(tmp_path, explicit=path)


def test_panel_validation_uses_the_final_layers(tmp_path):
    xdg = tmp_path / "xdg"
    user_config = xdg / "agent-swarm" / "agentswarm.toml"
    user_config.parent.mkdir(parents=True)
    user_config.write_text('[panels]\narena = ["google", "deepseek", "anthropic"]\n')
    env = {"HOME": str(tmp_path / "home"), "XDG_CONFIG_HOME": str(xdg)}
    with pytest.raises(ValueError, match="arena_judge"):
        resolve_config(tmp_path, env=env)

    (tmp_path / "agentswarm.toml").write_text('[panels]\narena_judge = ["openai", "google"]\n')
    assert resolve_config(tmp_path, env=env)["panels"]["arena_judge"] == ["openai", "google"]


def test_cli_reports_invalid_panel_as_validation_error(tmp_path, capsys):
    config = tmp_path / "override.toml"
    config.write_text('[panels]\narena = ["anthropic"]\n')
    flags = ["--mission-id", "m1", "--squad-dir", str(tmp_path / "squad")]
    assert cli.main(["init", *flags, "--objective", "read files", "--done", "summarize"]) == 0
    capsys.readouterr()
    assert cli.main(["plan", *flags, "--pair", "anthropic:openai", "--config", str(config)]) == 2
    error = json.loads(capsys.readouterr().out)
    assert error["error"] == "ValueError" and "panels" in error["message"]


@pytest.mark.parametrize(("family", "harness"), [
    ("anthropic", "claude"), ("openai", "codex"), ("google", "agy"), ("deepseek", "pi"),
])
def test_default_omits_model_flag_for_every_harness(tmp_path, family, harness):
    config = resolve_config(tmp_path, env={"HOME": str(tmp_path)})
    policy = build_worker_policy("scout", "review", family, "default", config=config)
    guard = compile_harness_guard(policy, tmp_path)
    command = build_headless_command(policy, guard, tmp_path / "brief.md")
    assert command[0] == harness
    assert "--model" not in command


def test_redaction_keeps_default():
    assert strip_vendor_labels("opus and default") == "[REDACTED_VENDOR] and default"


def test_default_token_budget():
    assert BudgetConfig().max_tokens == 60_000_000


def test_bundled_portable_defaults(tmp_path):
    config = resolve_config(tmp_path, env={"HOME": str(tmp_path)})
    assert config["runtime"]["worktree_root"] == "~/.local/share/agent-swarm/worktrees"
    assert config["panels"] == {
        "arena": ["anthropic", "openai"],
        "arena_judge": ["google", "deepseek", "anthropic"],
        "interrogate": ["anthropic", "openai"],
    }
    aliases = {"lead": "opus", "scout": "haiku", "worker": "sonnet", "challenger": "opus", "judge": "opus"}
    for role, alias in aliases.items():
        settings = config["roles"][role]
        models = {family: spec["model"] for family, spec in settings["models"].items()}
        assert models == {"anthropic": alias, "openai": "default", "google": "default", "deepseek": "default"}
        assert settings["model"] == models[settings["provider_family"]]
