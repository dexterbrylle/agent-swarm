"""Regressions for the redaction and output-filter review."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from time import process_time

import pytest

from asw import logfilter, redact

KEY_BODY = "MIIEpAIBAAKCAQEA7bq8Zx1yQ"
BEGIN = "-----BEGIN RSA PRIVATE KEY-----"
END = "-----END RSA PRIVATE KEY-----"


@pytest.mark.parametrize("text,secret,screen", [
    (f"\x1b[32m+{BEGIN}\x1b[m\n\x1b[32m+{KEY_BODY}\x1b[m\n\x1b[32m+{END}\x1b[m", KEY_BODY, False),
    (f"{BEGIN} \t  \n{KEY_BODY}\n{END}", KEY_BODY, False),
    (f"{BEGIN.replace('PRIVATE', 'PRIVA' + chr(10) + 'TE')}\n{KEY_BODY}\n{END}", KEY_BODY, True),
    ("\x1b[31mAuthorization: Bearer abcdefghijklmnopqrstuvwxyz\x1b[0m", "abcdefghijklmnopqrstuvwxyz", False),
    ("\x1b[31mx-api-key: Zk39dkslw02lskdjfAAs\x1b[0m", "Zk39dkslw02lskdjfAAs", False),
    ("x-api-key: \x1b[31mabcdefghijklmnopqrstuvwxyz\x1b[0m", "abcdefghijklmnopqrstuvwxyz", False),
])
def test_pem_ansi(text, secret, screen):
    clean = (redact.redact_screen if screen else redact.redact_text)(text, env={})
    assert secret not in clean
    assert redact.REDACTED_SECRET in clean


@pytest.mark.parametrize("prefix", [b"OPENAI_API_KEY=", b"sk-ant-"])
def test_long_line_discard_does_not_release_a_split_token(monkeypatch, prefix):
    monkeypatch.setattr(logfilter, "MAX_LINE", 100_000)
    monkeypatch.setattr(logfilter, "OVERLAP", 200)
    sanitizer = logfilter.StreamSanitizer(())
    first = b"a" * 100_000 + b" Bearer " + b"b1" * 50_000 + b" " + prefix
    out = sanitizer.feed(first) + sanitizer.feed(b"SyntheticValue99887766\nnext line\n") + sanitizer.finish()
    assert b"SyntheticValue99887766" not in out
    assert out.endswith(b"next line\n")


def test_long_line_does_not_release_an_open_key(monkeypatch):
    monkeypatch.setattr(logfilter, "MAX_LINE", 100_000)
    monkeypatch.setattr(logfilter, "OVERLAP", 200)
    sanitizer = logfilter.StreamSanitizer(())
    out = sanitizer.feed((BEGIN + "\n").encode())
    out += sanitizer.feed((KEY_BODY * 5000).encode())
    out += sanitizer.feed((KEY_BODY + "\n" + END + "\nnext line\n").encode()) + sanitizer.finish()
    assert KEY_BODY.encode() not in out
    assert out.endswith(b"next line\n")


@pytest.mark.parametrize("escaped", [r"\u0041Bcdef-1234", r"ABcdef\u002d1234", r"ABcdef\u002D1234"])
def test_json_escape(escaped):
    raw = '{"message":"got ' + escaped + ' back","role":"w"}'
    stream = logfilter.StreamSanitizer(("ABcdef-1234",))
    out = stream.feed((raw + "\n").encode()) + stream.finish()
    assert json.loads(out) == {"message": f"got {redact.REDACTED_SECRET} back", "role": "w"}


def test_json_escape_alongside_an_authorization_header():
    raw = r'{"message":"\u0041Bcdef-1234","Authorization":"Bearer abcdefghijklmnopqrstuvwxyz"}'
    out = json.loads(redact.redact_output(raw, ("ABcdef-1234",)))
    assert out == {"message": redact.REDACTED_SECRET, "Authorization": f"Bearer {redact.REDACTED_SECRET}"}


@pytest.mark.parametrize("key,number", [("MAX_TOKEN", 123456), ("GITHUB_TOKEN", 12345678)])
def test_json_shape(key, number):
    doc = {"role": "w", "status": "PASS", "claims": [], key: number, "other": 987654321}
    assert json.loads(redact.redact_output(json.dumps(doc), ())) == doc


def test_json_shape_redacts_a_known_secret_number():
    doc = {"role": "w", "status": "PASS", "claims": [], "count": 1234567890, "other": 987654321}
    assert json.loads(redact.redact_output(json.dumps(doc), ("123456789",))) == {**doc, "count": redact.REDACTED_SECRET}


@pytest.mark.parametrize("unit", [
    *(literal for literal, _ in redact._TOKENS),
    *(name + "=" for name, _ in redact._NAMED_ASSIGNMENTS),
    *(name + "=" for name, _ in redact._ENV_ASSIGNMENTS),
    "Authorization: Bearer ", "Basic ", "s://user:", "eyJabcdefgh.eyJ", BEGIN + "\n",
])
def test_quadratic(unit):
    def elapsed(n):
        samples = []
        text = unit * n
        for _ in range(5):
            start = process_time()
            redact.redact_text(text, env={})
            samples.append(process_time() - start)
        return min(samples)

    # 4x the input: linear work takes about 4x, quadratic about 16x. 8x leaves room for shared-runner noise.
    small, large = elapsed(4000), elapsed(16000)
    assert large < 8 * small + 0.005


@pytest.mark.parametrize("confirmed", [True, False])
def test_broken_pipe(confirmed, tmp_path):
    marker = tmp_path / "started"
    worker = f"from pathlib import Path; Path({str(marker)!r}).touch(); print('worker output')"
    secrets_r, secrets_w = os.pipe()
    status_r, status_w = os.pipe()
    os.close(status_r)
    if confirmed:
        os.write(secrets_w, b"[]")
    os.close(secrets_w)
    command = logfilter.filter_command([sys.executable, "-c", worker], secrets_fd=secrets_r, status_fd=status_w)
    try:
        result = subprocess.run(command, pass_fds=(secrets_r, status_w), capture_output=True, timeout=10, cwd=tmp_path)
    finally:
        os.close(secrets_r)
        os.close(status_w)
    assert result.returncode == (0 if confirmed else logfilter.START_FAILED), result.stderr
    assert result.stdout == (b"worker output\n" if confirmed else b"")
    assert marker.exists() == confirmed


@pytest.mark.parametrize("raw", [
    '{"type": "message_update", "chunk": "unrecognizable prefix"}',
    '{"chunk":"unrecognizable prefix","type":"message_update"}',
])
def test_partial_event(raw):
    sanitizer = logfilter.StreamSanitizer(())
    assert json.loads(sanitizer.feed((raw + "\n").encode())) == {"type": "message_update"}


def test_partial_event_without_a_complete_document():
    sanitizer = logfilter.StreamSanitizer(())
    out = sanitizer.feed(b'{ "type": "message_update", "chunk": "unrecognizable prefix')
    assert out + sanitizer.finish() == b'{"type":"message_update"}'


CSI_OSC_SPLITS = [
    "\x1b[K",
    "\x1b[0K",
    "\x1b[?25h",
    "\x1b[1 q",
    "\x1b]0;window title\x07",
    "\x1b]2;title\x1b\\",
]

VENDOR_TOKENS = [
    "sk-ant-AbCdEfGhIjKlMnOpQrSt",
    "sk-proj-AbCdEfGhIjKlMnOpQrStUv",
    "ghp_AbCdEfGhIjKlMnOpQrStUvWx",
    "github_pat_AbCdEfGhIjKlMnOpQrStUvWx",
    "glpat-AbCdEfGhIjKlMnOpQrStUvWx",
    "AKIAABCDEFGHIJKLMNOP",
    "xoxb-1234567890-abcdefghij",
    "hf_AbCdEfGhIjKlMnOpQrStUv",
    "npm_AbCdEfGhIjKlMnOpQrStUvWxYzAbCd",
    "pypi-AbCdEfGhIjKlMnOpQrStUvWxYzAbCdEfGhIjKlMnOp",
    "AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYzAb",
    "sk_live_AbCdEfGhIjKlMnOpQrSt",
]


def streamed(text: str, secrets: tuple[str, ...] = (), size: int = 7) -> str:
    sanitizer, data = logfilter.StreamSanitizer(secrets), text.encode()
    return b"".join([*(sanitizer.feed(data[i:i + size]) for i in range(0, len(data), size)),
                     sanitizer.finish()]).decode()


def assert_redacted(out: str, secret: str, split: str = "") -> None:
    assert redact.REDACTED_SECRET in out
    assert secret not in (out.replace(split, "") if split else out)
    assert secret[-8:] not in out


@pytest.mark.parametrize("split", CSI_OSC_SPLITS)
def test_csi_and_osc_sequences_do_not_split_known_env_values(split):
    op = "Zk39dkslw02lskdjfAAs"
    text = f"prefix {op[:9]}{split}{op[9:]} suffix"
    env = {"MY_SVC_TOKEN": op}
    assert_redacted(redact.redact_text(text, env=env), op, split)
    assert_redacted(redact.redact_output(text, (op,)), op, split)
    assert_redacted(redact.redact_screen(text, env=env), op, split)
    assert_redacted(streamed(text, (op,)), op, split)


@pytest.mark.parametrize("split", CSI_OSC_SPLITS)
def test_csi_and_osc_sequences_do_not_split_vendor_tokens(split):
    for token in VENDOR_TOKENS:
        text = f"key {token[:4]}{split}{token[4:]} end"
        out = redact.redact_text(text, env={})
        assert_redacted(out, token, split)
        streamed_out = streamed(text, (), size=13)
        assert_redacted(streamed_out, token, split)


@pytest.mark.parametrize("split", CSI_OSC_SPLITS)
def test_csi_and_osc_sequences_do_not_split_auth_or_assignments(split):
    token = "AbCdEfGhIjKlMnOpQrSt"
    auth = f"Authorization: Bea{split}rer {token[:8]}{split}{token[8:]}"
    assert_redacted(redact.redact_text(auth, env={}), token, split)
    assert_redacted(redact.redact_output(auth, ()), token, split)
    assert_redacted(redact.redact_screen(auth, env={}), token, split)
    assert_redacted(streamed(auth), token, split)

    assigned = f"OPENAI_API_KEY{split}=SyntheticValue99887766"
    assert "SyntheticValue99887766" not in redact.redact_text(assigned, env={})
    assert "SyntheticValue99887766" not in streamed(assigned)
    env_assigned = f"MY_DB_PASSWORD{split}=SyntheticValue99887766"
    assert "SyntheticValue99887766" not in redact.redact_text(env_assigned, env={})


@pytest.mark.parametrize("split", CSI_OSC_SPLITS)
def test_csi_and_osc_sequences_do_not_split_private_keys(split):
    body = "MIIEpAIBAAKCAQEA7bq8Zx1yQMIIEpAIBAAKCAQEA7bq8Zx1yQQQ"
    text = (f"-----BEGIN RSA PRI{split}VATE KEY-----\n"
            f"{body[:20]}{split}{body[20:]}\n"
            f"-----END PRIVATE KEY-----\n")
    assert_redacted(redact.redact_text(text, env={}), body, split)
    assert_redacted(redact.redact_output(text, ()), body, split)
    assert_redacted(redact.redact_screen(text, env={}), body, split)
    assert_redacted(streamed(text, (), size=11), body, split)


@pytest.mark.parametrize("split", CSI_OSC_SPLITS)
def test_sequences_without_a_secret_survive_byte_for_byte(split):
    text = f"plain {split} words\r\nmore {split} text\n"
    assert redact.redact_text(text, env={}) == text
    assert redact.redact_output(text, ()) == text
    assert redact.redact_screen(text, env={}) == text
    assert streamed(text, size=1) == text


@pytest.mark.parametrize("split", ["\x1b[K", "\x1b[?25h", "\x1b]0;title\x07", "\x1b]0;title\x1b\\"])
def test_sequences_cut_between_two_stream_reads(split):
    token = "sk-ant-AbCdEfGhIjKlMnOpQrSt"
    for line in (f"key {token[:5]}{split}{token[5:]}\n",
                 f"Authorization: Bea{split}rer AbCd{split}EfGhIjKlMnOp\n"):
        data = line.encode()
        # Cut inside each complete escape sequence, and once in the middle of the line.
        positions = sorted({data.index(b"\x1b") + 2, len(data) // 2})
        sanitizer = logfilter.StreamSanitizer(())
        out = b""
        previous = 0
        for position in [*positions, len(data)]:
            out += sanitizer.feed(data[previous:position])
            previous = position
        out += sanitizer.finish()
        text = out.decode()
        secret = token if "sk-ant-" in line else "EfGhIjKlMnOp"
        assert redact.REDACTED_SECRET in text
        assert secret not in text.replace(split, "")


def test_sequences_split_a_private_key_header_across_stream_reads():
    body = "MIIEpAIBAAKCAQEA7bq8Zx1yQMIIEpAIBAAKCAQEA7bq8Zx1yQQQ"
    sanitizer = logfilter.StreamSanitizer(())
    out = sanitizer.feed(b"-----BEGIN RSA PRI\x1b[0")
    out += sanitizer.feed(b"mVATE KEY-----\n")
    out += sanitizer.feed(f"{body}\n-----END PRIVATE KEY-----\nnext line\n".encode())
    out += sanitizer.finish()
    assert body.encode() not in out
    assert out.endswith(b"next line\n")


@pytest.mark.parametrize("split", ["\x1b[K", "\x1b[?25h", "\x1b]0;title\x07"])
def test_json_documents_with_sequences_stay_valid_json(split):
    op = "Zk39dkslw02lskdjfAAs"
    body = "MIIEpAIBAAKCAQEA7bq8Zx1yQMIIEpAIBAAKCAQEA7bq8Zx1yQQQ"
    doc = {
        "message": f"got {op[:9]}{split}{op[9:]} back",
        "Authorization": f"Bearer AbCd{split}EfGhIjKlMnOp",
        "key": f"-----BEGIN RSA PRI{split}VATE KEY-----\n{body}\n-----END PRIVATE KEY-----",
        "role": "w",
    }
    raw = json.dumps(doc)
    assert "\\u001b" in raw
    out = redact.redact_output(raw, (op,))
    parsed = json.loads(out)
    assert parsed["role"] == "w"
    assert op not in out and body not in out and "EfGhIjKlMnOp" not in out
    assert redact.REDACTED_SECRET in parsed["message"]
    assert redact.REDACTED_SECRET in parsed["key"]
    nested = redact.redact_output(json.dumps({"text": raw, "n": 1}), (op,))
    inner = json.loads(json.loads(nested)["text"])
    assert inner["role"] == "w" and op not in nested and body not in nested


@pytest.mark.parametrize("kind", ["env", "token", "auth"])
def test_screen_wraps_crlf_secrets_and_maps_positions(kind):
    op = "Zk39dkslw02lskdjfAAs"
    if kind == "env":
        text = f"before {op[:10]}\r\n{op[10:]} after\r\nkept"
        out = redact.redact_screen(text, env={"MY_SVC_TOKEN": op})
        assert out == f"before {redact.REDACTED_SECRET} after\r\nkept"
    elif kind == "token":
        text = "before sk-ant-AbCdEf\r\n1234567890 after\r\nkept"
        out = redact.redact_screen(text, env={})
        assert "AbCdEf" not in out and "1234567890" not in out
        assert out.startswith("before ") and out.endswith(" after\r\nkept")
    else:
        text = "before Authorization: Bearer AbCdEf\r\nGhIjKlMn after\r\nkept"
        out = redact.redact_screen(text, env={})
        assert "AbCdEf" not in out and "GhIjKlMn" not in out
        assert out.startswith("before ") and out.endswith(" after\r\nkept")


@pytest.mark.parametrize("newline", ["\r\n", "\n"])
def test_screen_wraps_crlf_and_lf_private_keys(newline):
    body = "MIIEpAIBAAKCAQEA7bq8Zx1yQMIIEpAIBAAKCAQEA7bq8Zx1yQQQ"
    pem = (f"-----BEGIN RSA PRI{newline}VATE KEY-----{newline}"
           f"{body}{newline}-----END RSA PRIVATE KEY-----{newline}after")
    out = redact.redact_screen(pem, env={})
    assert body not in out
    assert out.endswith("after")


@pytest.mark.parametrize("split", ["\x1b[K", "\x1b]0;t\x07"])
def test_screen_combines_crlf_and_ansi_sequences(split):
    op = "Zk39dkslw02lskdjfAAs"
    text = f"x {op[:5]}{split}{op[5:10]}\r\n{op[10:]} y\r\n"
    out = redact.redact_screen(text, env={"MY_SVC_TOKEN": op})
    assert op[:5] not in out and op[5:] not in out
    assert redact.REDACTED_SECRET in out and out.endswith(" y\r\n")

    body = "MIIEpAIBAAKCAQEA7bq8Zx1yQMIIEpAIBAAKCAQEA7bq8Zx1yQQQ"
    pem = (f"-----BEGIN RSA PRI{split}VATE KEY-----\r\n"
           f"{body[:15]}{split}{body[15:]}\r\n-----END RSA PRIVATE KEY-----\r\nafter")
    out = redact.redact_screen(pem, env={})
    assert body not in out and out.endswith("after")


@pytest.mark.parametrize("unit", ["\x1b[", "\x1b]0;", "\x1b[123;", "\x1b]0;title", "\x1b[1 q"])
def test_unfinished_sequences_stay_linear(unit):
    def elapsed(n):
        samples = []
        text = unit * n
        for _ in range(5):
            start = process_time()
            redact.redact_text(text, env={})
            samples.append(process_time() - start)
        return min(samples)

    # 4x the input: linear work takes about 4x, quadratic about 16x. 8x leaves room for shared-runner noise.
    small, large = elapsed(4000), elapsed(16000)
    assert large < 8 * small + 0.005


def test_many_unfinished_sequences_do_not_hide_a_following_secret():
    op = "Zk39dkslw02lskdjfAAs"
    text = "\x1b]0;unfinished " * 2000 + f"{op[:9]}\x1b[K{op[9:]}"
    out = redact.redact_text(text, env={"MY_SVC_TOKEN": op})
    assert op[:9] not in out and op[9:] not in out


@pytest.mark.parametrize("split", ["\x1b[K", "\x1b]0;t\x07"])
def test_json_document_sequence_split_sensitive_keys_still_redact_values(split):
    doc = {
        f"OPENAI_{split}API_KEY": f"Synthetic{split}Value99887766",
        f"Authori{split}zation": f"Bearer AbCd{split}EfGhIjKlMnOp",
        "role": "r",
    }
    out = redact.redact_output(json.dumps(doc), ())
    parsed = json.loads(out)
    assert parsed[f"OPENAI_{split}API_KEY"] == redact.REDACTED_SECRET
    assert "AbCd" not in out and "EfGhIjKlMnOp" not in out
    assert parsed["role"] == "r"
