"""W3.4 ``asw doctor`` and ``asw install-skills``. Nothing here touches the real home."""

import json
import os
import shutil
import subprocess
import sys
from importlib import resources
from pathlib import Path

import pytest

from asw import cli

ROOT = Path(__file__).resolve().parents[1]
SKILL = "agent-swarm-skill"
SOURCE = Path(str(resources.files("asw") / "data" / "skills" / SKILL))
DEFAULTS = (".claude/skills", ".codex/skills", ".gemini/config/skills", ".pi/agent/skills")
NAMES = ["cli:claude", "cli:codex", "cli:agy", "cli:pi", "cli:herdr", "cli:herdr-core",
         "agent_clis", "sqlite_wal", "config", "skills"]


@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch):
    home, bin_dir, work = (tmp_path / name for name in ("home", "bin", "work"))
    for directory in (home, bin_dir, work):
        directory.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.chdir(work)
    return {"home": home, "bin": bin_dir, "work": work, "root": tmp_path}


def fake(sandbox, *names):
    for name in names:
        path = sandbox["bin"] / name
        path.write_text("#!/bin/sh\n", encoding="utf-8")
        path.chmod(0o755)


def run(capsys, *argv):
    code = cli.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


def doctor(capsys, *argv):
    code, report = run(capsys, "doctor", *argv)
    return code, report, {c["name"]: c["ok"] for c in report["checks"]}


def actions(report):
    return [link["action"] for link in report["links"]]


def test_doctor_shape_and_required_checks_alone_decide_the_exit(sandbox, capsys):
    fake(sandbox, "claude", "codex")
    code, report, ok = doctor(capsys)
    assert code == 0 and report["ok"] is True
    assert set(report) == {"ok", "checks"}
    assert [c["name"] for c in report["checks"]] == NAMES
    assert all(set(c) == {"name", "ok", "detail"} and c["detail"] for c in report["checks"])
    assert ok == {name: name in ("cli:claude", "cli:codex", "agent_clis", "sqlite_wal", "config")
                  for name in NAMES}
    assert list(sandbox["work"].iterdir()) == []  # the WAL probe is removed


def test_doctor_herdr_does_not_count_as_an_agent_cli(sandbox, capsys):
    fake(sandbox, "pi", "herdr", "herdr-core")
    code, report, ok = doctor(capsys)
    assert code == 1 and report["ok"] is False
    assert ok["cli:herdr"] and ok["cli:herdr-core"] and not ok["agent_clis"]


def test_doctor_bad_config_is_a_failed_check_not_a_usage_error(sandbox, capsys):
    fake(sandbox, "claude", "agy")
    (sandbox["work"] / "agentswarm.toml").write_text("[runtime\n", encoding="utf-8")
    for argv in ((), ("--config", "missing.toml")):
        code, report, ok = doctor(capsys, *argv)
        assert code == 1 and report["ok"] is False
        assert ok["config"] is False and ok["agent_clis"] and ok["sqlite_wal"]


def test_doctor_unwritable_cwd_fails_sqlite_wal(sandbox, capsys):
    fake(sandbox, "claude", "codex")
    sandbox["work"].chmod(0o555)
    try:
        code, _, ok = doctor(capsys)
    finally:
        sandbox["work"].chmod(0o755)
    assert code == 1 and ok["sqlite_wal"] is False


def test_install_default_targets_then_doctor_sees_the_skills(sandbox, capsys):
    code, report = run(capsys, "install-skills")
    assert code == 0 and report["ok"] is True and actions(report) == ["created"] * 4
    for target, link in zip(DEFAULTS, report["links"]):
        path = sandbox["home"] / target / SKILL
        assert link == {"target": str(path.parent), "path": str(path), "action": "created"}
        assert path.is_symlink() and path.resolve() == SOURCE.resolve()
        assert (path / "playbooks" / "arena.md").is_file()
    assert doctor(capsys)[2]["skills"] is True
    assert actions(run(capsys, "install-skills")[1]) == ["unchanged"] * 4
    (sandbox["home"] / DEFAULTS[0] / SKILL).unlink()
    assert doctor(capsys)[2]["skills"] is False


@pytest.mark.parametrize("dangling", [False, True])
def test_install_replaces_a_stale_link(sandbox, capsys, dangling):
    old = sandbox["root"] / "old"
    if not dangling:
        old.mkdir()
    target = sandbox["root"] / "t"
    target.mkdir()
    (target / SKILL).symlink_to(old)
    assert actions(run(capsys, "install-skills", "--target", str(target), "--dry-run")[1]) == ["would-replace"]
    assert os.readlink(target / SKILL) == str(old)
    code, report = run(capsys, "install-skills", "--target", str(target))
    assert code == 0 and actions(report) == ["replaced"]
    assert (target / SKILL).resolve() == SOURCE.resolve()


@pytest.mark.parametrize("dry_run", [False, True])
def test_install_never_replaces_real_entries_and_continues(sandbox, capsys, dry_run):
    root = sandbox["root"]
    as_dir, as_file, not_a_dir, fresh = (root / n for n in ("d", "f", "n", "fresh"))
    (as_dir / SKILL).mkdir(parents=True)
    (as_dir / SKILL / "mine.md").write_text("mine", encoding="utf-8")
    as_file.mkdir()
    (as_file / SKILL).write_text("mine", encoding="utf-8")
    not_a_dir.write_text("mine", encoding="utf-8")
    # Both spellings of a repeated --target.
    argv = ["install-skills", "--target", str(as_dir), str(as_file), "--target", str(not_a_dir),
            "--target", str(fresh)]
    code, report = run(capsys, *argv, *(["--dry-run"] if dry_run else []))
    assert code == 1 and report["ok"] is False
    assert actions(report) == ["blocked"] * 3 + ["would-create" if dry_run else "created"]
    assert (as_dir / SKILL / "mine.md").read_text(encoding="utf-8") == "mine"
    assert (as_file / SKILL).read_text(encoding="utf-8") == "mine"
    assert not_a_dir.read_text(encoding="utf-8") == "mine"
    assert fresh.exists() is not dry_run
    assert list(sandbox["home"].iterdir()) == []


@pytest.mark.skipif(not shutil.which("make"), reason="make not available")
def test_make_targets_link_and_remove_only_symlinks(sandbox):
    make = shutil.which("make", path=os.defpath) or "/usr/bin/make"
    env = {"HOME": str(sandbox["home"]), "PATH": os.defpath, "PYTHONPATH": str(ROOT / "src"),
           "PYTHONDONTWRITEBYTECODE": "1"}

    def call(target, *overrides):
        done = subprocess.run([make, "-C", str(ROOT), target, f"ASW={sys.executable} -m asw.cli", *overrides],
                              env=env, capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr

    real = sandbox["home"] / DEFAULTS[1] / SKILL
    call("install-skills")
    linked = [sandbox["home"] / target / SKILL for target in DEFAULTS]
    assert all(path.is_symlink() and path.resolve() == SOURCE.resolve() for path in linked)
    real.unlink()
    real.mkdir()
    call("uninstall-skills")
    assert real.is_dir()
    assert not any(os.path.lexists(path) for path in linked if path != real)
    assert SOURCE.is_dir()

    # SKILL_DIRS redirects both targets; the other default directories stay untouched.
    custom = sandbox["root"] / "custom"
    call("install-skills", f"SKILL_DIRS={custom}")
    assert (custom / SKILL).resolve() == SOURCE.resolve()
    assert not any(os.path.lexists(path) for path in linked if path != real)
    call("uninstall-skills", f"SKILL_DIRS={custom}")
    assert not os.path.lexists(custom / SKILL)
