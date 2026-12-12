"""OpenAI Realtime voice client — TESTING PHASE, opt-in only.

Gemini Live (``src/voice/gemini_live.py``) is Rose's default and tested
voice path. This client exists so a user who has an OpenAI key can try
OpenAI Realtime (Settings -> Voice -> "OpenAI Realtime (Testing
phase)"); it was built and mock-tested without a live key, so live
audio quality, barge-in feel and the exact tool-flow timing are NOT
verified yet — the Settings label says so.

It mirrors ``GeminiLivePcClient``'s interface (same callbacks, same
``run_session``/``stop``/``send_*_threadsafe``) so the backend can swap
clients at session start without touching audio plumbing:

- Rose mic audio is PCM16 16 kHz; Realtime wants PCM16 24 kHz, so input
  is upsampled here (linear interpolation). Output is already 24 kHz,
  matching Rose's playback path.
- Tools are declared in the session (``session.update``); a
  ``function_call`` is executed through the same ``on_tool_call``
  callback (approvals included) and answered with a
  ``function_call_output`` item + ``response.create``.
- Screen-video frames are NOT streamed to Realtime (no equivalent of
  Gemini's realtime video input here); the agent can still screenshot
  on demand through its tools. ``send_video_frame_threadsafe`` is a
  deliberate no-op rather than a fake.
- The API key is sent only in the WebSocket Authorization header to
  api.openai.com and is scrubbed from any error surfaced to the user.
"""

import array
import asyncio
import base64
import json
import logging
import threading
import urllib.parse
from typing import Any, Callable, Dict, List, Optional

import websockets

from src.automation.pc_controller import PC_TOOL_DECLARATIONS
from src.intelligence.text_providers import _normalize_schema
from src.voice.gemini_live import GeminiLivePcClient, PcSettings

logger = logging.getLogger(__name__)

WS_BASE = "wss://api.openai.com/v1/realtime"
DEFAULT_MODEL = "gpt-realtime-2.1"
RECONNECT_DELAYS = (1, 2, 4)


