"""PC microphone as live-session input (Run 15, roadmap #1 follow-up —
Run 14 limitation (4)).

Run 14 wired the speakers; the mic was still browser-only, so a
dashboard tab had to stay open (and audible) for X to talk to Rose at
all. This run wires the PC mic as the session input:

- `PcSettings.local_mic_input` (default False — browser mic stays the
  input unless X opts in). In PC-mic mode the session starts the full
  engine (`audio_engine.start`), whose mic callback is already wired
  to `live_client.send_audio_threadsafe`.
- Exactly one live input: the dashboard sends no browser-mic PCM while
  the PC mic is active (frontend `onMicPcm` gate + the auto-start
  effect stops the browser mic), and the backend WS handler refuses
  browser PCM while the PC mic is active (`_browser_audio_allowed`),
  so a stale tab can never interleave a second mic.
- Half-duplex echo guard in `PcAudioEngine._mic_callback`: while
  Rose's voice is playing on the local speakers (or its tail is still
  in the room) the PC mic is held — sounddevice has no AEC, so the
  gate, not cancellation, keeps Gemini from hearing its own voice.
  While she speaks, voice barge-in doesn't work (dashboard stop
  still does); that's the documented trade-off.
- In PC-mic mode her voice always plays on the PC speakers, even if
  `local_speaker_playback` is off — the echo guard keys off her voice
  on the engine queue, and a browser tab playing her into the same
  room would feed back into the PC mic.
- Failures degrade, never fail the session: a mic that won't open
  falls back to output-only (or browser-only if the speakers are off
  too), the log says so, and the browser mic carries on.

`sounddevice` has no PortAudio system library on this Linux box, so
the tests install a fake `sounddevice` module (streams, device
catalog) in setUpModule and evict it — plus `audio_engine` and `app`,
which bind to it — in tearDownModule, so later test files still see
the baseline behaviour (real sounddevice missing -> OSError, as
before). Same pattern as tests/test_local_speaker_playback.py.

Harness race fixed here (and the same fix applied to
test_local_speaker_playback.py, which had it too): `start_session`
spawns a thread that looks `run_session` up when it first runs, and
tearDown used to stop the `run_session` patch before that thread
ran — so the thread started a REAL Gemini session in the background.
Worse, save_settings() re-applies env overrides, restoring the REAL
api key, so that stray session actually connected and its on_setup
screenshot imported mss (ldconfig Popen), which a later test's
global Popen mock recorded and tripped on
(test_open_app_fuzzy_and_uwp_matching failed with a stale
`/sbin/ldconfig -p` call). The fix: block env overrides in these
tests (test key only) and join the session thread in tearDown
BEFORE stopping the patch, so the lookup always lands on the noop.
"""
import json
import os
import sys
import tempfile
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


def _loud_pcm24k(n=2400, level=10000):
    return np.full(n, level, dtype=np.int16).tobytes()


def _loud_mic_block(level=8000):
    # One 60 ms block at the 48k WASAPI rate the fake mic opens with.
    return np.full(2880, level, dtype=np.int16)


class TestLocalMicSettingsParsing(unittest.TestCase):
    def test_defaults(self):
        s = PcSettings()
        self.assertIs(s.local_mic_input, False)

    def test_old_settings_json_gets_default(self):
        # Settings saved before Run 15 have no such key.
        s = PcSettings.from_dict({"input_device": "auto"})
        self.assertIs(s.local_mic_input, False)

    def test_explicit_true_survives(self):
        s = PcSettings.from_dict({"local_mic_input": True})
        self.assertIs(s.local_mic_input, True)

    def test_round_trip(self):
        s = PcSettings(local_mic_input=True)
        back = PcSettings.from_dict(s.to_dict())
        self.assertIs(back.local_mic_input, True)
        self.assertIn("local_mic_input", s.to_dict())


