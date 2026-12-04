"""W2.2: library checks reachable from the CLI."""

import hashlib
import json
import shlex
import sys
from pathlib import Path

import pytest

from asw import cli, spawn
from asw.schema import EventType
from asw.store import LedgerStore


def run(capsys, *args):
    code = cli.main(list(args))
    return code, json.loads(capsys.readouterr().out)


@pytest.fixture
def mission(tmp_path, capsys):
    squad = tmp_path / "squad"
    flags = ["--mission-id", "m1", "--squad-dir", str(squad)]
    assert run(capsys, "init", *flags, "--objective", "o", "--done", "d")[0] == 0

    def complete(role, summary="done", claims=(), **extra):
        path = tmp_path / "result.json"
        path.write_text(json.dumps(
            {"role": role, "status": "PASS", "summary": summary, "claims": list(claims), **extra}))
        assert run(capsys, "complete", *flags, "--role", role, "--result-file", str(path))[0] == 0

    return LedgerStore(squad), flags, complete


def claim(claim_id, command=None):
    evidence = command and {"command": command, "mode": "REPLAY_VERIFIED", "exit_code": 0}
    return {"claim_id": claim_id, "summary": "s", "verdict": "INCONCLUSIVE", "evidence": evidence}


def trees(tmp_path):
    base, head = tmp_path / "base", tmp_path / "head"
    base.mkdir()
    head.mkdir()
    (head / "marker").write_text("x")
    return ["--base-dir", str(base), "--head-dir", str(head)]


def test_status_caps_completed_worker_summaries(mission, capsys):
    store, flags, complete = mission
    for role in ("a", "b", "c", "d"):
        complete(role, role * 2500)
    store.append("m1", EventType.WORKER_SPAWNING, {}, "running")

    code, out = run(capsys, "status", *flags)

    outputs = out["worker_outputs"]
    assert code == 0 and sorted(outputs) == ["a", "b", "c", "d"]
    assert [len(outputs[r]["inline"]) for r in "abcd"] == [2000, 2000, 2000, 0]
    entry = outputs["a"]
    assert entry["truncated"] and entry["original_chars"] == 2500
    assert entry["sha256"] == hashlib.sha256(b"a" * 2500).hexdigest()
    spill = Path(entry["spill_path"])
    assert spill.parent == (store.squad_dir / "m1" / "spill").resolve()
    assert spill.read_text() == "a" * 2500


def test_scrub_redacts_every_string_without_touching_the_ledger(mission, capsys):
    store, flags, complete = mission
    complete("w", "claude wrote it",
             [claim("c1", "run codex")], artifacts=["gemini.txt"], blocked_reason="openai down")
    count = len(store.events("m1"))

    code, out = run(capsys, "scrub", *flags, "--role", "w")

    path = store.squad_dir / "m1" / "results" / "w.anon.json"
    assert code == 0 and out["ok"] and Path(out["path"]) == path
    assert json.loads(path.read_text()) == out["result"]
    assert out["result"]["summary"] == "[REDACTED_VENDOR] wrote it"
    assert out["result"]["claims"][0]["evidence"]["command"] == "run [REDACTED_VENDOR]"
    assert out["result"]["blocked_reason"] == "[REDACTED_VENDOR] down"
    assert "gemini" not in path.read_text()
    assert len(store.events("m1")) == count
    store.append("m1", EventType.WORKER_FAIL, {"reason": "r"}, "failed")
    assert run(capsys, "scrub", *flags, "--role", "failed")[0] == 2
    assert run(capsys, "scrub", *flags, "--role", "nobody")[0] == 2


