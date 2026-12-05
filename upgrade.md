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

### Run 3 — 5 Dec 2026, 23:20 IST (roadmap #3: intelligence layer — orchestrator reliability)
- **Research: skipped (approach already well-known)** — classified retries (fatal vs transient), exponential backoff, aur confidence-gated escalation standard patterns hain; is run me sawal ye nahi tha ki approach kya ho, balki Elora ke orchestrator me ye sahi tarike se kaise wire ho. Isiliye web research ki zaroorat nahi padi.
- **`intelligence/orchestrator.py` — provider failures ab classified hain:** naya `_ProviderFailure` (kind `fatal` | `transient`) + `_classify_http_status` — 400/401/403/404/405/422 fatal (dobara try karna bekaar), 429/5xx/network transient. `_call_mercury` / `_call_gemini_text` ab `HTTPError` / `URLError` / bad JSON ko classified exception me badalte hain (pehle raw exception `run_subtask` me chup-chaap swallow hota tha).
- **`intelligence/orchestrator.py` — naya `_try_provider`:** fatal failure par ek hi attempt, retry NAHI; transient par `retries` tak exponential backoff (`backoff_base * 2**n`, default 0.5s) ke saath retry. Bina key wala provider "unavailable" hai, failure nahi — `fallbacks` stat ab inflate nahi hota. Har attempt `providerAttempts` list me record hota hai (provider, outcome, attempt no., error, HTTP status) aur result me wapas milta hai.
- **`intelligence/orchestrator.py` — confidence-aware escalation (uncertainty ka sahi use):** `run_subtask` ab pehle local heuristic chalata hai aur uske result me `"confidence"` (0–1) padhta hai. Confidence `escalate_below` (default 0.55) se kam ho to LLM ko second opinion ke liye escalate karta hai — `use_llm=False` hone par bhi. Confidence na ho to purana behaviour bilkul same (local trusted, no escalation). `escalate_below=None` se escalation band ki ja sakti hai. Successful escalation `stats["escalations"]` me gini jati hai; naye stats: `fatal_failures`, `transient_failures`, `escalations`.
- **Behaviour preserved:** local crash + `use_llm=False` → pehle jaisa `ok: False`; saare LLM fail → local result fallback (`local_heuristic_fallback`); local-only route (`classification`) ka provider label `local_heuristic` hi rehta hai. Bonus fix: pehle LLM fail hone ke baad `local_fn` ka exception `run_subtask` se uncaught bahar nikal jata tha — ab `ok: False` return hota hai. Note: `local_fn` ab hamesha pehle chalta hai (confidence padhne ke liye) — engine ka `_local_extract` pure/deterministic hai, isliye side-effect ka koi risk nahi.
- **Tests — `tests/test_orchestrator_reliability.py` me 13 naye (offline, mocked):** 401 fatal → 1 attempt, no retry, next provider; 503 transient → retry + backoff sleep 0.5s; transient exhaust → local fallback; low-confidence (0.3) → escalate, `escalated=True`; high-confidence (0.9) / no-confidence → no LLM call; `escalate_below=None` → escalation off; local crash bina LLM → fail, LLM ke saath → recover; HTTP 401/429/500 + URLError classification; local-only route label. **13/13 pass.**
- **Test result (honest):** Linux-runnable subset (2 files `sounddevice`/PortAudio ke bina collect nahi hote — Run 1/2 se pehle ka gap): **52 tests chale, 45 pass, 7 fail.** Baseline check (`git stash` karke dobara): **wahi 7 fail, 32 pass** — meri change se koi regression nahi; 7 fail sab pehle se maujood Windows-only gaps hain (`ctypes.WINFUNCTYPE`, `sounddevice`/PortAudio, wake-word Windows paths).
- **Git:** commit + push — status neeche.
- **Commit:** `781a687` — ✅ pushed to GitHub `er-sunny-me/elora` master:main.

### Run 2 — 5 Dec 2026, 23:15 IST (roadmap #2: memory quality)
- **`memory_store.py` — dedup on save:** `save_memory` ab pehle same-category me duplicate dhoondhta hai — normalized text exact match, phir local-vector cosine ≥ 0.93 (near-duplicate). Milne par nayi row nahi banti: purani memory ka `updated_at` refresh + importance max hoti hai, return me `{"deduped": true, "dedupReason": "exact"|"near-duplicate"}`. Alag category me same shabd duplicate NAHI mana jata (fact vs preference ka matlab alag ho sakta hai).
- **`memory_store.py` — recency-aware recall:** `search_memories` scoring me ab 90-day half-life wala freshness bonus (max +0.08) — relevance tie hone par nayi memory pehle aati hai; semantic match aur importance ab bhi dominant hain.
- **`memory_store.py` — naye methods `prune_memories()` aur `merge_duplicate_memories()`:** purani (default 180+ din) low-importance memories delete karo, important (default ≥4) hamesha safe; pehle se DB me pade duplicates ko collapse karo (sabse important/phir newest copy rehti hai). Dono me `dry_run=True` pehle dekh sakte ho, kuch delete nahi hota.
- **Tests — `tests/test_memory_quality.py` me 7 naye:** exact dup, case/punctuation variant, distinct memories alag rehti hain, cross-category same text alag, recency tie-break, prune (dry-run + real, important purani safe), merge (dry-run + real, important copy rehti hai). **7/7 pass.**
- **Test result (honest):** Linux-runnable subset (2 files `sounddevice`/PortAudio ke bina collect nahi hote — system lib missing, no sudo; ye Run 1 se pehle ka gap hai): **39 tests chale, 32 pass, 7 fail.** Baseline check (`git stash` karke dobara): **wahi 7 fail, 25 pass** — meri change se koi regression nahi; 7 fail sab pehle se maujood Windows-only gaps hain (`ctypes.WINFUNCTYPE`, `sounddevice`/PortAudio, wake-word Windows paths). Full suite collect karne ke liye venv me `pytest` install karna pada (pehle nahi tha) + `sounddevice` install kiya lekin PortAudio system lib ke bina import nahi hota.
- **Git:** remote `origin` set kiya → `ssh://git@ssh.github.com/er-sunny-me/elora.git` (Run 1 ke rename notice ka fix — ab `git push origin` seedha elora par jayega).
- **Commit:** `ce6bfc6` — ✅ pushed to GitHub `er-sunny-me/elora` master:main.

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
