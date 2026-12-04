"""Keep config resolution away from the real user config and the checkout's local override."""

import pytest

# These modules resolve config without --config, so they must not run from the checkout,
# where an untracked agentswarm.toml would be layered over the bundled default.
RESOLVES_FROM_CWD = {
    "test_policy",
    "test_spawn_and_invariants",
    "test_verify_and_invariants",
    "test_w1_writer_a",
    "test_w1_writer_b_w14",
    "test_w1_writer_b_w15",
    "test_w1b_workers",
    "test_w2_a_policy",
    "test_w2_b_review",
    "test_w2_b_w21",
    "test_w2_b_w22",
}


@pytest.fixture(autouse=True)
def isolated_config(request, tmp_path_factory, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path_factory.mktemp("xdg")))
    if request.module.__name__.rpartition(".")[2] in RESOLVES_FROM_CWD:
        monkeypatch.chdir(tmp_path_factory.mktemp("cwd"))
