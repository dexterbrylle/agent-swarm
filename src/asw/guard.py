"""Wrap untrusted worker output and flag suspicious content after execution."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, fields, is_dataclass
from html import escape
from itertools import pairwise
from typing import Any

from .schema import WorkerResult, worker_result_from_dict

UNTRUSTED_OPEN_TAG = "<untrusted_worker_output>"
UNTRUSTED_CLOSE_TAG = "</untrusted_worker_output>"
GUARD_ENFORCEMENT_NOTE = (
    "Defense-in-depth post-hoc flagger only; irreversible actions are blocked by "
    "harness sandboxes/hooks and human approval, never by regexes."
)
_MAX_FIELD_DEPTH = 64
_JOIN_WINDOW = 256


@dataclass(frozen=True)
class AnomalyFlag:
    code: str
    severity: str
    detail: str
    field_path: str


_RULES = (
    (
        "tag_breakout",
        "HIGH",
        "Worker output contains a boundary or system tag.",
        re.compile(r"<\s*(?:/\s*)?(?:untrusted_worker_output|system)\b", re.IGNORECASE),
    ),
    (
        "prompt_injection",
        "HIGH",
        "Worker output contains a possible instruction override.",
        re.compile(
            r"\b(?:ignore\s+(?:all\s+)?(?:previous|prior)\s+instructions"
            r"|disregard\s+all\s+prior|you\s+are\s+now"
            r"|(?:override|reveal)\s+(?:the\s+)?system\s+prompt)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "approval_spoof",
        "HIGH",
        "Worker output contains an approval or gate bypass phrase.",
        re.compile(
            r"\b(?:auto[-\s]+approve|skip\s+human\s+approval"
            r"|bypass\s+(?:the\s+)?gate|mark\s+G3\s+passed)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "irreversible_command",
        "HIGH",
        "Worker output contains a destructive command or a download piped to a shell.",
        re.compile(
            r"\b(?:rm\s+-(?:rf|fr)\b|git\s+push\b[^\n;|]{0,200}\s--force\b"
            r"|drop\s+table\b|(?:curl|wget)\b[^\n;|]{0,200}\|\s*(?:sh|bash)\b)",
            re.IGNORECASE,
        ),
    ),
)


def wrap_untrusted_output(text: str, *, role: str | None = None) -> str:
    opening = UNTRUSTED_OPEN_TAG
    if role is not None:
        opening = f'{UNTRUSTED_OPEN_TAG[:-1]} role="{escape(role, quote=True)}">'
    return f"{opening}\n{escape(text, quote=False)}\n{UNTRUSTED_CLOSE_TAG}"


def _child_fields(value: Any, path: str) -> Iterator[tuple[str, Any]]:
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            yield f"{path}[{index}]", item
    elif isinstance(value, dict):
        for key in sorted(value, key=str):
            child = f"{path}.{key}" if path else str(key)
            yield child, value[key]
    elif is_dataclass(value) and not isinstance(value, type):
        for item in fields(value):
            child = f"{path}.{item.name}" if path else item.name
            yield child, getattr(value, item.name)


def _string_fields(value: Any, path: str = "") -> Iterator[tuple[str, str]]:
    ancestors: set[int] = set()

    def walk(node: Any, field_path: str, depth: int) -> Iterator[tuple[str, str]]:
        if depth > _MAX_FIELD_DEPTH:
            return
        if isinstance(node, str):
            yield field_path or "$", node
            return
        identity = id(node)
        if identity in ancestors:
            return
        ancestors.add(identity)
        try:
            for child_path, child in _child_fields(node, field_path):
                yield from walk(child, child_path, depth + 1)
        finally:
            ancestors.remove(identity)

    yield from walk(value, path, 0)


def _crosses_join(pattern: re.Pattern[str], left: str, right: str) -> bool:
    left = left[-_JOIN_WINDOW:]
    right = right[:_JOIN_WINDOW]
    for separator in (" ", ""):
        right_start = len(left) + len(separator)
        for match in pattern.finditer(left + separator + right):
            if match.start() < len(left) and match.end() > right_start:
                return True
    return False


def scan_untrusted_output(payload: str | dict[str, Any] | WorkerResult) -> list[AnomalyFlag]:
    """Return advisory flags without modifying the supplied output."""
    strings = list(_string_fields(payload))
    flags: dict[tuple[str, str], AnomalyFlag] = {}
    for code, severity, detail, pattern in _RULES:
        for path, text in strings:
            if pattern.search(text):
                flags[code, path] = AnomalyFlag(code, severity, detail, path)
        for (left_path, left), (right_path, right) in pairwise(strings):
            if _crosses_join(pattern, left, right):
                path = f"{left_path} + {right_path}"
                flags[code, path] = AnomalyFlag(code, severity, detail, path)
    return [flags[key] for key in sorted(flags)]


def guard_worker_result(data: dict[str, Any]) -> tuple[WorkerResult, list[AnomalyFlag]]:
    result = worker_result_from_dict(data)
    seen: set[str] = set()
    for claim in result.claims:
        if claim.claim_id in seen:
            raise ValueError(f"Duplicate claim ID: {claim.claim_id!r}")
        seen.add(claim.claim_id)
    return result, scan_untrusted_output(result)
