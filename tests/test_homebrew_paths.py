"""Version reporting and paths persisted across Homebrew upgrades."""

import json
import os
import shlex
import shutil
import subprocess
import sys
import tomllib
from importlib import metadata
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, logfilter, policy, resources

ROOT = Path(__file__).resolve().parents[1]
PYTHON = Path(sys.executable).resolve()
SITE_PACKAGES = Path("libexec/lib") / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
SKILL = Path("share/agent-swarm/skills/agent-swarm-skill")
BUNDLED_SKILL = Path("asw/data/skills/agent-swarm-skill")


def run(argv, *, input=None, **kwargs):
    return subprocess.run(argv, input=input, text=True, capture_output=True, check=True, timeout=15, **kwargs)


@pytest.mark.parametrize("entry,prog", [(cli.main, "asw"), (cli.agent_swarm_main, "agent-swarm")])
def test_p1_version_prefers_installed_metadata(entry, prog, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)

    def installed(name):
        assert name == "agent-swarm"
        return "1.2.3"

    monkeypatch.setattr(metadata, "version", installed)
    assert entry(["--version"]) == 0
    assert capsys.readouterr() == (f"{prog} 1.2.3\n", "")


def test_p1_version_without_site_packages(tmp_path):
    # A different project's metadata in the working directory must not affect the fallback.
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "different"\nversion = "9.9.9"\n')
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    result = run([PYTHON, "-S", "-m", "asw.cli", "--version"], cwd=tmp_path, env=env)
    assert (result.stdout, result.stderr) == (f"asw {version}\n", "")

    launcher = "import sys; from asw.cli import agent_swarm_main; sys.exit(agent_swarm_main())"
    result = run([PYTHON, "-S", "-c", launcher, "--version"], cwd=tmp_path, env=env)
    assert (result.stdout, result.stderr) == (f"agent-swarm {version}\n", "")


def test_p1_version_without_metadata_or_checkout(monkeypatch, capsys):
    def missing(name):
        raise metadata.PackageNotFoundError(name)

    monkeypatch.setattr(metadata, "version", missing)
    monkeypatch.setattr(resources, "_checkout_path", lambda *args, **kwargs: None)
    assert cli.main(["--version"]) == 0
    assert capsys.readouterr() == ("asw unknown\n", "")


@pytest.fixture
def brew(tmp_path, monkeypatch):
    monkeypatch.delenv("PYTHONPATH", raising=False)
    old = tmp_path / "Cellar" / "agent-swarm" / "1.0"
    opt = tmp_path / "opt" / "agent-swarm"
    (old / "libexec/bin").mkdir(parents=True)
    (old / "libexec/pyvenv.cfg").write_text(f"home = {PYTHON.parent}\ninclude-system-site-packages = false\n")
    (old / "libexec/bin/python").symlink_to(PYTHON)
    shutil.copytree(ROOT / "src/asw", old / SITE_PACKAGES / "asw",
                    ignore=shutil.ignore_patterns("__pycache__"))
    opt.parent.mkdir()
    opt.symlink_to(Path("..") / old.relative_to(tmp_path))
    return old, opt


def upgrade(old, opt, tmp_path):
    new = old.with_name("2.0")
    shutil.copytree(old, new, symlinks=True)
    next_opt = opt.with_name("next")
    next_opt.symlink_to(new)
    next_opt.replace(opt)
    old.rename(tmp_path / "retired")
    return new


def test_p2_stable_path_checks_keg_and_file_identity(brew, tmp_path):
    old, opt = brew
    executable = Path("libexec/bin/python")
    assert resources.stable_path(old / executable) == str(opt / executable)
    missing = old / "missing"
    assert resources.stable_path(missing) == str(missing)

    venv = tmp_path / "venv" / "bin" / "python"
    venv.parent.mkdir(parents=True)
    venv.symlink_to(old / executable)
    assert resources.stable_path(venv) == str(venv)
    other = tmp_path / "Cellar" / "other" / "1.0"
    other.mkdir(parents=True)
    (opt.parent / "other").symlink_to(other)
    assert resources.stable_path(other) == str(other)

    opt.rename(opt.with_name("saved"))
    assert resources.stable_path(old / executable) == str(old / executable)
    new = old.with_name("2.0")
    shutil.copytree(old, new, symlinks=True)
    opt.symlink_to(new)
    assert (old / executable).samefile(opt / executable)
    assert resources.stable_path(old / executable) == str(old / executable)


