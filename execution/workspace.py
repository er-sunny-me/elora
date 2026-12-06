"""Explicit dashboard capabilities available to graph workers."""
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import threading

from .models import ExecutionError


ROLES = {
    "supervisor": "Coordinate the supplied results into an actionable answer.",
    "planner": "Plan the requested work and identify prerequisites.",
    "research": "Ground findings in the supplied sources. Cite their names and distinguish uncertainty.",
    "coding": "Produce the requested code or edit as text. Only claim changes confirmed by tools.",
    "tool": "Report the actual result of the authorized operation.",
    "testing": "Check the supplied evidence against the requested acceptance criteria.",
    "review": "Review the supplied work for correctness and cite specific findings.",
    "judge": "Evaluate competing results against the original goal. State unresolved disagreements.",
    "general": "Answer the user's objective directly.",
    "decision": "Classify the request and return a JSON plan."
}
# Roles are host policy, never inferred from a model response.
CAPABILITIES = {
    "get_system_status": ({"tool", "general"}, set()),
    "web_search": ({"research", "tool"}, {"query"}),
    "search_memory": ({"research", "general", "tool"}, {"query"}),
    "read_document": ({"research", "coding", "testing", "review", "tool"}, {"name"}),
    "check_python": ({"testing", "coding", "tool"}, {"text", "from_task"}),
    "write_document": ({"coding", "tool"}, {"name", "text", "expected_sha256", "from_task"}),
}
NAME = re.compile(r"[a-zA-Z0-9][\w -]{0,80}\.(?:md|txt|json|csv|py|ts|tsx|css)$", re.I)
MAX_BYTES = 32768

DESCRIPTIONS = {
    "get_system_status": "Read CPU, memory and battery metrics from Elora's PC controller.",
    "web_search": "Return titles, URLs and snippets from the existing free search provider.",
    "search_memory": "Recall previously saved user memories using local embeddings.",
    "read_document": "Read a named UTF-8 workspace file and its SHA-256 digest.",
    "check_python": "Parse supplied Python source and return its syntax check and digest.",
    "write_document": "Create a file, or update a file matching an approved digest.",
}


def catalog():
    required = {"read_document": ["name"], "write_document": ["name"], "web_search": ["query"], "search_memory": ["query"]}
    outputs = {"web_search": {"type": "array", "items": {"type": "object"}},
               "search_memory": {"type": "array", "items": {"type": "object"}},
               "check_python": {"type": "object", "required": ["ok", "check", "sha256"]},
               "read_document": {"type": "object", "required": ["name", "text", "sha256"]},
               "write_document": {"type": "object", "required": ["name", "sha256"]}}
    return {name: {"description": DESCRIPTIONS[name], "roles": sorted(roles),
                   "input_schema": {"type": "object", "properties": {k: {"type": "string"} for k in sorted(keys)},
                                    "required": required.get(name, []), "additionalProperties": False},
                   "output_schema": outputs.get(name, {"type": "object"}),
                   "risk": "workspace_write" if name == "write_document" else "external_query" if name == "web_search" else "read",
                   "concurrent_safe": name != "write_document", "timeout": 60}
            for name, (roles, keys) in CAPABILITIES.items()}


def digest(data):
    return hashlib.sha256(data).hexdigest()


