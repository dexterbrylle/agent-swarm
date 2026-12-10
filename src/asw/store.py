"""Append-only SQLite WAL ledger, deterministic event fold, and artifact projections.

I1: every write is one ``BEGIN IMMEDIATE`` transaction on a local-disk WAL database
(``synchronous=FULL``), and triggers reject UPDATE/DELETE on ``events``.
I11: ``fold_events`` and the ``render_*`` functions are pure.
"""

from __future__ import annotations

import copy
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from asw.schema import (
    DECISIONS_TSV_HEADER,
    BudgetConfig,
    ClaimRecord,
    ClaimVerdict,
    DecisionRow,
    EventType,
    LedgerEvent,
    MissionState,
    WorkerRunState,
    decision_row_to_tsv,
    to_canonical_json,
    worker_result_from_dict,
)

DB_NAME = "ledger.db"

ROLE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
MISSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
# Names in <squad_dir> that a mission directory must not take (any "ledger.db*" is also reserved).
RESERVED_MISSION_IDS = frozenset({"briefs", "results", "decisions.tsv", "resume.md", "current"})

LOCAL_FS_TYPES = frozenset({"apfs", "hfs", "ext4", "xfs", "btrfs", "zfs", "tmpfs", "ufs", "ntfs"})
NETWORK_FS_TYPES = frozenset(
    {"nfs", "nfs4", "smbfs", "cifs", "afpfs", "webdav", "sshfs", "fuse.sshfs", "osxfuse", "macfuse"}
)

FsDetector = Callable[[Path], str]
Clock = Callable[[], str]


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# --- identifiers ------------------------------------------------------------


def validate_role(role: str) -> str:
    if not isinstance(role, str) or not ROLE_RE.fullmatch(role):
        raise ValueError(f"Invalid role {role!r}: must match {ROLE_RE.pattern}")
    return role


def validate_mission_id(mission_id: str) -> str:
    if not isinstance(mission_id, str) or not MISSION_ID_RE.fullmatch(mission_id):
        raise ValueError(f"Invalid mission id {mission_id!r}: must match {MISSION_ID_RE.pattern}")
    # Casefold because the default macOS filesystem is case-insensitive.
    name = mission_id.casefold()
    if name.startswith(DB_NAME) or name in RESERVED_MISSION_IDS:
        raise ValueError(f"Reserved mission id: {mission_id!r}")
    return mission_id


def claim_key(role: str | None, claim_id: str) -> str:
    """Injective for any pair of strings, so no claim can overwrite another's."""
    return json.dumps([role, claim_id], separators=(",", ":"), ensure_ascii=False)


# --- local-disk check -------------------------------------------------------


def _mount_table() -> list[tuple[str, str]]:
    """Return ``(mount_point, fs_type)`` pairs for this machine."""
    if sys.platform.startswith("linux"):
        entries = []
        with open("/proc/mounts", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                parts = line.split()
                if len(parts) >= 3:
                    point = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), parts[1])
                    entries.append((point, parts[2]))
        return entries
    mount = "/sbin/mount" if os.path.exists("/sbin/mount") else "mount"
    output = subprocess.run([mount], capture_output=True, text=True, check=True, timeout=10).stdout
    matches = (re.match(r"^.*? on (.+) \(([^,)]+)", line) for line in output.splitlines())
    return [(m.group(1), m.group(2).strip()) for m in matches if m]


def detect_filesystem_type(path: Path) -> str:
    """Filesystem type of the longest mount point containing ``path`` (or its nearest parent)."""
    target = Path(os.path.realpath(path))
    while not target.exists() and target != target.parent:
        target = target.parent
    best_point, best_type = "", "unknown"
    for point, fs_type in _mount_table():
        prefix = point.rstrip("/") + "/"
        # ">=" so that a later mount stacked on the same point wins.
        if (str(target) + "/").startswith(prefix) and len(point) >= len(best_point):
            best_point, best_type = point, fs_type
    return best_type


