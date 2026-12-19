"""Regression coverage for the launcher and setup diagnostics."""

import json
import shlex
import subprocess

import pytest

from asw import cli


@pytest.fixture
def launch(tmp_path, monkeypatch):
    cwd = tmp_path.resolve()
    monkeypatch.chdir(cwd)
    for name in ("HERDR_ENV", "HC_TERMINAL_SOCKET", "REX_BLOCK"):
        monkeypatch.delenv(name, raising=False)
    bin_dir = cwd / "bin"
    bin_dir.mkdir()
    rex = bin_dir / "rex"
    rex.touch(mode=0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    return cwd


@pytest.mark.parametrize(("markers", "rex_path", "mode"), [
    ({"HERDR_ENV": "1", "HC_TERMINAL_SOCKET": "socket", "REX_BLOCK": "block"}, "bin", "herdr"),
    ({"HERDR_ENV": "0", "HC_TERMINAL_SOCKET": "socket", "REX_BLOCK": "block"}, "bin", "herdr-core"),
    ({"REX_BLOCK": "block"}, "bin", "rex"),
    ({"REX_BLOCK": "block"}, "missing", "outside"),
    ({"REX_BLOCK": "block"}, "non-executable", "outside"),
    ({}, "bin", "outside"),
])
def test_l1_mode_precedence_and_supplied_path(launch, monkeypatch, markers, rex_path, mode):
    (launch / "non-executable").mkdir()
    (launch / "non-executable" / "rex").touch(mode=0o644)
    monkeypatch.setenv("PATH", str(launch / ("missing" if rex_path == "bin" else "bin")))
    env = {"PATH": str(launch / rex_path), **markers}
    plan = cli.build_launch_plan(None, "codex", None, env, launch)
    assert plan["mode"] == mode
    if mode == "herdr":
        assert [step["id"] for step in plan["steps"]] == ["split", "watch", "lead"]
        assert plan["steps"][0]["argv"] == [
            "herdr", "pane", "split", "--current", "--direction", "right", "--cwd", str(launch), "--no-focus",
        ]
        assert plan["steps"][1]["argv"] == [
            "herdr", "pane", "run", "<watch_pane_id>", shlex.join(plan["watch_argv"]),
        ]
    if mode == "herdr-core":
        assert [step["id"] for step in plan["steps"]] == ["watch", "lead"]
        argv = plan["steps"][0]["argv"]
        assert argv[:3] == ["herdr-app", "do", "terminal.open"]
        assert json.loads(argv[3]) == {"argv": plan["watch_argv"], "folder": str(launch), "place": "right"}


def test_l2_outside_executes_only_the_lead(launch, monkeypatch, capsys):
    squad_dir = launch / "mission's ledger"
    plan = cli.build_launch_plan("review retries", "codex", str(squad_dir), {}, launch)
    assert plan["steps"] == [{"id": "lead", "argv": plan["lead_argv"], "exec": True}]
    assert plan["lead_argv"][-1].endswith("Objective: review retries")

    calls = []
    monkeypatch.setattr(cli.os, "execvp", lambda program, argv: calls.append((program, argv)))
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **kw: pytest.fail("outside started a pane"))
    monkeypatch.setattr("builtins.input", lambda *a: pytest.fail("outside read input"))
    assert cli.agent_swarm_main(["review retries", "--lead", "codex", "--squad-dir", str(squad_dir)]) == 0
    assert calls == [("codex", plan["lead_argv"])]
    captured = capsys.readouterr()
    assert shlex.split(captured.err) == ["asw", "watch", "--render-tui", "--squad-dir", str(squad_dir)]
    assert captured.out == ""


def test_l3_rex_opens_one_watch_pane_before_exec(launch, monkeypatch, capsys):
    monkeypatch.setenv("REX_BLOCK", "parent block")
    plan = cli.build_launch_plan("review retries", "codex", None, cli.os.environ, launch)
    pane = ["rex", "split", "-b", "parent block", "--cwd", str(launch),
            "--focus=false", "--shell=none", "--", *plan["watch_argv"]]
    assert plan["steps"] == [
        {"id": "watch", "argv": pane},
        {"id": "lead", "argv": plan["lead_argv"], "exec": True},
    ]
    calls = []
    monkeypatch.setattr(cli.subprocess, "run", lambda argv, **kw: calls.append(argv))
    monkeypatch.setattr(cli.os, "execvp", lambda program, argv: calls.append(argv))
    assert cli.agent_swarm_main(["review retries", "--lead", "codex"]) == 0
    assert calls == [pane, plan["lead_argv"]]
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(("marker", "failed_step", "error", "reason"), [
    ("HERDR_ENV", 0, FileNotFoundError("missing herdr"), "missing herdr"),
    ("HERDR_ENV", 1, subprocess.CalledProcessError(9, "herdr pane run"), "exit status 9"),
    ("HC_TERMINAL_SOCKET", 0, subprocess.TimeoutExpired("herdr-app", 30), "timed out"),
    ("REX_BLOCK", 0, subprocess.CalledProcessError(9, "rex split"), "exit status 9"),
])
def test_l4_failed_pane_reports_fallback_and_execs_once(launch, monkeypatch, capsys, marker,
                                                        failed_step, error, reason):
    monkeypatch.setenv(marker, "1")
    squad_dir = launch / "mission's ledger"
    plan = cli.build_launch_plan("review retries", "codex", str(squad_dir), cli.os.environ, launch)
    calls = []

    def run(argv, *, capture_output, text, check, timeout):
        assert capture_output and text and check and timeout > 0
        calls.append(argv)
        if len(calls) == failed_step + 1:
            raise error
        return subprocess.CompletedProcess(argv, 0, '{"result":{"pane":{"pane_id":"pane-1"}}}')

    monkeypatch.setattr(cli.subprocess, "run", run)
    monkeypatch.setattr(cli.os, "execvp", lambda program, argv: calls.append(argv))
    assert cli.agent_swarm_main(["review retries", "--lead", "codex", "--squad-dir", str(squad_dir)]) == 0
    pane_calls = [[part if part != "<watch_pane_id>" else "pane-1" for part in step["argv"]]
                  for step in plan["steps"][:failed_step + 1]]
    assert calls == [*pane_calls, plan["lead_argv"]]
    failure, command = capsys.readouterr().err.splitlines()
    assert reason in failure
    assert shlex.split(command) == ["asw", "watch", "--render-tui", "--squad-dir", str(squad_dir)]


def test_l5_dry_run_is_inert_and_help_lists_watch(launch, monkeypatch, capsys):
    monkeypatch.setenv("REX_BLOCK", "block")

    def forbidden(*args, **kwargs):
        pytest.fail("dry run attempted to launch a process or read input")

    monkeypatch.setattr(cli.subprocess, "Popen", forbidden)
    monkeypatch.setattr(cli.os, "execvp", forbidden)
    monkeypatch.setattr("builtins.input", forbidden)
    assert cli.agent_swarm_main(["review retries", "--lead", "codex", "--dry-run"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == cli.build_launch_plan("review retries", "codex", None, cli.os.environ, launch)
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
