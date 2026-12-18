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
