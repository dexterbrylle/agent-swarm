"""Private file-system helpers and the permission check behind ``asw doctor`` (stdlib only).

New directories are created 0700 and new private files 0600 (or an explicit owner-only mode).
Existing data is never changed unless ``fix_permissions`` is called on purpose. It accepts only
directories proven to hold a ledger, changes only entries that asw wrote there, only ever removes
group and other (and set-id and sticky) bits, and never follows or changes a link. Access granted by
an ACL is outside its scope.
"""

from __future__ import annotations

import errno
import os
import re
import shutil
import sqlite3
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PRIVATE_DIR = 0o700
PRIVATE_FILE = 0o600
LEGACY_SQUAD = ".squad"
LEDGER_DIR_NAMES = frozenset({".agent-swarm", LEGACY_SQUAD})
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_READ = os.O_RDONLY | _O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)  # a FIFO must not block the open

# What identifies a ledger. Every schema version so far has exactly these; indexes came and went. The
# store owns the schema and imports this module, so tests/test_ledger_files.py keeps the two in step.
LEDGER_DB = "ledger.db"
LEDGER_COLUMNS = (  # name, type, not null, primary key
    ("seq", "INTEGER", 0, 1),
    ("mission_id", "TEXT", 1, 0),
    ("event_type", "TEXT", 1, 0),
    ("role", "TEXT", 0, 0),
    ("timestamp", "TEXT", 1, 0),
    ("payload_json", "TEXT", 1, 0),
)
LEDGER_TRIGGERS = {
    f"events_no_{verb.lower()}": f"CREATE TRIGGER events_no_{verb.lower()} BEFORE {verb} ON events "
                                 "BEGIN SELECT RAISE(ABORT, 'events is append-only'); END"
    for verb in ("UPDATE", "DELETE")
}
_SQLITE_MAGIC = b"SQLite format 3\0"
_JOURNAL_MAGIC = bytes.fromhex("d9d505f920a163d7")
_MAX_DEPTH = 100  # each level holds a descriptor; a deeper tree is reported, not walked
_MISSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
# Top-level names asw (or its first layout, before per-mission directories) writes besides missions.
_OWNED_FILES = frozenset({LEDGER_DB, *(f"{LEDGER_DB}-{s}" for s in ("wal", "shm", "journal")),
                          "resume.md", "decisions.tsv", ".current.lock", ".asw-repo"})
_LEGACY_DIRS = frozenset({"briefs", "results"})
_LEGACY_NAMES = _LEGACY_DIRS | {"resume.md", "decisions.tsv"}
# Everything asw puts in a mission directory. Lock files and interrupted writes start with a dot.
_MISSION_NAMES = frozenset({"briefs", "results", "logs", "guards", "tmp", "spills",
                            "result.json", "resume.md", "decisions.tsv"})
_MISSION_DOTFILE = re.compile(
    r"\.(projections\.lock|worktree-[a-z0-9._-]+\.lock|(result\.json|resume\.md|decisions\.tsv)\.[a-z0-9_]{8}\.tmp)")
_CONTENT_CHECKED = frozenset({".gitignore", "current"})  # also common names for other people's files
_LEFTOVER = re.compile(r"\.(current|\.gitignore)\.[a-z0-9_]{8}\.tmp")  # from a killed write_private_text


def private_mkdir(path: Path | str) -> Path:
    """``mkdir -p`` that creates every missing component 0700 without changing existing dirs."""
    path = Path(path)
    missing: list[Path] = []
    for candidate in (path, *path.parents):
        if candidate.is_symlink():
            if not candidate.is_dir():
                raise ValueError(f"Refusing to traverse non-directory symlink: {candidate}")
            break
        if candidate.exists():
            if not candidate.is_dir():
                raise FileExistsError(f"Expected directory, found file: {candidate}")
            break
        missing.append(candidate)
    for directory in reversed(missing):
        try:
            directory.mkdir(mode=PRIVATE_DIR)
        except FileExistsError:
            if directory.is_symlink() or not directory.is_dir():
                raise ValueError(f"Refusing to use symlink or non-directory: {directory}")
        else:
            # Ensure exact 0o700 on newly created dirs even under restrictive umasks (e.g. 0o177).
            os.chmod(directory, PRIVATE_DIR, follow_symlinks=os.chmod not in os.supports_follow_symlinks)
    return path