class TestFullEngineStart(unittest.TestCase):
    def setUp(self):
        _FAKE["input_streams"].clear()
        _FAKE["output_streams"].clear()
        _FAKE["input_start_raises"] = False
        _FAKE["output_start_raises"] = False

    def test_full_start_opens_mic_and_speakers(self):
        eng, _, _ = _make_engine()
        eng.start()
        self.assertTrue(eng._running)
        # The RMS probe opens (and closes) one extra input stream.
        live_inputs = [s for s in _FAKE["input_streams"] if s.started]
        self.assertEqual(len(live_inputs), 1)
        self.assertEqual(len(_FAKE["output_streams"]), 1)
        self.assertEqual(eng._in_samplerate, 48000)
        self.assertEqual(eng.active_input_label, "Microphone Array [Windows WASAPI]")
        self.assertEqual(eng.active_output_label, "Speakers [Windows WASAPI]")
        eng.stop()

    def test_full_start_is_idempotent(self):
        eng, _, _ = _make_engine()
        eng.start()
        first_in = eng._in_stream
        first_out = eng._out_stream
        eng.start()
        self.assertIs(eng._in_stream, first_in)
        self.assertIs(eng._out_stream, first_out)
        eng.stop()

    def test_mic_chunk_flows_when_speakers_idle(self):
        eng, mic_chunks, _ = _make_engine()
        eng.start()
        eng._in_stream.drive_mic(_loud_mic_block())
        # 2880 samples @48k -> 960 @16k -> 1920 bytes.
        self.assertEqual(len(mic_chunks), 1)
        self.assertEqual(len(mic_chunks[0]), 960 * 2)
        eng.stop()

    def test_stop_closes_both_streams(self):
        eng, _, _ = _make_engine()
        eng.start()
        in_stream = eng._in_stream
        out_stream = eng._out_stream
        eng.stop()
        self.assertFalse(eng._running)
        self.assertTrue(in_stream.stopped)
        self.assertTrue(in_stream.closed)
        self.assertTrue(out_stream.stopped)
        self.assertTrue(out_stream.closed)
        self.assertIsNone(eng._in_stream)
        self.assertIsNone(eng._out_stream)
        self.assertEqual(eng.active_input_label, "")
        self.assertEqual(eng.active_output_label, "")

    def test_input_open_failure_leaves_engine_stopped(self):
        _FAKE["input_start_raises"] = True
        eng, _, _ = _make_engine()
        with self.assertRaises(RuntimeError):
            eng.start()
        self.assertFalse(eng._running)
        self.assertIsNone(eng._in_stream)
        self.assertIsNone(eng._out_stream)
        self.assertEqual(eng.active_input_label, "")
        self.assertEqual(eng.active_output_label, "")


class TestEchoGuard(unittest.TestCase):
    def setUp(self):
        _FAKE["input_streams"].clear()
        _FAKE["output_streams"].clear()
        _FAKE["input_start_raises"] = False
        _FAKE["output_start_raises"] = False

    def test_speaker_playing_holds_mic(self):
        eng, mic_chunks, amps = _make_engine()
        eng.start()
        eng.play_audio_chunk(_loud_pcm24k())
        self.assertGreater(eng._out_total_samples, 0)
        eng._in_stream.drive_mic(_loud_mic_block())
        # Rose's voice is queued: the mic must not feed it back.
        self.assertEqual(mic_chunks, [])
        self.assertTrue(amps)
        self.assertEqual(amps[-1][0], 0.0)
        eng.stop()

    def test_mic_flows_again_after_flush_and_tail(self):
        eng, mic_chunks, _ = _make_engine()
        eng.start()
        eng.play_audio_chunk(_loud_pcm24k())
        eng._out_stream.drain(1024)  # marks the speaker as just played
        eng.flush_playback()
        self.assertEqual(eng._out_total_samples, 0)
        # Tail still in the room: still held.
        eng._in_stream.drive_mic(_loud_mic_block())
        self.assertEqual(mic_chunks, [])
        # Tail long gone: flows again.
        eng._last_speaker_ts = time.monotonic() - 10
        eng._in_stream.drive_mic(_loud_mic_block())
        self.assertEqual(len(mic_chunks), 1)
        eng.stop()

    def test_mic_flows_when_speakers_never_played(self):
        eng, mic_chunks, _ = _make_engine()
        eng.start()
        eng._in_stream.drive_mic(_loud_mic_block())
        self.assertEqual(len(mic_chunks), 1)
        eng.stop()

    def test_muted_mic_still_zero_under_guard(self):
        eng, mic_chunks, amps = _make_engine()
        eng.start()
        eng.set_muted(True)
        eng.play_audio_chunk(_loud_pcm24k())
        eng._in_stream.drive_mic(_loud_mic_block())
        self.assertEqual(mic_chunks, [])
        self.assertEqual(amps[-1][0], 0.0)
        eng.stop()


