---
title: agent-swarm
eyebrow: MULTI-AGENT CONTROL PLANE
lead: A Python standard-library control plane (`asw`) and Herdr workspace launcher (`agent-swarm`) for Claude Code, Codex, Antigravity, and Pi. It stores mission state in SQLite WAL and checks four finish gates before a mission closes.
metrics: Modules=9, Runtime Dependencies=0, Invariants=11, Tests=730
---

# agent-swarm

`agent-swarm` runs parallel coding, investigation, arena, and code-review missions across four agent CLIs: Claude Code, Codex, Antigravity, and Pi. The package installs two commands, `agent-swarm` and `asw`. It uses only the Python standard library and SQLite, and it runs no background daemons.

Herdr is optional. Headless `asw` runs need only Python and at least one agent CLI. You need Herdr only for the two-pane `agent-swarm` workspace or for `--dispatch herdr-core`.

## What `asw` and `agent-swarm` do

`asw` is the deterministic command-line control plane. It reads and writes an append-only SQLite WAL ledger at `.squad/ledger.db`. Every `asw` command performs one step and prints JSON.

The two commands have separate jobs:

- Run `agent-swarm` to open a two-pane Herdr workspace with a lead agent and a live `asw status --watch` dashboard.
- Run `asw` to drive a mission, inspect state, replay evidence, or watch progress without Herdr.

## Install and verify your machine

1. Install development dependencies and run the test suite.

```bash
uv sync
uv run pytest -q
```

2. Install `agent-swarm` and `asw` globally in editable mode.

```bash
uv tool install --editable .
```

3. Run `asw doctor` to inspect your setup without changing any files.

```bash
asw doctor
```

`asw doctor` checks six things:

- Which of `claude`, `codex`, `agy`, `pi`, `herdr`, and `herdr-core` are on `PATH`.
- Whether `.squad/` sits on a local filesystem that supports SQLite WAL.
- Whether `agentswarm.toml` parses cleanly and `worktree_root` expands to an absolute path.
- Whether `[harnesses]` and `[roles.*]` entries in `agentswarm.toml` have valid provider names, CLI names, models, and effort strings.
- Whether `agent-swarm-skill` is linked into each agent CLI.
- Whether at least two agent CLIs are available (`two_cli_ready`), which cross-vendor review requires.

`asw doctor` exits `0` when the filesystem check, config validation, and at least one agent CLI check pass. It exits `1` otherwise. Pass `--home <dir>` to check skill links under another home directory.

4. Link `agent-swarm-skill` into the installed agent CLIs.

```bash
asw install-skills --dry-run
asw install-skills
asw install-skills --targets claude,codex --home /tmp/home
```

`asw install-skills` replaces an existing symlink and never overwrites a real directory.

## Start a mission

You can start a mission from Herdr, from an existing chat, or directly with `asw`. All three paths share the same ledger, config rules, and finish gates.

### Option 1. Launch a Herdr workspace

Run `agent-swarm` from any project directory.

```bash
agent-swarm "fix auth race in api"
```

`agent-swarm` reads `[roles.lead]` and `[roles.lead.models.<provider>]` from `agentswarm.toml` and passes the configured model and effort flags to the lead CLI. Pass `--lead` to choose another CLI, or pass `--dry-run` to print the launch plan without changing your terminal layout.

```bash
agent-swarm --lead codex "fix auth race in api"
agent-swarm --dry-run
```

### Option 2. Start from an existing chat

Open Claude Code, Codex, Antigravity, or Pi and ask for a multi-agent investigation, implementation, arena, or adversarial review. When `skills/agent-swarm-skill` is linked, your active session acts as lead, picks one playbook, and runs `asw` commands on your behalf.

### Use in other projects

After you run `uv tool install --editable .` and `asw install-skills` once from this checkout, you can run `agent-swarm` and `asw` in any git repository. If a project has no `agentswarm.toml`, `asw` uses the default `agentswarm.toml` and `doctrine/worker.md` bundled in `src/asw/resources.py`. Mission state is stored in `<project>/.squad/`.

## Drive a mission with `asw`

`asw` provides eleven commands: `start`, `spawn`, `collect`, `verify`, `resolve`, `finish`, `status`, `decide`, `reap`, `doctor`, and `install-skills`.

