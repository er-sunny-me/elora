<p align="center"><img src="assets/rose-icon.png" width="160" alt="Rose" /></p>

# Rose — Personal PC AI Agent

Rose is a local-first AI agent that lives on your Windows PC. You talk to it naturally by voice (**Gemini Live**), in the dashboard chat, or from any terminal with the global **`rose`** command (`rose`, `rose gui`, `rose chat`), wake it hands-free with **"Hey Rose"** or **"Hey Jarvis"**, and let it control your desktop, browser, terminal, files, and specialized coding/research agents — with live visibility, safety approvals, and verified results.

## Requirements

- **Windows PC** (desktop automation, WinRT OCR, and DPAPI vault use Windows APIs)
- **Python 3.10–3.12** (the one-click installer provisions 3.12 automatically if needed)
- **Microphone & speakers** for voice interaction
- **API keys** in `.env` (at least `GEMINI_API_KEY`; optional `INCEPTION_API_KEY`, `TAVILY_API_KEY`)
- **Node.js** — only needed if you modify and rebuild `web/src` (a prebuilt bundle is included in `web/dist`)

---

## Quick Start

### Option A: Windows — One-Click Install (Recommended)

Run **one command** in Windows PowerShell (no Node.js required; auto-installs a compatible Python 3.12 via `winget` if no Python 3.10–3.12 is present (a newer system Python is left untouched), sets up `.venv`, creates Desktop & Start Menu **`Rose AI`** shortcuts with system tray support, and launches Rose):

```powershell
irm https://raw.githubusercontent.com/er-sunny-me/rose-pc/main/scripts/install.ps1 | iex
```

Or if you already cloned/downloaded this folder, simply double-click **`Install_Rose.bat`**.

### Option B: Linux / macOS — One-Click Install

Run **one command** in a terminal (auto-provisions a compatible Python 3.12 side-by-side if no Python 3.10–3.12 is present; your existing Python is left untouched):

```bash
curl -fsSL https://raw.githubusercontent.com/er-sunny-me/rose-pc/main/scripts/install.sh | bash
```

> **Coming soon on Linux/macOS:** the installer, dashboard and chat already work here. Desktop control, OCR and the password vault do not work on Linux/macOS **yet** — they are planned for a future update and will be enabled as they are ported. (On Windows everything works today.)

### Option C: Manual Developer Setup

1. **Clone the repository**

   ```bat
   git clone https://github.com/er-sunny-me/rose-pc.git
   cd rose-pc
   ```

2. **Configure `.env`** (copy `.env.example` to `.env`):

   ```ini
   GEMINI_API_KEY=your_gemini_key        # voice supervisor + live brain (required)
   INCEPTION_API_KEY=your_inception_key  # Mercury non-voice tasks (optional)
   TAVILY_API_KEY=your_tavily_key        # web research (optional)
   ```

   Optional settings: `GEMINI_MODEL`, `INCEPTION_MODEL`, `ROSE_VOICE`, `ROSE_LANGUAGE`, `ROSE_EXECUTION_ENABLED`, `ROSE_LOCAL_MODEL`.

   > Keep `.env` private — it is gitignored and never committed.

3. **Run Rose** — double-click **`run_gema_pc.bat`**, or run in PowerShell:

   ```bat
   python -m venv .venv
   .venv\Scripts\python.exe -m pip install -r requirements.txt
   .venv\Scripts\python.exe app.py
   ```

4. **Open the Dashboard** — opens automatically at:

   ```
   http://127.0.0.1:8765
   ```

---

## Configuration — Set This Up Yourself

Everything in this section is what **you** configure by hand. All the explanatory/informational material is further down.