def assert_local_filesystem(path: Path, detector: FsDetector | None = None) -> None:
    """Raise ``ValueError`` unless ``path`` is on a known local filesystem.

    Fails closed: network types and any type not in ``LOCAL_FS_TYPES`` (exfat,
    overlay, unknown, detection failure) are rejected, because WAL depends on a
    coherent shared-memory file that we cannot vouch for there.
    """
    try:
        fs_type = (detector or detect_filesystem_type)(Path(path)).strip().lower()
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"Cannot determine filesystem type for {path}: {exc}") from exc
    if fs_type in NETWORK_FS_TYPES:
        raise ValueError(f"Network filesystem unsupported for SQLite WAL: {fs_type} at {path}")
    if fs_type not in LOCAL_FS_TYPES:
        raise ValueError(f"Unrecognized filesystem unsupported for SQLite WAL: {fs_type} at {path}")


# --- ledger -----------------------------------------------------------------

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        mission_id TEXT NOT NULL,
        event_type TEXT NOT NULL,
        role TEXT,
        timestamp TEXT NOT NULL,
        payload_json TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS events_mission ON events (mission_id, seq)",
    """CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
        BEGIN SELECT RAISE(ABORT, 'events is append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
        BEGIN SELECT RAISE(ABORT, 'events is append-only'); END""",
)


def _select_events(conn: sqlite3.Connection, mission_id: str | None) -> list[LedgerEvent]:
    sql = "SELECT seq, mission_id, event_type, role, timestamp, payload_json FROM events"
    args: tuple[str, ...] = ()
    if mission_id is not None:
        sql, args = sql + " WHERE mission_id = ?", (mission_id,)
    return [
        LedgerEvent(
            seq=seq,
            mission_id=mission,
            event_type=EventType(event_type),
            role=role,
            timestamp=timestamp,
            payload=json.loads(payload),
        )
        for seq, mission, event_type, role, timestamp, payload in conn.execute(sql + " ORDER BY seq", args)
    ]


class Transaction:
    """Reads and appends that happen under one held write lock."""

    def __init__(self, conn: sqlite3.Connection, clock: Clock) -> None:
        self._conn = conn
        self._clock = clock

    def events(self, mission_id: str | None = None) -> list[LedgerEvent]:
        return _select_events(self._conn, mission_id)

    def append(
        self,
        mission_id: str,
        event_type: EventType,
        payload: dict[str, Any] | None = None,
        role: str | None = None,
    ) -> LedgerEvent:
        event_type = EventType(event_type)
        validate_mission_id(mission_id)
        if role is not None:
            validate_role(role)
        encoded = to_canonical_json(payload or {})
        timestamp = self._clock()
        cursor = self._conn.execute(
            "INSERT INTO events (mission_id, event_type, role, timestamp, payload_json) VALUES (?, ?, ?, ?, ?)",
            (mission_id, event_type.value, role, timestamp, encoded),
        )
        return LedgerEvent(
            seq=cursor.lastrowid,
            mission_id=mission_id,
            event_type=event_type,
            timestamp=timestamp,
            payload=json.loads(encoded),
            role=role,
        )


class LedgerStore:
    """Handle on ``<squad_dir>/ledger.db``. Each operation opens its own connection."""

    def __init__(
        self,
        squad_dir: Path | str = ".squad",
        *,
        fs_detector: FsDetector | None = None,
        clock: Clock | None = None,
    ) -> None:
        """Open an existing ledger. Use ``LedgerStore.init`` to create one."""
        self.squad_dir = Path(squad_dir)
        self.db_path = self.squad_dir / DB_NAME
        self.clock = clock or utc_now
        assert_local_filesystem(self.db_path, fs_detector)
        if not self.db_path.is_file():
            raise FileNotFoundError(f"No ledger at {self.db_path}; run `asw start` first")

    @classmethod
    def init(
        cls,
        squad_dir: Path | str = ".squad",
        *,
        fs_detector: FsDetector | None = None,
        clock: Clock | None = None,
    ) -> "LedgerStore":
        """Create the ledger if needed. Rejects non-local filesystems before touching disk."""
        db_path = Path(squad_dir) / DB_NAME
        assert_local_filesystem(db_path, fs_detector)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        # The first switch into WAL can report "locked" without invoking the busy handler.
        deadline = time.monotonic() + 5.0
        while True:
            conn = sqlite3.connect(db_path, isolation_level=None)
            try:
                conn.execute("PRAGMA busy_timeout=5000")
                mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
                if mode.lower() != "wal":
                    raise ValueError(f"SQLite refused WAL mode (got {mode}) at {db_path}")
                conn.execute("BEGIN IMMEDIATE")
                for statement in _SCHEMA:
                    conn.execute(statement)
                conn.execute("COMMIT")
                break
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) or time.monotonic() > deadline:
                    raise
                time.sleep(0.05)
            finally:
                conn.close()
        return cls(squad_dir, fs_detector=fs_detector, clock=clock)

    def connect(self) -> sqlite3.Connection:
        """A configured autocommit connection; the caller closes it."""
        conn = sqlite3.connect(self.db_path, isolation_level=None)
        # busy_timeout first, so that the pragmas after it wait instead of failing.
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[Transaction]:
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield Transaction(conn, self.clock)
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    def append(
        self,
        mission_id: str,
        event_type: EventType,
        payload: dict[str, Any] | None = None,
        role: str | None = None,
    ) -> LedgerEvent:
        with self.transaction() as tx:
            return tx.append(mission_id, event_type, payload, role)

    def events(self, mission_id: str | None = None) -> list[LedgerEvent]:
        conn = self.connect()
        try:
            return _select_events(conn, mission_id)
        finally:
            conn.close()


