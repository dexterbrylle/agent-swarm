"""C3: `asw complete` with no parseable result records the failure and the host usage."""

import json

import pytest

from asw import cli, spawn
from asw.schema import EventType
from asw.store import LedgerStore

RESULT = {"role": "w", "status": "PASS", "summary": "done"}
USAGE = {"input_tokens": 7, "output_tokens": 3}
NO_RESULT_LOGS = {
    "claude": ({"type": "result", "result": "just prose", "usage": USAGE, "total_cost_usd": 0.25}, 0.25),
    "codex": ({"type": "turn.completed", "usage": USAGE}, None),
    "pi": ({"type": "message_end", "message": {
        "role": "assistant", "content": "just prose",
        "usage": {"input": 7, "output": 3, "cost": {"total": 0.5}}}}, 0.5),
    "agy": ({"conversation_id": "c", "response": "just prose", "usage": USAGE}, None),
}


def run(capsys, *args):
    code = cli.main(list(args))
    return code, json.loads(capsys.readouterr().out)


@pytest.fixture
def mission(tmp_path, capsys):
    flags = ["--mission-id", "m1", "--squad-dir", str(tmp_path / "squad")]
    assert run(capsys, "init", *flags, "--objective", "o", "--done", "d")[0] == 0
    return LedgerStore(tmp_path / "squad"), flags


def launch(store, tmp_path, harness, line):
    log = tmp_path / "worker.log"
    log.write_text(json.dumps(line))
    store.append("m1", EventType.WORKER_SPAWNING, {"harness": harness}, "w")
    store.append("m1", EventType.WORKER_RUNNING, {"log_path": str(log)}, "w")


def worker(store):
    return spawn.mission_state(store.events("m1")).workers["w"]


@pytest.mark.parametrize("harness", sorted(NO_RESULT_LOGS))
def test_no_result_records_one_failure_with_usage(mission, tmp_path, capsys, harness):
    store, flags = mission
    line, cost = NO_RESULT_LOGS[harness]
    launch(store, tmp_path, harness, line)

    code, out = run(capsys, "complete", *flags, "--role", "w")

    assert code == 1 and out["ok"] is False
    event = store.events("m1")[-1]
    assert event.event_type is EventType.WORKER_FAIL
    assert "no result" in event.payload["reason"]
    assert event.payload["usage"] == {**USAGE, "cost_usd": cost}
    assert worker(store)["state"] == "FAILED"
    assert spawn._spend(store.events("m1")) == (cost or 0.0, 10)

    count = len(store.events("m1"))
    assert run(capsys, "complete", *flags, "--role", "w")[0] == 1
    assert len(store.events("m1")) == count

    supplied = tmp_path / "result.json"
    supplied.write_text(json.dumps(RESULT))
    assert run(capsys, "complete", *flags, "--role", "w", "--result-file", str(supplied))[0] == 0
    assert spawn._spend(store.events("m1")) == (cost or 0.0, 10)


def test_result_outside_the_contract_is_a_recorded_failure(mission, tmp_path, capsys):
    store, flags = mission
    launch(store, tmp_path, "claude", {"type": "result", "structured_output": {"x": 1}, "usage": USAGE})
    assert run(capsys, "complete", *flags, "--role", "w")[0] == 1
    assert "no result" in store.events("m1")[-1].payload["reason"]
    assert spawn._spend(store.events("m1")) == (0.0, 10)


@pytest.mark.parametrize("ending, state", [(EventType.WORKER_FAIL, "FAILED"), (EventType.WORKER_REAP, "REAPED")])
def test_ended_attempt_gains_usage_without_a_second_failure(mission, tmp_path, capsys, ending, state):
    store, flags = mission
    launch(store, tmp_path, "codex", NO_RESULT_LOGS["codex"][0])
    store.append("m1", ending, {"reason": "wall_timeout"}, "w")
    before = worker(store)

    assert run(capsys, "complete", *flags, "--role", "w")[0] == 1

    after = worker(store)
    assert (after["state"], after["failures"]) == (state, before["failures"])
    assert after["tokens_used"] == 10 and spawn._spend(store.events("m1")) == (0.0, 10)


def test_worker_without_a_log_stays_a_usage_error(mission, capsys):
    store, flags = mission
    count = len(store.events("m1"))
    assert run(capsys, "complete", *flags, "--role", "w")[0] == 2
    assert len(store.events("m1")) == count
