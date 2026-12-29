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
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator
from urllib.parse import quote

from asw.evidence import ClaimLedger, claim_key, event_time, refuse_result_identifiers
from asw.fsutil import LEDGER_COLUMNS, LEDGER_TRIGGERS, private_mkdir, refuse_super_journal, write_private_text
from asw.policy import system_helper_env
from asw.redact import redact_data, redact_text, refuse_secret
from asw.schema import (
    DECISIONS_TSV_HEADER,
    BudgetConfig,
    ClaimVerdict,
    DecisionRow,
    EventType,
    LedgerEvent,
    MissionState,
    WorkerRunState,
    decision_row_to_tsv,
    to_canonical_json,
    to_dict,
    worker_result_from_dict,
)

DB_NAME = "ledger.db"
BEFORE_MOVE_SUFFIX = ".before-move"
FINISHED_STATUS = "FINISHED"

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
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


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
    output = subprocess.run(
        [mount], capture_output=True, text=True, check=True, timeout=10,
        env=system_helper_env(extra={"LC_ALL": "C"}),
    ).stdout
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
    "CREATE INDEX IF NOT EXISTS events_init ON events (seq) WHERE event_type = 'mission_init'",
    """CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
        BEGIN SELECT RAISE(ABORT, 'events is append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
        BEGIN SELECT RAISE(ABORT, 'events is append-only'); END""",
)


_CREATING = threading.Lock()


