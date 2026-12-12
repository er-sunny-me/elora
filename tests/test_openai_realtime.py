"""OpenAI Realtime voice client (Testing phase): mock-WebSocket tests.

No real key, no network: a fake socket replays server events and records
what the client sends. Live audio/barge-in/tool timing with a real key
is NOT covered here and remains unverified until a user tries it.
"""
import array
import asyncio
import base64
import json
import os
import sys
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Windows/desktop deps (mss, pyautogui, websockets, ...) may be absent
# on a bare Linux VM. Stubs are installed ONLY for this module's run
# (setUpModule/tearDownModule, same pattern as test_text_providers):
# leaving them in sys.modules would make unrelated test modules
# importable and change the whole suite's results.
PcSettings = None
OpenAIRealtimePcClient = None
build_session_update = None
upsample_pcm16_16k_to_24k = None
_PREEXISTING_MODULES = set()
_STUBBED_MODULES = []


def _install_missing_stubs():
    def stub(name, **attrs):
        module = types.ModuleType(name)
        for key, value in attrs.items():
            setattr(module, key, value)
        sys.modules[name] = module
        _STUBBED_MODULES.append(name)
        return module

    for name in ("mss", "psutil", "pyperclip"):
        try:
            __import__(name)
        except ImportError:
            stub(name)
    try:
        import pyautogui  # noqa: F401
    except ImportError:
        stub("pyautogui", FAILSAFE=True, PAUSE=0)
    try:
        import pynput  # noqa: F401
    except ImportError:
        keyboard = stub("pynput.keyboard")
        stub("pynput", keyboard=keyboard)
    try:
        import websockets  # noqa: F401
    except ImportError:
        exc = stub("websockets.exceptions")

        class ConnectionClosed(Exception):
            rcvd = sent = None

        exc.ConnectionClosed = ConnectionClosed
        stub("websockets", exceptions=exc)
    try:
        import sounddevice  # noqa: F401
    except ImportError:
        sd = stub("sounddevice")
        sd.query_hostapis = lambda: [{
            "name": "Windows WASAPI",
            "default_input_device": 0,
            "default_output_device": 1,
        }]
        sd.query_devices = lambda: []

        class _Stream:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def start(self):
                pass

            def stop(self):
                pass

            def close(self):
                pass

        sd.InputStream = _Stream
        sd.OutputStream = _Stream


def setUpModule():
    global PcSettings, OpenAIRealtimePcClient
    global build_session_update, upsample_pcm16_16k_to_24k
    _PREEXISTING_MODULES.update(sys.modules)
    _install_missing_stubs()
    from src.voice.gemini_live import PcSettings as _PcSettings
    from src.voice.openai_realtime import (
        OpenAIRealtimePcClient as _Client,
        build_session_update as _build,
        upsample_pcm16_16k_to_24k as _upsample,
    )

    PcSettings = _PcSettings
    OpenAIRealtimePcClient = _Client
    build_session_update = _build
    upsample_pcm16_16k_to_24k = _upsample


def tearDownModule():
    # Remove stubs and any src.* modules first imported for this module,
    # so the rest of the suite sees the same environment as without us.
    for name in list(sys.modules):
        if name not in _PREEXISTING_MODULES and (
            name in _STUBBED_MODULES or name.startswith("src.")
        ):
            sys.modules.pop(name, None)
    _STUBBED_MODULES.clear()


class _FakeWs:
    def __init__(self, events):
        self.events = list(events)
        self.sent = []
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send(self, msg):
        self.sent.append(json.loads(msg))

    async def close(self):
        self.closed = True

    def __aiter__(self):
        return self

    async def __anext__(self):
        # Yield so dispatched tool tasks can run, like a real socket
        # that stays open between events.
        await asyncio.sleep(0.02)
        if not self.events:
            raise StopAsyncIteration
        return json.dumps(self.events.pop(0))


def _settings(**overrides):
    base = dict(
        voice_provider="openai_realtime",
        openai_api_key="openai-test-key",
        openai_realtime_model="gpt-realtime-2.1",
        openai_realtime_voice="alloy",
    )
    base.update(overrides)
    return PcSettings(**base)


class TestUpsample(unittest.TestCase):
    def test_16k_to_24k_length_and_values(self):
        samples = array.array("h", [0, 3000, -3000, 6000])
        out = array.array("h")
        out.frombytes(upsample_pcm16_16k_to_24k(samples.tobytes()))
        self.assertEqual(len(out), 6)  # 4 * 1.5
        self.assertEqual(out[0], 0)
        self.assertEqual(upsample_pcm16_16k_to_24k(b""), b"")
        self.assertEqual(upsample_pcm16_16k_to_24k(b"\x01"), b"")


class TestSessionUpdate(unittest.TestCase):
    def test_shape_tools_and_pcm24(self):
        payload = build_session_update(
            _settings(), "instructions here",
            [{"name": "click_element", "description": "click",
              "parameters": {"type": "OBJECT", "properties": {}}}],
        )
        session = payload["session"]
        self.assertEqual(payload["type"], "session.update")
        self.assertEqual(session["model"], "gpt-realtime-2.1")
        self.assertEqual(session["audio"]["input"]["format"]["rate"], 24000)
        self.assertEqual(session["audio"]["output"]["format"]["rate"], 24000)
        self.assertEqual(session["tools"][0]["type"], "function")
        self.assertEqual(session["tools"][0]["name"], "click_element")
        self.assertEqual(
            session["tools"][0]["parameters"]["type"], "object"
        )


