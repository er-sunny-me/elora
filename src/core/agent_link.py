"""Agent Link — agent-to-agent API over the Tailscale network.

X's agents live on several devices (PC, VPS, mobile, ...). Tailscale
gives those devices a private network; this module gives them a small
protocol to talk over it (docs/agent-link.md). Phase 1 is Rose-PC as
the server: another agent can identify it, read safe status, and send
a message/task that runs through the normal agent path — approvals
included, never bypassed.

Security model (the dashboard stays localhost-only; this is the ONLY
surface ever exposed beyond loopback, and only when X turns it on):
- Off by default. Enabling is a Settings toggle.
- Binds ONLY to this device's Tailscale IP (100.64.0.0/10) — never
  0.0.0.0, never the LAN. No Tailscale IP detected -> no bind, and
  the reason is reported to the dashboard instead of guessing.
- Every /agent/* request needs ``Authorization: Bearer <token>``
  (pairing token generated in Settings, stored DPAPI-encrypted with
  the other settings secrets). Constant-time compare, per-IP rate
  limit, small body/text caps.
- Responses carry blind/safe fields only: no secrets, no vault data,
  no file contents. The token never appears in a response or a log.
- Every authenticated contact is reported through ``on_event`` so the
  dashboard log/toast shows remote activity — X is never surprised.
"""
import hmac
import ipaddress
import json
import logging
import os
import secrets
import subprocess
import threading
import time
import urllib.parse
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger("rose.agent_link")

PROTOCOL_VERSION = 1
DEFAULT_AGENT_LINK_PORT = 8767
MAX_BODY_BYTES = 64 * 1024
MAX_TEXT_CHARS = 4000
MAX_PEER_NAME_CHARS = 40
MAX_JOBS_KEPT = 50
RATE_LIMIT_PER_MINUTE = 60
AUTH_FAIL_LIMIT_PER_MINUTE = 10
MAX_WAIT_SECONDS = 25.0

# Tailscale assigns addresses from the CGNAT range 100.64.0.0/10.
_TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")


def is_tailscale_ip(value: str) -> bool:
    """True only for a valid IPv4 address inside Tailscale's range."""
    try:
        return ipaddress.ip_address(str(value or "").strip()) in _TAILSCALE_NET
    except ValueError:
        return False


def parse_tailscale_status(payload: Any) -> Dict[str, Any]:
    """Extract this device's tailnet identity from `tailscale status
    --json` output. Pure helper so the parsing is testable."""
    result: Dict[str, Any] = {"available": False, "ip": "", "name": "", "dnsName": ""}
    if not isinstance(payload, dict):
        return result
    self_node = payload.get("Self")
    if not isinstance(self_node, dict):
        return result
    ips = self_node.get("TailscaleIPs") or []
    ip = next((str(x) for x in ips if is_tailscale_ip(str(x))), "")
    if not ip:
        return result
    result.update(
        available=True,
        ip=ip,
        name=str(self_node.get("HostName") or "")[:80],
        dnsName=str(self_node.get("DNSName") or "").rstrip(".")[:120],
    )
    return result


def detect_tailscale(runner: Optional[Callable[..., Any]] = None) -> Dict[str, Any]:
    """Ask the local Tailscale client who this device is.

    Graceful absence: no CLI, daemon down, timeout, bad JSON — all
    return available=False with a short human reason. Never raises,
    never blocks longer than the subprocess timeout.
    """
    run = runner or subprocess.run
    kwargs: Dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = run(
            ["tailscale", "status", "--json"],
            capture_output=True,
            text=True,
            timeout=4,
            **kwargs,
        )
    except FileNotFoundError:
        return {"available": False, "ip": "", "name": "", "dnsName": "",
                "error": "Tailscale is not installed on this PC."}
    except Exception:
        return {"available": False, "ip": "", "name": "", "dnsName": "",
                "error": "Could not ask Tailscale for this device's address."}
    if getattr(proc, "returncode", 1) != 0:
        return {"available": False, "ip": "", "name": "", "dnsName": "",
                "error": "Tailscale is installed but not connected. Sign in to Tailscale first."}
    try:
        payload = json.loads(proc.stdout or "{}")
    except Exception:
        payload = {}
    parsed = parse_tailscale_status(payload)
    if not parsed["available"]:
        parsed["error"] = "Tailscale is running but this device has no tailnet address yet."
    return parsed


