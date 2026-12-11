---
name: github-workflow
description: Use for GitHub work — repositories, issues, pull requests, code review, CI failures, commits, branches, releases, or checking why a build/action failed.
license: MIT
compatibility: Requires git and either gh CLI or GitHub MCP/browser access
version: "1.0.0"
allowed-tools: [run_powershell, browser_open, browser_snapshot, browser_click, browser_get_text, browser_tabs, web_search, fetch_webpage, read_file, search_workspace_rag, get_system_status]
---

# GitHub Workflow

## Rules

1. Inspect before acting: `git status`, current branch, remote, and recent
   log. Never assume the working tree is clean.
2. Never commit secrets. Check staged files for `.env`, keys, tokens
   before every commit; `.env` must stay gitignored and untracked.
3. Commit identity must be the user's verified identity, or contributions
   will not attribute. Verify after the first push of a session.
4. One logical change per commit, message says what + why. Push only when
   the user asked or the workflow clearly includes it.
5. Destructive git (force-push, reset --hard, branch delete) needs
   explicit user approval every time.

## Common flows

- **CI failure**: open the failing run, read the first real error (not the
  cascade), reproduce locally if possible, fix root cause, re-run the
  failing test/job only, then the wider suite.
- **PR review**: read the diff fully, check tests exist for new behavior,
  flag security/secret issues first, then correctness, then style.
- **Issue triage**: reproduce or verify the report before labeling;
  link duplicates instead of closing silently.
- **Release**: confirm version bump, changelog, tests green on the exact
  commit being tagged.

See `references/commands.md` for the exact command set.
