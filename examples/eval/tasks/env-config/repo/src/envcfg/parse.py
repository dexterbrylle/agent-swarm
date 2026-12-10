"""Read ``KEY=VALUE`` lines.

- Blank lines, and lines whose first non-blank character is ``#``, are ignored.
- Outside quotes, `` #`` (a space, then ``#``) starts a comment that runs to the end of the line.
- Keys, and unquoted values, are stripped of surrounding whitespace.
- A value that starts with a double or single quote ends at the matching quote and keeps everything
  inside it, ``#`` and leading or trailing spaces included.
- A later line for a key replaces an earlier one.
- A non-blank line without ``=`` raises ``ValueError`` whose message names its line number, counted
  from 1 (``"line 3: ..."``).

``load(text, types=None)`` parses ``text`` and coerces each key named in ``types`` (key -> ``"int"``,
``"bool"`` or ``"str"``) with ``coerce.coerce``; other keys stay strings.
"""

from __future__ import annotations

from typing import Any

from .coerce import coerce


def parse_lines(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for number, line in enumerate(text.splitlines()):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if " #" in line:
            line = line[: line.index(" #")]
        if "=" not in line:
            raise ValueError(f"line {number}: expected KEY=VALUE")
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    return values


def load(text: str, types: dict[str, str] | None = None) -> dict[str, Any]:
    kinds = types or {}
    return {key: coerce(value, kinds.get(key, "str")) for key, value in parse_lines(text).items()}
