#!/usr/bin/env python3
"""Compare a single vendor CLI run with two asw prompt variants."""

from __future__ import annotations

import argparse
import itertools
import json
import os
import re
import runpy
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parents[1] / "src"
sys.path.insert(0, str(SOURCE))

from asw.policy import load_config  # noqa: E402
from asw.spawn import extract_host_result_and_usage  # noqa: E402

PROVIDERS = {"anthropic": "claude", "openai": "codex", "google": "agy", "pi": "pi"}
MODELS = {"pi": "default"}
VARIANTS = ("single", "current", "trimmed")
COLUMNS = ("task", "provider", "variant", "score", "tokens", "usd", "wall_s")
TEST_COMMAND = [sys.executable, "-I", "-B", str(HERE / "score.py")]
SCORE = re.compile(r"^asw eval passed: (\d+)$", re.MULTILINE)
WALL_TIMEOUT = 1800


@dataclass(frozen=True)
class Task:
    name: str
    title: str
    difficulty: str
    statement: str
    allowed_prefix: str
    total: int
    repo: dict[str, str]
    held_out: dict[str, str]
    fix: dict[str, str]


def read_files(root: Path) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): p.read_text(encoding="utf-8")
            for p in sorted(root.rglob("*")) if p.is_file() and p.suffix != ".pyc"}


def write_files(root: Path, files: dict[str, str]) -> None:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def load_task(path: Path) -> Task:
    _, header, statement = (path / "task.md").read_text(encoding="utf-8").split("---\n", 2)
    meta = dict(line.split(": ", 1) for line in header.splitlines())
    seed = path / "seed.py"
    if seed.is_file():
        files = runpy.run_path(str(seed))
        repo, held_out, fix = (files[key] for key in ("REPO", "HELD_OUT", "FIX"))
    else:
        repo, held_out, fix = (read_files(path / kind) for kind in ("repo", "held_out", "fix"))
    return Task(path.name, meta["title"], meta["difficulty"], statement.strip(),
                meta["allowed_prefix"], int(meta["held_out_tests"]), repo, held_out, fix)


