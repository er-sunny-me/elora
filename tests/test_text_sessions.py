"""Multi-session text sessions (Run 76, NEW MANDATE — OpenClaw
sessionId model).

OpenClaw's idea, in Elora's own Python: one ``sessionKey`` points at
a current ``sessionId``; ``/new`` records a reset boundary (a fresh
session window) while older sessions stay stored and resumable; the
inventory (id, label, timestamps, message/compaction counts) is what
the dashboard and Telegram read. Elora keeps one JSON file per
session id under ``02_Database/text-sessions/``; the Run 73 single
file migrates on first save.

This file tests the store pure (directory mode, hermetic temp dir),
the backend wiring (new/switch/rename/delete, the Mercury ``/new``
intercept, ``session:new`` hook, ``GET /api/sessions`` over real
HTTP), and the Telegram ``/new`` + ``/sessions`` commands.
"""
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import MagicMock, patch

from src.intelligence.session_store import (
    DEFAULT_SESSION_ID,
    MAX_LABEL_CHARS,
    SESSION_FILE_VERSION,
    TextSessionStore,
    is_valid_session_id,
)


def _msg(role, text):
    return {"role": role, "content": text}


def _history(n_exchanges, chars_each=20):
    out = []
    for i in range(n_exchanges):
        out.append(_msg("user", f"user turn {i} " + "u" * chars_each))
        out.append(_msg("assistant", f"assistant turn {i} " + "a" * chars_each))
    return out


def _compactor_state(**overrides):
    state = {
        "summary": "SUMMARY: user picked Chrome; install pending.",
        "compactions": 2,
        "qualityDegraded": False,
        "tokensSavedTotal": 1234,
        "lastCompactedAt": 1733519000.0,
    }
    state.update(overrides)
    return state


def _legacy_payload(history, session_id=DEFAULT_SESSION_ID):
    return {
        "version": SESSION_FILE_VERSION,
        "sessionId": session_id,
        "updatedAt": 1733520000.0,
        "history": history,
        "compactor": _compactor_state(),
    }


class TestSessionIds(unittest.TestCase):
    def test_valid_slugs_accepted(self):
        for good in ("main", "s-20261207-0023-a1b2", "a", "A-1_b"):
            self.assertTrue(is_valid_session_id(good), good)

    def test_traversal_and_junk_rejected(self):
        for bad in ("", "../evil", "a/b", ".hidden", "-lead", "x" * 100, None, 42, "has space"):
            self.assertFalse(is_valid_session_id(bad), bad)


