"""Rose CLI — `rose`, `rose gui`, `rose chat` (+ small helpers).

GUI and CLI live side by side (X, 12 Dec 2026): `rose` alone starts the
dashboard exactly as before, `rose gui` is the same thing said out loud,
and `rose chat` is a premium terminal chat on the same multi-provider
text brain the dashboard uses. Secondary helpers: ask / status / skills
/ providers / update.

This module stays LIGHT: it never imports src.app (psutil/pyautogui/
websockets) except for the explicit GUI launch, so `rose chat` starts
fast and works on Linux/macOS too. Settings are read the same way the
backend reads them — workspace settings.json (DPAPI-sealed secrets
unsealed in-process, never printed) with .env / environment overrides
on top — but through a small local loader instead of PcSettings, whose
module pulls the voice stack.

CLI chat is text-only: no PC tools run from the terminal (tool actions
keep their dashboard approvals). Provider choice, model, fallback
(Mercury, then Gemini, with a visible notice) all match the dashboard.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
DASHBOARD_PORT = 8765

CLI_COMMANDS = ("gui", "chat", "ask", "status", "skills", "providers", "update", "help")

# ---------------------------------------------------------------------------
# Premium terminal styling: ANSI when the terminal can take it, plain
# otherwise (NO_COLOR, TERM=dumb, pipes). Windows: enable VT processing
# once; if that fails, fall back to plain instead of printing escapes.
# ---------------------------------------------------------------------------

_ROSE = "38;5;211"      # soft rose pink
_ROSE_DEEP = "38;5;168"
_MINT = "38;5;79"
_DIM = "38;5;245"
_BOLD = "1"


def _enable_windows_vt() -> bool:
    if os.name != "nt":
        return True
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        # ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
        return bool(kernel32.SetConsoleMode(handle, mode.value | 0x0004))
    except Exception:
        return False


class Style:
    def __init__(self, stream: Any = None, force_color: Optional[bool] = None):
        stream = stream if stream is not None else sys.stdout
        if force_color is None:
            force_color = (
                bool(getattr(stream, "isatty", lambda: False)())
                and "NO_COLOR" not in os.environ
                and os.environ.get("TERM", "") != "dumb"
                and _enable_windows_vt()
            )
        self.color = bool(force_color)

    def _wrap(self, code: str, text: str) -> str:
        return f"\x1b[{code}m{text}\x1b[0m" if self.color else text

    def rose(self, text: str) -> str:
        return self._wrap(_ROSE, text)

    def deep(self, text: str) -> str:
        return self._wrap(_ROSE_DEEP, text)

    def mint(self, text: str) -> str:
        return self._wrap(_MINT, text)

    def dim(self, text: str) -> str:
        return self._wrap(_DIM, text)

    def bold(self, text: str) -> str:
        return self._wrap(_BOLD, text)

    def rule(self, width: int = 52) -> str:
        return self.dim("─" * width)


def banner(style: Style, subtitle: str = "") -> str:
    lines = [
        "",
        f"  {style.deep('🌹')}  {style.bold(style.rose('R O S E'))}  {style.dim('· your PC AI agent')}",
    ]
    if subtitle:
        lines.append(f"      {style.dim(subtitle)}")
    lines.append(f"  {style.rule()}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Settings (light loader, same sources/order as the backend)
# ---------------------------------------------------------------------------

_SECRET_FIELDS = (
    "api_key", "inception_api_key", "tavily_api_key", "openrouter_api_key",
    "openai_api_key", "opencode_api_key", "nvidia_api_key",
    "cloudflare_api_key", "zai_api_key", "custom_provider_api_key",
    "telegram_bot_token", "agent_link_token",
)

_DEFAULTS: Dict[str, Any] = {
    "api_key": "", "inception_api_key": "", "inception_model_id": "mercury-3",
    "use_inception_for_non_voice": True, "language_mode": "Auto (Match User)",
    "non_voice_provider": "mercury", "mercury_reasoning_effort": "high",
    "gemini_text_model": "gemini-2.5-flash", "nvidia_api_key": "",
    "nvidia_model": "z-ai/glm-5.3-flash", "openrouter_api_key": "",
    "openrouter_model": "deepseek/deepseek-chat-v3-0324:free",
    "cloudflare_api_key": "", "cloudflare_account_id": "",
    "cloudflare_model": "@cf/meta/llama-3.1-8b-instruct",
    "zai_api_key": "", "zai_model": "glm-4.7-flash",
    "custom_provider_base_url": "", "custom_provider_api_key": "",
    "custom_provider_model": "", "custom_provider_format": "openai",
    "agent_link_enabled": False,
}

# .env / environment name -> settings field (provider-relevant subset of
# gemini_live.get_env_overrides; keep in sync when adding providers).
_ENV_MAP: Tuple[Tuple[Tuple[str, ...], str], ...] = (
    (("GEMINI_API_KEY", "GOOGLE_API_KEY"), "api_key"),
    (("INCEPTION_API_KEY",), "inception_api_key"),
    (("INCEPTION_MODEL",), "inception_model_id"),
    (("OPENROUTER_API_KEY",), "openrouter_api_key"),
    (("NVIDIA_API_KEY",), "nvidia_api_key"),
    (("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_API_KEY"), "cloudflare_api_key"),
    (("CLOUDFLARE_ACCOUNT_ID",), "cloudflare_account_id"),
    (("ZAI_API_KEY", "Z_AI_API_KEY"), "zai_api_key"),
    (("ROSE_CUSTOM_PROVIDER_API_KEY",), "custom_provider_api_key"),
    (("ROSE_NON_VOICE_PROVIDER",), "non_voice_provider"),
    (("ROSE_GEMINI_TEXT_MODEL",), "gemini_text_model"),
    (("ROSE_OPENROUTER_MODEL",), "openrouter_model"),
    (("ROSE_NVIDIA_MODEL",), "nvidia_model"),
    (("ROSE_CLOUDFLARE_MODEL",), "cloudflare_model"),
    (("ROSE_ZAI_MODEL",), "zai_model"),
    (("ROSE_CUSTOM_PROVIDER_BASE_URL",), "custom_provider_base_url"),
    (("ROSE_CUSTOM_PROVIDER_MODEL",), "custom_provider_model"),
    (("ROSE_CUSTOM_PROVIDER_FORMAT",), "custom_provider_format"),
    (("ROSE_LANGUAGE",), "language_mode"),
)


def _unseal(token: str) -> str:
    """Inverse of vault encrypt_secret_at_rest (dpapi:/b64:/legacy plain).

    Local copy so the CLI never imports vault_manager (pyautogui)."""
    tok = str(token or "")
    if tok.startswith("b64:"):
        try:
            return base64.b64decode(tok[4:]).decode("utf-8")
        except Exception:
            return ""
    if tok.startswith("dpapi:"):
        if os.name != "nt":
            return ""
        try:
            import ctypes
            import ctypes.wintypes as wt

            class _Blob(ctypes.Structure):
                _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]

            enc = base64.b64decode(tok[6:])
            buf = ctypes.create_string_buffer(enc, len(enc))
            in_blob = _Blob(len(enc), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
            out_blob = _Blob()
            crypt32 = ctypes.windll.crypt32
            if not crypt32.CryptUnprotectData(
                ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)
            ):
                return ""
            try:
                return ctypes.string_at(out_blob.pbData, out_blob.cbData).decode("utf-8")
            finally:
                ctypes.windll.kernel32.LocalFree(out_blob.pbData)
        except Exception:
            return ""
    return tok


def _parse_env_file(path: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            out[key.strip()] = value.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def _settings_path() -> Optional[Path]:
    try:
        from src.core.workspace_manager import get_workspace_paths

        return Path(get_workspace_paths()["settings_path"])
    except Exception:
        return None


def load_cli_settings(
    settings_path: Optional[Path] = None,
    env_path: Optional[Path] = None,
    environ: Optional[Dict[str, str]] = None,
) -> SimpleNamespace:
    """Dashboard settings, light: defaults <- settings.json <- .env/env."""
    data: Dict[str, Any] = dict(_DEFAULTS)
    path = settings_path if settings_path is not None else _settings_path()
    if path is not None and Path(path).is_file():
        try:
            saved = json.loads(Path(path).read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                for key, value in saved.items():
                    if key in _SECRET_FIELDS and isinstance(value, str):
                        value = _unseal(value)
                    data[key] = value
        except Exception:
            pass
    env_file = _parse_env_file(env_path if env_path is not None else REPO_ROOT / ".env")
    env = environ if environ is not None else os.environ
    for names, field in _ENV_MAP:
        for name in names:
            value = str(env.get(name, "") or env_file.get(name, "")).strip()
            if value:
                data[field] = value
                break
    return SimpleNamespace(**data)


# ---------------------------------------------------------------------------
# Text brain (same provider system + fallback as the dashboard)
# ---------------------------------------------------------------------------

def _chosen_provider_id(settings: Any) -> str:
    from src.intelligence.text_providers import normalize_text_provider

    return normalize_text_provider(getattr(settings, "non_voice_provider", "mercury")) or "mercury"


def ask_brain(
    settings: Any,
    prompt: str,
    history: Optional[List[Dict[str, str]]] = None,
    client: Any = None,
    notice: Callable[[str], None] = lambda _msg: None,
) -> Tuple[str, str]:
    """One text-brain answer. Returns (reply, provider_id_used).

    Chosen provider first; on failure Mercury then Gemini with a notice
    (never a silent swap) — the dashboard's rule. Text-only: no PC tools.
    """
    from src.intelligence.text_providers import (
        OpenAICompatTextClient,
        TextProviderError,
        fallback_candidates,
        resolve_text_provider,
    )

    client = client if client is not None else OpenAICompatTextClient()
    chosen_id = _chosen_provider_id(settings)
    chosen = resolve_text_provider(settings, chosen_id)
    if chosen is None:
        raise TextProviderError(f"Unknown text provider '{chosen_id}'.")

    def _call(resolved: Any) -> str:
        return client.run_task(
            resolved,
            language_mode=str(getattr(settings, "language_mode", "Auto (Match User)")),
            user_prompt=prompt,
            on_tool_call=lambda name, args: {
                "ok": False,
                "error": "PC tools do not run from the CLI; use the dashboard.",
            },
            prior_history=history or [],
            reasoning_effort=str(getattr(settings, "mercury_reasoning_effort", "high")),
            declarations=[],
        )

    try:
        return _call(chosen), chosen.id
    except InterruptedError:
        raise
    except Exception as first_error:
        candidates = fallback_candidates(settings, chosen.id)
        if not candidates:
            raise
        last_error: Exception = first_error
        for candidate in candidates:
            notice(
                f"{chosen.label} failed ({first_error}). "
                f"Falling back to {candidate.label} ({candidate.model}) for this message."
            )
            try:
                return _call(candidate), candidate.id
            except InterruptedError:
                raise
            except Exception as fallback_error:
                last_error = fallback_error
        raise TextProviderError(
            f"{chosen.label} failed ({first_error}); fallback also failed ({last_error})."
        ) from last_error


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def cmd_gui(args: List[str]) -> int:
    """Start the dashboard/GUI exactly as `python app.py` always has."""
    sys.argv = [sys.argv[0]] + list(args)
    from src.app import main as gui_main

    gui_main()
    return 0


def _provider_line(settings: Any) -> Tuple[str, str]:
    from src.intelligence.text_providers import resolve_text_provider

    resolved = resolve_text_provider(settings, _chosen_provider_id(settings))
    if resolved is None:
        return ("unknown", "")
    return (resolved.label, resolved.model)


def _render_answer(style: Style, text: str, out: Any, stream: bool = True) -> None:
    """Progressive rendering in a tty; plain print when piped."""
    if not stream or not style.color:
        out.write(text.rstrip() + "\n")
        out.flush()
        return
    words = text.split(" ")
    for i, word in enumerate(words):
        out.write(word + (" " if i < len(words) - 1 else ""))
        out.flush()
        if "\n" not in word:
            time.sleep(0.012)
    out.write("\n")
    out.flush()


def cmd_chat(settings: Any, client: Any = None, inp: Any = None, out: Any = None) -> int:
    inp = inp if inp is not None else sys.stdin
    out = out if out is not None else sys.stdout
    style = Style(out)
    label, model = _provider_line(settings)
    out.write(banner(style, f"{label} · {model}") + "\n")
    out.write(
        f"  {style.dim('Baat karo —')} {style.mint('/help')} {style.dim('commands ke liye,')}"
        f" {style.mint('/exit')} {style.dim('band karne ke liye.')}\n\n"
    )
    history: List[Dict[str, str]] = []
    while True:
        try:
            out.write(f"  {style.rose('you')} {style.dim('›')} ")
            out.flush()
            line = inp.readline()
        except KeyboardInterrupt:
            out.write("\n")
            break
        if not line:  # EOF
            out.write("\n")
            break
        text = line.strip()
        if not text:
            continue
        if text in ("/exit", "/quit", "exit", "quit"):
            break
        if text == "/help":
            out.write(
                f"  {style.mint('/help')}   ye list\n"
                f"  {style.mint('/clear')}  chat history saaf\n"
                f"  {style.mint('/exit')}   band karo\n\n"
            )
            continue
        if text == "/clear":
            history.clear()
            out.write(f"  {style.dim('History saaf ho gayi.')}\n\n")
            continue
        try:
            reply, _used = ask_brain(
                settings, text, history=history, client=client,
                notice=lambda msg: out.write(f"  {style.dim('⚠ ' + msg)}\n"),
            )
        except KeyboardInterrupt:
            out.write(f"\n  {style.dim('Rok diya.')}\n\n")
            continue
        except Exception as exc:
            out.write(f"  {style.deep('✗')} {exc}\n\n")
            continue
        out.write(f"  {style.bold(style.rose('rose'))} {style.dim('›')} ")
        _render_answer(style, reply, out)
        out.write("\n")
        history.append({"role": "user", "content": text})
        history.append({"role": "assistant", "content": reply})
    out.write(f"  {style.dim('Bye 🌹')}\n")
    return 0


def cmd_ask(settings: Any, question: str, client: Any = None, out: Any = None, err: Any = None) -> int:
    out = out if out is not None else sys.stdout
    err = err if err is not None else sys.stderr
    try:
        reply, _used = ask_brain(
            settings, question, client=client,
            notice=lambda msg: err.write(f"⚠ {msg}\n"),
        )
    except Exception as exc:
        err.write(f"rose: {exc}\n")
        return 1
    out.write(reply.rstrip() + "\n")  # answer only — pipe-friendly
    return 0


def _dashboard_running(port: int = DASHBOARD_PORT) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1.0) as resp:
            return resp.status == 200
    except Exception:
        return False


def cmd_status(settings: Any, out: Any = None) -> int:
    out = out if out is not None else sys.stdout
    style = Style(out)
    label, model = _provider_line(settings)
    try:
        from src.core.self_update import version

        info = version()
        ver = info.get("currentCommit") or "unknown"
        subject = info.get("subject") or ""
    except Exception:
        ver, subject = "unknown", ""
    running = _dashboard_running()
    try:
        from src.core.command_shim import command_status

        cmd = command_status()
        if cmd["registered"] and cmd["onPath"]:
            command_line = f"registered · {cmd['shimPath']}"
        elif cmd["registered"]:
            command_line = (
                f"installed at {cmd['shimPath']} but {cmd['binDir']} "
                "is not on PATH — open a NEW terminal after adding it"
            )
        else:
            command_line = (
                "not registered yet — start the dashboard or run "
                "`rose update` once, then open a NEW terminal"
            )
    except Exception:
        command_line = "unknown"
    out.write(banner(style, "status") + "\n")
    rows = [
        ("Version", f"{ver}" + (f" · {subject}" if subject else "")),
        ("Text brain", f"{label} · {model}"),
        ("Dashboard", f"running · http://127.0.0.1:{DASHBOARD_PORT}" if running else "not running (rose gui se start karo)"),
        ("Agent Link", "on" if getattr(settings, "agent_link_enabled", False) else "off"),
        ("Command", command_line),
    ]
    for name, value in rows:
        dot = style.mint("●") if (name == "Dashboard" and running) else style.rose("●")
        out.write(f"  {dot} {style.bold(name.ljust(11))} {value}\n")
    out.write("\n")
    return 0


def cmd_skills(out: Any = None) -> int:
    out = out if out is not None else sys.stdout
    style = Style(out)
    from src.intelligence.skills import SkillRegistry

    registry = SkillRegistry()
    registry.discover()
    skills = registry.list()
    out.write(banner(style, f"{len(skills)} skills") + "\n")
    for skill in skills:
        name = str(skill.get("name", ""))
        desc = str(skill.get("description", "")).strip().split("\n")[0][:90]
        mark = style.mint("●") if skill.get("eligible", True) else style.dim("○")
        out.write(f"  {mark} {style.bold(name.ljust(26))} {style.dim(desc)}\n")
    out.write("\n")
    return 0


def cmd_providers(settings: Any, out: Any = None) -> int:
    out = out if out is not None else sys.stdout
    style = Style(out)
    from src.intelligence.text_providers import TEXT_PROVIDER_IDS, resolve_text_provider

    chosen = _chosen_provider_id(settings)
    out.write(banner(style, "text brain providers") + "\n")
    for pid in TEXT_PROVIDER_IDS:
        resolved = resolve_text_provider(settings, pid)
        if resolved is None:
            continue
        status = resolved.public_status()
        if pid == chosen:
            mark, tag = style.mint("●"), style.mint("in use")
        elif status["ready"]:
            mark, tag = style.rose("●"), style.dim("ready")
        else:
            mark, tag = style.dim("○"), style.dim("no key" if not status["hasKey"] else "not ready")
        out.write(
            f"  {mark} {style.bold(resolved.label.ljust(22))} "
            f"{style.dim(resolved.model.ljust(38))} {tag}\n"
        )
    out.write(f"\n  {style.dim('Badalna ho to dashboard Settings → Model & API.')}\n\n")
    return 0


def cmd_update(check_only: bool = False, out: Any = None) -> int:
    out = out if out is not None else sys.stdout
    style = Style(out)
    from src.core import self_update

    out.write(banner(style, "update") + "\n")
    if check_only:
        info = self_update.check()
        if not info.get("ok"):
            out.write(f"  {style.deep('✗')} {info.get('error', 'check failed')}\n\n")
            return 1
        if info.get("updateAvailable"):
            out.write(f"  {style.mint('●')} {info['behindBy']} update(s) available — `rose update` chalao.\n")
            for subject in info.get("incomingCommits", [])[:10]:
                out.write(f"    {style.dim('· ' + subject)}\n")
        else:
            out.write(f"  {style.mint('●')} Already on the latest version ({info.get('currentCommit', '')}).\n")
        out.write("\n")
        return 0
    info = self_update.update()
    if not info.get("ok"):
        out.write(f"  {style.deep('✗')} {info.get('error', 'update failed')}\n\n")
        return 1
    if not info.get("updated"):
        out.write(f"  {style.mint('●')} {info.get('message', 'Already on the latest version.')}\n\n")
        return 0
    out.write(
        f"  {style.mint('●')} Updated {info.get('fromCommit', '')} → {info.get('toCommit', '')}"
        f" ({len(info.get('commitsApplied', []))} commits).\n"
    )
    command = info.get("globalCommand") or {}
    if command.get("message"):
        out.write(f"  {style.mint('●')} {command['message']}\n")
    if info.get("dependenciesError"):
        out.write(f"  {style.deep('⚠')} Dependencies: {info['dependenciesError']}\n")
    if _dashboard_running():
        self_update.schedule_restart()
        out.write(f"  {style.dim('Dashboard restart ho raha hai naye code ke saath.')}\n")
    else:
        out.write(f"  {style.dim('Start karne ke liye: rose gui')}\n")
    out.write("\n")
    return 0


def help_text(style: Optional[Style] = None) -> str:
    style = style or Style()
    main = [
        ("rose", "GUI / dashboard start karo (default)"),
        ("rose gui", "wahi, saaf shabdon me"),
        ("rose chat", "terminal me Rose se baat karo"),
    ]
    more = [
        ("rose ask \"...\"", "ek sawal, ek jawab (pipe-friendly)"),
        ("rose status", "version, provider, dashboard, Agent Link"),
        ("rose skills", "skills ki list"),
        ("rose providers", "text-brain providers + chuna hua"),
        ("rose update", "latest code lao (--check sirf dekho)"),
        ("rose --version", "version"),
    ]
    lines = [banner(style, "help"), ""]
    for cmd, desc in main:
        lines.append(f"  {style.bold(style.rose(cmd.ljust(16)))} {desc}")
    lines.append(f"\n  {style.dim('Aur bhi:')}")
    for cmd, desc in more:
        lines.append(f"  {style.mint(cmd.ljust(16))} {style.dim(desc)}")
    lines.append(f"\n  {style.dim('GUI options: rose gui --port 8765 --no-browser --tray')}\n")
    return "\n".join(lines)


def version_text() -> str:
    try:
        from src.core.self_update import version

        info = version()
        commit = info.get("currentCommit") or "unknown"
        subject = info.get("subject") or ""
        return f"rose {commit}" + (f" · {subject}" if subject else "")
    except Exception:
        return "rose (version unknown)"


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        return cmd_gui([])
    head, rest = argv[0], argv[1:]
    if head == "gui":
        return cmd_gui(rest)
    if head in ("help", "--help", "-h"):
        print(help_text())
        return 0
    if head in ("--version", "version", "-V"):
        print(version_text())
        return 0
    if head == "chat":
        return cmd_chat(load_cli_settings())
    if head == "ask":
        question = " ".join(rest).strip()
        if not question:
            sys.stderr.write('rose: sawal do — rose ask "tumhara sawal"\n')
            return 2
        return cmd_ask(load_cli_settings(), question)
    if head == "status":
        return cmd_status(load_cli_settings())
    if head == "skills":
        return cmd_skills()
    if head == "providers":
        return cmd_providers(load_cli_settings())
    if head == "update":
        return cmd_update(check_only="--check" in rest)
    if head.startswith("-"):
        # GUI flags (python app.py --port ...) keep working via `rose`.
        return cmd_gui(argv)
    sys.stderr.write(f"rose: unknown command '{head}'\n\n")
    sys.stderr.write(help_text(Style(sys.stderr)) + "\n")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
