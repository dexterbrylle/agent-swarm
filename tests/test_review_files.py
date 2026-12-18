"""Regression coverage for file ownership and G3 snapshot binding."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import ownership, verify
from asw.fsutil import open_lock


@pytest.mark.parametrize("marker", [None, b"asw staging 0:0 forged\n"], ids=["unmarked", "forged-marker"])
def test_staging_cleaner_leaves_unowned_directory(tmp_path, marker):
    target = tmp_path / "bundle"
    unrelated = tmp_path / (".bundle.staging-" + "0" * 32)
    unrelated.mkdir()
    note = unrelated / "note"
    note.write_text("keep")
    if marker is not None:
        (unrelated / ".asw-staging").write_bytes(marker)
    with ownership.staged_directory(target):
        assert note.is_file()
        assert note.read_text() == "keep"


def test_discard_restores_swapped_directory(tmp_path, monkeypatch):
    target = tmp_path / "bundle"
    target.mkdir()
    info = target.stat()
    owned = ownership.OwnedDirectory(target, (info.st_dev, info.st_ino))
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "note").write_text("keep")
    rename, identity = os.rename, ownership._identity
    moved = []

    def swap(src, dst, *args, **kwargs):
        if src == target and not moved:
            rename(target, tmp_path / "original")
            rename(victim, target)
            rename(src, dst, *args, **kwargs)
            moved.append(dst)
            return
        return rename(src, dst, *args, **kwargs)

    def clean(path):
        if moved and path == moved[0]:
            ownership._remove_abandoned(target)
        return identity(path)

    monkeypatch.setattr(os, "rename", swap)
    monkeypatch.setattr(ownership, "_identity", clean)
    try:
        discarded = owned.discard()
    except OSError:
        discarded = False
    assert moved and not discarded
    assert (target / "note").is_file()
    assert (target / "note").read_text() == "keep"


def git(repo, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                   cwd=repo, check=True, capture_output=True)


@pytest.mark.parametrize("change", ["commit", "dirty", "add", "remove"])
def test_g3_refuses_a_moving_tree(tmp_path, monkeypatch, change):
    base, head, bundle = (tmp_path / name for name in ("base", "head", "bundle"))
    (base / "src").mkdir(parents=True)
    (base / "src" / "app.py").write_text("VALUE = 0\n")
    (base / "src" / "stable.py").write_text("VALUE = 0\n")
    (base / "check.py").write_text("from src.app import VALUE\nassert VALUE == 1\n")
    git(base, "init", "-q")
    git(base, "add", ".")
    git(base, "commit", "-qm", "base")
    git(base, "clone", "-q", str(base), str(head))
    verify.lock_held_out_bundle([Path("check.py")], bundle, repo_root=base)
    app = head / "src" / "app.py"
    app.write_text("VALUE = 1\n")

    real_list = verify._list_tree
    real_copy = verify.shutil.copyfile
    real_copy_object = verify.shutil.copyfileobj
    changed = []

    def racing_list(root):
        entries = real_list(root)
        if root == head and not changed and change != "dirty":
            changed.append(True)
            if change == "commit":
                git(head, "add", ".")
                git(head, "commit", "-qm", "head advanced")
            elif change == "add":
                (head / "src" / "new.py").touch()
            else:
                (head / "src" / "stable.py").unlink()
        return entries

    def copy_with_dirty_source(copy, source, target):
        changed.append(True)
        app.write_text("VALUE = 2 - 1\n")
        try:
            return copy(source, target)
        finally:
            app.write_text("VALUE = 1\n")

    def racing_copy(source, target):
        if source == app and change == "dirty":
            return copy_with_dirty_source(real_copy, source, target)
        return real_copy(source, target)

    def racing_copy_object(source, target):
        if change == "dirty" and os.path.samestat(os.fstat(source.fileno()), app.stat()):
            return copy_with_dirty_source(real_copy_object, source, target)
        return real_copy_object(source, target)

    monkeypatch.setattr(verify, "_list_tree", racing_list)
    monkeypatch.setattr(verify.shutil, "copyfile", racing_copy)
    monkeypatch.setattr(verify.shutil, "copyfileobj", racing_copy_object)
    result = verify.run_clean_base_g3(base, head, bundle, [sys.executable, "check.py"])
    assert changed and not result["passed"], result
    assert result["exit_code"] is None


@pytest.mark.parametrize("symlink", [True, False], ids=["symlink", "empty-rollback"])
def test_bundle_caller_directory_is_preserved(tmp_path, symlink):
    repo, outside = tmp_path / "repo", tmp_path / "outside"
    repo.mkdir()
    outside.mkdir(mode=0o750)
    original = outside.stat()
    (repo / "check.py").write_text("assert True\n")
    bundle = tmp_path / "bundle" if symlink else outside
    if symlink:
        bundle.symlink_to(outside, target_is_directory=True)
        refused = False
        try:
            _, _, owned = verify.publish_held_out_bundle([Path("check.py")], bundle, repo_root=repo)
        except ValueError:
            refused = True
        else:
            owned.discard()
        assert refused and bundle.is_symlink()
        assert outside.stat().st_ino == original.st_ino
    else:
        _, _, owned = verify.publish_held_out_bundle([Path("check.py")], bundle, repo_root=repo)
        assert owned.discard()
    assert outside.is_dir() and not list(outside.iterdir())
    assert stat.S_IMODE(outside.stat().st_mode) == stat.S_IMODE(original.st_mode)


@pytest.mark.parametrize("entry", ["manifest.json", "files/check.py"])
def test_bundle_reader_refuses_fifo(tmp_path, entry):
    repo, bundle = tmp_path / "repo", tmp_path / "bundle"
    repo.mkdir()
    (repo / "check.py").write_text("assert True\n")
    verify.lock_held_out_bundle([Path("check.py")], bundle, repo_root=repo)
    fifo = bundle / entry
    fifo.parent.chmod(0o700)
    if entry == "manifest.json":
        fifo.unlink()
        os.mkfifo(fifo)
    code = """
import os
import stat
import sys
from pathlib import Path
from asw.verify import verify_held_out_manifest

bundle, entry = Path(sys.argv[1]), sys.argv[2]
fifo = bundle / entry
real_stat = os.stat
swapped = False

def swap_after_stat(path, *args, **kwargs):
    global swapped
    info = real_stat(path, *args, **kwargs)
    checking_member = path == fifo.name or (path == fifo and kwargs.get("follow_symlinks", True))
    if not swapped and checking_member and stat.S_ISREG(info.st_mode):
        swapped = True
        fifo.unlink()
        os.mkfifo(fifo)
    return info

if entry != "manifest.json":
    os.stat = swap_after_stat
ok, problems = verify_held_out_manifest(bundle)
print(ok, problems)
"""
    try:
        result = subprocess.run([sys.executable, "-c", code, str(bundle), entry], capture_output=True,
                                text=True, timeout=5)
    except subprocess.TimeoutExpired:
        result = None
    assert result is not None, "Bundle verification blocked on a FIFO"
    assert result.returncode == 0, result.stderr
    assert "False" in result.stdout and "regular file" in result.stdout


def test_open_lock_leaves_hardlinked_file_mode_unchanged(tmp_path):
    outside = tmp_path / "outside"
    outside.touch(mode=0o644)
    outside.chmod(0o644)
    lock = tmp_path / ".projections.lock"
    os.link(outside, lock)
    try:
        fd = open_lock(lock)
    except (OSError, ValueError):
        pass
    else:
        os.close(fd)
    assert stat.S_IMODE(outside.stat().st_mode) == 0o644
