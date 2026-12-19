"""Onboarding commands (``asw doctor``, ``asw install-skills``), config loading without tomllib,
the removal of checkout-relative paths, and a built wheel run with the checkout out of reach."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401  (suite isolation: git/asw never walk above the temp root)

from asw import cli, policy
from asw.store import LedgerStore

REPO = Path(__file__).resolve().parents[1]
CLI_SOURCE = REPO / "src" / "asw" / "cli.py"
SKILL_DIRS = {
    "claude": ".claude/skills", "codex": ".codex/skills",
    "agy": ".gemini/config/skills", "pi": ".pi/agent/skills",
}
CLI_NAMES = ("claude", "codex", "agy", "pi", "herdr", "herdr-core")


def asw(capsys, *argv):
    code = cli.main([str(a) for a in argv])
    return code, json.loads(capsys.readouterr().out)


def fake_path(tmp_path: Path, *names: str) -> str:
    """A PATH holding only executables called ``names``."""
    bin_dir = tmp_path / "bin"
    shutil.rmtree(bin_dir, ignore_errors=True)
    bin_dir.mkdir()
    for name in names:
        script = bin_dir / name
        script.write_text("#!/bin/sh\nexit 0\n")
        script.chmod(0o755)
    return str(bin_dir)


@pytest.fixture
def healthy(tmp_path, monkeypatch):
    """Two agent CLIs, a local filesystem, the repo's config."""
    monkeypatch.setenv("PATH", fake_path(tmp_path, "claude", "codex"))
    monkeypatch.setattr(cli, "assert_local_filesystem", lambda path: None)
    return ["--squad-dir", str(tmp_path / "squad"), "--home", str(tmp_path / "home"),
            "--config", str(REPO / "agentswarm.toml")]


# --- asw doctor -------------------------------------------------------------


def test_doctor_healthy_machine(tmp_path, capsys, healthy):
    code, out = asw(capsys, "doctor", *healthy)
    assert code == 0 and out["ok"] is True
    assert out["available_agent_clis"] == ["claude", "codex"] and out["two_cli_ready"] is True
    assert out["clis"]["claude"] and out["clis"]["pi"] is None and out["clis"]["herdr"] is None
    assert out["herdr_available"] is False
    assert out["local_fs"]["ok"] and out["config"]["ok"] and out["config"]["source"] == str(REPO / "agentswarm.toml")
    assert out["config"]["worktree_root"]
    assert set(out["skills"]) == set(SKILL_DIRS) and all(s["state"] == "missing" for s in out["skills"].values())
    assert any("install-skills" in note for note in out["notes"]) and any("Herdr" in n for n in out["notes"])
    assert not (tmp_path / "squad").exists() and not (tmp_path / "home").exists()  # doctor changes nothing


@pytest.mark.parametrize(("contents", "field"), [
    ('roles = []', "[roles]"),
    ('[roles]\nlead = false', "[roles.lead]"),
    ('[roles.lead]\nprovider_family = 42', "provider_family"),
    ('[roles.lead]\nprovider_family = "unknown"', "provider_family"),
    ('[roles.worker]\nharness = "bogus"', "[roles.worker].harness"),
    ('[roles.worker]\nharness = 42', "[roles.worker].harness"),
    ('[roles.worker]\nharness = ""', "[roles.worker].harness"),
    ('[roles.lead]\nmodel = " "', ".model"),
    ('[roles.lead]\neffort = []', ".effort"),
    ('[roles.lead]\nmodels = []', "[roles.lead.models]"),
    ('[roles.lead.models.unknown]\nmodel = "m"', "[roles.lead.models.unknown]"),
    ('[roles.lead.models]\nopenai = "m"', "[roles.lead.models.openai]"),
    ('[roles.lead.models.openai]\neffort = "xhigh"', ".model"),
    ('[roles.lead.models.openai]\nmodel = "m"\neffort = ""', ".effort"),
    ('harnesses = []', "[harnesses]"),
    ('[harnesses]\nunknown = "codex"', "[harnesses].unknown"),
    ('[harnesses]\nopenai = "unknown"', "[harnesses].openai"),
    ('[harnesses]\nopenai = false', "[harnesses].openai"),
])
def test_doctor_model_config_rejects_invalid_values(tmp_path, contents, field):
    config = tmp_path / "agentswarm.toml"
    config.write_text(contents)
    report = cli._check_config(str(config))
    assert report["ok"] is False
    assert field in report["error"]


