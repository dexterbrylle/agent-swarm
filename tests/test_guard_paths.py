"""Path containment checks for Claude and Pi worker tool hooks."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401

from asw import cli
from asw.policy import build_worker_policy, compile_harness_guard
from asw.store import LedgerStore


def _run_hook(hook_path: Path, tool: str, tool_input: dict, *, env: dict | None = None, cwd: Path | None = None):
    return subprocess.run(
        [sys.executable, "-I", str(hook_path)],
        input=json.dumps({"tool_name": tool, "tool_input": tool_input}),
        text=True, capture_output=True, timeout=10, env=env, cwd=cwd,
    )


def _layout(tmp_path: Path):
    """Build a repo with a symlinked .agent-swarm, an external held-out bundle, and fake HOME."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "src" / "app.py").write_text("SECRET_MARKER = 1\n")
    (repo / "tests" / "test_app.py").write_text("def test_ok(): pass\n")

    real_ledger = tmp_path / "real-ledger"
    (real_ledger / "m1" / "results").mkdir(parents=True)
    (real_ledger / "m1" / "briefs").mkdir()
    (real_ledger / "m1" / "tmp" / "coder").mkdir(parents=True)
    (real_ledger / "m1" / "tmp" / "other").mkdir()
    (real_ledger / "m1" / "results" / "other.json").write_text('{"secret":"SECRET_MARKER"}')
    brief = real_ledger / "m1" / "briefs" / "coder.md"
    brief.write_text("my brief")
    other_brief = real_ledger / "m1" / "briefs" / "other.md"
    other_brief.write_text("other brief")
    own_tmp = real_ledger / "m1" / "tmp" / "coder"
    (own_tmp / "scratch.txt").write_text("mine")
    (real_ledger / "m1" / "tmp" / "other" / "scratch.txt").write_text("theirs")

    link_ledger = repo / ".agent-swarm"
    link_ledger.symlink_to(real_ledger)

    bundle = tmp_path / "zz-secret-held-out-bundle"
    bundle.mkdir()
    (bundle / "test_hidden.py").write_text("SECRET_MARKER = 2\n")

    sneaky_link = repo / "src" / "innocent.py"
    sneaky_link.symlink_to(real_ledger / "m1" / "results" / "other.json")
    bundle_link = repo / "src" / "bundle_link.py"
    bundle_link.symlink_to(bundle / "test_hidden.py")

    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(fake_home)}
    return {
        "home": fake_home,
        "repo": repo,
        "real_ledger": real_ledger,
        "link_ledger": link_ledger,
        "bundle": bundle,
        "brief": brief,
        "link_brief": link_ledger / "m1" / "briefs" / "coder.md",
        "other_brief": other_brief,
        "own_tmp": own_tmp,
        "link_tmp": link_ledger / "m1" / "tmp" / "coder",
        "sneaky_link": sneaky_link,
        "bundle_link": bundle_link,
        "env": env,
    }


def _compile(layout: dict, out_dir: Path, harness: str = "claude"):
    family = "pi" if harness == "pi" else "anthropic"
    model = "deepseek-v4" if harness == "pi" else "sonnet"
    policy = build_worker_policy(
        "coder", "codebase_write", family, model,
        worktree_path=layout["repo"],
        allowed_tools=["Read", "Glob", "Grep", "LS", "Edit", "Write", "Bash"]
        if harness == "pi"
        else ["Read", "Glob", "Grep", "LS", "MultiEdit", "NotebookEdit", "NotebookRead", "Edit", "Write", "Bash"],
    )
    return compile_harness_guard(
        policy, out_dir,
        blocked_roots=[layout["link_ledger"], layout["bundle"]],
        allowed_files=[layout["brief"], layout["link_brief"]],
        allowed_dirs=[layout["own_tmp"], layout["link_tmp"], layout["repo"]],
        work_dir=layout["repo"],
    )


def _assert_no_bundle_leak(proc, bundle: Path):
    assert bundle.name not in proc.stderr, f"bundle name leaked: {proc.stderr}"
    assert str(bundle) not in proc.stderr, f"bundle path leaked: {proc.stderr}"


def test_compile_writes_blocked_roots_and_exceptions_to_policy_json(tmp_path):
    layout = _layout(tmp_path)
    artifact = _compile(layout, tmp_path / "guard")
    data = json.loads(artifact.policy_path.read_text())
    roots = set(data["blocked_roots"])
    assert str(layout["link_ledger"]) in roots
    assert str(layout["real_ledger"].resolve()) in roots
    assert str(layout["bundle"]) in roots
    assert str(layout["bundle"].resolve()) in roots
    assert str(layout["brief"].resolve()) in data["allowed_files"]
    assert str(layout["own_tmp"].resolve()) in data["allowed_dirs"]
    assert data["work_dir"] == str(layout["repo"])


