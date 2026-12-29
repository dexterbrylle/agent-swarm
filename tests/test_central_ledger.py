"""Tests for central ledger configuration (`ledger_root`) and `asw move-ledger`."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli
from asw.fsutil import PRIVATE_DIR, write_private_text
from asw.schema import EventType
from asw.store import DB_NAME, LedgerStore

NOW = "2026-12-29T00:00:00Z"


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "t@example.test"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-qm", "init"], check=True)
    return path.resolve()


def _write_user_config(xdg: Path, content: str) -> Path:
    cfg = xdg / "agent-swarm" / "config.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(content, encoding="utf-8")
    return cfg


def _run_asw(capsys, *argv: str) -> tuple[int, dict]:
    code = cli.main(list(argv))
    out = capsys.readouterr().out.strip()
    return code, json.loads(out) if out else {}


def _write_worktree_config(tmp_path: Path) -> Path:
    wt = tmp_path / "worktrees"
    wt.mkdir(parents=True, exist_ok=True)
    cfg = tmp_path / "agentswarm.toml"
    cfg.write_text(f'[runtime]\nworktree_root = {json.dumps(str(wt))}\n', encoding="utf-8")
    return cfg


def _git_exclude_path(repo: Path) -> Path:
    out = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--git-path", "info/exclude"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    p = Path(out)
    return p if p.is_absolute() else repo / p


def _git_status(repo: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def _start_mission(capsys, repo: Path, tmp_path: Path, mission_id: str = "m1", extra: tuple[str, ...] = ()) -> tuple[int, dict]:
    cfg = _write_worktree_config(tmp_path)
    return _run_asw(
        capsys, "start", f"Objective {mission_id}", "--done", "done",
        "--mission-id", mission_id, "--config", str(cfg), *extra,
    )


class TestCentralLedger:
    def test_isolation_overrides_xdg_config_home(self):
        xdg = Path(os.environ["XDG_CONFIG_HOME"])
        assert xdg.is_dir()
        assert xdg != Path.home() / ".config"
        assert cli.user_config_path() == xdg / "agent-swarm" / "config.toml"

    def test_no_config_or_no_key_keeps_default_behaviour(self, tmp_path, monkeypatch, capsys):
        xdg = tmp_path / "xdg"
        xdg.mkdir()
        monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
        repo = _init_repo(tmp_path / "repo")
        monkeypatch.chdir(repo)

        code, out = _start_mission(capsys, repo, tmp_path, "m1")
        assert code == 0 and out["ok"] is True
        squad = repo / ".agent-swarm"
        assert squad.is_dir() and not squad.is_symlink()

        # Config without ledger_root key also keeps default behaviour.
        _write_user_config(xdg, '[other]\nkey = "val"\n')
        repo2 = _init_repo(tmp_path / "repo2")
        monkeypatch.chdir(repo2)
        code, out = _start_mission(capsys, repo2, tmp_path / "wt2", "m2")
        assert code == 0 and out["ok"] is True
        assert (repo2 / ".agent-swarm").is_dir() and not (repo2 / ".agent-swarm").is_symlink()

    @pytest.mark.parametrize("content", ["not valid = [toml", 'ledger_root = "relative/path"\n', 'ledger_root = ""\n'])
    def test_bad_config_errors_instead_of_falling_back(self, tmp_path, monkeypatch, capsys, content):
        xdg = tmp_path / "xdg"
        _write_user_config(xdg, content)
        monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
        repo = _init_repo(tmp_path / "repo")
        monkeypatch.chdir(repo)

        code, out = _start_mission(capsys, repo, tmp_path, "m1")
        assert code != 0 and out["ok"] is False
        assert not os.path.lexists(repo / ".agent-swarm")

    def test_unsupported_filesystem_errors_creating_nothing(self, tmp_path, monkeypatch, capsys):
        xdg = tmp_path / "xdg"
        root = tmp_path / "ledgers"
        _write_user_config(xdg, f'ledger_root = {json.dumps(str(root))}\n')
        monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
        repo = _init_repo(tmp_path / "repo")
        monkeypatch.chdir(repo)

        def refuse(path, detector=None):
            raise ValueError(f"Network filesystem unsupported for SQLite WAL: nfs at {path}")

        monkeypatch.setattr(cli, "assert_local_filesystem", refuse)
        code, out = _start_mission(capsys, repo, tmp_path, "m1")
        assert code != 0 and out["ok"] is False
        assert "nfs" in out["message"]
        assert not root.exists()
        assert not os.path.lexists(repo / ".agent-swarm")

    def test_start_creates_central_0700_symlink_owner_and_git_exclude(self, tmp_path, monkeypatch, capsys):
        xdg = tmp_path / "xdg"
        root = tmp_path / "ledgers"
        _write_user_config(xdg, f'ledger_root = {json.dumps(str(root))}\n')
        monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
        repo = _init_repo(tmp_path / "myapp")
        monkeypatch.chdir(repo)

        code, out = _start_mission(capsys, repo, tmp_path, "m1")
        assert code == 0 and out["ok"] is True

        central = (root / "myapp").resolve()
        link = repo / ".agent-swarm"
        assert central.is_dir()
        assert stat.S_IMODE(central.stat().st_mode) == PRIVATE_DIR
        assert (central / cli.REPO_OWNER_FILE).read_text(encoding="utf-8").strip() == str(repo)
        assert link.is_symlink() and link.resolve() == central
        assert Path(out["squad_dir"]) == central
        assert Path(out["ledger"]) == central / DB_NAME

        exclude = _git_exclude_path(repo)
        assert exclude.read_text(encoding="utf-8").splitlines().count("/.agent-swarm") == 1
        assert _git_status(repo) == ""

        # Running start again does not duplicate exclude entry and uses the same central dir.
        code, out2 = _start_mission(capsys, repo, tmp_path, "m2")
        assert code == 0 and Path(out2["squad_dir"]) == central
        assert exclude.read_text(encoding="utf-8").splitlines().count("/.agent-swarm") == 1

        # Subsequent commands work through the symlink.
        code, st = _run_asw(capsys, "status", "--mission-id", "m1")
        assert code == 0 and st["mission_id"] == "m1"
        code, au = _run_asw(capsys, "audit", "--as-of", NOW)
        assert code == 0 and au["totals"]["missions"] == 2

        # store.py still refuses to create a new ledger through a symlink.
        other = tmp_path / "other"
        other.mkdir()
        planted = tmp_path / "planted"
        planted.symlink_to(other)
        with pytest.raises(ValueError, match="symlink"):
            LedgerStore.init(planted)
        assert list(other.iterdir()) == []

    def test_existing_real_squad_dir_keeps_using_it(self, tmp_path, monkeypatch, capsys):
        xdg = tmp_path / "xdg"
        root = tmp_path / "ledgers"
        _write_user_config(xdg, f'ledger_root = {json.dumps(str(root))}\n')
        monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
        repo = _init_repo(tmp_path / "repo")
        local_squad = repo / ".agent-swarm"
        LedgerStore.init(local_squad).append("old", EventType.MISSION_INIT)
        monkeypatch.chdir(repo)

        code, out = _start_mission(capsys, repo, tmp_path, "m1")
        assert code == 0 and out["ok"] is True
        assert local_squad.is_dir() and not local_squad.is_symlink()
        assert Path(out["squad_dir"]) == local_squad
        assert not root.exists()

    def test_same_repo_name_uses_hash_suffix_and_never_reuses_foreign_folder(self, tmp_path, monkeypatch, capsys):
        xdg = tmp_path / "xdg"
        root = tmp_path / "ledgers"
        _write_user_config(xdg, f'ledger_root = {json.dumps(str(root))}\n')
        monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))

        repo1 = _init_repo(tmp_path / "a" / "app")
        repo2 = _init_repo(tmp_path / "b" / "app")
        monkeypatch.chdir(repo1)
        code, out1 = _start_mission(capsys, repo1, tmp_path / "wt1", "m1")
        assert code == 0
        c1 = Path(out1["squad_dir"])
        assert c1 == (root / "app").resolve()

        monkeypatch.chdir(repo2)
        code, out2 = _start_mission(capsys, repo2, tmp_path / "wt2", "m2")
        assert code == 0
        c2 = Path(out2["squad_dir"])
        short2 = hashlib.sha256(str(repo2).encode("utf-8")).hexdigest()[:8]
        assert c2 == (root / f"app-{short2}").resolve()
        assert c1 != c2
        assert (c1 / cli.REPO_OWNER_FILE).read_text(encoding="utf-8").strip() == str(repo1)
        assert (c2 / cli.REPO_OWNER_FILE).read_text(encoding="utf-8").strip() == str(repo2)

        # Foreign folder without owner file must not be reused.
        root3 = tmp_path / "ledgers3"
        (root3 / "app").mkdir(parents=True)
        _write_user_config(xdg, f'ledger_root = {json.dumps(str(root3))}\n')
        repo3 = _init_repo(tmp_path / "c" / "app")
        monkeypatch.chdir(repo3)
        code, out3 = _start_mission(capsys, repo3, tmp_path / "wt3", "m3")
        assert code == 0
        short3 = hashlib.sha256(str(repo3).encode("utf-8")).hexdigest()[:8]
        assert Path(out3["squad_dir"]) == (root3 / f"app-{short3}").resolve()
        assert not (root3 / "app" / DB_NAME).exists()

    def test_missing_link_restores_owned_central_folder(self, tmp_path, monkeypatch, capsys):
        xdg = tmp_path / "xdg"
        root = tmp_path / "ledgers"
        _write_user_config(xdg, f'ledger_root = {json.dumps(str(root))}\n')
        monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
        repo = _init_repo(tmp_path / "proj")
        monkeypatch.chdir(repo)

        code, out1 = _start_mission(capsys, repo, tmp_path, "m1")
        assert code == 0
        central = Path(out1["squad_dir"])
        link = repo / ".agent-swarm"
        link.unlink()
        assert not os.path.lexists(link)

        code, out2 = _start_mission(capsys, repo, tmp_path, "m2")
        assert code == 0
        assert Path(out2["squad_dir"]) == central
        assert link.is_symlink() and link.resolve() == central
        code, au = _run_asw(capsys, "audit", "--as-of", NOW)
        assert code == 0 and au["totals"]["missions"] == 2

    def test_read_only_dry_run_and_explicit_squad_dir_create_and_link_nothing(self, tmp_path, monkeypatch, capsys):
        xdg = tmp_path / "xdg"
        root = tmp_path / "ledgers"
        _write_user_config(xdg, f'ledger_root = {json.dumps(str(root))}\n')
        monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
        repo = _init_repo(tmp_path / "repo")
        monkeypatch.chdir(repo)

        code = cli.agent_swarm_main(["--dry-run", "test objective"])
        capsys.readouterr()
        assert code == 0
        assert not root.exists() and not os.path.lexists(repo / ".agent-swarm")

        _run_asw(capsys, "doctor", "--home", str(tmp_path / "home"))
        assert not root.exists() and not os.path.lexists(repo / ".agent-swarm")

        _run_asw(capsys, "audit", "--as-of", NOW)
        assert not root.exists() and not os.path.lexists(repo / ".agent-swarm")

        cli.main(["watch", "--once"])
        capsys.readouterr()
        assert not root.exists() and not os.path.lexists(repo / ".agent-swarm")

        explicit = tmp_path / "explicit-squad"
        code, out = _start_mission(capsys, repo, tmp_path, "m1", extra=("--squad-dir", str(explicit)))
        assert code == 0 and Path(out["squad_dir"]) == explicit.resolve()
        assert not root.exists() and not os.path.lexists(repo / ".agent-swarm")


class TestMoveLedger:
    def _setup_repo_with_ledger(self, tmp_path: Path, monkeypatch, capsys, name: str = "proj") -> tuple[Path, Path]:
        xdg = tmp_path / "xdg"
        xdg.mkdir(exist_ok=True)
        monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
        repo = _init_repo(tmp_path / name)
        monkeypatch.chdir(repo)
        code, out = _start_mission(capsys, repo, tmp_path / f"wt-{name}", "m1")
        assert code == 0 and out["ok"] is True
        return repo, xdg

    def test_move_ledger_is_in_help(self, capsys):
        code = cli.main(["--help"])
        out = capsys.readouterr().out
        assert code == 0 and "move-ledger" in out

    def test_move_ledger_round_trip_wal_specials_metadata_and_parity(self, tmp_path, monkeypatch, capsys):
        repo, xdg = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys, "proj")
        cfg = _write_user_config(xdg, '[other]\nkeep = "yes"\n')
        squad = repo / ".agent-swarm"
        target_root = tmp_path / "central"

        # Add a regular file with custom mode/mtime, a hard link, a symlink, a socket, and a FIFO.
        mission_tmp = squad / "m1" / "tmp"
        mission_tmp.mkdir(parents=True, exist_ok=True)
        reg = mission_tmp / "data.txt"
        reg.write_bytes(b"hello-ledger-move\n")
        reg.chmod(0o640)
        fixed_mtime = 1700000000
        os.utime(reg, (fixed_mtime, fixed_mtime))
        hard = mission_tmp / "data-hard.txt"
        os.link(reg, hard)
        sym = mission_tmp / "link-outside"
        sym.symlink_to("/nonexistent/should/not/follow")
        fifo = mission_tmp / "pipe"
        os.mkfifo(fifo)
        # Put the Unix socket in mission_tmp using a relative path to stay under macOS AF_UNIX limit.
        sock_dir = Path(tempfile.mkdtemp(prefix="asw-s-"))
        sock_link_or_copy = mission_tmp / "sock"
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        prev_cwd = Path.cwd()
        try:
            os.chdir(mission_tmp)
            sock.bind("sock")
            os.chdir(prev_cwd)
            expect_sock = sock_link_or_copy.exists()
            assert expect_sock

            # Write an uncheckpointed event into WAL and keep a reader open so closing does not checkpoint it.
            wal_conn = sqlite3.connect(str(squad / DB_NAME), isolation_level=None)
            reader_conn = sqlite3.connect(str(squad / DB_NAME), isolation_level=None)
            try:
                wal_conn.execute("PRAGMA journal_mode=WAL")
                wal_conn.execute("PRAGMA wal_autocheckpoint=0")
                reader_conn.execute("BEGIN")
                reader_conn.execute("SELECT seq FROM events").fetchall()
                wal_conn.execute(
                    "INSERT INTO events (mission_id, event_type, role, timestamp, payload_json) "
                    "VALUES (?, ?, ?, ?, ?)",
                    ("m1", EventType.DECISION.value, "lead", NOW, json.dumps({"what": "wal-event"})),
                )
                wal_conn.close()
                assert (squad / f"{DB_NAME}-wal").exists()

                home = tmp_path / "home"
                home.mkdir()
                _, status_before = _run_asw(capsys, "status", "--mission-id", "m1")
                _, audit_before = _run_asw(capsys, "audit", "--as-of", NOW)
                doc_code_before, doctor_before = _run_asw(capsys, "doctor", "--home", str(home))
                watch_code_before = cli.main(["watch", "--once", "--mission-id", "m1"])
                watch_before = capsys.readouterr().out

                # Dry-run checks and reports skipped specials without changing anything or saving config.
                code, dry = _run_asw(capsys, "move-ledger", "--to", str(target_root), "--dry-run")
                assert code == 0 and dry["dry_run"] is True and dry["moved"] is False
                assert dry["ledger_root_saved"] is False
                assert not target_root.exists()
                assert not squad.is_symlink()
                assert "ledger_root" not in cfg.read_text(encoding="utf-8")
                dry_skipped = {(e["path"], e["kind"]) for e in dry["skipped"]}
                assert ("m1/tmp/pipe", "fifo") in dry_skipped
                assert ("m1/tmp/sock", "socket") in dry_skipped

                # Real move while uncheckpointed WAL frame is present.
                code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
            finally:
                reader_conn.close()
            assert code == 0 and out["ok"] is True and out["moved"] is True
            assert out["ledger_root_saved"] is True
            target = (target_root / "proj").resolve()
            backup = repo / ".agent-swarm.before-move"
            assert Path(out["target"]) == target
            assert Path(out["backup"]) == backup
            assert squad.is_symlink() and squad.resolve() == target
            assert backup.is_dir() and not backup.is_symlink()
            assert (target / cli.REPO_OWNER_FILE).read_text(encoding="utf-8").strip() == str(repo)

            # WAL event is present in the moved ledger.
            events = LedgerStore(squad).events("m1")
            assert any(e.payload.get("what") == "wal-event" for e in events)

            # Metadata, hard link, symlink preserved; socket & FIFO skipped and listed.
            moved_reg = target / "m1" / "tmp" / "data.txt"
            moved_hard = target / "m1" / "tmp" / "data-hard.txt"
            assert moved_reg.read_bytes() == b"hello-ledger-move\n"
            assert stat.S_IMODE(moved_reg.stat().st_mode) == 0o640
            assert int(moved_reg.stat().st_mtime) == fixed_mtime
            assert moved_reg.stat().st_ino == moved_hard.stat().st_ino
            moved_sym = target / "m1" / "tmp" / "link-outside"
            assert moved_sym.is_symlink() and os.readlink(moved_sym) == "/nonexistent/should/not/follow"
            assert not (target / "m1" / "tmp" / "pipe").exists()
            moved_skipped = {(e["path"], e["kind"]) for e in out["skipped"]}
            assert ("m1/tmp/pipe", "fifo") in moved_skipped
            assert not (target / "m1" / "tmp" / "sock").exists()
            assert ("m1/tmp/sock", "socket") in moved_skipped

            # Config updated preserving other keys.
            cfg_text = cfg.read_text(encoding="utf-8")
            assert '[other]\nkeep = "yes"\n' in cfg_text
            assert cli.read_ledger_root() == target_root.resolve()

            # Git stays clean with both /.agent-swarm and /.agent-swarm.before-move excluded.
            exclude_lines = _git_exclude_path(repo).read_text(encoding="utf-8").splitlines()
            assert "/.agent-swarm" in exclude_lines
            assert "/.agent-swarm.before-move" in exclude_lines
            assert _git_status(repo) == ""

            # Absolute path through old link still resolves.
            assert (repo / ".agent-swarm" / "m1" / "tmp" / "data.txt").read_bytes() == b"hello-ledger-move\n"

            # Parity across status, audit, doctor, watch --once.
            _, status_after = _run_asw(capsys, "status", "--mission-id", "m1")
            _, audit_after = _run_asw(capsys, "audit", "--as-of", NOW)
            doc_code_after, doctor_after = _run_asw(capsys, "doctor", "--home", str(home))
            watch_code_after = cli.main(["watch", "--once", "--mission-id", "m1"])
            watch_after = capsys.readouterr().out

            assert status_after == status_before
            assert audit_after == audit_before
            assert doc_code_after == doc_code_before
            assert doctor_after["ok"] == doctor_before["ok"]
            for key in ("insecure", "findings", "failures"):
                assert doctor_after["permissions"][key] == doctor_before["permissions"][key]
            # The only skipped entries that disappear are the socket and FIFO we intentionally skipped.
            before_non_special = [e for e in doctor_before["permissions"]["skipped"]
                                  if e["path"] not in ("m1/tmp/pipe", "m1/tmp/sock")]
            assert doctor_after["permissions"]["skipped"] == before_non_special
            assert watch_code_after == watch_code_before
            assert watch_after == watch_before
        finally:
            os.chdir(prev_cwd)
            sock.close()
            for child in sock_dir.iterdir():
                child.unlink()
            sock_dir.rmdir()

    def test_move_ledger_wal_without_shm_and_exact_doctor_parity(self, tmp_path, monkeypatch, capsys):
        repo, xdg = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys, "clean")
        cfg = _write_user_config(xdg, 'ledger_root = "/old/path"\n[other]\nkeep = true\n')
        squad = repo / ".agent-swarm"
        target_root = tmp_path / "central"

        # Leave an uncheckpointed -wal file with no -shm file beside it.
        wal_conn = sqlite3.connect(str(squad / DB_NAME), isolation_level=None)
        reader_conn = sqlite3.connect(str(squad / DB_NAME), isolation_level=None)
        try:
            wal_conn.execute("PRAGMA journal_mode=WAL")
            wal_conn.execute("PRAGMA wal_autocheckpoint=0")
            reader_conn.execute("BEGIN")
            reader_conn.execute("SELECT seq FROM events").fetchall()
            wal_conn.execute(
                "INSERT INTO events (mission_id, event_type, role, timestamp, payload_json) "
                "VALUES (?, ?, ?, ?, ?)",
                ("m1", EventType.DECISION.value, "lead", NOW, json.dumps({"what": "orphan-wal"})),
            )
            wal_conn.close()
            wal_bytes = (squad / f"{DB_NAME}-wal").read_bytes()
        finally:
            reader_conn.close()
        (squad / f"{DB_NAME}-wal").write_bytes(wal_bytes)
        (squad / f"{DB_NAME}-wal").chmod(0o600)
        (squad / f"{DB_NAME}-shm").unlink(missing_ok=True)
        assert (squad / f"{DB_NAME}-wal").exists() and not (squad / f"{DB_NAME}-shm").exists()

        home = tmp_path / "home"
        home.mkdir()
        doc_code_before, doctor_before = _run_asw(capsys, "doctor", "--home", str(home))
        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code == 0 and out["moved"] is True
        assert any(e.payload.get("what") == "orphan-wal" for e in LedgerStore(squad).events("m1"))

        doc_code_after, doctor_after = _run_asw(capsys, "doctor", "--home", str(home))
        assert doc_code_after == doc_code_before
        assert doctor_after["ok"] == doctor_before["ok"]
        for key in ("ok", "complete", "insecure", "findings", "skipped", "failures"):
            assert doctor_after["permissions"][key] == doctor_before["permissions"][key]
        # Existing top-level ledger_root replaced while keeping other tables.
        assert cli.read_ledger_root() == target_root.resolve()
        assert "[other]\nkeep = true\n" in cfg.read_text(encoding="utf-8")
        assert "/old/path" not in cfg.read_text(encoding="utf-8")

    @pytest.mark.parametrize("worker_event", [EventType.WORKER_SPAWNING, EventType.WORKER_RUNNING])
    def test_move_ledger_refuses_active_workers(self, tmp_path, monkeypatch, capsys, worker_event):
        repo, xdg = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys)
        store = LedgerStore(repo / ".agent-swarm")
        store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "t1"}, role="coder")
        if worker_event is EventType.WORKER_RUNNING:
            store.append("m1", EventType.WORKER_RUNNING, {"spawn_token": "t1"}, role="coder")
        target_root = tmp_path / "central"

        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code != 0 and out["ok"] is False
        assert not (repo / ".agent-swarm").is_symlink()
        assert not target_root.exists()
        assert not (xdg / "agent-swarm" / "config.toml").exists()

    def test_move_ledger_refuses_live_process(self, tmp_path, monkeypatch, capsys):
        repo, _ = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys)
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            store = LedgerStore(repo / ".agent-swarm")
            store.append("m1", EventType.WORKER_SPAWNING, {"spawn_token": "t1"}, role="coder")
            store.append("m1", EventType.WORKER_RUNNING, {"pid": proc.pid, "pgid": os.getpgid(proc.pid)}, role="coder")
            store.append(
                "m1",
                EventType.WORKER_COMPLETE,
                {
                    "pid": proc.pid,
                    "result": {
                        "role": "coder",
                        "status": "PASS",
                        "summary": "done",
                        "claims": [],
                        "artifacts": [],
                        "blocked_reason": None,
                    },
                },
                role="coder",
            )
            target_root = tmp_path / "central"

            code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
            assert code != 0 and out["ok"] is False
            assert "live pids" in out["message"]
            assert not (repo / ".agent-swarm").is_symlink()
            assert not target_root.exists()
        finally:
            proc.terminate()
            proc.wait(timeout=5)

    def test_move_ledger_refuses_lock_symlink_target_fs_and_space(self, tmp_path, monkeypatch, capsys):
        repo, xdg = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys)
        squad = repo / ".agent-swarm"
        target_root = tmp_path / "central"

        # 1. Held lock.
        lock_file = squad / ".current.lock"
        lock_file.touch()
        fd = os.open(lock_file, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
            assert code != 0 and "lock" in out["message"].lower()
            assert not target_root.exists()
        finally:
            os.close(fd)

        # 2. Target already exists (unowned directory).
        (target_root / "proj").mkdir(parents=True)
        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code != 0 and "already exists" in out["message"].lower()
        assert not squad.is_symlink()
        (target_root / "proj").rmdir()

        # 3. Unsupported filesystem.
        with patch.object(cli, "assert_local_filesystem", side_effect=ValueError("unsupported fs")):
            code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
            assert code != 0 and "unsupported fs" in out["message"]
            assert not squad.is_symlink()

        # 4. Low free space.
        Usage = namedtuple("Usage", ["total", "used", "free"])
        with patch.object(cli.shutil, "disk_usage", return_value=Usage(1000, 999, 1)):
            code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
            assert code != 0 and "space" in out["message"].lower()
            assert not squad.is_symlink()

        # 5. Config was never written by any refused attempt.
        assert not (xdg / "agent-swarm" / "config.toml").exists()

        # 6. Already a symlink.
        code, _ = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code == 0 and squad.is_symlink()
        code, out = _run_asw(capsys, "move-ledger", "--to", str(tmp_path / "central2"))
        assert code != 0 and "symlink" in out["message"].lower()

    def test_move_ledger_same_name_repos_avoid_collision(self, tmp_path, monkeypatch, capsys):
        xdg = tmp_path / "xdg"
        xdg.mkdir()
        monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
        root = tmp_path / "central"

        repo1 = _init_repo(tmp_path / "a" / "app")
        repo2 = _init_repo(tmp_path / "b" / "app")
        # Both repos start with local .agent-swarm before ledger_root is saved.
        monkeypatch.chdir(repo1)
        assert _start_mission(capsys, repo1, tmp_path / "wt1", "m1")[0] == 0
        monkeypatch.chdir(repo2)
        assert _start_mission(capsys, repo2, tmp_path / "wt2", "m2")[0] == 0

        monkeypatch.chdir(repo1)
        code, out1 = _run_asw(capsys, "move-ledger", "--to", str(root))
        assert code == 0
        assert Path(out1["target"]) == (root / "app").resolve()

        monkeypatch.chdir(repo2)
        code, out2 = _run_asw(capsys, "move-ledger")  # uses saved ledger_root
        assert code == 0
        short2 = hashlib.sha256(str(repo2).encode("utf-8")).hexdigest()[:8]
        assert Path(out2["target"]) == (root / f"app-{short2}").resolve()

    def test_move_ledger_rolls_back_on_symlink_failure(self, tmp_path, monkeypatch, capsys):
        repo, xdg = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys)
        target_root = tmp_path / "central"

        with patch.object(cli.os, "symlink", side_effect=OSError("symlink failed")):
            code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code != 0 and out["ok"] is False
        squad = repo / ".agent-swarm"
        assert squad.is_dir() and not squad.is_symlink()
        assert not os.path.lexists(repo / ".agent-swarm.before-move")
        assert not os.path.lexists(target_root / "proj")
        assert not (xdg / "agent-swarm" / "config.toml").exists()
        assert len(LedgerStore(squad).events("m1")) > 0

    def test_move_ledger_crash_recovery(self, tmp_path, monkeypatch, capsys):
        repo, xdg = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys)
        target_root = tmp_path / "central"
        squad = repo / ".agent-swarm"
        backup = repo / ".agent-swarm.before-move"
        target = target_root / "proj"

        # Case 1: crash after step 1 (target exists with matching owner, source still exists).
        target.mkdir(parents=True)
        write_private_text(target / cli.REPO_OWNER_FILE, str(repo) + "\n")
        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code != 0 and "interrupted" in out["message"].lower()
        assert not squad.is_symlink()

        # Case 2: crash after step 2 (target has valid ledger + owner, source missing, backup exists).
        squad.rename(backup)
        LedgerStore.init(target).append("m1", EventType.MISSION_INIT)
        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code == 0 and out["recovered"] is True and out["ledger_root_saved"] is True
        assert squad.is_symlink() and squad.resolve() == target.resolve()
        assert backup.is_dir()

        # Case 3: source missing, backup exists, no matching central target -> explain mv restore.
        squad.unlink()
        (target / cli.REPO_OWNER_FILE).unlink()
        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code != 0 and "mv " in out["message"]
        assert str(backup) in out["message"]
