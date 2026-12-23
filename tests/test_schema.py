import json
import re
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401  (suite isolation: git/asw never walk above the temp root)

from asw.policy import load_config
from asw.resources import (
    default_config_path,
    default_config_text,
    default_doctrine_text,
    default_skill_dir,
)
from asw.schema import (
    DECISIONS_TSV_HEADER,
    WORKER_RESULT_JSON_SCHEMA,
    BudgetConfig,
    ClaimVerdict,
    DecisionRow,
    EnforcementGrade,
    EventType,
    EvidenceMode,
    LedgerEvent,
    WorkerResult,
    WorkerStatus,
    decision_row_to_tsv,
    to_canonical_json,
    worker_result_from_dict,
)
from asw.spawn import mission_state
from asw.store import fold_events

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
    {"tokens_used": True},
])
def test_worker_result_rejects_invalid_fields(overrides):
    with pytest.raises(ValueError):
        worker_result_from_dict(MINIMAL_RESULT | overrides)


@pytest.mark.parametrize("cost_usd", [float("nan"), float("inf"), -float("inf"), -0.01])
def test_worker_result_rejects_invalid_cost(cost_usd):
    with pytest.raises(ValueError, match="cost_usd"):
        worker_result_from_dict(MINIMAL_RESULT | {"cost_usd": cost_usd})


def test_worker_result_rejects_negative_token_count():
    with pytest.raises(ValueError, match="tokens_used"):
        worker_result_from_dict(MINIMAL_RESULT | {"tokens_used": -1})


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
    assert "stdout" in doctrine and "assigned path" not in doctrine


def test_karpathy_doctrine_exists_and_is_linked():
    doctrine = (ROOT / "doctrine/karpathy.md").read_text(encoding="utf-8")
    assert 0 < len(doctrine.strip().splitlines()) <= 60
    assert "(karpathy.md)" in (ROOT / "doctrine/principles.md").read_text(encoding="utf-8")


def test_agentswarm_config_has_models_for_every_role_and_provider():
    config = load_config(ROOT / "agentswarm.toml")
    defaults = {
        "lead": ("anthropic", "medium"),
        "scout": ("anthropic", "medium"),
        "worker": ("pi", "high"),
        "challenger": ("openai", "medium"),
        "reviewer": ("openai", "medium"),
        "judge": ("google", "medium"),
    }
    assert config["panels"]["arena_judge"] == ["google", "anthropic", "openai"]
    assert set(config["panels"]["arena_judge"]) - set(config["panels"]["arena"])
    for role, (provider, effort) in defaults.items():
        role_config = config["roles"][role]
        assert (role_config["provider_family"], role_config["effort"]) == (provider, effort)
        assert "model" not in role_config  # one source of truth: the per-provider table
        models = role_config["models"]
        assert set(models) == {"anthropic", "openai", "google", "pi"}
        assert models["pi"]["model"] == "default"
        google = models["google"]
        assert google["model"].startswith(("gemini-4-neon-", "gemini-helium-"))
        assert google["model"].rsplit("-", 1)[-1] == google.get("effort", effort)
        if role == "scout":
            assert models["anthropic"]["model"] == "claude-sonnet-5-6"
            assert models["openai"]["model"] == "gpt-6.1-terra"
        else:
            assert models["anthropic"]["model"] == "claude-opus-5-6"
            assert models["openai"]["model"] == "gpt-6.2-sol"
    assert config["roles"]["worker"]["models"]["openai"]["effort"] == "low"


def test_agentswarm_uses_native_harnesses_and_herdr_defaults():
    tomllib = pytest.importorskip("tomllib")
    config = tomllib.loads((ROOT / "agentswarm.toml").read_text(encoding="utf-8"))
    assert config["runtime"]["herdr_session"] == "agent-swarm"
    assert config["runtime"]["worktree_root"] == "~/.local/share/agent-swarm/worktrees"
    assert config["harnesses"] == {
        "anthropic": "claude",
        "openai": "codex",
        "google": "agy",
        "pi": "pi",
    }
    for domain in ("codebase_readonly", "review"):
        profile = config["domains"][domain]
        assert profile["read_only"]
        assert set(profile["capabilities"]) <= {"read", "search", "run_sandboxed_repro"}


def _schema_objects(node):
    if isinstance(node, dict):
        if node.get("type") == "object":
            yield node
        for value in node.values():
            yield from _schema_objects(value)
    elif isinstance(node, list):
        for value in node:
            yield from _schema_objects(value)


