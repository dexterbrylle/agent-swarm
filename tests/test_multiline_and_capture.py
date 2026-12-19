import io
import json
import os
import subprocess
import sys

import pytest

from asw import logfilter
from asw.redact import REDACTED_SECRET, redact_output, sensitive_env_values
from asw.spawn import extract_host_result_and_usage


@pytest.mark.parametrize("value_break, output_break", [("\n", "\n"), ("\n", "\r\n"), ("\r\n", "\n")])
@pytest.mark.parametrize("prefix", ["", "API_KEY="])
def test_multiline_secret_at_every_read_boundary(value_break, output_break, prefix):
    lines = ("aébcdefgh", "ijklmnop", "qrstuvwx")
    secrets = sensitive_env_values({"API_KEY": value_break.join(lines)})
    raw = (output_break.join(("before", prefix + lines[0], *lines[1:], "after")) + output_break).encode()
    chunkings = [(raw,), tuple(raw[i:i + 1] for i in range(len(raw)))]
    chunkings.extend((raw[:i], raw[i:]) for i in range(1, len(raw)))
    for chunks in chunkings:
        sanitizer = logfilter.StreamSanitizer(secrets)
        output = b"".join(sanitizer.feed(chunk) for chunk in chunks) + sanitizer.finish()
        assert all(line.encode() not in output for line in lines)
        assert REDACTED_SECRET.encode() in output
        assert output.startswith(b"before" + output_break.encode() + prefix.encode())
        assert output.endswith(b"after" + output_break.encode())


@pytest.mark.parametrize("depth", [0, 1, 2])
@pytest.mark.parametrize("value_breaks", [("\n", "\n"), ("\r\n", "\r\n"), ("\n", "\r\n")])
def test_mixed_endings_at_every_byte_split(depth, value_breaks):
    lines = ("aébcdefgh", "ijklmnop", "qrstuvwx")
    secrets = sensitive_env_values({"API_KEY": lines[0] + value_breaks[0] + lines[1] + value_breaks[1] + lines[2]})
    value = lines[0] + "\r\n" + lines[1] + "\n" + lines[2]
    for _ in range(depth):
        value = json.dumps(value, ensure_ascii=False)[1:-1]
    text = f"before\r\nresult: {value}\nafter\r\n"
    assert redact_output(text, secrets) == f"before\r\nresult: {REDACTED_SECRET}\nafter\r\n"
    raw = text.encode()
    marker = REDACTED_SECRET if depth else f"{REDACTED_SECRET}\r\n{REDACTED_SECRET}\n{REDACTED_SECRET}"
    expected = f"before\r\nresult: {marker}\nafter\r\n".encode()
    for split in range(len(raw) + 1):
        sanitizer = logfilter.StreamSanitizer(secrets)
        assert sanitizer.feed(raw[:split]) + sanitizer.feed(raw[split:]) + sanitizer.finish() == expected


def test_mixed_endings_with_a_hundred_lines():
    lines = [f"block-{i:03}" for i in range(100)]
    value = "".join(line + ("\r\n" if i % 2 else "\n") for i, line in enumerate(lines[:-1])) + lines[-1]
    secrets = ("\n".join(lines),)
    for _ in range(3):
        assert redact_output(value, secrets) == REDACTED_SECRET
        sanitizer = logfilter.StreamSanitizer(secrets)
        raw = value.encode() + b"\n"
        output = b"".join(sanitizer.feed(bytes([byte])) for byte in raw) + sanitizer.finish()
        assert output.count(REDACTED_SECRET.encode()) >= 1
        assert all(line.encode() not in output for line in lines)
        value = json.dumps(value)[1:-1]


@pytest.mark.parametrize("prefix", [REDACTED_SECRET, "[REDACTED_PREFIX]"])
def test_mixed_endings_with_json_lines_and_redacted_prefix(prefix):
    secrets = (f'{prefix}\n"ijklmnop"\nqrstuvwx',)
    value = f'{prefix}\r\n"ijklmnop"\nqrstuvwx'
    assert redact_output(f"before\n{value}\nafter\n", secrets) == f"before\n{REDACTED_SECRET}\nafter\n"


def test_mixed_endings_in_nested_json():
    value = "aébcdefgh\nijklmnop\r\nqrstuvwx"
    secrets = ("aébcdefgh\nijklmnop\nqrstuvwx",)
    document = json.dumps({"message": json.dumps({"value": value}), "other": "ordinary"})
    output = json.loads(redact_output(document, secrets))
    assert json.loads(output["message"]) == {"value": REDACTED_SECRET}
    assert output["other"] == "ordinary"