1. **API key (required)** — add `GEMINI_API_KEY` in the dashboard **Settings** on first launch, or put it in the `.env` file in the install folder (copy `.env.example` to `.env` first). Optional keys: `INCEPTION_API_KEY`, `TAVILY_API_KEY`. Keep `.env` private — it is gitignored and never committed.
2. **Text brain provider (optional)** — voice runs on **Gemini Live** by default (an **OpenAI Realtime** option sits below it in Settings → Voice, labelled *Testing phase* — built and mock-tested, not live-verified yet); the **text** brain (chat, background and cron tasks) is your choice in **Settings → Model & API → Text Brain**: Inception Mercury (default), Google Gemini, NVIDIA NIM, OpenRouter, Cloudflare Workers AI (needs your Account ID), Z.ai — each card shows its free-tier limit and a free-key link — or a **Custom** provider (your own base URL + key + model, in OpenAI, Anthropic or Gemini API format; key optional for local servers like Ollama/LM Studio). Each card has a **Test connection** button that makes one real tiny request and shows pass/fail with the provider's reason. If the chosen provider fails, Rose falls back to Mercury, then Gemini, and says so in the chat log. Keys entered in Settings are encrypted on your PC (DPAPI) and never shown back; `.env` equivalents: `ROSE_NON_VOICE_PROVIDER`, `NVIDIA_API_KEY`, `OPENROUTER_API_KEY`, `CLOUDFLARE_API_TOKEN` + `CLOUDFLARE_ACCOUNT_ID`, `ZAI_API_KEY`, `ROSE_CUSTOM_PROVIDER_BASE_URL` / `ROSE_CUSTOM_PROVIDER_MODEL` / `ROSE_CUSTOM_PROVIDER_API_KEY` / `ROSE_CUSTOM_PROVIDER_FORMAT`, `ROSE_VOICE_PROVIDER`.
3. **Microphone & speakers** — allow mic access when Windows/the browser asks; voice and the "Hey Rose" wake word need it.
4. **Chrome extension (for browser control)** — open `chrome://extensions`, enable **Developer mode**, click **Load unpacked**, and select the `chrome-extension` folder from the install directory. Reload it there after updating Rose.
5. **Optional settings** — `GEMINI_MODEL`, `INCEPTION_MODEL`, `ROSE_VOICE`, `ROSE_LANGUAGE`, `ROSE_EXECUTION_ENABLED`, `ROSE_LOCAL_MODEL` can be set in `.env`; sensible defaults are used when unset.

---

## CLI & API Quick Reference

### Global `rose` command (GUI + CLI, both)

Rose puts a global **`rose`** command on your PATH (Windows: a `rose.cmd` shim in `%LOCALAPPDATA%\Rose\bin`, added to your user PATH — no admin; Linux/macOS: `~/.local/bin/rose`). The installer registers it, and Rose also re-registers it automatically on dashboard startup and after every self-update — so if you updated from the dashboard instead of re-running the installer, just update once (or start the dashboard once), then open a **new terminal** (already-open terminals keep the old PATH). From anywhere:

```bat
rose            :: GUI / dashboard start (default)
rose gui        :: same thing, said explicitly
rose chat       :: terminal chat with Rose (same text-brain provider as the dashboard)
```

The `rose` command registers itself on first GUI start and on every self-update — if `rose` is not recognised, update Rose (or restart it) and open a **new** terminal.

Smaller helpers: `rose ask "your question"` (one question, one answer, pipe-friendly), `rose status`, `rose skills`, `rose providers`, `rose update` (`--check` to only look), `rose --help`, `rose --version`. CLI chat is text-only — PC tools keep their dashboard approvals — and it respects your Settings provider/model, with the same Mercury→Gemini fallback notice if the chosen provider fails. Without the global command, `python app.py chat` (etc.) works from the install folder too.

### Command-line options

```bat
python app.py [--port 8765] [--ws-port 8766] [--no-browser]
rose gui [--port 8765] [--ws-port 8766] [--no-browser] [--tray]
```

### Core HTTP Endpoints

| Endpoint | Purpose |
|---|---|
| `GET /api/state` / `GET /api/health` | Full dashboard state snapshot & server health |
| `POST /api/chat` | Send text prompt (routes to Gemini Live if active, else the chosen text provider) |
| `POST /api/providers/test` | Test one text provider with a real tiny request (pass/fail + reason) |
| `POST /api/session/start` / `stop` / `mute` | Control Gemini Live voice session & mic mute |
| `GET /api/commands` / `DELETE /api/commands` | Inspect or clear live command history |
| `GET /api/multi-agent` / `POST /api/multi-agent/run` | Inspect or launch Voice-Linked Multi-Agent DAG runs |
| `POST /api/multi-agent/cancel` / `resume` / `config` | Cancel, resume from SQLite checkpoint, or configure `FREE_ONLY`/mode |
| `GET/POST /api/execution*` | Sandboxed LangGraph execution API (see [docs/EXECUTION.md](docs/EXECUTION.md)) |
| `GET/POST /api/intelligence/*` | Overview, Goal Plans (`plan_goal`), user model, rollback, calibration |
| `GET/POST/DELETE /api/memories`, `/api/cron`, `/api/vault`, `/api/settings` | Manage memories, cron jobs, DPAPI vault, and live settings |

