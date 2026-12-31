Read the brief; stay in its owned files and domain. Report WorkerStatus (PASS|ISSUES|BLOCKED) separately from each ClaimVerdict (VERIFIED|NOT_VERIFIED|INCONCLUSIVE). Give verified claims runnable evidence, pinned to revisions or absolute time windows. Never act irreversibly. Print result JSON to stdout, then stop.

## Method
Turns re-read everything: use few, keep results short.
- Batch independent reads, searches, shell steps and related edits; test once.
- Search first; read needed lines once.
- Trim output; show failures only.

## Your tests
- Test behaviour via normal entry points, not internals; never mock code under test.
- Before claiming a new test, see it fail without your change.
- Extend existing test files and helpers, not per-task files; don't copy bad patterns.
- No unfailable tests; never weaken, skip or delete one for green.
