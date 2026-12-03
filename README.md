---
title: agent-swarm
eyebrow: MULTI-HARNESS ORCHESTRATION CONTROL PLANE
lead: Zero-dependency, SQLite WAL control plane and Herdr workflow for orchestrating Claude Code, Codex, Antigravity, and Pi across 4 native model families with 11 formally audited invariants and 4 hard finish gates.
metrics: Modules=7 Stdlib, Runtime Deps=0, Invariants=11 Proven, Tests=296 Passing
---

# agent-swarm

`agent-swarm` is a lightweight, deterministic multi-agent orchestration control plane (`asq`) and Herdr workspace launcher (`agent-swarm`). It coordinates parallel coding, investigation, arena, and adversarial-review missions across four native model harnesses—**Claude Code**, **Codex**, **Antigravity (`agy`)**, and **Pi**—with zero third-party runtime dependencies and zero background daemons.

## Quick start

```bash
# 1. Install dev dependencies (pytest) and run the 296-test invariant suite
uv sync
uv run pytest -q

# 2. Install `asq` and `agent-swarm` globally (editable)
uv tool install --editable .

# 3. Launch a 2-pane Herdr mission workspace (Lead + live `asq watch`)
agent-swarm "fix auth race in api"
# Or preview the launch plan without touching panes:
agent-swarm --dry-run
```

## Core workflow (`asq` CLI)

```bash
# 1. Initialize a mission ledger on local disk (.squad/ledger.db)
asq init --mission-id m-auth --objective "Fix token race" --done "Held-out G3 passes"

# 2. Plan cross-vendor pairs (I7) and pin the outside-worktree held-out bundle BEFORE spawning (I3)
asq plan --mission-id m-auth \
  --pair anthropic:deepseek \
  --pair openai:google \
  --held-out-bundle /Volumes/Codex/worktrees/m-auth-heldout

# 3. Spawn workers atomically (write-ahead SPAWNING + compiled harness guards, I2/I4/I9)
asq spawn --mission-id m-auth --role coder --domain codebase_write \
  --provider openai --model codex --work-dir /Volumes/Codex/worktrees/m-auth-coder \
  --slice "Fix race in src/auth.py"

# 4. Wait with wall/stall process-group watchdogs (I9), record completion & verify claims (I6/I10)
asq wait --mission-id m-auth --role coder --wall-timeout 1800 --stall 300
asq complete --mission-id m-auth --role coder --result-file .squad/m-auth/results/coder.json
asq verify --mission-id m-auth --role coder --claim-id c1 \
  --base-dir /path/to/base --head-dir /path/to/head --command "pytest -q tests/test_auth.py"

# 5. Live dashboard and deterministic hard finish (Gates G1-G4)
asq watch --mission-id m-auth
asq finish --mission-id m-auth \
  --base-repo /path/to/base --head-repo /path/to/merged \
  --held-out-bundle /Volumes/Codex/worktrees/m-auth-heldout \
  --g3-cmd-json '["pytest", "-q"]'
```

## Architecture

```text title="Diagram 1. Control plane & 4-harness execution topology"
+----------------------------------------------------------------------------+
| LEAD (Herdr main pane via `agent-swarm`  OR  any chat with `squad` skill)  |
|  Frames done predicate -> picks playbook -> drives `asq` CLI               |
+-------------------------------------+--------------------------------------+
                                      v
+----------------------------------------------------------------------------+
| `asq` CONTROL PLANE  (src/asq/ -- 7 stdlib Python modules, 0 runtime deps) |
|  schema.py  WorkerStatus (PASS|ISSUES|BLOCKED) vs ClaimVerdict (VER|NV|INC)|
|  store.py   SQLite WAL (local-disk check) + append-only events + fold()    |
|  policy.py  Native harness map, I7 vendor check, I8 prefix, I4 guards      |
|  spawn.py   Write-ahead SPAWNING, 4-harness adapters, I9 watchdogs         |
|  verify.py  Zero-LLM base-vs-head replay, clean-base G3, Gates G1-G4       |
|  guard.py   <untrusted_worker_output> boundary + post-hoc anomaly flagger  |
|  cli.py     `asq` CLI + `asq watch` + `agent-swarm` Herdr launcher         |
+-----------+-----------------+-----------------+-----------------+----------+
            v                 v                 v                 v
     +------------+    +------------+    +------------+    +------------+
     | Claude Code|    |   Codex    |    |Antigravity |    |     Pi     |
     | anthropic  |    |   openai   |    |   google   |    |  deepseek  |
     | PreToolUse |    | OS Sandbox |    | --sandbox  |    | tool_call  |
     +------------+    +------------+    +------------+    +------------+
```

## Native 4-harness routing (`agentsquad.toml`)

Every provider family runs on its own native CLI harness so auth, sandboxes, and hooks stay first-class:

