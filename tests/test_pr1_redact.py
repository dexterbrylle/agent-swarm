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


@pytest.mark.parametrize("command", ["curl -u bob:'' https://h", ["curl", "-u", "bob:''"],
                                     ["curl", '--user=bob:""']])
def test_curl_empty_password_is_not_a_secret(command):
    assert not command_has_secret(command)


def test_a_json_string_ending_in_a_key_does_not_pair_with_the_next_string():
    secret = synthetic()
    text = json.dumps({"a": "password='", "b": f"token={secret}", "c": "'"})
    assert json.loads(redact_output(text, ())) == {"a": "password='", "b": f"token={REDACTED_SECRET}", "c": "'"}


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


# --- JSON layouts the text scanner does not match ----------------------------------------------

def layouts(key: str, value: str) -> dict[str, str]:
    """Valid JSON documents with the same string under ``key``, written so that no scanner pattern fits."""
    q = json.dumps(value)
    return {
        "wide": '{"%s":%s%s}' % (key, " " * 12, q),
        "tabs": '{"%s"\t\t\t\t\t\t\t\t\t\t:\t\t\t\t\t\t\t\t\t\t%s}' % (key, q),
        "wide_before": '{"%s"%s:%s}' % (key, " " * 20, q),
        "newline": '{\n  "%s":\n    %s\n}' % (key, q),
        "crlf": '{\r\n  "%s"\r\n  :\r\n  %s\r\n}' % (key, q),
    }


LAYOUT_NAMES = list(layouts("password", "x"))


@pytest.mark.parametrize("layout", LAYOUT_NAMES)
@pytest.mark.parametrize("key", KEYS)
def test_unusual_whitespace_never_hides_a_credential(key, layout):
    secret, text = synthetic(), layouts(key, synthetic())[layout]
    for out in (redact_output(text, ()), redact_secrets(text)[0], redact_text(text), redact_data(text)[0]):
        check_json(out, key, secret)
    assert redact_data({"stdout": text})[0]["stdout"] != text


@pytest.mark.parametrize("value", ["abc12", "k9", "x", "p@ss", "12345"])
@pytest.mark.parametrize("key", ["password", "token", "api_key", "PASSWORD", "Api-Key", "secret"])
def test_short_values_under_credential_keys_are_redacted(key, value):
    plain = {"user": "alice", key: value}
    for text in (json.dumps({key: value}), json.dumps(plain, indent=2),
                 json.dumps(plain, indent=2).replace(": ", ":\n    ")):
        for out in (redact_output(text, ()), redact_secrets(text)[0], redact_text(text), redact_data(text)[0]):
            assert json.loads(out)[key] == REDACTED_SECRET
            assert json.loads(out).get("user", "alice") == "alice"
    assert redact_data({key: value})[0] == {key: REDACTED_SECRET}


@pytest.mark.parametrize("layout", LAYOUT_NAMES)
@pytest.mark.parametrize("value", ["", "$DB_PASSWORD", "${API_KEY}", "dummy-key", "changeme", "<redacted>",
                                    REDACTED_SECRET, "***"])
def test_stand_ins_stay_in_every_layout(layout, value):
    text = layouts("password", value)[layout]
    for out in (redact_output(text, ()), redact_secrets(text)[0], redact_text(text), redact_data(text)[0]):
        assert json.loads(out) == json.loads(text)


@pytest.mark.parametrize("value", ["true", "3", "null", "1.5"])
def test_non_strings_stay_in_every_layout(value):
    for text in ('{"password":%s%s}' % (" " * 12, value), '{\n "token":\n %s\n}' % value):
        assert redact_output(text, ()) == text and redact_text(text) == text


@pytest.mark.parametrize("line", [*layouts("db_password", "s3" + "cr3t-" + "Xq9zLm4Vw").values(),
                                  '{"token": "s3cr3t-Xq9zLm4Vw"}', '{"token": "abc12"}'])