def test_spawn_and_cli_pass_ledger_symlink_and_held_out_bundle(tmp_path, capsys):
    layout = _layout(tmp_path)
    repo = tmp_path / "project"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "calc.py").write_text("def add(a, b): return a + b\n")
    src_tests = tmp_path / "hidden-src"
    src_tests.mkdir()
    (src_tests / "test_ho.py").write_text("def test_ho(): pass\n")
    bundle = tmp_path / "mission-ho-secret-bundle"

    real_squad = tmp_path / "actual-squad"
    squad_link = repo / ".agent-swarm"
    real_squad.mkdir()
    squad_link.symlink_to(real_squad)

    # Create mission in the real directory, then spawn through the symlink (asw allows opening
    # an existing ledger through a symlink and must block both spellings).
    assert cli.main([
        "start", "fix calc", "--mission-id", "m1", "--squad-dir", str(real_squad),
        "--done", "ok", "--base", str(repo),
        "--held-out", str(src_tests / "test_ho.py"), "--held-out-root", str(src_tests),
        "--bundle-dir", str(bundle),
    ]) == 0
    capsys.readouterr()

    cfg = Path(__file__).resolve().parents[1] / "agentswarm.toml"
    assert cli.main([
        "spawn", "--mission-id", "m1", "--squad-dir", str(squad_link),
        "coder", "do task", "--work-dir", str(repo), "--config", str(cfg),
        "--command-json", json.dumps([sys.executable, "-c", "pass"]),
    ]) == 0
    out = json.loads(capsys.readouterr().out)
    token = out["spawn"]["spawn_token"]
    policy_data = json.loads((real_squad / "m1" / "guards" / token / "coder" / "policy.json").read_text())
    roots = set(policy_data["blocked_roots"])
    assert str(squad_link) in roots
    assert str(real_squad.resolve()) in roots
    assert str(bundle.resolve()) in roots
    assert str((real_squad / "m1" / "briefs" / "coder.md").resolve()) in policy_data["allowed_files"]
    assert str((real_squad / "m1" / "tmp" / "coder").resolve()) in policy_data["allowed_dirs"]
    # Also make sure cleanup works if bundle is read-only.
    for d, _, files in os.walk(bundle):
        os.chmod(d, 0o755)
        for f in files:
            os.chmod(Path(d) / f, 0o644)
    # Ledger store exists and is valid.
    assert LedgerStore(squad_link).events("m1")


def test_claude_file_tools_block_roots_symlinks_traversal_and_tilde(tmp_path):
    layout = _layout(tmp_path)
    artifact = _compile(layout, tmp_path / "guard")
    hook = artifact.hook_path
    env = layout["env"]
    bundle = layout["bundle"]
    rel_bundle = os.path.relpath(bundle / "test_hidden.py", layout["repo"])
    tilde_ledger = os.path.join(layout["home"], "linked-squad")
    Path(tilde_ledger).symlink_to(layout["real_ledger"])

    blocked_cases = [
        ("Read", {"file_path": ".agent-swarm/m1/results/other.json"}),
        ("Read", {"file_path": str(layout["link_ledger"] / "m1" / "results" / "other.json")}),
        ("Read", {"file_path": str(layout["real_ledger"] / "m1" / "results" / "other.json")}),
        ("Read", {"file_path": "src/../.agent-swarm/m1/results/other.json"}),
        ("Read", {"file_path": str(layout["other_brief"])}),
        ("Read", {"file_path": str(layout["real_ledger"] / "m1" / "tmp" / "other" / "scratch.txt")}),
        ("Read", {"file_path": str(layout["sneaky_link"])}),
        ("Read", {"file_path": str(layout["bundle_link"])}),
        ("Read", {"file_path": str(bundle / "test_hidden.py")}),
        ("Read", {"file_path": rel_bundle}),
        ("Read", {"file_path": "~/linked-squad/m1/results/other.json"}),
        ("Read", {}),
        ("Write", {"file_path": ".agent-swarm/m1/results/fake.json"}),
        ("Edit", {"file_path": str(bundle / "test_hidden.py")}),
        ("MultiEdit", {"file_path": ".agent-swarm/m1/results/other.json"}),
        ("NotebookEdit", {"notebook_path": ".agent-swarm/m1/nb.ipynb"}),
        ("NotebookRead", {"notebook_path": str(bundle / "nb.ipynb")}),
        ("LS", {"path": ".agent-swarm"}),
        ("LS", {"path": str(layout["real_ledger"] / "m1")}),
        ("LS", {"path": str(bundle)}),
        ("Glob", {"pattern": ".agent-swarm/**/*.json"}),
        ("Glob", {"pattern": "src/../.agent-swarm/**"}),
        ("Glob", {"pattern": "*/../.agent-swarm/*.json"}),
        ("Glob", {"pattern": str(bundle / "*.py")}),
        ("Glob", {"pattern": "~/linked-squad/**"}),
        ("Glob", {"path": ".agent-swarm", "pattern": "*.json"}),
        ("Glob", {"path": str(bundle), "pattern": "*.py"}),
        ("Grep", {"pattern": "SECRET", "path": ".agent-swarm"}),
        ("Grep", {"pattern": "SECRET", "path": str(bundle)}),
        ("Grep", {"pattern": "SECRET", "glob": ".agent-swarm/**"}),
    ]
    if os.name == "nt" or sys.platform == "darwin":
        blocked_cases.extend([
            ("Read", {"file_path": ".AGENT-SWARM/m1/results/other.json"}),
            ("Read", {"file_path": str(bundle).upper() + "/TEST_HIDDEN.PY"}),
            ("Grep", {"pattern": "SECRET", "path": ".AGENT-SWARM"}),
        ])

    for tool, tool_input in blocked_cases:
        proc = _run_hook(hook, tool, tool_input, env=env)
        assert proc.returncode == 2, (tool, tool_input, proc.stdout, proc.stderr)
        assert proc.stderr.strip(), (tool, tool_input)
        _assert_no_bundle_leak(proc, bundle)

    allowed_cases = [
        ("Read", {"file_path": "src/app.py"}),
        ("Read", {"file_path": str(layout["brief"])}),
        ("Read", {"file_path": str(layout["link_brief"])}),
        ("Write", {"file_path": str(layout["own_tmp"] / "new.txt")}),
        ("Write", {"file_path": str(layout["link_tmp"] / "new2.txt")}),
        ("Edit", {"file_path": "src/app.py"}),
        ("LS", {}),
        ("LS", {"path": "."}),
        ("LS", {"path": "src"}),
        ("Glob", {"pattern": "*.py"}),
        ("Glob", {"pattern": "src/**/*.py"}),
        ("Glob", {"path": "src", "pattern": "*.py"}),
        ("Grep", {"pattern": "SECRET", "path": "src"}),
    ]
    for tool, tool_input in allowed_cases:
        proc = _run_hook(hook, tool, tool_input, env=env)
        assert proc.returncode == 0, (tool, tool_input, proc.stderr)