Here is a complete coding mission run from inside a git repository:

```bash
asw start "Fix token race" --done "Held-out G3 passes" --check repro \
	--held-out tests/test_auth.py --test "pytest -q"
asw spawn coder "Fix race in src/auth.py" --write --provider openai
asw collect coder
asw verify coder repro "pytest -q tests/test_auth.py"
git merge --no-edit fix-token-race/coder
asw finish
```

Each step performs one deterministic action:

1. `asw start` creates `.squad/`, records the mission slug (`fix-token-race`) in `.squad/current`, creates a detached base worktree under `[runtime].worktree_root`, copies `tests/test_auth.py` into a read-only bundle outside worker worktrees, pins its SHA-256 manifest hash before any worker spawns, and saves the held-out G3 test command. Later commands read these defaults from the ledger.
2. `asw spawn ... --write` creates a git worktree on branch `fix-token-race/coder` from the base commit, resolves model and effort from `agentswarm.toml`, appends remaining budget and deadline limits to the worker brief, and launches the worker. Pass `--dispatch herdr-core` to run the worker inside a managed `herdr-core` terminal.
3. `asw collect` waits for the worker under wall-clock and no-output stall timeouts. When the process exits, it reads the WorkerResult JSON from stdout, validates the schema, scans for prompt-injection anomalies, and writes the result on the host. A timeout, stall, or invalid result records a worker failure and exits `1`.
4. `asw verify` replays the claim command on both the base worktree and the worker worktree without calling an LLM. The claim passes only when the command fails on base and passes on head. A verified claim resolves the matching checklist row.
5. You or the lead merge the worker branch into the integration tree.
6. `asw finish` runs gates G1 through G4. When every gate passes, it writes `result.json`, removes the worktrees that `asw` created while keeping branches and the locked bundle, and clears `.squad/current`.

Common operational commands:

```bash
asw start --amend --check write-docs --max-usd 5
asw resolve write-docs
asw collect coder --no-block
asw status
asw status --events
asw status --watch
asw reap --role coder
asw reap --abort
```

Every command accepts `--squad-dir` and `--mission-id`. When you omit them, `asw` finds the nearest `.squad/` at or above the current working directory and reads the mission id from `.squad/current`.

## Provider routing and model enforcement in `agentswarm.toml`

Every role (`lead`, `scout`, `worker`, `challenger`, and `judge`) defines a default provider and per-provider model and effort entries under `[roles.<role>.models.<provider>]`. Per-provider entries apply whenever that provider is selected, including the role's default provider.

| Provider family | Agent CLI | Default worker and scout models | Runtime guard |
| --- | --- | --- | --- |
| `anthropic` | `claude` | `claude-sonnet-5-5`, `claude-haiku-5-5` | `--allowedTools`, `--permission-mode dontAsk`, and a fail-closed `PreToolUse` hook |
| `openai` | `codex` | `gpt-6.2-sol`, `gpt-6.1-terra` | macOS Seatbelt `--sandbox read-only` or `--sandbox workspace-write` |
| `google` | `agy` | `gemini-4-hydrogen-high`, `gemini-4-hydrogen-medium` | `--mode plan` for read-only, `--mode auto` or `--mode accept-edits` for writes, `--sandbox`, and an ephemeral `--settings` file |
| `deepseek` | `pi` | `default` | Generated `pi.on("tool_call", ...)` extension |

Model and effort enforcement works across every launch path:

- `agent-swarm` resolves `[roles.lead]` and `[roles.lead.models.<provider>]` and passes the CLI flags (`--effort` and `--model` for `claude` and `agy`, `-c model_reasoning_effort=...` and `--model` for `codex`, `--thinking` and `--model` for `pi`). A model value of `"default"` omits `--model` so the CLI selects its default model while still receiving the configured effort flag.
- `asw spawn` resolves model and effort from the selected role profile (`--role-profile`, the role name if configured, or `worker`). It rejects any explicit `--model` that is not configured for that role profile and provider.
- `asw spawn` forwards `role_profile` when building the worker policy so `[roles.<profile>].harness` overrides are applied.
- `WORKER_SPAWNING` ledger events and `SpawnRecord` record both `model` and effective `effort` (or `null` when `--command-json` overrides dispatch).
- `asw doctor` validates `[harnesses]` and every `[roles.*]` table before a mission runs.

