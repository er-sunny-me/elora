"""'Gemini sahi se sun nahi raha' after the 11 Dec frontend redesign.

Diagnosis (code-level): the redesign itself did not touch the mic
path (useAgentSocket / webAudioEngine / backend voice / Gemini Live
config unchanged in ee0cd51 + ff1e947). The provable defects were
same-day neighbours the redesign update restarted into:

1. Audio-owner selection picked an arbitrary WS client
   (list(set)[-1]). The always-on floating HUD shares that WS
   server and has no mic; when it became owner, the dashboard never
   opened its browser mic, Gemini audio bytes went to the HUD, and
   a HUD reconnect stopped the session.
2. Voice auto-resume / HUD toggle flipped
   settings.local_mic_input/local_speaker_playback in memory; any
   later settings save (incl. the new home model picker) persisted
   the flip, silently moving X from the browser mic (AEC/NS/AGC)
   to the raw PC mic (no AGC/NS, echo-guard chunk drops).
3. A headless auto-resumed session whose PC mic failed fell back to
   "browser mic only" with no tab owning audio; opening the
   dashboard later never started the browser mic (UI showed Stop,
   Gemini heard nothing).
4. Mute persisted across stop/start.
5. Frontend: Live button keyed off agent state, so a text task
   ("acting") made it read Stop; Start talking keyed off
   liveConnected only, so it read "Start talking" while connecting.

Fixes: HUD clients connect with ?client=hud and can never own
audio (src/voice/audio_owner.py); PC audio for auto-resume/HUD is a
session-scoped override, Settings untouched; a connecting dashboard
tab adopts a live ownerless session; owner-tab disconnect only
stops browser-mic sessions; explicit start unmutes; mic-frame
diagnostics logged every ~10s; frontend buttons key off voice
activity. Pure helpers are unit-tested; the rest is source-wiring
assertions (src.app needs Windows deps to import on this VM).
"""

import re
import unittest
from pathlib import Path

from src.voice.audio_owner import (
    client_role_from_path,
    dashboard_clients,
    pick_audio_owner,
)

ROOT = Path(__file__).resolve().parents[1]
APP = (ROOT / "src" / "app.py").read_text(encoding="utf-8")
HUD = (ROOT / "src" / "integrations" / "desktop_hud.py").read_text(encoding="utf-8")
APP_TSX = (ROOT / "web" / "src" / "App.tsx").read_text(encoding="utf-8")
CONSOLE_TSX = (ROOT / "web" / "src" / "components" / "VoiceConsole.tsx").read_text(
    encoding="utf-8"
)


def _method_body(source: str, name: str) -> str:
    match = re.search(rf"\n    def {name}\b.*?\n(?=\n    def |\Z)", source, re.S)
    assert match, f"method {name} not found"
    return match.group(0)


class _Ws:
    def __init__(self, client_id):
        self.id = client_id


class TestAudioOwnerPicking(unittest.TestCase):
    def setUp(self):
        self.hud = _Ws("hud-1")
        self.tab = _Ws("tab-1")
        self.tab2 = _Ws("tab-2")
        self.roles = {self.hud: "hud", self.tab: "dashboard", self.tab2: "dashboard"}

    def test_hud_never_picked_as_owner(self):
        clients = {self.hud, self.tab}
        self.assertIs(pick_audio_owner(clients, self.roles), self.tab)

    def test_only_hud_connected_means_headless(self):
        self.assertIsNone(pick_audio_owner({self.hud}, self.roles))

    def test_explicit_hud_id_never_matches(self):
        clients = {self.hud, self.tab}
        self.assertIsNone(pick_audio_owner(clients, self.roles, "hud-1"))
        self.assertIs(pick_audio_owner(clients, self.roles, "tab-1"), self.tab)

    def test_unmarked_client_defaults_to_dashboard(self):
        legacy = _Ws("legacy")
        self.assertEqual(dashboard_clients({legacy, self.hud}, self.roles), [legacy])

    def test_role_from_path(self):
        self.assertEqual(client_role_from_path("/?client=hud"), "hud")
        self.assertEqual(client_role_from_path("/"), "dashboard")
        self.assertEqual(client_role_from_path(""), "dashboard")
        self.assertEqual(client_role_from_path("/?client=dashboard"), "dashboard")


class TestSessionPcAudioOverride(unittest.TestCase):
    def test_auto_resume_does_not_flip_settings(self):
        body = _method_body(APP, "_maybe_auto_resume_voice")
        self.assertNotIn("settings.local_mic_input = True", body)
        self.assertNotIn("settings.local_speaker_playback = True", body)
        self.assertIn("start_session(allow_pc_audio=True)", body)

    def test_hud_toggle_does_not_flip_settings(self):
        body = _method_body(APP, "toggle_voice_from_hud")
        self.assertNotIn("settings.local_mic_input = True", body)
        self.assertNotIn("settings.local_speaker_playback = True", body)

    def test_override_set_on_start_cleared_on_stop(self):
        self.assertIn(
            "self._session_pc_audio = bool(allow_pc_audio)",
            _method_body(APP, "_start_session_locked"),
        )
        self.assertIn(
            "self._session_pc_audio = False", _method_body(APP, "stop_session")
        )

    def test_engine_and_active_flags_use_wanted_helpers(self):
        self.assertIn("self._mic_input_wanted()", _method_body(APP, "_start_audio_engine"))
        self.assertIn("self._speaker_wanted()", _method_body(APP, "_start_audio_engine"))
        self.assertIn("self._mic_input_wanted()", _method_body(APP, "_local_mic_active"))


class TestOwnerAdoptionAndDisconnect(unittest.TestCase):
    def test_dashboard_connect_adopts_ownerless_live_session(self):
        self.assertIn("_adopt_audio_owner_if_needed(ws)", APP)
        body = _method_body(APP, "_adopt_audio_owner_if_needed")
        self.assertIn('self.state in ("idle", "error")', body)

    def test_owner_disconnect_keeps_pc_mic_session_alive(self):
        self.assertIn("if backend._local_mic_active():", APP)
        self.assertIn("backend._audio_owner = None", APP)

    def test_hud_clients_marked(self):
        # HUD page JS + standalone widget ws_reader (plus a comment).
        self.assertGreaterEqual(HUD.count("?client=hud"), 2)
        self.assertIn("client_role_from_path(req_path)", APP)


class TestMuteAndDiagnostics(unittest.TestCase):
    def test_explicit_start_unmutes(self):
        body = _method_body(APP, "_start_session_locked")
        self.assertIn("self.muted = False", body)
        self.assertIn("audio_engine.set_muted(False)", body)

    def test_input_path_logged_on_start(self):
        self.assertIn("Voice input:", _method_body(APP, "_start_session_locked"))

    def test_mic_frame_diagnostics_wired(self):
        self.assertIn("_note_mic_frame(pcm, sent=True)", APP)
        self.assertIn("backend._note_mic_frame(bytes(raw), sent=False)", APP)
        self.assertIn("voice diag:", APP)


class TestFrontendVoiceButtons(unittest.TestCase):
    def test_home_toggle_keys_off_voice_activity(self):
        self.assertIn(
            'const voiceActive = liveConnected || state === "connecting"', APP_TSX
        )
        self.assertIn("liveConnected={voiceActive}", APP_TSX)

    def test_console_live_button_ignores_text_task_state(self):
        self.assertIn(
            'const isActive = liveConnected || state === "connecting"', CONSOLE_TSX
        )
        self.assertNotIn('state !== "idle" && state !== "error"', CONSOLE_TSX)


if __name__ == "__main__":
    unittest.main()
