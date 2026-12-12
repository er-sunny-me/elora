"""CLI mode tests (12 Dec 2026): rose / rose gui / rose chat + helpers.

No network, no real keys: the text-brain client is mocked. Status and
providers output must never contain key material.
"""
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import cli  # noqa: E402

FAKE_KEY = "sk-fake-secret-key-1234567890"


def _settings(**overrides):
    data = dict(cli._DEFAULTS)
    data.update(overrides)
    return SimpleNamespace(**data)


class _FakeClient:
    """Records run_task calls; replies or fails per provider id."""

    def __init__(self, fail_ids=()):
        self.calls = []
        self.fail_ids = set(fail_ids)

    def run_task(self, resolved, **kwargs):
        kwargs = dict(kwargs)
        kwargs["prior_history"] = list(kwargs.get("prior_history") or [])
        self.calls.append((resolved.id, kwargs))
        missing = resolved.missing()
        if missing:
            raise RuntimeError(missing)
        if resolved.id in self.fail_ids:
            raise RuntimeError(f"{resolved.label} boom")
        return f"jawab from {resolved.id}: {kwargs['user_prompt']}"


class TestParsing(unittest.TestCase):
    def test_no_args_is_gui(self):
        with mock.patch.object(cli, "cmd_gui", return_value=0) as gui:
            self.assertEqual(cli.main([]), 0)
            gui.assert_called_once_with([])

    def test_gui_explicit_with_flags(self):
        with mock.patch.object(cli, "cmd_gui", return_value=0) as gui:
            self.assertEqual(cli.main(["gui", "--port", "9000", "--no-browser"]), 0)
            gui.assert_called_once_with(["--port", "9000", "--no-browser"])

    def test_gui_flags_without_subcommand_still_gui(self):
        with mock.patch.object(cli, "cmd_gui", return_value=0) as gui:
            self.assertEqual(cli.main(["--tray"]), 0)
            gui.assert_called_once_with(["--tray"])

    def test_help_face_is_three_commands(self):
        text = cli.help_text(cli.Style(force_color=False))
        for face in ("rose ", "rose gui", "rose chat"):
            self.assertIn(face, text)
        self.assertLess(text.index("rose chat"), text.index("rose ask"))

    def test_unknown_command_errors(self):
        with mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(cli.main(["frobnicate"]), 2)

    def test_ask_needs_question(self):
        with mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(cli.main(["ask"]), 2)

    def test_app_py_dispatch(self):
        import app as root_app

        self.assertTrue(root_app._is_cli(["chat"]))
        self.assertTrue(root_app._is_cli(["gui"]))
        self.assertFalse(root_app._is_cli([]))
        self.assertFalse(root_app._is_cli(["--port", "8765"]))


class TestAskAndChat(unittest.TestCase):
    def test_ask_answer_only_on_stdout(self):
        settings = _settings(non_voice_provider="zai", zai_api_key=FAKE_KEY)
        out, err = io.StringIO(), io.StringIO()
        code = cli.cmd_ask(settings, "hello?", client=_FakeClient(), out=out, err=err)
        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue().strip(), "jawab from zai: hello?")
        self.assertNotIn(FAKE_KEY, out.getvalue() + err.getvalue())

    def test_ask_fallback_with_notice_on_stderr(self):
        settings = _settings(
            non_voice_provider="zai", zai_api_key=FAKE_KEY,
            inception_api_key=FAKE_KEY,
        )
        out, err = io.StringIO(), io.StringIO()
        code = cli.cmd_ask(
            settings, "hi", client=_FakeClient(fail_ids={"zai"}), out=out, err=err
        )
        self.assertEqual(code, 0)
        self.assertIn("mercury", out.getvalue())
        self.assertIn("Falling back", err.getvalue())

    def test_ask_no_provider_configured_errors(self):
        settings = _settings(non_voice_provider="zai")  # no key anywhere
        out, err = io.StringIO(), io.StringIO()
        code = cli.cmd_ask(settings, "hi", client=_FakeClient(), out=out, err=err)
        self.assertEqual(code, 1)
        self.assertEqual(out.getvalue(), "")

    def test_chat_banner_history_and_exit(self):
        settings = _settings(non_voice_provider="mercury", inception_api_key=FAKE_KEY)
        client = _FakeClient()
        inp = io.StringIO("pehla sawal\ndusra sawal\n/exit\n")
        out = io.StringIO()
        self.assertEqual(cli.cmd_chat(settings, client=client, inp=inp, out=out), 0)
        text = out.getvalue()
        self.assertIn("R O S E", text)
        self.assertIn("Inception Mercury", text)
        self.assertIn("jawab from mercury: pehla sawal", text)
        # Second call carries the first exchange as history.
        history = client.calls[1][1]["prior_history"]
        self.assertEqual([h["role"] for h in history], ["user", "assistant"])
        self.assertNotIn(FAKE_KEY, text)

    def test_chat_help_clear_eof(self):
        settings = _settings(inception_api_key=FAKE_KEY)
        out = io.StringIO()
        code = cli.cmd_chat(
            settings, client=_FakeClient(),
            inp=io.StringIO("/help\n/clear\n"), out=out,
        )
        self.assertEqual(code, 0)
        self.assertIn("/exit", out.getvalue())


