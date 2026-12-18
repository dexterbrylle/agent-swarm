"""RD: combined curl options and short explicit Authorization credentials."""

from __future__ import annotations

import json

import pytest

from asw import logfilter
from asw.redact import (
    REDACTED_SECRET,
    command_has_secret,
    redact_data,
    redact_output,
    redact_secrets,
    redact_text,
)


def synthetic() -> str:
    return "s3" + "cr3t-" + "Q9xLm2Vb"


def bearer_value() -> str:
    return "Z8v" + "3x9f2"


def basic_value() -> str:
    return "Ym9i" + "OnB3"


def stream(sanitizer, raw: bytes, size: int) -> bytes:
    out = b"".join(sanitizer.feed(raw[i:i + size]) for i in range(0, len(raw), size))
    return out + sanitizer.finish()


def filters(text: str):
    yield "redact_output", redact_output(text, ())
    yield "redact_secrets", redact_secrets(text, env={})[0]
    yield "redact_text", redact_text(text, env={})
    yield "redact_data", redact_data(text, env={})[0]
    for size in (1, 7, 4096):
        yield f"stream_{size}", stream(
            logfilter.StreamSanitizer(()), (text + "\n").encode(), size).decode().rstrip("\n")


CURL_CLUSTERS = [
    "curl -Nu alice:{pw} https://h",
    "curl -sSu alice:{pw} https://h",
    "curl -Nualice:{pw} https://h",
    "curl -kNu alice:{pw} https://h",
    "curl -NU alice:{pw} https://h",
    "curl -sSU alice:{pw} https://h",
    "curl -NUalice:{pw} https://h",
    "curl -kNU alice:{pw} https://h",
]


@pytest.mark.parametrize("spelling", CURL_CLUSTERS)
def test_combined_curl_short_user_option_is_a_secret(spelling):
    secret = synthetic()
    line = spelling.format(pw=secret)
    assert command_has_secret(line, env={})
    assert command_has_secret(line.split(), env={})
    for entry, out in filters(line):
        assert secret not in out, (entry, out)
        assert "alice:" in out, (entry, out)
        assert REDACTED_SECRET in out, (entry, out)
        assert "https://h" in out, (entry, out)


@pytest.mark.parametrize("line", [
    "curl -ou alice:{pw} https://h",
    "curl -Nou alice:{pw} https://h",
])
def test_short_option_taking_an_argument_before_u_is_not_a_credential(line):
    text = line.format(pw=synthetic())
    assert not command_has_secret(text, env={})
    for entry, out in filters(text):
        assert out == text, (entry, out)


@pytest.mark.parametrize("spelling", [
    "curl -Nu alice:{pw} https://h",
    "curl -sSu alice:{pw} https://h",
    "curl -NU alice:{pw} https://h",
])
@pytest.mark.parametrize("value", ["$PW", "${PW}", "dummy-key", "changeme", "***", ""])
def test_combined_curl_short_user_option_stand_ins_stay(spelling, value):
    line = spelling.format(pw=value)
    if value == "":
        line = line.replace("alice:", "alice")
    assert not command_has_secret(line, env={})
    for entry, out in filters(line):
        assert out == line, (entry, out)


AUTH_HEADERS = [
    ("Authorization", "Basic", basic_value),
    ("Authorization", "Bearer", bearer_value),
    ("authorization", "bearer", bearer_value),
    ("AUTHORIZATION", "BASIC", basic_value),
    ("Proxy-Authorization", "Basic", basic_value),
    ("proxy-authorization", "bearer", bearer_value),
]


@pytest.mark.parametrize("name,scheme,make_secret", AUTH_HEADERS)
def test_explicit_auth_header_short_value_is_secret(name, scheme, make_secret):
    value = make_secret()
    line = f"{name}: {scheme} {value}"
    assert command_has_secret(line, env={})
    assert command_has_secret(["curl", "-H", line, "https://h"], env={})
    for entry, out in filters(line):
        assert value not in out, (entry, out)
        assert f"{name}: {scheme} " in out, (entry, out)
        assert REDACTED_SECRET in out, (entry, out)


@pytest.mark.parametrize("length", [1, 2, 5, 8, 11])
@pytest.mark.parametrize("scheme", ["Basic", "Bearer"])
def test_auth_header_credential_has_no_minimum_length(length, scheme):
    value = (("Z8v3" + "x9f2Q7mK") * 2)[:length]
    line = f"Authorization: {scheme} {value}"
    assert command_has_secret(line, env={})
    for entry, out in filters(line):
        assert value not in out, (entry, out)
        assert f"Authorization: {scheme} " in out, (entry, out)
        assert REDACTED_SECRET in out, (entry, out)


@pytest.mark.parametrize("name", ["Authorization", "Proxy-Authorization"])
@pytest.mark.parametrize("scheme", ["Basic", "Bearer"])
@pytest.mark.parametrize("value", ["$TOKEN", "${TOKEN}", "<token>", "[REDACTED_SECRET]", "***"])
def test_auth_header_stand_ins_stay(name, scheme, value):
    line = f"{name}: {scheme} {value}"
    assert not command_has_secret(line, env={})
    for entry, out in filters(line):
        assert out == line, (entry, out)


def test_auth_header_in_quoted_command_and_json_is_redacted():
    value = bearer_value()
    command = f"curl -H 'Authorization: Bearer {value}' https://h"
    assert command_has_secret(command, env={})
    for entry, out in filters(command):
        assert value not in out, (entry, out)
        assert "Authorization: Bearer " in out, (entry, out)
        assert REDACTED_SECRET in out, (entry, out)

    raw = json.dumps({"headers": {"Proxy-Authorization": f"Bearer {value}"}, "ok": True})
    out = redact_data({"Proxy-Authorization": f"Bearer {value}"}, env={})[0]
    assert out == {"Proxy-Authorization": f"Bearer {REDACTED_SECRET}"}
    for entry, redacted in filters(raw):
        assert value not in redacted, (entry, redacted)
        assert REDACTED_SECRET in redacted, (entry, redacted)
        json.loads(redacted)
