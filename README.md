<p align="center">
  <a href="https://agent-swarm.dexterbrylle.com/"><img src="site/share.png" alt="agent-swarm: One repo. Multiple agents." width="100%"></a>
</p>

# <img src="site/scout.svg" width="32" height="32" alt=""> agent-swarm

Run parallel coding, investigation, arena, and review missions across Claude Code, Codex, Antigravity, and Pi, and finish only when four gates pass.

[![CI](https://github.com/dexterbrylle/agent-swarm/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/dexterbrylle/agent-swarm/actions/workflows/ci.yml)

`agent-swarm` runs parallel coding, investigation, arena, and code-review missions across four agent CLIs: Claude Code, Codex, Antigravity, and Pi. The package installs two commands, `agent-swarm` and `asw`. It uses only the Python standard library and SQLite, with no daemons except the optional loopback web dashboard started on `asw start` (which stops when idle).

- **Two commands.** `asw` drives a mission one step at a time and prints JSON. `agent-swarm` starts a lead agent in your terminal and prints the `asw watch` command for a live dashboard. In a terminal the dashboard is an animated TUI; `asw watch --no-render-tui` gives plain text.
- **Zero runtime dependencies.** Python standard library and an append-only SQLite WAL ledger at `.agent-swarm/ledger.db`. No daemons besides the idle-stopping web dashboard.
- **Herdr is optional.** Headless runs need Python and at least one agent CLI.

Website: [agent-swarm.dexterbrylle.com](https://agent-swarm.dexterbrylle.com/). Release notes: [GitHub releases](https://github.com/dexterbrylle/agent-swarm/releases).

## Install

Install with Homebrew:

```bash
brew install dexterbrylle/tap/agent-swarm
```

Or install with [uv](https://docs.astral.sh/uv/getting-started/installation/). uv installs Python 3.13 for you if it is missing. This command installs the current main branch, not a release:

```bash
uv tool install git+https://github.com/dexterbrylle/agent-swarm
```

Then link the skill and check your setup:

```bash
asw install-skills
asw doctor
```

Upgrade the Homebrew install with `brew upgrade agent-swarm`. Upgrade the uv install with `uv tool upgrade agent-swarm`. For a source checkout, see [CONTRIBUTING.md](CONTRIBUTING.md).

`asw doctor` reports which CLIs (`claude`, `codex`, `agy`, `pi`, `herdr`, `herdr-core`) are on `PATH`, whether `.agent-swarm/` supports SQLite WAL, whether `agentswarm.toml` and its roles are valid, whether skills are linked, whether two CLIs are available for cross-vendor review, and whether the ledger directory is readable by others. It exits `0` when the filesystem, config, and at least one CLI check pass.

`asw doctor --fix-permissions` removes group and other access, but only where the directory must hold a real asw `ledger.db`: a directory without one is refused, as are home directories, repositories, and symlinks. It ignores ACLs.

`asw install-skills` replaces existing symlinks and never overwrites a real directory. Use `--dry-run`, `--targets claude,codex`, or `--home <dir>` as needed.

Once installed, `asw` and `agent-swarm` work in any git repository. Without a local `agentswarm.toml`, the bundled defaults apply. State lives in `<project>/.agent-swarm/`.

## Start a mission

Pick one:

- **Start a mission:** `agent-swarm "fix auth race in api"`. Add `--lead codex` to pick the lead CLI, or `--dry-run` to print the plan.
- **Existing chat:** ask Claude Code, Codex, Antigravity, or Pi for a multi-agent investigation, implementation, arena, or review. With the skill linked, your session becomes the lead and runs `asw` for you.
- **Directly with `asw`:**

```bash
asw start "Fix token race" --done "Held-out G3 passes" --check repro \
	--held-out tests/test_auth.py --test "pytest -q"
asw spawn coder "Fix race in src/auth.py" --write --provider openai
asw collect coder
asw verify coder repro "pytest -q tests/test_auth.py"
git merge --no-edit fix-token-race/coder
asw finish
```

1. `start` creates the mission, a detached base worktree, and a read-only held-out test bundle outside every worker worktree, with its SHA-256 pinned before any worker spawns.
2. `spawn --write` creates branch `fix-token-race/coder` in its own worktree, resolves model and effort from `agentswarm.toml`, and launches the worker. `--dispatch herdr-core` runs it in a Herdr terminal.
3. `collect` waits with wall-clock and stall timeouts, then validates and sanitizes the worker's result.
4. `verify` replays the claim on base and head with no LLM. It passes only if the command fails on base and passes on head. When the head changed test files, it also runs the head's tests on base's code: if they pass there too, they prove nothing and the claim is rejected. A contrast that shows little (the tests could not run there, the command does not pass on a clean copy of the head either, or the head changed only tests) is accepted as weak, and `finish` warns.
5. You or the lead merge the branch.
6. `finish` runs gates G1 through G4, writes `result.json`, and removes the worktrees `asw` created. Worktrees with uncommitted files are kept.

> **Safety.** Replay commands and G3 tests run on the host as you, with no sandbox. Review them first and treat worker-suggested commands as untrusted. Commands containing credentials are refused; use environment variables.

## Start and watch swarms in your browser

Run `asw watch --web` in the project you want to work on. From this checkout, use `uv run asw watch --web`. Open the private URL printed in the terminal (the token is read from the URL hash, kept in `sessionStorage`, and stripped from the address bar). Anyone with the URL and access to this loopback server can read mission output, launch workers, and run replay commands using your accounts. Keep it private and only run the server in trusted projects.

A successful `asw start` (not `--amend`) automatically ensures a detached dashboard is running for the project, opens its URL in your browser, and includes `"dashboard": {"url": ..., "started": true|false}` in its JSON output (or `{"error": ...}` if starting or opening fails). Only one dashboard runs per project: its PID, start time, and URL are kept in a `0600` file in the ledger folder, and a hand-run `asw watch --web` prints the existing URL instead of starting a second server. The automatic dashboard stops by itself after 30 minutes with no active mission activity/running workers and no HTTP requests; a dashboard started by hand never stops itself. Disable automatic start with `--no-dashboard`, `ASW_NO_DASHBOARD=1`, or `[runtime] open_dashboard = false` in `agentswarm.toml`. When `CI` or `SSH_CONNECTION` is set, the dashboard still starts but no browser is opened; when `CI` is set, `asw start` omits the `#` token fragment from the URL in its JSON output.

![Worker timeline and activity during an offline test run](site/web-dashboard.png)

Choose **New swarm** to start either an **Autonomous lead** or a **Custom wave**. Both modes accept a done predicate, optional test command, held-out paths, and spend/spawn/token/wave/wall-clock budgets. Autonomous lead launches a headless lead CLI with an explicit tool allowlist (currently `claude` and `pi`; unavailable CLIs are disabled with a reason). The lead handles one round of work: it may run `spawn`, `collect`, `status`, `decide`, `resolve`, and `reap --role` for that mission only, and may not start, amend, merge, verify, finish, abort, or write a summary page, nor pass `--command-json`, `--allow-provider-env`, `--config`, `--work-dir`, or another `--squad-dir`. It ends its turn once only user approvals remain. A hook (Claude) or extension (Pi) enforces that command filter to limit mistakes; it is not a sandbox. Custom wave lets you assign 1 to 20 workers with per-worker edit access in separate Git worktrees (disabled with a reason when write access is not configured). Normal provider charges apply. A cost a CLI did not report is stored as null and shown as not reported, never $0; `asw status` and a worker brief's Limits block name workers whose cost is unreported because `max_usd` does not cover them. Once the autonomous lead stops, its usage from the lead log is added to the dashboard totals.

The cockpit tracks waiting reviews, average work time, average review wait, and spend against budget on the **Tasks** view. **Where each task waits** plots agent work and human review wait on a shared timeline across collapsible **Review**, **In progress**, **To do**, and **Done** lanes, with a **Board** switch and sidebar views for **Tasks**, **Agents**, **Codebase** (branch status and diffs), **Gates**, and mission history. Each worker row shows its 8-bit character, current step, last activity, tokens, and cost ("not reported" when null). Search filters **Tasks**, **Agents**, and **Codebase** and hides on **Gates**.

Click any worker name or character anywhere in the dashboard (Timeline, Board, Agents, Codebase, right rail, or Activity feed) to open the **worker view**: a non-modal inspector on desktop and a full-height page with a sticky **Back** bar on phones (closed by the browser Back button). It shows the worker's 64 px character and state line, role/CLI/model/effort, current step (or how and when it ended), work/wait/tokens/cost metrics, recent steps with expandable details, full task text, changed files linked to the diff drawer, claims, result summary and artifacts, raw log with pause/resume behind a disclosure, and the stop control. It polls `/api/worker` while open and stops after one final read once the worker finishes. Watch requests enforce a deadline and mark the view **Stale** (disabling mission-changing controls) if updates stall or fail.

Expand any review row to inspect what the worker did, review its claims and replay status, inspect the committed diff in the diff drawer, edit the replay commands **Approve** will run (which run unsandboxed on this computer), and either **Approve** (replay, merge, resolve, and record approval) or **Request changes** to spawn a follow-up revision. You can also resolve checklist items, reap workers, stop the lead, abort the mission, or run **Finish mission** directly from the cockpit. Closing the tab or stopping the server with Ctrl+C leaves launched workers and collectors running.

For source checkouts, the browser app lives in `web/` and compiles into `src/asw/data/web/`. Run `make web-test` to typecheck and run Vitest, and `make web-build` to rebuild the committed assets.

## Watch a mission

Run `asw watch` in a terminal. The dashboard shows the objective, next action, gates, worker states and recent events. The **>** marks the worker whose output appears below the table. A gate shown as `BLOCK` in amber is still open while workers run; in red it needs your attention.

| Key | Action |
| --- | --- |
| ↑ / ↓ or k / j | Select a worker. In the expanded log, scroll through recent output. |
| Enter | Expand the selected log or return to the overview. |
| Tab | Switch to the next worker in either view. |
| g | Follow the latest output again in the expanded log. |
| Space | Pause or resume log updates and animation. Mission status keeps updating. |
| e / m / a | Toggle events, pin the mission, or switch to ASCII icons. |
| q | Leave the dashboard. Workers keep running. |

The overview extracts messages and commands from common JSON events. Expand the log to read the sanitized records. Watch reads up to 500 nonempty lines from the latest 32 KiB of the selected launch every second by default. Use `asw watch --interval 2` to refresh every two seconds. Output appears as the worker writes it.

Use `NO_COLOR=1 ASW_NO_ANIM=1 asw watch` for a static, color-free layout or `asw watch --once` for a plain text snapshot.

## Commands

`asw` has fifteen commands: `start`, `spawn`, `collect`, `verify`, `resolve`, `supersede`, `finish`, `status`, `watch`, `decide`, `reap`, `doctor`, `audit`, `install-skills`, and `move-ledger`.

```bash
asw start --amend --check write-docs --max-usd 5   # add checklist rows (same id: update), tighten budgets
asw start --amend --replace-checklist --check docs  # replace the whole checklist
asw resolve write-docs --why "README updated" --evidence "commit abc123"   # a manual row needs a reason
asw supersede coder --by coder-r2 --why "revision approved"   # retire replaced worker claims from G2/G4
asw collect coder --no-block
asw status [--events | --watch | --write-resume | --full]
asw reap --role coder
asw reap --abort
asw audit                                          # read-only report over every mission
asw move-ledger [--to ROOT] [--dry-run]            # move .agent-swarm into the central ledger folder
```

`--squad-dir` and `--mission-id` work on every command. By default `asw` finds the nearest `.agent-swarm/` and reads the mission id from `.agent-swarm/current`. `asw status` caps claim summaries, evidence commands, worker tasks, blocked reasons and decision text fields at 200 characters and worker summaries at 2,000 each (6,000 in all), while leaving the objective and done predicate whole; `--full` prints the complete text.

`start`, `collect`, `reap`, and `finish` are safe to repeat after an interruption and to run concurrently: each records one event per launch, never overwrites what it did not create, and asks you to rerun if the ledger changed underneath it.

## Configuration: `agentswarm.toml`

This file sets which CLI, model and effort each worker uses. Every setting is explained in the comment at the top of [agentswarm.toml](agentswarm.toml).

**Change it.** `asw` looks for `--config PATH`, then the config recorded by `asw start`, then `agentswarm.toml` in the current directory, then at the top of the repository, then its bundled copy. The files are not merged, so copy the whole file into your repository and edit that. Run `asw doctor` to check it.

**How a worker is chosen:**

1. **Role profile:** `--role-profile`, else the role name if `[roles.<name>]` exists, else `worker`.
2. **Provider:** `--provider`, else the role's `provider_family`.
3. **Model:** the entry in `[roles.<role>.models.<provider>]`. `asw spawn` refuses a provider without an entry and any `--model` that is not configured.
4. **Effort:** `--effort`, else the model entry's `effort`, else the role's.

```toml
[roles.worker]
provider_family = "pi"          # default provider for workers
effort = "high"

[roles.worker.models.pi]
model = "default"               # let Pi pick its own model

[roles.worker.models.openai]    # used with --provider openai
model = "gpt-6.2-sol"
effort = "low"                  # overrides the role's effort
```

| Section | What it sets |
| --- | --- |
| `[runtime]` | `default_lead`, `dispatch_mode` (`headless` or `herdr-core`), `worktree_root`, `herdr_session` |
| `[harnesses]` | The CLI for each provider |
| `[roles.<role>]` | `provider_family`, `effort`, and optionally `harness` |
| `[roles.<role>.models.<provider>]` | `model`, and optionally `effort` |
| `[panels]` | Suggested providers for arena and interrogate missions. The lead reads them; `asw` does not enforce them. At least one `arena_judge` must not be in `arena`. |
| `[domains.<domain>]` | `read_only` and `capabilities`, chosen with `--domain` |
| `[verify]` | `allowed_diff_prefixes`: the paths `asw finish` accepts changes in |
| `[env]`, `[env.harness]` | Extra environment variables, by name only |
| `[prompts]` | `worker_doctrine` (your own worker instructions) and `include_domains` |

**Bundled defaults:**

| Role | Provider | Effort |
| --- | --- | --- |
| `lead`, `scout` | `anthropic` | medium |
| `worker` | `pi` | high |
| `challenger`, `reviewer` | `openai` | medium |
| `judge` | `google` | medium |

| Provider | CLI | Main / fast model | Runtime guard |
| --- | --- | --- | --- |
| `anthropic` | `claude` | `claude-opus-5-6` / `claude-sonnet-5-6` | `--allowedTools`, `dontAsk`, fail-closed `PreToolUse` hook |
| `openai` | `codex` | `gpt-6.2-sol` / `gpt-6.1-terra` | Seatbelt `--sandbox read-only` or `workspace-write` |
| `google` | `agy` | `gemini-4-neon-medium` or `-high` / `gemini-helium-medium` | `--mode plan` or `auto`, `--sandbox`, ephemeral `--settings` |
| `pi` | `pi` | `default` | Generated `tool_call` extension |

Scouts use the fast model; every other role uses the main one. With `"default"`, the CLI picks the model and still gets the effort. For Pi, set it in `~/.pi/agent/settings.json`. The ledger then records `default`, not the real model. Cross-vendor checks compare provider names only, so keep Pi's default model off the vendors that review its work.

Workers get an environment allowlist, not your shell: `PATH`, `HOME`, locale, toolchain names, and only their own harness's credentials. Add variables by name with `[env] passthrough = ["MY_VAR"]` or per CLI with `[env.harness] codex = ["MY_VAR"]`. Sensitive names are rejected in the global list. Values are never written to the ledger.

## Finish gates

`asw finish` closes a mission only when all four pass. Otherwise it exits `1` and the mission stays `ACTIVE`.

1. **G1 Liveness.** No `SPAWNING` or `RUNNING` workers in the ledger and no live mission process groups.
2. **G2 Coverage.** Every required checklist row is resolved and no claim is `INCONCLUSIVE`.
3. **G3 Integrity.** The held-out tests run on a clean copy of base plus only the paths allowed by `--allowed-prefix`. Without a held-out bundle, the `--test` command runs the same way; a recorded command is never skipped. Any change to runner files (`conftest.py`, `pyproject.toml`, `.pth`, symlinks) fails. `start` runs the test command once on base plus the bundle and records whether it already passes there; `finish` warns about that, and when G3 is not configured.
4. **G4 Evidence.** Every `VERIFIED` claim has an `asw verify` event with base-versus-head replay or a SHA-256 artifact hash and pinned time window. The latest verification wins.

## Invariants

| ID | Invariant | Mechanism |
| --- | --- | --- |
| I1 | Ledger durability | SQLite WAL, `synchronous=FULL`, `BEGIN IMMEDIATE`, append-only triggers, local-disk check |
| I2 | Dispatch/process bijection | `WORKER_SPAWNING` committed before launch; G1 checks rows and live groups |
| I3 | Held-out integrity | Bundle locked `0444`/`0555` outside worktrees, manifest hash pinned |
| I4 | Domain and tool containment | Tool allowlists compiled into native CLI guards |
| I5 | Writer isolation | Unique `TMPDIR` and `PORT_OFFSET` per worker; G3 on the merged tree |
| I6 | Reproducible evidence | Rejects tautologies (including new tests that pass on base's code) and rolling time windows; flags weak contrasts |
| I7 | Cross-vendor independence | Reviewer and author must use different providers; labels scrubbed before judging |
| I8 | Prompt-cache prefix | Byte-identical shared prefix; inline output capped at 2,000 chars/worker, 6,000/wave |
| I9 | Bounded cost | Spawn, wave, token, and dollar budgets (live enforcement requires a running `asw collect`); `PREMISE_STOP` after two failures on a gate; watchdogs |
| I10 | Untrusted output isolation | Worker text escaped in `<untrusted_worker_output>` and scanned |
| I11 | Deterministic control plane | Pure event folds, canonical JSON, SHAs recorded on G3 verdicts |

## Playbooks and doctrine

`skills/agent-swarm-skill/SKILL.md` routes each mission to one playbook:

- **Investigate:** read-only workers test independent slices; a cross-vendor challenger attacks the strongest conclusion.
- **Implement:** pin a held-out bundle, dispatch one wave with disjoint file ownership, merge, run G3.
- **Arena:** several vendors solve the same task; an independent judge scores anonymized candidates.
- **Interrogate:** adversaries from a different provider must produce a runnable failing reproduction for each finding.

`doctrine/worker.md` is a sub-200-token contract placed on line 1 of every brief. `doctrine/principles.md` and `doctrine/karpathy.md` hold the engineering and coding rules.

## Known limits

- Workers, replays, and G3 tests can read anything under your `HOME` (SSH keys, `~/.netrc`, CLI logins) and, on macOS, other processes' environments via `ps -E`. Use a separate account or container if that matters.
- Claude and Pi worker hooks block file tools from reading the ledger directory and the mission's held-out bundle, and reject Bash commands that name them literally. A Bash-capable worker can still get around this (for example through indirection or a script), and `codex` and `agy` workers are not covered by these path checks.
- Replay and G3 run without a sandbox.
- A worker child that starts its own session escapes reap and G1.
- If `asw` cannot confirm a live process group is its own, it will not signal it; reap, respawn, and finish stop until you end it.
- A `herdr-core` terminal address can be reused; `asw` rechecks the launch labels before every kill and rm, but an address reused between that check and the command can still signal the replacement.
- Secret redaction covers known formats and your environment's values, not secrets a worker encodes or splits on purpose. Weak values are redacted only when assigned to a credential name or in a URL.
- An unfinished JSON line over about 4 MiB is dropped from the log.
- `asw verify` refuses a dirty base or head checkout (including assume-unchanged or on-disk skip-worktree entries; commit, clear, or remove changes) and replays committed state only. It neither checks nor removes Git-ignored files, and they can affect a replay; when a check leaves untracked files behind, verify such claims one at a time and clean up in between.
- `asw status` needs write access to the ledger; use `asw audit` for read-only ledgers.
- A nonzero worker exit code is ignored if its result parses.
- Live `max_tokens` / `max_usd` enforcement only runs while `asw collect` (single-role or `--any`) is waiting, checking logs about every 15 s. A single-role `asw collect ROLE` stops `ROLE` only when `ROLE` is the highest spender named by the budget check; otherwise it keeps waiting for the other worker's collect to stop that worker. `pi` streams token and cost usage per assistant message and `claude` streams token usage per assistant message (USD cost normally arrives only in the final `result` envelope). `agy` streams token usage per `step_update` without USD cost (so `max_tokens` can stop it mid-run, not `max_usd`). `codex` emits usage only on `turn.completed` (normally without USD cost), so a single long turn is not stopped mid-turn.

## What `.agent-swarm/` stores

Created at the repository root, git-ignored, directories `0700` and files `0600`.

To keep every project's ledger in one folder, set `ledger_root = "/abs/path"` in `${XDG_CONFIG_HOME:-~/.config}/agent-swarm/config.toml`. New projects create `<ledger_root>/<repo>/` and link `.agent-swarm` to it (adding `/.agent-swarm` to `.git/info/exclude`). Existing `.agent-swarm` directories stay where they are until you run `asw move-ledger [--to ROOT] [--dry-run]`, which copies, verifies, links, and keeps the old copy at `.agent-swarm.before-move` (with an insert-blocking trigger so late writers cannot commit into the backup). Close this project's dashboard and watcher before running `asw move-ledger`; it waits briefly for running `asw` commands and refuses while another one holds the project lock. If the command fails or is interrupted before `.agent-swarm` is renamed, it deletes only the staging copy (and any central folder it just created) and leaves `.agent-swarm` untouched; once `.agent-swarm` is renamed, it leaves everything in place and never rolls back—rerun `asw move-ledger --to ROOT` to finish forward. Rerunning finishes the move even if a late command recreated `.agent-swarm` without a ledger (moved aside to `.agent-swarm.stray`, `.agent-swarm.stray-2`, ...) or added events after the central copy was made (the outdated copy is moved aside to `<repo>.outdated`, `<repo>.outdated-2`, ... beside it and copied again); none of those folders are deleted. To put the old folder back, remove the `.agent-swarm` symlink, rename `.agent-swarm.before-move` back to `.agent-swarm`, and drop the trigger with `sqlite3 .agent-swarm/ledger.db "DROP TRIGGER IF EXISTS events_moved_no_insert;"`. The old folder ends at the time of the move, so going back is safe only when nothing was recorded since; otherwise copy the central folder back.

- `ledger.db`: the append-only event log (refused on network filesystems).
- `current`: the active mission id.
- `<mission_id>/briefs/`, `results/`, `guards/`, `logs/`: worker briefs, validated results, CLI guards, sanitized output.
- `<mission_id>/result.json`, `resume.md`, `decisions.tsv`: final summary, handoff, decision log.

## Development

These commands need a source checkout. [CONTRIBUTING.md](CONTRIBUTING.md) covers setup and releasing.

```bash
make test                                                     # full suite, in parallel
examples/two-minute-demo/run_demo.sh --fast                   # offline demo
PYTHONPATH=src python examples/benchmark_verify.py --claims 512 --subprocess
PYTHONPATH=src python examples/benchmark_control_plane.py --samples 9
```

`examples/eval/run_eval.py` runs six benchmark tasks against prompt and domain variants.

Baseline on the two-minute demo (2026-12-06): a single `claude-sonnet-5-5` agent took 15.6 s and $0.1224; `agent-swarm` with a Sonnet coder and a Pi challenger took 68.3 s and $0.1598. Both passed 4 of 4 held-out tests; only the swarm run added cross-vendor review, tamper-isolated G3, and a ledger audit trail.

## License

MIT
