"""Async model transport and deterministic spending policy for dashboard executions."""
import asyncio
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import date
import json
import os
import time
from urllib.parse import urlsplit

import httpx


class ExecutionError(ValueError):
    """A short, user-visible error that contains no response body or credentials."""


class TransientError(ExecutionError):
    pass


@dataclass
class Limits:
    agents: int = 3
    tasks: int = 4
    calls: int = 12
    tokens: int = 64000
    tools: int = 12
    retries: int = 2
    duration: int = 300
    depth: int = 2
    output_tokens: int = 768

    def __post_init__(self):
        for key, value in vars(self).items():
            minimum = 0 if key in {"retries", "depth"} else 1
            if type(value) is not int or not minimum <= value <= 1_000_000:
                raise ExecutionError(f"Invalid execution limit: {key}")


@dataclass
class Model:
    id: str
    provider: str
    model: str
    endpoint: str
    pricing: str = "unknown"
    free_until: str = ""
    key_env: str = ""
    roles: list = field(default_factory=list)
    context: int = 8192
    parallel: int = 2
    rpm: int = 30
    tpm: int = 64000
    structured: bool = False
    vision: bool = False
    reasoning: bool = False
    tool_calling: bool = False
    enabled: bool = True
    protocol: str = "openai"

    def __post_init__(self):
        url = urlsplit(self.endpoint)
        local = url.hostname in {"127.0.0.1", "::1", "localhost"}
        if (url.scheme not in {"https", "http"} or not url.hostname or url.username
                or url.password or url.query or url.fragment or (url.scheme == "http" and not local)):
            raise ExecutionError("Model endpoints require HTTPS or loopback HTTP")
        if self.pricing == "local" and (not local or self.model.lower().endswith(("cloud", ":cloud"))):
            raise ExecutionError("Local pricing requires a local inference model on loopback")
        if not all(isinstance(v, str) and v.strip() for v in (self.id, self.model, self.provider)):
            raise ExecutionError("Missing model identity")
        if not all(type(v) is int and v > 0 for v in (self.parallel, self.rpm, self.tpm, self.context)):
            raise ExecutionError("Invalid model limits")
        if self.free_until:
            date.fromisoformat(self.free_until)
        if self.protocol not in {"openai", "anthropic"} or self.pricing not in {"local", "free", "paid", "unknown"}:
            raise ExecutionError("Invalid provider protocol or pricing class")
        if type(self.enabled) is not bool or not isinstance(self.roles, list) or any(not isinstance(r, str) for r in self.roles):
            raise ExecutionError("Invalid availability or model roles")

    def allowed(self, free_only):
        if not self.enabled:
            return False
        if self.pricing == "local":
            return True
        if self.pricing == "free":
            return bool(self.free_until and date.fromisoformat(self.free_until) >= date.today())
        return not free_only and self.pricing == "paid"


