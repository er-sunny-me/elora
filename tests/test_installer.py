"""Tests for Option 2 One-Click Windows Installer, silent pythonw launch, .ico generation, and tray."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestOneClickInstallerAndTray(unittest.TestCase):
    def test_installer_files_present_and_ps1_parses_cleanly(self):
        ps1 = REPO_ROOT / "scripts" / "install.ps1"
        bat = REPO_ROOT / "Install_Elora.bat"
        self.assertTrue(ps1.is_file())
        self.assertTrue(bat.is_file())
        cmd = (
            "$errs=$null;$tok=$null;"
            f"[void][System.Management.Automation.Language.Parser]::ParseFile('{ps1}', [ref]$tok, [ref]$errs);"
            "if ($errs.Count -gt 0) { $errs | ForEach-Object { Write-Error $_.Message }; exit 1 }"
        )
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", cmd],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_ensure_elora_ico_generates_valid_icon(self):
        from src.integrations.tray_icon import ensure_elora_ico

        with tempfile.TemporaryDirectory() as tmp:
            out_ico = os.path.join(tmp, "elora.ico")
            res = ensure_elora_ico(ico_path=out_ico)
            self.assertEqual(res, out_ico)
            self.assertTrue(os.path.isfile(out_ico))
            with Image.open(out_ico) as im:
                self.assertEqual(im.format, "ICO")

    def test_tray_icon_respects_disable_env(self):
        from src.integrations.tray_icon import EloraTrayIcon

        with patch.dict(os.environ, {"ROSE_DISABLE_TRAY": "1"}):
            tray = EloraTrayIcon("http://127.0.0.1:8765")
            self.assertTrue(tray.is_disabled())
            self.assertFalse(tray.start())
            tray.stop()

    def test_ensure_stdio_streams_handles_pythonw_none_streams(self):
        from src.app import _ensure_stdio_streams

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"ROSE_WORKSPACE_ROOT": tmp}):
                old_out, old_err = sys.stdout, sys.stderr
                try:
                    sys.stdout = None
                    sys.stderr = None
                    _ensure_stdio_streams()
                    self.assertIsNotNone(sys.stdout)
                    self.assertIsNotNone(sys.stderr)
                    sys.stdout.close()
                finally:
                    sys.stdout = old_out
                    sys.stderr = old_err

    def test_shortcut_creation_targets_pythonw_tray(self):
        ps1 = REPO_ROOT / "scripts" / "install.ps1"
        with tempfile.TemporaryDirectory() as tmp:
            lnk = Path(tmp) / "Elora AI.lnk"
            ico = REPO_ROOT / "assets" / "elora-avatar.png"
            # Source only helper functions (strip trailing Install-EloraMain call)
            script = (
                f"$src = Get-Content '{ps1}' -Raw; "
                "$src = $src -replace '(?m)^Install-EloraMain\\s*$', ''; "
                "Invoke-Expression $src; "
                f"New-EloraShortcut '{lnk}' 'C:\\Python\\pythonw.exe' 'app.py --tray' '{REPO_ROOT}' '{ico}'; "
                "$ws = New-Object -ComObject WScript.Shell; $s = $ws.CreateShortcut('" + str(lnk) + "'); "
                "Write-Output \"$($s.TargetPath)|$($s.Arguments)|$($s.WorkingDirectory)\""
            )
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command", script],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(lnk.is_file())
            self.assertIn("pythonw.exe|app.py --tray|", proc.stdout.strip())


if __name__ == "__main__":
    unittest.main()