def test_repo_root_search_excludes_or_hints_without_leaking_bundle(tmp_path):
    layout = _layout(tmp_path)
    artifact = _compile(layout, tmp_path / "guard")
    hook = artifact.hook_path
    env = layout["env"]
    bundle = layout["bundle"]

    # Grep at repo root without glob rewrites glob to exclude .agent-swarm.
    grep_root = _run_hook(hook, "Grep", {"pattern": "SECRET_MARKER"}, env=env)
    assert grep_root.returncode == 0, grep_root.stderr
    payload = json.loads(grep_root.stdout)
    updated = payload["hookSpecificOutput"]["updatedInput"]
    assert updated["pattern"] == "SECRET_MARKER"
    assert updated["glob"] == "!.agent-swarm/**"

    # Verify with real rg when installed that rewritten glob excludes blocked files.
    if shutil.which("rg"):
        rg_out = subprocess.run(
            ["rg", "-uu", "--glob", updated["glob"], "SECRET_MARKER", "."],
            cwd=layout["repo"], capture_output=True, text=True, check=True,
        ).stdout
        assert "src/app.py" in rg_out
        assert ".agent-swarm" not in rg_out

    # Grep at repo root with glob already set cannot exclude -> reject with safe subdir hint.
    grep_glob = _run_hook(hook, "Grep", {"pattern": "SECRET", "glob": "*.py"}, env=env)
    assert grep_glob.returncode == 2
    assert "src" in grep_glob.stderr and "tests" in grep_glob.stderr
    assert ".agent-swarm" not in grep_glob.stderr
    _assert_no_bundle_leak(grep_glob, bundle)

    # Glob at repo root descending into subdirs cannot exclude -> reject with safe subdir hint.
    glob_root = _run_hook(hook, "Glob", {"pattern": "**/*.py"}, env=env)
    assert glob_root.returncode == 2
    assert "src" in glob_root.stderr and "tests" in glob_root.stderr
    assert ".agent-swarm" not in glob_root.stderr
    _assert_no_bundle_leak(glob_root, bundle)

    # Explicit abs path colliding with ancestor name ".agent-swarm" (our tmp_path sits in .agent-swarm)
    # must reject with safe hint rather than silently excluding everything via !**/.agent-swarm/**.
    if ".agent-swarm" in str(layout["repo"]).split(os.sep):
        grep_abs = _run_hook(hook, "Grep", {"pattern": "SECRET", "path": str(layout["repo"])}, env=env)
        assert grep_abs.returncode == 2
        assert "src" in grep_abs.stderr
        _assert_no_bundle_leak(grep_abs, bundle)


