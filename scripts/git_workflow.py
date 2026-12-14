#!/usr/bin/env python3
"""Guarded local branch, verification, and Draft-PR workflow.

The script automates repeatable Git mechanics and preserves human review and
merge approval. Only finish-merge can deploy an already merged PR.
``publish`` requires an explicit, exact file list.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path, PurePosixPath
from typing import Iterable, Sequence


class WorkflowError(RuntimeError):
    """A safe workflow precondition was not met."""


BRANCH_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")
PRODUCTION_REPO = "Charleyli925/zsxq-research-automation"
PIPELINE_CONFIG = Path.home() / ".config/zsxq-research-automation/pipeline.toml"


def run_command(
    command: Sequence[str],
    *,
    cwd: Path,
    capture: bool = False,
    check: bool = True,
    announce: bool = True,
) -> subprocess.CompletedProcess[str]:
    if announce:
        print("+ " + shlex.join([str(item) for item in command]), flush=True)
    completed = subprocess.run(
        [str(item) for item in command],
        cwd=cwd,
        capture_output=capture,
        text=True,
        check=False,
    )
    if check and completed.returncode != 0:
        details = "\n".join(part.strip() for part in (completed.stdout, completed.stderr) if part.strip())
        raise WorkflowError(
            f"command failed ({completed.returncode}): {shlex.join([str(item) for item in command])}\n{details}"
        )
    return completed


def resolve_repo(path: Path) -> Path:
    candidate = path.expanduser().resolve()
    completed = run_command(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=candidate,
        capture=True,
        announce=False,
    )
    return Path(completed.stdout.strip()).resolve()


def git(repo: Path, *args: str, capture: bool = False, check: bool = True, announce: bool = True) -> subprocess.CompletedProcess[str]:
    return run_command(["git", *args], cwd=repo, capture=capture, check=check, announce=announce)


def git_output(repo: Path, *args: str) -> str:
    return git(repo, *args, capture=True, announce=False).stdout.strip()


def git_null_paths(repo: Path, *args: str) -> set[str]:
    completed = subprocess.run(["git", *args], cwd=repo, capture_output=True, check=False)
    if completed.returncode != 0:
        raise WorkflowError(f"could not inspect changed files: {shlex.join(['git', *args])}")
    return {
        item.decode("utf-8", errors="surrogateescape")
        for item in completed.stdout.split(b"\0")
        if item
    }


def current_branch(repo: Path) -> str:
    branch = git_output(repo, "branch", "--show-current")
    if not branch:
        raise WorkflowError("HEAD is detached; switch to a named branch before using this workflow")
    return branch


def require_clean_worktree(repo: Path) -> None:
    status = git(repo, "status", "--porcelain=v1", "--untracked-files=all", capture=True, announce=False).stdout
    if status.strip():
        raise WorkflowError(
            "working tree is not clean. Commit, stash, or explicitly resolve these files before continuing:\n"
            + status.rstrip()
        )


def default_branch(repo: Path, configured: str | None) -> str:
    if configured:
        return configured
    result = git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", capture=True, check=False, announce=False)
    if result.returncode == 0 and result.stdout.strip().startswith("refs/remotes/origin/"):
        return result.stdout.strip().rsplit("/", 1)[-1]
    return "main"


def ensure_slug(slug: str) -> str:
    normalized = slug.strip().lower()
    if not BRANCH_SLUG.fullmatch(normalized):
        raise WorkflowError("slug must use lowercase letters, digits, and hyphens (2-64 characters)")
    return normalized


def branch_exists(repo: Path, branch: str) -> bool:
    return git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False, announce=False).returncode == 0


def is_ancestor(repo: Path, older: str, newer: str) -> bool:
    return git(repo, "merge-base", "--is-ancestor", older, newer, check=False, announce=False).returncode == 0


def remote_branch_exists(repo: Path, branch: str) -> bool:
    return git(repo, "show-ref", "--verify", "--quiet", f"refs/remotes/origin/{branch}", check=False, announce=False).returncode == 0


def normalize_include_path(raw_path: str) -> str:
    value = raw_path.strip().replace(os.sep, "/")
    path = PurePosixPath(value)
    if not value or path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise WorkflowError(f"--include must be a repository-relative file path: {raw_path!r}")
    return path.as_posix()


def validate_exact_scope(repo: Path, raw_paths: Iterable[str]) -> list[str]:
    """Require the requested paths to match the complete non-ignored change set."""
    requested = {normalize_include_path(path) for path in raw_paths}
    if not requested:
        raise WorkflowError("publish needs at least one --include path")

    staged = git_null_paths(repo, "diff", "--cached", "--name-only", "-z")
    if staged:
        raise WorkflowError(
            "the index already contains staged changes; unstage/review them before using publish:\n"
            + "\n".join(sorted(staged))
        )

    changed = git_null_paths(repo, "diff", "--name-only", "-z")
    changed |= git_null_paths(repo, "ls-files", "--others", "--exclude-standard", "-z")
    unselected = changed - requested
    missing = requested - changed
    if unselected or missing:
        messages: list[str] = ["--include must exactly match every non-ignored changed file."]
        if unselected:
            messages.append("changed but not selected:\n" + "\n".join(sorted(unselected)))
        if missing:
            messages.append("selected but not changed:\n" + "\n".join(sorted(missing)))
        raise WorkflowError("\n".join(messages))

    for path in sorted(requested):
        ignored = git(repo, "check-ignore", "-q", "--", path, check=False, announce=False).returncode == 0
        if ignored:
            raise WorkflowError(f"refusing to stage ignored local file: {path}")
    return sorted(requested)


def chosen_python(repo: Path, configured: str | None) -> str:
    if configured:
        return configured
    virtualenv_python = repo / ".venv" / "bin" / "python"
    if virtualenv_python.is_file() and os.access(virtualenv_python, os.X_OK):
        return str(virtualenv_python)
    return sys.executable


def select_test_targets(repo: Path, changed_paths: Iterable[str]) -> list[str]:
    """Choose the smallest relevant test set; CI remains the full-suite gate."""
    changed = set(changed_paths)
    explicit_tests = sorted(
        path for path in changed if path.startswith("tests/") and path.endswith(".py") and (repo / path).is_file()
    )
    if explicit_tests:
        return explicit_tests

    targets: set[str] = set()
    require_full_suite = False
    for path in changed:
        if path in {"scripts/git_workflow.py", "scripts/check_repository_hygiene.py", "AGENTS.md", "docs/development-workflow.md"}:
            targets.add("tests/test_git_workflow.py")
        elif path.startswith("deploy/"):
            targets.update({"tests/test_pipeline_installation.py", "tests/test_pipeline_cutover.py"})
        elif path in {
            "scripts/scan_zsxq_download_candidates.py",
            "scripts/download_zsxq_plan_file.py",
            "scripts/finalize_download_batch.py",
            "src/zsxq_pipeline/browser.py",
            "src/zsxq_pipeline/download.py",
        }:
            targets.update(
                {
                    "tests/test_pipeline_browser.py",
                    "tests/test_pipeline_download.py",
                    "tests/test_pipeline_download_result.py",
                    "tests/test_scan_zsxq_download_candidates.py",
                    "tests/test_download_zsxq_plan_file.py",
                    "tests/test_finalize_download_batch.py",
                }
            )
        elif path in {"src/zsxq_pipeline/extract.py", "src/zsxq_pipeline/extractor_worker.py"}:
            targets.update({"tests/test_pipeline_extract.py", "tests/test_extract_pdf_text.py"})
        elif path in {"src/zsxq_pipeline/cli.py", "src/zsxq_pipeline/config.py"}:
            targets.add("tests/test_pipeline_cli.py")
        elif path.endswith((".py", ".sh")):
            candidate = f"tests/test_{Path(path).stem}.py"
            if (repo / candidate).is_file():
                targets.add(candidate)
            else:
                require_full_suite = True

    if require_full_suite:
        return ["-q"]
    return sorted(target for target in targets if (repo / target).is_file())


def run_local_checks(repo: Path, python_bin: str, changed_paths: Iterable[str]) -> None:
    shell_files = sorted(path for path in changed_paths if path.endswith(".sh") and (repo / path).is_file())
    if shell_files:
        run_command(["bash", "-n", *shell_files], cwd=repo)
    run_command([python_bin, "scripts/check_repository_hygiene.py"], cwd=repo)
    test_targets = select_test_targets(repo, changed_paths)
    if not test_targets:
        print("No behavior test is needed for this documentation-only change.")
        return
    if test_targets == ["-q"]:
        print("No focused test mapping is available; running the full suite.")
        run_command([python_bin, "-m", "pytest", "-q"], cwd=repo)
        return
    run_command([python_bin, "-m", "pytest", "-q", *test_targets], cwd=repo)


def repository_name(repo: Path) -> str:
    remote = git_output(repo, "remote", "get-url", "origin")
    match = re.search(r"github\.com[/:]([^/]+)/(.+?)(?:\.git)?$", remote)
    if not match:
        raise WorkflowError(f"cannot derive GitHub repository from origin remote: {remote}")
    return f"{match.group(1)}/{match.group(2)}"


def existing_pr(repo: Path, repo_name: str, branch: str) -> dict[str, object] | None:
    result = run_command(
        ["gh", "pr", "list", "--repo", repo_name, "--head", branch, "--state", "open", "--json", "number,url,isDraft"],
        cwd=repo,
        capture=True,
    )
    try:
        records = json.loads(result.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise WorkflowError(f"GitHub CLI returned invalid PR data: {exc}") from exc
    return records[0] if records else None


def begin(args: argparse.Namespace, repo: Path) -> None:
    require_clean_worktree(repo)
    base = default_branch(repo, args.base)
    desired_branch = f"codex/{ensure_slug(args.slug)}"
    git(repo, "fetch", "origin", "--prune")
    if PIPELINE_CONFIG.is_file() and base == "main":
        try:
            show_release(repo, PIPELINE_CONFIG)
        except (WorkflowError, OSError, ValueError, KeyError) as exc:
            print(f"WARNING: could not verify production ({exc}). No deployment attempted.", file=sys.stderr)
    branch = current_branch(repo)
    if branch == desired_branch:
        print(f"Already on {desired_branch}; continuing this feature branch.")
        return
    if branch_exists(repo, desired_branch):
        raise WorkflowError(f"branch already exists: {desired_branch}; switch to it explicitly to resume its work")
    if branch != base:
        git(repo, "switch", base)
    git(repo, "pull", "--ff-only", "origin", base)
    git(repo, "switch", "-c", desired_branch)
    print(f"Created {desired_branch} from the latest origin/{base}.")


def sync_main(args: argparse.Namespace, repo: Path, *, expected: str | None = None) -> None:
    require_clean_worktree(repo)
    base = default_branch(repo, args.base)
    git(repo, "fetch", "origin", "--prune")
    target = git_output(repo, "rev-parse", f"origin/{base}")
    if expected and target != expected:
        raise WorkflowError("origin/main has moved beyond the requested merge; review the new tip")
    if current_branch(repo) != base:
        git(repo, "switch", base)
    git(repo, "merge", "--ff-only", target)
    if git_output(repo, "rev-parse", "HEAD") != target:
        raise WorkflowError(f"local {base} is not identical to origin/{base} after fast-forward sync")
    print(f"Local {base} is clean and current with origin/{base}.")


def runtime_root(config: Path) -> Path:
    root = Path(tomllib.loads(config.read_text())["runtime"]["root"]).expanduser()
    if not root.is_absolute():
        raise WorkflowError("runtime.root must be absolute")
    return root.resolve(strict=True)


def active_release(root: Path) -> dict:
    manifest = json.loads((root / "deployment-manifest.json").read_bytes())
    sha = manifest["release_sha"]
    if not re.fullmatch("[0-9a-f]{40}", sha) or (root / "current").resolve(strict=True) != root / "releases" / sha:
        raise WorkflowError("production manifest and current disagree; check for a manual rollback")
    return manifest


def show_release(repo: Path, config: Path) -> None:
    active = active_release(runtime_root(config))["release_sha"]
    main = git_output(repo, "rev-parse", "origin/main")
    print(f"origin/main={main} production={active}")
    if active != main:
        print("WARNING: production differs from origin/main. Check the approved PR and any release hold.", file=sys.stderr)


def github(path: str) -> dict:
    result = subprocess.run(
        ["gh", "api", "--hostname", "github.com", f"repos/{PRODUCTION_REPO}/{path}"],
        text=True, capture_output=True, timeout=60,
    )
    if result.returncode:
        raise WorkflowError("GitHub lookup failed; check connectivity and gh authentication")
    return json.loads(result.stdout)


def wait_for_retry(reason: str, deadline: float) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise WorkflowError(f"timed out waiting for {reason}; resume with the same finish-merge command")
    print(f"Waiting for {reason}...", flush=True)
    time.sleep(min(15, remaining))


def wait_for_ci(sha: str, deadline: float) -> None:
    while True:
        runs = github(f"actions/workflows/ci.yml/runs?branch=main&event=push&head_sha={sha}&per_page=1")["workflow_runs"]
        if runs and runs[0]["status"] == "completed":
            run = runs[0]
            if (run["head_sha"], run["head_branch"], run["event"], run["conclusion"]) != (sha, "main", "push", "success"):
                raise WorkflowError("main CI did not pass for the requested merge")
            return
        wait_for_retry("main CI", deadline)


def verify_scheduler(root: Path, config: Path, python: str) -> None:
    job = subprocess.run(
        ["launchctl", "print", f"gui/{os.getuid()}/com.zsxq-research-automation.pipeline"],
        capture_output=True, text=True, timeout=15,
    )
    lines = [line.strip() for line in job.stdout.splitlines()]
    expected = [python, str(root / "current/scripts/run_zsxq_pipeline.py"), "tick", "--config", str(config)]
    if job.returncode or not any(lines[i:i + len(expected)] == expected for i, line in enumerate(lines) if line == python):
        raise WorkflowError("pipeline LaunchAgent is missing or points to a different command")
    last_exit = next((line.split(" = ", 1)[1] for line in lines if line.startswith("last exit code = ")), "")
    if "run interval = 300 seconds" not in lines or last_exit not in {"0", "(never exited)"}:
        raise WorkflowError("check the pipeline LaunchAgent schedule and last exit status")
    print(f"Pipeline LaunchAgent loaded, last exit {last_exit}.")


def finish_merge(args: argparse.Namespace, repo: Path) -> None:
    if args.pr < 1 or default_branch(repo, args.base) != "main" or repository_name(repo) != PRODUCTION_REPO:
        raise WorkflowError("finish-merge requires a positive PR number and the production main branch")
    pr = github(f"pulls/{args.pr}")
    if (not pr.get("merged_at") or pr["number"] != args.pr or pr["base"]["ref"] != "main"
            or pr["base"]["repo"]["full_name"] != PRODUCTION_REPO):
        raise WorkflowError("the requested PR has not been merged into this repository's main branch")
    sha = pr["merge_commit_sha"]
    if not re.fullmatch("[0-9a-f]{40}", sha):
        raise WorkflowError("invalid PR merge revision")
    sync_main(args, repo, expected=sha)
    config = args.config.expanduser().resolve(strict=True)
    root = runtime_root(config)
    manifest = active_release(root)
    old, python = manifest["release_sha"], manifest["python"]
    if not is_ancestor(repo, old, sha):
        raise WorkflowError("production cannot fast-forward to the requested merge")
    deadline = time.monotonic() + args.wait_seconds
    wait_for_ci(sha, deadline)
    if old != sha:
        # Install only tracked bytes from the approved commit, including when
        # the developer checkout contains ignored machine-specific files.
        with tempfile.TemporaryDirectory(prefix="finish-merge-") as temporary:
            path = Path(temporary).resolve() / "checkout"
            git(repo, "clone", "--quiet", "--no-local", "--no-checkout", "--single-branch",
                "--branch", "main", str(repo), str(path))
            git(path, "checkout", "--quiet", "--detach", sha)
            while True:
                if github("git/ref/heads/main")["object"]["sha"] != sha:
                    raise WorkflowError("main changed during the release; refusing to install an older revision")
                result = subprocess.run(
                    [python, "deploy/install_pipeline_runtime.py", "install", "--apply",
                     "--release-root", str(path), "--runtime-root", str(root), "--config", str(config),
                     "--expected-active", old],
                    cwd=path, text=True, capture_output=True,
                    env={**os.environ, "PATH": f"/opt/homebrew/bin:/usr/local/bin:{Path(python).parent}:/usr/bin:/bin:/usr/sbin:/sbin"},
                )
                if result.returncode == os.EX_TEMPFAIL:
                    wait_for_retry("active pipeline workers", deadline)
                    continue
                if result.returncode or not json.loads(result.stdout)["activated"]:
                    raise WorkflowError(f"release installer failed: {result.stderr.strip()}")
                break
    if active_release(root)["release_sha"] != sha:
        raise WorkflowError("production does not match the approved merge")
    verify_scheduler(root, config, python)
    print(f"Verified production for merged PR #{args.pr} at {sha}.")


def publish(args: argparse.Namespace, repo: Path) -> None:
    branch = current_branch(repo)
    if not branch.startswith("codex/"):
        raise WorkflowError("publish only runs from a codex/* feature branch")
    base = default_branch(repo, args.base)
    git(repo, "fetch", "origin", "--prune")
    include_paths = validate_exact_scope(repo, args.include)

    python_bin = chosen_python(repo, args.python)
    if args.skip_checks:
        print("WARNING: local verification skipped by explicit --skip-checks.")
    else:
        run_local_checks(repo, python_bin, include_paths)

    git(repo, "add", "--", *include_paths)
    git(repo, "diff", "--cached", "--check")
    if git(repo, "diff", "--cached", "--quiet", check=False, announce=False).returncode == 0:
        raise WorkflowError("nothing was staged after validating the requested scope")
    git(repo, "commit", "-m", args.title)

    git(repo, "fetch", "origin", "--prune")
    rebased = False
    if not is_ancestor(repo, f"origin/{base}", "HEAD"):
        git(repo, "rebase", f"origin/{base}")
        rebased = True
    if rebased and not args.skip_checks:
        print("Rebase completed; re-running local verification against the latest base.")
        run_local_checks(repo, python_bin, include_paths)

    push_args = ("push", "-u", "origin", branch)
    if rebased and remote_branch_exists(repo, branch):
        # Rewriting a Draft PR after incorporating the latest main is safe only
        # with a lease: never overwrite remote work we did not fetch.
        push_args = ("push", "--force-with-lease", "-u", "origin", branch)
    git(repo, *push_args)
    run_command(["gh", "auth", "status"], cwd=repo)
    repo_name = repository_name(repo)
    pr = existing_pr(repo, repo_name, branch)
    if pr:
        print(f"Existing PR retained: {pr.get('url')} (draft={pr.get('isDraft')})")
        return

    body = (
        Path(args.body_file).read_text(encoding="utf-8")
        if args.body_file
        else "\n".join(
            [
                "## Summary",
                "",
                args.title,
                "",
                "## Validation",
                "",
                "- Focused local shell syntax, repository hygiene, and relevant pytest checks passed.",
                "- GitHub CI runs the complete test suite before human review and merge.",
                "",
                "## Review",
                "",
                "This is a Draft PR. Merge only after GitHub CI passes and a human review approves it.",
            ]
        )
    )
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".md", delete=False) as handle:
        handle.write(body)
        body_path = Path(handle.name)
    try:
        run_command(
            [
                "gh",
                "pr",
                "create",
                "--repo",
                repo_name,
                "--base",
                base,
                "--head",
                branch,
                "--draft",
                "--title",
                args.title,
                "--body-file",
                str(body_path),
            ],
            cwd=repo,
        )
    finally:
        body_path.unlink(missing_ok=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Guarded local Git and Draft-PR workflow.")
    parser.add_argument("--repo", default=".", help="repository directory (default: current directory)")
    parser.add_argument("--base", default=None, help="base branch (default: origin's default branch, or main)")
    subparsers = parser.add_subparsers(dest="command", required=True)

    begin_parser = subparsers.add_parser("begin", help="sync the base branch and create/resume a codex/* branch")
    begin_parser.add_argument("--slug", required=True, help="feature slug; branch becomes codex/<slug>")

    subparsers.add_parser("sync-main", help="fast-forward the local base branch after an approved merge")
    status = subparsers.add_parser("release-status", help="compare origin/main with production without deploying")
    status.add_argument("--config", type=Path, default=PIPELINE_CONFIG)
    finish = subparsers.add_parser("finish-merge", help="sync, deploy and verify an already merged PR")
    finish.add_argument("--pr", type=int, required=True)
    finish.add_argument("--config", type=Path, default=PIPELINE_CONFIG)
    finish.add_argument("--wait-seconds", type=int, default=1800, help="foreground wait budget for CI and idle workers")

    publish_parser = subparsers.add_parser("publish", help="verify, exactly stage, commit, push, and open a Draft PR")
    publish_parser.add_argument("--title", required=True, help="commit and PR title")
    publish_parser.add_argument(
        "--include",
        action="append",
        required=True,
        help="one exact repository-relative changed file; repeat for every file",
    )
    publish_parser.add_argument("--body-file", help="optional Markdown file for the Draft PR body")
    publish_parser.add_argument("--python", help="Python interpreter for local checks (default: .venv/bin/python)")
    publish_parser.add_argument(
        "--skip-checks",
        action="store_true",
        help="emergency escape hatch; normal development must not use this",
    )
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        repo = resolve_repo(Path(args.repo))
        if args.command == "begin":
            begin(args, repo)
        elif args.command == "sync-main":
            sync_main(args, repo)
        elif args.command == "release-status":
            git(repo, "fetch", "origin", "--prune")
            show_release(repo, args.config.expanduser())
        elif args.command == "finish-merge":
            finish_merge(args, repo)
        else:
            publish(args, repo)
    except (WorkflowError, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
        if args.command == "finish-merge":
            print("Production deployment unverified. Check the active SHA before resuming.", file=sys.stderr)
        print(f"git_workflow: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