class TestMockSession(unittest.TestCase):
    def _run(self, events, settings=None, on_tool=None):
        fake = _FakeWs(events)
        connect_calls = []

        def connect(url, **kwargs):
            connect_calls.append((url, kwargs))
            return fake

        client = OpenAIRealtimePcClient(
            tools_getter=lambda: [
                {"name": "get_screen_state", "description": "s",
                 "parameters": {"type": "OBJECT", "properties": {}}}
            ],
            connect=connect,
        )
        seen = {"audio": [], "in": [], "out": [], "interrupted": 0,
                "turns": 0, "errors": [], "setup": 0, "tools": []}
        client.on_setup_complete = lambda: seen.__setitem__("setup", seen["setup"] + 1)
        client.on_audio_out = seen["audio"].append
        client.on_input_transcript = lambda t, f: seen["in"].append((t, f))
        client.on_output_transcript = lambda t, f: seen["out"].append((t, f))
        client.on_interrupted = lambda: seen.__setitem__("interrupted", seen["interrupted"] + 1)
        client.on_turn_complete = lambda: seen.__setitem__("turns", seen["turns"] + 1)
        client.on_error = seen["errors"].append
        client.on_tool_call = on_tool or (
            lambda name, args: seen["tools"].append((name, args)) or {"ok": True}
        )
        asyncio.run(client.run_session(settings or _settings()))
        return client, fake, seen, connect_calls

    def test_full_event_flow_audio_transcripts_tool_turn(self):
        pcm = b"\x01\x00\x02\x00"
        events = [
            {"type": "session.created"},
            {"type": "conversation.item.input_audio_transcription.completed",
             "transcript": "screen dekho"},
            {"type": "response.output_audio_transcript.delta", "delta": "Dekh "},
            {"type": "response.output_audio_transcript.delta", "delta": "liya"},
            {"type": "response.output_audio.delta",
             "delta": base64.b64encode(pcm).decode("ascii")},
            {"type": "response.output_audio_transcript.done",
             "transcript": "Dekh liya"},
            {"type": "response.function_call_arguments.done",
             "call_id": "call_1", "name": "get_screen_state",
             "arguments": "{}"},
            # Same call repeated in response.done must not run twice.
            {"type": "response.done", "response": {"output": [
                {"type": "function_call", "call_id": "call_1",
                 "name": "get_screen_state", "arguments": "{}"},
            ]}},
            {"type": "response.done", "response": {"output": []}},
        ]
        _client, fake, seen, connect_calls = self._run(events)
        self.assertEqual(seen["setup"], 1)
        self.assertEqual(seen["in"], [("screen dekho", True)])
        self.assertEqual(seen["out"][-1], ("Dekh liya", True))
        self.assertEqual(seen["audio"], [pcm])
        self.assertEqual(seen["tools"], [("get_screen_state", {})])
        self.assertEqual(seen["turns"], 1)  # tool response is not a turn end
        self.assertEqual(seen["errors"], [])
        url, kwargs = connect_calls[0]
        self.assertTrue(url.startswith("wss://api.openai.com/v1/realtime?model="))
        headers = kwargs.get("additional_headers") or kwargs.get("extra_headers")
        self.assertEqual(headers["Authorization"], "Bearer openai-test-key")
        sent_types = [m["type"] for m in fake.sent]
        self.assertEqual(sent_types[0], "session.update")
        self.assertIn("conversation.item.create", sent_types)
        self.assertIn("response.create", sent_types)
        tool_item = next(
            m for m in fake.sent
            if m["type"] == "conversation.item.create"
            and m["item"]["type"] == "function_call_output"
        )
        self.assertEqual(tool_item["item"]["call_id"], "call_1")
        self.assertIn('"ok": true', tool_item["item"]["output"])

    def test_barge_in_speech_started_interrupts_and_cancels(self):
        _client, fake, seen, _calls = self._run([
            {"type": "session.created"},
            {"type": "input_audio_buffer.speech_started"},
        ])
        self.assertEqual(seen["interrupted"], 1)
        self.assertIn("response.cancel", [m["type"] for m in fake.sent])

    def test_missing_key_is_honest_and_never_connects(self):
        _client, _fake, seen, connect_calls = self._run(
            [], settings=_settings(openai_api_key="")
        )
        self.assertEqual(connect_calls, [])
        self.assertEqual(len(seen["errors"]), 1)
        self.assertIn("Testing phase", seen["errors"][0])
        self.assertIn("Gemini Live", seen["errors"][0])

    def test_server_error_surfaces_without_key(self):
        _client, _fake, seen, _calls = self._run([
            {"type": "error",
             "error": {"message": "bad key openai-test-key supplied"}},
        ])
        self.assertEqual(len(seen["errors"]), 1)
        self.assertNotIn("openai-test-key", seen["errors"][0])

    def test_video_frames_are_a_deliberate_noop(self):
        client = OpenAIRealtimePcClient(tools_getter=lambda: [])
        client.send_video_frame_threadsafe("aGVsbG8=")  # must not raise


if __name__ == "__main__":
    unittest.main()
