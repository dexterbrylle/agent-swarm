# agent-swarm v0.2 improvement brief

**Goal.** Turn `agent-swarm` into an end-to-end working v0.2 release that runs real agent CLIs without `command_override`, installs from a built wheel on another machine, works with a two-CLI minimum, and ships with a repeatable live demo.

## Wave 1: Unblock live worker execution and finish gates

1. **Collect worker results from stdout instead of worker file writes.** Update `build_headless_command()` in `src/asw/spawn.py`, `cmd_spawn()` and `cmd_complete()` in `src/asw/cli.py`, and `doctrine/worker.md` so the worker prints its `WorkerResult` JSON and the parent `asw` process writes `.squad/<mission_id>/results/<role>.json`. Use `--output-format json --json-schema` on `claude` and `agy`, `codex exec -o` with `--output-schema` on `codex`, and `pi -p --mode json` on `pi`. Keep read-only domains (`codebase_readonly` and `review`) inside zero-write sandboxes with no write holes into `.squad/`.
2. **Deliver briefs cleanly to external worktrees.** Pass the worker prompt on stdin or grant read-only access to `.squad/<mission_id>/briefs/` with `--add-dir` so sandboxed workers in external git worktrees can read their brief without gaining write access to `.squad/`.
3. **Record host-reported tokens and cost.** Parse input tokens, output tokens, and dollar cost from each CLI's JSON output envelope in `src/asw/spawn.py` or `src/asw/cli.py`. Remove `tokens_used` and `cost_usd` from the worker-authored `RESULT_CONTRACT` in `src/asw/cli.py` so a worker cannot under-report spend and bypass `check_budgets_before_spawn()`.
4. **Make Gate G2 checklists resolvable from the CLI.** Give each checklist entry in `asw plan --checklist` a stable ID or optional `claim_id`. Add `asw checklist --mission-id <id> --resolve <item>` and resolve linked checklist rows automatically when `asw verify` records `VERIFIED` so `unfilled_checklist()` in `src/asw/store.py` clears through normal CLI commands.
5. **Expose Gate G3 bundle locking and source prefixes.** Add `asw bundle lock --repo-root <dir> --out <bundle_dir> <path>...` in `src/asw/cli.py` to call `lock_held_out_bundle()` from `src/asw/verify.py`. Add a repeatable `--allowed-prefix` flag on `asw finish` and a `[verify]` default in `agentswarm.toml` so repositories that store code outside `src/` pass `run_clean_base_g3()`.

## Wave 2: Wire library checks, align CLI flags, and decouple providers

1. **Enforce cross-vendor pairs at spawn time.** Fold `cross_vendor_pairs` from `MISSION_PLAN` events into `MissionState` in `src/asw/store.py`. Check those pairs inside `cmd_spawn()` in `src/asw/cli.py` so spawning a `challenger` or `judge` on the author's `provider_family` fails before process launch.
2. **Wire context caps, label scrubbing, parallel replay, and race cleanup into `asw`.** Apply `enforce_inline_caps()` from `src/asw/policy.py` when `asw status` or wave summaries emit worker text. Add `asw scrub` or `--anonymize` using `strip_vendor_labels()` before blind `arena` judging. Accept repeatable `--claim` flags on `asw verify` to run `replay_claims_parallel()`, and add `asw reap --mission-id <id> --winner <role>` to call `terminate_losers()`.
3. **Pass configured effort and real tool flags to each CLI.** Wire `WorkerPolicy.effort` into `build_headless_command()` in `src/asw/spawn.py` using `--effort` on `claude` and `agy`, `--thinking` on `pi`, and `-c model_reasoning_effort=...` on `codex`. Pass `--tools` and `--no-mcp` to `pi` on read-only domains.
4. **Align `EnforcementGrade` with real containment.** Replace the custom `"policy"` object in `agy --settings` inside `compile_harness_guard()` with real `agy` options such as `--mode plan` for read-only workers. Report `EnforcementGrade.HOOK` or `EnforcementGrade.ADVISORY` whenever workspace file writes or `python -c` commands inside `Bash` are not blocked by an operating system sandbox. Pipe or poll terminal output in `herdr-core` mode via `herdr.read_terminal()` so `no_output_stall_s` enforces silence timeouts there too.
5. **Decouple `provider_family` from the CLI binary.** Change `resolve_harness()` in `src/asw/policy.py` so `[harnesses]` or per-role entries in `agentswarm.toml` can route a `provider_family` through any installed CLI that supports that model family, such as `pi` or a two-CLI `claude` and `codex` setup. Keep `assert_cross_vendor()` strict on `provider_family`.
6. **Test invariants through the `asw` CLI.** Add CLI integration tests for invariants `I1` through `I11` that invoke `asw` subcommands directly so every feature in `src/asw/` is reachable from the CLI.

