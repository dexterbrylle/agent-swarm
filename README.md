---
title: agent-swarm
eyebrow: MULTI-AGENT CONTROL PLANE
lead: A Python standard-library control plane (`asw`) and Herdr workspace launcher (`agent-swarm`) for Claude Code, Codex, Antigravity, and Pi. It stores mission state in SQLite WAL and checks four finish gates before a mission closes.
metrics: Modules=9, Runtime Dependencies=0, Invariants=11, Tests=572
---

# agent-swarm

`agent-swarm` runs parallel coding, investigation, arena, and code-review missions across four agent CLIs. Those CLIs are Claude Code, Codex, Antigravity, and Pi. The package installs two commands, `agent-swarm` and `asw`. It uses only the Python standard library and SQLite, and it runs no background daemons. **Herdr is optional.** Headless `asw` runs need only Python and at least one agent CLI. You need Herdr only for the two-pane `agent-swarm` workspace or for `--dispatch herdr-core`.

## What `asw` is

`asw` is the command-line control plane for `agent-swarm`. It reads and writes a local SQLite WAL file at `.squad/ledger.db`. `asw` is not an LLM and it runs no background server. Every `asw` command performs one deterministic step and prints JSON.

The two installed commands have different jobs:

- Run `agent-swarm` when you want to start a new mission workspace in Herdr (Herdr required).
- Run `asw` when you want to inspect a mission, watch live progress, or drive the control plane directly (no Herdr needed).

## How to use this tool

You can start a mission in two ways. Both ways use the same `asw` ledger and finish gates.

### Option 1. Start a Herdr workspace from a terminal

1. Install the development dependencies and run the test suite.

```bash
uv sync
uv run pytest -q
```

2. Install the `agent-swarm` and `asw` commands in editable mode.

```bash
uv tool install --editable .
```

3. Start a two-pane Herdr workspace with a lead pane and a live `asw status --watch` pane.

```bash
agent-swarm "fix auth race in api"
```

To pick a different lead CLI, pass `--lead`.

```bash
agent-swarm --lead codex "fix auth race in api"
```

If you want to inspect the launch commands without changing your terminal layout, run the dry-run command.

```bash
agent-swarm --dry-run
```

### Check this machine and install the skill

Run `asw doctor` once after you install the tool. It does not change anything. It reports which of `claude`, `codex`, `agy`, `pi`, `herdr`, and `herdr-core` are on `PATH`. It checks that the `.squad` directory is on a local filesystem that supports SQLite WAL. It also checks that `agentswarm.toml` loads and that `worktree_root` expands. Last, it checks the skill links.

```bash
asw doctor
```

`asw doctor` exits `0` when the filesystem and config checks pass and at least one agent CLI is installed. It exits `1` otherwise. `two_cli_ready` is `true` when two agent CLIs are installed, which a cross-vendor review needs. Use `--home <dir>` to check the skill links under another home directory.

Run `asw install-skills` to link the bundled `agent-swarm-skill` into Claude Code, Codex, Antigravity, and Pi. The command replaces an old symlink and never replaces a real directory.

```bash
asw install-skills --dry-run          # show what would be linked
asw install-skills                    # link into all four CLIs
asw install-skills --targets claude,codex --home /tmp/home
```

### Option 2. Start from an existing chat

Open Claude Code, Codex, Antigravity, or Pi and ask for a multi-agent investigation, implementation, arena, or adversarial review. Because `skills/agent-swarm-skill` is symlinked into all four CLIs, your active chat becomes the lead. The lead selects one playbook and runs `asw` commands for you.

### Use in other projects

From the `agent-swarm` checkout, run `uv tool install --editable .` once to install `agent-swarm` and `asw` globally. Symlink `skills/agent-swarm-skill` into each agent CLI's skill directory using the paths listed below.

Start the mission from your project directory. If your project has no `agentswarm.toml`, the commands use the default `agentswarm.toml` bundled with `asw`. Worker briefs use the bundled `doctrine/worker.md`. The commands store mission state in `<project>/.squad/`.

## How `asw` is used

In normal use, the lead agent runs `asw` commands while you watch `asw status --watch`. You can also run them yourself in a terminal or a script. `asw` has eleven commands: `start`, `spawn`, `collect`, `verify`, `resolve`, `finish`, `status`, `decide`, `reap`, `doctor` and `install-skills`.

A whole mission, run from inside the git repository you want to change:

```bash
asw start "Fix token race" --done "Held-out G3 passes" --check repro \
  --held-out tests/test_auth.py --test "pytest -q"
asw spawn coder "Fix race in src/auth.py" --write --provider openai
asw collect coder
asw verify coder repro "pytest -q tests/test_auth.py"
git merge --no-edit fix-token-race/coder
asw finish
```

What each line does:

1. `asw start` creates `.squad/` at the top of the repository, records the mission (its id is the objective made into a slug, here `fix-token-race`) and makes it the current mission in `.squad/current`. It records the base commit and makes a clean, detached base worktree under `[runtime].worktree_root`. It copies `tests/test_auth.py` into a read-only bundle outside the repository and pins its hash before any worker runs. It records `pytest -q` as the held-out test command that G3 runs. Every later command reads these defaults from the ledger, so you do not repeat them.
2. `asw spawn ... --write` makes a git worktree on a new branch `fix-token-race/coder`, starting at the base commit, and launches the worker there. The worker's brief ends with its deadline and the mission budget that remains. Omit `--model` to resolve the model and effort from `[roles.<role>.models.<provider>]` in `agentswarm.toml`. Pass `--dispatch herdr-core` to launch the worker in a managed `herdr-core` terminal.
3. `asw collect` waits for the worker under the wall-clock and silence timeouts, then reads the WorkerResult JSON from its output, checks the schema, scans it for prompt-injection anomalies, and records it. A timeout, a stall, or output with no valid result records a failure instead (exit 1).
4. `asw verify` replays the claim's command on the base worktree and on the worker's worktree, with no LLM involved. The claim is verified only if the command fails on base and passes on head. A verified claim also resolves the checklist row of the same id.
5. You (or the lead) merge the worker's branch.
6. `asw finish` checks gates G1 through G4. G3 runs the held-out tests on the base, plus the `src/` changes of the merged repository, plus the pinned bundle. When every gate passes it writes `result.json`, removes the worktrees `asw` made (branches and the bundle stay), and clears the current mission.

Other things you will use:

```bash
asw start --amend --check write-docs --max-usd 5   # replace the checklist rows, tighten budgets
asw resolve write-docs                               # close a row that no claim resolves
asw collect coder --no-block                         # is it still running?
asw status                                           # the mission state as JSON
asw status --events                                  # every ledger event
asw status --watch                                   # a live dashboard
asw reap --role coder                                # end one worker
asw reap --abort                                     # end every worker and remove the mission's worktrees
```

`--squad-dir` and `--mission-id` work on every command; without them `asw` uses the nearest `.squad/` above the current directory and the mission in `.squad/current`.

## How this is measured

Measurement has three active layers today.

- **Control-plane correctness and safety.** The test suite in `tests/` runs 572 tests (`uv run pytest -q`, about 50 seconds) that test all 11 invariants with adversarial reproductions. Those tests include 12 concurrent OS processes writing 16 KB payloads to SQLite WAL, a simulated crash between `WORKER_SPAWNING` and process launch, tampered `conftest.py` and `pyproject.toml` files, a clean `git merge` that breaks imports on the merged tree, an `echo PASS` tautology, a 360 KB regex backtracking payload, and full `herdr-core` terminal spawn, wait, G1, and cleanup paths.
- **Per-mission operational metrics.** The ledger records `spawns_used`, `tokens_used`, `cost_usd`, worker elapsed time, retry counts per role, and gate results for G1 through G4. `asw status --watch` displays these numbers live, and `asw finish` writes them to `result.json`.
- **Two-minute demo and measured baseline.** `examples/two-minute-demo/run_demo.sh` runs a small mission on `pkg/rate_limiter.py` with two seeded bugs. Use `--fast` for an offline run with scripted workers and no token cost. Use `--live` for real CLIs, where Claude writes the fix and a read-only challenger reviews it. Measured runs from 2026-12-06:
  - Single agent (`claude-sonnet-5-5`): 15.6 s wall clock, 143,358 tokens, $0.1224, 4 of 4 held-out tests passed. No cross-vendor review, no tamper-isolated G3, and no ledger audit trail.
  - `agent-swarm` live (`claude-sonnet-5-5` coder and `pi` DeepSeek read-only challenger): 68.3 s wall clock, 249,036 tokens total ($0.1437 coder and $0.0161 challenger, $0.1598 total), 4 of 4 held-out tests passed, and G1 through G4 passed with `asw finish` exit 0. The run also produced a cross-vendor review and deterministic audit artifacts.
  The swarm spends more wall clock time and tokens on tiny tasks. In return it adds independent cross-vendor review, tamper-isolated held-out verification, and a crash-safe audit ledger.

