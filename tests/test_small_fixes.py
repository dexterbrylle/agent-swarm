"""Tests for reported zero costs from codex/agy and PYTHONPATH sanitization on self-launches."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from asw import audit, cli, policy, resources, spawn, web, web_actions, web_lead
from asw.schema import EventType
from asw.store import LedgerStore, effective_spend, effective_spend_by_launch, effective_spend_detail, raw_spend_detail

REPO_ROOT = Path(__file__).resolve().parents[1]
PKG_ROOT = REPO_ROOT / "src"


def _store(tmp_path: Path, mission: str = "m") -> LedgerStore:
    root = tmp_path / ".agent-swarm"
    store = LedgerStore.init(root)
    store.append(mission, EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    return store


def _spawning(
    store: LedgerStore,
    role: str,
    harness: str,
    *,
    mission: str = "m",
    token: str = "a" * 32,
    null_unreported: object = ...,
) -> None:
    payload: dict[str, object] = {"harness": harness, "spawn_token": token}
    if null_unreported is not ...:
        payload["null_unreported_cost"] = null_unreported
    store.append(mission, EventType.WORKER_SPAWNING, payload, role)


def _complete(store: LedgerStore, role: str, tokens: int, cost: float | None, mission: str = "m") -> None:
    store.append(
        mission,
        EventType.WORKER_COMPLETE,
        {
            "result": {
                "role": role,
                "status": "PASS",
                "summary": "ok",
                "claims": [],
                "artifacts": [],
                "tokens_used": tokens,
                "cost_usd": cost,
            }
        },
        role,
    )


def _jsonl(*records: dict) -> str:
    return "\n".join(json.dumps(r) for r in records) + "\n"


def _make_poison_project(tmp_path: Path) -> tuple[Path, Path]:
    project = tmp_path / "project"
    poison_pkg = project / "src" / "asw"
    poison_pkg.mkdir(parents=True)
    marker = tmp_path / "poisoned.txt"
    body = (
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('ran project src/asw\\n')\n"
        "raise RuntimeError('project src/asw must not run')\n"
    )
    (poison_pkg / "__init__.py").write_text(body, encoding="utf-8")
    (poison_pkg / "cli.py").write_text(body, encoding="utf-8")
    return project, marker


# --- Claim: zero-cost -------------------------------------------------------


def test_zero_cost_spawn_marks_null_unreported_cost(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ASW_NO_DASHBOARD", "1")
    store = _store(tmp_path)
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    worker_policy = policy.WorkerPolicy(
        role="codexer",
        domain="codebase_write",
        provider_family="openai",
        harness="codex",
        model="gpt-6.2-sol",
        read_only=False,
        allowed_tools=(),
    )
    with pytest.raises(spawn.SimulatedCrashBeforeExec):
        spawn.spawn_worker(
            store,
            "m",
            worker_policy,
            "brief",
            work_dir,
            squad_dir=store.squad_dir,
            command_override=[sys.executable, "-c", "pass"],
            inject_crash_before_exec=True,
        )
    spawning = [e for e in store.events("m") if e.event_type is EventType.WORKER_SPAWNING]
    assert len(spawning) == 1
    assert spawning[0].payload.get("null_unreported_cost") is True


def test_zero_cost_new_codex_agy_zero_is_complete_and_null_is_unreported(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ASW_NO_DASHBOARD", "1")
    store = _store(tmp_path)
    _spawning(store, "codex_zero", "codex", null_unreported=True)
    _complete(store, "codex_zero", 500, 0.0)
    _spawning(store, "agy_zero", "agy", null_unreported=True)
    _complete(store, "agy_zero", 300, 0.0)

    events = store.events("m")
    launches = effective_spend_by_launch(events)
    assert {(role, val) for (role, _), val in launches.items()} == {
        ("codex_zero", (0.0, 500)),
        ("agy_zero", (0.0, 300)),
    }
    assert effective_spend_detail(events) == (0.0, 800, False)
    assert raw_spend_detail(events) == (0.0, 800, False)

    state = spawn.mission_state(events)
    assert state.workers["codex_zero"]["cost_usd"] == 0.0
    assert state.workers["codex_zero"]["cost_incomplete"] is False
    assert state.workers["agy_zero"]["cost_usd"] == 0.0
    assert state.workers["agy_zero"]["cost_incomplete"] is False
    assert state.unreported_cost == []

    spend = audit.audit_ledger(store.db_path, as_of="2027-01-01T00:00:00Z")["missions"][0]["spend"]
    assert spend["effective_usd"] == 0.0 and spend["raw_usd"] == 0.0
    assert "cost_incomplete" not in spend

    view = web.snapshot(store.squad_dir, "m", None)
    rows = {row["id"]: row for row in view["tasks"]}
    assert rows["codex_zero"]["cost_usd"] == 0.0 and rows["agy_zero"]["cost_usd"] == 0.0
    assert view["kpis"]["spend"]["cost_complete"] is True
    assert web.worker_detail(store.squad_dir, "m", "codex_zero")["cost_usd"] == 0.0
    assert web.worker_detail(store.squad_dir, "m", "agy_zero")["cost_usd"] == 0.0

    assert cli.main(["status", "--squad-dir", str(store.squad_dir), "--mission-id", "m"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["workers"]["codex_zero"]["cost_usd"] == 0.0
    assert status["workers"]["agy_zero"]["cost_usd"] == 0.0
    assert status["unreported_cost"] == []

    # A new launch with null cost still stays unreported.
    _spawning(store, "codex_null", "codex", null_unreported=True)
    _complete(store, "codex_null", 200, None)
    _spawning(store, "agy_null", "agy", null_unreported=True)
    _complete(store, "agy_null", 100, None)

    events = store.events("m")
    assert effective_spend_detail(events) == (0.0, 1100, True)
    assert raw_spend_detail(events) == (0.0, 1100, True)
    state = spawn.mission_state(events)
    assert state.workers["codex_null"]["cost_usd"] is None
    assert state.workers["agy_null"]["cost_usd"] is None
    assert state.unreported_cost == ["agy_null", "codex_null"]
    assert web.snapshot(store.squad_dir, "m", None)["kpis"]["spend"]["cost_complete"] is False


def test_zero_cost_legacy_and_mixed_launches(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ASW_NO_DASHBOARD", "1")
    store = _store(tmp_path)

    # Legacy launches (flag missing, False, or non-bool) keep the old rule.
    _spawning(store, "old_codex", "codex")
    _complete(store, "old_codex", 100, 0.0)
    _spawning(store, "old_agy", "agy", null_unreported=False)
    store.append("m", EventType.WORKER_FAIL, {"reason": "stopped", "tokens_used": 50, "cost_usd": 0.0}, "old_agy")
    _spawning(store, "bad_flag", "codex", null_unreported="yes")
    store.append("m", EventType.WORKER_REAP, {"reason": "reaped", "tokens_used": 25, "cost_usd": 0.0}, "bad_flag")

    # Same role: legacy zero launch followed by new zero launch.
    _spawning(store, "mixed", "codex")
    _complete(store, "mixed", 40, 0.0)
    _spawning(store, "mixed", "codex", null_unreported=True)
    _complete(store, "mixed", 60, 0.0)

    # New launch with fail(0.0) + complete(None) keeps the reported 0.0.
    _spawning(store, "new_pair", "agy", null_unreported=True)
    store.append("m", EventType.WORKER_FAIL, {"reason": "retry", "tokens_used": 10, "cost_usd": 0.0}, "new_pair")
    _complete(store, "new_pair", 10, None)

    events = store.events("m")
    by_launch = effective_spend_by_launch(events)
    mixed_vals = sorted((val for (role, _), val in by_launch.items() if role == "mixed"), key=lambda t: t[1])
    assert mixed_vals == [(None, 40), (0.0, 60)]
    new_pair_val = [val for (role, _), val in by_launch.items() if role == "new_pair"]
    assert new_pair_val == [(0.0, 10)]

    state = spawn.mission_state(events)
    assert state.workers["old_codex"]["cost_usd"] is None
    assert state.workers["old_agy"]["cost_usd"] is None
    assert state.workers["bad_flag"]["cost_usd"] is None
    assert state.workers["new_pair"]["cost_usd"] == 0.0
    assert state.workers["new_pair"]["cost_incomplete"] is False
    assert state.workers["mixed"]["cost_usd"] == 0.0
    assert state.workers["mixed"]["cost_incomplete"] is True
    assert state.unreported_cost == ["bad_flag", "mixed", "old_agy", "old_codex"]
    assert effective_spend_detail(events) == (0.0, 285, True)
    assert effective_spend(events) == (0.0, 285)
    assert raw_spend_detail(events) == (0.0, 295, True)


def test_zero_cost_parsers_return_null_when_missing_and_zero_when_reported(tmp_path):
    codex_missing = _jsonl({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}})
    codex_zero = _jsonl(
        {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}, "cost_usd": 0.0}
    )
    assert spawn.extract_host_result_and_usage("codex", codex_missing) == (None, 15, None)
    assert spawn.extract_host_result_and_usage("codex", codex_zero) == (None, 15, 0.0)

    agy_missing = _jsonl(
        {"event": "step_update", "step_update": {"step_index": 1, "usage": {"input_tokens": 7, "output_tokens": 3}}},
        {"event": "result", "result": {"response": "done", "usage": {"input_tokens": 7, "output_tokens": 3}}},
    )
    agy_zero = _jsonl(
        {
            "event": "result",
            "result": {"response": "done", "usage": {"input_tokens": 7, "output_tokens": 3}, "total_cost_usd": 0},
        }
    )
    assert spawn.extract_host_result_and_usage("agy", agy_missing) == (None, 10, None)
    assert spawn.extract_host_result_and_usage("agy", agy_zero) == (None, 10, 0.0)

    cache = spawn.LiveUsageCache()
    for name, harness, text, expected in (
        ("codex_m.log", "codex", codex_missing, (15, None)),
        ("codex_z.log", "codex", codex_zero, (15, 0.0)),
        ("agy_m.log", "agy", agy_missing, (10, None)),
        ("agy_z.log", "agy", agy_zero, (10, 0.0)),
    ):
        log = tmp_path / name
        log.write_text(text, encoding="utf-8")
        assert cache.read(("m", name), harness, log) == expected


# --- Claim: python-path -----------------------------------------------------


def test_python_path_helper_drops_empty_and_relative_keeps_abs_and_self(tmp_path, monkeypatch):
    project, _ = _make_poison_project(tmp_path)
    abs_keep = str(tmp_path / "keep")
    abs_other = str(tmp_path / "other")

    # Unset stays unset; empty string is removed.
    assert "PYTHONPATH" not in resources.safe_python_env({"PATH": "/usr/bin"})
    assert "PYTHONPATH" not in resources.safe_python_env({"PYTHONPATH": ""})

    # Relative/empty entries from a project dir are dropped without adding pkg_root.
    monkeypatch.chdir(project)
    assert "PYTHONPATH" not in resources.safe_python_env({"PYTHONPATH": "src:./rel:"})
    assert resources.safe_python_env({"PYTHONPATH": f":{abs_keep}::./src:{abs_other}"})["PYTHONPATH"] == (
        f"{abs_keep}{os.pathsep}{abs_other}"
    )

    # When loaded through a relative entry pointing at the running package, prepend its absolute path.
    monkeypatch.chdir(REPO_ROOT)
    assert resources.safe_python_env({"PYTHONPATH": "src"})["PYTHONPATH"] == str(PKG_ROOT)
    assert resources.safe_python_env({"PYTHONPATH": f"src{os.pathsep}{abs_other}"})["PYTHONPATH"] == (
        f"{PKG_ROOT}{os.pathsep}{abs_other}"
    )
    # Already present as an absolute path: do not duplicate.
    assert resources.safe_python_env({"PYTHONPATH": f"src{os.pathsep}{PKG_ROOT}"})["PYTHONPATH"] == str(PKG_ROOT)

    # Symlink relative entry pointing at pkg_root is also recognized.
    link_dir = tmp_path / "links"
    link_dir.mkdir()
    (link_dir / "rel_src").symlink_to(PKG_ROOT)
    monkeypatch.chdir(link_dir)
    assert resources.safe_python_env({"PYTHONPATH": "rel_src"})["PYTHONPATH"] == str(PKG_ROOT)

    # Leading colon from pkg_root itself means cwd was a dropped entry loading this package.
    monkeypatch.chdir(PKG_ROOT)
    assert resources.safe_python_env({"PYTHONPATH": f"{os.pathsep}{abs_other}"})["PYTHONPATH"] == (
        f"{PKG_ROOT}{os.pathsep}{abs_other}"
    )

    # Input mapping is never mutated.
    original = {"PYTHONPATH": "src", "KEEP": "1"}
    result = resources.safe_python_env(original)
    assert original == {"PYTHONPATH": "src", "KEEP": "1"}
    assert result["KEEP"] == "1"


def test_python_path_real_child_ignores_project_src_asw(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ASW_NO_DASHBOARD", "1")
    project, marker = _make_poison_project(tmp_path)
    squad = project / ".agent-swarm"
    LedgerStore.init(squad)

    # 1. Absolute checkout + relative project entry via web_actions._run_process.
    monkeypatch.chdir(project)
    monkeypatch.setenv("PYTHONPATH", f"src{os.pathsep}{PKG_ROOT}{os.pathsep}")
    code, out, err = web_actions._run_process(web_actions._command(squad, "m1", "--help"))
    assert code == 0, f"failed: {out}\n{err}"
    assert not marker.exists(), marker.read_text(encoding="utf-8")

    # 2. Real parent launched from REPO_ROOT with PYTHONPATH=src (relative!) spawns children in project dir.
    driver = (
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "from asw import web_actions, web_lead\n"
        f"squad = Path({str(squad)!r})\n"
        "code, out, err = web_actions._run_process(web_actions._command(squad, 'm1', '--help'))\n"
        "assert code == 0, f'run_process failed: {code} {out} {err}'\n"
        "probe_cmd = lambda r, m, c, *a: [sys.executable, '-P', '-m', 'asw.cli', '--help']\n"
        "proc = web_lead._start_collector(squad, 'm1', 'worker', command_fn=probe_cmd)\n"
        "assert proc.wait(timeout=15) == 0, f'collector failed: {proc.returncode}'\n"
        "print(json.dumps({'ok': True}))\n"
    )
    parent = subprocess.run(
        [sys.executable, "-P", "-c", driver],
        cwd=REPO_ROOT,
        env={**os.environ, "HOME": str(tmp_path), "PYTHONPATH": "src", "ASW_NO_DASHBOARD": "1"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert parent.returncode == 0, f"parent failed: {parent.stdout}\n{parent.stderr}"
    assert json.loads(parent.stdout)["ok"] is True
    assert not marker.exists(), marker.read_text(encoding="utf-8")

    # 3. ensure_dashboard and _start_collector pass sanitized env (no server spawned, no browser opened).
    captured: list[dict[str, str]] = []

    class _Stop(BaseException):
        pass

    def fake_popen(cmd, **kwargs):
        captured.append(dict(kwargs.get("env") or {}))
        raise _Stop()

    fake_sp = SimpleNamespace(Popen=fake_popen, DEVNULL=subprocess.DEVNULL, TimeoutExpired=subprocess.TimeoutExpired)
    monkeypatch.setattr(web, "subprocess", fake_sp)
    monkeypatch.chdir(project)
    monkeypatch.setenv("PYTHONPATH", f"src{os.pathsep}{PKG_ROOT}{os.pathsep}")
    with pytest.raises(_Stop):
        web.ensure_dashboard(squad)
    assert captured[-1]["PYTHONPATH"] == str(PKG_ROOT)

    monkeypatch.setattr(web_lead, "subprocess", fake_sp)
    with pytest.raises(_Stop):
        web_lead._start_collector(squad, "m1", "worker")
    assert captured[-1]["PYTHONPATH"] == str(PKG_ROOT)

    # 4. Worker environment policy is untouched (still strips PYTHONPATH completely).
    assert "PYTHONPATH" not in policy.worker_env("codex")
