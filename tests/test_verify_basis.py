"""A verification is recorded only while everything it was based on is still current."""

from __future__ import annotations

import hashlib
import json

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli
from asw.evidence import claim_coverage
from asw.schema import EventType
from asw.store import LedgerStore

CLAIMS = [{"claim_id": "c1", "summary": "s", "verdict": "VERIFIED"},
          {"claim_id": "c2", "summary": "s", "verdict": "VERIFIED"}]


@pytest.fixture
def mission(tmp_path, capsys):
    """One completed worker whose recorded directories are the ones verify uses by default."""
    flags = ["--mission-id", "m1", "--squad-dir", str(tmp_path / "squad")]
    assert cli.main(["start", "o", *flags, "--done", "d", "--base", str(tmp_path)]) == 0
    capsys.readouterr()
    store = LedgerStore(tmp_path / "squad")
    for name in ("base", "one", "two"):
        (tmp_path / name).mkdir()
    (tmp_path / "one" / "ok").touch()
    store.append("m1", EventType.MISSION_PLAN, {"defaults": {"base_dir": str(tmp_path / "base")}})
    launch(store, tmp_path / "one", "t1")
    return store, flags


def launch(store, work_dir, token, claims=CLAIMS):
    store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": token, "work_dir": str(work_dir)}, "coder")
    store.append("m1", EventType.WORKER_COMPLETE, {"result": {
        "role": "coder", "status": "PASS", "summary": "s", "claims": claims}}, "coder")


SINGLE = ["coder", "c1", "test -f ok"]
BATCH = ["--claim", "coder:c1:test -f ok", "--claim", "coder:c2:test -f ok"]
forms = pytest.mark.parametrize("form, replay", [(SINGLE, "replay_code_evidence"), (BATCH, "replay_claims_parallel")],
                                ids=["single", "batch"])


def run(capsys, flags, form):
    code = cli.main(["verify", *flags, *form])
    return code, json.loads(capsys.readouterr().out)


def verified(store):
    return [e for e in store.events("m1") if e.event_type is EventType.CLAIM_VERIFIED]


def after(monkeypatch, name, action):
    """Run ``action`` once, right after ``cli.<name>`` returns."""
    real, pending = getattr(cli, name), [action]

    def wrapped(*args, **kwargs):
        out = real(*args, **kwargs)
        if pending:
            pending.pop()()
        return out

    monkeypatch.setattr(cli, name, wrapped)


@forms
def test_unchanged_basis_is_recorded(mission, capsys, form, replay):
    store, flags = mission
    code, out = run(capsys, flags, form)
    assert code == 0 and out["ok"], out
    assert claim_coverage(store.events("m1"))["independently_verified"] == len(verified(store)) > 0


@forms
def test_relaunch_in_another_directory_during_replay(mission, tmp_path, capsys, monkeypatch, form, replay):
    store, flags = mission
    after(monkeypatch, replay, lambda: launch(store, tmp_path / "two", "t2"))
    code, out = run(capsys, flags, form)
    assert code == 2 and "during replay" in out["message"] and not verified(store)


@forms
def test_relaunch_between_reading_directories_and_replaying(mission, tmp_path, capsys, monkeypatch, form, replay):
    """The new launch works in ``two``, where the command fails; a pass in ``one`` says nothing about it."""
    store, flags = mission
    after(monkeypatch, "_replay_dirs", lambda: launch(store, tmp_path / "two", "t2"))
    code, out = run(capsys, flags, form)
    assert code == 2 and "during replay" in out["message"] and not verified(store)


@forms
def test_relaunch_without_a_new_completion_is_stale_too(mission, tmp_path, capsys, monkeypatch, form, replay):
    store, flags = mission
    after(monkeypatch, replay, lambda: store.append(
        "m1", EventType.WORKER_SPAWNING, {"spawn_token": "t2", "work_dir": str(tmp_path / "one")}, "coder"))
    code, _ = run(capsys, flags, form)
    assert code == 2 and not verified(store)


@forms
def test_a_base_directory_replaced_during_replay(mission, tmp_path, capsys, monkeypatch, form, replay):
    store, flags = mission
    after(monkeypatch, replay, lambda: store.append(
        "m1", EventType.MISSION_PLAN, {"defaults": {"base_dir": str(tmp_path / "two")}}))
    code, _ = run(capsys, flags, form)
    assert code == 2 and not verified(store)


