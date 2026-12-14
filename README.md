# investment-reports-automation

Investment-report automation for collecting authorized source files, building
an immutable download plan, archiving verified PDFs, extracting text,
summarizing reports, publishing notifications, and maintaining a local
research knowledge base.

The optional [daily research digest](docs/daily-research-digest.md) adds a
cross-report macro/industry selection with original PDF charts to the same
worker. It defaults to disabled and requires an explicit model/access probe
and publication cutover before use.

The repository is the canonical source for code, prompts, tests, and
configuration examples. Credentials, browser profiles, downloaded reports,
runtime state, and machine-specific configuration stay outside Git.

## Pipeline

```text
source scan
  -> immutable candidate plan
  -> plan-bound Playwright/CDP download
  -> archive + manifest reconciliation
  -> text extraction / OCR
  -> direct Codex summary + durable local Markdown / quarantine
  -> ResearchLibrary readable-summary projection + catalog-driven FTS update
  -> Lark document publication + notification outbox
  -> verified document -> Obsidian reading projection (best effort)
```

The important invariant is that browser success is not archive proof. A run is
complete only after the finalizer and manifest account for every planned file.

## Unified runtime

The production scheduler is one macOS user LaunchAgent with `RunAtLoad=true`
and `StartInterval=300`. It invokes the finite command
`zsxq-pipeline tick --config <local-pipeline.toml>`; source times, catch-up
limits, quotas, stage recovery, and notifications are all driven by the same
SQLite-backed pipeline rather than PID files, cron quiet windows, or directory
mtime. See [deployment.md](docs/deployment.md) and the
[cutover runbook](docs/cutover-runbook.md). Schema 5 separates page discovery,
attachment downloads, prepare, publish, projections and notifications into
fenced tasks; see [the runtime contract](docs/durable-task-runtime.md) and
[production-copy rehearsal](docs/recovery-rehearsal-2026-11-17.md).

After an approved merge, run `python scripts/git_workflow.py finish-merge --pr <number>`
on the production Mac. This [one-time deployment](docs/deployment.md) waits for
main CI and idle workers, then verifies the active revision and scheduler.
The pipeline has no background GitHub checks.

## Research evidence discovery

`research_library_index.py upsert` now refreshes the existing `report_search`
FTS when a catalog record changes. A persisted summary can be discovered before
an Obsidian note or Lark publication exists. The writer owns its FTS row through
`report_evidence_state`; legacy note rows, including distinct notes with the same
report ID, remain independently owned. Markdown SHA-256 and file signatures
track replacements, moves and deletions. Missing broker/date can be inferred
from the report filename; import dates are never substituted for report dates.
The accepted Markdown hash, path and catalog identity form a binding. Unattested
content or identity replacements are quarantined as `source_changed`, keeping
the accepted hash; even forced reconciliation cannot approve new bytes. The
summary adapter checks the committed PDF identity and sends the SHA-256 of the
Markdown it just generated (`--expected-source-sha256`). Only this explicit
writer attestation can bind a new summary version to the current catalog report.
This is a catalog binding, not semantic verification against the original PDF.

The scheduled `kb_reconcile_search.py` CLI repairs both notes and catalog sources,
processing all pending updates by default. An operator can explicitly request a
batch with `--max-updates`; scheduled reconciliation does not impose a batch or
subprocess time limit. Catalog reconciliation also runs when the vault
is absent. It records source status (`ready`, `pdf_only`, `files_missing`, `error`, `source_changed`),
remaining updates, oldest waiting timestamp and last successful indexing time.
Errors are retained in `kb-reconcile.json` before a nonzero exit is reported.
`pdf_only` means no searchable Markdown, not full PDF indexing. Daily completion
only skips reconciliation for that day; normal catalog updates remain immediate.
Transient I/O failures retry once on the next writer reconciliation or incremental
refresh, without touching the file or waiting for an additional retry timer.
Markdown size is unrestricted; old size-only quarantines are revisited.
Note metadata matching also uses the complete body and retains every matched
company/theme/subtheme, key-number paragraph and relevant bullet without fixed
list or character caps.
Unsafe/invalid content is quarantined and is not
retried merely because time elapsed. Schema v2 migrates existing writer states;
states without a comparable identity binding remain unknown to readers until
the writer validates the accepted version.

