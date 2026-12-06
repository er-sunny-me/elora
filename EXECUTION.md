# Parallel agent execution

Open **Tasks → Agent execution**, enter `system status`, and choose **Run objective**. Expand the result for actual CPU, memory and battery readings. This path works without a model. Try `Research solar eclipses` for a free web search with source URLs. The search depends on upstream availability.

## Installation and free inference

Use Elora's existing virtual environment. The repository includes the built dashboard.

```powershell
.\.venv\Scripts\python -m pip install -r requirements.txt
.\.venv\Scripts\python app.py
```

For local inference, run Ollama with a model already installed on your PC. Set `ELORA_LOCAL_MODEL` in the project's `.env` to the exact model name shown by `ollama list`. Restart Elora. A single shared local inference slot limits GPU memory use. [Ollama API](https://docs.ollama.com/openai)

For multiple models, create `execution.json` in the Rose workspace shown on the dashboard, or point `ELORA_EXECUTION_CONFIG` to its full path. Replace the two model names below with IDs from your installation or provider account. The remote entry starts blocked by its unknown pricing.

```json
{
  "profile": "balanced",
  "free_only": true,
  "checkpoints": true,
  "decision_model": "local-text",
  "limits": {
    "agents": 3, "tasks": 4, "calls": 12, "tokens": 64000, "output_tokens": 768,
    "tools": 12, "retries": 2, "duration": 300, "depth": 2
  },
  "models": [
    {
      "id": "local-text", "provider": "ollama", "model": "YOUR_INSTALLED_MODEL",
      "endpoint": "http://127.0.0.1:11434/v1/chat/completions",
      "pricing": "local", "parallel": 1, "context": 8192, "rpm": 20, "tpm": 64000
    },
    {
      "id": "gemini-text", "provider": "google", "model": "YOUR_GEMINI_TEXT_MODEL",
      "endpoint": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
      "key_env": "GEMINI_API_KEY", "pricing": "unknown", "context": 32768,
      "roles": ["general", "decision", "planner", "review", "judge"], "structured": true
    }
  ]
}
```

For remote free inference, verify that the specific endpoint, account and model enforce a free quota without paid overflow. Set `pricing` to `free` and `free_until` to the last verified date in `YYYY-MM-DD` format. Recheck the entitlement before renewal. The engine enforces the local declaration. It has no access to the provider's billing contract. Use `local` only for on-device inference behind a loopback address. Explicit paid operation requires both `"free_only": false` and a model marked `"pricing": "paid"`. Unknown and expired entries stay blocked.

Configure RPM and TPM for the quota allocated to Elora. Models with the same provider ID share that provider's strictest limits. A 429 activates a provider-wide cooldown. Unpinned workers may use another eligible provider. Pinned model-comparison workers keep their identities. OpenAI-compatible endpoints can serve Inception, Gemini text, OpenAI, OpenRouter, Groq, NVIDIA NIM, Ollama and custom deployments. For Anthropic Messages use `"protocol": "anthropic"`, `https://api.anthropic.com/v1/messages` and its key variable. Models must accept the selected protocol and output limit. Existing settings supply Gemini and Inception keys. [Gemini compatibility](https://ai.google.dev/gemini-api/docs/openai) · [Anthropic Messages](https://platform.claude.com/docs/en/api/messages/create)

Select `low_resource` for one agent and two tasks, or `performance` for four agents and six tasks. The dashboard can lower run-specific limits. The duration includes planning, dispatch and approval time in seconds. Setting `depth` to zero disables model-driven decomposition. The planner creates one generation of workers. Set `checkpoints` to false for a temporary database cleared on shutdown. Set `ELORA_EXECUTION_ENABLED=0` to disable the panel and engine. Restart after configuration changes.

## Modes and examples

| Mode | Dashboard input | Execution |
| --- | --- | --- |
| Auto | `system status` | One PC controller read, zero model calls |
| Single Agent | `Explain how eclipses occur` | One text worker |
| Multi-Task | Enter `system status` and `Research solar eclipses` on separate lines | Two independently cancellable tool tasks |
| Multi-Agent | `Outline a four-week piano practice plan` | Research and planner roles work concurrently, then a judge synthesizes their results |
| Multi-Model | `Explain the difference between rhythm and tempo` | Two eligible model IDs answer, then a judge compares them |

