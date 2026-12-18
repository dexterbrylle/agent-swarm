"""Fourth-round redaction regressions: adjacent headers, shell-quoted values, linear lookup."""

from __future__ import annotations

import statistics
import time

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


def synthetic(tag: str = "Q7m") -> str:
    return tag + "K9vZ2pL8xR4t"


def filters(text: str):
    yield "redact_output", redact_output(text, ())
    yield "redact_secrets", redact_secrets(text, env={})[0]
    yield "redact_text", redact_text(text, env={})
    yield "redact_data", redact_data(text, env={})[0]
    for size in (1, 7, 4096):
        sanitizer = logfilter.StreamSanitizer(())
        raw = (text + "\n").encode()
        out = b"".join(sanitizer.feed(raw[i:i + size]) for i in range(0, len(raw), size))
        yield f"stream_{size}", (out + sanitizer.finish()).decode().rstrip("\n")


@pytest.mark.parametrize("separator", [",", ";", " ", "\n", "\r\n"])
@pytest.mark.parametrize("first_kind", ["standin", "bearer", "basic"])
def test_adjacent_authorization_headers_redact_the_second_credential(separator, first_kind):
    second = "ABCD" + "EFGHIJKLMN"
    first = synthetic("R7m")
    if first_kind == "standin":
        prefix = "Authorization: Bearer $TOKEN"
    elif first_kind == "bearer":
        prefix = f"Authorization: Bearer {first}"
    else:
        first = "Ym9i" + "OnB3"
        prefix = f"Authorization: Basic {first}"
    text = prefix + separator + f"Proxy-Authorization: Bearer {second}"

    assert command_has_secret(text, env={})
    for entry, out in filters(text):
        assert second not in out, (entry, out)
        assert REDACTED_SECRET in out, (entry, out)
        assert "Proxy-Authorization: Bearer " in out, (entry, out)
        if first_kind == "standin":
            assert "$TOKEN" in out, (entry, out)
        else:
            assert first not in out, (entry, out)


def test_adjacent_authorization_header_with_basic_second_value():
    first = synthetic()
    second = "Ym9i" + "OnB3"
    text = f"Authorization: Bearer {first};Authorization: Basic {second}"
    assert command_has_secret(text, env={})
    for entry, out in filters(text):
        assert first not in out, (entry, out)
        assert second not in out, (entry, out)
        assert out.count(REDACTED_SECRET) == 2, (entry, out)


@pytest.mark.parametrize("separator", ["\v", "\f", "\u00a0", ",\v", ";\f"])
@pytest.mark.parametrize("first_kind", ["standin", "bearer", "basic"])
def test_adjacent_authorization_headers_all_whitespace_separators(separator, first_kind):
    second = "ABCD" + "EFGHIJKLMN"
    first = synthetic("R7m")
    if first_kind == "standin":
        prefix = "Authorization: Bearer $TOKEN"
    elif first_kind == "bearer":
        prefix = f"Authorization: Bearer {first}"
    else:
        first = "Ym9i" + "OnB3"
        prefix = f"Authorization: Basic {first}"
    text = prefix + separator + f"Proxy-Authorization: Bearer {second}"

    assert command_has_secret(text, env={})
    for entry, out in filters(text):
        assert second not in out, (entry, out)
        assert REDACTED_SECRET in out, (entry, out)
        assert "Proxy-Authorization: Bearer " in out, (entry, out)
        if first_kind == "standin":
            assert "$TOKEN" in out, (entry, out)
        else:
            assert first not in out, (entry, out)


def test_adjacent_empty_literal_before_bare_identifier_stays_unredacted():
    cases = [
        'header = "Authorization: Bearer "\'\'if flag else ""',
        "header = 'Authorization: Bearer '\"\"if flag else ''",
        'header = "Authorization: Bearer """if flag else ""',
        'header = "Authorization: Bearer "\'\'\'\'if flag else ""',
        'header = "Authorization: Bearer "\'\'f"{tok}"',
        'header = "Authorization: Bearer """f"{tok}"',
        'header = "Authorization: Bearer "\'\'.format(tok)',
        'header = "Authorization: Bearer """.format(tok)',
        'header = "Authorization: Bearer "\'\'+tok',
        'header = "Authorization: Bearer """+tok',
        'const h = "Authorization: Bearer "\'\' ? tok : ""',
        'const h = "Authorization: Bearer " + (flag ? tok : "")',
        'const h = "Authorization: Bearer ".concat(tok)',
        'const h = "Authorization: Bearer " + `${tok}`',
    ]
    for text in cases:
        for entry, out in filters(text):
            assert out == text, (text, entry, out)


