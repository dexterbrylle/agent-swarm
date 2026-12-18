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


def test_round2_json_authorization_short_value_is_redacted_in_every_filter():
    for header, scheme, secret in (
        ("Authorization", "Bearer", bearer_value()),
        ("Proxy-Authorization", "Basic", basic_value()),
    ):
        pretty = '{\n  "%s":\n    "%s %s"\n}' % (header, scheme, secret)
        for size in (1, 7, 4096):
            out = stream(logfilter.StreamSanitizer(()), (pretty + "\n").encode(), size).decode().rstrip("\n")
            assert secret not in out, (header, size, out)
            assert REDACTED_SECRET in out, (header, size, out)
        wide = '{"%s":            "%s %s"}' % (header, scheme, secret)
        deep = '{\n  "headers": {\n    "%s":\n          "%s %s"\n  }\n}' % (header, scheme, secret)
        for payload in (wide, deep):
            for entry, out in filters(payload):
                assert secret not in out, (header, entry, out)
                assert REDACTED_SECRET in out, (header, entry, out)


def test_round2_unicode_escaped_authorization_key_is_redacted():
    value = bearer_value()
    escaped = '{\n  "Authori\\u007aation": "Bearer ' + value + '",\n  "ok": true\n}'
    for size in (1, 7, 4096):
        out = stream(logfilter.StreamSanitizer(()), (escaped + "\n").encode(), size).decode().rstrip("\n")
        assert value not in out, (size, out)
        assert REDACTED_SECRET in out, (size, out)


def test_round2_joined_curl_header_flags_are_secrets():
    value = bearer_value()
    for argv in (
        ["curl", f"-HAuthorization: Bearer {value}", "https://h"],
        ["curl", f"-HAuthorization: Basic {basic_value()}", "https://h"],
        ["curl", f"-sSHAuthorization: Bearer {value}", "https://h"],
    ):
        assert command_has_secret(argv, env={}), argv
    joined_shell = f"curl -HAuthorization:\\ Bearer\\ {value} https://h"
    assert command_has_secret(joined_shell, env={})
    for entry, out in filters(joined_shell):
        assert value not in out, (entry, out)
        assert REDACTED_SECRET in out, (entry, out)


def test_round2_header_whitespace_is_horizontal_only_and_unbounded():
    value = bearer_value()
    for label, text in (
        ("9-spaces", f"Authorization: Bearer         {value}"),
        ("9-tabs", f"Authorization: Bearer\t\t\t\t\t\t\t\t\t{value}"),
    ):
        for entry, out in filters(text):
            assert value not in out, (label, entry, out)
            assert REDACTED_SECRET in out, (label, entry, out)
        rd_out, _ = redact_data({"Authorization": f"Bearer         {value}"}, env={})
        assert value not in json.dumps(rd_out), (label, rd_out)
    for normal in (
        "Authorization: Bearer\nHost: example.com",
        "Authorization:\nBasic auth is enabled",
    ):
        assert not command_has_secret(normal, env={}), normal
        for entry, out in filters(normal):
            assert out == normal, (entry, out)


@pytest.mark.parametrize("value", [
    "tok:" + bearer_value(),
    "!" + bearer_value(),
    '"' + bearer_value() + '"',
    "'" + bearer_value() + "'",
])
@pytest.mark.parametrize("name,scheme", [("Authorization", "Bearer"), ("Authorization", "Basic")])
def test_round2_auth_header_value_runs_to_whitespace_or_closing_quote(name, scheme, value):
    line = f"{name}: {scheme} {value}"
    bare = value.strip('"\'')
    tail = bearer_value()
    assert command_has_secret(line, env={})
    for entry, out in filters(line):
        assert bare not in out, (entry, out)
        assert tail not in out, (entry, out)
        assert REDACTED_SECRET in out, (entry, out)


def stream_text(text: str, size: int) -> str:
    return stream(logfilter.StreamSanitizer(()), (text + "\n").encode(), size).decode().rstrip("\n")


