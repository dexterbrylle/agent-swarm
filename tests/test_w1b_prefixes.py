"""G3 exact paths through finish and the clean-base verifier."""

import json
import sys

import pytest

from asw import cli
from asw.verify import lock_held_out_bundle, run_clean_base_g3


@pytest.fixture
def trees(tmp_path):
    base, head, bundle = (tmp_path / name for name in ("base", "head", "bundle"))
    for tree, value in ((base, "base"), (head, "head")):
        (tree / "src").mkdir(parents=True)
        (tree / "src" / "module.py").write_text(value)
        (tree / "agentswarm.toml").write_text(value)
    test = base / "check.py"
    test.write_text("from pathlib import Path\n"
                    "assert Path('agentswarm.toml').read_text() == 'head'\n"
                    "assert Path('src/module.py').read_text() == 'head'\n")
    (head / test.name).write_bytes(test.read_bytes())
    lock_held_out_bundle([test], bundle, repo_root=base)
    yield base, head, bundle
    bundle.chmod(0o755)
    (bundle / "files").chmod(0o755)


@pytest.mark.parametrize("configured", [False, True])
@pytest.mark.parametrize("directory", ["src", "src/"])
def test_f4_finish_accepts_exact_paths_and_directory_prefixes(trees, tmp_path, capsys, configured, directory):
    base, head, bundle = trees
    flags = ["--mission-id", "m1", "--squad-dir", str(tmp_path / "squad")]
    assert cli.main(["init", *flags, "--objective", "verify code", "--done", "G3 passes"]) == 0
    capsys.readouterr()
    if configured:
        config = tmp_path / "config.toml"
        config.write_text(f'[verify]\nallowed_prefixes = ["{directory}", "agentswarm.toml"]\n')
        prefixes = ["--config", str(config)]
    else:
        prefixes = ["--allowed-prefix", directory, "--allowed-prefix", "agentswarm.toml"]
    assert cli.main(["finish", *flags, "--base-repo", str(base), "--head-repo", str(head),
                     "--held-out-bundle", str(bundle), "--g3-cmd-json", json.dumps([sys.executable, "check.py"]),
                     *prefixes]) == 0
    assert json.loads(capsys.readouterr().out)["gate_results"]["G3"]["passed"]


def test_f4_bare_directories_can_be_added_or_removed(trees):
    base, head, bundle = trees
    for tree, directory in ((base, "removed"), (head, "added")):
        (tree / directory).mkdir()
        (tree / directory / "module.py").write_text("value")
    command = [sys.executable, "-c", "from pathlib import Path\n"
               "assert Path('added/module.py').is_file()\n"
               "assert not Path('removed/module.py').exists()\n"]
    outcome = run_clean_base_g3(base, head, bundle, command,
                                allowed_diff_prefixes=("src", "agentswarm.toml", "added", "removed", "absent"))
    assert outcome["tamper_detected"] == []
    assert outcome["passed"]


def test_f4_exact_file_entry_does_not_allow_replacement_directory_contents(trees):
    base, head, bundle = trees
    (head / "agentswarm.toml").unlink()
    (head / "agentswarm.toml").mkdir()
    (head / "agentswarm.toml" / "x").write_text("changed")
    command = [sys.executable, "-c", "from pathlib import Path\n"
               "assert not Path('agentswarm.toml/x').exists()\n"]
    outcome = run_clean_base_g3(base, head, bundle, command,
                                allowed_diff_prefixes=("src/", "agentswarm.toml"))
    assert outcome["exit_code"] == 0 and not outcome["passed"]
    assert outcome["tamper_detected"] == ["agentswarm.toml/x"]


def test_f4_exact_paths_keep_tamper_protections(trees):
    base, head, bundle = trees
    for name in ("agentswarm.toml.bak", "conftest.py", "override.pth"):
        (head / name).write_text("changed")
    (head / "link").symlink_to("agentswarm.toml")
    outcome = run_clean_base_g3(base, head, bundle, [sys.executable, "check.py"],
                                allowed_diff_prefixes=("src/", "agentswarm.toml", "conftest.py", "override.pth", "link"))
    assert outcome["exit_code"] == 0 and not outcome["passed"]
    assert outcome["tamper_detected"] == ["agentswarm.toml.bak", "conftest.py", "link", "override.pth"]


@pytest.mark.parametrize("path", ["/", "./", "../", "/absolute/file", "src/../file", "sub/..hidden"])
def test_f4_rejects_unsafe_paths(trees, path):
    base, head, bundle = trees
    with pytest.raises(ValueError, match="allowed_prefixes"):
        run_clean_base_g3(base, head, bundle, [sys.executable, "check.py"], allowed_diff_prefixes=(path,))
