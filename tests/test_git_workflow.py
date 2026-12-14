from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import pytest

from scripts import git_workflow as workflow
from scripts.check_repository_hygiene import iter_repository_files
from scripts.git_workflow import WorkflowError, select_test_targets, validate_exact_scope


ROOT = Path(__file__).resolve().parents[1]


class GitWorkflowTests(unittest.TestCase):
    def init_repo(self, path: Path) -> None:
        subprocess.run(["git", "init", "-q"], cwd=path, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=path, check=True)
        (path / "tracked.txt").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "add", "tracked.txt"], cwd=path, check=True)
        subprocess.run(["git", "commit", "-qm", "initial"], cwd=path, check=True)

    def test_exact_scope_accepts_all_and_rejects_an_omitted_change(self) -> None:
        with tempfile.TemporaryDirectory() as raw_tmp:
            repo = Path(raw_tmp)
            self.init_repo(repo)
            (repo / "tracked.txt").write_text("changed\n", encoding="utf-8")
            (repo / "new.txt").write_text("new\n", encoding="utf-8")

            self.assertEqual(validate_exact_scope(repo, ["tracked.txt", "new.txt"]), ["new.txt", "tracked.txt"])
            with self.assertRaisesRegex(WorkflowError, "new.txt"):
                validate_exact_scope(repo, ["tracked.txt"])

    def test_hygiene_uses_git_visible_files_and_skips_known_local_excludes(self) -> None:
        with tempfile.TemporaryDirectory() as raw_tmp:
            repo = Path(raw_tmp)
            self.init_repo(repo)
            (repo / "draft.md").write_text("visible\n", encoding="utf-8")
            local_only = repo / "local-only"
            local_only.mkdir()
            (local_only / "config.env").write_text("private\n", encoding="utf-8")
            with (repo / ".git" / "info" / "exclude").open("a", encoding="utf-8") as handle:
                handle.write("local-only/\n")

            visible = {path.relative_to(repo).as_posix() for path in iter_repository_files(repo)}

            self.assertIn("tracked.txt", visible)
            self.assertIn("draft.md", visible)
            self.assertNotIn("local-only/config.env", visible)

    def test_workflow_selects_a_focused_test_for_its_own_changes(self) -> None:
        self.assertEqual(select_test_targets(ROOT, ["scripts/git_workflow.py"]), ["tests/test_git_workflow.py"])

    def test_workflow_maps_direct_download_and_config_changes_to_their_contract_tests(self) -> None:
        self.assertEqual(
            select_test_targets(ROOT, ["src/zsxq_pipeline/download.py"]),
            [
                "tests/test_download_zsxq_plan_file.py",
                "tests/test_finalize_download_batch.py",
                "tests/test_pipeline_browser.py",
                "tests/test_pipeline_download.py",
                "tests/test_pipeline_download_result.py",
                "tests/test_scan_zsxq_download_candidates.py",
            ],
        )
        self.assertEqual(select_test_targets(ROOT, ["src/zsxq_pipeline/config.py"]), ["tests/test_pipeline_cli.py"])


if __name__ == "__main__":
    unittest.main()


def _finish_args(config, wait=0):
    return workflow.build_parser().parse_args([
        "finish-merge", "--pr", "35", "--config", str(config), "--wait-seconds", str(wait),
    ])


def test_refuse_unmerged_or_wrong_base_before_switching(tmp_path, monkeypatch):
    monkeypatch.setattr(workflow, "default_branch", lambda *_: "main")
    monkeypatch.setattr(workflow, "repository_name", lambda *_: workflow.PRODUCTION_REPO)
    monkeypatch.setattr(workflow, "sync_main", lambda *a, **kw: pytest.fail("unexpected sync"))
    for merged, base in [(None, "main"), ("today", "unrelated")]:
        monkeypatch.setattr(workflow, "github", lambda _: {"merged_at": merged, "number": 35, "base": {"ref": base}})
        with pytest.raises(WorkflowError, match="not been merged"):
            workflow.finish_merge(_finish_args(tmp_path), tmp_path)


@pytest.mark.parametrize("changes", [
    {"head_sha": "different"}, {"head_branch": "feature"}, {"event": "pull_request"},
    {"conclusion": "failure"}, {"conclusion": "cancelled"},
])
def test_only_successful_main_push_can_pass_ci(monkeypatch, changes):
    run = dict(head_sha="abc", head_branch="main", event="push", status="completed", conclusion="success")
    monkeypatch.setattr(workflow, "github", lambda _: {"workflow_runs": [run | changes]})
    with pytest.raises(WorkflowError, match="CI did not pass"):
        workflow.wait_for_ci("abc", 0)


def test_ci_timeout_does_not_start_background_work(monkeypatch):
    monkeypatch.setattr(workflow, "github", lambda _: {"workflow_runs": []})
    with pytest.raises(WorkflowError, match="timed out"):
        workflow.wait_for_ci("abc", 0)


def test_finish_waits_for_push_ci_in_the_invoking_process(monkeypatch):
    finished = {"head_sha": "abc", "head_branch": "main", "event": "push",
                "status": "completed", "conclusion": "success"}
    answers = iter([[], [{"status": "in_progress"}], [finished]])
    sleeps = []
    monkeypatch.setattr(workflow, "github", lambda _: {"workflow_runs": next(answers)})
    monkeypatch.setattr(workflow.time, "sleep", sleeps.append)
    workflow.wait_for_ci("abc", workflow.time.monotonic() + 600)
    assert sleeps == [15, 15]


