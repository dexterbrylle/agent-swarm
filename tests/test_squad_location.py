"""The ledger lives in the repository where asw was invoked, from any subdirectory."""

import subprocess

import pytest

from asw import cli
from _isolation import git_ceiling  # noqa: F401


@pytest.fixture
def repo(tmp_path):
    top = (tmp_path / "repo").resolve()
    (top / "src" / "deep").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(top)], check=True)
    return top


def test_default_is_the_repository_top_from_a_subdirectory(repo):
    assert cli.default_squad_dir(repo / "src" / "deep") == repo / ".agent-swarm"


def test_an_existing_ledger_is_reused_from_a_subdirectory(repo):
    (repo / ".agent-swarm").mkdir()
    assert cli.default_squad_dir(repo / "src") == repo / ".agent-swarm"


def test_outside_a_repository_it_is_the_directory_itself(tmp_path):
    here = (tmp_path / "plain").resolve()
    here.mkdir()
    assert cli.default_squad_dir(here) == here / ".agent-swarm"


def test_launcher_watch_pane_points_where_start_creates_the_ledger(repo):
    plan = cli.build_launch_plan(None, "claude", None, {}, repo / "src")
    assert plan["watch_argv"][-1] == str(repo / ".agent-swarm")


def test_an_explicit_squad_dir_is_still_relative_to_the_cwd(repo):
    plan = cli.build_launch_plan(None, "claude", "custom", {}, repo / "src")
    assert plan["watch_argv"][-1] == str(repo / "src" / "custom")