def ledger_path(squad_dir: Path | str, mission_id: str, *parts: str) -> Path:
    """A mission's directory in the ledger, or a path under it. ``ValueError`` if any part of it is a symlink.

    The ledger directory itself may be a link the user made; nothing under it ever is one, and a checkout
    can contain a planted link that would send asw's files somewhere else.
    """
    path = Path(squad_dir)
    for part in (mission_id, *parts):
        path = path / part
        if path.is_symlink():
            raise ValueError(f"Refusing {path}: it is a symlink, and asw never creates one there")
    return path


def open_lock(path: Path | str) -> int:
    """Open a lock file, creating it 0600 whatever the umask. Never follows a link."""
    flags = os.O_RDWR | _O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, PRIVATE_FILE)
        created = True
    except FileExistsError:
        fd = os.open(path, flags)
        created = False
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"Lock must be a regular single-link file: {path}")
        if created and stat.S_IMODE(info.st_mode) != PRIVATE_FILE:
            os.fchmod(fd, PRIVATE_FILE)
    except BaseException:
        os.close(fd)
        raise
    return fd


def refuse_super_journal(fd: int, name: str) -> None:
    """``ValueError`` if a rollback journal names a super-journal, which SQLite deletes when it recovers.

    The name is an absolute path anywhere on the disk, so opening a database beside such a journal, or a copy
    of both, can delete any file of the user's. Only transactions over attached databases write one; asw has none.
    """
    size = os.fstat(fd).st_size
    if size >= 16 and os.pread(fd, 8, size - 8) == _JOURNAL_MAGIC:
        raise ValueError(f"Refusing {name}: it names another file for SQLite to delete, and asw never "
                         "writes such a journal. Do not open this database with SQLite")


def write_private_text(
    path: Path | str,
    text: str,
    *,
    mode: int = PRIVATE_FILE,
    fsync: bool = False,
) -> Path:
    """Atomically write ``text`` to an exclusive temp file with owner-only ``mode`` and replace ``path``."""
    if mode & 0o077:
        raise ValueError(f"Private file mode must not grant group or other permissions: {mode:04o}")
    target = Path(path)
    private_mkdir(target.parent)
    fd, temp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    temp_path = Path(temp_name)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            if fsync:
                os.fsync(handle.fileno())
        os.replace(temp_path, target)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    return target


def open_private_exclusive(path: Path | str, mode: int = PRIVATE_FILE) -> int:
    """Create a new private file exclusively without following symlinks; return its file descriptor."""
    if mode & 0o077:
        raise ValueError(f"Private file mode must not grant group or other permissions: {mode:04o}")
    target = Path(path)
    private_mkdir(target.parent)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW, mode)
    try:
        os.fchmod(fd, mode)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _tree_absent(path: Path) -> bool:
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False  # e.g. a non-searchable parent: cannot prove the tree is gone
    return False


def remove_tree(path: Path | str) -> bool:
    """Remove a directory tree; True only when it is gone afterwards (missing counts as gone)."""
    target = Path(path)
    if _tree_absent(target):
        return True
    try:
        shutil.rmtree(target)
    except OSError:
        pass  # report failure by checking whether anything is left below
    return _tree_absent(target)


# --- permission remediation -------------------------------------------------
#
# Every target is opened once and held: it is identified, re-checked against its path, and changed through
# that one descriptor, so swapping the directory (or a symlinked parent) cannot redirect a change.


@dataclass(frozen=True)
class _Ledger:
    """What identification proved: the database's identity (None without one) and its mission ids."""

    database: tuple[int, int] | None = None
    missions: frozenset[str] = frozenset()


@dataclass(frozen=True)
class _Target:
    label: str
    path: Path  # resolved, for the re-check only
    fd: int
    device: int
    ledger: _Ledger


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _refuse(reason: str) -> ValueError:
    return ValueError(f"Refusing permission remediation: {reason}")


def _entry_kind(info: os.stat_result) -> str:
    if stat.S_ISLNK(info.st_mode):
        return "symlink"
    if stat.S_ISDIR(info.st_mode):
        return "dir"
    if stat.S_ISREG(info.st_mode):
        return "hardlink" if info.st_nlink > 1 else "file"
    return "special"


