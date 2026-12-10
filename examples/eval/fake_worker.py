#!/usr/bin/env python3
"""Offline stand-in for a worker CLI, used by ``run_eval.py --fake``.

    fake_worker.py --task TASK_DIR --harness {claude,codex,agy,pi} [--role ROLE]

Writes the task's fake fix into the cwd, commits it when the cwd is a git work tree, and prints a
WorkerResult wrapped the way the named CLI prints its output, with fixed token and cost numbers, so
the host reads spend exactly as it does for a real run.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from run_eval import load_task, write_files  # noqa: E402

INPUT_TOKENS, OUTPUT_TOKENS, COST_USD = 1200, 300, 0.02


def envelopes(harness: str, result: dict) -> list[dict]:
    """The lines ``harness`` would print for ``result``; ``asw.spawn`` parses each form."""
    text = json.dumps(result)
    if harness == "claude":
        return [{"type": "system", "subtype": "init"},
                {"type": "result", "subtype": "success", "structured_output": result,
                 "usage": {"input_tokens": INPUT_TOKENS, "output_tokens": OUTPUT_TOKENS},
                 "total_cost_usd": COST_USD}]
    if harness == "agy":
        return [{"event": "result", "result": {
            "structured_output": result, "usage": {"input_tokens": INPUT_TOKENS, "output_tokens": OUTPUT_TOKENS},
            "total_cost_usd": COST_USD}}]
    if harness == "codex":
        return [{"type": "thread.started"},
                {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
                {"type": "turn.completed", "usage": {"input_tokens": INPUT_TOKENS, "output_tokens": OUTPUT_TOKENS},
                 "cost_usd": COST_USD}]
    if harness == "pi":
        return [{"type": "message_end", "message": {
            "role": "assistant", "content": [{"type": "text", "text": text}],
            "usage": {"input": INPUT_TOKENS, "output": OUTPUT_TOKENS, "cost": {"total": COST_USD}}}}]
    raise SystemExit(f"fake_worker: unknown harness {harness!r}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--task", required=True, type=Path)
    parser.add_argument("--harness", required=True, choices=["claude", "codex", "agy", "pi"])
    parser.add_argument("--role", default="coder")
    args = parser.parse_args(argv)

    task = load_task(args.task)
    write_files(Path.cwd(), task.fix)
    inside = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], capture_output=True, text=True)
    if inside.returncode == 0 and inside.stdout.strip() == "true":
        subprocess.run(["git", "add", "-A"], check=True, capture_output=True)
        subprocess.run(["git", "commit", "-qm", f"fake fix for {task.name}"], check=True, capture_output=True)
    result = {"role": args.role, "status": "PASS", "summary": f"Applied the fake fix for {task.name}.",
              "claims": [], "artifacts": [], "blocked_reason": None}
    for line in envelopes(args.harness, result):
        print(json.dumps(line), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