STANDINS_AND_PROSE = [
    "Authorization: Bearer $OAUTH2_TOKEN",
    "Authorization: Bearer ${OAUTH2_TOKEN}",
    "Authorization: Bearer ${API_TOKEN_1}",
    "Authorization: Bearer $TOKEN_123456",
    "Authorization: Bearer <token-123456>",
    "Authorization: Bearer dummy-token-123456",
    "Proxy-Authorization: Bearer $PROXY_TOKEN_1",
    "Proxy-Authorization: Basic ${API_TOKEN_1}",
    'curl -H "Authorization: Bearer $OAUTH2_TOKEN" https://h',
    "See bearer https://example.com/v1/auth",
    "Use bearer (RFC-6750-spec) for auth",
]


@pytest.mark.parametrize("text", STANDINS_AND_PROSE)
def test_round3_standins_and_prose_are_not_credentials(text):
    assert not command_has_secret(text, env={}), text
    for entry, out in filters(text):
        assert out == text, (entry, out)


def test_round3_curl_flag_symbol_clusters_in_joined_header():
    tok = bearer_value()
    bas = basic_value()
    argv_cases = [
        (["curl", f"-4HAuthorization: Bearer {tok}", "https://h"], tok),
        (["curl", f"-6HAuthorization: Bearer {tok}", "https://h"], tok),
        (["curl", f"-0HAuthorization: Basic {bas}", "https://h"], bas),
        (["curl", f"-s4HAuthorization: Bearer {tok}", "https://h"], tok),
        (["curl", f"-#HAuthorization: Bearer {tok}", "https://h"], tok),
        (["curl", f"-:HAuthorization: Bearer {tok}", "https://h"], tok),
    ]
    for argv, secret in argv_cases:
        assert command_has_secret(argv, env={}), argv
        joined = " ".join(argv)
        for entry, out in filters(joined):
            assert secret not in out, (argv, entry, out)
            assert REDACTED_SECRET in out, (argv, entry, out)
    shell_escaped = f"curl -4HAuthorization:\\ Bearer\\ {tok} https://h"
    assert command_has_secret(shell_escaped, env={})
    for entry, out in filters(shell_escaped):
        assert tok not in out, (entry, out)
        assert REDACTED_SECRET in out, (entry, out)


def test_round3_header_value_stops_at_json_escapes():
    tok = bearer_value()
    pretty_quoted = '{\n  "log": "Authorization: Bearer \\"' + tok + '\\" done",\n  "ok": true\n}'
    pretty_nl = '{\n  "raw": "Authorization: Bearer ' + tok + '\\nHost: example.com",\n  "ok": true\n}'
    for text in (pretty_quoted, pretty_nl):
        for entry, out in filters(text):
            assert tok not in out, (entry, out)
            assert REDACTED_SECRET in out, (entry, out)
            assert json.loads(out)["ok"] is True, (entry, out)
        for size in (1, 7, 4096):
            out = stream_text(text, size)
            assert tok not in out, (size, out)
            assert REDACTED_SECRET in out, (size, out)
            assert json.loads(out)["ok"] is True, (size, out)
    assert "\\nHost: example.com" in stream_text(pretty_nl, 1)


def test_round3_header_json_escaped_tab_is_redacted():
    tok = bearer_value()
    pretty_tab = '{\n  "Authorization": "Bearer\\t' + tok + '",\n  "ok": true\n}'
    for entry, out in filters(pretty_tab):
        assert tok not in out, (entry, out)
        assert REDACTED_SECRET in out, (entry, out)
        assert json.loads(out)["Authorization"] == f"Bearer\t{REDACTED_SECRET}", (entry, out)
    for size in (1, 7, 4096):
        out = stream_text(pretty_tab, size)
        assert tok not in out, (size, out)
        assert json.loads(out)["Authorization"] == f"Bearer\t{REDACTED_SECRET}", (size, out)


