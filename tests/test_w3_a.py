"""W3.1 package data and config layering; W3.2 Python 3.10 and skill layout."""

import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import zipfile
from importlib import resources
from pathlib import Path

import pytest

from asw import cli, policy

ROOT = Path(__file__).resolve().parents[1]
PY310 = Path("/Users/cod3x/.local/share/uv/python/cpython-3.10-macos-aarch64-none/bin/python3.10")
PLAYBOOKS = ("investigate", "implement", "arena", "interrogate")
DATA_FILES = (
    "agentswarm.toml",
    "doctrine/karpathy.md",
    "doctrine/principles.md",
    "doctrine/worker.md",
    "skills/agent-swarm-skill/SKILL.md",
    *(f"skills/agent-swarm-skill/playbooks/{name}.md" for name in PLAYBOOKS),
)
UV = shutil.which("uv")
# Read before any test redirects HOME: an offline build needs the existing uv cache.
UV_CACHE = UV and subprocess.run([UV, "cache", "dir"], capture_output=True, text=True).stdout.strip()


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def bundled() -> dict:
    return policy.load_config(Path(str(resources.files("asw") / "data" / "agentswarm.toml")))


@pytest.fixture
def layers(tmp_path):
    """A user file and a cwd file that overlap, plus the env pointing at the user one."""
    xdg, cwd = tmp_path / "xdg", tmp_path / "work"
    user = write(xdg / "agent-swarm" / "agentswarm.toml",
                 '[runtime]\nherdr_session = "user"\ndefault_lead = "codex"\n'
                 '[panels]\narena = ["google", "openai"]\n')
    write(cwd / "agentswarm.toml", '[runtime]\nherdr_session = "local"\n[roles.worker]\neffort = "low"\n')
    return {"cwd": cwd, "user": user, "env": {"HOME": str(tmp_path / "home"), "XDG_CONFIG_HOME": str(xdg)}}


def test_resolve_config_without_files_is_the_bundled_default(tmp_path):
    assert policy.resolve_config(tmp_path, env={"HOME": str(tmp_path)}) == bundled()


def test_resolve_config_precedence_and_deep_merge(layers):
    config = policy.resolve_config(layers["cwd"], env=layers["env"])
    default = bundled()
    assert config["runtime"]["herdr_session"] == "local"  # cwd beats user
    assert config["runtime"]["default_lead"] == "codex"  # user beats bundled
    assert config["runtime"]["dispatch_mode"] == default["runtime"]["dispatch_mode"]
    assert config["panels"]["arena"] == ["google", "openai"]  # arrays replace
    assert config["panels"]["interrogate"] == default["panels"]["interrogate"]
    assert config["roles"]["worker"] == {**default["roles"]["worker"], "effort": "low"}
    assert config["domains"] == default["domains"]


def test_resolve_config_explicit_file_ignores_other_layers(layers, tmp_path):
    explicit = write(tmp_path / "explicit.toml", '[runtime]\ndefault_lead = "pi"\n')
    config = policy.resolve_config(layers["cwd"], explicit, env=layers["env"])
    default = bundled()
    assert config["runtime"] == {**default["runtime"], "default_lead": "pi"}
    assert config["panels"] == default["panels"]


@pytest.mark.parametrize("xdg", [None, ""])
def test_resolve_config_defaults_xdg_to_home_dot_config(tmp_path, xdg):
    write(tmp_path / ".config" / "agent-swarm" / "agentswarm.toml", '[runtime]\ndefault_lead = "agy"\n')
    env = {"HOME": str(tmp_path)} | ({} if xdg is None else {"XDG_CONFIG_HOME": xdg})
    assert policy.resolve_config(tmp_path / "work", env=env)["runtime"]["default_lead"] == "agy"


def test_resolve_config_missing_explicit_file_is_an_error(tmp_path, capsys):
    with pytest.raises(OSError):
        policy.resolve_config(tmp_path, tmp_path / "absent.toml")
    code = cli.main(["plan", "--squad-dir", str(tmp_path / "squad"), "--mission-id", "m1",
                     "--pair", "anthropic:openai", "--config", str(tmp_path / "absent.toml")])
    capsys.readouterr()
    assert code == 2


