"""Generic Model Context Protocol (MCP) client supporting Stdio and HTTP/SSE servers."""
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("rose.mcp")

MCP_PROTOCOL_VERSION = "2024-11-05"

MCP_TEMPLATES: List[Dict[str, Any]] = [
    {
        "id": "filesystem",
        "name": "Filesystem MCP",
        "description": "Safe directory & file tools via official MCP Filesystem server.",
        "transport": "stdio",
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-filesystem", "."],
        "env": {},
        "auto_connect": True,
    },
    {
        "id": "github",
        "name": "GitHub MCP",
        "description": "Repos, issues, PRs, and code search via GitHub MCP server.",
        "transport": "stdio",
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-github"],
        "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": "${GITHUB_PERSONAL_ACCESS_TOKEN}"},
        "auto_connect": False,
    },
    {
        "id": "playwright",
        "name": "Playwright MCP",
        "description": "Structured browser automation tools via @playwright/mcp.",
        "transport": "stdio",
        "command": "npx",
        "args": ["-y", "@playwright/mcp@latest"],
        "env": {},
        "auto_connect": False,
    },
    {
        "id": "fetch",
        "name": "Web Fetch MCP",
        "description": "Markdown webpage fetching via mcp-server-fetch (uvx).",
        "transport": "stdio",
        "command": "uvx",
        "args": ["mcp-server-fetch"],
        "env": {},
        "auto_connect": False,
    },
    {
        "id": "memory",
        "name": "Memory Graph MCP",
        "description": "Official MCP persistent entity/relation knowledge memory.",
        "transport": "stdio",
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-memory"],
        "env": {},
        "auto_connect": False,
    },
]