## Doctrine, principles, and playbooks

`agent-swarm` separates short operator rules in `doctrine/` from workflow playbooks in `skills/`.

### Worker doctrine (`doctrine/worker.md`)

`doctrine/worker.md` is a single-paragraph contract under 200 tokens. `asw` places it on line 1 of every worker brief inside the byte-identical shared prefix. It sets six rules:

1. Stay inside the assigned files and domain.
2. Report `WorkerStatus` (`PASS`, `ISSUES`, or `BLOCKED`) separately from each `ClaimVerdict` (`VERIFIED`, `NOT_VERIFIED`, or `INCONCLUSIVE`).
3. Include runnable evidence for every verified claim.
4. Pin git revisions or absolute time windows so `asw verify` can replay the check.
5. Never run irreversible actions.
6. Print the result JSON to stdout and stop.

### Engineering principles (`doctrine/principles.md`)

`doctrine/principles.md` lists ten one-line triggers that guide leads and workers:

- **Attack the Premise.** Stop after two failed fixes on the same gate and question the underlying assumption.
- **Prove It Works.** Run a check that can disprove the claim and record the output.
- **Fix Root Causes.** Trace a failure to the first broken assumption and fix it there.
- **Boundary Discipline.** Keep each worker inside its assigned files, domain, and tool list.
- **Separate Before Serializing.** Store execution status and claim verdict as separate fields.
- **Guard the Context Window.** Keep at most 2,000 characters per worker and 6,000 characters per wave inline, and write overflow to disk.
- **Subtract Before You Add.** Reuse or delete existing code before adding a new component.
- **Sequence Verifiable Units.** Give each wave one testable outcome and order waves by dependency.
- **Laziness Protocol.** Reuse existing evidence when it covers the same claim and inputs.
- **Test Behavior Not Implementation.** Assert observable behavior through the real entry point.

### Coding discipline (`doctrine/karpathy.md`)

`doctrine/karpathy.md` defines five implementation rules:

1. Read existing code and callers before you edit a file.
2. Scope every change strictly to the requested task, with no opportunistic refactors.
3. Verify assumptions against real code, types, and configs instead of guessing.
4. Define concrete, verifiable success criteria before writing code.
5. Do not build abstractions for hypothetical future problems.

### Playbooks (`skills/agent-swarm-skill/`)

`skills/agent-swarm-skill/SKILL.md` routes each mission to one of four playbooks under `skills/agent-swarm-skill/playbooks/`:

| Playbook | File | Workflow |
| --- | --- | --- |
| Investigate | `skills/agent-swarm-skill/playbooks/investigate.md` | A read-only cartographer maps domains into a Wave 0 checklist. Read-only workers test independent slices with disconfirming checks. `asw verify` replays evidence, and a cross-vendor challenger tests the strongest conclusion. |
| Implement | `skills/agent-swarm-skill/playbooks/implement.md` | Pin the base and outside-worktree held-out bundle with `asw start --held-out` before spawning. Dispatch one coding wave with disjoint file ownership and isolated worktrees. Merge changes onto a clean base and run G3. |
| Arena | `skills/agent-swarm-skill/playbooks/arena.md` | Assign the same task to multiple vendors in separate worktrees. Strip vendor labels and send the anonymized candidates to an independent judge with a private rubric. Assemble the winning base and grafts, then run G3. |
| Interrogate | `skills/agent-swarm-skill/playbooks/interrogate.md` | Assign independent read-only adversaries whose provider family differs from the author. Require a runnable failing reproduction for every finding. Rerun each reproduction independently and drop unproven items. |

## Architecture

The `asw` package contains nine Python modules under `src/asw/` with zero runtime dependencies.

