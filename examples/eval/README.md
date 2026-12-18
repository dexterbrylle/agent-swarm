# Per-vendor eval

From the repository root, run the offline grid with a Python environment that has pytest installed.

```sh
python examples/eval/run_eval.py --fake --out /path/to/eval-output
```

Use comma-separated `--providers`, `--variants`, or `--tasks` to select a subset. The default grid
crosses six tasks and four vendors with three variants. `single` runs one vendor CLI directly.
`current` runs an asw mission with the shipped worker doctrine and domains table. `trimmed` uses a
shorter doctrine and omits the domains table.

Offline runs evaluate up to four rows at a time. Both reports keep the selected task, provider,
and variant order. Each row's `wall_s` includes worker execution and scoring, excluding repository
setup. Offline timings can overlap, so their sum can exceed the elapsed time of the full grid.

A live run executes one row at a time and requires `--yes`, the selected vendor CLIs on PATH,
and credentials the CLIs can read from the environment. Each row has an isolated home under
the output directory. The `pi` arm uses the Pi CLI on Vertex AI with its default model.

Read `results.json` or `results.md` for held-out tests passed over total, usage reported by each CLI,
and elapsed seconds for the arm and scoring. CLIs that omit usage fields contribute zero for those
fields. Each invocation keeps its row directories under a new `run-*` directory.

Phase 1 decisions must cite the eval table.
