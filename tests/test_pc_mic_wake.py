"""Wake word on the PC microphone (Run 16, roadmap #6 follow-up — Run 15
limitation (5)).

Runs 14-15 wired the speakers and the PC mic for live sessions, but idle
wake-word listening still needed a browser tab with its mic open: the tab's
PCM reached the detector through the WS handler. This run moves idle
listening onto the PC mic in mic mode:

- `PcAudioEngine.start_input` — input-only start (no speakers; nothing
  plays while idle). The mic callback's echo guard keys off the speaker
  queue, which is empty while idle, so chunks flow freely.
- `RosePcBackend._on_engine_mic_chunk` routes PC-mic chunks: a live
  session feeds Gemini (as before); idle + wake word on feeds the wake
  detector. A trigger never starts a session from inside the PortAudio
  callback thread (session start stops/reopens that very stream) — it is
  handed to a short-lived thread.
- `_start_wake_listening` opens the input-only engine at boot, after a
  session stops, and when Settings change while idle. A mic that won't
  open degrades to browser-mic wake (log says so, `pcWakeActive` stays
  False, the dashboard falls back to opening its browser mic).
- Exactly one wake input: the WS handler refuses browser-mic wake PCM
  while the PC mic owns wake listening (`_pc_wake_active`), and the
  dashboard keeps its browser mic shut (frontend `pcWakeActive`).
- `_local_mic_active` now also requires a live session: while idle the
  same input stream is open for wake listening, and that must not read
  as a live input (caught by the old snapshot/stop tests — the flag
  would have lied to the dashboard).
- `_start_audio_engine` stops the engine first: a wake-listening engine
  is already running, so a plain `start()` would no-op and the session
  would end up with no output stream.

Scope notes: a PC-mic wake trigger still needs a connected dashboard tab
to own the session (`start_session` picks the last connected client; with
no tab it logs "Could not start session" and keeps listening). Owner-free
sessions are a separate refactor (the `_audio_owner` guard also gates
Inception tasks). Run 17: the dashboard's wake toggle now disarms the PC
mic too — `set_wake_armed(False)` closes the idle wake engine (or just
sets the flag during a live session, so the mic stays closed after it
stops); Settings re-enabling the wake word re-arms it. Run 18: the
trigger re-checks arming at trigger time — a disarm / Settings save /
mute landing between the detector feed and the trigger thread start no
longer starts a session (the check and the start run under the backend
lock, and the disarm paths take the same lock).

Fake-`sounddevice` harness copied from tests/test_local_mic_input.py
(same setUpModule/tearDownModule eviction pattern, same env-override
block + session-thread join in tearDown so no stray thread ever runs a
real Gemini session).
"""
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch

import numpy as np

from src.voice.gemini_live import PcSettings


# ---------------------------------------------------------------- fake sd

class _FakeInputStream:
    def __init__(self, device=None, samplerate=16000, channels=1,
                 dtype="int16", blocksize=960, callback=None, **kwargs):
        self.device = device
        self.samplerate = samplerate
        self.callback = callback
        self.started = False
        self.stopped = False
        self.closed = False
        _FAKE["input_streams"].append(self)

    def start(self):
        if _FAKE["input_start_raises"]:
            raise RuntimeError("no microphone device")
        self.started = True

    def stop(self):
        self.stopped = True

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def read(self, frames):
        # The RMS probe reads silence: a real mic at rest.
        return np.zeros((frames, 1), dtype=np.int16), False

    def drive_mic(self, samples):
        """Feed synthetic PCM through the PortAudio callback once."""
        arr = np.asarray(samples, dtype=np.int16).reshape(-1, 1)
        if self.callback is not None:
            self.callback(arr, len(arr), None, None)