class TestStoreMultiSession(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.directory = os.path.join(self.tmp.name, "text-sessions")
        self.legacy_path = os.path.join(self.tmp.name, "text-session.json")
        self.store = TextSessionStore(
            directory=self.directory, legacy_path=self.legacy_path
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_sessions_are_isolated_files(self):
        main_hist = _history(2)
        other_hist = _history(1)
        self.assertTrue(self.store.save(main_hist, _compactor_state()))
        self.assertTrue(self.store.save(other_hist, _compactor_state(), session_id="s-test-1"))
        self.assertEqual(self.store.load()["history"], main_hist)
        self.assertEqual(self.store.load("s-test-1")["history"], other_hist)
        files = sorted(os.listdir(self.directory))
        self.assertEqual(files, ["text-session-main.json", "text-session-s-test-1.json"])

    def test_create_session_mints_unique_valid_ids_and_no_file(self):
        first = self.store.create_session()
        second = self.store.create_session()
        self.assertNotEqual(first, second)
        self.assertTrue(is_valid_session_id(first))
        self.assertTrue(is_valid_session_id(second))
        # Minting alone writes nothing — an abandoned /new leaves no
        # empty session behind.
        self.assertEqual(self.store.list_sessions(), [])

    def test_list_sessions_newest_first_with_metadata(self):
        self.assertTrue(self.store.save(_history(1), _compactor_state(), session_id="s-old", label="Old chat"))
        time.sleep(0.02)
        self.assertTrue(self.store.save(_history(3), _compactor_state(compactions=1), label="Main chat"))
        listed = self.store.list_sessions()
        self.assertEqual([s["sessionId"] for s in listed], ["main", "s-old"])
        main = listed[0]
        self.assertEqual(main["label"], "Main chat")
        self.assertEqual(main["messages"], 6)
        self.assertEqual(main["compactions"], 1)
        self.assertTrue(main["hasSummary"])
        self.assertIsNotNone(main["createdAt"])
        self.assertIsNotNone(main["updatedAt"])
        self.assertEqual(listed[1]["label"], "Old chat")
        self.assertEqual(listed[1]["messages"], 2)

    def test_rename_sets_clears_and_truncates(self):
        self.assertTrue(self.store.save(_history(1), _compactor_state()))
        self.assertTrue(self.store.rename_session("main", "  Research  "))
        self.assertEqual(self.store.load()["label"], "Research")
        self.assertTrue(self.store.rename_session("main", "x" * 200))
        self.assertEqual(len(self.store.load()["label"]), MAX_LABEL_CHARS)
        self.assertTrue(self.store.rename_session("main", None))
        self.assertIsNone(self.store.load()["label"])
        self.assertTrue(self.store.rename_session("main", "   "))
        self.assertIsNone(self.store.load()["label"])
        self.assertFalse(self.store.rename_session("s-nope", "Name"))

    def test_delete_and_exists(self):
        self.assertFalse(self.store.session_exists("s-gone"))
        self.assertTrue(self.store.save(_history(1), _compactor_state(), session_id="s-gone"))
        self.assertTrue(self.store.session_exists("s-gone"))
        self.assertTrue(self.store.delete_session("s-gone"))
        self.assertFalse(self.store.session_exists("s-gone"))
        self.assertIsNone(self.store.load("s-gone"))
        # Deleting a missing session still counts as cleared.
        self.assertTrue(self.store.delete_session("s-gone"))

    def test_invalid_ids_never_touch_disk(self):
        for bad in ("../evil", "", "a/b", ".hidden", "x" * 100):
            self.assertFalse(self.store.save(_history(1), _compactor_state(), session_id=bad))
            self.assertIsNone(self.store.load(bad))
            self.assertFalse(self.store.clear(bad))
            self.assertFalse(self.store.delete_session(bad))
            self.assertFalse(self.store.session_exists(bad))
        self.assertFalse(os.path.exists(self.directory))

    def test_label_and_created_at_preserved_across_saves(self):
        self.assertTrue(self.store.save(_history(1), _compactor_state(), label="Keep me"))
        first = self.store.load()
        time.sleep(0.02)
        self.assertTrue(self.store.save(_history(2), _compactor_state()))
        second = self.store.load()
        self.assertEqual(second["label"], "Keep me")
        self.assertEqual(second["createdAt"], first["createdAt"])
        self.assertGreater(second["updatedAt"], first["updatedAt"])
        # An explicit label overwrites; None clears.
        self.assertTrue(self.store.save(_history(2), _compactor_state(), label="New name"))
        self.assertEqual(self.store.load()["label"], "New name")
        self.assertTrue(self.store.save(_history(2), _compactor_state(), label=None))
        self.assertIsNone(self.store.load()["label"])

    def test_legacy_main_migrates_on_first_save(self):
        history = _history(2)
        with open(self.legacy_path, "w", encoding="utf-8") as f:
            json.dump(_legacy_payload(history), f)
        # Load falls back to the legacy file while no new file exists.
        loaded = self.store.load()
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["history"], history)
        # First save writes the new file and retires the legacy one.
        self.assertTrue(self.store.save(history, _compactor_state()))
        self.assertTrue(os.path.isfile(os.path.join(self.directory, "text-session-main.json")))
        self.assertFalse(os.path.exists(self.legacy_path))
        self.assertEqual(self.store.load()["history"], history)

    def test_list_includes_legacy_main_before_migration(self):
        with open(self.legacy_path, "w", encoding="utf-8") as f:
            json.dump(_legacy_payload(_history(1)), f)
        listed = self.store.list_sessions()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["sessionId"], "main")
        self.assertEqual(listed[0]["messages"], 2)

    def test_list_skips_corrupt_file(self):
        bad_path = os.path.join(self.directory, "text-session-bad.json")
        os.makedirs(self.directory, exist_ok=True)
        with open(bad_path, "w", encoding="utf-8") as f:
            f.write("{corrupt")
        self.assertTrue(self.store.save(_history(1), _compactor_state()))
        listed = self.store.list_sessions()
        self.assertEqual([s["sessionId"] for s in listed], ["main"])


