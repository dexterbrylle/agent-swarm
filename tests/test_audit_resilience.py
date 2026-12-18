"""The audit against damaged ledgers, and its promise to read files and do nothing else."""

from __future__ import annotations

import hashlib
import json
import os
import random
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli
from asw.audit import DAMAGE, audit_ledger
from asw.schema import EventType
from asw.store import LedgerStore

NOW = "2026-12-17T00:00:00Z"
GOOD = "2026-12-16T00:00:00Z"
MARK = "PRIVATE-MARKER"  # goes into every damaged value; may not come out


def ledger(path, *rows):
    """A ledger holding raw ``(mission, kind, role, timestamp, payload text)`` rows, as a damaged one would."""
    store = LedgerStore.init(path)
    conn = sqlite3.connect(store.db_path)
    conn.executemany("INSERT INTO events (mission_id, event_type, role, timestamp, payload_json) VALUES (?,?,?,?,?)",
                     rows)
    conn.commit()
    conn.close()
    return store.db_path


def row(kind, payload=None, role=None, mission="m1", timestamp=GOOD):
    return mission, kind, role, timestamp, payload if isinstance(payload, (str, bytes)) else json.dumps(payload or {})


def complete(*claims, role="a", mission="m1", **result):
    claim_rows = [{"summary": "s", **claim} if isinstance(claim, dict) else claim for claim in claims]
    return row("worker_complete", {"result": {"role": role, "status": "PASS", "summary": "s",
                                              "claims": claim_rows, **result}}, role, mission)


CLAIM = {"claim_id": "c1", "verdict": "VERIFIED", "summary": "s"}
HEALTHY = [row("mission_init"), complete(CLAIM, tokens_used=5, cost_usd=0.5)]
HUGE = "9" * 400

CASES = {
    "truncated json": (row("worker_complete", '{"result": {"claims": [{"' + MARK, "b"), "unreadable_events"),
    "empty json": (row("worker_complete", "", "b"), "unreadable_events"),
    "payload is a list": (row("worker_complete", json.dumps([MARK]), "b"), "unreadable_events"),
    "bytes payload": (row("worker_complete", MARK.encode(), "b"), "unreadable_events"),
    "endless nesting": (row("worker_complete", "[" * 200_000, "b"), "unreadable_events"),
    "a number too long to parse": (row("worker_fail", '{"tokens_used": ' + "9" * 5000 + "}", "b"), "unreadable_events"),
    "unknown event type": (row(MARK, {}, "b"), "unreadable_events"),
    "event type is not text": (row(b"worker_fail", {}, "b"), "unreadable_events"),
    "role is not text": (row("worker_fail", {}, b"b"), "unreadable_events"),
    "offset pushes the time out of range": (
        row("worker_fail", {}, "b", timestamp="0001-01-01T00:00:00+23:59"), "malformed_timestamps"),
    "time far in the future": (row("worker_fail", {}, "b", timestamp="9999-12-31T23:59:59Z"), "malformed_timestamps"),
    "time is text": (row("worker_fail", {}, "b", timestamp=MARK), "malformed_timestamps"),
    "time is missing": (row("worker_fail", {}, "b", timestamp=""), "malformed_timestamps"),
    "huge tokens": (row("worker_fail", '{"tokens_used": %s}' % HUGE, "b"), "malformed_spend_events"),
    "huge cost": (row("worker_fail", '{"cost_usd": %s}' % HUGE, "b"), "malformed_spend_events"),
    "overflowing cost": (row("worker_fail", '{"cost_usd": 1e999}', "b"), "malformed_spend_events"),
    "cost is not a number": (row("worker_fail", '{"cost_usd": NaN}', "b"), "malformed_spend_events"),
    "negative cost": (row("worker_fail", {"cost_usd": -1}, "b"), "malformed_spend_events"),
    "negative tokens": (row("worker_fail", {"tokens_used": -1}, "b"), "malformed_spend_events"),
    "tokens are a list": (row("worker_fail", {"tokens_used": [MARK]}, "b"), "malformed_spend_events"),
    "cost is true": (row("worker_fail", {"cost_usd": True}, "b"), "malformed_spend_events"),
    "no role": (row("worker_fail", {}), "malformed_payload_events"),
    "no claim id": (complete({"verdict": "VERIFIED"}, role="b"), "malformed_payload_events"),
    "claim id is a list": (complete({"claim_id": [MARK], "verdict": "VERIFIED"}, role="b"), "malformed_payload_events"),
    "verdict is an object": (complete({"claim_id": "x", "verdict": {MARK: 1}}, role="b"), "malformed_payload_events"),
    "verdict is unknown": (complete({"claim_id": "x", "verdict": MARK}, role="b"), "malformed_payload_events"),
    "claims is text": (row("worker_complete", {"result": {"claims": MARK}}, "b"), "malformed_payload_events"),
    "claim is text": (complete(MARK, role="b"), "malformed_payload_events"),
    "result is a list": (row("worker_complete", {"result": [MARK]}, "b"), "malformed_payload_events"),
    "evidence is a list": (complete({"claim_id": "x", "verdict": "VERIFIED", "evidence": [MARK]}, role="b"),
                           "malformed_payload_events"),
    "spawn token is a list": (row("worker_spawning", {"spawn_token": [MARK]}, "b"), "malformed_payload_events"),
    "verification verdict is a list": (row("claim_verified", {"claim_id": "c1", "verdict": [MARK]}, "a"),
                                       "malformed_payload_events"),
    "verification without a claim id": (row("claim_verified", {"verdict": "VERIFIED"}, "a"), "malformed_payload_events"),
    "resolution reason is a list": (row("checklist_resolved", {"item_id": "i", "why": [MARK]}),
                                    "malformed_payload_events"),
    "checklist is an object": (row("mission_plan", {"checklist": {MARK: 1}}), "malformed_payload_events"),
}