class _FakeOutputStream:
    def __init__(self, device=None, samplerate=24000, channels=1,
                 dtype="int16", blocksize=1024, latency="high",
                 callback=None, **kwargs):
        self.device = device
        self.samplerate = samplerate
        self.callback = callback
        self.started = False
        self.stopped = False
        self.closed = False
        _FAKE["output_streams"].append(self)

    def start(self):
        if _FAKE["output_start_raises"]:
            raise RuntimeError("no speaker device")
        self.started = True

    def stop(self):
        self.stopped = True

    def close(self):
        self.closed = True

    def drain(self, frames):
        """Drive the PortAudio callback once, return what it wrote."""
        out = np.zeros((frames, 1), dtype=np.int16)
        if self.callback is not None:
            self.callback(out, frames, None, None)
        return out[:, 0].copy()


_FAKE_DEVICES = [
    {"name": "Microphone Array", "hostapi": 0, "default_samplerate": 48000,
     "max_input_channels": 1, "max_output_channels": 0},
    {"name": "Speakers", "hostapi": 0, "default_samplerate": 48000,
     "max_input_channels": 0, "max_output_channels": 2},
]

_FAKE = {
    "input_streams": [],
    "output_streams": [],
    "input_start_raises": False,
    "output_start_raises": False,
}


def _install_fake_sounddevice():
    stub = types.ModuleType("sounddevice")
    stub.query_hostapis = lambda: [
        {"name": "Windows WASAPI", "default_input_device": 0,
         "default_output_device": 1}
    ]
    stub.query_devices = lambda: list(_FAKE_DEVICES)
    stub.InputStream = _FakeInputStream
    stub.OutputStream = _FakeOutputStream
    sys.modules["sounddevice"] = stub
    return stub


def setUpModule():
    for name in ("src.app", "src.voice.audio_engine", "app", "audio_engine"):
        sys.modules.pop(name, None)
    _install_fake_sounddevice()
    # Imported here (not at module top) so audio_engine binds to the fake.
    global PcAudioEngine
    from src.voice.audio_engine import PcAudioEngine as _Eng

    PcAudioEngine = _Eng


def tearDownModule():
    for name in ("src.app", "src.voice.audio_engine", "app", "audio_engine", "sounddevice"):
        sys.modules.pop(name, None)


def _make_engine():
    mic_chunks = []
    amps = []
    eng = PcAudioEngine(
        on_mic_chunk=lambda b: mic_chunks.append(b),
        on_amplitude=lambda m, s: amps.append((m, s)),
    )
    return eng, mic_chunks, amps


def _loud_mic_block(level=8000):
    # One 60 ms block at the 48k WASAPI rate the fake mic opens with.
    return np.full(2880, level, dtype=np.int16)


class _FakeWakeDetector:
    """Stand-in for WakeWordDetector: records feeds, fires on demand."""

    def __init__(self):
        self.feeds = []
        self.trigger = None
        self.threshold = 0.45
        self.mode = "both"
        self.confirm_ramp = 0.15
        self.multi_align = True
        self.reset_calls = 0

    def feed_pcm16k(self, pcm):
        self.feeds.append(pcm)
        if self.trigger is not None:
            trig, self.trigger = self.trigger, None
            return trig
        return None

    def reset(self):
        self.reset_calls += 1

    def is_available(self):
        return True

    def set_multi_align(self, enabled):
        self.multi_align = enabled


