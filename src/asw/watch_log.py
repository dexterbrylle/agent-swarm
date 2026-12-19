"""Read only the selected launch's bounded, sanitized terminal output."""

from __future__ import annotations

import json
import os
import re
import stat
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Mapping

from asw.cli import redact_held_out
from asw.store import one_line
from asw.redact import redact_output, sensitive_env_values

TAIL_BYTES = 32 * 1024
_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def worker_tail(root: Path, mission: str, role: str, details: Mapping[str, Any],
                spellings: list[str]) -> tuple[str, ...]:
    # Never open an arbitrary path from a ledger. Bind to the same filename as spawn.
    token = details.get("spawn_token") if isinstance(details, Mapping) else None
    if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token):
        return ("No captured log for this worker.",)
    name = f"{role}-{token}.log"
    if any(not part or part in (".", "..") or "/" in part for part in (mission, name)):
        return ("Log unavailable.",)
    try:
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
                return ("Log unavailable.",)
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


def preview_line(line: str) -> str:
    """Extract readable text from common worker envelopes. Keep unknown records intact."""
    if not line.lstrip().startswith("{"):
        return line
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return line
    item = record.get("item") or record.get("message") or record
    if isinstance(item, str):
        return one_line(item) or line
    if not isinstance(item, dict):
        return line
    content = item.get("content")
    if isinstance(content, list):
        content = " ".join(value for part in content if isinstance(part, dict)
                           if isinstance(value := part.get("text") or part.get("name"), str))
    for value in (item.get("text"), content, item.get("command"), item.get("result")):
        if isinstance(value, str) and one_line(value):
            kind = item.get("role") or item.get("type") or record.get("event") or record.get("type")
            label = one_line(kind) if isinstance(kind, str) else "output"
            return f"{label}  {one_line(value)}"
    return line
