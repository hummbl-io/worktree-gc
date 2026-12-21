# worktree-gc

Inspect linked Git worktrees with Python 3.11+ and Git. Start with a local
report on a trusted checkout.

```bash
python -m worktree_gc --roots ~/projects ~/_worktrees
```

Report mode makes no GitHub queries. Its reclaimable count is provisional.
The search checks physical directories through depth six, skips Git metadata,
dependency and virtual environment directories, and stops at linked worktrees.
Overlapping roots are deduplicated. Initialized submodules with a verified
primary registration are protected. Invalid Git markers block cleanup.

## Before cleanup

Use a quiet workspace. Refresh your local origin tracking refs and lock active
worktrees with `git worktree lock`. Only run cleanup where all branches are
reviewed on the same GitHub origin. A fork can have PRs in other repositories
that this tool cannot see.

```bash
python -m worktree_gc --roots ~/_worktrees --fix
```

Cleanup requires a configured GitHub CLI with read access to the GitHub.com
origin of each candidate. The tool checks open PRs by branch on that origin.
It checks the local origin default branch for ancestry, falling back to
`origin/main` when the default ref is absent. Missing tracking refs leave
worktrees unmerged. Locks, detached heads, reserved and default branches,
uncommitted changes, untracked files, ignored files and open PRs all prevent
removal.

An incomplete inspection or unknown PR status during preflight stops the
batch before removal (exit 2). Before each removal the tool checks PR status
again and compares a fresh inspection with the original snapshot. A change or
Git failure stops further removals (exit 1). Completed removals remain in
effect. These checks cannot prevent concurrent changes after the final check.
The tool never forces removal or deletes branches.

## Tests and reporting

Run `python -m unittest discover -s tests -v`. Cleanup tests use temporary
repositories and mocked PR responses.

Use [private reporting](https://github.com/hummbl-io/worktree-gc/security/advisories/new)
for security concerns. Omit private paths, credentials and repository contents.

## License

MIT.
