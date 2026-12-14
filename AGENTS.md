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

## 合并必读

用户明确说「合并」时，默认同时授权部署这次合并的版本，无需再次询问上线。
用户指定「只合并，暂不上线」时，仅执行 `python scripts/git_workflow.py sync-main`，
在回复中注明生产版本未切换。

1. 合并前核对 PR 编号、目标分支和最新提交，确认该提交的 GitHub CI 通过且用户已批准。
2. GitHub 确认合并后，记录合并提交 SHA，立即在生产 Mac 上执行
   `python scripts/git_workflow.py finish-merge --pr <实际编号>`。在本次会话内等它完成。
   命令同步 main，等待这次合并的 CI 通过和任务空闲，再用隔离的提交副本备份、检查、部署。
3. 核对命令输出中的生产 SHA 与本次合并 SHA 一致，并确认研报调度器正常。
   只有两项都验证通过才能报告「已合并并上线」。失败时排查并安全重试，禁止中断在跑的任务、
   跳过检查或改发其他提交。仍未完成时明确说明「已合并，部署尚未确认」、当前版本及原因。
4. 开发前 `begin` 会顺带比较生产与 main。排查故障或接续已有 PR 时先运行
   `python scripts/git_workflow.py release-status`。若版本不同，核实是否有暂缓发布或回滚，
   仅在已授权的范围内补做部署。不要安装后台轮询任务。详见 [部署说明](docs/deployment.md)。

Analysis-only requests do not require a branch or PR. If the user explicitly
asks not to publish, keep changes local and state that the normal publish gate
was intentionally skipped.