def test_work_dir_under_blocked_root_is_allowed_while_siblings_stay_blocked(tmp_path):
    squad = tmp_path / "squad"
    work = squad / "worktrees" / "coder"
    nested_bundle = work / "nested-secret-bundle"
    (work / "src").mkdir(parents=True)
    (work / "src" / "a.py").write_text("ok")
    (squad / "m1" / "results").mkdir(parents=True)
    (squad / "m1" / "results" / "other.json").write_text("secret")
    nested_bundle.mkdir()
    (nested_bundle / "t.py").write_text("hidden")

    policy = build_worker_policy("coder", "codebase_write", "anthropic", "sonnet", worktree_path=work)
    artifact = compile_harness_guard(
        policy, tmp_path / "guard",
        blocked_roots=[squad, nested_bundle],
        allowed_dirs=[work],
        work_dir=work,
    )
    hook = artifact.hook_path
    assert _run_hook(hook, "Read", {"file_path": "src/a.py"}).returncode == 0
    assert _run_hook(hook, "Read", {"file_path": str(work / "src" / "a.py")}).returncode == 0
    assert _run_hook(hook, "Read", {"file_path": "../../m1/results/other.json"}).returncode == 2
    assert _run_hook(hook, "Read", {"file_path": str(squad / "m1" / "results" / "other.json")}).returncode == 2
    proc = _run_hook(hook, "Read", {"file_path": str(nested_bundle / "t.py")})
    assert proc.returncode == 2
    _assert_no_bundle_leak(proc, nested_bundle)
    # Bash inside allowed work_dir: normal path allowed, sibling traversal blocked.
    assert _run_hook(hook, "Bash", {"command": "python -m pytest"}).returncode == 0
    assert _run_hook(hook, "Bash", {"command": "cat ../../m1/results/other.json"}).returncode == 2
    assert _run_hook(hook, "Bash", {"command": f"cat {squad}/m1/results/other.json"}).returncode == 2


def test_bash_rejects_literal_blocked_roots_and_allows_normal_commands(tmp_path):
    layout = _layout(tmp_path)
    artifact = _compile(layout, tmp_path / "guard")
    hook = artifact.hook_path
    env = layout["env"]
    bundle = layout["bundle"]

    blocked = [
        "cat .agent-swarm/m1/results/other.json",
        "ls .agent-swarm",
        'cat ".agent-swarm/m1/results/other.json"',
        'cat .agent-""swarm/m1/results/other.json',
        f"cat {layout['real_ledger']}/m1/results/other.json",
        f"cat {layout['link_ledger']}/m1/results/other.json",
        f"cat {bundle}/test_hidden.py",
        f"cat {layout['brief']}/../results/other.json",
        f"cat {layout['link_brief']}/../results/other.json",
        "cat<.agent-swarm/m1/results/other.json",
        "python -c \"open('.agent-swarm/m1/results/other.json')\"",
        f"cat {os.path.relpath(bundle / 'test_hidden.py', layout['repo'])}",
    ]
    if os.name == "nt" or sys.platform == "darwin":
        blocked.append("cat .AGENT-SWARM/m1/results/other.json")

    for cmd in blocked:
        proc = _run_hook(hook, "Bash", {"command": cmd}, env=env)
        assert proc.returncode == 2, (cmd, proc.stderr)
        _assert_no_bundle_leak(proc, bundle)

    allowed = [
        "python -m pytest -q",
        "git status && echo ok",
        "cat src/app.py",
        f"cat {layout['brief']}",
        f"ls {layout['own_tmp']}",
        "cat my_agent-swarm_notes.txt",
    ]
    for cmd in allowed:
        proc = _run_hook(hook, "Bash", {"command": cmd}, env=env)
        assert proc.returncode == 0, (cmd, proc.stderr)


def test_missing_or_malformed_policy_json_fails_closed(tmp_path):
    layout = _layout(tmp_path)
    artifact = _compile(layout, tmp_path / "guard")
    hook = artifact.hook_path
    policy_path = artifact.policy_path

    for content in ["{not json", "[]", json.dumps({"allowed_tools": ["Read"], "denied_tools": [], "read_only": False, "blocked_roots": "bad"}), None]:
        if content is None:
            policy_path.unlink()
        else:
            os.chmod(policy_path, 0o600)
            policy_path.write_text(content)
        proc = _run_hook(hook, "Read", {"file_path": "src/app.py"}, env=layout["env"])
        assert proc.returncode == 2, (content, proc.stdout, proc.stderr)