DIFFERENTIAL_NON_CREDENTIAL = [
    ("Authorization: Bearer $OAUTH2_TOKEN", "Authorization: Bearer $OAUTH2_TOKEN"),
    ("Authorization: Bearer ${API_TOKEN_1}", "Authorization: Bearer ${API_TOKEN_1}"),
    ("Authorization: Bearer $TOKEN_123456", "Authorization: Bearer $TOKEN_123456"),
    ("Authorization: Bearer <token-123456>", "Authorization: Bearer <token-123456>"),
    ("Proxy-Authorization: Bearer $PROXY_TOKEN_1", "Proxy-Authorization: Bearer $PROXY_TOKEN_1"),
    ('curl -H "Authorization: Bearer $OAUTH2_TOKEN" https://h',
     'curl -H "Authorization: Bearer $OAUTH2_TOKEN" https://h'),
    ("curl -H 'Proxy-Authorization: Basic ${API_TOKEN_1}' https://h",
     "curl -H 'Proxy-Authorization: Basic ${API_TOKEN_1}' https://h"),
    ("curl -u alice:$LONG_PASSWORD_STANDIN https://h", "curl -u alice:$LONG_PASSWORD_STANDIN https://h"),
    ("curl -4HAuthorization: Bearer $OAUTH2_TOKEN https://h",
     "curl -4HAuthorization: Bearer $OAUTH2_TOKEN https://h"),
    ("See bearer https://example.com/v1/auth", "See bearer https://example.com/v1/auth"),
    ("Use bearer (RFC-6750-spec) for auth", "Use bearer (RFC-6750-spec) for auth"),
    ('{\n  "log": "Authorization: Bearer \\"$OAUTH2_TOKEN\\" done",\n  "ok": true\n}',
     '{\n  "log": "Authorization: Bearer \\"$OAUTH2_TOKEN\\" done",\n  "ok": true\n}'),
    ('{\n  "raw": "Authorization: Bearer $OAUTH2_TOKEN\\nHost: example.com",\n  "ok": true\n}',
     '{\n  "raw": "Authorization: Bearer $OAUTH2_TOKEN\\nHost: example.com",\n  "ok": true\n}'),
    ('{"Authorization": "Bearer ${API_TOKEN_1}", "ok": true}',
     '{"Authorization": "Bearer ${API_TOKEN_1}", "ok": true}'),
    ("2026-01-01T00:00:00Z INFO GET /health 200 OK", "2026-01-01T00:00:00Z INFO GET /health 200 OK"),
    ("Authorization: Bearer\nHost: example.com", "Authorization: Bearer\nHost: example.com"),
    ("Authorization:\nBasic auth is enabled", "Authorization:\nBasic auth is enabled"),
    ("Basic authentication is configured", "Basic authentication is configured"),
    ("curl -sS https://example.com/api/v1/users?limit=100", "curl -sS https://example.com/api/v1/users?limit=100"),
]


@pytest.mark.parametrize("text,expected", DIFFERENTIAL_NON_CREDENTIAL)
def test_round3_differential_non_credential_matches_base(text, expected):
    assert redact_output(text, ()) == expected
    assert redact_text(text, env={}) == expected
    assert redact_secrets(text, env={}) == (expected, False)
    for size in (1, 7, 4096):
        assert stream_text(text, size) == expected, size
    if text.lstrip().startswith(("{", "[")):
        json.loads(expected)
        json.loads(redact_output(text, ()))
        for size in (1, 7, 4096):
            json.loads(stream_text(text, size))


# ---- round 4: no over-redaction of non-credential input ----

EMPTY_AUTH_VALUES = [
    '{\n  "Authorization": "Bearer ",\n  "ok": true\n}',
    '{\n  "Authorization": "Basic ",\n  "ok": true\n}',
    '{\n  "Proxy-Authorization": "Bearer ",\n  "ok": true\n}',
    '{\n  "log": "Authorization: Bearer ",\n  "ok": true\n}',
    '{"Authorization": "Bearer ", "ok": true}',
    '{"Authorization": "Basic "}',
    '{\n  "body": "{\\"Authorization\\": \\"Bearer \\"}",\n  "ok": true\n}',
    'log: "Authorization: Bearer ", status=200',
    "log: 'Authorization: Basic ', status=200",
    'header=("Authorization: Bearer ")',
    "{'Authorization': 'Bearer ', 'Host': 'example.com'}",
]

