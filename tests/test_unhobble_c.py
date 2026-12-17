"""Offline U4 checks for the task grid and the spawn prompt variants."""

from __future__ import annotations

import itertools
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401  (suite isolation: git/asw never walk above the temp root)

from asw.cli import RESULT_CONTRACT

ROOT = Path(__file__).resolve().parents[1]
EVAL = ROOT / "examples" / "eval"
PROVIDERS = ("anthropic", "openai", "google", "deepseek")
VARIANTS = ("single", "current", "trimmed")
COLUMNS = ("task", "provider", "variant", "score", "tokens", "usd", "wall_s")
TOTALS = {"env-config": 6, "interval-merge": 5, "inventory-report": 6,
          "lru-cache": 4, "rate-limiter": 4, "retry-policy": 6}


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".config").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.resolve()))
    monkeypatch.setenv("PYTHONPATH", str(ROOT / "src"))
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    return cwd


def test_task_layout():
    tasks = sorted((EVAL / "tasks").iterdir())
    assert [task.name for task in tasks] == sorted(TOTALS)
    hard = []
    for task in tasks:
        statement = (task / "task.md").read_text()
        assert f"held_out_tests: {TOTALS[task.name]}\n" in statement
        if "difficulty: hard\n" in statement:
            hard.append(task.name)
        if task.name == "rate-limiter":
            assert "import setup_demo_repo" in (task / "seed.py").read_text()
        else:
            assert list((task / "repo").rglob("*.py"))
            assert list((task / "held_out").glob("test_*.py"))
            assert list((task / "fix").rglob("*.py"))
    assert len(hard) >= 2


def test_fake_grid(isolated, tmp_path):
    # A missing override must never find a vendor executable in this test.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    vendor_marker = tmp_path / "vendor-called"
    for vendor in ("claude", "codex", "agy", "pi"):
        shim = bin_dir / vendor
        shim.write_text(f'#!/bin/sh\ntouch "{vendor_marker}"\nexit 99\n')
        shim.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    out = tmp_path / "eval"
    done = subprocess.run([sys.executable, str(EVAL / "run_eval.py"), "--fake", "--out", str(out)],
                          cwd=isolated, env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert not vendor_marker.exists()
    rows = json.loads((out / "results.json").read_text())
    assert [(row["task"], row["provider"], row["variant"]) for row in rows] == list(
        itertools.product(sorted(TOTALS), PROVIDERS, VARIANTS))
    for row in rows:
        assert tuple(row) == COLUMNS
        count = TOTALS[row["task"]]
        assert row["score"] == f"{count}/{count}"
        assert row["tokens"] == 1500 and row["usd"] == 0.02 and row["wall_s"] > 0
    table = (out / "results.md").read_text().splitlines()
    assert table[0] == "| " + " | ".join(COLUMNS) + " |"
    assert table[1] == "| " + " | ".join("---" for _ in COLUMNS) + " |"
    assert table[2:] == ["| " + " | ".join(str(row[key]) for key in COLUMNS) + " |" for row in rows]

    missions = list(out.glob("run-*/*/*/*/.agent-swarm/eval/result.json"))
    assert len(missions) == 48
    for path in missions:
        result = json.loads(path.read_text())
        assert result["status"] == "FINISHED"
        assert all(result["gate_results"][gate]["passed"] for gate in ("G1", "G2", "G3", "G4"))
        defaults = result["defaults"]
        for name in ("config", "base_repo", "base_dir", "held_out_bundle", "worktree_root"):
            assert Path(defaults[name]).is_relative_to(out)
        assert Path(defaults["held_out_bundle"]).is_dir()


def test_paid_eval_requires_yes(isolated, tmp_path):
    out = tmp_path / "absent"
    done = subprocess.run([sys.executable, str(EVAL / "run_eval.py"), "--out", str(out)],
                          cwd=isolated, capture_output=True, text=True, timeout=5)
    assert done.returncode == 2
    assert "--yes" in done.stderr and "spends money" in done.stderr
    assert not out.exists()


@pytest.mark.parametrize(("overrides", "custom", "include_domains"), [
    ("", False, True),
    ('[prompts]\nworker_doctrine = "custom.md"\n', True, True),
    ("[prompts]\ninclude_domains = false\n", False, False),
    ('[prompts]\nworker_doctrine = "custom.md"\ninclude_domains = false\n', True, False),
])
def test_spawn_prompt_prefix(isolated, tmp_path, overrides, custom, include_domains):
    config = tmp_path / "agentswarm.toml"
    root = json.dumps(str(tmp_path / "worktrees"))
    config.write_text(f"[runtime]\nworktree_root = {root}\n"
                      "[domains.codebase_readonly]\nread_only = true\n"
                      'capabilities = ["read", "search"]\n' + overrides)
    (tmp_path / "custom.md").write_text("A short worker doctrine.\n")
    squad = tmp_path / "squad"
    base = [sys.executable, "-m", "asw.cli"]

    def invoke(*args):
        done = subprocess.run([*base, *args, "--squad-dir", str(squad)], cwd=isolated,
                              capture_output=True, text=True, timeout=10)
        assert done.returncode == 0, done.stdout + done.stderr
        return json.loads(done.stdout)

    invoke("start", "Evaluate a prompt", "--done", "The worker reports.", "--config", str(config))
    result = {"role": "coder", "status": "PASS", "summary": "ok", "claims": [], "artifacts": [],
              "blocked_reason": None}
    command = json.dumps([sys.executable, "-c", f"print({json.dumps(result)!r})"])
    spawn = invoke("spawn", "coder", "Work on the slice.", "--provider", "anthropic",
                   "--model", "default", "--command-json", command)
    invoke("collect", "coder", "--poll-interval", "0.05")
    brief = Path(spawn["spawn"]["prompt_path"]).read_bytes()
    doctrine = (tmp_path / "custom.md" if custom else ROOT / "doctrine" / "worker.md").read_bytes()
    expected = (doctrine + b"\n\n## Mission\nEvaluate a prompt\n\n"
                b"## Done predicate\nThe worker reports.\n\n## Result schema\n"
                + RESULT_CONTRACT.encode() + b"\n")
    if include_domains:
        expected += b'\n## Domains\n{"codebase_readonly":{"capabilities":["read","search"],"read_only":true}}\n'
    assert brief.split(b"\n## Worker\n", 1)[0] == expected