```text title="Diagram 1. Control plane and agent CLI layout"
+----------------------------------------------------------------------------+
| LEAD (Herdr main pane via `agent-swarm`, or chat with `agent-swarm-skill`) |
| Frames the done condition, picks a playbook, and runs `asw` commands.      |
+-------------------------------------+--------------------------------------+
                                      |
                                      v
+----------------------------------------------------------------------------+
| `asw` CONTROL PLANE (src/asw/, 9 standard-library modules, 0 runtime deps) |
|  schema.py    Separates WorkerStatus from ClaimVerdict. Serializes JSON.   |
|  store.py     Writes SQLite WAL events on local disk. Folds mission state. |
|  policy.py    Maps providers to CLIs. Resolves role models and guards.     |
|  herdr.py     Wraps `herdr-core` run, ls, wait, read, label, kill, and rm. |
|  spawn.py     Commits SPAWNING before launch. Enforces budgets and limits. |
|  verify.py    Replays evidence without an LLM. Runs clean-base G3 and G1-4.|
|  guard.py     Wraps untrusted worker text. Flags suspicious output.        |
|  resources.py Bundles default config, doctrine, and skill files.           |
|  cli.py       Provides `asw`, the live status dashboard, and `agent-swarm`.|
+-----------+-----------------+-----------------+-----------------+----------+
            |                 |                 |                 |
            v                 v                 v                 v
     +------------+    +------------+    +------------+    +------------+
     | Claude Code|    |   Codex    |    |Antigravity |    |     Pi     |
     | anthropic  |    |   openai   |    |   google   |    |  deepseek  |
     | PreToolUse |    | OS sandbox |    | --sandbox  |    | tool_call  |
     +------------+    +------------+    +------------+    +------------+
```

## Finish gates G1 through G4

`asw finish` checks four gates before marking a mission `FINISHED`. If any gate fails, `asw finish` exits `1` and leaves the mission `ACTIVE`.

1. **G1 Liveness.** Zero `SPAWNING` or `RUNNING` worker rows exist in the ledger, and zero mission process groups remain alive on the host.
2. **G2 Coverage.** Every required checklist item in the mission plan is resolved, and zero claims remain `INCONCLUSIVE`.
3. **G3 Integrity.** After G1 passes, `asw` copies the base tree into a clean directory, applies only the permitted paths from `--allowed-prefix` (directory prefixes such as `src/` or exact file paths), overlays the pinned outside-worktree test bundle, and runs the held-out test command. Any change to runner files such as `conftest.py`, `pyproject.toml`, `.pth` files, or symlinks fails G3.
4. **G4 Evidence.** Every `VERIFIED` claim has an `asw verify` event with either base-versus-head replay evidence or a SHA-256 artifact hash and a pinned time window.

## The 11 invariants

| ID | Invariant | Mechanism |
| --- | --- | --- |
| I1 | Ledger atomicity and crash durability | `store.py` uses SQLite WAL with `synchronous=FULL`, `BEGIN IMMEDIATE`, append-only triggers, and a local-disk check. |
| I2 | Dispatch and process bijection | `spawn.py` commits `WORKER_SPAWNING` before process launch. G1 checks both ledger rows and live process groups. |
| I3 | Held-out test integrity | `verify.py` locks held-out tests outside worker worktrees with `0444` and `0555` permissions and verifies the pre-dispatch manifest hash. |
| I4 | Domain and tool containment | `policy.py` restricts read-only domains to an explicit tool allowlist and compiles native CLI guards. |
| I5 | Parallel writer isolation | `policy.py` assigns each worker a unique `TMPDIR` and `PORT_OFFSET`. `verify.py` runs G3 on the merged tree. |
| I6 | Evidence reproducibility | `verify.py` rejects tautologies that pass on both base and head, and rejects rolling query windows. |
| I7 | Cross-vendor independence | `policy.py` checks canonical provider families so an author and a reviewer must use different providers, and scrubs vendor labels before blind scoring. |
| I8 | Prompt-cache prefix invariance and inline caps | `policy.py` keeps the shared prompt prefix byte-identical across workers. It caps inline output at 2,000 characters per worker and 6,000 characters per wave, writing overflow to disk. |
| I9 | Bounded termination and cost safety | `spawn.py` checks spawn, wave, token, and dollar budgets inside the write lock. Two failures on one gate trigger `PREMISE_STOP`. Watchdogs kill timed-out or stalled process groups. |
| I10 | Untrusted output isolation | `guard.py` escapes worker text inside `<untrusted_worker_output>` tags and runs a bounded-time anomaly scan. |
| I11 | Deterministic control plane | `schema.py` and `store.py` fold events with pure functions, emit strict RFC 8259 canonical JSON, and record `base_sha`, `head_sha`, and `manifest_sha256` on G3 verdicts. |