class TestStartInput(unittest.TestCase):
    def setUp(self):
        _FAKE["input_streams"].clear()
        _FAKE["output_streams"].clear()
        _FAKE["input_start_raises"] = False
        _FAKE["output_start_raises"] = False

    def test_input_only_start_opens_mic_not_speakers(self):
        eng, _, _ = _make_engine()
        eng.start_input()
        self.assertTrue(eng._running)
        live_inputs = [s for s in _FAKE["input_streams"] if s.started]
        self.assertEqual(len(live_inputs), 1)
        self.assertEqual(_FAKE["output_streams"], [])
        self.assertIsNone(eng._out_stream)
        self.assertEqual(eng.active_input_label, "Microphone Array [Windows WASAPI]")
        eng.stop()

    def test_input_only_start_is_idempotent(self):
        eng, _, _ = _make_engine()
        eng.start_input()
        first_in = eng._in_stream
        eng.start_input()
        self.assertIs(eng._in_stream, first_in)
        eng.stop()

    def test_start_input_is_noop_while_output_only_running(self):
        # _running guards all starts: an output-only engine never
        # silently gains a mic. _start_wake_listening stops first.
        eng, _, _ = _make_engine()
        eng.start_output()
        eng.start_input()
        self.assertIsNone(eng._in_stream)
        eng.stop()

    def test_mic_chunk_flows_in_input_only_mode(self):
        eng, mic_chunks, _ = _make_engine()
        eng.start_input()
        eng._in_stream.drive_mic(_loud_mic_block())
        # 2880 samples @48k -> 960 @16k -> 1920 bytes.
        self.assertEqual(len(mic_chunks), 1)
        self.assertEqual(len(mic_chunks[0]), 960 * 2)
        eng.stop()

    def test_muted_input_only_drops_chunks(self):
        eng, mic_chunks, _ = _make_engine()
        eng.start_input()
        eng.set_muted(True)
        eng._in_stream.drive_mic(_loud_mic_block())
        self.assertEqual(mic_chunks, [])
        eng.stop()

    def test_input_open_failure_leaves_engine_stopped(self):
        _FAKE["input_start_raises"] = True
        eng, _, _ = _make_engine()
        with self.assertRaises(RuntimeError):
            eng.start_input()
        self.assertFalse(eng._running)
        self.assertIsNone(eng._in_stream)

    def test_stop_closes_input_stream(self):
        eng, _, _ = _make_engine()
        eng.start_input()
        in_stream = eng._in_stream
        eng.stop()
        self.assertFalse(eng._running)
        self.assertTrue(in_stream.stopped)
        self.assertTrue(in_stream.closed)
        self.assertIsNone(eng._in_stream)