class TestBlindListings(unittest.TestCase):
    def _settings_with_keys(self):
        return _settings(
            non_voice_provider="zai", zai_api_key=FAKE_KEY,
            inception_api_key=FAKE_KEY, api_key=FAKE_KEY,
            agent_link_enabled=True,
        )

    def test_status_blind(self):
        out = io.StringIO()
        with mock.patch.object(cli, "_dashboard_running", return_value=False):
            self.assertEqual(cli.cmd_status(self._settings_with_keys(), out=out), 0)
        text = out.getvalue()
        self.assertIn("Z.ai", text)
        self.assertIn("glm-4.7-flash", text)
        self.assertIn("Agent Link", text)
        self.assertNotIn(FAKE_KEY, text)

    def test_providers_blind_and_chosen_marked(self):
        out = io.StringIO()
        self.assertEqual(cli.cmd_providers(self._settings_with_keys(), out=out), 0)
        text = out.getvalue()
        for label in ("Inception Mercury", "Google Gemini", "NVIDIA NIM",
                      "OpenRouter", "Cloudflare", "Z.ai", "Custom"):
            self.assertIn(label, text)
        self.assertIn("in use", text)
        self.assertNotIn(FAKE_KEY, text)

    def test_skills_list(self):
        out = io.StringIO()
        self.assertEqual(cli.cmd_skills(out=out), 0)
        self.assertIn("coding", out.getvalue())


class TestSettingsLoader(unittest.TestCase):
    def test_settings_json_plus_env_override_and_unseal(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            settings_path.write_text(json.dumps({
                "non_voice_provider": "gemini",
                "zai_api_key": "b64:" + __import__("base64").b64encode(
                    FAKE_KEY.encode()).decode(),
            }), encoding="utf-8")
            env_path = Path(tmp) / ".env"
            env_path.write_text("ROSE_NON_VOICE_PROVIDER=zai\n", encoding="utf-8")
            settings = cli.load_cli_settings(
                settings_path=settings_path, env_path=env_path, environ={},
            )
            self.assertEqual(settings.non_voice_provider, "zai")  # env wins
            self.assertEqual(settings.zai_api_key, FAKE_KEY)      # unsealed

    def test_missing_files_give_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = cli.load_cli_settings(
                settings_path=Path(tmp) / "nope.json",
                env_path=Path(tmp) / "nope.env", environ={},
            )
            self.assertEqual(settings.non_voice_provider, "mercury")


class TestStyle(unittest.TestCase):
    def test_no_color_env_plain(self):
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            style = cli.Style(io.StringIO())
            self.assertFalse(style.color)
            self.assertNotIn("\x1b[", style.rose("rose"))

    def test_forced_color_has_ansi(self):
        style = cli.Style(force_color=True)
        self.assertIn("\x1b[", style.rose("rose"))


if __name__ == "__main__":
    unittest.main()
