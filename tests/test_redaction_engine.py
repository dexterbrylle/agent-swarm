"""The one redaction engine: what it finds, what it leaves alone, and what it does to JSON."""

from __future__ import annotations

import json
import random

import pytest

from asw.redact import (
    REDACTED_SECRET,
    command_has_secret,
    contains_secret,
    redact_data,
    redact_screen,
    redact_text,
    sensitive_env_values,
)

TOKEN = "sk-ant-synthetic-ABCDEFGH1234"
LITERAL = 'lit"eral\nsecond-line-value-99'
ENV = {"X_API_KEY": LITERAL, "ANTHROPIC_API_KEY": "plainliteral-7777"}
PEM = "-----BEGIN RSA PRIVATE KEY-----\nMIIabcdef1234567890\nAAAAbbbbCCCC\n-----END RSA PRIVATE KEY-----"


@pytest.mark.parametrize("text, secret", [
    (json.dumps({"t": "a\n" + TOKEN}), TOKEN),
    (json.dumps(json.dumps({"t": "a\n" + TOKEN})), TOKEN),
    (f"\x1b[31m{TOKEN}\x1b[0m", TOKEN),
    ('{"OPENAI_API_KEY": "abcdef999999"}', "abcdef999999"),
    (json.dumps('{"OPENAI_API_KEY": "abcdef999999"}'), "abcdef999999"),
    (json.dumps("x\nOPENAI_API_KEY=abcdef999999"), "abcdef999999"),
    (json.dumps("x\nAuthorization: Bearer abcdefabcdefabcdef"), "abcdefabcdefabcdef"),
    (json.dumps({"k": LITERAL}), "second-line-value-99"),
    (json.dumps(json.dumps({"k": LITERAL})), "second-line-value-99"),
    ("only second-line-value-99 here", "second-line-value-99"),
    (PEM, "MIIabcdef"),
    (PEM.rsplit("\n", 1)[0], "AAAAbbbbCCCC"),
    (json.dumps({"k": PEM, "role": "r"}), "MIIabcdef"),
    (json.dumps({"k": PEM.rsplit("\n", 1)[0], "role": "r"}), "AAAAbbbbCCCC"),
    ("https://user:hunter22@host/x", "hunter22"),
])
def test_found_and_json_stays_json(text, secret):
    out = redact_text(text, env=ENV)
    assert secret not in out and REDACTED_SECRET in out
    assert redact_text(out, env=ENV) == out and not contains_secret(out, env=ENV)
    if text[0] in '{"':
        assert type(json.loads(out)) is type(json.loads(text))
        if '"role"' in text and text[0] == "{":
            assert json.loads(out)["role"] == "r"


@pytest.mark.parametrize("text", [
    "use basic authentication here, and bearer authentication there",
    "commit 971d448aa0b1c2d3e4f5a6b7c8d9e0f1a2b3c4d5 ran pytest -q",
    "the task-runner-for-long-running-background-jobs and disk-usage-of-the-main-volume",
    "a -----BEGIN CERTIFICATE----- is public",
    "OPENAI_API_KEY is unset",
    "max_tokens=200000 total_tokens: 1234567",
])
def test_ordinary_text_is_untouched(text):
    assert redact_text(text, env=ENV) == text


def test_an_unterminated_key_does_not_swallow_what_follows():
    out = redact_text(PEM.rsplit("\n", 1)[0] + '\n{"role": "r"}\nnext words here', env={})
    assert out == REDACTED_SECRET + '\n{"role": "r"}\nnext words here'


@pytest.mark.parametrize("value", ["http://[a:synthpass99@h", "http://u:synthpass99@[::1", "u:synthpass99@h"])
@pytest.mark.parametrize("name", ["HTTP_PROXY", "All_Proxy"])
def test_a_malformed_or_oddly_named_proxy_is_still_redacted(name, value):
    assert "synthpass99" not in redact_text("got synthpass99 back", env={name: value})


def test_values_that_are_no_credential_are_not_targets():
    env = {"START_PWD": "/Users/x/project", "DATABASE_URL": "sqlite:///data.db", "TEST_DSN": "host=localhost dbname=x"}
    assert sensitive_env_values(env) == ()
    assert "hunter22xx" in "".join(sensitive_env_values({"DATABASE_URL": "postgres://u:hunter22xx@h/db"}))


def test_dictionary_keys_are_redacted_too():
    out, changed = redact_data({TOKEN: 1, "ok": [TOKEN]}, env={})
    assert changed and TOKEN not in json.dumps(out) and out["ok"] == [REDACTED_SECRET]


@pytest.mark.parametrize("command", [
    f"curl -H 'x-api-key: {TOKEN}' https://h", ["curl", "-H", f"x-api-key: {TOKEN}"],
    "curl 'sk-ant-'synthetic-ABCDEFGH1234",  # only the parsed argument holds the token
    "MY_DB_PASSWORD=hunter22 pytest", ["env", "MY_DB_PASSWORD=hunter22", "pytest"],
    "echo plainliteral-'7777'",
])
def test_commands_are_checked_as_text_and_as_arguments(command):
    assert command_has_secret(command, env=ENV)


@pytest.mark.parametrize("command", [
    "MY_DB_PASSWORD=$DB_PASSWORD pytest", "pytest -k 'basic authentication'", ["pytest", "-q"], "echo 'unbalanced",
    "make TOKEN= test",
])
def test_ordinary_commands_pass(command):
    assert not command_has_secret(command, env=ENV)


@pytest.mark.parametrize("width", [7, 20, 41])
def test_secrets_wrapped_by_a_terminal(width):
    text = f'start {{"a": "{TOKEN}", "b": "plainliteral-7777", "role": "r"}} end'
    screen = "\n".join(text[i:i + width] for i in range(0, len(text), width))
    out = redact_screen(screen, env=ENV)
    joined = out.replace("\n", "")
    assert TOKEN not in joined and "plainliteral-7777" not in joined
    assert '"role": "r"} end' in joined and joined.startswith("start {")


def test_a_screen_that_starts_or_ends_inside_a_known_secret():
    out = redact_screen("literal-7777 then text then plainlite", env=ENV)
    assert "7777" not in out and "plainlite" not in out and "then text then" in out


def test_random_placement_never_leaks():
    rng = random.Random(7)
    for _ in range(400):
        pieces = [rng.choice([TOKEN, "plainliteral-7777", PEM, " ", "\n", '"', ",", "word ", "x=", "\\n"])
                  for _ in range(rng.randint(1, 12))]
        text = "".join(pieces)
        out = redact_text(text, env=ENV)
        assert "plainliteral-7777" not in out and "MIIabcdef" not in out
        assert redact_text(out, env=ENV) == out
        assert redact_text(json.dumps(text), env=ENV).count('"') >= 2 and json.loads(redact_text(json.dumps(text), env=ENV))