def test_doctor_model_config_accepts_xhigh(tmp_path):
    config = tmp_path / "agentswarm.toml"
    config.write_text(
        '[harnesses]\nOpenAI = " CODEX "\n'
        '[roles.lead]\nprovider_family = " OpenAI "\nmodel = "m"\neffort = "xhigh"\n'
        '[roles.lead.models.OpenAI]\nmodel = "m-override"\neffort = "xhigh"\n'
    )
    assert cli._check_config(str(config))["ok"] is True


def test_doctor_accepts_role_harness(tmp_path):
    config = tmp_path / "agentswarm.toml"
    config.write_text('[roles.worker]\nharness = "agy"\n')
    assert cli._check_config(str(config))["ok"] is True


def test_doctor_reports_herdr_and_a_single_cli(tmp_path, capsys, healthy, monkeypatch):
    monkeypatch.setenv("PATH", fake_path(tmp_path, "pi", "herdr-core"))
    code, out = asw(capsys, "doctor", *healthy)
    assert code == 0 and out["available_agent_clis"] == ["pi"] and out["two_cli_ready"] is False
    assert out["herdr_available"] is True and any("cross-vendor" in note for note in out["notes"])


def test_doctor_fails_without_any_agent_cli(tmp_path, capsys, healthy, monkeypatch):
    monkeypatch.setenv("PATH", fake_path(tmp_path, "herdr"))
    code, out = asw(capsys, "doctor", *healthy)
    assert code == 1 and out["ok"] is False and out["available_agent_clis"] == []
    assert out["herdr_available"] is True and out["local_fs"]["ok"] and out["config"]["ok"]
    assert any("No agent CLI" in note for note in out["notes"])


def test_doctor_fails_on_a_network_filesystem(tmp_path, capsys, healthy, monkeypatch):
    def refuse(path):
        raise ValueError(f"Network filesystem unsupported for SQLite WAL: nfs at {path}")

    monkeypatch.setattr(cli, "assert_local_filesystem", refuse)
    code, out = asw(capsys, "doctor", *healthy)
    assert code == 1 and out["local_fs"]["ok"] is False and "nfs" in out["local_fs"]["error"]
    assert out["config"]["ok"] and out["available_agent_clis"]
    assert Path(out["local_fs"]["path"]).exists()  # the nearest existing parent of the missing squad dir


@pytest.mark.parametrize(
    "text, fragment",
    [("[runtime\nbroken", "Error"),
     ('[runtime]\nworktree_root = "relative/path"\n', "absolute"),
     ('[runtime]\nworktree_root = ""\n', "non-empty"),
     ("roles = 3\n", "[roles] must be a table")],
)
def test_doctor_fails_on_a_bad_config(tmp_path, capsys, healthy, text, fragment):
    bad = tmp_path / "bad.toml"
    bad.write_text(text)
    args = [*healthy[:-2], "--config", str(bad)]
    code, out = asw(capsys, "doctor", *args)
    assert code == 1 and out["config"]["ok"] is False and fragment in out["config"]["error"]
    assert out["local_fs"]["ok"]


def test_doctor_fails_on_a_missing_config_file(tmp_path, capsys, healthy):
    code, out = asw(capsys, "doctor", *healthy[:-2], "--config", str(tmp_path / "nope.toml"))
    assert code == 1 and out["config"]["ok"] is False


def test_doctor_expands_a_home_relative_worktree_root(tmp_path, capsys, healthy):
    config = tmp_path / "c.toml"
    config.write_text('[runtime]\nworktree_root = "~/.local/share/agent-swarm/worktrees"\n')
    code, out = asw(capsys, "doctor", *healthy[:-2], "--config", str(config))
    root = Path(out["config"]["worktree_root"])
    assert code == 0 and root.is_absolute() and "~" not in str(root)


def test_doctor_falls_back_to_the_bundled_config(tmp_path, capsys, healthy, monkeypatch):
    monkeypatch.chdir(tmp_path)  # no agentswarm.toml here
    code, out = asw(capsys, "doctor", *healthy[:-2])
    assert code == 0 and out["config"] == {**out["config"], "ok": True, "source": "bundled"}