def test_json_line_with_unusual_layout_among_plain_text(line):
    one_line = line.replace("\r\n", " ").replace("\n", " ")
    text = f"starting\n{one_line}\ndone"
    for out in (redact_output(text, ()), redact_text(text)):
        lines = out.split("\n")
        assert lines[0] == "starting" and lines[2] == "done"
        assert REDACTED_SECRET in lines[1] and "Xq9zLm4Vw" not in out and "abc12" not in out
        json.loads(lines[1])


def test_text_without_a_credential_name_is_returned_untouched():
    for text in ('{"user":   "alice",\n "n": 1}', "plain output\nnothing here", '[1, 2, {"a":"b"}]'):
        assert redact_output(text, ()) == text
        assert redact_text(text) == text


def stream(sanitizer, raw: bytes, size: int) -> bytes:
    out = b"".join(sanitizer.feed(raw[i:i + size]) for i in range(0, len(raw), size))
    return out + sanitizer.finish()


@pytest.mark.parametrize("size", [1, 3, 7, 16, 4096])
@pytest.mark.parametrize("layout", LAYOUT_NAMES)
@pytest.mark.parametrize("key", ["password", "api_key", "Api-Key"])
def test_stream_sanitizer_handles_every_layout_in_pieces(key, layout, size):
    secret = synthetic()
    raw = (layouts(key, secret)[layout] + "\nplain\n").encode()
    out = stream(logfilter.StreamSanitizer(()), raw, size)
    assert secret.encode() not in out
    assert out.decode().rstrip().endswith("plain")
    assert REDACTED_SECRET in out.decode()


@pytest.mark.parametrize("size", [1, 5, 11, 4096])
def test_stream_sanitizer_redacts_a_pretty_printed_document_with_short_values(size):
    data = {"user": "alice", "db": {"password": "abc12", "api_key": "k9"}, "items": [{"token": "t0k"}]}
    for text in (json.dumps(data, indent=4), json.dumps(data, indent=4).replace(": ", ":\n"),
                 json.dumps(data, indent=2).replace(": ", ":" + " " * 12)):
        out = stream(logfilter.StreamSanitizer(()), text.encode() + b"\n", size)
        parsed = json.loads(out)
        assert parsed["user"] == "alice"
        assert parsed["db"] == {"password": REDACTED_SECRET, "api_key": REDACTED_SECRET}
        assert parsed["items"] == [{"token": REDACTED_SECRET}]


@pytest.mark.parametrize("size", [1, 4, 9, 4096])
def test_stream_sanitizer_keeps_stand_ins_and_other_lines(size):
    text = '{\n  "password":\n    "changeme",\n  "token": "${TOKEN}",\n  "n":\n    3\n}\n'
    out = stream(logfilter.StreamSanitizer(()), text.encode(), size)
    assert json.loads(out) == json.loads(text)


# --- the matrix: keys x spellings x layouts x entry points ---------------------------------------
# A key is a credential by what it decodes to, so every spelling of it must be caught in every layout.

def spell(key: str, how: str) -> str:
    """``key`` as JSON text may write it: plain, one character escaped, every character escaped (lower, upper hex)."""
    if how == "plain":
        return key
    if how == "one":
        return key[:2] + "\\u%04x" % ord(key[2]) + key[3:]
    template = "\\u%04x" if how == "all" else "\\u%04X"
    return "".join(template % ord(char) for char in key)


SPELLINGS = ["plain", "one", "all", "ALL"]
STREAM_SIZES = [1, 7, 4096]


def outputs(text: str):
    """``(entry point, redacted text)`` for every way asw redacts text, the stream filter at three chunk sizes too."""
    yield "redact_output", redact_output(text, ())
    yield "redact_secrets", redact_secrets(text)[0]
    yield "redact_text", redact_text(text)
    yield "redact_data", redact_data(text)[0]
    yield "redact_data_nested", redact_data({"a": [{"stdout": text}]})[0]["a"][0]["stdout"]
    for size in STREAM_SIZES:
        yield f"stream_{size}", stream(logfilter.StreamSanitizer(()), (text + "\n").encode(), size).decode().rstrip("\n")


