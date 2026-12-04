"""W1.5: bundle locking and G3 source prefixes are reachable from the CLI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import asw.cli
from asw.cli import main
from asw.policy import load_config

REPO = Path(__file__).resolve().parents[1]


def run(capsys, *args):
    code = main(list(args))
    return code, json.loads(capsys.readouterr().out)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    (root / "tests" / "test_x.py").write_text("def test_x():\n    pass\n")
    return root


@pytest.fixture
def squad(tmp_path, capsys):
    path = str(tmp_path / ".squad")
    run(capsys, "init", "--squad-dir", path, "--mission-id", "m1", "--objective", "o", "--done", "d")
    return path


def lock(capsys, repo, out, *paths):
    return run(capsys, "bundle", "lock", "--repo-root", str(repo), "--out", str(out), *paths)


def test_bundle_lock_sha_equals_the_plan_pin(capsys, repo, squad, tmp_path):
    code, out = lock(capsys, repo, tmp_path / "bundle", "tests/test_x.py")
    assert code == 0 and out["ok"]
    assert list(out["manifest"]["files"]) == ["tests/test_x.py"]
    _, planned = run(capsys, "plan", "--squad-dir", squad, "--mission-id", "m1",
                     "--held-out-bundle", str(tmp_path / "bundle"))
    assert planned["held_out_bundle_sha256"] == out["manifest_sha256"]


def test_bundle_lock_errors(capsys, repo, tmp_path):
    code, out = lock(capsys, repo, repo / "bundle", "tests")
    assert (code, out["ok"]) == (2, False)
    code, out = lock(capsys, repo, tmp_path / "bundle", "tests", "tests/typo.py")
    assert (code, out["ok"]) == (2, False)
    assert not (tmp_path / "bundle").exists()


@pytest.mark.parametrize(
    "config_text, flags, expected",
    [
        ('[verify]\nallowed_prefixes = ["lib/"]\n', ["--allowed-prefix", "a/", "--allowed-prefix", "b/"],
         ("a/", "b/")),
        ('[verify]\nallowed_prefixes = ["lib/", "app/"]\n', [], ("lib/", "app/")),
        ("", [], ("src/",)),
    ],
)
def test_finish_prefix_precedence(capsys, repo, squad, tmp_path, monkeypatch, config_text, flags, expected):
    seen = {}

    def fake_g3(*args, **kwargs):
        seen.update(kwargs)
        return {"passed": True, "exit_code": 0, "reason": "ok"}

    monkeypatch.setattr(asw.cli, "run_clean_base_g3", fake_g3)
    lock(capsys, repo, tmp_path / "bundle", "tests")
    (tmp_path / "agentswarm.toml").write_text(config_text)
    monkeypatch.chdir(tmp_path)  # no --config: the cwd file is found, as for other commands
    run(capsys, "plan", "--squad-dir", squad, "--mission-id", "m1", "--held-out-bundle", str(tmp_path / "bundle"))
    code, _ = run(capsys, "finish", "--squad-dir", squad, "--mission-id", "m1", "--base-repo", str(repo),
                  "--head-repo", str(repo), "--held-out-bundle", str(tmp_path / "bundle"),
                  "--g3-cmd-json", '["true"]', *flags)
    assert code == 0
    assert seen["allowed_diff_prefixes"] == expected


@pytest.mark.parametrize("value", ['"src/"', "[]", '[""]', "[1]"])
def test_finish_rejects_malformed_config_prefixes(capsys, squad, tmp_path, value):
    config = tmp_path / "bad.toml"
    config.write_text(f"[verify]\nallowed_prefixes = {value}\n")
    code, out = run(capsys, "finish", "--squad-dir", squad, "--mission-id", "m1", "--base-repo", "b",
                    "--head-repo", "h", "--held-out-bundle", "x", "--g3-cmd-json", '["true"]',
                    "--config", str(config))
    assert (code, out["ok"]) == (2, False) and "allowed_prefixes" in out["message"]


def test_repo_config_declares_verify_prefixes():
    assert load_config(REPO / "src/asw/data/agentswarm.toml")["verify"] == {"allowed_prefixes": ["src/"]}
