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
from _signals import reset_signals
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
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], preexec_fn=reset_signals)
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
        squad = repo / ".agent-swarm"
        backup = repo / ".agent-swarm.before-move"
        target = target_root / "proj"

        with patch.object(cli.os, "symlink", side_effect=OSError("symlink failed")):
            code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code != 0 and out["ok"] is False
        msg = out["message"]
        assert "symlink failed" in msg
        assert "asw move-ledger --to ROOT" in msg
        assert str(backup) in msg and str(target) in msg
        assert not os.path.lexists(squad)
        assert backup.is_dir() and not backup.is_symlink()
        assert target.is_dir() and (target / DB_NAME).is_file()
        assert not (xdg / "agent-swarm" / "config.toml").exists()
        assert len(LedgerStore(target).events("m1")) > 0

        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code == 0 and out["recovered"] is True
        assert squad.is_symlink() and squad.resolve() == target.resolve()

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

        # Case 2: crash after step 2 (target has matching ledger + owner, source missing, backup exists).
        cli._copy_ledger_tree(squad, target, str(repo))
        squad.rename(backup)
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

    def test_move_ledger_blocks_concurrent_sqlite_writer_and_adds_trigger(self, tmp_path, monkeypatch, capsys):
        repo, _xdg = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys)
        target_root = tmp_path / "central"
        squad = repo / ".agent-swarm"
        backup = repo / ".agent-swarm.before-move"
        real_verify = cli._verify_ledger_copy
        writer_proc: list[subprocess.Popen[str]] = []

        def verify_with_waiting_writer(source, staging, regular_hashes, symlinks, *, src_conn=None):
            env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
            # Simulate an older asw / raw SQLite writer that does not take the project flock.
            writer_code = (
                "import sys; from asw.schema import EventType; from asw.store import LedgerStore; "
                f"LedgerStore({str(source)!r}).append('m1', EventType.DECISION, "
                "{'role': 'lead', 'what': 'late-race', 'why': 'should-be-blocked', 'evidence': '', 'result': 'aborted'})"
            )
            proc = subprocess.Popen(
                [sys.executable, "-c", writer_code],
                cwd=repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            writer_proc.append(proc)
            # Wait until the writer is blocked on SQLite's write lock held by move-ledger.
            time.sleep(0.4)
            assert proc.poll() is None, "second writer should still be waiting on BEGIN IMMEDIATE"
            return real_verify(source, staging, regular_hashes, symlinks, src_conn=src_conn)

        with patch.object(cli, "_verify_ledger_copy", side_effect=verify_with_waiting_writer):
            code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code == 0 and out["moved"] is True

        proc = writer_proc[0]
        stdout, stderr = proc.communicate(timeout=10)
        assert proc.returncode != 0
        assert cli.MOVED_TRIGGER_MSG in (stdout + stderr)

        target = Path(out["target"])
        tconn = sqlite3.connect(str(target / DB_NAME))
        try:
            target_triggers = [r[0] for r in tconn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")]
            target_whats = [json.loads(r[0]).get("what") for r in tconn.execute("SELECT payload_json FROM events")]
        finally:
            tconn.close()
        assert cli.MOVED_TRIGGER_NAME not in target_triggers
        assert "late-race" not in target_whats

        bconn = sqlite3.connect(str(backup / DB_NAME))
        try:
            backup_triggers = [r[0] for r in bconn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")]
            backup_whats = [json.loads(r[0]).get("what") for r in bconn.execute("SELECT payload_json FROM events")]
        finally:
            bconn.close()
        assert cli.MOVED_TRIGGER_NAME in backup_triggers
        assert "late-race" not in backup_whats

    def test_move_ledger_rollback_leaves_no_trigger(self, tmp_path, monkeypatch, capsys):
        repo, _xdg = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys)
        target_root = tmp_path / "central"
        squad = repo / ".agent-swarm"
        backup = repo / ".agent-swarm.before-move"
        with patch.object(cli.os, "symlink", side_effect=OSError("symlink boom")):
            code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code != 0 and "symlink boom" in out["message"]
        assert not os.path.lexists(squad)
        conn = sqlite3.connect(str(backup / DB_NAME))
        try:
            triggers = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")]
        finally:
            conn.close()
        assert cli.MOVED_TRIGGER_NAME in triggers
        with sqlite3.connect(str(backup / DB_NAME)) as bconn:
            with pytest.raises(sqlite3.IntegrityError, match=cli.MOVED_TRIGGER_MSG):
                bconn.execute(
                    "INSERT INTO events (mission_id, event_type, role, timestamp, payload_json) "
                    "VALUES ('m1', 'MISSION_PLAN', 'lead', '2026-01-01T00:00:00Z', '{}')"
                )

        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code == 0 and out["recovered"] is True
        code, _ = _run_asw(capsys, "decide", "--mission-id", "m1", "--role", "lead",
                           "--what", "after-recover", "--why", "ok", "--evidence", "", "--result", "ok")
        assert code == 0

    def test_move_ledger_recovery_verifies_integrity_and_parity(self, tmp_path, monkeypatch, capsys):
        repo, xdg = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys)
        target_root = tmp_path / "central"
        squad = repo / ".agent-swarm"
        backup = repo / ".agent-swarm.before-move"
        target = target_root / "proj"
        cfg = xdg / "agent-swarm" / "config.toml"

        squad.rename(backup)
        target.mkdir(parents=True)
        write_private_text(target / cli.REPO_OWNER_FILE, str(repo) + "\n")

        # Case A: corrupt central DB.
        (target / DB_NAME).write_bytes(b"not a valid sqlite database")
        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code != 0
        assert "nothing was changed" in out["message"].lower()
        assert not os.path.lexists(squad)
        assert not cfg.exists()

        # Case B: valid SQLite DB, but events differ from backup.
        (target / DB_NAME).unlink()
        LedgerStore.init(target).append("m1", EventType.MISSION_INIT)
        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code != 0
        assert "differ" in out["message"].lower()
        assert "nothing was changed" in out["message"].lower()
        assert not os.path.lexists(squad)
        assert not cfg.exists()

    def test_move_ledger_recovery_after_symlink_finishes_remaining_steps(self, tmp_path, monkeypatch, capsys):
        repo, xdg = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys)
        target_root = tmp_path / "central"
        squad = repo / ".agent-swarm"
        backup = repo / ".agent-swarm.before-move"
        target = target_root / "proj"

        # Simulate crash right after os.symlink (before git exclude and saving ledger_root).
        target.mkdir(parents=True)
        write_private_text(target / cli.REPO_OWNER_FILE, str(repo) + "\n")
        cli._backup_sqlite_db(squad, target / DB_NAME)
        squad.rename(backup)
        os.symlink(target.resolve(), squad)

        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root), "--dry-run")
        assert code == 0 and out["already_moved"] is True
        assert str(squad) in out["message"] and str(target.resolve()) in out["message"] and str(backup) in out["message"]
        assert "git exclude" in out["message"] and "ledger_root" in out["message"]

        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code == 0 and out["recovered"] is True and out["moved"] is False
        assert out["ledger_root_saved"] is True
        exclude_lines = _git_exclude_path(repo).read_text(encoding="utf-8").splitlines()
        assert "/.agent-swarm" in exclude_lines
        assert "/.agent-swarm.before-move" in exclude_lines
        assert cli.read_ledger_root() == target_root.resolve()

    def test_search_squad_dir_stops_at_before_move_outside_git(self, tmp_path, monkeypatch, capsys):
        xdg = tmp_path / "xdg"
        xdg.mkdir()
        monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
        parent = tmp_path / "parent"
        child = parent / "child"
        child.mkdir(parents=True)
        # Parent has a real ledger; child has only .agent-swarm.before-move (no .git anywhere).
        monkeypatch.chdir(parent)
        code, _ = _run_asw(capsys, "start", "Parent mission", "--done", "done")
        assert code == 0
        parent_events_before = LedgerStore(parent / ".agent-swarm").events(
            (parent / ".agent-swarm" / "current").read_text(encoding="utf-8").strip()
        )
        (child / ".agent-swarm.before-move").mkdir()
        monkeypatch.chdir(child)
        assert cli._search_squad_dir(None) == (None, (child / ".agent-swarm").resolve())
        code, out = _run_asw(capsys, "start", "Child mission", "--done", "done")
        assert code != 0 and "Incomplete move detected:" in out["message"]
        mission_id = (parent / ".agent-swarm" / "current").read_text(encoding="utf-8").strip()
        assert len(LedgerStore(parent / ".agent-swarm").events(mission_id)) == len(parent_events_before)
        target_root = tmp_path / "central"
        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code != 0 and str(child / ".agent-swarm") in out["message"]
        assert (parent / ".agent-swarm").is_dir() and not (parent / ".agent-swarm").is_symlink()

    def test_move_ledger_dry_run_after_completed_move_and_missing_metadata(self, tmp_path, monkeypatch, capsys):
        repo, xdg = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys)
        target_root = tmp_path / "central"
        squad = repo / ".agent-swarm"
        backup = repo / ".agent-swarm.before-move"
        target = (target_root / "proj").resolve()

        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code == 0 and out["moved"] is True

        # Completed move: dry-run exits 0, names source, target, backup, and reports nothing pending.
        for args in (("move-ledger", "--dry-run"), ("move-ledger", "--to", str(target_root), "--dry-run")):
            code, dry = _run_asw(capsys, *args)
            assert code == 0 and dry["already_moved"] is True and dry["pending"] == []
            assert "Incomplete move detected" not in dry["message"]
            assert "already moved" in dry["message"].lower()
            assert str(squad) in dry["message"] and str(target) in dry["message"] and str(backup) in dry["message"]

        # Only git exclude missing -> exits 0 and says rerun completes git exclude.
        exclude = _git_exclude_path(repo)
        saved_exclude = exclude.read_text(encoding="utf-8")
        exclude.write_text("", encoding="utf-8")
        code, dry = _run_asw(capsys, "move-ledger", "--dry-run")
        assert code == 0 and dry["pending"] == ["git exclude"]
        assert "git exclude" in dry["message"] and "complete" in dry["message"].lower()
        exclude.write_text(saved_exclude, encoding="utf-8")

        # Only saved ledger_root missing -> exits 0 and says rerun completes saved ledger_root.
        cfg = xdg / "agent-swarm" / "config.toml"
        cfg.unlink()
        code, dry = _run_asw(capsys, "move-ledger", "--to", str(target_root), "--dry-run")
        assert code == 0 and dry["pending"] == ["saved ledger_root"]
        assert "ledger_root" in dry["message"] and "complete" in dry["message"].lower()

    def test_dashboard_new_central_project_and_symlink_project(self, tmp_path, monkeypatch):
        import urllib.request
        from asw import web, web_actions, web_lead

        xdg = tmp_path / "xdg"
        xdg.mkdir()
        monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
        central = tmp_path / "central"
        central.mkdir()
        _write_user_config(xdg, f'ledger_root = "{central}"\n')

        repo = _init_repo(tmp_path / "newproj")
        wt_root = tmp_path / "worktrees"
        wt_root.mkdir()
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        stub_claude = bin_dir / "claude"
        stub_claude.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        stub_claude.chmod(0o755)
        monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
        (repo / "agentswarm.toml").write_text(
            f'[runtime]\nworktree_root = "{wt_root}"\n'
            '[verify]\nallowed_diff_prefixes = ["src/", "custom-dir/"]\n'
            '[harnesses]\nanthropic = "claude"\n'
            '[roles.scout]\nprovider_family = "anthropic"\nmodel = "test-model"\n'
            '[domains.codebase_readonly]\nread_only = true\ncapabilities = ["read", "search"]\n'
            '[domains.codebase_write]\nread_only = false\ncapabilities = ["read", "search", "write_owned_source"]\n',
            encoding="utf-8",
        )
        sub = repo / "src"
        sub.mkdir()
        monkeypatch.chdir(sub)

        parser = cli._build_parser()
        args = parser.parse_args(["watch", "--web"])
        cli._prepare(args)
        expected_central = (central / "newproj").resolve()
        expected_link = repo / ".agent-swarm"
        assert Path(args.squad_dir).resolve() == expected_central
        assert Path(args.project_dir).resolve() == repo
        assert Path(args.squad_link) == expected_link

        def _req(server, path, body=None):
            data = json.dumps(body).encode("utf-8") if body is not None else None
            headers = {"Authorization": f"Bearer {server.token}"}
            if body is not None:
                headers["Content-Type"] = "application/json"
                headers["Origin"] = server.origin
            req = urllib.request.Request(server.origin + path, data=data, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                return err.code, json.loads(err.read().decode("utf-8"))

        import threading
        with web.Dashboard(
            Path(args.squad_dir).absolute(), args.mission_id, args.interval,
            project=Path(args.project_dir), squad_link=Path(args.squad_link),
        ) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                status, setup = _req(server, "/api/setup")
                assert status == 200
                assert setup["project"] == "newproj"
                assert setup["is_git_repo"] is True
                assert "custom-dir/" in setup["default_allowed_prefixes"]

                # Run real `asw start`, then stop at `spawn` so we assert start created the central layout.
                real_run = web_actions._run
                recorded_cmds = []

                def intercept_spawn(argv, timeout=60):
                    recorded_cmds.append(list(argv))
                    if web_actions._cmd_label(argv) == "spawn":
                        raise ValueError("stop-after-start")
                    return real_run(argv, timeout=timeout)

                with patch.object(web_actions, "_run", side_effect=intercept_spawn):
                    status, body = _req(server, "/api/start", {
                        "objective": "first dashboard mission",
                        "done": "created central ledger",
                        "workers": [{"role": "scout", "task": "look", "profile": "scout", "provider": "anthropic", "write": False}],
                    })
                # start succeeded, spawn failed (intercepted), abort ran cleanly.
                assert status == 400 and "stop-after-start" in json.dumps(body)
                assert expected_central.is_dir() and not expected_central.is_symlink()
                assert stat.S_IMODE(expected_central.stat().st_mode) == PRIVATE_DIR
                assert (expected_central / cli.REPO_OWNER_FILE).read_text(encoding="utf-8").strip() == str(repo)
                assert expected_link.is_symlink() and expected_link.resolve() == expected_central
                assert "/.agent-swarm" in _git_exclude_path(repo).read_text(encoding="utf-8").splitlines()
                assert "--squad-dir" not in recorded_cmds[0]

                mission = recorded_cmds[0][recorded_cmds[0].index("--mission-id") + 1]
                events = LedgerStore(expected_central).events(mission)
                plan = next(e for e in events if e.event_type is EventType.MISSION_PLAN)
                assert plan.payload["defaults"]["base_repo"] == str(repo)
            finally:
                server.shutdown()
                thread.join(timeout=5)

        # Existing symlinked project and direct central folder both resolve to the repo.
        assert web_actions.project_dir(expected_link) == repo
        assert web_lead._project_dir(expected_link) == repo
        assert web_actions.project_dir(expected_central) == repo
        assert web_lead._project_dir(expected_central) == repo

        # Lead mode first start on a second new project also creates folder, owner file, and link.
        repo2 = _init_repo(tmp_path / "newlead")
        (repo2 / "agentswarm.toml").write_text(
            f'[runtime]\nworktree_root = "{wt_root}"\n[harnesses]\nanthropic = "claude"\n',
            encoding="utf-8",
        )
        central2 = (central / "newlead").resolve()
        link2 = repo2 / ".agent-swarm"
        lead_cmds = []
        real_run_lead = web_actions._run

        def lead_run_wrapper(argv, timeout=60):
            lead_cmds.append(list(argv))
            return real_run_lead(argv, timeout=timeout)

        with patch.object(web_actions, "_run", side_effect=lead_run_wrapper), \
             patch.object(web_actions, "start_filtered", side_effect=RuntimeError("stop-lead")):
            with pytest.raises(web_actions.ActionError, match="stop-lead"):
                web_actions.launch(
                    central2,
                    {"mode": "lead", "lead": "claude", "playbook": "investigate",
                     "objective": "lead mission", "done": "done", "checks": ["c1"]},
                    project=repo2, squad_link=link2,
                )
        assert "--squad-dir" not in lead_cmds[0]
        assert central2.is_dir()
        assert (central2 / cli.REPO_OWNER_FILE).read_text(encoding="utf-8").strip() == str(repo2)
        assert link2.is_symlink() and link2.resolve() == central2

    def test_move_ledger_commits_trigger_before_symlink(self, tmp_path, monkeypatch, capsys):
        repo, _xdg = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys)
        target_root = tmp_path / "central"
        squad = repo / ".agent-swarm"
        backup = repo / ".agent-swarm.before-move"
        trigger_seen_before_symlink: list[bool] = []

        def check_and_fail(src, dst):
            conn = sqlite3.connect(f"file:{backup / DB_NAME}?mode=ro", uri=True)
            try:
                triggers = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")]
            finally:
                conn.close()
            trigger_seen_before_symlink.append(cli.MOVED_TRIGGER_NAME in triggers)
            raise OSError("symlink boom")

        with patch.object(cli.os, "symlink", side_effect=check_and_fail):
            code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code != 0 and "symlink boom" in out["message"]
        assert trigger_seen_before_symlink == [True]
        # Forward-only: backup stays frozen with its trigger and target stays in place.
        assert not os.path.lexists(squad)
        assert backup.is_dir() and (target_root / "proj").is_dir()
        conn = sqlite3.connect(f"file:{backup / DB_NAME}?mode=ro", uri=True)
        try:
            triggers = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")]
        finally:
            conn.close()
        assert cli.MOVED_TRIGGER_NAME in triggers

    def test_move_ledger_recovery_locks_backup_adds_trigger_before_symlink_and_rolls_back(
        self, tmp_path, monkeypatch, capsys,
    ):
        repo, _xdg = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys)
        target_root = tmp_path / "central"
        squad = repo / ".agent-swarm"
        backup = repo / ".agent-swarm.before-move"
        target = target_root / "proj"
        target.mkdir(parents=True)
        cli._copy_ledger_tree(squad, target, str(repo))
        squad.rename(backup)

        # Verify write lock is held while comparing files.
        real_compare = cli._compare_tree_with_backup
        lock_blocked: list[bool] = []

        def check_lock(bak, tgt):
            probe = sqlite3.connect(str(bak / DB_NAME), timeout=0, isolation_level=None)
            try:
                try:
                    probe.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError:
                    lock_blocked.append(True)
                else:
                    probe.execute("ROLLBACK")
                    lock_blocked.append(False)
            finally:
                probe.close()
            return real_compare(bak, tgt)

        trigger_seen: list[bool] = []

        def check_trigger_and_fail(src, dst):
            conn = sqlite3.connect(f"file:{backup / DB_NAME}?mode=ro", uri=True)
            try:
                triggers = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")]
            finally:
                conn.close()
            trigger_seen.append(cli.MOVED_TRIGGER_NAME in triggers)
            raise OSError("symlink boom")

        with patch.object(cli, "_compare_tree_with_backup", side_effect=check_lock), \
             patch.object(cli.os, "symlink", side_effect=check_trigger_and_fail):
            code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code != 0 and "symlink boom" in out["message"]
        assert "asw move-ledger --to ROOT" in out["message"]
        assert lock_blocked == [True]
        assert trigger_seen == [True]
        # Forward-only: trigger stays committed on backup; rerunning finishes the link.
        conn = sqlite3.connect(f"file:{backup / DB_NAME}?mode=ro", uri=True)
        try:
            triggers = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")]
        finally:
            conn.close()
        assert cli.MOVED_TRIGGER_NAME in triggers
        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code == 0 and out["recovered"] is True
        assert squad.is_symlink() and squad.resolve() == target.resolve()

    def test_move_ledger_recovery_checks_file_hashes_and_symlinks(self, tmp_path, monkeypatch, capsys):
        repo, _xdg = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys)
        target_root = tmp_path / "central"
        squad = repo / ".agent-swarm"
        backup = repo / ".agent-swarm.before-move"
        target = target_root / "proj"

        briefs = squad / "m1" / "briefs"
        briefs.mkdir(parents=True, exist_ok=True)
        (briefs / "missing.md").write_text("missing")
        (briefs / "changed.md").write_text("original")
        os.symlink("target-a", briefs / "link")

        target.mkdir(parents=True)
        cli._copy_ledger_tree(squad, target, str(repo))
        (target / "m1" / "briefs" / "missing.md").unlink()
        (target / "m1" / "briefs" / "changed.md").write_text("tampered")
        (target / "m1" / "briefs" / "link").unlink()
        os.symlink("target-b", target / "m1" / "briefs" / "link")
        squad.rename(backup)

        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code != 0
        msg = out["message"]
        assert "nothing was changed" in msg.lower()
        assert "m1/briefs/missing.md" in msg
        assert "m1/briefs/changed.md" in msg
        assert "m1/briefs/link" in msg
        assert not os.path.lexists(squad)

    def test_spawn_guard_blocks_custom_named_before_move_backup(self, tmp_path, monkeypatch):
        from asw import spawn
        from asw.policy import WorkerPolicy
        from asw.store import BEFORE_MOVE_SUFFIX

        custom = tmp_path / "custom-ledger"
        store = LedgerStore.init(custom)
        store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
        work = tmp_path / "work"
        work.mkdir()
        captured: list[list[Path]] = []
        real_compile = spawn.compile_harness_guard

        def spy_compile(policy, guard_dir, *, blocked_roots, **kw):
            captured.append([Path(p) for p in blocked_roots])
            return real_compile(policy, guard_dir, blocked_roots=blocked_roots, **kw)

        monkeypatch.setattr(spawn, "compile_harness_guard", spy_compile)
        policy = WorkerPolicy(role="coder", domain="codebase_readonly", provider_family="anthropic",
                              harness="claude", model="m", read_only=True, allowed_tools=())
        record = spawn.spawn_worker(store, "m1", policy, "brief", work,
                                    command_override=[sys.executable, "-c", "pass"])
        spawn._CHILDREN[record.pid].wait(timeout=10)
        assert captured
        assert tmp_path / f"custom-ledger{BEFORE_MOVE_SUFFIX}" in captured[0]

    def test_move_ledger_refuses_live_or_unknown_lead(self, tmp_path, monkeypatch, capsys):
        from asw import web_lead
        from asw.spawn import GroupOwnership

        repo, _xdg = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys)
        target_root = tmp_path / "central"
        squad = repo / ".agent-swarm"
        lead_file = squad / "m1" / "lead.json"
        lead_file.parent.mkdir(parents=True, exist_ok=True)
        write_private_text(lead_file, json.dumps({"pid": 4242, "pgid": 4242, "pid_start": "t0"}))

        with patch.object(cli, "group_ownership", return_value=GroupOwnership.OWNED):
            code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code != 0 and "lead" in out["message"].lower()

        with patch.object(cli, "group_ownership", return_value=GroupOwnership.UNKNOWN):
            code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code != 0 and "unknown" in out["message"].lower()

        # Also check lead.json in a mission folder without events yet.
        lead_file.unlink()
        orphan = squad / "m-orphan" / "lead.json"
        orphan.parent.mkdir(parents=True, exist_ok=True)
        write_private_text(orphan, json.dumps({"pid": 5151, "pgid": 5151, "pid_start": "t1"}))
        with patch.object(cli, "group_ownership", return_value=GroupOwnership.OWNED):
            code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code != 0 and "m-orphan" in out["message"]

        # Confirm _read_lead_json was used and FOREIGN allows the move.
        with patch.object(web_lead, "_read_lead_json", wraps=web_lead._read_lead_json) as spy, \
             patch.object(cli, "group_ownership", return_value=GroupOwnership.FOREIGN):
            code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert spy.called
        assert code == 0 and out["moved"] is True

    def test_move_ledger_rechecks_liveness_after_begin_immediate(self, tmp_path, monkeypatch, capsys):
        repo, _xdg = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys)
        target_root = tmp_path / "central"
        squad = repo / ".agent-swarm"
        calls: list[bool] = []
        real_check = cli._check_no_live_workers

        def check_twice(src, *, src_conn=None):
            calls.append(src_conn is not None)
            if src_conn is not None:
                # Commit check ran inside BEGIN IMMEDIATE with src_conn.
                assert src_conn.in_transaction
                raise ValueError("late worker started")
            return real_check(src, src_conn=src_conn)

        with patch.object(cli, "_check_no_live_workers", side_effect=check_twice):
            code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code != 0 and "late worker started" in out["message"]
        assert calls == [False, True]
        assert squad.is_dir() and not squad.is_symlink()

    def test_move_ledger_recovery_drop_trigger_advice_and_prefix_link(self, tmp_path, monkeypatch, capsys):
        repo, _xdg = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys)
        target_root = tmp_path / "central"
        squad = repo / ".agent-swarm"
        backup = repo / ".agent-swarm.before-move"
        target = target_root / "proj"

        # Case 1: recovery refused (no matching central target) advises mv AND DROP TRIGGER.
        squad.rename(backup)
        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code != 0
        assert "mv " in out["message"]
        assert f"DROP TRIGGER IF EXISTS {cli.MOVED_TRIGGER_NAME}" in out["message"]

        # Case 2: backup rows are a strict prefix of central rows, and a file in backup changed on central.
        backup.rename(squad)
        (squad / "m1").mkdir(parents=True, exist_ok=True)
        (squad / "m1" / "notes.md").write_text("before")
        (squad / "m1" / "keep.md").write_text("must exist")
        target.mkdir(parents=True)
        cli._copy_ledger_tree(squad, target, str(repo))
        (target / "m1" / "notes.md").write_text("updated while central was used")
        LedgerStore(target).append("m1", EventType.MISSION_PLAN, {"defaults": {}})
        squad.rename(backup)

        # Missing backup file still refuses when central is ahead.
        (target / "m1" / "keep.md").unlink()
        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code != 0 and "m1/keep.md" in out["message"]
        assert "mv " not in out["message"]

        # With backup file present (even though notes.md changed), recovery links to central.
        (target / "m1" / "keep.md").write_text("must exist")
        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code == 0 and out["recovered"] is True and out["moved"] is False
        assert squad.is_symlink() and squad.resolve() == target.resolve()

    def test_move_ledger_rollback_unlinks_and_keeps_central_when_source_not_restored(
        self, tmp_path, monkeypatch, capsys,
    ):
        import argparse

        repo, _xdg = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys)
        target_root = tmp_path / "central"
        squad = repo / ".agent-swarm"
        target = target_root / "proj"

        # Simulate symlink creating the link on disk and then raising before flag assignment.
        real_symlink = os.symlink
        real_rename = os.rename

        def symlink_then_interrupt(src, dst):
            real_symlink(src, dst)
            raise KeyboardInterrupt("boom inside symlink")

        def fail_backup_restore(src, dst):
            if Path(src) == repo / ".agent-swarm.before-move" and Path(dst) == squad:
                raise OSError("restore failed")
            return real_rename(src, dst)

        with patch.object(cli.os, "symlink", side_effect=symlink_then_interrupt), \
             patch.object(cli.os, "rename", side_effect=fail_backup_restore):
            with pytest.raises(KeyboardInterrupt) as exc_info:
                cli.cmd_move_ledger(argparse.Namespace(
                    squad_dir=str(squad), squad_dir_explicit=False, to=str(target_root), dry_run=False,
                ))
        msg = str(exc_info.value)
        assert "boom inside symlink" in msg
        assert "asw move-ledger --to ROOT" in msg
        # Forward-only: the link to target is never removed, and backup/target remain intact.
        assert squad.is_symlink() and squad.resolve() == target.resolve()
        assert target.is_dir() and (target / DB_NAME).is_file()
        assert (repo / ".agent-swarm.before-move").is_dir()
        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code == 0 and out["recovered"] is True

    def test_start_refuses_when_before_move_exists_without_ledger(self, tmp_path, monkeypatch, capsys):
        repo, _xdg = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys)
        squad = repo / ".agent-swarm"
        backup = repo / ".agent-swarm.before-move"
        squad.rename(backup)

        code, out = _run_asw(capsys, "start", "New mission", "--done", "done")
        assert code != 0
        assert "asw move-ledger --to ROOT" in out["message"]
        assert not os.path.lexists(squad)

        # Also when ledger_root is configured and with explicit --squad-dir.
        target_root = tmp_path / "central"
        cli._write_ledger_root(cli.user_config_path(), target_root)
        code, out = _run_asw(capsys, "start", "New mission", "--done", "done")
        assert code != 0 and "asw move-ledger --to ROOT" in out["message"]
        assert not os.path.lexists(squad)
        assert not target_root.exists()

        code, out = _run_asw(capsys, "start", "--squad-dir", str(squad), "New mission", "--done", "done")
        assert code != 0 and "asw move-ledger --to ROOT" in out["message"]
        assert not os.path.lexists(squad)

    def test_start_refuses_when_symlink_target_has_no_ledger_beside_before_move(self, tmp_path, monkeypatch, capsys):
        repo, _xdg = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys)
        squad = repo / ".agent-swarm"
        backup = repo / ".agent-swarm.before-move"
        squad.rename(backup)

        # Case 1: symlink points to an existing empty directory with no ledger.db.
        empty_target = tmp_path / "empty-central"
        empty_target.mkdir()
        squad.symlink_to(empty_target)
        code, out = _run_asw(capsys, "start", "New mission", "--done", "done")
        assert code != 0
        assert "Incomplete move detected:" in out["message"]
        assert "asw move-ledger --to ROOT" in out["message"]
        assert not (empty_target / DB_NAME).exists()

        # Case 2: dangling symlink.
        squad.unlink()
        squad.symlink_to(tmp_path / "missing-central")
        code, out = _run_asw(capsys, "start", "New mission", "--done", "done")
        assert code != 0
        assert "Incomplete move detected:" in out["message"]
        assert "asw move-ledger --to ROOT" in out["message"]
        assert squad.is_symlink()

    def test_move_ledger_rechecks_liveness_directly_before_source_rename(self, tmp_path, monkeypatch, capsys):
        repo, _xdg = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys)
        target_root = tmp_path / "central"
        squad = repo / ".agent-swarm"
        backup = repo / ".agent-swarm.before-move"
        target = target_root / "proj"
        calls: list[str] = []
        real_check = cli._check_no_live_workers
        real_rename = os.rename

        def spy_check(src, *, src_conn=None):
            calls.append("check")
            if len(calls) == 3:
                raise ValueError("dashboard lead started during copy")
            return real_check(src, src_conn=src_conn)

        def spy_rename(src, dst):
            if Path(src) == squad and Path(dst) == backup:
                calls.append("rename_source")
            return real_rename(src, dst)

        with patch.object(cli, "_check_no_live_workers", side_effect=spy_check), \
             patch.object(cli.os, "rename", side_effect=spy_rename):
            code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code != 0 and "dashboard lead started during copy" in out["message"]
        assert calls == ["check", "check", "check"]
        assert squad.is_dir() and not squad.is_symlink()
        assert not os.path.lexists(backup)
        assert not os.path.lexists(target)

    def test_move_ledger_restore_advice_prefix_vs_diverged(self, tmp_path, monkeypatch, capsys):
        repo, _xdg = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys)
        target_root = tmp_path / "central"
        squad = repo / ".agent-swarm"
        backup = repo / ".agent-swarm.before-move"
        target = target_root / "proj"

        # Case 1: central is a strict prefix of backup -> rerun now finishes the move and keeps outdated copy.
        target.mkdir(parents=True)
        cli._copy_ledger_tree(squad, target, str(repo))
        LedgerStore(squad).append("m1", EventType.MISSION_PLAN, {"defaults": {"extra": "only-in-backup"}})
        squad.rename(backup)
        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code == 0 and out["recovered"] is True
        assert squad.is_symlink() and squad.resolve() == target.resolve()
        outdated = Path(out["outdated"])
        assert outdated.is_dir() and outdated.name == "proj.outdated"
        assert len(cli._read_snapshot_events(target)) == len(cli._read_snapshot_events(backup))

        # Case 2: diverged histories -> name both, say both hold events the other lacks, NO command.
        squad.unlink()
        LedgerStore(target).append("m1", EventType.MISSION_PLAN, {"defaults": {"extra": "only-in-central"}})
        # Ensure backup also has a distinct event after the common prefix.
        conn = sqlite3.connect(str(backup / DB_NAME), isolation_level=None)
        try:
            conn.execute(f"DROP TRIGGER IF EXISTS {cli.MOVED_TRIGGER_NAME}")
        finally:
            conn.close()
        LedgerStore(backup).append("m1", EventType.MISSION_PLAN, {"defaults": {"extra": "only-in-backup-2"}})
        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code != 0
        msg = out["message"]
        assert "both" in msg.lower() and "lacks" in msg.lower()
        assert str(target) in msg and str(backup) in msg
        assert "mv " not in msg and "sqlite3 " not in msg and "DROP TRIGGER" not in msg
        assert not os.path.lexists(squad)

        # Case 3: corrupt central DB -> NO restore command.
        (target / DB_NAME).write_bytes(b"corrupt")
        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code != 0
        assert "mv " not in out["message"] and "DROP TRIGGER" not in out["message"]

    def test_move_ledger_stray_folder(self, tmp_path, monkeypatch, capsys):
        repo, _xdg = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys)
        target_root = tmp_path / "central"
        squad = repo / ".agent-swarm"
        backup = repo / ".agent-swarm.before-move"
        target = target_root / "proj"

        target.mkdir(parents=True)
        cli._copy_ledger_tree(squad, target, str(repo))
        squad.rename(backup)
        # Late command recreates .agent-swarm without ledger.db.
        lock_file = squad / "m1" / ".projections.lock"
        lock_file.parent.mkdir(parents=True)
        lock_file.write_text("late\n", encoding="utf-8")

        # Commands that would create a ledger refuse with the same message as a missing link.
        code, out = _run_asw(capsys, "start", "New mission", "--done", "done")
        assert code != 0
        assert out["message"] == (
            f"Incomplete move detected: {squad} is missing and {backup} exists; "
            "rerun `asw move-ledger --to ROOT` instead of starting a new ledger"
        )
        assert not (squad / DB_NAME).exists()

        # dry-run refuses without moving the stray folder.
        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root), "--dry-run")
        assert code != 0 and "without --dry-run" in out["message"]
        assert squad.is_dir() and not squad.is_symlink()

        # Real rerun moves the stray folder to .agent-swarm.stray, names it, keeps contents, and recovers.
        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code == 0 and out["recovered"] is True
        stray1 = repo / ".agent-swarm.stray"
        assert Path(out["stray"]) == stray1
        assert stray1.is_dir() and (stray1 / "m1" / ".projections.lock").read_text(encoding="utf-8") == "late\n"
        assert squad.is_symlink() and squad.resolve() == target.resolve()

        # Second stray folder gets .agent-swarm.stray-2.
        squad.unlink()
        (squad / "m1" / ".projections.lock").parent.mkdir(parents=True)
        (squad / "m1" / ".projections.lock").write_text("late-2\n", encoding="utf-8")
        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code == 0 and out["recovered"] is True
        stray2 = repo / ".agent-swarm.stray-2"
        assert Path(out["stray"]) == stray2
        assert (stray1 / "m1" / ".projections.lock").read_text(encoding="utf-8") == "late\n"
        assert (stray2 / "m1" / ".projections.lock").read_text(encoding="utf-8") == "late-2\n"
        assert squad.is_symlink() and squad.resolve() == target.resolve()

        # If .agent-swarm DOES hold a ledger.db beside .before-move, refuse as today.
        squad.unlink()
        LedgerStore.init(squad).append("m2", EventType.MISSION_INIT)
        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code != 0 and "Backup path already exists" in out["message"]
        assert squad.is_dir() and not squad.is_symlink() and (squad / DB_NAME).is_file()

    def test_move_ledger_outdated_copy(self, tmp_path, monkeypatch, capsys):
        import shutil

        for sub in ("s2", "s2-ahead", "s3", "s3-link", "s3-mid"):
            (tmp_path / sub).mkdir()
        # State 2: source still in place, central copy is a strict prefix of source.
        repo, _xdg = self._setup_repo_with_ledger(tmp_path / "s2", monkeypatch, capsys)
        target_root = tmp_path / "s2" / "central"
        squad = repo / ".agent-swarm"
        backup = repo / ".agent-swarm.before-move"
        target = target_root / "proj"
        target.mkdir(parents=True)
        cli._copy_ledger_tree(squad, target, str(repo))
        old_count = len(cli._read_snapshot_events(target))
        LedgerStore(squad).append("m1", EventType.MISSION_PLAN, {"defaults": {"extra": "s2-new"}})
        new_count = len(cli._read_snapshot_events(squad))
        assert new_count == old_count + 1

        # Verify both paths call the shared _copy_verify_publish helper.
        called_helpers: list[str] = []
        real_cvp = cli._copy_verify_publish

        def spy_cvp(*a, **kw):
            called_helpers.append("cvp")
            return real_cvp(*a, **kw)

        with patch.object(cli, "_copy_verify_publish", side_effect=spy_cvp):
            code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code == 0 and out["moved"] is True
        assert called_helpers == ["cvp"]
        outdated1 = target_root / "proj.outdated"
        assert Path(out["outdated"]) == outdated1
        assert outdated1.is_dir() and len(cli._read_snapshot_events(outdated1)) == old_count
        assert len(cli._read_snapshot_events(target)) == new_count
        assert squad.is_symlink() and squad.resolve() == target.resolve()

        # State 2 negative: central holds an event source lacks -> refuse and change nothing.
        repo2, _xdg2 = self._setup_repo_with_ledger(tmp_path / "s2-ahead", monkeypatch, capsys)
        root2 = tmp_path / "s2-ahead" / "central"
        squad2, target2 = repo2 / ".agent-swarm", root2 / "proj"
        target2.mkdir(parents=True)
        cli._copy_ledger_tree(squad2, target2, str(repo2))
        LedgerStore(target2).append("m1", EventType.MISSION_PLAN, {"defaults": {"extra": "only-central"}})
        code, out = _run_asw(capsys, "move-ledger", "--to", str(root2))
        assert code != 0 and "event rows differ" in out["message"].lower()
        assert not (root2 / "proj.outdated").exists()
        assert squad2.is_dir() and not squad2.is_symlink()

        # State 3: source already renamed, central copy is a strict prefix of backup.
        repo3, _xdg3 = self._setup_repo_with_ledger(tmp_path / "s3", monkeypatch, capsys)
        root3 = tmp_path / "s3" / "central"
        squad3, backup3, target3 = repo3 / ".agent-swarm", repo3 / ".agent-swarm.before-move", root3 / "proj"
        target3.mkdir(parents=True)
        cli._copy_ledger_tree(squad3, target3, str(repo3))
        old3 = len(cli._read_snapshot_events(target3))
        LedgerStore(squad3).append("m1", EventType.MISSION_PLAN, {"defaults": {"extra": "s3-new"}})
        new3 = len(cli._read_snapshot_events(squad3))
        squad3.rename(backup3)

        # Verify write lock held during recopy AND trigger committed before symlink AND shared helper called.
        lock_blocked: list[bool] = []
        trigger_before_symlink: list[bool] = []
        real_symlink = os.symlink

        def spy_cvp3(src, tr, tgt, rk, conn, **kw):
            called_helpers.append("cvp3")
            probe = sqlite3.connect(str(backup3 / DB_NAME), timeout=0, isolation_level=None)
            try:
                try:
                    probe.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError:
                    lock_blocked.append(True)
                else:
                    probe.execute("ROLLBACK")
                    lock_blocked.append(False)
            finally:
                probe.close()
            return real_cvp(src, tr, tgt, rk, conn, **kw)

        def spy_symlink3(src, dst):
            conn = sqlite3.connect(f"file:{backup3 / DB_NAME}?mode=ro", uri=True)
            try:
                triggers = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")]
            finally:
                conn.close()
            trigger_before_symlink.append(cli.MOVED_TRIGGER_NAME in triggers)
            return real_symlink(src, dst)

        with patch.object(cli, "_copy_verify_publish", side_effect=spy_cvp3), \
             patch.object(cli.os, "symlink", side_effect=spy_symlink3):
            code, out = _run_asw(capsys, "move-ledger", "--to", str(root3))
        assert code == 0 and out["recovered"] is True
        assert called_helpers == ["cvp", "cvp3"]
        assert lock_blocked == [True]
        assert trigger_before_symlink == [True]
        outdated3 = root3 / "proj.outdated"
        assert Path(out["outdated"]) == outdated3
        assert outdated3.is_dir() and len(cli._read_snapshot_events(outdated3)) == old3
        assert len(cli._read_snapshot_events(target3)) == new3
        assert squad3.is_symlink() and squad3.resolve() == target3.resolve()

        # State 3 negative: symlink points to central copy -> refuse and change nothing.
        repo4, _xdg4 = self._setup_repo_with_ledger(tmp_path / "s3-link", monkeypatch, capsys)
        root4 = tmp_path / "s3-link" / "central"
        squad4, backup4, target4 = repo4 / ".agent-swarm", repo4 / ".agent-swarm.before-move", root4 / "proj"
        target4.mkdir(parents=True)
        cli._copy_ledger_tree(squad4, target4, str(repo4))
        LedgerStore(squad4).append("m1", EventType.MISSION_PLAN, {"defaults": {"extra": "s4-new"}})
        squad4.rename(backup4)
        os.symlink(target4.resolve(), squad4)
        with pytest.raises(ValueError, match="symlink"):
            cli._recover_interrupted_move(squad4, backup4, root4, False)
        assert not (root4 / "proj.outdated").exists()
        assert squad4.is_symlink() and squad4.resolve() == target4.resolve()

        # State 3 interrupted right after renaming target -> target.outdated (target missing): rerun finishes.
        repo5, _xdg5 = self._setup_repo_with_ledger(tmp_path / "s3-mid", monkeypatch, capsys)
        root5 = tmp_path / "s3-mid" / "central"
        squad5, backup5, target5 = repo5 / ".agent-swarm", repo5 / ".agent-swarm.before-move", root5 / "proj"
        outdated5 = root5 / "proj.outdated"
        outdated5.mkdir(parents=True)
        cli._copy_ledger_tree(squad5, outdated5, str(repo5))
        LedgerStore(squad5).append("m1", EventType.MISSION_PLAN, {"defaults": {"extra": "s5-new"}})
        new5 = len(cli._read_snapshot_events(squad5))
        squad5.rename(backup5)
        code, out = _run_asw(capsys, "move-ledger", "--to", str(root5))
        assert code == 0 and out["recovered"] is True
        assert Path(out["outdated"]) == outdated5 and outdated5.is_dir()
        assert squad5.is_symlink() and squad5.resolve() == target5.resolve()
        assert len(cli._read_snapshot_events(target5)) == new5

        # Naming collision: second outdated copy becomes proj.outdated-2.
        squad5.unlink()
        shutil.rmtree(target5)
        target5.mkdir()
        cli._copy_ledger_tree(outdated5, target5, str(repo5))
        code, out = _run_asw(capsys, "move-ledger", "--to", str(root5))
        assert code == 0 and out["recovered"] is True
        assert Path(out["outdated"]) == root5 / "proj.outdated-2"
        assert outdated5.is_dir() and (root5 / "proj.outdated-2").is_dir()

    def test_move_ledger_concurrent_recoveries_succeed(self, tmp_path, monkeypatch, capsys):
        repo, xdg = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys)
        target_root = tmp_path / "central"
        squad = repo / ".agent-swarm"
        backup = repo / ".agent-swarm.before-move"
        target = target_root / "proj"

        target.mkdir(parents=True)
        cli._copy_ledger_tree(squad, target, str(repo))
        squad.rename(backup)

        # EEXIST pointing to the right folder is success; unrelated path still fails without removal.
        real_symlink = os.symlink

        def race_symlink_right(src, dst):
            real_symlink(src, dst)
            raise FileExistsError("already exists")

        with patch.object(cli.os, "symlink", side_effect=race_symlink_right):
            code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code == 0 and out["recovered"] is True
        assert squad.is_symlink() and squad.resolve() == target.resolve()

        squad.unlink()
        (target_root / "other").mkdir()
        unrelated = target_root / "other"

        def race_symlink_wrong(src, dst):
            real_symlink(unrelated, dst)
            raise FileExistsError("already exists")

        with patch.object(cli.os, "symlink", side_effect=race_symlink_wrong):
            code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code != 0
        assert squad.is_symlink() and squad.resolve() == unrelated.resolve()

        # Two real recovery subprocesses racing at the same time must both succeed.
        squad.unlink()
        env = {
            **os.environ,
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
            "HOME": str(tmp_path / "home"),
            "XDG_CONFIG_HOME": str(xdg),
        }
        cmd = [sys.executable, "-m", "asw.cli", "move-ledger", "--to", str(target_root)]
        p1 = subprocess.Popen(cmd, cwd=repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        p2 = subprocess.Popen(cmd, cwd=repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        out1, err1 = p1.communicate(timeout=15)
        out2, err2 = p2.communicate(timeout=15)
        assert p1.returncode == 0, f"p1 failed: {out1} {err1}"
        assert p2.returncode == 0, f"p2 failed: {out2} {err2}"
        assert json.loads(out1)["recovered"] is True
        assert json.loads(out2)["recovered"] is True
        assert squad.is_symlink() and squad.resolve() == target.resolve()

    def test_move_ledger_every_step_kill_and_interrupt(self, tmp_path, monkeypatch, capsys):
        import argparse
        import shutil
        import signal

        # Single list of every FS/DB action performed by cmd_move_ledger.
        MOVE_STEPS = (
            "mkdtemp",
            "copy_tree",
            "rename_target",
            "rename_source",
            "add_trigger",
            "commit",
            "symlink",
            "git_exclude",
            "write_ledger_root",
        )
        POST_RENAME_STEPS = set(MOVE_STEPS[MOVE_STEPS.index("rename_source"):])

        # Build one template repo once to keep the entire test well under 30 seconds.
        tpl_root = tmp_path / "tpl"
        tpl_root.mkdir()
        tpl_repo, _tpl_xdg = self._setup_repo_with_ledger(tpl_root, monkeypatch, capsys)
        marker_rel = "m1/notes.md"
        marker_file = tpl_repo / ".agent-swarm" / marker_rel
        marker_file.parent.mkdir(parents=True, exist_ok=True)
        marker_file.write_text("must-survive\n", encoding="utf-8")
        expected_rows = cli._read_snapshot_events(tpl_repo / ".agent-swarm")
        assert len(expected_rows) >= 1

        src_pythonpath = str(Path(__file__).resolve().parents[1] / "src")
        child_script = (
            "import argparse, os, signal, sqlite3, tempfile\n"
            "from pathlib import Path\n"
            "from asw import cli\n"
            "step, repo_s, root_s = os.environ['STEP'], os.environ['REPO'], os.environ['ROOT']\n"
            "repo, root = Path(repo_s), Path(root_s)\n"
            "squad, backup, target = repo / '.agent-swarm', repo / '.agent-swarm.before-move', root / repo.name\n"
            "def boom():\n"
            "    os.kill(os.getpid(), signal.SIGKILL)\n"
            "if step == 'rename_stray':\n"
            "    orig = os.rename\n"
            "    def w(s, d):\n"
            "        res = orig(s, d)\n"
            "        if Path(s) == squad and Path(d).name.startswith(squad.name + '.stray'):\n"
            "            boom()\n"
            "        return res\n"
            "    cli.os.rename = w\n"
            "elif step == 'rename_outdated':\n"
            "    orig = os.rename\n"
            "    def w(s, d):\n"
            "        res = orig(s, d)\n"
            "        if Path(s) == target and Path(d).name.startswith(target.name + '.outdated'):\n"
            "            boom()\n"
            "        return res\n"
            "    cli.os.rename = w\n"
            "elif step == 'mkdtemp':\n"
            "    orig = tempfile.mkdtemp\n"
            "    def w_mk(*a, **kw):\n"
            "        res = orig(*a, **kw)\n"
            "        if kw.get('prefix', '').endswith('.move-'):\n"
            "            boom()\n"
            "        return res\n"
            "    tempfile.mkdtemp = w_mk\n"
            "elif step == 'copy_tree':\n"
            "    orig = cli._copy_ledger_tree\n"
            "    cli._copy_ledger_tree = lambda *a, **kw: (res := orig(*a, **kw), boom())[0]\n"
            "elif step == 'rename_target':\n"
            "    orig = os.rename\n"
            "    def w(s, d):\n"
            "        res = orig(s, d)\n"
            "        if Path(d) == target:\n"
            "            boom()\n"
            "        return res\n"
            "    cli.os.rename = w\n"
            "elif step == 'rename_source':\n"
            "    orig = os.rename\n"
            "    def w(s, d):\n"
            "        res = orig(s, d)\n"
            "        if Path(s) == squad and Path(d) == backup:\n"
            "            boom()\n"
            "        return res\n"
            "    cli.os.rename = w\n"
            "elif step == 'add_trigger':\n"
            "    orig = cli._add_moved_trigger\n"
            "    cli._add_moved_trigger = lambda *a, **kw: (res := orig(*a, **kw), boom())[0]\n"
            "elif step == 'commit':\n"
            "    orig_open = cli._open_database\n"
            "    class Proxy:\n"
            "        def __init__(self, c): self._c = c\n"
            "        def __getattr__(self, n): return getattr(self._c, n)\n"
            "        def execute(self, sql, *a, **kw):\n"
            "            res = self._c.execute(sql, *a, **kw)\n"
            "            if isinstance(sql, str) and sql.strip().upper() == 'COMMIT':\n"
            "                boom()\n"
            "            return res\n"
            "    cli._open_database = lambda *a, **kw: Proxy(orig_open(*a, **kw))\n"
            "elif step == 'symlink':\n"
            "    orig = os.symlink\n"
            "    cli.os.symlink = lambda *a, **kw: (res := orig(*a, **kw), boom())[0]\n"
            "elif step == 'git_exclude':\n"
            "    orig = cli._ensure_git_exclude\n"
            "    cli._ensure_git_exclude = lambda *a, **kw: (res := orig(*a, **kw), boom())[0]\n"
            "elif step == 'write_ledger_root':\n"
            "    orig = cli._write_ledger_root\n"
            "    cli._write_ledger_root = lambda *a, **kw: (res := orig(*a, **kw), boom())[0]\n"
            "cli.cmd_move_ledger(argparse.Namespace(\n"
            "    squad_dir=str(squad), squad_dir_explicit=False, to=str(root), dry_run=False,\n"
            "))\n"
        )

        def _check_invariants(
            repo: Path, target_root: Path, step: str, mode: str,
            *, want_rows: list[tuple] = expected_rows,
            expect_stray: bool = False,
            expect_outdated: bool = False,
        ) -> None:
            squad = repo / ".agent-swarm"
            backup = repo / ".agent-swarm.before-move"
            target = target_root / repo.name
            real_dirs = [p for p in (squad, backup, target) if p.is_dir() and not p.is_symlink()]
            assert real_dirs, f"{step}/{mode}: no real ledger directory left"
            complete = 0
            for d in real_dirs:
                if (d / DB_NAME).is_file() and (d / marker_rel).is_file():
                    if (d / marker_rel).read_text(encoding="utf-8") == "must-survive\n":
                        if cli._read_snapshot_events(d)[:len(want_rows)] == want_rows:
                            complete += 1
            assert complete >= 1, f"{step}/{mode}: no complete copy preserved"

            if expect_stray:
                assert (repo / ".agent-swarm.stray").is_dir(), f"{step}/{mode}: stray deleted"
            if expect_outdated:
                assert (target_root / f"{repo.name}.outdated").is_dir(), f"{step}/{mode}: outdated deleted"

            # At most one copy accepts an insert through the normal project path.
            accepting = 0
            if os.path.lexists(squad) and squad.is_dir() and (squad / DB_NAME).is_file():
                accepting = 1
            assert accepting <= 1
            if squad.is_symlink() and backup.is_dir():
                with sqlite3.connect(str(backup / DB_NAME)) as bconn:
                    with pytest.raises(sqlite3.IntegrityError, match=cli.MOVED_TRIGGER_MSG):
                        bconn.execute(
                            "INSERT INTO events (mission_id, event_type, role, timestamp, payload_json) "
                            "VALUES ('m1', 'MISSION_PLAN', 'lead', '2026-01-01T00:00:00Z', '{}')"
                        )

            # Running move-ledger again must end with a working ledger holding all original events and files.
            code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
            assert code == 0, f"{step}/{mode}: retry failed: {out}"
            assert squad.is_symlink() and squad.resolve() == target.resolve()
            assert (squad / marker_rel).read_text(encoding="utf-8") == "must-survive\n"
            assert cli._read_snapshot_events(squad)[:len(want_rows)] == want_rows
            if expect_stray:
                assert (repo / ".agent-swarm.stray").is_dir()
            if expect_outdated:
                assert (target_root / f"{repo.name}.outdated").is_dir()
            code, _ = _run_asw(
                capsys, "decide", "--mission-id", "m1", "--role", "lead",
                "--what", f"after-{step}-{mode}", "--why", "ok", "--evidence", "", "--result", "ok",
            )
            assert code == 0, f"{step}/{mode}: post-recovery insert failed"

        def _setup_case(name: str) -> tuple[Path, Path, Path, Path]:
            case_dir = tmp_path / name
            repo = case_dir / "proj"
            home = case_dir / "home"
            xdg = case_dir / "xdg"
            target_root = case_dir / "central"
            shutil.copytree(tpl_repo, repo, symlinks=True)
            home.mkdir()
            xdg.mkdir()
            monkeypatch.setenv("HOME", str(home))
            monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
            monkeypatch.chdir(repo)
            return repo, target_root, home, xdg

        def _run_interrupt_step(step: str, repo: Path, target_root: Path):
            squad = repo / ".agent-swarm"
            backup = repo / ".agent-swarm.before-move"
            target = target_root / repo.name

            def _raise(s: str = step) -> None:
                raise KeyboardInterrupt(f"interrupt after {s}")

            ns = argparse.Namespace(
                squad_dir=str(squad), squad_dir_explicit=False, to=str(target_root), dry_run=False,
            )
            with pytest.raises(KeyboardInterrupt) as exc_info:
                if step == "rename_stray":
                    real = os.rename
                    def w_st(s, d, _r=real, _b=_raise, _sq=squad):
                        res = _r(s, d)
                        if Path(s) == _sq and Path(d).name.startswith(_sq.name + ".stray"):
                            _b()
                        return res
                    with patch.object(cli.os, "rename", side_effect=w_st):
                        cli.cmd_move_ledger(ns)
                elif step == "rename_outdated":
                    real = os.rename
                    def w_od(s, d, _r=real, _b=_raise, _t=target):
                        res = _r(s, d)
                        if Path(s) == _t and Path(d).name.startswith(_t.name + ".outdated"):
                            _b()
                        return res
                    with patch.object(cli.os, "rename", side_effect=w_od):
                        cli.cmd_move_ledger(ns)
                elif step == "mkdtemp":
                    real = tempfile.mkdtemp
                    def w_mk(*a, _r=real, _b=_raise, **kw):
                        res = _r(*a, **kw)
                        if kw.get("prefix", "").endswith(".move-"):
                            _b()
                        return res
                    with patch.object(cli.tempfile, "mkdtemp", side_effect=w_mk):
                        cli.cmd_move_ledger(ns)
                elif step == "copy_tree":
                    real = cli._copy_ledger_tree
                    def w_cp(*a, _r=real, _b=_raise, **kw):
                        res = _r(*a, **kw); _b(); return res
                    with patch.object(cli, "_copy_ledger_tree", side_effect=w_cp):
                        cli.cmd_move_ledger(ns)
                elif step == "rename_target":
                    real = os.rename
                    def w_rt(s, d, _r=real, _b=_raise, _t=target):
                        res = _r(s, d)
                        if Path(d) == _t:
                            _b()
                        return res
                    with patch.object(cli.os, "rename", side_effect=w_rt):
                        cli.cmd_move_ledger(ns)
                elif step == "rename_source":
                    real = os.rename
                    def w_rs(s, d, _r=real, _b=_raise, _sq=squad, _bk=backup):
                        res = _r(s, d)
                        if Path(s) == _sq and Path(d) == _bk:
                            _b()
                        return res
                    with patch.object(cli.os, "rename", side_effect=w_rs):
                        cli.cmd_move_ledger(ns)
                elif step == "add_trigger":
                    real = cli._add_moved_trigger
                    def w_tr(*a, _r=real, _b=_raise, **kw):
                        res = _r(*a, **kw); _b(); return res
                    with patch.object(cli, "_add_moved_trigger", side_effect=w_tr):
                        cli.cmd_move_ledger(ns)
                elif step == "commit":
                    real_open = cli._open_database
                    class _Proxy:
                        def __init__(self, c): self._c = c
                        def __getattr__(self, n): return getattr(self._c, n)
                        def execute(self, sql, *a, _b=_raise, **kw):
                            res = self._c.execute(sql, *a, **kw)
                            if isinstance(sql, str) and sql.strip().upper() == "COMMIT":
                                _b()
                            return res
                    with patch.object(cli, "_open_database", side_effect=lambda *a, _r=real_open, **kw: _Proxy(_r(*a, **kw))):
                        cli.cmd_move_ledger(ns)
                elif step == "symlink":
                    real = os.symlink
                    def w_sl(*a, _r=real, _b=_raise, **kw):
                        res = _r(*a, **kw); _b(); return res
                    with patch.object(cli.os, "symlink", side_effect=w_sl):
                        cli.cmd_move_ledger(ns)
                elif step == "git_exclude":
                    real = cli._ensure_git_exclude
                    def w_ge(*a, _r=real, _b=_raise, **kw):
                        res = _r(*a, **kw); _b(); return res
                    with patch.object(cli, "_ensure_git_exclude", side_effect=w_ge):
                        cli.cmd_move_ledger(ns)
                elif step == "write_ledger_root":
                    real = cli._write_ledger_root
                    def w_wr(*a, _r=real, _b=_raise, **kw):
                        res = _r(*a, **kw); _b(); return res
                    with patch.object(cli, "_write_ledger_root", side_effect=w_wr):
                        cli.cmd_move_ledger(ns)
            return str(exc_info.value)

        # Pass 1: SIGKILL right after each action in a child process (first move).
        for step in MOVE_STEPS:
            repo, target_root, home, xdg = _setup_case(f"kill-{step}")
            env = {
                **os.environ,
                "PYTHONPATH": src_pythonpath,
                "HOME": str(home),
                "XDG_CONFIG_HOME": str(xdg),
                "STEP": step,
                "REPO": str(repo),
                "ROOT": str(target_root),
            }
            proc = subprocess.run([sys.executable, "-c", child_script], cwd=repo, env=env, timeout=10)
            assert proc.returncode == -signal.SIGKILL, f"{step}: expected SIGKILL, got {proc.returncode}"
            _check_invariants(repo, target_root, step, "kill")

        # Pass 2: KeyboardInterrupt right after each action in-process (first move).
        for step in MOVE_STEPS:
            repo, target_root, _home, _xdg = _setup_case(f"int-{step}")
            squad = repo / ".agent-swarm"
            backup = repo / ".agent-swarm.before-move"
            target = target_root / repo.name
            msg = _run_interrupt_step(step, repo, target_root)
            assert f"interrupt after {step}" in msg
            if step in POST_RENAME_STEPS:
                assert "asw move-ledger --to ROOT" in msg
            else:
                # Before source rename: source untouched, target not left behind.
                assert squad.is_dir() and not squad.is_symlink()
                assert not os.path.lexists(backup)
                assert not os.path.lexists(target)
            _check_invariants(repo, target_root, step, "interrupt")

        # Pass 3: New recovery paths (state 2 outdated, state 3 outdated + stray folder).
        STATE2_STEPS = ("rename_outdated", *MOVE_STEPS)
        STATE3_STRAY_STEPS = (
            "rename_stray", "rename_outdated", "mkdtemp", "copy_tree", "rename_target",
            "add_trigger", "commit", "symlink", "git_exclude", "write_ledger_root",
        )

        def _prepare_scenario(repo: Path, target_root: Path, scenario: str) -> list[tuple]:
            squad = repo / ".agent-swarm"
            backup = repo / ".agent-swarm.before-move"
            target = target_root / repo.name
            target.mkdir(parents=True)
            cli._copy_ledger_tree(squad, target, str(repo))
            LedgerStore(squad).append("m1", EventType.MISSION_PLAN, {"defaults": {"extra": scenario}})
            rows = cli._read_snapshot_events(squad)
            if scenario == "state3-stray":
                squad.rename(backup)
                lock = squad / "m1" / ".projections.lock"
                lock.parent.mkdir(parents=True)
                lock.write_text("late\n", encoding="utf-8")
            return rows

        for scenario, steps in (("state2", STATE2_STEPS), ("state3-stray", STATE3_STRAY_STEPS)):
            for mode in ("kill", "interrupt"):
                for step in steps:
                    repo, target_root, home, xdg = _setup_case(f"{scenario}-{mode}-{step}")
                    want_rows = _prepare_scenario(repo, target_root, scenario)
                    if mode == "kill":
                        env = {
                            **os.environ,
                            "PYTHONPATH": src_pythonpath,
                            "HOME": str(home),
                            "XDG_CONFIG_HOME": str(xdg),
                            "STEP": step,
                            "REPO": str(repo),
                            "ROOT": str(target_root),
                        }
                        proc = subprocess.run([sys.executable, "-c", child_script], cwd=repo, env=env, timeout=10)
                        assert proc.returncode == -signal.SIGKILL, f"{scenario}/{step}: expected SIGKILL, got {proc.returncode}"
                    else:
                        msg = _run_interrupt_step(step, repo, target_root)
                        assert f"interrupt after {step}" in msg
                    expect_stray = scenario == "state3-stray"
                    expect_outdated = steps.index(step) >= steps.index("rename_outdated")
                    _check_invariants(
                        repo, target_root, f"{scenario}-{step}", mode,
                        want_rows=want_rows, expect_stray=expect_stray, expect_outdated=expect_outdated,
                    )

    def _subprocess_env(self, tmp_path: Path, xdg: Path) -> dict[str, str]:
        return {
            **os.environ,
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
            "HOME": str(tmp_path / "home"),
            "XDG_CONFIG_HOME": str(xdg),
        }

    def test_move_lock_waits_for_move_and_times_out_naming_move(self, tmp_path, monkeypatch, capsys):
        repo, xdg = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys)
        target_root = tmp_path / "central"
        env = self._subprocess_env(tmp_path, xdg)

        # Hold LOCK_EX on the repo directory in a child process to simulate a running move-ledger.
        dir_fd = os.open(repo, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            fcntl.flock(dir_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            before = set(repo.iterdir())

            # Command times out waiting for the running move (with shortened wait) and names move-ledger.
            timeout_script = (
                "import sys; from asw import cli; "
                "cli._COMMAND_LOCK_WAIT_S = 0.2; "
                "raise SystemExit(cli.main(['status']))"
            )
            t0 = time.monotonic()
            proc = subprocess.run(
                [sys.executable, "-c", timeout_script],
                cwd=repo, env=env, capture_output=True, text=True, timeout=3,
            )
            elapsed = time.monotonic() - t0
            assert proc.returncode != 0
            msg = json.loads(proc.stdout)["message"]
            assert "move-ledger" in msg
            assert 0.15 <= elapsed < 2.5

            # Command waits for move lock to release, then re-looks for the ledger and succeeds.
            wait_script = (
                "import sys; from asw import cli; "
                "cli._COMMAND_LOCK_WAIT_S = 2.0; "
                "raise SystemExit(cli.main(['status']))"
            )
            waiter = subprocess.Popen(
                [sys.executable, "-c", wait_script],
                cwd=repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            time.sleep(0.25)
            assert waiter.poll() is None, "status did not wait for the exclusive move lock"
            # No lock file was created in the repository folder.
            assert set(repo.iterdir()) == before

            # Simulate move publishing central target and linking .agent-swarm before releasing lock.
            central = target_root / "proj"
            central.mkdir(parents=True)
            cli._copy_ledger_tree(repo / ".agent-swarm", central, str(repo))
            (repo / ".agent-swarm").rename(repo / ".agent-swarm.before-move")
            os.symlink(central.resolve(), repo / ".agent-swarm")
            os.close(dir_fd)
            dir_fd = -1

            out, err = waiter.communicate(timeout=3)
            assert waiter.returncode == 0, f"waiter failed: {out} {err}"
            data = json.loads(out)
            assert data["mission_id"] == "m1"
        finally:
            if dir_fd >= 0:
                os.close(dir_fd)

    def test_move_lock_refuses_while_command_runs_and_dry_run_shared(self, tmp_path, monkeypatch, capsys):
        repo, xdg = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys)
        target_root = tmp_path / "central"
        env = self._subprocess_env(tmp_path, xdg)

        # Start a real long-running `asw watch --no-render-tui` holding LOCK_SH.
        holder = subprocess.Popen(
            [sys.executable, "-m", "asw.cli", "watch", "--no-render-tui", "--interval", "5"],
            cwd=repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            # Wait until holder has actually acquired LOCK_SH (LOCK_EX|LOCK_NB fails with BlockingIOError).
            fd = os.open(repo, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        break
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    time.sleep(0.02)
                else:
                    raise AssertionError("asw watch did not acquire shared lock on repo directory")
            finally:
                os.close(fd)

            # Real `asw move-ledger` waits briefly, refuses, changes nothing, and names dashboard/watcher.
            move_script = (
                "from asw import cli; "
                "cli._MOVE_LOCK_WAIT_S = 0.2; "
                f"raise SystemExit(cli.main(['move-ledger', '--to', {str(target_root)!r}]))"
            )
            t0 = time.monotonic()
            proc = subprocess.run(
                [sys.executable, "-c", move_script],
                cwd=repo, env=env, capture_output=True, text=True, timeout=3,
            )
            elapsed = time.monotonic() - t0
            assert proc.returncode != 0
            msg = json.loads(proc.stdout)["message"].lower()
            assert "dashboard" in msg and "watcher" in msg and "running asw" in msg
            assert 0.15 <= elapsed < 2.5
            assert not (repo / ".agent-swarm").is_symlink()
            assert not (repo / ".agent-swarm.before-move").exists()
            assert not target_root.exists()

            # `asw move-ledger --dry-run` needs only LOCK_SH, so it succeeds while watch runs.
            dry_proc = subprocess.run(
                [sys.executable, "-m", "asw.cli", "move-ledger", "--to", str(target_root), "--dry-run"],
                cwd=repo, env=env, capture_output=True, text=True, timeout=3,
            )
            assert dry_proc.returncode == 0, f"dry-run failed: {dry_proc.stdout} {dry_proc.stderr}"
            assert json.loads(dry_proc.stdout)["dry_run"] is True
        finally:
            holder.kill()
            holder.wait(timeout=3)

        # While LOCK_EX is held, `--dry-run` waits and refuses.
        fd = os.open(repo, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            dry_blocked = (
                "from asw import cli; "
                "cli._COMMAND_LOCK_WAIT_S = 0.2; "
                f"raise SystemExit(cli.main(['move-ledger', '--to', {str(target_root)!r}, '--dry-run']))"
            )
            proc = subprocess.run(
                [sys.executable, "-c", dry_blocked],
                cwd=repo, env=env, capture_output=True, text=True, timeout=3,
            )
            assert proc.returncode != 0
            assert "move-ledger" in json.loads(proc.stdout)["message"]
        finally:
            os.close(fd)

    def test_move_lock_releases_on_kill_and_not_inherited(self, tmp_path, monkeypatch, capsys):
        import signal

        repo, xdg = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys)
        target_root = tmp_path / "central"
        env = self._subprocess_env(tmp_path, xdg)
        grandchild_pid_file = tmp_path / "grandchild.pid"

        # Simulate a command holding the project lock that spawns a long-lived child (worker/dashboard).
        parent_script = (
            "import subprocess, sys, time\n"
            "from pathlib import Path\n"
            "from asw import cli\n"
            f"pid_file = Path({str(grandchild_pid_file)!r})\n"
            "def hold(args):\n"
            "    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],\n"
            "        start_new_session=True)\n"
            "    pid_file.write_text(str(child.pid))\n"
            "    print('READY', flush=True)\n"
            "    time.sleep(30)\n"
            "    return 0\n"
            "orig_bp = cli._build_parser\n"
            "def patched_bp():\n"
            "    pa = orig_bp()\n"
            "    pa._subparsers._group_actions[0].choices['status'].set_defaults(handler=hold)\n"
            "    return pa\n"
            "cli._build_parser = patched_bp\n"
            "raise SystemExit(cli.main(['status']))\n"
        )
        parent = subprocess.Popen(
            [sys.executable, "-c", parent_script],
            cwd=repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        grandchild_pid: int | None = None
        try:
            ready = parent.stdout.readline().strip()
            assert ready == "READY", f"parent failed: {parent.stderr.read()}"
            grandchild_pid = int(grandchild_pid_file.read_text().strip())

            # Kill the command; its lock must release even while the spawned child keeps running.
            parent.send_signal(signal.SIGKILL)
            parent.wait(timeout=3)
            # Confirm grandchild is still alive.
            os.kill(grandchild_pid, 0)

            move_script = (
                "from asw import cli; "
                "cli._MOVE_LOCK_WAIT_S = 0.5; "
                f"raise SystemExit(cli.main(['move-ledger', '--to', {str(target_root)!r}]))"
            )
            proc = subprocess.run(
                [sys.executable, "-c", move_script],
                cwd=repo, env=env, capture_output=True, text=True, timeout=3,
            )
            assert proc.returncode == 0, f"move failed after SIGKILL: {proc.stdout} {proc.stderr}"
            assert json.loads(proc.stdout)["moved"] is True
        finally:
            if parent.poll() is None:
                parent.kill()
                parent.wait(timeout=3)
            if grandchild_pid is not None:
                try:
                    os.kill(grandchild_pid, signal.SIGKILL)
                except OSError:
                    pass

    def test_move_lock_unlockable_folder_and_central_owner(self, tmp_path, monkeypatch, capsys):
        import errno

        repo, xdg = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys)
        target_root = tmp_path / "central"

        # Unsupported flock (e.g. read-only/network media): read-only status succeeds; move-ledger refuses.
        real_flock = fcntl.flock

        def no_flock(fd, op):
            raise OSError(errno.EOPNOTSUPP, "Operation not supported")

        monkeypatch.setattr(cli.fcntl, "flock", no_flock)
        code, out = _run_asw(capsys, "status")
        assert code == 0 and out["mission_id"] == "m1"

        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code != 0 and "cannot lock" in out["message"].lower()
        assert not target_root.exists()

        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root), "--dry-run")
        assert code != 0 and "cannot lock" in out["message"].lower()
        monkeypatch.setattr(cli.fcntl, "flock", real_flock)

        # Central `--squad-dir` locks the owning project folder (not ledger_root).
        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code == 0 and out["moved"] is True
        central = (target_root / "proj").resolve()
        parser = cli._build_parser()
        args = parser.parse_args(["watch", "--web", "--squad-dir", str(central)])
        assert cli._ledger_lock_dir(args) == repo.resolve()

    def test_move_rerun_case2_hashed_folder(self, tmp_path, monkeypatch, capsys):
        xdg = tmp_path / "xdg"
        xdg.mkdir()
        monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
        root = tmp_path / "central"

        repo1 = _init_repo(tmp_path / "a" / "app")
        repo2 = _init_repo(tmp_path / "b" / "app")

        # Start both missions before ledger_root is saved so both have local .agent-swarm folders.
        monkeypatch.chdir(repo1)
        code, out = _start_mission(capsys, repo1, tmp_path / "wt1", "m1")
        assert code == 0
        monkeypatch.chdir(repo2)
        code, out = _start_mission(capsys, repo2, tmp_path / "wt2", "m2")
        assert code == 0

        monkeypatch.chdir(repo1)
        code, out1 = _run_asw(capsys, "move-ledger", "--to", str(root))
        assert code == 0 and Path(out1["target"]) == (root / "app").resolve()

        monkeypatch.chdir(repo2)
        short = hashlib.sha256(str(repo2.resolve()).encode("utf-8")).hexdigest()[:8]
        hashed = root / f"app-{short}"
        hashed.mkdir(parents=True)
        cli._copy_ledger_tree(repo2 / ".agent-swarm", hashed, str(repo2.resolve()))

        # Dry-run still refuses for an owned hashed target, matching primary-folder rules.
        code, out = _run_asw(capsys, "move-ledger", "--to", str(root), "--dry-run")
        assert code != 0 and "belongs to this repository" in out["message"]

        # Rerun finishes the interrupted move reusing the owned hashed folder.
        code, out2 = _run_asw(capsys, "move-ledger", "--to", str(root))
        assert code == 0 and out2["moved"] is True
        assert Path(out2["target"]) == hashed.resolve()
        assert (repo2 / ".agent-swarm").is_symlink()
        assert (repo2 / ".agent-swarm").resolve() == hashed.resolve()

    def test_move_rerun_case3_source_file_changed_no_event(self, tmp_path, monkeypatch, capsys):
        repo, _xdg = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys)
        target_root = tmp_path / "central"
        squad = repo / ".agent-swarm"
        target = target_root / "proj"
        target.mkdir(parents=True)
        cli._copy_ledger_tree(squad, target, str(repo))

        # Only a non-event file changed in the source (`current`), no new DB event.
        (squad / "current").write_text("m1-updated\n", encoding="utf-8")
        assert cli._read_snapshot_events(target) == cli._read_snapshot_events(squad)

        code, out = _run_asw(capsys, "move-ledger", "--to", str(target_root))
        assert code == 0 and out["moved"] is True
        outdated = target_root / "proj.outdated"
        assert Path(out["outdated"]) == outdated and outdated.is_dir()
        assert (outdated / "current").read_text(encoding="utf-8").strip() == "m1"
        assert (target / "current").read_text(encoding="utf-8").strip() == "m1-updated"
        assert squad.is_symlink() and squad.resolve() == target.resolve()

    def test_move_rerun_case4_wrong_configured_root_message(self, tmp_path, monkeypatch, capsys):
        repo, xdg = self._setup_repo_with_ledger(tmp_path, monkeypatch, capsys)
        other_root = tmp_path / "configured-root"
        actual_root = tmp_path / "actual-root"
        _write_user_config(xdg, f'ledger_root = {json.dumps(str(other_root))}\n')

        squad = repo / ".agent-swarm"
        backup = repo / ".agent-swarm.before-move"
        target = actual_root / "proj"
        target.mkdir(parents=True)
        cli._copy_ledger_tree(squad, target, str(repo))
        squad.rename(backup)

        code, out = _run_asw(capsys, "move-ledger")
        assert code != 0
        msg = out["message"]
        assert "asw move-ledger --to ROOT" in msg
        assert "cancel" in msg.lower()
        assert "mv " in msg
        assert msg.index("asw move-ledger --to ROOT") < msg.index("cancel") < msg.index("mv ")

