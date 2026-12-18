"""Read-only, deterministic, zero-LLM, privacy-preserving audit across every mission in a ledger.

Nothing here runs a command, calls a model, executes a subprocess, or writes to the original ledger.
The ledger file is copied (with its write-ahead log) into a private temporary directory and read
from the copy, so the original keeps its bytes, mode and modification time even when it is a legacy
database that would otherwise gain an index or a ``-shm`` file on first open.

All mission, role, and claim identifiers in audit output are pseudonymized with deterministic,
report-scoped tokens by default, or a fresh random key per report when ``random_key`` is set.
Output is constructed strictly from validated, approved fields and never contains summaries,
commands, paths, URLs, emails, credentials, or raw malformed values.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import sqlite3
import stat
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from asw.evidence import NEXT_STEPS, VERDICTS, claim_coverage, parse_iso_instant
from asw.redact import contains_secret
from asw.schema import EventType, LedgerEvent, valid_claim_id
from asw.spawn import mission_state
from asw.store import FINISHED_STATUS, effective_spend, malformed_spend_count, raw_spend

DEFAULT_STALE_HOURS = 24.0
DEFAULT_ABANDONED_HOURS = 168.0
LIST_CAP = 100
_ROLE_EVENTS = frozenset({
    EventType.WORKER_SPAWNING, EventType.WORKER_RUNNING, EventType.WORKER_COMPLETE, EventType.WORKER_FAIL,
    EventType.WORKER_REAP, EventType.CLAIM_VERIFIED,
})

_LEAK = re.compile(
    r"/(?:Users|home|private|var|tmp|etc|opt|Volumes)/"
    r"|[A-Za-z]:\\\\"
    r"|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
    r"|(?:https?|ftp|ssh|file|postgres(?:ql)?|mysql|redis)://"
)


def safe_id(value: Any, *, scope_key: bytes | None = None, namespace: str = "id") -> str:
    """Return a deterministic opaque ``h:<12hex>`` pseudonym; never echoes raw input text."""
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, default=str)
    payload = f"{namespace}\0{text}".encode("utf-8", "replace")
    if scope_key is not None:
        digest = hmac.new(scope_key, payload, hashlib.sha256).hexdigest()[:12]
    else:
        digest = hashlib.sha256(payload).hexdigest()[:12]
    return f"h:{digest}"


def _parse_time(text: Any) -> datetime | None:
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
    except (ValueError, OverflowError):  # an offset can push a valid date out of range
        return None


def _event_time(event: LedgerEvent) -> datetime | None:
    """When the event was recorded; None for a time no asw ledger can hold."""
    moment = _parse_time(event.timestamp)
    return moment if moment is not None and 2000 <= moment.year < 2100 else None


def _optional(value: Any, kind: type) -> bool:
    return value is None or isinstance(value, kind)


def _name(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _claim_ok(claim: Any) -> bool:
    return (isinstance(claim, dict) and valid_claim_id(claim.get("claim_id")) and isinstance(claim.get("verdict"), str)
            and claim["verdict"] in VERDICTS and _optional(claim.get("evidence"), dict))


def _well_formed(event: LedgerEvent) -> bool:
    """Whether the fields the report reads have the types asw writes. A field that does not is ignored by the
    shared rules; this is what makes the report say so. An event the fold itself refuses makes every other
    command refuse the mission."""
    kind, data = event.event_type, event.payload
    try:
        mission_state([event])
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        return False
    if kind in _ROLE_EVENTS and not _name(event.role):
        return False
    if kind is EventType.WORKER_COMPLETE:
        result = data.get("result")
        claims = result.get("claims") if isinstance(result, dict) else None
        return isinstance(result, dict) and _optional(claims, list) and all(map(_claim_ok, claims or []))
    if kind is EventType.CLAIM_VERIFIED:
        return _claim_ok(data)
    if kind is EventType.CHECKLIST_RESOLVED:
        return _name(data.get("item_id")) and all(_optional(data.get(key), str) for key in ("why", "evidence"))
    if kind is EventType.MISSION_FINISH:
        return data.get("status", FINISHED_STATUS) == FINISHED_STATUS
    if kind is EventType.MISSION_PLAN:
        rows = data.get("checklist")
        return (_optional(rows, list) and all(_name(row) or isinstance(row, dict) and (_name(row.get("id")) or _name(row.get("item")))
                        for row in rows or [])  # early ledgers gave rows no id
                and all(_optional(data.get(key), dict) for key in ("budget", "defaults")))
    return all(_optional(data.get(key), str) for key in ("spawn_token", "reason"))


def _format_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _validate_threshold(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ValueError(f"{name} must be a finite non-negative number")
    number = float(value)
    if number < 0.0:
        raise ValueError(f"{name} must be a finite non-negative number")
    return number


def _resolutions(events: list[LedgerEvent]) -> dict[str, int]:
    rows = [e for e in events if e.event_type is EventType.CHECKLIST_RESOLVED]

    def has(event: LedgerEvent, key: str) -> bool:
        return _name(event.payload.get(key))

    with_rationale = sum(has(e, "why") for e in rows)
    with_evidence = sum(has(e, "evidence") for e in rows)
    return {
        "manual_resolutions": len(rows),
        "with_rationale": with_rationale,
        "without_rationale": len(rows) - with_rationale,
        "with_evidence": with_evidence,
        "without_evidence": len(rows) - with_evidence,
    }


def _lifecycle(
    events: list[LedgerEvent],
    as_of: datetime,
    stale_h: float,
    abandoned_h: float,
) -> dict[str, Any]:
    finished = [e for e in events if e.event_type is EventType.MISSION_FINISH]
    parsed_times = [dt for e in events if (dt := _event_time(e)) is not None]
    last = max(parsed_times) if parsed_times else None
    raw_age_h = (as_of - last).total_seconds() / 3600.0 if last is not None else None
    age_h = round(raw_age_h, 1) if raw_age_h is not None else None
    if finished:
        status = FINISHED_STATUS
    elif raw_age_h is None:
        status = "UNKNOWN"
    elif raw_age_h >= abandoned_h:
        status = "ABANDONED"
    elif raw_age_h >= stale_h:
        status = "STALE"
    else:
        status = "ACTIVE"

    state: dict[str | None, str] = {}
    for event in events:
        if event.event_type is EventType.WORKER_SPAWNING:
            state[event.role] = "open"
        elif event.event_type in (EventType.WORKER_COMPLETE, EventType.WORKER_FAIL, EventType.WORKER_REAP):
            state[event.role] = "closed"
    open_launches = sum(1 for value in state.values() if value == "open")
    return {
        "status": status,
        "has_finish_event": bool(finished),
        "finish_events": sum(e.event_type is EventType.MISSION_FINISH for e in events),
        "idle_hours": age_h,
        "open_launches": open_launches,
    }


def audit_mission(
    mission_id: str,
    events: list[LedgerEvent],
    unreadable: int,
    *,
    as_of: datetime,
    stale_h: float,
    abandoned_h: float,
    scope_key: bytes | None = None,
) -> dict[str, Any]:
    valid = [event for event in events if _well_formed(event)]
    kinds = [e.event_type for e in valid]
    raw = raw_spend(valid)
    effective = effective_spend(valid)
    bad_spend = malformed_spend_count(valid)
    parsed_times = [dt for e in valid if (dt := _event_time(e)) is not None]
    first_ts = _format_utc(min(parsed_times)) if parsed_times else None
    last_ts = _format_utc(max(parsed_times)) if parsed_times else None
    bad_ts = sum(_event_time(e) is None for e in valid)
    coverage = claim_coverage(
        valid,
        role_formatter=lambda r: safe_id(r, scope_key=scope_key, namespace="role"),
        claim_formatter=lambda c: safe_id(c, scope_key=scope_key, namespace="claim"),
    )
    return {
        "mission_id": safe_id(mission_id, scope_key=scope_key, namespace="mission"),
        "events": len(events),
        "unreadable_events": unreadable,
        "malformed_timestamps": bad_ts,
        "malformed_spend_events": bad_spend,
        "malformed_payload_events": len(events) - len(valid),
        "first_event": first_ts,
        "last_event": last_ts,
        "lifecycle": _lifecycle(valid, as_of, stale_h, abandoned_h),
        "launches": {
            "spawned": kinds.count(EventType.WORKER_SPAWNING),
            "completed": kinds.count(EventType.WORKER_COMPLETE),
            "failed": kinds.count(EventType.WORKER_FAIL),
            "reaped": kinds.count(EventType.WORKER_REAP),
        },
        "verification_events": kinds.count(EventType.CLAIM_VERIFIED),
        "coverage": coverage,
        "checklist": _resolutions(valid),
        "spend": {
            "raw_usd": round(raw[0], 6),
            "raw_tokens": raw[1],
            "effective_usd": round(effective[0], 6),
            "effective_tokens": effective[1],
        },
    }


def _stat_pair(path: Path) -> tuple[int, int] | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    return info.st_size, info.st_mtime_ns


def _copy_private_file(src: Path, dst: Path) -> None:
    """Copy a regular file. A link is not followed, and a FIFO in its place neither blocks nor counts."""
    source = os.open(src, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(source, "rb") as inp:
        if not stat.S_ISREG(os.fstat(source).st_mode):
            raise OSError("not a regular file")
        fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as out:
            while chunk := inp.read(256 * 1024):
                out.write(chunk)


def _snapshot(db_path: Path, scratch: Path) -> tuple[Path, bool]:
    """Copy the database and its write-ahead log into ``scratch``; verify stability across copy."""
    wal = db_path.with_name(db_path.name + "-wal")
    before_db = _stat_pair(db_path)
    before_wal = _stat_pair(wal)
    if before_db is None:
        raise ValueError("Ledger database is unreadable")
    copy = scratch / "ledger.db"
    _copy_private_file(db_path, copy)
    if os.path.lexists(wal):
        _copy_private_file(wal, scratch / "ledger.db-wal")
    after_db = _stat_pair(db_path)
    after_wal = _stat_pair(wal)
    stable = (before_db == after_db) and (before_wal == after_wal)
    return copy, stable


def _text(raw: bytes) -> Any:
    """A stored text; bytes that are not UTF-8 stay bytes, which makes only their own row unreadable."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw


