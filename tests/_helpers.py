"""Helpers shared by several test modules, imported by name; an imported autouse fixture applies to
the importing module. Not a conftest.py: G3 treats that as a runner file."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from asw import cli, herdr
from asw.spawn import is_group_alive, mission_state


def git(repo: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
               GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
    done = subprocess.run(["git", "-C", str(repo), *args], env=env, check=True, capture_output=True, text=True)
    return done.stdout.strip()


def make_repo(path: Path) -> Path:
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    (path / "held.txt").write_text("held\n", encoding="utf-8")
    git(path, "add", ".")
    git(path, "commit", "-qm", "init")
    return path


def write_config(tmp_path: Path, worktree_root: Path) -> Path:
    config = tmp_path / "asw.toml"
    config.write_text(
        f'[runtime]\nworktree_root = "{worktree_root}"\n'
        '[roles.worker]\nprovider_family = "anthropic"\nmodel = "m"\n'
        '[domains.codebase_write]\nread_only = false\n'
        'capabilities = ["read", "search", "write_owned_source", "run_sandboxed_checks"]\n'
        '[domains.codebase_readonly]\nread_only = true\ncapabilities = ["read", "search"]\n',
        encoding="utf-8",
    )
    return config


def quick():
    return json.dumps([sys.executable, "-c", "pass"])


def run(capsys, *argv):
    code = cli.main([str(a) for a in argv])
    out = capsys.readouterr().out
    return code, json.loads(out) if out.strip() else None


@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch):
    for name, sub in (("HOME", "home"), ("XDG_CONFIG_HOME", "xdg")):
        (tmp_path / sub).mkdir()
        monkeypatch.setenv(name, str(tmp_path / sub))
    monkeypatch.delenv("HC_TERMINAL_SOCKET", raising=False)


@pytest.fixture(autouse=True)
def no_real_herdr(monkeypatch):
    """This shell may sit inside a live Herdr server: never let a test reach it."""
    monkeypatch.setattr(herdr, "_RUNNER", lambda *a, **k: pytest.fail("real herdr-core called"))
    monkeypatch.delenv("HC_TERMINAL_ID", raising=False)


@pytest.fixture(autouse=True)
def writable_tmp(tmp_path):
    """Locked bundles are read-only; restore permissions so pytest can clean up."""
    yield
    for directory, _, names in os.walk(tmp_path):
        os.chmod(directory, 0o755)
        for name in names:
            path = Path(directory) / name
            if not path.is_symlink():
                path.chmod(0o644)


def gone(pgid: int, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while is_group_alive(pgid):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def python(script: str) -> list[str]:
    return [sys.executable, "-c", script]


def state_of(store):
    return mission_state(store.events("m1"))


def _make_stub(directory: Path, name: str, script: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    stub = directory / name
    stub.write_text("#!/bin/sh\n" + script)
    stub.chmod(0o755)
    return stub


def _stop_pid(pid: int | None) -> None:
    if not pid or pid <= 0:
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        with contextlib.suppress(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)  # our own child stays a zombie, "alive" to kill 0, until reaped
        try:
            os.kill(pid, 0)
        except OSError:
            return
        time.sleep(0.05)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
