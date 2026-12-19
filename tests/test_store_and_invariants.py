"""Proof tests for I1 (ledger atomicity, durability, local disk) and I11 (determinism)."""

from __future__ import annotations

import itertools
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401  (suite isolation: git/asw never walk above the temp root)

from asw import cli
from asw.schema import EventType, LedgerEvent, to_canonical_json
from asw.store import (
    LedgerStore,
    assert_local_filesystem,
    claim_key,
    fold_events,
    render_decisions_tsv,
    render_resume_md,
    unfilled_checklist,
)

SRC = str(Path(__file__).resolve().parents[1] / "src")
WRITERS, PER_WRITER, PAYLOAD_SIZE = 12, 25, 16_384


def counter_clock():
    ticks = itertools.count()
    return lambda: f"2026-01-01T00:00:{next(ticks):06d}Z"


def integrity(store: LedgerStore) -> str:
    conn = store.connect()
    try:
        return conn.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        conn.close()


def spawn_python(script: str, *args: str) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", script, *args],
        env={**os.environ, "PYTHONPATH": SRC},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


# --- I1 ---------------------------------------------------------------------

WRITER = """
import sys, time
from pathlib import Path
from asw.schema import EventType
from asw.store import LedgerStore
squad, name, count, size = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
store = LedgerStore(squad)
Path(squad, "ready-" + name).touch()
while not Path(squad, "go").exists():
    time.sleep(0.005)
for index in range(count):
    store.append("m1", EventType.DECISION, {"index": index, "blob": name[-1] * size}, name)
    print(index, flush=True)
"""


def test_i1_parallel_processes_append_large_payloads_without_loss(tmp_path):
    store = LedgerStore.init(tmp_path)
    names = [f"writer-{chr(ord('a') + i)}" for i in range(WRITERS)]
    procs = [spawn_python(WRITER, str(tmp_path), n, str(PER_WRITER), str(PAYLOAD_SIZE)) for n in names]
    try:
        deadline = time.monotonic() + 60
        while not all((tmp_path / f"ready-{n}").exists() for n in names):
            assert time.monotonic() < deadline, "writers never became ready"
            time.sleep(0.01)
        (tmp_path / "go").touch()  # release all writers at once
        for proc in procs:
            _, err = proc.communicate(timeout=120)
            assert proc.returncode == 0, err
    finally:
        for proc in procs:
            proc.kill()

    events = store.events("m1")
    assert len(events) == WRITERS * PER_WRITER
    assert [e.seq for e in events] == list(range(1, len(events) + 1))
    for name in names:
        mine = [e for e in events if e.role == name]
        assert [e.payload["index"] for e in mine] == list(range(PER_WRITER))
        assert all(e.payload["blob"] == name[-1] * PAYLOAD_SIZE for e in mine)
    # The writers really did interleave, so the lock was contended.
    switches = sum(a.role != b.role for a, b in zip(events, events[1:]))
    assert switches >= WRITERS
    assert integrity(store) == "ok"


def test_i1_sigkilled_writer_leaves_intact_ledger(tmp_path):
    store = LedgerStore.init(tmp_path)
    (tmp_path / "go").touch()
    proc = spawn_python(WRITER, str(tmp_path), "writer-k", "100000", str(PAYLOAD_SIZE))
    try:
        acknowledged = -1
        for line in proc.stdout:
            acknowledged = int(line)
            if acknowledged >= 40:
                break
        proc.send_signal(signal.SIGKILL)
        proc.wait(timeout=30)
    finally:
        proc.kill()
        proc.stdout.close()
        proc.stderr.close()

    assert proc.returncode == -signal.SIGKILL
    assert integrity(store) == "ok"
    events = store.events("m1")
    # Everything acknowledged survived, in order, with no torn row.
    assert len(events) > acknowledged >= 40
    assert [e.payload["index"] for e in events] == list(range(len(events)))
    assert all(len(e.payload["blob"]) == PAYLOAD_SIZE for e in events)
    store.append("m1", EventType.DECISION, {"after": "crash"}, "lead")
    assert len(store.events("m1")) == len(events) + 1


