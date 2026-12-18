# Two-minute demo

This demo shows `asw` from start to finish on a small target: a rate limiter with two bugs. It takes about two seconds in `--fast` mode and a few minutes in `--live` mode.

## What the target is

`pkg/rate_limiter.py` is a sliding-window limiter. `RateLimiter(limit, window_s).allow(key)` must allow at most `limit` requests in any `window_s` seconds. It has two bugs:

1. **Off-by-one burst limit.** It allows `limit + 1` requests in a burst (`<=` where `<` is correct).
2. **Stale window.** It records rejected requests, so a rejected call extends the window and delays the next allowed call.

The tests that prove the fix are held out. `setup_demo_repo.py` writes them to `held_src/`, and `asw start --held-out` copies them to a read-only bundle outside the worker's directory. No worker can read or change them.

## Run it

You need `asw` on your `PATH` (`uv tool install --editable .` from the repository root) and a `python3` that has `pytest`. From the repository root, run the demo with `uv run` to get both:

```bash
uv run bash examples/two-minute-demo/run_demo.sh --fast
```

Options:

| Option | Meaning |
| --- | --- |
| `--fast` | Default. Offline and deterministic. The "workers" are scripts. No agent CLI, network, token, or money is used. |
| `--live` | Real CLIs. The author writes the fix and the reviewer reads it. The CLIs spend real tokens. Both binaries must be on `PATH`. |
| `--author CLI` | The CLI that writes the fix: `claude` (default), `codex`, `agy`, or `pi`. |
| `--reviewer CLI` | The CLI that reviews the fix: `pi`, `agy`, `codex`, or `claude`. Default: the first of `pi`, `agy`, `codex`, `claude` that is installed and from a different vendor than the author (`--fast`: `codex`, or `claude` when the author is `codex`). |
| `--dir DIR` | Use `DIR` as the work directory. |
| `--keep` | Keep the work directory after a successful run. A failed run always keeps it. |
| `--verbose` | Print the JSON of every `asw` call. |

Each CLI belongs to one vendor family: `claude` is `anthropic`, `codex` is `openai`, `agy` is `google`, and `pi` is `pi` (Pi CLI on Vertex AI). The author and the reviewer must be from different families. The script exits with code 2, before it creates any file, if a CLI name is not valid or both are from the same family. In `--live` mode it also exits with code 2 if a chosen binary is not on `PATH`.

```bash
uv run bash examples/two-minute-demo/run_demo.sh --live --author codex --reviewer claude
```

Set `ASW` to change the `asw` command (for example `ASW="python -m asw.cli"`) and `PYTHON` to change the interpreter.

## What happens

| Step | Command | What it proves |
| --- | --- | --- |
| 1 | `asw start --pair --check --held-out --test --allowed-prefix pkg/` | A mission starts in a SQLite ledger. The held-out tests move to a read-only bundle outside the worktrees and are pinned before any worker runs. A cross-vendor pair, a checklist, the G3 test command and the allowed prefix are recorded. |
| 2 | `asw spawn`, `asw collect` | The coder fixes `head/`. The host collects its result from stdout and records the tokens and cost it observes. |
| 3 | `asw spawn --reviewing coder` | The reviewer must use a different provider family than the coder. The same family is refused before launch. |
| 4 | `asw resolve` | The reviewer's checklist row is closed. |
| 5 | `asw verify --claim` | Both claims are replayed on `base/` and on the coder's `head/`. A claim is `VERIFIED` only if it fails on base and passes on head. |
| 6 | `asw finish --base-repo --head` | G1 (no live worker), G2 (checklist), G3 (held-out tests on the merged tree), and G4 (replayed evidence) must all pass. The bundle, test command and prefix come from the ledger. |

The script ends with the four gate results, the wall-clock time, the total tokens, and the total cost. In `--fast` mode the tokens and cost are zero because no model runs.

## Comparing with one agent

To measure what the swarm adds, give the same task to one agent. Create the target, point one agent at `head/`, and let it fix `pkg/rate_limiter.py` without the held-out tests:

```bash
python3 examples/two-minute-demo/setup_demo_repo.py create /tmp/demo
# ... one agent edits /tmp/demo/head/pkg/rate_limiter.py ...
cp -R /tmp/demo/held_src/. /tmp/demo/head/ && cd /tmp/demo/head && python3 -m pytest -q
```

Record the wall-clock time and tokens of both runs. A single agent can say "fixed" without a held-out check. The swarm cannot finish until `asw finish` passes G3.

## Files

- `setup_demo_repo.py` builds the target and the held-out tests. It also holds the known fix that the `--fast` coder applies.
- `run_demo.sh` runs the steps above.
