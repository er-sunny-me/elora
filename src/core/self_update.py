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


def _no_window() -> Dict[str, Any]:
    """Console apps (git/pip) spawned from pythonw flash a black window
    each unless CREATE_NO_WINDOW is set — an update check alone runs git
    ~5 times, which reads as PowerShell spam on screen (11 Dec 2026)."""
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def _git(repo: Path, *args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        **_no_window(),
    )


def _head(repo: Path) -> str:
    r = _git(repo, "rev-parse", "--short", "HEAD")
    return r.stdout.strip() if r.returncode == 0 else ""


def _dirty_files(repo: Path) -> List[str]:
    r = _git(repo, "status", "--porcelain")
    if r.returncode != 0:
        return []
    return [line[3:].strip() for line in r.stdout.splitlines() if line.strip()]


_version_cache: Dict[str, Any] = {}


def version(repo: Optional[Path] = None) -> Dict[str, Any]:
    """What code is running right now — commit, subject, date. No fetch,
    so it answers instantly and offline. Cached: HEAD cannot change
    without a restart."""
    if _version_cache:
        return dict(_version_cache)
    repo = repo or repo_root()
    info: Dict[str, Any] = {"ok": True, "currentCommit": _head(repo)}
    r = _git(repo, "log", "-1", "--format=%s%n%ci")
    if r.returncode == 0:
        lines = r.stdout.strip().splitlines()
        if lines:
            info["subject"] = lines[0]
        if len(lines) > 1:
            info["commitDate"] = lines[1]
    _version_cache.update(info)
    return dict(info)


def startup_check_async(on_update, delay_seconds: float = 20.0) -> None:
    """Background update check shortly after startup.

    The user should not have to guess whether an update exists — if
    origin/main is ahead, ``on_update(info)`` fires once so the app can
    surface it. Offline or any failure stays silent.
    """

    def _run() -> None:
        try:
            time.sleep(delay_seconds)
            info = check()
            if info.get("ok") and info.get("updateAvailable"):
                on_update(info)
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True, name="RoseUpdateCheck").start()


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
        # Even with no code change, heal the global `rose` command:
        # installs that only ever self-updated never got the shim/PATH
        # the installer would have created (12 Dec 2026).
        from src.core.command_shim import ensure_global_command

        command = ensure_global_command(repo=repo, python_exe=python_exe)
        return {
            **info,
            "updated": False,
            "message": "Already on the latest version. " + command["message"],
            "globalCommand": command,
        }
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
            **_no_window(),
        )
        deps_updated = pip.returncode == 0
        if not deps_updated:
            deps_error = (pip.stderr or pip.stdout).strip()[-300:]
    # Register/refresh the global `rose` command on every update —
    # self-update must not depend on re-running the installer for the
    # shim + user PATH entry (12 Dec 2026: `rose` not recognized).
    from src.core.command_shim import ensure_global_command

    command = ensure_global_command(repo=repo, python_exe=python_exe)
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
        "globalCommand": command,
        "message": command["message"],
    }


def _restart_log_path(repo: Path) -> Path:
    try:
        from src.core.workspace_manager import get_workspace_paths

        logs_dir = Path(get_workspace_paths()["agent_logs_dir"])
        logs_dir.mkdir(parents=True, exist_ok=True)
        return logs_dir / "restart.log"
    except Exception:
        return repo / "restart.log"


def _log_restart(log_path: Path, message: str) -> None:
    try:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(log_path, "a", encoding="utf-8", errors="replace") as fh:
            fh.write(f"[{stamp}] {message}\n")
    except Exception:
        pass


def _spawn_replacement(argv: List[str], repo: Path, log_path: Path) -> bool:
    """Start the replacement process; never fail silently.

    The child's stdout/stderr go to restart.log (not DEVNULL) so a crash
    before --replace takes over is visible. On Windows use
    CREATE_NO_WINDOW instead of DETACHED_PROCESS: pythonw has no console
    anyway, and detached children lose console inheritance for anything
    they spawn later.
    """
    for attempt, extra in enumerate((True, False)):
        try:
            log_fh = open(log_path, "a", encoding="utf-8", errors="replace")
            kwargs: Dict[str, Any] = {
                "cwd": str(repo),
                "stdout": log_fh,
                "stderr": subprocess.STDOUT,
                "stdin": subprocess.DEVNULL,
            }
            if sys.platform == "win32":
                kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | (
                    subprocess.CREATE_NO_WINDOW if extra else 0
                )
            elif extra:
                kwargs["start_new_session"] = True
            proc = subprocess.Popen(argv, **kwargs)
            _log_restart(log_path, f"spawned replacement pid={proc.pid} argv={argv}")
            return True
        except Exception as exc:  # noqa: BLE001 - logged, then retried plain
            _log_restart(log_path, f"spawn attempt {attempt + 1} failed: {exc!r}")
    return False


def _health_pid(port: int) -> Optional[int]:
    import json
    import urllib.request

    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/health", timeout=1.0
        ) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            pid = data.get("pid") if isinstance(data, dict) else None
            return pid if isinstance(pid, int) else None
    except Exception:
        return None


def schedule_restart(delay_seconds: float = 4.0) -> Dict[str, Any]:
    """Spawn a replacement app process after a delay; it stops this one.

    The delay lets the agent speak the update result first. The new process
    uses the app's own --replace flag, which terminates the old PID and
    takes over the same ports. A watchdog then verifies the takeover: if
    this process is still the one serving /api/health after ~12s, the
    replacement never landed, so it respawns once. Every step is written
    to restart.log — a silent no-restart (seen live 11 Dec 2026) must
    never be invisible again.
    """
    repo = repo_root()
    app_py = repo / "app.py"
    if not app_py.exists():
        return {"ok": False, "error": f"app.py not found at {app_py}"}
    argv = [sys.executable, str(app_py), "--replace", "--no-browser"]
    # Preserve the ports/tray mode this instance was started with.
    orig = sys.argv[1:]
    port = 8765
    for flag in ("--port", "--ws-port"):
        if flag in orig:
            i = orig.index(flag)
            if i + 1 < len(orig):
                argv += [flag, orig[i + 1]]
                if flag == "--port":
                    try:
                        port = int(orig[i + 1])
                    except ValueError:
                        pass
    if "--tray" in orig:
        argv.append("--tray")
    log_path = _restart_log_path(repo)
    my_pid = os.getpid()

    def _spawn_and_watch() -> None:
        time.sleep(delay_seconds)
        _log_restart(log_path, f"restart requested by pid={my_pid}")
        if not _spawn_replacement(argv, repo, log_path):
            _log_restart(log_path, "replacement spawn failed twice; giving up")
            return
        deadline = time.time() + 30.0
        respawned = False
        while time.time() < deadline:
            time.sleep(2.0)
            pid = _health_pid(port)
            if pid is not None and pid != my_pid:
                _log_restart(log_path, f"takeover verified: new pid={pid} serving")
                return
            if (
                not respawned
                and pid == my_pid
                and time.time() > deadline - 18.0
            ):
                respawned = True
                _log_restart(
                    log_path, "old pid still serving after 12s; respawning once"
                )
                _spawn_replacement(argv, repo, log_path)
        _log_restart(log_path, "takeover NOT verified within 30s")

    threading.Thread(
        target=_spawn_and_watch, daemon=True, name="RoseSelfUpdateRestart"
    ).start()
    return {
        "ok": True,
        "restartScheduledInSeconds": delay_seconds,
        "command": argv,
        "restartLog": str(log_path),
    }
