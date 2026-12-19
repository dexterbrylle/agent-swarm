import os
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "asw"
DEFAULTS = ("agentswarm.toml", "doctrine", "skills/agent-swarm-skill")


def run(*argv, cwd=ROOT):
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "VIRTUAL_ENV")}
    result = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@pytest.fixture(scope="module")
def distributions(tmp_path_factory):
    if shutil.which("uv") is None:
        pytest.skip("uv is not installed")
    dist = tmp_path_factory.mktemp("distributions")
    for kind in ("--sdist", "--wheel"):
        run("uv", "build", kind, "--out-dir", str(dist))
    return next(dist.glob("*.tar.gz")), next(dist.glob("*.whl"))


def test_sdist_installs_offline_with_all_defaults(distributions, tmp_path):
    sdist, _ = distributions
    venv = tmp_path / "venv"
    python = venv / "bin" / "python"
    run(sys.executable, "-m", "venv", str(venv), cwd=tmp_path)
    run("uv", "pip", "install", "--python", str(python), "setuptools", cwd=tmp_path)
    run(str(python), "-m", "pip", "install", "--no-index", "--no-build-isolation",
        "--no-deps", "--no-binary=:all:", str(sdist), cwd=tmp_path)
    installed = Path(run(str(python), "-c", "import asw; print(asw.__file__)", cwd=tmp_path).strip())
    assert installed.is_relative_to(venv)
    for name in DEFAULTS:
        source = PACKAGE / "data" / name
        files = [source] if source.is_file() else [p for p in source.rglob("*") if p.is_file()]
        assert files, name
        for path in files:
            relative = path.relative_to(PACKAGE)
            assert (installed.parent / relative).read_bytes() == path.read_bytes()


def test_checkout_defaults_have_one_source():
    for name in DEFAULTS:
        assert (ROOT / name).samefile(PACKAGE / "data" / name)


def test_wheel_and_sdist_have_identical_asw_files(distributions):
    sdist, wheel = distributions
    with tarfile.open(sdist) as source, zipfile.ZipFile(wheel) as binary:
        sdist_files = {}
        for member in source.getmembers():
            _, _, name = member.name.partition("/")
            if member.isfile() and name.startswith("src/asw/"):
                sdist_files[name.removeprefix("src/")] = source.extractfile(member).read()
        wheel_files = {
            name: binary.read(name)
            for name in binary.namelist()
            if name.startswith("asw/") and not name.endswith("/")
        }
    assert sdist_files
    assert wheel_files == sdist_files


def test_release_metadata():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = pyproject["project"]
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    package = next(p for p in lock["package"] if p["name"] == project["name"])
    assert project["version"] == package["version"]
    assert project["description"]
    assert project["readme"] == "README.md"
    assert project["license"] == "MIT"
    assert project["urls"].keys() >= {"Homepage", "Repository", "Issues"}


def test_sdist_contains_checkout_files_and_schema_runs(distributions, tmp_path):
    sdist, _ = distributions
    with tarfile.open(sdist) as archive:
        archive.extractall(tmp_path, filter="data")
    root = next(tmp_path.iterdir())
    for name in ("pyproject.toml", "README.md", "LICENSE", "agentswarm.toml",
                 "doctrine", "skills/agent-swarm-skill", "src", "tests", "examples"):
        source = ROOT / name
        files = [source] if source.is_file() else [p for p in source.rglob("*") if p.is_file()]
        files = [p for p in files if "__pycache__" not in p.parts and p.suffix != ".pyc"]
        assert files, name
        for path in files:
            assert (root / path.relative_to(ROOT)).read_bytes() == path.read_bytes()
    for path in root.rglob("*"):
        assert not ({".venv", ".agent-swarm", "dist", "build", "__pycache__"} & set(path.relative_to(root).parts))
        assert path.suffix != ".pyc"
    env = {**os.environ, "PYTHONPATH": f"{root / 'src'}:{root / 'tests'}"}
    result = subprocess.run([sys.executable, "-m", "pytest", "-q", "tests/test_schema.py", "--tb=short"],
                            cwd=root, env=env, capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, result.stdout + result.stderr