def test_i1_failed_transaction_rolls_back_entirely(tmp_path):
    store = LedgerStore.init(tmp_path)
    with pytest.raises(RuntimeError):
        with store.transaction() as tx:
            tx.append("m1", EventType.DECISION, {"what": "half"}, "lead")
            raise RuntimeError("boom")
    assert store.events() == []


def test_i1_events_table_is_append_only(tmp_path):
    store = LedgerStore.init(tmp_path)
    store.append("m1", EventType.DECISION, {"what": "keep"}, "lead")
    conn = store.connect()
    try:
        for statement in ("UPDATE events SET role = 'x'", "DELETE FROM events"):
            with pytest.raises(sqlite3.DatabaseError, match="append-only"):
                conn.execute(statement)
    finally:
        conn.close()
    assert [e.role for e in store.events()] == ["lead"]


def test_i1_connection_pragmas(tmp_path):
    conn = LedgerStore.init(tmp_path).connect()
    try:
        values = {
            name: conn.execute(f"PRAGMA {name}").fetchone()[0]
            for name in ("journal_mode", "synchronous", "busy_timeout", "foreign_keys")
        }
    finally:
        conn.close()
    assert values == {"journal_mode": "wal", "synchronous": 2, "busy_timeout": 5000, "foreign_keys": 1}


@pytest.mark.parametrize("fs_type", ["nfs", "nfs4", "smbfs", "cifs", "afpfs", "webdav", "sshfs",
                                     "fuse.sshfs", "osxfuse"])
def test_i1_rejects_network_filesystems(tmp_path, fs_type):
    with pytest.raises(ValueError, match="Network filesystem unsupported for SQLite WAL"):
        assert_local_filesystem(tmp_path, lambda _: fs_type)


@pytest.mark.parametrize("fs_type", ["apfs", "hfs", "ext4", "xfs", "btrfs", "zfs", "tmpfs", "ufs", "ntfs"])
def test_i1_accepts_local_filesystems(tmp_path, fs_type):
    assert_local_filesystem(tmp_path, lambda _: fs_type)


@pytest.mark.parametrize("fs_type", ["exfat", "overlay", "unknown", ""])
def test_i1_unrecognized_filesystem_fails_closed(tmp_path, fs_type):
    with pytest.raises(ValueError, match="Unrecognized filesystem"):
        assert_local_filesystem(tmp_path, lambda _: fs_type)


def test_i1_init_rejects_network_mount_before_creating_anything(tmp_path):
    squad = tmp_path / "squad"
    with pytest.raises(ValueError, match="Network filesystem"):
        LedgerStore.init(squad, fs_detector=lambda _: "smbfs")
    assert not squad.exists()


def test_i1_real_detector_accepts_this_disk(tmp_path):
    assert_local_filesystem(tmp_path / "not" / "yet" / "created")


def test_i1_detector_uses_longest_mount_prefix(monkeypatch, tmp_path):
    root = Path(os.path.realpath(tmp_path))
    (root / "net").mkdir()
    (root / "network-not-a-child").mkdir()
    monkeypatch.setattr("asw.store._mount_table", lambda: [("/", "apfs"), (str(root / "net"), "nfs")])
    with pytest.raises(ValueError, match="Network filesystem"):
        assert_local_filesystem(root / "net" / "squad")
    assert_local_filesystem(root / "network-not-a-child")


# --- I11 --------------------------------------------------------------------

CLAIM = {"claim_id": "c1", "summary": "race reproduced", "verdict": "INCONCLUSIVE"}
REPLAYED = {"command": "pytest", "mode": "REPLAY_VERIFIED", "exit_code": 0}


