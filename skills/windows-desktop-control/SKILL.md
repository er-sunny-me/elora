---
name: windows-desktop-control
description: Control Windows desktop and native or Electron apps such as Discord, WhatsApp, and IDEs using WinRT OCR word coordinates, UI Automation, hotkeys, and visual screen-diff verification.
disable-model-invocation: true
---

# Windows Desktop & App Control

Follow this workflow for native Windows apps, Discord, WhatsApp, or desktop UI interactions:

1. **INSPECT BEFORE & AFTER EVERY ACTION**
   - Always call `get_screen_state` or `read_screen_text` when asked what is on screen — NEVER answer from a previous screenshot.
   - Prefer `click_screen_text` (exact WinRT OCR word coordinates) or `click_element` (Windows UI Automation) over guessing raw coordinates.
   - When passing visual coordinates to `click_coordinates`, always specify `coordSpace: "screenshot"` (for screenshot pixels) or `coordSpace: "normalized_1000"` (`0–1000`).

2. **HONEST CLICK VERIFICATION (NO FALSE POSITIVES)**
   - If ANY click returns `verified: false` or `nothingChangedOnScreen: true`, the click missed or had no effect. **NEVER** tell the user it clicked or opened — run `read_screen_text` immediately to find exact coordinates and retry once.

3. **DESKTOP CHAT & IDE INPUTS (DISCORD, WHATSAPP, ANTIGRAVITY IDE, ETC.)**
   - You control every Windows app with mouse & keyboard — never claim a desktop app "cannot be controlled" or lacks a chat box by guessing from its name.
   - For Discord, use `Ctrl+K` (`press_hotkey(["ctrl", "k"])`) for Quick Switcher, or `click_screen_text` for DMs, servers, and Voice Channels.
   - Call `read_screen_text` to locate the visible input box label (`Ask anything`, `Type a message`, `Message`, `Search`, `Chat`), click it cleanly, and use `type_text(..., pressEnter=true)`. Never type feedback into a code/config editor tab unless explicitly asked to edit that file.

4. **CONTINUOUS AUTONOMY (NEVER STALL)**
   - Do not stop mid-task saying "Let me check the screen" or asking unnecessary permission for simple clicks/typing. Chain `read_screen_text` -> click -> type -> `wait_seconds` -> `get_screen_state` in the same turn until verified.