## What `.squad/` stores

`.squad/` holds local runtime state for active and completed missions and is excluded by `.gitignore`.

- `.squad/ledger.db` stores the append-only SQLite WAL event log. `asw` refuses to create it on a network filesystem.
- `.squad/current` stores the active mission id so you do not have to repeat `--mission-id`.
- `.squad/<mission_id>/briefs/` stores markdown task briefs for workers.
- `.squad/<mission_id>/results/` stores validated WorkerResult JSON written on the host by `asw collect`.
- `.squad/<mission_id>/guards/` and `.squad/<mission_id>/logs/` store compiled CLI guards and raw worker stdout logs.
- `.squad/<mission_id>/result.json`, `resume.md`, and `decisions.tsv` store the final mission summary, handoff snapshot, and decision log.

## Verification and benchmarks

Measurement runs at three layers:

- **Control-plane test suite.** `uv run pytest -q` runs 730 tests across `tests/` (verified with `uv run pytest --collect-only -q`). The suite covers all 11 invariants, concurrent SQLite WAL writes from 12 OS processes, crash recovery between `WORKER_SPAWNING` and launch, tampered runner files, clean merges that break imports, tautology rejection, regex backtracking payloads, `herdr-core` terminal lifecycles, and end-to-end model and effort enforcement.
- **Per-mission operational metrics.** The ledger records `spawns_used`, `tokens_used`, `cost_usd`, elapsed time, retry counts per role, effective `model` and `effort`, and gate results for G1 through G4. `asw status --watch` displays these live, and `asw finish` writes them to `result.json`.
- **Demo and evaluation suite.** `examples/two-minute-demo/run_demo.sh` runs a seeded rate-limiter mission in offline (`--fast`) or real-CLI (`--live`) mode. `examples/eval/run_eval.py` runs five benchmark tasks (`env-config`, `interval-merge`, `inventory-report`, `lru-cache`, and `retry-policy`) against configurable prompt and domain variants.

Measured baseline on `examples/two-minute-demo/run_demo.sh` (2026-12-06):

- Single agent (`claude-sonnet-5-5`): 15.6 s wall clock, 143,358 tokens, $0.1224, 4 of 4 held-out tests passed. No cross-vendor review, no tamper-isolated G3, and no ledger audit trail.
- `agent-swarm` live (`claude-sonnet-5-5` coder and `pi` DeepSeek read-only challenger): 68.3 s wall clock, 249,036 tokens ($0.1437 coder and $0.0161 challenger, $0.1598 total), 4 of 4 held-out tests passed, and G1 through G4 passed with `asw finish` exit `0`.

## Repository layout

Regenerate the file list with `git ls-files` and the test count with `uv run pytest --collect-only -q`.

```text title="Diagram 2. Repository layout"
agent-swarm/
├── pyproject.toml       # Python 3.10+, 0 runtime deps, pytest in dev group
├── uv.lock              # Lockfile for development tools
├── agentswarm.toml      # Default session, worktree root, CLIs, and role models
├── LICENSE              # MIT license
├── Makefile             # check and check-wheel targets
├── doctrine/
│   ├── worker.md        # Worker contract under 200 tokens
│   ├── karpathy.md      # Coding discipline gates and surgical change rules
│   └── principles.md    # Ten one-line engineering rules
├── skills/
│   └── agent-swarm-skill/
│       ├── SKILL.md     # Skill router for Claude, Codex, Antigravity, and Pi
│       └── playbooks/   # investigate, implement, arena, and interrogate
├── examples/
│   ├── two-minute-demo/ # Offline and live demo on a seeded rate limiter
│   └── eval/            # Five-task benchmark runner and prompt variants
├── site/                # Static landing page for Cloudflare Pages
├── src/asw/             # Nine standard-library control-plane modules
│   └── resources.py     # Bundled config, doctrine, and skill lookup
├── tests/               # 730 tests covering invariants I1 through I11
└── README.md            # Project documentation
```