def test_verify_replays_each_claims_own_command_concurrently(mission, tmp_path, capsys):
    store, flags, complete = mission
    dirs = trees(tmp_path)

    def rendezvous(mine, other):  # passes only if the other replay is running at the same time
        program = (
            "import pathlib,sys,time\n"
            f"d=pathlib.Path({str(tmp_path)!r})\n"
            f"(d/{mine!r}).touch()\n"
            "end=time.time()+10\n"
            f"while not (d/{other!r}).exists() and time.time()<end: time.sleep(0.02)\n"
            f"ok=(d/{other!r}).exists() and pathlib.Path('marker').exists()\n"
            f"(d/{mine!r}).unlink() if not ok else None\n"
            "sys.exit(0 if ok else 1)"
        )
        return shlex.join([sys.executable, "-c", program])

    complete("a", claims=[claim("c1", rendezvous("one", "two"))])
    complete("b", claims=[claim("c:2", rendezvous("two", "one"))])
    # A lead-supplied command must not replace the worker's own.
    assert run(capsys, "verify", *flags, "--role", "a", "--claim-id", "c1", "--command", "false", *dirs)[0] == 1
    count = len(store.events("m1"))

    code, out = run(capsys, "verify", *flags, "--claim", "a:c1", "--claim", "b:c:2", *dirs)

    assert code == 0 and out["ok"], out
    assert [(r["role"], r["claim_id"], r["verdict"]) for r in out["replays"]] == [
        ("a", "c1", "VERIFIED"), ("b", "c:2", "VERIFIED")]
    added = store.events("m1")[count:]
    assert [(e.event_type, e.role) for e in added] == [
        (EventType.CLAIM_VERIFIED, "a"), (EventType.CLAIM_VERIFIED, "b")]
    assert all(e.payload["evidence"]["exit_code"] == 0 for e in added)


def test_verify_fails_when_any_claim_has_no_command(mission, tmp_path, capsys):
    store, flags, complete = mission
    complete("a", claims=[claim("good", "test -f marker"), claim("bare")])
    code, out = run(capsys, "verify", *flags, "--claim", "a:good", "--claim", "a:bare", *trees(tmp_path))
    assert code == 1 and out["ok"] is False
    assert [r["verdict"] for r in out["replays"]] == ["VERIFIED", "NOT_VERIFIED"]
    assert [e.payload["verdict"] for e in store.events("m1")[-2:]] == ["VERIFIED", "NOT_VERIFIED"]


@pytest.mark.parametrize("extra", [
    ["--command", "true"], ["--role", "a"], ["--claim-id", "c1"], ["--artifact", "x"],
    ["--claim", "a:missing"], ["--claim", "a:c1"], ["--claim", "nocolon"],
])
def test_verify_claim_usage_errors_record_nothing(mission, tmp_path, capsys, extra):
    store, flags, complete = mission
    complete("a", claims=[claim("c1", "true")])
    count = len(store.events("m1"))
    assert run(capsys, "verify", *flags, "--claim", "a:c1", *extra, *trees(tmp_path))[0] == 2
    assert len(store.events("m1")) == count


def test_reap_winner_kills_and_records_only_the_other_active_workers(mission, tmp_path, capsys):
    store, flags, complete = mission
    complete("done")
    pids = {}
    sleeper = json.dumps([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        for role in ("win", "lose1", "lose2"):
            code, out = run(capsys, "spawn", *flags, "--role", role, "--slice", "s",
                            "--work-dir", str(tmp_path), "--command-json", sleeper)
            assert code == 0
            pids[role] = out["spawn"]["pid"]
        count = len(store.events("m1"))
        assert run(capsys, "reap", *flags, "--winner", "nobody")[0] == 2
        assert run(capsys, "reap", *flags, "--winner", "win", "--role", "lose1")[0] == 2
        assert run(capsys, "reap", *flags)[0] == 2
        assert len(store.events("m1")) == count

        code, out = run(capsys, "reap", *flags, "--winner", "win")

        assert code == 0
        assert out == {"ok": True, "winner": "win", "reaped": ["lose1", "lose2"]}
        assert [(e.event_type, e.role, e.payload["reason"]) for e in store.events("m1")[count:]] == [
            (EventType.WORKER_REAP, "lose1", "loser"), (EventType.WORKER_REAP, "lose2", "loser")]
        assert not spawn.is_group_alive(pids["lose1"]) and not spawn.is_group_alive(pids["lose2"])
        assert spawn.is_group_alive(pids["win"])
        assert spawn.mission_state(store.events("m1")).workers["done"]["state"] == "COMPLETED"
    finally:
        for pid in pids.values():
            if spawn.is_group_alive(pid):
                spawn.kill_process_group(pid)
