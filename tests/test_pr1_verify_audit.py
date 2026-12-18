"""PR #1 review regressions owned by w-d: P1D, P1F, P2G and P2H."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, verify
from asw.audit import audit_ledger
from asw.schema import ClaimVerdict, EventType
from asw.store import LedgerStore

AS_OF = "2027-01-02T00:00:00Z"


@pytest.fixture(autouse=True)
def writable_tmp(tmp_path):
    yield
    for directory, _, names in os.walk(tmp_path):
        os.chmod(directory, 0o755)
        for name in names:
            path = Path(directory) / name
            if not path.is_symlink():
                path.chmod(0o644)


def git_env(tmp_path: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1", GIT_CEILING_DIRECTORIES=str(tmp_path),
        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid",
    )
    return env


def make_repo(tmp_path: Path, name: str, files: dict[str, str]) -> Path:
    repo = tmp_path / name
    repo.mkdir(parents=True)
    for relative, text in files.items():
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    for args in (("init", "-q", "-b", "main"), ("add", "-A"), ("commit", "-qm", "init")):
        subprocess.run(["git", "-C", str(repo), *args], env=git_env(tmp_path), check=True, capture_output=True)
    return repo


def rev(head: Path, tmp_path: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(head), "rev-parse", "HEAD"], env=git_env(tmp_path), check=True, capture_output=True, text=True,
    ).stdout.strip()


def test_p1d_git_head_and_replay_revision_protection(tmp_path):
    base = make_repo(tmp_path, "base", {"src/calc.py": "x = 1\n"})
    head = make_repo(tmp_path, "head", {"src/calc.py": "x = 1\n", "marker": ""})
    (head / "src" / "nested").mkdir()
    head_sha = rev(head, tmp_path)
    assert verify.git_head(head) == head_sha
    assert verify.git_head(head / "src" / "nested") == head_sha
    plain = tmp_path / "plain"
    plain.mkdir()
    assert verify.git_head(plain) is None

    control = verify.replay_code_evidence(
        "c1", "coder", "test -f src/calc.py && test -f marker", base_dir=base, head_dir=head,
    )
    assert control.verdict is ClaimVerdict.VERIFIED

    moved = verify.replay_code_evidence(
        "c1", "coder",
        "test -f marker && git -c user.name=t -c user.email=t@example.invalid commit --allow-empty -q -m during",
        base_dir=base, head_dir=head,
    )
    assert moved.verdict is not ClaimVerdict.VERIFIED

    empty_base, empty_head = tmp_path / "empty-base", tmp_path / "empty-head"
    for repo in (empty_base, empty_head):
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q"], env=git_env(tmp_path), check=True, capture_output=True)
    (empty_head / "marker").write_text("")
    unresolved = verify.replay_code_evidence(
        "c1", "coder", "test -f marker", base_dir=empty_base, head_dir=empty_head,
    )
    assert unresolved.verdict is not ClaimVerdict.VERIFIED


def test_p1f_malformed_events_do_not_steer_audit(tmp_path):
    store = LedgerStore.init(tmp_path / "squad")
    store.append("active-finish", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("active-finish", EventType.WORKER_SPAWNING, {"spawn_token": "t"}, None)
    store.append("active-finish", EventType.MISSION_FINISH, {"status": "ACTIVE"})
    store.append("typed-finish", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("typed-finish", EventType.MISSION_FINISH, {"status": ["FINISHED"]})

    report = audit_ledger(store.db_path, as_of=AS_OF)
    first, second = report["missions"]
    assert first["malformed_payload_events"] == 2
    assert first["lifecycle"]["status"] != "FINISHED"
    assert first["lifecycle"]["has_finish_event"] is False
    assert first["lifecycle"]["finish_events"] == 0
    assert first["launches"]["spawned"] == 0
    assert second["malformed_payload_events"] == 1
    assert second["lifecycle"]["status"] != "FINISHED"
    assert second["lifecycle"]["has_finish_event"] is False
    assert report["totals"]["malformed_payload_events"] == 3
    assert report["totals"]["launches"] == 0
    assert report["ok"] is False


def g3_outcome(tmp_path: Path, name: str, prepare):
    case = tmp_path / name
    base, head = case / "base", case / "head"
    base.mkdir(parents=True)
    head.mkdir(parents=True)
    (base / "src").mkdir()
    (head / "src").mkdir()
    (base / "src" / "ok.py").write_text("x = 1\n")
    (head / "src" / "ok.py").write_text("x = 1\n")
    (base / "test_held.py").write_text("def test_ok():\n    assert True\n")
    (head / "test_held.py").write_text("def test_ok():\n    assert True\n")
    prepare(base, head)
    bundle = case / "bundle"
    verify.lock_held_out_bundle([Path("test_held.py")], bundle, repo_root=base)
    return verify.run_clean_base_g3(base, head, bundle, [sys.executable, "-c", "pass"])


def test_p2g_g3_refuses_every_symlink_change(tmp_path):
    def deleted_link(base, head):
        os.symlink("ok.py", base / "src" / "link")
        assert not (head / "src" / "link").exists()

    def link_to_file(base, head):
        os.symlink("ok.py", base / "src" / "link")
        (head / "src" / "link").write_text("x = 2\n")

    def file_to_link(base, head):
        (base / "src" / "thing.py").write_text("x = 1\n")
        os.symlink("ok.py", head / "src" / "thing.py")

    def new_link(base, head):
        assert not (base / "src" / "new.py").exists()
        os.symlink("ok.py", head / "src" / "new.py")

    for name, prepare, path in (
        ("deleted-link", deleted_link, "src/link"),
        ("link-to-file", link_to_file, "src/link"),
        ("file-to-link", file_to_link, "src/thing.py"),
        ("new-link", new_link, "src/new.py"),
    ):
        outcome = g3_outcome(tmp_path, name, prepare)
        assert outcome["passed"] is False, (name, outcome)
        assert path in outcome["tamper_detected"], (name, outcome)


def test_p2h_audit_random_key(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    store = LedgerStore.init(tmp_path / "squad")
    store.append("mission-alpha", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("mission-alpha", EventType.WORKER_COMPLETE, {"result": {
        "role": "coder", "status": "PASS", "summary": "s",
        "claims": [{"claim_id": "secret-claim", "verdict": "INCONCLUSIVE", "summary": "s"}],
    }}, "coder")

    def report(*extra):
        code = cli.main(["audit", "--squad-dir", str(store.db_path.parent), "--as-of", AS_OF, *extra])
        assert code == 0
        return json.loads(capsys.readouterr().out)

    first, second = report(), report()
    assert first["missions"][0]["mission_id"] == second["missions"][0]["mission_id"]
    randomized = [report("--random-key"), report("--random-key")]
    ids = [item["missions"][0]["mission_id"] for item in randomized]
    assert ids[0] != ids[1]
    assert first["missions"][0]["mission_id"] not in ids
    assert ids[0].startswith("h:") and ids[1].startswith("h:")
    unresolved = [item["missions"][0]["coverage"]["unresolved"][0]["claim_id"] for item in randomized]
    assert unresolved[0] != unresolved[1]
