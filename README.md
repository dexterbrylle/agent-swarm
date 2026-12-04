---
title: agent-swarm
eyebrow: MULTI-AGENT CONTROL PLANE
lead: A Python standard-library control plane (`asw`) and Herdr workspace launcher (`agent-swarm`) for Claude Code, Codex, Antigravity, and Pi. It stores mission state in SQLite WAL and checks four finish gates before a mission closes.
metrics: Modules=9, Runtime Dependencies=0, Invariants=11, Tests=646
---

# agent-swarm

`agent-swarm` runs parallel coding, investigation, arena, and code-review missions across four agent CLIs. Those CLIs are Claude Code, Codex, Antigravity, and Pi. The package installs two commands, `agent-swarm` and `asw`. It uses only the Python standard library and SQLite, and it runs no background daemons.

Herdr is optional for headless `asw` runs. `asw spawn` dispatches headless by default, so you need Herdr only for the `agent-swarm` workspace launcher and for `--dispatch herdr-core`.

## What `asw` is

`asw` is the command-line control plane for `agent-swarm`. It reads and writes a local SQLite WAL file at `.squad/ledger.db`. `asw` is not an LLM and it runs no background server. Every `asw` command performs one deterministic step and prints JSON.

The two installed commands have different jobs:

- Run `agent-swarm` when you want to start a new mission workspace in Herdr.
- Run `asw` when you want to inspect a mission, watch live progress, or drive the control plane directly.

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
asw install-skills
asw doctor
```

3. Start a two-pane Herdr workspace with a lead pane and a live `asw watch` pane.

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

### Option 2. Start from an existing chat

Open Claude Code, Codex, Antigravity, or Pi and ask for a multi-agent investigation, implementation, arena, or adversarial review. Because `asw install-skills` symlinks `agent-swarm-skill` into all four CLIs, your active chat becomes the lead. The lead selects one playbook and runs `asw` commands for you.

### Use in other projects

From the `agent-swarm` checkout, run `uv tool install --editable .` once to install `agent-swarm` and `asw` globally. Then run `asw install-skills` to link `agent-swarm-skill` into each agent CLI's skill directory.

Start the mission from your project directory. If your project has no `agentswarm.toml`, the commands use your user config and the default bundled in the package. Worker briefs use the bundled `src/asw/data/doctrine/worker.md`. The commands store mission state in `<project>/.squad/`.

## Configuration layering

Every command that reads config starts from the default bundled in the package (`src/asw/data/agentswarm.toml`) and deep-merges your files over it. From lowest to highest precedence:

1. The bundled default.
2. `$XDG_CONFIG_HOME/agent-swarm/agentswarm.toml`. `XDG_CONFIG_HOME` defaults to `~/.config`.
3. `./agentswarm.toml` in the current directory. Git ignores this file at the root of the `agent-swarm` checkout.

Tables merge key by key. Any other value, arrays included, replaces the lower one, so your file needs only the keys you change. `--config PATH` layers that one file on the bundled default and skips files 2 and 3.

## `asw doctor`

```bash
asw doctor [--config PATH]
```

`asw doctor` prints `{"ok", "checks": [{"name", "ok", "detail"}]}`.

| Check | Passes when | Fails the run |
| --- | --- | --- |
| `cli:claude`, `cli:codex`, `cli:agy`, `cli:pi` | The CLI is on `PATH`. | Only through `agent_clis` |
| `cli:herdr`, `cli:herdr-core` | The CLI is on `PATH`. | No |
| `agent_clis` | At least two of the four agent CLIs are found. | Yes |
| `sqlite_wal` | A WAL database can be created, written, and read under the current directory. | Yes |
| `config` | The layered config loads and validates. | Yes |
| `skills` | All four default skill directories link to the bundled skill. | No |

It exits 0 when `agent_clis`, `sqlite_wal`, and `config` pass, and 1 otherwise.

## `asw install-skills`

```bash
asw install-skills [--target DIR ...] [--dry-run]
```

It creates an `agent-swarm-skill` symlink to the bundled skill in each target directory. The default targets are `~/.claude/skills`, `~/.codex/skills`, `~/.gemini/config/skills`, and `~/.pi/agent/skills`. Running it again is safe, and it replaces a stale symlink. It never replaces a real file or directory: that target is reported as `blocked` and the command exits 1. `--dry-run` changes nothing.

Each entry in `links` has an `action` of `created`, `replaced`, `unchanged`, `blocked`, `would-create`, or `would-replace`. `make install-skills` runs the same command with the `asw` on your `PATH`, and `make uninstall-skills` removes only symlinks from the default targets.

The link points into the installed package. Run `asw install-skills` again if you move the checkout or reinstall to a new location.

## How `asw` is used

In normal use, the lead agent runs `asw` commands while you monitor `asw watch`. You can also run `asw` commands directly in a terminal or a script.

1. Create a local SQLite WAL ledger for the mission.

```bash
asw init --mission-id m-auth --objective "Fix token race" --done "Held-out G3 passes"
```

2. If the mission uses held-out tests, lock the test bundle outside the worker worktrees and pin it before you spawn the first worker. `asw` rejects a bundle pin after a worker spawns.

```bash
asw plan --mission-id m-auth \
	--pair anthropic:deepseek \
	--pair openai:google \
	--held-out-bundle /Volumes/Codex/worktrees/m-auth-heldout
