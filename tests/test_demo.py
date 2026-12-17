"""The two-minute demo: the target has two real bugs, the held-out tests find them, the script finishes."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401  (suite isolation: git/asw never walk above the temp root)

REPO = Path(__file__).resolve().parents[1]
DEMO = REPO / "examples" / "two-minute-demo"
SCRIPT = DEMO / "run_demo.sh"


def load_setup():
    spec = importlib.util.spec_from_file_location("setup_demo_repo", DEMO / "setup_demo_repo.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


setup = load_setup()


def held_out_results(tree: Path) -> tuple[int, str]:
    """Run the held-out tests against ``tree`` (code + held-out files merged, as G3 does)."""
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"], cwd=tree,
        capture_output=True, text=True, timeout=120, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    return done.returncode, done.stdout


@pytest.fixture
def demo(tmp_path):
    paths = setup.create_demo_repo(tmp_path / "demo")
    return {name: Path(path) for name, path in paths.items()}


def merged(demo, tmp_path, name="merged") -> Path:
    tree = tmp_path / name
    shutil.copytree(demo["head"], tree, ignore=shutil.ignore_patterns(".git", "__pycache__"))
    shutil.copytree(demo["held_src"], tree, dirs_exist_ok=True)
    return tree


def test_create_makes_base_head_and_held_out_sources(demo):
    assert (demo["base"] / "pkg" / "rate_limiter.py").read_text() == setup.BUGGY_SOURCE
    assert (demo["head"] / "pkg" / "rate_limiter.py").read_text() == setup.BUGGY_SOURCE
    assert (demo["held_src"] / "held_out" / "test_rate_limiter.py").is_file()
    assert not (demo["base"] / "held_out").exists() and not (demo["head"] / "held_out").exists()
    if shutil.which("git"):
        assert (demo["base"] / ".git").is_dir()


def test_create_refuses_a_directory_that_is_not_empty(tmp_path):
    (tmp_path / "x").write_text("")
    with pytest.raises(SystemExit):
        setup.create_demo_repo(tmp_path)


def test_held_out_tests_fail_on_base_and_pass_on_the_fixed_head(demo, tmp_path):
    code, out = held_out_results(merged(demo, tmp_path))
    assert code != 0 and "test_a_burst_gets_exactly_the_limit" in out
    assert "test_rejected_requests_do_not_extend_the_window" in out

    setup.apply_fix(demo["head"])
    code, out = held_out_results(merged(demo, tmp_path, "fixed"))
    assert code == 0 and "4 passed" in out


@pytest.mark.parametrize("fix", [{"off_by_one": True, "stale_window": False},
                                 {"off_by_one": False, "stale_window": True}])
def test_each_bug_alone_is_still_caught(demo, tmp_path, fix):
    setup.apply_fix(demo["head"], **fix)
    code, out = held_out_results(merged(demo, tmp_path))
    failing = "test_rejected_requests" if fix["off_by_one"] else "test_a_burst_gets"
    assert code != 0 and failing in out


@pytest.mark.parametrize("claim", ["c1", "c2"])
def test_replay_commands_fail_on_base_and_pass_on_head(demo, claim):
    command = setup.replay_command(claim, sys.executable)
    run = lambda tree: subprocess.run(command, shell=True, cwd=tree, capture_output=True, timeout=60).returncode
    assert run(demo["base"]) != 0
    setup.apply_fix(demo["head"])
    assert run(demo["head"]) == 0


def test_fast_worker_fixes_head_and_prints_a_result_with_both_claims(demo):
    done = subprocess.run([sys.executable, str(DEMO / "setup_demo_repo.py"), "fast-worker", str(demo["head"])],
                          capture_output=True, text=True, check=True)
    result = json.loads(done.stdout)
    assert result["role"] == "coder" and [c["claim_id"] for c in result["claims"]] == ["c1", "c2"]
    assert "tokens_used" not in result and "cost_usd" not in result
    assert (demo["head"] / "pkg" / "rate_limiter.py").read_text() == setup.FIXED_SOURCE


def demo_env():
    # The script changes directory, so a relative PYTHONPATH would import some other installed asw.
    path = os.pathsep.join(p for p in (str(REPO / "src"), os.environ.get("PYTHONPATH", "")) if p)
    return {**os.environ, "ASW": f"{sys.executable} -m asw.cli", "PYTHON": sys.executable, "PYTHONPATH": path}


def run_script(*args, env=None, timeout=300):
    return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, timeout=timeout,
                          env=env or demo_env())


def test_run_demo_fast_exits_zero_with_every_gate_passing(tmp_path):
    work = tmp_path / "work"
    done = run_script("--fast", "--dir", str(work), "--keep")
    assert done.returncode == 0, done.stderr + done.stdout
    for gate in ("G1", "G2", "G3", "G4"):
        assert f"{gate} PASS" in done.stdout
    assert "Wall-clock time:" in done.stdout and "Tokens used: 0" in done.stdout and "Cost: $0.0000" in done.stdout

    result = json.loads((work / ".agent-swarm" / "demo" / "result.json").read_text())
    assert result["status"] == "FINISHED" and all(g["passed"] for g in result["gate_results"].values())
    assert result["gate_results"]["G3"]["status"] == "PASS"
    assert (work / "head" / "pkg" / "rate_limiter.py").read_text() == setup.FIXED_SOURCE
    assert (work / "base" / "pkg" / "rate_limiter.py").read_text() == setup.BUGGY_SOURCE  # base is untouched


def test_run_demo_accepts_a_relative_dir(tmp_path):
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    done = subprocess.run(["bash", str(SCRIPT), "--fast", "--dir", "mydemo", "--keep"], cwd=cwd,
                          capture_output=True, text=True, timeout=300, env=demo_env())
    assert done.returncode == 0, done.stderr + done.stdout
    assert "G3 PASS" in done.stdout and (cwd / "mydemo" / "head" / "pkg" / "rate_limiter.py").is_file()


@pytest.mark.parametrize("author, reviewer, pair", [
    ("claude", "pi", "anthropic:deepseek"), ("codex", "agy", "openai:google"),
    ("agy", "claude", "google:anthropic"), ("pi", "codex", "deepseek:openai"),
])
def test_run_demo_fast_accepts_any_cross_vendor_author_and_reviewer(tmp_path, author, reviewer, pair):
    work = tmp_path / "work"
    done = run_script("--fast", "--author", author, "--reviewer", reviewer, "--dir", str(work), "--keep")
    assert done.returncode == 0, done.stderr + done.stdout
    assert f"Author: {author}" in done.stderr and f"Reviewer: {reviewer}" in done.stderr
    assert "G1 PASS" in done.stdout and "G3 PASS" in done.stdout and "G4 PASS" in done.stdout
    status = json.loads(subprocess.run([sys.executable, "-m", "asw.cli", "status", "--mission-id", "demo",
                                        "--squad-dir", str(work / ".agent-swarm")],
                                       capture_output=True, text=True, check=True).stdout)
    assert status["cross_vendor_pairs"] == [pair.split(":")]
    families = {role: w["details"]["provider_family"] for role, w in status["workers"].items()}
    assert families == {"coder": pair.split(":")[0], "challenger": pair.split(":")[1]}


def test_run_demo_defaults_pick_a_cross_vendor_reviewer(tmp_path):
    work = tmp_path / "work"
    done = run_script("--fast", "--author", "codex", "--dir", str(work), "--keep")
    assert done.returncode == 0, done.stderr + done.stdout
    assert "Author: codex (openai)" in done.stderr and "Reviewer: claude (anthropic)" in done.stderr
    done = run_script("--fast", "--dir", str(tmp_path / "w2"))
    assert "Author: claude (anthropic)" in done.stderr and "Reviewer: codex (openai)" in done.stderr


@pytest.mark.parametrize("args, fragment", [
    (["--author", "gemini"], "--author must be"),
    (["--reviewer", "gpt"], "--reviewer must be"),
    (["--reviewer", ""], "--reviewer must be"),
    (["--author", "claude", "--reviewer", "claude"], "different vendor"),
    (["--author", "codex", "--reviewer", "codex"], "different vendor"),
    (["--author"], "--author needs a value"),
])
def test_run_demo_refuses_bad_author_and_reviewer_before_creating_anything(tmp_path, args, fragment):
    work = tmp_path / "work"
    done = run_script("--fast", "--dir", str(work), *args)
    assert done.returncode == 2 and fragment in done.stderr and not work.exists()


def test_run_demo_live_checks_the_chosen_binaries_exist(tmp_path):
    bare = tmp_path / "bin"
    bare.mkdir()
    (bare / "claude").write_text("#!/bin/sh\n")
    (bare / "claude").chmod(0o755)
    env = {**demo_env(), "PATH": f"{bare}:/usr/bin:/bin"}
    work = tmp_path / "work"
    done = subprocess.run(["bash", str(SCRIPT), "--live", "--author", "claude", "--reviewer", "codex", "--dir", str(work)],
                          capture_output=True, text=True, env=env, timeout=60)
    assert done.returncode == 2 and "codex CLI on PATH" in done.stderr and not work.exists()
    done = subprocess.run(["bash", str(SCRIPT), "--live", "--author", "claude", "--dir", str(work)],
                          capture_output=True, text=True, env=env, timeout=60)  # claude alone: no other vendor
    assert done.returncode == 2 and "other than claude" in done.stderr and not work.exists()
    done = subprocess.run(["bash", str(SCRIPT), "--live", "--author", "agy", "--reviewer", "claude", "--dir", str(work)],
                          capture_output=True, text=True, env=env, timeout=60)
    assert done.returncode == 2 and "agy CLI on PATH" in done.stderr and not work.exists()


def test_run_demo_cleans_up_after_success_unless_asked_to_keep(tmp_path):
    work = tmp_path / "work"
    assert run_script("--dir", str(work)).returncode == 0
    assert not work.exists()


def test_run_demo_keeps_the_directory_and_fails_when_the_worker_only_claims_a_fix(tmp_path):
    """The coder reports both claims VERIFIED but changes nothing: replay, G3 and G4 must refuse."""
    work = tmp_path / "work"
    liar = tmp_path / "bin" / "python-wrapper"
    liar.parent.mkdir()
    claim_only = (f"import json, sys; sys.path.insert(0, {str(DEMO)!r}); import setup_demo_repo as s; "
                  "print(json.dumps(s.worker_result('coder', 'Fixed everything.', s.CLAIMS)))")
    liar.write_text(f"#!/bin/sh\ncase \"$2\" in *fast-worker*) exec {sys.executable} -c \"{claim_only}\";; esac\n"
                    f"exec {sys.executable} \"$@\"\n")
    liar.chmod(0o755)
    done = run_script("--dir", str(work), env={**demo_env(), "PYTHON": str(liar)})
    assert done.returncode == 1 and work.exists()
    assert "NOT_VERIFIED" in done.stderr  # the replay refuses both claims
    assert "G1 PASS" in done.stdout and "G2 FAIL" in done.stdout and "G3 FAIL" in done.stdout  # nothing was fixed
    assert (work / "head" / "pkg" / "rate_limiter.py").read_text() == setup.BUGGY_SOURCE


def test_run_demo_rejects_bad_options_and_missing_clis_before_creating_anything(tmp_path):
    assert run_script("--nope").returncode == 2
    bare = tmp_path / "bare"
    bare.mkdir()
    env = {**demo_env(), "PATH": str(bare)}  # no claude, pi, agy or codex
    work = tmp_path / "work"
    done = subprocess.run([shutil.which("bash"), str(SCRIPT), "--live", "--dir", str(work)],
                          capture_output=True, text=True, env=env, timeout=60)
    assert done.returncode == 2 and "claude" in done.stderr and not work.exists()
    help_run = run_script("--help")
    assert help_run.returncode == 0 and "--live" in help_run.stdout


def test_the_script_is_executable_and_its_syntax_is_valid():
    assert os.access(SCRIPT, os.X_OK)
    assert subprocess.run(["bash", "-n", str(SCRIPT)]).returncode == 0
