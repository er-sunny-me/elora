"""Self-update: Rose pulls her own latest code and restarts.

Flow (driven by the ``self_update`` tool):
  check  -> git fetch, report how many commits behind origin/main we are
  update -> refuse on a dirty tree, fast-forward pull, reinstall deps if
            requirements.txt changed, then schedule a restart: a fresh
            ``app.py --replace`` process is spawned detached and stops this
            one (the app already knows how to replace a running instance).

Nothing here ever force-pulls, rebases, or discards local changes. If the
tree is dirty or history diverged, the user is told exactly why and the
update stops.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional


def repo_root() -> Path:
    """Git root of this install (src/core/self_update.py -> repo)."""
    return Path(__file__).resolve().parents[2]


def _git(repo: Path, *args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _head(repo: Path) -> str:
    r = _git(repo, "rev-parse", "--short", "HEAD")
    return r.stdout.strip() if r.returncode == 0 else ""


def _dirty_files(repo: Path) -> List[str]:
    r = _git(repo, "status", "--porcelain")
    if r.returncode != 0:
        return []
    return [line[3:].strip() for line in r.stdout.splitlines() if line.strip()]


def check(repo: Optional[Path] = None) -> Dict[str, Any]:
    """Fetch and report update availability without changing code."""
    repo = repo or repo_root()
    if not (repo / ".git").exists():
        return {"ok": False, "error": f"Not a git checkout: {repo}"}
    fetch = _git(repo, "fetch", "origin", "main", timeout=180)
    if fetch.returncode != 0:
        return {"ok": False, "error": f"git fetch failed: {fetch.stderr.strip()[:300]}"}
    behind = _git(repo, "rev-list", "--count", "HEAD..origin/main")
    count = int(behind.stdout.strip() or 0) if behind.returncode == 0 else 0
    subjects: List[str] = []
    if count:
        log = _git(repo, "log", "--format=%s", "HEAD..origin/main")
        subjects = [s for s in log.stdout.splitlines() if s.strip()][:20]
    return {
        "ok": True,
        "currentCommit": _head(repo),
        "behindBy": count,
        "updateAvailable": count > 0,
        "incomingCommits": subjects,
        "dirtyFiles": _dirty_files(repo),
    }


def update(repo: Optional[Path] = None, python_exe: Optional[str] = None) -> Dict[str, Any]:
    """Fast-forward to origin/main; reinstall deps if requirements changed.

    Does NOT restart — the caller schedules that after reporting, so the
    agent can tell the user what happened before the process goes away.
    """
    repo = repo or repo_root()
    info = check(repo)
    if not info.get("ok"):
        return info
    if not info["updateAvailable"]:
        return {**info, "updated": False, "message": "Already on the latest version."}
    if info["dirtyFiles"]:
        return {
            **info,
            "updated": False,
            "error": (
                "Local changes present, update stopped so nothing is lost: "
                + ", ".join(info["dirtyFiles"][:10])
            ),
        }
    old = info["currentCommit"]
    pull = _git(repo, "pull", "--ff-only", "origin", "main", timeout=300)
    if pull.returncode != 0:
        return {
            **info,
            "updated": False,
            "error": f"git pull failed: {(pull.stderr or pull.stdout).strip()[:300]}",
        }
    changed = _git(repo, "diff", "--name-only", f"{old}..HEAD")
    changed_files = [f for f in changed.stdout.splitlines() if f.strip()]
    deps_updated = False
    deps_error = ""
    if "requirements.txt" in changed_files:
        pip = subprocess.run(
            [python_exe or sys.executable, "-m", "pip", "install", "-r",
             str(repo / "requirements.txt")],
            capture_output=True, text=True, timeout=900, check=False,
        )
        deps_updated = pip.returncode == 0
        if not deps_updated:
            deps_error = (pip.stderr or pip.stdout).strip()[-300:]
    return {
        "ok": True,
        "updated": True,
        "fromCommit": old,
        "toCommit": _head(repo),
        "commitsApplied": info["incomingCommits"],
        "changedFiles": changed_files[:50],
        "dependenciesUpdated": deps_updated,
        "dependenciesError": deps_error,
        "restartRequired": True,
    }


def schedule_restart(delay_seconds: float = 4.0) -> Dict[str, Any]:
    """Spawn a replacement app process after a delay; it stops this one.

    The delay lets the agent speak the update result first. The new process
    uses the app's own --replace flag, which terminates the old PID and
    takes over the same ports.
    """
    repo = repo_root()
    app_py = repo / "app.py"
    if not app_py.exists():
        return {"ok": False, "error": f"app.py not found at {app_py}"}
    argv = [sys.executable, str(app_py), "--replace", "--no-browser"]
    # Preserve the ports/tray mode this instance was started with.
    orig = sys.argv[1:]
    for flag in ("--port", "--ws-port"):
        if flag in orig:
            i = orig.index(flag)
            if i + 1 < len(orig):
                argv += [flag, orig[i + 1]]
    if "--tray" in orig:
        argv.append("--tray")

    def _spawn() -> None:
        time.sleep(delay_seconds)
        kwargs: Dict[str, Any] = {
            "cwd": str(repo),
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "stdin": subprocess.DEVNULL,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = (
                subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
            )
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen(argv, **kwargs)

    threading.Thread(target=_spawn, daemon=True, name="RoseSelfUpdateRestart").start()
    return {"ok": True, "restartScheduledInSeconds": delay_seconds, "command": argv}