def mission_script(reverse: bool = False):
    """One event of every type; ``reverse`` flips payload key insertion order."""

    def shuffled(value):
        if isinstance(value, dict):
            items = list(value.items())
            return {k: shuffled(v) for k, v in (reversed(items) if reverse else items)}
        if isinstance(value, list):
            return [shuffled(v) for v in value]
        return value

    result = {"role": "scout", "status": "ISSUES", "summary": "found it", "claims": [CLAIM],
              "tokens_used": 120, "cost_usd": 0.5}
    script = [
        (EventType.MISSION_INIT, None, {"objective": "fix race", "done_predicate": "test passes",
                                        "playbook": "investigate"}),
        (EventType.MISSION_PLAN, None, {"wave": 1, "checklist": [{"item": "repro", "required": True,
                                                                  "filled": True}],
                                        "cross_vendor_pairs": [{"author": "anthropic",
                                                                 "reviewer": "pi"}]}),
        (EventType.WORKER_SPAWNING, "scout", {"harness": "agy", "provider_family": "google"}),
        (EventType.WORKER_RUNNING, "scout", {"pid": 42, "pane": "p1"}),
        (EventType.WORKER_FAIL, "scout", {"reason": "timeout"}),
        (EventType.WORKER_SPAWNING, "scout", {"harness": "claude", "provider_family": "anthropic"}),
        (EventType.WORKER_COMPLETE, "scout", {"result": result}),
        (EventType.WORKER_SPAWNING, "coder", {"harness": "codex"}),
        (EventType.WORKER_REAP, "coder", {}),
        (EventType.CLAIM_VERIFIED, "scout", {"claim_id": "c1", "verdict": "VERIFIED", "evidence": REPLAYED}),
        (EventType.DECISION, "lead", {"what": "use\tlock", "why": "line1\nline2", "evidence": "pytest",
                                      "result": "ok"}),
        (EventType.MISSION_FINISH, None, {"status": "FINISHED", "gate_results": {"G1": {"passed": True}}}),
    ]
    return [(kind, role, shuffled(payload)) for kind, role, payload in script]


def outputs(state):
    return to_canonical_json(state), render_resume_md(state), render_decisions_tsv(state)


def test_i11_bit_identical_across_fresh_stores_and_key_order(tmp_path):
    seen = []
    for index, reverse in enumerate((False, True, False)):
        store = LedgerStore.init(tmp_path / str(index), clock=counter_clock())
        for kind, role, payload in mission_script(reverse):
            store.append("m1", kind, payload, role)
        events = store.events("m1")
        seen += [outputs(fold_events(events)), outputs(fold_events(events)),
                 outputs(fold_events(list(reversed(events))))]
    assert len(set(seen)) == 1


def test_i11_in_memory_payload_key_order_is_irrelevant():
    def build(reverse):
        return [
            LedgerEvent(seq=i, mission_id="m1", event_type=kind, timestamp="t", payload=payload, role=role)
            for i, (kind, role, payload) in enumerate(mission_script(reverse), 1)
        ]

    assert outputs(fold_events(build(False))) == outputs(fold_events(build(True)))


def test_i11_fold_is_pure_and_tracks_retries():
    events = [
        LedgerEvent(seq=i, mission_id="m1", event_type=kind, timestamp="2026-01-01T00:00:00Z", payload=payload, role=role)
        for i, (kind, role, payload) in enumerate(mission_script(), 1)
    ]
    before = to_canonical_json(events)
    state = fold_events(events)
    assert to_canonical_json(events) == before
    assert state.spawns_used == 3
    assert state.event_count == len(events)
    scout = state.workers["scout"]
    assert (scout["spawns"], scout["retries"], scout["failures"]) == (2, 1, 1)
    assert scout["fail_reasons"] == ["timeout"]
    assert state.workers["coder"]["state"] == "REAPED"
    assert state.claims[claim_key("scout", "c1")].verdict.value == "VERIFIED"
    assert state.claims[claim_key("scout", "c1")].summary == "race reproduced"
    assert state.status == "FINISHED" and state.wave == 1
    assert state.cross_vendor_pairs == [("anthropic", "pi")]
    tsv = render_decisions_tsv(state).splitlines()
    assert len(tsv) == 2 and tsv[1].split("\t")[3:5] == ["use lock", "line1 line2"]


def test_i11_same_claim_id_from_two_roles_does_not_collide():
    def complete(seq, role, verdict):
        result = {"role": role, "status": "PASS", "summary": "s", "claims": [{**CLAIM, "verdict": verdict}]}
        return LedgerEvent(seq=seq, mission_id="m1", event_type=EventType.WORKER_COMPLETE, timestamp="t",
                           payload={"result": result}, role=role)

    state = fold_events([complete(1, "a", "INCONCLUSIVE"), complete(2, "b", "VERIFIED")])
    assert cli.evaluate_gates(state)["G2"]["inconclusive_claims"] == [claim_key("a", "c1")]