# --- deterministic fold -----------------------------------------------------


def _worker(state: MissionState, role: str) -> dict[str, Any]:
    return state.workers.setdefault(
        role,
        {"state": None, "spawns": 0, "retries": 0, "failures": 0, "fail_reasons": []},
    )


def _planned_checklist(items: list[Any]) -> list[dict[str, Any]]:
    """Give every planned row a stable ``id``, its optional ``claim_id``, and ``resolved``."""
    rows = []
    for index, item in enumerate(items):
        row = dict(item) if isinstance(item, dict) else {"item": item}
        label = row.get("item")
        stable = row.get("id")
        if not (isinstance(stable, str) and stable):
            stable = label if isinstance(label, str) and label else f"item-{index + 1}"
        row["id"] = stable
        row["claim_id"] = row.get("claim_id")
        row["resolved"] = bool(row.get("resolved", False))
        rows.append(row)
    return rows


def _resolve_checklist(
    checklist: list[dict[str, Any]],
    *,
    item_id: str | None = None,
    claim_id: str | None = None,
    role: str | None = None,
) -> None:
    """Mark rows matched by ``item_id`` or a verified ``claim_id`` as resolved."""
    for row in checklist:
        # A row that names no claim is resolved by a verified claim with the row's own id.
        linked = claim_id is not None and (row.get("claim_id") or row.get("id")) == claim_id
        if linked and row.get("role") and row["role"] != role:
            continue
        if linked or (item_id is not None and item_id in (row.get("id"), row.get("item"))):
            row["resolved"] = True


def _cross_vendor_pairs(value: Any) -> list[tuple[str, str]]:
    """Validate planned pairs and normalize them, keeping first-seen order."""
    if not isinstance(value, list):
        raise ValueError("cross_vendor_pairs must be a list")
    pairs: list[tuple[str, str]] = []
    for entry in value:
        if isinstance(entry, dict):
            pair = (entry.get("author"), entry.get("reviewer"))
        elif isinstance(entry, (list, tuple)) and len(entry) == 2:
            pair = tuple(entry)
        else:
            raise ValueError(f"Invalid cross_vendor_pairs entry: {entry!r}")
        if not all(isinstance(part, str) for part in pair):
            raise ValueError(f"Invalid cross_vendor_pairs entry: {entry!r}")
        normalized = (pair[0].strip().casefold(), pair[1].strip().casefold())
        if not all(normalized):
            raise ValueError(f"Invalid cross_vendor_pairs entry: {entry!r}")
        if normalized not in pairs:
            pairs.append(normalized)
    return pairs


