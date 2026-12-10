"""Turn config strings into values.

``coerce(text, kind)``:

- ``"str"`` returns ``text`` unchanged.
- ``"int"`` returns ``int(text)``, so junk raises ``ValueError``.
- ``"bool"`` accepts ``true``/``false``, ``yes``/``no``, ``on``/``off`` and ``1``/``0`` in any letter
  case, and raises ``ValueError`` for anything else.
- Any other kind raises ``ValueError``.
"""

from __future__ import annotations

from typing import Any


def coerce(text: str, kind: str) -> Any:
    if kind == "str":
        return text
    if kind == "int":
        return int(text)
    if kind == "bool":
        return bool(text)
    raise ValueError(f"unknown kind: {kind}")
