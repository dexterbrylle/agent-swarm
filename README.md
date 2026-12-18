[![CI](https://github.com/dexterbrylle/agent-swarm/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/dexterbrylle/agent-swarm/actions/workflows/ci.yml)

---
title: agent-swarm
eyebrow: MULTI-AGENT CONTROL PLANE
lead: A Python standard-library control plane (`asw`) and Herdr workspace launcher (`agent-swarm`) for Claude Code, Codex, Antigravity, and Pi. It stores mission state in SQLite WAL and checks four finish gates before a mission closes.
metrics: Modules=16, Runtime Dependencies=0, Invariants=11, Tests=2,084
---

# agent-swarm

`agent-swarm` runs parallel coding, investigation, arena, and code-review missions across four agent CLIs: Claude Code, Codex, Antigravity, and Pi. The package installs two commands, `agent-swarm` and `asw`. It uses only the Python standard library and SQLite, and it runs no background daemons.

Herdr is optional. Headless `asw` runs need only Python and at least one agent CLI. You need Herdr only for the two-pane `agent-swarm` workspace or for `--dispatch herdr-core`.

## What `asw` and `agent-swarm` do

`asw` is the deterministic command-line control plane. It reads and writes an append-only SQLite WAL ledger at `.agent-swarm/ledger.db`. Every `asw` command performs one step and prints JSON.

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

`asw doctor` checks seven things:

- Which of `claude`, `codex`, `agy`, `pi`, `herdr`, and `herdr-core` are on `PATH`.
- Whether `.agent-swarm/` sits on a local filesystem that supports SQLite WAL.
- Whether `agentswarm.toml` parses cleanly and `worktree_root` expands to an absolute path.
- Whether `[harnesses]` and `[roles.*]` entries in `agentswarm.toml` have valid provider names, CLI names, models, and effort strings.
- Whether `agent-swarm-skill` is linked into each agent CLI.
- Whether at least two agent CLIs are available (`two_cli_ready`), which cross-vendor review requires.
- Whether anyone but you can read the ledger directory, or a legacy `.squad` beside it. The check only reports. `asw doctor --fix-permissions` removes group and other access when you ask for it, and only from entries that belong to a ledger it recognizes: the directory must hold a real asw `ledger.db` (a directory without one is refused, even one named `.agent-swarm` that holds only a `current` file), and a home directory, a repository, a symlink, or anything it cannot identify is refused before any change. Links and special files inside are left alone and reported; if any stays exposed, the command says the fix is incomplete and exits `1`. ACLs are not examined. Running it again changes nothing.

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

After you run `uv tool install --editable .` and `asw install-skills` once from this checkout, you can run `agent-swarm` and `asw` in any git repository. If a project has no `agentswarm.toml`, `asw` uses the default `agentswarm.toml` and `doctrine/worker.md` bundled in `src/asw/resources.py`. Mission state is stored in `<project>/.agent-swarm/`.

## Drive a mission with `asw`

`asw` provides twelve commands: `start`, `spawn`, `collect`, `verify`, `resolve`, `finish`, `status`, `decide`, `reap`, `doctor`, `audit`, and `install-skills`.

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

1. `asw start` creates `.agent-swarm/`, records the mission slug (`fix-token-race`) in `.agent-swarm/current`, creates a detached base worktree under `[runtime].worktree_root`, copies `tests/test_auth.py` into a read-only bundle outside worker worktrees, pins its SHA-256 manifest hash before any worker spawns, and saves the held-out G3 test command. Later commands read these defaults from the ledger.
2. `asw spawn ... --write` creates a git worktree on branch `fix-token-race/coder` from the base commit, resolves model and effort from `agentswarm.toml`, appends remaining budget and deadline limits to the worker brief, and launches the worker. Pass `--dispatch herdr-core` to run the worker inside a managed `herdr-core` terminal.
3. `asw collect` waits for the worker under wall-clock and no-output stall timeouts. When the process exits, it reads the WorkerResult JSON from the sanitized output, validates the schema, scans for prompt-injection anomalies, and writes the result on the host. A timeout, stall, or invalid result records a worker failure and exits `1`.
4. `asw verify` replays the claim command on both the base worktree and the worker worktree without calling an LLM. The claim passes only when the command fails on base and passes on head. A verified claim resolves the matching checklist row. The verdict is recorded only if the claim, its worker and its launch are unchanged since the replay began; a batch is recorded whole or not at all.
5. You or the lead merge the worker branch into the integration tree.
6. `asw finish` runs gates G1 through G4. When every gate passes, it writes `result.json`, removes the worktrees that `asw` created while keeping branches and the locked bundle (a worktree with uncommitted, untracked or ignored files is kept and named in `prune_skipped`), and clears `.agent-swarm/current`.

**Command safety.** Both `asw verify` replay commands and G3 tests run on the host without a sandbox, as you, with your files readable. Review each command and the code it invokes before running it. Treat commands suggested by workers as untrusted. A command that contains a credential is refused before it is stored or run, whether given now or recorded by an earlier version; refer to an environment variable instead.

Common operational commands:

```bash
asw start --amend --check write-docs --max-usd 5   # replace the checklist rows, tighten budgets
asw resolve write-docs --why "README updated" --evidence "commit abc123"   # a manual row needs a reason
asw collect coder --no-block
asw status
asw status --events
asw status --watch
asw reap --role coder
asw reap --abort
```

Retrying `asw collect ROLE --result-file FILE` with the same result or `asw collect ROLE --fail REASON` with the same reason records no duplicate event or charge if the host observes identical token usage and cost. This holds until that role changes state or verification records a verdict for one of its claims. A changed result supersedes the previous result, and replaces that role's whole set of claims: a claim the new result omits is gone, and every claim it contains must be verified again.

These commands can be repeated after an interruption, and run at the same time from several terminals:

- `asw start` publishes the held-out bundle in one step and takes back only what it created itself. It never overwrites or removes an existing bundle or worktree; if an earlier `start` was killed before it was recorded, it names the path to remove. A bundle path or mission worktree directory that is a symlink is refused.
- `asw start --amend --check` keeps the resolution of every row that is unchanged. A changed row, or one removed and added again, opens again.
- `asw collect`, `asw reap`, and `asw reap --abort` record one event per launch. They skip terminals that are already gone, retry a cleanup that failed, and leave alone any terminal that does not carry the launch's own labels. A plain collect reports a failed terminal cleanup as `herdr_cleanup.error`; the recorded result stands. `collect --result-file` and `collect --fail` return `ok: false` and a nonzero exit when a process or terminal could not be ended; repeat them to finish.
- `asw finish` records one finish event however many callers race. If the ledger changes while the gates run, it records nothing and asks you to run it again. If writing `result.json`, `resume.md`, or `decisions.tsv` fails after the commit, `asw status --write-resume` rebuilds them from the ledger.

`asw status --watch` opens the ledger read-only. It reuses the mission state while the event history is unchanged and refreshes elapsed time and process liveness on every tick.

`--squad-dir` and `--mission-id` work on every command. When you omit them, `asw` finds the nearest `.agent-swarm/` at or above the current working directory and reads the mission id from `.agent-swarm/current`.

## Provider routing and model enforcement in `agentswarm.toml`

Every role (`lead`, `scout`, `worker`, `challenger`, and `judge`) sets a default provider and one effort under `[roles.<role>]`, and one pinned model per provider under `[roles.<role>.models.<provider>]`. A provider table may also set its own `effort`. The shipped file gives every role except scout each vendor's strongest model, gives scouts the fast one, and pins every model so a spawn resolves the same way on every machine.

| Provider family | Agent CLI | Strongest and fast models | Runtime guard |
| --- | --- | --- | --- |
| `anthropic` | `claude` | `claude-opus-5-5`, `claude-sonnet-5-5` | `--allowedTools`, `--permission-mode dontAsk`, and a fail-closed `PreToolUse` hook |
| `openai` | `codex` | `gpt-6.2-sol`, `gpt-6.1-terra` | macOS Seatbelt `--sandbox read-only` or `--sandbox workspace-write` |
| `google` | `agy` | `gemini-4-neon-high`, `gemini-4-hydrogen-medium` | `--mode plan` for read-only, `--mode auto` or `--mode accept-edits` for writes, `--sandbox`, and an ephemeral `--settings` file |
| `pi` | `pi` (Pi CLI, DeepSeek) | `deepseek/deepseek-v4-pro`, `deepseek/deepseek-flash` | Generated `pi.on("tool_call", ...)` extension |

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

The `asw` package contains sixteen Python modules under `src/asw/` with zero runtime dependencies.

```text title="Diagram 1. Control plane and agent CLI layout"
+----------------------------------------------------------------------------+
| LEAD (Herdr main pane via `agent-swarm`, or chat with `agent-swarm-skill`) |
| Frames the done condition, picks a playbook, and runs `asw` commands.      |
+-------------------------------------+--------------------------------------+
                                      |
                                      v
+----------------------------------------------------------------------------+
| `asw` CONTROL PLANE (src/asw/, standard library only, 0 runtime deps)      |
|  schema.py    Separates WorkerStatus from ClaimVerdict. Serializes JSON.   |
|  store.py     Writes SQLite WAL events on local disk. Folds mission state. |
|  policy.py    Maps providers to CLIs. Resolves role models and guards.     |
|  herdr.py     Wraps `herdr-core` run, ls, wait, read, label, kill, and rm. |
|  spawn.py     Commits SPAWNING before launch. Enforces budgets and limits. |
|  verify.py    Replays evidence without an LLM. Runs clean-base G3 and G1-4.|
|  evidence.py  The one set of rules for claims, shared by gates and audit.  |
|  guard.py     Wraps untrusted worker text. Flags suspicious output.        |
|  redact.py    The one credential detector, used wherever text is kept.     |
|  logfilter.py Runs between a worker and its log. Sanitizes the stream.     |
|  ownership.py Publishes bundles in one step. Rolls back only its own work. |
|  projections.py  Rebuilds result.json and resume.md from committed events. |
|  fsutil.py    Owner-only files. Permission scan and repair.                |
|  audit.py     Read-only report over every mission in a ledger.             |
|  resources.py Bundles default config, doctrine, and skill files.           |
|  cli.py       Provides `asw`, the live status dashboard, and `agent-swarm`.|
+-----------+-----------------+-----------------+-----------------+----------+
            |                 |                 |                 |
            v                 v                 v                 v
     +------------+    +------------+    +------------+    +------------+
     | Claude Code|    |   Codex    |    |Antigravity |    |     Pi     |
     | anthropic  |    |   openai   |    |   google   |    |     pi     |
     | PreToolUse |    | OS sandbox |    | --sandbox  |    | tool_call  |
     +------------+    +------------+    +------------+    +------------+
```

## Finish gates G1 through G4

`asw finish` checks four gates before marking a mission `FINISHED`. If any gate fails, `asw finish` exits `1` and leaves the mission `ACTIVE`.

1. **G1 Liveness.** Zero `SPAWNING` or `RUNNING` worker rows exist in the ledger, and zero mission process groups remain alive on the host.
2. **G2 Coverage.** Every required checklist item in the mission plan is resolved, and zero claims remain `INCONCLUSIVE`.
3. **G3 Integrity.** After G1 passes, `asw` copies the base tree into a clean directory, applies only the permitted paths from `--allowed-prefix` (directory prefixes such as `src/` or exact file paths), overlays the pinned outside-worktree test bundle, and runs the held-out test command. Copied files are checked against the listed base and head, and the run is refused if either tree changes while it is prepared. Any change to runner files such as `conftest.py`, `pyproject.toml`, `.pth` files, or symlinks fails G3.
4. **G4 Evidence.** Every `VERIFIED` claim has an `asw verify` event with either base-versus-head replay evidence or a SHA-256 artifact hash and a pinned time window. The latest verification decides: a later failed or invalid one withdraws an earlier success.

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

## Environment, evidence and audit

- **Environment.** A headless worker gets an allowlist, not your shell: `PATH`, `HOME`, locale, temporary-directory and toolchain names, plus only the credentials of its own harness (for example `ANTHROPIC_API_KEY` for `claude`, `OPENAI_API_KEY` for `codex`). Logins stored under `HOME` keep working. Replay and G3 runs get the same base names with no credentials. Add project variables by name in `agentswarm.toml`: `[env] passthrough = ["MY_VAR"]` for every child, `[env.harness] codex = ["MY_VAR"]` for one CLI. `NAME=VALUE` entries are rejected, and no environment value is ever written to the ledger. A sensitive name (a token, password, key, `DATABASE_URL`, or another vendor's credential) is rejected in the global `passthrough`; give it to one CLI under `[env.harness]` if that CLI needs it. A `herdr-core` terminal starts with the terminal's own environment, so `asw` first runs its own filter there, which keeps only the same allowlisted variables; only names, never values, appear on the command line. Claude receives AWS or Google cloud credentials only when `CLAUDE_CODE_USE_BEDROCK` or `CLAUDE_CODE_USE_VERTEX` is set.
- **What the environment does not limit.** `HOME` is passed through so that CLI logins keep working. A worker, a replayed command, and a G3 test can therefore read what you can read under it: `~/.netrc`, SSH keys, cloud profiles, other CLIs' logins. The allowlist limits variables, not files. Use a separate account or a container if that matters.
- **Credentials in text.** Worker output passes through a filter process before it reaches a log, so the raw stream is never written to disk, and filtering continues after the `asw spawn` that started it has exited. Briefs, results, events, reports, and command output go through the same detector. It finds the values of sensitive variables in your environment, private keys, common vendor token formats, authorization headers, passwords in URLs, and assignments to known credential names. It cannot recognize a secret that has no known form and is not in your environment, or one a worker encodes or splits on purpose. Rows recorded by earlier versions are not rewritten. A role, claim id or checklist id that looks like a credential is refused, not redacted, because two redacted names could not be told apart.
- **Codex and Herdr.** `codex -o` writes to a pipe in a private directory, and only the sanitized copy is kept. If Codex replaces the pipe with a file and the filter is then killed, that raw file stays in the owner-only directory until `asw collect` or `asw reap` deletes it unread. A `herdr-core` terminal keeps its screen in Herdr's memory; `asw` saves only a sanitized copy.
- **Spend.** Each launch counts once: a failure and a completion of the same launch are the same spend, and the larger figure stands. Budgets, `asw status`, and `asw audit` use this one rule. The ledger keeps every raw event.
- **Checklist rows.** `asw resolve ITEM --why REASON [--evidence NOTE]` records why a row is done. Both are text only and are never run.
- **Coverage.** `asw status` and `asw finish` report `evidence_coverage`: claims a worker reported as VERIFIED are *self-reported* until a replay or artifact check you ran verifies them after the worker's last completion. An artifact check counts only with a command that was not redacted, a SHA-256 that matches, and a time window with explicit offsets.
- **`asw audit`.** A read-only, deterministic report over every mission in a ledger, including old ones: self-reported versus independently verified claims, inconclusive and not-verified claims with next steps, manual resolutions without a reason, missions with no finish event (`ACTIVE`, `STALE`, `ABANDONED`), and raw versus effective spend. It finds the ledger from the file system alone, reads a private copy of the database, starts no process, and changes nothing in the ledger directory. It prints only counts, timestamps, and pseudonyms. Identifiers are pseudonymized with a deterministic report-scoped HMAC key by default, so repeated reports of the same ledger match; `--random-key` uses a fresh random HMAC key for that report, so two reports do not share identifiers. A damaged event is counted and left out without affecting other missions; `ok` is then `false`, because the figures cover only part of the ledger. `--as-of` fixes the clock for repeatable output; `--fail-on-findings` exits `1` when anything is found, damage included. It never marks a historical claim verified.

## Known limits

- A worker can read files under `HOME` and, on macOS, the environment of your other processes (`ps -E`), including a waiting `asw collect`.
- Replay and G3 run without a sandbox. Their raw output sits in unlinked temporary files until the command ends.
- A worker child that starts its own session escapes reap and G1.
- If `asw` cannot tell whether a live process group is the one it started, it does not signal it. Reap, respawn and finish then stop with an error until you end that group yourself.
- In terminal mode, the Codex output file is checked only against known patterns and the worker environment's own secrets, not against other secrets in your shell.
- A `herdr-core` terminal address can be reused by a new terminal; `asw` rechecks the launch labels immediately before every kill and rm, but an address reused between that check and the command can still signal the replacement.
- Weak secret values (short lowercase words, common defaults) are redacted only where they are assigned to a credential name or sit in a URL.
- An unfinished JSON line over about 4 MiB is withheld from the log whole, so a result that large is lost.
- `asw verify` records the commit it replayed. It does not capture uncommitted changes in that checkout.
- `asw status` needs write access to the ledger directory. Use `asw audit` for a read-only ledger.
- A claim-linked checklist row can be resolved by hand with a reason, and a verified claim with that id from any role resolves it, unless the row names a role.
- A failed relaunch keeps the earlier verification.
- A nonzero worker exit code is ignored if its result parses.
- `asw doctor --fix-permissions` ignores ACLs and cannot detect bind mounts on the same filesystem. It reports incomplete if it meets a hard-linked file, such as those old workers left in `tmp/`.

## What `.agent-swarm/` stores

`.agent-swarm/` holds local runtime state for active and completed missions and is excluded by `.gitignore`. It is created at the top of the repository where you ran `asw` or `agent-swarm` (or beside it when there is no repository), whichever subdirectory you ran from. New directories are `0700` and new files `0600`; existing ledgers keep their modes until you run `asw doctor --fix-permissions`.

- `.agent-swarm/ledger.db` stores the append-only SQLite WAL event log. `asw` refuses to create it on a network filesystem.
- `.agent-swarm/current` stores the active mission id so you do not have to repeat `--mission-id`.
- `.agent-swarm/<mission_id>/briefs/` stores markdown task briefs for workers.
- `.agent-swarm/<mission_id>/results/` stores validated WorkerResult JSON written on the host by `asw collect`.
- `.agent-swarm/<mission_id>/guards/` and `.agent-swarm/<mission_id>/logs/` store compiled CLI guards and sanitized worker output. For compact Pi streams, collection skips progress snapshots and reads completed assistant messages for the result and usage. Older and wrapped output still uses the general decoder.
- `.agent-swarm/<mission_id>/result.json`, `resume.md`, and `decisions.tsv` store the final mission summary, handoff snapshot, and decision log.

## Verification and benchmarks

Measurement runs at three layers:

- **Control-plane test suite.** `uv run pytest -q` runs 2,084 tests across `tests/` (count them with `uv run pytest --collect-only -q`). The suite covers all 11 invariants, concurrent SQLite WAL writes from 12 OS processes, crash recovery between `WORKER_SPAWNING` and launch, tampered runner files, clean merges that break imports, tautology rejection, regex backtracking payloads, `herdr-core` terminal lifecycles, and end-to-end model and effort enforcement.
- **Per-mission operational metrics.** The ledger records `spawns_used`, `tokens_used`, `cost_usd`, elapsed time, retry counts per role, effective `model` and `effort`, and gate results for G1 through G4. `asw status --watch` displays these live, and `asw finish` writes them to `result.json`.
- **Demo and evaluation suite.** `examples/two-minute-demo/run_demo.sh` runs a seeded rate-limiter mission in offline (`--fast`) or real-CLI (`--live`) mode. `examples/eval/run_eval.py` runs six benchmark tasks (`env-config`, `interval-merge`, `inventory-report`, `lru-cache`, `rate-limiter`, and `retry-policy`) against configurable prompt and domain variants.

Measured baseline on `examples/two-minute-demo/run_demo.sh` (2026-12-06):

- Single agent (`claude-sonnet-5-5`): 15.6 s wall clock, 143,358 tokens, $0.1224, 4 of 4 held-out tests passed. No cross-vendor review, no tamper-isolated G3, and no ledger audit trail.
- `agent-swarm` live (`claude-sonnet-5-5` coder and `pi` DeepSeek read-only challenger): 68.3 s wall clock, 249,036 tokens ($0.1437 coder and $0.0161 challenger, $0.1598 total), 4 of 4 held-out tests passed, and G1 through G4 passed with `asw finish` exit `0`.

### Benchmark batch verification

Run the offline benchmark from the repository root to measure `asw verify --claim` with pinned artifacts, including hash checks and ledger writes. Each sample uses a fresh ledger. Setup time is excluded.

```bash
PYTHONPATH=src python examples/benchmark_verify.py --claims 512 --subprocess
```

`--subprocess` includes a fresh Python interpreter and CLI startup for each sample. Omit it to time verification in the existing process. To compare revisions, rerun the same script with `PYTHONPATH=/path/to/original/src` and compare median times using the same interpreter and flags.

### Benchmark the rest of the control plane

```bash
PYTHONPATH=src python examples/benchmark_control_plane.py --samples 9
```

It times ledger folding, the audit, an idle watch, reading and sanitizing a 22 MiB Pi log, concurrent collect retries, and concurrent finishes, on synthetic data. To compare revisions, point `PYTHONPATH` at the other source tree and alternate the runs. These are control-plane times; they say nothing about how long a mission takes.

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
│   ├── benchmark_verify.py # Offline batch verification benchmark
│   ├── benchmark_control_plane.py # Fold, audit, watch, log, and concurrency benchmarks
│   ├── two-minute-demo/ # Offline and live demo on a seeded rate limiter
│   └── eval/            # Six-task benchmark runner and prompt variants
├── site/                # Static landing page for Cloudflare Pages
├── src/asw/             # Sixteen standard-library control-plane modules
│   └── resources.py     # Bundled config, doctrine, and skill lookup
├── tests/               # 2,084 tests covering invariants I1 through I11
└── README.md            # Project documentation
```