class WorkspaceTools:
    def __init__(self, root, controller=None):
        self.root = Path(root).resolve()
        self.controller = controller
        self.file_lock = threading.Lock()

    def validate(self, tool, args, role):
        if tool not in CAPABILITIES or role not in CAPABILITIES[tool][0]:
            raise ExecutionError("Tool is not permitted for this role")
        if not isinstance(args, dict) or set(args) - CAPABILITIES[tool][1]:
            raise ExecutionError("Invalid tool arguments")
        if not all(isinstance(v, str) and len(v.encode()) <= MAX_BYTES for v in args.values()):
            raise ExecutionError("Tool arguments exceed the supported schema")
        if tool in {"read_document", "write_document"}:
            name = args.get("name", "")
            if not NAME.fullmatch(name) or Path(name).is_reserved():
                raise ExecutionError("Use a supported plain document name in Execution Files")
        if "expected_sha256" in args and not re.fullmatch("[0-9a-f]{64}", args["expected_sha256"]):
            raise ExecutionError("Invalid expected SHA-256")
        if "from_task" in args and "text" in args:
            raise ExecutionError("Choose either literal text or a prerequisite as the source")
        if tool in {"web_search", "search_memory"} and not 1 <= len(args.get("query", "").strip()) <= 512:
            raise ExecutionError("Search needs a query of up to 512 characters")

    def _path(self, name):
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / name
        if path.is_symlink() or path.resolve().parent != self.root:
            raise ExecutionError("Linked files are outside the execution workspace")
        return path

    def _read(self, path):
        with path.open("rb") as stream:
            data = stream.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ExecutionError("Document exceeds 32 KiB")
        return data

    def execute(self, task, inputs):
        tool, args = task["tool"], task["input"]
        self.validate(tool, args, task.get("role", task["assigned_agent"]))
        if tool == "search_memory":
            if not self.controller:
                raise ExecutionError("Memory provider unavailable")
            result = self.controller.execute(tool, {"query": args["query"], "limit": 4, "local_only": True})
            if result.get("ok") is not True or not isinstance(result.get("memories"), list):
                raise ExecutionError("Memory retrieval failed")
            return json.dumps([{"id": m["id"], "content": str(m["content"])[:2000]} for m in result["memories"][:4]],
                              ensure_ascii=False)
        if tool == "web_search":
            if not self.controller:
                raise ExecutionError("Search provider unavailable")
            result = self.controller.execute(tool, {"query": args["query"], "mode": "free_fallback", "maxResults": 4})
            if result.get("ok") is not True or not result.get("results"):
                raise ExecutionError("Free web search returned no confirmed sources")
            return json.dumps([{"title": str(x.get("title", ""))[:300], "url": str(x["url"])[:2048],
                                "content": str(x.get("content", ""))[:1800]} for x in result["results"][:4]], ensure_ascii=False)
        if tool == "get_system_status":
            if not self.controller:
                raise ExecutionError("Desktop status provider is unavailable")
            data = self.controller.execute(tool, {})
            if data.get("ok") is not True:
                raise ExecutionError("Desktop status check failed")
            keys = ("cpuPercent", "ramPercent", "ramAvailableGB", "batteryPercent", "powerPlugged")
            return json.dumps({k: data[k] for k in keys if k in data})
        if "from_task" in args:
            content = inputs[task["dependencies"].index(args["from_task"])]
        else:
            content = args.get("text", "\n".join(inputs))
        if tool == "check_python":
            if not content.strip():
                raise ExecutionError("No Python source supplied")
            try:
                ast.parse(content)
            except (SyntaxError, RecursionError) as exc:
                raise ExecutionError(f"Python syntax check failed on line {getattr(exc, 'lineno', '?')}") from exc
            return json.dumps({"ok": True, "check": "python_syntax", "sha256": digest(content.encode())})
        path = self._path(args["name"])
        with self.file_lock:
            if tool == "read_document":
                data = self._read(path)
                return json.dumps({"name": path.name, "sha256": digest(data), "text": data.decode("utf-8")}, ensure_ascii=False)
            data = content.encode()
            if len(data) > MAX_BYTES or ("text" not in args and not inputs):
                raise ExecutionError("Supply document text or a bounded prerequisite result")
            expected = args.get("expected_sha256")
            if path.exists():
                current = digest(self._read(path))
                if current == digest(data):
                    return json.dumps({"name": path.name, "sha256": current})
                if current != expected:
                    raise ExecutionError("File changed or already exists. Review its digest before updating.")
            elif expected:
                raise ExecutionError("Expected file is missing")
            with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as tmp:
                temp = Path(tmp.name)
                try:
                    tmp.write(data)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                except BaseException:
                    tmp.close()
                    temp.unlink(missing_ok=True)
                    raise
            try:
                if expected:
                    if digest(self._read(path)) != expected:
                        raise ExecutionError("File changed before replacement")
                    os.replace(temp, path)
                else:
                    os.link(temp, path)  # Atomic create-if-absent, even across processes.
                if digest(self._read(path)) != digest(data):
                    raise ExecutionError("Write verification failed")
            finally:
                temp.unlink(missing_ok=True)
            return json.dumps({"name": path.name, "sha256": digest(data)})