def json_layouts(raw_key: str, plain_key: str, value: str) -> dict[str, str]:
    """JSON documents holding ``value`` under a key written as ``raw_key``, some with a repeated key."""
    q = json.dumps(value)
    return {
        **layouts(raw_key, value),
        "compact": '{"%s":%s}' % (raw_key, q),
        "pretty": '{\n  "user": "alice",\n  "%s": %s,\n  "n": 1\n}' % (raw_key, q),
        "nested": '{"a":[{"b":{"%s":%s}}],"n":1}' % (raw_key, q),
        "dup_escaped_first": '{"%s":%s,"%s":null}' % (raw_key, q, plain_key),
        "dup_escaped_last": '{"%s":null,"%s":%s}' % (plain_key, raw_key, q),
        "dup_same_spelling": '{"%s":%s,"%s":"other-Xq9zLm4Vw"}' % (raw_key, q, raw_key),
        "embedded": json.dumps({"stdout": '{"%s":%s}' % (raw_key, q)}),
    }


JSON_LAYOUT_NAMES = list(json_layouts("password", "password", "x"))


@pytest.mark.parametrize("layout", JSON_LAYOUT_NAMES)
@pytest.mark.parametrize("how", SPELLINGS)
@pytest.mark.parametrize("key", KEYS)
def test_matrix_json_credential_is_redacted_in_every_spelling_layout_and_entry_point(key, how, layout):
    secret = synthetic()
    text = json_layouts(spell(key, how), key, secret)[layout]
    for entry, out in outputs(text):
        assert secret not in out, (entry, out)
        assert "other-Xq9zLm4Vw" not in out, (entry, out)
        assert REDACTED_SECRET in out, (entry, out)
        if not entry.startswith("stream"):
            json.loads(out)  # still a document


@pytest.mark.parametrize("how", SPELLINGS)
@pytest.mark.parametrize("key", KEYS)
def test_matrix_one_json_line_among_plain_text_with_an_escaped_key(key, how):
    secret = synthetic()
    line = '{"%s": "%s", "u": 1}' % (spell(key, how), secret)
    text = f"starting\n{line}\ndone"
    for entry, out in outputs(text):
        assert secret not in out, (entry, out)
        lines = out.split("\n")
        assert lines[0] == "starting" and lines[-1] == "done", (entry, out)
        json.loads(lines[1])


@pytest.mark.parametrize("how", SPELLINGS)
@pytest.mark.parametrize("key", KEYS)
def test_matrix_pretty_printed_document_one_line_at_a_time(key, how):
    """The stream filter sees one line of a pretty-printed document at a time; a value may sit on the next line."""
    secret = synthetic()
    for sep in (": ", ":\n    ", ":\n\n  "):
        text = '{\n  "user": "alice",\n  "%s"%s"%s",\n  "n": 1\n}' % (spell(key, how), sep, secret)
        for entry, out in outputs(text):
            assert secret not in out, (entry, out)
            assert "alice" in out, (entry, out)


def test_escaped_duplicate_key_reproduction():
    secret = synthetic()
    for text in ('{"pass\\u0077ord":"%s","password":null}' % secret,
                 '{"pass\\u0077ord":"%s","password":"%s"}' % (secret, secret + "2")):
        for entry, out in outputs(text):
            assert secret not in out, (entry, out)


@pytest.mark.parametrize("value", ["", "$DB_PASSWORD", "${API_KEY}", "dummy-key", "changeme", "<redacted>",
                                    REDACTED_SECRET, "***"])
@pytest.mark.parametrize("how", SPELLINGS)
def test_matrix_stand_ins_stay_under_escaped_keys(how, value):
    for layout, text in json_layouts(spell("password", how), "password", value).items():
        if layout.startswith("dup_same") or layout == "embedded":
            continue
        for entry, out in outputs(text):
            if not entry.startswith("stream"):
                assert json.loads(out) == json.loads(text), (entry, layout, out)