@forms
def test_a_mission_finished_during_replay(mission, capsys, monkeypatch, form, replay):
    store, flags = mission
    after(monkeypatch, replay, lambda: store.append("m1", EventType.MISSION_FINISH, {"status": "FINISHED"}))
    code, out = run(capsys, flags, form)
    assert code == 2 and "already finished" in out["message"]
    assert store.events("m1")[-1].event_type is EventType.MISSION_FINISH


def test_one_stale_claim_rejects_the_whole_batch(mission, capsys, monkeypatch):
    store, flags = mission
    after(monkeypatch, "replay_claims_parallel", lambda: store.append("m1", EventType.CLAIM_VERIFIED, {
        "claim_id": "c2", "verdict": "INCONCLUSIVE"}, "coder"))
    code, out = run(capsys, flags, BATCH)
    assert code == 2 and "coder:c2 changed during replay" in out["message"]
    assert [e.payload["claim_id"] for e in verified(store)] == ["c2"]


@forms
def test_replay_holds_no_write_lock(mission, capsys, monkeypatch, form, replay):
    store, flags = mission
    after(monkeypatch, replay, lambda: store.append("m1", EventType.DECISION, {"what": "w"}, "lead"))
    assert run(capsys, flags, form)[0] == 0  # an unrelated write neither blocks nor invalidates it


@pytest.mark.parametrize("command", ["SELECT [REDACTED_SECRET]", "--"])
@pytest.mark.parametrize("batch", [False, True])
def test_evidence_that_could_not_count_is_not_reported_as_verified(mission, tmp_path, capsys, command, batch):
    """The verdict the CLI prints is the one coverage and G4 will give the recorded event."""
    store, flags = mission
    artifact = tmp_path / "rows"
    artifact.write_text("rows")
    digest = hashlib.sha256(b"rows").hexdigest()
    extra = ["--artifact", str(artifact), "--artifact-hash", digest,
             "--t0", "2026-12-01T00:00:00Z", "--t1", "2026-12-02T00:00:00Z"]
    if batch:
        spec = {"role": "coder", "claim_id": "c1", "command": command, "artifact": str(artifact)}
        form = ["--claim", json.dumps(spec), *extra[2:]]
    else:
        form = ["coder", "c1", *(["--"] if command == "--" else []), command, *extra]
        if command == "--":
            form = [*extra, "--", "coder", "c1", command]
    code, out = run(capsys, flags, form)
    # Older argparse drops every "--", so a bare "--" COMMAND is refused as missing (usage error, 2).
    assert code in ((1, 2) if command == "--" and not batch else (1,)) and out["ok"] is False, out
    assert claim_coverage(store.events("m1"))["independently_verified"] == 0


