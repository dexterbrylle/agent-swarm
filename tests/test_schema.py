import json
import re
from pathlib import Path

import pytest

from asw.policy import load_config
from asw.schema import (
    DECISIONS_TSV_HEADER,
    ClaimVerdict,
    DecisionRow,
    EnforcementGrade,
    EvidenceMode,
    WorkerResult,
    WorkerStatus,
    decision_row_to_tsv,
    to_canonical_json,
    worker_result_from_dict,
)

ROOT = Path(__file__).resolve().parents[1]
MINIMAL_RESULT = {"role": "scout", "status": "PASS", "summary": "Mapped paths"}
CLAIM = {"claim_id": "c1", "summary": "Found the entry point", "verdict": "VERIFIED"}


def test_worker_status_and_claim_verdict_are_separate():
    assert {status.value for status in WorkerStatus} == {"PASS", "ISSUES", "BLOCKED"}
    assert {verdict.value for verdict in ClaimVerdict} == {
        "VERIFIED", "NOT_VERIFIED", "INCONCLUSIVE"
    }


def test_worker_result_defaults():
    assert worker_result_from_dict(MINIMAL_RESULT) == WorkerResult(
        "scout", WorkerStatus.PASS, "Mapped paths"
    )


def test_worker_result_reconstructs_nested_records():
    payload = {
        **MINIMAL_RESULT,
        "claims": [{
            **CLAIM,
            "evidence": {
                "command": "query --from 10:00Z --until 11:00Z",
                "mode": "REPLAY_VERIFIED",
                "time_window": ["10:00Z", "11:00Z"],
            },
        }],
        "artifacts": ["query.json"],
        "enforcement_grade": "HOOK",
    }
    result = worker_result_from_dict(payload)
    assert result.status is WorkerStatus.PASS
    assert result.enforcement_grade is EnforcementGrade.HOOK
    claim, = result.claims
    assert claim.verdict is ClaimVerdict.VERIFIED
    assert claim.evidence.mode is EvidenceMode.REPLAY_VERIFIED
    assert claim.evidence.time_window == ("10:00Z", "11:00Z")
    assert worker_result_from_dict(json.loads(to_canonical_json(result))) == result


@pytest.mark.parametrize("missing", MINIMAL_RESULT)
def test_worker_result_requires_core_fields(missing):
    with pytest.raises(ValueError):
        worker_result_from_dict({key: value for key, value in MINIMAL_RESULT.items() if key != missing})


@pytest.mark.parametrize("overrides", [
    {"role": None},
    {"status": "VERIFIED"},
    {"summary": 1},
    {"enforcement_grade": "UNKNOWN"},
    {"claims": {}},
    {"claims": [False]},
    {"claims": [{}]},
    {"claims": [{**CLAIM, "verdict": "PASS"}]},
    {"claims": [{**CLAIM, "evidence": {"command": "check", "mode": "UNKNOWN"}}]},
    {"claims": [{**CLAIM, "evidence": {"command": "check", "mode": "REPLAY_VERIFIED", "time_window": ["now"]}}]},
    {"artifacts": ["report.json", 1]},
])
def test_worker_result_rejects_invalid_fields(overrides):
    with pytest.raises(ValueError):
        worker_result_from_dict(MINIMAL_RESULT | overrides)


def test_worker_result_ignores_legacy_accounting_fields():
    result = worker_result_from_dict(MINIMAL_RESULT | {"tokens_used": -1, "cost_usd": "untrusted"})
    assert worker_result_from_dict(MINIMAL_RESULT) == result
    assert {"tokens_used", "cost_usd"}.isdisjoint(json.loads(to_canonical_json(result)))


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf")])
def test_canonical_json_rejects_non_finite_numbers(value):
    with pytest.raises(ValueError):
        to_canonical_json({"values": [value]})


def test_canonical_json_is_independent_of_key_insertion_order():
    left = {"z": {"y": 2, "x": 1}, "a": (Path("café"), WorkerStatus.PASS)}
    right = {"a": ["café", "PASS"], "z": {"x": 1, "y": 2}}
    assert to_canonical_json(left) == to_canonical_json(right) == (
        '{"a":["café","PASS"],"z":{"x":1,"y":2}}'
    )


def test_decision_tsv_uses_one_line_and_seven_fields():
    row = DecisionRow("now", "mission", "lead", "one\ttwo", "three\r\nfour", "five\rsix", "PASS\n")
    assert DECISIONS_TSV_HEADER.split("\t") == [
        "timestamp", "mission_id", "role", "what", "why", "evidence", "result"
    ]
    assert decision_row_to_tsv(row) == "now\tmission\tlead\tone two\tthree four\tfive six\tPASS "


