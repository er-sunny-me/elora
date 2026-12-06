"""Sandboxed command execution — OpenHands-style workspace isolation, Elora-sized.

Research (OpenHands local clone ``~/workspace/agent-refs/openhands``, MIT):
``docs/architecture.md`` is explicit that the Agent Canvas frontend does NOT
provide the isolation layer — the runtime does — and the self-hosting guide
recommends Docker sandbox mode for laptop use, because dev mode "gives the
agent host filesystem access; use only in trusted environments". The cloud
side models a sandbox as a created resource with a status lifecycle
(``src/api/cloud/sandbox-service.types.ts``: ``V1SandboxInfo`` /
``V1SandboxStatus`` — STARTING / RUNNING / PAUSED / ERROR / MISSING).

The gap in Elora: ``run_powershell`` runs agent-chosen commands directly on
X's PC — full user privileges, the real workspace as cwd, the full process
environment (API keys included), persistent terminal sessions, 90s+ timeouts.
One generated command can read ``.env``, exfiltrate a key, or wipe files.

Elora has no Docker runtime on X's PC, so this is the honest local
equivalent: a guardrail layer, NOT a security boundary. Each run gets:

* a fresh, empty working directory under a sandbox root (never the real
  workspace, so ``.env`` / the memory DB are not sitting in the cwd);
* a scrubbed environment — only an explicit allowlist passes through, and
  anything whose name smells like a secret is dropped even from ``extra_env``;
* a hard timeout (default 30s, cap 300s) with process-group kill on expiry;
* stdout/stderr caps (default 64KB each) so a runaway command cannot flood
  the reply;
* POSIX resource limits (CPU seconds, address space, max file size, no core
  dumps) via ``resource.setrlimit`` in a ``preexec_fn``.

What it does NOT do (stated plainly, same as OpenHands' own warning): a
determined command can still ``cd ..`` out of its working directory, read
other files, or reach the network — the OS user is the same. Real isolation
needs Docker / a separate user / a VM, which is a future run's job. Use
``run_sandboxed_command`` for untrusted or generated code; keep using
``run_powershell`` for trusted work that genuinely needs the real workspace.

Credit: pattern inspired by OpenHands' sandbox/runtime split (MIT-licensed);
implementation is from-scratch Python, no OpenHands code copied.
"""

import os
import shutil
import signal
import subprocess
import time
import uuid

try:
    import resource  # Unix-only; None on Windows (no POSIX limits there).
except ImportError:  # pragma: no cover - Windows
    resource = None

# ---------------------------------------------------------------------------
# Defaults (OpenHands' sandbox is a created resource with a lifecycle; ours
# is one throwaway directory per run — same idea, Elora's scale).
# ---------------------------------------------------------------------------

DEFAULT_TIMEOUT_SEC = 30
MAX_TIMEOUT_SEC = 300
DEFAULT_OUTPUT_CAP_CHARS = 65536
DEFAULT_MAX_CPU_SEC = 60
DEFAULT_MAX_MEMORY_MB = 512
DEFAULT_MAX_FILE_MB = 64
_MIN_OUTPUT_CAP_CHARS = 1024
_MIN_MEMORY_MB = 16
_MIN_CPU_SEC = 1

# Env vars a sandboxed command is allowed to inherit from the parent.
# Deliberately small: shells need PATH + SystemRoot on Windows; everything
# else is rebuilt per run (HOME/TEMP point inside the sandbox dir).
_POSIX_ENV_ALLOWLIST = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TERM")
_WINDOWS_ENV_ALLOWLIST = (
    "PATH",
    "SystemRoot",
    "SystemDrive",
    "ComSpec",
    "ProgramFiles",
    "ProgramFiles(x86)",
    "ProgramData",
    "USERNAME",
    "COMPUTERNAME",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
)

# A name matching any of these substrings is treated as a secret and is
# never passed into a sandbox — not even via extra_env.
_SECRET_NAME_MARKERS = (
    "key",
    "token",
    "secret",
    "password",
    "passwd",
    "credential",
    "private",
    "bearer",
    "auth",
)


def is_secret_env_name(name) -> bool:
    """True when an env-var name smells like a secret (case-insensitive)."""
    lowered = str(name or "").lower()
    return any(marker in lowered for marker in _SECRET_NAME_MARKERS)


def _env_allowlist():
    return _WINDOWS_ENV_ALLOWLIST if os.name == "nt" else _POSIX_ENV_ALLOWLIST