class TestAppLocalMicWiring(unittest.TestCase):
    """Backend wiring: session start/stop, on_audio, WS gate, settings."""

    def setUp(self):
        _FAKE["input_streams"].clear()
        _FAKE["output_streams"].clear()
        _FAKE["input_start_raises"] = False
        _FAKE["output_start_raises"] = False
        # Never touch the real Gemini API or the real .env key:
        # save_settings() re-applies env overrides, which would put
        # the REAL api key back into the test settings — a session
        # thread that then runs the real run_session connects to
        # Google for real (Run 15 diagnosis: that thread's on_setup
        # screenshot imports mss -> ldconfig Popen, which a later
        # test's global Popen mock records and its assert trips on).
        self._env_patch = patch("src.voice.gemini_live.get_env_overrides", return_value={})
        self._env_patch.start()
        self._app_env_patch = patch("src.app.get_env_overrides", return_value={})
        self._app_env_patch.start()
        from src.app import RosePcBackend

        self.backend = RosePcBackend(http_port=18775, ws_port=18776)
        self.b = self.backend
        self.b._refresh_env_settings = lambda: None  # keep test api key
        self.b.settings.api_key = "test-key"
        self.broadcasts = []
        self.logs = []
        self.b._broadcast = lambda msg: self.broadcasts.append(msg)
        self.b._broadcast_state = lambda: self.broadcasts.append(
            {"type": "state",
             "localSpeakerActive": self.b._local_speaker_active(),
             "localMicActive": self.b._local_mic_active()}
        )
        self.b._append_log = lambda who, text, kind="chat": self.logs.append(
            (who, text, kind)
        )
        # Fake dashboard tab that owns the audio.
        class _FakeWsClient:
            def __init__(self, client_id):
                self.id = client_id

        self.client = _FakeWsClient("c1")
        self.other_client = _FakeWsClient("c2")
        self.b._ws_clients.add(self.client)
        # Never touch the real Gemini API.
        async def _noop_run(*args, **kwargs):
            return None

        self._run_patch = patch.object(
            self.b.live_client, "run_session", _noop_run
        )
        self._run_patch.start()
        # Record (don't actually send) browser-bound PCM.
        self.sent_to_browser = []
        self._bytes_patch = patch.object(
            self.b, "_broadcast_bytes",
            lambda data: self.sent_to_browser.append(data),
        )
        self._bytes_patch.start()

    def tearDown(self):
        # Join the session thread BEFORE stopping the run_session
        # patch: the thread looks run_session up when it first runs,
        # and if it runs after the patch is gone it starts a REAL
        # Gemini session in a lingering thread (see the setUp note).
        # Joining here forces the lookup under the patch; the noop
        # exits at once, so the join is fast.
        try:
            self.backend.stop_all()
        except Exception:
            pass
        thread = self.b._session_thread
        if thread is not None:
            thread.join(timeout=5)
        self._bytes_patch.stop()
        self._run_patch.stop()
        self._env_patch.stop()
        self._app_env_patch.stop()

    def _start(self, **settings_overrides):
        if settings_overrides:
            self.b.settings = PcSettings.from_dict(
                {**self.b.settings.to_dict(), **settings_overrides}
            )
        res = self.b.start_session("c1")
        self.assertTrue(res["ok"], res)
        return res

    def test_session_start_opens_pc_mic(self):
        self._start(local_mic_input=True)
        self.assertTrue(self.b.audio_engine._running)
        live_inputs = [s for s in _FAKE["input_streams"] if s.started]
        self.assertEqual(len(live_inputs), 1)
        self.assertEqual(len(_FAKE["output_streams"]), 1)
        self.assertTrue(self.b._local_mic_active())
        # Mic mode implies her voice on the PC speakers (echo control).
        self.assertTrue(self.b._local_speaker_active())
        self.assertTrue(
            any("PC mic active" in t for _, t, _ in self.logs)
        )
        states = [m for m in self.broadcasts if m.get("type") == "state"]
        self.assertTrue(states)
        self.assertIs(states[-1]["localMicActive"], True)
        self.assertIs(states[-1]["localSpeakerActive"], True)

    def test_on_audio_plays_speakers_even_when_speaker_setting_off(self):
        self._start(local_mic_input=True, local_speaker_playback=False)
        self.b.live_client.on_audio_out(_loud_pcm24k())
        self.assertEqual(self.b.audio_engine._out_total_samples, 4800)
        self.assertEqual(len(self.sent_to_browser), 1)
        self.assertTrue(self.b._local_speaker_active())

    def test_mic_off_means_browser_input_as_before(self):
        self._start()
        self.assertFalse(self.b._local_mic_active())
        self.assertEqual(
            [s for s in _FAKE["input_streams"] if s.started], []
        )
        self.assertTrue(self.b._browser_audio_allowed(self.client))

    def test_browser_audio_gate(self):
        self._start(local_mic_input=True)
        # The owning tab's browser PCM is refused while the PC mic
        # owns input — exactly one live input.
        self.assertFalse(self.b._browser_audio_allowed(self.client))
        # ...and a non-owner tab never had it anyway.
        self.assertFalse(self.b._browser_audio_allowed(self.other_client))
        # Mute refuses browser PCM too, in either mode.
        self.b.muted = True
        self.assertFalse(self.b._browser_audio_allowed(self.client))
        self.b.muted = False
        self.b.stop_session()
        self.assertFalse(self.b._browser_audio_allowed(self.client))

    def test_mic_start_failure_falls_back_to_speakers(self):
        _FAKE["input_start_raises"] = True
        self._start(local_mic_input=True)
        # Session still starts; output-only engine, browser mic carries on.
        self.assertTrue(self.b.audio_engine._running)
        self.assertFalse(self.b._local_mic_active())
        self.assertTrue(self.b._local_speaker_active())
        self.assertTrue(self.b._browser_audio_allowed(self.client))
        self.assertTrue(
            any("PC mic unavailable" in t for _, t, _ in self.logs)
        )

    def test_mic_and_speaker_failure_falls_back_to_browser_only(self):
        _FAKE["input_start_raises"] = True
        self._start(local_mic_input=True, local_speaker_playback=False)
        self.assertFalse(self.b.audio_engine._running)
        self.assertFalse(self.b._local_mic_active())
        self.assertFalse(self.b._local_speaker_active())
        self.assertTrue(self.b._browser_audio_allowed(self.client))
        self.assertTrue(
            any("PC mic unavailable" in t for _, t, _ in self.logs)
        )

    def test_stop_session_stops_mic_and_clears_flags(self):
        self._start(local_mic_input=True)
        in_stream = self.b.audio_engine._in_stream
        self.b.stop_session()
        # Run 16: stop closes the SESSION mic, then re-arms wake
        # listening on a fresh input stream — so the engine is running
        # again, but the mic is not a live input until the next session.
        self.assertFalse(self.b._local_mic_active())
        self.assertFalse(self.b._local_speaker_active())
        self.assertTrue(in_stream.stopped)
        self.assertTrue(in_stream.closed)
        self.assertTrue(self.b._pc_wake_active())
        self.assertIsNot(self.b.audio_engine._in_stream, in_stream)
        self.assertTrue(self.b.audio_engine._in_stream.started)

    def test_save_settings_toggles_mic_live(self):
        self._start()  # browser mic + local speakers
        self.assertFalse(self.b._local_mic_active())
        tmp = tempfile.mkdtemp()
        paths = {"root": tmp, "settings_path": os.path.join(tmp, "settings.json")}
        with patch("src.app.get_workspace_paths", return_value=paths):
            on = PcSettings.from_dict(
                {**self.b.settings.to_dict(), "local_mic_input": True}
            )
            self.b.save_settings(on)
            self.assertTrue(self.b._local_mic_active())
            self.assertTrue(self.b.audio_engine._in_stream.started)
            with open(paths["settings_path"], encoding="utf-8") as f:
                self.assertIs(json.load(f)["local_mic_input"], True)

            off = PcSettings.from_dict(
                {**self.b.settings.to_dict(), "local_mic_input": False}
            )
            self.b.save_settings(off)
            self.assertFalse(self.b._local_mic_active())
            self.assertIsNone(self.b.audio_engine._in_stream)
            # Speakers stay on — only the input went back to browser.
            self.assertTrue(self.b._local_speaker_active())

    def test_save_settings_mic_toggle_while_idle_starts_wake_listening(self):
        # Run 16: turning mic mode on while idle no longer waits for
        # the next session — the engine opens input-only at once so
        # the PC mic listens for the wake word. It is NOT a live
        # input yet (_local_mic_active stays False until a session
        # starts), but _pc_wake_active is True and the next session
        # still gets the PC mic.
        tmp = tempfile.mkdtemp()
        paths = {"root": tmp, "settings_path": os.path.join(tmp, "settings.json")}
        with patch("src.app.get_workspace_paths", return_value=paths):
            on = PcSettings.from_dict(
                {**self.b.settings.to_dict(), "local_mic_input": True}
            )
            self.b.save_settings(on)
            self.assertTrue(self.b.audio_engine._running)
            self.assertTrue(self.b._pc_wake_active())
            self.assertFalse(self.b._local_mic_active())
            self.assertIsNotNone(self.b.audio_engine._in_stream)
            self.assertIsNone(self.b.audio_engine._out_stream)
            self._start()
            self.assertTrue(self.b._local_mic_active())

    def test_snapshot_carries_local_mic_flag(self):
        self._start(local_mic_input=True)
        snap = self.b.get_snapshot()
        self.assertIs(snap["localMicActive"], True)
        self.assertIs(snap["localSpeakerActive"], True)
        self.b.stop_session()
        snap = self.b.get_snapshot()
        self.assertIs(snap["localMicActive"], False)


if __name__ == "__main__":
    unittest.main()
