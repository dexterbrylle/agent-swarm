"""W2.1: cross-vendor pairs are enforced by `asw spawn`."""

import json
import sys

import pytest

from asw import cli
from asw.schema import EventType
from asw.store import LedgerStore

WRITES = ("--domain", "codebase_write")
MODELS = {"anthropic": "claude-x", "openai": "gpt-x", "google": "gemini-x"}


def run(capsys, *args):
    code = cli.main(list(args))
    return code, json.loads(capsys.readouterr().out)


@pytest.fixture
def mission(tmp_path, capsys):
    flags = ["--mission-id", "m1", "--squad-dir", str(tmp_path / "squad")]
    assert run(capsys, "init", *flags, "--objective", "o", "--done", "d")[0] == 0
    store = LedgerStore(tmp_path / "squad")

    def spawn(role, family, *extra):
        return run(capsys, "spawn", *flags, "--role", role, "--provider", family, "--model", MODELS[family],
                   "--slice", "s", "--work-dir", str(tmp_path),
                   "--command-json", json.dumps([sys.executable, "-c", "pass"]), *extra)

    return store, flags, spawn


def assert_refused(store, spawn, role, family, *extra, names):
    count = len(store.events("m1"))
    code, out = spawn(role, family, *extra)
    assert code == 2, out
    assert all(name in out["message"] for name in names), out
    assert len(store.events("m1")) == count
    return out


@pytest.mark.parametrize("role, extra", [
    ("challenger-1", ()), ("judge", ()), ("critic", ("--role-profile", "judge")),
    ("critic", ("--role-profile", "challenger")),
])
def test_reviewer_sharing_an_author_family_records_nothing(mission, role, extra):
    store, _, spawn = mission
    assert spawn("coder", "anthropic", *WRITES)[0] == 0
    assert_refused(store, spawn, role, "anthropic", *extra, names=["anthropic"])
    assert spawn(role, "openai", *extra)[0] == 0


def test_every_author_family_needs_a_recorded_pair(mission, capsys):
    store, flags, spawn = mission
    assert run(capsys, "plan", *flags, "--pair", "anthropic:openai")[0] == 0
    assert run(capsys, "plan", *flags, "--pair", "anthropic:openai", "--pair", "openai:google")[0] == 0
    assert run(capsys, "status", *flags)[1]["cross_vendor_pairs"] == [
        {"author": "anthropic", "reviewer": "openai"}, {"author": "openai", "reviewer": "google"},
    ]
    assert spawn("coder", "anthropic", *WRITES)[0] == 0
    assert_refused(store, spawn, "judge", "google", names=["anthropic", "google"])
    assert spawn("judge", "openai")[0] == 0


def test_scouts_and_reviewers_are_not_authors(mission):
    _, _, spawn = mission
    assert spawn("mapper", "anthropic", "--role-profile", "scout")[0] == 0
    assert spawn("critic", "openai", "--role-profile", "judge")[0] == 0
    assert spawn("challenger", "openai")[0] == 0
    assert spawn("judge", "anthropic")[0] == 0


def test_earlier_attempts_still_count_as_authors(mission, capsys):
    store, flags, spawn = mission
    assert spawn("coder", "anthropic", *WRITES)[0] == 0
    assert run(capsys, "reap", *flags, "--role", "coder")[0] == 0
    assert spawn("coder", "openai", *WRITES)[0] == 0
    assert_refused(store, spawn, "judge", "anthropic", names=["anthropic"])


def test_author_recorded_after_the_first_check_is_still_seen(mission, monkeypatch):
    store, _, spawn = mission
    real = cli.spawn_worker

    def racing(ledger, *args, **kwargs):
        LedgerStore(ledger.squad_dir).append(
            "m1", EventType.WORKER_SPAWNING, {"provider_family": "openai"}, "late-author")
        return real(ledger, *args, **kwargs)

    monkeypatch.setattr(cli, "spawn_worker", racing)
    assert spawn("judge", "openai")[0] == 2
    assert [e.role for e in store.events("m1") if e.event_type is EventType.WORKER_SPAWNING] == ["late-author"]