## Doctrine, principles, and skills

`agent-swarm` separates short operator rules (`doctrine/`) from workflow routing (`skills/`). That keeps prompts small and consistent across all four agent CLIs.

### Worker doctrine (`doctrine/worker.md`)

`doctrine/worker.md` is a single-paragraph contract under 200 tokens. The lead places it on line 1 of every worker brief inside the byte-identical shared prefix. It sets six rules for every worker:

1. Stay inside the assigned files and domain.
2. Report `WorkerStatus` (`PASS`, `ISSUES`, or `BLOCKED`) separately from each `ClaimVerdict` (`VERIFIED`, `NOT_VERIFIED`, or `INCONCLUSIVE`).
3. Include runnable evidence for every verified claim.
4. Pin git revisions or absolute time windows so `asw verify` can replay the check.
5. Never run irreversible actions.
6. Write the JSON result to the assigned path and stop.

### Engineering principles (`doctrine/principles.md`)

`doctrine/principles.md` lists ten one-line operational triggers that guide leads and workers during a mission:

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

`doctrine/karpathy.md` distills the Karpathy coding rules into four hard gates and five implementation rules:

1. Read existing code and callers before you edit a file.
2. Scope every change strictly to the requested task, with no opportunistic refactors.
3. Verify assumptions against real code, types, and configs instead of guessing.
4. Define concrete, verifiable success criteria before writing code.
5. Do not build abstractions for hypothetical future problems.

### `agent-swarm-skill` and playbooks (`skills/`)

`skills/agent-swarm-skill/SKILL.md` is the auto-invocable router installed across Claude Code (`~/.claude/skills/agent-swarm-skill`), Codex (`~/.codex/skills/agent-swarm-skill`), Antigravity (`~/.gemini/config/skills/agent-swarm-skill`), and Pi (`~/.pi/agent/skills/agent-swarm-skill`). When a mission starts, the lead frames a falsifiable done condition, enforces cross-vendor review (I7), locks and pins any held-out bundle with `asw start --held-out`, and picks one of four playbooks under `skills/agent-swarm-skill/playbooks/`:

| Playbook | File | Workflow |
| --- | --- | --- |
| Investigate | `skills/agent-swarm-skill/playbooks/investigate.md` | A read-only cartographer maps domains into a Wave 0 checklist. Read-only workers test independent slices with disconfirming checks. `asw verify` replays evidence, and a cross-vendor challenger tests the strongest claim. |
| Implement | `skills/agent-swarm-skill/playbooks/implement.md` | Pin the base and outside-worktree held-out bundle before spawning. Dispatch one coding wave with disjoint file ownership and isolated worktrees. Merge changes onto a clean base and run G3. |
| Arena | `skills/agent-swarm-skill/playbooks/arena.md` | Assign the same task to multiple vendors in separate worktrees. Strip vendor labels and send the anonymized candidates to an independent judge with a private rubric. Assemble the winning base and grafts, then run G3. |
| Interrogate | `skills/agent-swarm-skill/playbooks/interrogate.md` | Assign independent read-only adversaries whose provider family differs from the author. Require a runnable failing reproduction for every finding. Rerun each reproduction independently and drop unproven items. |

## Architecture

The `asw` package contains nine Python modules under `src/asw/`. Each module owns one part of the control plane.

