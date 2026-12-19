import json

import pytest

from asw import cli
from asw.schema import EventType
from asw.store import LedgerStore


@pytest.mark.parametrize("timestamp,expected", [("bad", 0), ("2026-01-01T00:00:00Z", 2)])
def test_finish_arriving_during_collection(tmp_path, monkeypatch, timestamp, expected):
    store = LedgerStore.init(tmp_path)
    store.append("m", EventType.MISSION_INIT)
    def observe(*args):
        store.clock = lambda: timestamp
        store.append("m", EventType.MISSION_FINISH, {"status": "FINISHED"})
        return 0, 0
    monkeypatch.setattr(cli, "host_usage", observe)
    assert cli.main(["collect", "--squad-dir", str(tmp_path), "--mission-id", "m", "worker", "--fail", "failed"]) == expected
    assert (store.events("m")[-1].event_type is EventType.WORKER_FAIL) == (expected == 0)


def test_invalid_finish_does_not_skip_gates(tmp_path, capsys):
    store = LedgerStore.init(tmp_path)
    store.append("m", EventType.MISSION_INIT)
    store.append("m", EventType.WORKER_SPAWNING, {}, "worker")
    store.clock = lambda: "bad"
    store.append("m", EventType.MISSION_FINISH, {"status": "FINISHED"})
    code = cli.main(["finish", "--squad-dir", str(tmp_path), "--mission-id", "m"])
    output = json.loads(capsys.readouterr().out)
    assert code == 1
    assert not output["gate_results"]["G1"]["passed"]
    assert not (tmp_path / "m" / "result.json").exists()
