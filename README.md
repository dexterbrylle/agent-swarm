---
title: agent-swarm
eyebrow: MULTI-AGENT CONTROL PLANE
lead: A Python standard-library control plane and Herdr workspace launcher for Claude Code, Codex, Antigravity, and Pi. It stores mission state in SQLite WAL and checks four finish gates before a mission closes.
metrics: Modules=7, Runtime Dependencies=0, Invariants=11, Tests=296
---

# agent-swarm

`agent-swarm` runs parallel coding, investigation, arena, and code-review missions across four agent CLIs. Those CLIs are Claude Code, Codex, Antigravity, and Pi. The package installs two commands, `asq` and `agent-swarm`. It uses only the Python standard library and SQLite, and it runs no background daemons.

## Install and run

1. Install the development dependencies and run the test suite.

```bash
uv sync
uv run pytest -q
```

2. Install the `asq` and `agent-swarm` commands in editable mode.

```bash
uv tool install --editable .
```

3. Start a two-pane Herdr workspace with a lead pane and a live `asq watch` pane.

```bash
agent-swarm "fix auth race in api"
```

If you want to inspect the launch commands without changing your terminal layout, run the dry-run command.

```bash
agent-swarm --dry-run
```

## Run a mission with `asq`

1. Create a local SQLite WAL ledger for the mission.

```bash
asq init --mission-id m-auth --objective "Fix token race" --done "Held-out G3 passes"
```

2. If the mission uses held-out tests, lock the test bundle outside the worker worktrees and pin it before you spawn the first worker. `asq` rejects a bundle pin after a worker spawns.

```bash
asq plan --mission-id m-auth \
	--pair anthropic:deepseek \
	--pair openai:google \
	--held-out-bundle /Volumes/Codex/worktrees/m-auth-heldout
```

3. Spawn a worker. `asq spawn` writes a `WORKER_SPAWNING` event to the ledger before it starts the worker process.

```bash
asq spawn --mission-id m-auth --role coder --domain codebase_write \
	--provider openai --model codex --work-dir /Volumes/Codex/worktrees/m-auth-coder \
	--slice "Fix race in src/auth.py"
```

4. Wait for the worker process with wall-clock and silence timeouts. If a timeout expires, `asq wait` kills the worker process group.

```bash
asq wait --mission-id m-auth --role coder --wall-timeout 1800 --stall 300
```

5. Record the worker result file.

```bash
asq complete --mission-id m-auth --role coder --result-file .squad/m-auth/results/coder.json
```

6. Replay the evidence command on both the base tree and the head tree.

```bash
asq verify --mission-id m-auth --role coder --claim-id c1 \
	--base-dir /path/to/base --head-dir /path/to/head --command "pytest -q tests/test_auth.py"
```

7. View the live mission status in a terminal pane.

```bash
asq watch --mission-id m-auth
```

8. Close the mission through gates G1 through G4.

```bash
asq finish --mission-id m-auth \
	--base-repo /path/to/base --head-repo /path/to/merged \
	--held-out-bundle /Volumes/Codex/worktrees/m-auth-heldout \
	--g3-cmd-json '["pytest", "-q"]'
```

## Architecture

The `asq` package contains seven Python modules under `src/asq/`. Each module owns one part of the control plane.

```text title="Diagram 1. Control plane and agent CLI layout"
+----------------------------------------------------------------------------+
| LEAD (Herdr main pane via `agent-swarm`, or a chat with the `squad` skill) |
| Frames the done condition, picks a playbook, and runs `asq` commands.      |
+-------------------------------------+--------------------------------------+
                                      |
                                      v
+----------------------------------------------------------------------------+
| `asq` CONTROL PLANE (src/asq/, 7 standard-library modules, 0 runtime deps) |
|  schema.py  Separates WorkerStatus from ClaimVerdict. Serializes JSON.     |
|  store.py   Writes SQLite WAL events on local disk. Folds mission state.   |
|  policy.py  Maps providers to CLIs. Builds shared prefixes and tool guards.|
|  spawn.py   Commits SPAWNING before launch. Enforces budgets and timeouts. |
|  verify.py  Replays evidence without an LLM. Runs clean-base G3 and G1-G4. |
|  guard.py   Wraps untrusted worker text. Flags suspicious output patterns. |
|  cli.py     Provides the `asq` CLI, `asq watch`, and `agent-swarm`.        |
+-----------+-----------------+-----------------+-----------------+----------+
            |                 |                 |                 |
            v                 v                 v                 v
     +------------+    +------------+    +------------+    +------------+
     | Claude Code|    |   Codex    |    |Antigravity |    |     Pi     |
     | anthropic  |    |   openai   |    |   google   |    |  deepseek  |
     | PreToolUse |    | OS sandbox |    | --sandbox  |    | tool_call  |
     +------------+    +------------+    +------------+    +------------+
```

## Provider routing in `agentsquad.toml`

Each model family runs on its own agent CLI. That keeps vendor login, tool permissions, and sandboxes native to each CLI.