| Provider family | Native harness | Headless mode | Runtime enforcement (I4) |
| --- | --- | --- | --- |
| `anthropic` | `claude` | `claude -p --output-format stream-json` | `--allowedTools` + fail-closed `PreToolUse` hook (`HOOK`) |
| `openai` | `codex` | `codex exec --json` | macOS Seatbelt `--sandbox read-only\|workspace-write` (`OS_SANDBOX`) |
| `google` | `agy` | `agy -p --output-format stream-json` | `--sandbox` + ephemeral `--settings` (`OS_SANDBOX`) |
| `deepseek` | `pi` | `pi -p --mode json --no-session` | Generated `pi.on("tool_call", ...)` extension (`HOOK`) |

## What `.squad/` is for

`.squad/` is the **runtime mission state and ledger directory** created on local disk when missions run. It is gitignored by default so ephemeral mission runs never pollute repository history:

- `.squad/ledger.db` (plus `-wal`/`-shm`): SQLite WAL append-only event log (`BEGIN IMMEDIATE`, `synchronous=FULL`, local-disk only). This is the single source of truth that gates `asq finish`.
- `.squad/briefs/` & `.squad/results/`: File-based worker briefs and structured JSON worker reports (avoiding fragile long PTY prompts).
- `.squad/decisions.tsv`: Append-only audit trail of orchestration decisions (`timestamp`, `mission_id`, `role`, `what`, `why`, `evidence`, `result`).
- `.squad/resume.md`: Compact deterministic snapshot of mission status so a lead can compact context or resume cleanly after a disconnect.
- `.squad/<mission_id>/`: Per-mission compiled harness guards (`guards/`), process logs (`logs/`), isolated worker temp dirs (`tmp/`), and final deterministic artifacts (`result.json`, `resume.md`, `decisions.tsv`).

## Hard finish gates (`G1`–`G4`)

`asq finish` refuses to close a mission unless all four mechanical gates pass:

1. **G1 (Liveness):** Zero `SPAWNING`/`RUNNING` ledger rows and zero live mission OS process groups.
2. **G2 (Coverage):** Every planned checklist row is filled; `INCONCLUSIVE` claims never pass.
3. **G3 (Integrity):** After G1 passes, runs held-out tests from the pre-dispatch pinned outside-worktree bundle on a clean base tree with only permitted `src/` diffs applied. Flags any runner-config tamper (`conftest.py`, `pyproject.toml`, `*.pth`, symlinks).
4. **G4 (Evidence):** Every `VERIFIED` claim must carry replayed `asq verify` evidence (`REPLAY_VERIFIED` base-vs-head contrast, or `ARTIFACT_VERIFIED` with pinned `[t0, t1]` window and SHA-256 hash).

## The 11 proven invariants

| ID | Invariant | Enforced by |
| --- | --- | --- |
| **I1** | Ledger atomicity & crash durability | `store.py` (SQLite WAL, `BEGIN IMMEDIATE`, local-disk check) |
| **I2** | Dispatch-process bijection (G1) | `spawn.py` (write-ahead `WORKER_SPAWNING` + live PGID checks) |
| **I3** | Held-out test integrity (G3) | `verify.py` (outside-worktree `0o444`/`0o555` bundle + pre-dispatch pin) |
| **I4** | Domain & tool containment | `policy.py` (positive read-only allowlists + per-harness guard compiler) |
| **I5** | Parallel writer isolation | `policy.py` + `verify.py` (isolated `TMPDIR`/`PORT_OFFSET` + merged-tree G3) |
| **I6** | Evidence reproducibility | `verify.py` (base-vs-head contrast rejecting tautologies + pinned windows) |
| **I7** | Cross-vendor independence | `policy.py` (`author.provider_family != reviewer.provider_family` + label scrub) |
| **I8** | Prompt-cache prefix invariance & caps | `policy.py` (byte-identical shared prefix + 2K/worker, 6K/wave disk spill) |
| **I9** | Bounded termination & cost safety | `spawn.py` (atomic budgets, 2-fail `PREMISE_STOP`, wall/stall PGID watchdogs) |
| **I10** | Untrusted output isolation | `guard.py` (`<untrusted_worker_output>` escaping + bounded anomaly flagger) |
| **I11** | Deterministic control plane | `schema.py` + `store.py` (pure `fold_events`, RFC 8259 canonical JSON, SHAs) |

## Repository layout

```text title="Diagram 2. Repository structure"
agent-swarm/
├── pyproject.toml              # Python >=3.10, 0 runtime deps, uv dev group (pytest)
├── uv.lock                     # Reproducible uv lockfile
├── agentsquad.toml             # Herdr defaults, 4 native harnesses, roles, domains
├── doctrine/
│   ├── worker.md               # <200-token line-1 worker contract
│   └── principles.md           # Concise one-line operational triggers
├── skills/
│   ├── squad/SKILL.md          # Auto-invocable router (Claude, Codex, Agy, Pi)
│   └── playbooks/              # investigate.md, implement.md, arena.md, interrogate.md
├── src/asq/                    # 7 stdlib modules (schema, store, policy, spawn, verify, guard, cli)
├── tests/                      # 296 tests proving I1-I11
├── docs/                       # Architecture spec & Herdr integration guide
└── README.md / README.html     # Project overview (Markdown + self-contained HTML)
```