For a repeatable coding workflow, enter **Create and check a greeting function**, open **Task graph**, and paste the array below. A failing syntax check can return the draft to its producer. The dashboard displays the exact text before requesting write approval.

```json
[
  {"id":"code","role":"coding","objective":"Return only Python source defining greet(name) that returns a greeting. No Markdown."},
  {"id":"syntax","role":"testing","objective":"Parse the Python source","dependencies":["code"],
   "tool":"check_python","input":{"from_task":"code"}},
  {"id":"save","role":"tool","objective":"Save the verified draft","dependencies":["code","syntax"],
   "tool":"write_document","input":{"name":"greeting.py","from_task":"code"}}
]
```

The default file root is `Execution Files` under the Rose workspace. Point `ELORA_EXECUTION_FILES` to an authorized project directory to work there. Files use plain names under that root. Reading returns UTF-8 text and a SHA-256 digest. Updating an existing file requires its digest in `expected_sha256`. Writes use writer serialization, atomic create or replace, and readback. External editors do not participate in the engine's lock. The file limit is 32 KiB.

## API and events

Send requests to the existing loopback server. Each request takes an `X-Execution-Session` header containing a random 32–64 character lowercase hexadecimal token. Generate one per session and reuse it for reads and controls. The browser keeps it in tab session storage. The database stores a one-way digest. Closing the tab can remove its access to history. Treat the token and local database as private.

| Method and path | Input | Result |
| --- | --- | --- |
| GET /api/execution | Session header | Feature status, limits, allowed model IDs, tool schemas, session runs and recent events |
| POST /api/execution | `objective`, optional `mode`, `tasks`, `agents`, `authorized_tools`, `parallel_tasks`, `parallel_agents` | HTTP 202 and `request_id`. Read the run for its outcome. |
| POST /api/execution/tasks | `request_id`, `tasks` | Add nodes to an active graph after ID, permission and dependency checks |
| POST /api/execution/control | `request_id`, `action`, optional `task_id` | Actions are `cancel`, `pause`, `resume`, `approve` and `retry` |

Supported mode values are `auto`, `single`, `multi_agent`, `multi_task` and `multi_model`. A ready task with higher `priority` is admitted first within its run. Each task has its own ID, role, optional pinned model, dependencies, timeout, state, output and error. Use `contains` for an exact output requirement. Pause suspends new dispatch. Cancellation closes supported async calls. A synchronous controller operation can finish in its thread after its result has been discarded.

Define a temporary specialist using `"agents":{"editor":{"role":"review","instructions":"Use plain English","model":"local-text","tools":[],"timeout":30}}`, then assign a task to `editor`. Host policy enforces the base role's capability ceiling. In Auto mode, `authorized_tools` can offer exact operations such as `[{"role":"research","tool":"read_document","input":{"name":"brief.md"}}]`. The decision model can select only granted operations and arguments. Use an explicit graph when the operation is mandatory. GET returns the tool registry and input/output schemas.

The existing WebSocket emits `execution_changed` with a message type and timestamp. Refresh the session snapshot on this signal or after reconnect. Scoped in-memory events carry sender, receiver, request ID, task ID, type, status and timestamp. The dashboard also polls while open. Status records expose actual stages, agent assignments, model usage, durations and errors.

## Architecture, recovery and security

The HTTP service hands submissions to a dedicated asyncio loop. Simple routes bypass planning. A configurable decision model proposes complex graphs. Invalid output falls back to deterministic routing. Topological validation rejects cycles and missing dependencies. The scheduler dispatches independent nodes up to the host and run ceilings. Each worker uses a compiled LangGraph execute–verify loop. SQLite records task boundaries, verified outputs and resource reservations. Provider-reported tokens and conservative reservations are tracked separately.

