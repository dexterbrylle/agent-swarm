"""Read only the selected launch's bounded, sanitized terminal output."""

from __future__ import annotations

import json
import os
import re
import stat
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping

from asw.cli import redact_held_out
from asw.store import one_line
from asw.redact import redact_output, sensitive_env_values

TAIL_BYTES = 32 * 1024
_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


@contextmanager
def _log_file(root: Path, mission: str, name: str) -> Iterator[tuple[int, os.stat_result]]:
    if any(not part or part in (".", "..") or "/" in part for part in (mission, name)):
        raise ValueError("Unsafe log path")
    with ExitStack() as stack:
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        stack.callback(os.close, directory)
        for part in (mission, "logs"):
            directory = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            stack.callback(os.close, directory)
        fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Log is not a regular file")
        yield fd, info


def worker_log_mtime(root: Path, mission: str, role: str, details: Mapping[str, Any]) -> str | None:
    token = details.get("spawn_token") if isinstance(details, Mapping) else None
    if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token):
        return None
    try:
        with _log_file(root, mission, f"{role}-{token}.log") as (_fd, info):
            last = info.st_mtime
    except (ValueError, OSError):
        return None
    return datetime.fromtimestamp(last, timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def worker_tail(root: Path, mission: str, role: str, details: Mapping[str, Any],
                spellings: list[str]) -> tuple[str, ...]:
    # Never open an arbitrary path from a ledger. Bind to the same filename as spawn.
    token = details.get("spawn_token") if isinstance(details, Mapping) else None
    if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token):
        return ("No captured log for this worker.",)
    name = f"{role}-{token}.log"
    try:
        with _log_file(root, mission, name) as (fd, info):
            offset = max(0, info.st_size - TAIL_BYTES)
            data = os.pread(fd, TAIL_BYTES, offset)
    except FileNotFoundError:
        return ("Waiting for the worker log...",)
    except (ValueError, OSError):
        return ("Log unavailable.",)

    if offset:
        # A partial first record could start halfway through a credential.
        data = data.partition(b"\n")[2]
        if not data:
            return ("Latest record exceeds the 32 KiB preview.",)
    text = _CSI.sub("", data.decode("utf-8", "replace"))
    text = "".join(c if c.isprintable() or c in "\n\r\t" else " " for c in text)
    try:
        text = redact_output(text, (*sensitive_env_values(), *spellings))
        text = redact_held_out(text, spellings)
    except (ValueError, RecursionError):
        return ("Log unavailable.",)
    lines = tuple(line.expandtabs(4) for line in text.splitlines() if line.strip())
    if not lines and details.get("streams_output") is False:
        return ("This worker reports output when it finishes.",)
    return lines[-500:] or ("Waiting for worker output...",)


_NOISE_TYPES = frozenset({
    "message_update",
    "tool_execution_update",
    "message_start",
    "turn_start",
    "turn_end",
    "agent_start",
    "agent_end",
    "session",
    "thinking_start",
    "thinking_end",
    "system",
    "rate_limit_event",
    "ping",
    "stream_event",
    "thread.started",
    "turn.started",
    "turn.completed",
})


def _tool_detail(args: Any) -> str:
    if isinstance(args, dict):
        for key in ("command", "path", "file_path", "pattern", "query", "glob"):
            val = args.get(key)
            if isinstance(val, str) and one_line(val):
                return one_line(val)
    return ""


def _error_text(value: Any) -> str:
    if isinstance(value, str):
        return one_line(value)
    if isinstance(value, dict):
        for key in ("message", "error", "text", "detail"):
            sub = value.get(key)
            if isinstance(sub, str) and one_line(sub):
                return one_line(sub)
    return ""


def preview_line(line: str) -> str:
    """Extract readable text from common worker envelopes. Drop noise records with no text."""
    if not line.lstrip().startswith("{"):
        return line
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return line
    if not isinstance(record, dict):
        return line

    kind = record.get("type") or record.get("event")

    # Pi tool execution events (checked before generic isError to preserve tool name).
    if kind == "tool_execution_start":
        tool = record.get("toolName") or record.get("name") or "tool"
        tool_name = one_line(str(tool))
        detail = _tool_detail(record.get("args") or record.get("input"))
        return f"{tool_name}  {detail}" if detail else tool_name
    if kind == "tool_execution_end":
        if record.get("isError"):
            tool = one_line(str(record.get("toolName") or record.get("name") or "tool"))
            msg = _error_text(record.get("result"))
            return f"error  {tool}: {msg}" if msg else f"error  {tool}"
        return ""

    # Errors are always surfaced even on lifecycle events.
    if record.get("is_error") or record.get("isError") or kind == "error":
        msg = _error_text(record.get("error") or record.get("message") or record.get("result"))
        if msg:
            return f"error  {msg}"
    if isinstance(record.get("error"), (str, dict)):
        msg = _error_text(record.get("error"))
        if msg:
            return f"error  {msg}"

    # Known stream noise / raw usage envelopes carry no readable text.
    if isinstance(kind, str) and kind in _NOISE_TYPES:
        return ""

    # Unwrap agy result envelopes like {"event": "result", "result": {"response": "..."}}.
    if kind == "result" and isinstance(record.get("result"), dict):
        inner = record["result"]
        for key in ("response", "result", "summary", "error"):
            val = inner.get(key)
            if isinstance(val, str) and one_line(val):
                return f"result  {one_line(val)}"
        return ""

    item = record.get("item") or record.get("message") or record
    if isinstance(item, str):
        return one_line(item) or line
    if not isinstance(item, dict):
        return line

    item_type = item.get("type")
    if item_type == "reasoning":
        return ""
    if item_type == "error":
        msg = _error_text(item.get("message") or item.get("error") or item.get("text"))
        return f"error  {msg}" if msg else ""
    if item_type == "file_change":
        changes = item.get("changes")
        if isinstance(changes, list) and changes:
            paths = [one_line(c["path"]) for c in changes if isinstance(c, dict) and isinstance(c.get("path"), str)]
            if paths:
                return f"file_change  {', '.join(paths[:5])}"
        path = item.get("path")
        if isinstance(path, str) and one_line(path):
            return f"file_change  {one_line(path)}"
        return ""

    content = item.get("content")
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if not isinstance(part, dict):
                continue
            ptype = part.get("type")
            if ptype in ("thinking", "signature", "redacted_thinking"):
                continue
            if ptype in ("tool_use", "toolCall") and isinstance(part.get("name"), str):
                tool_name = one_line(part["name"])
                detail = _tool_detail(part.get("input") or part.get("arguments"))
                parts.append(f"{tool_name} {detail}".strip())
            elif isinstance(part.get("text"), str) and one_line(part["text"]):
                parts.append(one_line(part["text"]))
            elif ptype is None and isinstance(part.get("name"), str) and one_line(part["name"]):
                parts.append(one_line(part["name"]))
        content = " ".join(parts)
        if not content and kind == "message_end":
            return ""

    for value in (item.get("text"), content, item.get("command"), item.get("result")):
        if isinstance(value, str) and one_line(value):
            label_raw = item.get("role") or item.get("type") or record.get("event") or record.get("type")
            label = one_line(label_raw) if isinstance(label_raw, str) else "output"
            return f"{label}  {one_line(value)}"
    if kind == "message_end":
        return ""
    return line