@pytest.mark.parametrize("name", CASES)
def test_damage_is_counted_contained_and_never_quoted(tmp_path, name):
    bad, counter = CASES[name]
    path = ledger(tmp_path / "s", *HEALTHY, bad, row("mission_init", mission="m2"), complete(CLAIM, mission="m2"))
    report = audit_ledger(path, as_of=NOW)
    totals = report["totals"]
    assert totals[counter] == 1, {key: totals[key] for key in DAMAGE}
    assert report["ok"] is False
    assert {"UNREADABLE_EVENTS", "MALFORMED_HISTORICAL_DATA"} & {f["code"] for f in report["findings"]}
    text = json.dumps(report)
    assert MARK not in text and HUGE[:50] not in text
    # The rest is counted as if the damaged row were absent, and the other mission is untouched by it.
    clean = audit_ledger(ledger(tmp_path / "clean", *HEALTHY, row("mission_init", mission="m2"),
                                complete(CLAIM, mission="m2")), as_of=NOW)
    assert clean["ok"] is True and not any(clean["totals"][key] for key in DAMAGE)
    for figure in ("raw_usd", "raw_tokens", "effective_usd", "effective_tokens", "independently_verified",
                   "manual_resolutions" if "resolution" not in name else "missions"):
        assert totals[figure] == clean["totals"][figure]
    ignore = {"mission_id", "coverage"}
    assert ({k: v for k, v in report["missions"][1].items() if k not in ignore}
            == {k: v for k, v in clean["missions"][1].items() if k not in ignore})
    assert audit_ledger(path, as_of=NOW) == report


def test_a_non_text_rationale_is_no_rationale(tmp_path):
    path = ledger(tmp_path / "s", *HEALTHY, row("checklist_resolved", {"item_id": "i", "why": ["x"], "evidence": 1}))
    checklist = audit_ledger(path, as_of=NOW)["missions"][0]["checklist"]
    assert (checklist["with_rationale"], checklist["with_evidence"]) == (0, 0)


@pytest.mark.parametrize("damaged, code", [(False, 0), (True, 1)])
def test_the_exit_status_signals_damage(tmp_path, capsys, damaged, code):
    """A mission with nothing else to report, so that only the damage can fail the audit."""
    rows = [row("mission_init"), row("mission_finish")] + [row("mission_plan", "{")] * damaged
    ledger(tmp_path / "s", *rows)
    argv = ["audit", "--squad-dir", str(tmp_path / "s"), "--as-of", NOW]
    assert cli.main([*argv, "--fail-on-findings"]) == code
    assert json.loads(capsys.readouterr().out)["ok"] is not damaged


ATOMS = [None, True, False, 0, -1, 1.5, 10 ** 400, float("nan"), float("inf"), "", "x", "VERIFIED", "NOT_VERIFIED",
         "REPLAY_VERIFIED", "c1", GOOD, "0001-01-01T00:00:00+23:59", [], {}, [[]], {"a": []}]
