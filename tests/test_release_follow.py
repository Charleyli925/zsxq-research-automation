"""Exercise the release agent without touching the user's checkout or launchd."""
import importlib.util
import json
from pathlib import Path
import plistlib
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("follow_main", ROOT / "deploy/follow_main.py")
agent = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(agent)

OLD = "a" * 40
NEW = "b" * 40


def runtime(tmp_path):
    old = tmp_path / "releases" / OLD
    old.mkdir(parents=True)
    (tmp_path / "current").symlink_to(old)
    (tmp_path / "deployment-manifest.json").write_text(json.dumps({"release_sha": OLD}))
    return tmp_path


def github(monkeypatch, *, sha=NEW, merged=True, **job):
    def api(path):
        if path.startswith("git/ref/"):
            return {"object": {"sha": sha}}
        if path.endswith("/pulls"):
            return [{"merged_at": "today" if merged else None, "merge_commit_sha": NEW,
                     "base": {"ref": "main", "repo": {"full_name": agent.REPO}}}]
        assert f"head_sha={NEW}" in path
        return {"workflow_runs": [dict({"head_branch": "main", "head_sha": NEW, "event": "push",
                                       "conclusion": "success", "status": "completed"}, **job)]}
    monkeypatch.setattr(agent, "api", api)


@pytest.mark.parametrize(("options", "expected"), [
    ({"sha": OLD}, "current"), ({"merged": False}, "no_merged_pr"),
    ({"status": "in_progress"}, "waiting_ci"), ({"head_sha": OLD}, "ci_failed"),
    ({"event": "pull_request"}, "ci_failed"), ({"conclusion": "cancelled"}, "ci_failed"),
    ({"conclusion": "failure"}, "ci_failed"),
])
def test_only_merged_green_main_can_reach_installer(tmp_path, monkeypatch, options, expected):
    github(monkeypatch, **options)
    monkeypatch.setattr(agent, "checkout", lambda *_: pytest.fail("unexpected checkout"))
    assert agent.follow(runtime(tmp_path), tmp_path / "config", {}) == expected


def test_does_not_reverse_manual_rollback(tmp_path):
    root = runtime(tmp_path)
    (root / "deployment-manifest.json").write_text(json.dumps({"release_sha": NEW}))
    with pytest.raises(agent.ReleaseError, match="rollback"):
        agent.active(root)


def test_moving_main_and_busy_runtime_retry_without_switch(tmp_path, monkeypatch):
    root = runtime(tmp_path)
    github(monkeypatch)
    monkeypatch.setattr(agent, "checkout", lambda *_: True)
    tips = iter([NEW, OLD, NEW, NEW])
    monkeypatch.setattr(agent, "main_sha", lambda: next(tips))
    assert agent.follow(root, root / "cfg", {}) == "superseded"
    monkeypatch.setattr(agent.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        [], 2, "", "claimed tasks remain"))
    assert agent.follow(root, root / "cfg", {}) == "waiting_idle"
    assert agent.active(root) == OLD


def test_agent_uses_a_persistent_copy_without_developer_checkout(tmp_path, monkeypatch):
    root = runtime(tmp_path)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(agent.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], 1))
    calls = []
    monkeypatch.setattr(agent, "run", lambda *args: calls.append(args))
    agent.enable(root, root / "config.toml")
    assert calls[0][:2] == ("launchctl", "bootstrap")
    plist = plistlib.loads(Path(calls[0][-1]).read_bytes())
    assert plist["StartInterval"] == 180 and plist["RunAtLoad"]
    assert Path(plist["ProgramArguments"][1]).read_bytes() == Path(agent.__file__).read_bytes()
    assert "--enable" not in plist["ProgramArguments"]


def test_verified_install_runs_once_and_records_the_new_sha(tmp_path, monkeypatch):
    root = runtime(tmp_path)
    github(monkeypatch)
    monkeypatch.setattr(agent, "checkout", lambda *_: True)
    calls = []

    def switch(argv, **kwargs):
        calls.append(argv)
        new = root / "releases" / NEW
        new.mkdir()
        (root / "current").unlink()
        (root / "current").symlink_to(new)
        (root / "deployment-manifest.json").write_text(json.dumps({"release_sha": NEW}))
        return subprocess.CompletedProcess(argv, 0, '{"activated": true}', "")

    monkeypatch.setattr(agent.subprocess, "run", switch)
    report = {}
    assert agent.follow(root, root / "cfg", report) == "deployed"
    assert report["active"] == report["target"] == NEW
    assert agent.follow(root, root / "cfg", report) == "current"
    assert len(calls) == 1 and calls[0][-2:] == ["--expected-active", OLD]
