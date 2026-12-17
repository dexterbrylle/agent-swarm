"""Workers and verification get an environment allowlist: no host secret reaches a child or the ledger."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, herdr, verify
from asw.policy import (
    EnvPolicy, build_worker_policy, env_policy_from_config, load_config, validate_env_names,
    verification_env, worker_env,
)
from asw.spawn import spawn_worker, wait_worker
from asw.store import LedgerStore
from test_spawn_and_invariants import FakeHerdr

REPO = Path(__file__).resolve().parents[1]
CONFIG = load_config(REPO / "agentswarm.toml")
SECRETS = {
    "ANTHROPIC_API_KEY": "synthetic-anthropic-0001",
    "OPENAI_API_KEY": "synthetic-openai-0002",
    "GEMINI_API_KEY": "synthetic-gemini-0003",
    "DEEPSEEK_API_KEY": "synthetic-deepseek-0004",
    "MY_SECRET": "synthetic-project-0005",
    "AWS_SECRET_ACCESS_KEY": "synthetic-aws-0006",
}
SETTING = "ordinary-project-setting"
DUMP = "import json, os, sys; json.dump(dict(os.environ), open(sys.argv[1], 'w'))"


@pytest.fixture(autouse=True)
def secrets(monkeypatch):
    for name, value in SECRETS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("MY_PROJECT_SETTING", SETTING)


@pytest.fixture
def mission(tmp_path, capsys):
    squad = tmp_path / "squad"
    assert cli.main(["start", "o", "--mission-id", "m1", "--squad-dir", str(squad), "--done", "d",
                     "--base", str(tmp_path)]) == 0
    capsys.readouterr()
    return LedgerStore(squad)


def run_dump(store, tmp_path, provider, model, *, allow_provider_env=True, env_policy=None):
    out = tmp_path / f"env-{provider}.json"
    policy = build_worker_policy("scout", "codebase_readonly", provider, model, config=CONFIG)
    record = spawn_worker(
        store, "m1", policy, "brief", tmp_path,
        command_override=[sys.executable, "-c", DUMP, str(out)],
        allow_provider_env=allow_provider_env, env_policy=env_policy,
    )
    wait_worker(record, wall_timeout_s=30)
    return json.loads(out.read_text())


def test_custom_command_override_withholds_provider_credentials_by_default(mission, tmp_path):
    env = run_dump(mission, tmp_path, "anthropic", "sonnet", allow_provider_env=False)
    assert {"PATH", "HOME", "ASW_ROLE", "ASW_MISSION_ID", "TMPDIR"} <= env.keys()
    for secret_key in SECRETS:
        assert secret_key not in env


def test_a_worker_gets_base_names_and_only_its_own_credentials(mission, tmp_path):
    env = run_dump(mission, tmp_path, "anthropic", "sonnet")
    assert env["ANTHROPIC_API_KEY"] == SECRETS["ANTHROPIC_API_KEY"]
    assert {"PATH", "HOME", "ASW_ROLE", "ASW_MISSION_ID", "TMPDIR"} <= env.keys()
    for leaked in ("OPENAI_API_KEY", "GEMINI_API_KEY", "DEEPSEEK_API_KEY", "MY_SECRET"):
        assert leaked not in env


def test_claude_gets_cloud_credentials_only_when_switched_to_that_cloud(monkeypatch):
    assert "AWS_SECRET_ACCESS_KEY" not in worker_env("claude")
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    assert worker_env("claude")["AWS_SECRET_ACCESS_KEY"] == SECRETS["AWS_SECRET_ACCESS_KEY"]
    assert "AWS_SECRET_ACCESS_KEY" not in worker_env("codex")


def test_each_harness_sees_its_own_family_only(mission, tmp_path):
    env = run_dump(mission, tmp_path, "openai", "gpt-6.2-sol")
    assert env["OPENAI_API_KEY"] == SECRETS["OPENAI_API_KEY"]
    assert "ANTHROPIC_API_KEY" not in env and "AWS_SECRET_ACCESS_KEY" not in env


def test_project_passthrough_reaches_every_worker(mission, tmp_path):
    env = run_dump(mission, tmp_path, "anthropic", "sonnet", env_policy=EnvPolicy(passthrough=("MY_PROJECT_SETTING",)))
    assert env["MY_PROJECT_SETTING"] == SETTING and "MY_SECRET" not in env


def test_without_a_policy_nothing_extra_passes():
    assert "MY_PROJECT_SETTING" not in worker_env("claude") and "MY_PROJECT_SETTING" not in verification_env()


@pytest.mark.parametrize("name", ["MY_SECRET", "my_secret", "MY_API_KEY", "MY_TOKEN", "MY_PASSWORD", "PASSWORD"])
def test_a_sensitive_name_is_not_a_project_setting(name):
    with pytest.raises(ValueError):
        validate_env_names([name], "[env].passthrough")
    with pytest.raises(ValueError):
        env_policy_from_config({"env": {"passthrough": [name]}})


def test_per_harness_passthrough_reaches_only_that_harness():
    policy = EnvPolicy(by_harness={"codex": ("MY_PROJECT_SETTING",)})
    assert worker_env("codex", env_policy=policy)["MY_PROJECT_SETTING"] == SETTING
    assert "MY_PROJECT_SETTING" not in worker_env("claude", env_policy=policy)
    assert "MY_PROJECT_SETTING" not in verification_env(env_policy=policy)


def test_no_secret_value_lands_in_the_ledger_or_its_files(mission, tmp_path):
    policy = EnvPolicy(("MY_PROJECT_SETTING",), {"claude": ("MY_SECRET",)})
    assert run_dump(mission, tmp_path, "anthropic", "sonnet", env_policy=policy)["MY_SECRET"] == SECRETS["MY_SECRET"]
    blobs = b"".join(p.read_bytes() for p in mission.squad_dir.rglob("*") if p.is_file())
    for value in (*SECRETS.values(), SETTING):
        assert value.encode() not in blobs


def launch_in_fake_terminal(mission, tmp_path, monkeypatch, provider, model, *, allow_provider_env=True,
                            env_policy=None):
    fake = FakeHerdr()
    monkeypatch.setattr(herdr, "_RUNNER", fake)
    monkeypatch.setattr(herdr, "is_herdr_core_available", lambda env=None: True)
    policy = build_worker_policy("scout", "codebase_readonly", provider, model, config=CONFIG)
    spawn_worker(mission, "m1", policy, "brief", tmp_path, command_override=[sys.executable, "-c", DUMP, "OUT"],
                 allow_provider_env=allow_provider_env, env_policy=env_policy,
                 dispatch_mode="herdr-core", herdr_runner=fake)
    run = fake.calls[0]
    return run[run.index("--") + 1:], fake


def test_herdr_terminal_argv_carries_names_never_values(mission, tmp_path, monkeypatch):
    argv, fake = launch_in_fake_terminal(mission, tmp_path, monkeypatch, "anthropic", "sonnet")
    spec = json.loads(argv[argv.index("--") - 1])
    assert "ANTHROPIC_API_KEY" in spec["names"] and "OPENAI_API_KEY" not in spec["names"]  # names only
    for value in SECRETS.values():
        assert value not in json.dumps(fake.calls)


def test_herdr_terminal_filters_the_terminals_own_environment(mission, tmp_path, monkeypatch):
    """Run the exact argv a terminal would, in an environment holding every synthetic secret."""
    argv, _ = launch_in_fake_terminal(mission, tmp_path, monkeypatch, "anthropic", "sonnet")
    out = tmp_path / "terminal-env.json"
    argv = [str(out) if part == "OUT" else part for part in argv]
    done = subprocess.run(argv, env={**os.environ, **SECRETS}, capture_output=True, timeout=60)
    assert done.returncode == 0, done.stderr
    seen = json.loads(out.read_text())
    assert seen["ANTHROPIC_API_KEY"] == SECRETS["ANTHROPIC_API_KEY"]
    for leaked in ("OPENAI_API_KEY", "GEMINI_API_KEY", "DEEPSEEK_API_KEY", "MY_SECRET", "AWS_SECRET_ACCESS_KEY"):
        assert leaked not in seen
    assert seen["ASW_ROLE"] == "scout" and "PATH" in seen and "HOME" in seen


def test_herdr_terminal_honours_project_passthrough(mission, tmp_path, monkeypatch):
    argv, fake = launch_in_fake_terminal(mission, tmp_path, monkeypatch, "openai", "gpt-6.2-sol",
                                         env_policy=EnvPolicy(passthrough=("MY_PROJECT_SETTING",)))
    out = tmp_path / "terminal-env2.json"
    done = subprocess.run([str(out) if p == "OUT" else p for p in argv], env={**os.environ, **SECRETS},
                          capture_output=True, timeout=60)
    assert done.returncode == 0, done.stderr
    seen = json.loads(out.read_text())
    assert seen["MY_PROJECT_SETTING"] == SETTING and seen["OPENAI_API_KEY"] == SECRETS["OPENAI_API_KEY"]
    assert "ANTHROPIC_API_KEY" not in seen and "MY_SECRET" not in seen
    assert SETTING not in json.dumps(fake.calls)


def test_replay_and_g3_environment_has_no_credentials_and_obeys_passthrough(tmp_path):
    dump = "import os; print(sorted(os.environ))"
    _, plain, _ = verify._run([sys.executable, "-c", dump], tmp_path, 30)
    assert "ANTHROPIC_API_KEY" not in plain and "MY_PROJECT_SETTING" not in plain and "PATH" in plain
    policy = EnvPolicy(passthrough=("MY_PROJECT_SETTING",))
    _, opted, _ = verify._run([sys.executable, "-c", dump], tmp_path, 30, env_policy=policy)
    assert "MY_PROJECT_SETTING" in opted and "MY_SECRET" not in opted and "ANTHROPIC_API_KEY" not in opted
    assert all(value not in opted + plain for value in SECRETS.values())  # names only, never values


def test_replay_scrubbed_interpreter_variables_stay_scrubbed(monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "/somewhere")
    with pytest.raises(ValueError):
        EnvPolicy(passthrough=("PYTHONPATH",))
    assert "PYTHONPATH" not in verify._clean_env()


@pytest.mark.parametrize("bad", ["KEY=value", "ASW_ROLE", "CLAUDE_CODE_MESSAGING_TOKEN", "HC_TERMINAL_ID", "A*", "", "1X"])
def test_config_rejects_values_patterns_and_host_channel_names(bad):
    with pytest.raises(ValueError):
        validate_env_names([bad], "[env].passthrough")


def test_env_table_parsing():
    policy = env_policy_from_config({"env": {"passthrough": ["A_B"], "harness": {"codex": ["C"]}}})
    assert policy == EnvPolicy(("A_B",), {"codex": ("C",)})
    with pytest.raises(ValueError):
        env_policy_from_config({"env": {"harness": {"nonesuch": ["X"]}}})
    with pytest.raises(ValueError):
        env_policy_from_config({"env": "x"})


def test_cli_applies_the_config_env_table(tmp_path):
    config = tmp_path / "c.toml"
    config.write_text('[env]\npassthrough = ["MY_PROJECT_SETTING"]\n')
    args = cli._build_parser().parse_args(["spawn", "scout", "slice", "--config", str(config)])
    policy = cli._resolve_mission_config(args)[2]
    assert verification_env(env_policy=policy)["MY_PROJECT_SETTING"] == SETTING
