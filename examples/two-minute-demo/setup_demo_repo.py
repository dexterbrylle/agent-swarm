#!/usr/bin/env python3
"""Build the two-minute demo target: a small package with two bugs, and held-out tests.

Standard library only. Commands:

    setup_demo_repo.py create DIR          make DIR/base, DIR/head and DIR/held_src
    setup_demo_repo.py apply-fix HEAD      write the known fix into HEAD/pkg/rate_limiter.py
    setup_demo_repo.py replay-command c1   print the shell command that replays claim c1 (or c2)
    setup_demo_repo.py fast-worker HEAD    offline stand-in for a coder: fix HEAD, print its result JSON
    setup_demo_repo.py fast-reviewer       offline stand-in for a reviewer: print its result JSON

``DIR/base`` and ``DIR/head`` hold the buggy package (``pkg/rate_limiter.py``). ``DIR/held_src``
holds the held-out tests, which ``asw start --held-out`` copies outside every worktree.
"""

from __future__ import annotations

import argparse
import json
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

BUGGY_SOURCE = '''\
"""A sliding-window rate limiter.

``RateLimiter(limit, window_s)`` lets one key make at most ``limit`` requests in any
``window_s`` seconds. ``allow(key)`` returns True when the request is allowed.

- A request made ``window_s`` seconds or more after an allowed one no longer counts against the limit.
- A rejected request is not recorded: it must not delay the next allowed request.
"""

from __future__ import annotations

import time
from typing import Callable


class RateLimiter:
    def __init__(self, limit: int, window_s: float, clock: Callable[[], float] = time.monotonic) -> None:
        if limit < 1 or window_s <= 0:
            raise ValueError("limit must be at least 1 and window_s must be positive")
        self.limit = limit
        self.window_s = window_s
        self._clock = clock
        self._hits: dict[str, list[float]] = {}

    def allow(self, key: str) -> bool:
        now = self._clock()
        cutoff = now - self.window_s
        hits = [t for t in self._hits.get(key, ()) if t > cutoff]
        allowed = len(hits) <= self.limit
        hits.append(now)
        self._hits[key] = hits
        return allowed
'''

# The two fixes, kept apart so a test can apply one at a time.
FIX_OFF_BY_ONE = ("allowed = len(hits) <= self.limit", "allowed = len(hits) < self.limit")
FIX_STALE_WINDOW = (
    "        hits.append(now)\n        self._hits[key] = hits",
    "        if allowed:\n            hits.append(now)\n        self._hits[key] = hits",
)
FIXED_SOURCE = BUGGY_SOURCE.replace(*FIX_OFF_BY_ONE).replace(*FIX_STALE_WINDOW)

HELD_OUT_TEST = '''\
from pkg.rate_limiter import RateLimiter


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def make(limit=3, window=10.0):
    clock = Clock()
    return RateLimiter(limit, window, clock=clock), clock


def test_a_burst_gets_exactly_the_limit():
    limiter, _ = make(3)
    assert [limiter.allow("a") for _ in range(4)] == [True, True, True, False]


def test_rejected_requests_do_not_extend_the_window():
    limiter, clock = make(2, 10.0)
    assert limiter.allow("a")
    clock.now = 1.0
    assert limiter.allow("a")
    for rejected_at in (2.0, 3.0):
        clock.now = rejected_at
        assert not limiter.allow("a")
    clock.now = 10.5  # the request at t=0 has expired; the rejected ones must not count
    assert limiter.allow("a")


def test_keys_are_independent():
    limiter, _ = make(1)
    assert limiter.allow("a") and limiter.allow("b")
    assert not limiter.allow("a") and not limiter.allow("b")


def test_a_hit_expires_exactly_one_window_later():
    limiter, clock = make(1, 10.0)
    assert limiter.allow("a")
    clock.now = 9.99
    assert not limiter.allow("a")
    clock.now = 19.99
    assert limiter.allow("a")
'''
HELD_OUT_RUNNER_FILES = {
    "conftest.py": "# runner configuration is part of the locked bundle\n",
    "pyproject.toml": '[tool.pytest.ini_options]\ntestpaths = ["held_out"]\npythonpath = ["."]\n',
}
HELD_OUT_PATHS = ["held_out", "conftest.py", "pyproject.toml"]