def test_doctor_checks_skill_links_through_to_the_files(tmp_path, capsys, healthy):
    home = tmp_path / "home"
    assert asw(capsys, "install-skills", "--home", home)[0] == 0
    code, out = asw(capsys, "doctor", *healthy)
    assert code == 0 and all(s["ok"] and s["state"] == "ok" for s in out["skills"].values())
    assert not any("install-skills" in note for note in out["notes"])

    (home / ".claude/skills/agent-swarm-skill").unlink()
    (home / ".claude/skills/agent-swarm-skill").symlink_to(tmp_path / "gone")
    stale = home / ".codex/skills/agent-swarm-skill"
    stale.unlink()
    stale.mkdir()
    thin = tmp_path / "thin"
    (thin / "playbooks").mkdir(parents=True)
    (thin / "SKILL.md").write_text("x")
    link = home / ".gemini/config/skills/agent-swarm-skill"
    link.unlink()
    link.symlink_to(thin)
    code, out = asw(capsys, "doctor", *healthy)
    states = {name: status["state"] for name, status in out["skills"].items()}
    assert states == {"claude": "dangling", "codex": "not_a_symlink", "agy": "incomplete", "pi": "ok"}
    assert out["skills"]["agy"]["missing"] == ["playbooks/implement.md"]
    assert code == 0  # skill links are advice, not a reason to fail the check


# --- asw install-skills -----------------------------------------------------


def test_install_skills_links_all_four_and_files_are_readable_through_each(tmp_path, capsys):
    home = tmp_path / "home"
    code, out = asw(capsys, "install-skills", "--home", home)
    assert code == 0 and out["ok"] and out["dry_run"] is False
    assert [item["target"] for item in out["installed"]] == list(SKILL_DIRS)
    source = Path(out["source"])
    assert (source / "SKILL.md").is_file() and (source / "playbooks" / "implement.md").is_file()
    for target, relative in SKILL_DIRS.items():
        link = home / relative / "agent-swarm-skill"
        assert link.is_symlink() and link.resolve() == source.resolve()
        assert (link / "SKILL.md").read_text().strip()
        assert (link / "playbooks" / "implement.md").read_text().strip()
        assert {"target": target, "path": str(link), "action": "link"} in out["installed"]


def test_install_skills_dry_run_changes_nothing(tmp_path, capsys):
    home = tmp_path / "home"
    code, out = asw(capsys, "install-skills", "--home", home, "--dry-run")
    assert code == 0 and out["dry_run"] is True and len(out["installed"]) == 4
    assert not home.exists()


def test_install_skills_replaces_a_stale_symlink_and_is_repeatable(tmp_path, capsys):
    home = tmp_path / "home"
    link = home / ".claude/skills/agent-swarm-skill"
    link.parent.mkdir(parents=True)
    link.symlink_to(tmp_path / "old-checkout")
    code, out = asw(capsys, "install-skills", "--home", home, "--targets", "claude")
    assert code == 0 and out["installed"] == [{"target": "claude", "path": str(link), "action": "relink"}]
    assert (link / "SKILL.md").is_file() and not (home / ".codex").exists()
    again = asw(capsys, "install-skills", "--home", home, "--targets", "claude,codex,claude")[1]
    assert [(i["target"], i["action"]) for i in again["installed"]] == [("claude", "relink"), ("codex", "link")]


def test_install_skills_never_replaces_a_real_directory(tmp_path, capsys):
    home = tmp_path / "home"
    real = home / ".pi/agent/skills/agent-swarm-skill"
    real.mkdir(parents=True)
    (real / "mine.md").write_text("keep me")
    code, out = asw(capsys, "install-skills", "--home", home)
    assert code == 2 and "not a symlink" in out["message"]
    assert (real / "mine.md").read_text() == "keep me" and not real.is_symlink()
    assert not (home / ".claude").exists()  # refused before linking anything


@pytest.mark.parametrize("targets", ["vim", "claude,vim", ",", ""])
def test_install_skills_rejects_unknown_targets(tmp_path, capsys, targets):
    code, out = asw(capsys, "install-skills", "--home", tmp_path / "home", "--targets", targets)
    assert code == 2 and "--targets" in out["message"] and not (tmp_path / "home").exists()


def test_install_skills_refuses_a_source_without_playbooks(tmp_path, capsys, monkeypatch):
    thin = tmp_path / "thin"
    thin.mkdir()
    (thin / "SKILL.md").write_text("x")
    monkeypatch.setattr(cli.resources, "default_skill_dir", lambda: thin)
    code, out = asw(capsys, "install-skills", "--home", tmp_path / "home")
    assert code == 2 and "playbooks/implement.md" in out["message"] and not (tmp_path / "home").exists()


# --- no checkout-relative paths; Python 3.10 config -------------------------


