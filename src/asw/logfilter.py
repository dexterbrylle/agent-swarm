"""The process between a worker and its log: no worker byte reaches permanent storage unsanitized.

``asw`` starts this filter instead of the worker. The filter leads the process group, runs the
worker inside it, reads the worker's stdout and stderr through pipes and writes the sanitized text to
its own stdout, the log. Nothing depends on the ``asw`` command that started it, so sanitizing
goes on after that command has exited, and raw output exists only in pipes and in this process.

Text is released at line boundaries, with possible continuations of known multiline secrets held
until they can be checked. JSONL stays JSONL. A line longer than ``MAX_LINE`` is released in parts,
each cut where no secret can be. Output without a newline still counts as progress: it only moves
the log's modification time.

``codex exec -o FILE`` is given a FIFO in an owner-only directory. Its message goes straight into
this process, and only the sanitized copy is published.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import selectors
import signal
import stat
import subprocess
import sys
import termios
import time
import tty
from pathlib import Path
from typing import Any, BinaryIO, Callable

from asw.redact import (
    _delete_ranges,
    _multiline_pattern,
    _multiline_patterns,
    _sequence_ranges,
    _strip_sequences,
    PEM_BEGIN_RE,
    REDACTED_SECRET,
    key_end,
    credential_value_state,
    key_prefix,
    redact_edges,
    redact_output,
    sensitive_env_values,
)
from asw.resources import stable_path

READ_SIZE = 256 * 1024
MAX_LINE = 4 * 1024 * 1024
OVERLAP = 64 * 1024  # longer than any credential, so one that starts before a cut ends before the buffer does
MAX_WAITING = 1024 * 1024
MAX_INPUT_BUF = 64 * 1024
TAIL_WINDOW = 16 * 1024 * 1024
MAX_SIDECAR = 64 * 1024 * 1024
MAX_TERMINAL_LOG = MAX_SIDECAR
DRAIN_S = 1.0  # how long a background child may keep the pipes busy after the worker itself has exited
START_FAILED = 127
_CRASHES = {signal.SIGSEGV, signal.SIGABRT, signal.SIGBUS, signal.SIGILL, signal.SIGFPE, signal.SIGTRAP, signal.SIGQUIT}

# Isolated from the worker's directory and PYTHON* variables; asw's own parent goes last on the path.
_BOOT = ("import sys; sys.path.append(sys.argv[1]); from asw.logfilter import main; "
         "raise SystemExit(main(sys.argv[2:]))")
_PTY_BOOT = ("import sys; sys.path.append(sys.argv[1]); from asw.logfilter import pty_main; "
             "raise SystemExit(pty_main(sys.argv[2:]))")
# Events that repeat a message as it grows. A secret in one is first seen cut off, where nothing can recognize it,
# and the finished message follows in an event of its own. Only the type is kept.
_PARTIAL_TYPES = ("message_update", "tool_execution_update")
_PARTIAL_PREFIX = re.compile(r'[ \t]*\{\s*"type"\s*:\s*"(message_update|tool_execution_update)"\s*[,}]')
_PARTIAL_MARKER = re.compile(r'"type"\s*:\s*"(message_update|tool_execution_update)"')
_LINE_CONTENT = re.compile(r"[^\r\n]+")


def _partial_type(line: str) -> str | None:
    if prefix := _PARTIAL_PREFIX.match(line):
        return prefix[1]
    if not line.lstrip().startswith("{"):
        return None
    if marker := _PARTIAL_MARKER.search(line):
        return marker[1]
    return None


def _partial_event(line: str) -> str:
    if prefix := _PARTIAL_PREFIX.match(line):
        return '{"type":"' + prefix[1] + '"}'
    try:
        event = json.loads(line)
    except (ValueError, RecursionError):
        if kind := _partial_type(line):
            return '{"type":"' + kind + '"}'
        return line
    if isinstance(event, dict) and event.get("type") in _PARTIAL_TYPES:
        return '{"type":"' + event["type"] + '"}'
    return line


def filter_command(
    argv: list[str], *, secrets_fd: int | None = None, status_fd: int | None = None,
    sidecar: tuple[Path, Path] | None = None, capture_output: bool = True,
) -> list[str]:
    """``argv`` run under the filter.

    ``secrets_fd`` is a pipe carrying a JSON list of values to redact besides those in the filter's
    own environment; they are never on a command line. On ``status_fd`` the filter reports whether the
    worker started. ``sidecar`` is ``(raw, published)``: the path the worker is told to write, and the
    sanitized copy. With ``capture_output`` False the worker keeps the terminal and only the sidecar is
    handled.
    """
    options = {
        "secrets_fd": secrets_fd, "status_fd": status_fd, "capture": capture_output,
        "sidecar": [str(path) for path in sidecar] if sidecar else None,
    }
    package_parent = stable_path(Path(__file__).resolve().parents[1])
    return [stable_path(sys.executable), "-I", "-S", "-c", _BOOT, package_parent, json.dumps(options), *argv]


def terminal_log_command(argv: list[str], log_path: Path) -> list[str]:
    """``argv`` run on a PTY that mirrors output live and keeps a sanitized, bounded private copy."""
    package_parent = stable_path(Path(__file__).resolve().parents[1])
    return [stable_path(sys.executable), "-I", "-S", "-c", _PTY_BOOT,
            package_parent, json.dumps({"log_path": str(log_path)}), *argv]


class StreamSanitizer:
    """Sanitize a byte stream incrementally. ``feed`` returns what is safe to write so far."""

    def __init__(self, secrets: tuple[str, ...]) -> None:
        self._secrets = secrets
        multiline = {secret.replace("\r\n", "\n") for secret in secrets if "\n" in secret}
        self._multiline = tuple(
            (secret, _multiline_pattern([secret.split("\n", 1)[0], ""]), _multiline_patterns(secret)[0][0])
            for secret in multiline
        )
        self._pending = ""  # completed lines that may start a multiline secret
        self._covered = 0  # leading characters of those lines already matched by a released secret
        self._overlap = max(OVERLAP, 2 * max(map(len, secrets), default=0),
                            2 * max((len(longest) for secret in multiline
                                     for _, longest in _multiline_patterns(secret)), default=0))
        self._chunks: list[str] = []  # the unfinished line
        self._held = 0
        self._key: str | None = None  # the line prefix of a private key whose end has not been seen
        self._dropping = False  # the remaining text on this line is unsafe to release
        self._drop_newline = False
        self._value_next: str | None = None  # "key"/"colon": the last line ended inside a credential's key: value
        self._tail = b""  # an incomplete UTF-8 sequence

    def feed(self, data: bytes) -> bytes:
        data = self._tail + data
        # Hold back a trailing partial UTF-8 sequence, or the character would be decoded as noise.
        cut = len(data)
        for back in range(1, min(4, len(data)) + 1):
            byte = data[-back]
            if byte >= 0xC0:
                if back < (2 if byte < 0xE0 else 3 if byte < 0xF0 else 4):
                    cut = len(data) - back
                break
            if byte < 0x80:
                break
        self._tail, text = data[cut:], data[:cut].decode("utf-8", "surrogateescape")
        head, newline, rest = text.rpartition("\n")
        out = []
        if newline:
            complete = "".join([*self._chunks, head, "\n"])
            if self._multiline:
                complete = self._multiline_text(complete, lookahead=rest)
            if complete:
                out.append(self._lines(complete))
            self._chunks, self._held = [], 0
        if rest:
            self._chunks.append(rest)
            self._held += len(rest)
        if self._held > MAX_LINE + self._overlap:
            if self._pending or self._covered:
                # A pending value must finish before the safe cut on this overlong line.
                line = "".join(self._chunks)
                if self._pending:
                    out.append(self._lines(self._multiline_text("", lookahead=line[:self._overlap])))
                if self._covered:
                    out.append(REDACTED_SECRET)
                    line = line[self._covered:]
                    self._covered = 0
                self._chunks, self._held = [line], len(line)
            if self._held > MAX_LINE + self._overlap:
                out.append(self._part_of_line())
        return "".join(out).encode("utf-8", "surrogateescape")

    def finish(self) -> bytes:
        """The last, unterminated line. A stream that was cut off may end inside a known secret."""
        text = "".join(self._chunks) + self._tail.decode("utf-8", "surrogateescape")
        self._chunks, self._held, self._tail = [], 0, b""
        if self._pending or self._covered:
            text = self._multiline_text(text, final=True)
        text = redact_edges(self._lines(text), self._secrets) if text else ""
        self._dropping = False
        return text.encode("utf-8", "surrogateescape")

    def _redact(self, text: str) -> str:
        return redact_output(text, self._secrets)

    def _multiline_text(self, text: str, *, final: bool = False, lookahead: str = "") -> str:
        """Release lines before the earliest possible continuation, masking completed matches."""
        text = self._pending + text
        cut = len(text)
        available = text + lookahead
        spans = [(0, self._covered)] if self._covered else []
        for secret, first, pattern in self._multiline:
            for prefix in first.finditer(available):
                start = prefix.start()
                if start >= len(text):
                    break
                if match := pattern.match(available, start):
                    spans.append(match.span())
                    continue
                if len(available) - start >= len(secret) + secret.count("\n"):
                    continue
                suffix = available[start:].replace("\r\n", "\n")
                if secret.startswith(suffix) or (suffix.endswith("\r") and secret.startswith(suffix[:-1] + "\n")):
                    if final:
                        if len(available) - start >= 6:
                            spans.append((start, len(available)))
                    else:
                        cut = min(cut, text.rfind("\n", 0, start) + 1)

        self._pending = text[cut:]
        if not cut:
            return ""
        if not spans:
            return text[:cut]
        # Leave PEM blocks for the existing private-key filter so it can track an open key across reads.
        keys = self._key_ranges(text[:cut])
        parts, end = [], 0
        for start, stop in sorted(spans):
            if start >= cut:
                break
            if start > end:
                parts.append(text[end:start])
            if stop > end:
                start, limit = max(start, end), min(stop, cut)
                for key_start, key_end_ in keys:
                    if key_end_ <= start:
                        continue
                    if key_start >= limit:
                        break
                    if start < key_start:
                        parts.append(_LINE_CONTENT.sub(REDACTED_SECRET, text[start:key_start]))
                    parts.append(text[max(start, key_start):min(limit, key_end_)])
                    start = min(limit, key_end_)
                # Preserve line boundaries for the line-based filters and the stdout/stderr interleaver.
                parts.append(_LINE_CONTENT.sub(REDACTED_SECRET, text[start:limit]))
                end = stop
        # Preserve a matched prefix in the pending lines while checking them for another secret.
        self._covered = max(0, end - cut)
        return "".join([*parts, text[end:cut]])

    def _key_ranges(self, text: str) -> list[tuple[int, int]]:
        ranges = []
        if self._key is not None:
            end, _ = key_end("\n" + text, 0, self._key)
            if end > 1:
                ranges.append((0, end - 1))
        if "PRIVATE KEY" in text:
            for begin in PEM_BEGIN_RE.finditer(text):
                start = begin.start()
                if not ranges or start >= ranges[-1][1]:
                    end, _ = key_end(text, begin.end(), key_prefix(text, start))
                    ranges.append((start, end))
        return ranges

    def _lines(self, text: str) -> str:
        separator = ""
        if self._dropping:
            head, newline, text = text.partition("\n")
            if self._key is None:
                self._remember_key(head)
            separator = newline if self._drop_newline else ""
            self._dropping = self._drop_newline = False
        if "message_update" in text or "tool_execution_update" in text:
            text = "\n".join(_partial_event(line)
                             if ("message_update" in line or "tool_execution_update" in line)
                             and line.lstrip().startswith("{") else line
                             for line in text.split("\n"))
        if self._key is not None:
            text = self._skip_key(text)
        self._remember_key(text)
        text, self._value_next = credential_value_state(text, self._value_next)
        return separator + self._redact(text)

    def _remember_key(self, text: str) -> None:
        if "PRIVATE KEY" not in text:
            if "\x1b" not in text and "\x9b" not in text and "\x9d" not in text:
                return
            text = _strip_sequences(text)
            if "PRIVATE KEY" not in text:
                return
        elif "\x1b" in text or "\x9b" in text or "\x9d" in text:
            text = _strip_sequences(text)
        for begin in PEM_BEGIN_RE.finditer(text):
            prefix = key_prefix(text, begin.start())
            if key_end(text, begin.end(), prefix)[1]:  # it may go on in what has not arrived yet
                self._key = prefix

    def _skip_key(self, text: str) -> str:
        """Drop the rest of a private key whose beginning was already replaced."""
        text = _strip_sequences(text)
        end, unfinished = key_end("\n" + text, 0, self._key)
        if unfinished:
            return ""
        self._key = None
        rest = text[max(end - 1, 0):]
        return rest[1:] if rest.startswith("\n") else rest  # the replacement already ended its line

    def _part_of_line(self) -> str:
        """Release most of an overlong line. A cut is safe where it does not change what is redacted."""
        text = "".join(self._chunks)
        started = not self._dropping
        had_key = self._key is not None
        event = _partial_type(text) if started and text.lstrip().startswith("{") else None
        if not had_key:
            self._remember_key(text)
        if started and self._key is None and not text.lstrip().startswith(("{", "[", '"')):
            whole = self._redact(text)
            target = len(text) - self._overlap
            # Also try a nearby word boundary or a cut just before the longest known value.
            boundary = max(text.rfind(" ", max(0, target - self._overlap), target),
                           text.rfind("\t", max(0, target - self._overlap), target))
            for cut in (target, boundary + 1 if boundary >= 0 else target - self._overlap):
                if cut <= 0:
                    break
                head = self._redact(text[:cut])
                if head + self._redact(text[cut:]) == whole:
                    self._chunks, self._held = [text[cut:]], len(text) - cut
                    return head
        self._dropping = True
        # Keep enough of a discarded line to detect a PEM header across the next read.
        self._chunks, self._held = [text[-self._overlap:]], self._overlap
        if not started or had_key:
            return ""
        if event is not None:
            return '{"type":"' + event + '"}\n'
        self._drop_newline = True
        return REDACTED_SECRET


def sanitized_tail(stream: BinaryIO, limit: int, secrets: tuple[str, ...] | None = None) -> str:
    """The last ``limit`` characters of a captured stream, redacted before it is cut. Memory stays bounded."""
    secrets = sensitive_env_values() if secrets is None else secrets
    sanitizer = StreamSanitizer(secrets)
    start = max(0, stream.seek(0, os.SEEK_END) - TAIL_WINDOW)
    if start and secrets:
        values = {secret.encode("utf-8", "surrogateescape") for secret in secrets if "\n" not in secret}
        multiline = {
            (re.compile(pattern.pattern.encode("utf-8", "surrogateescape")), len(longest.encode("utf-8", "surrogateescape")))
            for secret in secrets if "\n" in secret
            for pattern, longest in _multiline_patterns(secret.replace("\r\n", "\n"))
        }
        lookaround = max(1, max(map(len, values), default=0), max((size for _, size in multiline), default=0)) - 1
        before = min(start, lookaround)
        stream.seek(start - before)
        edge = stream.read(before + lookaround)
        # Rewind only for a literal that straddles the window, even if just one byte survives inside it.
        offset = before
        for value in values:
            if len(value) > 1:
                match = edge.find(value, max(0, before - len(value) + 1), before + len(value) - 1)
                if 0 <= match < before:
                    offset = min(offset, match)
        for pattern, size in multiline:
            match = pattern.search(edge, max(0, before - size + 1))
            while match is not None and match.start() < offset:
                if match.end() > before:
                    offset = match.start()
                    break
                match = pattern.search(edge, match.start() + 1)
        start += offset - before
    stream.seek(start)
    tail = b""
    while chunk := stream.read(READ_SIZE):
        tail = (tail + sanitizer.feed(chunk))[-4 * limit:]
    return (tail + sanitizer.finish()).decode("utf-8", errors="replace")[-limit:]


class _Log:
    """Interleave sanitized streams into one file without splitting a line of either."""

    def __init__(self, fd: int) -> None:
        self._fd = fd
        self._owner: Any = None  # the stream whose line is unfinished
        self._ended: set[Any] = set()
        self._waiting: list[tuple[Any, bytes]] = []
        self._size = 0

    def write(self, stream: Any, data: bytes) -> None:
        if not data:
            return self.touch()
        if self._owner not in (None, stream) and self._owner in self._ended:
            self._put(b"\n")  # its last line will never be finished
            self._release()
        if self._owner not in (None, stream):
            self._waiting.append((stream, data))
            self._size += len(data)
            self.touch()
            if self._size > MAX_WAITING:
                self._put(b"\n")
                self._release()
            return
        self._put(data)
        self._owner = None if data.endswith(b"\n") else stream
        if self._owner is None:
            self._release()

    def end(self, stream: Any) -> None:
        self._ended.add(stream)
        if self._owner == stream and self._waiting:
            self._put(b"\n")
            self._release()

    def close(self) -> None:
        if self._owner is not None and self._waiting:
            self._put(b"\n")
        self._release()

    def touch(self) -> None:
        """Output arrived that cannot be shown yet. The stall check reads the modification time."""
        try:
            os.utime(self._fd)
        except OSError:
            pass  # not a file

    def _release(self) -> None:
        waiting, self._waiting, self._size, self._owner = self._waiting, [], 0, None
        for stream, data in waiting:
            if self._owner not in (None, stream):
                self._put(b"\n")
            self._put(data)
            self._owner = None if data.endswith(b"\n") else stream

    def _put(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            view = view[os.write(self._fd, view):]


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        try:
            written = os.write(fd, view)
        except InterruptedError:
            continue
        except BlockingIOError:
            time.sleep(0.005)
            continue
        view = view[written:]


class _TerminalSanitizer:
    """Wrap ``StreamSanitizer`` so known secrets broken across line wraps are redacted before writing."""

    def __init__(self, secrets: tuple[str, ...]) -> None:
        self._inner = StreamSanitizer(secrets)
        self._secrets = tuple(s for s in secrets if "\n" not in s and "\r" not in s and len(s) > 1)
        self._pending = ""
        self._tail = b""

    def _decode(self, data: bytes, *, final: bool = False) -> str:
        data = self._tail + data
        if final:
            self._tail = b""
            return data.decode("utf-8", "surrogateescape")
        cut = len(data)
        for back in range(1, min(4, len(data)) + 1):
            byte = data[-back]
            if byte >= 0xC0:
                if back < (2 if byte < 0xE0 else 3 if byte < 0xF0 else 4):
                    cut = len(data) - back
                break
            if byte < 0x80:
                break
        self._tail = data[cut:]
        return data[:cut].decode("utf-8", "surrogateescape")

    @staticmethod
    def _unfinished_tail_start(text: str, end: int) -> int | None:
        """Start of an unfinished ESC/CSI/OSC ending at ``end``, or None."""
        # Check OSC first so a trailing \x1b inside an unclosed OSC holds the whole OSC.
        if "\x1b]" in text[:end] or "\x9d" in text[:end]:
            osc = max(text.rfind("\x1b]", 0, end), text.rfind("\x9d", 0, end))
            body = osc + (2 if text[osc] == "\x1b" else 1)
            if "\x07" not in text[body:end] and "\x9c" not in text[body:end] and "\x1b\\" not in text[body:end]:
                return osc
        pos = end
        while pos and "\x20" <= text[pos - 1] <= "\x2f":
            pos -= 1
        while pos and "\x30" <= text[pos - 1] <= "\x3f":
            pos -= 1
        if pos >= 2 and text[pos - 2:pos] == "\x1b[":
            return pos - 2
        if pos and text[pos - 1] == "\x9b":
            return pos - 1
        if end and text[end - 1] == "\x1b":
            return end - 1
        return None

    def _process(self, text: str, *, final: bool = False) -> bytes:
        text = self._pending + text
        self._pending = ""
        if not text:
            return self._inner.finish() if final else b""
        if not self._secrets:
            out = self._inner.feed(text.encode("utf-8", "surrogateescape"))
            return out + self._inner.finish() if final else out
        has_esc = "\x1b" in text or "\x9b" in text or "\x9d" in text
        drop = _sequence_ranges(text) if has_esc else []
        seq_ends = {end: start for start, end in drop}
        idx = 0
        while (idx := text.find("\n", idx)) != -1:
            start = idx
            while start:
                if text[start - 1] == "\r":
                    start -= 1
                elif start in seq_ends:
                    start = seq_ends[start]
                else:
                    break
            drop.append((start, idx + 1))
            idx += 1
        unfinished_cut = len(text)
        if not final:
            tail = len(text)
            while tail:
                if text[tail - 1] == "\r":
                    r_end = tail
                    while tail and text[tail - 1] == "\r":
                        tail -= 1
                    drop.append((tail, r_end))
                    if unfinished_cut == r_end:
                        unfinished_cut = tail
                    continue
                if has_esc and (esc_start := self._unfinished_tail_start(text, tail)) is not None:
                    drop.append((esc_start, tail))
                    if unfinished_cut == tail:
                        unfinished_cut = esc_start
                    tail = esc_start
                    continue
                if tail in seq_ends:
                    tail = seq_ends[tail]
                    continue
                break
        if drop:
            merged: list[tuple[int, int]] = []
            for start, end in sorted(drop):
                if merged and start <= merged[-1][1]:
                    merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
                else:
                    merged.append((start, end))
            joined, original = _delete_ranges(text, merged)
        else:
            joined, original = text, None
        spans: list[tuple[int, int]] = []
        hold_from = len(joined)
        for secret in self._secrets:
            start = joined.find(secret)
            while start != -1:
                end = start + len(secret)
                raw_start = original(start) if original is not None else start
                raw_end = original(end - 1) + 1 if original is not None else end
                # Leave single-line matches to StreamSanitizer so JSON values stay valid.
                if "\n" in text[raw_start:raw_end]:
                    spans.append((raw_start, raw_end))
                start = joined.find(secret, start + 1)
            longest = min(len(secret) - 1, len(joined))
            if final:
                for n in range(longest, 5, -1):
                    if joined.endswith(secret[:n]):
                        edge_start = len(joined) - n
                        raw_edge = original(edge_start) if original is not None else edge_start
                        if "\n" in text[raw_edge:]:
                            spans.append((raw_edge, len(text)))
                        break
            else:
                for n in range(longest, 0, -1):
                    if joined.endswith(secret[:n]):
                        hold_from = min(hold_from, len(joined) - n)
                        break
        if not final:
            cut = original(hold_from) if (original is not None and hold_from < len(joined)) else (
                unfinished_cut if hold_from == len(joined) else hold_from
            )
            for s_start, s_end in spans:
                if s_start < cut < s_end:
                    cut = s_start
            if cut < len(text) and len(text) - cut > OVERLAP:
                if len(joined) - hold_from >= 6:
                    spans.append((cut, len(text)))
                cut = len(text)
            head, self._pending = text[:cut], text[cut:]
            head_spans = [(a, b) for a, b in spans if b <= cut]
        else:
            head, head_spans = text, spans
        if head_spans:
            merged_spans: list[tuple[int, int]] = []
            for start, end in sorted(head_spans):
                if merged_spans and start <= merged_spans[-1][1]:
                    merged_spans[-1] = (merged_spans[-1][0], max(end, merged_spans[-1][1]))
                else:
                    merged_spans.append((start, end))
            parts: list[str] = []
            pos = 0
            for start, end in merged_spans:
                parts.append(head[pos:start])
                parts.append(REDACTED_SECRET)
                pos = end
            parts.append(head[pos:])
            head = "".join(parts)
        out = self._inner.feed(head.encode("utf-8", "surrogateescape")) if head else b""
        return out + self._inner.finish() if final else out

    def feed(self, data: bytes) -> bytes:
        return self._process(self._decode(data))

    def finish(self) -> bytes:
        return self._process(self._decode(b"", final=True), final=True)


class _TerminalLog:
    """Owner-only, size-bounded file keeping the tail of sanitized PTY output."""

    def __init__(self, path: Path, max_bytes: int) -> None:
        self._max_bytes = max(1, max_bytes)
        self._size = 0
        self._fd: int | None = None
        from asw.fsutil import private_mkdir
        private_mkdir(path.parent)
        flags = os.O_RDWR | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        fd = os.open(path, flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
                raise ValueError(f"Unsafe terminal log file: {path}")
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd

    def write(self, data: bytes) -> None:
        if self._fd is None or not data:
            return
        try:
            if self._size + len(data) <= self._max_bytes:
                _write_all(self._fd, data)
                self._size += len(data)
                return
            if len(data) >= self._max_bytes:
                kept = data[-self._max_bytes:]
            else:
                keep = max(0, self._max_bytes // 2 - len(data))
                if keep:
                    offset = max(0, self._size - keep)
                    old = os.pread(self._fd, self._size - offset, offset)
                    nl = old.find(b"\n")
                    if nl != -1 and nl + 1 < len(old):
                        old = old[nl + 1:]
                    kept = old + data
                else:
                    kept = data[-self._max_bytes:]
            os.ftruncate(self._fd, 0)
            os.lseek(self._fd, 0, os.SEEK_SET)
            _write_all(self._fd, kept)
            self._size = len(kept)
        except OSError:
            self.close()

    def close(self) -> None:
        if self._fd is not None:
            fd, self._fd = self._fd, None
            try:
                os.close(fd)
            except OSError:
                pass


def _copy_winsize(source_fd: int, target_fd: int) -> None:
    try:
        size = fcntl.ioctl(source_fd, termios.TIOCGWINSZ, b"\x00" * 8)
        fcntl.ioctl(target_fd, termios.TIOCSWINSZ, size)
    except OSError:
        pass


def _exit_like_child(code: int) -> int:
    if -code in _CRASHES:  # as a shell reports it; a second crash here would only produce a misleading report
        return 128 - code
    if code < 0:  # end the way the worker did, so that the caller sees the same status
        signal.signal(-code, signal.SIG_DFL) if -code not in (signal.SIGKILL, signal.SIGSTOP) else None
        os.kill(os.getpid(), -code)
        time.sleep(1)
    return code


def _child_exited(proc: subprocess.Popen[bytes]) -> bool:
    if proc.returncode is not None:
        return True
    try:
        return os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
    except ChildProcessError:
        return True


def _end_group(pgid: int) -> None:
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return
        except PermissionError:  # macOS reports this when only zombies remain
            break
        time.sleep(0.01)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass


def _watch_child(read_fd: int, child_pid: int, close_fds: tuple[int | None, ...]) -> None:
    """In its own session, end ``child_pid``'s process group if the wrapper dies without finishing (e.g. SIGKILL)."""
    os.setsid()
    for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM, signal.SIGQUIT, signal.SIGTSTP):
        signal.signal(sig, signal.SIG_IGN)
    for fd in close_fds:
        if fd is not None and fd != read_fd:
            try:
                os.close(fd)
            except OSError:
                pass
    while True:
        try:
            data = os.read(read_fd, 1)
        except InterruptedError:
            continue
        except OSError:
            data = b""
        if data:
            os._exit(0)
        break
    try:
        os.killpg(child_pid, signal.SIGKILL)
    except OSError:
        pass
    os._exit(0)


