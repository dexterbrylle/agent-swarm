# Interrogate

1. Pin the diff or design and assign independent, read-only adversaries from the configured panel. Exclude the author's provider family. When the diff has tests, ask them to check those too: they test behaviour through the normal entry point without mocking the code under test, new ones fail without the change, and none was weakened, skipped or deleted to get green. For a `weak` claim, they read the reason and say whether it needs better evidence.
2. Require a runnable check with pinned inputs and an observable failure for each finding. Run checks in a sandbox.
3. Rerun each reproduction independently. Drop unproven items from the findings and keep unresolved checklist rows visible.
4. Apply the finish gates in `agent-swarm-skill` to the verified findings and coverage.