def _read_rows(db_path: Path) -> list[tuple[Any, ...]]:
    last_error: str = "unknown"
    for _ in range(5):  # a live ledger can change or checkpoint between db and wal copies
        with tempfile.TemporaryDirectory(prefix="asw-audit-") as scratch:
            try:
                copy, stable = _snapshot(db_path, Path(scratch))
            except OSError as exc:
                last_error = type(exc).__name__
                continue
            if not stable:
                last_error = "ConcurrentWrite"
                continue
            try:
                conn = sqlite3.connect(copy.resolve().as_uri() + "?mode=ro", uri=True)
                conn.text_factory = _text
                try:
                    qc = conn.execute("PRAGMA quick_check").fetchone()
                    if not qc or qc[0] != "ok":
                        last_error = "IntegrityCheckFailed"
                        continue
                    return conn.execute(
                        "SELECT seq, mission_id, event_type, role, timestamp, payload_json FROM events ORDER BY seq"
                    ).fetchall()
                finally:
                    conn.close()
            except sqlite3.DatabaseError as exc:
                last_error = type(exc).__name__
    raise ValueError(f"Cannot read the ledger: {last_error}")


def _report_scope_key(rows: list[tuple[Any, ...]]) -> bytes:
    """Deterministic report-scoped HMAC key derived from non-sensitive structural metadata."""
    hasher = hashlib.sha256(b"asw-audit-scope-v1")
    hasher.update(str(len(rows)).encode("ascii"))
    for row in rows:
        seq = row[0] if isinstance(row[0], int) else -1
        kind = row[2] if isinstance(row[2], str) and row[2] in {e.value for e in EventType} else "unknown"
        hasher.update(f"|{seq}:{kind}".encode("ascii", "replace"))
    return hasher.digest()