def build_sandbox_env(extra_env=None, *, run_dir=None):
    """Build the scrubbed environment for one sandboxed run.

    Returns ``(env, dropped)`` — ``env`` is what the child gets, ``dropped``
    is the sorted list of ``extra_env`` names refused for looking secret.
    Allowlisted parent vars pass through; ``HOME``/``TEMP``/``TMP``/``TMPDIR``
    are pointed inside the run dir when one is given, so temp files land in
    the sandbox instead of the real user temp dir.
    """
    env = {}
    for name in _env_allowlist():
        value = os.environ.get(name)
        if value is not None and not is_secret_env_name(name):
            env[name] = value
    dropped = []
    for name, value in dict(extra_env or {}).items():
        if is_secret_env_name(name):
            dropped.append(str(name))
            continue
        env[str(name)] = str(value)
    if run_dir is not None:
        if os.name == "nt":
            env["TEMP"] = run_dir
            env["TMP"] = run_dir
        else:
            env["HOME"] = run_dir
            env["TMPDIR"] = run_dir
    return env, sorted(dropped)


def _posix_limits(max_cpu_sec, max_memory_mb, max_file_mb):
    """preexec_fn: cap CPU / memory / file size / core dumps (POSIX only).

    Each setrlimit is best-effort — a failure to set one limit must never
    kill an otherwise fine run, so every call is guarded. No-op on Windows
    (``resource`` is None there).
    """
    if resource is None:
        return
    try:
        resource.setrlimit(resource.RLIMIT_CPU, (max_cpu_sec, max_cpu_sec))
    except (ValueError, OSError):
        pass
    try:
        mem_bytes = max_memory_mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (mem_bytes, mem_bytes))
    except (ValueError, OSError):
        pass
    try:
        file_bytes = max_file_mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_FSIZE, (file_bytes, file_bytes))
    except (ValueError, OSError):
        pass
    try:
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except (ValueError, OSError):
        pass


def _clamp_int(value, low, high, default):
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return default