def isolated_env(row: Path, run: Path) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("ASW_", "CLAUDE_CODE_", "GIT_", "HC_", "HERDR_", "PYTEST_"))
           and key not in ("CLAUDECODE", "PYTHONHOME")}
    home = row / "home"
    paths = {"HOME": home, "XDG_CONFIG_HOME": home / ".config", "XDG_CACHE_HOME": home / ".cache",
             "XDG_DATA_HOME": home / ".local" / "share", "XDG_STATE_HOME": home / ".local" / "state",
             "CODEX_HOME": home / ".codex", "CLAUDE_CONFIG_DIR": home / ".claude",
             "PI_CODING_AGENT_DIR": home / ".pi" / "agent", "TMPDIR": row / "tmp"}
    for key, path in paths.items():
        path.mkdir(parents=True, exist_ok=True)
        env[key] = str(path)
    # Git discovery must stop at the run directory even if --out is in a live checkout.
    env.update(GIT_CEILING_DIRECTORIES=str(run), GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
               GIT_AUTHOR_NAME="asw eval", GIT_COMMITTER_NAME="asw eval",
               GIT_AUTHOR_EMAIL="eval@example.invalid", GIT_COMMITTER_EMAIL="eval@example.invalid",
               PYTHONPATH=str(SOURCE), PYTHONDONTWRITEBYTECODE="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    return env


def git(repo: Path, env: dict[str, str], *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, env=env, text=True,
                          capture_output=True, check=True, timeout=30).stdout


def asw(repo: Path, row: Path, env: dict[str, str], *args: str, allow_blocked: bool = False) -> dict:
    proc = subprocess.run(
        [sys.executable, "-m", "asw.cli", *args, "--squad-dir", str(row / ".agent-swarm")],
        cwd=repo, env=env, capture_output=True, text=True, timeout=WALL_TIMEOUT + 180,
    )
    if proc.returncode not in ((0, 1) if allow_blocked else (0,)):
        raise RuntimeError(f"asw {args[0]} failed in {row}: {proc.stdout or proc.stderr}")
    return json.loads(proc.stdout)


def fake_command(task: Task, harness: str) -> list[str]:
    return [sys.executable, str(HERE / "fake_worker.py"), "--task", str(HERE / "tasks" / task.name),
            "--harness", harness]


def config_for(row: Path, variant: str) -> Path:
    source = HERE / "variants" / variant / "prompts.toml"
    config = load_config(source)
    domains = (HERE / "variants" / "current" / "domains.toml").read_text(encoding="utf-8")
    text = f'[runtime]\nworktree_root = {json.dumps(str(row / "worktrees"))}\ndispatch_mode = "headless"\n'
    text += f"\n{domains}"
    if "prompts" in config:
        doctrine = (source.parent / config["prompts"]["worker_doctrine"]).resolve()
        include_domains = json.dumps(config["prompts"]["include_domains"])
        text += f"\n[prompts]\nworker_doctrine = {json.dumps(str(doctrine))}\ninclude_domains = {include_domains}\n"
    path = row / "agentswarm.toml"
    path.write_text(text, encoding="utf-8")
    return path


def mission(task: Task, provider: str, variant: str, repo: Path, row: Path,
            env: dict[str, str], fake: bool) -> tuple[str, int, float]:
    write_files(row / "tests" / "held_out", task.held_out)
    asw(repo, row, env, "start", task.title, "--done", "The held-out tests pass.",
        "--mission-id", "eval", "--config", str(config_for(row, variant)), "--no-dashboard",
        "--held-out-root", str(row / "tests"), "--held-out", "held_out",
        "--test", shlex.join([*TEST_COMMAND, "held_out"]), "--allowed-prefix", task.allowed_prefix)
    extra = ["--command-json", json.dumps(fake_command(task, PROVIDERS[provider]))] if fake else []
    launched = asw(repo, row, env, "spawn", "coder", task.statement, "--write",
                   "--provider", provider, "--model", MODELS.get(provider, "default"), *extra)
    collected = asw(repo, row, env, "collect", "coder", "--poll-interval", "0.05", allow_blocked=not fake)
    head = Path(launched["work_dir"])
    if git(head, env, "status", "--porcelain").strip():
        # Keep partial solutions on the local branch when finish prunes the worktree.
        git(head, env, "add", "-A")
        git(head, env, "commit", "-qm", "Save eval worker changes")
    finished = asw(repo, row, env, "finish", "--head", str(head), allow_blocked=not fake)
    payload = (collected["event"] or {}).get("payload", {})
    usage = payload.get("result", payload)
    output = finished.get("g3_output", {}).get("stdout_tail", "")
    return output, usage.get("tokens_used", 0), usage.get("cost_usd", 0.0)


def single_command(task: Task, provider: str) -> list[str]:
    prompt = f"{task.title}\n\n{task.statement}"
    if provider == "anthropic":
        return ["claude", "-p", "--output-format", "stream-json", "--verbose",
                "--permission-mode", "acceptEdits", prompt]
    if provider == "openai":
        return ["codex", "exec", "--json", "--sandbox", "workspace-write", "-c", 'approval_policy="never"',
                prompt]
    if provider == "google":
        return ["agy", "--output-format", "stream-json", "--mode", "auto", "--sandbox", "-p", prompt]
    model = MODELS.get(provider)
    extra = ["--model", model] if model and model != "default" else []
    return ["pi", "-p", "--mode", "json", "--no-session", *extra, prompt]


def single(task: Task, provider: str, repo: Path, row: Path,
           env: dict[str, str], fake: bool) -> tuple[str, int, float]:
    harness = PROVIDERS[provider]
    command = fake_command(task, harness) if fake else single_command(task, provider)
    log = row / "single.log"
    with log.open("wb") as output, subprocess.Popen(command, cwd=repo, env=env, stdin=subprocess.DEVNULL,
                                                   stdout=output, stderr=subprocess.STDOUT,
                                                   start_new_session=True) as worker:
        try:
            worker.wait(timeout=WALL_TIMEOUT)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(worker.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            worker.wait()
        if fake and worker.returncode != 0:
            raise RuntimeError(f"Fake worker failed in {row}; see {log}")
    _, tokens, usd = extract_host_result_and_usage(harness, log.read_text(encoding="utf-8", errors="replace"))
    tests = row / "held_out"
    write_files(tests, task.held_out)
    try:
        result = subprocess.run([*TEST_COMMAND, str(tests)], cwd=repo, env=env,
                                capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        return "", tokens, usd
    return result.stdout, tokens, usd


def run_row(task: Task, provider: str, variant: str, run: Path, fake: bool) -> dict:
    row = run / task.name / provider / variant
    repo = row / "repo"
    write_files(repo, {**task.repo, ".gitignore": "__pycache__/\n.pytest_cache/\n"})
    env = isolated_env(row, run)
    git(repo, env, "init", "-q", "-b", "main")
    git(repo, env, "add", "-A")
    git(repo, env, "commit", "-qm", "Seed eval task")

    begin = time.monotonic()
    if variant == "single":
        output, tokens, usd = single(task, provider, repo, row, env, fake)
    else:
        output, tokens, usd = mission(task, provider, variant, repo, row, env, fake)
    scores = SCORE.findall(output)
    passed = scores[-1] if scores else "0"
    return dict(zip(COLUMNS, (task.name, provider, variant, f"{passed}/{task.total}",
                              tokens, round(usd, 6), round(time.monotonic() - begin, 3))))


def selection(parser: argparse.ArgumentParser, value: str, choices: tuple[str, ...]) -> tuple[str, ...]:
    values = tuple(dict.fromkeys(part.strip() for part in value.split(",")))
    if any(part not in choices for part in values):
        parser.error(f"expected a comma-separated selection from {', '.join(choices)}")
    return values


def main() -> int:
    tasks = tuple(sorted(p.parent.name for p in (HERE / "tasks").glob("*/task.md")))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--providers", default=",".join(PROVIDERS))
    parser.add_argument("--variants", default=",".join(VARIANTS))
    parser.add_argument("--tasks", default=",".join(tasks))
    parser.add_argument("--fake", action="store_true", help="replace vendor CLIs with offline fake workers")
    parser.add_argument("--yes", action="store_true", help="authorize paid vendor calls")
    parser.add_argument("--out", type=Path, default=Path("eval-out"))
    args = parser.parse_args()
    if not args.fake and not args.yes:
        parser.error("live eval spends money; pass --yes to authorize it or use --fake")
    providers = selection(parser, args.providers, tuple(PROVIDERS))
    variants = selection(parser, args.variants, VARIANTS)
    selected = selection(parser, args.tasks, tasks)
    if not args.fake:
        missing = [PROVIDERS[p] for p in providers if not shutil.which(PROVIDERS[p])]
        if missing:
            parser.error(f"vendor CLIs missing from PATH: {', '.join(missing)}")
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix="run-", dir=out))
    loaded = [load_task(HERE / "tasks" / name) for name in selected]
    grid = itertools.product(loaded, providers, variants)
    if args.fake:
        # Rows own separate repositories and homes. map preserves grid order.
        with ThreadPoolExecutor(max_workers=4) as pool:
            rows = list(pool.map(lambda row: run_row(*row, run, fake=True), grid))
    else:
        rows = [run_row(*row, run, fake=False) for row in grid]
    (out / "results.json").write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
    table = [COLUMNS, ("---",) * len(COLUMNS), *([str(row[key]) for key in COLUMNS] for row in rows)]
    (out / "results.md").write_text(
        "\n".join("| " + " | ".join(fields) + " |" for fields in table) + "\n", encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
