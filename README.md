# Elora — Personal PC AI Agent

Elora is a local-first AI agent that lives on your Windows PC. You talk to it naturally by voice (**Gemini Live**) or text (**Simple Chat / JARVIS HUD**), wake it hands-free with **"Hey Rose"** or **"Hey Jarvis"**, and let it control your desktop, browser, terminal, files, and specialized coding/research agents — with live visibility, safety approvals, and verified results.

## Big Picture (How Everything Works in 10 Seconds)

```mermaid
flowchart LR
    U["You (Voice / Wake Word / Web UI)"] --> S["Top Supervisor (Gemini Live / Chat)"]
    S -->|"Enhances prompt & plans"| M["Multi-Agent DAG & Tools"]
    M -->|"Checks safety & FREE_ONLY rules"| G["Approval & Policy Gate"]
    G -->|"Runs visibly on PC"| P["Windows Apps, Chrome, PowerShell, Files"]
    P -->|"Streams live output + verifies"| V["Testing / Judge Verification"]
    V -->|"Shows in Web UI & speaks back"| U
```

1. **You speak or type** a goal in plain English, Hindi, or Hinglish.
2. **Gemini Live (Top Supervisor)** watches your live screen/context, tells you what is happening, and **enhances rough requests into clear structured prompts**.
3. **Smart Router & Multi-Agent DAG** decides whether a single fast step is enough (`single`) or launches specialized parallel agents (`research`, `coding`, `testing`, `review`, `judge`) in `auto`, `multi_agent`, `multi_task`, or `multi_model` mode.
4. **Policy & Approval Gate** enforces `FREE_ONLY` limits, least-privilege tool rules, and asks for your approval before destructive actions.
5. **Real Execution + Live Visibility** opens a visible PowerShell/CMD window on your PC screen, streams live stdout/stderr and command summaries to the Web Dashboard, and runs tests/checks before claiming success.

---

## Features

- **Top-Level Voice Supervisor & Prompt Enhancer** — Gemini Live sees your screen, explains what is happening, enhances voice requests, and delegates complex tasks to parallel agents.
- **Hands-Free Wake Word** — on-device ONNX `Hey Rose` and `Hey Jarvis` models with dual-alignment scoring and spike guard (zero cloud wake audio).
- **Parallel Multi-Agent & Multi-Task Engine** — runs independent tasks concurrently via dependency-aware DAGs (`intelligence/multi_agent.py`) plus an optional strict sandboxed LangGraph runner ([execution/](EXECUTION.md)).
- **Strict `FREE_ONLY` & Error Resilience** — free/local models only by default, circuit breakers, classified jittered retries, bounded self-repair loops, atomic file locks, and SQLite checkpoints.
- **Visible CMD + Live Web Command Stream** — PowerShell commands appear in a live Windows console window AND stream real-time `stdout`/`stderr`, exit codes, durations, and human-readable `"what happened"` summaries into the Web UI.
- **Desktop & Real-Chrome Browser Control** — `agent-desktop`, Windows UI Automation, WinRT OCR, PyAutoGUI retry+verify, and Chrome DevTools / `agent-browser` inside your existing Chrome profile.
- **External Agent Integration** — discovers and invokes local agents (`Hermes`, `Claude Code`, `OpenCode`, `Antigravity IDE`, `Cursor`, `VS Code`).
- **Long-Term Memory & User Intelligence** — SQLite vector memory (local 256-dim + optional Gemini embeddings), knowledge graph, user model, temporal pattern tracking, and multi-step Goal Planner.
- **Zero-Eyes DPAPI Password Vault** — encrypts credentials via Windows DPAPI; the AI can blind-autofill logins without ever reading raw passwords/emails.
- **Simple Chat-First UI + JARVIS HUD** — clean minimalist chat layout with inline command output cards (inspired by modern chat apps), plus a toggleable 3-column Sci-Fi JARVIS HUD.

---

## Fast vs Heavy Routing (auto rules)

Elora decides where work goes before acting (`intelligence/multi_agent.py: classify_task_speed`):

