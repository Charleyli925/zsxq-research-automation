# Development workflow

This repository uses GitHub as the source of truth. Treat the following as the
default workflow for every change that modifies repository files.

1. Decide branch scope before editing. Continue the current `codex/*` branch
   only when the request belongs to its open Draft PR; otherwise run
   `python scripts/git_workflow.py begin --slug <short-feature-name>` before
   changing files. The command refuses a dirty worktree and starts new work
   from the latest `origin/main`.
2. Keep machine configuration, runtime state, downloaded content, credentials,
   and unrelated user files outside the repository. Never delete, move, stage,
   or add an ignore rule for an unknown user file merely to make Git appear
   clean. Resolve its ownership first.
3. After implementation, pass every changed repository-relative file explicitly
   to `python scripts/git_workflow.py publish --title <title> --include <file>`.
   Repeat `--include` for all files. The command rejects incomplete scopes,
   runs focused local validation, stages only those files, commits, rebases
   onto the latest base when needed, pushes, and opens a Draft PR. GitHub CI
   runs the complete suite.
4. Do not use `git add -A`, direct pushes to `main` or automatic merges.
   GitHub CI must pass, then a human reviews and approves the merge.
5. After an approved merge, run `python scripts/git_workflow.py sync-main` to
   fast-forward the local source checkout. The approved merge authorizes
   production deployment. The Mac release agent follows merged main after
   CI for that commit succeeds, using a clean detached clone and the idle
   installer gates. Verify release-status.json, current and the deployment
   manifest before reporting deployment. See docs/deployment.md.

Analysis-only requests do not require a branch or PR. If the user explicitly
asks not to publish, keep changes local and state that the normal publish gate
was intentionally skipped.
