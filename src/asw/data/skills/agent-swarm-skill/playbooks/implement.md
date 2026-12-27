# Implement

1. Pin the base, lock held-out tests and runner configuration outside worker worktrees, and pin the bundle manifest with `asw start --held-out <path>` before the first `asw spawn`.
2. Dispatch one coding wave with disjoint file ownership. Give each writer a unique Herdr worktree, branch, temporary directory, and port offset. Tell each writer to commit when its task is done. If its sandbox blocks the commit, commit its files unchanged.
3. Review each writer's branch before merging it. Replay its claims, read its diff, and check that every fix it reports is really there. Add a cross-vendor reviewer when the change is large or risky. Send findings back as a revision, and review that too.
4. Merge the accepted branches onto a clean integration branch. Review the combined behavior against the done predicate: defects between two branches only show here.
5. Once G1 passes, run G3 on the merged integration tree using the immutable test closure, then apply the remaining finish gates.

## Worker pull requests

Use these when the user agreed to them in the mission brief. Otherwise do step 3 on the local branches.

- The lead pushes and opens the pull requests. Workers get no credentials for it.
- Open one per writer, against the integration branch and never against `main`. Open a final one from the integration branch to `main`, which the user merges.
- Before each push, check the diff and the text for secrets, held-out paths, private paths and worker logs. A push cannot be taken back, and the repository may be public.
- Post the review findings and the replay results on the pull request. Push a revision to the same one.
- A green pull request does not replace the finish gates.
- Use a single pull request for a mission with one writer or only small changes.