def generate_pairing_token() -> str:
    return "rose-link-" + secrets.token_urlsafe(32)


def _clean_peer_name(raw: Any) -> str:
    name = " ".join(str(raw or "").split())[:MAX_PEER_NAME_CHARS].strip()
    return name or "unknown-agent"


class AgentLinkService:
    """Owns the tailnet-facing HTTP server and the peer/job registries.

    All agent behaviour is injected: ``message_handler(peer, text,
    kind) -> str`` runs the message through the normal agent path
    (blocking; called on a worker thread), ``hello_provider`` /
    ``status_provider`` return the blind payloads, ``on_event``
    reports activity to the dashboard.
    """

    def __init__(
        self,
        *,
        enabled_getter: Callable[[], bool],
        token_getter: Callable[[], str],
        hello_provider: Callable[[], Dict[str, Any]],
        status_provider: Callable[[], Dict[str, Any]],
        message_handler: Callable[[str, str, str], str],
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        port: int = DEFAULT_AGENT_LINK_PORT,
        detector: Callable[[], Dict[str, Any]] = detect_tailscale,
        clock: Callable[[], float] = time.time,
    ):
        self._enabled_getter = enabled_getter
        self._token_getter = token_getter
        self._hello_provider = hello_provider
        self._status_provider = status_provider
        self._message_handler = message_handler
        self._on_event = on_event or (lambda event: None)
        self.port = int(port)
        self._detector = detector
        self._clock = clock
        self._lock = threading.Lock()
        self._server: Optional[ThreadingHTTPServer] = None
        self._server_thread: Optional[threading.Thread] = None
        self._bind_ip = ""
        self._tailscale: Dict[str, Any] = {"available": False, "ip": "", "name": "", "dnsName": ""}
        self._error = ""
        self._peers: Dict[str, Dict[str, Any]] = {}
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._job_order: deque = deque()
        self._rate: Dict[str, deque] = {}
        self._auth_fails: Dict[str, deque] = {}

    # ---------------------------------------------------------- lifecycle
    def sync(self) -> Dict[str, Any]:
        """Reconcile the server with settings. Safe to call any time;
        detection may take a few seconds, so callers run it off the
        startup path."""
        enabled = False
        try:
            enabled = bool(self._enabled_getter())
        except Exception:
            enabled = False
        if not enabled:
            self.stop()
            with self._lock:
                self._error = ""
            return self.status()
        tailscale = self._detector()
        with self._lock:
            self._tailscale = tailscale
        if not tailscale.get("available") or not is_tailscale_ip(tailscale.get("ip", "")):
            self.stop()
            with self._lock:
                self._error = str(
                    tailscale.get("error")
                    or "Tailscale not detected — Agent Link stays off."
                )
            return self.status()
        if not (self._token_getter() or "").strip():
            self.stop()
            with self._lock:
                self._error = "Generate a pairing token first — Agent Link never runs without one."
            return self.status()
        bind_ip = tailscale["ip"]
        with self._lock:
            already = self._server is not None and self._bind_ip == bind_ip
        if already:
            with self._lock:
                self._error = ""
            return self.status()
        self.stop()
        try:
            server = ThreadingHTTPServer((bind_ip, self.port), self._make_handler())
        except OSError as exc:
            with self._lock:
                self._error = f"Could not listen on {bind_ip}:{self.port} ({exc.strerror or exc})."
            return self.status()
        thread = threading.Thread(
            target=server.serve_forever, daemon=True, name="RoseAgentLink"
        )
        with self._lock:
            self._server = server
            self._server_thread = thread
            self._bind_ip = bind_ip
            self._error = ""
        thread.start()
        logger.info("Agent Link listening on %s:%s (tailnet only)", bind_ip, self.port)
        return self.status()

    def stop(self) -> None:
        with self._lock:
            server, self._server = self._server, None
            self._server_thread = None
            self._bind_ip = ""
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass

    def refresh_tailscale(self) -> Dict[str, Any]:
        """Re-detect (Settings page open / manual refresh)."""
        tailscale = self._detector()
        with self._lock:
            self._tailscale = tailscale
        return tailscale

    def status(self) -> Dict[str, Any]:
        """Dashboard-facing state. Never contains the token."""
        with self._lock:
            running = self._server is not None
            bind_ip = self._bind_ip
            tailscale = dict(self._tailscale)
            error = self._error
            peers = sorted(
                (dict(p) for p in self._peers.values()),
                key=lambda p: p.get("lastSeenAt", 0),
                reverse=True,
            )
        try:
            enabled = bool(self._enabled_getter())
        except Exception:
            enabled = False
        try:
            has_token = bool((self._token_getter() or "").strip())
        except Exception:
            has_token = False
        return {
            "enabled": enabled,
            "running": running,
            "port": self.port,
            "bindIp": bind_ip,
            "url": f"http://{bind_ip}:{self.port}" if running and bind_ip else "",
            "tailscale": tailscale,
            "hasToken": has_token,
            "error": error,
            "peers": peers,
        }

    # ---------------------------------------------------------- internals
    def _emit(self, event: Dict[str, Any]) -> None:
        try:
            self._on_event(event)
        except Exception:
            pass

    def _note_peer(self, name: str, ip: str, action: str) -> bool:
        """Record peer activity; True when this peer is new."""
        now = self._clock()
        with self._lock:
            peer = self._peers.get(name)
            is_new = peer is None
            if peer is None:
                peer = {"name": name, "ip": ip, "firstSeenAt": now, "requests": 0}
                self._peers[name] = peer
            peer["ip"] = ip
            peer["lastSeenAt"] = now
            peer["lastAction"] = action
            peer["requests"] = int(peer.get("requests", 0)) + 1
            return is_new

    def _rate_ok(self, bucket: Dict[str, deque], ip: str, limit: int) -> bool:
        now = self._clock()
        with self._lock:
            hits = bucket.setdefault(ip, deque())
            while hits and hits[0] <= now - 60:
                hits.popleft()
            if len(hits) >= limit:
                return False
            hits.append(now)
            return True

    def _check_auth(self, header_value: Optional[str]) -> bool:
        expected = (self._token_getter() or "").strip()
        if not expected:
            return False
        presented = str(header_value or "")
        if not presented.startswith("Bearer "):
            return False
        return hmac.compare_digest(presented[7:].strip(), expected)

    def _submit_job(self, peer: str, text: str, kind: str) -> Dict[str, Any]:
        job_id = secrets.token_urlsafe(12)
        job: Dict[str, Any] = {
            "id": job_id,
            "peer": peer,
            "kind": kind,
            "status": "running",
            "result": "",
            "error": "",
            "createdAt": self._clock(),
            "done": threading.Event(),
        }
        with self._lock:
            self._jobs[job_id] = job
            self._job_order.append(job_id)
            while len(self._job_order) > MAX_JOBS_KEPT:
                old = self._job_order.popleft()
                if old != job_id:
                    self._jobs.pop(old, None)

        def run() -> None:
            try:
                reply = self._message_handler(peer, text, kind)
                job["result"] = str(reply or "")[:20000]
                job["status"] = "done"
            except Exception as exc:  # handler reports honestly, never raises raw
                job["error"] = f"{type(exc).__name__}: {exc}"[:500]
                job["status"] = "error"
            finally:
                job["finishedAt"] = self._clock()
                job["done"].set()

        threading.Thread(target=run, daemon=True, name=f"RoseAgentLinkJob-{job_id[:6]}").start()
        return job

    def _job_view(self, job: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": job["id"],
            "peer": job["peer"],
            "kind": job["kind"],
            "status": job["status"],
            "result": job["result"] if job["status"] == "done" else "",
            "error": job["error"],
            "createdAt": job["createdAt"],
        }

    # ---------------------------------------------------------- HTTP layer
    def _make_handler(self):
        service = self

        class AgentLinkHandler(BaseHTTPRequestHandler):
            # BaseHTTPRequestHandler logs to stderr by default; the
            # request line never carries the token (header only), but
            # stay silent anyway — activity goes through on_event.
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_json(self, code: int, payload: Dict[str, Any]) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _peer_ip(self) -> str:
                return str(self.client_address[0]) if self.client_address else ""

            def _authorized(self) -> bool:
                ip = self._peer_ip()
                if service._check_auth(self.headers.get("Authorization")):
                    return True
                # Failed auth: count it, throttle it, report it (the
                # presented token value is never logged or echoed).
                # First AUTH_FAIL_LIMIT_PER_MINUTE failures get 401;
                # beyond that, 429 until the window slides.
                allowed = service._rate_ok(
                    service._auth_fails, ip, AUTH_FAIL_LIMIT_PER_MINUTE
                )
                with service._lock:
                    fails = len(service._auth_fails.get(ip, ()))
                service._emit({"kind": "auth_failed", "ip": ip, "fails": fails})
                if not allowed:
                    self._send_json(429, {"ok": False, "error": "Too many failed attempts. Wait a minute."})
                else:
                    self._send_json(401, {"ok": False, "error": "Missing or wrong pairing token."})
                return False

            def _guard(self) -> bool:
                if not service._rate_ok(service._rate, self._peer_ip(), RATE_LIMIT_PER_MINUTE):
                    self._send_json(429, {"ok": False, "error": "Rate limit — slow down."})
                    return False
                return self._authorized()

            def _read_body(self) -> Optional[Dict[str, Any]]:
                try:
                    length = int(self.headers.get("Content-Length", "0") or "0")
                except ValueError:
                    length = -1
                if length < 0 or length > MAX_BODY_BYTES:
                    self._send_json(413, {"ok": False, "error": "Request body too large."})
                    return None
                if length == 0:
                    return {}
                try:
                    data = json.loads(self.rfile.read(length).decode("utf-8"))
                except Exception:
                    self._send_json(400, {"ok": False, "error": "Body must be a JSON object."})
                    return None
                if not isinstance(data, dict):
                    self._send_json(400, {"ok": False, "error": "Body must be a JSON object."})
                    return None
                return data

            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path.rstrip("/") or "/"
                if not path.startswith("/agent/"):
                    self._send_json(404, {"ok": False, "error": "Not found. Agent Link serves /agent/* only."})
                    return
                if not self._guard():
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                peer = _clean_peer_name((qs.get("from") or [""])[0])
                if path == "/agent/hello":
                    is_new = service._note_peer(peer, self._peer_ip(), "hello")
                    payload = dict(service._hello_provider())
                    payload.setdefault("protocol", PROTOCOL_VERSION)
                    service._emit({"kind": "connected" if is_new else "hello", "peer": peer, "ip": self._peer_ip()})
                    self._send_json(200, {"ok": True, **payload})
                    return
                if path == "/agent/status":
                    service._note_peer(peer, self._peer_ip(), "status")
                    self._send_json(200, {"ok": True, **service._status_provider()})
                    return
                if path.startswith("/agent/message/"):
                    job_id = urllib.parse.unquote(path[len("/agent/message/"):])
                    with service._lock:
                        job = service._jobs.get(job_id)
                    if job is None:
                        self._send_json(404, {"ok": False, "error": "Unknown message id (expired or never existed)."})
                        return
                    self._send_json(200, {"ok": True, **service._job_view(job)})
                    return
                self._send_json(404, {"ok": False, "error": "Unknown Agent Link endpoint."})

            def do_POST(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path.rstrip("/") or "/"
                if path not in ("/agent/message", "/agent/task"):
                    self._send_json(404, {"ok": False, "error": "Not found. Agent Link serves /agent/* only."})
                    return
                if not self._guard():
                    return
                body = self._read_body()
                if body is None:
                    return
                kind = "task" if path == "/agent/task" else "message"
                peer = _clean_peer_name(body.get("from"))
                text = str(body.get("text") or body.get("task") or "").strip()
                if not text:
                    self._send_json(400, {"ok": False, "error": "Missing 'text' (or 'task')."})
                    return
                if len(text) > MAX_TEXT_CHARS:
                    self._send_json(413, {"ok": False, "error": f"Text too long (max {MAX_TEXT_CHARS} characters)."})
                    return
                is_new = service._note_peer(peer, self._peer_ip(), kind)
                service._emit({
                    "kind": kind,
                    "peer": peer,
                    "ip": self._peer_ip(),
                    "isNewPeer": is_new,
                    "text": text[:500],
                })
                job = service._submit_job(peer, text, kind)
                wait_raw = body.get("waitSeconds")
                try:
                    wait = float(wait_raw) if wait_raw is not None else 0.0
                except (TypeError, ValueError):
                    wait = 0.0
                if wait > 0:
                    job["done"].wait(timeout=min(wait, MAX_WAIT_SECONDS))
                view = service._job_view(job)
                code = 200 if view["status"] in ("done", "error") else 202
                self._send_json(code, {"ok": view["status"] != "error", "accepted": True, **view})

        return AgentLinkHandler