def test_cli_has_no_checkout_relative_lookups_or_pythonpath_injection():
    source = CLI_SOURCE.read_text()
    assert "parents[2]" not in source and "parents[1]" not in source and "parents[0]" not in source
    assert "PYTHONPATH" not in source and "import tomllib" not in source


def test_launcher_runs_watch_with_the_current_interpreter_only(tmp_path):
    plan = cli.build_launch_plan(None, None, ".agent-swarm", {}, tmp_path)
    assert plan["watch_argv"] == [sys.executable, "-m", "asw.cli", "watch", "--render-tui",
                                  "--squad-dir", str((tmp_path / ".agent-swarm").resolve())]


@pytest.mark.parametrize(("lead", "provider", "model", "flags"), [
    ("claude", "anthropic", "lead-claude", ["--effort", "xhigh", "--model", "lead-claude"]),
    ("codex", "openai", "lead-codex", ["-c", "model_reasoning_effort=xhigh", "--model", "lead-codex"]),
    ("agy", "google", "lead-agy", ["--effort", "xhigh", "--model", "lead-agy", "-i"]),
    ("pi", "pi", "default", ["--thinking", "xhigh"]),
    ("claude", "openai", "routed", ["--effort", "xhigh", "--model", "routed"]),
    ("custom", "openai", "ignored", []),
])
def test_launch_plan_model_flags(tmp_path, lead, provider, model, flags):
    config = tmp_path / "agentswarm.toml"
    routing = '[harnesses]\nOpenAI = " CLAUDE "\n' if model == "routed" else ""
    config.write_text(
        routing + f'[roles.lead]\nprovider_family = "{provider}"\nmodel = "base"\neffort = "low"\n'
        f'[roles.lead.models.{provider}]\nmodel = "{model}"\neffort = "xhigh"\n'
    )
    plan = cli.build_launch_plan("test", lead, ".agent-swarm", {"HERDR_ENV": "1"}, tmp_path)
    assert plan["lead_argv"][:-1] == [lead, *flags]
    assert plan["lead_argv"][-1].endswith("Objective: test")
    assert plan["steps"][-1]["argv"] == plan["lead_argv"]


def test_launch_plan_model_config_reports_broken_toml(tmp_path):
    (tmp_path / "agentswarm.toml").write_text("[roles.lead")
    with pytest.raises(ValueError):
        cli.build_launch_plan(None, None, ".agent-swarm", {}, tmp_path)


@pytest.mark.parametrize(("routing", "role_harness", "lead", "model"), [
    ('[harnesses]\nopenai = "claude"\n', "", None, "anthropic-lead"),
    ("", 'harness = "codex"\n', "codex", "anthropic-lead"),
    ("", "", "codex", "openai-lead"),
    ('[harnesses]\nopenai = "agy"\n', "", "agy", "openai-lead"),
])
def test_launch_plan_prefers_lead_provider_when_harness_matches(tmp_path, routing, role_harness, lead, model):
    (tmp_path / "agentswarm.toml").write_text(
        routing + '[roles.lead]\nprovider_family = "anthropic"\nmodel = "anthropic-lead"\n'
        + role_harness + '[roles.lead.models.openai]\nmodel = "openai-lead"\n'
    )
    argv = cli.build_launch_plan(None, lead, ".agent-swarm", {}, tmp_path)["lead_argv"]
    assert argv[argv.index("--model") + 1] == model


@pytest.mark.parametrize(("contents", "section"), [
    ("roles = 3", "[roles]"),
    ("harnesses = []", "[harnesses]"),
    ("[roles]\nlead = false", "[roles.lead]"),
    ("[roles.lead]\nmodels = []", "[roles.lead.models]"),
])
def test_launch_plan_reports_malformed_config_tables(tmp_path, monkeypatch, capsys, contents, section):
    (tmp_path / "agentswarm.toml").write_text(contents)
    with pytest.raises(ValueError) as exc:
        cli.build_launch_plan(None, None, ".agent-swarm", {}, tmp_path)
    assert section in str(exc.value)

    monkeypatch.chdir(tmp_path)
    assert cli.agent_swarm_main(["--dry-run"]) == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"ok": False, "error": "ValueError", "message": str(exc.value)}
    assert captured.err == ""


