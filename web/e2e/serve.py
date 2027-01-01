"""Serve a throwaway seeded mission with ``asw watch --web`` for the browser smoke test.

Everything lives in one temporary directory and the environment is emptied, so no real ledger,
worktree, dashboard or secret can be reached. No worker is spawned: their events are written directly.
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src"
sys.path.insert(0, str(SRC))  # test this checkout, not whatever is installed

from asw import cli  # noqa: E402
from asw.schema import EventType  # noqa: E402
from asw.store import LedgerStore  # noqa: E402

HOSTILE = '<img src=x onerror="window.__pwned=1"><script>window.__pwned=1</script>'
MISSION = "e2e-smoke"


def seed(repo: Path) -> None:
    config = (SRC / "asw" / "data" / "agentswarm.toml").read_text()
    default_root = '"~/.local/share/agent-swarm/worktrees"'
    assert default_root in config
    (repo / "agentswarm.toml").write_text(config.replace(default_root, f'"{repo.parent / "worktrees"}"'))
    git = ["git", "-c", "user.name=e2e", "-c", "user.email=e2e@example.org"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "agentswarm.toml"], check=True)
    subprocess.run([*git, "commit", "-qm", "base"], check=True)

    assert cli.main([
        "start", f"Harden sessions {HOSTILE}", "--done", "All smoke checks pass", "--mission-id", MISSION,
        "--squad-dir", str(repo / ".agent-swarm"), "--no-dashboard",
        "--check", '{"id": "coder-1", "item": "Fix the token refresh race"}',
        "--check", '{"id": "scout-1", "item": "Map the session store"}',
        "--check", "Document the retry limit",
    ]) == 0

    store = LedgerStore(repo / ".agent-swarm")

    def add(role: str, kind: EventType, payload: dict) -> None:
        store.append(MISSION, kind, payload, role)

    for index, (role, task) in enumerate(
        [("coder-1", "Fix the token refresh race"), ("scout-1", "Map the session store"),
         ("worker-2", "Write the retry tests")]
    ):
        add(role, EventType.WORKER_SPAWNING, {
            "spawn_token": str(index) * 32, "harness": "claude", "provider_family": "anthropic",
            "model": "claude-sonnet-5-6", "effort": "high", "task": task,
        })
    add("coder-1", EventType.WORKER_COMPLETE, {"result": {
        "role": "coder-1", "status": "PASS", "summary": f"Patched the race {HOSTILE}",
        "claims": [], "artifacts": [], "blocked_reason": None,
    }})
    add("scout-1", EventType.WORKER_FAIL, {"reason": "Timed out reading the repository"})
    # This server's own pid, so the worker reads as running for as long as the page can ask. Never signalled.
    add("worker-2", EventType.WORKER_RUNNING, {"pid": os.getpid()})


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="asw-e2e-") as tmp:
        repo = Path(tmp).resolve() / "repo"
        repo.mkdir()
        os.environ.clear()
        os.environ.update(HOME=tmp, PATH="/usr/bin:/bin", ASW_NO_DASHBOARD="1", GIT_CONFIG_NOSYSTEM="1")
        os.chdir(repo)
        seed(repo)
        # Binds 127.0.0.1 on an ephemeral port, prints "Open <url with token>" and serves until SIGINT.
        return cli.main(["watch", "--web", "--squad-dir", str(repo / ".agent-swarm")])


if __name__ == "__main__":
    sys.exit(main())