The Mac-files MCP consumer is maintained separately. It must open the database
with `mode=ro` and `query_only=ON`, never import these writer helpers or invoke
schema initialization/reconciliation. FTS is candidate discovery, not evidence:
returned paragraphs must be read and authorized from their current source.

Review and merge the PR, verify the active SHA, then let reconciliation complete.
Monitor source statuses and waiting time; a recent report date alone is not a
coverage check. Validation on database copies does not change production indexes.

## Repository layout

- `scripts/`: download, reconciliation, report-processing, and knowledge-base tools
- `src/zsxq_pipeline/`: durable state, extraction, direct Codex summary, and
  direct lark-cli publication adapters, including the isolated OCR worker
- `deploy/`: sanitized macOS LaunchAgent templates and release deployment tools
- `config/examples/`: sanitized configuration examples
- `tests/`: unit and workflow tests built around synthetic data
- `docs/`: architecture, deployment, and operating conventions
- `.runtime/`: local state and logs; ignored by Git

## Local setup

```bash
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e ".[dev]"
```

Playwright connects to an existing, authorized Chrome for Testing profile.
For an operator-accessible macOS session, set `cft_headless = false` and
`cft_background = true`. The scheduler then launches a real CFT window without
activating it; clicking Chrome for Testing in the Dock brings that same
isolated profile forward for login or inspection.
Install a local browser only if your deployment requires one:

```bash
.venv/bin/playwright install chromium
```

Prepare a Git-ignored unified runtime configuration:

```bash
mkdir -p config/local
cp config/examples/pipeline.example.toml config/local/pipeline.toml
```

Replace every placeholder before a real run. `config/local/` is ignored by
Git. Source job/keyword JSON, browser profiles, lark-cli profile, report
content, and target chat identity stay external to the repository.

The download path uses one authenticated Chrome for Testing CDP session per
immutable source window. It has no model, agent, MCP, or dynamic package
runtime dependency. The digest calls `codex exec` only after text extraction,
with an ephemeral read-only structured-output contract. It creates, fetches,
and authorizes Lark documents as the local `user` identity, then sends group
notifications as the `bot` identity. A legacy-named `LARKSUITE_CLI_CONFIG_DIR`
is only an existing lark-cli profile location, not a runtime dependency.

## Validation

```bash
python scripts/check_repository_hygiene.py
python -m compileall -q src scripts deploy
ruff check src scripts deploy tests
.venv/bin/python -m pytest -q
```

Tests must not require a real ZSXQ login, Feishu identity, downloaded report,
or production directory.

The preflight below only checks locally installed command capabilities; it
does not create a document, send a group message, or run a real model canary.

```bash
codex exec --help
lark-cli docs +create --help
lark-cli docs +update --help
lark-cli docs +fetch --help
lark-cli im +messages-send --help
```

## Source-of-truth policy

- GitHub `main` is the latest accepted source.
- Changes use a branch and pull request after the initial baseline.
- Releases use semantic version tags.
- Production runs a reviewed detached tag or commit SHA from
  `releases/<sha>/current`, never an uncommitted development working tree.
- Runtime truth remains in task logs, manifests, and state outside Git.

See [source-of-truth.md](docs/source-of-truth.md) and
[deployment.md](docs/deployment.md). The runtime recovery contract and the
post-reboot checks are documented in
[runtime-recovery.md](docs/runtime-recovery.md). The required branch,
validation, and Draft-PR process is documented in
[development-workflow.md](docs/development-workflow.md).

## Safety and data rights

Use the automation only with accounts, groups, files, and publishing targets
you are authorized to access. The repository does not include credentials,
session data, downloaded reports, or mechanisms for bypassing source-side
download restrictions.

## Current licensing status

This repository is private and no open-source license is granted yet. Choose
and add a license only when a reviewed subset is ready for public release.
