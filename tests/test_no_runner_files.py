"""tests/ holds test modules only: no pytest runner or interpreter-startup files the G3 gate would flag."""

from __future__ import annotations

import os
from pathlib import Path

TESTS = Path(__file__).resolve().parent
RUNNER_NAMES = frozenset({
    "conftest.py", "pytest.py", "pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg",
    "sitecustomize.py", "usercustomize.py",
})


def _walk():
    """(directory, child names) for every directory under tests/, never following symlinks."""
    for dirpath, dirnames, filenames in os.walk(TESTS, followlinks=False):
        yield Path(dirpath), dirnames + filenames


def _held_out(path: Path) -> bool:
    rel = path.relative_to(TESTS).parts
    return bool(rel) and rel[0].casefold().startswith("heldout")


def test_no_runner_files_outside_held_out():
    found = [str(d / name) for d, names in _walk() for name in names
             if name.casefold() in RUNNER_NAMES and not _held_out(d / name)]
    assert found == []


def test_no_pth_files():
    found = [str(d / name) for d, names in _walk() for name in names if name.casefold().endswith(".pth")]
    assert found == []


def test_no_symlinks():
    found = [str(d / name) for d, names in _walk() for name in names if os.path.islink(d / name)]
    assert found == []
