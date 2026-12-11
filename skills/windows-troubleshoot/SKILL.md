---
name: windows-troubleshoot
description: Use when something on Windows is broken — app not opening, Wi-Fi or Bluetooth issues, slow PC, disk full, Windows Update stuck, audio/mic not working, driver problems, or a setting that will not stick.
license: MIT
compatibility: Windows 10/11
version: "1.0.0"
allowed-tools: [run_powershell, get_system_status, get_screen_state, read_screen_text, click_screen_text, focus_window, open_app, web_search, fetch_webpage, wait_seconds]
---

# Windows Troubleshooting

## Method (always in this order)

1. **Reproduce + read the exact error.** Screenshot/text of the real
   message beats guessing. Note what changed recently (update, install,
   driver, setting).
2. **Check the basics first**: restart the app, then the service, then
   (with user approval) the PC. Check disk space, RAM, and whether the
   process is actually running (`get_system_status`).
3. **One fix at a time, verify after each.** Never stack five fixes and
   declare victory — you will not know what worked.
4. Prefer reversible fixes. Registry edits, driver uninstalls, and
   system-file repair need user approval and a restore point note.
5. Report honestly: fixed + verified, worked around, or still broken
   with the exact remaining error.

## Quick map

- App won't open → Event Viewer/Application log for the crash, check
  antivirus quarantine, run as admin once to test permissions.
- No audio/mic → correct output/input device selected, app-level device
  permission, Windows Audio service running, then driver.
- Wi-Fi drops → forget/rejoin network, disable adapter power saving,
  check router vs PC by testing another device.
- Disk full → Storage settings breakdown first; never delete user files
  without listing them and getting approval.
- Update stuck → wait out the progress honestly, then Windows Update
  troubleshooter, then `sfc /scannow` (approval), DISM last.
- Slow PC → startup apps, top CPU/RAM processes, disk health, pending
  restart from updates.

See `references/safe-commands.md` for read-only diagnostics.
