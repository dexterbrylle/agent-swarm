"""Regression coverage for the launcher and setup diagnostics."""

import json
import shlex

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli


@pytest.fixture
def launch(tmp_path, monkeypatch):
    cwd = tmp_path.resolve()
    monkeypatch.chdir(cwd)
    for name in ("HERDR_ENV", "HC_TERMINAL_SOCKET", "REX_BLOCK"):
        monkeypatch.delenv(name, raising=False)
    bin_dir = cwd / "bin"
    bin_dir.mkdir()
    for name in ("rex", "herdr", "herdr-app"):
        (bin_dir / name).touch(mode=0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    return cwd


@pytest.mark.parametrize("markers", [
    {"HERDR_ENV": "1"},
    {"HC_TERMINAL_SOCKET": "socket"},
    {"REX_BLOCK": "block"},
    {},
])
def test_launcher_only_starts_lead_and_prints_watch_hint(launch, monkeypatch, capsys, markers):
    for name, value in markers.items():
        monkeypatch.setenv(name, value)
    squad_dir = launch / "mission's ledger"
    plan = cli.build_launch_plan("review retries", "codex", str(squad_dir), launch)
    assert "mode" not in plan
    assert plan["steps"] == [{"id": "lead", "argv": plan["lead_argv"], "exec": True}]
    assert plan["lead_argv"][-1].endswith("Objective: review retries")

    calls = []

    def forbidden(*args, **kwargs):
        pytest.fail("launcher started a subprocess or read input")

    monkeypatch.setattr(cli.subprocess, "run", forbidden)
    monkeypatch.setattr(cli.subprocess, "Popen", forbidden)
    monkeypatch.setattr(cli.os, "execvp", lambda program, argv: calls.append((program, argv)))
    monkeypatch.setattr("builtins.input", forbidden)
    assert cli.agent_swarm_main(["review retries", "--lead", "codex", "--squad-dir", str(squad_dir)]) == 0
    assert calls == [("codex", plan["lead_argv"])]
    captured = capsys.readouterr()
    assert shlex.split(captured.err) == plan["watch_argv"]
    assert captured.out == ""


def test_launcher_prints_short_watch_hint_when_asw_is_on_path(launch, monkeypatch, capsys):
    (launch / "bin" / "asw").touch(mode=0o755)
    squad_dir = launch / "ledger"
    plan = cli.build_launch_plan("review retries", "codex", str(squad_dir), launch)
    monkeypatch.setattr(cli.os, "execvp", lambda program, argv: None)
    assert cli.agent_swarm_main(["review retries", "--lead", "codex", "--squad-dir", str(squad_dir)]) == 0
    captured = capsys.readouterr()
    assert shlex.split(captured.err) == ["asw", "watch", "--render-tui", "--squad-dir", str(squad_dir)]
    assert captured.out == ""


def test_l5_dry_run_is_inert_and_help_lists_watch(launch, monkeypatch, capsys):
    monkeypatch.setenv("REX_BLOCK", "block")

    def forbidden(*args, **kwargs):
        pytest.fail("dry run attempted to launch a process or read input")

    monkeypatch.setattr(cli.subprocess, "run", forbidden)
    monkeypatch.setattr(cli.subprocess, "Popen", forbidden)
    monkeypatch.setattr(cli.os, "execvp", forbidden)
    monkeypatch.setattr("builtins.input", forbidden)
    assert cli.agent_swarm_main(["review retries", "--lead", "codex", "--dry-run"]) == 0
    captured = capsys.readouterr()
    plan = cli.build_launch_plan("review retries", "codex", None, launch)
    assert json.loads(captured.out) == plan
    assert plan["steps"] == [{"id": "lead", "argv": plan["lead_argv"], "exec": True}]
    assert captured.err == ""
    assert cli.main(["--help"]) == 0
    assert any(line.split()[:1] == ["watch"] for line in capsys.readouterr().out.splitlines())


def test_l6_doctor_reports_actionable_setup_steps_without_editing_config(launch, monkeypatch, capsys):
    monkeypatch.setattr(cli, "assert_local_filesystem", lambda path: None)
    config = launch / "custom.toml"
    content = '[runtime]\ndefault_lead = "codex"\n'
    config.write_text(content)
    (launch / "bin" / "claude").touch(mode=0o755)
    home = launch / "home"
    flags = ["--home", str(home), "--squad-dir", str(launch / "ledger")]
    assert cli.main(["doctor", "--config", str(config), *flags]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["available_agent_clis"] == ["claude"] and not report["two_cli_ready"]
    install, lead, second = report["next_steps"]
    assert install == "asw install-skills"
    assert "default_lead" in lead and "codex" in lead and lead.endswith("agent-swarm --lead claude")
    assert "second agent CLI" in second and "claude" in second
    assert config.read_text() == content and not home.exists()

    (launch / "bin" / "codex").touch(mode=0o755)
    assert cli.main(["install-skills", "--home", str(home)]) == 0
    capsys.readouterr()
    assert cli.main(["doctor", "--config", str(config), *flags]) == 0
    assert json.loads(capsys.readouterr().out)["next_steps"] == []
    assert config.read_text() == content