# --- key: value text, any case --------------------------------------------------------------------

TEXT_KEYS = ["password", "db_password", "api_key", "access_token", "PASSWORD", "Api-Key", "client_secret",
             "refresh_token", "secret", "token", "auth_token", "private_key", "DB_PASSWORD", "API_KEY", "Token"]


def text_layouts(key: str, value: str) -> dict[str, str]:
    return {
        "colon": f"{key}: {value}",
        "colon_quoted": f'{key}: "{value}"',
        "colon_single": f"{key}: '{value}'",
        "colon_tight": f"{key}:{value}",
        "equals": f"{key} = {value}",
        "equals_tight": f"{key}={value}",
        "equals_quoted": f'{key} = "{value}"',
        "indented": f"    {key}: {value}",
        "tabbed": f"{key}\t=\t{value}",
        "export": f"export {key}={value}",
        "trailing_comment": f"{key}: {value}  # set by ops",
        "in_sentence": f"login failed, {key}: {value}",
    }


TEXT_LAYOUT_NAMES = list(text_layouts("password", "x"))


@pytest.mark.parametrize("value", [synthetic(), "p@ss1", "abc12"])
@pytest.mark.parametrize("layout", TEXT_LAYOUT_NAMES)
@pytest.mark.parametrize("key", TEXT_KEYS)
def test_matrix_key_value_lines_are_redacted_in_every_layout_and_entry_point(key, layout, value):
    text = "starting\n" + text_layouts(key, value)[layout] + "\ndone"
    for entry, out in outputs(text):
        assert value not in out, (entry, out)
        lines = out.split("\n")
        assert lines[0] == "starting" and lines[-1] == "done", (entry, out)
        assert REDACTED_SECRET in lines[1], (entry, out)


NON_STRINGS = ("true", "false", "null", "3", "None", "~")


@pytest.mark.parametrize("layout", TEXT_LAYOUT_NAMES)
@pytest.mark.parametrize("value", ["changeme", "dummy-key", "$DB_PASSWORD", "${API_KEY}", "<redacted>",
                                    REDACTED_SECRET, "***", *NON_STRINGS])
@pytest.mark.parametrize("key", ["password", "api_key", "DB_PASSWORD"])
def test_matrix_key_value_stand_ins_and_non_strings_are_kept(key, layout, value):
    if layout in ("colon_quoted", "colon_single", "equals_quoted") and value in NON_STRINGS:
        return  # a quoted word is a string
    text = text_layouts(key, value)[layout]
    for entry, out in outputs(text):
        assert out == text, (entry, out)


@pytest.mark.parametrize("line", [
    "max_tokens: 4096", "token_count: 1234567", "key: abcdefgh12", "username: alice1234", "keyboard = qwertz12",
    "spawn_token=0123456789abcdef0123456789abcdef", "password_hint: abc12345", "monkey: banana12",
    "token = parse(line)", "password = getpass()", "secret = secret_value", "password: required",
    "if password == 'abc12345':", "password != stored1234",
])
def test_matrix_other_lines_are_left_alone(line):
    text = f"first\n{line}\nlast"
    for entry, out in outputs(text):
        assert out == text, (entry, out)


@pytest.mark.parametrize("size", STREAM_SIZES)
def test_key_value_lines_in_a_stream_with_other_output(size):
    secret = synthetic()
    text = f'a\npassword: {secret}\nb\ndb_password: "{secret}"\nc\napi_key = {secret}\nd\n'
    out = stream(logfilter.StreamSanitizer(()), text.encode(), size).decode()
    assert secret not in out and out.split("\n")[::2][:4] == ["a", "b", "c", "d"]
    assert out.count(REDACTED_SECRET) == 3


def test_source_code_assigning_a_credential_name_is_not_refused():
    from asw.redact import contains_secret
    assert not contains_secret('token = "sk-ant-"')
    assert not command_has_secret(["python", "-c", 'token = "sk-ant-" + "x"'])