def audit_ledger(
    db_path: Path | str,
    *,
    as_of: str | None = None,
    stale_hours: float = DEFAULT_STALE_HOURS,
    abandoned_hours: float = DEFAULT_ABANDONED_HOURS,
    random_key: bool = False,
) -> dict[str, Any]:
    db_path = Path(db_path)
    stale_h = _validate_threshold(stale_hours, "stale_hours")
    abandoned_h = _validate_threshold(abandoned_hours, "abandoned_hours")
    if abandoned_h < stale_h:
        raise ValueError("abandoned_hours must be greater than or equal to stale_hours")
    if not db_path.is_file() or db_path.is_symlink():
        raise ValueError("No ledger database at that location")
    moment = _parse_time(as_of) if as_of is not None else datetime.now(timezone.utc)
    if moment is None:
        raise ValueError("--as-of must be an ISO-8601 time such as 2026-12-17T00:00:00Z")

    rows = _read_rows(db_path)
    scope_key = os.urandom(32) if random_key else _report_scope_key(rows)
    by_mission: dict[str, list[LedgerEvent]] = {}
    unreadable: dict[str, int] = {}

    for seq, mission, kind, role, timestamp, payload_json in rows:
        mission_key = mission if isinstance(mission, str) and mission else "__invalid_mission__"
        try:
            if not isinstance(seq, int) or isinstance(seq, bool):
                raise ValueError("invalid seq")
            if not isinstance(mission, str) or not mission:
                raise ValueError("invalid mission_id")
            event_type = EventType(kind)
            if role is not None and not isinstance(role, str):
                raise ValueError("invalid role")
            if not isinstance(timestamp, str):
                raise ValueError("invalid timestamp")
            if not isinstance(payload_json, str):
                raise ValueError("invalid payload")
            payload = json.loads(payload_json)
            if not isinstance(payload, dict):
                raise ValueError("invalid payload")
            event = LedgerEvent(
                seq=seq,
                mission_id=mission,
                event_type=event_type,
                timestamp=timestamp,
                payload=payload,
                role=role,
            )
        except (ValueError, RecursionError):  # RecursionError: absurdly nested JSON
            unreadable[mission_key] = unreadable.get(mission_key, 0) + 1
            by_mission.setdefault(mission_key, [])
            continue
        by_mission.setdefault(mission_key, []).append(event)

    missions = [
        audit_mission(
            mid,
            events,
            unreadable.get(mid, 0),
            as_of=moment,
            stale_h=stale_h,
            abandoned_h=abandoned_h,
            scope_key=scope_key,
        )
        for mid, events in sorted(
            by_mission.items(),
            key=lambda item: (item[1][0].seq if item[1] else 0, item[0]),
        )
    ]
    totals = _totals(missions)
    report = {
        # False when anything could not be read: the figures below then cover only part of the ledger.
        "ok": not any(totals[key] for key in DAMAGE),
        "read_only": True,
        "as_of": _format_utc(moment),
        "thresholds_hours": {"stale": stale_h, "abandoned": abandoned_h},
        "totals": totals,
        "findings": _findings(missions, totals),
        "missions": missions,
    }
    _assert_clean(report)
    return report