class SandboxRunner:
    """Run one command at a time in a throwaway directory, scrubbed env.

    ``root`` is the sandbox root (run dirs live under it); ``shell`` picks
    the interpreter — ``"powershell"`` on Windows, ``"sh"`` on POSIX — and
    can be overridden for tests. ``guard`` is an optional callable taking the
    command string and returning an error message (or None); the pc_controller
    passes its ``_check_unsafe_powershell`` so known bad patterns are refused
    before a process ever spawns.
    """

    def __init__(
        self,
        root,
        *,
        timeout_sec=DEFAULT_TIMEOUT_SEC,
        output_cap_chars=DEFAULT_OUTPUT_CAP_CHARS,
        max_cpu_sec=DEFAULT_MAX_CPU_SEC,
        max_memory_mb=DEFAULT_MAX_MEMORY_MB,
        max_file_mb=DEFAULT_MAX_FILE_MB,
        shell=None,
        guard=None,
    ):
        self.root = os.path.abspath(str(root))
        self.timeout_sec = _clamp_int(timeout_sec, 1, MAX_TIMEOUT_SEC, DEFAULT_TIMEOUT_SEC)
        self.output_cap_chars = _clamp_int(
            output_cap_chars, _MIN_OUTPUT_CAP_CHARS, 1 << 22, DEFAULT_OUTPUT_CAP_CHARS
        )
        self.max_cpu_sec = _clamp_int(max_cpu_sec, _MIN_CPU_SEC, 3600, DEFAULT_MAX_CPU_SEC)
        self.max_memory_mb = _clamp_int(max_memory_mb, _MIN_MEMORY_MB, 65536, DEFAULT_MAX_MEMORY_MB)
        self.max_file_mb = _clamp_int(max_file_mb, 1, 1024, DEFAULT_MAX_FILE_MB)
        self.shell = shell or ("powershell" if os.name == "nt" else "sh")
        self.guard = guard
        os.makedirs(self.root, exist_ok=True)

    # -- internals ---------------------------------------------------------

    def _argv(self, command):
        if self.shell == "powershell":
            return ["powershell", "-NoProfile", "-Command", command]
        if self.shell == "cmd":
            return ["cmd.exe", "/c", command]
        return ["/bin/sh", "-c", command]

    def _truncate(self, text):
        if len(text) > self.output_cap_chars:
            return text[: self.output_cap_chars], True
        return text, False

    def _kill_process_group(self, proc):
        try:
            if os.name == "nt":
                proc.terminate()
            else:
                os.killpg(proc.pid, signal.SIGKILL)
        except (OSError, ProcessLookupError):
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            pass

    # -- public API --------------------------------------------------------

    def run(self, command, *, timeout_sec=None, keep_dir=False, extra_env=None):
        """Run ``command`` sandboxed; always returns a result dict, never raises.

        Result keys: ``ok``, ``sandboxed`` (always True), ``exitCode``
        (None on timeout / spawn failure), ``stdout`` / ``stderr`` (capped),
        ``stdoutTruncated`` / ``stderrTruncated``, ``timedOut``,
        ``elapsedSec``, ``sandboxDir`` (only when ``keep_dir``), plus
        ``blocked`` / ``error`` / ``droppedEnv`` when they apply.
        """
        started = time.monotonic()
        command = command if isinstance(command, str) else ""
        if not command.strip():
            return {"ok": False, "sandboxed": True, "error": "Command is required."}
        if self.guard is not None:
            try:
                guard_err = self.guard(command)
            except Exception:
                guard_err = None
            if guard_err:
                return {
                    "ok": False,
                    "sandboxed": True,
                    "blocked": True,
                    "error": guard_err,
                    "failureReason": guard_err,
                }
        timeout = _clamp_int(
            timeout_sec if timeout_sec is not None else self.timeout_sec,
            1,
            MAX_TIMEOUT_SEC,
            self.timeout_sec,
        )
        run_dir = os.path.join(self.root, f"run-{uuid.uuid4().hex[:12]}")
        try:
            os.makedirs(run_dir, exist_ok=True)
        except OSError as exc:
            return {"ok": False, "sandboxed": True, "error": f"Could not create sandbox dir: {exc}"}
        env, dropped = build_sandbox_env(extra_env, run_dir=run_dir)
        kwargs = {
            "cwd": run_dir,
            "env": env,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "errors": "replace",
        }
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
            kwargs["preexec_fn"] = lambda: _posix_limits(
                self.max_cpu_sec, self.max_memory_mb, self.max_file_mb
            )
        timed_out = False
        exit_code = None
        out_text = ""
        err_text = ""
        spawn_error = None
        try:
            proc = subprocess.Popen(self._argv(command), **kwargs)
            try:
                out_text, err_text = proc.communicate(timeout=timeout)
                exit_code = proc.returncode
            except subprocess.TimeoutExpired:
                timed_out = True
                self._kill_process_group(proc)
                try:
                    out_text, err_text = proc.communicate(timeout=5)
                except Exception:
                    out_text, err_text = "", ""
                exit_code = None
        except (OSError, ValueError) as exc:
            spawn_error = f"Could not start sandboxed command: {exc}"
        elapsed = round(time.monotonic() - started, 2)
        stdout, stdout_truncated = self._truncate(out_text or "")
        stderr, stderr_truncated = self._truncate(err_text or "")
        result = {
            "ok": (not timed_out) and spawn_error is None and exit_code == 0,
            "sandboxed": True,
            "exitCode": exit_code,
            "stdout": stdout,
            "stderr": stderr,
            "stdoutTruncated": stdout_truncated,
            "stderrTruncated": stderr_truncated,
            "timedOut": timed_out,
            "elapsedSec": elapsed,
        }
        if dropped:
            result["droppedEnv"] = dropped
        if keep_dir:
            result["sandboxDir"] = run_dir
        else:
            shutil.rmtree(run_dir, ignore_errors=True)
        if timed_out:
            result["error"] = f"Timed out after {timeout}s (killed)."
        elif spawn_error is not None:
            result["error"] = spawn_error
        return result

    def cleanup_stale(self, max_age_sec=86400):
        """Remove ``run-*`` dirs under the root older than ``max_age_sec``.

        Hygiene for runs kept with ``keep_dir=True``. Returns the number of
        directories removed; never raises.
        """
        removed = 0
        try:
            cutoff = time.time() - max(0, max_age_sec)
            entries = list(os.scandir(self.root))
        except OSError:
            return 0
        for entry in entries:
            try:
                if not entry.name.startswith("run-") or not entry.is_dir():
                    continue
                if os.stat(entry.path).st_mtime < cutoff:
                    shutil.rmtree(entry.path, ignore_errors=True)
                    if not os.path.exists(entry.path):
                        removed += 1
            except OSError:
                continue
        return removed