```

3. Spawn a worker. `asw spawn` writes a `WORKER_SPAWNING` event to the ledger before it starts the worker process. Omit `--model` to resolve the model and effort from `[roles.<role>.models.<provider>]` in `agentswarm.toml`. Pass `--dispatch herdr-core` to launch the worker in a managed `herdr-core` terminal that cleans up when finished.

```bash
asw spawn --mission-id m-auth --role coder --role-profile worker --domain codebase_write \
	--provider openai --dispatch herdr-core --work-dir /Volumes/Codex/worktrees/m-auth-coder \
	--slice "Fix race in src/auth.py"
```

4. Wait for the worker process with wall-clock and silence timeouts. If a timeout expires, `asw wait` kills the worker process group.

```bash
asw wait --mission-id m-auth --role coder --wall-timeout 1800 --stall 300
```

5. Record the worker result file. `asw complete` validates the JSON schema and scans the text for prompt-injection anomalies.

```bash
asw complete --mission-id m-auth --role coder --result-file .squad/m-auth/results/coder.json
```

6. Replay the proof command on both the base tree and the head tree without calling an LLM.

```bash
asw verify --mission-id m-auth --role coder --claim-id c1 \
	--base-dir /path/to/base --head-dir /path/to/head --command "pytest -q tests/test_auth.py"
```

7. View live mission progress in a terminal pane.

```bash
asw watch --mission-id m-auth
```

8. Close the mission through gates G1 through G4.

```bash
asw finish --mission-id m-auth \
	--base-repo /path/to/base --head-repo /path/to/merged \
	--held-out-bundle /Volumes/Codex/worktrees/m-auth-heldout \
	--g3-cmd-json '["pytest", "-q"]'