def test_p3_persisted_commands_run_after_upgrade(brew, tmp_path, monkeypatch):
    old, opt = brew
    executable = Path("libexec/bin/python")
    monkeypatch.setattr(sys, "executable", str(old / executable))
    for module in (logfilter, policy):
        package_file = old / SITE_PACKAGES / "asw" / Path(module.__file__).name
        monkeypatch.setattr(module, "__file__", str(package_file))

    child = ["/bin/echo", "ready"]
    filtered = logfilter.filter_command(child)
    shim = policy.terminal_command("claude", {}, child)
    watch = cli.build_launch_plan(None, None, ".agent-swarm", tmp_path)["watch_argv"]

    claude = policy.build_worker_policy("coder", "codebase_write", "anthropic", "sonnet")
    settings = policy.compile_harness_guard(claude, tmp_path / "claude guard").config_path
    hook = shlex.split(json.loads(settings.read_text())["hooks"]["PreToolUse"][0]["hooks"][0]["command"])
    pi = policy.build_worker_policy("coder", "codebase_write", "pi", "deepseek-v4")
    extension = policy.compile_harness_guard(pi, tmp_path / "pi guard").hook_path
    interpreter = extension.read_text().splitlines()[0]
    assert interpreter == f"const python = {json.dumps(str(opt / executable))};"

    for argv in (filtered, shim, watch, hook):
        assert argv[0] == str(opt / executable)
        assert all(str(old) not in arg for arg in argv)
    assert filtered[5] == shim[4] == str(opt / SITE_PACKAGES)

    upgrade(old, opt, tmp_path)
    assert not old.exists()
    assert run(filtered).stdout == run(shim).stdout == "ready\n"
    assert "asw watch: waiting" in run([*watch, "--once"]).stdout
    run(hook, input=json.dumps({"tool_name": "Read", "tool_input": {"file_path": "app.py"}}))
    # Run the Python invocation embedded in the Pi extension, even on hosts without Node.
    pi_python = json.loads(interpreter.removeprefix("const python = ").removesuffix(";"))
    run([pi_python, "-I", extension.with_name("pre_tool_use.py")],
        input=json.dumps({"tool_name": "read", "tool_input": {"path": "app.py"}}))


def skill_dir(keg):
    script = "from asw.resources import default_skill_dir; print(default_skill_dir())"
    return Path(run([keg / "libexec/bin/python", "-c", script]).stdout.strip())


def install_skills(keg, home):
    return json.loads(run([keg / "libexec/bin/python", "-m", "asw.cli", "install-skills", "--home", home]).stdout)


def test_p4_shared_skills_survive_python_layout_change(brew, tmp_path):
    old, opt = brew
    assert skill_dir(old).resolve() == (old / SITE_PACKAGES / BUNDLED_SKILL).resolve()
    shutil.copytree(old / SITE_PACKAGES / BUNDLED_SKILL, old / SKILL)
    assert skill_dir(old) == opt / SKILL
    installed = install_skills(old, tmp_path / "home")
    new = upgrade(old, opt, tmp_path)
    (new / SITE_PACKAGES).rename(new / "previous-layout")
    for item in installed["installed"]:
        link = Path(item["path"])
        assert link.readlink() == opt / SKILL
        assert (link / "SKILL.md").is_file()


def test_p5_doctor_and_install_repair_a_dangling_homebrew_skill(brew, tmp_path):
    old, opt = brew
    shutil.copytree(old / SITE_PACKAGES / BUNDLED_SKILL, old / SKILL)
    home = tmp_path / "home"
    link = home / ".claude/skills/agent-swarm-skill"
    link.parent.mkdir(parents=True)
    link.symlink_to(old.with_name("0.9") / SKILL)
    doctor = subprocess.run(
        [old / "libexec/bin/python", "-m", "asw.cli", "doctor", "--home", home,
         "--squad-dir", tmp_path / "ledger"],
        cwd=tmp_path, capture_output=True, text=True, timeout=15,
    )
    report = json.loads(doctor.stdout)
    assert report["skills"]["claude"]["state"] == "dangling"
    assert any("asw install-skills" in note for note in report["notes"])
    installed = install_skills(old, home)
    assert installed["installed"][0]["action"] == "relink"
    assert (link / "SKILL.md").is_file()
    upgrade(old, opt, tmp_path)
    assert link.readlink() == opt / SKILL
    assert (link / "SKILL.md").is_file()
