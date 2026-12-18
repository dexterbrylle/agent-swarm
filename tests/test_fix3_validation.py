"""Third-review regression tests: impossible UTC offsets (TS) and the one claim-ID rule (ID)."""

from __future__ import annotations

import json
from argparse import Namespace

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, schema
from asw.audit import audit_ledger
from asw.evidence import parse_iso_instant, validate_evidence
from asw.guard import guard_worker_result
from asw.schema import (
    ClaimVerdict,
    EventType,
    EvidenceMode,
    EvidenceRecord,
    MissionState,
    worker_result_from_dict,
)
from asw.store import LedgerStore


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    home.mkdir()
    xdg.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "agentswarm.toml").write_text(
        "[runtime]\nworktree_root = " + json.dumps(str(tmp_path / "worktrees")) + "\n",
        encoding="utf-8",
    )


@pytest.mark.parametrize("value", [
    "2026-12-16T00:00:00+00:99",
    "2026-12-16T00:00:00+0099",
    "2026-12-16T00:00:00-24:00",
    "2026-12-16T00:00:00-2400",
    "2026-12-16T00:00:00+23:60",
    "2026-12-16T00:00:00+2360",
    "2026-12-16T00:00:00+05:30:00",
    "2026-12-16T00:00:00+053000",
])
def test_ts_parse_iso_instant_rejects_impossible_offsets(value):
    with pytest.raises(ValueError):
        parse_iso_instant(value)
    evidence = EvidenceRecord(
        "q", EvidenceMode.ARTIFACT_VERIFIED, artifact_hash="a" * 64,
        time_window=("2026-12-15T00:00:00Z", value),
    )
    assert validate_evidence(evidence, ClaimVerdict.VERIFIED)[0] is False


@pytest.mark.parametrize(("value", "expected"), [
    ("2026-12-16T00:00:00Z", "2026-12-16T00:00:00+00:00"),
    ("2026-12-16T00:00:00+00:00", "2026-12-16T00:00:00+00:00"),
    ("2026-12-16T05:30:00+05:30", "2026-12-16T00:00:00+00:00"),
    ("2026-12-16T00:00:00-08:00", "2026-12-16T08:00:00+00:00"),
    ("2026-12-16T05:30:00+0530", "2026-12-16T00:00:00+00:00"),
])
def test_ts_valid_offsets_still_parse(value, expected):
    assert parse_iso_instant(value).isoformat() == expected


def _claim_result(claim_id: str) -> dict:
    return {
        "role": "coder",
        "status": "PASS",
        "summary": "ok",
        "claims": [{"claim_id": claim_id, "summary": "s", "verdict": "INCONCLUSIVE"}],
    }


def test_id_blank_claim_ids_rejected_by_one_shared_rule(tmp_path, capsys):
    for good in ("c1", "A b", "x"):
        assert schema.valid_claim_id(good) is True
    for bad in ("", "   ", "\t\n", None, 1, []):
        assert schema.valid_claim_id(bad) is False

    for index, blank in enumerate(("", "   ", "\t\n")):
        payload = _claim_result(blank)
        with pytest.raises(ValueError):
            worker_result_from_dict(payload)
        with pytest.raises(ValueError):
            guard_worker_result(payload)

        specs = Namespace(
            claim=None, role="coder", claim_id=blank, command_line="true",
            base_dir=None, head_dir=None, artifact=None, artifact_hash=None,
            t0=None, t1=None, timeout=10,
        )
        with pytest.raises(ValueError):
            cli._claim_specs(specs, MissionState("m", "o", "d", "investigate"))

        store = LedgerStore.init(tmp_path / f"squad-{index}")
        store.append("m", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
        result = tmp_path / f"result-{index}.json"
        result.write_text(json.dumps(payload), encoding="utf-8")
        code = cli.main(["collect", "--squad-dir", str(store.squad_dir), "--mission-id", "m",
                         "coder", "--result-file", str(result)])
        capsys.readouterr()
        assert code != 0
        assert [e.event_type for e in store.events("m")] == [EventType.MISSION_INIT]

        store.append(
            "m", EventType.WORKER_COMPLETE,
            {"result": {"role": "coder", "status": "PASS", "summary": "s",
                        "claims": [{"claim_id": blank, "summary": "s", "verdict": "INCONCLUSIVE"}]}},
            "coder",
        )
        report = audit_ledger(store.db_path, as_of="2026-12-17T00:00:00Z")
        mission = report["missions"][0]
        assert mission["malformed_payload_events"] == 1
        assert mission["coverage"]["claims_total"] == 0