class Models:
    def __init__(self, entries, free_only, limits, secret=os.getenv, transport=None):
        self.registry = {m.id: m for m in entries}
        if len(self.registry) != len(entries):
            raise ExecutionError("Duplicate model ID")
        self.free_only = free_only
        self.limits = limits
        self.secret = secret
        self.http = httpx.AsyncClient(transport=transport, timeout=35, trust_env=False)
        self.health = defaultdict(lambda: {"failures": 0, "latency_ms": 0, "until": 0})
        self.windows = defaultdict(deque)
        self.blocked = defaultdict(float)
        self.on_reservation = self.on_backoff = None
        self.slots = {}
        for m in entries:
            group = [x for x in entries if x.provider == m.provider]
            self.slots[m.provider] = asyncio.Semaphore(min(x.parallel for x in group))
        self.local_slot = asyncio.Semaphore(1)

    def candidates(self, role, preferred="", size=0):
        eligible = [m for m in self.registry.values() if m.allowed(self.free_only)
                    and (not m.roles or role in m.roles) and m.context >= size
                    and (not m.key_env or self.secret(m.key_env))]
        return sorted(eligible, key=lambda m: (
            m.id != preferred, self.health[m.id]["failures"], role == "decision" and not m.structured,
            role in {"planner", "judge"} and not m.reasoning,
            self.health[m.id]["latency_ms"]))

    def reserve(self, run, model, count):
        usage = run["resource_usage"]
        if usage["calls"] >= self.limits.calls or count + usage["reserved_tokens"] > self.limits.tokens:
            raise ExecutionError("Request model-call or token budget exhausted")
        now = time.monotonic()
        window = self.windows[model.provider]
        while window and window[0][0] <= now - 60:
            window.popleft()
        group = [m for m in self.registry.values() if m.provider == model.provider]
        if (len(window) >= min(m.rpm for m in group)
                or sum(n for _, n in window) + count > min(m.tpm for m in group)):
            raise TransientError("Configured provider quota exhausted")
        window.append((now, count))
        if self.on_reservation:
            self.on_reservation(model.provider, count)
        usage["calls"] += 1
        usage["reserved_tokens"] += count

    async def complete(self, run, role, system, prompt, save, preferred="", pinned=False, on_attempt=None):
        # Charge input UTF-8 bytes plus protocol overhead conservatively, even on interruption.
        size = len((system + prompt).encode()) + 128 + self.limits.output_tokens
        candidates = self.candidates(role, preferred, size)
        if pinned:
            candidates = [m for m in candidates if m.id == preferred]
        if not candidates:
            raise ExecutionError("No eligible model. Check free pricing, credentials, role and context limits.")
        last = "Eligible providers are cooling down"
        for m in candidates:
            health = self.health[m.id]
            async with self.slots[m.provider]:
                if max(health["until"], self.blocked[m.provider]) > time.monotonic():
                    continue
                if not m.allowed(self.free_only):
                    continue
                try:
                    if on_attempt:
                        on_attempt(m.id)
                    if m.pricing == "local":
                        async with self.local_slot:
                            result = await self._request(run, m, system, prompt, size, save)
                    else:
                        result = await self._request(run, m, system, prompt, size, save)
                    health["failures"] = 0
                    return result
                except (httpx.TransportError, TransientError) as exc:
                    health["failures"] += 1
                    if health["failures"] >= 3:
                        health["until"] = time.monotonic() + 30
                    last = str(exc) if isinstance(exc, TransientError) else "Provider network failure"
        raise TransientError(last)

    async def _request(self, run, model, system, prompt, count, save):
        self.reserve(run, model, count)
        by_model = run["resource_usage"].setdefault("by_model", {})
        entry = by_model.setdefault(model.id, {"calls": 0, "reported_tokens": 0})
        entry["calls"] += 1
        save()
        headers = {}
        data = {"model": model.model, "messages": [{"role": "system", "content": system},
                {"role": "user", "content": prompt}], "max_tokens": self.limits.output_tokens}
        if model.protocol == "anthropic":
            headers["anthropic-version"] = "2023-06-01"
            if model.key_env:
                headers["x-api-key"] = self.secret(model.key_env)
            data["system"] = system
            data["messages"] = data["messages"][1:]
        elif model.key_env:
            headers["Authorization"] = "Bearer " + self.secret(model.key_env)
        started = time.monotonic()
        async with self.http.stream("POST", model.endpoint, json=data, headers=headers) as res:
            if res.status_code == 429:
                try:
                    delay = max(1, int(res.headers.get("Retry-After", "60")))
                except ValueError:
                    delay = 60
                self.blocked[model.provider] = time.monotonic() + delay
                if self.on_backoff:
                    self.on_backoff(model.provider, delay)
                raise TransientError("Provider rate limit reached")
            if res.status_code >= 500 or res.status_code in {408, 425}:
                raise TransientError(f"Provider temporarily unavailable (HTTP {res.status_code})")
            if res.status_code != 200:
                raise ExecutionError(f"Provider rejected request (HTTP {res.status_code})")
            raw = bytearray()
            async for chunk in res.aiter_bytes():
                raw.extend(chunk)
                if len(raw) > 262144:
                    raise ExecutionError("Provider response exceeded size limit")
        try:
            payload = json.loads(raw)
            usage = payload.get("usage") or {}
            if model.protocol == "anthropic":
                answer = "".join(b["text"] for b in payload["content"] if b.get("type") == "text")
                end = payload.get("stop_reason")
                used = (usage["input_tokens"] + usage["output_tokens"]
                        if "input_tokens" in usage and "output_tokens" in usage else None)
            else:
                choice = payload["choices"][0]
                answer = choice["message"]["content"]
                end = choice.get("finish_reason")
                used = usage.get("total_tokens")
            if not isinstance(answer, str) or not answer.strip() or end in {"length", "max_tokens", "content_filter", "refusal"}:
                raise TransientError("Provider returned incomplete content")
        except (KeyError, IndexError, TypeError, AttributeError, json.JSONDecodeError) as exc:
            raise TransientError("Provider returned an invalid completion") from exc
        elapsed = round((time.monotonic() - started) * 1000)
        self.health[model.id]["latency_ms"] = elapsed
        usage = run["resource_usage"]
        if type(used) is int and used >= 0:
            usage["reported_tokens"] += used
            entry["reported_tokens"] += used
        else:
            usage["unmetered_calls"] += 1
        return answer.strip(), model.id
