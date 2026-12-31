"""Authoritative evidence validation, claim generation tracking, and coverage calculation (stdlib only).

Used as the single source of truth by G4, ``asw audit``, ``asw status``, ``asw finish``,
``asw verify``, ``result.json``, and ``resume.md``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Iterable

from asw.redact import REDACTED_SECRET, redact_text, refuse_secret
from asw.schema import (
    ClaimRecord,
    ClaimVerdict,
    EventType,
    EvidenceMode,
    EvidenceRecord,
    LedgerEvent,
    MissionState,
    _claim_from_dict,
    evidence_from_dict,
    valid_claim_id,
)

SHA256_RE = re.compile(r"[0-9a-fA-F]{64}")
OFFSET_RE = re.compile(r"([+-])(\d{2}):?(\d{2})$")
INDEPENDENT_MODES = (EvidenceMode.REPLAY_VERIFIED.value, EvidenceMode.ARTIFACT_VERIFIED.value)
VERDICTS = tuple(verdict.value for verdict in ClaimVerdict)  # tuples: a malformed, unhashable value is just absent
REDACTION_MARK = "[REDACTED"  # every placeholder asw.redact writes starts with this
LIST_CAP = 100

NEXT_STEPS = {
    "SELF_REPORTED_ONLY": "Replay the claim yourself: asw verify ROLE CLAIM_ID 'YOUR OWN COMMAND'. "
                          "Worker-supplied commands are never run for you.",
    "INCONCLUSIVE": "Resolve it: replay with asw verify ROLE CLAIM_ID 'YOUR OWN COMMAND', "
                    "or record why it is accepted with asw decide.",
    "NOT_VERIFIED": "Do not rely on it: ask the worker to fix it, or record the decision with asw decide.",
    "MANUAL_RESOLUTION_WITHOUT_REASON": "Historical rows stay as recorded; new ones need asw resolve --why.",
    "DUPLICATE_FINISH_EVENTS": "The mission was finished more than once. The rows stay as recorded. "
                               "Use the status and gate results from the last finish event.",
    "NO_FINISH_EVENT": "Run asw finish once the gates pass, or reap live workers and abandon the mission.",
    "RAW_SPEND_DOUBLE_COUNTS": "Raw totals count a failure and a completion of one launch twice; "
                               "budgets and status use the effective figure.",
    "INVALID_VERIFICATION_EVIDENCE": "One or more claim_verified events were orphaned or lacked valid evidence; "
                                     "re-verify the affected claims with valid replay or artifact evidence.",
    "UNREADABLE_EVENTS": "Some historical rows could not be decoded cleanly; inspect ledger integrity without rewriting history.",
    "MALFORMED_HISTORICAL_DATA": "Some historical fields had the wrong type or an impossible value. They were "
                                 "ignored, never counted in favour of a claim; the totals may be too low.",
}


def claim_key(role: str | None, claim_id: str) -> str:
    """Injective for any pair of strings, so no claim can overwrite another's."""
    return json.dumps([role, claim_id], separators=(",", ":"), ensure_ascii=False)


def parse_iso_instant(value: Any) -> datetime:
    """Parse an absolute ISO-8601 instant with explicit UTC offset; normalize to UTC."""
    if not isinstance(value, str) or "T" not in value:
        raise ValueError("not an absolute ISO-8601 instant")
    if value.endswith("Z"):
        text = value[:-1] + "+00:00"
    else:
        match = OFFSET_RE.search(value)
        if match is None:
            raise ValueError("instant offset must be Z, +HH:MM or +HHMM")
        if int(match.group(2)) > 23 or int(match.group(3)) > 59:
            raise ValueError("instant offset is out of range")
        # Rebuilding also drops the one trailing newline OFFSET_RE allows, which fromisoformat rejects.
        text = f"{value[:match.start()]}{match.group(1)}{match.group(2)}:{match.group(3)}"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise ValueError("instant has no UTC offset")
    try:
        return parsed.astimezone(timezone.utc)
    except OverflowError as exc:
        raise ValueError("instant is out of range") from exc