class TestPcMicWakeListening(unittest.TestCase):
    """Backend wiring: wake listening lifecycle, router, flags."""

    def setUp(self):
        _FAKE["input_streams"].clear()
        _FAKE["output_streams"].clear()
        _FAKE["input_start_raises"] = False
        _FAKE["output_start_raises"] = False
        # Never touch the real Gemini API or the real .env key (see
        # tests/test_local_mic_input.py for the full diagnosis).
        self._env_patch = patch("src.voice.gemini_live.get_env_overrides", return_value={})
        self._env_patch.start()
        self._app_env_patch = patch("src.app.get_env_overrides", return_value={})
        self._app_env_patch.start()
        from src.app import RosePcBackend

        self.backend = RosePcBackend(http_port=18777, ws_port=18778)
        self.b = self.backend
        self.b._refresh_env_settings = lambda: None  # keep test api key
        self.b.settings.api_key = "test-key"
        self.broadcasts = []
        self.logs = []
        self.b._broadcast = lambda msg: self.broadcasts.append(msg)
        self.b._broadcast_state = lambda: self.broadcasts.append(
            {"type": "state",
             "localSpeakerActive": self.b._local_speaker_active(),
             "localMicActive": self.b._local_mic_active(),
             "pcWakeActive": self.b._pc_wake_active(),
             "wakeArmed": self.b._wake_armed_effective()}
        )
        self.b._append_log = lambda who, text, kind="chat": self.logs.append(
            (who, text, kind)
        )
        # Fake wake detector (the real one needs ONNX models).
        self.detector = _FakeWakeDetector()
        self.b.wake_detector = self.detector

        class _FakeWsClient:
            def __init__(self, client_id):
                self.id = client_id

        self.client = _FakeWsClient("c1")
        self.b._ws_clients.add(self.client)
        # Never touch the real Gemini API.
        async def _noop_run(*args, **kwargs):
            return None

        self._run_patch = patch.object(
            self.b.live_client, "run_session", _noop_run
        )
        self._run_patch.start()

    def tearDown(self):
        # Join the session thread BEFORE stopping the run_session
        # patch (see tests/test_local_mic_input.py).
        try:
            self.backend.stop_all()
        except Exception:
            pass
        thread = self.b._session_thread
        if thread is not None:
            thread.join(timeout=5)
        self._run_patch.stop()
        self._env_patch.stop()
        self._app_env_patch.stop()

    def _mic_mode(self, **overrides):
        self.b.settings = PcSettings.from_dict(
            {**self.b.settings.to_dict(), "local_mic_input": True, **overrides}
        )

    def _start(self):
        res = self.b.start_session("c1")
        self.assertTrue(res["ok"], res)
        return res

    def _wait_state(self, wanted, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.b.state == wanted:
                return True
            time.sleep(0.02)
        return self.b.state == wanted

    def _wait_until(self, cond, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if cond():
                return True
            time.sleep(0.02)
        return bool(cond())

    # -- _start_wake_listening conditions ---------------------------

    def test_wake_listening_opens_input_only(self):
        self._mic_mode()
        self.assertTrue(self.b._start_wake_listening())
        self.assertTrue(self.b._pc_wake_active())
        self.assertTrue(self.b.audio_engine._running)
        self.assertIsNotNone(self.b.audio_engine._in_stream)
        self.assertIsNone(self.b.audio_engine._out_stream)
        self.assertTrue(
            any("Listening for wake word on PC mic" in t for _, t, _ in self.logs)
        )
        # Not a live input: the mic is listening, not feeding Gemini.
        self.assertFalse(self.b._local_mic_active())
        self.assertFalse(self.b._local_speaker_active())

    def test_wake_listening_is_idempotent(self):
        self._mic_mode()
        self.assertTrue(self.b._start_wake_listening())
        first_in = self.b.audio_engine._in_stream
        self.assertTrue(self.b._start_wake_listening())
        self.assertIs(self.b.audio_engine._in_stream, first_in)

    def test_wake_listening_off_without_mic_mode(self):
        self.assertFalse(self.b._start_wake_listening())
        self.assertFalse(self.b._pc_wake_active())
        self.assertFalse(self.b.audio_engine._running)

    def test_wake_listening_off_when_wake_disabled(self):
        self._mic_mode(wake_word_enabled=False)
        self.assertFalse(self.b._start_wake_listening())
        self.assertFalse(self.b._pc_wake_active())

    def test_wake_listening_off_while_session_live(self):
        self._mic_mode()
        self._start()
        self.assertFalse(self.b._start_wake_listening())

    def test_wake_listening_mic_failure_degrades(self):
        _FAKE["input_start_raises"] = True
        self._mic_mode()
        self.assertFalse(self.b._start_wake_listening())
        self.assertFalse(self.b._pc_wake_active())
        self.assertFalse(self.b.audio_engine._running)
        self.assertTrue(
            any("PC mic wake listening unavailable" in t for _, t, _ in self.logs)
        )

    # -- router: idle mic chunks feed the detector ------------------

    def test_idle_mic_chunk_feeds_detector(self):
        self._mic_mode()
        self.b._start_wake_listening()
        self.b.audio_engine._in_stream.drive_mic(_loud_mic_block())
        self.assertEqual(len(self.detector.feeds), 1)
        self.assertEqual(len(self.detector.feeds[0]), 960 * 2)

    def test_idle_mic_chunk_ignored_when_wake_disabled(self):
        self._mic_mode(wake_word_enabled=False)
        self.b._on_engine_mic_chunk(b"\x00\x00" * 960)
        self.assertEqual(self.detector.feeds, [])

    def test_idle_mic_chunk_ignored_when_muted(self):
        self._mic_mode()
        self.b.muted = True
        self.b._on_engine_mic_chunk(b"\x00\x00" * 960)
        self.assertEqual(self.detector.feeds, [])

    def test_live_mic_chunk_goes_to_gemini_not_detector(self):
        self._mic_mode()
        sent = []
        with patch.object(
            self.b.live_client, "send_audio_threadsafe",
            lambda b: sent.append(b),
        ):
            self._start()
            self.b.audio_engine._in_stream.drive_mic(_loud_mic_block())
        self.assertEqual(len(sent), 1)
        self.assertEqual(self.detector.feeds, [])

    # -- trigger starts a session, stop re-arms listening -----------

    def test_pc_mic_wake_trigger_starts_session(self):
        self._mic_mode()
        self.b._start_wake_listening()
        old_in = self.b.audio_engine._in_stream
        self.detector.trigger = {
            "word": "Hey Rose", "score": 0.9, "detected": True,
        }
        self.b.audio_engine._in_stream.drive_mic(_loud_mic_block())
        self.assertTrue(self._wait_state("connecting"), self.b.state)
        # Session start stops the wake engine and opens the full one:
        # output stream exists now, mic feeds Gemini. (The trigger
        # thread opens the streams after setting "connecting", so wait
        # for the mic flag rather than asserting it at once.)
        self.assertTrue(
            self._wait_until(lambda: self.b._local_mic_active()),
            "PC mic never became the live input",
        )
        self.assertIsNotNone(self.b.audio_engine._out_stream)
        self.assertFalse(self.b._pc_wake_active())
        self.assertTrue(old_in.stopped)
        self.assertTrue(
            any("Hey Rose detected (90%)" in t for _, t, _ in self.logs)
        )
        wakes = [m for m in self.broadcasts if m.get("type") == "wake_detected"]
        self.assertEqual(len(wakes), 1)
        self.assertEqual(wakes[0]["word"], "Hey Rose")

    def test_stop_session_re_arms_wake_listening(self):
        self._mic_mode()
        self.b._start_wake_listening()
        first_in = self.b.audio_engine._in_stream
        self._start()
        self.assertFalse(self.b._pc_wake_active())
        self.b.stop_session()
        self.assertEqual(self.b.state, "idle")
        self.assertTrue(self.b._pc_wake_active())
        self.assertTrue(self.b.audio_engine._in_stream.started)
        self.assertIsNot(self.b.audio_engine._in_stream, first_in)
        self.assertTrue(first_in.stopped)
        # Still not a live input while idle.
        self.assertFalse(self.b._local_mic_active())

    def test_wake_trigger_without_dashboard_tab_logs_and_keeps_listening(self):
        self._mic_mode()
        self.b._start_wake_listening()
        self.b._ws_clients.clear()
        self.b._on_wake_trigger({"word": "Hey Rose", "score": 0.9})
        self.assertEqual(self.b.state, "idle")
        self.assertTrue(
            any("Could not start session" in t for _, t, _ in self.logs)
        )
        self.assertTrue(self.b._pc_wake_active())

    # -- trigger re-checks arming at trigger time (Run 18) --------

    def test_pc_trigger_ignored_after_dashboard_disarm(self):
        # The Run 17 limitation: disarming between the detector feed
        # and the trigger thread start still started one session.
        self._mic_mode()
        self.b._start_wake_listening()
        self.b.set_wake_armed(False)
        self.b._on_wake_trigger({"word": "Hey Rose", "score": 0.9})
        self.assertEqual(self.b.state, "idle")
        self.assertIsNone(self.b._session_thread)
        self.assertEqual(
            [m for m in self.broadcasts if m.get("type") == "wake_detected"], []
        )
        self.assertTrue(
            any("ignored" in t and "paused" in t for _, t, _ in self.logs)
        )

    def test_pc_trigger_ignored_after_wake_disabled(self):
        self._mic_mode()
        self.b._start_wake_listening()
        self._mic_mode(wake_word_enabled=False)
        self.b._on_wake_trigger({"word": "Hey Rose", "score": 0.9})
        self.assertEqual(self.b.state, "idle")
        self.assertIsNone(self.b._session_thread)
        self.assertEqual(
            [m for m in self.broadcasts if m.get("type") == "wake_detected"], []
        )
        self.assertTrue(any("ignored" in t for _, t, _ in self.logs))

    def test_pc_trigger_ignored_while_muted(self):
        self._mic_mode()
        self.b._start_wake_listening()
        self.b.muted = True
        self.b._on_wake_trigger({"word": "Hey Rose", "score": 0.9})
        self.assertEqual(self.b.state, "idle")
        self.assertIsNone(self.b._session_thread)
        self.assertEqual(
            [m for m in self.broadcasts if m.get("type") == "wake_detected"], []
        )
        self.assertTrue(any("ignored" in t for _, t, _ in self.logs))

    def test_browser_trigger_starts_despite_disarmed_backend_flag(self):
        # Browser mode: the tab's own toggle is the control, not the
        # backend flag — a disarm left over from mic mode must not
        # block a browser-mic wake trigger.
        self.b._wake_armed = False
        self.b._on_wake_trigger({"word": "Hey Rose", "score": 0.9}, "c1")
        self.assertTrue(self._wait_state("connecting"), self.b.state)
        self.assertEqual(
            len([m for m in self.broadcasts if m.get("type") == "wake_detected"]),
            1,
        )

    def test_inflight_pc_trigger_dropped_after_disarm(self):
        # The actual race, deterministically: capture the trigger
        # thread the audio callback spawns, disarm before it runs,
        # then run it — no session may start.
        self._mic_mode()
        self.b._start_wake_listening()
        self.detector.trigger = {
            "word": "Hey Rose", "score": 0.9, "detected": True,
        }
        real_thread = threading.Thread
        captured = {}

        def _capture(*args, **kwargs):
            captured["target"] = kwargs.get("target") or (args[0] if args else None)
            captured["args"] = kwargs.get("args", ())
            return real_thread(target=lambda: None, daemon=True)

        with patch("src.app.threading.Thread", side_effect=_capture):
            self.b.audio_engine._in_stream.drive_mic(_loud_mic_block())
        self.assertIn("target", captured)
        self.b.set_wake_armed(False)
        captured["target"](*captured["args"])
        self.assertEqual(self.b.state, "idle")
        self.assertIsNone(self.b._session_thread)
        self.assertEqual(
            [m for m in self.broadcasts if m.get("type") == "wake_detected"], []
        )
        self.assertTrue(
            any("ignored" in t and "paused" in t for _, t, _ in self.logs)
        )

    # -- flags in snapshot / state ----------------------------------

    def test_snapshot_and_state_carry_pc_wake_flag(self):
        self._mic_mode()
        self.b._start_wake_listening()
        snap = self.b.get_snapshot()
        self.assertIs(snap["pcWakeActive"], True)
        self.assertIs(snap["localMicActive"], False)
        self.b._broadcast_state()
        states = [m for m in self.broadcasts if m.get("type") == "state"]
        self.assertIs(states[-1]["pcWakeActive"], True)
        self._start()
        snap = self.b.get_snapshot()
        self.assertIs(snap["pcWakeActive"], False)
        self.assertIs(snap["localMicActive"], True)

    # -- save_settings live-apply while idle ------------------------

    def test_save_settings_idle_toggle_arms_and_disarms_wake(self):
        tmp = tempfile.mkdtemp()
        paths = {"root": tmp, "settings_path": os.path.join(tmp, "settings.json")}
        with patch("src.app.get_workspace_paths", return_value=paths):
            on = PcSettings.from_dict(
                {**self.b.settings.to_dict(), "local_mic_input": True}
            )
            self.b.save_settings(on)
            self.assertTrue(self.b._pc_wake_active())

            wake_off = PcSettings.from_dict(
                {**self.b.settings.to_dict(), "wake_word_enabled": False}
            )
            self.b.save_settings(wake_off)
            self.assertFalse(self.b._pc_wake_active())
            self.assertFalse(self.b.audio_engine._running)

            wake_on = PcSettings.from_dict(
                {**self.b.settings.to_dict(), "wake_word_enabled": True}
            )
            self.b.save_settings(wake_on)
            self.assertTrue(self.b._pc_wake_active())

            off = PcSettings.from_dict(
                {**self.b.settings.to_dict(), "local_mic_input": False}
            )
            self.b.save_settings(off)
            self.assertFalse(self.b._pc_wake_active())
            self.assertFalse(self.b.audio_engine._running)
            with open(paths["settings_path"], encoding="utf-8") as f:
                self.assertIs(json.load(f)["local_mic_input"], False)


    # -- dashboard toggle disarms the PC mic (Run 17) --------------

    def test_toggle_disarm_stops_wake_listening(self):
        self._mic_mode()
        self.b._start_wake_listening()
        in_stream = self.b.audio_engine._in_stream
        res = self.b.set_wake_armed(False)
        self.assertTrue(res["ok"])
        self.assertIs(res["wakeArmed"], False)
        self.assertIs(res["pcWakeActive"], False)
        self.assertFalse(self.b._pc_wake_active())
        self.assertFalse(self.b.audio_engine._running)
        self.assertIsNone(self.b.audio_engine._in_stream)
        self.assertTrue(in_stream.stopped)
        self.assertTrue(in_stream.closed)
        # Detector buffers cleared, so a later re-arm starts clean.
        self.assertEqual(self.detector.reset_calls, 1)
        self.assertTrue(
            any("Wake listening paused" in t for _, t, _ in self.logs)
        )
        snap = self.b.get_snapshot()
        self.assertIs(snap["wakeArmed"], False)
        states = [m for m in self.broadcasts if m.get("type") == "state"]
        self.assertIs(states[-1]["wakeArmed"], False)

    def test_toggle_rearm_resumes_listening(self):
        self._mic_mode()
        self.b._start_wake_listening()
        first_in = self.b.audio_engine._in_stream
        self.b.set_wake_armed(False)
        res = self.b.set_wake_armed(True)
        self.assertTrue(res["ok"])
        self.assertIs(res["wakeArmed"], True)
        self.assertIs(res["pcWakeActive"], True)
        self.assertTrue(self.b._pc_wake_active())
        self.assertIsNot(self.b.audio_engine._in_stream, first_in)
        self.assertTrue(
            any("Listening for wake word on PC mic" in t for _, t, _ in self.logs)
        )
        # The re-armed detector hears again.
        self.b.audio_engine._in_stream.drive_mic(_loud_mic_block())
        self.assertEqual(len(self.detector.feeds), 1)

    def test_toggle_is_idempotent(self):
        self._mic_mode()
        self.b._start_wake_listening()
        first_in = self.b.audio_engine._in_stream
        self.b.set_wake_armed(True)
        self.assertIs(self.b.audio_engine._in_stream, first_in)
        self.b.set_wake_armed(False)
        self.assertIsNone(self.b.audio_engine._in_stream)
        self.b.set_wake_armed(False)
        self.assertIsNone(self.b.audio_engine._in_stream)
        self.assertFalse(self.b.audio_engine._running)

    def test_start_wake_listening_refuses_while_disarmed(self):
        self._mic_mode()
        self.b.set_wake_armed(False)
        self.assertFalse(self.b._start_wake_listening())
        self.assertFalse(self.b._pc_wake_active())
        self.assertFalse(self.b.audio_engine._running)

    def test_idle_chunk_ignored_while_disarmed(self):
        self._mic_mode()
        self.b.set_wake_armed(False)
        self.b._on_engine_mic_chunk(b"\x00\x00" * 960)
        self.assertEqual(self.detector.feeds, [])

    def test_disarm_during_live_session_keeps_session_and_blocks_rearm(self):
        self._mic_mode()
        self.b._start_wake_listening()
        self._start()
        self.assertTrue(
            self._wait_until(lambda: self.b._local_mic_active()),
            "PC mic never became the live input",
        )
        res = self.b.set_wake_armed(False)
        self.assertTrue(res["ok"])
        self.assertIs(res["wakeArmed"], False)
        self.assertTrue(
            any("takes effect when the session ends" in t for _, t, _ in self.logs)
        )
        # The live session is untouched: the mic still feeds Gemini.
        self.assertTrue(self.b._local_mic_active())
        self.assertIsNotNone(self.b.audio_engine._in_stream)
        self.b.stop_session()
        self.assertEqual(self.b.state, "idle")
        # No re-arm after stop: the mic stays closed.
        self.assertFalse(self.b._pc_wake_active())
        self.assertFalse(self.b.audio_engine._running)
        self.assertIs(self.b.get_snapshot()["wakeArmed"], False)

    def test_arm_during_live_session_rearms_on_stop(self):
        self._mic_mode()
        self.b.set_wake_armed(False)
        self._start()
        self.assertTrue(
            self._wait_until(lambda: self.b._local_mic_active()),
            "PC mic never became the live input",
        )
        res = self.b.set_wake_armed(True)
        self.assertTrue(res["ok"])
        self.assertIs(res["wakeArmed"], True)
        # Still the live session's engine — no restart mid-session.
        self.assertIs(res["pcWakeActive"], False)
        self.assertTrue(self.b._local_mic_active())
        self.assertTrue(
            any("resumes when the session ends" in t for _, t, _ in self.logs)
        )
        self.b.stop_session()
        self.assertEqual(self.b.state, "idle")
        self.assertTrue(self.b._pc_wake_active())

    def test_save_settings_wake_reenable_rearms_toggle(self):
        tmp = tempfile.mkdtemp()
        paths = {"root": tmp, "settings_path": os.path.join(tmp, "settings.json")}
        with patch("src.app.get_workspace_paths", return_value=paths):
            self._mic_mode()
            self.b._start_wake_listening()
            self.b.set_wake_armed(False)
            self.assertFalse(self.b._pc_wake_active())
            # Turning wake off and back on in Settings re-arms.
            off = PcSettings.from_dict(
                {**self.b.settings.to_dict(), "wake_word_enabled": False}
            )
            self.b.save_settings(off)
            self.assertFalse(self.b._pc_wake_active())
            on = PcSettings.from_dict(
                {**self.b.settings.to_dict(), "wake_word_enabled": True}
            )
            self.b.save_settings(on)
            self.assertTrue(self.b._pc_wake_active())
            self.assertIs(self.b.get_snapshot()["wakeArmed"], True)
            # But a save that leaves wake on does NOT re-arm a
            # dashboard pause.
            self.b.set_wake_armed(False)
            same = PcSettings.from_dict(
                {**self.b.settings.to_dict(), "wake_word_threshold": 0.5}
            )
            self.b.save_settings(same)
            self.assertFalse(self.b._pc_wake_active())
            self.assertIs(self.b.get_snapshot()["wakeArmed"], False)

    def test_snapshot_wake_armed_is_effective_value(self):
        self._mic_mode()
        snap = self.b.get_snapshot()
        self.assertIs(snap["wakeArmed"], True)
        self._mic_mode(wake_word_enabled=False)
        snap = self.b.get_snapshot()
        # Wake disabled in Settings reads OFF even though the toggle
        # itself is still armed.
        self.assertIs(snap["wakeArmed"], False)
        self._mic_mode(wake_word_enabled=True)
        self.b.set_wake_armed(False)
        snap = self.b.get_snapshot()
        self.assertIs(snap["wakeArmed"], False)


if __name__ == "__main__":
    unittest.main()
