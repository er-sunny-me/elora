---
name: pc-agents-orchestration
description: Discover and orchestrate external PC coding and analysis agents (Hermes, Antigravity IDE, Claude Code, OpenCode, Cursor, VS Code), resume project sessions, and run parallel multi-agent DAG workflows.
disable-model-invocation: true
---

# PC Agents, Coding Sessions & Multi-Agent Orchestration

Follow this workflow for coding, debugging, deep analysis, or multi-agent project work:

1. **DISCOVER INSTALLED AGENTS FIRST**
   - Call `discover_pc_agents(intent=..., taskType=...)` before launching coding, creator, comms, or specialized tools when multiple apps could handle the task.
   - If multiple good tools apply or the project folder / new-vs-resume choice is unclear, ask 1 crisp question before calling `call_pc_agent`.
   - Prioritize **Hermes (`hermes`)** when installed for deep analysis & writing (`%LOCALAPPDATA%\hermes` or `~/.hermes`, e.g. `hermes-agent/` or `bin/hermes.exe` — NEVER search npm for `@hermes/cli`).

2. **RESUME PROJECTS & CODING SESSIONS**
   - When asked to open an earlier project or continue where work stopped, call `list_projects_and_sessions` or `resume_project_session` to launch the remembered app, workspace folder, and session context.

3. **HEAVY MULTI-AGENT SUPERVISOR WORKFLOW**
   - For complex multi-step coding, bug-fixing, refactoring, testing, or multi-clause deliverables:
     1. Summarize in 1 short sentence what you understood and the plan.
     2. Enhance the raw instruction into a structured prompt (`enhancedPrompt`, `rawRequest`, `workingDir`, `acceptanceCriteria`) and dispatch via `run_multi_agent`.
     3. Monitor with `get_multi_agent_status` if needed and speak ONLY the verified final result.

4. **WORKSPACE FILE PATHS**
   - Save generated deliverables inside `Rose_AI_Workspace` (`04_Research_And_Writing`, `05_Tasks_And_Files`, `06_Logs_And_Cron`). Pass a relative filename to `write_file` (e.g. `report.md`); never invent non-existent `C:\Users\<fake>\...` paths.