def checklist_events(*extra, plan=None):
    rows = [{"item": "repro"}, {"item": "fix", "claim_id": "c2"}, {"id": "docs-row", "item": "docs"}]
    script = [
        (EventType.MISSION_INIT, None, {"objective": "o", "done_predicate": "d", "playbook": "p"}),
        (EventType.MISSION_PLAN, None, {"wave": 1, "checklist": plan if plan is not None else rows}),
        *extra,
    ]
    return [
        LedgerEvent(seq=index, mission_id="m1", event_type=kind, timestamp="2026-01-01T00:00:00Z", payload=payload, role=role)
        for index, (kind, role, payload) in enumerate(script, 1)
    ]


def test_i11_checklist_rows_get_stable_ids():
    state = fold_events(checklist_events())
    assert [(row["id"], row["claim_id"]) for row in state.checklist] == [
        ("repro", None), ("fix", "c2"), ("docs-row", None)
    ]
    assert [row["item"] for row in unfilled_checklist(state)] == ["repro", "fix", "docs"]
    assert fold_events(checklist_events(plan=[{"id": "r", "item": "repro", "resolved": True}])).checklist == [
        {"id": "r", "item": "repro", "claim_id": None, "resolved": True}
    ]


def test_i11_checklist_resolved_event_marks_matching_rows():
    def resolve(item_id, by="lead"):
        return (EventType.CHECKLIST_RESOLVED, by, {"item_id": item_id, "resolved_by": by})

    state = fold_events(checklist_events(resolve("docs-row"), resolve("repro")))
    assert [row["item"] for row in unfilled_checklist(state)] == ["fix"]
    assert [row["resolved"] for row in state.checklist] == [True, False, True]
    # An id no plan row ever had, or a missing key, is ignored rather than fatal.
    stale = fold_events(checklist_events(resolve("missing"), (EventType.CHECKLIST_RESOLVED, None, {})))
    assert len(unfilled_checklist(stale)) == 3


def test_i11_verified_claim_auto_resolves_linked_checklist_rows():
    def claimed(role="scout"):
        result = {"role": role, "status": "PASS", "summary": "s", "claims": [{**CLAIM, "claim_id": "c2"}]}
        return [(EventType.WORKER_COMPLETE, role, {"result": result}),
                (EventType.CLAIM_VERIFIED, role, {"claim_id": "c2", "verdict": "VERIFIED", "evidence": REPLAYED})]

    state = fold_events(checklist_events(*claimed()))
    assert [row["item"] for row in unfilled_checklist(state)] == ["repro", "docs"]

    gated = fold_events(checklist_events(
        *claimed(role="challenger"), plan=[{"item": "fix", "claim_id": "c2", "role": "scout"}]
    ))
    assert len(unfilled_checklist(gated)) == 1


def test_i11_cross_vendor_pairs_are_normalized_deduplicated_and_sticky():
    def events(pairs="missing", extra=()):
        payload = {"wave": 1}
        if pairs != "missing":
            payload["cross_vendor_pairs"] = pairs
        script = [
            (EventType.MISSION_INIT, None, {"objective": "o", "done_predicate": "d", "playbook": "p"}),
            (EventType.MISSION_PLAN, None, payload),
            *extra,
        ]
        return [
            LedgerEvent(seq=i, mission_id="m1", event_type=kind, timestamp="t", payload=body, role=role)
            for i, (kind, role, body) in enumerate(script, 1)
        ]

    planned = events([
        {"author": " Anthropic ", "reviewer": "Pi"},
        ("anthropic", "pi"),
        {"author": "openai", "reviewer": "google"},
    ])
    state = fold_events(planned)
    assert state.cross_vendor_pairs == [("anthropic", "pi"), ("openai", "google")]
    assert fold_events(list(reversed(planned))).cross_vendor_pairs == state.cross_vendor_pairs

    def replan(pairs="missing"):
        body = {"wave": 2}
        if pairs != "missing":
            body["cross_vendor_pairs"] = pairs
        return LedgerEvent(seq=9, mission_id="m1", event_type=EventType.MISSION_PLAN, timestamp="t", payload=body)

    # A plan without the key keeps the pairs; a later plan with it replaces them.
    assert fold_events(planned + [replan()]).cross_vendor_pairs == state.cross_vendor_pairs
    narrowed = fold_events(planned + [replan([("google", "anthropic")])])
    assert narrowed.cross_vendor_pairs == [("google", "anthropic")]
    with pytest.raises(ValueError, match="must be a list"):
        fold_events(events({"author": "a"}))
    with pytest.raises(ValueError, match="Invalid cross_vendor_pairs entry"):
        fold_events(events([{"author": "a"}]))


