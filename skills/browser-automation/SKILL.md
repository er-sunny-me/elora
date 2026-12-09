---
name: browser-automation
description: Real Chrome browser control: reuse already-open tabs without spamming new tabs, read page text, fill forms, upload or edit web apps like YouTube Studio, and switch Chrome profiles.
disable-model-invocation: true
---

# Browser Automation (Same Real Chrome)

Follow this workflow whenever working in Google Chrome or any web application:

1. **REUSE EXISTING TABS, USE CHROME EXTENSION BRIDGE & TAB GROUPS**
   - When `provider == "chrome-extension"`, Elora controls Chrome directly through the linked MV3 Extension (`Elora Agent` tab group + `● Controlled by Elora Agent` badge inside every controlled tab).
   - Always check open Chrome tabs FIRST with `browser_tabs(action="list")` or inspect `openTabs` / `activeUrl` returned by `browser_open` and `get_screen_state`.
   - `browser_open(url)` automatically checks open tabs and switches to a matching already-open tab when `newTab` is not set. **NEVER** call `browser_open` repeatedly for the same site/URL if a tab is already open — use `browser_tabs(action="switch", value="<tab title or site>")` instead.
   - **Background Tab Automation**: Pass `background: true` to `browser_open` or `browser_tabs(action="switch")` when working silently in a background tab, capture its `tabId`, and pass `tabId` to `browser_snapshot` / `browser_get_text` / `browser_click` / `browser_fill` / `browser_scroll` without stealing focus from what the user is watching. When finished, call `browser_tabs(action="release")` only if asked to ungroup agent tabs.
   - Only pass `newTab: true` when you genuinely need a separate second tab for a different site.

2. **READ & TRANSFER DATA ACROSS WEBSITES (e.g. Google Keep / Website -> YouTube Studio)**
   - Step 1: Read and note ALL required values from the source tab in ONE pass (`browser_snapshot` / `browser_get_text` — e.g. video file path, Title, Description, schedule time) BEFORE switching tabs so you never ping-pong back and forth.
   - Step 2: Switch cleanly to the destination tab using `browser_tabs(action="switch", value="YouTube Studio")` (or `browser_open("https://studio.youtube.com")` which auto-switches to the existing Studio tab).
   - Step 3: Run `browser_snapshot` to inspect visible buttons/fields (`Create`, `Upload videos`, `Select files`, `Add a title`, `Tell viewers about your video`, `Next`, `Save`).
   - Step 4: Click & fill accurately:
     - When CDP refs exist (`provider == "agent-browser"`), pass `@e...` ref to `browser_click` / `browser_fill`.
     - When in `real-chrome-same-window` mode, pass the **exact editable placeholder or button text** (e.g. `"Tell viewers about your video"` for YouTube Studio Description rather than only the `"Description"` heading, `"Create"`, `"Upload videos"`, `"Select files"`) or an exact `id` returned by `browser_snapshot`'s `elements` list — NEVER guess `@e8` / `@e166`!
   - Step 5: Check `verified` and `textObserved` in tool output! If `verified: false` or `doNotClaimDone: true`, it did NOT paste/click — re-run `browser_snapshot`, target the placeholder/box below the heading, and verify via `browser_snapshot` before announcing completion.

3. **REAL CHROME PROFILE & CAPTCHA RULES**
   - Always work inside the user's active real Chrome window/profile (`browser_list_profiles` / `browser_switch_profile`).
   - Prefer `web_search` or DuckDuckGo (`https://duckduckgo.com/?q=...`) for general searches to avoid automated-traffic CAPTCHAs unless the user explicitly asks for Google.
