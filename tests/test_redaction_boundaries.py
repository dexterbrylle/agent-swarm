"""Redaction keeps results readable, keeps ordinary text, and stays fast on hostile output."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from _isolation import git_ceiling  # noqa: F401
from asw import cli, logfilter
from asw.logfilter import StreamSanitizer
from asw.redact import REDACTED_SECRET, command_has_secret, redact_text, sensitive_env_values
from asw.schema import EventType
from asw.store import LedgerStore

BODY = ["MIIEowIBAAKCAQEA0synthetic1234567890abcdefABCDEF0123456789abcdefABCD",
        "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVphYmNkZWZnaGlqa2xtbm9wcXJzdHV2", "c2hvcnQ="]
KEY = ["-----BEGIN RSA PRIVATE KEY-----", *BODY, "-----END RSA PRIVATE KEY-----"]
OPAQUE = "Zq7vK2mX9pL4wR8tN3bY"


def stream(text, secrets=(), size=7):
    sanitizer, data = StreamSanitizer(secrets), text.encode()
    return b"".join([*(sanitizer.feed(data[i:i + size]) for i in range(0, len(data), size)),
                     sanitizer.finish()]).decode()


# --- JSON stays JSON --------------------------------------------------------


@pytest.mark.parametrize("value", [
    "OPENAI_API_KEY=\nGITHUB_TOKEN=\n", "ANTHROPIC_API_KEY:\trequired", "DB_PASSWORD=\\nnext", "GITHUB_TOKEN=\u2028x",
    'set OPENAI_API_KEY="abc123def456" then', "\n".join(KEY), "a C:\\new OPENAI_API_KEY=abc123def456\\",
])
@pytest.mark.parametrize("depth", [1, 2, 3])
def test_a_json_line_is_still_json_after_redaction(value, depth):
    text = value
    for _ in range(depth):
        text = json.dumps({"text": text, "n": 1})
    for out in (stream(text + "\n"), stream(text)):
        data = json.loads(out)
        assert data["n"] == 1
        for _ in range(depth - 1):
            data = json.loads(data["text"])
        assert not any(line in data["text"] for line in BODY) and "abc123def456" not in data["text"]


def test_a_secret_number_is_redacted_without_breaking_the_document():
    out = stream('{"pin":482915730164,"n":2}\n', ("482915730164",))
    assert json.loads(out) == {"pin": REDACTED_SECRET, "n": 2}


def test_a_result_that_quotes_an_example_env_file_is_collected(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    squad = tmp_path / "squad"
    LedgerStore.init(squad).append("m1", EventType.MISSION_INIT, {"objective": "o", "done_predicate": "d"})
    result = {"role": "w1", "status": "PASS", "claims": [],
              "summary": "Add to .env.example:\nOPENAI_API_KEY=\nGITHUB_TOKEN=\nANTHROPIC_API_KEY:\trequired"}
    command = json.dumps([sys.executable, "-c", f"print({json.dumps(result)!r})"])
    assert cli.main(["spawn", "w1", "x", "--squad-dir", str(squad), "--mission-id", "m1", "--command-json", command]) == 0
    assert cli.main(["collect", "w1", "--squad-dir", str(squad), "--mission-id", "m1"]) == 0
    done = [e for e in LedgerStore(squad).events("m1") if e.event_type is EventType.WORKER_COMPLETE]
    assert done[0].payload["result"]["summary"] == result["summary"]


# --- private keys behind a prefix -------------------------------------------


@pytest.mark.parametrize("prefix", [
    lambda n: "", lambda n: "    ", lambda n: f"{n + 8:6d}\t", lambda n: f"{n}→", lambda n: f"src/key.pem:{n}:",
    lambda n: "> ", lambda n: "+", lambda n: "-", lambda n: "- ", lambda n: f"2026-12-17T12:00:{n:02d}Z ",
    lambda n: f"src/key.pem{'-' if n > 1 else ':'}{n}{'-' if n > 1 else ':'}",
], ids=["plain", "indent", "cat-n", "arrow", "grep", "quote", "plus", "minus", "yaml", "time", "grep-context"])
@pytest.mark.parametrize("form", ["text", "json", "json in json", "cut off"])
def test_no_line_of_a_private_key_survives_a_line_prefix(prefix, form):
    lines = [prefix(n) + line for n, line in enumerate(KEY, 1)]
    if form == "cut off":
        lines = lines[:-2]
    text = "before\n" + "\n".join(lines) + "\nMore ordinary words, here.\n"
    for _ in range({"json": 1, "json in json": 2}.get(form, 0)):
        text = json.dumps({"text": text})
    for out in (redact_text(text, env={}), stream(text), stream(text, size=64)):
        assert not any(line in out for line in (BODY if form != "cut off" else BODY[:2]))
        assert "before" in out and "More ordinary words, here." in out


def test_a_pgp_private_key_block_is_redacted():
    text = ("-----BEGIN PGP PRIVATE KEY BLOCK-----\nVersion: GnuPG v2\n\n" + "\n".join(BODY)
            + "\n=aB3d\n-----END PGP PRIVATE KEY BLOCK-----\nafter\n")
    assert stream(text) == f"{REDACTED_SECRET}\nafter\n" == redact_text(text, env={})


def test_code_that_mentions_key_markers_is_kept():
    text = 'BEGIN = "-----BEGIN PRIVATE KEY-----"\ndef parse(text):\n    return text.split(BEGIN)\n'
    assert "def parse(text):\n    return text.split(BEGIN)\n" in stream(text)


# --- growing snapshots ------------------------------------------------------


@pytest.mark.parametrize("limit", [None, 200])
def test_partial_messages_do_not_spell_out_a_secret(monkeypatch, limit):
    if limit:
        monkeypatch.setattr(logfilter, "MAX_LINE", limit)
        monkeypatch.setattr(logfilter, "OVERLAP", limit)
    events = [{"type": "message_update", "message": {"text": "x" * 500 + OPAQUE[:n]}, "delta": OPAQUE[n - 1:n]}
              for n in range(1, len(OPAQUE) + 1)]
    end = {"type": "message_end", "message": {"text": "done"}}
    out = stream("".join(json.dumps(e, separators=(",", ":")) + "\n" for e in [*events, end]), (OPAQUE,))
    lines = [json.loads(line) for line in out.splitlines() if line]
    assert lines == [{"type": "message_update"}] * len(events) + [end]


# --- what is and is not a credential ----------------------------------------


@pytest.mark.parametrize("text", [
    f"DB_PASSWORD={OPAQUE}", f"x-api-key: {OPAQUE}", f"Authorization: token {OPAQUE}", f"https://{OPAQUE}@host/x",
    f"//registry.npmjs.org/:_authToken={OPAQUE}", "npm_" + "a1B2" * 9, "pypi-" + "AgEIcHlwaS5vcmc" * 4,
    f'"MY_SERVICE_TOKEN": "{OPAQUE}"', f"STRIPE_KEY={OPAQUE}", f"SECRET_KEY_BASE={OPAQUE}",
    "Authorization: Basic dXNlcjpwYXNzd29yZA==", "basic dXNlcjpwYXNzd29yZA==",
])
def test_recognizable_credentials_are_redacted(text):
    out = redact_text(text, env={})
    assert REDACTED_SECRET in out and OPAQUE not in out and redact_text(out, env={}) == out


@pytest.mark.parametrize("text", [
    "OPENAI_API_KEY=os.environ['OPENAI_API_KEY']", "OPENAI_API_KEY: string", "GITHUB_TOKEN:\n  required: true",
    "basic tests/test_login2.py", "class=sk-loading-spinner-container", "http://localhost:3000,admin@example.com",
    "OPENAI_API_KEY=$OPENAI_API_KEY", "GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}", "ANTHROPIC_API_KEY=dummy-key",
    "MAX_OUTPUT_TOKENS=200000", "CACHE_KEY=v1-build-2026", "ASW_SPAWN_TOKEN=abcdef123456", "git@github.com:o/r.git",
    "ssh://git@example.com/repo", "pytest tests/test_postgres.py",
])
def test_ordinary_text_is_kept(text):
    assert redact_text(text, env={"POSTGRES_PASSWORD": "postgres"}) == text


@pytest.mark.parametrize("command", [
    f"mysql --password {OPAQUE}", f"curl -H 'x-api-key: {OPAQUE}' https://h", f"curl -u bob:{OPAQUE} https://h",
    f"DB_PASSWORD={OPAQUE} pytest", f"sh -c 'tool --api-key {OPAQUE}'", f"tool --token={OPAQUE}",
])
def test_commands_with_credentials_are_refused(command):
    assert command_has_secret(command, env={})


@pytest.mark.parametrize("command", [
    "OPENAI_API_KEY=$OPENAI_API_KEY pytest", "OPENAI_API_KEY=dummy-key pytest", "mysql --password $DB_PASSWORD",
    "curl -H \"x-api-key: $KEY\" https://h", "curl -u bob:$PASS https://h", "pytest --password --verbose",
    "pytest tests/test_postgres.py", "python -m pytest -k 'token or password'",
])
def test_commands_with_references_are_accepted(command):
    assert not command_has_secret(command, env={"POSTGRES_PASSWORD": "postgres"})


def test_a_password_inside_any_url_variable_is_known():
    assert OPAQUE in sensitive_env_values({"AMQP_URL": f"amqp://user:{OPAQUE}@host/v"})


# --- hostile and unfinished output ------------------------------------------


@pytest.mark.parametrize("text", [
    "-----BEGIN PRIVATE KEY-----" * 10_000, "-----BEGIN " + "A " * 100_000, "Authorization" + " " * 200_000,
    "-eyJ" * 60_000, "eyJ" + "a" * 200_000 + ".eyJ", ".eyJ" * 60_000, "OPENAI_API_KEY" + " " * 200_000,
    "://" + "a" * 200_000, "://a:" * 50_000, "-----BEGIN PRIVATE KEY-----\n" + "A\n" * 100_000,
    "-----BEGIN PRIVATE KEY-----" + " A" * 100_000, "DB_PASSWORD" * 20_000, "\\" * 200_000 + "n",
    "OPENAI_API_KEY=" + "\\" * 200_000, "Authorization: Bearer " * 10_000,
], ids=lambda t: t[:14])
def test_hostile_text_is_redacted_in_linear_time(text):
    started = time.process_time()
    redact_text(text, env={})
    stream(text, size=65536)
    assert time.process_time() - started < 2.5  # quadratic patterns took from 5 seconds to minutes


def filtered(tmp_path, code, secrets=()):
    log = tmp_path / "log"
    with open(log, "wb") as out:
        proc = logfilter.start_filtered([sys.executable, "-c", code], secrets=secrets, stdout=out)
    return proc, log


def test_an_unfinished_line_of_a_closed_stream_does_not_hide_the_other_streams_progress(tmp_path):
    code = ("import os,sys,time\nos.write(1,b'result'); os.close(1)\n"
            "for n in range(40):\n    os.write(2,b'step %d\\n'%n); time.sleep(0.05)\n")
    proc, log = filtered(tmp_path, code)
    try:
        deadline = time.monotonic() + 10
        while b"step 3" not in log.read_bytes():
            assert proc.poll() is None and time.monotonic() < deadline, "progress was hidden until the end"
            time.sleep(0.02)
    finally:
        proc.wait(timeout=20)
    assert b"result\n" in log.read_bytes()


def test_the_worker_does_not_start_when_the_known_secrets_never_arrive(tmp_path):
    ran, (read, write) = tmp_path / "ran", os.pipe()
    os.close(write)
    argv = logfilter.filter_command([sys.executable, "-c", f"open({str(ran)!r},'w')"], secrets_fd=read)
    done = subprocess.run(argv, pass_fds=(read,), stdin=subprocess.DEVNULL, capture_output=True, timeout=20)
    os.close(read)
    assert done.returncode == logfilter.START_FAILED and not Path(ran).exists()


def test_a_secret_across_withheld_text_is_not_half_released(monkeypatch):
    monkeypatch.setattr(logfilter, "MAX_LINE", 2000)
    monkeypatch.setattr(logfilter, "OVERLAP", 1000)
    for shift in range(0, 60, 3):
        text = "sk-ant-" + "a1" * 4000 + "x" * shift + OPAQUE + " tail\n"
        out = stream(text, (OPAQUE,), size=100)
        assert not any(OPAQUE[n:n + 6] in out for n in range(len(OPAQUE) - 5)), shift