```text title="Diagram 1. Control plane and agent CLI layout"
+----------------------------------------------------------------------------+
| LEAD (Herdr main pane via `agent-swarm`, or chat with `agent-swarm-skill`) |
| Frames the done condition, picks a playbook, and runs `asw` commands.      |
+-------------------------------------+--------------------------------------+
                                      |
                                      v
+----------------------------------------------------------------------------+
| `asw` CONTROL PLANE (src/asw/, 9 standard-library modules, 0 runtime deps) |
|  schema.py  Separates WorkerStatus from ClaimVerdict. Serializes JSON.     |
|  store.py   Writes SQLite WAL events on local disk. Folds mission state.   |
|  policy.py  Maps providers to CLIs. Resolves role models and tool guards.  |
|  herdr.py   Wraps `herdr-core` run, ls, wait, read, label, kill, and rm.   |
|  spawn.py   Commits SPAWNING before launch. Enforces budgets and timeouts. |
|  verify.py  Replays evidence without an LLM. Runs clean-base G3 and G1-G4. |
|  guard.py   Wraps untrusted worker text. Flags suspicious output patterns. |
|  resources.py Bundles default config, doctrine, and skill files.           |
|  cli.py     Provides the `asw` CLI, its dashboard, and `agent-swarm`.     |
+-----------+-----------------+-----------------+-----------------+----------+
            |                 |                 |                 |
            v                 v                 v                 v
     +------------+    +------------+    +------------+    +------------+
     | Claude Code|    |   Codex    |    |Antigravity |    |     Pi     |
     | anthropic  |    |   openai   |    |   google   |    |  deepseek  |
     | PreToolUse |    | OS sandbox |    | --sandbox  |    | tool_call  |
     +------------+    +------------+    +------------+    +------------+
```

## Provider routing and role models in `agentswarm.toml`

Each provider family runs on its native agent CLI by default. The `[harnesses]` table in `agentswarm.toml` can route any family through another supported CLI. Every role (`lead`, `scout`, `worker`, `challenger`, and `judge`) defines `[roles.<role>.models.<provider>]` entries so you can customize the model ID and reasoning effort per CLI.

| Provider family | Agent CLI | Default worker / scout models | Runtime guard |
| --- | --- | --- | --- |
| `anthropic` | `claude` | `claude-sonnet-5-5`, `claude-haiku-5-5` | `--allowedTools` and a fail-closed `PreToolUse` hook |
| `openai` | `codex` | `gpt-6.2-sol`, `gpt-6.1-terra` | macOS Seatbelt `--sandbox read-only` or `--sandbox workspace-write` |
| `google` | `agy` | `gemini-4-hydrogen-high`, `gemini-4-hydrogen-medium` | `--mode plan` for read-only, `--mode auto` or `--mode accept-edits` for writes, plus `--sandbox` and an ephemeral `--settings` file |
| `deepseek` | `pi` | `default` | Generated `pi.on("tool_call", ...)` extension |

## What `.squad/` stores

`.squad/` holds the local runtime files for active and completed missions. `.gitignore` excludes `.squad/` so mission artifacts stay out of git commits.

- `.squad/ledger.db` stores the append-only SQLite WAL event log. `asw` rejects network filesystems before it creates this file.
- `.squad/briefs/` stores markdown task briefs for workers.
- `.squad/results/` stores result JSON that `asw collect` captures from worker stdout and writes on the host. Workers do not write these files.
- `.squad/decisions.tsv` stores a tab-separated audit log of orchestration decisions.
- `.squad/resume.md` stores a short state summary so a lead can compact context or resume after a disconnect.
- `.squad/<mission_id>/` stores compiled CLI guards, worker logs, isolated temporary directories, and final mission outputs (`result.json`, `resume.md`, and `decisions.tsv`).

## Finish gates G1 through G4

`asw finish` checks four gates before it marks a mission `FINISHED`. If any gate fails, `asw finish` exits with code 1 and leaves the mission `ACTIVE`.

1. **G1 Liveness.** The ledger has zero `SPAWNING` or `RUNNING` worker rows, and zero mission process groups remain alive on the host.
2. **G2 Coverage.** Every checklist item in the mission plan is resolved. An `INCONCLUSIVE` claim fails this gate.
3. **G3 Integrity.** After G1 passes, `asw` copies the base tree into a clean directory, applies only the permitted `src/` changes from the head tree, overlays the pinned outside-worktree test bundle, and runs the test command. Any change to runner files such as `conftest.py`, `pyproject.toml`, `.pth` files, or symlinks fails this gate.
4. **G4 Evidence.** Every `VERIFIED` claim has an `asw verify` event with either base-versus-head replay evidence or a SHA-256 artifact hash and a pinned time window.

## The 11 invariants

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
├── agentswarm.toml      # Default session, worktree root, CLIs, and roles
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
│   └── two-minute-demo/ # Offline and live demo on a seeded rate limiter
├── src/asw/             # Nine standard-library control-plane modules
│   └── resources.py     # Bundled config, doctrine, and skill lookup
├── tests/               # 572 tests covering invariants I1 through I11
└── README.md            # Project documentation (render README.html locally via /to-html)
```