---

## Big Picture (How Everything Works in 10 Seconds)

```mermaid
flowchart LR
    U["You (Voice / Wake Word / Chat)"] --> R["Rose AI (Auto-Mirrors Your Language)"]
    R -->|"Simple 1-step request"| F["Fast Path: Chrome, App, Click, File"]
    R -->|"Complex multi-step task"| H["Heavy Path: Parallel Multi-Agent Team"]
    F --> G["Safety Gate + Visible PC Action"]
    H --> G
    G --> V["Verify Screen Diff / Test Output"]
    V -->|"Honest verified reply only"| U
```

1. **You speak or type** in your own language — Rose defaults to **`Auto (Match User)`**, so English gets clean English, Hindi gets Hindi, and Hinglish gets Hinglish.
2. **Smart Fast-vs-Heavy Routing** picks the quickest safe route (`src/intelligence/multi_agent.py`):
   - **Fast Path** handles chat, status checks, opening apps/URLs, clicks, and single browser chains directly in one turn.
   - **Heavy Path** enhances rough requests into a structured plan and runs specialized **Research, Coding, Testing, Review, and Judge** agents in parallel.
3. **Safety Gate & Visible Execution** checks permissions, runs actions inside a **visible PowerShell window** or your **real Chrome**, and streams live output to the Web UI.
4. **Honest Verification** checks exit codes, unit tests, and visual screen changes before Rose ever claims `"done"`.

---

## Features