## Wave 3: Package for external machines and simplify onboarding

1. **Bundle defaults inside the wheel and lock down sdist contents.** Move default `agentswarm.toml`, `doctrine/`, and `skills/` into package data under `src/asw/` (or configure `[tool.hatch.build.targets.wheel.force-include]` in `pyproject.toml`) and load them with `importlib.resources`. Restrict `[tool.hatch.build.targets.sdist]` to tracked package inputs and add `venv/` to `.gitignore` so `uv build` never packs local virtual environments into source tarballs. Remove every `Path(__file__).resolve().parents[2]` lookup and `PYTHONPATH` injection in `src/asw/cli.py`.
2. **Fix Python 3.10 config loading and skill relative paths.** Call `policy.load_config()` inside `_runtime_config()` in `src/asw/cli.py` so Python 3.10 reads `agentswarm.toml` without `tomllib`. Move `skills/playbooks/` inside `skills/agent-swarm-skill/playbooks/` and update the links in `skills/agent-swarm-skill/SKILL.md` so symlinking `skills/agent-swarm-skill` into `~/.claude/skills/`, `~/.codex/skills/`, `~/.gemini/config/skills/`, and `~/.pi/agent/skills/` never breaks playbook links.
3. **Make non-model config defaults portable.** Change `worktree_root` in `agentswarm.toml` from `/Volumes/Codex/worktrees` to `~/.local/share/agent-swarm/worktrees`, preserve the configured model entries in `agentswarm.toml`, and allow two-vendor panels when only two CLIs are installed.
4. **Add `asw doctor` and `asw install-skills`.** Check which of `claude`, `codex`, `agy`, `pi`, `herdr`, and `herdr-core` are on `PATH`, verify local filesystem support for SQLite WAL on the current directory, validate `agentswarm.toml`, and create or verify the skill symlinks. Update `README.md` to state in the opening section that Herdr is optional for headless `asw` runs.

## Wave 4: Release hygiene and live verification

1. **Fix repository files and add CI.** Add a `LICENSE` file at the repository root. Remove `docs/` from `.git/info/exclude` and commit the referenced architecture docs, or remove `docs/` references from `README.md`. Add a GitHub Actions workflow running `make check` and `make check-wheel` on macOS and Ubuntu across Python 3.10 and Python 3.13.
2. **Run one live vertical slice without `command_override`.** Execute one complete `investigate` mission and one complete `implement` or `interrogate` mission through `asw` using at least two real installed agent CLIs (`claude` and `codex`, plus `agy` or `pi` when available). Confirm that host sandboxes reject a disallowed tool call, that stdout result capture and host token accounting succeed, and that `asw finish` exits `0` with gates G1 through G4 passing.
3. **Publish a two-minute demo and a baseline comparison.** Add a small, self-contained buggy target repository or script under `examples/` that a new user can run in under two minutes. Run the same task once with a single agent and once with `agent-swarm`, and record wall-clock time, token usage, dollar cost, and verified defects caught in `README.md`.

## Verify completion

Run these checks from a clean shell before tagging `v0.2.0`:

```bash
	make check
	make check-wheel
	asw doctor
```

Confirm all five release gates before asking external users for feedback:

- A wheel installed into an isolated temporary directory runs `asw init`, `asw plan`, `asw bundle lock`, `asw spawn`, `asw verify`, and `asw finish` with the checkout deleted or unmounted.
- Read-only workers complete a real CLI turn and produce `.squad/<mission_id>/results/<role>.json` while Write, Edit, and Bash remain blocked.
- A mission with `--checklist` items and a non-`src/` repository layout passes G1, G2, G3, and G4 through `asw` commands alone.
- `asw spawn` rejects same-vendor `author:reviewer` pairs recorded in `asw plan --pair` and forwards `--effort` or `--thinking` to the child CLI.
- `examples/` contains one runnable mission with recorded single-agent versus `agent-swarm` timings, token counts, and outcomes.