- **FAST — Gemini Live / supervisor handles it directly, no swarm:** normal chat & questions, status checks ("browser status", "system status batao"), quick browser-automation chains in the same real Chrome (open → fill → wait → read), opening apps/URLs, volume/media, screenshots, single reads/clicks. One tool chain, verify once, answer briefly.
- **HEAVY/LONG — prompt-enhanced multi-agent DAG:** coding/bug-fix/refactor/features, research+writing, compare/audit reports, test-and-fix loops, installs spanning files, and long multi-clause (incl. Hinglish) instructions. The supervisor first enhances your raw words into a structured prompt (objective, gathered context, working dir, acceptance criteria) and specialized Research/Coding/Testing/Judge agents execute and verify in parallel.
- Explicit mode (`single` / `multi_agent` / `multi_task` / `multi_model`) always overrides the auto rule. The dashboard composer exposes the same choice: **Chat/Auto** vs **Spawn Multi-Agent / Multi-Task**.

**Judge & external agent providers:** the Judge verifies the final result with a real LLM verdict (a FAIL blocks the run; failed steps can never be overridden by a PASS). By default it uses **Gemini 2.5 Flash**, falling back to the local heuristic. Add keys in `.env` to upgrade the Judge (and agent pool) to stronger GPT-class models — preference order **OpenRouter → OpenCode Zen → OpenAI (GPT auth) → Gemini Flash → local**:

```ini
OPENROUTER_API_KEY=...        # ELORA_OPENROUTER_MODEL=openai/gpt-5-mini
OPENCODE_API_KEY=...          # ELORA_OPENCODE_MODEL=gpt-5-codex
OPENAI_API_KEY=...            # ELORA_OPENAI_MODEL=gpt-5-mini
ELORA_JUDGE_MODEL=auto        # force one: openrouter | opencode | openai
```

A configured key is the explicit opt-in, so the Judge may use these providers even under `FREE_ONLY` (all other roles still respect FREE_ONLY). No keys = previous behaviour, unchanged.

**No-API-key CLI agents:** if you have local logins instead of API keys, Elora also uses the **OpenCode CLI** (`opencode run`) and **Muse** (`codex exec`, ChatGPT subscription auth) as agent providers for Judge, review, research and coding — discovered automatically when the CLIs are installed (`opencode_cli` / `codex_cli` in the provider list, set `ELORA_JUDGE_MODEL=codex_cli` to force one). They run locally under your login, so they are treated as `local` pricing.

---

## System Architecture

### 1. Complete Architecture Map

```mermaid
flowchart TB
    User["User (Mic / Speakers / Browser Dashboard)"]

    subgraph WebUI["Web Dashboard (web/src — React + Vite on :8765 HTTP / :8766 WS)"]
        SimpleUI["Simple Mode (Chat Thread + Inline Command Cards)"]
        JarvisUI["JARVIS HUD (Orb + Telemetry + Vision + Live Commands)"]
        TasksUI["Tasks Tab (Voice Multi-Agent DAG + LangGraph Runner + Mercury Queue)"]
        DataUI["Memory, Cron, Intelligence, Vault & Settings Tabs"]
    end

    subgraph Core["Backend Server (app.py — RosePcBackend)"]
        HTTP["RoseHttpHandler (/api/*)"]
        WS["WebSocket Hub (JSON events + 16k/24k PCM audio)"]
        Tracker["Tracked Tool Runner (_run_tracked_tool + _annotate_tool_result)"]
        Cron["PcCronScheduler (cron_scheduler.py)"]
    end

    subgraph Voice["Top Supervisor & Audio Pipeline"]
        Audio["PcAudioEngine (sounddevice + echo guard)"]
        Wake["WakeWordDetector (ONNX: Hey Rose / Hey Jarvis)"]
        Live["GeminiLivePcClient (gemini_live.py — Voice Supervisor)"]
    end

    subgraph Agents["Multi-Agent & LLM Orchestration"]
        Mercury["InceptionPcClient (Mercury Non-Voice Tasks)"]
        MA["MultiAgentCoordinator (intelligence/multi_agent.py)"]
        Orch["IntelligenceModelOrchestrator (Circuit Breaker + Retries)"]
        Exec["Sandboxed LangGraph Engine (execution/)"]
    end

    subgraph Control["PC Control, Safety & Integrations (pc_controller.py)"]
        Gate["Approval Gate & JSONL Audit (approval.py)"]
        Shell["Visible PowerShell Runner (Live Stream + Tree Kill + PATH Refresh)"]
        Desktop["Desktop UIA / OCR / PyAutoGUI / agent-desktop"]
        Browser["BrowserProvider (agent-browser / Chrome CDP)"]
        ExtAgents["AgentCaller (Hermes, Claude, OpenCode, Antigravity)"]
        Research["ResearchHelper (Tavily / Gemini Grounding / DuckDuckGo)"]
        Vault["BlindPasswordVault (Windows DPAPI)"]
    end

    subgraph Storage["Persistence & Intelligence (Rose_AI_Workspace)"]
        MemDB["MemoryVectorStore (SQLite + Checkpoints + Tasks)"]
        Intel["UserIntelligenceEngine (KG, User Model, Temporal, Goals)"]
        GoalPlan["GoalDecomposer → TaskPlanner → StepHandlers"]
    end

    User <-->|"Voice / Hotkey"| Audio
    User <-->|"Dashboard UI"| WebUI
    WebUI <-->|"REST + WebSocket"| Core

    Audio -->|"16k PCM when idle"| Wake
    Wake -->|"Wake trigger"| Core
    Audio <-->|"16k/24k PCM"| Live
    WS <-->|"Browser mic/speaker + live UI events"| Core

    Core --> Live
    Core --> Mercury
    Cron --> Core

    Live -->|"Tool calls + run_multi_agent"| Tracker
    Mercury -->|"Tool calls"| Tracker
    MA --> Orch
    MA --> Tracker
    HTTP --> Exec

    Tracker --> Gate
    Gate --> Shell
    Gate --> Desktop
    Gate --> Browser
    Gate --> ExtAgents
    Gate --> Research
    Gate --> Vault

    Core --> MemDB
    MemDB --> Intel
    HTTP --> GoalPlan
    GoalPlan --> Orch
```