# ---------------------------------------------------------------------------
# backend wiring: new/switch/rename/delete, /new intercept, hook, HTTP
# ---------------------------------------------------------------------------


def _install_fake_sounddevice():
    stub = types.ModuleType("sounddevice")
    stub.query_hostapis = lambda: [
        {"name": "Windows WASAPI", "default_input_device": 0,
         "default_output_device": 1}
    ]
    stub.query_devices = lambda: []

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

    stub.InputStream = _Stream
    stub.OutputStream = _Stream
    sys.modules["sounddevice"] = stub
    return stub


def setUpModule():
    for name in ("src.app", "src.voice.audio_engine", "app", "audio_engine"):
        sys.modules.pop(name, None)
    _install_fake_sounddevice()


def tearDownModule():
    for name in ("src.app", "src.voice.audio_engine", "app", "audio_engine", "sounddevice"):
        sys.modules.pop(name, None)


class _FakeWakeDetector:
    def __init__(self):
        self.trigger = None
        self.threshold = 0.45
        self.mode = "both"
        self.confirm_ramp = 0.15
        self.multi_align = True
        self.reset_calls = 0

    def feed_pcm16k(self, pcm):
        return None

    def reset(self):
        self.reset_calls += 1

    def is_available(self):
        return True

    def set_multi_align(self, enabled):
        self.multi_align = enabled