DAMAGE = ("unreadable_events", "malformed_timestamps", "malformed_spend_events", "malformed_payload_events")


def _totals(missions: list[dict[str, Any]]) -> dict[str, Any]:
    def total(path: tuple[str, ...]) -> int:
        out = 0
        for mission in missions:
            value: Any = mission
            for key in path:
                value = value[key]
            out += value
        return out

    claims = total(("coverage", "claims_total"))
    independent = total(("coverage", "independently_verified"))
    life = [m["lifecycle"]["status"] for m in missions]
    return {
        "missions": len(missions),
        "events": total(("events",)),
        "unreadable_events": total(("unreadable_events",)),
        "malformed_timestamps": total(("malformed_timestamps",)),
        "malformed_spend_events": total(("malformed_spend_events",)),
        "malformed_payload_events": total(("malformed_payload_events",)),
        "launches": total(("launches", "spawned")),
        "completions": total(("launches", "completed")),
        "failures": total(("launches", "failed")),
        "reaps": total(("launches", "reaped")),
        "verification_events": total(("verification_events",)),
        "claims": claims,
        "independently_verified": independent,
        "self_reported_verified": total(("coverage", "self_reported_verified")),
        "inconclusive": total(("coverage", "inconclusive")),
        "not_verified": total(("coverage", "not_verified")),
        "invalid_verification_events": total(("coverage", "invalid_verification_events")),
        "orphaned_verification_events": total(("coverage", "orphaned_verification_events")),
        "invalid_or_orphaned_verification_events": total(("coverage", "invalid_or_orphaned_verification_events")),
        "independent_coverage_pct": min(100.0, max(0.0, round(100.0 * independent / claims, 1))) if claims else None,
        "manual_resolutions": total(("checklist", "manual_resolutions")),
        "resolutions_without_rationale": total(("checklist", "without_rationale")),
        "resolutions_without_evidence": total(("checklist", "without_evidence")),
        "lifecycle": {name: life.count(name) for name in ("ACTIVE", "STALE", "ABANDONED", "FINISHED", "UNKNOWN")},
        "missions_without_finish_event": sum(not m["lifecycle"]["has_finish_event"] for m in missions),
        "raw_usd": round(sum(m["spend"]["raw_usd"] for m in missions), 6),
        "raw_tokens": total(("spend", "raw_tokens")),
        "effective_usd": round(sum(m["spend"]["effective_usd"] for m in missions), 6),
        "effective_tokens": total(("spend", "effective_tokens")),
    }


