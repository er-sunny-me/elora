"""Orchestrator reliability: classified provider failures, backoff, confidence escalation.

Run 3 — roadmap #3 (intelligence layer). All tests are offline: provider calls are
mocked, so no network or API key is needed.
"""
import io
import os
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.intelligence.orchestrator import (
    IntelligenceModelOrchestrator,
    _ProviderFailure,
    _classify_http_status,
)


def _local(tag="local_ok", confidence=None):
    def fn(txt):
        out = {"tag": tag, "len": len(txt)}
        if confidence is not None:
            out["confidence"] = confidence
        return out

    return fn


class TestProviderFailureClassification(unittest.TestCase):
    def test_classify_http_status(self):
        for code in (400, 401, 403, 404, 405, 422):
            self.assertEqual(_classify_http_status(code), "fatal", f"HTTP {code}")
        for code in (408, 429, 500, 502, 503, 504):
            self.assertEqual(_classify_http_status(code), "transient", f"HTTP {code}")

    def test_call_mercury_maps_http_errors(self):
        orch = IntelligenceModelOrchestrator(lambda: _FakeSettings(inception="k"))
        err401 = urllib.error.HTTPError("https://x", 401, "unauthorized", {}, io.BytesIO(b"{}"))
        with patch("urllib.request.urlopen", side_effect=err401):
            with self.assertRaises(_ProviderFailure) as cm:
                orch._call_mercury("sys", "hi")
            self.assertEqual(cm.exception.kind, "fatal")
            self.assertEqual(cm.exception.status, 401)

        err429 = urllib.error.HTTPError("https://x", 429, "too many", {}, io.BytesIO(b"{}"))
        with patch("urllib.request.urlopen", side_effect=err429):
            with self.assertRaises(_ProviderFailure) as cm:
                orch._call_mercury("sys", "hi")
            self.assertEqual(cm.exception.kind, "transient")
            self.assertEqual(cm.exception.status, 429)

        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("dns fail")):
            with self.assertRaises(_ProviderFailure) as cm:
                orch._call_mercury("sys", "hi")
            self.assertEqual(cm.exception.kind, "transient")

    def test_call_gemini_maps_500_transient(self):
        orch = IntelligenceModelOrchestrator(lambda: _FakeSettings(gemini="k"))
        err500 = urllib.error.HTTPError("https://x", 500, "boom", {}, io.BytesIO(b"{}"))
        with patch("urllib.request.urlopen", side_effect=err500):
            with self.assertRaises(_ProviderFailure) as cm:
                orch._call_gemini_text("sys", "hi")
            self.assertEqual(cm.exception.kind, "transient")


class _FakeSettings:
    def __init__(self, gemini="", inception=""):
        self.api_key = gemini
        self.inception_api_key = inception
        self.inception_model_id = "mercury-3"
        self.use_inception_for_non_voice = True


