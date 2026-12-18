"""P01: credentials in JSON, and in curl option spellings, never reach persistent storage."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, logfilter
from asw.redact import (
    REDACTED_SECRET,
    command_has_secret,
    redact_data,
    redact_output,
    redact_secrets,
    redact_text,
)

KEYS = ["password", "db_password", "api_key", "access_token", "PASSWORD", "Api-Key", "client_secret",
        "refresh_token", "secret", "token", "auth_token", "private_key"]
STAND_INS = ["", "$DB_PASSWORD", "${API_KEY}", "dummy-key", "changeme", "<redacted>", REDACTED_SECRET, "***"]


def synthetic() -> str:
    return "s3" + "cr3t-" + "Xq9zLm4Vw"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in list(os.environ):
        if name.endswith(("_KEY", "_TOKEN", "_SECRET", "PASSWORD")):
            monkeypatch.delenv(name, raising=False)


def document(key: str, value) -> str:
    return json.dumps({"user": "alice", key: value, "n": 1})


def check_json(text: str, key: str, secret: str) -> None:
    assert secret not in text
    assert json.loads(text)[key] == REDACTED_SECRET


@pytest.mark.parametrize("key", KEYS)
def test_json_document_value_is_redacted_everywhere(key):
    secret, text = synthetic(), document(key, synthetic())
    check_json(redact_output(text, ()), key, secret)
    check_json(redact_secrets(text)[0], key, secret)
    check_json(redact_text(text), key, secret)
    check_json(redact_data(text)[0], key, secret)
    check_json(redact_data({"stdout": text})[0]["stdout"], key, secret)


@pytest.mark.parametrize("key", KEYS)
def test_structured_data_value_is_redacted_at_any_depth(key):
    secret = synthetic()
    for value in (
        {key: secret, "n": 1},
        {"outer": [{key: secret}]},
        {"a": {"b": ({key: secret},)}},
        [[{key: secret, "keep": "visible-value"}]],
    ):
        out, changed = redact_data(value)
        assert changed and secret not in json.dumps(out)
        assert REDACTED_SECRET in json.dumps(out)
    out, _ = redact_data({"outer": [{key: secret, "user": "alice"}]})
    assert out == {"outer": [{key: REDACTED_SECRET, "user": "alice"}]}
    assert redact_data({"outer": [{key: secret}]})[0] != {"outer": [{key: secret}]}  # input not mutated


@pytest.mark.parametrize("key", ["password", "api_key"])
@pytest.mark.parametrize("value", [*STAND_INS, True, 3, None, 1.5])
def test_structured_data_stand_ins_and_non_strings_are_kept(key, value):
    data = {"outer": [{key: value}], key: value}
    out, changed = redact_data(data)
    assert out == data and not changed


def test_structured_data_redacts_dataclass_fields_and_nested_json_text():
    from dataclasses import dataclass

    @dataclass
    class Result:
        password: str
        stdout: str
        note: str = "plain"

    secret = synthetic()
    original = Result(secret, document("api_key", secret))
    out, changed = redact_data({"results": [original]})
    result = out["results"][0]
    assert changed and secret not in repr(out)
    assert result.password == REDACTED_SECRET and result.note == "plain"
    assert json.loads(result.stdout)["api_key"] == REDACTED_SECRET
    assert original.password == secret


def test_structured_data_redacts_mixed_case_and_dashed_keys():
    secret = synthetic()
    out, changed = redact_data({"Api-Key": secret, "nested": [{"DB-PASSWORD": secret}]})
    assert changed and secret not in json.dumps(out)


def test_structured_data_keeps_the_launch_identifier_the_ledger_reads_back():
    launch = {"spawn_token": "0123456789abcdef0123456789abcdef", "pid": 4242}
    assert redact_data({"details": launch}) == ({"details": launch}, False)


@pytest.mark.parametrize("key", KEYS)
def test_one_json_line_among_plain_text_is_redacted(key):
    secret = synthetic()
    text = f"starting\n{document(key, secret)}\ndone"
    for out in (redact_output(text, ()), redact_text(text)):
        assert secret not in out
        lines = out.split("\n")
        assert lines[0] == "starting" and lines[2] == "done"
        assert json.loads(lines[1])[key] == REDACTED_SECRET


def test_pretty_printed_and_nested_json_is_redacted():
    secret = synthetic()
    pretty = json.dumps({"db": {"password": secret, "host": "h"}, "items": [{"api_key": secret}]}, indent=2)
    out = redact_text(pretty)
    assert secret not in out and json.loads(out)["db"]["host"] == "h"
    inner = json.dumps({"stdout": json.dumps({"access_token": secret})})
    out = redact_output(inner, ())
    assert secret not in out and json.loads(json.loads(out)["stdout"])["access_token"] == REDACTED_SECRET


@pytest.mark.parametrize("key", ["password", "api_key"])
@pytest.mark.parametrize("value", [*STAND_INS, True, 3, None])
def test_stand_ins_and_non_strings_are_kept(key, value):
    text = document(key, value)
    assert redact_output(text, ()) == text
    assert redact_text(text) == text
    assert redact_data(text)[0] == text


@pytest.mark.parametrize("key", KEYS)
def test_stream_sanitizer_redacts_json_without_known_secrets(key):
    secret = synthetic()
    sanitizer = logfilter.StreamSanitizer(())
    raw = (document(key, secret) + "\nplain\n").encode()
    out = sanitizer.feed(raw[:11]) + sanitizer.feed(raw[11:]) + sanitizer.finish()
    first, plain = out.decode().split("\n")[:2]
    assert secret.encode() not in out and plain == "plain"
    assert json.loads(first)[key] == REDACTED_SECRET


def test_stream_sanitizer_redacts_a_pretty_printed_document_fed_in_pieces():
    secret = synthetic()
    raw = json.dumps({"db_password": secret, "ok": True}, indent=2).encode() + b"\n"
    sanitizer = logfilter.StreamSanitizer(())
    out = b"".join(sanitizer.feed(raw[i:i + 7]) for i in range(0, len(raw), 7)) + sanitizer.finish()
    assert secret.encode() not in out
    assert json.loads(out)["db_password"] == REDACTED_SECRET


@pytest.mark.parametrize("command", [
    "curl -u alice:{pw} https://h",
    "curl --user alice:{pw} https://h",
    "curl --user=alice:{pw} https://h",
    "curl -ualice:{pw} https://h",
    "curl --proxy-user alice:{pw} https://h",
    "curl --proxy-user=alice:{pw} https://h",
    "curl -U alice:{pw} https://h",
    "curl -Ualice:{pw} https://h",
    "curl -sS -u alice:{pw} https://h",
    "wget --user=alice:{pw} https://h",
])
def test_curl_credentials_in_every_option_spelling(command):
    assert command_has_secret(command.format(pw=synthetic()))
    assert command_has_secret(command.format(pw=synthetic()).split())
    for pw in ("$PW", "dummy-key", "${PW}"):
        assert not command_has_secret(command.format(pw=pw))


@pytest.mark.parametrize("command", [
    "curl -u alice https://h", "curl --user alice https://h", "curl --user=alice https://h",
    "curl -ualice https://h", "curl --proxy-user alice https://h", "curl --proxy-user=alice https://h",
])
def test_curl_user_without_a_password_is_not_a_secret(command):
    assert not command_has_secret(command)


# --- end to end ---------------------------------------------------------------------------------

def config(tmp_path: Path) -> Path:
    path = tmp_path / "pr1.toml"
    path.write_text(textwrap.dedent(f"""
        [runtime]
        worktree_root = "{tmp_path / 'worktrees'}"
        [roles.worker]
        provider_family = "openai"
        model = "codex-model"
        [domains.codebase_readonly]
        read_only = true
        capabilities = ["read", "search"]
        [domains.codebase_write]
        read_only = false
        capabilities = ["read", "search", "write_owned_source", "run_sandboxed_checks"]
        [domains.tests]
        read_only = false
        capabilities = ["read", "search", "write_owned_tests", "run_sandboxed_checks"]
        [domains.docs]
        read_only = false
        capabilities = ["read", "search", "write_owned_docs"]
        [domains.review]
        read_only = true
        capabilities = ["read", "search", "run_sandboxed_repro"]
    """))
    return path


@pytest.fixture
def squad(tmp_path, monkeypatch):
    for name in ("HOME", "XDG_CONFIG_HOME"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(name, str(tmp_path / name))
    monkeypatch.chdir(tmp_path)
    return tmp_path / "squad"


def asw(squad, capsys, tmp_path, *argv):
    extra = ["--config", str(config(tmp_path))] if argv[0] in ("start", "spawn") else []
    code = cli.main([argv[0], "--squad-dir", str(squad), *extra, *argv[1:]])
    captured = capsys.readouterr()
    return code, captured.out + captured.err


def files_with(root: Path, secret: str) -> list[str]:
    return [str(p.relative_to(root)) for p in root.rglob("*")
            if p.is_file() and secret.encode() in p.read_bytes()]


def test_worker_result_and_replayed_output_never_persist_json_credentials(squad, capsys, tmp_path):
    secret = synthetic()
    leaked = {k: secret for k in ("password", "db_password", "api_key", "access_token")}
    code, out = asw(squad, capsys, tmp_path, "start", "Objective", "--done", "done", "--mission-id", "m1")
    assert code == 0, out
    script = f"""
