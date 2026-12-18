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
