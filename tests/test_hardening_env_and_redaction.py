"""Regression tests for credential isolation, config precedence, and secret redaction."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, herdr, spawn, verify
from asw.policy import (
    EnvPolicy,
    build_worker_policy,
    env_policy_from_config,
    git_helper_env,
    herdr_helper_env,
    load_config,
    system_helper_env,
    terminal_command,
    validate_env_names,
    verification_env,
    worker_env,
)
from asw.redact import REDACTED_SECRET, contains_secret, redact_data, redact_secrets
from asw.schema import EventType
from asw.store import LedgerStore
from test_spawn_and_invariants import FakeHerdr

REPO = Path(__file__).resolve().parents[1]
BASE_CONFIG = load_config(REPO / "agentswarm.toml")

SYNTH_SECRETS = {
    "ANTHROPIC_API_KEY": "sk-ant-synthetic0123456789abcd",
    "OPENAI_API_KEY": "sk-proj-synthetic0123456789abcdef",
    "GEMINI_API_KEY": "AIzaSySyntheticKey0123456789abcdef",
    "DEEPSEEK_API_KEY": "synthetic-deepseek-secret-9999",
    "AWS_SECRET_ACCESS_KEY": "synthetic-aws-secret-key-0001",
    "AWS_ACCESS_KEY_ID": "AKIAIOSFODNN7EXAMPLE",
    "GITHUB_TOKEN": "ghp_synthetic0123456789abcdefghijklmnop",
    "MY_PROJECT_VAR": "ordinary-project-value",
}


@pytest.fixture(autouse=True)
def synth_env(monkeypatch):
    for key, value in SYNTH_SECRETS.items():
        monkeypatch.setenv(key, value)


@pytest.mark.parametrize(
    "forbidden",
    [
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "DEEPSEEK_API_KEY",
        "AWS_SECRET_ACCESS_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GITHUB_TOKEN",
        "ASW_ROLE",
        "CLAUDE_CODE_MESSAGING",
        "HC_TERMINAL_SOCKET",
        "HERDR_ENV",
        "PYTHONPATH",
        "PYTHONSTARTUP",
        "PYTHONHOME",
        "NODE_OPTIONS",
        "LD_PRELOAD",
        "DYLD_INSERT_LIBRARIES",
        "PYTEST_ADDOPTS",
        "BASH_ENV",
    ],
)
def test_global_passthrough_rejects_credentials_reserved_and_startup_vars(forbidden):
    with pytest.raises(ValueError):
        validate_env_names([forbidden], "[env].passthrough")


@pytest.mark.parametrize(
    ("target_harness", "foreign_var"),
    [
        ("codex", "ANTHROPIC_API_KEY"),
        ("codex", "AWS_SECRET_ACCESS_KEY"),
        ("codex", "GEMINI_API_KEY"),
        ("claude", "OPENAI_API_KEY"),
        ("claude", "DEEPSEEK_API_KEY"),
        ("agy", "ANTHROPIC_API_KEY"),
        ("pi", "OPENAI_API_KEY"),
        ("pi", "GOOGLE_APPLICATION_CREDENTIALS"),
    ],
)
def test_per_harness_passthrough_rejects_foreign_credentials(target_harness, foreign_var):
    with pytest.raises(ValueError):
        validate_env_names([foreign_var], f"[env.harness].{target_harness}", allowed_harness=target_harness)


def test_proxy_credentials_are_stripped_while_plain_proxies_pass(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://alice:supersecretpass@proxy.internal:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.internal:8443")
    monkeypatch.setenv("http_proxy", "token123@proxy.internal:8080")

    ver_env = verification_env()
    assert "HTTP_PROXY" not in ver_env
    assert "http_proxy" not in ver_env
    assert ver_env["HTTPS_PROXY"] == "http://proxy.internal:8443"

    wrk_env = worker_env("claude")
    assert "HTTP_PROXY" not in wrk_env
    assert "http_proxy" not in wrk_env
    assert wrk_env["HTTPS_PROXY"] == "http://proxy.internal:8443"

    # Also verify the herdr-core ENV_SHIM strips credential-bearing proxy URLs at runtime.
    cmd = terminal_command(
        "claude",
        {"ASW_ROLE": "scout"},
        [sys.executable, "-c", "import json, os; print(json.dumps(dict(os.environ)))"],
    )
    done = subprocess.run(cmd, env=os.environ, capture_output=True, text=True, check=True, timeout=30)
    term_env = json.loads(done.stdout)
    assert "HTTP_PROXY" not in term_env
    assert "http_proxy" not in term_env
    assert term_env["HTTPS_PROXY"] == "http://proxy.internal:8443"


def test_conditional_cloud_credentials_evaluate_against_actual_source_env(monkeypatch):
    # Host os.environ has CLAUDE_CODE_USE_BEDROCK unset, while source has it set.
    monkeypatch.delenv("CLAUDE_CODE_USE_BEDROCK", raising=False)
    source_on = {
        "PATH": os.environ["PATH"],
        "CLAUDE_CODE_USE_BEDROCK": "true",
        "AWS_SECRET_ACCESS_KEY": SYNTH_SECRETS["AWS_SECRET_ACCESS_KEY"],
    }
    assert worker_env("claude", source=source_on)["AWS_SECRET_ACCESS_KEY"] == SYNTH_SECRETS["AWS_SECRET_ACCESS_KEY"]

    # Host os.environ has CLAUDE_CODE_USE_BEDROCK=1, while source does NOT.
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    source_off = {"PATH": os.environ["PATH"], "AWS_SECRET_ACCESS_KEY": SYNTH_SECRETS["AWS_SECRET_ACCESS_KEY"]}
    assert "AWS_SECRET_ACCESS_KEY" not in worker_env("claude", source=source_off)

    # In herdr-core, the terminal's own environment (not the launcher's) decides cloud switches.
    monkeypatch.delenv("CLAUDE_CODE_USE_BEDROCK", raising=False)
    cmd = terminal_command(
        "claude",
        {"ASW_ROLE": "scout"},
        [sys.executable, "-c", "import json, os; print(json.dumps(dict(os.environ)))"],
    )
    term_env = {**os.environ, "CLAUDE_CODE_USE_BEDROCK": "1"}
    done = subprocess.run(cmd, env=term_env, capture_output=True, text=True, check=True, timeout=30)
    assert json.loads(done.stdout)["AWS_SECRET_ACCESS_KEY"] == SYNTH_SECRETS["AWS_SECRET_ACCESS_KEY"]

    done_off = subprocess.run(cmd, env={k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_USE_BEDROCK"},
                              capture_output=True, text=True, check=True, timeout=30)
    assert "AWS_SECRET_ACCESS_KEY" not in json.loads(done_off.stdout)


def test_real_harness_dispatch_and_custom_command_authorization(tmp_path, monkeypatch):
    # Fake `claude` and `codex` binaries on PATH to test non-command_override dispatch.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    dump_py = (
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "Path(os.environ['TMPDIR'], 'seen-env.json').write_text(json.dumps(dict(os.environ)))\n"
        "print(json.dumps({'role': os.environ['ASW_ROLE'], 'status': 'PASS', 'summary': 'ok'}))\n"
    )
    for name in ("claude", "codex"):
        exe = bin_dir / name
        exe.write_text(dump_py, encoding="utf-8")
        exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    squad = tmp_path / ".agent-swarm"
    store = LedgerStore.init(squad)
    store.append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d", "playbook": "investigate"})

    claude_pol = build_worker_policy("scout", "codebase_readonly", "anthropic", "claude-sonnet-5-5", config=BASE_CONFIG)
    rec1 = spawn.spawn_worker(store, "m1", claude_pol, "brief", tmp_path, slot_index=0)
    spawn.wait_worker(rec1, wall_timeout_s=30)
    seen_claude = json.loads((squad / "m1" / "tmp" / "scout" / "seen-env.json").read_text())
    assert seen_claude["ANTHROPIC_API_KEY"] == SYNTH_SECRETS["ANTHROPIC_API_KEY"]
    assert "OPENAI_API_KEY" not in seen_claude and "GITHUB_TOKEN" not in seen_claude

    # Custom command_override without explicit authorization receives NO provider credentials.
    custom_out = tmp_path / "custom-no-auth.json"
    codex_pol = build_worker_policy("worker1", "codebase_readonly", "openai", "gpt-6.2-sol", config=BASE_CONFIG)
    rec2 = spawn.spawn_worker(
        store, "m1", codex_pol, "brief", tmp_path, slot_index=1,
        command_override=[sys.executable, "-c", f"import json, os; open({str(custom_out)!r}, 'w').write(json.dumps(dict(os.environ)))"],
    )
    spawn.wait_worker(rec2, wall_timeout_s=30)
    seen_custom = json.loads(custom_out.read_text())
    assert "OPENAI_API_KEY" not in seen_custom and "ANTHROPIC_API_KEY" not in seen_custom

    # Custom command in herdr-core mode also withholds credentials without allow_provider_env.
    fake = FakeHerdr()
    monkeypatch.setattr(herdr, "_RUNNER", fake)
    monkeypatch.setattr(herdr, "is_herdr_core_available", lambda env=None: True)
    codex_pol2 = build_worker_policy("worker2", "codebase_readonly", "openai", "gpt-6.2-sol", config=BASE_CONFIG)
    spawn.spawn_worker(
        store, "m1", codex_pol2, "brief", tmp_path, slot_index=2,
        command_override=[sys.executable, "-c", "pass"],
        dispatch_mode="herdr-core", herdr_runner=fake,
    )
    run_cmd = fake.calls[0]
    term_argv = run_cmd[run_cmd.index("--") + 1:]
    spec = json.loads(term_argv[term_argv.index("--") - 1])
    assert "OPENAI_API_KEY" not in spec["names"]

    # CLI rejects --allow-provider-env when --command-json is absent.
    code = cli.main([
        "spawn", "--squad-dir", str(squad), "--mission-id", "m1",
        "worker3", "slice", "--allow-provider-env",
    ])
    assert code == 2


def test_auxiliary_helpers_and_shim_isolation(monkeypatch, tmp_path):
    monkeypatch.setenv("PYTHONPATH", "/malicious/path")
    monkeypatch.setenv("PYTHONSTARTUP", "/malicious/startup.py")
    monkeypatch.setenv("LD_PRELOAD", "/malicious/lib.so")
    monkeypatch.setenv("DYLD_INSERT_LIBRARIES", "/malicious/lib.dylib")
    monkeypatch.setenv("HC_TERMINAL_SOCKET", "/tmp/hc.sock")

    for helper_env in (git_helper_env(), system_helper_env(), herdr_helper_env()):
        for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "AWS_SECRET_ACCESS_KEY", "GITHUB_TOKEN",
                    "PYTHONPATH", "PYTHONSTARTUP", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES"):
            assert key not in helper_env

    # Ensure ENV_SHIM uses -I so startup hijack vars in the terminal env do not execute.
    marker = tmp_path / "hijacked"
    startup = tmp_path / "startup.py"
    startup.write_text(f"open({str(marker)!r}, 'w').write('pwned')\n")
    cmd = terminal_command("claude", {"ASW_ROLE": "scout"}, [sys.executable, "-c", "print('ok')"])
    assert "-I" in cmd[:3]
    clean_proc_env = {k: v for k, v in os.environ.items() if not k.startswith(("DYLD_", "LD_"))}
    done = subprocess.run(
        cmd,
        env={**clean_proc_env, "PYTHONSTARTUP": str(startup), "PYTHONPATH": str(tmp_path)},
        capture_output=True, text=True, timeout=30,
    )
    assert done.returncode == 0 and not marker.exists()


def test_mission_config_precedence_from_subdirectories_and_concurrent_isolation(tmp_path, monkeypatch, capsys):
    cfg_a = tmp_path / "a.toml"
    cfg_a.write_text('[env]\npassthrough = ["MY_PROJECT_VAR"]\n[verify]\nallowed_diff_prefixes = ["src/"]\n')
    cfg_b = tmp_path / "b.toml"
    cfg_b.write_text('[verify]\nallowed_diff_prefixes = ["src/"]\n')

    repo = tmp_path / "repo"
    sub = repo / "deep" / "sub"
    sub.mkdir(parents=True)
    squad_a = repo / ".agent-swarm"
    base = tmp_path / "base"
    head = tmp_path / "head"
    base.mkdir()
    head.mkdir()
    (head / "ok").touch()

    assert cli.main(["start", "o", "--mission-id", "m1", "--squad-dir", str(squad_a),
                     "--done", "d", "--config", str(cfg_a), "--base", str(tmp_path)]) == 0
    capsys.readouterr()

    # From a deep subdirectory without --config, verify resolves mission m1's cfg_a passthrough.
    monkeypatch.chdir(sub)
    result_file = tmp_path / "res.json"
    result_file.write_text(json.dumps({
        "role": "scout", "status": "PASS", "summary": "ok",
        "claims": [{"claim_id": "c1", "summary": "s", "verdict": "INCONCLUSIVE"}],
    }))
    assert cli.main(["collect", "--squad-dir", str(squad_a), "--mission-id", "m1",
                     "scout", "--result-file", str(result_file)]) == 0
    capsys.readouterr()

    check_cmd = f"{sys.executable} -c \"import os, sys; sys.exit(0 if os.path.exists('ok') and os.environ.get('MY_PROJECT_VAR') == 'ordinary-project-value' else 1)\""
    code = cli.main(["verify", "--squad-dir", str(squad_a), "--mission-id", "m1",
                     "scout", "c1", check_cmd, "--base-dir", str(base), "--head-dir", str(head)])
    assert code == 0
    capsys.readouterr()

    # Explicit invocation-scoped EnvPolicy does not leak across concurrent worker_env/verification_env calls.
    pol_a = env_policy_from_config(load_config(cfg_a))
    pol_b = env_policy_from_config(load_config(cfg_b))

    def check_pair(idx: int) -> tuple[bool, bool]:
        va = "MY_PROJECT_VAR" in verification_env(env_policy=pol_a)
        vb = "MY_PROJECT_VAR" in verification_env(env_policy=pol_b)
        return va, vb

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(check_pair, range(20)))
    assert all(res == (True, False) for res in results)


def test_redaction_preserves_hashes_and_ordinary_text():
    sha = "a" * 64
    text = f"commit {sha} ran python -m pytest with 1 passed and bearer Bearer secret-token-123456"
    redacted, changed = redact_secrets(text)
    assert changed is True
    assert sha in redacted
    assert "python -m pytest" in redacted
    assert "1 passed" in redacted
    assert "secret-token-123456" not in redacted
    assert REDACTED_SECRET in redacted
    # Idempotent
    redacted2, changed2 = redact_secrets(redacted)
    assert redacted2 == redacted and changed2 is False


def test_secrets_are_redacted_across_all_persistence_and_output_paths(tmp_path, capsys, monkeypatch):
    squad = tmp_path / ".agent-swarm"
    flags = ["--squad-dir", str(squad), "--mission-id", "m1"]
    assert cli.main(["start", "fix bug", *flags, "--done", "tests pass", "--check", "docs", "--base", str(tmp_path)]) == 0
    capsys.readouterr()

    long_prefix = "x" * 2100
    secret_a = SYNTH_SECRETS["ANTHROPIC_API_KEY"]
    secret_b = SYNTH_SECRETS["OPENAI_API_KEY"]
    secret_g = SYNTH_SECRETS["GITHUB_TOKEN"]
    url_secret = "https://bob:topsecretpass99@internal.example.invalid/repo"

    res_file = tmp_path / "worker.json"
    res_file.write_text(json.dumps({
        "role": "coder",
        "status": "PASS",
        "summary": f"{long_prefix} leaked {secret_a} and {url_secret}",
        "blocked_reason": f"blocked on {secret_b}",
        "artifacts": [f"artifact-{secret_g}"],
        "claims": [{
            "claim_id": "c1",
            "summary": f"saw {secret_a}",
            "verdict": "VERIFIED",
            "evidence": {"command": f"curl -H 'Authorization: Bearer mytoken987654321' https://x.invalid", "mode": "REPLAY_VERIFIED", "exit_code": 0},
        }],
    }))
    assert cli.main(["collect", *flags, "coder", "--result-file", str(res_file)]) == 0
    capsys.readouterr()

    assert cli.main(["collect", *flags, "helper", "--fail", f"crashed with {secret_g}"]) == 0
    capsys.readouterr()

    assert cli.main(["decide", *flags, "--role", "lead", "--what", f"w {secret_a}",
                     "--why", f"y {secret_b}", "--evidence", f"e {url_secret}", "--result", "ok"]) == 0
    capsys.readouterr()

    assert cli.main(["resolve", *flags, "docs", "--why", f"checked {secret_a}", "--evidence", f"ref {secret_g}"]) == 0
    capsys.readouterr()

    # Verify with a secret-bearing command must NEVER yield VERIFIED.
    base, head = tmp_path / "base", tmp_path / "head"
    base.mkdir()
    head.mkdir()
    code = cli.main(["verify", *flags, "coder", "c1", f"echo {secret_a}",
                     "--base-dir", str(base), "--head-dir", str(head)])
    assert code == 1
    out = json.loads(capsys.readouterr().out)
    assert out["replay"]["verdict"] == "NOT_VERIFIED"

    # Spill files + status --write-resume
    assert cli.main(["status", *flags, "--inline-caps", "--write-resume"]) == 0
    status_out = capsys.readouterr().out
    assert secret_a not in status_out and secret_b not in status_out

    # Finish generates result.json, resume.md, decisions.tsv
    assert cli.main(["finish", *flags]) == 0
    finish_out = capsys.readouterr().out
    assert secret_a not in finish_out and secret_b not in finish_out and secret_g not in finish_out

    # Audit output
    assert cli.main(["audit", "--squad-dir", str(squad), "--as-of", "2026-12-17T12:00:00Z"]) == 0
    audit_out = capsys.readouterr().out

    # CLI error output redaction
    assert cli.main(["resolve", *flags, "missing-item", "--why", f"bad {secret_a}"]) == 2
    err_out = capsys.readouterr().out

    # Check every generated file on disk under squad + all outputs
    all_blobs = [status_out, finish_out, audit_out, err_out]
    for path in squad.rglob("*"):
        if path.is_file():
            all_blobs.append(path.read_text(encoding="utf-8", errors="replace"))
    combined = "\n".join(all_blobs)
    for secret in (secret_a, secret_b, secret_g, "topsecretpass99", "mytoken987654321"):
        assert secret not in combined
    assert not contains_secret(combined)


def test_herdr_screen_log_redacts_secrets(tmp_path, monkeypatch):
    squad = tmp_path / ".agent-swarm"
    store = LedgerStore.init(squad)
    store.append("m1", EventType.MISSION_INIT)
    fake = FakeHerdr()
    secret = SYNTH_SECRETS["OPENAI_API_KEY"]
    fake.screens = [f"working... token={secret}"]
    fake.waits = [{"reason": "exit", "exit_code": 0}]
    monkeypatch.setattr(herdr, "_RUNNER", fake)
    monkeypatch.setattr(herdr, "is_herdr_core_available", lambda env=None: True)

    pol = build_worker_policy("scout", "codebase_readonly", "anthropic", "claude-sonnet-5-5", config=BASE_CONFIG)
    rec = spawn.spawn_worker(
        store, "m1", pol, "brief", tmp_path,
        command_override=[sys.executable, "-c", "pass"],
        dispatch_mode="herdr-core", herdr_runner=fake,
    )
    spawn.wait_worker(rec, wall_timeout_s=10, poll_interval_s=0.01, herdr_runner=fake)
    log_text = rec.log_path.read_text(encoding="utf-8")
    assert secret not in log_text and REDACTED_SECRET in log_text
    assert stat.S_IMODE(rec.log_path.stat().st_mode) == 0o600