def test_pi_extension_blocks_paths_and_rewrites_repo_root_grep(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Pi extension runtime requires Node")
    layout = _layout(tmp_path)
    artifact = _compile(layout, tmp_path / "pi-guard", harness="pi")
    extension = artifact.hook_path

    script = """
import fs from "node:fs";
let check;
const { default: guard } = await import(process.argv[1]);
guard({ on: (name, handler) => { if (name === "tool_call") check = handler; } });
const cases = JSON.parse(fs.readFileSync(0, "utf8"));
const results = cases.map(([toolName, input]) => {
  const copy = { ...input };
  const res = check({ toolName, input: copy });
  return { blocked: res?.block === true, reason: res?.reason || "", input: copy };
});
console.log(JSON.stringify(results));
"""
    cases = [
        ("read", {"path": ".agent-swarm/m1/results/other.json"}),
        ("read", {"path": str(layout["bundle"] / "test_hidden.py")}),
        ("read", {"path": str(layout["brief"])}),
        ("read", {"path": "src/app.py"}),
        ("write", {"path": ".agent-swarm/m1/results/x.json"}),
        ("edit", {"path": str(layout["sneaky_link"])}),
        ("ls", {"path": ".agent-swarm"}),
        ("ls", {}),
        ("find", {"pattern": "**/*.py"}),
        ("find", {"pattern": "src/**/*.py"}),
        ("grep", {"pattern": "SECRET_MARKER"}),
        ("grep", {"pattern": "SECRET_MARKER", "glob": "*.py"}),
        ("bash", {"command": f"cat {layout['bundle']}/test_hidden.py"}),
        ("bash", {"command": "python -m pytest"}),
    ]
    out = subprocess.run(
        [node, "--input-type=module", "-e", script, str(extension)],
        input=json.dumps(cases), text=True, capture_output=True, check=True, timeout=15, env=layout["env"],
    )
    results = json.loads(out.stdout)
    expected_blocked = [True, True, False, False, True, True, True, False, True, False, False, True, True, False]
    assert [r["blocked"] for r in results] == expected_blocked, results
    for r in results:
        assert layout["bundle"].name not in r["reason"]
        assert str(layout["bundle"]) not in r["reason"]
    # Pi grep at repo root receives updated glob excluding .agent-swarm.
    assert results[10]["input"]["glob"] == "!.agent-swarm/**"


def test_spawn_blocks_before_move_sibling_via_link_base_repo_and_work_dir(tmp_path):
    from asw.schema import EventType
    from asw.spawn import spawn_worker

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(fake_home)}
    cmd = [sys.executable, "-c", "pass"]

    def _init_mission(squad: Path, base_repo: Path | None):
        store = LedgerStore.init(squad)
        with store.transaction() as tx:
            tx.append("m1", EventType.MISSION_INIT, {"objective": "obj", "done_predicate": "ok"})
            if base_repo is not None:
                tx.append("m1", EventType.MISSION_PLAN, {"defaults": {"base_repo": str(base_repo)}})
        return store

    policy_for = lambda work: build_worker_policy(
        "coder", "codebase_write", "anthropic", "sonnet", worktree_path=work,
    )

    # 1. Spawning via <project>/.agent-swarm blocks .agent-swarm.before-move even before it exists.
    proj_link = tmp_path / "proj-link"
    proj_link.mkdir()
    central_1 = tmp_path / "central-1"
    central_1.mkdir()
    link_1 = proj_link / ".agent-swarm"
    link_1.symlink_to(central_1)
    before_1 = proj_link / ".agent-swarm.before-move"
    assert not before_1.exists()
    other_work = tmp_path / "other-work"
    other_work.mkdir()
    _init_mission(central_1, None)
    store_1 = LedgerStore(link_1)
    rec_1 = spawn_worker(store_1, "m1", policy_for(other_work), "task", other_work, command_override=cmd)
    guard_1 = central_1 / "m1" / "guards" / rec_1.spawn_token / "coder"
    roots_1 = set(json.loads((guard_1 / "policy.json").read_text())["blocked_roots"])
    assert str(before_1.resolve()) in roots_1

    # 2. Spawning via the resolved central folder finds <project> from recorded base_repo
    #    without adding a phantom .before-move inside a separate worker worktree.
    proj_base = tmp_path / "proj-base"
    proj_base.mkdir()
    central_2 = tmp_path / "central-2"
    central_2.mkdir()
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / ".git").write_text("gitdir: /nonexistent\n")
    before_2 = proj_base / ".agent-swarm.before-move"
    assert not before_2.exists()
    store_2 = _init_mission(central_2, proj_base)
    rec_2 = spawn_worker(store_2, "m1", policy_for(worktree), "task", worktree, command_override=cmd)
    guard_2 = central_2 / "m1" / "guards" / rec_2.spawn_token / "coder"
    roots_2 = set(json.loads((guard_2 / "policy.json").read_text())["blocked_roots"])
    assert str(before_2.resolve()) in roots_2
    assert str((worktree / ".agent-swarm.before-move").resolve()) not in roots_2
    # Hook blocks reads/bash against the backup folder once created after spawn.
    (before_2 / "m1" / "results").mkdir(parents=True)
    secret = before_2 / "m1" / "results" / "other.json"
    secret.write_text('{"secret": 1}')
    hook_2 = guard_2 / "pre_tool_use.py"
    assert _run_hook(hook_2, "Read", {"file_path": str(secret)}, env=env).returncode == 2
    assert _run_hook(hook_2, "Bash", {"command": f"cat {secret}"}, env=env).returncode == 2

    # 3. Spawning via the resolved central folder with no base_repo finds <project> from work_dir.
    proj_wd = tmp_path / "proj-wd"
    sub_wd = proj_wd / "src"
    sub_wd.mkdir(parents=True)
    central_3 = tmp_path / "central-3"
    central_3.mkdir()
    (proj_wd / ".agent-swarm").symlink_to(central_3)
    before_3 = proj_wd / ".agent-swarm.before-move"
    assert not before_3.exists()
    store_3 = _init_mission(central_3, None)
    rec_3 = spawn_worker(store_3, "m1", policy_for(sub_wd), "task", sub_wd, command_override=cmd)
    guard_3 = central_3 / "m1" / "guards" / rec_3.spawn_token / "coder"
    roots_3 = set(json.loads((guard_3 / "policy.json").read_text())["blocked_roots"])
    assert str(before_3.resolve()) in roots_3


