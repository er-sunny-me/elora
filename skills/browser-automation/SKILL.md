---
name: browser-automation
description: Real Chrome browser control: reuse already-open tabs without spamming new tabs, read page text, fill forms, upload or edit web apps like YouTube Studio, and switch Chrome profiles.
disable-model-invocation: true
---

# Browser Automation (Same Real Chrome)

Follow this workflow whenever working in Google Chrome or any web application:

1. **REUSE EXISTING TABS — NEVER SPAM NEW TABS**
   - Always check open Chrome tabs FIRST with `browser_tabs(action="list")` or inspect `openTabs` / `activeUrl` returned by `browser_open` and `get_screen_state`.
   - `browser_open(url)` automatically checks open tabs and switches to a matching already-open tab when `newTab` is not set. **NEVER** call `browser_open` repeatedly for the same site/URL if a tab is already open — use `browser_tabs(action="switch", value="<tab title or site>")` instead.
   - Only pass `newTab: true` when you genuinely need a separate second tab for a different site.

2. **READ & TRANSFER DATA ACROSS WEBSITES (e.g. Website Info -> YouTube Studio)**
   - Step 1: Read the source page/tab cleanly via `browser_get_text` / `browser_snapshot` (or `fetch_webpage` for static pages) until you have the exact facts/titles/descriptions. Do NOT invent unverified page text or wait on a loading screen (`Please, wait...`).
   - Step 2: Switch back to the existing target tab (e.g. `browser_tabs(action="switch", value="YouTube Studio")`) instead of opening a fresh YouTube Studio tab.
   - Step 3: Run `browser_snapshot` (or `read_screen_text`) to see exact visible field labels/placeholders (`Title`, `Description`, `Add title`, `Next`, `Save`).
   - Step 4: Fill fields accurately:
     - When CDP remote debugging is connected (`@e1` refs present), pass the `@e...` ref to `browser_fill` / `browser_click`.
     - When in `real-chrome-same-window` OCR mode (no `@e` refs), pass the **exact visible label/placeholder text** from the snapshot (or use `click_screen_text` then `type_text`) — NEVER pass fake `@e1` or CSS selectors in OCR mode.
   - Step 5: Verify every click, fill, and save with `browser_snapshot` / `get_screen_state` before announcing completion.

3. **REAL CHROME PROFILE & CAPTCHA RULES**
   - Always work inside the user's active real Chrome window/profile (`browser_list_profiles` / `browser_switch_profile`).
   - Prefer `web_search` or DuckDuckGo (`https://duckduckgo.com/?q=...`) for general searches to avoid automated-traffic CAPTCHAs unless the user explicitly asks for Google.
