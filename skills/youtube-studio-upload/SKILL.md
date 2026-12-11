---
name: youtube-studio-upload
description: Use when uploading, scheduling, or editing a YouTube video in YouTube Studio — publish, schedule, title, description, tags, thumbnail, chapters, Shorts, visibility, or checking video analytics/comments.
license: MIT
compatibility: Requires real Chrome signed in to YouTube Studio
version: "1.0.0"
allowed-tools: [browser_open, browser_snapshot, browser_click, browser_fill, browser_get_text, browser_tabs, browser_scroll, browser_wait, browser_press, get_screen_state, read_screen_text, click_screen_text, wait_seconds]
---

# YouTube Studio Upload & Scheduling

## Golden rules

1. **Upload means SCHEDULE, never publish immediately** — unless the user
   explicitly says "publish/release now". Default slots if the user has a
   routine: follow their stated times; otherwise ask once.
2. **Short before Long** when both exist (Short earlier the same day).
3. Verify every save by reloading the details page and reading the values
   back. Never claim "scheduled" from a click alone.
4. Like counts stay hidden if the channel default hides them — do not
   toggle visibility settings the user did not ask about.
5. Thumbnail is the user's choice. Upload exactly the file they gave;
   report problems, do not substitute your own.

## Workflow

1. Reuse the already-open Studio tab (`browser_tabs list` first); never
   spam new tabs. See `references/metadata-checklist.md` before writing
   any title/description.
2. Create → Upload videos → select the exact file path the user named.
   Confirm the filename shown matches before continuing.
3. Title: English, keyword early, curiosity not clickbait-lies. Check it
   once fully before saving.
4. Description: fill it completely — hook in the first 2 lines with the
   main keywords inside the first 200 characters, capability checklist,
   chapters timed from the actual edit, relevant links (only links that
   benefit the user), a comment question, hashtags last.
5. Audience: "No, it's not made for kids" unless told otherwise.
6. Tags: 10-15 specific search phrases, not single generic words.
7. Visibility step: choose **Schedule**, set date/time/timezone exactly,
   then Schedule. Read back the confirmation line ("will be set to
   public on ...") and report it verbatim with the video URL.
8. For a Short: vertical 9:16 file, title under 100 chars, link the
   related Long after the Long is public (a scheduled Long cannot be
   attached yet — note it as a follow-up instead of forcing it).

## Failure handling

- Extension interference / blank Studio page: report it, suggest pausing
  other extensions; do not keep clicking blindly.
- Upload stuck at processing: wait and re-check; do not re-upload a
  duplicate.
- Any `verified: false` from browser tools means it did NOT happen —
  re-snapshot and retry the exact field, then verify again.