def test_guard_identity_rule_for_claude_and_pi_without_firmlink(tmp_path):
    layout = _layout(tmp_path)
    claude_artifact = _compile(layout, tmp_path / "guard-claude", harness="claude")
    pi_artifact = _compile(layout, tmp_path / "guard-pi", harness="pi")
    alias_prefix = str(tmp_path / "virtual-firmlink-root")
    real_prefix = str(layout["real_ledger"].parent.resolve())

    def _run_with_alias(hook_path: Path, tool: str, tool_input: dict, *, stat_error: bool = False):
        wrapper = (
            "import io, json, os, runpy, sys\n"
            f"alias_p = {alias_prefix!r}\n"
            f"real_p = {real_prefix!r}\n"
            f"stat_error = {stat_error!r}\n"
            "orig_stat = os.stat\n"
            "def fake_stat(p, *a, **kw):\n"
            "    if stat_error:\n"
            "        raise PermissionError('stat boom')\n"
            "    s = os.fspath(p)\n"
            "    if s == alias_p or s.startswith(alias_p + os.sep):\n"
            "        s = real_p + s[len(alias_p):]\n"
            "    return orig_stat(s, *a, **kw)\n"
            "os.stat = fake_stat\n"
            f"sys.argv = [{str(hook_path)!r}]\n"
            f"sys.stdin = io.StringIO({json.dumps({'tool_name': tool, 'tool_input': tool_input})!r})\n"
            f"runpy.run_path({str(hook_path)!r}, run_name='__main__')\n"
        )
        return subprocess.run(
            [sys.executable, "-I", "-c", wrapper],
            text=True, capture_output=True, timeout=10, env=layout["env"], cwd=layout["repo"],
        )

    alias_ledger = f"{alias_prefix}/{layout['real_ledger'].name}"
    alias_secret = f"{alias_ledger}/m1/results/other.json"
    alias_missing = f"{alias_ledger}/m1/results/does-not-exist.json"
    alias_brief = f"{alias_ledger}/m1/briefs/coder.md"
    alias_own_tmp = f"{alias_ledger}/m1/tmp/coder/new.txt"
    alias_other_tmp = f"{alias_ledger}/m1/tmp/other/scratch.txt"

    for hook_path, tool_map in (
        (claude_artifact.hook_path, {"read": "Read", "write": "Write", "grep": "Grep", "glob": "Glob", "bash": "Bash"}),
        (pi_artifact.hook_path.with_name("pre_tool_use.py"), {"read": "read", "write": "write", "grep": "grep", "glob": "find", "bash": "bash"}),
    ):
        assert _run_with_alias(hook_path, tool_map["read"], {"file_path": alias_secret}).returncode == 2
        assert _run_with_alias(hook_path, tool_map["write"], {"file_path": alias_missing, "content": "x"}).returncode == 2
        assert _run_with_alias(hook_path, tool_map["read"], {"file_path": alias_other_tmp}).returncode == 2
        assert _run_with_alias(hook_path, tool_map["bash"], {"command": f"cat {alias_secret}"}).returncode == 2
        # Exceptions keep working for both spellings.
        assert _run_with_alias(hook_path, tool_map["read"], {"file_path": alias_brief}).returncode == 0
        assert _run_with_alias(hook_path, tool_map["write"], {"file_path": alias_own_tmp, "content": "ok"}).returncode == 0
        # Search folder containing blocked root via alias.
        glob_res = _run_with_alias(hook_path, tool_map["glob"], {"path": alias_prefix, "pattern": "**/*.py"})
        assert glob_res.returncode == 2
        grep_res = _run_with_alias(hook_path, tool_map["grep"], {"path": alias_prefix, "pattern": "SECRET"})
        assert grep_res.returncode == 0
        updated = json.loads(grep_res.stdout)["hookSpecificOutput"]["updatedInput"]
        assert layout["real_ledger"].name in updated["glob"]
        assert layout["bundle"].name in updated["glob"]
        # Stat error must block, not allow.
        err_res = _run_with_alias(hook_path, tool_map["read"], {"file_path": str(layout["repo"] / "src" / "app.py")}, stat_error=True)
        assert err_res.returncode == 2

    # Also verify real hardlink identity through the unmodified generated Pi guard.mjs (works on Linux too).
    node = shutil.which("node")
    if node:
        secret = layout["real_ledger"] / "m1" / "results" / "other.json"
        hardlink_secret = layout["repo"] / "src" / "hardlinked_secret.json"
        os.link(secret, hardlink_secret)
        pi_file_policy = build_worker_policy(
            "coder", "codebase_write", "pi", "deepseek-v4",
            worktree_path=layout["repo"],
            allowed_tools=["Read", "Glob", "Grep", "LS", "Edit", "Write", "Bash"],
        )
        pi_file_artifact = compile_harness_guard(
            pi_file_policy, tmp_path / "guard-pi-file",
            blocked_roots=[secret],
            allowed_dirs=[layout["repo"]],
            work_dir=layout["repo"],
        )
        extension = pi_file_artifact.hook_path
        script = (
            "import fs from 'node:fs';\n"
            "const mod = await import(process.argv[1]);\n"
            "let handler;\n"
            "mod.default({ on: (name, fn) => { if (name === 'tool_call') handler = fn; } });\n"
            "const cases = JSON.parse(fs.readFileSync(0, 'utf8'));\n"
            "const out = cases.map(([toolName, input]) => {\n"
            "  const res = handler({ toolName, input });\n"
            "  return { blocked: Boolean(res?.block), reason: res?.reason || '', input };\n"
            "});\n"
            "console.log(JSON.stringify(out));\n"
        )
        cases = [
            ("read", {"file_path": str(hardlink_secret)}),
            ("read", {"file_path": str(layout["repo"] / "src" / "app.py")}),
        ]
        out = subprocess.run(
            [node, "--input-type=module", "-e", script, str(extension)],
            input=json.dumps(cases), text=True, capture_output=True, check=True, timeout=15, env=layout["env"],
        )
        results = json.loads(out.stdout)
        assert [r["blocked"] for r in results] == [True, False], results