def test_unfilled_checklist_honors_resolved_and_legacy_markers():
    state = fold_events(checklist_events(plan=[
        {"item": "a", "resolved": True}, {"item": "b", "status": "DONE"},
        {"item": "c", "verdict": "VERIFIED"}, {"item": "d"},
    ]))
    assert [row["item"] for row in unfilled_checklist(state)] == ["d"]


# --- CLI --------------------------------------------------------------------


def run(capsys, *argv):
    code = cli.main(list(argv))
    return code, capsys.readouterr().out.strip()


def run_json(capsys, *argv):
    code, out = run(capsys, *argv)
    return code, json.loads(out)


@pytest.fixture
def mission(tmp_path, capsys):
    squad = tmp_path / "squad"
    flags = ["--mission-id", "m1", "--squad-dir", str(squad)]
    code, out = run_json(capsys, "start", "fix race", *flags, "--done", "tests pass", "--base", str(tmp_path))
    assert code == 0 and out["ok"]
    return squad, flags


def write_result(path: Path, role: str, verdict: str = "VERIFIED") -> str:
    path.write_text(json.dumps({"role": role, "status": "PASS", "summary": "done",
                                "claims": [{**CLAIM, "verdict": verdict}]}))
    return str(path)


def test_cli_start_status_events(mission, capsys):
    squad, flags = mission
    code, state = run_json(capsys, "status", *flags, "--write-resume")
    assert code == 0 and state["mission_id"] == "m1" and state["playbook"] == "investigate"
    assert (squad / "m1" / "resume.md").read_text().startswith("# Resume: m1")
    code, latest = run_json(capsys, "status", "--squad-dir", str(squad))  # the current mission
    assert code == 0 and latest == state
    code, events = run_json(capsys, "status", *flags, "--events")
    assert code == 0 and [e["event_type"] for e in events] == ["mission_init", "mission_plan"]


def test_cli_start_rejects_duplicates_and_path_like_ids(mission, tmp_path, capsys):
    squad, flags = mission
    code, out = run_json(capsys, "start", "again", *flags, "--done", "x", "--base", str(tmp_path))
    assert code == 2 and "already exists" in out["message"]
    code, out = run_json(capsys, "start", "o", "--mission-id", "../escape", "--squad-dir", str(squad),
                         "--done", "d", "--base", str(tmp_path))
    assert code == 2 and len(LedgerStore(squad).events()) == 2


def test_cli_read_command_without_ledger_creates_nothing(tmp_path, capsys):
    squad = tmp_path / "none"
    code, out = run_json(capsys, "status", "--squad-dir", str(squad))
    assert code == 2 and not out["ok"] and not squad.exists()


def test_cli_decide_writes_tsv(mission, capsys):
    squad, flags = mission
    code, out = run_json(capsys, "decide", *flags, "--role", "lead", "--what", "ship", "--why", "green",
                         "--evidence", "pytest", "--result", "ok")
    assert code == 0 and out["ok"]
    rows = (squad / "m1" / "decisions.tsv").read_text().splitlines()
    assert len(rows) == 2 and rows[1].split("\t")[2:] == ["lead", "ship", "green", "pytest", "ok"]
    assert not (squad / "decisions.tsv").exists()


def test_cli_collect_result_file_validates_result(mission, tmp_path, capsys):
    _, flags = mission
    bad = tmp_path / "bad.json"
    bad.write_text('{"role": "scout", "status": "DISPUTED", "summary": "s"}')
    assert run(capsys, "collect", *flags, "scout", "--result-file", str(bad))[0] == 2
    other = write_result(tmp_path / "other.json", "coder")
    assert run(capsys, "collect", *flags, "scout", "--result-file", other)[0] == 2
    good = write_result(tmp_path / "good.json", "scout")
    code, out = run_json(capsys, "collect", *flags, "scout", "--result-file", good)
    assert code == 0 and out["event"]["event_type"] == "worker_complete"