# Each replays one fix: it fails on the buggy base and passes on the fixed head.
REPLAY_SNIPPETS = {
    "c1": (
        "from pkg.rate_limiter import RateLimiter as R; t = [0.0]; r = R(3, 10.0, lambda: t[0]); "
        "assert [r.allow('k') for _ in range(4)] == [True, True, True, False]"
    ),
    "c2": (
        "from pkg.rate_limiter import RateLimiter as R; t = [0.0]; r = R(2, 10.0, lambda: t[0]); "
        "assert r.allow('k'); t[0] = 1.0; assert r.allow('k'); "
        "t[0] = 2.0; assert not r.allow('k'); t[0] = 3.0; assert not r.allow('k'); "
        "t[0] = 10.5; assert r.allow('k')"
    ),
}

CLAIMS = [
    {"claim_id": "c1", "summary": "A burst of limit+1 calls now allows exactly limit.",
     "verdict": "VERIFIED", "evidence": None},
    {"claim_id": "c2", "summary": "A rejected call no longer extends the window.",
     "verdict": "VERIFIED", "evidence": None},
]


def _git(repo: Path, *args: str) -> None:
    """Run git quietly; the demo works without it, so a missing git is not an error."""
    command = ["git", "-C", str(repo), "-c", "user.name=demo", "-c", "user.email=demo@example.invalid", *args]
    try:
        subprocess.run(command, check=True, capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        pass


def write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def create_demo_repo(dest: Path) -> dict[str, str]:
    """Make ``dest/base``, ``dest/head`` and ``dest/held_src``; ``dest`` must be new or empty."""
    dest = Path(dest)
    if dest.exists() and any(dest.iterdir()):
        raise SystemExit(f"{dest} is not empty")
    base, head, held = dest / "base", dest / "head", dest / "held_src"
    write(base, {
        "pkg/__init__.py": "",
        "pkg/rate_limiter.py": BUGGY_SOURCE,
        "README.md": "# demo target\n\nSee the docstring of `pkg/rate_limiter.py` for the behaviour it must have.\n",
        ".gitignore": "__pycache__/\n*.pyc\n",
    })
    _git(base, "init", "-q", "-b", "main")
    _git(base, "add", "-A")
    _git(base, "commit", "-qm", "buggy base")
    shutil.copytree(base, head)
    write(held, {"held_out/test_rate_limiter.py": HELD_OUT_TEST, **HELD_OUT_RUNNER_FILES})
    return {"base": str(base), "head": str(head), "held_src": str(held)}


def apply_fix(head: Path, *, off_by_one: bool = True, stale_window: bool = True) -> None:
    """Write the fix (or one half of it) into ``head/pkg/rate_limiter.py``."""
    source = BUGGY_SOURCE
    if off_by_one:
        source = source.replace(*FIX_OFF_BY_ONE)
    if stale_window:
        source = source.replace(*FIX_STALE_WINDOW)
    write(Path(head), {"pkg/rate_limiter.py": source})


def replay_command(claim_id: str, python: str = "python3") -> str:
    return f"{shlex.quote(python)} -c {shlex.quote(REPLAY_SNIPPETS[claim_id])}"


def worker_result(role: str, summary: str, claims: list[dict]) -> dict:
    return {"role": role, "status": "PASS", "summary": summary, "claims": claims, "artifacts": []}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("create").add_argument("dir")
    commands.add_parser("apply-fix").add_argument("head")
    replay = commands.add_parser("replay-command")
    replay.add_argument("claim_id", choices=sorted(REPLAY_SNIPPETS))
    replay.add_argument("--python", default="python3")
    commands.add_parser("fast-worker").add_argument("head")
    commands.add_parser("fast-reviewer")
    args = parser.parse_args(argv)

    if args.command == "create":
        print(json.dumps(create_demo_repo(Path(args.dir)), sort_keys=True))
    elif args.command == "apply-fix":
        apply_fix(Path(args.head))
    elif args.command == "replay-command":
        print(replay_command(args.claim_id, args.python))
    elif args.command == "fast-worker":
        apply_fix(Path(args.head))
        _git(Path(args.head), "add", "pkg/rate_limiter.py")
        _git(Path(args.head), "commit", "-qm", "fast worker fix")
        print(json.dumps(worker_result("coder", "Fixed the off-by-one burst limit and the stale window.", CLAIMS)))
    else:
        print(json.dumps(worker_result("challenger", "Read the diff: both fixes are in pkg/rate_limiter.py.", [])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