def _pump_pty(
    proc: subprocess.Popen[bytes],
    master_fd: int,
    stdin_fd: int | None,
    stdout_fd: int,
    log: _TerminalLog | None,
    secrets: tuple[str, ...],
    *,
    wake_fd: int | None = None,
    forward_pending: Callable[[], None] = lambda: None,
    release_slave: Callable[[], None] = lambda: None,
) -> None:
    sanitizer = _TerminalSanitizer(secrets)
    os.set_blocking(master_fd, False)
    stdout_open = True
    open_fds = {master_fd}
    input_buf = bytearray()
    master_events = selectors.EVENT_READ
    stdin_registered = stdin_fd is not None
    if stdin_fd is not None:
        open_fds.add(stdin_fd)
    with selectors.SelectSelector() as selector:
        selector.register(master_fd, master_events)
        if stdin_fd is not None:
            selector.register(stdin_fd, selectors.EVENT_READ)
        if wake_fd is not None:
            selector.register(wake_fd, selectors.EVENT_READ)
        deadline: float | None = None
        while master_fd in open_fds or not _child_exited(proc):
            forward_pending()
            exited = _child_exited(proc)
            if exited and deadline is None:
                deadline = time.monotonic() + DRAIN_S
            ready = selector.select(0.05 if exited else 0.5)
            events_by_fd = {key.fd: events for key, events in ready}
            if exited and not ready and master_fd in open_fds:
                release_slave()  # drained, so the last close discards nothing and the read below sees EOF
                events_by_fd[master_fd] = selectors.EVENT_READ
            for fd, events in events_by_fd.items():
                if fd == wake_fd:
                    try:
                        os.read(wake_fd, 64)
                    except OSError:
                        pass
                    forward_pending()
                elif fd == master_fd:
                    if events & selectors.EVENT_READ:
                        try:
                            chunk = os.read(master_fd, READ_SIZE)
                        except BlockingIOError:
                            chunk = None
                        except OSError as exc:
                            if exc.errno != errno.EIO:
                                raise
                            chunk = b""
                        if chunk:
                            if stdout_open:
                                try:
                                    _write_all(stdout_fd, chunk)
                                except OSError:
                                    stdout_open = False
                            if log is not None:
                                log.write(sanitizer.feed(chunk))
                        elif chunk == b"" or (exited and deadline is not None and time.monotonic() > deadline):
                            selector.unregister(master_fd)
                            open_fds.discard(master_fd)
                            input_buf.clear()
                            if stdin_fd is not None and stdin_fd in open_fds:
                                if stdin_registered:
                                    selector.unregister(stdin_fd)
                                    stdin_registered = False
                                open_fds.discard(stdin_fd)
                            continue
                    if (events & selectors.EVENT_WRITE) and input_buf and master_fd in open_fds:
                        try:
                            written = os.write(master_fd, input_buf)
                        except BlockingIOError:
                            written = 0
                        except OSError:
                            input_buf.clear()
                            if stdin_fd is not None and stdin_fd in open_fds:
                                if stdin_registered:
                                    selector.unregister(stdin_fd)
                                    stdin_registered = False
                                open_fds.discard(stdin_fd)
                            written = 0
                        if written:
                            del input_buf[:written]
                else:
                    try:
                        data = os.read(fd, READ_SIZE)
                    except BlockingIOError:
                        continue
                    except OSError:
                        data = b""
                    if not data:
                        selector.unregister(fd)
                        stdin_registered = False
                        open_fds.discard(fd)
                        continue
                    input_buf.extend(data)
            if master_fd in open_fds:
                want_master = selectors.EVENT_READ | (selectors.EVENT_WRITE if input_buf else 0)
                if want_master != master_events:
                    selector.modify(master_fd, want_master)
                    master_events = want_master
            if stdin_fd is not None and stdin_fd in open_fds:
                want_stdin = len(input_buf) <= MAX_INPUT_BUF
                if want_stdin and not stdin_registered:
                    selector.register(stdin_fd, selectors.EVENT_READ)
                    stdin_registered = True
                elif not want_stdin and stdin_registered:
                    selector.unregister(stdin_fd)
                    stdin_registered = False
            if exited and deadline is not None and time.monotonic() > deadline:
                break
    if log is not None:
        log.write(sanitizer.finish())