import json
secret = "s3" + "cr3t-" + "Xq9zLm4Vw"
doc = {{"password": secret, "db_password": secret, "api_key": secret, "access_token": secret}}
print(json.dumps(doc))
evidence = {{"mode": "REPLAY_VERIFIED", "command": "true", "exit_code": 0}}
print(json.dumps({{"role": "w", "status": "PASS", "summary": json.dumps(doc),
                  "claims": [{{"claim_id": "c1", "summary": json.dumps(doc), "verdict": "INCONCLUSIVE",
                              "evidence": evidence}}], "artifacts": [], "blocked_reason": None}}), flush=True)
"""
    code, out = asw(squad, capsys, tmp_path, "spawn", "w", "Do the task",
                    "--command-json", json.dumps([sys.executable, "-c", script]))
    assert code == 0, out
    code, out = asw(squad, capsys, tmp_path, "collect", "w", "--wall-timeout", "30")
    assert secret not in out
    asw(squad, capsys, tmp_path, "status", "--write-resume")
    assert code == 0, out
    assert files_with(squad, secret) == [], leaked


def test_verification_reason_with_json_output_is_redacted():
    from types import SimpleNamespace
    secret = synthetic()
    replay = SimpleNamespace(verdict="NOT_VERIFIED", reason="stdout: " + json.dumps({"access_token": secret}))
    payload = cli._verdict_payload("c1", replay, None)
    assert secret not in json.dumps(payload)
    assert REDACTED_SECRET in payload["reason"]
