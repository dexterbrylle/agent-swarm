# Implement

1. Pin the base, lock held-out tests and runner configuration outside worker worktrees, and pin the bundle manifest with `asq plan --held-out-bundle <bundle_dir>` before the first `asq spawn`.
2. Dispatch one coding wave with disjoint file ownership. Give each writer a unique Herdr worktree, branch, temporary directory, and port offset.
3. Once G1 passes, apply the permitted source changes together onto a clean base. Include cross-vendor review and verify the combined behavior against the done predicate.
4. Run G3 on the merged integration tree using the immutable test closure, then apply the remaining finish gates.