KEYS = ["result", "claims", "claim_id", "verdict", "evidence", "mode", "command", "exit_code", "artifact_hash",
        "query_window", "start", "end", "tokens_used", "cost_usd", "spawn_token", "checklist", "id", "item", "required",
        "budget", "item_id", "why", "defaults", "reason", "summary", "cross_vendor_pairs", "wave"]


def garbage(rng, depth=0):
    if depth < 4 and rng.random() < 0.4:
        if rng.random() < 0.5:
            return [garbage(rng, depth + 1) for _ in range(rng.randint(0, 3))]
        return {rng.choice(KEYS): garbage(rng, depth + 1) for _ in range(rng.randint(0, 5))}
    return rng.choice(ATOMS)


@pytest.mark.parametrize("seed", range(4))
def test_no_combination_of_garbage_stops_the_audit_or_verifies_a_claim(tmp_path, seed):
    rng = random.Random(seed)
    for number in range(60):
        rows = []
        for _ in range(rng.randint(1, 15)):
            kind = rng.choice([e.value for e in EventType])
            payload = {key: garbage(rng) for key in rng.sample(KEYS, rng.randint(0, 8))}
            if rng.random() < 0.5:
                payload["result"] = {"claims": [{key: garbage(rng) for key in ("claim_id", "verdict", "evidence")}
                                                for _ in range(rng.randint(0, 3))], "tokens_used": garbage(rng)}
            rows.append(row(kind, json.dumps(payload) if rng.random() < 0.9 else json.dumps(garbage(rng)),
                            rng.choice(["a", "b", None, ""]), rng.choice(["m1", "m2", ""]), rng.choice([GOOD, "", "x"])))
        path = ledger(tmp_path / str(number), *rows)
        report = audit_ledger(path, as_of=NOW)
        totals = report["totals"]
        assert totals["events"] + totals["unreadable_events"] == len(rows)
        assert totals["claims"] == sum(totals[k] for k in (
            "independently_verified", "self_reported_verified", "inconclusive", "not_verified"))
        assert totals["independently_verified"] == 0  # garbage has no valid exit code, digest and window
        assert audit_ledger(path, as_of=NOW) == report


# --- reads files, nothing else ---------------------------------------------

GUARDED = """
import os, sys
scratch, allowed = os.environ["SCRATCH"], os.environ["TMPDIR"]
FORBIDDEN = ("subprocess.", "os.system", "os.exec", "os.fork", "os.posix_spawn", "os.spawn", "pty.", "socket.")
from asw import cli
def hook(event, args):
    if event.startswith(FORBIDDEN):
        os.write(2, f"FORBIDDEN {event}\\n".encode()); os._exit(99)
    writes = event == "open" and isinstance(args[2], int) and args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT)
    changes = event in ("os.remove", "os.rename", "os.mkdir", "os.chmod", "os.rmdir", "os.truncate", "os.utime")
    # Deleting the scratch copy names files relative to a descriptor; the fingerprints cover that case.
    relative = event in ("os.remove", "os.rmdir") and args[1] != -1
    if (writes or changes or event == "sqlite3.connect") and isinstance(args[0], str) and not relative:
        path = args[0].removeprefix("file://").split("?")[0]
        if path != os.devnull and not os.path.realpath(path).startswith(os.path.realpath(allowed)):
            os.write(2, f"FORBIDDEN {event} {path}\\n".encode()); os._exit(98)
sys.addaudithook(hook)
raise SystemExit(cli.main(sys.argv[1:]))
"""


def guarded(cwd, tmp_path, *argv):
    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)
    done = subprocess.run([sys.executable, "-B", "-c", GUARDED, *argv], cwd=cwd, capture_output=True, text=True, env={
        **os.environ, "PYTHONPATH": str(Path(cli.__file__).parents[1]), "TMPDIR": str(scratch), "SCRATCH": str(scratch)})
    assert list(scratch.iterdir()) == []
    return done


def fingerprint(root):
    return {str(p.relative_to(root)): (p.lstat().st_mode, p.lstat().st_mtime_ns, p.lstat().st_size,
                                       hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None)
            for p in sorted(root.rglob("*"))}