def fold_events(events: list[LedgerEvent]) -> MissionState:
    """Fold one mission's events into its state. Pure: no I/O, clock, or randomness.

    Claims are keyed by ``claim_key(role, claim_id)`` so that one worker's VERIFIED
    claim can never overwrite another worker's INCONCLUSIVE claim. A CLAIM_VERIFIED
    event must carry the claim's role to update it.
    """
    if not events:
        raise ValueError("No events to fold")
    ordered = sorted(events, key=lambda event: event.seq)
    mission_id = ordered[0].mission_id
    if any(event.mission_id != mission_id for event in ordered):
        raise ValueError("fold_events expects events from a single mission")
    state = MissionState(mission_id=mission_id, objective="", done_predicate="", playbook="")

    for event in ordered:
        payload = copy.deepcopy(event.payload)
        kind = EventType(event.event_type)
        role = event.role
        if role is not None:
            validate_role(role)
        state.event_count += 1

        if kind is EventType.MISSION_INIT:
            state.objective = payload.get("objective", "")
            state.done_predicate = payload.get("done_predicate", "")
            state.playbook = payload.get("playbook", "")
            state.budget = BudgetConfig(**payload.get("budget", {}))
        elif kind is EventType.MISSION_PLAN:
            state.wave = payload.get("wave", state.wave)
            if "checklist" in payload:
                state.checklist = _planned_checklist(payload["checklist"])
            if "cross_vendor_pairs" in payload:
                state.cross_vendor_pairs = _cross_vendor_pairs(payload["cross_vendor_pairs"])
            if isinstance(payload.get("defaults"), dict):
                state.defaults = payload["defaults"]
        elif kind is EventType.CHECKLIST_RESOLVED:
            _resolve_checklist(
                state.checklist,
                item_id=payload.get("item_id", payload.get("id")),
                claim_id=payload.get("claim_id"),
            )
        elif kind is EventType.DECISION:
            state.decisions.append(
                DecisionRow(
                    timestamp=event.timestamp,
                    mission_id=mission_id,
                    role=role or "",
                    what=payload.get("what", ""),
                    why=payload.get("why", ""),
                    evidence=payload.get("evidence", ""),
                    result=payload.get("result", ""),
                )
            )
        elif kind is EventType.CLAIM_VERIFIED:
            claim_id = payload["claim_id"]
            key = claim_key(role, claim_id)
            previous = state.claims.get(key)
            evidence = previous.evidence if previous else None
            if payload.get("evidence") is not None:
                parsed = worker_result_from_dict(
                    {
                        "role": role or "",
                        "status": "PASS",
                        "summary": "",
                        "claims": [
                            {"claim_id": claim_id, "summary": "", "verdict": payload["verdict"],
                             "evidence": payload["evidence"]}
                        ],
                    }
                )
                evidence = parsed.claims[0].evidence
            state.claims[key] = ClaimRecord(
                claim_id=claim_id,
                summary=payload.get("summary", previous.summary if previous else ""),
                verdict=ClaimVerdict(payload["verdict"]),
                evidence=evidence,
            )
            if state.claims[key].verdict is ClaimVerdict.VERIFIED:
                _resolve_checklist(state.checklist, claim_id=claim_id, role=role)
        elif kind is EventType.MISSION_FINISH:
            state.status = payload.get("status", "FINISHED")
            state.gate_results = payload.get("gate_results", {})
        else:
            if not role:
                raise ValueError(f"{kind.value} event {event.seq} has no role")
            worker = _worker(state, role)
            if kind is EventType.WORKER_SPAWNING:
                state.spawns_used += 1
                worker["spawns"] += 1
                worker["retries"] = worker["spawns"] - 1
                for stale in ("result_status", "summary", "blocked_reason"):
                    worker.pop(stale, None)
                worker.update({"details": payload, "state": WorkerRunState.SPAWNING.value,
                               "spawned_at": event.timestamp})
            elif kind is EventType.WORKER_RUNNING:
                worker["state"] = WorkerRunState.RUNNING.value
                worker["details"] = {**worker.get("details", {}), **payload}
            elif kind is EventType.WORKER_COMPLETE:
                result = worker_result_from_dict(payload["result"])
                worker.update(
                    {
                        "state": WorkerRunState.COMPLETED.value,
                        "result_status": result.status.value,
                        "summary": result.summary,
                        "blocked_reason": result.blocked_reason,
                        "tokens_used": int(worker.get("tokens_used", 0)) + result.tokens_used,
                        "cost_usd": float(worker.get("cost_usd", 0.0)) + result.cost_usd,
                        "enforcement_grade": result.enforcement_grade.value,
                    }
                )
                for claim in result.claims:
                    state.claims[claim_key(role, claim.claim_id)] = claim
            elif kind is EventType.WORKER_FAIL:
                worker["state"] = WorkerRunState.FAILED.value
                worker["failures"] += 1
                worker["fail_reasons"].append(payload.get("reason", ""))
                worker["tokens_used"] = int(worker.get("tokens_used", 0)) + int(payload.get("tokens_used", 0))
                worker["cost_usd"] = float(worker.get("cost_usd", 0.0)) + float(payload.get("cost_usd", 0.0))
            elif kind is EventType.WORKER_REAP:
                worker["state"] = WorkerRunState.REAPED.value
    return state