@pytest.mark.parametrize("depth", [0, 1, 2])
def test_mixed_endings_across_tail_window(monkeypatch, depth):
    secrets = ("aébcdefgh\r\nijklmnop\r\nqrstuvwx",)
    value, after = "aébcdefgh\r\nijklmnop\nqrstuvwx", b"\r\nordinary end\n"
    for _ in range(depth):
        value = json.dumps(value, ensure_ascii=False)[1:-1]
    raw = value.encode()
    for retained in range(1, len(raw)):
        monkeypatch.setattr(logfilter, "TAIL_WINDOW", retained + len(after))
        tail = logfilter.sanitized_tail(io.BytesIO(b"ordinary before " + raw + after), 200, secrets)
        assert tail.startswith(REDACTED_SECRET)
        assert tail.replace(REDACTED_SECRET, "").lstrip("\r\n") == after.decode().lstrip("\r\n")


def test_mixed_endings_in_sidecar(tmp_path):
    raw, published = tmp_path / "raw" / "capture", tmp_path / "published"
    sidecar = logfilter._Sidecar(raw, published)
    try:
        os.write(sidecar._writer, b"before\nabcdefgh\r\nijklmnop\nqrstuvwx\nafter\n")
        sidecar.publish(("abcdefgh\r\nijklmnop\r\nqrstuvwx",))
        assert published.read_text() == f"before\n{REDACTED_SECRET}\nafter\n"
    finally:
        sidecar.discard()


@pytest.mark.parametrize("secrets", [("abcdefgh",), ("abcdefgh\nijklmnop",)])
def test_unrelated_completed_lines_are_emitted_immediately(secrets):
    sanitizer = logfilter.StreamSanitizer(secrets)
    jsonl = b'  {"type":"progress","text":"hello"}\r\n'
    assert sanitizer.feed(jsonl) == jsonl
    assert sanitizer.feed(b"ordinary\npart") == b"ordinary\n"
    assert sanitizer.feed(b"ial\nunterminated") == b"partial\n"
    assert sanitizer.finish() == b"unterminated"


def test_failed_multiline_candidate_releases_unchanged_lines():
    sanitizer = logfilter.StreamSanitizer(("abcdefgh\nijklmnop",))
    assert sanitizer.feed(b"prefix abcdefgh\n") == b""
    assert sanitizer.feed(b"unrelated\r\n") == b"prefix abcdefgh\nunrelated\r\n"
    assert sanitizer.finish() == b""


def test_failed_multiline_candidate_with_unfinished_following_text():
    sanitizer = logfilter.StreamSanitizer(("abcdefgh\nijklmnop",))
    assert sanitizer.feed(b"prefix abcdefgh\nunrelated") == b"prefix abcdefgh\n"
    assert sanitizer.finish() == b"unrelated"


def test_multiline_secret_with_an_unterminated_last_line():
    secrets = sensitive_env_values({"API_KEY": REDACTED_SECRET + "\nijklmnop"})
    for chunks in [(b"before " + REDACTED_SECRET.encode() + b"\n", b"ijklmnop"),
                   (b"before " + REDACTED_SECRET.encode() + b"\nijklmnop",)]:
        sanitizer = logfilter.StreamSanitizer(secrets)
        output = b"".join(sanitizer.feed(chunk) for chunk in chunks) + sanitizer.finish()
        assert output == f"before {REDACTED_SECRET}\n{REDACTED_SECRET}".encode()


def test_multiline_secret_before_overlong_continuation(monkeypatch):
    monkeypatch.setattr(logfilter, "MAX_LINE", 80)
    monkeypatch.setattr(logfilter, "OVERLAP", 16)
    sanitizer = logfilter.StreamSanitizer(("abcdefgh\nijklmnop",))
    suffix = b" " + b"z" * 256
    output = sanitizer.feed(b"abcdefgh\n") + sanitizer.feed(b"ijklmnop" + suffix) + sanitizer.finish()
    assert b"abcdefgh" not in output and b"ijklmnop" not in output
    assert output.endswith(suffix)


def test_multiline_literal_matching_a_prefix_of_a_private_key():
    key_prefix = "-----BEGIN PRIVATE KEY-----\nsyntheticFirstLine"
    secrets = sensitive_env_values({"API_KEY": key_prefix})
    sanitizer = logfilter.StreamSanitizer(secrets)
    output = sanitizer.feed((key_prefix + "\n").encode())
    output += sanitizer.feed(b"syntheticLaterLine\n-----END PRIVATE KEY-----\nafter\n")
    output += sanitizer.finish()
    assert b"PRIVATE KEY" not in output and b"synthetic" not in output
    assert output.endswith(b"after\n")


