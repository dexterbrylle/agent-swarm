---
title: Unhobbling agent-swarm
eyebrow: IMPLEMENTATION PLAN
lead: The essential changes from the "Unhobbling agent harnesses" article, Claude's review, and Neon's assessment, plus a smaller `asw` command surface. Keep enforcement. Cut coaching only where evals show it does not help.
metrics: Essential=4, Conditional=2, Lead commands=18 → 11, Flags per mission=~41 → ~12
---

# Unhobbling agent-swarm

## The rule for every change

Claude's review and Neon's assessment agree on one sorting rule. **Keep enforcement. Cut coaching.**

:::split
:::keep Enforcement (keep all of it)
- Finish gates G1 through G4 and `asw verify` replay
- Read-only domains and native CLI guards
- Budgets, wall-clock timeouts, and the two-failure premise stop
- Held-out bundle, cross-vendor review (I7), and the ledger
:::cut Coaching (cut only after evals)
- Unused doctrine files (`karpathy.md`, `principles.md` — not currently injected into worker briefs) and any redundant parts of `worker.md` or the `domains` JSON table in the worker prefix
- Playbook step orders in `SKILL.md` / `playbooks/` that do not protect integrity
- Mandatory delegation and fixed roles (your decision, see below)
:::

Neon's main caveat applies directly. agent-swarm runs Claude, Codex, Gemini, and DeepSeek workers at different model tiers. A cut that helps Opus can hurt a smaller worker. So every prompt cut is made per provider family and only after an eval.

## Phase 0. Essential changes

Do these four, in this order. Each item has an acceptance check.

### 1. Stop the silence timeout from killing long Claude runs

**Problem.** `wait_worker` treats a log file that has not changed for 300 s as a stall. `claude -p --output-format json` writes one JSON result when it finishes, so a long thinking run writes nothing and gets killed. This is the article's "limit sized for an older model" problem.

**Change.**
- Launch `claude` with `--output-format stream-json --verbose`. The result parser in `spawn.py` already reads stream-json envelopes.
- Raise the default `no_output_stall_s` from 300 s to 600 s. `stream-json --verbose` emits at turn and tool boundaries, so raising the default also protects a single uninterrupted deep-thinking turn.
- Check each other harness (`codex`, `agy`, `pi`) for incremental output (in particular, `agy` currently uses `--output-format json`). Give any harness that cannot stream `streams_output = False` in `policy.py`, and skip the silence check for it. The wall-clock timeout stays as the backstop.

**Done when.** A scripted worker that stays silent for twice the stall limit and then succeeds is collected, not killed. A streaming worker that hangs is still killed by the silence check. The existing watchdog tests still pass.

### 2. Show workers their real limits

**Problem.** `asw` enforces wall time, tokens, and dollars, but no brief tells the worker about them. The article's benchmark shows a model with an unknown or misleading limit either stops early or starts work it cannot finish.

**Change.** `cmd_spawn` (`cli.py`) and `build_worker_prompt` (`policy.py`) append a `Limits` block to the brief **suffix**, after the doctrine prefix, so I8 prefix invariance holds:

```text title="Diagram 1. Limits block appended by asw spawn"
Limits
- Deadline: 2026-12-10T15:42:00Z (1,800 s from launch). asw stops you after this.
- Mission budget remaining at launch: $21.40 and 1,610,000 tokens.
- Pace: use the time you need, and print your result before the deadline.
```

- Show the real limits once as a launch-time snapshot. Do not add a countdown, which caused early hand-offs in the article, and keep default mission budgets generous enough not to induce premature wrap-up.
- Add `--pace fast` for slices the lead wants finished quickly. The default is "use what you need."

**Done when.** Every spawned brief contains the block with values that match the ledger. The shared prefix stays byte-identical across workers (the existing I8 test passes).

### 3. Simplify the `asw` commands

The lead runs every `asw` command, so a smaller command surface means a shorter skill prompt and fewer flags for the lead to get wrong. The details are in the next section.

### 4. Build a small per-vendor eval before cutting any prompt

**Problem.** The README's only measurement shows the same 4 of 4 result as a single agent for about 30% more cost and 4.4 times the wall clock, in one run on one easy task. That cannot show which structure earns its cost.

**Change.** Extend `examples/two-minute-demo` into about six tasks. At least two must be tasks a single agent fails. Run each task with the current prompts (current `worker.md` + `domains` prefix and current `SKILL.md` / playbooks) versus trimmed versions, for each provider family. Record score, tokens, dollars, and wall clock in one table.

**Done when.** One command produces the table, and Phase 1 decisions cite it.

## Simplifying the `asw` commands

### What makes the commands hard today

- 13 of the 18 commands require `--mission-id`, and every command takes `--squad-dir`.
- The lead must pass facts the ledger already holds. `finish` asks again for the held-out bundle that `plan` pinned, `verify` asks for base and head directories, and `spawn` asks for a worktree path.
- One step is split across several commands. `init`, `bundle lock`, and `plan` all set up the mission. `wait`, `complete`, and `fail` all collect a worker.
- A typical mission in the README needs about 41 flags.

### The new command surface

