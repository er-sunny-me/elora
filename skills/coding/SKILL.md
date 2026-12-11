---
name: coding
description: Use for any coding work — fixing bugs, building features, explaining code, refactoring, or running tests in a project. Covers small fixes done directly, big jobs split across agents, project history, and IDE/tool choice.
license: MIT
compatibility: Requires git; external coding agents (Claude Code, Antigravity, OpenCode, Hermes) optional for big jobs
version: "1.0.0"
allowed-tools: [run_powershell, read_file, web_search, fetch_webpage, get_system_status, search_workspace_rag]
---

# Coding

## Before touching anything

1. **Understand first, edit later.** Look at the project structure, read the
   README, check `git status` and recent log. Never assume the tree is
   clean or that you know the layout.
2. **Read the project's history.** Each project has a history note in the
   Rose workspace under `03_User_Intelligence/projects/<project>.md` —
   past tasks, decisions, how tests run, which IDE/agent the user chose.
   Read it before starting so work never restarts from zero. If none
   exists, create it when the first task finishes.
3. **Bugs: error log first, guessing never.** Read the actual error and
   logs before forming a theory. The real cause is usually in the log;
   guessing wastes the user's time and produces false "fixed" claims.

## IDE / tool choice

4. The first time a project needs an IDE or an external coding agent, ask
   the user which one to use (VS Code, Antigravity, Claude Code, OpenCode,
   …). Remember the choice in the project history. Next time, use the
   last-used one by default without asking. If the user names a different
   one, switch and remember the new choice.
5. **"Ye mat poochho" means never ask again.** If the user says not to ask
   about something (IDE choice, splitting, dependencies, …), record it in
   the project history / memory and stop asking that question for good,
   until the user themselves reverses it. Decide using the last-used
   default instead.

## Doing the work

6. **Plan before changing.** Say what will change, in which files, and
   why. For anything beyond a small fix, get the user's yes first.
7. **Small change, one at a time.** One logical change per step; never
   rewrite a whole project when a small edit does the job.
8. **Rollback point before big changes.** Before a large or risky change,
   make sure there is a clean checkpoint (committed state or a named
   backup) so one step can undo everything if it goes wrong.
9. **New dependency = ask first.** Before adding any library/package, ask
   the user, and say why it is needed and how big it is. No silent
   dependency growth.
10. **Verify, then claim.** Run the project's tests; if there are none,
    run a small real check of the changed behavior. Never say "ho gaya /
    fixed" without a verified result. If verification fails, say so
    plainly with the actual error.
11. **Show the diff.** After a change, summarize exactly what changed —
    which files, which lines, why — so the user never has to hunt.

## Big jobs: split across agents

12. If the job is big (many files, new feature, deep bug hunt) or the user
    says "split karke chhote agents ko do", split it into 2–3 scoped
    parts and give each part to a separate agent. If the user did not ask
    for a split but the job is clearly big, ask once: split, or one agent?
13. Every part gets a clear scope: which files it may touch, what result
    is expected, what it must NOT touch. Parts must not overlap files.
14. Brief external agents goal-mode style, never vague: the goal,
    acceptance criteria (how success is checked), constraints, and the
    do-not-touch list. Use their agent/goal mode smartly instead of
    dumping a raw request.
15. When parts finish, merge carefully, run the full test suite, and
    report the combined result honestly — including any part that failed.

## Finishing

16. **Secret scan before every commit.** Check staged files for `.env`,
    keys, and tokens; secrets must stay untracked. A leaked key cannot
    be taken back.
17. **Commit only with the user's yes. Never push on your own.** One
    logical change per commit, message says what + why.
18. **Update docs and history.** If behavior changed, update the README /
    upgrade log, and append to the project history note: what was done,
    what was decided, test result, IDE/agent used. The next session
    starts from this note.
19. Destructive actions (delete files, force-push, reset --hard) always
    need explicit approval, every time — no "never ask" covers these.