def _findings(missions: list[dict[str, Any]], totals: dict[str, Any]) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []

    def add(code: str, severity: str, count: int, scope: list[str]) -> None:
        if count:
            findings.append({
                "code": code,
                "severity": severity,
                "count": count,
                "missions": sorted(scope)[:LIST_CAP],
                "next_step": NEXT_STEPS[code],
            })

    def where(predicate: Any) -> list[str]:
        return [m["mission_id"] for m in missions if predicate(m)]

    add("NOT_VERIFIED", "high", totals["not_verified"], where(lambda m: m["coverage"]["not_verified"]))
    add("INCONCLUSIVE", "high", totals["inconclusive"], where(lambda m: m["coverage"]["inconclusive"]))
    add(
        "INVALID_VERIFICATION_EVIDENCE",
        "high",
        totals["invalid_or_orphaned_verification_events"],
        where(lambda m: m["coverage"]["invalid_or_orphaned_verification_events"]),
    )
    add(
        "UNREADABLE_EVENTS",
        "high",
        totals["unreadable_events"],
        where(lambda m: m["unreadable_events"]),
    )
    add(
        "MALFORMED_HISTORICAL_DATA",
        "medium",
        sum(totals[key] for key in DAMAGE[1:]),
        where(lambda m: any(m[key] for key in DAMAGE[1:])),
    )
    add(
        "SELF_REPORTED_ONLY",
        "medium",
        totals["self_reported_verified"],
        where(lambda m: m["coverage"]["self_reported_verified"]),
    )
    add(
        "DUPLICATE_FINISH_EVENTS",
        "medium",
        sum(m["lifecycle"]["finish_events"] > 1 for m in missions),
        where(lambda m: m["lifecycle"]["finish_events"] > 1),
    )
    add(
        "NO_FINISH_EVENT",
        "medium",
        totals["missions_without_finish_event"],
        where(lambda m: not m["lifecycle"]["has_finish_event"]),
    )
    add(
        "MANUAL_RESOLUTION_WITHOUT_REASON",
        "low",
        totals["resolutions_without_rationale"],
        where(lambda m: m["checklist"]["without_rationale"]),
    )
    add(
        "RAW_SPEND_DOUBLE_COUNTS",
        "low",
        sum(
            m["spend"]["raw_usd"] > m["spend"]["effective_usd"]
            or m["spend"]["raw_tokens"] > m["spend"]["effective_tokens"]
            for m in missions
        ),
        where(
            lambda m: m["spend"]["raw_usd"] > m["spend"]["effective_usd"]
            or m["spend"]["raw_tokens"] > m["spend"]["effective_tokens"]
        ),
    )
    return findings


def _assert_clean(report: dict[str, Any]) -> None:
    """Defense-in-depth: refuse to emit paths, emails, URLs, or credential patterns."""
    text = json.dumps(report, sort_keys=True)
    if _LEAK.search(text) or contains_secret(text):
        raise ValueError("Audit output failed privacy verification; refusing to print it")