- **Top-Level Voice Supervisor & Prompt Enhancer** — Gemini Live sees your screen, explains what is happening, enhances voice requests, and delegates complex tasks to parallel agents.
- **Hands-Free Wake Word** — on-device ONNX `Hey Rose` and `Hey Jarvis` models with dual-alignment scoring and spike guard (zero cloud wake audio).
- **Parallel Multi-Agent & Multi-Task Engine** — runs independent tasks concurrently via dependency-aware DAGs (`src/intelligence/multi_agent.py`) plus an optional strict sandboxed LangGraph runner ([src/execution/](docs/EXECUTION.md)).
- **Strict `FREE_ONLY` & Error Resilience** — free/local models only by default, circuit breakers, classified jittered retries, bounded self-repair loops, atomic file locks, and SQLite checkpoints.
- **Visible CMD + Live Web Command Stream** — PowerShell commands appear in a live Windows console window AND stream real-time `stdout`/`stderr`, exit codes, durations, and human-readable `"what happened"` summaries into the Web UI.
- **Browser click accuracy** — scored label targeting (exact aria/text > placeholder > partial), hidden/disabled elements never clicked, ambiguous labels return candidates instead of guessing, fingerprint-checked `@ref`s with stale-ref re-resolution, post-click verification (URL/title/focus/DOM change), shadow-DOM + same-origin iframe coverage, and `browser_drag` pointer-sequence dragging for sliders/sortables. Measured on the local harness (`tests/fixtures/click_accuracy_harness.js`): 24/24 tricky cases vs 17/24 for the old first-match algorithm.
- **Desktop & Real-Chrome Browser Control** — `agent-desktop`, Windows UI Automation, WinRT OCR, PyAutoGUI retry+verify, and Chrome DevTools / `agent-browser` inside your existing Chrome profile.
- **External Agent Integration** — discovers and invokes local agents (`Hermes`, `Claude Code`, `OpenCode`, `Antigravity IDE`, `Cursor`, `VS Code`).
- **MCP v2 plugins** — stdio + Streamable HTTP MCP servers with protocol negotiation (2026-07-28 stateless `server/discover` with legacy initialize fallback), tools + resources + prompts, annotation-aware approval (`readOnlyHint` skips approval, `destructiveHint` always asks), lazy tool loading with `mcp_search_tools` (big servers don't flood the model), health status + bounded auto-reconnect, and refreshed templates (filesystem scoped to a folder you choose, GitHub official remote MCP). Remote servers authenticate via an `Authorization: Bearer ${TOKEN}` header; browser OAuth flow is not built in yet.
- **Agent Link (phone ↔ PC ↔ other agents)** — optional, off by default. When enabled in Settings, Rose listens only on your Tailscale address (port 8767) behind a pairing token (shown once, stored encrypted) so the Rose Android app or another agent can send messages/tasks. Dangerous actions still go through the same approvals — the link never bypasses them. Protocol: [docs/agent-link.md](docs/agent-link.md).
- **Long-Term Memory & User Intelligence** — SQLite vector memory (local 256-dim + optional Gemini embeddings), knowledge graph, user model, temporal pattern tracking, and multi-step Goal Planner.
- **Zero-Eyes DPAPI Password Vault** — encrypts credentials via Windows DPAPI; the AI can blind-autofill logins without ever reading raw passwords/emails. Sign in anywhere in Chrome (with the Rose extension loaded) and the dashboard asks "Save password?" like a browser — nothing is saved until you click Save, and "Never for this site" is remembered. Manage everything in Settings → Password Vault.
- **Clean glass dashboard** — React + TypeScript UI with sidebar conversations (with delete), dark theme by default (5 themes), skills and schedules panels, and a small voice wave beside the mic. The floating desktop Rose widget is **off by default**; turn it on in Settings if you want it.
- **Multi-provider text brain** — pick Gemini, NVIDIA NIM, OpenRouter, Cloudflare Workers AI, Z.ai, Inception Mercury, or a Custom endpoint (OpenAI/Anthropic/Gemini format) in Settings, each with its free-tier note, key link and a real Test connection check; automatic fallback with notice if the chosen provider fails. Voice is Gemini Live by default, with an OpenAI Realtime option labelled *Testing phase*.
- **Skills v2 (Agent Skills standard)** — 11 bundled `SKILL.md` playbooks with `allowed-tools` scoping (tools outside a skill's list need approval), `scripts/`/`references/`/`assets/` resources, install from a local folder, `.zip`, or GitHub URL with validation (no symlinks, no secret files, size caps), approval-gated `run_skill_script`, and per-skill usage stats that tie-break matching. Ask Rose to "install this skill" with a GitHub link, or drop a folder into `Rose_AI_Workspace/skills/`.

---

## Fast vs Heavy Routing (auto rules)

Rose decides where work goes before acting (`intelligence/multi_agent.py: classify_task_speed`):

- **FAST — Gemini Live / supervisor handles it directly, no swarm:** normal chat & questions, status checks ("browser status", "system status"), quick browser-automation chains in the same real Chrome (open → fill → wait → read), opening apps/URLs, volume/media, screenshots, single reads/clicks. One tool chain, verify once, answer briefly.
- **HEAVY/LONG — prompt-enhanced multi-agent DAG:** coding/bug-fix/refactor/features, research+writing, compare/audit reports, test-and-fix loops, installs spanning files, and long multi-clause (incl. Hinglish) instructions. The supervisor first enhances your raw words into a structured prompt (objective, gathered context, working dir, acceptance criteria) and specialized Research/Coding/Testing/Judge agents execute and verify in parallel.
- Explicit mode (`single` / `multi_agent` / `multi_task` / `multi_model`) always overrides the auto rule. The dashboard composer exposes the same choice: **Chat/Auto** vs **Spawn Multi-Agent / Multi-Task**.

**Judge & external agent providers:** the Judge verifies the final result with a real LLM verdict (a FAIL blocks the run; failed steps can never be overridden by a PASS). By default it uses **Gemini 2.5 Flash**, falling back to the local heuristic. Add keys in `.env` to upgrade the Judge (and agent pool) to stronger GPT-class models — preference order **OpenRouter → OpenCode Zen → OpenAI (GPT auth) → Gemini Flash → local**:

```ini
OPENROUTER_API_KEY=...        # ROSE_OPENROUTER_MODEL=openai/gpt-5-mini
OPENCODE_API_KEY=...          # ROSE_OPENCODE_MODEL=gpt-5-codex
OPENAI_API_KEY=...            # ROSE_OPENAI_MODEL=gpt-5-mini
ROSE_JUDGE_MODEL=auto        # force one: openrouter | opencode | openai
```

A configured key is the explicit opt-in, so the Judge may use these providers even under `FREE_ONLY` (all other roles still respect FREE_ONLY). No keys = previous behaviour, unchanged.

**No-API-key CLI agents:** if you have local logins instead of API keys, Rose also uses the **OpenCode CLI** (`opencode run`) and **Muse** (`codex exec`, ChatGPT subscription auth) as agent providers for Judge, review, research and coding — discovered automatically when the CLIs are installed (`opencode_cli` / `codex_cli` in the provider list, set `ROSE_JUDGE_MODEL=codex_cli` to force one). They run locally under your login, so they are treated as `local` pricing.

---

## System Architecture

### 1. Clean 4-Layer Architecture Map

```mermaid
flowchart TB
    subgraph L1["1. You & Live Interfaces"]
        direction LR
        UI_Mic["Mic & Speakers — Hey Rose / Hey Jarvis"]
        UI_Web["Web Dashboard — Chat, Tasks, Vault"]
        UI_Tray["Windows System Tray & Mini HUD — Silent Background App"]
    end

    subgraph L2["2. Brain, Routing & Language Mirror (src/app.py)"]
        direction LR
        Br_Live["Gemini Live Voice — Realtime Screen & Audio"]
        Br_Text["Mercury Text Agent — Non-Voice Tasks"]
        Br_DAG["Multi-Agent DAG — Research, Code, Test, Judge"]
        Br_Cfg["Self-Configuration — Settings, Skills, MCP, Persona"]
    end

    subgraph L3["3. Safety Gate & Real PC Control"]
        direction LR
        Ct_Gate["Approval Gate & JSONL Audit — Safe Permissions"]
        Ct_Shell["Visible PowerShell — Live Stream & Tree Kill"]
        Ct_UI["Desktop OCR & Chrome — Word WinRT OCR + Real Chrome"]
        Ct_Tools["External Agents & DPAPI Vault — Blind Autofill"]
    end

    subgraph L4["4. Local Persistence (Rose_AI_Workspace)"]
        direction LR
        St_Mem["SQLite Vector Memory — Memories & Checkpoints"]
        St_Intel["User Intelligence — Knowledge Graph & Goals"]
        St_Cron["Cron Scheduler & Workspace — Reminders & Logs"]
    end

    L1 -->|"Speech, Text & Screen Frames"| L2
    L2 -->|"Policy-Checked Tool Calls"| L3
    L3 -->|"Verified Outputs & Live Logs"| L1
    L2 <-->|"Recall, Checkpoints & Config"| L4
    L3 -->|"Audit & Scheduled Jobs"| L4
```

### 2. How Fast vs Heavy Tasks Are Routed

```mermaid
flowchart LR
    Req["Your Request"] --> Check{"Quick 1-Step or Multi-Step?"}
    Check -->|"Quick chat, click, browser chain, app open"| Fast["Fast Path (1 Turn)"]
    Check -->|"Coding, bug-fix, research report, multi-file build"| Heavy["Heavy Path (Multi-Agent DAG)"]

    Fast --> Tool["Direct Tool Call (Browser, OCR, App, Volume)"]
    Heavy --> Plan["Research + Coding Agents (Run in Parallel)"]
    Plan --> Test["Testing Agent (Runs Real Checks)"]
    Test -->|"Failed"| Fix["Auto-Repair Loop (Back to Coding Agent)"]
    Fix --> Test
    Test -->|"Passed"| Judge["Review & Judge Verdict"]
    Tool --> Out["Verified Reply in Your Language"]
    Judge --> Out
```

### 3. Click Accuracy, Visual Verification & Honest Reporting

```mermaid
flowchart TD
    Call["AI Wants to Act (Click, Type, Open, Run Command)"] --> Safe{"Approval & Safety Check"}
    Safe -->|"Blocked or Declined"| HonestFail["Returns ok: false + doNotClaimDone: true"]
    Safe -->|"Allowed"| Exec["Execute on Real Desktop / Chrome / PowerShell"]

    Exec -->|"Click or Browser Action"| Diff["Re-Inspect Screen (Word OCR, Screenshot Diff, Title)"]
    Exec -->|"PowerShell Command"| Stream["Stream Live Output to Web UI (Exit Code + Tree Kill)"]

    Diff --> CheckOK{"Actually Changed on Screen?"}
    Stream --> CheckOK

    CheckOK -->|"Yes (verified: true)"| Success["Report Verified Success"]
    CheckOK -->|"No (nothingChangedOnScreen / failed)"| Retry["Retry with Fresh OCR/Snapshot or Report Blocker"]
    HonestFail --> NeverFake["Never Fake 'Done'"]
    Retry --> NeverFake
```

### 4. Voice Supervisor & Parallel Team Timeline

```mermaid
sequenceDiagram
    participant U as You
    participant R as Rose (Voice Supervisor)
    participant Team as Multi-Agent DAG
    participant PC as PC, Tests & Web UI

    U->>R: "Fix this bug and run the tests"
    R->>PC: Inspects live screen & project state
    R-->>U: Briefly explains what she sees and the plan
    R->>Team: Sends enhanced prompt + acceptance criteria
    par Parallel Stage
        Team->>PC: Research Agent gathers context
        Team->>PC: Coding Agent edits files atomically
    end
    Team->>PC: Testing Agent runs real tests
    alt Tests fail (bounded self-repair)
        PC-->>Team: Returns exact error traceback
        Team->>PC: Coding Agent fixes -> re-runs tests
    end
    Team->>Team: Judge Agent verifies all acceptance criteria
    Team-->>R: Sends verified summary
    R-->>U: Speaks verified answer in your exact language
```

**Agent Roles at a Glance:**

| Agent Role | Responsibility |
|---|---|
| **Gemini Live (Top Supervisor)** | Sees screen context, talks in your language, enhances prompts, dispatches work, and reports verified completion. |
| **Research Agent** | Gathers codebase, PC agent, or web context before edits start (never guesses paths or package names). |
| **Coding Agent** | Inspects files and applies atomic edits (`_get_file_write_lock`) or fixes issues found during testing. |
| **Testing Agent** | Runs real checks/tests and catches tracebacks; triggers bounded self-repair back to Coding Agent on failure. |
| **Review & Judge Agents** | Reviews changes for regressions and verifies acceptance criteria before marking the run done. |

Execution modes supported in `src/intelligence/multi_agent.py`: `auto` (smart routing), `single` (fast direct step), `multi_agent` (specialist team), `multi_task` (parallel DAG branches), and `multi_model` (parallel cross-model routing under `FREE_ONLY` rules).

---

## How Each Module Works (Plain-English Guide)

| Area | Key Files | How It Works |
|---|---|---|
| **Backend Server & API** | [src/app.py](src/app.py) | Runs HTTP server (`:8765`) + WebSocket hub (`:8766`), routes UI/API requests, tracks live commands, broadcasts audio/vision/telemetry/DAG events, and prevents double audio across tabs. |
| **Top Voice Supervisor** | [src/voice/gemini_live.py](src/voice/gemini_live.py), [src/voice/audio_engine.py](src/voice/audio_engine.py), [src/voice/wake_word.py](src/voice/wake_word.py) | Connects to Gemini Live bidirectional WebSocket, streams 16 kHz mic & 24 kHz speaker audio with echo guard, detects `Hey Rose`/`Hey Jarvis` offline via ONNX, mirrors user language automatically, and enhances prompts before delegating. |
| **Non-Voice Brain** | [src/voice/inception_client.py](src/voice/inception_client.py) | Executes text/background tasks via Mercury LLM with tool calling, dynamic user-language mirroring, cancellation support, and jittered retry backoff. |
| **Voice Multi-Agent DAG** | [src/intelligence/multi_agent.py](src/intelligence/multi_agent.py) | Implements 5 execution modes (`auto`, `single`, `multi_agent`, `multi_task`, `multi_model`), `DecisionEngine`, `PolicyEngine`, `ModelManager`, parallel DAG execution, SQLite checkpoints, and testing→coding self-repair. |
| **Sandboxed LangGraph Runner** | [src/execution/](src/execution/), [docs/EXECUTION.md](docs/EXECUTION.md) | Optional strict LangGraph + asyncio DAG runner with session tokens (`X-Execution-Session`), RPM/TPM quota tracking, `free_until` checks, `check_python` syntax repair, and explicit UI write approval. |
| **PC Control, OCR & Visible Shell** | [src/automation/pc_controller.py](src/automation/pc_controller.py), [src/automation/desktop_provider.py](src/automation/desktop_provider.py), [src/automation/browser_provider.py](src/automation/browser_provider.py) | Exposes 50+ tools including word-level WinRT OCR targeting, screenshot-space coordinate scaling, visual screen-diff click verification, visible PowerShell with live streaming & tree-kill, real Chrome control, and guarded self-configuration. |
| **External Agents & Integrations** | [src/automation/agent_caller.py](src/automation/agent_caller.py), [src/automation/research_helper.py](src/automation/research_helper.py), [src/automation/mcp_client.py](src/automation/mcp_client.py) | Discovers local agents (`Hermes`, `Claude Code`, `OpenCode`, `Antigravity IDE`, `Cursor`, `VS Code`), searches web/research sources, and connects MCP plugins/skills dynamically. |
| **Safety, Audit & Vault** | [src/core/approval.py](src/core/approval.py), [src/core/vault_manager.py](src/core/vault_manager.py) | Enforces `ask` / `balanced` / `full_auto` / `full_access` levels, pops Win32 approval dialogs for risky actions, writes daily JSONL audit logs, and stores logins encrypted with Windows DPAPI (Zero-Eyes autofill). |
| **Memory & Intelligence** | [src/memory/memory_store.py](src/memory/memory_store.py), [src/intelligence/](src/intelligence/), [src/core/workspace_manager.py](src/core/workspace_manager.py), [src/memory/cron_scheduler.py](src/memory/cron_scheduler.py) | Stores vector memories in `Rose_AI_Workspace/02_Database/rose_memory.db`, builds a knowledge graph + user model + goal plans, manages skills & persona files, and triggers scheduled cron jobs. |
| **Web Dashboard & Tray** | [web/src/](web/src/), [src/integrations/tray_icon.py](src/integrations/tray_icon.py) | Built with React + TypeScript + Vite (`web/dist` prebuilt) with chat-first layout, **Tasks**, **Memory & Cron**, **Intelligence**, **Pass Vault**, **Settings**, and silent Windows System Tray mode. |

---

## Tests & Verification

Run offline unit & integration tests with Python's built-in `unittest`:

```bat
.\.venv\Scripts\python.exe -m unittest tests/test_multi_agent.py tests/test_execution.py tests/test_agent_workflows.py tests/test_orchestrator_reliability.py tests/test_code_health.py -v
```

To run the full test discovery:

```bat
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"
```

To rebuild the frontend after editing `web/src`:

```bat
cd web
npm install
npm run build
```

---

## Workspace Persistence Layout

On startup, Rose creates `Rose_AI_Workspace` on your Windows Desktop:

- `01_Config/settings.json` — non-secret saved dashboard preferences
- `02_Database/rose_memory.db` — SQLite memories, knowledge graph, tasks, cron jobs, multi-agent checkpoints, and DPAPI vault
- `03_User_Intelligence/` — exported snapshots of user model, goals, and behavior patterns
- `04_Research_And_Writing/` — Hermes research reports and generated briefs
- `05_Tasks_And_Files/` — generated scripts, notes, and downloads
- `06_Logs_And_Cron/` — daily agent logs, cron history, and `approval_YYYY-MM-DD.jsonl` audit records

---

## Notes

- Rose runs **locally on your Windows PC** — `.env` keys, DPAPI vault credentials, and SQLite memory stay on your machine.
- If `app.py` says Rose is already running, it opens your existing dashboard instead of starting a duplicate instance.
- See [docs/upgrade.md](docs/upgrade.md) for the historical development log and [docs/EXECUTION.md](docs/EXECUTION.md) for detailed LangGraph execution configuration.
