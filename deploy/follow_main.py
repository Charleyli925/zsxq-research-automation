"""One local release check per launchd wake-up. No hooks in the research worker."""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
import fcntl
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import tempfile
import tomllib

REPO = "Charleyli925/zsxq-research-automation"
LABEL = "com.zsxq-research-automation.release"
AGENT = "follow_main.py"
STATUS = "release-status.json"


class ReleaseError(Exception):
    """Only fixed, non-sensitive diagnostics may reach launchd or the status file."""


def run(*args, cwd=None):
    result = subprocess.run(args, cwd=cwd, text=True, capture_output=True, timeout=120,
                            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1"})
    if result.returncode:
        raise ReleaseError(f"{args[0]} failed")
    return result.stdout.strip()


def api(path):
    return json.loads(run("gh", "api", "--hostname", "github.com", f"repos/{REPO}/{path}"))


def main_sha():
    sha = api("git/ref/heads/main")["object"]["sha"]
    if not re.fullmatch("[0-9a-f]{40}", sha):
        raise ReleaseError("invalid main revision")
    return sha


def release_gate(sha):
    pulls = api(f"commits/{sha}/pulls")
    if not any(p.get("merged_at") and p["merge_commit_sha"] == sha and p["base"]["ref"] == "main"
               and p["base"]["repo"]["full_name"] == REPO for p in pulls):
        return "no_merged_pr"
    runs = api(f"actions/workflows/ci.yml/runs?branch=main&event=push&head_sha={sha}&per_page=1")["workflow_runs"]
    if not runs or runs[0]["status"] != "completed":
        return "waiting_ci"
    ci = runs[0]
    if (ci["head_branch"], ci["head_sha"], ci["event"], ci["conclusion"]) != ("main", sha, "push", "success"):
        return "ci_failed"
    return "ready"


def active(root):
    sha = json.loads((root / "deployment-manifest.json").read_bytes())["release_sha"]
    if not re.fullmatch("[0-9a-f]{40}", sha) or (root / "current").resolve(strict=True) != root / "releases" / sha:
        # An operator rollback deliberately leaves the deployment manifest in place.
        raise ReleaseError("release mismatch or rollback, automatic updates paused")
    return sha


def checkout(path, old, sha):
    # Use an isolated clone. Never fetch into, switch or reset a developer branch.
    run("git", "-c", "credential.helper=", "-c", "credential.https://github.com.helper=!gh auth git-credential",
        "clone", "--quiet", "--no-checkout", "--single-branch", "--branch", "main", "--no-tags",
        f"https://github.com/{REPO}.git", str(path))
    if run("git", "rev-parse", "HEAD", cwd=path) != sha:
        return False
    run("git", "merge-base", "--is-ancestor", old, sha, cwd=path)
    run("git", "checkout", "--quiet", "--detach", sha, cwd=path)
    return True


def install(path, root, config, old, sha):
    # The installer takes the real maintenance + pipeline locks, checks claimed
    # tasks again under lock, snapshots SQLite and activates only after doctor.
    result = subprocess.run(
        [sys.executable, str(path / "deploy/install_pipeline_runtime.py"), "install", "--apply",
         "--release-root", str(path), "--runtime-root", str(root), "--config", str(config),
         "--expected-active", old],
        cwd=path, capture_output=True, text=True,
    )
    if result.returncode:
        if "wait for idle" in result.stderr or "claimed tasks remain" in result.stderr:
            return "waiting_idle"
        raise ReleaseError("installation failed")
    if not json.loads(result.stdout)["activated"] or active(root) != sha:
        raise ReleaseError("activation verification failed")
    return "deployed"


def follow(root, config, report):
    old = report["active"] = active(root)
    sha = report["target"] = main_sha()
    if old == sha:
        return "current"
    gate = release_gate(sha)
    if gate != "ready":
        return gate
    with tempfile.TemporaryDirectory(prefix="release-check-", dir=root) as tmp:
        path = Path(tmp) / "checkout"
        if not checkout(path, old, sha) or main_sha() != sha or active(root) != old:
            return "superseded"
        result = install(path, root, config, old, sha)
        report["active"] = active(root)
        return result


def atomic_write(path, content):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        stream.write(content)
    os.replace(stream.name, path)


def enable(root, config):
    active(root)
    agent = root / AGENT
    agents = Path.home() / "Library/LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    plist = agents / f"{LABEL}.plist"
    program = [sys.executable, str(agent), "--config", str(config)]
    if plist.exists() and plistlib.loads(plist.read_bytes())["ProgramArguments"][1:3] != program[1:3]:
        raise ReleaseError("another program owns this LaunchAgent")
    payload = {
        "Label": LABEL, "ProgramArguments": program, "StartInterval": 180, "RunAtLoad": True,
        "EnvironmentVariables": {"HOME": str(Path.home()), "NO_PROXY": "localhost,127.0.0.1",
                                 "PATH": f"/opt/homebrew/bin:/usr/local/bin:{Path(sys.executable).parent}:/usr/bin:/bin:/usr/sbin:/sbin"},
    }
    domain = f"gui/{os.getuid()}"
    # A running check may be installing. Never boot it out during activation.
    loaded = subprocess.run(["launchctl", "print", f"{domain}/{LABEL}"], capture_output=True).returncode == 0
    if loaded and (not plist.exists() or plistlib.loads(plist.read_bytes()) != payload):
        raise ReleaseError("stop the existing release agent while idle before changing its arguments")
    atomic_write(agent, Path(__file__).read_bytes())
    if not loaded:
        atomic_write(plist, plistlib.dumps(payload))
        run("launchctl", "bootstrap", domain, str(plist))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--enable", action="store_true", help="Install the local release LaunchAgent once.")
    args = parser.parse_args()
    config = args.config.expanduser().resolve(strict=True)
    root = Path(tomllib.loads(config.read_text())["runtime"]["root"]).expanduser().resolve(strict=True)
    with (root / ".release.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 1 if args.enable else 0
        if args.enable:
            enable(root, config)
            return 0
        report = {"checked_at": datetime.now(UTC).isoformat()}
        try:
            report["state"] = follow(root, config, report)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, ReleaseError) as exc:
            report.update(state="error", reason=str(exc) if isinstance(exc, ReleaseError) else type(exc).__name__)
        atomic_write(root / STATUS, json.dumps(report, sort_keys=True).encode())
        return int(report["state"] in {"error", "ci_failed", "no_merged_pr"})


if __name__ == "__main__":
    raise SystemExit(main())
