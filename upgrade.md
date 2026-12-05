# pc_agent — Upgrade Log

X ka order (5 Dec 2026, ~23:01 IST): puri raat lagatar upgrade karo, har upgrade yahan likho, jab tak X na roke. GitHub par naya private repo `er-sunny-me/pc-agent` — har run ke baad commit + push. **.env hamesha local rahegi — git me kabhi nahi jayegi (gitignore + verify har push se pehle).**

## Baseline — 5 Dec 2026, 23:05 IST
- Project X se Drive par mila (`pc_agent.zip`, 35.2 MB), yahan extract hua: `~/workspace/pc-agent/pc_agent/`
- 34 Python files, ~12,900 lines. Modules: `app.py` (74KB), `pc_controller.py` (95KB), `agent_caller.py`, `gemini_live.py`, `audio_engine.py`, `browser_provider.py`, `desktop_provider.py`, `memory_store.py`, `vault_manager.py`, `wake_word.py`, `workspace_manager.py`, `approval.py`, `cron_scheduler.py`, `research_helper.py`, `inception_client.py` + `intelligence/` package (engine, orchestrator, goals_engine, knowledge_graph, reasoning_uncertainty, recommendations, temporal_behaviour, user_model, projects_sessions, schema).
- Tests: 8 test files in `tests/` (workflows, approval levels, desktop workspace, live recovery, project sessions, user intelligence, vault manager).
- **Baseline check: saare Python files `py_compile` PASS.** ✅
- Git: local repo init, baseline commit `d57c8fe` (73 files). `.env` tracked NAHI hai — verify kiya. `.gitignore` me `.env`, `__pycache__`, `web/node_modules`, `.tools` excluded.

## Upgrade roadmap (priority order)
1. **Live-session robustness** — `gemini_live.py`: reconnect/backoff, session-drop recovery (tests/test_live_recovery.py ko aadhaar banao), audio pipeline ke edge cases.
2. **Memory quality** — `memory_store.py`: recall ranking, dedup, purani memories ka decay/compression.
3. **Intelligence layer** — `intelligence/orchestrator.py` + `goals_engine.py`: multi-step planning, failure par re-plan, uncertainty ka sahi use.
4. **Safety/approval** — `approval.py`: destructive actions (delete, send, purchase-type) par pakka approval gate, audit log.
5. **Desktop/browser reliability** — `pc_controller.py` (95KB, sabse bada file): flaky UI actions par retry + verify-after-action.
6. **Wake word** — `wake_word.py`: hey_jarvis model (openWakeWord, verified pack) ke saath sahi integration + false-positive guard.
7. **Tests badhao** — har naye upgrade ke saath test; Linux par jo tests chal sakte hain wo green rakho (Windows-only deps wale skip, jhootha pass kabhi nahi).
8. **Code health** — bade files me dead code, consistent logging, type hints jahan fayda ho.

## Run log
_(har upgrade run yahan timestamp ke saath append hoga — kya badla, kyun, test result, commit hash)_

### Run 1 — 5 Dec 2026, 23:08 IST (roadmap #1: live-session robustness)
- **`gemini_live.py` — ek kharab frame / ek crash karta callback ab poora live session nahi maarta:**
  - `_handle_message` me decode/JSON/base64 errors ab skip hote hain (log + continue), session zinda rehta hai.
  - Server-sent `{"error": {...}}` payload ab samjha jata hai: 400/401/403/404 ya INVALID_ARGUMENT/UNAUTHENTICATED/PERMISSION_DENIED → `_FatalLiveError`, retry NAHI (ek baar `on_error`); 429/500/502/503/504 ya UNAVAILABLE/INTERNAL → transient, existing reconnect loop se retry.
  - Saare callbacks (`on_audio_out`, transcripts, `on_setup_complete`, `on_interrupted`, `on_turn_complete`) try/except me — ek callback ka crash session nahi todta.
  - `_dispatch_tool_calls` me tool-response send fail (socket band) ab silent warning hai, unretrieved task exception nahi.
- **`pc_controller.py` — 1-line Linux import guard:** `user32 = ctypes.windll.user32 if hasattr(ctypes, "windll") else None`. Windows par behaviour bilkul same; Linux par module ab import hota hai (pehle `AttributeError` par saare tests import-fail hote the). Win32-only functions Linux par ab bhi fail karenge — wo Windows-only hain.
- **Tests — `tests/test_live_recovery.py` me 4 naye:** malformed frame + bad base64 audio session nahi todte; raising `on_audio_out` callback session nahi todta; server 401 → no retry + ek `on_error`; server 503 → retry + recover.
- **Test result (honest):** pehle Linux par **0 tests chalte the** (8/8 modules import-fail). Ab `xvfb-run` + local venv (`~/workspace/pc-agent/.venv`, websockets/mss/psutil/pillow/numpy/pyperclip/pyautogui/pynput) me **34 tests chale, 25 pass, 5 fail, 4 error**. Live-recovery: **8/8 pass.** Baaki 9 fail/error pehle se maujood Windows-only gaps hain, meri change se nahi aaye: `sounddevice` missing (audio tests), `ctypes.WINFUNCTYPE` Linux par nahi (window-enumeration tests), wake-word model + Hermes discovery Windows paths. Ye X ke Windows PC par chalne chahiye — Linux par inka fail hona expected hai.
- **Commit:** `a751381` (+ log commit `157a920`) — ✅ pushed to GitHub `er-sunny-me/pc-agent` master:main. ⚠️ Push ke waqt GitHub ne notice diya: *"This repository moved. Please use the new location: git@github.com:er-sunny-me/elora.git"* — repo ka naam badal kar `elora` kar diya gaya lagta hai; push redirect se chal gaya, lekin agle run me remote URL check karna.
