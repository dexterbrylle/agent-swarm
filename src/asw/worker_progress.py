"""Bounded, redacted progress steps parsed from a worker's own CLI log."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shlex
import threading
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from asw.store import one_line
from asw.watch_log import _log_file

WORKER_WINDOW = 2 * 1024 * 1024
WATCH_WINDOW = 128 * 1024
TASK_LIMIT = 16 * 1024
MAX_STEPS = 100
MAX_FILES = 50
MAX_CACHE = 256
MAX_CACHE_BYTES = 16 * 1024 * 1024

KINDS = ("command", "read", "edit", "search", "message", "tool", "error")
STATUSES = ("running", "ok", "failed", "unknown")

_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_SHELL_WRAP = re.compile(
    r"^\s*(?:/bin/|/usr/bin/)?(?:zsh|bash|sh|dash)\s+-(?:l?c|lc?)\s+(.*)$",
    re.S,
)
_COMMAND_TOOLS = frozenset({
    "bash", "exec", "run_command", "command", "shell", "terminal",
    "run_shell_command", "execute_command", "execute",
})
_READ_TOOLS = frozenset({
    "read", "read_file", "read_many_files", "view", "view_file", "open_file",
    "readfile",
})
_EDIT_TOOLS = frozenset({
    "edit", "write", "write_file", "edit_file", "replace_file_content",
    "multi_replace_file_content", "create_file", "delete_file", "apply_patch",
    "notebook_edit", "multiedit", "str_replace_editor", "file_change",
})
_SEARCH_TOOLS = frozenset({
    "grep", "grep_search", "search", "search_file_content", "search_files",
    "find", "find_by_name", "glob", "web_search",
})
_SKIP_TYPES = (
    "message_update", "tool_execution_update", "message_start", "turn_start",
    "turn_end", "agent_start", "agent_end", "session", "thinking_start",
    "thinking_end", "stream_event", "ping", "thread.started", "turn.started",
    "turn.completed", "init", "rate_limit_event",
)

_CACHE: "OrderedDict[tuple[Any, ...], dict[str, Any]]" = OrderedDict()
_CACHE_BYTES = 0
_CACHE_LOCK = threading.Lock()

_MISSING = object()


def _value_bytes(value: Any) -> int:
    if isinstance(value, str):
        return len(value.encode("utf-8", "replace")) + 49
    if isinstance(value, dict):
        return 64 + sum(_value_bytes(k) + _value_bytes(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return 56 + sum(_value_bytes(item) for item in value)
    return 8


def _entry_bytes(entry: dict[str, Any]) -> int:
    return (
        64
        + int(entry.get("analysis_bytes", 0))
        + sum(_value_bytes(value) for value in entry.get("projections", {}).values())
    )


def _evict_locked() -> None:
    global _CACHE_BYTES
    while _CACHE and (len(_CACHE) > MAX_CACHE or _CACHE_BYTES > MAX_CACHE_BYTES):
        _, value = _CACHE.popitem(last=False)
        _CACHE_BYTES -= int(value.get("bytes", 0))


def _cache_get(key: tuple[Any, ...]) -> dict[str, Any] | None:
    with _CACHE_LOCK:
        value = _CACHE.get(key)
        if value is not None:
            _CACHE.move_to_end(key)
        return value


def _cache_put(key: tuple[Any, ...], entry: dict[str, Any]) -> None:
    global _CACHE_BYTES
    with _CACHE_LOCK:
        old = _CACHE.pop(key, None)
        if old is not None:
            _CACHE_BYTES -= int(old.get("bytes", 0))
        entry["bytes"] = _entry_bytes(entry)
        entry["_cache_key"] = key
        _CACHE[key] = entry
        _CACHE_BYTES += entry["bytes"]
        _evict_locked()


def _new_entry(analysis: dict[str, Any], *, size: int | None = None, mtime_ns: int | None = None) -> dict[str, Any]:
    return {
        "analysis": analysis,
        "projections": {},
        "size": size,
        "mtime_ns": mtime_ns,
        "analysis_bytes": _value_bytes(analysis),
    }


def _project_cached(entry: dict[str, Any], key: tuple[Any, ...], build: Any) -> dict[str, Any]:
    global _CACHE_BYTES
    with _CACHE_LOCK:
        cached = entry["projections"].get(key)
    if cached is not None:
        return cached
    value = build()
    with _CACHE_LOCK:
        existing = entry["projections"].get(key)
        if existing is not None:
            return existing
        entry["projections"][key] = value
        stored_key = entry.get("_cache_key")
        if stored_key is not None and _CACHE.get(stored_key) is entry:
            new_bytes = _entry_bytes(entry)
            _CACHE_BYTES += new_bytes - int(entry.get("bytes", 0))
            entry["bytes"] = new_bytes
            _CACHE.move_to_end(stored_key)
            _evict_locked()
    return value


def _reject_constant(name: str) -> None:
    raise ValueError(f"Non-finite JSON constant: {name}")


def _plain(text: str, *, keep_newlines: bool = True) -> str:
    text = _ANSI.sub("", text)
    allowed = "\n\r\t" if keep_newlines else ""
    return "".join(c if c.isprintable() or c in allowed else " " for c in text)


def _mtime_iso(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _empty(notice: str, *, last_activity_at: str | None = None, truncated: bool = False) -> dict[str, Any]:
    return {
        "steps": [],
        "notice": notice,
        "last_activity_at": last_activity_at,
        "truncated": truncated,
    }


def _quick_skip(line: str) -> bool:
    stripped = line.lstrip()
    if not stripped.startswith("{"):
        return True
    head = stripped[:96]
    for kind in _SKIP_TYPES:
        if (f'{{"type":"{kind}"' in head or f'{{"type": "{kind}"' in head
                or f'{{"event":"{kind}"' in head or f'{{"event": "{kind}"' in head):
            return True
    return False


def _hash_id(prefix: str, *parts: Any) -> str:
    raw = "\0".join(str(part) for part in parts)
    return f"{prefix}:{hashlib.sha1(raw.encode('utf-8', 'replace')).hexdigest()[:16]}"


def _hash_text(prefix: str, raw_line: str, index: int = 0) -> str:
    return _hash_id(prefix, raw_line, index)


def _get(obj: Any, *names: str) -> Any:
    if not isinstance(obj, Mapping):
        return None
    for name in names:
        if name in obj:
            return obj[name]
    lowered = {str(k).lower(): v for k, v in obj.items() if isinstance(k, str)}
    for name in names:
        value = lowered.get(name.lower())
        if value is not None:
            return value
    return None


def _str_value(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return str(value)
    return ""


def _text_from(value: Any, depth: int = 0) -> str:
    if depth > 4:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = [_text_from(item, depth + 1) for item in value[:200]]
        return "\n".join(part for part in parts if part)
    if isinstance(value, Mapping):
        for key in ("text", "content", "output", "error", "message", "result", "response"):
            if key in value:
                text = _text_from(value[key], depth + 1)
                if text:
                    return text
        return ""
    return ""


def _error_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        for key in ("message", "error", "text", "detail"):
            if key in value:
                text = _text_from(value[key], 1)
                if text:
                    return text
    return _text_from(value)


def _timestamp(*objs: Any) -> float | None:
    for obj in objs:
        if not isinstance(obj, Mapping):
            continue
        for key in ("timestamp", "ts", "time", "created_at"):
            value = obj.get(key)
            if isinstance(value, str) and value:
                try:
                    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
                except ValueError:
                    continue
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.timestamp()
            if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
                return float(value)
    return None


def _explicit_duration(*objs: Any) -> float | None:
    for obj in objs:
        if not isinstance(obj, Mapping):
            continue
        for key in ("duration_seconds", "duration_s"):
            value = obj.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0:
                return float(value)
        value = obj.get("duration_ms")
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0:
            return float(value) / 1000.0
    return None


def _finish(step: dict[str, Any], status: str, *, duration: Any = _MISSING, end_ts: float | None = None) -> None:
    step["status"] = status
    if duration is not _MISSING and duration is not None:
        if isinstance(duration, (int, float)) and not isinstance(duration, bool) and math.isfinite(duration) and duration >= 0:
            step["duration_s"] = float(duration)
    if step.get("duration_s") is None and step.get("_ts") is not None and end_ts is not None and end_ts >= step["_ts"]:
        step["duration_s"] = round(end_ts - step["_ts"], 3)


def _shell_word(word: str) -> bool:
    return word.rsplit("/", 1)[-1] in ("zsh", "bash", "sh", "dash")


def _unwrap_command(raw: str) -> str:
    text = raw.strip()
    if not text:
        return ""
    match = _SHELL_WRAP.match(text)
    if match is None:
        return text
    try:
        parts = shlex.split(text)
    except ValueError:
        parts = []
    if len(parts) >= 3 and _shell_word(parts[0]) and parts[1].startswith("-") and "c" in parts[1]:
        return " ".join(parts[2:])
    rest = match.group(1).strip()
    if len(rest) >= 2 and rest[0] == rest[-1] and rest[0] in ("'", '"'):
        rest = rest[1:-1]
    return rest


def _tool_kind(tool_name: str) -> str:
    name = tool_name.strip().lower()
    if name in _COMMAND_TOOLS or name.endswith("_command"):
        return "command"
    if name in _READ_TOOLS:
        return "read"
    if name in _EDIT_TOOLS:
        return "edit"
    if name in _SEARCH_TOOLS:
        return "search"
    return "tool"


def _describe_tool(kind: str, tool_name: str, args: Any) -> tuple[str, str, list[str], list[tuple[str, str]]]:
    """Return (label, detail, label_paths, files) before redaction."""
    name = tool_name or "tool"
    if kind == "command":
        raw_cmd = _str_value(_get(args, "command", "CommandLine", "cmd", "script", "Command"))
        command = _unwrap_command(raw_cmd)
        return command or name, command, [], []
    if kind in ("read", "edit"):
        path = _str_value(_get(
            args, "path", "file_path", "filePath", "Path", "AbsolutePath",
            "TargetFile", "target_file", "filename", "file", "directory",
        ))
        if path:
            action = "edit" if kind == "edit" else "read"
            return path, "", [path], [(path, action)]
        return name, "", [], []
    if kind == "search":
        pattern = _str_value(_get(args, "pattern", "Pattern", "query", "Query", "regex", "glob"))
        path = _str_value(_get(args, "path", "Path", "directory", "DirectoryPath", "dir"))
        paths = [path] if path else []
        if pattern and path:
            label = f"{pattern} in {path}"
        else:
            label = pattern or path or name
        return label, pattern, paths, []
    # Generic tool: keep the name plus the most useful single argument.
    detail = ""
    for key in ("command", "CommandLine", "path", "Path", "file_path", "pattern", "Pattern", "query", "url"):
        value = _str_value(_get(args, key))
        if value:
            detail = _unwrap_command(value) if key in ("command", "CommandLine") else value
            break
    label = f"{name} {detail}".strip() if detail else name
    return label, detail, [], []


def _ensure_step(
    steps: "OrderedDict[str, dict[str, Any]]",
    sid: str,
    *,
    kind: str = "tool",
    label: str = "",
    detail: str = "",
    detail_mode: str = "head",
    status: str = "running",
    ts: float | None = None,
    label_paths: list[str] | None = None,
    files: list[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    step = steps.get(sid)
    if step is None:
        step = {
            "id": sid,
            "kind": kind if kind in KINDS else "tool",
            "label": label,
            "detail": detail,
            "detail_mode": detail_mode,
            "status": status if status in STATUSES else "unknown",
            "duration_s": None,
            "_ts": ts,
            "_label_paths": list(label_paths or []),
            "files": list(files or []),
        }
        steps[sid] = step
        return step
    if label and not step.get("label"):
        step["label"] = label
    if label_paths and not step.get("_label_paths"):
        step["_label_paths"] = list(label_paths)
    if ts is not None and step.get("_ts") is None:
        step["_ts"] = ts
    for entry in files or []:
        if entry not in step["files"]:
            step["files"].append(entry)
    return step


def _set_output(step: dict[str, Any], output: str) -> None:
    if not output or not output.strip():
        return
    if step.get("kind") == "command":
        if not step.get("detail"):
            step["detail"] = output
            step["detail_mode"] = "tail"
        return
    if step.get("kind") == "message":
        return
    step["detail"] = output
    step["detail_mode"] = "tail"


def _codex_status(item: Mapping[str, Any]) -> str:
    status = item.get("status")
    exit_code = item.get("exit_code")
    if status in ("failed", "error"):
        return "failed"
    if isinstance(exit_code, int) and not isinstance(exit_code, bool):
        return "ok" if exit_code == 0 else "failed"
    if status in ("completed", "done", "success"):
        return "ok"
    if status in ("in_progress", "running"):
        return "running"
    return "unknown"


def _handle_codex(record: Mapping[str, Any], raw_line: str, steps: "OrderedDict[str, dict[str, Any]]") -> None:
    rec_type = record.get("type")
    item = record.get("item")
    if not isinstance(item, Mapping):
        return
    item_type = item.get("type")
    item_id = item.get("id")
    ts = _timestamp(record, item)
    if item_type == "reasoning":
        return
    if item_type == "error":
        if item.get("severity") == "warning":
            return
        message = _error_text(item.get("message") or item.get("error") or item.get("text"))
        sid = _hash_id("codex", item_id) if isinstance(item_id, str) and item_id else _hash_text("codex-err", raw_line)
        step = _ensure_step(
            steps, sid, kind="error", label=message or "Error", detail=message,
            status="failed" if rec_type == "item.completed" else "running", ts=ts,
        )
        if rec_type == "item.completed":
            _finish(step, "failed", duration=_explicit_duration(record, item), end_ts=ts)
        return
    if item_type == "tool_call":
        if item.get("tool") == "exec" and not any(
            item.get(key) for key in ("command", "input", "arguments", "name")
        ):
            return
        tool_name = _str_value(item.get("tool") or item.get("name")) or "tool"
        item_type = "tool"

    sid = _hash_id("codex", item_id) if isinstance(item_id, str) and item_id else _hash_text("codex", raw_line)
    if item_type == "command_execution":
        raw_command = _str_value(item.get("command"))
        command = _unwrap_command(raw_command)
        output = _text_from(item.get("aggregated_output"))
        status = "running" if rec_type == "item.started" else _codex_status(item)
        if rec_type == "item.updated" and status == "unknown":
            status = "running"
        step = _ensure_step(
            steps, sid, kind="command", label=command, detail=command,
            status=status, ts=ts if rec_type != "item.completed" else ts,
        )
        if not step.get("label") and command:
            step["label"] = command
        if not step.get("detail") and command:
            step["detail"] = command
        if status != "running":
            _finish(step, status, duration=_explicit_duration(record, item), end_ts=ts)
        return
    if item_type == "agent_message":
        text = _str_value(item.get("text"))
        if not text:
            return
        status = "ok" if rec_type == "item.completed" else "running"
        step = _ensure_step(
            steps, sid, kind="message", label=text, detail=text, status=status, ts=ts,
        )
        step["detail"] = text
        _finish(step, status, duration=_explicit_duration(record, item), end_ts=ts) if status != "running" else None
        return
    if item_type == "file_change":
        changes = item.get("changes") if isinstance(item.get("changes"), list) else []
        paths = [path for change in changes if isinstance(change, Mapping)
                 and isinstance(path := change.get("path"), str) and path]
        if not paths:
            path = item.get("path")
            paths = [path] if isinstance(path, str) and path else []
        files = [(path, "edit") for path in paths]
        if rec_type == "item.started":
            status = "running"
        elif rec_type == "item.completed":
            status = _codex_status(item)
            if status == "unknown":
                status = "ok"
        else:
            status = "running"
        step = _ensure_step(
            steps, sid, kind="edit", label=", ".join(paths) or "file change",
            status=status, ts=ts, label_paths=paths, files=[] if status == "failed" else files,
        )
        if status == "failed":
            step["files"] = []
        if status != "running":
            _finish(step, status, duration=_explicit_duration(record, item), end_ts=ts)
        return
    if item_type == "tool":
        tool_name = _str_value(item.get("tool") or item.get("name")) or "tool"
        args = item.get("arguments") or item.get("input") or item
        kind = _tool_kind(tool_name)
        label, detail, label_paths, files = _describe_tool(kind, tool_name, args)
        if rec_type == "item.started":
            status = "running"
        elif rec_type == "item.completed":
            status = _codex_status(item)
            if status == "unknown":
                status = "ok"
        else:
            status = "running"
        step = _ensure_step(
            steps, sid, kind=kind, label=label, detail=detail, detail_mode="head" if kind == "command" else "tail",
            status=status, ts=ts, label_paths=label_paths, files=files,
        )
        if status != "running":
            _finish(step, status, duration=_explicit_duration(record, item), end_ts=ts)


def _handle_pi(record: Mapping[str, Any], raw_line: str, steps: "OrderedDict[str, dict[str, Any]]") -> None:
    rec_type = record.get("type")
    call_id = record.get("toolCallId") or record.get("tool_call_id")
    tool_name = _str_value(record.get("toolName") or record.get("name")) or "tool"
    sid = (
        _hash_id("pi", call_id)
        if isinstance(call_id, (str, int)) and not isinstance(call_id, bool) and str(call_id)
        else _hash_text("pi-tool", raw_line)
    )
    ts = _timestamp(record)
    if rec_type == "tool_execution_start":
        args = record.get("args") or record.get("input") or {}
        kind = _tool_kind(tool_name)
        label, detail, label_paths, files = _describe_tool(kind, tool_name, args)
        _ensure_step(
            steps, sid, kind=kind, label=label, detail=detail,
            detail_mode="head" if kind == "command" else "tail", status="running",
            ts=ts, label_paths=label_paths, files=files,
        )
        return
    if rec_type == "tool_execution_end":
        result = record.get("result")
        output = _text_from(result)
        status = "failed" if record.get("isError") else "ok"
        step = steps.get(sid)
        if step is None:
            kind = _tool_kind(tool_name)
            step = _ensure_step(
                steps, sid, kind=kind, label=tool_name, detail=output if kind != "command" else "",
                detail_mode="tail", status=status, ts=ts,
            )
            if kind == "command" and output:
                step["detail"] = output
                step["detail_mode"] = "tail"
        _set_output(step, output)
        _finish(step, status, duration=_explicit_duration(record), end_ts=ts)
        return


def _handle_pi_message(record: Mapping[str, Any], raw_line: str, steps: "OrderedDict[str, dict[str, Any]]") -> None:
    message = record.get("message")
    if not isinstance(message, Mapping):
        return
    role = message.get("role")
    if role not in (None, "assistant"):
        return
    content = message.get("content")
    texts: list[str] = []
    if isinstance(content, str):
        texts.append(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, str):
                texts.append(part)
            elif isinstance(part, Mapping) and part.get("type") == "text" and isinstance(part.get("text"), str):
                texts.append(part["text"])
    text = "\n".join(item for item in texts if item.strip())
    if not text.strip():
        return
    ts = _timestamp(record, message)
    sid = _hash_text("pi-msg", raw_line)
    step = _ensure_step(
        steps, sid, kind="message", label=text, detail=text, status="ok", ts=ts,
    )
    step["detail"] = text
    _finish(step, "ok", end_ts=ts)


def _handle_claude(record: Mapping[str, Any], raw_line: str, steps: "OrderedDict[str, dict[str, Any]]") -> None:
    rec_type = record.get("type")
    if rec_type not in ("assistant", "user"):
        return
    message = record.get("message") if isinstance(record.get("message"), Mapping) else record
    content = message.get("content") if isinstance(message, Mapping) else None
    ts = _timestamp(record, message)
    if rec_type == "assistant":
        if isinstance(content, str) and content.strip():
            sid = _hash_text("claude-msg", raw_line)
            step = _ensure_step(
                steps, sid, kind="message", label=content, detail=content, status="ok", ts=ts,
            )
            step["detail"] = content
            _finish(step, "ok", end_ts=ts)
            return
        if not isinstance(content, list):
            return
        for idx, part in enumerate(content):
            if not isinstance(part, Mapping):
                continue
            part_type = part.get("type")
            if part_type == "text" and isinstance(part.get("text"), str) and part["text"].strip():
                text = part["text"]
                sid = _hash_text("claude-msg", raw_line, idx)
                step = _ensure_step(
                    steps, sid, kind="message", label=text, detail=text, status="ok", ts=ts,
                )
                step["detail"] = text
                _finish(step, "ok", end_ts=ts)
            elif part_type in ("tool_use", "toolCall"):
                tool_id = part.get("id") or part.get("toolCallId")
                tool_name = _str_value(part.get("name")) or "tool"
                args = part.get("input") or part.get("arguments") or {}
                kind = _tool_kind(tool_name)
                label, detail, label_paths, files = _describe_tool(kind, tool_name, args)
                sid = (
                    _hash_id("claude", tool_id)
                    if isinstance(tool_id, str) and tool_id
                    else _hash_text("claude-tool", raw_line, idx)
                )
                _ensure_step(
                    steps, sid, kind=kind, label=label, detail=detail,
                    detail_mode="head" if kind == "command" else "tail", status="running",
                    ts=ts, label_paths=label_paths, files=files,
                )
        return
    if not isinstance(content, list):
        return
    for part in content:
        if not isinstance(part, Mapping) or part.get("type") != "tool_result":
            continue
        tool_id = part.get("tool_use_id") or part.get("toolUseId")
        if not isinstance(tool_id, str) or not tool_id:
            continue
        sid = _hash_id("claude", tool_id)
        is_error = bool(part.get("is_error") or part.get("isError"))
        output = _text_from(part.get("content") or part.get("text") or part.get("result"))
        step = steps.get(sid)
        if step is None:
            step = _ensure_step(
                steps, sid, kind="tool", label="tool", detail=output, detail_mode="tail",
                status="failed" if is_error else "ok", ts=ts,
            )
        _set_output(step, output)
        _finish(step, "failed" if is_error else "ok", duration=_explicit_duration(record, message), end_ts=ts)


def _handle_agy(record: Mapping[str, Any], raw_line: str, steps: "OrderedDict[str, dict[str, Any]]") -> None:
    update = record.get("step_update")
    if not isinstance(update, Mapping):
        return
    index = update.get("step_index")
    if isinstance(index, bool) or not isinstance(index, int):
        return
    state = str(update.get("state") or "").upper()
    step_type = str(update.get("step_type") or "").lower()
    ts = _timestamp(record, update)
    duration = _explicit_duration(record, update)
    sid = f"agy:{index}"
    if step_type == "tool":
        tool_name = _str_value(update.get("tool_name") or _get(update.get("tool_info"), "name")) or "tool"
        info = update.get("tool_info") if isinstance(update.get("tool_info"), Mapping) else {}
        params = info.get("parameters") if isinstance(info.get("parameters"), Mapping) else info
        kind = _tool_kind(tool_name)
        label, detail, label_paths, files = _describe_tool(kind, tool_name, params)
        status = "running" if state == "ACTIVE" else ("failed" if state == "ERROR" else "ok" if state == "DONE" else "unknown")
        step = _ensure_step(
            steps, sid, kind=kind, label=label, detail=detail,
            detail_mode="head" if kind == "command" else "tail", status=status,
            ts=ts, label_paths=label_paths, files=files,
        )
        output = _text_from(info.get("output") if isinstance(info, Mapping) else None)
        if not output:
            output = _text_from(update.get("output") or update.get("error"))
        _set_output(step, output)
        if status != "running":
            _finish(step, status, duration=duration, end_ts=ts)
        return
    if step_type == "agent_response":
        delta = (
            _str_value(update.get("text_delta"))
            or _str_value(update.get("text"))
            or _str_value(update.get("response"))
            or _str_value(update.get("output"))
        )
        step = steps.get(sid)
        if step is None:
            if not delta and state == "ACTIVE":
                return
            if not delta:
                return
            step = _ensure_step(
                steps, sid, kind="message", label=delta, detail=delta,
                status="running" if state == "ACTIVE" else "ok", ts=ts,
            )
            step["detail"] = delta
            step["label"] = delta
        else:
            if delta:
                step["detail"] = str(step.get("detail") or "") + delta
                step["label"] = step["detail"]
        if state != "ACTIVE":
            status = "failed" if state == "ERROR" else "ok" if state == "DONE" else "unknown"
            _finish(step, status, duration=duration, end_ts=ts)


def _parse_text(text: str) -> list[dict[str, Any]]:
    steps: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
    for line in text.splitlines():
        if not line.strip() or _quick_skip(line):
            continue
        try:
            record = json.loads(line, parse_constant=_reject_constant)
        except (ValueError, RecursionError, TypeError, OverflowError, MemoryError):
            continue
        if not isinstance(record, dict):
            continue
        try:
            kind = record.get("type") or record.get("event")
            if kind == "step_update":
                _handle_agy(record, line, steps)
            elif kind in ("item.started", "item.completed", "item.updated"):
                _handle_codex(record, line, steps)
            elif kind in ("tool_execution_start", "tool_execution_end"):
                _handle_pi(record, line, steps)
            elif kind == "message_end":
                _handle_pi_message(record, line, steps)
            elif kind in ("assistant", "user"):
                _handle_claude(record, line, steps)
            elif kind == "error":
                message = _error_text(record.get("error") or record.get("message") or record.get("result"))
                if message:
                    sid = _hash_text("error", line)
                    step = _ensure_step(
                        steps, sid, kind="error", label=message, detail=message,
                        status="failed", ts=_timestamp(record),
                    )
                    _finish(step, "failed", duration=_explicit_duration(record), end_ts=_timestamp(record))
        except Exception:
            # Untrusted worker output: one hostile record must never break the poll.
            continue
    return list(steps.values())


def _load_entry(
    root: Path,
    mission: str,
    role: str,
    details: Mapping[str, Any] | None,
    *,
    window: int,
    running: bool,
) -> dict[str, Any]:
    token = details.get("spawn_token") if isinstance(details, Mapping) else None
    if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token):
        return _new_entry(_empty("No captured log for this worker."))
    name = f"{role}-{token}.log"
    root_key = str(Path(root))
    terminal_key = ("terminal", root_key, mission, role, token, window)
    if not running:
        cached = _cache_get(terminal_key)
        if cached is not None:
            return cached
    log_key = ("log", root_key, mission, name, window)
    try:
        with _log_file(Path(root), mission, name) as (fd, info):
            if running:
                cached = _cache_get(log_key)
                if cached is not None and cached.get("size") == info.st_size \
                        and cached.get("mtime_ns") == info.st_mtime_ns:
                    return cached
            size, mtime_ns = info.st_size, info.st_mtime_ns
            offset = max(0, size - window)
            data = os.pread(fd, window, offset)
            starts_at_record = offset == 0 or os.pread(fd, 1, offset - 1) == b"\n"
            mtime = _mtime_iso(info.st_mtime)
    except FileNotFoundError:
        entry = _new_entry(_empty(
            "Waiting for the worker log..." if running else "No captured log for this worker."
        ))
        if not running:
            _cache_put(terminal_key, entry)
        return entry
    except (ValueError, OSError):
        entry = _new_entry(_empty("Log unavailable."))
        if not running:
            _cache_put(terminal_key, entry)
        return entry

    label = f"{window // 1024} KiB"
    result: dict[str, Any] | None = None
    if offset and not starts_at_record:
        newline = data.find(b"\n")
        if newline < 0:
            result = _empty(f"Latest record exceeds the {label} window.", last_activity_at=mtime, truncated=True)
        else:
            data = data[newline + 1:]
            if not data:
                result = _empty(f"Latest record exceeds the {label} window.", last_activity_at=mtime, truncated=True)
    if result is None:
        if not data.strip():
            result = _empty("No log output yet.", last_activity_at=mtime, truncated=bool(offset))
        else:
            steps = _parse_text(data.decode("utf-8", "replace"))
            notice = "" if steps else "No readable steps in the log yet."
            result = {
                "steps": steps,
                "notice": notice,
                "last_activity_at": mtime,
                "truncated": bool(offset),
            }
    entry = _new_entry(result, size=size, mtime_ns=mtime_ns)
    _cache_put(log_key if running else terminal_key, entry)
    return entry


def analyze(
    root: Path,
    mission: str,
    role: str,
    details: Mapping[str, Any] | None,
    *,
    window: int,
    running: bool,
) -> dict[str, Any]:
    return _load_entry(root, mission, role, details, window=window, running=running)["analysis"]

def _display_path(raw: str, clean: Any, work_dir: Any) -> str:
    text = str(raw)
    # Redact the original spelling before relativising: held-out paths may be absolute.
    cleaned = clean(text)
    if cleaned != text:
        return cleaned
    if isinstance(work_dir, str) and work_dir:
        try:
            candidate = os.path.normpath(text)
            base = os.path.normpath(work_dir)
            if os.path.isabs(candidate):
                if os.path.isabs(base):
                    rel = os.path.relpath(candidate, base)
                    if rel != ".." and not rel.startswith(".." + os.sep):
                        return clean(rel.replace(os.sep, "/"))
            else:
                return clean(candidate.replace(os.sep, "/"))
        except (OSError, ValueError):
            pass
    return clean(text)


def _final_report(step: Mapping[str, Any]) -> tuple[str, str] | None:
    if step.get("kind") != "message":
        return None
    raw = str(step.get("detail") or step.get("label") or "").strip()
    candidate = raw
    if raw.startswith("```"):
        rest = raw[3:]
        nl = rest.find("\n")
        if nl == -1:
            candidate = rest.lstrip()
        elif rest[:nl].strip().startswith("{"):
            candidate = rest
        else:
            candidate = rest[nl + 1:].lstrip()
    if not candidate.startswith("{"):
        return None
    try:
        record, _ = json.JSONDecoder(parse_constant=_reject_constant).raw_decode(candidate)
    except (ValueError, RecursionError, TypeError, OverflowError, MemoryError):
        return None
    if not isinstance(record, dict) or not {"role", "status", "summary", "claims"} <= set(record):
        return None
    status, summary = record.get("status"), record.get("summary")
    if not isinstance(status, str) or not isinstance(summary, str):
        return None
    return status, summary


_VERBS = {
    "command": "Running ",
    "read": "Reading ",
    "edit": "Editing ",
    "search": "Searching ",
    "tool": "Running ",
}


def _project_label(step: Mapping[str, Any], clean: Any, work_dir: Any) -> str:
    kind = step.get("kind")
    report = _final_report(step) if kind == "message" else None
    paths = step.get("_label_paths") or []
    if report is not None:
        text = "Final report: " + _plain(clean(report[0]), keep_newlines=False)
    elif kind == "message" or kind == "error":
        raw = str(step.get("label") or step.get("detail") or step.get("kind") or "")
        text = _plain(clean(raw), keep_newlines=False)
    else:
        if paths:
            base = ", ".join(_display_path(path, clean, work_dir) for path in paths)
            base = _plain(str(base), keep_newlines=False)
        else:
            raw = str(step.get("label") or step.get("detail") or step.get("kind") or "")
            base = _plain(clean(raw), keep_newlines=False)
        text = _VERBS.get(str(kind), "") + (base or str(kind or "step"))
    text = one_line(text)
    if len(text) > 200:
        text = text[:200]
    return text or str(kind or "step")


def _project_detail(step: Mapping[str, Any], clean: Any) -> str:
    report = _final_report(step)
    raw = report[1] if report is not None else str(step.get("detail") or "")
    text = _plain(clean(raw))
    if step.get("detail_mode") == "tail" and report is None:
        if len(text) > 2000:
            text = text[-2000:]
    elif len(text) > 2000:
        text = text[:2000]
    return text


def _project_step(step: Mapping[str, Any], clean: Any, work_dir: Any, running: bool) -> dict[str, Any]:
    kind = step.get("kind")
    if kind not in KINDS:
        kind = "tool"
    status = step.get("status")
    if status == "running" and not running:
        status = "unknown"
    elif status not in STATUSES:
        status = "unknown"
    duration = step.get("duration_s")
    if not isinstance(duration, (int, float)) or isinstance(duration, bool) or not math.isfinite(duration) or duration < 0:
        duration = None
    else:
        duration = float(duration)
    return {
        "id": str(step.get("id") or ""),
        "kind": kind,
        "label": _project_label(step, clean, work_dir),
        "detail": _project_detail(step, clean),
        "status": status,
        "duration_s": duration,
    }

def _current_internal(steps: list[dict[str, Any]], running: bool) -> dict[str, Any] | None:
    if not running or not steps:
        return None
    for step in reversed(steps):
        if step.get("status") == "running":
            return step
    return steps[-1]


def _counts_and_files(
    steps: list[dict[str, Any]], clean: Any, work_dir: Any
) -> tuple[dict[str, int], list[dict[str, Any]]]:
    counts = {kind: 0 for kind in KINDS}
    file_counts: dict[tuple[str, str], int] = {}
    for step in steps:
        kind = step.get("kind")
        counts[kind if kind in counts else "tool"] += 1
        seen: set[tuple[str, str]] = set()
        for raw_path, action in step.get("files") or []:
            if action not in ("read", "edit") or not isinstance(raw_path, str) or not raw_path:
                continue
            path = _plain(_display_path(raw_path, clean, work_dir), keep_newlines=False).strip()
            if not path:
                continue
            key = (path, action)
            if key in seen:
                continue
            seen.add(key)
            file_counts[key] = file_counts.get(key, 0) + 1
    files = [
        {"path": path, "action": action, "count": count}
        for (path, action), count in file_counts.items()
    ]
    files.sort(key=lambda row: (0 if row["action"] == "edit" else 1, -row["count"], row["path"]))
    return counts, files[:MAX_FILES]


def _redaction_key(redaction_values: Any) -> tuple[str, ...]:
    if not redaction_values:
        return ()
    return tuple(str(value) for value in redaction_values)


def _work_dir_key(details: Mapping[str, Any] | None) -> str | None:
    work_dir = details.get("work_dir") if isinstance(details, Mapping) else None
    return work_dir if isinstance(work_dir, str) else None


def watch_progress(
    root: Path,
    mission: str,
    role: str,
    details: Mapping[str, Any] | None,
    clean: Any,
    *,
    running: bool,
    redaction_values: Any = (),
) -> dict[str, Any]:
    entry = _load_entry(root, mission, role, details, window=WATCH_WINDOW, running=running)
    work_dir = _work_dir_key(details)
    key = ("watch", bool(running), _redaction_key(redaction_values), work_dir)

    def build() -> dict[str, Any]:
        analysis = entry["analysis"]
        current = None
        internal = _current_internal(analysis["steps"], running)
        if internal is not None:
            current = {
                "kind": internal.get("kind") if internal.get("kind") in KINDS else "tool",
                "label": _project_label(internal, clean, work_dir),
            }
        return {"current_step": current, "last_activity_at": analysis["last_activity_at"]}

    return _project_cached(entry, key, build)


def detail_progress(
    root: Path,
    mission: str,
    role: str,
    details: Mapping[str, Any] | None,
    clean: Any,
    *,
    running: bool,
    redaction_values: Any = (),
) -> dict[str, Any]:
    entry = _load_entry(root, mission, role, details, window=WORKER_WINDOW, running=running)
    work_dir = _work_dir_key(details)
    key = ("detail", bool(running), _redaction_key(redaction_values), work_dir)

    def build() -> dict[str, Any]:
        analysis = entry["analysis"]
        all_steps = analysis["steps"]
        counts, files = _counts_and_files(all_steps, clean, work_dir)
        current = None
        internal = _current_internal(all_steps, running)
        if internal is not None:
            current = _project_step(internal, clean, work_dir, running)
        visible = all_steps[-MAX_STEPS:]
        steps = [_project_step(step, clean, work_dir, running) for step in visible]
        return {
            "current": current,
            "steps": steps,
            "steps_truncated": bool(analysis.get("truncated")) or len(all_steps) > MAX_STEPS,
            "counts": counts,
            "files": files,
            "notice": analysis.get("notice") or "",
            "last_activity_at": analysis.get("last_activity_at"),
        }

    return _project_cached(entry, key, build)

def redact_task(raw: Any, clean: Any) -> tuple[str, bool]:
    text = clean(raw if isinstance(raw, str) else "")
    encoded = text.encode("utf-8", "replace")
    if len(encoded) <= TASK_LIMIT:
        return text, False
    cut = encoded[:TASK_LIMIT].decode("utf-8", "ignore")
    return cut, True
