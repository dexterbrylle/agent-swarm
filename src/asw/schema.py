"""Canonical records and serialization for the agent-swarm control plane."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field, fields, is_dataclass
from enum import Enum
from pathlib import PurePath
from typing import Any


class WorkerStatus(str, Enum):
    PASS = "PASS"
    ISSUES = "ISSUES"
    BLOCKED = "BLOCKED"


class ClaimVerdict(str, Enum):
    VERIFIED = "VERIFIED"
    NOT_VERIFIED = "NOT_VERIFIED"
    INCONCLUSIVE = "INCONCLUSIVE"


class EvidenceMode(str, Enum):
    REPLAY_VERIFIED = "REPLAY_VERIFIED"
    ARTIFACT_VERIFIED = "ARTIFACT_VERIFIED"


class EnforcementGrade(str, Enum):
    OS_SANDBOX = "OS_SANDBOX"
    HOOK = "HOOK"
    ADVISORY = "ADVISORY"


class WorkerRunState(str, Enum):
    SPAWNING = "SPAWNING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    REAPED = "REAPED"


class EventType(str, Enum):
    MISSION_INIT = "mission_init"
    MISSION_PLAN = "mission_plan"
    WORKER_SPAWNING = "worker_spawning"
    WORKER_RUNNING = "worker_running"
    WORKER_COMPLETE = "worker_complete"
    WORKER_FAIL = "worker_fail"
    WORKER_REAP = "worker_reap"
    CLAIM_VERIFIED = "claim_verified"
    CLAIM_SUPERSEDED = "claim_superseded"
    DECISION = "decision"
    MISSION_FINISH = "mission_finish"
    CHECKLIST_RESOLVED = "checklist_resolved"


@dataclass
class EvidenceRecord:
    command: str
    mode: EvidenceMode
    exit_code: int = 0
    base_sha: str | None = None
    head_sha: str | None = None
    time_window: tuple[str, str] | None = None
    artifact_hash: str | None = None


@dataclass
class ClaimRecord:
    claim_id: str
    summary: str
    verdict: ClaimVerdict
    evidence: EvidenceRecord | None = None


@dataclass
class WorkerResult:
    role: str
    status: WorkerStatus
    summary: str
    claims: list[ClaimRecord] = field(default_factory=list)
    artifacts: list[str] = field(default_factory=list)
    blocked_reason: str | None = None
    tokens_used: int = 0
    cost_usd: float | None = None
    enforcement_grade: EnforcementGrade = EnforcementGrade.ADVISORY


@dataclass
class LedgerEvent:
    seq: int
    mission_id: str
    event_type: EventType
    timestamp: str
    payload: dict[str, Any]
    role: str | None = None


@dataclass
class DecisionRow:
    timestamp: str
    mission_id: str
    role: str
    what: str
    why: str
    evidence: str
    result: str


@dataclass
class BudgetConfig:
    max_waves: int = 4
    max_spawns: int = 20
    max_retries_per_role: int = 2
    max_usd: float = 25.0
    max_tokens: int = 40_000_000
    wall_timeout_s: int = 1800
    no_output_stall_s: int = 600


@dataclass
class MissionState:
    mission_id: str
    objective: str
    done_predicate: str
    playbook: str
    status: str = "ACTIVE"
    wave: int = 0
    spawns_used: int = 0
    budget: BudgetConfig = field(default_factory=BudgetConfig)
    workers: dict[str, dict[str, Any]] = field(default_factory=dict)
    claims: dict[str, ClaimRecord] = field(default_factory=dict)
    decisions: list[DecisionRow] = field(default_factory=list)
    checklist: list[dict[str, Any]] = field(default_factory=list)
    cross_vendor_pairs: list[tuple[str, str]] = field(default_factory=list)
    gate_results: dict[str, Any] = field(default_factory=dict)
    event_count: int = 0
    defaults: dict[str, Any] = field(default_factory=dict)
    superseded_claims: list[dict[str, Any]] = field(default_factory=list)
    unreported_cost: list[str] = field(default_factory=list)


DECISIONS_TSV_HEADER = "timestamp\tmission_id\trole\twhat\twhy\tevidence\tresult"
_TSV_SEPARATOR_TRANSLATION = str.maketrans(dict.fromkeys("\r\n\t\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029", " "))


def to_dict(obj: Any) -> Any:
    if isinstance(obj, Enum):
        return obj.value
    if is_dataclass(obj) and not isinstance(obj, type):
        return {item.name: to_dict(getattr(obj, item.name)) for item in fields(obj)}
    if isinstance(obj, PurePath):
        return str(obj)
    if isinstance(obj, dict):
        return {to_dict(key): to_dict(value) for key, value in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_dict(value) for value in obj]
    return obj


def to_canonical_json(obj: Any) -> str:
    return json.dumps(
        to_dict(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def _validated(value: Any, expected: type | tuple[type, ...], name: str) -> Any:
    types = expected if isinstance(expected, tuple) else (expected,)
    if not isinstance(value, types) or (isinstance(value, bool) and bool not in types):
        raise ValueError(f"Invalid {name}")
    return value


def valid_claim_id(value: Any) -> bool:
    """The one claim-ID rule: a string with at least one non-whitespace character."""
    return isinstance(value, str) and bool(value.strip())


def evidence_from_dict(data: dict[str, Any]) -> EvidenceRecord:
    _validated(data, dict, "evidence")
    window = data.get("time_window")
    if window is not None:
        _validated(window, (list, tuple), "evidence.time_window")
        if len(window) != 2 or not all(isinstance(item, str) for item in window):
            raise ValueError("Invalid evidence.time_window")
        window = (window[0], window[1])
    exit_code = data.get("exit_code")
    evidence = EvidenceRecord(**(data | {
        "mode": EvidenceMode(data["mode"]),
        "time_window": window,
        "exit_code": 0 if exit_code is None else exit_code,
    }))
    _validated(evidence.command, str, "evidence.command")
    _validated(evidence.exit_code, int, "evidence.exit_code")
    for name in ("base_sha", "head_sha", "artifact_hash"):
        _validated(getattr(evidence, name), (str, type(None)), f"evidence.{name}")
    return evidence


def _claim_from_dict(data: dict[str, Any]) -> ClaimRecord:
    _validated(data, dict, "claim")
    claim_id = _validated(data["claim_id"], str, "claim.claim_id")
    if not valid_claim_id(claim_id):
        raise ValueError("Invalid claim.claim_id")
    evidence = data.get("evidence")
    return ClaimRecord(
        claim_id=claim_id,
        summary=_validated(data["summary"], str, "claim.summary"),
        verdict=ClaimVerdict(data["verdict"]),
        evidence=evidence_from_dict(evidence) if evidence is not None else None,
    )


def worker_result_from_dict(data: dict[str, Any]) -> WorkerResult:
    """Parse a worker payload, allowing report metadata outside the contract."""
    _validated(data, dict, "worker result")
    try:
        claims = data.get("claims", [])
        claims = [] if claims is None else _validated(claims, list, "claims")
        artifacts = data.get("artifacts", [])
        artifacts = [] if artifacts is None else _validated(artifacts, list, "artifacts")
        tokens_used = _validated(data.get("tokens_used", 0), int, "tokens_used")
        raw_cost = data.get("cost_usd")
        if raw_cost is None:
            cost_usd = None
        else:
            cost_usd = float(_validated(raw_cost, (int, float), "cost_usd"))
        if tokens_used < 0:
            raise ValueError("tokens_used must be non-negative")
        if cost_usd is not None and (not math.isfinite(cost_usd) or cost_usd < 0):
            raise ValueError("cost_usd must be finite and non-negative")
        return WorkerResult(
            role=_validated(data["role"], str, "role"),
            status=WorkerStatus(data["status"]),
            summary=_validated(data["summary"], str, "summary"),
            claims=[_claim_from_dict(claim) for claim in claims],
            artifacts=[_validated(artifact, str, "artifact") for artifact in artifacts],
            blocked_reason=_validated(data.get("blocked_reason"), (str, type(None)), "blocked_reason"),
            tokens_used=tokens_used,
            cost_usd=cost_usd,
            enforcement_grade=EnforcementGrade(data.get("enforcement_grade", EnforcementGrade.ADVISORY)),
        )
    except (KeyError, TypeError, OverflowError) as exc:
        raise ValueError(f"Invalid worker result: {exc}") from exc


_EVIDENCE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["command", "mode", "exit_code", "base_sha", "head_sha", "time_window", "artifact_hash"],
    "properties": {
        "command": {"type": "string"},
        "mode": {"type": "string", "enum": [mode.value for mode in EvidenceMode]},
        "exit_code": {"anyOf": [{"type": "null"}, {"type": "integer"}]},
        "base_sha": {"anyOf": [{"type": "null"}, {"type": "string"}]},
        "head_sha": {"anyOf": [{"type": "null"}, {"type": "string"}]},
        "time_window": {"anyOf": [{"type": "null"}, {"type": "array", "items": {"type": "string"}}]},
        "artifact_hash": {"anyOf": [{"type": "null"}, {"type": "string"}]},
    },
}

# OpenAI Strict Structured Outputs: every object sets additionalProperties false and requires
# every property, and nullable fields use an anyOf with null instead of a union type list.
WORKER_RESULT_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["role", "status", "summary", "claims", "artifacts", "blocked_reason"],
    "properties": {
        "role": {"type": "string"},
        "status": {"type": "string", "enum": [status.value for status in WorkerStatus]},
        "summary": {"type": "string"},
        "claims": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["claim_id", "summary", "verdict", "evidence"],
                "properties": {
                    "claim_id": {"type": "string"},
                    "summary": {"type": "string"},
                    "verdict": {
                        "type": "string",
                        "enum": [verdict.value for verdict in ClaimVerdict],
                    },
                    "evidence": {"anyOf": [{"type": "null"}, _EVIDENCE_SCHEMA]},
                },
            },
        },
        "artifacts": {"type": "array", "items": {"type": "string"}},
        # Host-reported spend only: a worker may not declare tokens_used or cost_usd.
        "blocked_reason": {"anyOf": [{"type": "null"}, {"type": "string"}]},
    },
}


def decision_row_to_tsv(row: DecisionRow) -> str:
    columns = []
    for item in fields(row):
        value = _validated(getattr(row, item.name), str, item.name)
        columns.append(value.replace("\r\n", " ").translate(_TSV_SEPARATOR_TRANSLATION))
    return "\t".join(columns)