def test_overlapping_multiline_secrets():
    sanitizer = logfilter.StreamSanitizer(("abcdefgh\nijklmnop", "ijklmnop\nqrstuvwx"))
    output = b"".join(sanitizer.feed(line) for line in (b"abcdefgh\n", b"ijklmnop\n", b"qrstuvwx\n"))
    output += sanitizer.finish()
    assert all(part not in output for part in (b"abcdefgh", b"ijklmnop", b"qrstuvwx"))


@pytest.mark.parametrize("value, raw", [("synthetic-tail-123456789", "synthetic-tail-123456789"),
                                       ("abcdefgh\nijklmnop", "abcdefgh\r\nijklmnop")])
@pytest.mark.parametrize("retained", [1, 8])
def test_tail_redacts_secret_across_seek_window(monkeypatch, value, raw, retained):
    after = b"\nordinary end\n"
    monkeypatch.setattr(logfilter, "TAIL_WINDOW", retained + len(after))
    secrets = sensitive_env_values({"API_KEY": value})
    stream = io.BytesIO(b"ordinary before " + raw.encode() + after)
    tail = logfilter.sanitized_tail(stream, 200, secrets)
    assert tail.startswith(REDACTED_SECRET)
    assert tail.replace(REDACTED_SECRET, "").lstrip("\r\n") == after.decode().lstrip("\n")


@pytest.mark.parametrize("chunks", [(b"OVERFLOWtail",), (b"ABCD", b"EFGHI", b"tail"), (b"ABCDEFGH", b"I", b"tail")])
def test_fifo_overflow_discards_all_chunks(tmp_path, monkeypatch, capsys, chunks):
    monkeypatch.setattr(logfilter, "MAX_SIDECAR", 8)
    raw, published = tmp_path / "raw" / "capture", tmp_path / "published"
    sidecar = logfilter._Sidecar(raw, published)
    try:
        for chunk in chunks:
            os.write(sidecar._writer, chunk)
            assert sidecar.receive()
        sidecar.publish(())
        assert not published.exists() and not raw.parent.exists()
        diagnostic = capsys.readouterr().err
        assert "capture" in diagnostic and "size limit" in diagnostic
        assert all(chunk.decode() not in diagnostic for chunk in chunks)
    finally:
        sidecar.discard()


@pytest.mark.parametrize("replacement", [False, True])
def test_sidecar_at_limit_is_published(tmp_path, monkeypatch, capsys, replacement):
    message = b"01234567"
    monkeypatch.setattr(logfilter, "MAX_SIDECAR", len(message))
    raw, published = tmp_path / "raw" / "capture", tmp_path / "published"
    sidecar = logfilter._Sidecar(raw, published)
    try:
        if replacement:
            raw.unlink()
            raw.write_bytes(message)
        else:
            os.write(sidecar._writer, message)
        sidecar.publish(())
        assert published.read_bytes() == message and not raw.parent.exists()
        assert capsys.readouterr().err == ""
    finally:
        sidecar.discard()


@pytest.mark.parametrize("replacement", [False, True])
def test_filter_discards_oversized_sidecar_and_codex_uses_stdout(tmp_path, replacement):
    raw, published = tmp_path / "raw" / "capture", tmp_path / "published"
    marker = "synthetic-capture-only"
    worker = """
import json, sys
from pathlib import Path
raw = Path(sys.argv[1])
if sys.argv[2] == 'True':
    raw.unlink()
with raw.open('wb') as stream:
    stream.write(b'synthetic-capture-only' * 32768)
    stream.write(b'last-chunk')
print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': json.dumps({
    'role': 'w-filter', 'status': 'PASS', 'summary': 'stdout fallback', 'claims': []})}}))
"""
    command = logfilter.filter_command([sys.executable, "-c", worker, str(raw), str(replacement)],
                                       sidecar=(raw, published))
    boot = command.index("-c") + 1
    command[boot] = command[boot].replace("raise SystemExit(main(", "import asw.logfilter; "
                                          "asw.logfilter.MAX_SIDECAR = 8; raise SystemExit(main(")
    result = subprocess.run(command, capture_output=True, text=True, timeout=10, check=True)
    assert not published.exists() and not raw.parent.exists()
    assert "size limit" in result.stderr and marker not in result.stderr and "last-chunk" not in result.stderr
    parsed, _, _ = extract_host_result_and_usage("codex", result.stdout, codex_output_path=published)
    assert parsed is not None and parsed["summary"] == "stdout fallback"
