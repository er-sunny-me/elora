"""Global ``rose`` command registration — self-healing, no installer rerun.

The shim + PATH entry were originally created only by the installers
(``scripts/install.ps1`` / ``install.sh``). Anyone who updated through
the dashboard self-update (git pull) never re-ran the installer, so
``rose`` stayed "not recognized" in PowerShell (X, 12 Dec 2026).

Fix: :func:`ensure_global_command` is idempotent and cheap, and runs
on GUI startup and after every self-update. It (re)writes the shim
only when its content would change, and adds the bin folder to the
user PATH only when missing:

- Windows: ``%LOCALAPPDATA%\\Rose\\bin\\rose.cmd`` + HKCU\\Environment
  ``Path`` (no admin), then a ``WM_SETTINGCHANGE`` broadcast so new
  terminals pick it up. Already-open terminals keep the old PATH —
  the user must open a NEW terminal once.
- Linux/macOS: ``~/.local/bin/rose`` shim (chmod +x). Shell rc files
  are never edited; if the folder is not on PATH the result says so
  with the exact export line.

The shim always points at this install's venv Python (falling back to
the current interpreter, pythonw swapped to python) and ``app.py`` by
absolute path, so it works from any working directory. No secrets are
read or written. This module never raises into its callers.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path
from typing import Any, Dict, Optional


def repo_root() -> Path:
    """Install root (src/core/command_shim.py -> repo)."""
    return Path(__file__).resolve().parents[2]


def _python_exe(repo: Path, platform: str, override: Optional[str]) -> str:
    if override:
        return override
    if platform == "win32":
        venv = repo / ".venv" / "Scripts" / "python.exe"
    else:
        venv = repo / ".venv" / "bin" / "python"
    if venv.exists():
        return str(venv)
    exe = sys.executable or "python"
    # GUI runs under pythonw.exe; the CLI needs a console interpreter.
    if platform == "win32" and exe.lower().endswith("pythonw.exe"):
        sibling = Path(exe).with_name("python.exe")
        if sibling.exists():
            return str(sibling)
    return exe


def shim_content(platform: str, python_exe: str, app_py: Path) -> str:
    if platform == "win32":
        return f'@echo off\r\n"{python_exe}" "{app_py}" %*\r\n'
    return f'#!/usr/bin/env bash\nexec "{python_exe}" "{app_py}" "$@"\n'


def bin_dir(platform: str, environ: Dict[str, str], home: Path) -> Path:
    if platform == "win32":
        local = environ.get("LOCALAPPDATA") or str(home / "AppData" / "Local")
        return Path(local) / "Rose" / "bin"
    return home / ".local" / "bin"


def _norm_path_entry(entry: str) -> str:
    return entry.strip().strip('"').rstrip("\\/").lower()


def path_contains(path_value: str, folder: Path, platform: str) -> bool:
    sep = ";" if platform == "win32" else ":"
    target = _norm_path_entry(str(folder))
    return any(
        _norm_path_entry(part) == target
        for part in (path_value or "").split(sep)
        if part.strip()
    )


def _broadcast_env_change() -> None:
    """Tell Explorer/new processes the user environment changed."""
    try:
        import ctypes

        HWND_BROADCAST = 0xFFFF
        WM_SETTINGCHANGE = 0x001A
        SMTO_ABORTIFHUNG = 0x0002
        ctypes.windll.user32.SendMessageTimeoutW(
            HWND_BROADCAST, WM_SETTINGCHANGE, 0, "Environment",
            SMTO_ABORTIFHUNG, 2000, None,
        )
    except Exception:
        pass


def _ensure_windows_path(folder: Path) -> bool:
    """Add folder to HKCU Environment Path if missing. Returns added?"""
    import winreg

    with winreg.OpenKey(
        winreg.HKEY_CURRENT_USER, "Environment", 0,
        winreg.KEY_READ | winreg.KEY_WRITE,
    ) as key:
        try:
            current, kind = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            current, kind = "", winreg.REG_EXPAND_SZ
        if path_contains(current or "", folder, "win32"):
            return False
        parts = [p for p in (current or "").split(";") if p.strip()]
        parts.append(str(folder))
        # Preserve the existing value type (usually REG_EXPAND_SZ so
        # %USERPROFILE%-style entries keep expanding).
        winreg.SetValueEx(key, "Path", 0, kind, ";".join(parts))
    _broadcast_env_change()
    return True


def ensure_global_command(
    repo: Optional[Path] = None,
    python_exe: Optional[str] = None,
    platform: Optional[str] = None,
    environ: Optional[Dict[str, str]] = None,
    home: Optional[Path] = None,
) -> Dict[str, Any]:
    """Create/refresh the global ``rose`` shim + PATH entry.

    Idempotent; safe to call on every startup/update. Returns a blind
    status dict (paths only, never secrets) and never raises.
    """
    platform = platform or sys.platform
    environ = dict(os.environ if environ is None else environ)
    home = home or Path.home()
    repo = Path(repo) if repo else repo_root()
    result: Dict[str, Any] = {
        "ok": False,
        "changed": False,
        "shimWritten": False,
        "pathAdded": False,
        "onPath": False,
        "binDir": "",
        "shimPath": "",
        "message": "",
    }
    try:
        folder = bin_dir(platform, environ, home)
        shim = folder / ("rose.cmd" if platform == "win32" else "rose")
        result["binDir"] = str(folder)
        result["shimPath"] = str(shim)
        content = shim_content(
            platform, _python_exe(repo, platform, python_exe), repo / "app.py"
        )
        folder.mkdir(parents=True, exist_ok=True)
        existing = None
        if shim.exists():
            existing = shim.read_bytes().decode("utf-8", errors="replace")
        if existing != content:
            shim.write_bytes(content.encode("utf-8"))
            result["shimWritten"] = True
            result["changed"] = True
        if platform != "win32":
            mode = shim.stat().st_mode
            if not mode & stat.S_IXUSR:
                shim.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
                result["changed"] = True
        if platform == "win32":
            # Registry is the source of truth for future terminals;
            # this process's PATH may be stale either way.
            if _ensure_windows_path(folder):
                result["pathAdded"] = True
                result["changed"] = True
            result["onPath"] = True
        else:
            result["onPath"] = path_contains(
                environ.get("PATH", ""), folder, platform
            )
        result["ok"] = True
        if result["changed"] and result["onPath"]:
            result["message"] = (
                "Global command 'rose' registered. Open a NEW terminal, "
                "then: rose (GUI) / rose gui / rose chat."
            )
        elif not result["onPath"]:
            result["message"] = (
                f"Global command installed at {shim} - add {folder} to "
                f"your PATH, then open a new terminal: "
                f'export PATH="$HOME/.local/bin:$PATH"'
            )
        else:
            result["message"] = "Global command 'rose' is registered."
        return result
    except Exception as exc:  # noqa: BLE001 - startup must never die here
        result["error"] = f"{type(exc).__name__}: {exc}"
        result["message"] = (
            "Could not register the global 'rose' command "
            f"({result['error']}). Re-running the installer will fix it."
        )
        return result


def command_status(
    platform: Optional[str] = None,
    environ: Optional[Dict[str, str]] = None,
    home: Optional[Path] = None,
) -> Dict[str, Any]:
    """Read-only check for `rose status`: shim present? folder on PATH?

    On Windows the registry PATH is checked (what new terminals get),
    falling back to this process's PATH.
    """
    platform = platform or sys.platform
    environ = dict(os.environ if environ is None else environ)
    home = home or Path.home()
    folder = bin_dir(platform, environ, home)
    shim = folder / ("rose.cmd" if platform == "win32" else "rose")
    path_value = environ.get("PATH", "")
    if platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ
            ) as key:
                path_value, _ = winreg.QueryValueEx(key, "Path")
        except Exception:
            pass
    return {
        "registered": shim.exists(),
        "shimPath": str(shim),
        "binDir": str(folder),
        "onPath": path_contains(path_value or "", folder, platform),
    }