```text title="Diagram 2. Lead commands before and after"
BEFORE (18 commands)                  AFTER (11 commands)
init + bundle lock + plan         ->  start
spawn                             ->  spawn
wait + complete + fail            ->  collect
verify                            ->  verify
checklist --resolve               ->  resolve
finish                            ->  finish
status + log + watch              ->  status   (watch stays as an alias)
decide, reap, doctor, install-skills  unchanged
scrub                             ->  hidden (internal use only)
```

### Rules for the new surface

1. **Current mission.** `asw start` writes `.squad/current` and refuses to overwrite an active mission unless `--mission-id` is passed. Every other command uses `.squad/current` when `--mission-id` is absent (and fails if no mission is active), while `--mission-id` always overrides it. `asw finish` clears `.squad/current`. `asw` finds `.squad/` by walking up from the working directory, like git finds `.git`.
2. **Record each fact once.** `start` records the base repo/commit, the held-out bundle, the G3 command, and the allowed prefixes. `spawn` records the worker worktree. Later commands read these values from the ledger. A flag can still override a value.
3. **Worktree lifecycle and `finish` target.** `spawn --write` auto-creates a git worktree under `worktree_root` on a `<mission>/<role>` branch (recreating a clean worktree on retry, or requiring `--work-dir` to override). `asw finish` defaults `head_repo` to the current repo (after the lead merges worker branches into it) and accepts `--head <path>` to target a specific worktree or integration repo explicitly. `finish` (and `reap` on abort) prunes managed worktrees once the mission closes.
4. **Collect in one step.** `collect` waits for the worker, validates its result, and records the failure reason on a timeout, a stall, or a bad schema.
5. **Positional arguments for the required values.** The role, the slice, the claim, and the checklist item are positional.

### The README mission, rewritten

```bash
asw start "Fix token race" --done "Held-out G3 passes" --check repro \
  --held-out tests/test_auth.py --test "pytest -q"
asw spawn coder "Fix race in src/auth.py" --write --provider openai
asw collect coder
asw verify coder repro "pytest -q tests/test_auth.py"
asw finish
```

Compare this with the nine commands and about 41 flags in the current README. `start` locks and pins the bundle before any spawn, so I3 holds without a separate step. `spawn --write` creates the git worktree under `worktree_root` and sets the `codebase_write` domain.

### Scope of the CLI change

- Keep the change centered in `cli.py`, with minimal `schema.py` / `store.py` additions only where `MissionState` needs stored mission defaults (`base_repo`, `g3_cmd`, `allowed_prefixes`, `work_dir`). Leave `verify.py`, `spawn.py`, and `policy.py` untouched apart from the Phase 0 items.
- Add no compatibility aliases for the old commands. The tool is pre-release, and its only callers are the skill, the README, the demo, and the tests. Update all four in the same change.
- Keep every invariant test. Rewrite only the tests that call the old command names.

**Done when.** The README mission above runs end to end in the demo. `SKILL.md` names only the 11 commands. All invariant tests pass.

## Phase 1. Conditional changes (after the eval)

### 5. Trim worker prefix and unused doctrine per provider family

- Delete or archive `doctrine/karpathy.md` and `doctrine/principles.md` if nothing loads them (currently neither is referenced by `src/` or `skills/`), or only inject them for a provider family if the eval shows a measurable gain.
- Trim `worker.md` and the `domains` JSON table in `build_shared_prefix` for each family where the eval shows no loss. Keep them for any family where it shows a loss.
- Rewrite each kept rule to say when it applies and why.
- Narrow I8 from "one prefix for all workers" to "one prefix per provider family." Prompt caches are per provider, so a shared cross-vendor prefix gains nothing.

### 6. Reduce playbooks to goals, criteria, and the orderings that matter

- Keep the steps that protect integrity: pin the bundle before spawning, pass G1 before G3, and keep authors out of the judge's view.
- Replace the choreography, such as the Investigate sequence of cartographer, slices, and challenger, with the goal, the completion criteria, and when delegation pays off.

## A decision only you can make

**The lead never writes code.** The article and Neon both argue against mandatory delegation and fixed roles. The article measured about 55% higher cost from repeated lookups. This is your own rule, so this plan does not change it. One option keeps cross-vendor review and lets the lead fix trivial defects itself: "Delegate when the work splits by context or needs cross-vendor review."

## Not in this plan

- **Replacing the ledger with free-form SQL and git.** The Fermat example argues for that when coordinating work, but here the ledger backs the finish gates and the audit trail, and both are enforcement.
- **A mid-run problem-report tool.** `blocked_reason` covers the end of a run. Add the tool only if the eval shows silent mid-run failures.
- **A cross-vendor effort abstraction.** `agentswarm.toml` already maps model and effort per role and per provider.
- **Prompt-audit tooling.** The per-vendor eval answers the same question for this harness.

## Order of work

```text title="Diagram 3. Sequence"
[1 stall fix] -> [2 limits block] -> [3 CLI surface] -> [4 eval] -> [5 doctrine] -> [6 playbooks]
 spawn.py,       policy.py,          cli.py, SKILL.md,   examples/    doctrine/,     playbooks/
 policy.py       cli.py              README, tests                    policy.py
```

Run items 1, 2, and 3 in sequence: 1 and 2 both edit `policy.py`, and 2 and 3 both edit `cli.py`. Item 4 needs items 1 through 3 first, so long runs are not killed, limits are visible, and the eval exercises the simplified CLI. Items 5 and 6 wait for the eval.