@pytest.mark.parametrize("live", [EventType.WORKER_SPAWNING, EventType.WORKER_RUNNING])
def test_cli_finish_blocks_active_worker_then_passes(mission, tmp_path, capsys, live):
    squad, flags = mission
    LedgerStore(squad).append("m1", live, {}, "scout")
    code, out = run_json(capsys, "finish", *flags)
    assert code == 1 and out["gate_results"]["G1"]["active_workers"] == ["scout"]
    assert not (squad / "m1" / "result.json").exists()

    result = write_result(tmp_path / "r.json", "scout", "NOT_VERIFIED")
    assert run(capsys, "collect", *flags, "scout", "--result-file", result)[0] == 0
    code, out = run_json(capsys, "finish", *flags)
    assert code == 0 and out["status"] == "FINISHED"
    assert out["gate_results"]["G3"]["status"] == "NOT_CONFIGURED"
    first = (squad / "m1" / "result.json").read_text()
    assert json.loads(first)["status"] == "FINISHED"
    assert (squad / "m1" / "resume.md").is_file() and (squad / "m1" / "decisions.tsv").is_file()

    # Re-finishing is idempotent; late worker events are refused.
    assert run(capsys, "finish", *flags)[0] == 0
    assert (squad / "m1" / "result.json").read_text() == first
    assert run(capsys, "collect", *flags, "scout", "--fail", "late")[0] == 2


def test_cli_finish_blocks_inconclusive_claim_and_open_checklist(mission, tmp_path, capsys):
    squad, flags = mission
    LedgerStore(squad).append("m1", EventType.MISSION_PLAN, {"checklist": [{"item": "repro"}]})
    result = write_result(tmp_path / "r.json", "scout", "INCONCLUSIVE")
    run(capsys, "collect", *flags, "scout", "--result-file", result)
    code, out = run_json(capsys, "finish", *flags)
    gate = out["gate_results"]["G2"]
    assert code == 1 and gate["inconclusive_claims"] == [claim_key("scout", "c1")]
    assert gate["unfilled_checklist"] == [
        {"id": "repro", "item": "repro", "claim_id": None, "resolved": False}
    ]


@pytest.mark.parametrize("watch", [["status", "--watch"], ["watch"]])
def test_cli_fail_and_watch_once(mission, capsys, watch):
    squad, flags = mission
    LedgerStore(squad).append("m1", EventType.WORKER_SPAWNING, {"harness": "codex\x1b[2J"}, "coder")
    assert run(capsys, "collect", *flags, "scout", "--fail", "no result file")[0] == 0
    code, frame = run(capsys, *watch, *flags, "--once")
    assert code == 0
    assert "G1:BLOCK" in frame and "scout" in frame and "FAILED" in frame and "codex" in frame
    assert "events=4" in frame and "\x1b" not in frame


@pytest.mark.parametrize("watch", [["status", "--watch"], ["watch"]])
def test_cli_watch_once_before_start(tmp_path, capsys, watch):
    squad = tmp_path / "none"
    code, frame = run(capsys, *watch, "--squad-dir", str(squad), "--once")
    assert code == 0 and "waiting" in frame and not squad.exists()


# --- review regressions -----------------------------------------------------

BAD_ROLES = ["", "a/b", "a\\b", "a b", " a", "a\n", "a\x1b[2J", "-a", ".a", "x" * 65]


def claim_result(path: Path, role: str, claim_id: str, verdict: str) -> str:
    claim = {"claim_id": claim_id, "summary": "s", "verdict": verdict}
    path.write_text(json.dumps({"role": role, "status": "PASS", "summary": "s", "claims": [claim]}))
    return str(path)


def test_slash_role_cannot_overwrite_inconclusive_claim(mission, tmp_path, capsys):
    squad, flags = mission
    first = claim_result(tmp_path / "a.json", "a", "b/c", "INCONCLUSIVE")
    assert run(capsys, "collect", *flags, "a", "--result-file", first)[0] == 0
    second = claim_result(tmp_path / "b.json", "a/b", "c", "VERIFIED")
    code, out = run_json(capsys, "collect", *flags, "a/b", "--result-file", second)
    assert code == 2 and "Invalid role" in out["message"]
    code, out = run_json(capsys, "finish", *flags)
    assert code == 1 and out["gate_results"]["G2"]["inconclusive_claims"] == [claim_key("a", "b/c")]