### 2. Voice Supervisor & Parallel Multi-Agent Flow

```mermaid
sequenceDiagram
    participant U as User
    participant G as Gemini Live (Top Voice Supervisor)
    participant B as RosePcBackend (app.py)
    participant MA as MultiAgentCoordinator (DAG Engine)
    participant W as Parallel Workers (Research / Coding / Testing / Judge)
    participant UI as Web Dashboard

    U->>G: Speaks rough request (e.g. "Fix bug and run tests")
    G->>B: Inspects screen/agents first (discover_pc_agents / get_screen_state)
    G-->>U: Explains aloud what it sees and what plan it is running
    G->>B: Calls run_multi_agent(rawRequest, enhancedPrompt, workingDir, criteria)
    B->>MA: DecisionEngine selects mode + PolicyEngine checks FREE_ONLY & tool rules
    par Independent DAG Stages
        MA->>W: Research Agent (Hermes / web_search)
        MA->>W: Coding Agent (inspects repo / edits safely)
    end
    W-->>MA: Stage 1 results saved to SQLite checkpoint
    MA->>W: Testing Agent runs verification / unit tests
    alt Tests fail (bounded self-repair)
        W-->>MA: Failure traceback
        MA->>W: Re-queues Coding Agent with exact error feedback
        MA->>W: Re-runs Testing Agent
    end
    MA->>W: Review & Judge Agents verify acceptance criteria
    MA-->>B: Broadcasts multi_agent_update + final voiceSummary
    B-->>UI: Updates Tasks DAG cards + Live Commands stream
    B-->>G: Returns verified result (or notifies if background=true)
    G-->>U: Speaks only verified results honestly
```

**Agent Roles & Modes at a Glance:**

| Agent Role | Responsibility |
|---|---|
| **Gemini Live (Top Supervisor)** | Sees screen context, talks with you, enhances your prompt, dispatches work, and reports verified completion. |
| **Research Agent** | Gathers codebase, PC agent, or web context before edits start (never guesses paths or package names). |
| **Coding Agent** | Inspects files and applies atomic edits (`_get_file_write_lock`) or fixes issues found during testing. |
| **Testing Agent** | Runs real checks/tests and catches tracebacks; triggers bounded self-repair back to Coding Agent on failure. |
| **Review & Judge Agents** | Reviews changes for regressions and verifies acceptance criteria before marking the run done. |

Execution modes supported in `intelligence/multi_agent.py`: `auto` (smart routing), `single` (fast direct step), `multi_agent` (specialist team), `multi_task` (parallel DAG branches), and `multi_model` (parallel cross-model routing under `FREE_ONLY` rules).

### 3. Command Execution, Visible CMD & Anti-Hallucination Guardrails