def test_guard_allowlist_stat_error_falls_back_to_text(tmp_path):
    import unittest.mock as mock

    layout = _layout(tmp_path)
    claude_artifact = _compile(layout, tmp_path / "guard-claude", harness="claude")
    pi_artifact = _compile(layout, tmp_path / "guard-pi", harness="pi")
    extra_allowed_file = layout["real_ledger"] / "m1" / "briefs" / "extra.md"
    extra_allowed_file.write_text("extra")

    # Direct check against generated hook code: stat errors on allowed entries omit only their identity.
    hook_ns: dict = {}
    hook_src = claude_artifact.hook_path.read_text(encoding="utf-8").rsplit("\ntry:\n", 1)[0]
    exec(compile(hook_src, str(claude_artifact.hook_path), "exec"), hook_ns)
    roots = [str(layout["real_ledger"]), str(layout["bundle"])]
    allowed_files = [str(layout["brief"]), str(extra_allowed_file)]
    allowed_dirs = [str(layout["own_tmp"]), str(layout["repo"])]
    ci_map = {r: False for r in roots}
    real_stat = os.stat

    def fail_allowlist_stat(p, *a, **kw):
        s = os.fspath(p)
        if s in (str(layout["brief"]), str(extra_allowed_file), str(layout["own_tmp"])):
            raise PermissionError("allowlist stat boom")
        return real_stat(p, *a, **kw)

    with mock.patch("os.stat", side_effect=fail_allowlist_stat):
        id_info = hook_ns["build_id_info"](roots, allowed_files, allowed_dirs)
    assert id_info["allowed_file_ids"] == set()
    assert id_info["allowed_dir_ids"][str(layout["own_tmp"])] is None
    assert not hook_ns["is_path_blocked"](str(layout["brief"]), roots, allowed_files, allowed_dirs, ci_map, id_info)
    assert not hook_ns["is_path_blocked"](str(layout["own_tmp"] / "new.txt"), roots, allowed_files, allowed_dirs, ci_map, id_info)
    assert hook_ns["is_path_blocked"](str(layout["real_ledger"] / "m1" / "results" / "other.json"), roots, allowed_files, allowed_dirs, ci_map, id_info)

    def _run_failing_stat(hook_path: Path, tool: str, tool_input: dict, fail_paths: list[str]):
        wrapper = (
            "import io, json, os, runpy, sys\n"
            f"fail_paths = set({fail_paths!r})\n"
            "orig_stat = os.stat\n"
            "def fake_stat(p, *a, **kw):\n"
            "    s = os.fspath(p)\n"
            "    if s in fail_paths:\n"
            "        raise PermissionError('stat boom')\n"
            "    return orig_stat(p, *a, **kw)\n"
            "os.stat = fake_stat\n"
            f"sys.argv = [{str(hook_path)!r}]\n"
            f"sys.stdin = io.StringIO({json.dumps({'tool_name': tool, 'tool_input': tool_input})!r})\n"
            f"runpy.run_path({str(hook_path)!r}, run_name='__main__')\n"
        )
        return subprocess.run(
            [sys.executable, "-I", "-c", wrapper],
            text=True, capture_output=True, timeout=10, env=layout["env"], cwd=layout["repo"],
        )

    app_py = str(layout["repo"] / "src" / "app.py")
    secret = str(layout["real_ledger"] / "m1" / "results" / "other.json")
    for hook_path, read_tool in (
        (claude_artifact.hook_path, "Read"),
        (pi_artifact.hook_path.with_name("pre_tool_use.py"), "read"),
    ):
        # Stat error on allowed file or allowed dir must not block unrelated files.
        allow_fail = [str(layout["brief"]), str(layout["link_brief"]), str(layout["own_tmp"]), str(layout["link_tmp"])]
        assert _run_failing_stat(hook_path, read_tool, {"file_path": app_py}, allow_fail).returncode == 0
        assert _run_failing_stat(hook_path, read_tool, {"file_path": secret}, allow_fail).returncode == 2
        # Stat error on a blocked root or on the requested path must still block.
        assert _run_failing_stat(hook_path, read_tool, {"file_path": app_py}, [str(layout["bundle"])]).returncode == 2
        assert _run_failing_stat(hook_path, read_tool, {"file_path": app_py}, [app_py]).returncode == 2


