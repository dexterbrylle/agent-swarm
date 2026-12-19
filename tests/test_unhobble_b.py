"""Unhobbling Phase 0, U3 (the 11-command surface) and U2's held-out-bundle redaction.

No test launches a real agent CLI: workers are ``sys.executable -c`` scripts passed with
``--command-json``. Every test runs with a temporary HOME, a temporary cwd and a temporary
config whose ``worktree_root`` is under ``tmp_path``.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401  (suite isolation: git/asw never walk above the temp root)

from asw import cli, herdr, spawn
from asw.spawn import mission_state
from asw.store import LedgerStore

REPO = Path(__file__).resolve().parents[1]
VISIBLE = ["start", "spawn", "collect", "verify", "resolve", "finish", "status", "decide", "reap", "doctor",
           "audit", "install-skills"]
REMOVED = ["init", "plan", "bundle", "wait", "complete", "fail", "checklist", "log"]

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

[roles.worker.models.google]
model = "test-gemini"
effort = "high"

[roles.challenger]
provider_family = "google"
model = "test-gemini"
effort = "high"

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
FIXED = "def next_token(counter):\n    counter['n'] += 1\n    return counter['n']\n"
HELD_OUT = """\
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
from auth import next_token


def test_tokens_are_unique():
    counter = {"n": 0}
    assert next_token(counter) != next_token(counter)
