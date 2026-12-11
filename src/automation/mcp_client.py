"""Generic Model Context Protocol (MCP) client — MCP v2.

Transports: stdio (legacy initialize handshake, newest mutually
supported version) and Streamable HTTP. HTTP first probes the
2026-07-28 stateless revision (``server/discover``, per-request
``_meta``, ``Mcp-Method``/``Mcp-Name`` headers) and falls back to the
legacy initialize handshake (2025-11-25 and earlier) when the server
does not speak it. Tools, resources, and prompts are supported;
sampling/roots/logging are deprecated upstream and intentionally not
implemented. Remote OAuth is not built in: configure an
``Authorization`` header (``Bearer ${TOKEN}``) per server — a 401
surfaces with instructions instead of failing silently.
"""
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

#: Newest legacy (initialize-handshake) revision we offer first.
MCP_PROTOCOL_VERSION = "2025-11-25"
#: Legacy revisions, newest first, for negotiation fallback.
MCP_LEGACY_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
#: Stateless revision (no initialize, per-request _meta + headers).
MCP_STATELESS_VERSION = "2026-07-28"
CLIENT_INFO = {"name": "rose-pc-agent", "version": "2.0.0"}
CLIENT_CAPABILITIES: Dict[str, Any] = {"elicitation": {}}