def test_spawn_forwards_role_profile_to_worker_policy(tmp_path, capsys, monkeypatch):
    config = tmp_path / "agentswarm.toml"
    config.write_text(
        '[roles.worker]\nprovider_family = "openai"\nmodel = "m"\nharness = "agy"\n'
        '[domains.codebase_write]\nread_only = false\n'
    )
    flags = ["--mission-id", "m1", "--squad-dir", tmp_path / ".agent-swarm"]
    monkeypatch.chdir(tmp_path)
    assert asw(capsys, "start", "o", *flags, "--done", "d")[0] == 0

    def record_policy(store, mission_id, policy, *args, **kwargs):
        return {"harness": policy.harness}

    monkeypatch.setattr(cli, "spawn_worker", record_policy)
    code, out = asw(capsys, "spawn", *flags, "coder", "work", "--config", config,
                    "--role-profile", "worker", "--domain", "codebase_write", "--work-dir", tmp_path)
    assert code == 0, out
    assert out["spawn"]["harness"] == "agy"


def test_runtime_config_reads_the_file_without_tomllib(tmp_path, monkeypatch):
    monkeypatch.setattr(policy, "tomllib", None)  # what Python 3.10 sees
    (tmp_path / "agentswarm.toml").write_text(
        '[runtime]\nherdr_session = "custom"\ndefault_lead = "codex"\nworktree_root = "/x"\n')
    assert cli._runtime_config(tmp_path) == {"herdr_session": "custom", "default_lead": "codex"}
    assert cli.build_launch_plan(None, None, ".agent-swarm", {}, tmp_path)["lead"] == "codex"


def test_runtime_config_falls_back_to_bundled_defaults_and_survives_a_broken_file(tmp_path, monkeypatch):
    monkeypatch.setattr(policy, "tomllib", None)
    monkeypatch.chdir(tmp_path)
    bundled = cli._runtime_config(tmp_path)
    assert bundled["herdr_session"] and bundled["default_lead"] in cli.LEADS
    (tmp_path / "agentswarm.toml").write_text("[runtime\nbroken")
    assert cli._runtime_config(tmp_path) == {"herdr_session": cli.DEFAULT_SESSION, "default_lead": "claude"}


def test_the_shipped_config_loads_without_tomllib(monkeypatch):
    with_tomllib = cli._config(str(REPO / "agentswarm.toml"))
    monkeypatch.setattr(policy, "tomllib", None)
    assert cli._config(str(REPO / "agentswarm.toml")) == with_tomllib


def test_spawn_needs_no_checkout_or_config_file(tmp_path, capsys, monkeypatch):
    """Config and doctrine come from the bundle when the working directory has neither."""
    work = tmp_path / "project"
    work.mkdir()
    monkeypatch.chdir(work)
    flags = ["--mission-id", "m1", "--squad-dir", str(work / ".agent-swarm")]
    assert asw(capsys, "start", "o", *flags, "--done", "d", "--base", work)[0] == 0
    command = json.dumps([sys.executable, "-c", "pass"])
    code, out = asw(capsys, "spawn", *flags, "scout", "look", "--work-dir", work, "--command-json", command)
    assert code == 0, out
    brief = Path(out["spawn"]["prompt_path"]).read_text()
    from asw.resources import default_doctrine_text
    assert brief.startswith(default_doctrine_text("worker.md")) and "## Mission\no" in brief
    assert LedgerStore(work / ".agent-swarm").events("m1")[2].event_type.value == "worker_spawning"


# --- a built wheel, with the checkout out of reach ---------------------------


@pytest.fixture(scope="module")
def wheel_env(tmp_path_factory):
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not installed")
    root = tmp_path_factory.mktemp("wheel")
    dist = root / "dist"
    run = lambda *argv, **kw: subprocess.run(argv, check=True, capture_output=True, text=True, timeout=300, **kw)
    run(uv, "build", "--wheel", "--out-dir", str(dist), str(REPO))
    wheel = next(dist.glob("*.whl"))
    run(uv, "venv", "--quiet", str(root / "venv"))
    run(uv, "pip", "install", "--quiet", "--python", str(root / "venv" / "bin" / "python"), str(wheel))
    clean = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "VIRTUAL_ENV", "HERDR_ENV")}
    clean["PATH"] = str(root / "venv" / "bin") + os.pathsep + os.environ.get("PATH", "")
    return root, clean


def test_wheel_contains_the_bundled_defaults(wheel_env):
    root, _ = wheel_env
    import zipfile
    names = zipfile.ZipFile(next((root / "dist").glob("*.whl"))).namelist()
    for expected in ("asw/data/agentswarm.toml", "asw/data/doctrine/worker.md",
                     "asw/data/skills/agent-swarm-skill/SKILL.md",
                     "asw/data/skills/agent-swarm-skill/playbooks/implement.md"):
        assert expected in names


