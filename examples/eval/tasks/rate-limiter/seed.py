"""rate-limiter: the two-minute demo target, reused by import (examples/two-minute-demo/setup_demo_repo.py).

``REPO`` is the buggy target repository, ``HELD_OUT`` the held-out tests and ``FIX`` the files the
fake worker writes. Each maps a relative path to file text.
"""

from __future__ import annotations

import sys
from pathlib import Path

_DEMO = Path(__file__).resolve().parents[3] / "two-minute-demo"
if str(_DEMO) not in sys.path:
    sys.path.insert(0, str(_DEMO))

import setup_demo_repo as demo  # noqa: E402

REPO = {
    "pkg/__init__.py": "",
    "pkg/rate_limiter.py": demo.BUGGY_SOURCE,
    "README.md": "# rate limiter\n\nSee the docstring of `pkg/rate_limiter.py` for the behaviour it must have.\n",
}
HELD_OUT = {"test_rate_limiter.py": demo.HELD_OUT_TEST}
FIX = {"pkg/rate_limiter.py": demo.FIXED_SOURCE}