def test_claim_key_is_injective_for_arbitrary_strings():
    pairs = [("a", "b/c"), ("a/b", "c"), (None, "a/b/c"), ("a/b/c", ""), ("", "a/b/c"),
             ('a","b', "c"), ("a", 'b","c')]
    assert len({claim_key(role, claim_id) for role, claim_id in pairs}) == len(pairs)


def test_roleless_claim_event_cannot_overwrite_a_workers_claim():
    result = {"role": "a", "status": "PASS", "summary": "s",
              "claims": [{**CLAIM, "verdict": "INCONCLUSIVE"}]}
    events = [
        LedgerEvent(seq=1, mission_id="m1", event_type=EventType.WORKER_COMPLETE, timestamp="t",
                    payload={"result": result}, role="a"),
        *(
            LedgerEvent(seq=seq, mission_id="m1", event_type=EventType.CLAIM_VERIFIED, timestamp="t",
                        payload={"claim_id": claim_id, "verdict": "VERIFIED"})
            for seq, claim_id in enumerate(["a/c1", claim_key("a", "c1")], 2)
        ),
    ]
    assert cli.evaluate_gates(fold_events(events))["G2"]["inconclusive_claims"] == [claim_key("a", "c1")]


@pytest.mark.parametrize("role", BAD_ROLES)
def test_invalid_roles_rejected_by_store_fold_and_cli(mission, tmp_path, capsys, role):
    squad, flags = mission
    with pytest.raises(ValueError, match="Invalid role"):
        LedgerStore(squad).append("m1", EventType.WORKER_FAIL, {}, role)
    raw = LedgerEvent(seq=1, mission_id="m1", event_type=EventType.DECISION, timestamp="t",
                      payload={}, role=role)
    with pytest.raises(ValueError, match="Invalid role"):
        fold_events([raw])
    result = claim_result(tmp_path / "r.json", role, "c", "VERIFIED")
    for argv in (
        ["collect", *flags, "--result-file", result, "--", role],
        ["collect", *flags, "--fail", "r", "--", role],
        ["decide", *flags, f"--role={role}", "--what", "w", "--why", "y", "--evidence", "e", "--result", "r"],
    ):
        code, out = run_json(capsys, *argv)
        assert code == 2 and "Invalid role" in out["message"]
    assert len(LedgerStore(squad).events()) == 2


@pytest.mark.parametrize("role", ["a", "worker-sonnet", "cov_1.retry", "x" * 64])
def test_valid_roles_accepted(mission, capsys, role):
    _, flags = mission
    assert run(capsys, "collect", *flags, role, "--fail", "r")[0] == 0


@pytest.mark.parametrize(
    "mission_id",
    ["ledger.db", "ledger.db-wal", "ledger.db-shm", "ledger.db.bak", "LEDGER.DB", "briefs", "results",
     "Results", "decisions.tsv", "resume.md"],
)
def test_reserved_mission_ids_rejected_before_creating_anything(tmp_path, capsys, mission_id):
    squad = tmp_path / "squad"
    code, out = run_json(capsys, "start", "o", "--mission-id", mission_id, "--squad-dir", str(squad),
                         "--done", "d", "--base", str(tmp_path))
    assert code == 2 and "Reserved mission id" in out["message"]
    assert not squad.exists()
    with pytest.raises(ValueError, match="Reserved mission id"):
        LedgerStore.init(squad).append(mission_id, EventType.MISSION_INIT, {})
    assert LedgerStore(squad).events() == []


def test_finish_does_not_commit_when_mission_dir_is_a_file(mission, capsys):
    squad, flags = mission
    (squad / "m1").write_text("in the way")
    code, out = run_json(capsys, "finish", *flags)
    assert code == 2 and out["error"] == "FileExistsError"
    assert fold_events(LedgerStore(squad).events("m1")).status == "ACTIVE"
    (squad / "m1").unlink()
    assert run(capsys, "finish", *flags)[0] == 0