NON_CREDENTIAL_COMMANDS = [
    'grep "Authorization: Bearer" app.log',
    "rg 'Authorization: Basic' src/",
    'git grep "Proxy-Authorization: Bearer" src/',
    'curl -H "Authorization: Bearer" https://example.com',
    'curl -H "Authorization: Bearer " https://example.com',
    'curl -H "Authorization: Bearer" -H "Accept: application/json" https://h',
    ["grep", "Authorization: Bearer", "app.log"],
    ["rg", "Authorization: Basic", "src/"],
    ["curl", "-H", "Authorization: Bearer", "https://example.com"],
    '{"Authorization": "Bearer ***"}',
    'Authorization: Bearer "" extra',
]

# The shell passes each of these as the argv lists above; as output text they are a short header value.
ESCAPED_SPACE_COMMANDS = [
    "grep Authorization:\\ Bearer app.log",
    "rg Authorization:\\ Basic src/",
    "curl -H Authorization:\\ Bearer https://example.com",
]

QUOTED_CURL_JSON = [
    '{\n  "cmd": "curl -Nu alice:",\n  "ok": true\n}',
    '{\n  "cmd": "curl -Nu alice:***",\n  "ok": true\n}',
    '{"cmd": "curl -Nu alice:", "ok": true}',
    '{"cmd": "curl -Nu alice:***", "ok": true}',
    '{"cmd": "curl -sSU alice:", "ok": true}',
    '{"cmd": "curl -u alice:***", "ok": true}',
    "['curl -Nu alice:', 'x']",
    "(curl -Nu alice:***)",
]

ARG_TAKING_CURL_H = [
    "curl -oHAuthorization: Bearer out.txt https://h",
    "curl -AHAuthorization: Bearer agent https://h",
    "curl -FHAuthorization: Bearer form https://h",
    "curl -KHAuthorization: Bearer cfg https://h",
    "curl -mHAuthorization: Bearer 10 https://h",
    "curl -rHAuthorization: Bearer 0-100 https://h",
    "curl -hAuthorization: Bearer topic https://h",
    "curl -sohAuthorization: Basic abc https://h",
]

PUNCTUATED_MASKS = [
    "Authorization: Bearer ***, next",
    "Authorization: Bearer ***;",
    "(Authorization: Bearer ***)",
    "(Proxy-Authorization: Basic ***)",
    "headers=[Authorization: Bearer ***]",
    "{Authorization: Bearer ***}",
    "Authorization: Bearer [REDACTED_SECRET],",
    "(Authorization: Bearer $TOKEN)",
    "Authorization: Bearer <token>,",
]


def assert_untouched(text):
    assert not command_has_secret(text, env={}), text
    if not isinstance(text, str):  # an argv list is only a command; its joined form is not output text
        return
    as_text = text
    for entry, out in filters(as_text):
        assert out == as_text, (text, entry, out)
        if as_text.lstrip().startswith("{") and '"' in as_text[:4]:
            json.loads(out)


@pytest.mark.parametrize("text", EMPTY_AUTH_VALUES)
def test_round4_empty_auth_value_keeps_closing_quote_and_punctuation(text):
    assert_untouched(text)


@pytest.mark.parametrize("command", NON_CREDENTIAL_COMMANDS, ids=repr)
def test_round4_argument_ending_in_scheme_does_not_merge_with_next_argument(command):
    assert_untouched(command)


@pytest.mark.parametrize("command", ESCAPED_SPACE_COMMANDS)
def test_round4_escaped_space_header_name_does_not_merge_with_next_argument(command):
    assert not command_has_secret(command, env={}), command
    assert command_has_secret("Authorization: Basic " + basic_value(), env={})
    tok = bearer_value()
    assert command_has_secret(f"curl -H Authorization:\\ Bearer\\ {tok} https://h", env={})


@pytest.mark.parametrize("text", QUOTED_CURL_JSON)
def test_round4_quoted_curl_user_missing_or_stand_in_password_stays(text):
    assert_untouched(text)


