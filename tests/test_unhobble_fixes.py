"""Regression tests for the cross-vendor review of unhobbling Phase 0 (findings D1-D12).

Each test drives the reviewer's trigger and failed on 9ce02cf because of the defect.
No test launches a real agent CLI, reads the repo-root agentswarm.toml, or touches the real home.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401  (suite isolation: git/asw never walk above the temp root)

from asw import cli, herdr, spawn, verify
from asw.schema import EventType
from asw.spawn import mission_state
from asw.store import LedgerStore

REPO = Path(__file__).resolve().parents[1]

CONFIG = """\
[runtime]
worktree_root = "{root}"
dispatch_mode = "headless"

[harnesses]
anthropic = "claude"
openai = "codex"
google = "agy"
pi = "pi"

[roles.worker]
provider_family = "anthropic"
model = "test-sonnet"
effort = "high"

[roles.worker.models.openai]
model = "test-gpt"
effort = "low"

[domains.codebase_readonly]
read_only = true
capabilities = ["read", "search"]

[domains.codebase_write]
read_only = false
capabilities = ["read", "search", "write_owned_source", "run_sandboxed_checks"]

[verify]
allowed_diff_prefixes = ["src/"]
"""

BUGGY = "def next_token(counter):\n    return counter['n']\n"
SLEEPER = json.dumps([sys.executable, "-c", "import time; time.sleep(30)"])


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".config").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    for kind in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{kind}_NAME", "asw test")
        monkeypatch.setenv(f"GIT_{kind}_EMAIL", "asw@example.invalid")
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.resolve().parent))
    assert cli.find_squad_dir(tmp_path / "cwd") is None and cli.git_toplevel(tmp_path) is None
    work = tmp_path / "cwd"
    work.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setattr(herdr, "_RUNNER", lambda *a, **k: pytest.fail("real herdr-core called"))
    monkeypatch.delenv("HC_TERMINAL_ID", raising=False)
    spawn._CHILDREN.clear()
    yield
    for pid, proc in list(spawn._CHILDREN.items()):
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        proc.wait(timeout=10)
    spawn._CHILDREN.clear()


@pytest.fixture
def config_path(tmp_path):
    path = tmp_path / "asw-test.toml"
    path.write_text(CONFIG.format(root=(tmp_path / "worktrees").as_posix()), encoding="utf-8")
    return path


def run(capsys, *argv):
    code = cli.main([str(a) for a in argv])
    out = capsys.readouterr().out
    try:
        return code, json.loads(out) if out.strip() else None
    except json.JSONDecodeError:
        return code, out


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


def make_repo(path: Path) -> Path:
    (path / "src").mkdir(parents=True)
    (path / "src" / "auth.py").write_text(BUGGY)
    git(path, "init", "-q", "-b", "main")
    git(path, "add", "-A")
    git(path, "commit", "-qm", "base")
    return path


def printer(result: dict) -> str:
    return json.dumps([sys.executable, "-c", f"import json; print(json.dumps({result!r}))"])


def result(role: str) -> dict:
    return {"role": role, "status": "PASS", "summary": "done", "artifacts": [], "blocked_reason": None,
            "claims": []}


def state_of(squad: Path, mission: str):
    return mission_state(LedgerStore(squad).events(mission))


@pytest.fixture
def repo(tmp_path, monkeypatch):
    path = make_repo(tmp_path / "repo")
    monkeypatch.chdir(path)
    return path


MISSION = "fix-token-race"


@pytest.fixture
def git_mission(repo, config_path, capsys):
    code, out = run(capsys, "start", "Fix token race", "--done", "d", "--config", config_path)
    assert code == 0, out
    return repo / ".agent-swarm"


@pytest.fixture
def plain_mission(config_path, capsys):
    code, out = run(capsys, "start", "x", "--done", "d", "--mission-id", "m1", "--config", config_path)
    assert code == 0, out
    return Path.cwd() / ".agent-swarm"


# --- D1 ---------------------------------------------------------------------


def test_d1_spawn_write_refuses_the_role_that_would_replace_the_base_worktree(git_mission, capsys):
    base_dir = Path(state_of(git_mission, MISSION).defaults["base_dir"])
    code, out = run(capsys, "spawn", "base", "x", "--write", "--provider", "openai",
                    "--command-json", printer(result("base")))
    assert code == 2, out
    # The base worktree is still the clean, detached one that start made.
    assert git(base_dir, "rev-parse", "--abbrev-ref", "HEAD").strip() == "HEAD"
    assert "base" not in state_of(git_mission, MISSION).workers


# --- D2 ---------------------------------------------------------------------


def test_d2_squad_walk_stops_at_the_git_toplevel(tmp_path, config_path, monkeypatch, capsys):
    outer = tmp_path / "outer"
    (outer / ".agent-swarm").mkdir(parents=True)
    inner = make_repo(outer / "repo-b")
    monkeypatch.chdir(inner / "src")
    assert cli.find_squad_dir() is None
    code, out = run(capsys, "start", "inner", "--done", "d", "--config", config_path)
    assert code == 0, out
    assert Path(out["squad_dir"]) == (inner / ".agent-swarm").resolve()
    assert not (outer / ".agent-swarm" / "ledger.db").exists()


# --- D3 ---------------------------------------------------------------------


@pytest.mark.parametrize("argv", [["Current"], ["something", "--mission-id", "current"]])
def test_d3_current_is_a_reserved_mission_id(config_path, capsys, argv):
    code, out = run(capsys, "start", *argv, "--done", "ok", "--config", config_path)
    assert code == 2 and "Reserved" in out["message"], out
    assert not (Path.cwd() / ".agent-swarm" / "current").exists()


# --- D4 ---------------------------------------------------------------------


def test_d4_prune_leaves_worktrees_outside_the_mission_root_alone(git_mission, repo, tmp_path, capsys):
    user = tmp_path / "user-worktree"
    git(repo, "worktree", "add", "-q", "-b", "user-branch", str(user))
    # A ledger written by other code claims a user's worktree as a managed one.
    LedgerStore(git_mission).append(MISSION, EventType.WORKER_SPAWNING,
                                    {"spawn_token": "t", "managed_worktree": True, "work_dir": str(user)}, "ghost")
    code, out = run(capsys, "reap", "--abort")
    assert code == 0, out
    assert user.is_dir() and str(user) not in out["pruned"]
    assert out["pruned"] == [state_of(git_mission, MISSION).defaults["base_dir"]]


def test_d4_finish_tolerates_a_managed_path_that_is_no_longer_a_worktree(git_mission, capsys):
    code, out = run(capsys, "spawn", "coder", "x", "--write", "--provider", "openai",
                    "--command-json", printer(result("coder")))
    assert code == 0, out
    assert run(capsys, "collect", "coder")[0] == 0
    state = state_of(git_mission, MISSION)
    coder = Path(state.workers["coder"]["details"]["work_dir"])
    shutil.rmtree(coder)
    coder.mkdir()
    (coder / "notes.txt").write_text("not a worktree")
    code, out = run(capsys, "finish")
    assert code == 0 and out["status"] == "FINISHED", out
    assert out["pruned"] == [state.defaults["base_dir"]]
    assert not Path(state.defaults["base_dir"]).exists()
    assert not (git_mission / "current").exists()
    assert (coder / "notes.txt").is_file()  # never deleted: it is not a worktree any more


# --- D5 ---------------------------------------------------------------------


def test_d5_spawn_checks_the_branch_before_removing_a_leftover_worktree(git_mission, repo, tmp_path, capsys):
    base_sha = state_of(git_mission, MISSION).defaults["base_sha"]
    path = tmp_path / "worktrees" / MISSION / "coder"
    git(repo, "worktree", "add", "-q", "-b", f"{MISSION}/coder", str(path), base_sha)
    (path / "src" / "auth.py").write_text("# work\n")
    git(path, "commit", "-qam", "work of its own")
    git(path, "checkout", "-q", "--detach", base_sha)  # clean, at base, but the branch has diverged
    code, out = run(capsys, "spawn", "coder", "x", "--write", "--provider", "openai",
                    "--command-json", printer(result("coder")))
    assert code == 2 and "--work-dir" in out["message"], out
    assert path.is_dir() and git(path, "rev-parse", "HEAD").strip() == base_sha


# --- D6 ---------------------------------------------------------------------


def test_d6_wait_never_kills_a_group_whose_start_time_differs_from_the_recorded_one(tmp_path):
    decoy = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
    try:
        log = tmp_path / "w.log"
        log.write_text("")
        # The ledger's worker is gone and its pid now belongs to an unrelated process group.
        worker = {"details": {"pid": decoy.pid, "pgid": decoy.pid, "pid_start": "Thu Jan  1 00:00:00 1970",
                              "spawn_token": "t", "log_path": str(log)}}
        record = cli._spawn_record("m1", "scout", worker)
        spawn.wait_worker(record, wall_timeout_s=0.5, poll_interval_s=0.05)
        assert decoy.poll() is None
    finally:
        decoy.kill()
        decoy.wait(timeout=10)


# --- D7 ---------------------------------------------------------------------


@pytest.mark.parametrize("flags", [
    ["--wall-timeout", "-5"], ["--stall", "-1"], ["--stall", "nan", "--wall-timeout", "0.5"],
    ["--poll-interval", "0", "--wall-timeout", "0.5"],
], ids=["wall-negative", "stall-negative", "stall-nan", "poll-zero"])
def test_d7_collect_rejects_negative_or_non_finite_timings(plain_mission, capsys, flags):
    # --wall-timeout 0 stays valid: tests/test_spawn_and_invariants.py pins it as "do not wait".
    assert run(capsys, "spawn", "scout", "x", "--provider", "anthropic", "--command-json", SLEEPER)[0] == 0
    code, out = run(capsys, "collect", "scout", *flags)
    assert code == 2, out
    assert state_of(plain_mission, "m1").workers["scout"]["state"] == "RUNNING"


# --- D9 ---------------------------------------------------------------------


def test_d9_amend_rechecks_the_bundle_pin_under_the_lock(plain_mission, monkeypatch, capsys):
    held = Path.cwd() / "tests"
    held.mkdir()
    (held / "test_x.py").write_text("def test_x():\n    assert True\n")
    real = cli._lock_bundle

    def racing(paths, root, bundle_dir):
        locked = real(paths, root, bundle_dir)
        # Another `asw start --amend --held-out` commits its pin meanwhile.
        LedgerStore(plain_mission).append("m1", EventType.MISSION_PLAN, {cli.BUNDLE_PIN: "0" * 64})
        return locked

    monkeypatch.setattr(cli, "_lock_bundle", racing)
    code, out = run(capsys, "start", "--amend", "--held-out", "tests/test_x.py")
    assert code == 2 and "pins never move" in out["message"], out
    pins = [e for e in LedgerStore(plain_mission).events("m1")
            if e.event_type is EventType.MISSION_PLAN and e.payload.get(cli.BUNDLE_PIN)]
    assert len(pins) == 1


# --- D10 --------------------------------------------------------------------


def test_d10_watch_started_in_a_subdirectory_finds_the_squad_start_creates(repo, config_path, monkeypatch, capsys):
    sub = repo / "src"
    monkeypatch.chdir(sub)
    args = cli._build_parser().parse_args(["status", "--watch", "--once"])
    cli._prepare(args)  # the watch command starts before asw start
    assert run(capsys, "start", "x", "--done", "d", "--mission-id", "m1", "--config", config_path)[0] == 0
    assert args.handler(args) == 0
    frame = capsys.readouterr().out
    assert "waiting" not in frame and "m1" in frame


# --- D11 --------------------------------------------------------------------


def test_d11_agy_result_event_wrapping_a_bare_worker_result_keeps_the_outer_usage():
    raw = json.dumps({"event": "result", "result": result("coder"),
                      "usage": {"input_tokens": 100, "output_tokens": 20}, "total_cost_usd": 0.05})
    found, tokens, cost = spawn.extract_host_result_and_usage("agy", raw)
    assert found is not None and found["role"] == "coder"
    assert (tokens, cost) == (120, 0.05)
    assert found["tokens_used"] == 120 and found["cost_usd"] == 0.05


# --- D12 --------------------------------------------------------------------


def test_d12_readme_matches_amend_and_mission_id_behaviour(plain_mission, capsys):
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    assert run(capsys, "start", "--amend", "--check", "first")[0] == 0
    assert run(capsys, "start", "--amend", "--check", "write-docs", "--max-usd", "5")[0] == 0
    ids = [row.id if hasattr(row, "id") else row["id"] for row in state_of(plain_mission, "m1").checklist]
    assert ids == ["first", "write-docs"]  # --check adds to the planned rows
    assert run(capsys, "start", "--amend", "--replace-checklist", "--check", "only")[0] == 0
    ids = [row.id if hasattr(row, "id") else row["id"] for row in state_of(plain_mission, "m1").checklist]
    assert ids == ["only"]
    amend_lines = [line for line in readme.splitlines() if line.startswith("asw start --amend")]
    assert any("add checklist rows" in line and "--replace-checklist" not in line for line in amend_lines)
    assert any("--replace-checklist" in line and "replace" in line for line in amend_lines)

    claim = next(line for line in readme.splitlines() if "`--mission-id`" in line and "every command" in line)
    assert claim
    parser = cli._build_parser()
    for argv in (["doctor"], ["install-skills"], ["status"], ["finish"], ["reap"], ["resolve", "r"],
                 ["collect", "r"], ["spawn", "r", "s"], ["verify"], ["start", "o"],
                 ["decide", "--role", "r", "--what", "w", "--why", "y", "--evidence", "e", "--result", "r"]):
        assert parser.parse_args([*argv, "--squad-dir", "s", "--mission-id", "m1"]).mission_id == "m1"


# --- G3: exact file paths in allowed prefixes -------------------------------

PYTEST = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
HELD_OUT_README = (
    "from pathlib import Path\n\n"
    "def test_readme():\n"
    "    assert Path('README.md').read_text() == 'new\\n'\n"
    "    assert not Path('README.md.bak').exists()\n"
)


def write_files(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root


@pytest.fixture
def g3_repos(tmp_path):
    files = {
        "src/calc.py": "VALUE = 1\n",
        "README.md": "old\n",
        "tests/test_readme.py": HELD_OUT_README,
        "conftest.py": "# runner config\n",
        "pyproject.toml": '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n',
    }
    base = write_files(tmp_path / "base", files)
    head = write_files(tmp_path / "head", {**files, "README.md": "new\n"})
    bundle = tmp_path / "bundle"
    verify.lock_held_out_bundle([Path("tests/test_readme.py"), Path("conftest.py"), Path("pyproject.toml")],
                                bundle, repo_root=base)
    yield base, head, bundle
    for directory, _, names in os.walk(tmp_path):  # the locked bundle is read-only
        os.chmod(directory, 0o755)
        for name in names:
            if not (Path(directory) / name).is_symlink():
                (Path(directory) / name).chmod(0o644)


@pytest.mark.parametrize("allowed", [("src/", "README.md"), ("src", "README.md/")])
def test_g3_exact_file_prefix_applies_the_named_file(g3_repos, allowed):
    outcome = verify.run_clean_base_g3(*g3_repos, PYTEST, allowed_diff_prefixes=allowed)
    assert outcome["tamper_detected"] == [], outcome
    assert outcome["passed"] and outcome["exit_code"] == 0, outcome


def test_g3_exact_file_prefix_from_the_cli_normalizer_applies_the_named_file(g3_repos):
    allowed = cli._allowed_prefixes(["src", "README.md"], None)
    outcome = verify.run_clean_base_g3(*g3_repos, PYTEST, allowed_diff_prefixes=allowed)
    assert outcome["passed"] and outcome["tamper_detected"] == [], outcome


def test_g3_exact_file_prefix_does_not_allow_names_that_only_share_its_prefix(g3_repos):
    base, head, bundle = g3_repos
    write_files(head, {"README.md.bak": "stale\n", "README.mdx": "other\n", "README.md.d/x.txt": "x\n"})
    outcome = verify.run_clean_base_g3(base, head, bundle, PYTEST, allowed_diff_prefixes=("src/", "README.md"))
    assert outcome["tamper_detected"] == ["README.md.bak", "README.md.d/x.txt", "README.mdx"], outcome
    assert outcome["passed"] is False
    assert outcome["exit_code"] == 0  # README.md was applied; README.md.bak was not copied


@pytest.mark.parametrize("allowed", [("src/", "README.md"), ("src", "README.md/")])
def test_g3_exact_file_prefix_s1_a_file_replacing_the_directory_is_tampering(g3_repos, allowed):
    base, head, bundle = g3_repos
    shutil.rmtree(head / "src")
    write_files(head, {"src": "VALUE = 2\n"})
    outcome = verify.run_clean_base_g3(base, head, bundle, PYTEST, allowed_diff_prefixes=allowed)
    assert outcome["tamper_detected"] == ["src", "src/calc.py"], outcome
    assert outcome["passed"] is False


@pytest.mark.parametrize("allowed", [("src/", "README.md"), ("src", "README.md/")])
def test_g3_exact_file_prefix_s1_a_directory_replacing_the_file_is_tampering(g3_repos, allowed):
    base, head, bundle = g3_repos
    shutil.rmtree(base / "src")
    write_files(base, {"src": "VALUE = 1\n"})
    outcome = verify.run_clean_base_g3(base, head, bundle, PYTEST, allowed_diff_prefixes=allowed)
    assert outcome["tamper_detected"] == ["src", "src/calc.py"], outcome
    assert outcome["passed"] is False


@pytest.mark.parametrize("allowed", [
    ("src/", "README.md"), ("src", "README.md/"), ("src/", "README.md", "README.md/evil.py"),
])
def test_g3_exact_file_prefix_s2_a_directory_replacing_the_file_is_tampering(g3_repos, allowed):
    base, head, bundle = g3_repos
    (head / "README.md").unlink()
    write_files(head, {"README.md/evil.py": "EVIL = True\n"})
    outcome = verify.run_clean_base_g3(base, head, bundle, PYTEST, allowed_diff_prefixes=allowed)
    assert outcome["tamper_detected"] == ["README.md", "README.md/evil.py"], outcome
    assert outcome["passed"] is False


@pytest.mark.parametrize("runner", ["conftest.py", "pyproject.toml"])
def test_g3_exact_file_prefix_never_allows_a_runner_file(g3_repos, runner):
    base, head, bundle = g3_repos
    write_files(head, {runner: (head / runner).read_text() + "# tampered\n"})
    outcome = verify.run_clean_base_g3(base, head, bundle, PYTEST,
                                       allowed_diff_prefixes=("src/", "README.md", runner))
    assert outcome["tamper_detected"] == [runner], outcome
    assert outcome["passed"] is False