```mermaid
flowchart TD
    Call["AI Calls a Tool (e.g. run_powershell, open_app, browser_open)"] --> Guard{"Unsafe Shell or Approval Check"}
    Guard -->|"Blocked (unbounded -Recurse / guessed @hermes/cli / declined)"| FailNote["Returns ok: false + doNotClaimDone: true"]
    Guard -->|"Allowed"| Run["Execute Tool"]
    Run -->|"run_powershell"| Console["Opens Visible PowerShell Window + Refreshes Registry PATH"]
    Console -->|"Streams every 250ms"| WebCard["Web UI Live Commands Card (RUNNING → EXIT code + stdout)"]
    Console -->|"On timeout"| Kill["taskkill /F /T kills full child process tree"]
    Run -->|"UI / Browser / File Tool"| Summary["_extract_command_output builds clear 'what happened' summary"]
    Summary --> Annotate{"Verified?"}
    FailNote --> WebCard
    Annotate -->|"verified: false or failed"| Warn["Attaches doNotClaimDone / verificationHint to LLM"]
    Annotate -->|"verified: true"| Done["Reports confirmed result to AI + Web UI"]
```

---

## How Each Module Works (Plain-English Guide)

| Area | Key Files | How It Works |
|---|---|---|
| **Backend Server & API** | [app.py](app.py) | Runs HTTP server (`:8765`) + WebSocket hub (`:8766`), routes UI/API requests, tracks live commands, broadcasts audio/vision/telemetry/DAG events, and prevents double audio across tabs. |
| **Top Voice Supervisor** | [gemini_live.py](gemini_live.py), [audio_engine.py](audio_engine.py), [wake_word.py](wake_word.py) | Connects to Gemini Live bidirectional WebSocket, streams 16 kHz mic & 24 kHz speaker audio with half-duplex echo guard, detects `Hey Rose`/`Hey Jarvis` offline via ONNX, and enhances voice prompts before delegating to agents. |
| **Non-Voice Brain** | [inception_client.py](inception_client.py) | Executes text/background tasks via Mercury LLM with tool calling, cancellation support, and jittered retry backoff for transient HTTP errors. |
| **Voice Multi-Agent DAG** | [intelligence/multi_agent.py](intelligence/multi_agent.py) | Implements 5 execution modes (`auto`, `single`, `multi_agent`, `multi_task`, `multi_model`), `DecisionEngine`, `PolicyEngine` (`FREE_ONLY` default + role tool permissions), `ModelManager`, parallel `ThreadPoolExecutor` DAG, SQLite checkpoints, and testing→coding self-repair. |
| **Sandboxed LangGraph Runner** | [execution/](execution/), [EXECUTION.md](EXECUTION.md) | Optional strict LangGraph + asyncio DAG runner with session tokens (`X-Execution-Session`), RPM/TPM quota tracking, `free_until` checks, `check_python` syntax repair, and explicit UI write approval. |
| **PC Control & Visible Shell** | [pc_controller.py](pc_controller.py), [desktop_provider.py](desktop_provider.py), [browser_provider.py](browser_provider.py) | Exposes 49+ tools (UI Automation, WinRT OCR, PyAutoGUI with retries, visible PowerShell with live streaming & tree-kill, atomic per-file write locks, real Chrome / `agent-browser` control). |
| **External Agents & Research** | [agent_caller.py](agent_caller.py), [research_helper.py](research_helper.py) | Discovers and runs local agents (`Hermes`, `Claude Code`, `OpenCode`, `Antigravity IDE`, `Cursor`, `VS Code`) and falls back through Tavily → Gemini Grounding → DuckDuckGo + Wikipedia. |
| **Safety, Audit & Vault** | [approval.py](approval.py), [vault_manager.py](vault_manager.py) | Enforces `ask` / `balanced` / `full_auto` / `full_access` levels, pops Win32 approval dialogs for risky actions, writes daily JSONL audit logs, and stores logins encrypted with Windows DPAPI (Zero-Eyes autofill). |
| **Memory & Intelligence** | [memory_store.py](memory_store.py), [intelligence/](intelligence/), [workspace_manager.py](workspace_manager.py), [cron_scheduler.py](cron_scheduler.py) | Stores vector memories with decay & deduplication in `Rose_AI_Workspace/02_Database/rose_memory.db`, builds a knowledge graph + user model + goal plans, and triggers scheduled cron jobs. |
| **Web Dashboard** | [web/src/](web/src/) | Built with React + TypeScript + Vite (`web/dist` prebuilt). Defaults to **Simple** chat-first layout with inline command output cards, plus toggleable **JARVIS HUD**, **Tasks**, **Memory & Cron**, **Intelligence**, **Pass Vault**, and **Settings**. |