def upsample_pcm16_16k_to_24k(pcm: bytes) -> bytes:
    """PCM16 mono 16 kHz -> 24 kHz by linear interpolation (x1.5)."""
    if len(pcm) < 2:
        return b""
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    if not samples:
        return b""
    out = array.array("h", bytes(2 * ((len(samples) * 3) // 2)))
    for i in range(len(out)):
        pos = i * 2.0 / 3.0
        lo = int(pos)
        hi = min(lo + 1, len(samples) - 1)
        frac = pos - lo
        out[i] = int(samples[lo] * (1.0 - frac) + samples[hi] * frac)
    return out.tobytes()


def realtime_tools(declarations: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Rose tool declarations -> Realtime session tool format."""
    return [
        {
            "type": "function",
            "name": d["name"],
            "description": d.get("description", ""),
            "parameters": _normalize_schema(
                d.get("parameters", {"type": "object", "properties": {}})
            ),
        }
        for d in declarations
    ]


def build_session_update(
    settings: PcSettings,
    instructions: str,
    declarations: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """The ``session.update`` event sent right after connecting."""
    return {
        "type": "session.update",
        "session": {
            "type": "realtime",
            "model": (settings.openai_realtime_model or DEFAULT_MODEL).strip()
            or DEFAULT_MODEL,
            "output_modalities": ["audio"],
            "instructions": instructions,
            "audio": {
                "input": {
                    "format": {"type": "audio/pcm", "rate": 24000},
                    "transcription": {"model": "whisper-1"},
                    "turn_detection": {"type": "server_vad"},
                },
                "output": {
                    "format": {"type": "audio/pcm", "rate": 24000},
                    "voice": (settings.openai_realtime_voice or "alloy").strip()
                    or "alloy",
                },
            },
            "tools": realtime_tools(declarations),
            "tool_choice": "auto",
        },
    }


class OpenAIRealtimePcClient:
    """Same interface as GeminiLivePcClient; see module docstring."""

    def __init__(
        self,
        tools_getter: Optional[Callable[[], List[Dict[str, Any]]]] = None,
        skills_catalog_getter: Optional[Callable[[], List[Dict[str, str]]]] = None,
        connect: Optional[Callable[..., Any]] = None,
    ):
        self._ws: Optional[Any] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._setup_complete = False
        self._stop_requested = False
        self.tools_getter = tools_getter or (lambda: list(PC_TOOL_DECLARATIONS))
        self.skills_catalog_getter = skills_catalog_getter
        self._connect = connect  # injectable for mock tests

        self.on_setup_complete: Optional[Callable[[], None]] = None
        self.on_audio_out: Optional[Callable[[bytes], None]] = None
        self.on_input_transcript: Optional[Callable[[str, bool], None]] = None
        self.on_output_transcript: Optional[Callable[[str, bool], None]] = None
        self.on_interrupted: Optional[Callable[[], None]] = None
        self.on_turn_complete: Optional[Callable[[], None]] = None
        self.on_tool_call: Optional[Callable[[str, Dict[str, Any]], Dict[str, Any]]] = None
        self.on_error: Optional[Callable[[str], None]] = None
        self.on_reconnecting: Optional[Callable[[int, int], None]] = None
        self.on_disconnected: Optional[Callable[[], None]] = None

        self.audio_frames_sent = 0
        self.audio_frames_dropped = 0
        self._media_slots = threading.BoundedSemaphore(8)
        self._send_lock: Optional[asyncio.Lock] = None
        self._tool_tasks: set = set()
        self._handled_call_ids: set = set()
        self._in_transcript = ""
        self._out_transcript = ""
        self._retry_stop: Optional[asyncio.Event] = None

    @property
    def is_connected(self) -> bool:
        return self._ws is not None and self._setup_complete

    def _instructions(self, settings: PcSettings, memory_context: str) -> str:
        # Same persona/rules as the Gemini session, so Rose behaves the
        # same whichever voice provider is picked.
        return GeminiLivePcClient._build_system_prompt(self, settings, memory_context)

    async def run_session(self, settings: PcSettings, memory_context: str = "") -> None:
        self._loop = asyncio.get_running_loop()
        self._stop_requested = False
        self._setup_complete = False
        self.audio_frames_sent = 0
        self.audio_frames_dropped = 0
        self._handled_call_ids = set()

        key = (settings.openai_api_key or "").strip()
        if not key:
            if self.on_error:
                self.on_error(
                    "OpenAI Realtime (Testing phase) needs an OpenAI API key — "
                    "add it in Settings -> Voice, or switch voice back to Gemini Live."
                )
            if self.on_disconnected:
                self.on_disconnected()
            self._loop = None
            return

        model = (settings.openai_realtime_model or DEFAULT_MODEL).strip() or DEFAULT_MODEL
        url = f"{WS_BASE}?model={urllib.parse.quote(model)}"
        self._retry_stop = asyncio.Event()
        try:
            for attempt in range(len(RECONNECT_DELAYS) + 1):
                if self._stop_requested:
                    break
                try:
                    await self._run_connection(url, key, settings, memory_context)
                    break
                except Exception as exc:
                    if self._stop_requested:
                        break
                    status = getattr(
                        getattr(exc, "response", None), "status_code", None
                    ) or getattr(exc, "status_code", None)
                    transient = status in (500, 502, 503, 504) or isinstance(
                        exc, (TimeoutError, OSError)
                    )
                    if not transient:
                        if self.on_error:
                            self.on_error(
                                "OpenAI Realtime (Testing phase) error: "
                                + str(exc).replace(key, "[redacted]")
                            )
                        break
                    if attempt == len(RECONNECT_DELAYS):
                        if self.on_error:
                            self.on_error(
                                "OpenAI Realtime connection lost. Check your "
                                "network, then press Start Live."
                            )
                        break
                    if self.on_reconnecting:
                        self.on_reconnecting(attempt + 1, len(RECONNECT_DELAYS))
                    try:
                        await asyncio.wait_for(
                            self._retry_stop.wait(), RECONNECT_DELAYS[attempt]
                        )
                    except asyncio.TimeoutError:
                        pass
        finally:
            self._ws = None
            self._setup_complete = False
            self._loop = None
            self._retry_stop = None
            if self.on_disconnected:
                self.on_disconnected()

    async def _run_connection(self, url, key, settings, memory_context):
        headers = {"Authorization": f"Bearer {key}"}
        connect = self._connect or websockets.connect
        try:
            ctx = connect(
                url,
                additional_headers=headers,
                max_size=16 * 1024 * 1024,
                ping_interval=20,
                ping_timeout=60,
                open_timeout=15,
                close_timeout=4,
            )
        except TypeError:
            # Older websockets releases spell it extra_headers.
            ctx = connect(url, extra_headers=headers, max_size=16 * 1024 * 1024)
        async with ctx as ws:
            if self._stop_requested:
                return
            self._ws = ws
            self._send_lock = asyncio.Lock()
            declarations = self.tools_getter() or []
            await self._send_json(
                build_session_update(
                    settings,
                    self._instructions(settings, memory_context),
                    declarations,
                )
            )
            try:
                async for raw in ws:
                    if self._stop_requested:
                        break
                    await self._handle_event(raw)
            finally:
                for t in list(self._tool_tasks):
                    t.cancel()
                self._tool_tasks.clear()
                self._ws = None
                self._setup_complete = False
                self._send_lock = None

    async def _send_json(self, payload: Dict[str, Any]) -> None:
        ws = self._ws
        if ws is None:
            return
        msg = json.dumps(payload)
        if self._send_lock is not None:
            async with self._send_lock:
                await ws.send(msg)
        else:
            await ws.send(msg)

    async def _call_sync(self, name: str, callback: Optional[Callable], *args: Any) -> None:
        if callback is None:
            return
        try:
            callback(*args)
        except Exception:
            logger.exception("OpenAI Realtime callback %s failed", name)

    async def _handle_event(self, raw: Any) -> None:
        # One bad frame must never kill a live session.
        try:
            text = raw if isinstance(raw, str) else raw.decode("utf-8")
            data = json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError):
            logger.warning("Skipping undecodable Realtime frame")
            return
        if not isinstance(data, dict):
            return
        etype = str(data.get("type") or "")

        if etype == "error":
            err = data.get("error") or {}
            message = (
                str(err.get("message") or err) if isinstance(err, dict) else str(err)
            )
            raise RuntimeError(f"OpenAI Realtime error: {message}")

        if etype in ("session.created", "session.updated"):
            if not self._setup_complete:
                self._setup_complete = True
                if self.on_setup_complete:
                    try:
                        await asyncio.to_thread(self.on_setup_complete)
                    except Exception:
                        logger.exception("on_setup_complete callback failed")
            return

        if etype in ("response.output_audio.delta", "response.audio.delta"):
            delta = data.get("delta")
            if isinstance(delta, str) and delta and self.on_audio_out:
                try:
                    pcm = base64.b64decode(delta, validate=True)
                except Exception:
                    logger.warning("Skipping audio delta with invalid base64")
                    return
                await self._call_sync("on_audio_out", self.on_audio_out, pcm)
            return

        if etype in (
            "response.output_audio_transcript.delta",
            "response.audio_transcript.delta",
        ):
            self._out_transcript += str(data.get("delta") or "")
            await self._call_sync(
                "on_output_transcript", self.on_output_transcript,
                self._out_transcript, False,
            )
            return

        if etype in (
            "response.output_audio_transcript.done",
            "response.audio_transcript.done",
        ):
            transcript = str(data.get("transcript") or self._out_transcript)
            self._out_transcript = ""
            await self._call_sync(
                "on_output_transcript", self.on_output_transcript, transcript, True
            )
            return

        if etype == "conversation.item.input_audio_transcription.delta":
            self._in_transcript += str(data.get("delta") or "")
            await self._call_sync(
                "on_input_transcript", self.on_input_transcript,
                self._in_transcript, False,
            )
            return

        if etype == "conversation.item.input_audio_transcription.completed":
            transcript = str(data.get("transcript") or self._in_transcript)
            self._in_transcript = ""
            await self._call_sync(
                "on_input_transcript", self.on_input_transcript, transcript, True
            )
            return

        if etype == "input_audio_buffer.speech_started":
            # Barge-in: cut local playback; server VAD truncates the
            # response, and response.cancel is a best-effort extra.
            await self._call_sync("on_interrupted", self.on_interrupted)
            try:
                await self._send_json({"type": "response.cancel"})
            except Exception:
                pass
            return

        if etype == "response.function_call_arguments.done":
            self._dispatch_tool_call(
                str(data.get("call_id") or ""),
                str(data.get("name") or ""),
                data.get("arguments"),
            )
            return

        if etype == "response.done":
            response = data.get("response") or {}
            output = response.get("output") or [] if isinstance(response, dict) else []
            has_tool_call = False
            for item in output:
                if isinstance(item, dict) and item.get("type") == "function_call":
                    has_tool_call = True
                    self._dispatch_tool_call(
                        str(item.get("call_id") or ""),
                        str(item.get("name") or ""),
                        item.get("arguments"),
                    )
            if not has_tool_call:
                await self._call_sync("on_turn_complete", self.on_turn_complete)
            return

    def _dispatch_tool_call(self, call_id: str, name: str, raw_args: Any) -> None:
        if not name or (call_id and call_id in self._handled_call_ids):
            return
        if call_id:
            self._handled_call_ids.add(call_id)
        args: Dict[str, Any] = {}
        if isinstance(raw_args, str) and raw_args.strip():
            try:
                parsed = json.loads(raw_args)
                if isinstance(parsed, dict):
                    args = parsed
            except Exception:
                pass
        elif isinstance(raw_args, dict):
            args = raw_args
        task = asyncio.create_task(self._run_tool_call(call_id, name, args))
        self._tool_tasks.add(task)
        task.add_done_callback(lambda t: self._tool_tasks.discard(t))

    async def _run_tool_call(self, call_id: str, name: str, args: Dict[str, Any]) -> None:
        ws = self._ws
        if self.on_tool_call:
            try:
                result = await asyncio.to_thread(self.on_tool_call, name, args)
            except Exception as exc:
                result = {"ok": False, "error": str(exc)}
        else:
            result = {"ok": False, "error": "No tool handler"}
        if self._ws is not ws or self._stop_requested:
            return
        clean = {k: v for k, v in result.items() if k != "base64"}
        output = json.dumps(clean)
        if len(output) > 12000:
            output = json.dumps(
                {
                    "ok": clean.get("ok"),
                    "truncated": True,
                    "originalLength": len(output),
                    "preview": output[:11800],
                }
            )
        try:
            await self._send_json(
                {
                    "type": "conversation.item.create",
                    "item": {
                        "type": "function_call_output",
                        "call_id": call_id,
                        "output": output,
                    },
                }
            )
            await self._send_json({"type": "response.create"})
        except Exception:
            logger.warning("Could not send tool output: socket closed")

    # -- threadsafe senders (same names as the Gemini client) ---------
    def send_audio_threadsafe(self, pcm16k: bytes) -> None:
        if not self.is_connected or not self._loop or not pcm16k:
            if pcm16k:
                self.audio_frames_dropped += 1
            return
        self.audio_frames_sent += 1
        payload = {
            "type": "input_audio_buffer.append",
            "audio": base64.b64encode(upsample_pcm16_16k_to_24k(pcm16k)).decode(
                "ascii"
            ),
        }
        self._schedule_send(payload, media=True)

    def send_video_frame_threadsafe(self, b64_jpeg: str) -> None:
        # Deliberate no-op: Realtime has no realtime-video input in this
        # integration (Testing phase). Screenshots still work via tools.
        return

    def send_text_prompt_threadsafe(self, text: str) -> None:
        if not self.is_connected or not self._loop or not text.strip():
            return
        self._schedule_send(
            {
                "type": "conversation.item.create",
                "item": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": text.strip()}],
                },
            }
        )
        self._schedule_send({"type": "response.create"})

    # Alias used by the backend's background-terminal updates.
    send_text_threadsafe = send_text_prompt_threadsafe

    def _schedule_send(self, payload: Dict[str, Any], media: bool = False) -> None:
        loop = self._loop
        ws = self._ws
        if loop is None or ws is None or loop.is_closed():
            return
        if media and not self._media_slots.acquire(blocking=False):
            self.audio_frames_dropped += 1
            return

        async def _send():
            if self._ws is ws and not self._stop_requested:
                try:
                    await self._send_json(payload)
                except Exception:
                    pass

        try:
            future = asyncio.run_coroutine_threadsafe(_send(), loop)
        except RuntimeError:
            if media:
                self._media_slots.release()
            return
        if media:
            future.add_done_callback(lambda _: self._media_slots.release())

    def stop(self) -> None:
        self._stop_requested = True
        loop = self._loop
        ws = self._ws
        if loop and self._retry_stop and not loop.is_closed():
            loop.call_soon_threadsafe(self._retry_stop.set)
        if loop and ws and not loop.is_closed():
            try:
                asyncio.run_coroutine_threadsafe(ws.close(), loop)
            except Exception:
                pass