def test_worker_running_and_result_payloads_round_trip_unchanged():
    spawn_token = "0123456789abcdef0123456789abcdef"
    running = {"pid": 4242, "pgid": 4242, "pid_start": "987654321", "spawn_token": spawn_token,
               "log_path": "/tmp/mission-1/worker.log", "terminal_id": "term-17", "dispatch_mode": "herdr-core"}
    result = {"role": "w", "status": "PASS", "summary": "done",
              "claims": [{"claim_id": "P01", "summary": "ok", "verdict": "VERIFIED",
                          "evidence": {"command": "true", "mode": "REPLAY_VERIFIED", "exit_code": 0}}],
              "artifacts": ["src/asw/redact.py"], "blocked_reason": None,
              "tokens_used": 123456, "cost_usd": 1.25}
    for payload in (running, result):
        assert redact_data(payload) == (payload, False)
        text = json.dumps(payload)
        assert redact_output(text + "\n", ()) == text + "\n"
        for entry, out in outputs(text):
            assert out == text, (entry, out)


@pytest.mark.parametrize("line", [
    "password: 123456", "PASSWORD=1234567", "token = 1234567890", "api_key: 1.5e12",
    "spawn_token: 0123456789abcdef0123456789abcdef",
    "spawn_token = 0123456789abcdef0123456789abcdef",
    "SPAWN_TOKEN=0123456789abcdef0123456789abcdef",
])
def test_numeric_values_and_launch_identifiers_round_trip_in_key_value_lines(line):
    for entry, out in outputs(line):
        assert out == line, (entry, out)


# --- curl/wget credentials in output text ------------------------------------------------------

CURL_AND_WGET_SPELLINGS = [
    "curl -u alice:{pw} https://h",
    "curl --user alice:{pw} https://h",
    "curl --user=alice:{pw} https://h",
    "curl -ualice:{pw} https://h",
    "curl --proxy-user alice:{pw} https://h",
    "curl --proxy-user=alice:{pw} https://h",
    "curl -U alice:{pw} https://h",
    "curl -Ualice:{pw} https://h",
    "curl -sS -u alice:{pw} https://h",
    "wget --user alice:{pw} https://h",
    "wget --user=alice:{pw} https://h",
]


@pytest.mark.parametrize("spelling", CURL_AND_WGET_SPELLINGS)
def test_curl_credentials_in_output_are_redacted_in_every_spelling(spelling):
    secret, line = synthetic(), spelling.format(pw=synthetic())
    assert command_has_secret(line)
    for text in (line, f"worker ran: {line}", json.dumps({"command": line}), f"start\n{line}\nend"):
        for entry, out in outputs(text):
            assert secret not in out, (entry, out)
            assert "alice:" in out, (entry, out)
            assert REDACTED_SECRET in out, (entry, out)
            assert "https://h" in out, (entry, out)


@pytest.mark.parametrize("spelling", CURL_AND_WGET_SPELLINGS)
@pytest.mark.parametrize("password", ["$PW", "${PW}", "dummy-key", "changeme", "***"])
def test_curl_stand_in_passwords_in_output_stay(spelling, password):
    line = spelling.format(pw=password)
    assert not command_has_secret(line)
    for entry, out in outputs(line):
        assert out == line, (entry, out)


@pytest.mark.parametrize("line", [
    "curl -u alice https://h",
    "curl --user alice https://h",
    "curl --user=alice https://h",
    "curl -ualice https://h",
    "curl --proxy-user alice https://h",
    "curl --proxy-user=alice https://h",
    "curl -U alice https://h",
    "curl -Ualice https://h",
    "wget --user=alice https://h",
])
def test_curl_missing_password_in_output_stays(line):
    assert not command_has_secret(line)
    for entry, out in outputs(line):
        assert out == line, (entry, out)


# --- spawn_token exemption needs asw's token format -------------------------------------------

