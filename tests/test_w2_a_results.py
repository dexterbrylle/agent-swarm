import json

import pytest

from asw import cli
from asw.schema import EventType
from asw.spawn import parse_harness_output
from asw.store import LedgerStore


RESULT = {"role": "scout", "status": "PASS", "summary": "resolved"}
EARLIER = RESULT | {"summary": "earlier"}
OTHER_WORKER = RESULT | {"role": "judge"}
HARNESSES = ("claude", "agy", "codex", "pi")


def harness_log(harness, final_text, structured=None):
    if harness == "claude":
        events = [{"type": "result", "result": final_text, "structured_output": structured}]
    elif harness == "agy":
        events = [{"response": final_text, "structured_output": structured}]
    elif harness == "codex":
        events = [
            {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(EARLIER)}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": final_text}},
            {"type": "item.completed", "item": {"type": "command_execution", "text": json.dumps(EARLIER)}},
        ]
    else:
        messages = [
            {"role": "assistant", "content": [
                {"type": "text", "text": json.dumps(EARLIER)},
                {"type": "text", "text": final_text},
                {"type": "thinking", "text": json.dumps(EARLIER)},
            ]},
            {"role": "toolResult", "content": [{"type": "text", "text": json.dumps(EARLIER)}]},
        ]
        events = [{"type": "agent_end", "messages": messages}]
    return "\n".join(["diagnostic", *(json.dumps(event) for event in events), "trailing diagnostic"])


@pytest.mark.parametrize("harness", HARNESSES)
def test_r3_prefers_unfenced_result_to_later_json_fence(harness):
    final_text = (
        f"Draft {json.dumps(EARLIER)}\n"
        f"Final result {json.dumps(RESULT)}\n"
        f"Example\n```json\n{json.dumps(EARLIER)}\n```\n"
    )
    assert parse_harness_output(harness, harness_log(harness, final_text))[0] == RESULT


@pytest.mark.parametrize("harness", HARNESSES)
def test_c2_uses_last_top_level_worker_object(harness):
    ignored_values = [{"status": "PASS"}, [EARLIER], {"nested": EARLIER}, json.dumps(EARLIER)]
    final_text = f"Draft {json.dumps(EARLIER)}\nFinal {json.dumps(RESULT)}\n"
    final_text += "\n".join(json.dumps(value) for value in ignored_values)
    assert parse_harness_output(harness, harness_log(harness, final_text))[0] == RESULT


@pytest.mark.parametrize("harness", HARNESSES)
def test_c2_ignores_prose_and_earlier_messages_with_results(harness):
    assert parse_harness_output(harness, harness_log(harness, 'No result {"status": "PASS"}.'))[0] is None


@pytest.mark.parametrize("harness", HARNESSES)
def test_r3_uses_last_matching_fence_when_no_unfenced_candidate_matches(harness):
    result = RESULT | {"summary": "Contains literal ``` in a string"}
    text = (
        f"Draft\n```json\n{json.dumps(EARLIER)}\n```\n"
        f"Final result\n```json\r\n{json.dumps(result, indent=2)}\r\n```\n"
        f"Other worker\n```json\n{json.dumps(OTHER_WORKER)}\n```\n"
        'Incomplete\n```json\n{"status": "PASS"}\n```\n'
        "Malformed\n```json\n{incomplete\n```\n"
        f"Other fence\n```text\n{json.dumps(EARLIER)}\n```\n"
        f"Other worker outside a fence {json.dumps(OTHER_WORKER)}"
    )
    assert parse_harness_output(harness, harness_log(harness, text), role="scout")[0] == result


@pytest.mark.parametrize("harness", HARNESSES)
@pytest.mark.parametrize("result, expected", [(RESULT, RESULT), (OTHER_WORKER, None), ({"status": "PASS"}, None)])
def test_r3_validates_the_whole_message_as_a_text_candidate(harness, result, expected):
    assert parse_harness_output(harness, harness_log(harness, json.dumps(result)), role="scout")[0] == expected


@pytest.mark.parametrize("harness", ("claude", "agy", "codex"))
def test_r3_prefers_structured_result(harness, tmp_path):
    text = json.dumps(OTHER_WORKER)
    output_file = None
    if harness == "codex":
        output_file = tmp_path / "structured.json"
        output_file.write_text(json.dumps(RESULT))
    assert parse_harness_output(harness, harness_log(harness, text, RESULT), output_file, role="judge")[0] == RESULT


@pytest.mark.parametrize("harness", HARNESSES)
def test_r3_complete_uses_the_worker_role_to_select_text(harness, tmp_path, capsys):
    squad = tmp_path / "squad"
    flags = ["--mission-id", "m1", "--squad-dir", str(squad)]
    assert cli.main(["init", *flags, "--objective", "o", "--done", "d"]) == 0
    capsys.readouterr()

    text = f"Final result {json.dumps(RESULT)}\nOther worker {json.dumps(OTHER_WORKER)}"
    log = tmp_path / "worker.log"
    log.write_text(harness_log(harness, text))
    store = LedgerStore(squad)
    store.append("m1", EventType.WORKER_SPAWNING, {"harness": harness}, "scout")
    store.append("m1", EventType.WORKER_RUNNING, {"log_path": str(log)}, "scout")

    assert cli.main(["complete", *flags, "--role", "scout"]) == 0
    event = json.loads(capsys.readouterr().out)["event"]
    assert event["event_type"] == EventType.WORKER_COMPLETE.value
    assert event["payload"]["result"]["summary"] == RESULT["summary"]
