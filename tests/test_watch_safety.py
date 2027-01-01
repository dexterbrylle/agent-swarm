"""Watch renders historical data without leaking it or updating the ledger."""

import json

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, spawn
from asw.schema import EventType
from asw.store import LedgerStore

NOW = "2026-12-19T08:00:00.500000Z"


def flags(store, mission="m1"):
    return ["--squad-dir", str(store.squad_dir), "--mission-id", mission]


@pytest.mark.parametrize("command", [["watch"], ["status", "--watch"]])
@pytest.mark.parametrize("another_mission", [False, True])
def test_s8_empty_selection_waits(tmp_path, capsys, command, another_mission):
    store = LedgerStore.init(tmp_path)
    if another_mission:
        store.append("other", EventType.MISSION_INIT)
    before = store.db_path.read_bytes()
    assert cli.main([*command, "--once", *flags(store)]) == 0
    out = capsys.readouterr()
    assert out.out.startswith("asw watch: waiting") and not out.err
    assert store.db_path.read_bytes() == before


@pytest.mark.parametrize("value,source", [
    ("private-value-9721", "env"),
    ("oneLine99\nnextLine88", "env"),
    ("/bundle-with-private-held-out-tests", "bundle"),
])
def test_s8_historical_fields_are_redacted_before_width_cuts(tmp_path, capsys, monkeypatch, value, source):
    store = LedgerStore.init(tmp_path)
    controls = "\x1b]0;window\x07\x1b[2J\x9b\r"
    path = value if source == "bundle" else "/bundle-with-private-held-out-tests"
    role = value if source == "env" and "\n" not in value else "coder"
    store.append("m1", EventType.MISSION_INIT, {"objective": "x" * 91 + " " + value})
    store.append("m1", EventType.MISSION_PLAN, {"defaults": {"held_out_bundle": path}})
    store.append("m1", EventType.WORKER_SPAWNING,
                 {"harness": value, "provider_family": controls + value}, role)
    if source == "env":
        monkeypatch.setenv("WATCH_API_KEY", value)

    def fold(events):
        state = real_fold(events)
        # The current fold builds these fields from enums and numeric spend. Exercise the
        # renderer independently of that validation for historical or malformed states.
        state.status = value
        state.workers[role].update(result_status=value + controls, tokens_used=path + controls)
        return state

    real_fold = cli.mission_state
    monkeypatch.setattr(cli, "mission_state", fold)
    before = store.db_path.read_bytes()
    assert cli.main(["watch", "--once", *flags(store)]) == 0
    out = capsys.readouterr().out
    assert "objective:" in out and "ROLE" in out
    assert value[:8] not in out and path[:8] not in out
    assert all(c.isprintable() or c == "\n" for c in out)
    assert store.db_path.read_bytes() == before


def test_s8_waiting_frame_redacts_multiline_error_and_bundle_path(tmp_path, capsys, monkeypatch):
    store = LedgerStore.init(tmp_path)
    secret = "oneLine99\nnextLine88"
    bundle = "/private-held-out-bundle"
    store.append("m1", EventType.MISSION_INIT)
    store.append("m1", EventType.MISSION_PLAN, {"defaults": {"held_out_bundle": bundle}})
    monkeypatch.setenv("WATCH_API_KEY", secret)

    def fail(*args, **kwargs):
        raise ValueError(f"cannot render {secret} in {bundle}\x1b[2J")

    monkeypatch.setattr(cli, "render_dashboard", fail)
    assert cli.main(["status", "--watch", "--once", *flags(store)]) == 0
    out = capsys.readouterr().out
    assert out.startswith("asw watch: waiting")
    assert all(fragment not in out for fragment in (*secret.splitlines(), bundle, "\x1b"))


def test_s8_finished_result_path_is_redacted_and_printable(tmp_path, monkeypatch):
    secret = "oneLine99\nnextLine88"
    monkeypatch.setenv("WATCH_API_KEY", secret)
    store = LedgerStore.init(tmp_path)
    store.append("m1", EventType.MISSION_INIT)
    store.append("m1", EventType.MISSION_FINISH)
    result_path = tmp_path / f"{secret}\x1b[2J\x1b]0;title\x07\r" / "result.json"
    out = cli.render_dashboard(cli.mission_state(store.events("m1")), NOW, width=200, result_path=result_path)
    assert out.startswith("Next: FINISHED ") and "result.json" in out.splitlines()[0]
    assert all(part not in out for part in secret.splitlines())
    assert all(c.isprintable() or c == "\n" for c in out)