"""


# --- environment ------------------------------------------------------------


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """No real home, no repo config, no real herdr, a pytest shim on PATH, no process left behind."""
    home = tmp_path / "home"
    (home / ".config").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    for kind in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{kind}_NAME", "asw test")
        monkeypatch.setenv(f"GIT_{kind}_EMAIL", "asw@example.invalid")
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    # tmp_path may sit inside another checkout (or its .agent-swarm): neither git nor asw may walk out of it.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.resolve().parent))
    assert cli.find_squad_dir(tmp_path / "cwd") is None and cli.git_toplevel(tmp_path) is None
    shims = tmp_path / "bin"
    shims.mkdir()
    (shims / "pytest").write_text(f'#!/bin/sh\nexec "{sys.executable}" -m pytest -p no:cacheprovider "$@"\n')
    (shims / "pytest").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shims}{os.pathsep}{os.environ['PATH']}")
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


def make_repo(path: Path, config_text: str | None = None) -> Path:
    (path / "src").mkdir(parents=True)
    (path / "tests").mkdir()
    (path / "src" / "auth.py").write_text(BUGGY)
    (path / "tests" / "test_auth.py").write_text(HELD_OUT)
    if config_text is not None:
        (path / "agentswarm.toml").write_text(config_text)
    git(path, "init", "-q", "-b", "main")
    git(path, "add", "-A")
    git(path, "commit", "-qm", "base")
    return path


def worker(result: dict, *, fix: bool = False, sleep: float = 0.0) -> str:
    """A fake worker: optionally commits the fix in its cwd, then prints ``result``."""
    lines = ["import json, pathlib, subprocess, time", f"time.sleep({sleep})"]
    if fix:
        lines += [f"pathlib.Path('src/auth.py').write_text({FIXED!r})",
                  "subprocess.run(['git', 'commit', '-qam', 'fix token race'], check=True)"]
    lines.append(f"print(json.dumps({result!r}))")
    return json.dumps([sys.executable, "-c", "\n".join(lines)])


def result(role: str, *claims: str, status: str = "PASS") -> dict:
    return {"role": role, "status": status, "summary": "done", "artifacts": [], "blocked_reason": None,
            "claims": [{"claim_id": c, "summary": c, "verdict": "VERIFIED", "evidence": None} for c in claims]}


def ledger_state(squad: Path, mission: str):
    return mission_state(LedgerStore(squad).events(mission))


@pytest.fixture
def repo(tmp_path, monkeypatch):
    path = make_repo(tmp_path / "repo")
    monkeypatch.chdir(path)
    return path


# --- the README mission, end to end -------------------------------------------


def readme_mission() -> list[str]:
    text = (REPO / "README.md").read_text(encoding="utf-8")
    block = next(b for b in re.findall(r"```bash\n(.*?)```", text, re.S) if 'asw start "Fix token race"' in b)
    return [line for line in block.replace("\\\n", " ").splitlines() if line.strip()]


def test_readme_mission_runs_as_written_and_finishes_with_every_gate(tmp_path, monkeypatch, capsys):
    repo = make_repo(tmp_path / "repo", CONFIG.format(root=(tmp_path / "worktrees").as_posix()))
    monkeypatch.chdir(repo)
    lines = readme_mission()
    assert [line.split()[:2] for line in lines] == [
        ["asw", "start"], ["asw", "spawn"], ["asw", "collect"], ["asw", "verify"], ["git", "merge"], ["asw", "finish"]]
    import shlex

    outputs = []
    for line in lines:
        argv = shlex.split(line)
        if argv[0] == "git":
            subprocess.run(argv, check=True, capture_output=True)
            continue
        if argv[1] == "spawn":
            argv += ["--command-json", worker(result("coder", "repro"), fix=True)]
        code, out = run(capsys, *argv[1:])
        assert code == 0, (line, out)
        outputs.append(out)

    started, spawned, collected, verified, finished = outputs
    squad = repo / ".agent-swarm"
    assert started["mission_id"] == "fix-token-race" and Path(started["squad_dir"]) == squad.resolve()
    assert spawned["work_dir"] == str((tmp_path / "worktrees" / "fix-token-race" / "coder").resolve())
    assert collected["outcome"] == "complete" and collected["state"] == "COMPLETED"
    assert verified["replay"]["verdict"] == "VERIFIED"
    assert finished["status"] == "FINISHED"
    assert all(finished["gate_results"][g]["passed"] for g in ("G1", "G2", "G3", "G4"))
    assert finished["gate_results"]["G3"]["status"] == "PASS"
    assert sorted(finished["pruned"]) == sorted([spawned["work_dir"], started["defaults"]["base_dir"]])
    assert not Path(spawned["work_dir"]).exists() and not Path(started["defaults"]["base_dir"]).exists()
    assert not (squad / "current").exists()
    assert "fix-token-race/coder" in git(repo, "branch", "--list", "fix-token-race/coder")  # branches are kept
    assert Path(started["defaults"]["held_out_bundle"]).is_dir()  # and so is the bundle
    assert git(repo, "status", "--porcelain") == ""  # the ledger stays out of git


# --- U3: the command surface --------------------------------------------------


def test_help_lists_exactly_the_eleven_commands_in_order(capsys):
    assert cli.main(["--help"]) == 0
    out = capsys.readouterr().out
    usage = re.search(r"\{([^}]*)\}", out).group(1).split(",")
    assert usage == VISIBLE
    listed = re.findall(r"^    (\S+)\s", out, re.M)
    assert listed == VISIBLE
    for hidden in ("watch", "scrub"):
        assert hidden not in usage and hidden not in listed


@pytest.mark.parametrize("name", REMOVED)
def test_removed_commands_are_argparse_errors(name, capsys):
    assert cli.main([name, "--help"]) == 2
    assert "invalid choice" in capsys.readouterr().err


def test_watch_and_scrub_stay_callable(tmp_path, capsys):
    code, out = run(capsys, "watch", "--once", "--squad-dir", tmp_path / "none")
    assert code == 0 and "waiting" in out
    code, out = run(capsys, "scrub", "--text", "OpenAI wrote this")
    assert code == 0 and "OpenAI" not in out["scrubbed"]


def test_status_watch_works_before_any_mission(tmp_path, capsys):
    code, out = run(capsys, "status", "--watch", "--once")
    assert code == 0 and out.startswith("asw watch: waiting")


def test_start_creates_squad_at_the_git_toplevel_and_others_walk_up(repo, config_path, capsys, monkeypatch):
    sub = repo / "src"
    monkeypatch.chdir(sub)
    code, out = run(capsys, "start", "Fix token race", "--done", "d", "--config", config_path)
    assert code == 0 and Path(out["squad_dir"]) == (repo / ".agent-swarm").resolve()
    assert (repo / ".agent-swarm" / "current").read_text().strip() == "fix-token-race"
    assert (repo / ".agent-swarm" / ".gitignore").read_text() == "*\n"
    code, out = run(capsys, "status")
    assert code == 0 and out["mission_id"] == "fix-token-race" and out["objective"] == "Fix token race"
    code, out = run(capsys, "status", "--events")
    assert code == 0 and [e["event_type"] for e in out] == ["mission_init", "mission_plan"]


def test_start_outside_git_uses_the_cwd_and_records_no_base(config_path, capsys):
    code, out = run(capsys, "start", "Look around", "--done", "d", "--config", config_path)
    assert code == 0 and Path(out["squad_dir"]) == (Path.cwd() / ".agent-swarm").resolve()
    assert out["defaults"]["base_repo"] is None and out["defaults"]["base_sha"] is None
    assert out["defaults"]["base_dir"] is None


def test_commands_without_a_squad_or_a_mission_exit_2(tmp_path, config_path, capsys):
    code, out = run(capsys, "status")
    assert code == 2 and "asw start" in out["message"]
    run(capsys, "start", "x", "--done", "d", "--mission-id", "m1", "--config", config_path)
    (Path.cwd() / ".agent-swarm" / "current").unlink()
    code, out = run(capsys, "status")
    assert code == 2 and out["message"] == "No active mission: run asw start"
    code, out = run(capsys, "status", "--mission-id", "m1")
    assert code == 0 and out["mission_id"] == "m1"


def test_start_mission_ids_and_the_current_mission(config_path, capsys):
    flags = ["--done", "d", "--config", config_path]
    code, out = run(capsys, "start", "  Fix: the TOKEN race!! now, please, before the release  ", *flags)
    assert code == 0 and out["mission_id"] == "fix-the-token-race-now-please-before-the"
    code, out = run(capsys, "start", "Another", *flags)
    assert code == 2 and "still active" in out["message"]
    code, out = run(capsys, "start", "Another", *flags, "--mission-id", "m2")
    assert code == 0 and (Path.cwd() / ".agent-swarm" / "current").read_text().strip() == "m2"
    code, out = run(capsys, "start", "Again", *flags, "--mission-id", "m2")
    assert code == 2 and "already exists" in out["message"]
    code, out = run(capsys, "start", "!!!", *flags, "--mission-id", "m3")
    assert code == 0
    run(capsys, "reap", "--abort")
    code, out = run(capsys, "start", "!!!", *flags)
    assert code == 2 and "--mission-id" in out["message"]
    assert run(capsys, "start", "--done", "d")[0] == 2  # no objective
    assert run(capsys, "start", "x")[0] == 2  # no --done


def test_start_records_defaults_base_worktree_bundle_and_pin(repo, config_path, tmp_path, capsys):
    code, out = run(capsys, "start", "Fix token race", "--done", "d", "--config", config_path,
                    "--check", "repro", "--check", "docs=c2", "--pair", "openai:anthropic", "--max-spawns", "4",
                    "--held-out", "tests/test_auth.py", "--test", "pytest -q 'tests/x y.py'",
                    "--test-timeout", "30", "--allowed-prefix", "./src", "--allowed-prefix", "lib/")
    assert code == 0, out
    root = (tmp_path / "worktrees").resolve()
    defaults = out["defaults"]
    assert defaults == {
        "config": str(config_path.resolve()), "base_repo": str(repo.resolve()),
        "base_sha": git(repo, "rev-parse", "HEAD").strip(),
        "base_dir": str(root / "fix-token-race" / "base"),
        "held_out_bundle": str(root / "fix-token-race-held-out"),
        "g3_cmd": ["pytest", "-q", "tests/x y.py"], "g3_timeout": 30.0,
        "allowed_prefixes": ["./src/", "lib/"], "worktree_root": str(root),
    }
    base = Path(defaults["base_dir"])
    assert git(base, "rev-parse", "HEAD").strip() == defaults["base_sha"]
    assert git(base, "status", "--porcelain") == ""
    assert subprocess.run(["git", "-C", str(base), "symbolic-ref", "-q", "HEAD"]).returncode != 0  # detached
    assert (Path(defaults["held_out_bundle"]) / "files" / "tests" / "test_auth.py").is_file()
    assert re.fullmatch(r"[0-9a-f]{64}", out["held_out_bundle_sha256"])
    state = ledger_state(repo / ".agent-swarm", "fix-token-race")
    assert state.defaults == defaults and state.budget.max_spawns == 4
    assert state.cross_vendor_pairs == [("openai", "anthropic")]
    assert [(r["id"], r["claim_id"]) for r in state.checklist] == [("repro", None), ("docs", "c2")]


def test_start_amend_keeps_the_old_plan_semantics(config_path, capsys):
    run(capsys, "start", "x", "--done", "d", "--mission-id", "m1", "--config", config_path)
    code, out = run(capsys, "start", "--amend", "--check", "a", "--wave", "1", "--max-spawns", "3")
    assert code == 0 and out["event"]["event_type"] == "mission_plan"
    squad = Path.cwd() / ".agent-swarm"
    state = ledger_state(squad, "m1")
    assert state.wave == 1 and state.budget.max_spawns == 3 and state.checklist[0]["id"] == "a"
    assert state.defaults["config"] == str(config_path.resolve())  # an amend never drops the defaults
    assert run(capsys, "start", "--amend")[0] == 2  # nothing to amend
    run(capsys, "spawn", "scout", "look", "--provider", "anthropic",
        "--command-json", worker(result("scout")))
    code, out = run(capsys, "start", "--amend", "--max-spawns", "9")
    assert code == 2 and "Cannot raise budgets" in out["message"]
    (Path.cwd() / "held.txt").write_text("secret")
    code, out = run(capsys, "start", "--amend", "--held-out", "held.txt", "--bundle-dir", Path.cwd().parent / "b")
    assert code == 2 and "pins never move" in out["message"]


def test_spawn_write_makes_a_worktree_and_branch_and_records_it(repo, config_path, tmp_path, capsys):
    run(capsys, "start", "Fix token race", "--done", "d", "--config", config_path)
    code, out = run(capsys, "spawn", "coder", "fix it", "--write", "--provider", "openai",
                    "--command-json", worker(result("coder"), sleep=0.2))
    assert code == 0, out
    path = (tmp_path / "worktrees" / "fix-token-race" / "coder").resolve()
    assert out["work_dir"] == str(path) and path.is_dir()
    assert git(path, "rev-parse", "--abbrev-ref", "HEAD").strip() == "fix-token-race/coder"
    details = ledger_state(repo / ".agent-swarm", "fix-token-race").workers["coder"]["details"]
    assert details["work_dir"] == str(path) and details["managed_worktree"] is True
    assert details["branch"] == "fix-token-race/coder"
    assert run(capsys, "collect", "coder")[0] == 0

    # An unused leftover worktree at the start ref is replaced; one with changes is not.
    code, out = run(capsys, "spawn", "coder", "again", "--write", "--provider", "openai",
                    "--command-json", worker(result("coder")))
    assert code == 0, out
    run(capsys, "collect", "coder")
    (path / "src" / "auth.py").write_text("changed\n")
    code, out = run(capsys, "spawn", "coder", "again", "--write", "--provider", "openai",
                    "--command-json", worker(result("coder")))
    assert code == 2 and "--work-dir" in out["message"]


def test_spawn_from_ref_and_plain_work_dirs(repo, config_path, tmp_path, capsys):
    run(capsys, "start", "Fix token race", "--done", "d", "--config", config_path)
    first = git(repo, "rev-parse", "HEAD").strip()
    (repo / "NOTES").write_text("n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "later")
    code, out = run(capsys, "spawn", "coder", "fix", "--write", "--from", "main", "--provider", "openai",
                    "--command-json", worker(result("coder")))
    assert code == 0 and git(Path(out["work_dir"]), "rev-parse", "HEAD").strip() != first
    code, out = run(capsys, "spawn", "scout", "--provider", "anthropic", "--slice-file", repo / "NOTES",
                    "--command-json", worker(result("scout")))
    assert code == 0 and out["work_dir"] == str(repo.resolve())  # no --write: the cwd
    details = ledger_state(repo / ".agent-swarm", "fix-token-race").workers["scout"]["details"]
    assert "managed_worktree" not in details and details["work_dir"] == str(repo.resolve())
    assert run(capsys, "spawn", "x", "a", "--slice-file", repo / "NOTES", "--provider", "anthropic")[0] == 2


def test_spawn_write_without_a_git_base_exits_2(config_path, capsys):
    run(capsys, "start", "x", "--done", "d", "--mission-id", "m1", "--config", config_path)
    code, out = run(capsys, "spawn", "coder", "fix", "--write", "--provider", "openai",
                    "--command-json", worker(result("coder")))
    assert code == 2 and "--work-dir" in out["message"]


@pytest.fixture
def mission(config_path, capsys):
    run(capsys, "start", "x", "--done", "d", "--mission-id", "m1", "--config", config_path)
    return Path.cwd() / ".agent-swarm"


def spawn_worker(capsys, command, role="scout"):
    code, out = run(capsys, "spawn", role, "work", "--provider", "anthropic", "--command-json", command)
    assert code == 0, out
    return out


def test_collect_records_a_complete_result(mission, capsys):
    spawn_worker(capsys, worker(result("scout", "c1"), sleep=0.3))
    code, out = run(capsys, "collect", "scout", "--poll-interval", "0.05")
    assert code == 0 and out["outcome"] == "complete" and out["reason"] is None
    assert out["state"] == "COMPLETED" and out["event"]["event_type"] == "worker_complete"
    assert out["anomaly_flags"] == [] and out["wait"]["exit_code"] == 0
    code, out = run(capsys, "collect", "scout")  # already recorded: nothing more is written
    assert code == 0 and out["outcome"] == "complete" and out["event"] is None


@pytest.mark.parametrize("flags, reason", [(["--wall-timeout", "0.4"], "wall_timeout"),
                                           (["--stall", "0.4"], "no_output_stall")])
def test_collect_records_watchdog_failures(mission, capsys, flags, reason):
    spawn_worker(capsys, json.dumps([sys.executable, "-c", "import time; time.sleep(30)"]))
    code, out = run(capsys, "collect", "scout", "--poll-interval", "0.05", *flags)
    assert code == 1 and out["outcome"] == "failed" and out["reason"] == reason and out["state"] == "FAILED"
    assert ledger_state(mission, "m1").workers["scout"]["fail_reasons"] == [reason]


@pytest.mark.parametrize("printed", ["no json at all", json.dumps(result("other")), json.dumps({"role": "scout"})])
def test_collect_records_a_bad_result(mission, capsys, printed):
    spawn_worker(capsys, json.dumps([sys.executable, "-c", f"print({printed!r})"]))
    code, out = run(capsys, "collect", "scout", "--poll-interval", "0.05")
    assert code == 1 and out["outcome"] == "failed" and out["reason"].startswith("bad_result: ")
    assert ledger_state(mission, "m1").workers["scout"]["state"] == "FAILED"


def test_collect_no_block_result_file_and_fail(mission, tmp_path, capsys):
    spawn_worker(capsys, json.dumps([sys.executable, "-c", "import time; time.sleep(30)"]))
    code, out = run(capsys, "collect", "scout", "--no-block")
    assert code == 0 and out["outcome"] == "running" and out["alive"] is True and out["event"] is None
    assert ledger_state(mission, "m1").workers["scout"]["state"] == "RUNNING"
    code, out = run(capsys, "collect", "scout", "--fail", "lead gave up")
    assert code == 0 and out["outcome"] == "failed" and out["state"] == "FAILED"
    run(capsys, "reap", "--role", "scout")

    spawn_worker(capsys, worker(result("other")), role="helper")
    path = tmp_path / "r.json"
    path.write_text(json.dumps(result("helper", "c9")))
    code, out = run(capsys, "collect", "helper", "--result-file", path)
    assert code == 0 and out["outcome"] == "complete"
    path.write_text(json.dumps(result("nobody")))
    assert run(capsys, "collect", "helper", "--result-file", path)[0] == 2  # role mismatch records nothing


def test_verify_and_resolve_take_positionals_and_recorded_dirs(repo, config_path, capsys):
    run(capsys, "start", "Fix token race", "--done", "d", "--config", config_path, "--check", "docs")
    run(capsys, "spawn", "coder", "fix", "--write", "--provider", "openai",
        "--command-json", worker(result("coder", "repro", "c2"), fix=True))
    assert run(capsys, "collect", "coder")[0] == 0
    code, out = run(capsys, "verify", "coder", "repro", "pytest -q tests/test_auth.py")
    assert code == 0 and out["replay"]["verdict"] == "VERIFIED"
    code, out = run(capsys, "verify", "--claim", "coder:c2:pytest -q tests/test_auth.py")
    assert code == 0 and out["results"][0]["replay"]["verdict"] == "VERIFIED"
    assert run(capsys, "verify", "coder", "repro")[0] == 2
    code, out = run(capsys, "resolve", "docs", "--role", "coder", "--why", "tests cover it")
    assert code == 0 and out["event"]["payload"] == {"item_id": "docs", "resolved_by": "coder",
                                                      "why": "tests cover it"}
    assert run(capsys, "resolve", "nope", "--why", "w")[0] == 2


def test_a_blocked_finish_removes_nothing_and_abort_cleans_up(repo, config_path, capsys):
    run(capsys, "start", "Fix token race", "--done", "d", "--config", config_path,
        "--held-out", "tests/test_auth.py", "--test", "pytest -q")
    run(capsys, "spawn", "coder", "fix", "--write", "--provider", "openai",
        "--command-json", worker(result("coder")))
    run(capsys, "collect", "coder")
    code, out = run(capsys, "finish")  # nothing merged: the held-out test still fails
    assert code == 1 and not out["gate_results"]["G3"]["passed"]
    state = ledger_state(repo / ".agent-swarm", "fix-token-race")
    coder = Path(state.workers["coder"]["details"]["work_dir"])
    assert coder.is_dir() and Path(state.defaults["base_dir"]).is_dir()
    assert (repo / ".agent-swarm" / "current").is_file()

    run(capsys, "spawn", "scout", "look", "--provider", "anthropic",
        "--command-json", json.dumps([sys.executable, "-c", "import time; time.sleep(30)"]))
    code, out = run(capsys, "reap", "--abort")
    assert code == 0 and out["reaped"] == ["scout"] and sorted(out["pruned"]) == sorted(
        [str(coder), state.defaults["base_dir"]])
    assert not coder.exists() and not (repo / ".agent-swarm" / "current").exists()
    assert ledger_state(repo / ".agent-swarm", "fix-token-race").workers["scout"]["state"] == "REAPED"


def test_finish_without_a_bundle_and_with_overrides(mission, capsys):
    code, out = run(capsys, "finish", "--test", "true")
    assert code == 2 and "has no --base-repo" in out["message"]  # a configured G3 command never passes unrun
    assert (mission / "current").exists()
    code, out = run(capsys, "finish")
    assert code == 0 and out["gate_results"]["G3"]["status"] == "NOT_CONFIGURED" and out["pruned"] == []
    assert not (mission / "current").exists()


# --- docs -------------------------------------------------------------------


def test_skill_names_exactly_the_eleven_commands():
    text = (REPO / "skills" / "agent-swarm-skill" / "SKILL.md").read_text(encoding="utf-8")
    named = re.findall(r"`asw ([a-z-]+)", text)
    assert set(named) == set(VISIBLE)
    for gone in REMOVED + ["bundle lock"]:
        assert not re.search(rf"asw {gone}\b", text)
    assert "never writes code or tests itself" in text and "G4 Evidence" in text


@pytest.mark.parametrize("path", ["README.md", "skills/agent-swarm-skill/playbooks/arena.md",
                                  "skills/agent-swarm-skill/playbooks/implement.md",
                                  "skills/agent-swarm-skill/playbooks/interrogate.md",
                                  "skills/agent-swarm-skill/playbooks/investigate.md",
                                  "examples/two-minute-demo/README.md", "examples/two-minute-demo/run_demo.sh"])
def test_docs_and_demo_use_only_the_new_commands(path):
    text = (REPO / path).read_text(encoding="utf-8")
    for gone in REMOVED:
        assert not re.search(rf"\basw {gone}\b", text), gone
    assert not re.search(r"\bcall (init|plan|bundle|wait|complete|fail|checklist|log)\b", text)


# --- U2: the held-out bundle path never reaches a brief ------------------------


def test_spawned_briefs_never_contain_the_bundle_path(tmp_path, config_path, capsys):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    given = tmp_path / "link" / "bundle"
    resolved = (real / "bundle").resolve()
    src = Path.cwd()
    (src / "held.py").write_text("x = 1\n")
    objective = f"Keep {given} and {resolved} secret"
    code, out = run(capsys, "start", objective, "--done", f"tests in {resolved}/files pass",
                    "--mission-id", "m1", "--config", config_path, "--held-out", "held.py",
                    "--bundle-dir", given)
    assert code == 0 and out["defaults"]["held_out_bundle"] == str(resolved)
    slice_file = tmp_path / "slice.md"
    slice_file.write_text(f"Do not read {given}/manifest.json or {resolved}.")
    spawn_worker(capsys, worker(result("scout")))
    run(capsys, "spawn", "other", "--slice-file", slice_file, "--provider", "anthropic",
        "--command-json", worker(result("other")))
    for role in ("scout", "other"):
        brief = (src / ".agent-swarm" / "m1" / "briefs" / f"{role}.md").read_text()
        assert str(resolved) not in brief and str(given) not in brief and str(real) not in brief
    brief = (src / ".agent-swarm" / "m1" / "briefs" / "other.md").read_text()
    assert "Keep [held-out bundle] and [held-out bundle] secret" in brief
    assert "tests in [held-out bundle]/files pass" in brief
    assert "Do not read [held-out bundle]/manifest.json or [held-out bundle]." in brief