@pytest.mark.parametrize("text", ARG_TAKING_CURL_H)
def test_round4_argument_taking_curl_option_before_h_is_not_a_header(text):
    assert_untouched(text)


@pytest.mark.parametrize("text", PUNCTUATED_MASKS)
def test_round4_stand_in_followed_by_punctuation_stays(text):
    assert_untouched(text)


@pytest.mark.parametrize("flag", ["-sH", "-kH", "-NH", "-4H", "-H", "-sSH"])
def test_round4_curl_flag_cluster_before_h_still_a_header(flag):
    tok = bearer_value()
    argv = ["curl", f"{flag}Authorization: Bearer {tok}", "https://h"]
    assert command_has_secret(argv, env={})
    for entry, out in filters(" ".join(argv)):
        assert tok not in out, (flag, entry, out)
        assert REDACTED_SECRET in out, (flag, entry, out)


@pytest.mark.parametrize("scheme", ["Basic", "Bearer"])
@pytest.mark.parametrize("tail", [",", ";", ")", "]", "}", ",,", "),", '",', "\",\n"])
def test_round4_credential_before_trailing_punctuation_is_redacted_alone(scheme, tail):
    tok = bearer_value()
    quote = tail.startswith('"')
    text = f'x Authorization: {scheme} {tok}{tail}'
    expected = f'x Authorization: {scheme} {REDACTED_SECRET}{tail}'
    assert command_has_secret(text, env={})
    assert redact_output(text, ()) == expected
    assert redact_text(text, env={}) == expected
    assert tok not in stream_text(text, 1)
    assert quote or stream_text(text, 7).rstrip("\n") == expected.rstrip("\n")


def test_round4_credential_in_quoted_curl_json_is_still_redacted_and_valid():
    secret = synthetic()
    text = '{\n  "cmd": "curl -Nu alice:' + secret + '",\n  "ok": true\n}'
    assert command_has_secret(text, env={})
    for entry, out in filters(text):
        assert secret not in out, (entry, out)
        assert "alice:" in out, (entry, out)
        assert REDACTED_SECRET in out, (entry, out)
        assert json.loads(out)["ok"] is True, (entry, out)


def test_round4_empty_value_next_to_real_header_redacts_only_the_real_one():
    tok = bearer_value()
    text = f'Authorization: Bearer , Authorization: Bearer {tok}'
    out = redact_output(text, ())
    assert tok not in out
    assert out.startswith("Authorization: Bearer , Authorization: Bearer ")


# ---- round 5: header literals in code and JSON keys, escaped-space words, glued JSON curl strings ----

# A header name and scheme that end a string literal, key or word: no value follows, the text stays as it is.
HEADER_LITERALS = [
    'header = "Authorization: Bearer "+token',
    "header = 'Authorization: Bearer '+token",
    "'Authorization: Bearer '.format(tok)",
    '"Authorization: Bearer ".strip()',
    'h = "Authorization: Basic "+encoded',
    'h = "Proxy-Authorization: Bearer "+tok',
    'Authorization = "Bearer "+tok',
    '{"Authorization: Bearer ": 1}',
    '{"Authorization: Bearer ": "description"}',
    '{\n  "Authorization: Bearer ": "description",\n  "ok": true\n}',
    '{\n  "Authorization: Basic ": true,\n  "ok": true\n}',
    '{\n  "Proxy-Authorization: Bearer ": "prefix",\n  "ok": true\n}',
    '{\n  "code": "h = \\"Authorization: Bearer \\"+token",\n  "ok": true\n}',
    '{\n  "code": "h = \\"Authorization: Bearer \\".strip()",\n  "ok": true\n}',
    'python3 -c \'h = "Authorization: Bearer ".strip()\'',
    'python3 -c \'h = "Authorization: Bearer "+tok\'',
    "Authorization: Bearer\nContent-Type: application/json",
]

