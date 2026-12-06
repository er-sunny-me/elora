"""Session persistence (Run 73, NEW MANDATE — OpenClaw session store).

OpenClaw's idea, in Elora's own Python: the text-mode session
(history + compaction checkpoint) lives on disk, so a restart
rebuilds context from the checkpoint plus the messages after it
instead of starting empty. Writes are atomic (temp file + replace);
a missing/corrupt/wrong-version file degrades to an empty history
and never breaks boot.

This file tests the store pure (no backend), the compactor's
export/restore round-trip, and the backend wiring through a real
``RosePcBackend`` on the same fake-``sounddevice`` harness as
tests/test_compaction.py.
"""
import json
import os
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

from src.intelligence.compaction import TranscriptCompactor
from src.intelligence.session_store import (
    DEFAULT_SESSION_ID,
    SESSION_FILE_NAME,
    SESSION_FILE_VERSION,
    TextSessionStore,
)


def _msg(role, text):
    return {"role": role, "content": text}


def _history(n_exchanges, chars_each=100):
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


class TestStoreRoundTrip(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "text-session.json")
        self.store = TextSessionStore(path=self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_save_load_round_trip(self):
        history = _history(3)
        self.assertTrue(self.store.save(history, _compactor_state()))
        loaded = self.store.load()
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["history"], history)
        self.assertEqual(loaded["compactor"], _compactor_state())
        self.assertEqual(loaded["sessionId"], DEFAULT_SESSION_ID)
        self.assertIsNotNone(loaded["updatedAt"])

    def test_load_missing_file_is_none(self):
        self.assertIsNone(self.store.load())

    def test_save_creates_parent_dirs(self):
        nested = TextSessionStore(path=os.path.join(self.tmp.name, "a", "b", "s.json"))
        self.assertTrue(nested.save(_history(1), _compactor_state()))
        self.assertIsNotNone(nested.load())

    def test_corrupt_json_is_none(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("{not json")
        self.assertIsNone(self.store.load())

    def test_wrong_version_is_none(self):
        payload = {
            "version": 99,
            "sessionId": DEFAULT_SESSION_ID,
            "history": _history(1),
            "compactor": _compactor_state(),
        }
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        self.assertIsNone(self.store.load())

    def test_non_dict_payload_is_none(self):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump([1, 2, 3], f)
        self.assertIsNone(self.store.load())

    def test_malformed_history_is_none(self):
        for bad_history in (
            "not a list",
            [_msg("user", "ok"), {"role": "system", "content": "x"}],
            [_msg("user", "ok"), {"role": "user", "content": 42}],
            [_msg("user", "ok"), "not a dict"],
            [_msg("user", "ok"), {"role": "user"}],
        ):
            payload = {
                "version": SESSION_FILE_VERSION,
                "sessionId": DEFAULT_SESSION_ID,
                "history": bad_history,
                "compactor": _compactor_state(),
            }
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(payload, f)
            self.assertIsNone(self.store.load(), bad_history)

    def test_wrong_session_id_is_none(self):
        payload = {
            "version": SESSION_FILE_VERSION,
            "sessionId": "other",
            "history": _history(1),
            "compactor": _compactor_state(),
        }
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        self.assertIsNone(self.store.load())

    def test_malformed_compactor_block_is_none(self):
        payload = {
            "version": SESSION_FILE_VERSION,
            "sessionId": DEFAULT_SESSION_ID,
            "history": _history(1),
            "compactor": "not a dict",
        }
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        self.assertIsNone(self.store.load())

    def test_load_trims_history_to_the_app_cap(self):
        long_history = _history(20)  # 40 messages > 24 cap
        self.assertTrue(self.store.save(long_history, _compactor_state()))
        loaded = self.store.load()
        self.assertEqual(len(loaded["history"]), 24)
        self.assertEqual(loaded["history"], long_history[-24:])

    def test_save_is_atomic_no_temp_files_left(self):
        self.assertTrue(self.store.save(_history(2), _compactor_state()))
        leftovers = [n for n in os.listdir(self.tmp.name) if n != "text-session.json"]
        self.assertEqual(leftovers, [])
        # The file on disk is complete, parseable JSON.
        with open(self.path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        self.assertEqual(payload["version"], SESSION_FILE_VERSION)

    def test_save_to_unwritable_path_returns_false(self):
        blocker = os.path.join(self.tmp.name, "blocker")
        os.mkdir(blocker)
        store = TextSessionStore(path=blocker)
        self.assertFalse(store.save(_history(1), _compactor_state()))

    def test_clear_deletes_and_missing_is_fine(self):
        self.assertTrue(self.store.save(_history(1), _compactor_state()))
        self.assertTrue(os.path.isfile(self.path))
        self.assertTrue(self.store.clear())
        self.assertFalse(os.path.exists(self.path))
        self.assertTrue(self.store.clear())  # already gone: still fine

    def test_default_path_is_beside_the_memory_db(self):
        from src.intelligence.session_store import default_session_path

        self.assertTrue(
            default_session_path().endswith(
                os.path.join("02_Database", SESSION_FILE_NAME)
            )
        )


class TestCompactorExportRestore(unittest.TestCase):
    def test_export_restore_round_trip(self):
        c = TranscriptCompactor(max_history_tokens=100, keep_recent_messages=4)
        c.compact(_history(4, chars_each=100), lambda prev, dropped: "FIRST SUMMARY")
        c.compact(_history(4, chars_each=100), lambda prev, dropped: "SECOND SUMMARY")
        fresh = TranscriptCompactor()
        fresh.restore_state(c.export_state())
        self.assertEqual(fresh.summary, "SECOND SUMMARY")
        self.assertEqual(fresh.compactions, 2)
        self.assertEqual(fresh.get_stats()["tokensSavedTotal"], c.get_stats()["tokensSavedTotal"])
        self.assertEqual(fresh.get_stats()["lastCompactedAt"], c.get_stats()["lastCompactedAt"])
        self.assertFalse(fresh.quality_degraded)

    def test_restore_keeps_degraded_flag(self):
        c = TranscriptCompactor(max_history_tokens=100, keep_recent_messages=4)

        def boom(previous_summary, dropped):
            raise RuntimeError("model down")

        c.compact(_history(3, chars_each=100), boom)
        self.assertTrue(c.quality_degraded)
        fresh = TranscriptCompactor()
        fresh.restore_state(c.export_state())
        self.assertTrue(fresh.quality_degraded)
        self.assertTrue(fresh.summary.startswith("[Degraded compaction"))

    def test_restore_partial_state_uses_defaults(self):
        fresh = TranscriptCompactor()
        fresh.restore_state({"summary": "only a summary"})
        self.assertEqual(fresh.summary, "only a summary")
        self.assertEqual(fresh.compactions, 0)
        self.assertFalse(fresh.quality_degraded)
        self.assertEqual(fresh.get_stats()["tokensSavedTotal"], 0)

    def test_restore_garbage_never_raises(self):
        fresh = TranscriptCompactor()
        for garbage in (
            None,
            "not a dict",
            {"summary": 42, "compactions": -3, "qualityDegraded": "yes",
             "tokensSavedTotal": "lots", "lastCompactedAt": -1},
            {"summary": "x" * 5000, "compactions": 2.7},
        ):
            fresh.restore_state(garbage)  # must not raise
        # The over-long summary is capped at the compactor's own limit.
        self.assertLessEqual(len(fresh.summary), fresh.max_summary_chars)
        self.assertEqual(fresh.compactions, 2)


# ---------------------------------------------------------------------------
# backend wiring: boot restores the session, appends + compactions persist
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


class TestBackendSessionPersistence(unittest.TestCase):
    """Boot restores a saved text session; appends and compactions
    persist it; a corrupt file never breaks boot."""

    def _make_backend(self, session_path):
        self._env_patch = patch("src.voice.gemini_live.get_env_overrides", return_value={})
        self._env_patch.start()
        self._patchers.append(self._env_patch)
        self._app_env_patch = patch("src.app.get_env_overrides", return_value={})
        self._app_env_patch.start()
        self._patchers.append(self._app_env_patch)
        from src.app import RosePcBackend

        self._store_patch = patch(
            "src.app.TextSessionStore",
            lambda *a, **k: TextSessionStore(path=session_path),
        )
        self._store_patch.start()
        self._patchers.append(self._store_patch)
        backend = RosePcBackend(http_port=18789, ws_port=18790)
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
        self.session_path = os.path.join(self.tmp.name, "text-session.json")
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

    def test_boot_restores_saved_history_and_checkpoint(self):
        seed = TextSessionStore(path=self.session_path)
        history = _history(3)
        self.assertTrue(seed.save(history, _compactor_state()))
        self.backend = self._make_backend(self.session_path)
        self.assertTrue(self.backend._session_restored)
        self.assertEqual(self.backend._text_history, history)
        self.assertEqual(self.backend._compactor.summary, _compactor_state()["summary"])
        self.assertEqual(self.backend._compactor.compactions, 2)
        snapshot = self.backend.get_snapshot()
        self.assertTrue(snapshot["textSession"]["restored"])
        self.assertEqual(snapshot["textSession"]["messages"], len(history))
        # The replayed history still carries the checkpoint pair.
        replayed = self.backend._compacted_history()
        self.assertIn("SUMMARY: user picked Chrome", replayed[0]["content"])

    def test_boot_with_no_file_starts_empty(self):
        self.backend = self._make_backend(self.session_path)
        self.assertFalse(self.backend._session_restored)
        self.assertEqual(self.backend._text_history, [])
        self.assertIsNone(self.backend.get_snapshot()["textSession"]["savedAt"])

    def test_boot_with_corrupt_file_starts_empty(self):
        with open(self.session_path, "w", encoding="utf-8") as f:
            f.write("{corrupt")
        self.backend = self._make_backend(self.session_path)
        self.assertFalse(self.backend._session_restored)
        self.assertEqual(self.backend._text_history, [])

    def test_append_persists_the_turn(self):
        self.backend = self._make_backend(self.session_path)
        self.backend._append_text_history("hello rose", "hello X")
        loaded = TextSessionStore(path=self.session_path).load()
        self.assertIsNotNone(loaded)
        self.assertEqual(
            loaded["history"],
            [_msg("user", "hello rose"), _msg("assistant", "hello X")],
        )
        self.assertIsNotNone(self.backend._session_saved_at)
        self.assertIsNotNone(self.backend.get_snapshot()["textSession"]["savedAt"])

    def test_compaction_persists_the_new_checkpoint(self):
        self.backend = self._make_backend(self.session_path)
        b = self.backend
        # Small budget so one compaction fires on a short history.
        b._compactor = TranscriptCompactor(max_history_tokens=100, keep_recent_messages=4)
        for message in _history(4, chars_each=100):
            b._text_history.append(message)
        with patch.object(
            b.inception_client, "run_task",
            return_value="SUMMARY: fresh checkpoint.",
        ):
            b._compacted_history()
        loaded = TextSessionStore(path=self.session_path).load()
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["compactor"]["summary"], "SUMMARY: fresh checkpoint.")
        self.assertEqual(loaded["compactor"]["compactions"], 1)
        self.assertEqual(loaded["history"], b._text_history)
        self.assertEqual(len(loaded["history"]), 4)

    def test_second_boot_picks_up_where_the_first_left_off(self):
        self.backend = self._make_backend(self.session_path)
        self.backend._append_text_history("first boot", "noted")
        first_summary = self.backend._compactor.export_state()
        try:
            self.backend.stop_all()
        except Exception:
            pass
        self.backend = None
        second = self._make_backend(self.session_path)
        self.backend = second
        self.assertTrue(second._session_restored)
        self.assertEqual(
            second._text_history,
            [_msg("user", "first boot"), _msg("assistant", "noted")],
        )
        self.assertEqual(second._compactor.export_state(), first_summary)

    def test_save_failure_never_breaks_the_turn(self):
        blocker = os.path.join(self.tmp.name, "blocker")
        os.mkdir(blocker)
        self.backend = self._make_backend(blocker)
        # _append_text_history must still work in memory, no raise.
        self.backend._append_text_history("hello rose", "hello X")
        self.assertEqual(len(self.backend._text_history), 2)
        self.assertIsNone(self.backend._session_saved_at)


if __name__ == "__main__":
    unittest.main()
