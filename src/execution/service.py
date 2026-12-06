"""Bridge Elora's threaded HTTP handler to one long-lived async execution loop."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import threading

from .models import ExecutionError, Limits, Model, Models
from .workspace import WorkspaceTools


def configuration(root, env):
    path = Path(env.get("ELORA_EXECUTION_CONFIG") or Path(root) / "execution.json")
    cfg = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    if not isinstance(cfg, dict) or set(cfg) - {"limits", "profile", "models", "free_only", "decision_model", "checkpoints"}:
        raise ExecutionError("Invalid execution configuration")
    profile = cfg.get("profile", "balanced")
    if profile not in {"balanced", "low_resource", "performance"}:
        raise ExecutionError("Unknown execution profile")
    defaults = {"low_resource": {"tasks": 2, "agents": 1}, "performance": {"tasks": 6, "agents": 4}}
    limits = Limits(**{**defaults.get(profile, {}), **cfg.get("limits", {})})
    free = cfg.get("free_only", True)
    if type(free) is not bool:
        raise ExecutionError("free_only must be a JSON boolean")
    entries = [Model(**m) for m in cfg.get("models", [])]
    local = env.get("ELORA_LOCAL_MODEL", "")
    if local:
        entries.append(Model("ollama-local", "ollama", local, "http://127.0.0.1:11434/v1/chat/completions",
                             pricing="local", parallel=1))
    checkpoints = cfg.get("checkpoints", True)
    if type(checkpoints) is not bool:
        raise ExecutionError("checkpoints must be a JSON boolean")
    return entries, free, limits, cfg.get("decision_model", ""), checkpoints


def lock_workspace(path):
    handle = path.open("a+b")
    try:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        raise ExecutionError("Another execution engine owns this workspace") from exc
    return handle


class Service:
    def __init__(self, backend):
        from src.voice.gemini_live import ENV_PATH, parse_env_file
        self.env = {**os.environ, **parse_env_file(ENV_PATH)}
        self.enabled = self.env.get("ELORA_EXECUTION_ENABLED", "1") != "0"
        self.error = ""
        self.loop = self.thread = self.engine = None
        self.owner = self.temporary = None
        if not self.enabled:
            return
        try:
            from .engine import Engine
            root = Path(backend.workspace_info["root"])
            entries, free, limits, decision, checkpoints = configuration(root, self.env)
            self.owner = lock_workspace(root / ".execution.lock")
            db_path = backend.memory_store.db_path
            if not checkpoints:
                self.temporary = tempfile.TemporaryDirectory()
                db_path = str(Path(self.temporary.name) / "execution.sqlite")

            def key(name):
                if name == "GEMINI_API_KEY":
                    return backend.settings.api_key
                if name == "INCEPTION_API_KEY":
                    return backend.settings.inception_api_key
                if name == "OPENROUTER_API_KEY":
                    return getattr(backend.settings, "openrouter_api_key", "")
                if name == "OPENCODE_API_KEY":
                    return getattr(backend.settings, "opencode_api_key", "")
                if name == "OPENAI_API_KEY":
                    return getattr(backend.settings, "openai_api_key", "")
                return self.env.get(name, "")

            models = Models(entries, free, limits, key)
            self.engine = Engine(db_path, models,
                                 WorkspaceTools(self.env.get("ELORA_EXECUTION_FILES") or root / "Execution Files", backend.controller),
                                 backend._broadcast, decision)
            self.loop = asyncio.new_event_loop()
            self.thread = threading.Thread(target=self._run, daemon=True, name="EloraExecution")
            self.thread.start()
        except ImportError:
            self.enabled = False
            self.error = "Install requirements.txt in the Elora virtual environment to enable graph execution."
            self.close()
        except (OSError, ValueError, TypeError, KeyError) as exc:
            self.enabled = False
            self.error = str(exc) if isinstance(exc, ExecutionError) else "Invalid execution configuration. Check execution.json."
            self.close()

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.call_soon(self.engine.recover)
        try:
            self.loop.run_forever()
        finally:
            self.loop.run_until_complete(self.loop.shutdown_asyncgens())
            self.loop.close()

    async def _dispatch(self, path, session, body):
        if path == "/api/execution" and body is None:
            return self.engine.snapshot(session)
        if path == "/api/execution" and isinstance(body, dict):
            return self.engine.submit(session, body)
        if path == "/api/execution/tasks" and isinstance(body, dict) and isinstance(body.get("request_id"), str):
            return self.engine.extend(session, body["request_id"], body.get("tasks"))
        if path == "/api/execution/control" and isinstance(body, dict):
            key, action, tid = (body.get(n) for n in ("request_id", "action", "task_id"))
            if not isinstance(key, str) or not isinstance(action, str) or (tid is not None and not isinstance(tid, str)):
                raise ExecutionError("Invalid execution control")
            return await self.engine.control(session, key, action, tid)
        raise ExecutionError("Invalid execution request")

    def request(self, path, session, body=None):
        if not self.enabled:
            if body is None:
                return {"enabled": False, "error": self.error, "runs": []}
            raise ExecutionError(self.error or "Execution engine disabled")
        if not re.fullmatch("[a-f0-9]{32,64}", session):
            raise ExecutionError("A dashboard execution session token is required")
        owner = hashlib.sha256(session.encode()).hexdigest()
        return asyncio.run_coroutine_threadsafe(self._dispatch(path, owner, body), self.loop).result()

    def close(self):
        if self.loop and self.thread.is_alive():
            asyncio.run_coroutine_threadsafe(self.engine.close(), self.loop).result()
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join()
        if self.owner:
            self.owner.close()
        if self.temporary:
            self.temporary.cleanup()
