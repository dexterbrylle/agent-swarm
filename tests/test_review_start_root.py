"""Regression coverage for worktree-root races, claimed directories, and staging cleanup."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, ownership
from asw.schema import EventType
from asw.store import LedgerStore
from test_resource_ownership import project, start, worktrees  # noqa: F401


def test_start_refuses_a_mission_root_symlink_planted_before_base_creation(project, monkeypatch):
    outside = project / "outside"
    outside.mkdir()
    (outside / "keep").write_text("keep")
    mission_root = project / "trees" / "m1"
    real = cli._lock_bundle

    def racing(paths, root, bundle_dir):
        owned = real(paths, root, bundle_dir)
        if not mission_root.exists() and not mission_root.is_symlink():
            mission_root.symlink_to(outside, target_is_directory=True)
        return owned

    monkeypatch.setattr(cli, "_lock_bundle", racing)
    assert start(project) == 2
    assert mission_root.is_symlink() and mission_root.resolve() == outside.resolve()
    assert not (outside / "base").exists()
    assert (outside / "keep").read_text() == "keep"
    assert worktrees(project) == []


@pytest.mark.parametrize("existing_base", [False, True], ids=["new-base", "existing-empty-base"])
def test_start_detects_a_mission_root_symlink_planted_during_creation(project, monkeypatch, existing_base):
    outside = project / "outside"
    outside.mkdir()
    (outside / "keep").write_text("keep")
    if existing_base:
        (outside / "base").mkdir()
    mission_root = project / "trees" / "m1"
    real = cli.claimed_directory

    @contextmanager
    def racing(path):
        if not mission_root.exists() and not mission_root.is_symlink():
            mission_root.symlink_to(outside, target_is_directory=True)
        with real(path) as owned:
            yield owned

    monkeypatch.setattr(cli, "claimed_directory", racing)
    assert start(project) == 2
    assert mission_root.is_symlink() and mission_root.resolve() == outside.resolve()
    assert (outside / "base").exists() == existing_base
    if existing_base:
        assert list((outside / "base").iterdir()) == []
    assert (outside / "keep").read_text() == "keep"
    assert worktrees(project) == []


def test_amend_refuses_a_symlinked_bundle_dir_and_leaves_the_target_untouched(project):
    assert cli.main([
        "start", "o", "--done", "d", "--squad-dir", str(project / "squad"),
        "--mission-id", "m1", "--config", str(project / "agentswarm.toml"),
    ]) == 0
    target = project / "outside"
    target.mkdir()
    (target / "keep").write_bytes(b"keep")
    inode = target.stat().st_ino
    link = project / "link-bundle"
    link.symlink_to(target, target_is_directory=True)

    status = cli.main([
        "start", "--amend", "--squad-dir", str(project / "squad"), "--mission-id", "m1",
        "--held-out", "tests", "--bundle-dir", str(link),
    ])
    assert status == 2
    assert link.is_symlink() and target.stat().st_ino == inode
    assert {p.name: p.read_bytes() for p in target.iterdir()} == {"keep": b"keep"}
    events = LedgerStore(project / "squad").events("m1")
    assert not any(e.payload.get(cli.BUNDLE_PIN) for e in events)
    assert [e.event_type for e in events] == [EventType.MISSION_INIT, EventType.MISSION_PLAN]


@pytest.mark.parametrize("umask", [0o022, 0o200, 0o777])
def test_claimed_directory_sets_private_mode_under_restrictive_umask(tmp_path, umask):
    script = (
        "import os, stat, sys\n"
        "from pathlib import Path\n"
        "from asw.ownership import claimed_directory\n"
        "os.umask(int(sys.argv[2]))\n"
        "with claimed_directory(Path(sys.argv[1]) / 'base') as owned:\n"
        "    mode = stat.S_IMODE(owned.path.stat().st_mode)\n"
        "assert mode == 0o700, oct(mode)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path), str(umask)],
        capture_output=True, text=True, timeout=30,
        env={**os.environ, "PYTHONPATH": str(Path(cli.__file__).parents[1])},
    )
    assert done.returncode == 0, done.stderr
    assert stat.S_IMODE((tmp_path / "base").stat().st_mode) == 0o700


def test_claimed_directory_does_not_chmod_through_a_symlink(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    target.chmod(0o755)
    link = tmp_path / "base"
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError):
        with ownership.claimed_directory(link):
            pass
    assert stat.S_IMODE(target.stat().st_mode) == 0o755


def test_staging_removes_its_empty_directory_when_descriptors_run_out(tmp_path):
    script = (
        "import os, resource, sys\n"
        "from pathlib import Path\n"
        "from asw import ownership\n"
        "base = Path(sys.argv[1])\n"
        "soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)\n"
        "real_mkdir = os.mkdir\n"
        "def mkdir(path, mode=0o777, *args, **kwargs):\n"
        "    result = real_mkdir(path, mode, *args, **kwargs)\n"
        "    resource.setrlimit(resource.RLIMIT_NOFILE, (3, hard))\n"
        "    return result\n"
        "os.mkdir = mkdir\n"
        "try:\n"
        "    with ownership.staged_directory(base / 'bundle'):\n"
        "        raise AssertionError('entered staging without a descriptor')\n"
        "except OSError:\n"
        "    pass\n"
        "finally:\n"
        "    resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))\n"
        "left = sorted(p.name for p in base.iterdir())\n"
        "assert left == [], left\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        capture_output=True, text=True, timeout=30,
        env={**os.environ, "PYTHONPATH": str(Path(cli.__file__).parents[1])},
    )
    assert done.returncode == 0, done.stderr
    assert list(tmp_path.iterdir()) == []