```

## How this is measured

Measurement has two active layers today and one open gap.

- **Control-plane correctness and safety.** The test suite in `tests/` runs 646 tests (`uv run pytest -q`, about 30 seconds) that test all 11 invariants with adversarial reproductions. Those tests include 12 concurrent OS processes writing 16 KB payloads to SQLite WAL, a simulated crash between `WORKER_SPAWNING` and process launch, tampered `conftest.py` and `pyproject.toml` files, a clean `git merge` that breaks imports on the merged tree, an `echo PASS` tautology, a 360 KB regex backtracking payload, and full `herdr-core` terminal spawn, wait, G1, and cleanup paths.
- **Per-mission operational metrics.** The ledger records `spawns_used`, `tokens_used`, `cost_usd`, worker elapsed time, retry counts per role, and gate results for G1 through G4. `asw watch` displays these numbers live, and `asw finish` writes them to `result.json`.
- **What is not measured yet.** Live end-to-end LLM wall-clock speed and token-cost savings against a single-agent baseline have not been benchmarked yet. Any speedup estimates in `docs/agent-swarm-plan.md` are design targets, not measured production benchmarks.

## Doctrine, principles, and skills

`agent-swarm` separates short operator rules (`src/asw/data/doctrine/`) from workflow routing (`src/asw/data/skills/`). That keeps prompts small and consistent across all four agent CLIs.

### Worker doctrine (`src/asw/data/doctrine/worker.md`)

`src/asw/data/doctrine/worker.md` is a single-paragraph contract under 200 tokens. The lead places it on line 1 of every worker brief inside the byte-identical shared prefix. It sets six rules for every worker:

1. Stay inside the assigned files and domain.
2. Report `WorkerStatus` (`PASS`, `ISSUES`, or `BLOCKED`) separately from each `ClaimVerdict` (`VERIFIED`, `NOT_VERIFIED`, or `INCONCLUSIVE`).
3. Include runnable evidence for every verified claim.
4. Pin git revisions or absolute time windows so `asw verify` can replay the check.
5. Never run irreversible actions.
6. Write the JSON result to the assigned path and stop.

### Engineering principles (`src/asw/data/doctrine/principles.md`)

`src/asw/data/doctrine/principles.md` lists ten one-line operational triggers that guide leads and workers during a mission:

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

### Coding discipline (`src/asw/data/doctrine/karpathy.md`)

`src/asw/data/doctrine/karpathy.md` distills the Karpathy coding rules into four hard gates and five implementation rules:

1. Read existing code and callers before you edit a file.
2. Scope every change strictly to the requested task, with no opportunistic refactors.
3. Verify assumptions against real code, types, and configs instead of guessing.
4. Define concrete, verifiable success criteria before writing code.
5. Do not build abstractions for hypothetical future problems.

### `agent-swarm-skill` and playbooks (`src/asw/data/skills/`)

`src/asw/data/skills/agent-swarm-skill/SKILL.md` is the auto-invocable router installed across Claude Code (`~/.claude/skills/agent-swarm-skill`), Codex (`~/.codex/skills/agent-swarm-skill`), Antigravity (`~/.gemini/config/skills/agent-swarm-skill`), and Pi (`~/.pi/agent/skills/agent-swarm-skill`). When a mission starts, the lead frames a falsifiable done condition, enforces cross-vendor review (I7), pins any held-out bundle with `asw plan --held-out-bundle`, and picks one of four playbooks under its own `playbooks/` directory:

| Playbook | File | Workflow |
| --- | --- | --- |
| Investigate | `playbooks/investigate.md` | A read-only cartographer maps domains into a Wave 0 checklist. Read-only workers test independent slices with disconfirming checks. `asw verify` replays evidence, and a cross-vendor challenger tests the strongest claim. |
| Implement | `playbooks/implement.md` | Pin the base and outside-worktree held-out bundle before spawning. Dispatch one coding wave with disjoint file ownership and isolated worktrees. Merge changes onto a clean base and run G3. |
| Arena | `playbooks/arena.md` | Assign the same task to multiple vendors in separate worktrees. Strip vendor labels and send the anonymized candidates to an independent judge with a private rubric. Assemble the winning base and grafts, then run G3. |
| Interrogate | `playbooks/interrogate.md` | Assign independent read-only adversaries whose provider family differs from the author. Require a runnable failing reproduction for every finding. Rerun each reproduction independently and drop unproven items. |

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
|  cli.py     Provides the `asw` CLI, `asw watch`, and `agent-swarm`.        |
|  doctor.py  Runs `asw doctor` checks and links the skill.                  |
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

Each model family runs on its own agent CLI. Every role (`lead`, `scout`, `worker`, `challenger`, and `judge`) defines `[roles.<role>.models.<provider>]` entries so you can customize the model ID and reasoning effort per CLI.

| Provider family | Agent CLI | Bundled default models | Runtime guard |
| --- | --- | --- | --- |
| `anthropic` | `claude` | `opus` (lead, challenger, judge), `sonnet` (worker), `haiku` (scout) | `--allowedTools` and a fail-closed `PreToolUse` hook |
| `openai` | `codex` | `default` | macOS Seatbelt `--sandbox read-only` or `--sandbox workspace-write` |
| `google` | `agy` | `default` | `--sandbox` and an ephemeral `--settings` file |
| `deepseek` | `pi` | `default` | Generated `pi.on("tool_call", ...)` extension |

A model of `default` omits `--model`, so that CLI uses its own configured model.

## What `.squad/` stores

`.squad/` holds the local runtime files for active and completed missions. `.gitignore` excludes `.squad/` so mission artifacts stay out of git commits.

- `.squad/ledger.db` stores the append-only SQLite WAL event log. `asw` rejects network filesystems before it creates this file.
- `.squad/briefs/` stores markdown task briefs for workers.
- `.squad/results/` stores structured JSON reports that workers write when they finish.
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
├── agentswarm.toml      # Optional local override, ignored by git
├── src/asw/             # Nine standard-library control-plane modules
│   └── data/            # Package data, read through importlib.resources
│       ├── agentswarm.toml  # Bundled default config
│       ├── doctrine/        # worker.md, karpathy.md, principles.md
│       └── skills/agent-swarm-skill/  # SKILL.md and playbooks/
├── tests/               # 646 tests covering invariants I1 through I11
├── docs/                # Architecture spec and Herdr guide
└── README.md            # Project documentation (render README.html locally via /to-html)
```