def test_cli_commands_and_launcher_use_the_layers(layers, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", layers["env"]["XDG_CONFIG_HOME"])
    monkeypatch.chdir(layers["cwd"])
    assert cli._config(None) == policy.resolve_config(layers["cwd"])
    assert policy.load_config() == cli._config(None)
    plan = cli.build_launch_plan(None, None, ".squad", layers["env"], layers["cwd"])
    assert (plan["session"], plan["lead"]) == ("local", "codex")


def test_package_data_is_reachable_through_importlib_resources():
    data = resources.files("asw") / "data"
    for name in DATA_FILES:
        item = data
        for part in name.split("/"):
            item = item / part
        assert item.is_file() and item.read_text(encoding="utf-8").strip(), name
    assert not (ROOT / "doctrine").exists() and not (ROOT / "skills").exists()


def test_skill_links_resolve_through_a_symlink_to_the_skill_dir_alone(tmp_path):
    link = tmp_path / "agent-swarm-skill"
    link.symlink_to(Path(str(resources.files("asw") / "data" / "skills" / "agent-swarm-skill")))
    targets = re.findall(r"\]\(([^)]+)\)", (link / "SKILL.md").read_text(encoding="utf-8"))
    assert sorted(targets) == sorted(f"playbooks/{name}.md" for name in PLAYBOOKS)
    assert all((link / target).is_file() for target in targets)


@pytest.mark.parametrize("mode_env", [{}, {"HERDR_ENV": "1"}, {"HC_TERMINAL_SOCKET": "s"}])
def test_launcher_runs_the_interpreter_without_pythonpath(tmp_path, mode_env):
    env = mode_env | {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "xdg")}
    plan = cli.build_launch_plan("go", None, ".squad", env, tmp_path)
    assert plan["watch_argv"][:4] == [sys.executable, "-m", "asw.cli", "watch"]
    assert "PYTHONPATH" not in json.dumps(plan)


def test_source_has_no_parents_lookup_and_one_tomllib_importer():
    sources = {path.name: path.read_text(encoding="utf-8") for path in (ROOT / "src" / "asw").glob("*.py")}
    assert not [name for name, text in sources.items() if ".parents[" in text]
    assert [name for name, text in sources.items() if re.search(r"^\s*import tomllib", text, re.M)] == ["policy.py"]


def test_local_override_is_ignored_and_bundled_default_is_not():
    lines = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "/agentswarm.toml" in lines and "venv/" in lines


@pytest.mark.skipif(UV is None, reason="uv is not installed")
def test_wheel_and_sdist_contents(tmp_path):
    tree = tmp_path / "tree"
    clutter = shutil.ignore_patterns(
        ".git", ".venv", "venv", ".squad", "__pycache__", ".pytest_cache", "dist", "build")
    shutil.copytree(ROOT, tree, ignore=lambda folder, names: clutter(folder, names) | (
        {"agentswarm.toml"} if Path(folder) == ROOT else set()))
    # Local clutter that must stay out of both archives.
    for stray in ("agentswarm.toml", "venv/junk.py", "notes.txt"):
        write(tree / stray, "# stray\n")
    out = tmp_path / "dist"
    done = subprocess.run([UV, "build", "--offline", "--out-dir", str(out)], cwd=tree, capture_output=True,
                          text=True, timeout=180, env={**os.environ, "UV_CACHE_DIR": UV_CACHE})
    assert done.returncode == 0, done.stderr

    [wheel] = out.glob("*.whl")
    with zipfile.ZipFile(wheel) as archive:
        wheel_names = set(archive.namelist())
    assert {f"asw/data/{name}" for name in DATA_FILES} <= wheel_names
    assert {name.split("/")[0] for name in wheel_names if ".dist-info/" not in name} == {"asw"}

    [sdist] = out.glob("*.tar.gz")
    with tarfile.open(sdist) as archive:
        names = {member.name.split("/", 1)[1] for member in archive.getmembers() if member.isfile()}
    assert {f"src/asw/data/{name}" for name in DATA_FILES} <= names
    # hatchling always adds PKG-INFO and the VCS ignore file.
    allowed = {"src", "tests", "README.md", "LICENSE", "pyproject.toml", "uv.lock", "Makefile",
               "PKG-INFO", ".gitignore"}
    assert {name.split("/")[0] for name in names} <= allowed


@pytest.mark.skipif(not PY310.exists(), reason="Python 3.10 interpreter not available")
def test_config_loads_under_python_310(layers):
    script = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "from asw import cli, policy\n"
        "assert sys.version_info[:2] == (3, 10) and policy.tomllib is None\n"
        "cwd = Path.cwd()\n"
        "print(json.dumps([policy.resolve_config(cwd), cli._runtime_config(cwd)]))\n"
    )
    env = {**layers["env"], "PYTHONPATH": str(ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1"}
    done = subprocess.run([str(PY310), "-c", script], cwd=layers["cwd"], env=env,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    config, runtime = json.loads(done.stdout)
    assert config == policy.resolve_config(layers["cwd"], env=layers["env"])
    assert runtime == {"herdr_session": "local", "default_lead": "codex"}