def test_decide_after_finish_is_rejected_and_artifacts_are_unchanged(mission, capsys):
    squad, flags = mission
    decide = ["decide", *flags, "--role", "lead", "--why", "y", "--evidence", "e", "--result", "r"]
    assert run(capsys, *decide, "--what", "before")[0] == 0
    assert run(capsys, "finish", *flags)[0] == 0

    def snapshot():
        names = ("result.json", "resume.md", "decisions.tsv")
        return [(squad / "m1" / n).read_bytes() for n in names], len(LedgerStore(squad).events())

    before = snapshot()
    code, out = run_json(capsys, *decide, "--what", "late")
    assert code == 2 and not out["ok"] and "already finished" in out["message"]
    assert snapshot() == before


@pytest.mark.parametrize(
    "env, mode, first",
    [
        ({"HERDR_ENV": "1"}, "herdr", ["herdr", "pane", "split"]),
        ({"HC_TERMINAL_SOCKET": "/x.sock"}, "herdr-core", ["herdr-app", "do", "terminal.open"]),
        ({}, "outside", ["herdr", "--session", "agent-swarm"]),
    ],
)
def test_agent_swarm_dry_run(monkeypatch, tmp_path, capsys, env, mode, first):
    for name in ("HERDR_ENV", "HC_TERMINAL_SOCKET"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.chdir(tmp_path)

    def forbidden(*args, **kwargs):
        raise AssertionError("--dry-run must not start a process")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(os, "execvp", forbidden)
    assert cli.agent_swarm_main(["fix auth race", "--lead", "codex", "--dry-run"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["mode"] == mode and plan["lead"] == "codex" and plan["session"] == "agent-swarm"
    assert plan["steps"][0]["argv"][:3] == first
    assert plan["lead_argv"][0] == "codex" and "fix auth race" in plan["lead_argv"][-1]
    assert list(tmp_path.iterdir()) == []


def test_fold_sums_spend_across_a_failed_attempt_and_its_retry(tmp_path):
    store = LedgerStore.init(tmp_path / "squad", clock=lambda: "2026-01-01T00:00:00Z")
    events = [
        (EventType.WORKER_SPAWNING, {"harness": "pi"}),
        (EventType.WORKER_FAIL, {"reason": "stalled", "tokens_used": 1000, "cost_usd": 0.4}),
        (EventType.WORKER_SPAWNING, {"harness": "pi"}),
        (EventType.WORKER_COMPLETE, {"result": {"role": "scout", "status": "PASS", "summary": "ok",
                                                        "tokens_used": 500, "cost_usd": 0.25}}),
    ]
    for kind, payload in events:
        store.append("m1", kind, payload, "scout")
    worker = fold_events(store.events("m1")).workers["scout"]
    assert worker["tokens_used"] == 1500
    assert worker["cost_usd"] == pytest.approx(0.65)
    assert worker["retries"] == 1
    # Two launches, each counted once: the raw event total and the effective spend agree here.
    from asw.store import effective_spend, raw_spend
    assert raw_spend(store.events("m1")) == effective_spend(store.events("m1")) == (pytest.approx(0.65), 1500)


def test_failure_and_completion_of_one_launch_count_once_in_fold_and_budget(tmp_path):
    from asw.spawn import _spend
    from asw.store import effective_spend, raw_spend

    store = LedgerStore.init(tmp_path / "squad", clock=lambda: "2026-01-01T00:00:00Z")
    done = {"role": "scout", "status": "PASS", "summary": "ok", "tokens_used": 1000, "cost_usd": 0.4}
    store.append("m1", EventType.WORKER_SPAWNING, {"harness": "pi"}, "scout")
    store.append("m1", EventType.WORKER_FAIL, {"reason": "x", "tokens_used": 1000, "cost_usd": 0.4}, "scout")
    store.append("m1", EventType.WORKER_COMPLETE, {"result": done}, "scout")
    events = store.events("m1")
    assert raw_spend(events) == (pytest.approx(0.8), 2000)  # the ledger keeps both rows
    assert effective_spend(events) == (pytest.approx(0.4), 1000)
    worker = fold_events(events).workers["scout"]
    assert (worker["cost_usd"], worker["tokens_used"]) == (pytest.approx(0.4), 1000)
    assert _spend(events) == (pytest.approx(worker["cost_usd"]), worker["tokens_used"])