MCP_TEMPLATES: List[Dict[str, Any]] = [
    {
        "id": "filesystem",
        "name": "Filesystem MCP",
        "description": "Directory & file tools scoped to ONE folder. Defaults to the Rose workspace folder; set ROSE_MCP_FILESYSTEM_DIR to scope it elsewhere (never your whole drive).",
        "transport": "stdio",
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-filesystem", "${ROSE_MCP_FILESYSTEM_DIR}"],
        "env": {},
        "auto_connect": False,
    },
    {
        "id": "github",
        "name": "GitHub MCP (remote)",
        "description": "Repos, issues, PRs, and code search via GitHub's official remote MCP server. Needs a GitHub token in GITHUB_PERSONAL_ACCESS_TOKEN.",
        "transport": "http",
        "url": "https://api.githubcopilot.com/mcp/",
        "headers": {"Authorization": "Bearer ${GITHUB_PERSONAL_ACCESS_TOKEN}"},
        "env": {},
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
        "description": "Official MCP persistent entity/relation knowledge memory. Note: Rose already has built-in long-term memory; enable only if you specifically want the MCP graph too.",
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
        key, default = m.group(1), m.group(2)
        value = os.environ.get(key, "")
        return value if value else (default or "")

    return re.sub(r"\$\{([A-Za-z0-9_]+)(?::-([^}]*))?\}", repl, str(text or ""))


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



class _McpSessionBase:
    """Shared tools/resources/prompts surface for both transports."""

    protocol_version: str = ""
    mode: str = "legacy"  # or "stateless" (2026-07-28 HTTP)
    server_info: Dict[str, Any] = {}
    capabilities: Dict[str, Any] = {}

    def request(self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 25.0) -> Any:
        raise NotImplementedError

    def _paginated(self, method: str, key: str) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        for _ in range(10):
            params = {"cursor": cursor} if cursor else {}
            res = self.request(method, params, timeout=20.0) or {}
            items.extend([i for i in (res.get(key) or []) if isinstance(i, dict)])
            cursor = res.get("nextCursor")
            if not cursor:
                break
        return items

    def list_tools(self) -> List[Dict[str, Any]]:
        return self._paginated("tools/list", "tools")

    def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None, timeout: float = 35.0) -> Dict[str, Any]:
        return self.request("tools/call", {"name": name, "arguments": arguments or {}}, timeout=timeout) or {}

    def list_resources(self) -> List[Dict[str, Any]]:
        return self._paginated("resources/list", "resources")

    def list_resource_templates(self) -> List[Dict[str, Any]]:
        return self._paginated("resources/templates/list", "resourceTemplates")

    def read_resource(self, uri: str) -> Dict[str, Any]:
        return self.request("resources/read", {"uri": uri}, timeout=30.0) or {}

    def list_prompts(self) -> List[Dict[str, Any]]:
        return self._paginated("prompts/list", "prompts")

    def get_prompt(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.request("prompts/get", {"name": name, "arguments": arguments or {}}, timeout=30.0) or {}


class _StdioMcpSession(_McpSessionBase):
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
        # Template args carry ${VAR} placeholders (e.g. the filesystem
        # template's ${ROSE_MCP_FILESYSTEM_DIR}); expand them like env
        # values and headers already are. A placeholder that resolves to
        # nothing means the user never set it — fail with the variable
        # name instead of handing the server a literal "${...}" path.
        args: List[str] = []
        for raw in self.args:
            expanded = _expand_vars(raw)
            if "${" in str(raw) and not expanded.strip():
                var = re.search(r"\$\{([A-Za-z0-9_]+)", str(raw))
                raise RuntimeError(
                    f"Environment variable {var.group(1) if var else '?'} is not set; "
                    "set it before connecting this MCP server."
                )
            args.append(expanded)
        command = _expand_vars(self.command)
        exe = shutil.which(command) or os.path.expandvars(os.path.expanduser(command))
        if os.name == "nt" and exe.lower().endswith((".cmd", ".bat")):
            return ["cmd", "/c", exe, *args]
        if os.name == "nt" and exe.lower().endswith(".ps1"):
            return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", exe, *args]
        return [exe, *args]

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
        # Negotiate newest-first; a server that rejects a version gets
        # the next legacy revision offered on the same process.
        last_error: Optional[Exception] = None
        for version in MCP_LEGACY_VERSIONS:
            try:
                result = self.request(
                    "initialize",
                    {
                        "protocolVersion": version,
                        "capabilities": CLIENT_CAPABILITIES,
                        "clientInfo": CLIENT_INFO,
                    },
                    timeout=timeout,
                ) or {}
                self.protocol_version = str(result.get("protocolVersion") or version)
                self.server_info = result.get("serverInfo") or {}
                self.capabilities = result.get("capabilities") or {}
                self.mode = "legacy"
                break
            except Exception as exc:
                last_error = exc
                if self._proc is None or self._proc.poll() is not None:
                    break
        else:
            raise RuntimeError(f"MCP initialize failed for all protocol versions: {last_error}")
        if last_error is not None and not self.protocol_version:
            raise RuntimeError(f"MCP initialize failed: {last_error}")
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


class _HttpMcpSession(_McpSessionBase):
    """Streamable HTTP MCP client: 2026-07-28 stateless with legacy fallback."""

    def __init__(self, url: str, headers: Optional[Dict[str, str]] = None):
        self.url = url.strip()
        self.headers = dict(headers or {})
        self._seq = 0
        self._session_id: Optional[str] = None
        self._lock = threading.Lock()
        self.protocol_version = ""
        self.mode = "legacy"
        self.server_info: Dict[str, Any] = {}
        self.capabilities: Dict[str, Any] = {}

    def _meta(self) -> Dict[str, Any]:
        return {
            "io.modelcontextprotocol/protocolVersion": MCP_STATELESS_VERSION,
            "io.modelcontextprotocol/clientInfo": CLIENT_INFO,
            "io.modelcontextprotocol/clientCapabilities": CLIENT_CAPABILITIES,
        }

    def start(self, timeout: float = 15.0) -> None:
        # 1) Probe the stateless revision first.
        try:
            result = self._request_stateless("server/discover", {}, timeout=timeout) or {}
            self.mode = "stateless"
            self.protocol_version = MCP_STATELESS_VERSION
            self.server_info = result.get("serverInfo") or {}
            self.capabilities = result.get("capabilities") or {}
            return
        except Exception:
            pass  # legacy server: fall through to initialize handshake
        # 2) Legacy initialize, newest version first.
        last_error: Optional[Exception] = None
        for version in MCP_LEGACY_VERSIONS:
            try:
                result = self._request_legacy(
                    "initialize",
                    {"protocolVersion": version, "capabilities": CLIENT_CAPABILITIES,
                     "clientInfo": CLIENT_INFO},
                    timeout=timeout,
                ) or {}
                self.mode = "legacy"
                self.protocol_version = str(result.get("protocolVersion") or version)
                self.server_info = result.get("serverInfo") or {}
                self.capabilities = result.get("capabilities") or {}
                try:
                    self._request_legacy("notifications/initialized", {}, timeout=5.0, notification=True)
                except Exception:
                    pass
                return
            except Exception as exc:
                last_error = exc
                if "401" in str(exc) or "403" in str(exc):
                    raise  # auth problem: version fallback will not fix it
        raise RuntimeError(f"MCP HTTP initialize failed for all protocol versions: {last_error}")

    def request(self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 25.0) -> Any:
        if self.mode == "stateless":
            return self._request_stateless(method, params or {}, timeout=timeout)
        return self._request_legacy(method, params or {}, timeout=timeout)

    def _post(self, payload: Dict[str, Any], extra_headers: Dict[str, str], timeout: float) -> Any:
        hdrs = {"Content-Type": "application/json",
                "Accept": "application/json, text/event-stream"}
        for k, v in self.headers.items():
            hdrs[str(k)] = _expand_vars(v)
        hdrs.update(extra_headers)
        req = urllib.request.Request(
            self.url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=hdrs, method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                sid = resp.headers.get("Mcp-Session-Id")
                if sid:
                    self._session_id = sid.strip()
                ctype = (resp.headers.get("Content-Type") or "").lower()
                raw = resp.read().decode("utf-8", errors="replace").strip()
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise RuntimeError(
                    f"MCP server returned HTTP {exc.code} (unauthorized). Rose does not run a "
                    "browser OAuth flow for MCP yet — add an Authorization header for this "
                    "server, e.g. headers={\"Authorization\": \"Bearer ${YOUR_TOKEN}\"} via "
                    "manage_mcp_plugins install, with the token in your environment."
                ) from exc
            raise RuntimeError(f"MCP HTTP {exc.code} from {self.url}: {exc.reason}") from exc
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

    def _next_id(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    def _request_stateless(self, method: str, params: Dict[str, Any], timeout: float = 25.0) -> Any:
        body_params = dict(params)
        body_params["_meta"] = self._meta()
        headers = {"Mcp-Method": method, "MCP-Protocol-Version": MCP_STATELESS_VERSION}
        if method in ("tools/call", "prompts/get"):
            headers["Mcp-Name"] = str(params.get("name") or "")
        elif method == "resources/read":
            headers["Mcp-Name"] = str(params.get("uri") or "")
        payload = {"jsonrpc": "2.0", "id": self._next_id(), "method": method, "params": body_params}
        return self._post(payload, headers, timeout)

    def _request_legacy(self, method: str, params: Dict[str, Any], timeout: float = 25.0,
                        notification: bool = False) -> Any:
        payload: Dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notification:
            payload["id"] = self._next_id()
        headers: Dict[str, str] = {}
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        if self.protocol_version:
            headers["MCP-Protocol-Version"] = self.protocol_version
        return self._post(payload, headers, timeout)

    def close(self) -> None:
        return None


class McpClientManager:
    """Manages configured MCP servers, tool discovery, and runtime invocation."""

    #: Servers with at most this many tools are always fully declared;
    #: bigger servers load lazily via search_tools (context protection).
    SMALL_SERVER_TOOLS = 8

    def __init__(self, config_path: Optional[str] = None, on_change: Optional[Callable[[], None]] = None,
                 declaration_limit: Optional[int] = None, reconnect_backoff: float = 0.5):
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
        self._activated_tools: set = set()
        if declaration_limit is None:
            try:
                declaration_limit = int(os.environ.get("ROSE_MCP_TOOL_DECL_LIMIT", "40"))
            except ValueError:
                declaration_limit = 40
        self.declaration_limit = max(1, declaration_limit)
        self.reconnect_backoff = max(0.0, reconnect_backoff)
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

    def _tool_annotations(self, sid: str, orig_name: str) -> Dict[str, Any]:
        for tool in self._tools_by_server.get(sid, []):
            if str(tool.get("name") or "") == orig_name:
                ann = tool.get("annotations")
                return ann if isinstance(ann, dict) else {}
        return {}

    def tool_policy(self, full_name: str) -> Dict[str, Any]:
        """Approval policy from MCP tool annotations.

        readOnlyHint=true -> no approval; destructiveHint=true -> always
        approval (except full_access). Unknown annotations are treated
        as a write (safe default: normal approval rules apply).
        """
        with self._lock:
            target = self._tool_lookup.get(full_name)
            ann = self._tool_annotations(*target) if target else {}
        return {
            "readOnly": ann.get("readOnlyHint") is True,
            "destructive": ann.get("destructiveHint") is True,
            "idempotent": ann.get("idempotentHint") is True,
            "openWorld": ann.get("openWorldHint") is True,
            "annotated": bool(ann),
        }

    def search_tools(self, query: str, limit: int = 10) -> Dict[str, Any]:
        """Find MCP tools by keyword and activate them for declaration."""
        tokens = [tok for tok in re.findall(r"[a-z0-9]+", (query or "").lower()) if len(tok) > 2]
        scored: List[Tuple[int, str, str, str]] = []
        with self._lock:
            for sid, tools in self._tools_by_server.items():
                if not self._servers.get(sid, {}).get("enabled", True):
                    continue
                for tool in tools:
                    orig = str(tool.get("name") or "")
                    haystack = f"{sid} {orig} {tool.get('description') or ''}".lower()
                    score = sum(3 if tok in orig.lower() else 1 for tok in tokens if tok in haystack)
                    if score:
                        scored.append((score, sid, orig, str(tool.get("description") or "")[:160]))
            scored.sort(key=lambda item: (-item[0], item[1], item[2]))
            hits = scored[: max(1, limit)]
            for _score, sid, orig, _desc in hits:
                self._activated_tools.add(_mcp_tool_key(sid, orig))
        if hits:
            self._notify()
        return {
            "ok": True,
            "query": query,
            "tools": [
                {"name": _mcp_tool_key(sid, orig), "server": sid, "tool": orig,
                 "description": desc, "policy": self.tool_policy(_mcp_tool_key(sid, orig))}
                for _score, sid, orig, desc in hits
            ],
            "note": "Matching tools are now activated and callable by their full mcp__ name.",
        }

    def get_tool_declarations(self) -> List[Dict[str, Any]]:
        """Declarations sent to the model, lazily capped.

        Small servers (<= SMALL_SERVER_TOOLS) are always fully declared.
        Tools from big servers appear only after search_tools activates
        them, and the total never exceeds declaration_limit + activated.
        """
        decls: List[Dict[str, Any]] = []
        with self._lock:
            total = sum(len(v) for v in self._tools_by_server.values())
            lazy = total > self.declaration_limit
            for sid, tools in self._tools_by_server.items():
                if not self._servers.get(sid, {}).get("enabled", True):
                    continue
                small = len(tools) <= self.SMALL_SERVER_TOOLS
                for tool in tools:
                    orig = str(tool.get("name") or "").strip()
                    if not orig:
                        continue
                    key = _mcp_tool_key(sid, orig)
                    if lazy and not small and key not in self._activated_tools:
                        continue
                    if len(decls) >= self.declaration_limit and key not in self._activated_tools:
                        continue
                    desc = str(tool.get("description") or f"MCP tool {orig} from {sid}")[:240]
                    decls.append({
                        "name": key,
                        "description": f"[MCP:{sid}] {desc}",
                        "parameters": _to_gemini_schema(tool.get("inputSchema")),
                    })
        return decls

    # ---- resources / prompts ----

    def _session_for(self, server_id: str):
        sid = _safe_id(server_id)
        with self._lock:
            sess = self._sessions.get(sid)
        return sid, sess

    def list_resources(self, server_id: str) -> Dict[str, Any]:
        sid, sess = self._session_for(server_id)
        if sess is None:
            return {"ok": False, "error": f"MCP server '{sid}' is not connected."}
        try:
            resources = sess.list_resources()
            templates = []
            try:
                templates = sess.list_resource_templates()
            except Exception:
                pass
            return {"ok": True, "server": sid, "resources": resources, "templates": templates}
        except Exception as exc:
            return {"ok": False, "server": sid, "error": str(exc)}

    def read_resource(self, server_id: str, uri: str) -> Dict[str, Any]:
        sid, sess = self._session_for(server_id)
        if sess is None:
            return {"ok": False, "error": f"MCP server '{sid}' is not connected."}
        try:
            res = sess.read_resource(uri)
            parts = []
            for item in res.get("contents") or []:
                if isinstance(item, dict) and item.get("text") is not None:
                    parts.append(str(item["text"]))
                elif isinstance(item, dict):
                    parts.append(json.dumps({k: v for k, v in item.items() if k != "blob"},
                                            ensure_ascii=False))
            return {"ok": True, "server": sid, "uri": uri,
                    "output": ("\n".join(parts) or json.dumps(res, ensure_ascii=False))[:12000]}
        except Exception as exc:
            return {"ok": False, "server": sid, "error": str(exc)}

    def list_prompts(self, server_id: str) -> Dict[str, Any]:
        sid, sess = self._session_for(server_id)
        if sess is None:
            return {"ok": False, "error": f"MCP server '{sid}' is not connected."}
        try:
            return {"ok": True, "server": sid, "prompts": sess.list_prompts()}
        except Exception as exc:
            return {"ok": False, "server": sid, "error": str(exc)}

    def get_prompt(self, server_id: str, name: str,
                   arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        sid, sess = self._session_for(server_id)
        if sess is None:
            return {"ok": False, "error": f"MCP server '{sid}' is not connected."}
        try:
            res = sess.get_prompt(name, arguments or {})
            return {"ok": True, "server": sid, "name": name,
                    "description": res.get("description", ""),
                    "messages": res.get("messages") or []}
        except Exception as exc:
            return {"ok": False, "server": sid, "error": str(exc)}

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
            prev_attempts = int(self._states.get(sid, {}).get("reconnectAttempts", 0))
            self._states[sid] = {"status": "connecting", "error": "", "toolCount": 0,
                                 "reconnectAttempts": prev_attempts}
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
                self._states[sid] = {
                    "status": "connected", "error": "", "toolCount": len(tools),
                    "protocolVersion": getattr(sess, "protocol_version", ""),
                    "mode": getattr(sess, "mode", "legacy"),
                    "serverInfo": getattr(sess, "server_info", {}),
                    "capabilities": sorted((getattr(sess, "capabilities", {}) or {}).keys()),
                    "lastConnectedAt": int(time.time()),
                    "lastError": "",
                    "reconnectAttempts": int(self._states.get(sid, {}).get("reconnectAttempts", 0)),
                }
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
                prev = self._states.get(sid, {})
                self._states[sid] = {"status": "error", "error": str(exc)[:260], "toolCount": 0,
                                     "lastError": str(exc)[:260],
                                     "lastConnectedAt": prev.get("lastConnectedAt"),
                                     "reconnectAttempts": int(prev.get("reconnectAttempts", 0))}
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
        if target is None:
            return {"ok": False, "error": f"MCP tool '{full_name}' is not connected. "
                    "Use mcp_search_tools to find available MCP tools."}
        sid, orig_name = target
        last_exc: Optional[Exception] = None
        for attempt in range(2):
            if sess is None:
                # Bounded auto-reconnect with backoff, then retry once.
                with self._lock:
                    st = self._states.setdefault(sid, {})
                    st["reconnectAttempts"] = int(st.get("reconnectAttempts", 0)) + 1
                if self.reconnect_backoff:
                    time.sleep(self.reconnect_backoff * (attempt + 1))
                reconnected = self.connect_server(sid)
                if not reconnected.get("ok"):
                    return {"ok": False, "provider": f"mcp:{sid}", "tool": orig_name,
                            "error": f"MCP server '{sid}' disconnected and reconnect failed: "
                                     f"{reconnected.get('error', 'unknown error')}",
                            "doNotClaimDone": True}
                with self._lock:
                    sess = self._sessions.get(sid)
                if sess is None:
                    break
            try:
                res = sess.call_tool(orig_name, arguments or {}, timeout=45.0)
                # 2026-07-28 MRTR: server needs user input mid-call.
                if isinstance(res, dict) and (res.get("resultType") == "input_required"
                                              or res.get("inputRequests")):
                    return {"ok": False, "provider": f"mcp:{sid}", "tool": orig_name,
                            "needsInput": True,
                            "inputRequests": res.get("inputRequests") or [],
                            "error": "MCP server needs additional user input to finish this call "
                                     "(elicitation). Ask the user, then retry with the answer.",
                            "doNotClaimDone": True}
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
                last_exc = exc
                sess = None  # force reconnect path on next attempt
                with self._lock:
                    self._states.setdefault(sid, {})["lastError"] = str(exc)[:260]
        return {"ok": False, "provider": f"mcp:{sid}", "tool": orig_name,
                "error": str(last_exc) if last_exc else "MCP call failed.",
                "doNotClaimDone": True}

    def close_all(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for sess in sessions:
            try:
                sess.close()
            except Exception:
                pass