def parse_ledger_time(text: Any) -> datetime | None:
    """Parse a ledger time, including older rows without an explicit offset."""
    if not isinstance(text, str) or not text.strip():
        return None
    candidate = text.strip()
    try:
        return parse_iso_instant(candidate)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(candidate[:-1] + "+00:00" if candidate.endswith("Z") else candidate)
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def event_time(event: LedgerEvent) -> datetime | None:
    """When the event was recorded, or None for a time no asw ledger can hold."""
    moment = parse_ledger_time(event.timestamp)
    return moment if moment is not None and 2000 <= moment.year < 2100 else None


def unusable_command(command: Any) -> str | None:
    """Why ``command`` cannot describe evidence, or None: a placeholder is not what was run."""
    if not isinstance(command, str) or not any(char.isalnum() for char in command):
        return "missing evidence command"
    if REDACTION_MARK in command:
        return "redacted evidence command cannot verify a claim"
    return None


def _evidence_field(evidence: EvidenceRecord | dict[str, Any], name: str) -> Any:
    if isinstance(evidence, EvidenceRecord):
        return getattr(evidence, name)
    return evidence.get(name)


def validate_evidence(
    evidence: EvidenceRecord | dict[str, Any] | None,
    verdict: ClaimVerdict | str,
    *,
    require_explicit_exit_code: bool = False,
) -> tuple[bool, str | None]:
    """Authoritative validator for claim evidence: ``(is_valid, failure_reason)``.

    A replay needs its command and a zero exit code. An artifact needs its command or query, a
    SHA-256 and a pinned window with offsets whose start is before its end; none has a default.
    """
    verdict_value = verdict.value if isinstance(verdict, ClaimVerdict) else verdict
    if verdict_value != ClaimVerdict.VERIFIED.value:
        return True, None
    if evidence is None or not isinstance(evidence, (EvidenceRecord, dict)):
        return False, "missing evidence"

    raw_mode = _evidence_field(evidence, "mode")
    mode_value = raw_mode.value if isinstance(raw_mode, EvidenceMode) else raw_mode
    if mode_value not in INDEPENDENT_MODES:
        return False, "unsupported evidence mode"

    if reason := unusable_command(_evidence_field(evidence, "command")):
        return False, reason

    if mode_value == EvidenceMode.REPLAY_VERIFIED.value:
        if isinstance(evidence, dict) and require_explicit_exit_code and "exit_code" not in evidence:
            return False, "missing replay exit_code"
        exit_code = _evidence_field(evidence, "exit_code")
        if isinstance(exit_code, bool) or not isinstance(exit_code, int):
            return False, "invalid replay exit_code"
        if exit_code != 0:
            return False, "non-zero replay exit_code"
        return True, None

    # ARTIFACT_VERIFIED
    artifact_hash = _evidence_field(evidence, "artifact_hash")
    if not isinstance(artifact_hash, str) or not SHA256_RE.fullmatch(artifact_hash):
        return False, "invalid artifact_hash"
    time_window = _evidence_field(evidence, "time_window")
    if not isinstance(time_window, (list, tuple)) or len(time_window) != 2:
        return False, "missing pinned time_window"
    try:
        start, end = (parse_iso_instant(value) for value in time_window)
    except ValueError:
        return False, "time_window is not pinned"
    if start >= end:
        return False, "time_window start is not before end"
    return True, None


def _parse_evidence(raw: Any) -> EvidenceRecord | None:
    try:
        return evidence_from_dict(raw)
    except (ValueError, TypeError, KeyError):
        return None


def _claims_of(payload: Any) -> list[dict[str, Any]]:
    result = payload.get("result") if isinstance(payload, dict) else None
    claims = result.get("claims") if isinstance(result, dict) else None
    if not isinstance(claims, list):
        return []
    return [c for c in claims if isinstance(c, dict) and isinstance(c.get("claim_id"), str)]