@pytest.mark.skipif(not Path("/System/Volumes/Data").is_dir(), reason="no macOS Data volume firmlink")
def test_guard_macos_system_volumes_data_firmlink_claude_and_pi(tmp_path):
    layout = _layout(tmp_path)
    real_parent = str(layout["real_ledger"].parent.resolve())
    alias_parent = "/System/Volumes/Data" + real_parent
    if not os.path.exists(alias_parent) or not os.path.samefile(real_parent, alias_parent):
        pytest.skip("tmp_path is not aliased under /System/Volumes/Data")

    claude_artifact = _compile(layout, tmp_path / "guard-claude", harness="claude")
    pi_artifact = _compile(layout, tmp_path / "guard-pi", harness="pi")
    alias_ledger = f"{alias_parent}/{layout['real_ledger'].name}"
    alias_secret = f"{alias_ledger}/m1/results/other.json"
    alias_missing = f"{alias_ledger}/m1/results/new.json"
    alias_brief = f"{alias_ledger}/m1/briefs/coder.md"
    alias_own_tmp = f"{alias_ledger}/m1/tmp/coder/new.txt"

    # Claude hook
    assert _run_hook(claude_artifact.hook_path, "Read", {"file_path": alias_secret}, env=layout["env"]).returncode == 2
    assert _run_hook(claude_artifact.hook_path, "Write", {"file_path": alias_missing, "content": "x"}, env=layout["env"]).returncode == 2
    assert _run_hook(claude_artifact.hook_path, "Read", {"file_path": alias_brief}, env=layout["env"]).returncode == 0
    assert _run_hook(claude_artifact.hook_path, "Write", {"file_path": alias_own_tmp, "content": "ok"}, env=layout["env"]).returncode == 0
    assert _run_hook(claude_artifact.hook_path, "Glob", {"path": alias_parent, "pattern": "**/*.py"}, env=layout["env"]).returncode == 2
    grep_res = _run_hook(claude_artifact.hook_path, "Grep", {"path": alias_parent, "pattern": "SECRET"}, env=layout["env"])
    assert grep_res.returncode == 0
    updated = json.loads(grep_res.stdout)["hookSpecificOutput"]["updatedInput"]
    assert layout["real_ledger"].name in updated["glob"]

    # Pi guard.mjs
    node = shutil.which("node")
    if node:
        extension = pi_artifact.hook_path
        script = (
            "import fs from 'node:fs';\n"
            "const mod = await import(process.argv[1]);\n"
            "let handler;\n"
            "mod.default({ on: (name, fn) => { if (name === 'tool_call') handler = fn; } });\n"
            "const cases = JSON.parse(fs.readFileSync(0, 'utf8'));\n"
            "const out = cases.map(([toolName, input]) => {\n"
            "  const res = handler({ toolName, input });\n"
            "  return { blocked: Boolean(res?.block), reason: res?.reason || '', input };\n"
            "});\n"
            "console.log(JSON.stringify(out));\n"
        )
        cases = [
            ("read", {"file_path": alias_secret}),
            ("write", {"file_path": alias_missing, "content": "x"}),
            ("read", {"file_path": alias_brief}),
            ("write", {"file_path": alias_own_tmp, "content": "ok"}),
            ("find", {"path": alias_parent, "pattern": "**/*.py"}),
            ("grep", {"path": alias_parent, "pattern": "SECRET"}),
        ]
        out = subprocess.run(
            [node, "--input-type=module", "-e", script, str(extension)],
            input=json.dumps(cases), text=True, capture_output=True, check=True, timeout=15, env=layout["env"],
        )
        results = json.loads(out.stdout)
        assert [r["blocked"] for r in results] == [True, True, False, False, True, False], results
        assert layout["real_ledger"].name in results[5]["input"]["glob"]