def test_base_worktree_drift_restores_managed_and_refuses_unmanaged(tmp_path, capsys, monkeypatch):
    def git_run(cwd: Path, *args: str) -> str:
        done = cli._git(cwd, *args)
        return done.stdout.strip()

    wt_root = tmp_path / "wt"
    repo = tmp_path / "repo"
    repo.mkdir()
    git_run(repo, "init", "-q")
    git_run(repo, "config", "user.name", "T")
    git_run(repo, "config", "user.email", "t@example.org")
    (repo / "app.txt").write_text("base\n")
    (repo / ".gitignore").write_text("keep.ignored\n")
    git_run(repo, "add", "app.txt", ".gitignore")
    git_run(repo, "commit", "-q", "-m", "base")
    base_sha = git_run(repo, "rev-parse", "HEAD")

    (repo / "other.txt").write_text("other\n")
    git_run(repo, "add", "other.txt")
    git_run(repo, "commit", "-q", "-m", "other")
    other_sha = git_run(repo, "rev-parse", "HEAD")
    git_run(repo, "checkout", "-q", base_sha)

    managed_base = wt_root / "m1" / "base"
    managed_base.parent.mkdir(parents=True)
    git_run(repo, "worktree", "add", "-q", "--detach", str(managed_base), base_sha)
    (managed_base / "keep.ignored").write_text("ignore me\n")

    head_wt = wt_root / "m1" / "worker"
    git_run(repo, "worktree", "add", "-q", "-b", "m1/worker", str(head_wt), base_sha)
    (head_wt / "app.txt").write_text("fixed\n")
    git_run(head_wt, "add", "app.txt")
    git_run(head_wt, "commit", "-q", "-m", "fix")

    squad = repo / ".agent-swarm"
    store = LedgerStore.init(squad)
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("m1", EventType.MISSION_PLAN, {"defaults": {
        "base_repo": str(repo),
        "base_dir": str(managed_base),
        "base_sha": base_sha,
        "worktree_root": str(wt_root),
        "g3_cmd": ["true"],
        "allowed_prefixes": ["app.txt/"],
    }})
    store.append("m1", EventType.WORKER_SPAWNING, {"work_dir": str(head_wt), "branch": "m1/worker"}, "worker")
    store.append("m1", EventType.WORKER_COMPLETE, {"result": {
        "role": "worker", "status": "PASS", "summary": "ok",
        "claims": [{"claim_id": "c1", "summary": "s", "verdict": "VERIFIED", "evidence": None}],
    }}, "worker")

    # 1. Pre-existing file drift without HEAD move on managed base is restored before replay.
    (managed_base / "app.txt").write_text("corrupted\n")
    (managed_base / "stray.txt").write_text("stray\n")
    code, out = run(capsys, ["--squad-dir", str(squad), "--mission-id", "m1"],
                    ["worker", "c1", "grep -q fixed app.txt"])
    assert code == 0 and out["ok"] is True, out
    assert (managed_base / "app.txt").read_text() == "base\n"
    assert not (managed_base / "stray.txt").exists()
    assert (managed_base / "keep.ignored").read_text() == "ignore me\n"

    # 2. Replay command that mutates base files without moving HEAD AND fails: refused & restored!
    tamper_cmd = f"[ \"$(basename \"$PWD\")\" != base ] || git checkout {other_sha} -- . && false"
    code, out = run(capsys, ["--squad-dir", str(squad), "--mission-id", "m1"],
                    ["worker", "c1", tamper_cmd])
    assert code == 2, out
    assert "changed during replay" in out["message"].lower()
    assert (managed_base / "app.txt").read_text() == "base\n"
    assert not (managed_base / "other.txt").exists()
    assert (managed_base / "keep.ignored").read_text() == "ignore me\n"

    # 3. G3 restores drifted managed base before running.
    (managed_base / "app.txt").write_text("drifted before g3\n")
    rc = cli.main(["finish", "--squad-dir", str(squad), "--mission-id", "m1", "--head", str(head_wt)])
    assert rc == 0, capsys.readouterr()
    capsys.readouterr()
    assert (managed_base / "app.txt").read_text() == "base\n"

    # 4. Unmanaged checkout (outside worktree_root) is NEVER restored, only refused with restore command.
    unmanaged_base = tmp_path / "unmanaged"
    git_run(repo, "worktree", "add", "-q", "--detach", str(unmanaged_base), base_sha)
    (unmanaged_base / "app.txt").write_text("user edit\n")
    ok, restored, msg = cli.verify_base_worktree(unmanaged_base, base_sha, managed=False)
    assert ok is False and restored is False
    assert "reset --hard" in msg and base_sha in msg
    assert (unmanaged_base / "app.txt").read_text() == "user edit\n"

    # 5. Read-only worker replay mutating user checkout without HEAD move is refused & NOT restored.
    store.append("m2", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    store.append("m2", EventType.MISSION_PLAN, {"defaults": {"base_dir": str(unmanaged_base), "base_sha": base_sha}})
    store.append("m2", EventType.WORKER_SPAWNING, {"work_dir": str(repo)}, "ro")
    store.append("m2", EventType.WORKER_COMPLETE, {"result": {
        "role": "ro", "status": "PASS", "summary": "ok",
        "claims": [{"claim_id": "c1", "summary": "s", "verdict": "VERIFIED", "evidence": None}],
    }}, "ro")
    code, out = run(capsys, ["--squad-dir", str(squad), "--mission-id", "m2"],
                    ["ro", "c1", "echo dirty > app.txt && false"])
    assert code == 2 and "restore it with" in out["message"].lower()
    assert (unmanaged_base / "app.txt").read_text() == "user edit\n"

