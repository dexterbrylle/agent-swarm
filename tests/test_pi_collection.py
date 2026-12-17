"""Pi JSONL collection should scale with assistant messages, including failed runs."""

import json

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import spawn
from asw.schema import EventType
from asw.store import LedgerStore


def line(event):
    return json.dumps(event, separators=(",", ":"), ensure_ascii=False) + "\n"


def message(text, tokens, kind="message_end"):
    return line({"type": kind, "message": {"role": "assistant", "content": text,
                                           "usage": {"input": tokens, "cost": {"total": 0.25}}}})


RESULT = {"role": "coder", "status": "PASS", "summary": "✓", "tokens_used": 9999}


@pytest.fixture
def worker(tmp_path):
    log = tmp_path / "pi.log"
    store = LedgerStore.init(tmp_path)
    store.append("m", EventType.MISSION_INIT)
    store.append("m", EventType.WORKER_RUNNING, {"harness": "pi", "log_path": str(log)}, "coder")
    return store, log


@pytest.mark.parametrize("complete", [True, False])
def test_progress_is_skipped_for_collection_and_accounting(worker, monkeypatch, complete):
    store, log = worker
    update = line({"type": "message_update", "message": {"role": "assistant", "content": RESULT}})
    tool = line({"type": "message_end", "message": {"role": "toolResult", "content": "x" * 10000}})
    text = json.dumps(RESULT, ensure_ascii=False) if complete else "still working"
    raw = ("warning on stderr\n" + line({"type": "session"}) + update * 500
           + message("thinking", 10) + tool + message(text, 15) + message(text, 15, "turn_end"))
    log.write_text(raw)
    expected, tokens, cost = spawn.extract_host_result_and_usage("pi", raw)
    assert (tokens, cost) == (25, 0.5)
    original = type(log).read_text

    def reject_full_read(path, *args, **kwargs):
        assert path != log, "Pi collection should stream large progress logs"
        return original(path, *args, **kwargs)

    monkeypatch.setattr(type(log), "read_text", reject_full_read)
    assert spawn.host_usage(store, "m", "coder") == (tokens, cost)
    if complete:
        assert spawn.collect_worker_result(store, "m", "coder")[1:] == (expected, tokens, cost)
    else:
        with pytest.raises(ValueError, match="No WorkerResult"):
            spawn.collect_worker_result(store, "m", "coder")


@pytest.mark.parametrize("raw", [
    message(json.dumps(RESULT), 8, "turn_end"),
    json.dumps(RESULT, indent=2),
    message("earlier", 9) + line(RESULT),
    message("earlier", 9) + json.dumps(json.loads(message(json.dumps(RESULT), 11)), indent=2),
    message("earlier", 9) + "screen " + line(RESULT).replace("coder", "cod\ner"),
    message("earlier", 9) + message(json.dumps(RESULT), 11).replace("\n", "\r\n"),
])
def test_nonstandard_output_matches_general_decoder(worker, raw):
    store, log = worker
    log.write_text(raw)
    expected = spawn.extract_host_result_and_usage("pi", raw)
    assert expected[0] is not None
    assert spawn.collect_worker_result(store, "m", "coder")[1:] == expected
    assert spawn.host_usage(store, "m", "coder") == expected[1:]