class TestRunSubtaskReliability(unittest.TestCase):
    def setUp(self):
        self.orch = IntelligenceModelOrchestrator()
        self.sleeps = []
        self.orch.sleep_fn = self.sleeps.append

    def test_fatal_401_not_retried_moves_to_next_provider(self):
        with (
            patch.object(
                self.orch,
                "_call_mercury",
                side_effect=_ProviderFailure("fatal", "Mercury HTTP 401", status=401),
            ) as m_merc,
            patch.object(self.orch, "_call_gemini_text", return_value="gemini answer") as m_gem,
        ):
            out = self.orch.run_subtask("nlu", "hello", _local(), use_llm=True)
        # Fatal: exactly one attempt, no retry; gemini delivers instead.
        self.assertEqual(m_merc.call_count, 1)
        self.assertEqual(m_gem.call_count, 1)
        self.assertTrue(out["ok"])
        self.assertEqual(out["provider"], "gemini")
        self.assertEqual(out["result"], {"text": "gemini answer"})
        self.assertEqual(self.orch.stats["fatal_failures"], 1)
        self.assertEqual(self.sleeps, [])  # no backoff sleep for a fatal failure
        fatal_attempts = [a for a in out["providerAttempts"] if a["outcome"] == "fatal"]
        self.assertEqual(len(fatal_attempts), 1)
        self.assertEqual(fatal_attempts[0]["status"], 401)

    def test_transient_503_retried_with_exponential_backoff(self):
        with patch.object(
            self.orch,
            "_call_mercury",
            side_effect=[
                _ProviderFailure("transient", "Mercury HTTP 503", status=503),
                "mercury recovered",
            ],
        ) as m_merc:
            out = self.orch.run_subtask("nlu", "hello", _local(), use_llm=True, retries=1)
        self.assertEqual(m_merc.call_count, 2)
        self.assertEqual(self.sleeps, [0.5])  # backoff_base * 2**0 after first failure
        self.assertTrue(out["ok"])
        self.assertEqual(out["provider"], "mercury")
        self.assertEqual(self.orch.stats["transient_failures"], 1)

    def test_transient_exhausted_falls_back_to_local(self):
        with patch.object(
            self.orch,
            "_call_mercury",
            side_effect=_ProviderFailure("transient", "Mercury HTTP 503", status=503),
        ) as m_merc:
            out = self.orch.run_subtask("nlu", "hello", _local(), use_llm=True, retries=1)
        self.assertEqual(m_merc.call_count, 2)  # retries=1 -> 2 attempts, then give up
        self.assertEqual(self.sleeps, [0.5])
        self.assertTrue(out["ok"])
        self.assertEqual(out["provider"], "local_heuristic_fallback")
        self.assertEqual(out["result"]["tag"], "local_ok")
        self.assertGreaterEqual(self.orch.stats["fallbacks"], 1)
        self.assertTrue(all(a["outcome"] == "transient" for a in out["providerAttempts"] if a["provider"] == "mercury"))

    def test_low_confidence_local_escalates_without_use_llm(self):
        with patch.object(self.orch, "_call_mercury", return_value="better answer") as m_merc:
            out = self.orch.run_subtask("nlu", "hello", _local(confidence=0.3), use_llm=False)
        self.assertEqual(m_merc.call_count, 1)
        self.assertTrue(out["ok"])
        self.assertEqual(out["provider"], "mercury")
        self.assertTrue(out["escalated"])
        self.assertEqual(out["localConfidence"], 0.3)
        self.assertEqual(self.orch.stats["escalations"], 1)

    def test_high_confidence_local_no_escalation(self):
        with patch.object(self.orch, "_call_mercury", return_value="unused") as m_merc:
            out = self.orch.run_subtask("nlu", "hello", _local(confidence=0.9), use_llm=False)
        self.assertEqual(m_merc.call_count, 0)
        self.assertTrue(out["ok"])
        self.assertEqual(out["provider"], "local_heuristic")
        self.assertEqual(out["localConfidence"], 0.9)

    def test_no_confidence_keeps_old_behaviour(self):
        with patch.object(self.orch, "_call_mercury", return_value="unused") as m_merc:
            out = self.orch.run_subtask("nlu", "hello", _local(), use_llm=False)
        self.assertEqual(m_merc.call_count, 0)
        self.assertEqual(out["provider"], "local_heuristic")

    def test_escalate_below_none_disables_escalation(self):
        with patch.object(self.orch, "_call_mercury", return_value="unused") as m_merc:
            out = self.orch.run_subtask(
                "nlu", "hello", _local(confidence=0.2), use_llm=False, escalate_below=None
            )
        self.assertEqual(m_merc.call_count, 0)
        self.assertEqual(out["provider"], "local_heuristic")

    def test_local_crash_without_llm_fails_as_before(self):
        def boom(txt):
            raise ValueError("local blew up")

        out = self.orch.run_subtask("nlu", "hello", boom, use_llm=False)
        self.assertFalse(out["ok"])
        self.assertIn("local blew up", out["error"])

    def test_local_crash_with_llm_recovers(self):
        def boom(txt):
            raise ValueError("local blew up")

        with patch.object(self.orch, "_call_mercury", return_value="llm saved it"):
            out = self.orch.run_subtask("nlu", "hello", boom, use_llm=True)
        self.assertTrue(out["ok"])
        self.assertEqual(out["provider"], "mercury")

    def test_local_only_route_keeps_provider_label(self):
        # "classification" routes to local_heuristic only; use_llm=True must not
        # relabel the local answer as a fallback.
        out = self.orch.run_subtask("classification", "hello", _local(), use_llm=True)
        self.assertTrue(out["ok"])
        self.assertEqual(out["provider"], "local_heuristic")


if __name__ == "__main__":
    unittest.main()
