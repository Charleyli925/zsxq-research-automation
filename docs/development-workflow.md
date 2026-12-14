# Automated development workflow

Every repository modification follows a branch-to-Draft-PR workflow. The
automation removes repetitive Git steps but deliberately preserves human
approval for merging. Approval of a merge to main authorizes its deployment.

## Start a change

```bash
python scripts/git_workflow.py begin --slug short-feature-name
```

This refuses a dirty worktree, fetches `origin`, fast-forwards `main`, and
creates `codex/short-feature-name`. If that exact branch is already checked
out, it continues it instead. A request that belongs to an existing Draft PR
continues its branch; an independent request gets a new branch.

## Publish a change

After implementation, list every changed repository file explicitly:

```bash
python scripts/git_workflow.py publish \
  --title "Describe the change" \
  --include scripts/example.py \
  --include tests/test_example.py
```

The command verifies that this list exactly equals the non-ignored changed
file set. It then runs shell syntax checks, repository hygiene, and the
smallest relevant local pytest selection; stages only those files; commits;
fetches/rebases against the latest base when necessary; pushes; and creates a
Draft PR. It refuses a pre-staged index, ignored configuration files,
unrelated untracked files, or an incomplete list. The `--skip-checks` option
is an emergency escape hatch, not normal workflow. If a previously pushed
Draft PR must be rebased onto a newer `main`, it uses only
`--force-with-lease` for that same branch, never an unguarded force push.

GitHub CI runs the complete suite on the Draft PR. A person reviews and merges
only after all required checks pass.

## Finish an approved merge

Follow the repository [merge instructions](../AGENTS.md). After GitHub confirms
the merge, run this command on the production Mac in the same session:

```bash
python scripts/git_workflow.py finish-merge --pr <number>
```

The command requires a clean checkout, fast-forwards main and verifies
[deployment](deployment.md) of that exact merge. Preserve unrelated local
work. Use a separate clean checkout if needed. If the user explicitly
defers deployment, run `python scripts/git_workflow.py sync-main` only.

At the start of development, `begin` compares production with the main
revision it already fetched. For diagnosis or work on an existing PR,
run `python scripts/git_workflow.py release-status` once. A mismatch is
advisory. Check for an explicit hold or rollback before resuming a release.