def test_scheduler_requires_the_actual_pipeline_command(tmp_path, monkeypatch):
    lines = ["python", str(tmp_path / "current/scripts/run_zsxq_pipeline.py"), "tick",
             "--config", "config", "run interval = 300 seconds", "last exit code = 0"]
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], 0, "\n".join(lines)))
    workflow.verify_scheduler(tmp_path, "config", "python")
    for i, value in [(1, "other.py"), (4, "other-config"), (5, "run interval = 180 seconds"), (6, "last exit code = 1")]:
        original = lines[i]
        lines[i] = value
        with pytest.raises(WorkflowError, match="LaunchAgent"):
            workflow.verify_scheduler(tmp_path, "config", "python")
        lines[i] = original


def test_finish_merge_with_real_git_installer_and_busy_runtime(tmp_path, monkeypatch, capsys):
    from test_pipeline_installation import _config, _release
    from zsxq_pipeline.lock import held_lock

    tmp_path = tmp_path.resolve()
    origin = _release(tmp_path, "origin")
    workflow.git(origin, "switch", "-C", "main")
    old = workflow.git_output(origin, "rev-parse", "HEAD")
    repo = tmp_path / "checkout"
    workflow.git(tmp_path, "clone", "-q", str(origin), str(repo))
    workflow.git(repo, "switch", "-c", "codex/test-merge")
    workflow.git(origin, "commit", "--allow-empty", "-m", "approved merge")
    sha = workflow.git_output(origin, "rev-parse", "HEAD")
    root = tmp_path / "runtime"
    config = _config(tmp_path, root)
    prior = root / "releases" / old
    prior.mkdir(parents=True)
    current = root / "current"
    current.symlink_to(prior)
    (root / "deployment-manifest.json").write_text(json.dumps({"release_sha": old, "python": sys.executable}))
    monkeypatch.setattr(workflow, "repository_name", lambda _: workflow.PRODUCTION_REPO)
    monkeypatch.setattr(workflow, "PIPELINE_CONFIG", config)
    # A development start reports drift without touching the live version.
    workflow.begin(workflow.build_parser().parse_args(["begin", "--slug", "test-merge"]), repo)
    assert "production differs" in capsys.readouterr().err
    assert current.resolve() == prior
    target = sha
    ci = {"head_sha": sha, "head_branch": "main", "event": "push", "status": "completed", "conclusion": "success"}

    def github(path):
        if path == "pulls/35":
            return {"number": 35, "merged_at": "today", "merge_commit_sha": sha,
                    "base": {"ref": "main", "repo": {"full_name": workflow.PRODUCTION_REPO}}}
        if path == "git/ref/heads/main":
            return {"object": {"sha": target}}
        assert "head_sha=" + sha in path
        return {"workflow_runs": [ci]}

    real = subprocess.run
    installs = []

    def sandbox(argv, **kw):
        if argv[0] == "launchctl":
            assert argv[1] == "print"
            output = "\n".join([sys.executable, str(current / "scripts/run_zsxq_pipeline.py"), "tick",
                                "--config", str(config), "run interval = 300 seconds", "last exit code = 0"])
            return subprocess.CompletedProcess(argv, 0, output)
        if "deploy/install_pipeline_runtime.py" in argv:
            assert str(root) in argv and argv[-2:] == ["--expected-active", old]
            assert workflow.git_output(kw["cwd"], "rev-parse", "HEAD") == sha
            assert workflow.git_output(kw["cwd"], "branch", "--show-current") == ""
            installs.append(sha)
            return real([*argv, "--skip-launchd"], **kw)
        return real(argv, **kw)

    monkeypatch.setattr(workflow, "github", github)
    monkeypatch.setattr(subprocess, "run", sandbox)
    args = _finish_args(config)
    target = "moved"
    with pytest.raises(WorkflowError, match="main changed"):
        workflow.finish_merge(args, repo)
    assert installs == [] and current.resolve() == prior
    target = sha
    with held_lock(root / ".maintenance.lock", shared=True):
        with pytest.raises(WorkflowError, match="timed out waiting for active pipeline workers"):
            workflow.finish_merge(args, repo)
    assert current.resolve() == prior
    assert installs == [sha]
    # A worker that finishes during the wait permits the same invocation to proceed.
    with (root / ".maintenance.lock").open("a") as lock:
        import fcntl
        fcntl.flock(lock, fcntl.LOCK_SH)
        monkeypatch.setattr(workflow.time, "sleep", lambda _: lock.close())
        workflow.finish_merge(_finish_args(config, wait=60), repo)
    assert current.resolve().name == sha == workflow.git_output(repo, "rev-parse", "main")
    assert workflow.active_release(root)["release_sha"] == sha
    workflow.finish_merge(args, repo)
    assert installs == [sha, sha, sha]  # Two busy attempts and a single installation.
    current.unlink()
    current.symlink_to(prior)
    with pytest.raises(WorkflowError, match="rollback"):
        workflow.finish_merge(args, repo)
    assert current.resolve() == prior