class TestBackendMultiSession(unittest.TestCase):
    """Boot restores main; /new saves it and starts fresh; switching
    restores history + checkpoint; deletes and renames are honest."""

    def _make_backend(self):
        self._env_patch = patch("src.voice.gemini_live.get_env_overrides", return_value={})
        self._env_patch.start()
        self._patchers.append(self._env_patch)
        self._app_env_patch = patch("src.app.get_env_overrides", return_value={})
        self._app_env_patch.start()
        self._patchers.append(self._app_env_patch)
        from src.app import RosePcBackend

        directory = os.path.join(self.tmp.name, "text-sessions")
        legacy_path = os.path.join(self.tmp.name, "text-session.json")

        def _store_factory(*a, **k):
            return TextSessionStore(directory=directory, legacy_path=legacy_path)

        self._store_patch = patch("src.app.TextSessionStore", _store_factory)
        self._store_patch.start()
        self._patchers.append(self._store_patch)
        backend = RosePcBackend(http_port=18791, ws_port=18792)
        backend._refresh_env_settings = lambda: None  # keep test api key
        backend.settings.api_key = "test-key"
        backend.settings.inception_api_key = "test-inception-key"
        backend.settings.use_inception_for_non_voice = True
        backend._broadcast = lambda msg: None
        backend._broadcast_state = lambda: None
        backend._append_log = lambda who, text, kind="chat": None
        backend.wake_detector = _FakeWakeDetector()
        return backend

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.backend = None
        self._patchers = []

    def tearDown(self):
        if self.backend is not None:
            try:
                self.backend.stop_all()
            except Exception:
                pass
        for patcher in reversed(self._patchers):
            patcher.stop()
        self.tmp.cleanup()

    def test_new_session_preserves_old_and_switches_back(self):
        self.backend = self._make_backend()
        b = self.backend
        b._append_text_history("hello rose", "hello X")
        b._compactor.restore_state(
            {
                "summary": "SUMMARY: main checkpoint.",
                "compactions": 1,
                "qualityDegraded": False,
                "tokensSavedTotal": 500,
                "lastCompactedAt": 1733519000.0,
            }
        )
        b._persist_text_session()

        res = b.new_text_session("Second chat")
        self.assertTrue(res["ok"], res)
        new_id = res["sessionId"]
        self.assertNotEqual(new_id, "main")
        self.assertEqual(res["previousSessionId"], "main")
        self.assertEqual(b._active_text_session_id, new_id)
        self.assertEqual(b._text_history, [])
        self.assertEqual(b._compactor.summary, "")
        self.assertEqual(b._compactor.compactions, 0)

        # The new session's file exists (labelled); main is untouched.
        store = TextSessionStore(
            directory=os.path.join(self.tmp.name, "text-sessions"),
            legacy_path=os.path.join(self.tmp.name, "text-session.json"),
        )
        self.assertEqual(store.load(new_id)["label"], "Second chat")
        main_state = store.load("main")
        self.assertEqual(
            main_state["history"],
            [_msg("user", "hello rose"), _msg("assistant", "hello X")],
        )
        self.assertEqual(main_state["compactor"]["summary"], "SUMMARY: main checkpoint.")

        # A turn in the new session, then switch back: main restores
        # history + checkpoint, the new session keeps its own turn.
        b._append_text_history("new topic", "new reply")
        back = b.switch_text_session("main")
        self.assertTrue(back["ok"], back)
        self.assertEqual(
            b._text_history,
            [_msg("user", "hello rose"), _msg("assistant", "hello X")],
        )
        self.assertEqual(b._compactor.summary, "SUMMARY: main checkpoint.")
        self.assertEqual(b._compactor.compactions, 1)
        again = b.switch_text_session(new_id)
        self.assertTrue(again["ok"], again)
        self.assertEqual(
            b._text_history,
            [_msg("user", "new topic"), _msg("assistant", "new reply")],
        )

    def test_switch_unknown_leaves_active_untouched(self):
        self.backend = self._make_backend()
        b = self.backend
        b._append_text_history("keep me", "kept")
        res = b.switch_text_session("s-does-not-exist")
        self.assertFalse(res["ok"])
        self.assertIn("Unknown session", res["error"])
        self.assertEqual(b._active_text_session_id, "main")
        self.assertEqual(len(b._text_history), 2)
        # Switching to the active session is a no-op success.
        self.assertTrue(b.switch_text_session("main")["alreadyActive"])

    def test_delete_active_starts_fresh_same_id(self):
        self.backend = self._make_backend()
        b = self.backend
        b._append_text_history("to delete", "gone soon")
        res = b.delete_text_session("main")
        self.assertTrue(res["ok"], res)
        self.assertEqual(b._text_history, [])
        self.assertEqual(b._active_text_session_id, "main")
        self.assertFalse(b._session_restored)
        store = TextSessionStore(
            directory=os.path.join(self.tmp.name, "text-sessions"),
            legacy_path=os.path.join(self.tmp.name, "text-session.json"),
        )
        self.assertFalse(store.session_exists("main"))
        # Deleting a stored non-active session, and an unknown one.
        b.new_text_session()
        other = b._active_text_session_id
        b.switch_text_session("main")
        self.assertTrue(b.delete_text_session(other)["ok"])
        self.assertFalse(b.delete_text_session("s-nope")["ok"])

    def test_rename_active_and_list_flags_active(self):
        self.backend = self._make_backend()
        b = self.backend
        b._append_text_history("hi", "hello")
        self.assertTrue(b.rename_text_session("main", "Main chat")["ok"])
        self.assertFalse(b.rename_text_session("s-nope", "X")["ok"])
        data = b.list_text_sessions()
        self.assertTrue(data["ok"])
        self.assertEqual(data["activeSessionId"], "main")
        self.assertEqual(len(data["sessions"]), 1)
        self.assertEqual(data["sessions"][0]["label"], "Main chat")
        self.assertTrue(data["sessions"][0]["active"])
        b.new_text_session()
        data = b.list_text_sessions()
        self.assertEqual(len(data["sessions"]), 2)
        actives = [s for s in data["sessions"] if s["active"]]
        self.assertEqual(len(actives), 1)
        self.assertNotEqual(actives[0]["sessionId"], "main")

    def test_send_text_new_intercept_never_reaches_the_llm(self):
        self.backend = self._make_backend()
        b = self.backend
        b._append_text_history("before", "noted")
        tasks_before = b.memory_store.list_tasks()
        res = b.send_text("/new Research")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["mode"], "text_session")
        self.assertEqual(b._text_history, [])
        data = b.list_text_sessions()
        new_entry = [s for s in data["sessions"] if s["active"]][0]
        self.assertEqual(new_entry["label"], "Research")
        # No Mercury task was created for the command (the shared
        # memory DB may hold older tasks — only the count matters).
        self.assertEqual(
            len(b.memory_store.list_tasks()), len(tasks_before)
        )
        # ...and the old session still holds its turn.
        store = TextSessionStore(
            directory=os.path.join(self.tmp.name, "text-sessions"),
            legacy_path=os.path.join(self.tmp.name, "text-session.json"),
        )
        self.assertEqual(len(store.load("main")["history"]), 2)

    def test_session_new_hook_fires_with_both_ids(self):
        self.backend = self._make_backend()
        b = self.backend
        seen = []
        b.hooks.register(
            "probe-new", ["session:new"],
            lambda event, payload: seen.append((event, payload)),
        )
        res = b.new_text_session()
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(seen), 1)
        event, payload = seen[0]
        self.assertEqual(event, "session:new")
        self.assertEqual(payload["sessionId"], res["sessionId"])
        self.assertEqual(payload["previousSessionId"], "main")

    def test_snapshot_carries_active_session_id(self):
        self.backend = self._make_backend()
        b = self.backend
        self.assertEqual(b.get_snapshot()["textSession"]["sessionId"], "main")
        b.new_text_session()
        self.assertEqual(
            b.get_snapshot()["textSession"]["sessionId"],
            b._active_text_session_id,
        )