| Provider family | Agent CLI | Headless command | Runtime guard |
| --- | --- | --- | --- |
| `anthropic` | `claude` | `claude -p --output-format stream-json` | `--allowedTools` and a fail-closed `PreToolUse` hook |
| `openai` | `codex` | `codex exec --json` | macOS Seatbelt `--sandbox read-only` or `--sandbox workspace-write` |
| `google` | `agy` | `agy -p --output-format stream-json` | `--sandbox` and an ephemeral `--settings` file |
| `deepseek` | `pi` | `pi -p --mode json --no-session` | Generated `pi.on("tool_call", ...)` extension |

## What `.squad/` stores

`.squad/` holds the local runtime files for active and completed missions. `.gitignore` excludes `.squad/` so mission artifacts stay out of git commits.

- `.squad/ledger.db` stores the append-only SQLite WAL event log. `asq` rejects network filesystems before it creates this file.
- `.squad/briefs/` stores markdown task briefs for workers.
- `.squad/results/` stores structured JSON reports that workers write when they finish.
- `.squad/decisions.tsv` stores a tab-separated audit log of orchestration decisions.
- `.squad/resume.md` stores a short state summary so a lead can compact context or resume after a disconnect.
- `.squad/<mission_id>/` stores compiled CLI guards, worker logs, isolated temporary directories, and final mission outputs (`result.json`, `resume.md`, and `decisions.tsv`).

## Finish gates G1 through G4

`asq finish` checks four gates before it marks a mission `FINISHED`. If any gate fails, `asq finish` exits with code 1 and leaves the mission `ACTIVE`.

1. **G1 Liveness.** The ledger has zero `SPAWNING` or `RUNNING` worker rows, and zero mission process groups remain alive on the host.
2. **G2 Coverage.** Every checklist item in the mission plan is resolved. An `INCONCLUSIVE` claim fails this gate.
3. **G3 Integrity.** After G1 passes, `asq` copies the base tree into a clean directory, applies only the permitted `src/` changes from the head tree, overlays the pinned outside-worktree test bundle, and runs the test command. Any change to runner files such as `conftest.py`, `pyproject.toml`, `.pth` files, or symlinks fails this gate.
4. **G4 Evidence.** Every `VERIFIED` claim has an `asq verify` event with either base-versus-head replay evidence or a SHA-256 artifact hash and a pinned time window.

## The 11 invariants

The test suite in `tests/` verifies 11 invariants across 296 tests. Run `uv run pytest -q` to verify them locally.

| ID | Invariant | Mechanism |
| --- | --- | --- |
| I1 | Ledger atomicity and crash durability | `store.py` uses SQLite WAL with `synchronous=FULL`, `BEGIN IMMEDIATE`, append-only triggers, and a local-disk check. |
| I2 | Dispatch and process bijection | `spawn.py` commits `WORKER_SPAWNING` before process launch. G1 checks both ledger rows and live process groups. |
| I3 | Held-out test integrity | `verify.py` locks held-out tests outside worker worktrees with `0444` and `0555` permissions and checks the pre-dispatch manifest hash. |
| I4 | Domain and tool containment | `policy.py` restricts read-only domains to an explicit tool allowlist and compiles native CLI guards. |
| I5 | Parallel writer isolation | `policy.py` assigns each worker a unique `TMPDIR` and `PORT_OFFSET`. `verify.py` runs G3 on the merged tree. |
| I6 | Evidence reproducibility | `verify.py` rejects tautologies that pass on both base and head. It also rejects rolling query windows. |
| I7 | Cross-vendor independence | `policy.py` checks canonical provider families so an author and a reviewer must use different providers. It scrubs vendor labels before blind scoring. |
| I8 | Prompt-cache prefix invariance and inline caps | `policy.py` keeps the shared prompt prefix byte-identical across workers. It caps inline output at 2,000 characters per worker and 6,000 characters per wave, and writes overflow to disk. |
| I9 | Bounded termination and cost safety | `spawn.py` checks spawn, wave, token, and dollar budgets inside the write lock. Two failures on one gate trigger `PREMISE_STOP`. Watchdogs kill timed-out or stalled process groups. |
| I10 | Untrusted output isolation | `guard.py` escapes worker text inside `<untrusted_worker_output>` tags and runs a bounded-time anomaly scan. |
| I11 | Deterministic control plane | `schema.py` and `store.py` fold events with pure functions, emit strict RFC 8259 canonical JSON, and record `base_sha`, `head_sha`, and `manifest_sha256` on G3 verdicts. |

## Repository layout

```text title="Diagram 2. Repository layout"
agent-swarm/
├── pyproject.toml       # Python 3.10+, 0 runtime deps, pytest in dev group
├── uv.lock              # Lockfile for development tools
├── agentsquad.toml      # Default session, worktree root, CLIs, and roles
├── doctrine/
│   ├── worker.md        # Worker contract under 200 tokens
│   └── principles.md    # Ten one-line engineering rules
├── skills/
│   ├── squad/SKILL.md   # Skill router for Claude, Codex, Antigravity, and Pi
│   └── playbooks/       # investigate, implement, arena, and interrogate
├── src/asq/             # Seven standard-library control-plane modules
├── tests/               # 296 tests covering invariants I1 through I11
├── docs/                # Architecture spec and Herdr guide
├── README.md            # Project documentation
└── README.html          # Self-contained HTML version of README.md
```
