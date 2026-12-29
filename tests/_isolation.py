"""Suite isolation without a runner file: nothing under the pytest temp root may reach a repository
or .agent-swarm above it. A test module opts in with ``from _isolation import git_ceiling  # noqa: F401``."""

from __future__ import annotations

import os

import pytest


@pytest.fixture(scope="module", autouse=True)
def git_ceiling(tmp_path_factory):
    """The temp root may sit inside a checkout (even inside its live .agent-swarm). git and asw stop below it."""
    root = str(tmp_path_factory.getbasetemp().resolve())
    previous = os.environ.get("GIT_CEILING_DIRECTORIES")
    os.environ["GIT_CEILING_DIRECTORIES"] = os.pathsep.join(p for p in (root, previous) if p)
    xdg_dir = tmp_path_factory.getbasetemp() / ".asw-isolated-config"
    xdg_dir.mkdir(exist_ok=True)
    previous_xdg = os.environ.get("XDG_CONFIG_HOME")
    os.environ["XDG_CONFIG_HOME"] = str(xdg_dir.resolve())
    previous_dash = os.environ.get("ASW_NO_DASHBOARD")
    os.environ["ASW_NO_DASHBOARD"] = "1"
    previous_browser = os.environ.get("BROWSER")
    os.environ["BROWSER"] = "true"
    yield
    if previous is None:
        os.environ.pop("GIT_CEILING_DIRECTORIES", None)
    else:
        os.environ["GIT_CEILING_DIRECTORIES"] = previous
    if previous_xdg is None:
        os.environ.pop("XDG_CONFIG_HOME", None)
    else:
        os.environ["XDG_CONFIG_HOME"] = previous_xdg
    if previous_dash is None:
        os.environ.pop("ASW_NO_DASHBOARD", None)
    else:
        os.environ["ASW_NO_DASHBOARD"] = previous_dash
    if previous_browser is None:
        os.environ.pop("BROWSER", None)
    else:
        os.environ["BROWSER"] = previous_browser