class TestSessionsApi(unittest.TestCase):
    """GET /api/sessions serves the live inventory over real HTTP."""

    def setUp(self):
        self._env_patch = patch("src.voice.gemini_live.get_env_overrides", return_value={})
        self._env_patch.start()
        self._app_env_patch = patch("src.app.get_env_overrides", return_value={})
        self._app_env_patch.start()
        from src.app import RosePcBackend, make_http_handler

        self.tmp = tempfile.TemporaryDirectory()
        directory = os.path.join(self.tmp.name, "text-sessions")
        legacy_path = os.path.join(self.tmp.name, "text-session.json")

        def _store_factory(*a, **k):
            return TextSessionStore(directory=directory, legacy_path=legacy_path)

        self._store_patch = patch("src.app.TextSessionStore", _store_factory)
        self._store_patch.start()
        with patch.dict(os.environ, {"ROSE_WORKSPACE_ROOT": self.tmp.name}):
            self.backend = RosePcBackend(http_port=0, ws_port=0)
        self.b = self.backend
        self.b._refresh_env_settings = lambda: None
        self.b.settings.api_key = "test-key"
        self.b._broadcast = lambda msg: None
        self.b._broadcast_state = lambda: None
        self.b._append_log = lambda who, text, kind="chat": None

        self.httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_http_handler(self.b))
        self.http_port = self.httpd.server_address[1]
        self.b.http_port = self.http_port
        self._thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True)
        self._thread.start()
        time.sleep(0.05)

    def tearDown(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass
        try:
            self.backend.stop_all()
        except Exception:
            pass
        thread = self.b._session_thread
        if thread is not None:
            thread.join(timeout=5)
        self._store_patch.stop()
        self._env_patch.stop()
        self._app_env_patch.stop()
        self.tmp.cleanup()

    def _get(self, path):
        url = f"http://127.0.0.1:{self.http_port}{path}"
        with urllib.request.urlopen(url, timeout=5) as resp:
            return resp.status, resp.headers.get("Content-Type"), json.loads(resp.read())

    def test_sessions_endpoint_lists_inventory_and_matches_backend(self):
        self.b._append_text_history("hello", "hi")
        status, ctype, payload = self._get("/api/sessions")
        self.assertEqual(status, 200)
        self.assertIn("application/json", ctype)
        self.assertTrue(payload["ok"], payload)
        self.assertEqual(payload["activeSessionId"], "main")
        self.assertEqual(len(payload["sessions"]), 1)
        self.assertEqual(payload["sessions"][0]["sessionId"], "main")
        self.assertTrue(payload["sessions"][0]["active"])
        self.assertEqual(payload["sessions"][0]["messages"], 2)
        self.assertEqual(payload, self.b.list_text_sessions())
        # A new session appears on the next read (live inventory).
        self.b.new_text_session("Second")
        _, _, payload = self._get("/api/sessions")
        self.assertEqual(len(payload["sessions"]), 2)
        self.assertEqual(payload["activeSessionId"], self.b._active_text_session_id)


class TestTelegramSessionCommands(unittest.TestCase):
    """Telegram /new + /sessions route through the bridge callback."""

    def _make_bridge(self, on_session_command=None):
        from src.integrations.telegram_bridge import TelegramRemoteBridge

        http = MagicMock()
        http.post.return_value = _FakeResponse({"ok": True, "result": {"message_id": 1}})
        bridge = TelegramRemoteBridge(
            token_getter=lambda: "123:ABC",
            enabled_getter=lambda: True,
            allowed_chat_ids_getter=lambda: "777",
            on_prompt=lambda txt: f"Done: {txt}",
            on_status=lambda: "CPU 12%",
            on_screenshot=lambda: b"\xff\xd8fakejpeg",
            on_session_command=on_session_command,
            http_session=http,
        )
        return bridge, http

    def test_new_and_sessions_commands(self):
        seen = []

        def _cmd(action, label):
            seen.append((action, label))
            if action == "new":
                return f"New chat session started (s-abc){' — ' + label if label else ''}."
            return "Saved chat sessions:\n● Main — 2 messages"

        bridge, http = self._make_bridge(on_session_command=_cmd)
        r_new = bridge.handle_update(
            {"update_id": 20, "message": {"chat": {"id": 777}, "text": "/new Research"}}
        )
        self.assertEqual(r_new["action"], "new_session")
        self.assertEqual(seen, [("new", "Research")])
        sent = [c.kwargs["json"]["text"] for c in http.post.call_args_list]
        self.assertTrue(any("s-abc" in t for t in sent))
        r_list = bridge.handle_update(
            {"update_id": 21, "message": {"chat": {"id": 777}, "text": "/sessions"}}
        )
        self.assertEqual(r_list["action"], "sessions")
        self.assertEqual(seen, [("new", "Research"), ("list", None)])

    def test_commands_without_callback_reply_unavailable(self):
        bridge, http = self._make_bridge(on_session_command=None)
        r_new = bridge.handle_update(
            {"update_id": 22, "message": {"chat": {"id": 777}, "text": "/new"}}
        )
        self.assertEqual(r_new["action"], "new_session")
        self.assertFalse(r_new["ok"])
        sent = [c.kwargs["json"]["text"] for c in http.post.call_args_list]
        self.assertTrue(any("unavailable" in t for t in sent))

    def test_backend_telegram_command_text(self):
        # The real backend handler behind the callback (no bridge).
        backend = MagicMock()
        backend.new_text_session.return_value = {
            "ok": True, "sessionId": "s-xyz", "previousSessionId": "main"
        }
        backend.list_text_sessions.return_value = {
            "ok": True,
            "activeSessionId": "s-xyz",
            "sessions": [
                {"sessionId": "s-xyz", "label": "Second", "messages": 0,
                 "compactions": 0, "active": True},
                {"sessionId": "main", "label": None, "messages": 4,
                 "compactions": 1, "active": False},
            ],
        }
        from src.app import RosePcBackend

        fn = RosePcBackend._telegram_session_command.__get__(backend)
        self.assertIn("s-xyz", fn("new", "Second"))
        listed = fn("list")
        self.assertIn("Second", listed)
        self.assertIn("main", listed)
        self.assertIn("4 messages", listed)
        self.assertIn("Unknown session command", fn("bogus"))


class _FakeResponse:
    def __init__(self, payload, ok=True, status_code=200):
        self._payload = payload
        self.ok = ok
        self.status_code = status_code
        self.text = str(payload)

    def json(self):
        return self._payload


if __name__ == "__main__":
    unittest.main()