def test_shell_quoted_and_leading_plus_authorization_values_are_redacted():
    quoted = "ab" + "c"
    for text in (
        f'curl -H"Authorization: Bearer ""{quoted}"',
        f"curl -H'Authorization: Bearer '\"{quoted}\"",
        f'curl -H"Authorization: Bearer "{quoted}',
    ):
        assert command_has_secret(text, env={}), text
        for entry, out in filters(text):
            assert quoted not in out, (text, entry, out)
            assert REDACTED_SECRET in out, (text, entry, out)

    value = "abcdef" + "ghijklmnop"
    text = f"Authorization: Bearer +{value}"
    assert command_has_secret(text, env={})
    for entry, out in filters(text):
        assert value not in out, (entry, out)
        assert REDACTED_SECRET in out, (entry, out)


def test_leading_plus_followed_by_a_quote_stays_unredacted():
    text = 'header = "Authorization: Bearer "+token'
    assert not command_has_secret(text, env={})
    for entry, out in filters(text):
        assert out == text, (entry, out)


def _median_seconds(lines: int) -> float:
    text = "\n".join(f"Authorization: Bearer {synthetic()}" for _ in range(lines))
    samples = []
    for _ in range(5):
        started = time.process_time()
        redact_output(text, ())
        samples.append(time.process_time() - started)
    return statistics.median(samples)


def test_header_range_lookup_scales_linearly():
    redact_output("Authorization: Bearer " + synthetic(), ())
    medians = {lines: _median_seconds(lines) for lines in (2000, 4000, 8000)}
    assert medians[4000] <= 2.5 * medians[2000], medians
    assert medians[8000] <= 2.5 * medians[4000], medians


@pytest.mark.parametrize("separator", [",", ";", " ", "\n", "\r\n", "\v", "\f", ",\t", ";\v"])
@pytest.mark.parametrize("first_kind", ["standin", "bearer", "basic"])
@pytest.mark.parametrize("header_name", ["Proxy-Authorization", "pRoXy-AuThOrIzAtIoN", "Authorization"])
def test_adjacent_authorization_headers_with_escaped_colon_redact_second_credential(
    separator, first_kind, header_name
):
    second = "ABCD" + "EFGHIJKLMN"
    first = synthetic("R7m")
    if first_kind == "standin":
        prefix = "Authorization: Bearer $TOKEN"
    elif first_kind == "bearer":
        prefix = f"Authorization: Bearer {first}"
    else:
        first = "Ym9i" + "OnB3"
        prefix = f"Authorization: Basic {first}"
    text = prefix + separator + f"{header_name}\\: bEaReR {second}"

    assert command_has_secret(text, env={})
    for entry, out in filters(text):
        assert second not in out, (entry, out)
        assert REDACTED_SECRET in out, (entry, out)
        assert f"{header_name}\\: bEaReR " in out, (entry, out)
        if first_kind == "standin":
            assert "$TOKEN" in out, (entry, out)
        else:
            assert first not in out, (entry, out)


@pytest.mark.parametrize("text", [
    'header = "Authorization: Bearer\x0c"if flag else ""',
    'header = "Authorization: Bearer\x0b"if flag else ""',
    'header = "Authorization: Bearer "if flag else ""',
    'header = "Authorization: Bearer\t"if flag else ""',
    "header = 'Authorization: Bearer 'if flag else ''",
    'header = "Authorization: Bearer\\t"if flag else ""',
    'header = "Authorization: Bearer\\n"if flag else ""',
    'header = "Authorization: Bearer\\f"if flag else ""',
    'header = "Authorization: Bearer "if(flag)else""',
    'header = "Authorization: Bearer "and(tok)',
    'header = "Authorization: Bearer "or(tok)',
    'header = "Authorization: Bearer\x0c".strip()',
    'header = "Authorization: Bearer\t".format(tok)',
    'header = "Authorization: Bearer\x0c"[0:]',
    'header = "Authorization: Bearer\x0c"+tok',
    'const h = "Authorization: Bearer\x0c" ? tok : ""',
    'const h = "Authorization: Bearer ".concat(tok)',
    'const h = "Authorization: Bearer\x0c".concat(tok)',
    'msg = "see Authorization: Bearer "if(flag)else""',
    '{"code": "h = \\"Authorization: Bearer \\"if(flag)else\\"\\"", "ok": true}',
])
def test_code_quote_adjacent_outside_curl_header_stays_unredacted(text):
    for entry, out in filters(text):
        assert out == text, (text, entry, out)


