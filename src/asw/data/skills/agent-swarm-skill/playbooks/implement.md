# Implement

1. Create the integration branch `<mission>/int` from an up-to-date `main`, in its own worktree, and run `asw start` there. Every writer starts from it and merges back into it. Only it goes to `main`. If the work needs a pull request that is not merged yet, start from that branch and say so.
2. Pin the base, lock held-out tests and runner configuration outside worker worktrees, and pin the bundle manifest with `asw start --held-out <path>` before the first `asw spawn`.
3. Dispatch one coding wave with disjoint file ownership. Give each writer a unique Herdr worktree, branch, temporary directory, and port offset. Tell each writer to commit when its task is done. If its sandbox blocks the commit, commit its files unchanged.
4. Review each writer's branch before merging it. Replay its claims, read its diff, and check that every fix it reports is really there. Add a cross-vendor reviewer when the change is large or risky. Send findings back as a revision, and review that too. Whoever reviews also checks the tests: they test behaviour through the normal entry point without mocking the code under test, new ones fail without the change, they extend existing files and helpers, and none was weakened, skipped or deleted to get green. When a claim is `weak`, read the reason and decide whether it needs better evidence.
5. Merge the accepted branches into the integration branch. Review the combined behavior against the done predicate: defects between two branches only show here.
6. Once G1 passes, run G3 on the merged integration tree using the immutable test closure, then apply the remaining finish gates.

## Worker pull requests

Use these when the user agreed to them in the mission brief. Otherwise do step 4 on the local branches.

- The lead pushes and opens the pull requests. Workers get no credentials for it.
- Open one per writer, against the integration branch and never against `main`. Open a final one from the integration branch to `main`, which the user merges.
- Before each push, check the diff and the text for secrets, held-out paths, private paths and worker logs. A push cannot be taken back, and the repository may be public.
- Post the review findings and the replay results on the pull request. Push a revision to the same one.
- A green pull request does not replace the finish gates.
- Use a single pull request for a mission with one writer or only small changes.
