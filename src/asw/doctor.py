"""Environment checks behind ``asw doctor`` and the ``asw install-skills`` linker."""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
from importlib import resources
from pathlib import Path
from typing import Any

from asw.policy import resolve_config, verify_allowed_prefixes

SKILL_NAME = "agent-swarm-skill"
# Unexpanded on purpose: HOME is read when a command runs, not at import.
DEFAULT_TARGETS = ("~/.claude/skills", "~/.codex/skills", "~/.gemini/config/skills", "~/.pi/agent/skills")
AGENT_CLIS = ("claude", "codex", "agy", "pi")
HERDR_CLIS = ("herdr", "herdr-core")
REQUIRED_CHECKS = ("agent_clis", "sqlite_wal", "config")


def _skill_source() -> Path:
    return Path(str(resources.files("asw") / "data" / "skills" / SKILL_NAME))


def _links_to(path: Path, source: Path) -> bool:
    # realpath, unlike Path.resolve before 3.13, does not raise on a symlink loop.
    return path.is_symlink() and os.path.realpath(path) == os.path.realpath(source)


def _check(name: str, ok: bool, detail: str) -> dict[str, Any]:
    return {"name": name, "ok": ok, "detail": detail}


def _sqlite_wal() -> dict[str, Any]:
    try:
        with tempfile.TemporaryDirectory(prefix=".asw-doctor-", dir=Path.cwd()) as scratch:
            conn = sqlite3.connect(Path(scratch) / "probe.db", isolation_level=None)
            try:
                mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
                conn.execute("CREATE TABLE probe (value INTEGER)")
                conn.execute("INSERT INTO probe VALUES (1)")
                row = conn.execute("SELECT value FROM probe").fetchone()
            finally:
                conn.close()
    except (OSError, sqlite3.Error) as exc:
        return _check("sqlite_wal", False, f"{type(exc).__name__}: {exc}")
    ok = mode.lower() == "wal" and row == (1,)
    return _check("sqlite_wal", ok, f"journal_mode={mode} under the current directory")


def _config(explicit: str | None) -> dict[str, Any]:
    try:
        verify_allowed_prefixes(resolve_config(Path.cwd(), Path(explicit) if explicit else None))
    except Exception as exc:  # any failure to load is the finding, not a crash
        return _check("config", False, f"{type(exc).__name__}: {exc}")
    return _check("config", True, "resolved and valid")


def _skills() -> dict[str, Any]:
    source = _skill_source()
    missing = [
        str(path) for path in (Path(target).expanduser() / SKILL_NAME for target in DEFAULT_TARGETS)
        if not _links_to(path, source)
    ]
    detail = f"not linked: {', '.join(missing)} (run `asw install-skills`)" if missing else f"linked to {source}"
    return _check("skills", not missing, detail)


def run_doctor(config_path: str | None = None) -> dict[str, Any]:
    """Every check; ``ok`` covers only the required ones."""
    found = {name: shutil.which(name) for name in (*AGENT_CLIS, *HERDR_CLIS)}
    checks = [
        _check(f"cli:{name}", path is not None, path or "not found on PATH")
        for name, path in found.items()
    ]
    agents = [name for name in AGENT_CLIS if found[name]]
    checks.append(_check("agent_clis", len(agents) >= 2,
                         f"found {len(agents)} of {len(AGENT_CLIS)} (need 2): {', '.join(agents) or 'none'}"))
    checks += [_sqlite_wal(), _config(config_path), _skills()]
    return {"ok": all(c["ok"] for c in checks if c["name"] in REQUIRED_CHECKS), "checks": checks}


def _link(target: Path, source: Path, dry_run: bool) -> str:
    path = target / SKILL_NAME
    if _links_to(path, source):
        return "unchanged"
    stale = path.is_symlink()  # tested before exists(), which is False for a dangling link
    if not stale and path.exists():
        return "blocked"
    if target.exists() and not target.is_dir():
        return "blocked"
    if dry_run:
        return "would-replace" if stale else "would-create"
    target.mkdir(parents=True, exist_ok=True)
    if stale:
        path.unlink()
    path.symlink_to(source, target_is_directory=True)
    return "replaced" if stale else "created"


def install_skills(targets: list[str] | None = None, *, dry_run: bool = False) -> dict[str, Any]:
    """Link the bundled skill into each target; a real file or directory is never replaced."""
    source = _skill_source()
    links = []
    for raw in targets or DEFAULT_TARGETS:
        target = Path(raw).expanduser()
        entry = {"target": str(target), "path": str(target / SKILL_NAME)}
        try:
            entry["action"] = _link(target, source, dry_run)
        except OSError as exc:  # one unwritable target must not hide the others
            entry.update(action="blocked", detail=f"{type(exc).__name__}: {exc}")
        links.append(entry)
    return {"ok": all(link["action"] != "blocked" for link in links), "links": links}