def test_curl_header_quote_adjacent_redacts_across_attached_and_separate_forms():
    quoted = "ab" + "c"
    cred_forms = [
        f'curl -H"Authorization: Bearer ""{quoted}"',
        f"curl -H'Authorization: Bearer '\"{quoted}\"",
        f'curl -H"Authorization: Bearer "{quoted}',
        f'curl -sSH"Authorization: Bearer ""{quoted}"',
        f'curl -H "Authorization: Bearer ""{quoted}"',
        f"curl -H 'Authorization: Bearer '\"{quoted}\"",
        f'curl -H "Authorization: Bearer "{quoted}',
        f'curl --header "Authorization: Bearer ""{quoted}"',
        f"curl --header 'Authorization: Bearer '\"{quoted}\"",
        f'curl --header "Authorization: Bearer "{quoted}',
        f'curl --header="Authorization: Bearer ""{quoted}"',
        f"curl --header='Authorization: Bearer '\"{quoted}\"",
        f'{{"cmd": "curl -H \\"Authorization: Bearer \\"\\"{quoted}\\"", "ok": true}}',
        f'{{\n  "cmd": "curl --header=\\"Authorization: Bearer \\"\\"{quoted}\\"",\n  "ok": true\n}}',
    ]
    for text in cred_forms:
        assert command_has_secret(text, env={}), text
        for entry, out in filters(text):
            assert quoted not in out, (text, entry, out)
            assert REDACTED_SECRET in out, (text, entry, out)

    for standin in (
        'curl -H"Authorization: Bearer ""$TOKEN" https://h',
        "curl -H 'Authorization: Bearer '\"$TOKEN\" https://h",
        'curl --header "Authorization: Bearer ""$TOKEN" https://h',
        'curl --header="Authorization: Bearer ""***" https://h',
    ):
        assert not command_has_secret(standin, env={}), standin
        for entry, out in filters(standin):
            assert out == standin, (standin, entry, out)


def test_bare_quote_adjacent_outside_curl_header_stays_unredacted():
    # Spec SQ precedence rule: bare quote-adjacent forms outside curl -H/--header stay unredacted.
    tok = synthetic()
    for text in (
        f'header = "Authorization: Bearer "{tok}',
        f'"Authorization: Bearer "{tok}',
        f"'Authorization: Bearer '{tok}",
    ):
        for entry, out in filters(text):
            assert out == text, (text, entry, out)


def test_truncated_quoted_basic_and_bearer_values_are_redacted():
    import json

    short = "ab" + "c"
    long_tok = synthetic()
    cases = [
        (f'Proxy-Authorization: Basic "{short}', short),
        (f'Authorization: Bearer "{short}', short),
        (f"Authorization: Basic '{short}", short),
        (f"Proxy-Authorization: Bearer '{long_tok}", long_tok),
        (f'Authorization: Bearer \\"{short}', short),
        (f'Proxy-Authorization: Basic "{short}\nnext line', short),
        (f'Authorization: Bearer "{long_tok}\r\nnext line', long_tok),
    ]
    for text, secret in cases:
        assert command_has_secret(text, env={}), text
        for entry, out in filters(text):
            assert secret not in out, (text, entry, out)
            assert REDACTED_SECRET in out, (text, entry, out)
        # Also verify StreamSanitizer without a trailing newline (EOF truncation).
        raw = text.encode()
        for size in (1, 7):
            sanitizer = logfilter.StreamSanitizer(())
            out = (b"".join(sanitizer.feed(raw[i:i + size]) for i in range(0, len(raw), size))
                   + sanitizer.finish()).decode()
            assert secret not in out, (text, f"stream_eof_{size}", out)
            assert REDACTED_SECRET in out, (text, f"stream_eof_{size}", out)

    wrapped = json.dumps({"line": f'Proxy-Authorization: Basic "{short}'})
    for entry, out in filters(wrapped):
        assert short not in out, (entry, out)
        assert REDACTED_SECRET in out, (entry, out)
        json.loads(out)

    fragment = f'  "line": "Proxy-Authorization: Basic \\"{short}",\n'
    for entry, out in filters(fragment):
        assert short not in out, (entry, out)
        assert REDACTED_SECRET in out, (entry, out)

    for standin in (
        'Proxy-Authorization: Basic "$TOKEN',
        'Authorization: Bearer "<token>',
        "Authorization: Basic '***",
    ):
        assert not command_has_secret(standin, env={}), standin
        for entry, out in filters(standin):
            assert out == standin, (standin, entry, out)

    for non_cred in (
        'header = "Authorization: Bearer\x0c"if flag else ""',
        "msg = 'see Authorization: Bearer 'if flag else ''",
    ):
        for entry, out in filters(non_cred):
            assert out == non_cred, (non_cred, entry, out)