The engine retains 30 finished runs per session and all active runs. A bounded in-memory event queue carries brief status messages. Workers receive at most 5,000 characters per prerequisite. Shared project documents come through the scoped file tool. The existing user memory and voice conversation keep their original entry points. The engine rejects recognized credentials in input and redacts known keys in output. Free-form text can still contain sensitive information that pattern matching cannot identify.

One engine owns a workspace. Recovery skips completed nodes and checks content hashes before replaying a write. An indeterminate model call requires explicit retry. The original model and tool budgets apply after retry. Provider reservations and 429 cooldowns survive restarts with checkpoints enabled. Independent branches continue when a sibling fails.

Use an explicitly granted `search_memory` operation to recall saved preferences or facts. This uses the existing controller approval policy and local embeddings. Only the four returned memory IDs and bounded text excerpts enter the task context. The free-only switch applies to the new execution API. Existing Mercury, Gemini Live and cron entry points keep their own provider settings.

Python enforces tool permissions. Workers can read or write scoped documents, check Python syntax, read system status and run free searches. Shell, browser control and publishing use the existing interactive controller. This release accepts text input. Python verification checks syntax. Arbitrary project test runners, live vision input and independent factual verification of open-ended answers need additional adapters. A judge returns a model assessment. The service is intended for one desktop owner.

## Framework selection

The integration uses LangGraph 1.2.25 (MIT), Python asyncio and graphlib, the existing SQLite database and HTTPX. LangGraph supplies the worker state machine. The host scheduler owns cross-run limits, cancellation, file approval and recovery. Deep Agents and Google ADK would add another agent runtime here. LiteLLM would add another model-routing layer. MCP is applicable when an external tool server is needed. The current tools run in-process. [LangGraph Graph API](https://docs.langchain.com/oss/python/langgraph/graph-api) · [Deep Agents](https://github.com/langchain-ai/deepagents) · [Google ADK](https://github.com/google/adk-python) · [LiteLLM](https://github.com/BerriAI/litellm) · [MCP SDK](https://github.com/modelcontextprotocol/python-sdk)

## Verification

```powershell
.\.venv\Scripts\python -m unittest discover -s tests -p test_execution.py -v
npm.cmd --prefix web run build
```

The tests use temporary SQLite databases and real files. A dashboard integration test submits a graph to a loopback HTTP server, approves a write, checks session isolation and verifies the file. Provider tests use mocked HTTP transports for reproducible concurrency, fallback and usage measurements. The benchmark prints elapsed time for the same three-node graph at concurrency one and two. This includes local scheduling, graph and checkpoint overhead. Live provider latency and billing require a separately verified endpoint.

## Changed files

| Files | Purpose |
| --- | --- |
| `execution/__init__.py`, `execution/service.py` | Package, configuration, ownership lock and HTTP-to-async bridge |
| `execution/engine.py`, `execution/planning.py` | Checkpoints, agent roles, decision routing, DAG scheduling, controls and verification |
| `execution/models.py`, `execution/workspace.py` | Provider transports, budgets, cooldowns, scoped tools and atomic writes |
| `app.py`, `pc_controller.py` | Dashboard routes, service lifecycle, WebSocket invalidation and local-only memory lookup |
| `web/src/App.tsx`, `web/src/components/TaskPanel.tsx`, `web/src/components/ExecutionPanel.tsx` | Tasks navigation, input, progress, approvals and controls |
| `web/src/api.ts`, `web/src/types.ts`, `web/src/hooks/useAgentSocket.ts`, `web/src/styles.css` | Session requests, UI data contracts, refresh and layout |
| `web/dist/index.html`, `web/dist/assets/index-*.js`, `web/dist/assets/index-*.css`, `web/tsconfig.tsbuildinfo` | Rebuilt shipped dashboard and TypeScript build metadata |
| `requirements.txt`, `.env.example`, `README.md`, `EXECUTION.md` | Dependencies, configuration and usage |
| `tests/test_execution.py`, `tests/test_memory_quality.py` | Execution acceptance tests and explicit SQLite fixture cleanup on Windows |
