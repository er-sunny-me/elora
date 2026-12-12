"""Multi-provider TEXT brain: presets, routing, fallback, test-connection.

All HTTP is mocked (injected urlopen) — no real key, no network. Voice
(Gemini Live default / OpenAI Realtime testing) is separate; its mock
tests live in tests/test_openai_realtime.py.
"""
import io
import json
import os
import sys
import tempfile
import types
import unittest
import urllib.error
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.intelligence.text_providers import (  # noqa: E402
    TEXT_PROVIDER_IDS,
    TEXT_PROVIDER_PRESETS,
    OpenAICompatTextClient,
    TextProviderError,
    fallback_candidates,
    normalize_text_provider,
    resolve_text_provider,
)


def _settings(**overrides):
    base = dict(
        api_key="gemini-test-key",
        inception_api_key="inception-test-key",
        inception_model_id="mercury-3",
        use_inception_for_non_voice=True,
        openrouter_api_key="openrouter-test-key",
        openrouter_model="deepseek/deepseek-chat-v3-0324:free",
        openai_api_key="openai-test-key",
        openai_model="gpt-5-mini",
        gemini_text_model="gemini-2.5-flash",
        nvidia_api_key="nvidia-test-key",
        nvidia_model="z-ai/glm-5.3-flash",
        cloudflare_api_key="cloudflare-test-key",
        cloudflare_account_id="acc123",
        cloudflare_model="@cf/meta/llama-3.1-8b-instruct",
        zai_api_key="zai-test-key",
        zai_model="glm-4.7-flash",
        custom_provider_base_url="http://localhost:11434/v1",
        custom_provider_api_key="",
        custom_provider_model="llama3.1",
        custom_provider_format="openai",
        non_voice_provider="mercury",
        language_mode="Auto (Match User)",
        mercury_reasoning_effort="high",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


class _FakeResponse:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _chat_reply(content="OK", tool_calls=None):
    message = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {"choices": [{"message": message}]}


class _Recorder:
    """urlopen stand-in: queue of payloads/exceptions, records requests."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.requests = []

    def __call__(self, req, timeout=None):
        self.requests.append(req)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return _FakeResponse(outcome)

    def body(self, index=0):
        return json.loads(self.requests[index].data.decode("utf-8"))


def _http_error(code, message="bad things", url="https://example.invalid/v1/chat/completions"):
    body = json.dumps({"error": {"message": message}}).encode("utf-8")
    return urllib.error.HTTPError(url, code, "Error", {}, io.BytesIO(body))


class TestPresetsAndResolve(unittest.TestCase):
    def test_presets_cover_required_providers(self):
        # X's final list (12 Dec): 5 presets + Mercury legacy + Custom.
        self.assertEqual(
            set(TEXT_PROVIDER_IDS),
            {"mercury", "gemini", "nvidia", "openrouter", "cloudflare",
             "zai", "custom"},
        )
        self.assertNotIn("openai", TEXT_PROVIDER_PRESETS)
        self.assertNotIn("anthropic", TEXT_PROVIDER_PRESETS)
        self.assertIn("integrate.api.nvidia.com", TEXT_PROVIDER_PRESETS["nvidia"].base_url)
        self.assertIn("slow", TEXT_PROVIDER_PRESETS["nvidia"].free_limit)
        self.assertIn("openrouter.ai", TEXT_PROVIDER_PRESETS["openrouter"].base_url)
        self.assertIn(":free", TEXT_PROVIDER_PRESETS["openrouter"].default_model)
        self.assertIn("inceptionlabs.ai", TEXT_PROVIDER_PRESETS["mercury"].base_url)
        self.assertIn(
            "generativelanguage.googleapis.com",
            TEXT_PROVIDER_PRESETS["gemini"].base_url,
        )
        self.assertEqual(
            TEXT_PROVIDER_PRESETS["zai"].base_url,
            "https://api.z.ai/api/paas/v4",
        )
        for pid in ("gemini", "nvidia", "openrouter", "cloudflare", "zai"):
            preset = TEXT_PROVIDER_PRESETS[pid]
            self.assertTrue(preset.key_url.startswith("https://"), pid)
            self.assertTrue(preset.free_limit, pid)

    def test_normalize_aliases_and_unknown(self):
        self.assertEqual(normalize_text_provider("gemini_flash"), "gemini")
        self.assertEqual(normalize_text_provider("Inception"), "mercury")
        # Old "openai" text choice is gone: normalizes to "" and the
        # caller falls back to the Mercury default, never a dead route.
        self.assertEqual(normalize_text_provider("openai"), "")
        self.assertEqual(normalize_text_provider("z.ai"), "zai")
        self.assertEqual(normalize_text_provider("workers_ai"), "cloudflare")
        self.assertEqual(normalize_text_provider("codex_cli"), "")
        self.assertEqual(normalize_text_provider(""), "")
        self.assertEqual(normalize_text_provider(None), "")

    def test_resolve_uses_each_providers_own_key_and_model(self):
        s = _settings()
        gemini = resolve_text_provider(s, "gemini")
        self.assertEqual(gemini.api_key, "gemini-test-key")
        self.assertEqual(gemini.model, "gemini-2.5-flash")
        self.assertTrue(gemini.chat_url.endswith("/openai/chat/completions"))
        nvidia = resolve_text_provider(s, "nvidia")
        self.assertEqual((nvidia.api_key, nvidia.model), ("nvidia-test-key", "z-ai/glm-5.3-flash"))
        cloudflare = resolve_text_provider(s, "cloudflare")
        self.assertEqual(
            cloudflare.request_url,
            "https://api.cloudflare.com/client/v4/accounts/acc123/ai/v1/chat/completions",
        )
        zai = resolve_text_provider(s, "zai")
        self.assertEqual(zai.request_url, "https://api.z.ai/api/paas/v4/chat/completions")
        self.assertIsNone(resolve_text_provider(s, "openai"))
        custom = resolve_text_provider(s, "custom")
        self.assertEqual(custom.base_url, "http://localhost:11434/v1")
        self.assertEqual(custom.model, "llama3.1")
        self.assertIsNone(resolve_text_provider(s, "codex_cli"))

    def test_missing_says_exactly_what_is_absent(self):
        s = _settings(nvidia_api_key="", custom_provider_base_url="",
                      custom_provider_model="")
        self.assertIn("NVIDIA_API_KEY", resolve_text_provider(s, "nvidia").missing())
        s_cf = _settings(cloudflare_account_id="")
        self.assertIn("Account ID", resolve_text_provider(s_cf, "cloudflare").missing())
        self.assertIn("base URL", resolve_text_provider(s, "custom").missing())
        s2 = _settings(custom_provider_model="")
        self.assertIn("no model", resolve_text_provider(s2, "custom").missing())

    def test_custom_local_server_needs_no_key(self):
        custom = resolve_text_provider(_settings(), "custom")
        self.assertEqual(custom.api_key, "")
        self.assertEqual(custom.missing(), "")

    def test_public_status_never_contains_key(self):
        status = resolve_text_provider(_settings(), "zai").public_status()
        self.assertTrue(status["hasKey"])
        self.assertTrue(status["ready"])
        self.assertNotIn("zai-test-key", json.dumps(status))
        self.assertEqual(status["keyUrl"], "https://z.ai")


class TestFallbackCandidates(unittest.TestCase):
    def test_mercury_then_gemini_excluding_chosen(self):
        s = _settings()
        self.assertEqual(
            [c.id for c in fallback_candidates(s, "zai")],
            ["mercury", "gemini"],
        )
        self.assertEqual(
            [c.id for c in fallback_candidates(s, "mercury")], ["gemini"]
        )
        self.assertEqual(
            [c.id for c in fallback_candidates(s, "gemini")], ["mercury"]
        )

    def test_unconfigured_defaults_are_skipped(self):
        s = _settings(inception_api_key="", api_key="")
        self.assertEqual(fallback_candidates(s, "zai"), [])

    def test_mercury_toggle_off_skips_mercury_fallback(self):
        s = _settings(use_inception_for_non_voice=False)
        self.assertEqual(
            [c.id for c in fallback_candidates(s, "zai")], ["gemini"]
        )


class TestGenericClient(unittest.TestCase):
    def _client(self, outcomes):
        recorder = _Recorder(outcomes)
        client = OpenAICompatTextClient(urlopen=recorder, sleep=lambda _s: None)
        return client, recorder

    def test_tool_loop_routes_to_chosen_provider(self):
        tool_call = {
            "id": "call_1",
            "type": "function",
            "function": {"name": "get_screen_state", "arguments": "{}"},
        }
        client, recorder = self._client([
            _chat_reply(content=None, tool_calls=[tool_call]),
            _chat_reply(content="Screen dekha, sab theek hai."),
        ])
        provider = resolve_text_provider(_settings(), "openrouter")
        seen_tools = []
        reply = client.run_task(
            provider,
            language_mode="Hinglish (Hindi + English)",
            user_prompt="screen dekho",
            on_tool_call=lambda name, args: seen_tools.append(name) or {"ok": True},
            declarations=[{
                "name": "get_screen_state",
                "description": "state",
                "parameters": {"type": "OBJECT", "properties": {}},
            }],
        )
        self.assertEqual(reply, "Screen dekha, sab theek hai.")
        self.assertEqual(seen_tools, ["get_screen_state"])
        req = recorder.requests[0]
        self.assertEqual(req.full_url, "https://openrouter.ai/api/v1/chat/completions")
        self.assertEqual(req.headers.get("Authorization"), "Bearer openrouter-test-key")
        body = recorder.body(0)
        self.assertEqual(body["model"], "deepseek/deepseek-chat-v3-0324:free")
        self.assertEqual(body["tools"][0]["function"]["name"], "get_screen_state")
        # reasoning_effort is Mercury-only; other providers may reject it.
        self.assertNotIn("reasoning_effort", body)
        second = recorder.body(1)
        tool_msgs = [m for m in second["messages"] if m.get("role") == "tool"]
        self.assertEqual(tool_msgs[0]["tool_call_id"], "call_1")

    def test_mercury_sends_reasoning_effort(self):
        client, recorder = self._client([_chat_reply("done")])
        provider = resolve_text_provider(_settings(), "mercury")
        client.run_task(
            provider, language_mode="English", user_prompt="hi",
            on_tool_call=lambda n, a: {"ok": True}, declarations=[],
            reasoning_effort="low",
        )
        self.assertEqual(recorder.body(0)["reasoning_effort"], "low")
        self.assertNotIn("tools", recorder.body(0))

    def test_custom_without_key_sends_no_auth_header(self):
        client, recorder = self._client([_chat_reply("local reply")])
        provider = resolve_text_provider(_settings(), "custom")
        reply = client.run_task(
            provider, language_mode="English", user_prompt="hi",
            on_tool_call=lambda n, a: {"ok": True}, declarations=[],
        )
        self.assertEqual(reply, "local reply")
        self.assertIsNone(recorder.requests[0].headers.get("Authorization"))
        self.assertEqual(
            recorder.requests[0].full_url,
            "http://localhost:11434/v1/chat/completions",
        )

    def test_content_parts_list_is_read_as_text(self):
        client, _rec = self._client([
            {"choices": [{"message": {"role": "assistant", "content": [
                {"type": "text", "text": "part one "},
                {"type": "text", "text": "part two"},
            ]}}]},
        ])
        provider = resolve_text_provider(_settings(), "gemini")
        reply = client.run_task(
            provider, language_mode="English", user_prompt="hi",
            on_tool_call=lambda n, a: {"ok": True}, declarations=[],
        )
        self.assertEqual(reply, "part one part two")

    def test_fatal_http_error_is_honest_and_key_free(self):
        client, recorder = self._client([
            _http_error(401, "invalid key nvidia-test-key supplied"),
        ])
        provider = resolve_text_provider(_settings(), "nvidia")
        with self.assertRaises(TextProviderError) as ctx:
            client.run_task(
                provider, language_mode="English", user_prompt="hi",
                on_tool_call=lambda n, a: {"ok": True}, declarations=[],
            )
        message = str(ctx.exception)
        self.assertIn("NVIDIA", message)
        self.assertIn("401", message)
        self.assertNotIn("nvidia-test-key", message)
        self.assertFalse(ctx.exception.tools_ran)
        self.assertEqual(len(recorder.requests), 1)  # fatal = no retry

    def test_transient_error_retries_then_succeeds(self):
        client, recorder = self._client([
            _http_error(503, "overloaded"),
            _chat_reply("recovered"),
        ])
        provider = resolve_text_provider(_settings(), "nvidia")
        reply = client.run_task(
            provider, language_mode="English", user_prompt="hi",
            on_tool_call=lambda n, a: {"ok": True}, declarations=[],
        )
        self.assertEqual(reply, "recovered")
        self.assertEqual(len(recorder.requests), 2)

    def test_failure_after_tools_ran_is_flagged(self):
        tool_call = {
            "id": "call_1", "type": "function",
            "function": {"name": "click_element", "arguments": "{}"},
        }
        client, _rec = self._client([
            _chat_reply(content=None, tool_calls=[tool_call]),
            _http_error(401, "key revoked mid-task"),
        ])
        provider = resolve_text_provider(_settings(), "nvidia")
        with self.assertRaises(TextProviderError) as ctx:
            client.run_task(
                provider, language_mode="English", user_prompt="click it",
                on_tool_call=lambda n, a: {"ok": True},
                declarations=[{"name": "click_element", "description": "c",
                               "parameters": {"type": "OBJECT", "properties": {}}}],
            )
        # Caller must NOT re-run the whole task on a fallback provider:
        # the click already happened.
        self.assertTrue(ctx.exception.tools_ran)


class TestConnection(unittest.TestCase):
    def _client(self, outcomes):
        recorder = _Recorder(outcomes)
        return OpenAICompatTextClient(urlopen=recorder, sleep=lambda _s: None), recorder

    def test_connection_ok_reports_model_and_reply(self):
        client, recorder = self._client([_chat_reply("OK")])
        provider = resolve_text_provider(_settings(), "zai")
        res = client.test_connection(provider)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["provider"], "zai")
        self.assertEqual(res["model"], "glm-4.7-flash")
        self.assertEqual(res["reply"], "OK")
        self.assertIn("latencyMs", res)
        self.assertEqual(len(recorder.requests), 1)

    def test_connection_failure_reports_reason_without_key(self):
        client, _rec = self._client([_http_error(404, "model not found")])
        provider = resolve_text_provider(_settings(), "nvidia")
        res = client.test_connection(provider)
        self.assertFalse(res["ok"])
        self.assertIn("404", res["error"])
        self.assertIn("model not found", res["error"])
        self.assertNotIn("nvidia-test-key", json.dumps(res))

    def test_connection_missing_key_never_calls_network(self):
        client, recorder = self._client([])
        provider = resolve_text_provider(_settings(zai_api_key=""), "zai")
        res = client.test_connection(provider)
        self.assertFalse(res["ok"])
        self.assertIn("ZAI_API_KEY", res["error"])
        self.assertEqual(recorder.requests, [])

    def test_connection_empty_reply_is_failure_not_success(self):
        client, _rec = self._client([_chat_reply(content="")])
        provider = resolve_text_provider(_settings(), "gemini")
        res = client.test_connection(provider)
        self.assertFalse(res["ok"])
        self.assertIn("no text", res["error"])


def _install_missing_stubs():
    """Minimal third-party stubs so src.app imports on a bare Linux VM
    (same idea as test_compaction's fake sounddevice). Real installs —
    X's PC — are never shadowed: only missing modules get stubs."""
    def stub(name, **attrs):
        module = types.ModuleType(name)
        for key, value in attrs.items():
            setattr(module, key, value)
        sys.modules[name] = module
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
        import websockets  # noqa: F401
    except ImportError:
        exc = stub("websockets.exceptions")

        class ConnectionClosed(Exception):
            rcvd = sent = None

        exc.ConnectionClosed = ConnectionClosed
        stub("websockets", exceptions=exc)
    try:
        import pynput  # noqa: F401
    except ImportError:
        keyboard = stub("pynput.keyboard")
        stub("pynput", keyboard=keyboard)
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


_PREEXISTING_APP_MODULES = set()


def setUpModule():
    _PREEXISTING_APP_MODULES.update(
        name for name in ("src.app", "src.voice.audio_engine")
        if name in sys.modules
    )
    _install_missing_stubs()


def tearDownModule():
    for name in ("src.app", "src.voice.audio_engine"):
        if name not in _PREEXISTING_APP_MODULES:
            sys.modules.pop(name, None)


class TestSettingsBackwardCompat(unittest.TestCase):
    def test_defaults_keep_old_behaviour(self):
        from src.voice.gemini_live import PcSettings

        s = PcSettings()
        self.assertEqual(s.non_voice_provider, "mercury")
        self.assertEqual(s.inception_model_id, "mercury-3")
        self.assertEqual(s.gemini_text_model, "gemini-2.5-flash")
        self.assertEqual(s.custom_provider_base_url, "")
        self.assertEqual(s.custom_provider_api_key, "")
        self.assertEqual(s.custom_provider_model, "")
        self.assertEqual(s.custom_provider_format, "openai")
        self.assertEqual(s.voice_provider, "gemini_live")
        self.assertEqual(s.openai_realtime_model, "gpt-realtime-2.1")
        self.assertEqual(s.zai_model, "glm-4.7-flash")

    def test_old_settings_file_without_new_fields_loads(self):
        from src.voice.gemini_live import PcSettings

        s = PcSettings.from_dict({
            "api_key": "old-gemini", "inception_api_key": "old-inception",
            "non_voice_provider": "mercury",
        })
        self.assertEqual(s.api_key, "old-gemini")
        self.assertEqual(s.gemini_text_model, "gemini-2.5-flash")

    def test_old_env_keys_still_work_and_new_ones_parse(self):
        from src.voice.gemini_live import get_env_overrides

        with tempfile.NamedTemporaryFile(
            "w", suffix=".env", delete=False, encoding="utf-8"
        ) as f:
            f.write(
                "GEMINI_API_KEY=old-gemini\n"
                "INCEPTION_API_KEY=old-inception\n"
                "TAVILY_API_KEY=old-tavily\n"
                "ROSE_NON_VOICE_PROVIDER=custom\n"
                "ROSE_CUSTOM_PROVIDER_BASE_URL=http://localhost:11434/v1\n"
                "ROSE_CUSTOM_PROVIDER_MODEL=llama3.1\n"
            )
            path = f.name
        try:
            overrides = get_env_overrides(path)
        finally:
            os.unlink(path)
        self.assertEqual(overrides["api_key"], "old-gemini")
        self.assertEqual(overrides["inception_api_key"], "old-inception")
        self.assertEqual(overrides["tavily_api_key"], "old-tavily")
        self.assertEqual(overrides["non_voice_provider"], "custom")
        self.assertEqual(
            overrides["custom_provider_base_url"], "http://localhost:11434/v1"
        )
        self.assertEqual(overrides["custom_provider_model"], "llama3.1")


class TestBackendFallback(unittest.TestCase):
    """_run_text_brain on a fake backend shell — no full boot needed."""

    def _backend(self, settings, call_impl):
        from src.app import RosePcBackend

        logs, broadcasts = [], []
        fake = SimpleNamespace(
            settings=settings,
            _append_log=lambda who, text, kind="chat": logs.append((who, text, kind)),
            _broadcast=lambda msg: broadcasts.append(msg),
        )
        fake._call_text_provider = lambda resolved, **kw: call_impl(resolved, **kw)
        fake._run_text_brain = lambda *a, **kw: RosePcBackend._run_text_brain(
            fake, *a, **kw
        )
        return fake, logs, broadcasts

    def test_chosen_failure_falls_back_to_mercury_with_notice(self):
        def call(resolved, **kw):
            if resolved.id == "nvidia":
                raise TextProviderError("NVIDIA NIM API error (HTTP 401): bad key")
            return f"reply from {resolved.id}"

        fake, logs, broadcasts = self._backend(_settings(), call)
        reply, used = fake._run_text_brain("nvidia", user_prompt="hi")
        self.assertEqual((reply, used), ("reply from mercury", "mercury"))
        notices = [text for _who, text, _kind in logs if "Falling back" in text]
        self.assertEqual(len(notices), 1)
        self.assertIn("NVIDIA NIM failed", notices[0])
        self.assertTrue(any(b.get("type") == "toast" for b in broadcasts))

    def test_no_fallback_after_tools_ran(self):
        def call(resolved, **kw):
            raise TextProviderError("died mid-task", tools_ran=True)

        fake, logs, _b = self._backend(_settings(), call)
        with self.assertRaises(TextProviderError):
            fake._run_text_brain("nvidia", user_prompt="hi")
        self.assertEqual(logs, [])  # no fallback was attempted or announced

    def test_no_fallback_when_disabled(self):
        calls = []

        def call(resolved, **kw):
            calls.append(resolved.id)
            raise TextProviderError("down")

        fake, _logs, _b = self._backend(_settings(), call)
        with self.assertRaises(TextProviderError):
            fake._run_text_brain("nvidia", allow_fallback=False, user_prompt="hi")
        self.assertEqual(calls, ["nvidia"])

    def test_all_providers_fail_surfaces_both_errors(self):
        def call(resolved, **kw):
            raise TextProviderError(f"{resolved.id} is down")

        fake, _logs, _b = self._backend(
            _settings(api_key=""), call  # gemini unconfigured: mercury only
        )
        with self.assertRaises(TextProviderError) as ctx:
            fake._run_text_brain("nvidia", user_prompt="hi")
        self.assertIn("nvidia is down", str(ctx.exception))
        self.assertIn("mercury is down", str(ctx.exception))

    def test_custom_key_is_masked_in_public_settings(self):
        from src.app import public_settings
        from src.voice.gemini_live import PcSettings

        cfg = PcSettings(custom_provider_api_key="custom-secret-value")
        public = public_settings(cfg)
        self.assertNotIn("custom-secret-value", json.dumps(public))
        self.assertEqual(public["custom_provider_api_key"], "••••••••")


class TestCustomFormats(unittest.TestCase):
    """Custom provider in Anthropic + Gemini native formats (mocked)."""

    def _client(self, outcomes):
        recorder = _Recorder(outcomes)
        return OpenAICompatTextClient(urlopen=recorder, sleep=lambda _s: None), recorder

    def _custom(self, fmt, base, model="some-model", key="custom-test-key"):
        return resolve_text_provider(
            _settings(
                custom_provider_format=fmt,
                custom_provider_base_url=base,
                custom_provider_model=model,
                custom_provider_api_key=key,
            ),
            "custom",
        )

    def test_anthropic_tool_loop_headers_and_shape(self):
        client, recorder = self._client([
            {"content": [
                {"type": "text", "text": "checking"},
                {"type": "tool_use", "id": "toolu_1",
                 "name": "get_screen_state", "input": {}},
            ], "stop_reason": "tool_use"},
            {"content": [{"type": "text", "text": "Sab theek hai."}],
             "stop_reason": "end_turn"},
        ])
        provider = self._custom("anthropic", "https://api.anthropic.com",
                                model="claude-test")
        seen = []
        reply = client.run_task(
            provider, language_mode="Hinglish", user_prompt="screen dekho",
            on_tool_call=lambda n, a: seen.append(n) or {"ok": True},
            declarations=[{"name": "get_screen_state", "description": "s",
                           "parameters": {"type": "OBJECT", "properties": {}}}],
            prior_history=[{"role": "user", "content": "pehle wala"},
                           {"role": "assistant", "content": "jawab"}],
        )
        self.assertEqual(reply, "Sab theek hai.")
        self.assertEqual(seen, ["get_screen_state"])
        req = recorder.requests[0]
        self.assertEqual(req.full_url, "https://api.anthropic.com/v1/messages")
        self.assertEqual(req.headers.get("X-api-key"), "custom-test-key")
        self.assertEqual(req.headers.get("Anthropic-version"), "2023-06-01")
        self.assertIsNone(req.headers.get("Authorization"))
        body = recorder.body(0)
        self.assertIn("system", body)  # own field, not a message
        self.assertEqual(body["tools"][0]["name"], "get_screen_state")
        self.assertIn("input_schema", body["tools"][0])
        second = recorder.body(1)
        tool_result = second["messages"][-1]["content"][0]
        self.assertEqual(tool_result["type"], "tool_result")
        self.assertEqual(tool_result["tool_use_id"], "toolu_1")

    def test_gemini_native_tool_loop_uses_goog_header_not_bearer(self):
        client, recorder = self._client([
            {"candidates": [{"content": {"role": "model", "parts": [
                {"functionCall": {"name": "get_screen_state", "args": {}}},
            ]}}]},
            {"candidates": [{"content": {"role": "model", "parts": [
                {"text": "Dekh liya."},
            ]}}]},
        ])
        provider = self._custom(
            "gemini", "https://generativelanguage.googleapis.com",
            model="gemini-test",
        )
        seen = []
        reply = client.run_task(
            provider, language_mode="English", user_prompt="look",
            on_tool_call=lambda n, a: seen.append(n) or {"ok": True},
            declarations=[{"name": "get_screen_state", "description": "s",
                           "parameters": {"type": "OBJECT", "properties": {}}}],
        )
        self.assertEqual(reply, "Dekh liya.")
        self.assertEqual(seen, ["get_screen_state"])
        req = recorder.requests[0]
        self.assertEqual(
            req.full_url,
            "https://generativelanguage.googleapis.com/v1beta/models/"
            "gemini-test:generateContent",
        )
        self.assertEqual(req.headers.get("X-goog-api-key"), "custom-test-key")
        self.assertIsNone(req.headers.get("Authorization"))
        body = recorder.body(0)
        self.assertIn("systemInstruction", body)
        decl = body["tools"][0]["functionDeclarations"][0]
        self.assertEqual(decl["name"], "get_screen_state")
        second = recorder.body(1)
        fn_resp = second["contents"][-1]["parts"][0]["functionResponse"]
        self.assertEqual(fn_resp["name"], "get_screen_state")

    def test_test_connection_per_format(self):
        client, recorder = self._client([
            {"content": [{"type": "text", "text": "OK"}]},
        ])
        res = client.test_connection(
            self._custom("anthropic", "https://api.anthropic.com/v1")
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(
            recorder.requests[0].full_url,
            "https://api.anthropic.com/v1/messages",
        )
        client2, recorder2 = self._client([
            {"candidates": [{"content": {"parts": [{"text": "OK"}]}}]},
        ])
        res2 = client2.test_connection(
            self._custom("gemini", "https://generativelanguage.googleapis.com/v1beta")
        )
        self.assertTrue(res2["ok"], res2)
        self.assertIn(":generateContent", recorder2.requests[0].full_url)

    def test_bad_custom_url_is_honest_and_never_calls_network(self):
        from src.intelligence.text_providers import validate_base_url

        self.assertIn("http", validate_base_url("localhost:11434"))
        self.assertIn("query", validate_base_url("https://x.test/v1?key=abc"))
        client, recorder = self._client([])
        res = client.test_connection(self._custom("openai", "not a url"))
        self.assertFalse(res["ok"])
        self.assertEqual(recorder.requests, [])

    def test_new_keys_masked_in_public_settings(self):
        from src.app import public_settings
        from src.voice.gemini_live import PcSettings

        cfg = PcSettings(
            nvidia_api_key="nv-secret", cloudflare_api_key="cf-secret",
            zai_api_key="zai-secret",
        )
        public = public_settings(cfg)
        dumped = json.dumps(public)
        for secret in ("nv-secret", "cf-secret", "zai-secret"):
            self.assertNotIn(secret, dumped)
        self.assertEqual(public["zai_api_key"], "••••••••")

    def test_new_env_overrides_parse(self):
        from src.voice.gemini_live import get_env_overrides

        with tempfile.NamedTemporaryFile(
            "w", suffix=".env", delete=False, encoding="utf-8"
        ) as f:
            f.write(
                "NVIDIA_API_KEY=nv-env\n"
                "CLOUDFLARE_API_TOKEN=cf-env\n"
                "CLOUDFLARE_ACCOUNT_ID=acc-env\n"
                "ZAI_API_KEY=zai-env\n"
                "ROSE_CUSTOM_PROVIDER_FORMAT=anthropic\n"
                "ROSE_VOICE_PROVIDER=openai_realtime\n"
            )
            path = f.name
        try:
            overrides = get_env_overrides(path)
        finally:
            os.unlink(path)
        self.assertEqual(overrides["nvidia_api_key"], "nv-env")
        self.assertEqual(overrides["cloudflare_api_key"], "cf-env")
        self.assertEqual(overrides["cloudflare_account_id"], "acc-env")
        self.assertEqual(overrides["zai_api_key"], "zai-env")
        self.assertEqual(overrides["custom_provider_format"], "anthropic")
        self.assertEqual(overrides["voice_provider"], "openai_realtime")


if __name__ == "__main__":
    unittest.main()