def _check_files(db_path: Path) -> bool:
    """Whether the database exists. ``ValueError`` if it or a sidecar is a link or not a regular file.

    SQLite would follow a symlink, and names the sidecars after the link it was given, so two names for one
    database corrupt it. Only ``lstat`` is used: closing a descriptor of the database in this process would
    drop the SQLite locks other threads hold on it. Links above the ledger directory are the caller's choice.
    """
    exists = False
    for suffix in ("", "-wal", "-shm", "-journal"):
        try:
            info = os.lstat(f"{db_path}{suffix}")
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
            raise ValueError(f"Refusing {db_path}{suffix}: it must be a regular file, not a symlink or a hard link")
        exists = exists or not suffix
        if suffix == "-journal" and info.st_size:
            try:
                fd = os.open(f"{db_path}{suffix}", os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
            except FileNotFoundError:
                continue
            try:
                refuse_super_journal(fd, f"{db_path}{suffix}")
            finally:
                os.close(fd)
    return exists


def _create_database(db_path: Path) -> None:
    """Create an empty 0600 database if there is none. Only the process that creates it sets its mode."""
    with _CREATING:  # see _check_files: no thread may open the new file before its descriptor is closed
        if _check_files(db_path):
            return
        if db_path.parent.is_symlink():
            raise ValueError(f"Refusing to create a ledger through a symlink: {db_path.parent}; "
                             "pass the real directory as --squad-dir")
        try:
            fd = os.open(db_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except FileExistsError:
            _check_files(db_path)
            return
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)


def _open_database(db_path: Path, mode: str, *, immutable: bool = False) -> sqlite3.Connection:
    """Open an existing database; unlike a plain path, a ``rw`` or ``ro`` URI never creates one."""
    _check_files(db_path)
    prefix = "file://" if db_path.is_absolute() else "file:"
    uri = f"{prefix}{quote(os.fsencode(db_path))}?mode={mode}"
    if immutable:
        uri += "&immutable=1"
    return sqlite3.connect(uri, uri=True, isolation_level=None)


def _copy_regular_file(src: Path, dst: Path) -> None:
    """Copy a validated regular file without following a link at the source or destination."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(src, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"Refusing {src}: it must be a regular file")
        with os.fdopen(fd, "rb") as inp:
            fd = -1
            out_fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(out_fd, "wb") as out:
                shutil.copyfileobj(inp, out, 256 * 1024)
    finally:
        if fd >= 0:
            os.close(fd)


def _check_schema(conn: sqlite3.Connection, db_path: Path) -> bool:
    """Whether the schema is initialized. Refuse unrecognized schemas before enabling WAL."""
    objects = conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master").fetchall()
    if not objects:
        if any(conn.execute(f"PRAGMA {field}").fetchone()[0] for field in ("application_id", "user_version")):
            raise ValueError(f"{db_path} is another program's database, not an asw ledger")
        return False
    if not any(kind == "table" and name == "events" for kind, name, _, _ in objects):
        raise ValueError(f"{db_path} is another program's database, not an asw ledger")
    columns = tuple((r[1], r[2], r[3], r[5]) for r in conn.execute("PRAGMA table_info(events)"))
    triggers = {name: " ".join(sql.split()) for kind, name, table, sql in objects
                if kind == "trigger" and table == "events"}
    if columns != LEDGER_COLUMNS or triggers != LEDGER_TRIGGERS:
        raise ValueError(f"{db_path} has a damaged or unrecognized asw ledger schema")
    return True


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.execute("BEGIN IMMEDIATE")
    for statement in _SCHEMA:
        conn.execute(statement)
    conn.execute("COMMIT")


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
        refuse_secret("The mission id or role", mission_id, role)
        data = to_dict(payload or {})
        _refuse_event_identifiers(event_type, data)
        # Callers redact too. Here it holds for every event, because an appended event can never be corrected.
        encoded = to_canonical_json(redact_data(data)[0])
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
        squad_dir: Path | str = ".agent-swarm",
        *,
        fs_detector: FsDetector | None = None,
        clock: Clock | None = None,
    ) -> None:
        """Open an existing ledger. Use ``LedgerStore.init`` to create one."""
        self.squad_dir = Path(squad_dir)
        self.db_path = self.squad_dir / DB_NAME
        self.clock = clock or utc_now
        assert_local_filesystem(self.db_path, fs_detector)
        if not _check_files(self.db_path):
            raise FileNotFoundError(f"No ledger at {self.db_path}; run `asw start` first")

    @classmethod
    def init(
        cls,
        squad_dir: Path | str = ".agent-swarm",
        *,
        fs_detector: FsDetector | None = None,
        clock: Clock | None = None,
    ) -> "LedgerStore":
        """Create the ledger if needed. Rejects non-local filesystems before touching disk.

        An existing ledger keeps its mode, and may be reached through a symlinked directory; a new one is
        not created through one, because a checkout can contain a planted ``.agent-swarm`` link.
        """
        db_path = Path(squad_dir) / DB_NAME
        assert_local_filesystem(db_path, fs_detector)
        private_mkdir(db_path.parent)
        _create_database(db_path)
        # The first switch into WAL can report "locked" without invoking the busy handler.
        deadline = time.monotonic() + 5.0
        while True:
            conn = _open_database(db_path, "rw")
            try:
                conn.execute("PRAGMA busy_timeout=5000")
                _check_schema(conn, db_path)
                mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
                if mode.lower() != "wal":
                    raise ValueError(f"SQLite refused WAL mode (got {mode}) at {db_path}")
                _create_schema(conn)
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
        conn = _open_database(self.db_path, "rw")
        # busy_timeout first, so that the pragmas after it wait instead of failing.
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            initialized = _check_schema(conn, self.db_path)
            conn.execute("PRAGMA journal_mode=WAL")
            if not initialized:
                _create_schema(conn)  # ``init`` was killed between creating the file and this
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA foreign_keys=ON")
        except BaseException:
            conn.close()
            raise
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

    def _read_ledger(self, read: Callable[[sqlite3.Connection, bool], Any]) -> Any:
        """Run a read against a stable snapshot of the ledger without writing beside it.

        With no sidecars the database is opened immutable. A log without its shared-memory file,
        a read-only directory, or a lost race is read from a private temporary copy, so it works
        without changing or creating sidecars; a live WAL in a writable directory takes SQLite's
        normal locked read.
        """
        def fingerprint() -> tuple[Any, ...]:
            parts: list[Any] = []
            for suffix in ("", "-wal", "-shm", "-journal"):
                try:
                    info = os.lstat(f"{self.db_path}{suffix}")
                except FileNotFoundError:
                    parts.append(None)
                else:
                    parts.append((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
            return tuple(parts)

        def run(conn: sqlite3.Connection) -> Any:
            try:
                conn.execute("BEGIN")
                initialized = _check_schema(conn, self.db_path)
                result = read(conn, initialized)
                conn.execute("COMMIT")
                return result
            finally:
                conn.close()

        def run_copy() -> Any:
            with tempfile.TemporaryDirectory(prefix="asw-ledger-") as scratch:
                copy = Path(scratch) / DB_NAME
                _copy_regular_file(self.db_path, copy)
                for suffix in ("-wal", "-journal"):
                    source = Path(f"{self.db_path}{suffix}")
                    if os.path.lexists(source):
                        _copy_regular_file(source, Path(scratch) / (DB_NAME + suffix))
                return run(sqlite3.connect(copy.resolve().as_uri() + "?mode=ro", uri=True))

        if not _check_files(self.db_path):
            # Preserve SQLite's own missing-file error.
            return run(_open_database(self.db_path, "ro"))
        for attempt in range(5):
            before = fingerprint()
            if any(part is not None for part in before[1:]):
                # A live writer's WAL and shared-memory files can be read under SQLite's own
                # locks without copying. A log without its shared-memory file (or a read-only
                # directory) is read from a private copy so no sidecar is created or changed.
                if (before[1] is not None and before[2] is not None
                        and os.access(self.db_path.parent, os.W_OK)):
                    return run(_open_database(self.db_path, "ro"))
                try:
                    result = run_copy()
                except Exception:
                    if fingerprint() != before:
                        continue
                    raise
                if fingerprint() != before:
                    continue
                return result
            if attempt == 4:
                return run_copy()
            try:
                result = run(_open_database(self.db_path, "ro", immutable=True))
            except Exception:
                if fingerprint() != before:
                    continue
                raise
            if fingerprint() != before:
                continue
            return result
        raise ValueError("Ledger is busy; try again.")

    def recent_missions(self, limit: int = 50) -> list[str]:
        """Newest initialized missions for the dashboard's history picker."""
        def read(conn: sqlite3.Connection, initialized: bool) -> list[str]:
            if not initialized:
                return []
            return [row[0] for row in conn.execute(
                "SELECT mission_id FROM events WHERE event_type = 'mission_init' ORDER BY seq DESC LIMIT ?",
                (limit,),
            )]

        return self._read_ledger(read)

    def status_events(
        self, mission_id: str | None, previous: tuple[str, int] | None = None,
    ) -> list[LedgerEvent]:
        """Read one initialized mission, or return [] if its append-only tail is unchanged."""
        # A disappearing ledger must never be recreated by a dashboard refresh.
        def read(conn: sqlite3.Connection, initialized: bool) -> list[LedgerEvent]:
            if not initialized:
                if mission_id is None:
                    raise ValueError("No mission in this ledger")
                raise ValueError(f"Unknown mission: {mission_id}")
            if mission_id is None:
                row = conn.execute(
                    "SELECT mission_id FROM events WHERE event_type = 'mission_init' ORDER BY seq DESC LIMIT 1"
                ).fetchone()
                if row is None:
                    raise ValueError("No mission in this ledger")
                requested = row[0]
            else:
                requested = mission_id
            if previous is not None and previous[0] == requested:
                latest = conn.execute(
                    "SELECT MAX(seq) FROM events WHERE mission_id = ?", (requested,)
                ).fetchone()[0]
                if latest == previous[1]:
                    return []
            events = _select_events(conn, requested)
            if not any(e.event_type is EventType.MISSION_INIT for e in events):
                raise ValueError(f"Unknown mission: {requested}")
            return events

        return self._read_ledger(read)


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


def _refuse_event_identifiers(kind: EventType, payload: dict[str, Any]) -> None:
    if kind is EventType.WORKER_COMPLETE:
        refuse_result_identifiers(payload)
    elif kind is EventType.CLAIM_VERIFIED:
        refuse_secret("The claim id", payload.get("claim_id"))
    elif kind is EventType.MISSION_PLAN and isinstance(payload.get("checklist"), list):
        for row in _planned_checklist(payload["checklist"]):
            refuse_secret("A checklist id, claim id or role", row["id"], row["claim_id"], row.get("role"))
    elif kind is EventType.CHECKLIST_RESOLVED:
        refuse_secret("The checklist id, claim id or role", payload.get("item_id"), payload.get("id"),
                      payload.get("claim_id"), payload.get("resolved_by"))


@dataclass
class _ChecklistRow:
    row: dict[str, Any]
    since: int  # seq of the plan that introduced this exact requirement
    manual: LedgerEvent | None = None  # the manual resolution that currently stands


class Checklist:
    """The one rule for which planned rows are resolved, fed events in ``seq`` order.

    A row is one requirement: its id, text, claim link and other planned fields. A later plan that
    repeats it unchanged keeps it, with its resolution. A changed, or removed and re-added, row is a
    new requirement with none. A row is resolved by a manual resolution recorded for it since then,
    or while the claim it names stands verified by a verification made since then.
    """

    def __init__(self) -> None:
        self._rows: list[_ChecklistRow] = []

    @staticmethod
    def _requirement(row: dict[str, Any]) -> str:
        return to_canonical_json({**row, "required": row.get("required", True), "resolved": None})

    def plan(self, items: list[Any], seq: int) -> None:
        kept = {self._requirement(entry.row): entry for entry in self._rows}
        self._rows = []
        for row in _planned_checklist(items):
            before = kept.get(self._requirement(row))
            self._rows.append(_ChecklistRow(row, before.since if before else seq, before.manual if before else None))

    def resolve(self, event: LedgerEvent) -> None:
        item_id = event.payload.get("item_id", event.payload.get("id"))
        claim_id = event.payload.get("claim_id")
        if item_id is not None:  # an id names one row; only early ledgers named a row by its text
            named = [e for e in self._rows if e.row["id"] == item_id] or [
                e for e in self._rows if e.row.get("item") == item_id]
            if len(named) > 1:
                return  # an ambiguous historical resolution cannot establish which row was reviewed
        else:
            named = [e for e in self._rows if claim_id is not None and not e.row.get("role")
                     and (e.row["claim_id"] or e.row["id"]) == claim_id]
        for entry in named:
            entry.manual = event

    def planned_rows(self) -> list[dict[str, Any]]:
        """Rows as recorded in the plan, before applying manual or claim resolutions."""
        return [dict(entry.row) for entry in self._rows]

    def matches_plan(self, items: list[Any]) -> bool:
        def with_defaults(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
            return [{"required": True, **row} for row in rows]

        return with_defaults(self.planned_rows()) == with_defaults(_planned_checklist(items))

    def manual_resolution(self, item_id: str) -> LedgerEvent | None:
        """The manual resolution that currently stands for a row, or None."""
        return next((entry.manual for entry in self._rows if entry.row["id"] == item_id), None)

    def rows(self, claims: ClaimLedger) -> list[dict[str, Any]]:
        return [
            {**entry.row, "resolved": entry.row["resolved"] or entry.manual is not None or claims.verified_after(
                # A row that names no claim is resolved by a verified claim with the row's own id.
                entry.row["claim_id"] or entry.row["id"], entry.row.get("role"), entry.since)}
            for entry in self._rows
        ]


def checklist_history(events: Iterable[LedgerEvent]) -> Checklist:
    """The checklist as the fold tracks it, with the resolution behind each row."""
    checklist = Checklist()
    for event in sorted(events, key=lambda e: e.seq):
        checklist_step(checklist, event)
    return checklist


def checklist_step(checklist: Checklist, event: LedgerEvent) -> None:
    if event.event_type is EventType.MISSION_PLAN and "checklist" in event.payload:
        checklist.plan(event.payload["checklist"], event.seq)
    elif event.event_type is EventType.CHECKLIST_RESOLVED:
        checklist.resolve(event)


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
    claim can never overwrite another worker's INCONCLUSIVE claim. ``ClaimLedger`` decides
    which claims are active and what verdict each has; ``Checklist`` decides which rows are resolved.
    """
    if not events:
        raise ValueError("No events to fold")
    ordered = sorted(events, key=lambda event: event.seq)
    mission_id = ordered[0].mission_id
    if any(event.mission_id != mission_id for event in ordered):
        raise ValueError("fold_events expects events from a single mission")
    state = MissionState(mission_id=mission_id, objective="", done_predicate="", playbook="")
    claims, checklist = ClaimLedger(), Checklist()

    for event in ordered:
        payload = copy.deepcopy(event.payload)
        kind = EventType(event.event_type)
        role = event.role
        if role is not None:
            validate_role(role)
        state.event_count += 1
        claims.apply(event)
        checklist_step(checklist, event)

        if kind is EventType.MISSION_INIT:
            state.objective = payload.get("objective", "")
            state.done_predicate = payload.get("done_predicate", "")
            state.playbook = payload.get("playbook", "")
            state.budget = BudgetConfig(**payload.get("budget", {}))
        elif kind is EventType.MISSION_PLAN:
            state.wave = payload.get("wave", state.wave)
            if "cross_vendor_pairs" in payload:
                state.cross_vendor_pairs = _cross_vendor_pairs(payload["cross_vendor_pairs"])
            if isinstance(payload.get("defaults"), dict):
                state.defaults = payload["defaults"]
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
        elif kind in (EventType.CLAIM_VERIFIED, EventType.CLAIM_SUPERSEDED, EventType.CHECKLIST_RESOLVED):
            pass  # applied above
        elif kind is EventType.MISSION_FINISH:
            if event_time(event) is not None:
                state.status = FINISHED_STATUS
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
                data = payload["result"]
                # ClaimLedger applies the generation change even if individual claims are damaged.
                result = worker_result_from_dict({**data, "claims": []} if isinstance(data, dict) else data)
                worker.update(
                    {
                        "state": WorkerRunState.COMPLETED.value,
                        "result_status": result.status.value,
                        "summary": result.summary,
                        "blocked_reason": result.blocked_reason,
                        "enforcement_grade": result.enforcement_grade.value,
                    }
                )
            elif kind is EventType.WORKER_FAIL:
                worker["state"] = WorkerRunState.FAILED.value
                worker["failures"] += 1
                worker["fail_reasons"].append(payload.get("reason", ""))
            elif kind is EventType.WORKER_REAP:
                if worker["state"] != WorkerRunState.COMPLETED.value:  # cleaning up does not undo a completion
                    worker["state"] = WorkerRunState.REAPED.value
    state.claims = claims.records()
    state.superseded_claims = claims.superseded_records()
    state.checklist = copy.deepcopy(checklist.rows(claims))
    by_role, incomplete_roles = _role_spend(effective_spend_by_launch(ordered))
    for role, (cost, tokens) in by_role.items():
        worker = state.workers[role]
        worker["cost_usd"], worker["tokens_used"] = cost, tokens
        worker["cost_incomplete"] = role in incomplete_roles
    state.unreported_cost = sorted(incomplete_roles)
    return state


# --- spend ------------------------------------------------------------------


MAX_COST_USD, MAX_TOKENS = 1e9, 10**15  # beyond these a figure is garbage, and could swamp every total


def _parse_spend_fields(data: Any) -> tuple[float | None, int, bool]:
    """Safely parse ``(cost_usd, tokens_used, malformed)`` without raising or leaking raw values."""
    if not isinstance(data, dict):
        return None, 0, True
    malformed = False
    cost: float | None = None
    raw_cost = data.get("cost_usd")
    if raw_cost is None:
        pass  # missing or explicit null: not reported, never zero
    elif isinstance(raw_cost, bool) or not isinstance(raw_cost, (int, float)):
        malformed = True
    elif not 0 <= raw_cost <= MAX_COST_USD:  # also false for NaN
        malformed = True
    else:
        cost = float(raw_cost)

    tokens = 0
    raw_tokens = data.get("tokens_used", 0)
    if raw_tokens is None:
        if "tokens_used" in data:
            malformed = True
    elif isinstance(raw_tokens, bool) or not isinstance(raw_tokens, int) or not 0 <= raw_tokens <= MAX_TOKENS:
        malformed = True
    else:
        tokens = raw_tokens
    return cost, tokens, malformed


def _has_spend_fields(data: Any) -> bool:
    return isinstance(data, dict) and ("tokens_used" in data or "cost_usd" in data)


def malformed_spend_count(events: Iterable[LedgerEvent]) -> int:
    """Count terminal worker events carrying invalid, negative, or non-finite spend values."""
    bad = 0
    for event in events:
        if event.event_type in (EventType.WORKER_COMPLETE, EventType.WORKER_FAIL, EventType.WORKER_REAP):
            data = event.payload.get("result") if event.event_type is EventType.WORKER_COMPLETE else event.payload
            if event.event_type is EventType.WORKER_REAP and not _has_spend_fields(data):
                continue
            _, _, malformed = _parse_spend_fields(data if isinstance(data, dict) else {})
            if malformed:
                bad += 1
    return bad


def effective_spend_by_launch(
    events: Iterable[LedgerEvent],
) -> dict[tuple[str | None, Any], tuple[float | None, int]]:
    """``{(role, launch): (cost_usd, tokens)}``: what each launch spent, counted once.

    A launch is a ``WORKER_SPAWNING`` event and everything the role records after it. A failure
    followed by a completion of the same launch reads the same log, so both carry the same
    figures: the larger of the launch's terminal events stands. A terminal event with no launch
    before it is its own launch. Raw events are untouched; this is a view of them. A missing
    cost stays ``None``; legacy codex/agy zero cost with tokens is treated as not reported.
    """
    launches: dict[tuple[str | None, Any], tuple[float | None, int]] = {}
    current: dict[str | None, Any] = {}
    harnesses: dict[str | None, str | None] = {}
    launch_harness: dict[tuple[str | None, Any], str | None] = {}
    for event in sorted(events, key=lambda e: e.seq):
        if event.event_type is EventType.WORKER_SPAWNING:
            current[event.role] = event.seq
            payload = event.payload if isinstance(event.payload, dict) else {}
            harnesses[event.role] = payload.get("harness") if isinstance(payload.get("harness"), str) else None
            continue
        if event.event_type not in (EventType.WORKER_COMPLETE, EventType.WORKER_FAIL, EventType.WORKER_REAP):
            continue
        if event_time(event) is None:
            continue
        data = event.payload.get("result") if event.event_type is EventType.WORKER_COMPLETE else event.payload
        if event.event_type is EventType.WORKER_REAP and not _has_spend_fields(data):
            continue
        cost, tokens, _ = _parse_spend_fields(data if isinstance(data, dict) else {})
        key = (event.role, current.get(event.role, ("orphan", event.seq)))
        prior = launches.get(key)
        if prior is None:
            merged_cost, merged_tokens = cost, tokens
        else:
            reported = [c for c in (prior[0], cost) if c is not None]
            merged_cost = max(reported) if reported else None
            merged_tokens = max(prior[1], tokens)
        harness = launch_harness.setdefault(key, harnesses.get(event.role) if event.role in current else None)
        if merged_cost == 0.0 and merged_tokens > 0 and harness in ("codex", "agy"):
            merged_cost = None
        launches[key] = (merged_cost, merged_tokens)
    return launches


def _role_spend(
    launches: dict[tuple[str | None, Any], tuple[float | None, int]],
) -> tuple[dict[str, tuple[float | None, int]], set[str]]:
    costs: dict[str, list[float | None]] = {}
    tokens: dict[str, int] = {}
    for (role, _), (cost, count) in launches.items():
        if role is None:
            continue
        costs.setdefault(role, []).append(cost)
        tokens[role] = tokens.get(role, 0) + count
    out: dict[str, tuple[float | None, int]] = {}
    incomplete: set[str] = set()
    for role, values in costs.items():
        reported = [value for value in values if value is not None]
        out[role] = ((sum(reported) if reported else None), tokens[role])
        if any(value is None for value in values):
            incomplete.add(role)
    return out, incomplete


def effective_spend_by_role(events: Iterable[LedgerEvent]) -> dict[str, tuple[float | None, int]]:
    return _role_spend(effective_spend_by_launch(events))[0]


def _sum_costs(costs: list[float | None]) -> tuple[float | None, bool]:
    if not costs:
        return 0.0, False
    reported = [cost for cost in costs if cost is not None]
    return (sum(reported) if reported else None), any(cost is None for cost in costs)


def effective_spend_detail(events: Iterable[LedgerEvent]) -> tuple[float | None, int, bool]:
    """Effective ``(cost_usd, tokens, cost_incomplete)``; null cost means nothing reported."""
    launches = list(effective_spend_by_launch(events).values())
    cost, incomplete = _sum_costs([value for value, _ in launches])
    return cost, sum(tokens for _, tokens in launches), incomplete


def effective_spend(events: Iterable[LedgerEvent]) -> tuple[float, int]:
    """Total ``(cost_usd, tokens)``: the one rule behind budgets, status and audit."""
    cost, tokens, _ = effective_spend_detail(events)
    return (cost if cost is not None else 0.0), tokens


def raw_spend_detail(events: Iterable[LedgerEvent]) -> tuple[float | None, int, bool]:
    """Raw dated terminal ``(cost_usd, tokens, cost_incomplete)`` before launch reconciliation."""
    costs: list[float | None] = []
    tokens = 0
    harnesses: dict[str | None, str | None] = {}
    for event in sorted(events, key=lambda e: e.seq):
        if event.event_type is EventType.WORKER_SPAWNING:
            payload = event.payload if isinstance(event.payload, dict) else {}
            harnesses[event.role] = payload.get("harness") if isinstance(payload.get("harness"), str) else None
            continue
        if event.event_type not in (EventType.WORKER_COMPLETE, EventType.WORKER_FAIL, EventType.WORKER_REAP) or event_time(event) is None:
            continue
        data = event.payload.get("result") if event.event_type is EventType.WORKER_COMPLETE else event.payload
        if event.event_type is EventType.WORKER_REAP and not _has_spend_fields(data):
            continue
        cost, count, _ = _parse_spend_fields(data if isinstance(data, dict) else {})
        if cost == 0.0 and count > 0 and harnesses.get(event.role) in ("codex", "agy"):
            cost = None
        costs.append(cost)
        tokens += count
    total, incomplete = _sum_costs(costs)
    return total, tokens, incomplete


def raw_spend(events: Iterable[LedgerEvent]) -> tuple[float, int]:
    """Dated terminal events' figures summed before launch reconciliation."""
    cost, tokens, _ = raw_spend_detail(events)
    return (cost if cost is not None else 0.0), tokens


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
    retired = {
        claim_key(entry["role"], entry["claim_id"])
        for entry in getattr(state, "superseded_claims", ())
        if isinstance(entry, dict) and isinstance(entry.get("role"), str)
        and isinstance(entry.get("claim_id"), str)
    }
    return sorted(
        key for key, claim in state.claims.items()
        if key not in retired and claim.verdict is ClaimVerdict.INCONCLUSIVE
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


def render_resume_md(state: MissionState, coverage: dict[str, Any] | None = None) -> str:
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
    if coverage is not None:
        pct = coverage["independent_coverage_pct"]
        lines += [
            "",
            "## Evidence coverage",
            f"- Claims: {coverage['claims_total']}; independently verified: {coverage['independently_verified']}"
            + (f" ({pct}%)" if pct is not None else ""),
            f"- Self-reported only: {coverage['self_reported_verified']}; inconclusive: {coverage['inconclusive']}; "
            f"not verified: {coverage['not_verified']}",
        ]
    return "\n".join(lines)


def render_decisions_tsv(state: MissionState) -> str:
    rows = [decision_row_to_tsv(row) for row in state.decisions]
    return "\n".join([DECISIONS_TSV_HEADER, *rows]) + "\n"


def _write_atomic(path: Path, text: str) -> None:
    write_private_text(path, text, fsync=True)


def write_resume_md(state: MissionState, path: Path, coverage: dict[str, Any] | None = None) -> str:
    text = redact_text(render_resume_md(state, coverage))
    _write_atomic(path, text)
    return text


def write_decisions_tsv(state: MissionState, path: Path) -> str:
    text = redact_text(render_decisions_tsv(state))
    _write_atomic(path, text)
    return text


def write_result_json(state: MissionState, path: Path, coverage: dict[str, Any] | None = None) -> str:
    payload = state if coverage is None else {**to_dict(state), "evidence_coverage": coverage}
    redacted, _ = redact_data(to_dict(payload))
    text = to_canonical_json(redacted)
    _write_atomic(path, text)
    return text