# The shell passes the header as one word that ends at the first space that is not escaped.
ESCAPED_WORD_COMMANDS = [
    "grep HTTP\\ Authorization:\\ Bearer app.log",
    "grep --regexp=Authorization:\\ Bearer app.log",
    "grep Authorization:\\\tBearer app.log",
    "rg --fixed-strings=Proxy-Authorization:\\ Basic src/",
    "curl -HAuthorization:\\ Bearer https://h",
    "curl -sSHAuthorization:\\ Bearer https://h",
]

# A curl user whose password is missing or a stand-in, with the next JSON item glued on by a missing space.
GLUED_CURL_JSON = [
    '{"cmd": "curl -Nu alice:","ok":true}',
    '{\n  "cmd": "curl -Nu alice:","ok":true\n}',
    '{"cmd": "curl -Nu alice:***","ok":true}',
    '{\n  "cmd": "curl -Nu alice:***","ok":true\n}',
    '[{"cmd": "curl -Nu alice:"},{"b": 1}]',
    '("curl -Nu alice:","x")',
    '{"cmd":"curl -Nu alice:","ok":true}',
    '{"cmd": "curl -Nu alice:$PW","ok":true}',
    '{"cmd": "curl -u alice:","ok":true}',
]


@pytest.mark.parametrize("text", HEADER_LITERALS, ids=repr)
def test_round5_header_literal_without_a_value_is_not_a_credential(text):
    assert_untouched(text)
    for size in (1, 7, 4096):
        assert stream_text(text, size) == text, size


@pytest.mark.parametrize("text", ESCAPED_WORD_COMMANDS, ids=repr)
def test_round5_escaped_space_header_word_ends_at_the_next_plain_space(text):
    assert_untouched(text)
    for size in (1, 7, 4096):
        assert stream_text(text, size) == text, size


@pytest.mark.parametrize("text", GLUED_CURL_JSON, ids=repr)
def test_round5_curl_user_in_json_without_a_password_keeps_the_document(text):
    assert_untouched(text)
    for size in (1, 7, 4096):
        assert stream_text(text, size) == text, size


@pytest.mark.parametrize("flag", ["-Nu", "-u", "-sSU"])
def test_round5_glued_json_curl_password_is_redacted_and_the_json_stays_valid(flag):
    secret = synthetic()
    text = '{\n  "cmd": "curl ' + flag + ' alice:' + secret + '","ok":true\n}'
    expected = '{\n  "cmd": "curl ' + flag + ' alice:' + REDACTED_SECRET + '","ok":true\n}'
    assert command_has_secret(text, env={})
    for size in (1, 7, 4096):
        assert stream_text(text, size) == expected, size
    assert json.loads(redact_output(text, ()))["ok"] is True


def test_round5_credentials_next_to_header_literals_are_still_redacted():
    tok = bearer_value()
    for text, expected in (
        (f"Authorization: Bearer {tok}", f"Authorization: Bearer {REDACTED_SECRET}"),
        (f'x = "Authorization: Bearer {tok}"', f'x = "Authorization: Bearer {REDACTED_SECRET}"'),
        (f"curl -H Authorization:\\ Bearer\\ {tok} https://h",
         f"curl -H Authorization:\\ Bearer\\ {REDACTED_SECRET} https://h"),
        (f"grep Authorization:\\ Bearer\\ {tok} app.log",
         f"grep Authorization:\\ Bearer\\ {REDACTED_SECRET} app.log"),
        (f'{{"Authorization": "Bearer {tok}"}}', f'{{"Authorization":"Bearer {REDACTED_SECRET}"}}'),
    ):
        assert command_has_secret(text, env={}), text
        assert redact_output(text, ()) == expected, text
        assert tok not in stream_text(text, 1), text

    # Bare (non -H) quote-adjacent form stays unredacted in output filters (spec SQ precedence rule).
    bare_quoted = f'"Authorization: Bearer "{tok}'
    assert redact_output(bare_quoted, ()) == bare_quoted
    assert redact_text(bare_quoted, env={}) == bare_quoted
    assert redact_secrets(bare_quoted, env={}) == (bare_quoted, False)
    assert stream_text(bare_quoted, 1) == bare_quoted
