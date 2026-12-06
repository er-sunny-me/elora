# Elora — Personal PC AI Agent

Elora is an advanced personal AI agent that lives on your Windows PC. Talk to it by voice (Gemini Live), wake it hands-free with **"Hey Rose"** or **"Hey Jarvis"**, and let it work for you: it can control your desktop and browser, browse and research the web, remember things long-term, plan multi-step goals, and run scheduled tasks — all from a clean web dashboard.

## Features

- **Real-time voice conversation** — Gemini Live voice on your PC mic and speakers, with a natural back-and-forth feel
- **Hands-free wake word** — custom-trained openWakeWord models (`Hey Rose`, `Hey Jarvis`) that run fully on-device, no cloud needed
- **Desktop control** — mouse, keyboard, windows and apps (with retry + verify, so actions are checked, not just fired)
- **Browser control** — open pages, search, and work inside your browser
- **Long-term memory** — remembers facts about you and your work, recalls what matters, and gently forgets what goes stale
- **Intelligence layer** — builds a user model, tracks projects and goals, and learns from outcomes
- **Goal planner** — give it a plain goal ("organise my downloads", "research X and summarise", "compare A with B") and it breaks it into steps, asks for approval before anything destructive, and shows live progress in the dashboard
- **Scheduler** — cron-style jobs that run tasks on a schedule
- **Web research** — Tavily-powered research helper for up-to-date answers
- **Approval + audit** — sensitive actions pause for your approval and every decision is logged
- **Web dashboard** — chat, settings, memory, goal plans and live status in one UI

## Requirements

- A **Windows PC** (desktop control uses Windows APIs)
- **Python 3** (3.10+ recommended)
- A microphone and speakers for voice
- API keys (see below)
- Node.js — *only* if you want to rebuild the web UI; a prebuilt UI is already included in `web/dist`

## Quick start (Windows)

1. **Clone the repo**

   ```bat
   git clone https://github.com/er-sunny-me/elora.git
   cd elora
   ```

2. **Add your API keys** — create a file named `.env` in the project folder (copy `.env.example` as a starting point):

   ```ini
   GEMINI_API_KEY=your_gemini_key        # voice + main brain (required)
   INCEPTION_API_KEY=your_inception_key  # extra model provider
   TAVILY_API_KEY=your_tavily_key        # web research
   ```

   Optional overrides: `GEMINI_MODEL`, `INCEPTION_MODEL`, `ROSE_VOICE`, `ROSE_LANGUAGE`.

   > ⚠️ Keep `.env` private — never share it or commit it. It is already in `.gitignore`.

3. **Run it** — double-click **`run_gema_pc.bat`**, or from a terminal:

   ```bat
   python -m venv .venv
   .venv\Scripts\python.exe -m pip install -r requirements.txt
   .venv\Scripts\python.exe app.py
   ```

   The `.bat` file does all of this automatically on first run (creates the venv, installs dependencies, builds the web UI if needed, then starts Elora).

4. **Open the dashboard** — it opens in your browser automatically, or go to:

   ```
   http://127.0.0.1:8765
   ```

## How to use

- **Talk** — click the mic / live button in the dashboard and just speak, or enable the wake word and say **"Hey Rose"** (or "Hey Jarvis") to start hands-free.
- **Ask it to do things** — "Open Chrome and search for…", "Take a screenshot", "Remember that my meeting is on Friday", "Research the best budget laptops and summarise".
- **Give it a goal** — use the **Goal Plans** panel in the dashboard: type a goal in plain words, review the step-by-step plan, approve it, and watch live progress. Plans that move or change files always wait for your approval first.
- **Schedule tasks** — ask Elora to remind or run something later; the built-in scheduler handles it.
- **Settings** — voice, language, wake-word sensitivity and models are adjustable from the dashboard settings; changes apply live.

### Command-line options

```bat
python app.py [--port 8765] [--ws-port 8766] [--no-browser]
```

- `--port` — dashboard HTTP port (default `8765`)
- `--ws-port` — realtime websocket port (default `8766`)
- `--no-browser` — don't auto-open the dashboard

## Project layout

| File / folder | What it does |
|---|---|
| `app.py` | Main entry point — backend server + dashboard host |
| `gemini_live.py` | Gemini Live voice session |
| `wake_word.py` | On-device wake-word detection |
| `pc_controller.py` / `desktop_provider.py` / `browser_provider.py` | Desktop and browser control |
| `memory_store.py` | Long-term memory |
| `intelligence/` | User model, goal planner, step handlers, knowledge graph |
| `cron_scheduler.py` | Scheduled tasks |
| `research_helper.py` | Web research |
| `approval.py` / `vault_manager.py` | Approval gates, audit log, secrets vault |
| `models/wakeword/` | Wake-word models (Hey Rose / Hey Jarvis) |
| `web/` | Dashboard UI (React + Vite; prebuilt output in `web/dist`) |
| `tests/` | Test suite |
| `upgrade.md` | Full development / upgrade log |

## Tests

```bat
python -m pytest tests/ -q
```

## Notes

- Elora runs **locally on your PC** — your `.env` keys and memory stay on your machine.
- If the dashboard says "already running", Elora is already up — the command just opens the dashboard for you.