def pty_main(argv: list[str]) -> int:
    """Run ``command`` on a PTY, copying raw output live and sanitized output to a bounded private log."""
    options, command = json.loads(argv[0]), argv[1:]
    proc: subprocess.Popen[bytes] | None = None
    stdin_fd = sys.stdin.fileno()
    stdout_fd = sys.stdout.fileno()
    forward_stdin = os.isatty(stdin_fd)
    win_source = stdout_fd if os.isatty(stdout_fd) else (stdin_fd if forward_stdin else None)
    saved_termios: Any = None
    master_fd: int | None = None
    slave_fd: int | None = None
    log: _TerminalLog | None = None
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)
    watch_w: int | None = None
    watch_pid: int | None = None
    pending_signals: list[int] = []
    winch_pending = False

    def release_slave() -> None:
        nonlocal slave_fd
        if slave_fd is not None:
            os.close(slave_fd)
            slave_fd = None

    def handle_signal(number: int, frame: Any) -> None:
        nonlocal winch_pending
        if number == signal.SIGWINCH:
            winch_pending = True
        else:
            pending_signals.append(number)

    def forward_pending() -> None:
        nonlocal winch_pending
        if winch_pending:
            winch_pending = False
            if win_source is not None and master_fd is not None:
                _copy_winsize(win_source, master_fd)
        while pending_signals:
            number = pending_signals.pop(0)
            if proc is not None and not _child_exited(proc):
                try:
                    os.killpg(proc.pid, number)
                except OSError:
                    pass

    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, handle_signal)
    signal.set_wakeup_fd(wake_w, warn_on_full_buffer=False)

    secrets = _read_secrets(None)
    early_signal: int | None = None
    exit_code = 0
    try:
        try:
            log = _TerminalLog(Path(options["log_path"]), MAX_TERMINAL_LOG)
        except (OSError, ValueError):
            log = None
        master_fd, slave_fd = os.openpty()
        if win_source is not None:
            _copy_winsize(win_source, slave_fd)
        if forward_stdin:
            try:
                saved_termios = termios.tcgetattr(stdin_fd)
                termios.tcsetattr(slave_fd, termios.TCSANOW, saved_termios)
                tty.setraw(stdin_fd)
            except (OSError, termios.error):
                saved_termios = None
                forward_stdin = False
        if win_source is not None:
            signal.signal(signal.SIGWINCH, handle_signal)
        if pending_signals:
            early_signal = pending_signals[0]
        else:
            def setup_child() -> None:
                os.setsid()
                fcntl.ioctl(1, termios.TIOCSCTTY, 0)
            try:
                proc = subprocess.Popen(
                    command,
                    stdin=slave_fd if forward_stdin else None,
                    stdout=slave_fd,
                    stderr=slave_fd,
                    preexec_fn=setup_child,
                    close_fds=True,
                )
            except OSError as exc:
                message = f"asw pty: {exc}\n"
                if log is not None:
                    sanitizer = _TerminalSanitizer(secrets)
                    log.write(sanitizer.feed(message.encode("utf-8", "replace")))
                    log.write(sanitizer.finish())
                try:
                    _write_all(stdout_fd, message.encode("utf-8", "replace"))
                except OSError:
                    pass
                return START_FAILED
            # slave_fd stays open: if the child has already exited, closing the last one here makes macOS
            # wait for a reader that is not running yet, then throw the child's output away.
            try:
                watch_r, watch_w = os.pipe()
                pid = os.fork()
            except OSError:
                if watch_w is not None:
                    os.close(watch_w)
                    watch_w = None
                    os.close(watch_r)
            else:
                if pid == 0:
                    try:
                        stderr_fd = sys.stderr.fileno()
                    except (OSError, ValueError):
                        stderr_fd = None
                    _watch_child(
                        watch_r, proc.pid,
                        (watch_w, master_fd, slave_fd, stdin_fd, stdout_fd, stderr_fd, wake_r, wake_w,
                         log._fd if log is not None else None),
                    )
                os.close(watch_r)
                watch_pid = pid
            _pump_pty(
                proc, master_fd, stdin_fd if forward_stdin else None, stdout_fd, log, secrets,
                wake_fd=wake_r, forward_pending=forward_pending, release_slave=release_slave,
            )
    finally:
        signal.set_wakeup_fd(-1)
        if proc is not None and proc.returncode is None:
            _end_group(proc.pid)
            exit_code = proc.wait()
        if watch_w is not None:
            if proc is None or proc.returncode is not None:
                try:
                    os.write(watch_w, b"1")
                except OSError:
                    pass
            try:
                os.close(watch_w)
            except OSError:
                pass
        if watch_pid is not None:
            try:
                os.waitpid(watch_pid, 0)
            except OSError:
                pass
        for fd in (wake_r, wake_w, slave_fd, master_fd):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        if saved_termios is not None:
            try:
                termios.tcsetattr(stdin_fd, termios.TCSADRAIN, saved_termios)
            except (OSError, termios.error):
                pass
        if log is not None:
            log.close()
    if early_signal is not None:
        return _exit_like_child(-early_signal)
    return _exit_like_child(exit_code)