def _open_regular(dir_fd: int, name: str) -> int | None:
    """Open a regular, single-link file for reading; None when absent, ``ValueError`` when it is anything else."""
    try:
        if (kind := _entry_kind(os.stat(name, dir_fd=dir_fd, follow_symlinks=False))) == "file":
            fd = os.open(name, _READ, dir_fd=dir_fd)
            if (kind := _entry_kind(os.fstat(fd))) == "file":
                return fd
            os.close(fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _refuse(f"cannot read {name} ({type(exc).__name__})") from exc
    raise _refuse(f"{name} is not a regular single-link file, so this is not a recognized ledger ({kind})")


def _copy_database(dir_fd: int, scratch: Path) -> tuple[int, int] | None:
    """Copy the database, its WAL and its journal into ``scratch``; its identity, or None if it changed meanwhile."""
    names = (LEDGER_DB, f"{LEDGER_DB}-wal", f"{LEDGER_DB}-journal")

    def stamp(fd: int) -> tuple[int, ...]:
        info = os.fstat(fd)
        return (*_identity(info), info.st_size, info.st_mtime_ns)

    before: dict[str, tuple[int, ...]] = {}
    for name in names:
        fd = _open_regular(dir_fd, name)
        if fd is None:
            continue
        with os.fdopen(fd, "rb") as source:
            before[name] = stamp(fd)
            if name.endswith("-journal"):
                refuse_super_journal(fd, name)
            if name == LEDGER_DB:
                if source.read(len(_SQLITE_MAGIC)) != _SQLITE_MAGIC:
                    raise _refuse("ledger.db is not a SQLite database, so this is not a recognized ledger")
                source.seek(0)
            with open(scratch / name, "wb") as out:
                shutil.copyfileobj(source, out, 1 << 20)
    after: dict[str, tuple[int, ...]] = {}
    for name in names:
        fd = _open_regular(dir_fd, name)
        if fd is not None:
            after[name] = stamp(fd)
            os.close(fd)
    return before[LEDGER_DB][:2] if before == after and LEDGER_DB in before else None


def _read_missions(database: Path) -> frozenset[str]:
    """The mission ids in a private copy whose schema is exactly the ledger's. Indexes are optional."""
    conn = sqlite3.connect(database)
    try:
        conn.text_factory = lambda raw: raw.decode("utf-8", "replace")
        conn.execute("PRAGMA trusted_schema=OFF")
        tables = conn.execute("SELECT type FROM sqlite_master WHERE name = 'events'").fetchall()
        columns = tuple((r[1], r[2], r[3], r[5]) for r in conn.execute("PRAGMA table_info(events)"))
        triggers = {name: " ".join(sql.split()) for name, sql in conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'events'")}
        if tables != [("table",)] or columns != LEDGER_COLUMNS or triggers != LEDGER_TRIGGERS:
            raise _refuse("ledger.db does not have the asw events schema, so this is not a recognized ledger")
        if conn.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise _refuse("ledger.db is corrupt, so this is not a recognized ledger")
        ids = {row[0] for row in conn.execute("SELECT DISTINCT mission_id FROM events")}
    except sqlite3.Error as exc:
        raise _refuse("ledger.db is not a readable SQLite database, so this is not a recognized ledger") from exc
    finally:
        conn.close()
    reserved = _OWNED_FILES | _LEGACY_DIRS | _CONTENT_CHECKED  # a forged id must not reclassify the ledger's own files
    return frozenset(i for i in ids if isinstance(i, str) and _MISSION_ID.fullmatch(i)
                     and i.casefold() not in reserved and not i.casefold().startswith(LEDGER_DB))


def _has_content(dir_fd: int, name: str, missions: frozenset[str] | None) -> bool:
    """Whether a ``.gitignore`` or ``current`` file holds what asw writes there."""
    fd = _open_regular(dir_fd, name)
    if fd is None:
        return False
    with os.fdopen(fd, "rb") as handle:
        text = handle.read(256).decode("utf-8", "replace")
    if name == ".gitignore":
        return text == "*\n"
    mission = text.strip()
    return bool(_MISSION_ID.fullmatch(mission)) and (missions is None or mission in missions)


def _identify(root_fd: int, dedicated: bool) -> _Ledger:
    """Prove that the open directory is a ledger, without writing to it, or raise ``ValueError``.

    SQLite only ever opens a private copy: opening the original could create ``-shm`` or checkpoint the WAL.
    """
    names = os.listdir(root_fd)
    if LEDGER_DB in names:
        for _ in range(20):  # a live ledger can commit or checkpoint between the copies
            with tempfile.TemporaryDirectory(prefix="asw-identify-") as scratch:
                database = _copy_database(root_fd, Path(scratch))
                if database is not None:
                    return _Ledger(database, _read_missions(Path(scratch) / LEDGER_DB))
        raise _refuse("ledger.db kept changing while it was read; stop its workers and retry")
    # No database: nothing proves the directory is asw's, whatever it is called or holds. A name and a
    # `current` file anyone could have written are not an identity, so it is never changed.
    raise _refuse("the target is not a recognized ledger directory (no ledger.db)")


def _protected_directories() -> set[tuple[int, int]]:
    """The identities of the home directory and everything above it, whatever path or case names them."""
    home = Path.home().resolve()
    found = set()
    for directory in (home, *home.parents):
        try:
            found.add(_identity(directory.stat()))
        except OSError:
            continue
    return found | {_identity(os.stat("/"))}


def _open_target(label: str, path: Path) -> _Target:
    """Open and identify one target. A symlinked parent is resolved once; the target itself may not be a link."""
    if path.is_symlink():
        raise _refuse("the target is a symlink")
    resolved = path.resolve()
    fd = os.open(resolved, _READ | _O_DIRECTORY)
    try:
        if _identity(os.fstat(fd)) in _protected_directories():
            raise _refuse("the target is the root directory, a home directory or an ancestor of one")
        try:
            os.stat(".git", dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise _refuse("the target is a git repository directory")
        return _Target(label, resolved, fd, os.fstat(fd).st_dev, _identify(fd, resolved.name in LEDGER_DIR_NAMES))
    except BaseException:
        os.close(fd)
        raise


def _roots_for(squad_dir: Path | str) -> list[tuple[str, Path]]:
    """The ledger directory and a ``.squad`` beside it, whatever that is; a link back to the ledger is not a second."""
    squad = Path(squad_dir)
    roots = [("ledger", squad)] if os.path.lexists(squad) else []
    legacy = (squad.parent.resolve() if squad.is_symlink() else squad.resolve().parent) / LEGACY_SQUAD
    if os.path.lexists(legacy):
        try:
            same = os.path.samefile(legacy, squad)
        except OSError:
            same = False
        if not same:
            roots.append(("legacy", legacy))
    return roots


def validate_remediation_scope(squad_dir: Path | str) -> Path:
    """Prove that ``squad_dir`` is a ledger directory; its resolved path. Raises ``ValueError``, changes nothing."""
    target = _open_target("ledger", Path(squad_dir))
    os.close(target.fd)
    return target.path


class _Walk:
    """Visits ledger-owned entries through descriptors, recording and optionally removing group/other bits.

    ``unresolved`` counts owned entries that stay exposed or could not be examined. Symlinks have no
    permissions of their own and unowned entries are not the ledger's, so neither counts.
    """

    def __init__(self, fix: bool) -> None:
        self.fix = fix
        self.scanned = self.unresolved = 0
        self.findings: list[dict[str, Any]] = []
        self.changed: list[dict[str, Any]] = []
        self.skipped: list[dict[str, Any]] = []
        self.failures: list[dict[str, Any]] = []

    def skip(self, label: str, rel: str, kind: str, *, unresolved: bool = False) -> None:
        self.skipped.append({"root": label, "path": rel, "kind": kind})
        self.unresolved += unresolved

    def fail(self, label: str, rel: str, error: str) -> None:
        self.failures.append({"root": label, "path": rel, "error": error})

    def root(self, target: _Target) -> None:
        try:
            names = sorted(os.listdir(target.fd))
        except OSError as exc:
            return self.fail(target.label, ".", type(exc).__name__)
        owned, shared = [], False
        for name in names:
            try:
                if self._owns(target, name):
                    owned.append(name)
                else:
                    shared = True
                    self.skip(target.label, name, "unowned")
            except FileNotFoundError:  # gone since it was listed
                continue
            except ValueError:  # it has the ledger's name, and its content does not settle whose it is
                shared = True
                self.skip(target.label, name, "ambiguous", unresolved=True)
            except OSError:
                shared = True
                self.skip(target.label, name, "unreadable", unresolved=True)
        # A custom-named directory that also holds other things is shared: its own mode is not the ledger's.
        if shared and target.path.name not in LEDGER_DIR_NAMES:
            self.skip(target.label, ".", "unowned")
        else:
            self.scanned += 1
            self._secure(target.fd, target.label, ".", "dir")
        for name in owned:
            self._entry(target, target.fd, name, name)

    def _owns(self, target: _Target, name: str) -> bool:
        kind = _entry_kind(os.stat(name, dir_fd=target.fd, follow_symlinks=False))
        dedicated = target.path.name in LEDGER_DIR_NAMES
        if not dedicated and name in _LEGACY_NAMES:
            return False  # ordinary names; the old layout that used them was always called .squad
        if name in target.ledger.missions and kind == "dir" and not dedicated:
            return self._is_mission(target.fd, name)
        if name in target.ledger.missions or name in _LEGACY_DIRS:
            return kind in ("dir", "symlink")
        if name in _CONTENT_CHECKED:
            missions = target.ledger.missions if target.ledger.database else None
            return kind in ("symlink", "hardlink") or kind == "file" and _has_content(target.fd, name, missions)
        return kind != "dir" and (name in _OWNED_FILES or bool(_LEFTOVER.fullmatch(name)))

    @staticmethod
    def _is_mission(root_fd: int, name: str) -> bool:
        """Whether a directory named like a mission holds nothing but what asw writes there."""
        fd = os.open(name, _READ | _O_DIRECTORY, dir_fd=root_fd)
        try:
            if all(n in _MISSION_NAMES or _MISSION_DOTFILE.fullmatch(n) for n in os.listdir(fd)):
                return True
        finally:
            os.close(fd)
        raise _refuse(f"{name} also holds files that are not asw's")

    def _entry(self, target: _Target, dir_fd: int, name: str, rel: str) -> None:
        label = target.label
        if rel.count("/") > _MAX_DEPTH:
            return self.fail(label, rel, "TooDeep")
        try:
            info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:  # a live ledger drops its sidecars and workers their temporary files
            return
        except OSError as exc:
            return self.fail(label, rel, type(exc).__name__)
        kind, exposed = _entry_kind(info), bool(info.st_mode & 0o077)
        if kind not in ("dir", "file"):
            return self.skip(label, rel, kind, unresolved=exposed and kind != "symlink")
        if rel == LEDGER_DB and _identity(info) != target.ledger.database:
            return self.skip(label, rel, "changed", unresolved=True)
        if kind == "dir" and info.st_dev != target.device:
            return self.skip(label, rel, "mount", unresolved=exposed)
        if kind == "file" and not exposed:
            self.scanned += 1
            return
        try:
            fd = os.open(name, _READ | (_O_DIRECTORY if kind == "dir" else 0), dir_fd=dir_fd)
        except FileNotFoundError:
            return
        except PermissionError:
            self.scanned += 1
            if exposed:
                self.findings.append(self._finding(label, rel, kind, info))
            return self.skip(label, rel, "unreadable", unresolved=True)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EMLINK, errno.ENXIO, errno.EOPNOTSUPP):
                return self.skip(label, rel, "changed", unresolved=True)
            return self.fail(label, rel, type(exc).__name__)
        try:
            now = os.fstat(fd)
            if _identity(now) != _identity(info) or _entry_kind(now) != kind:
                return self.skip(label, rel, "changed", unresolved=True)
            self.scanned += 1
            self._secure(fd, label, rel, kind)
            if kind == "dir":
                try:
                    names = sorted(os.listdir(fd))
                except OSError as exc:
                    return self.fail(label, rel, type(exc).__name__)
                for child in names:
                    self._entry(target, fd, child, f"{rel}/{child}")
        finally:
            os.close(fd)

    @staticmethod
    def _finding(label: str, rel: str, kind: str, info: os.stat_result) -> dict[str, Any]:
        return {"root": label, "path": rel, "kind": kind, "mode": f"{stat.S_IMODE(info.st_mode):04o}"}

    def _secure(self, fd: int, label: str, rel: str, kind: str) -> None:
        info = os.fstat(fd)
        if not info.st_mode & 0o077:
            return
        finding = self._finding(label, rel, kind, info)
        self.findings.append(finding)
        if not self.fix:
            return
        try:
            os.fchmod(fd, info.st_mode & 0o700)
            after = os.fstat(fd)
        except OSError as exc:
            return self.fail(label, rel, type(exc).__name__)
        if after.st_mode & 0o077:  # some filesystems accept chmod and ignore it
            return self.fail(label, rel, "PermissionsIgnored")
        self.changed.append({**finding, "mode_after": f"{stat.S_IMODE(after.st_mode):04o}"})

    @property
    def complete(self) -> bool:
        return not self.failures and not self.unresolved


def scan_permissions(squad_dir: Path | str) -> dict[str, Any]:
    """Ledger-owned entries under the ledger directory and a ``.squad`` beside it that group or others can reach.

    Reads only, and never raises for a directory it does not recognize: that is a failure in the report,
    ``complete`` is false and nothing in it is called insecure. ``findings`` is what ``fix_permissions``
    would change (plus unreadable entries it can only report): a relative path, a kind and a mode, never
    contents. ``skipped`` lists the rest by kind.
    """
    roots = _roots_for(squad_dir)
    walk = _Walk(fix=False)
    for label, path in roots:
        try:
            target = _open_target(label, path)
        except (OSError, ValueError) as exc:
            if path.is_symlink():
                walk.skip(label, ".", "symlink", unresolved=True)
            else:
                walk.fail(label, ".", "NotALedger" if isinstance(exc, ValueError) else type(exc).__name__)
            continue
        try:
            walk.root(target)
        finally:
            os.close(target.fd)
    kinds = [entry["kind"] for entry in walk.skipped]
    return {
        "ok": walk.complete and not walk.findings,
        "complete": walk.complete,
        "scanned": walk.scanned,
        "insecure": len(walk.findings),
        "symlinks_skipped": kinds.count("symlink"),
        "hardlinks_skipped": kinds.count("hardlink"),
        "skipped": walk.skipped,
        "failures": walk.failures,
        "legacy_squad_present": any(label == "legacy" for label, _ in roots),
        "findings": walk.findings,
    }


def fix_permissions(squad_dir: Path | str) -> dict[str, Any]:
    """Remove group and other bits from every ledger-owned entry. A second call changes nothing.

    The ledger directory and a ``.squad`` beside it must both be proven ledgers before either is changed,
    otherwise ``ValueError``. Owner bits stay; set-id and sticky bits go together with group/other bits and
    are not looked for on their own. ``ok`` (the same as ``complete``) is true only when no ledger-owned
    entry is left exposed or unexamined. Each change is independent, so an interrupted or concurrent run
    is finished by the next one. Do not call it in a process that has the ledger open: closing any
    descriptor of the database drops that process's SQLite locks.
    """
    targets: list[_Target] = []
    try:
        for label, path in _roots_for(squad_dir):
            try:
                targets.append(_open_target(label, path))
            except (OSError, ValueError) as exc:
                if label == "legacy":
                    raise ValueError(f"The {LEGACY_SQUAD} beside the ledger cannot be fixed, so nothing was "
                                     f"changed; move it away or repair it. {exc}") from exc
                raise
        for target in targets:
            try:
                same = _identity(target.path.lstat()) == _identity(os.fstat(target.fd))
            except OSError:
                same = False
            if not same:
                raise _refuse("a target directory changed while it was being checked")
        walk, remaining = _Walk(fix=True), _Walk(fix=False)
        for pass_ in (walk, remaining):
            for target in targets:
                pass_.root(target)
    finally:
        for target in targets:
            os.close(target.fd)
    ok = walk.complete and remaining.complete and not remaining.findings
    return {
        "ok": ok,
        "complete": ok,
        "changed": len(walk.changed),
        "entries": walk.changed,
        "skipped": walk.skipped,
        "failures": walk.failures or remaining.failures,
        "remaining": len(remaining.findings),
    }