def _safe_id(raw: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", (raw or "").strip().lower()).strip("_-")
    return (cleaned[:32] or "mcp_server")


def _mcp_tool_key(sid: str, orig_name: str) -> str:
    safe_tool = re.sub(r"[^a-zA-Z0-9_]+", "_", (orig_name or "").strip()).strip("_") or "tool"
    return f"mcp__{sid}__{safe_tool}"[:64]


def _expand_vars(text: str) -> str:
    def repl(m: re.Match) -> str:
        key = m.group(1)
        return os.environ.get(key, "")

    return re.sub(r"\$\{([A-Za-z0-9_]+)\}", repl, str(text or ""))


def _to_gemini_schema(schema: Any, depth: int = 0) -> Dict[str, Any]:
    if not isinstance(schema, dict) or depth > 5:
        return {"type": "OBJECT", "properties": {}}
    raw_type = schema.get("type", "object")
    if isinstance(raw_type, list):
        raw_type = next((t for t in raw_type if t != "null"), "string")
    g_type = str(raw_type or "object").upper()
    if g_type not in ("OBJECT", "STRING", "INTEGER", "NUMBER", "BOOLEAN", "ARRAY"):
        g_type = "STRING"
    out: Dict[str, Any] = {"type": g_type}
    if schema.get("description"):
        out["description"] = str(schema["description"])[:240]
    if g_type == "OBJECT":
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        out_props: Dict[str, Any] = {}
        for k, v in list(props.items())[:24]:
            out_props[str(k)] = _to_gemini_schema(v, depth + 1)
        out["properties"] = out_props
        req = schema.get("required")
        if isinstance(req, list):
            out["required"] = [str(r) for r in req if str(r) in out_props]
    elif g_type == "ARRAY":
        items = schema.get("items")
        out["items"] = _to_gemini_schema(items, depth + 1) if isinstance(items, dict) else {"type": "STRING"}
    elif schema.get("enum") and isinstance(schema["enum"], list) and g_type == "STRING":
        out["enum"] = [str(x) for x in schema["enum"][:20]]
    return out


class _StdioMcpSession:
    """Line-delimited JSON-RPC 2.0 client over stdio pipes."""

    def __init__(self, command: str, args: List[str], env: Optional[Dict[str, str]] = None, cwd: Optional[str] = None):
        self.command = command
        self.args = list(args or [])
        self.env = dict(env or {})
        self.cwd = cwd
        self._proc: Optional[subprocess.Popen] = None
        self._seq = 0
        self._lock = threading.Lock()
        self._pending: Dict[int, Tuple[threading.Event, List[Any]]] = {}
        self._reader_thread: Optional[threading.Thread] = None
        self._closed = False

    def _build_cmd(self) -> List[str]:
        exe = shutil.which(self.command) or os.path.expandvars(os.path.expanduser(self.command))
        if os.name == "nt" and exe.lower().endswith((".cmd", ".bat")):
            return ["cmd", "/c", exe, *self.args]
        if os.name == "nt" and exe.lower().endswith(".ps1"):
            return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", exe, *self.args]
        return [exe, *self.args]

    def start(self, timeout: float = 15.0) -> None:
        merged_env = dict(os.environ)
        for k, v in self.env.items():
            expanded = _expand_vars(v)
            if expanded:
                merged_env[str(k)] = expanded
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        self._proc = subprocess.Popen(
            self._build_cmd(),
            cwd=self.cwd if (self.cwd and os.path.isdir(self.cwd)) else None,
            env=merged_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=flags,
        )
        self._reader_thread = threading.Thread(target=self._read_loop, daemon=True, name="RoseMcpStdioRead")
        self._reader_thread.start()
        self.request(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "elora-pc-agent", "version": "1.0.0"},
            },
            timeout=timeout,
        )
        self.notify("notifications/initialized", {})

    def _read_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            for line in proc.stdout:
                if self._closed:
                    break
                raw = line.strip()
                if not raw or not raw.startswith("{"):
                    continue
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                rid = msg.get("id")
                if rid is not None:
                    with self._lock:
                        waiter = self._pending.get(rid)
                    if waiter is not None:
                        ev, box = waiter
                        box.append(msg)
                        ev.set()
        except Exception:
            pass
        finally:
            with self._lock:
                for ev, _box in self._pending.values():
                    ev.set()

    def notify(self, method: str, params: Optional[Dict[str, Any]] = None) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            return
        payload: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with self._lock:
            proc.stdin.write(line)
            proc.stdin.flush()

    def request(self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 25.0) -> Any:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise RuntimeError("MCP stdio process is not running.")
        ev = threading.Event()
        box: List[Any] = []
        with self._lock:
            self._seq += 1
            rid = self._seq
            self._pending[rid] = (ev, box)
            payload: Dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
            if params is not None:
                payload["params"] = params
            line = json.dumps(payload, ensure_ascii=False) + "\n"
            proc.stdin.write(line)
            proc.stdin.flush()
        try:
            if not ev.wait(timeout):
                raise TimeoutError(f"MCP request '{method}' timed out after {timeout}s.")
            if not box:
                err_tail = ""
                if proc.stderr is not None and proc.poll() is not None:
                    try:
                        err_tail = proc.stderr.read()[:400]
                    except Exception:
                        pass
                raise RuntimeError(f"MCP server closed while running '{method}'. {err_tail}".strip())
            msg = box[0]
            if "error" in msg and msg["error"] is not None:
                err = msg["error"]
                raise RuntimeError(str(err.get("message") if isinstance(err, dict) else err))
            return msg.get("result")
        finally:
            with self._lock:
                self._pending.pop(rid, None)

    def list_tools(self) -> List[Dict[str, Any]]:
        tools: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        for _ in range(10):
            params = {"cursor": cursor} if cursor else {}
            res = self.request("tools/list", params, timeout=20.0) or {}
            tools.extend([t for t in (res.get("tools") or []) if isinstance(t, dict)])
            cursor = res.get("nextCursor")
            if not cursor:
                break
        return tools

    def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None, timeout: float = 35.0) -> Dict[str, Any]:
        return self.request(
            "tools/call",
            {"name": name, "arguments": arguments or {}},
            timeout=timeout,
        ) or {}

    def close(self) -> None:
        self._closed = True
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