class _Sidecar:
    """Receive the file a worker writes without letting its raw text rest on disk."""

    def __init__(self, raw: Path, published: Path) -> None:
        self.raw, self.published = raw, published
        self.data = bytearray()
        self.oversized = False
        raw.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(raw.parent, 0o700)
        os.mkfifo(raw, 0o600)
        self.fd: int | None = os.open(raw, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        # A writer of our own, so that the worker closing the file is not the end of it.
        self._writer = os.open(raw, os.O_WRONLY | os.O_NONBLOCK | os.O_CLOEXEC)

    def receive(self) -> bool:
        """Take what has been written so far. True if there was anything."""
        received = False
        while self.fd is not None:
            try:
                chunk = os.read(self.fd, READ_SIZE)
            except BlockingIOError:
                break
            if not chunk:
                break
            received = True
            if not self.oversized:
                if len(self.data) + len(chunk) > MAX_SIDECAR:
                    self.oversized = True
                    self.data.clear()
                else:
                    self.data += chunk
        return received

    def publish(self, secrets: tuple[str, ...]) -> None:
        """Write the sanitized copy and remove every trace of the raw one."""
        from asw.fsutil import write_private_text

        try:
            self.receive()
            info = os.lstat(self.raw)
            if not self.oversized and stat.S_ISREG(info.st_mode):  # the worker replaced the FIFO
                fd = os.open(self.raw, os.O_RDONLY | os.O_NOFOLLOW)
                with os.fdopen(fd, "rb") as stream:
                    replacement = stream.read(MAX_SIDECAR + 1)
                self.oversized = len(replacement) > MAX_SIDECAR
                self.data = bytearray() if self.oversized else bytearray(replacement)
        except OSError:
            pass
        finally:
            self.discard()
        if self.oversized:
            try:
                print("asw logfilter: capture exceeded size limit", file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass
        elif self.data:
            text = self.data.decode("utf-8", "replace")
            write_private_text(self.published, redact_output(text, secrets))

    def discard(self) -> bool:
        if self.fd is not None:
            os.close(self.fd)
            os.close(self._writer)
            self.fd = None
        from asw.fsutil import remove_tree
        if remove_tree(self.raw.parent):
            return True
        try:
            print(f"asw logfilter: raw capture cleanup failed: {self.raw.parent}", file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass  # a broken stderr must not hide the sanitized output
        return False


def _read_secrets(fd: int | None) -> tuple[str, ...]:
    known = set(sensitive_env_values())
    if fd is not None:
        with os.fdopen(fd, "rb") as stream:
            known.update(json.loads(stream.read()))  # nothing at all means the sender died: do not start without them
    return tuple(sorted(known, key=lambda value: (-len(value), value)))


def _pump(proc: subprocess.Popen[bytes], secrets: tuple[str, ...], sidecar: _Sidecar | None) -> None:
    """Copy until the worker has exited and its pipes are drained."""
    log = _Log(sys.stdout.fileno())
    streams = {pipe.fileno(): StreamSanitizer(secrets) for pipe in (proc.stdout, proc.stderr) if pipe}
    with selectors.SelectSelector() as selector:  # kqueue and poll miss data arriving in a FIFO on macOS
        for fd in streams:
            os.set_blocking(fd, False)
            selector.register(fd, selectors.EVENT_READ)
        if sidecar is not None:
            selector.register(sidecar.fd, selectors.EVENT_READ, sidecar)
        open_streams, deadline = set(streams), None
        while open_streams or proc.poll() is None:
            exited = proc.poll() is not None
            if exited and deadline is None:
                deadline = time.monotonic() + DRAIN_S
            ready = selector.select(0 if exited else 0.05 if not open_streams else 0.5)
            for key, _ in ready:
                if key.data is not None:
                    continue
                try:
                    chunk = os.read(key.fd, READ_SIZE)
                except BlockingIOError:
                    continue
                if chunk:
                    log.write(key.fd, streams[key.fd].feed(chunk))
                else:
                    selector.unregister(key.fd)
                    open_streams.discard(key.fd)
                    log.write(key.fd, streams[key.fd].finish())
                    log.end(key.fd)
            if sidecar is not None and sidecar.receive() and streams:  # without streams, stdout is a terminal
                log.touch()
            # A child the worker left behind may hold the pipes open. What is already in them is read; then stop.
            if exited and (not ready or time.monotonic() > deadline):
                break
        for fd in open_streams:
            log.write(fd, streams[fd].finish())
    log.close()


def main(argv: list[str]) -> int:
    options, command = json.loads(argv[0]), argv[1:]
    proc: subprocess.Popen[bytes] | None = None

    def keep_running(number: int, frame: Any) -> None:
        """The whole group was signalled. Stay until the worker is gone, so its last output is kept."""

    # Handlers, not SIG_IGN: the worker must start with the default action, and exec resets only handlers.
    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, keep_running)

    def report(message: dict[str, Any]) -> None:
        if options["status_fd"] is not None:
            try:
                os.write(options["status_fd"], json.dumps(message).encode("utf-8"))
            except BrokenPipeError:
                pass  # the caller no longer reads status
            finally:
                os.close(options["status_fd"])

    sidecar = None
    try:
        secrets = _read_secrets(options["secrets_fd"])
        if options["sidecar"]:
            sidecar = _Sidecar(*map(Path, options["sidecar"]))
        pipe = subprocess.PIPE if options["capture"] else None
        proc = subprocess.Popen(command, stdout=pipe, stderr=pipe)  # stdin is the worker's
    except Exception as exc:
        if sidecar is not None:
            sidecar.discard()
        report({"error": type(exc).__name__, "errno": getattr(exc, "errno", None),
                "strerror": getattr(exc, "strerror", None), "filename": getattr(exc, "filename", None)})
        return START_FAILED
    report({"pid": proc.pid})
    try:
        _pump(proc, secrets, sidecar)
    finally:
        if sidecar is not None:
            sidecar.publish(secrets)
    return _exit_like_child(proc.wait())


def start_filtered(
    argv: list[str], *, secrets: tuple[str, ...], sidecar: tuple[Path, Path] | None = None,
    before_start: Callable[[Any], None] = lambda proc: None,
    popen: Callable[..., Any] = subprocess.Popen, **kwargs: Any,
) -> Any:
    """Start ``argv`` under the filter and return the filter's process.

    The worker starts only once the filter has its secrets, which are sent after ``before_start(process)``
    has returned. So a caller that records the process there cannot leave an unrecorded worker behind,
    even if it is killed: the filter then reads an empty pipe and exits.

    Raises the error the worker's own start would have raised: a missing program is still
    ``FileNotFoundError``. The caller's file descriptors, environment and session arguments pass through.
    """
    secrets_read, secrets_write = os.pipe()
    status_read, status_write = os.pipe()
    try:
        proc = popen(
            filter_command(argv, secrets_fd=secrets_read, status_fd=status_write, sidecar=sidecar),
            pass_fds=(secrets_read, status_write), stderr=subprocess.DEVNULL, **kwargs,
        )
    except BaseException:
        for fd in (secrets_write, status_read):
            os.close(fd)
        raise
    finally:
        os.close(secrets_read)
        os.close(status_write)
    try:
        before_start(proc)
        os.set_blocking(secrets_write, True)
        with os.fdopen(secrets_write, "wb", closefd=False) as stream:
            stream.write(json.dumps(secrets).encode("utf-8"))
    except BrokenPipeError:
        pass  # it died first; the status says why
    except BaseException:
        os.close(secrets_write)
        os.close(status_read)
        proc.wait()
        raise
    os.close(secrets_write)
    with os.fdopen(status_read, "rb") as stream:
        answer = stream.read()
    if answer and "pid" in (status := json.loads(answer)):
        return proc
    proc.wait()
    if not answer:
        raise RuntimeError("the output filter did not start")
    if status["errno"] is not None:
        raise OSError(status["errno"], status["strerror"], status["filename"])
    raise RuntimeError(f"the worker did not start: {status['error']}")
