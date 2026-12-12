"""Global `rose` command self-heal (12 Dec 2026).

Root cause covered: shim + PATH were installer-only, so self-updated
installs had no `rose` command. ensure_global_command must create the
shim, add the user PATH entry once (Windows registry mocked here),
stay idempotent, and point at the venv python + app.py absolutely.
"""

from __future__ import annotations

import os
import stat
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.core import command_shim
from src.core.command_shim import (
    command_status,
    ensure_global_command,
    path_contains,
    shim_content,
)


class FakeWinreg:
    """In-memory HKCU\\Environment stand-in."""

    HKEY_CURRENT_USER = object()
    KEY_READ = 1
    KEY_WRITE = 2
    REG_EXPAND_SZ = 2
    REG_SZ = 1

    def __init__(self, path_value=None, kind=2):
        self.store = {}
        if path_value is not None:
            self.store["Path"] = (path_value, kind)

    def OpenKey(self, root, sub, reserved, access):
        outer = self

        class _Key:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        return _Key()

    def QueryValueEx(self, key, name):
        if name not in self.store:
            raise FileNotFoundError(name)
        return self.store[name]

    def SetValueEx(self, key, name, reserved, kind, value):
        self.store[name] = (value, kind)


class ShimContentTests(unittest.TestCase):
    def test_windows_shim_absolute_paths_and_args(self):
        content = shim_content(
            "win32", r"C:\Users\X\AppData\Local\Rose\.venv\Scripts\python.exe",
            Path(r"C:\Users\X\AppData\Local\Rose\app.py"),
        )
        self.assertIn("@echo off", content)
        self.assertIn(r'"C:\Users\X\AppData\Local\Rose\.venv\Scripts\python.exe"', content)
        self.assertIn(r'"C:\Users\X\AppData\Local\Rose\app.py" %*', content)

    def test_posix_shim_execs_with_args(self):
        content = shim_content("linux", "/home/x/.venv/bin/python", Path("/home/x/app.py"))
        self.assertTrue(content.startswith("#!/usr/bin/env bash"))
        self.assertIn('exec "/home/x/.venv/bin/python" "/home/x/app.py" "$@"', content)

    def test_path_contains_windows_case_and_slash_insensitive(self):
        folder = Path(r"C:\Users\X\AppData\Local\Rose\bin")
        self.assertTrue(path_contains(
            r"C:\Windows;c:\users\x\appdata\local\rose\bin\\", folder, "win32"))
        self.assertFalse(path_contains(r"C:\Windows;C:\Tools", folder, "win32"))
        self.assertFalse(path_contains("", folder, "win32"))


class EnsurePosixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.repo = Path(self.tmp.name) / "rose"
        (self.repo / ".venv" / "bin").mkdir(parents=True)
        (self.repo / ".venv" / "bin" / "python").write_text("")
        (self.repo / "app.py").write_text("")

    def tearDown(self):
        self.tmp.cleanup()

    def _ensure(self, path_env=""):
        return ensure_global_command(
            repo=self.repo, platform="linux",
            environ={"PATH": path_env}, home=self.home,
        )

    def test_creates_executable_shim_pointing_at_venv(self):
        result = self._ensure()
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["changed"])
        shim = self.home / ".local" / "bin" / "rose"
        self.assertEqual(result["shimPath"], str(shim))
        content = shim.read_text()
        self.assertIn(str(self.repo / ".venv" / "bin" / "python"), content)
        self.assertIn(str(self.repo / "app.py"), content)
        self.assertTrue(shim.stat().st_mode & stat.S_IXUSR)
        self.assertFalse(result["onPath"])
        self.assertIn("export PATH=", result["message"])

    def test_idempotent_second_run_changes_nothing(self):
        self._ensure()
        shim = self.home / ".local" / "bin" / "rose"
        before = shim.read_bytes()
        result = self._ensure(path_env=str(self.home / ".local" / "bin"))
        self.assertTrue(result["ok"])
        self.assertFalse(result["changed"])
        self.assertTrue(result["onPath"])
        self.assertEqual(shim.read_bytes(), before)
        self.assertIn("registered", result["message"])

    def test_stale_shim_is_rewritten(self):
        shim = self.home / ".local" / "bin" / "rose"
        shim.parent.mkdir(parents=True)
        shim.write_text("old broken shim")
        result = self._ensure()
        self.assertTrue(result["shimWritten"])
        self.assertIn(str(self.repo / "app.py"), shim.read_text())

    def test_status_read_only(self):
        status = command_status(
            platform="linux", environ={"PATH": ""}, home=self.home)
        self.assertFalse(status["registered"])
        self._ensure()
        status = command_status(
            platform="linux",
            environ={"PATH": str(self.home / ".local" / "bin")},
            home=self.home)
        self.assertTrue(status["registered"])
        self.assertTrue(status["onPath"])


class EnsureWindowsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.local = Path(self.tmp.name) / "Local"
        self.repo = Path(self.tmp.name) / "rose"
        (self.repo / ".venv" / "Scripts").mkdir(parents=True)
        (self.repo / ".venv" / "Scripts" / "python.exe").write_text("")
        (self.repo / "app.py").write_text("")

    def tearDown(self):
        self.tmp.cleanup()

    def _ensure(self, fake):
        with mock.patch.dict(sys.modules, {"winreg": fake}), \
                mock.patch.object(command_shim, "_broadcast_env_change"):
            return ensure_global_command(
                repo=self.repo, platform="win32",
                environ={"LOCALAPPDATA": str(self.local), "PATH": ""},
                home=self.home,
            )

    def test_creates_shim_and_adds_user_path_once(self):
        fake = FakeWinreg(r"C:\Windows\system32;%USERPROFILE%\bin")
        result = self._ensure(fake)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["changed"])
        self.assertTrue(result["pathAdded"])
        bin_dir = self.local / "Rose" / "bin"
        self.assertEqual(result["binDir"], str(bin_dir))
        shim = bin_dir / "rose.cmd"
        content = shim.read_bytes().decode()
        self.assertIn(str(self.repo / ".venv" / "Scripts" / "python.exe"), content)
        self.assertIn(str(self.repo / "app.py"), content)
        self.assertIn("%*", content)
        path_value, kind = fake.store["Path"]
        self.assertEqual(kind, FakeWinreg.REG_EXPAND_SZ)  # type preserved
        self.assertIn("%USERPROFILE%\\bin", path_value)  # old entries kept
        self.assertTrue(path_contains(path_value, bin_dir, "win32"))
        self.assertIn("NEW terminal", result["message"])

        # Second run: no rewrite, no duplicate PATH entry.
        result2 = self._ensure(fake)
        self.assertTrue(result2["ok"])
        self.assertFalse(result2["changed"])
        self.assertFalse(result2["pathAdded"])
        self.assertEqual(fake.store["Path"][0].count(str(bin_dir)), 1)

    def test_missing_path_value_is_created(self):
        fake = FakeWinreg(None)
        result = self._ensure(fake)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["pathAdded"])
        self.assertIn(str(self.local / "Rose" / "bin"), fake.store["Path"][0])

    def test_failure_never_raises(self):
        broken = types.SimpleNamespace(
            HKEY_CURRENT_USER=object(), KEY_READ=1, KEY_WRITE=2,
            REG_EXPAND_SZ=2,
            OpenKey=mock.Mock(side_effect=OSError("registry denied")),
        )
        result = self._ensure(broken)
        self.assertFalse(result["ok"])
        self.assertIn("installer", result["message"])


if __name__ == "__main__":
    unittest.main()