# --- artifact projections ---------------------------------------------------


def active_workers(state: MissionState) -> list[str]:
    live = {WorkerRunState.SPAWNING.value, WorkerRunState.RUNNING.value}
    return sorted(role for role, worker in state.workers.items() if worker["state"] in live)


def _checklist_resolved(item: dict[str, Any]) -> bool:
    return item.get("resolved") is True or bool(
        item.get("filled") or item.get("result") or item.get("status") or item.get("verdict")
    )


def unfilled_checklist(state: MissionState) -> list[dict[str, Any]]:
    return [
        item
        for item in state.checklist
        if item.get("required", True) and not _checklist_resolved(item)
    ]


def inconclusive_claims(state: MissionState) -> list[str]:
    return sorted(
        key for key, claim in state.claims.items() if claim.verdict is ClaimVerdict.INCONCLUSIVE
    )


def one_line(value: Any) -> str:
    """Collapse untrusted text to one printable line (no newlines or terminal escapes)."""
    return " ".join("".join(c if c.isprintable() else " " for c in str(value)).split())


def _next_step(state: MissionState) -> str:
    if state.status != "ACTIVE":
        return "Mission finished; nothing to run."
    if active := active_workers(state):
        return "Wait for or reap active workers: " + ", ".join(one_line(r) for r in active)
    if open_claims := inconclusive_claims(state):
        return "Resolve INCONCLUSIVE claims: " + ", ".join(one_line(c) for c in open_claims)
    if unfilled_checklist(state):
        return "Fill the required checklist rows."
    return "Run `asw finish`."


def render_resume_md(state: MissionState) -> str:
    lines = [
        f"# Resume: {one_line(state.mission_id)}",
        "",
        f"- Status: {one_line(state.status)}",
        f"- Objective: {one_line(state.objective)}",
        f"- Done when: {one_line(state.done_predicate)}",
        f"- Playbook: {one_line(state.playbook)}",
        f"- Wave: {state.wave}; spawns: {state.spawns_used}/{state.budget.max_spawns}; "
        f"events: {state.event_count}",
    ]
    active = set(active_workers(state))
    for title, roles in (
        ("Active workers", sorted(active)),
        ("Other workers", sorted(set(state.workers) - active)),
    ):
        lines += ["", f"## {title}", ""]
        for role in roles:
            worker = state.workers[role]
            line = f"- {one_line(role)}: {worker['state']}"
            if worker.get("result_status"):
                line += f" ({worker['result_status']})"
            if worker["failures"]:
                line += f"; failures: {worker['failures']}, last: {one_line(worker['fail_reasons'][-1])}"
            lines.append(line)
        if not roles:
            lines.append("- none")
    lines += ["", "## Claims", ""]
    lines += [
        f"- {one_line(key)}: {claim.verdict.value} - {one_line(claim.summary)}"
        for key, claim in sorted(state.claims.items())
    ] or ["- none"]
    lines += ["", "## Next step", "", _next_step(state), ""]
    return "\n".join(lines)


def render_decisions_tsv(state: MissionState) -> str:
    rows = [decision_row_to_tsv(row) for row in state.decisions]
    return "\n".join([DECISIONS_TSV_HEADER, *rows]) + "\n"


def _write_atomic(path: Path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def write_resume_md(state: MissionState, path: Path) -> str:
    text = render_resume_md(state)
    _write_atomic(path, text)
    return text


def write_decisions_tsv(state: MissionState, path: Path) -> str:
    text = render_decisions_tsv(state)
    _write_atomic(path, text)
    return text


def write_result_json(state: MissionState, path: Path) -> str:
    text = to_canonical_json(state)
    _write_atomic(path, text)
    return text