@pytest.mark.parametrize("separator", list("\r\n\t\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"))
def test_decision_tsv_sanitizes_line_and_tab_separators(separator):
    row = DecisionRow("now", "mission", "lead", f"one{separator}two", "why", "evidence", "PASS")
    tsv = decision_row_to_tsv(row)
    assert tsv.splitlines() == [tsv]
    assert tsv.split("\t") == ["now", "mission", "lead", "one two", "why", "evidence", "PASS"]


def test_decision_tsv_rejects_non_string_fields():
    row = DecisionRow("now", "mission", "lead", "what", "why", "evidence", None)
    with pytest.raises(ValueError, match="result"):
        decision_row_to_tsv(row)


def test_worker_doctrine_fits_prompt_budget():
    doctrine = (ROOT / "doctrine/worker.md").read_text(encoding="utf-8")
    assert 0 < len(doctrine.split()) <= 130
    assert len(re.findall(r"\w+|[^\w\s]", doctrine)) < 200


def test_karpathy_doctrine_exists_and_is_linked():
    doctrine = (ROOT / "doctrine/karpathy.md").read_text(encoding="utf-8")
    assert 0 < len(doctrine.strip().splitlines()) <= 60
    assert "(karpathy.md)" in (ROOT / "doctrine/principles.md").read_text(encoding="utf-8")


def test_agentswarm_config_has_models_for_every_role_and_provider():
    config = load_config(ROOT / "agentswarm.toml")
    defaults = {
        "lead": ("anthropic", "claude-opus-5-5", "high"),
        "scout": ("anthropic", "claude-sonnet-5-5", "medium"),
        "worker": ("anthropic", "claude-sonnet-5-5", "high"),
        "challenger": ("google", "gemini-4-neon-high", "high"),
        "judge": ("openai", "gpt-6.2-sol", "high"),
    }
    installed_models = {
        "anthropic": {"claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"},
        "openai": {"gpt-6.2-sol", "gpt-6.1-terra"},
        "google": {"gemini-4-hydrogen-high", "gemini-4-hydrogen-medium", "gemini-4-neon-high", "gemini-4-neon-medium"},
        "deepseek": {"deepseek-v4-pro", "deepseek-flash"},
    }
    for role, (provider, model, effort) in defaults.items():
        role_config = config["roles"][role]
        assert (role_config["provider_family"], role_config["model"], role_config["effort"]) == (
            provider, model, effort,
        )
        models = role_config["models"]
        assert set(models) == set(installed_models)
        for family, settings in models.items():
            assert settings["model"] in installed_models[family]
            assert settings["effort"] in {"low", "medium", "high", "max"}


@pytest.mark.parametrize("role", [
    pytest.param("lead", marks=pytest.mark.xfail(
        strict=True, raises=AssertionError, reason="config: lead effort is high but models.anthropic effort is medium",
    )),
    pytest.param("scout", marks=pytest.mark.xfail(
        strict=True, raises=AssertionError,
        reason="config: scout is sonnet/medium but models.anthropic is haiku/high",
    )),
    "worker", "challenger", "judge",
])
def test_agentswarm_config_role_defaults_match_default_provider(role):
    role_config = load_config(ROOT / "agentswarm.toml")["roles"][role]
    provider = role_config["provider_family"]
    assert role_config["models"][provider] == {"model": role_config["model"], "effort": role_config["effort"]}


def test_agentswarm_uses_native_harnesses_and_herdr_defaults():
    tomllib = pytest.importorskip("tomllib")
    config = tomllib.loads((ROOT / "agentswarm.toml").read_text(encoding="utf-8"))
    assert config["runtime"]["herdr_session"] == "agent-swarm"
    assert config["runtime"]["worktree_root"] == "/Volumes/Codex/worktrees"
    assert config["harnesses"] == {
        "anthropic": "claude",
        "openai": "codex",
        "google": "agy",
        "deepseek": "pi",
    }
    for domain in ("codebase_readonly", "review"):
        profile = config["domains"][domain]
        assert profile["read_only"]
        assert set(profile["capabilities"]) <= {"read", "search", "run_sandboxed_repro"}


def test_pyproject_has_zero_runtime_dependencies():
    tomllib = pytest.importorskip("tomllib")
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["dependencies"] == []
    assert project["scripts"] == {
        "asw": "asw.cli:main",
        "agent-swarm": "asw.cli:agent_swarm_main",
    }