class _HttpMcpSession:
    """Streamable HTTP / JSON-RPC client for remote or local HTTP MCP servers."""

    def __init__(self, url: str, headers: Optional[Dict[str, str]] = None):
        self.url = url.strip()
        self.headers = dict(headers or {})
        self._seq = 0
        self._session_id: Optional[str] = None
        self._lock = threading.Lock()

    def start(self, timeout: float = 15.0) -> None:
        self.request(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "elora-pc-agent", "version": "1.0.0"},
            },
            timeout=timeout,
        )

    def request(self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 25.0) -> Any:
        with self._lock:
            self._seq += 1
            rid = self._seq
        payload: Dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            payload["params"] = params
        hdrs = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        for k, v in self.headers.items():
            hdrs[str(k)] = _expand_vars(v)
        if self._session_id:
            hdrs["Mcp-Session-Id"] = self._session_id
        req = urllib.request.Request(
            self.url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=hdrs,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            sid = resp.headers.get("Mcp-Session-Id")
            if sid:
                self._session_id = sid.strip()
            ctype = (resp.headers.get("Content-Type") or "").lower()
            raw = resp.read().decode("utf-8", errors="replace").strip()
        if "text/event-stream" in ctype or raw.startswith("data:") or raw.startswith("event:"):
            parsed = None
            for line in raw.splitlines():
                if line.startswith("data:"):
                    chunk = line[5:].strip()
                    if chunk and chunk != "[DONE]":
                        try:
                            parsed = json.loads(chunk)
                        except Exception:
                            pass
            if parsed is None:
                raise RuntimeError("Empty SSE response from MCP HTTP server.")
            msg = parsed
        else:
            msg = json.loads(raw) if raw else {}
        if isinstance(msg, dict) and msg.get("error"):
            err = msg["error"]
            raise RuntimeError(str(err.get("message") if isinstance(err, dict) else err))
        return msg.get("result") if isinstance(msg, dict) else {}

    def list_tools(self) -> List[Dict[str, Any]]:
        res = self.request("tools/list", {}, timeout=20.0) or {}
        return [t for t in (res.get("tools") or []) if isinstance(t, dict)]

    def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None, timeout: float = 35.0) -> Dict[str, Any]:
        return self.request("tools/call", {"name": name, "arguments": arguments or {}}, timeout=timeout) or {}

    def close(self) -> None:
        return None