SPAWN_TOKEN_HEX = "0123456789abcdef0123456789abcdef"


@pytest.mark.parametrize("key", ["spawn_token", "SPAWN_TOKEN", "Spawn-Token"])
def test_spawn_token_valid_hex_is_kept_everywhere(key):
    data = {"pid": 4242, key: SPAWN_TOKEN_HEX}
    assert redact_data(data) == (data, False)
    for text in (json.dumps(data), f"{key}: {SPAWN_TOKEN_HEX}", f"{key}={SPAWN_TOKEN_HEX}"):
        for entry, out in outputs(text):
            assert out == text, (entry, out)


@pytest.mark.parametrize("value", [
    "s3" + "cr3t-" + "Xq9zLm4Vw",
    "0123456789ABCDEF0123456789ABCDEF",
    "0123456789abcdef0123456789abcde",
    "0123456789abcdef0123456789abcdef0",
    "g123456789abcdef0123456789abcdef",
    "0123456789abcdef-0123456789abcdef",
    "a1b2c3d4",
])
@pytest.mark.parametrize("key", ["spawn_token", "SPAWN_TOKEN", "Spawn-Token"])
def test_spawn_token_other_value_is_redacted_everywhere(key, value):
    assert redact_data({key: value}) == ({key: REDACTED_SECRET}, True)
    text = json.dumps({key: value})
    for entry, out in outputs(text):
        assert value not in out, (entry, out)
        assert REDACTED_SECRET in out, (entry, out)
        if not entry.startswith("stream"):
            assert json.loads(out)[key] == REDACTED_SECRET
    line = f"{key}: {value}"
    for entry, out in outputs(line):
        assert value not in out, (entry, out)
        assert REDACTED_SECRET in out, (entry, out)


# --- key: value text inside a JSON string, as harness logs carry tool output ---------------------

@pytest.mark.parametrize("line", [
    "password: {}", "db_password={}", "client_secret: '{}'", 'password = "{}"', 'password: "{}"  # set by ops',
    "starting\n  api_key: {}\ndone", "password: {}[x]!", "password: ab<c>{}",
])
def test_key_value_secret_inside_a_json_string_is_redacted(line):
    secret = synthetic()
    text_with_secret = line.format(secret)
    for document in ({"content": text_with_secret}, {"a": [{"b": [1, text_with_secret]}], "n": 1.5},
                     {"stdout": json.dumps({"content": text_with_secret})}):
        expected = redact_data(document)[0]
        assert secret not in json.dumps(expected)
        for entry, out in outputs(json.dumps(document)):
            assert json.loads(out) == expected, (entry, out)


@pytest.mark.parametrize("code", [
    "token = get_token()", "def login(user: str, password: str) -> None:", 'api_key=os.environ["X"]',
    "password: Optional[str] = None", 'token = data["token"]', "token = tokens[0]",
    "password = request.form['password']", "secret: Record<string, string>", "let token: Option<String> = None;",
    "password: &str,", "self.password = password", "password: required", "Enter password: ", "key: value",
    "-password = old_password\n+password = new_password", "the secret: nobody knows", "const apiKey = await getKey();",
    "secrets: tuple[str, ...]", "secrets: dict[str, int] = {}", "def f(secrets: dict[str, list[int]]) -> None:",
])
def test_source_code_inside_a_json_string_is_left_byte_for_byte(code):
    text = json.dumps({"content": code, "note": "password and token docs"}, separators=(", ", " : "))
    for entry, out in outputs(text):
        assert out == text, (entry, out)


@pytest.mark.parametrize("tail", ["[x]!qq", "[x,qq]", "[x, 9qq]", "[x, qq!9]", "[x, ...qq"])
def test_a_password_that_only_starts_like_a_subscript_is_redacted(tail):
    secret = "Zq9" + "abcdef123456"  # an identifier, as the part before a subscript's [ is
    assert secret not in redact_output(json.dumps({"content": f"password: {secret}{tail}"}), ())