def refuse_result_identifiers(payload: dict[str, Any]) -> None:
    result = payload.get("result")
    if isinstance(result, dict):
        refuse_secret("The result role", result.get("role"))
    for claim in _claims_of(payload):
        claim_id = claim["claim_id"]
        # Worker output may be redacted before collection. Its original identifier is then unknown.
        if REDACTED_SECRET in claim_id:
            raise ValueError("A result claim id contains a redaction marker")
        refuse_secret("A result claim id", claim_id)


@dataclass
class ActiveClaim:
    """One claim of a role's current result, and what the latest verification made of it."""

    claim_id: str
    generation: int  # seq of the WORKER_COMPLETE that reported it
    reported: Any  # the worker's own verdict
    summary: Any
    verdict: Any  # the effective verdict
    raw_evidence: Any = None
    checked: bool = False  # a well-formed verification of this generation exists
    verified_seq: int | None = None  # the valid VERIFIED verification that currently stands
    contrast: Any = None  # of that verification: "weak" is a warning, never a gate
    superseded: bool = False
    superseded_by: str | None = None
    superseded_reason: str | None = None
    superseded_seq: int | None = None


class ClaimLedger:
    """The one state machine for claims, fed events in ``seq`` order.

    * A ``WORKER_COMPLETE`` replaces the role's whole claim set: omitted claims are dropped, and
      every verification of the earlier set is void, even when a claim is reported again unchanged.
    * Within a generation the latest ``CLAIM_VERIFIED`` wins. A valid one sets the verdict. An
      invalid one voids what was verified before it and never unblocks anything: the claim is back
      to self-reported VERIFIED (which G4 refuses) if its worker said so, else INCONCLUSIVE (which
      G2 refuses), until a valid verification follows.
    * A verification of a claim that is not active creates nothing; it is counted as orphaned.
    """

    def __init__(self) -> None:
        self.active: dict[tuple[str, str], ActiveClaim] = {}
        self.invalid = self.orphaned = self.stale = 0

    def apply(self, event: LedgerEvent) -> None:
        payload = event.payload if isinstance(event.payload, dict) else {}
        if event.event_type is EventType.WORKER_COMPLETE and event.role:
            self._complete(event.role, _claims_of(payload), event.seq, event_time(event) is not None)
        elif event.event_type is EventType.CLAIM_VERIFIED:
            self._verify(event.role, payload, event.seq, event_time(event) is not None)
        elif event.event_type is EventType.CLAIM_SUPERSEDED and event.role:
            self._supersede(event.role, payload, event.seq)

    def _complete(self, role: str, claims: list[dict[str, Any]], seq: int, dated: bool) -> None:
        for pair in [pair for pair in self.active if pair[0] == role]:
            self.stale += self.active.pop(pair).checked
        for claim in claims:
            claim_id = claim["claim_id"]
            if not valid_claim_id(claim_id):
                continue
            try:
                record = _claim_from_dict(claim)
            except (ValueError, TypeError, KeyError):
                verdict, summary, evidence = ClaimVerdict.INCONCLUSIVE.value, "", None
            else:
                verdict, summary = record.verdict.value, record.summary
                evidence = claim.get("evidence") if dated else None
            self.active[role, claim_id] = ActiveClaim(claim_id, seq, verdict, summary, verdict, evidence)

    def _verify(self, role: str | None, payload: dict[str, Any], seq: int, dated: bool) -> None:
        claim_id = payload.get("claim_id")
        if not role or not valid_claim_id(claim_id):
            self.invalid += 1
            return
        claim = self.active.get((role, claim_id))
        if claim is None or claim.superseded:
            self.orphaned += 1
            return
        verdict, evidence = payload.get("verdict"), payload.get("evidence")
        verified = verdict == ClaimVerdict.VERIFIED.value
        if not dated or verdict not in VERDICTS or not isinstance(payload.get("summary", ""), str):
            valid = False
        elif verified:
            valid = (validate_evidence(evidence, verdict, require_explicit_exit_code=True)[0]
                     and _parse_evidence(evidence) is not None)
        else:
            valid = evidence is None or isinstance(evidence, dict) and evidence.get("mode") in INDEPENDENT_MODES
        claim.checked = valid
        claim.verified_seq = seq if valid and verified else None
        claim.contrast = payload.get("contrast") if valid and verified else None
        claim.raw_evidence = evidence if valid else None
        if valid:
            claim.verdict = verdict
            claim.summary = payload.get("summary", claim.summary)
        else:
            self.invalid += 1
            claim.verdict = (ClaimVerdict.VERIFIED if claim.reported == ClaimVerdict.VERIFIED.value
                             else ClaimVerdict.INCONCLUSIVE).value

    def _supersede(self, role: str, payload: dict[str, Any], seq: int) -> None:
        by_role = payload.get("by") if isinstance(payload.get("by"), str) else None
        why = redact_text(str(payload.get("why", "")))
        for (owner, _), claim in self.active.items():
            if owner == role and claim.generation < seq:
                claim.superseded = True
                claim.superseded_by = by_role
                claim.superseded_reason = why
                claim.superseded_seq = seq

    def superseded_records(self) -> list[dict[str, Any]]:
        """The currently active claims retired by ``CLAIM_SUPERSEDED``, with reason."""
        return [
            {
                "role": role,
                "claim_id": claim.claim_id,
                "by": claim.superseded_by,
                "why": claim.superseded_reason or "",
                "generation": claim.generation,
                "seq": claim.superseded_seq,
            }
            for (role, _), claim in sorted(self.active.items())
            if claim.superseded
        ]

    def records(self) -> dict[str, ClaimRecord]:
        """The active claims as the fold reports them."""
        return {
            claim_key(role, claim.claim_id): ClaimRecord(
                claim_id=claim.claim_id, summary=claim.summary, verdict=ClaimVerdict(claim.verdict),
                evidence=_parse_evidence(claim.raw_evidence),
            )
            for (role, _), claim in self.active.items()
        }

    def verified_after(self, claim_id: str, role: str | None, seq: int) -> bool:
        """Whether ``claim_id`` (of ``role``, if given) stands verified by an event after ``seq``."""
        if role is not None:
            claim = self.active.get((role, claim_id))
            return (claim is not None and not claim.superseded
                    and claim.verified_seq is not None and claim.verified_seq > seq)
        return any(
            not claim.superseded and claim.verified_seq is not None and claim.verified_seq > seq
            for (_, name), claim in self.active.items()
            if name == claim_id
        )