class McpClientManager:
    """Manages configured MCP servers, tool discovery, and runtime invocation."""

    def __init__(self, config_path: Optional[str] = None, on_change: Optional[Callable[[], None]] = None):
        if config_path:
            self.config_path = config_path
        else:
            from src.core.workspace_manager import get_workspace_paths
            self.config_path = os.path.join(get_workspace_paths()["config_dir"], "mcp_servers.json")
        self.on_change = on_change
        self._lock = threading.RLock()
        self._servers: Dict[str, Dict[str, Any]] = {}
        self._sessions: Dict[str, Any] = {}
        self._states: Dict[str, Dict[str, Any]] = {}
        self._tools_by_server: Dict[str, List[Dict[str, Any]]] = {}
        self._tool_lookup: Dict[str, Tuple[str, str]] = {}
        self._load_config()

    def _notify(self) -> None:
        if self.on_change:
            try:
                self.on_change()
            except Exception:
                pass

    def _load_config(self) -> None:
        if not os.path.isfile(self.config_path):
            return
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            items = raw.get("servers") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
            for item in items or []:
                if not isinstance(item, dict):
                    continue
                sid = _safe_id(str(item.get("id") or item.get("name") or ""))
                self._servers[sid] = self._normalize_cfg({**item, "id": sid})
                self._states.setdefault(sid, {"status": "disconnected", "error": "", "toolCount": 0})
        except Exception as exc:
            logger.warning("Failed to load mcp_servers.json: %s", exc)

    def _save_config(self) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(self.config_path)), exist_ok=True)
        payload = {"servers": list(self._servers.values())}
        tmp = f"{self.config_path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp, self.config_path)

    @staticmethod
    def _normalize_cfg(cfg: Dict[str, Any]) -> Dict[str, Any]:
        sid = _safe_id(str(cfg.get("id") or cfg.get("name") or ""))
        transport = str(cfg.get("transport") or ("http" if cfg.get("url") else "stdio")).strip().lower()
        if transport not in ("stdio", "http"):
            transport = "stdio"
        raw_args = cfg.get("args") or []
        if isinstance(raw_args, str):
            raw_args = [a for a in raw_args.split() if a]
        return {
            "id": sid,
            "name": str(cfg.get("name") or sid).strip() or sid,
            "transport": transport,
            "command": str(cfg.get("command") or "").strip(),
            "args": [str(a) for a in raw_args],
            "env": {str(k): str(v) for k, v in (cfg.get("env") or {}).items()} if isinstance(cfg.get("env"), dict) else {},
            "url": str(cfg.get("url") or "").strip(),
            "headers": {str(k): str(v) for k, v in (cfg.get("headers") or {}).items()} if isinstance(cfg.get("headers"), dict) else {},
            "cwd": str(cfg.get("cwd") or "").strip(),
            "enabled": bool(cfg.get("enabled", True)),
            "auto_connect": bool(cfg.get("auto_connect", True)),
        }

    def _rebuild_tool_lookup(self) -> None:
        lookup: Dict[str, Tuple[str, str]] = {}
        for sid, tools in self._tools_by_server.items():
            for t in tools:
                orig = str(t.get("name") or "").strip()
                if orig:
                    lookup[_mcp_tool_key(sid, orig)] = (sid, orig)
        self._tool_lookup = lookup

    def get_tool_declarations(self) -> List[Dict[str, Any]]:
        decls: List[Dict[str, Any]] = []
        with self._lock:
            for sid, tools in self._tools_by_server.items():
                if not self._servers.get(sid, {}).get("enabled", True):
                    continue
                for t in tools:
                    orig = str(t.get("name") or "").strip()
                    if not orig:
                        continue
                    key = _mcp_tool_key(sid, orig)
                    desc = str(t.get("description") or f"MCP tool {orig} from {sid}")[:240]
                    schema = _to_gemini_schema(t.get("inputSchema"))
                    decls.append(
                        {
                            "name": key,
                            "description": f"[MCP:{sid}] {desc}",
                            "parameters": schema,
                        }
                    )
        return decls

    def list_servers(self) -> Dict[str, Any]:
        with self._lock:
            items = []
            for sid, cfg in self._servers.items():
                st = self._states.get(sid, {"status": "disconnected", "error": "", "toolCount": 0})
                tools = [
                    {
                        "mcpName": _mcp_tool_key(sid, str(t.get("name", ""))),
                        "fullName": _mcp_tool_key(sid, str(t.get("name", ""))),
                        "name": t.get("name"),
                        "description": str(t.get("description") or "")[:160],
                    }
                    for t in self._tools_by_server.get(sid, [])
                ]
                items.append({**cfg, **st, "tools": tools})
            templates = [
                {
                    **tpl,
                    "envKeys": list((tpl.get("env") or {}).keys()),
                }
                for tpl in MCP_TEMPLATES
            ]
            return {
                "configPath": self.config_path,
                "servers": items,
                "templates": templates,
                "totalTools": len(self._tool_lookup),
            }

    def _server_snapshot(self, sid: str) -> Optional[Dict[str, Any]]:
        ov = self.list_servers()
        srv = next((s for s in ov["servers"] if s["id"] == sid), None)
        return srv

    def upsert_server(self, payload: Dict[str, Any], connect: bool = True) -> Dict[str, Any]:
        cfg = self._normalize_cfg(payload)
        sid = cfg["id"]
        with self._lock:
            self._servers[sid] = cfg
            self._states.setdefault(sid, {"status": "disconnected", "error": "", "toolCount": 0})
            self._save_config()
        if connect and cfg["enabled"]:
            return self.connect_server(sid)
        self._notify()
        ov = self.list_servers()
        srv = next((s for s in ov["servers"] if s["id"] == sid), cfg)
        return {"ok": True, "server": srv, "overview": ov}

    def delete_server(self, server_id: str) -> Dict[str, Any]:
        sid = _safe_id(server_id)
        self.disconnect_server(sid)
        with self._lock:
            existed = self._servers.pop(sid, None) is not None
            self._states.pop(sid, None)
            self._tools_by_server.pop(sid, None)
            self._rebuild_tool_lookup()
            if existed:
                self._save_config()
        self._notify()
        return {"ok": existed, "overview": self.list_servers()}

    def connect_enabled(self) -> None:
        with self._lock:
            targets = [sid for sid, cfg in self._servers.items() if cfg.get("enabled") and cfg.get("auto_connect", True)]
        for sid in targets:
            self.connect_server(sid)

    def connect_server(self, server_id: str) -> Dict[str, Any]:
        sid = _safe_id(server_id)
        with self._lock:
            cfg = self._servers.get(sid)
            if cfg is None:
                return {"ok": False, "error": f"Unknown MCP server: {sid}"}
            old = self._sessions.pop(sid, None)
            self._states[sid] = {"status": "connecting", "error": "", "toolCount": 0}
        if old is not None:
            try:
                old.close()
            except Exception:
                pass

        try:
            if cfg["transport"] == "http":
                if not cfg["url"]:
                    raise ValueError("HTTP MCP server requires a valid URL.")
                sess = _HttpMcpSession(cfg["url"], headers=cfg.get("headers"))
            else:
                if not cfg["command"]:
                    raise ValueError("Stdio MCP server requires a command (e.g. npx, uvx, python).")
                sess = _StdioMcpSession(
                    cfg["command"],
                    cfg.get("args") or [],
                    env=cfg.get("env"),
                    cwd=cfg.get("cwd") or None,
                )
            sess.start(timeout=20.0)
            tools = sess.list_tools()
            with self._lock:
                self._sessions[sid] = sess
                self._tools_by_server[sid] = tools
                self._states[sid] = {"status": "connected", "error": "", "toolCount": len(tools)}
                self._rebuild_tool_lookup()
            self._notify()
            ov = self.list_servers()
            srv = next((s for s in ov["servers"] if s["id"] == sid), None)
            return {
                "ok": True,
                "serverId": sid,
                "toolCount": len(tools),
                "tools": [t.get("name") for t in tools],
                "server": srv,
                "overview": ov,
            }
        except Exception as exc:
            with self._lock:
                self._tools_by_server.pop(sid, None)
                self._states[sid] = {"status": "error", "error": str(exc)[:260], "toolCount": 0}
                self._rebuild_tool_lookup()
            self._notify()
            ov = self.list_servers()
            srv = next((s for s in ov["servers"] if s["id"] == sid), None)
            return {"ok": False, "serverId": sid, "error": str(exc), "server": srv, "overview": ov}

    def disconnect_server(self, server_id: str) -> Dict[str, Any]:
        sid = _safe_id(server_id)
        with self._lock:
            sess = self._sessions.pop(sid, None)
            self._tools_by_server.pop(sid, None)
            self._states[sid] = {"status": "disconnected", "error": "", "toolCount": 0}
            self._rebuild_tool_lookup()
        if sess is not None:
            try:
                sess.close()
            except Exception:
                pass
        self._notify()
        ov = self.list_servers()
        srv = next((s for s in ov["servers"] if s["id"] == sid), None)
        return {"ok": True, "serverId": sid, "server": srv, "overview": ov}

    def has_tool(self, full_name: str) -> bool:
        with self._lock:
            return full_name in self._tool_lookup

    def call_tool(self, full_name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        with self._lock:
            target = self._tool_lookup.get(full_name)
            sess = self._sessions.get(target[0]) if target else None
        if target is None or sess is None:
            return {"ok": False, "error": f"MCP tool '{full_name}' is not connected."}
        sid, orig_name = target
        try:
            res = sess.call_tool(orig_name, arguments or {}, timeout=45.0)
            is_err = bool(res.get("isError", False))
            blocks = res.get("content") if isinstance(res.get("content"), list) else []
            text_parts = []
            for b in blocks:
                if isinstance(b, dict) and b.get("text") is not None:
                    text_parts.append(str(b["text"]))
                elif isinstance(b, dict):
                    text_parts.append(json.dumps(b, ensure_ascii=False))
            output_text = "\n".join(text_parts).strip() or json.dumps(res, ensure_ascii=False)
            return {
                "ok": not is_err,
                "provider": f"mcp:{sid}",
                "tool": orig_name,
                "output": output_text[:12000],
                "error": output_text[:400] if is_err else "",
            }
        except Exception as exc:
            return {"ok": False, "provider": f"mcp:{sid}", "tool": orig_name, "error": str(exc)}

    def close_all(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for sess in sessions:
            try:
                sess.close()
            except Exception:
                pass
