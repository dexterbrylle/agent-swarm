"""Wave 2 review amendments R1 (symmetric cross-vendor check) and R2' (authors by role profile)."""

import json
import sys

import pytest

from asw import cli
from asw.schema import EventType
from asw.store import LedgerStore

MODELS = {"anthropic": "claude-x", "openai": "gpt-x", "google": "gemini-x"}
WRITES = ("--domain", "codebase_write")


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


@pytest.mark.parametrize("reviewer, extra", [
    ("judge", ()), ("challenger-1", ()), ("critic", ("--role-profile", "judge")),
])
def test_r1_author_sharing_a_reviewer_family_records_nothing(mission, reviewer, extra):
    store, _, spawn = mission
    assert spawn(reviewer, "openai", *extra)[0] == 0
    assert_refused(store, spawn, "coder", "openai", *WRITES, names=["openai"])
    assert spawn("coder", "anthropic", *WRITES)[0] == 0


def test_r1_author_needs_a_pair_with_every_reviewer_family(mission, capsys):
    store, flags, spawn = mission
    assert run(capsys, "plan", *flags, "--pair", "anthropic:openai", "--pair", "google:openai",
               "--pair", "google:anthropic")[0] == 0
    assert spawn("judge", "openai")[0] == 0
    assert spawn("challenger", "anthropic")[0] == 0
    assert_refused(store, spawn, "coder", "anthropic", *WRITES, names=["anthropic"])
    assert spawn("coder", "google", *WRITES)[0] == 0


def test_r1_missing_pair_names_both_families(mission, capsys):
    store, flags, spawn = mission
    assert run(capsys, "plan", *flags, "--pair", "anthropic:openai")[0] == 0
    assert spawn("judge", "openai")[0] == 0
    assert_refused(store, spawn, "coder", "google", *WRITES, names=["google", "openai"])


def test_r1_reviewer_recorded_after_the_first_check_is_still_seen(mission, monkeypatch):
    store, _, spawn = mission
    real = cli.spawn_worker

    def racing(ledger, *args, **kwargs):
        LedgerStore(ledger.squad_dir).append(
            "m1", EventType.WORKER_SPAWNING, {"provider_family": "openai"}, "judge")
        return real(ledger, *args, **kwargs)

    monkeypatch.setattr(cli, "spawn_worker", racing)
    assert spawn("coder", "openai", *WRITES)[0] == 2
    assert [e.role for e in store.events("m1") if e.event_type is EventType.WORKER_SPAWNING] == ["judge"]


@pytest.mark.parametrize("domain", ["codebase_readonly", "review", "codebase_write"])
@pytest.mark.parametrize("reviewer_first", [False, True])
def test_r2_non_scout_workers_are_authors_in_any_domain(mission, domain, reviewer_first):
    store, _, spawn = mission
    author, judge = ("investigator", "anthropic", "--domain", domain), ("judge", "anthropic")
    first, second = (judge, author) if reviewer_first else (author, judge)
    assert spawn(*first)[0] == 0
    assert_refused(store, spawn, *second, names=["anthropic"])


@pytest.mark.parametrize("role", ["writer", "coder-x"])
@pytest.mark.parametrize("domain", ["codebase_readonly", "codebase_write"])
def test_r2_scout_profile_workers_are_not_authors_whatever_their_name(mission, role, domain):
    _, _, spawn = mission
    scout = ("--role-profile", "scout", "--domain", domain)
    assert spawn(role, "openai", *scout)[0] == 0
    assert spawn("judge", "openai")[0] == 0
    assert spawn(f"{role}-later", "openai", *scout)[0] == 0


@pytest.mark.parametrize("role", ["scout", "scout-writer"])
def test_r2_scout_named_workers_with_the_worker_profile_are_authors(mission, role):
    store, _, spawn = mission
    assert spawn(role, "anthropic", "--role-profile", "worker")[0] == 0
    assert_refused(store, spawn, "judge", "anthropic", names=["anthropic"])


def test_r2_a_reviewer_with_a_writing_domain_is_not_an_author(mission):
    _, _, spawn = mission
    assert spawn("judge", "openai", *WRITES)[0] == 0
    assert spawn("challenger", "openai")[0] == 0


def test_r2_spawning_records_the_domain_and_role_profile(mission):
    store, _, spawn = mission
    assert spawn("coder", "anthropic", *WRITES)[0] == 0
    assert spawn("reader", "anthropic", "--role-profile", "scout")[0] == 0
    assert [(e.payload["domain"], e.payload["role_profile"])
            for e in store.events("m1") if e.event_type is EventType.WORKER_SPAWNING] == [
        ("codebase_write", "worker"), ("codebase_readonly", "scout"),
    ]