def test_worker_result_json_schema_is_strict_and_excludes_worker_spend():
    schema = WORKER_RESULT_JSON_SCHEMA
    objects = list(_schema_objects(schema))
    assert len(objects) == 3  # WorkerResult, ClaimRecord, EvidenceRecord
    for node in objects:
        assert node["additionalProperties"] is False
        assert set(node["required"]) == set(node["properties"])
    properties = schema["properties"]
    assert set(properties) == {"role", "status", "summary", "claims", "artifacts", "blocked_reason"}
    assert "tokens_used" not in json.dumps(schema) and "cost_usd" not in json.dumps(schema)
    evidence = properties["claims"]["items"]["properties"]["evidence"]
    assert [option.get("type") for option in evidence["anyOf"]] == ["null", "object"]
    assert "minItems" not in json.dumps(schema) and "maxItems" not in json.dumps(schema)
    assert properties["status"]["enum"] == [status.value for status in WorkerStatus]
    assert properties["claims"]["items"]["properties"]["verdict"]["enum"] == [
        verdict.value for verdict in ClaimVerdict
    ]


def test_worker_result_accepts_explicit_nulls_for_optional_fields():
    claim = CLAIM | {"evidence": None}
    parsed = worker_result_from_dict(
        MINIMAL_RESULT | {"claims": [claim], "artifacts": None, "blocked_reason": None}
    )
    assert parsed.claims[0].evidence is None
    assert parsed.artifacts == []
    assert parsed.blocked_reason is None


def test_worker_result_defaults_null_evidence_exit_code_to_zero():
    evidence = {"command": "pytest", "mode": "REPLAY_VERIFIED", "exit_code": None}
    result = worker_result_from_dict(MINIMAL_RESULT | {"claims": [CLAIM | {"evidence": evidence}]})
    assert result.claims[0].evidence.exit_code == 0


def test_host_still_injects_spend_into_worker_result():
    result = worker_result_from_dict(MINIMAL_RESULT | {"tokens_used": 12, "cost_usd": 0.25})
    assert (result.tokens_used, result.cost_usd) == (12, 0.25)


def test_agentswarm_verify_defaults_to_src_prefix():
    tomllib = pytest.importorskip("tomllib")
    config = tomllib.loads((ROOT / "agentswarm.toml").read_text(encoding="utf-8"))
    assert config["verify"] == {"allowed_diff_prefixes": ["src/"]}


def test_bundled_defaults_come_from_the_checkout():
    assert default_config_text() == (ROOT / "agentswarm.toml").read_text(encoding="utf-8")
    path = default_config_path()
    assert path is not None and path.is_file()
    assert load_config(path)["runtime"]["worktree_root"] == "~/.local/share/agent-swarm/worktrees"
    assert default_doctrine_text("worker.md") == (
        ROOT / "doctrine" / "worker.md"
    ).read_text(encoding="utf-8")
    with pytest.raises(FileNotFoundError):
        default_doctrine_text("no-such-doctrine.md")


def test_skill_playbook_links_resolve_inside_the_skill_directory():
    skill = default_skill_dir()
    assert skill.name == "agent-swarm-skill"
    text = (skill / "SKILL.md").read_text(encoding="utf-8")
    assert "../playbooks" not in text
    links = re.findall(r"\]\((?:[^)#]*/)?([^)#/]+\.md)\)", text)
    assert len(links) == 4
    assert all((skill / "playbooks" / name).is_file() for name in links)
    assert sorted(p.name for p in (skill / "playbooks").glob("*.md")) == [
        "arena.md", "implement.md", "interrogate.md", "investigate.md",
    ]


def test_pyproject_uses_only_setuptools_to_build():
    tomllib = pytest.importorskip("tomllib")
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["build-system"] == {
        "requires": ["setuptools>=77"],
        "build-backend": "setuptools.build_meta",
    }
    assert "hatch" not in pyproject["tool"]


def test_budget_config_defaults_and_preserves_recorded_mission_budgets():
    assert BudgetConfig().max_tokens == 40_000_000
    assert BudgetConfig(max_tokens=2_000_000).max_tokens == 2_000_000

    init_default = [
        LedgerEvent(1, "m-new", EventType.MISSION_INIT, "2026-12-22T00:00:00Z",
                    {"objective": "o", "done_predicate": "d", "playbook": "investigate"}),
    ]
    assert fold_events(init_default).budget.max_tokens == 40_000_000
    assert mission_state(init_default).budget.max_tokens == 40_000_000

    recorded_init = [
        LedgerEvent(1, "m-old", EventType.MISSION_INIT, "2026-12-20T00:00:00Z",
                    {"objective": "o", "done_predicate": "d", "playbook": "investigate",
                     "budget": {"max_tokens": 2_000_000}}),
    ]
    assert fold_events(recorded_init).budget.max_tokens == 2_000_000
    assert mission_state(recorded_init).budget.max_tokens == 2_000_000

    recorded_plan = [
        *init_default,
        LedgerEvent(2, "m-new", EventType.MISSION_PLAN, "2026-12-22T00:01:00Z",
                    {"budget": {"max_tokens": 5_000_000}}),
    ]
    assert mission_state(recorded_plan).budget.max_tokens == 5_000_000


def test_pyproject_has_zero_runtime_dependencies():
    tomllib = pytest.importorskip("tomllib")
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["dependencies"] == []
    assert project["scripts"] == {
        "asw": "asw.cli:main",
        "agent-swarm": "asw.cli:agent_swarm_main",
    }