def test_s2_watch_marks_only_the_exited_running_worker(tmp_path, capsys, monkeypatch):
    store = LedgerStore.init(tmp_path)
    store.append("m1", EventType.MISSION_INIT)
    for role, pid in (("gone", 12345), ("alive", 12346)):
        store.append("m1", EventType.WORKER_SPAWNING, {"dispatch_mode": "headless"}, role)
        store.append("m1", EventType.WORKER_RUNNING, {"pid": pid, "pid_start": "start"}, role)
    monkeypatch.setattr(spawn, "_process_info", lambda pid: ("S", "start") if pid == 12346 else None)
    monkeypatch.setattr(spawn, "is_pid_alive", lambda pid: pid == 12346)
    before = store.events("m1")
    assert cli.main(["watch", "--once", *flags(store)]) == 0
    rows = {line.split()[0]: line.lower() for line in capsys.readouterr().out.splitlines()}
    assert "needs collect" in rows["gone"]
    assert "needs collect" not in rows["alive"]
    assert store.events("m1") == before


def test_s2_spawning_without_pid_ages_into_reap_advice(tmp_path, capsys, monkeypatch):
    timestamps = iter(["2026-12-19T07:00:00Z", "2026-12-19T07:59:00Z",
                       "2026-12-19T07:59:00.500000Z", "2026-12-19T07:59:01Z"])
    store = LedgerStore.init(tmp_path, clock=lambda: next(timestamps))
    store.append("m1", EventType.MISSION_INIT)
    for role in ("orphan", "edge", "young"):
        store.append("m1", EventType.WORKER_SPAWNING, {"dispatch_mode": "headless"}, role)
    monkeypatch.setattr(cli, "utc_now", lambda: NOW)
    before = store.events("m1")
    assert cli.main(["status", *flags(store)]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["uncollected"] == ["orphan"]
    assert "asw reap --role ROLE" in status["next_step"] and "orphan" in status["next_step"]
    assert {role: row["needs_collect"] for role, row in status["workers"].items()} == {
        "orphan": True, "edge": False, "young": False,
    }
    assert cli.main(["watch", "--once", *flags(store)]) == 0
    rows = {line.split()[0]: line.lower() for line in capsys.readouterr().out.splitlines()}
    assert "needs collect" in rows["orphan"]
    assert all("needs collect" not in rows[role] for role in ("edge", "young"))
    assert store.events("m1") == before

    assert cli.main(["reap", *flags(store), "--role", "orphan"]) == 0
    assert store.events("m1")[-1].event_type is EventType.WORKER_REAP


def test_s4_resolved_item_requires_explicit_replacement(tmp_path, capsys):
    store = LedgerStore.init(tmp_path)
    selected = flags(store)
    assert cli.main(["start", "objective", *selected, "--done", "done", "--base", str(tmp_path),
                     "--check", "docs", "--check", "tests"]) == 0
    assert cli.main(["resolve", *selected, "docs", "--why", "read"]) == 0
    capsys.readouterr()
    before = store.events("m1")
    amend = ["start", "--amend", *selected, "--check"]
    changed = '{"id": "docs", "item": "different text"}'
    assert cli.main([*amend, changed]) != 0
    message = json.loads(capsys.readouterr().out)["message"]
    assert "docs" in message and "--replace-checklist" in message
    assert store.events("m1") == before
    assert cli.main([*amend, "docs"]) == 0
    assert json.loads(capsys.readouterr().out)["already_applied"]
    assert store.events("m1") == before
    assert cli.main([*amend, '{"id": "tests", "item": "updated"}']) == 0
    assert cli.mission_state(store.events("m1")).checklist[1]["item"] == "updated"
    assert cli.main([*amend, changed, "--replace-checklist"]) == 0
    rows = cli.mission_state(store.events("m1")).checklist
    assert [(row["id"], row["item"], row["resolved"]) for row in rows] == [("docs", "different text", False)]