def test_installed_wheel_runs_a_mission_without_the_checkout(wheel_env, tmp_path):
    root, env = wheel_env
    project, home = tmp_path / "project", tmp_path / "home"
    project.mkdir()
    env = {**env, "HOME": str(home)}

    def run(*argv, expect=0):
        done = subprocess.run(argv, cwd=project, env=env, capture_output=True, text=True, timeout=120)
        assert done.returncode == expect, (argv, done.stdout, done.stderr)
        return json.loads(done.stdout) if done.stdout.strip().startswith(("{", "[")) else done.stdout

    asw_bin = str(root / "venv" / "bin" / "asw")
    package = subprocess.run(
        [str(root / "venv" / "bin" / "python"), "-c", "import asw; print(asw.__file__)"],
        cwd=project, env=env, capture_output=True, text=True, check=True).stdout.strip()
    assert "site-packages" in package and not package.startswith(str(REPO))

    flags = ["--mission-id", "m1", "--squad-dir", str(project / ".agent-swarm")]
    held = project / "held"
    held.mkdir()
    (held / "test_ok.py").write_text("def test_ok():\n    pass\n")
    bundle = tmp_path / "bundle"
    started = run(asw_bin, "start", "o", *flags, "--done", "d", "--base", str(project), "--check", "docs",
                  "--held-out", "held", "--held-out-root", str(project), "--bundle-dir", str(bundle))
    assert started["held_out_bundle_sha256"] and (bundle / "files" / "held" / "test_ok.py").is_file()
    claim = {"claim_id": "c1", "summary": "src/fixed.txt now exists", "verdict": "VERIFIED", "evidence": None}
    result = json.dumps({"role": "scout", "status": "PASS", "summary": "done", "claims": [claim]})
    spawned = run(asw_bin, "spawn", *flags, "scout", "look", "--work-dir", str(project),
                  "--command-json", json.dumps([sys.executable, "-c", f"print({result!r})"]))
    assert "## Mission\no" in Path(spawned["spawn"]["prompt_path"]).read_text()
    collected = run(asw_bin, "collect", *flags, "scout")
    assert collected["outcome"] == "complete" and collected["state"] == "COMPLETED", collected
    run(asw_bin, "resolve", *flags, "docs", "--why", "w")
    base, head = tmp_path / "base", tmp_path / "head"
    for tree in (base, head):
        shutil.copytree(project / "held", tree / "held")
    (head / "src").mkdir()
    (head / "src" / "fixed.txt").write_text("fixed\n")  # the change the claim is about

    # Without a replay the reported VERIFIED claim does not satisfy G4.
    g3 = ["--base-repo", str(base), "--head-repo", str(head), "--g3-cmd-json", json.dumps([sys.executable, "-c", "pass"])]
    blocked = run(asw_bin, "finish", *flags, *g3, expect=1)
    assert blocked["gate_results"]["G4"]["passed"] is False and blocked["gate_results"]["G3"]["passed"] is True
    verified = run(asw_bin, "verify", *flags, "scout", "c1", "test -f src/fixed.txt",
                   "--base-dir", str(base), "--head-dir", str(head))
    assert verified["ok"] is True and verified["replay"]["verdict"] == "VERIFIED"
    assert verified["replay"]["base_exit_code"] != 0 and verified["replay"]["head_exit_code"] == 0
    finished = run(asw_bin, "finish", *flags, *g3)
    assert finished["ok"] and all(gate["passed"] for gate in finished["gate_results"].values())

    run(asw_bin, "install-skills")  # into the temporary HOME
    for relative in SKILL_DIRS.values():
        link = home / relative / "agent-swarm-skill"
        assert (link / "SKILL.md").is_file() and (link / "playbooks" / "implement.md").is_file()
    doctor = subprocess.run([asw_bin, "doctor", "--squad-dir", str(project / ".agent-swarm")], cwd=project, env=env,
                            capture_output=True, text=True, timeout=60)
    report = json.loads(doctor.stdout)
    assert report["config"]["ok"] and report["config"]["source"] == "bundled"
    assert all(s["state"] == "ok" for s in report["skills"].values())
    launch = subprocess.run([str(root / "venv" / "bin" / "agent-swarm"), "--dry-run"], cwd=project, env=env,
                            capture_output=True, text=True, timeout=60)
    plan = json.loads(launch.stdout)
    assert plan["watch_argv"][:3] == [str(root / "venv" / "bin" / "python"), "-m", "asw.cli"]
    assert "PYTHONPATH" not in " ".join(plan["watch_argv"])