@pytest.fixture
def repository(tmp_path):
    """A repository with a ledger, inside another project that has one too."""
    outer, inner = tmp_path / "outer", tmp_path / "outer" / "inner"
    (inner / "deep" / "er").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(inner)], check=True)
    ledger(outer / ".agent-swarm", *HEALTHY, row("mission_init", mission="outer"))
    ledger(inner / ".agent-swarm", *HEALTHY)
    return inner


@pytest.mark.parametrize("where", ["", "deep/er", "explicit"])
def test_the_whole_command_starts_no_process_and_changes_no_file(repository, tmp_path, where):
    before = fingerprint(tmp_path / "outer")
    explicit = ["--squad-dir", str(repository / ".agent-swarm")] if where == "explicit" else []
    done = guarded(tmp_path if explicit else repository / where, tmp_path, "audit", "--as-of", NOW, *explicit)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["totals"]["missions"] == 1
    assert fingerprint(tmp_path / "outer") == before


def test_the_guard_itself_works(repository, tmp_path):
    """Start writes the ledger: without this, a guard that never fires would prove nothing.

    Not doctor: it runs `mount` on macOS but only reads /proc/mounts on Linux, so it trips the guard on one
    platform only."""
    done = guarded(repository, tmp_path, "start", "objective", "--done", "d", "--mission-id", "guard")
    assert done.returncode in (98, 99), done.stderr


@pytest.mark.parametrize("marker", ["directory", "file"])
def test_discovery_stops_at_the_repository(repository, tmp_path, marker):
    (repository / ".agent-swarm").rename(tmp_path / "moved")
    if marker == "file":  # as in a linked worktree or a submodule
        (repository / ".git").rename(tmp_path / "gitdir")
        (repository / ".git").write_text(f"gitdir: {tmp_path / 'gitdir'}\n")
    done = guarded(repository / "deep", tmp_path, "audit")
    assert done.returncode == 2 and "No .agent-swarm directory" in done.stdout
    assert cli.find_squad_dir(repository / "deep") is None
    assert cli.default_squad_dir(repository / "deep") == (repository / ".agent-swarm").resolve()


def test_discovery_agrees_with_git_about_the_top(repository):
    assert cli.default_squad_dir(repository / "deep" / "er").parent == cli.git_toplevel(repository / "deep" / "er")
    (repository / "deep" / ".git").mkdir()  # an empty directory is no repository, to git or to us
    assert cli.find_squad_dir(repository / "deep" / "er") == (repository / ".agent-swarm").resolve()


def test_a_read_only_ledger_with_committed_data_only_in_its_log(tmp_path):
    squad = tmp_path / "s"
    store = LedgerStore.init(squad)
    writer = sqlite3.connect(store.db_path)
    try:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO events (mission_id, event_type, role, timestamp, payload_json) VALUES (?,?,?,?,?)",
                       row("mission_init"))
        writer.commit()
        keep = tmp_path / "copy"  # as left by a process that died: data in the log, no shared memory file
        keep.mkdir()
        for name in ("ledger.db", "ledger.db-wal"):
            (keep / name).write_bytes((squad / name).read_bytes())
            (keep / name).chmod(0o444)
        keep.chmod(0o555)
    finally:
        writer.close()
    before = fingerprint(keep)
    try:
        done = guarded(tmp_path, tmp_path, "audit", "--squad-dir", str(keep), "--as-of", NOW)
        assert done.returncode == 0, done.stdout + done.stderr
        assert json.loads(done.stdout)["totals"]["events"] == 1
        assert fingerprint(keep) == before
    finally:
        keep.chmod(0o755)


@pytest.mark.parametrize("kind", ["symlink", "fifo"])
def test_a_log_that_is_no_regular_file_is_refused_without_waiting(tmp_path, kind):
    path = ledger(tmp_path / "s", *HEALTHY)
    wal = path.with_name("ledger.db-wal")
    wal.unlink(missing_ok=True)
    if kind == "fifo":
        os.mkfifo(wal)
    else:
        (tmp_path / "secret").write_text(MARK)
        wal.symlink_to(tmp_path / "secret")
    done = subprocess.run([sys.executable, "-m", "asw.cli", "audit", "--squad-dir", str(path.parent)], timeout=30,
                          capture_output=True, text=True,
                          env={**os.environ, "PYTHONPATH": str(Path(cli.__file__).parents[1])})
    assert done.returncode == 2 and "Cannot read the ledger" in done.stdout and MARK not in done.stdout