---

## Requirements

- **Windows PC** (desktop automation, WinRT OCR, and DPAPI vault use Windows APIs)
- **Python 3.10+**
- **Microphone & speakers** for voice interaction
- **API keys** in `.env` (at least `GEMINI_API_KEY`; optional `INCEPTION_API_KEY`, `TAVILY_API_KEY`)
- **Node.js** — only needed if you modify and rebuild `web/src` (a prebuilt bundle is included in `web/dist`)

---

## Quick Start (Windows)

### Option A: One-Click Install (Recommended)

Run **one command** in Windows PowerShell (no Node.js required; auto-installs Python 3.11 via `winget` if missing, sets up `.venv`, creates Desktop & Start Menu **`Elora AI`** shortcuts with system tray support, and launches Elora):

```powershell
irm https://raw.githubusercontent.com/er-sunny-me/elora/main/scripts/install.ps1 | iex
```

Or if you already cloned/downloaded this folder, simply double-click **`Install_Elora.bat`**.

### Option B: Manual Developer Setup

1. **Clone the repository**

   ```bat
   git clone https://github.com/er-sunny-me/elora.git
   cd elora
   ```

2. **Configure `.env`** (copy `.env.example` to `.env`):

   ```ini
   GEMINI_API_KEY=your_gemini_key        # voice supervisor + live brain (required)
   INCEPTION_API_KEY=your_inception_key  # Mercury non-voice tasks (optional)
   TAVILY_API_KEY=your_tavily_key        # web research (optional)
   ```

   Optional settings: `GEMINI_MODEL`, `INCEPTION_MODEL`, `ROSE_VOICE`, `ROSE_LANGUAGE`, `ELORA_EXECUTION_ENABLED`, `ELORA_LOCAL_MODEL`.

   > Keep `.env` private — it is gitignored and never committed.

3. **Run Elora** — double-click **`run_gema_pc.bat`**, or run in PowerShell:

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

## CLI & API Quick Reference

### Command-line options

```bat
python app.py [--port 8765] [--ws-port 8766] [--no-browser]
```

### Core HTTP Endpoints

| Endpoint | Purpose |
|---|---|
| `GET /api/state` / `GET /api/health` | Full dashboard state snapshot & server health |
| `POST /api/chat` | Send text prompt (routes to Gemini Live if active, else Mercury) |
| `POST /api/session/start` / `stop` / `mute` | Control Gemini Live voice session & mic mute |
| `GET /api/commands` / `DELETE /api/commands` | Inspect or clear live command history |
| `GET /api/multi-agent` / `POST /api/multi-agent/run` | Inspect or launch Voice-Linked Multi-Agent DAG runs |
| `POST /api/multi-agent/cancel` / `resume` / `config` | Cancel, resume from SQLite checkpoint, or configure `FREE_ONLY`/mode |
| `GET/POST /api/execution*` | Sandboxed LangGraph execution API (see [EXECUTION.md](EXECUTION.md)) |
| `GET/POST /api/intelligence/*` | Overview, Goal Plans (`plan_goal`), user model, rollback, calibration |
| `GET/POST/DELETE /api/memories`, `/api/cron`, `/api/vault`, `/api/settings` | Manage memories, cron jobs, DPAPI vault, and live settings |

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

On startup, Elora creates `Rose_AI_Workspace` on your Windows Desktop:

- `01_Config/settings.json` — non-secret saved dashboard preferences
- `02_Database/rose_memory.db` — SQLite memories, knowledge graph, tasks, cron jobs, multi-agent checkpoints, and DPAPI vault
- `03_User_Intelligence/` — exported snapshots of user model, goals, and behavior patterns
- `04_Research_And_Writing/` — Hermes research reports and generated briefs
- `05_Tasks_And_Files/` — generated scripts, notes, and downloads
- `06_Logs_And_Cron/` — daily agent logs, cron history, and `approval_YYYY-MM-DD.jsonl` audit records

---

## Notes

- Elora runs **locally on your Windows PC** — `.env` keys, DPAPI vault credentials, and SQLite memory stay on your machine.
- If `app.py` says Elora is already running, it opens your existing dashboard instead of starting a duplicate instance.
- See [upgrade.md](upgrade.md) for the historical development log and [EXECUTION.md](EXECUTION.md) for detailed LangGraph execution configuration.