def evaluate_claims(
    events: Iterable[LedgerEvent],
    *,
    role_formatter: Callable[[str], str] | None = None,
    claim_formatter: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Coverage, independently verified keys and claim generations, all from one ``ClaimLedger``."""
    format_role = role_formatter or (lambda value: value)
    format_claim = claim_formatter or (lambda value: value)
    ledger = ClaimLedger()
    for event in sorted(events, key=lambda e: e.seq):
        ledger.apply(event)

    counts = {
        "independently_verified": 0,
        "self_reported_verified": 0,
        "inconclusive": 0,
        "not_verified": 0,
    }
    unresolved: list[dict[str, Any]] = []
    weak: list[dict[str, str]] = []
    replayed_keys: set[str] = set()
    superseded_keys: set[str] = set()
    superseded_list: list[dict[str, Any]] = []
    claim_generations: dict[str, int] = {}

    for (role, cid), claim in sorted(ledger.active.items()):
        key = claim_key(role, cid)
        claim_generations[key] = claim.generation
        if claim.superseded:
            superseded_keys.add(key)
            superseded_list.append({
                "role": format_role(role),
                "claim_id": format_claim(cid),
                "by": format_role(claim.superseded_by) if claim.superseded_by else None,
                "why": redact_text(claim.superseded_reason or ""),
            })
            continue
        if claim.verified_seq is not None:
            counts["independently_verified"] += 1
            replayed_keys.add(key)
            if claim.contrast == "weak":
                weak.append({"role": format_role(role), "claim_id": format_claim(cid)})
        elif claim.verdict == ClaimVerdict.VERIFIED.value:
            counts["self_reported_verified"] += 1
        else:
            counts["not_verified" if claim.verdict == ClaimVerdict.NOT_VERIFIED.value else "inconclusive"] += 1
            unresolved.append({"role": format_role(role), "claim_id": format_claim(cid), "verdict": claim.verdict})

    total = len(ledger.active) - len(superseded_keys)
    pct = min(100.0, max(0.0, round(100.0 * counts["independently_verified"] / total, 1))) if total else None
    coverage = {
        "claims_total": total,
        **counts,
        "superseded": len(superseded_keys),
        "superseded_claims": superseded_list[:LIST_CAP],
        "invalid_verification_events": ledger.invalid,
        "orphaned_verification_events": ledger.orphaned,
        "invalid_or_orphaned_verification_events": ledger.invalid + ledger.orphaned,
        "stale_verification_events": ledger.stale,
        "independent_coverage_pct": pct,
        "unresolved": unresolved[:LIST_CAP],
        "unresolved_truncated": max(0, len(unresolved) - LIST_CAP),
        "weak_claims": weak[:LIST_CAP],
        "weak_claims_truncated": max(0, len(weak) - LIST_CAP),
        "unresolved_next_step": NEXT_STEPS["INCONCLUSIVE"] if unresolved else None,
        "self_reported_next_step": NEXT_STEPS["SELF_REPORTED_ONLY"] if counts["self_reported_verified"] else None,
    }
    return {
        "coverage": coverage,
        "replayed_keys": replayed_keys,
        "superseded_keys": superseded_keys,
        "claim_generations": claim_generations,
    }


def claim_coverage(
    events: Iterable[LedgerEvent],
    *,
    role_formatter: Callable[[str], str] | None = None,
    claim_formatter: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Compute evidence coverage metrics from raw ledger events using the shared validator."""
    return evaluate_claims(
        events, role_formatter=role_formatter, claim_formatter=claim_formatter
    )["coverage"]


def replayed_claims(events: Iterable[LedgerEvent]) -> set[str]:
    """Claim keys whose current VERIFIED verdict is backed by a valid, non-stale independent verification."""
    return evaluate_claims(events)["replayed_keys"]


def superseded_claims(events: Iterable[LedgerEvent]) -> set[str]:
    """Claim keys retired by a ``CLAIM_SUPERSEDED`` event after their latest completion."""
    return evaluate_claims(events)["superseded_keys"]


def claim_generations(events: Iterable[LedgerEvent]) -> dict[str, int]:
    """Map ``claim_key(role, claim_id)`` -> ``seq`` of the WORKER_COMPLETE that produced it."""
    return evaluate_claims(events)["claim_generations"]


def evaluate_g4_evidence(
    state: MissionState,
    *,
    replayed: set[str] | None = None,
    superseded: set[str] | None = None,
) -> dict[str, Any]:
    """Every VERIFIED claim needs valid evidence matching the shared validator.

    With ``replayed`` (from ``replayed_claims``), the evidence must also come from a valid,
    current-generation ``CLAIM_VERIFIED`` event: a worker's own report is not enough.
    Superseded claims are ignored.
    """
    retired = (
        superseded if superseded is not None
        else {
            claim_key(entry["role"], entry["claim_id"])
            for entry in getattr(state, "superseded_claims", ())
            if isinstance(entry, dict) and isinstance(entry.get("role"), str)
            and isinstance(entry.get("claim_id"), str)
        }
    )
    unverified: list[str] = []
    for key, claim in state.claims.items():
        if key in retired or claim.verdict is not ClaimVerdict.VERIFIED:
            continue
        ok, _ = validate_evidence(claim.evidence, claim.verdict, require_explicit_exit_code=False)
        if not ok or (replayed is not None and key not in replayed):
            unverified.append(key)
    return {"passed": not unverified, "unverified_claims": sorted(unverified)}
