"""Phase C browser targeting: accuracy harness + wiring checks."""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class TestClickAccuracyHarness(unittest.TestCase):
    def test_harness_accuracy_at_least_90_percent(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        proc = subprocess.run(
            [node, str(ROOT / "tests" / "fixtures" / "click_accuracy_harness.js")],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertGreaterEqual(report["total"], 20)
        self.assertGreaterEqual(
            report["accuracy"], 0.90,
            f"click accuracy {report['accuracy']:.1%} below 90%: {report['failures']}",
        )
        # The new resolver must beat the old first-match baseline.
        self.assertGreater(report["accuracy"], report["baselineAccuracy"])

    def test_extension_js_syntax(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        for name in ("background.js", "targeting.js", "content_overlay.js"):
            proc = subprocess.run(
                [node, "--check", str(ROOT / "chrome-extension" / name)],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(proc.returncode, 0, f"{name}: {proc.stderr}")


class TestTargetingWiring(unittest.TestCase):
    def test_background_has_ambiguity_stale_and_drag(self):
        src = (ROOT / "chrome-extension" / "background.js").read_text(encoding="utf-8")
        for token in ('case "drag"', "ambiguous", "staleRef", "injectTargeting",
                      "retriedWithNextCandidate", "changeSignals"):
            self.assertIn(token, src)

    def test_targeting_engine_features(self):
        src = (ROOT / "chrome-extension" / "targeting.js").read_text(encoding="utf-8")
        for token in ("resolveTarget", "scoreCandidate", "fingerprint",
                      "shadowRoot", "contentDocument", "dragElement",
                      "pointermove", "verifyChange"):
            self.assertIn(token, src)

    def test_controller_declares_browser_drag(self):
        from src.automation.pc_controller import PC_TOOL_DECLARATIONS
        names = [d["name"] for d in PC_TOOL_DECLARATIONS]
        self.assertIn("browser_drag", names)

    def test_bridge_drag_command(self):
        from src.automation.extension_bridge import ChromeExtensionBridge
        bridge = ChromeExtensionBridge.__new__(ChromeExtensionBridge)
        seen = {}

        def fake_command(command, args, timeout=20):
            seen["command"] = command
            seen["args"] = args
            return {"ok": True}

        bridge._command = fake_command
        res = bridge.drag("@e3", to_target="@e7", dx=10, dy=-5, tab_id=42)
        self.assertTrue(res["ok"])
        self.assertEqual(seen["command"], "drag")
        self.assertEqual(seen["args"]["toTarget"], "@e7")
        self.assertEqual(seen["args"]["tabId"], 42)

    def test_slider_drag_harness(self):
        # Native range thumbs ignore synthetic pointer events; the harness
        # proves dragElement moves the value via native setter + input/change.
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        proc = subprocess.run(
            [node, str(ROOT / "tests" / "fixtures" / "slider_drag_harness.js")],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(report["passed"], report["total"], report["cases"])

    def test_bridge_drag_passes_slider_value(self):
        from src.automation.extension_bridge import ChromeExtensionBridge
        bridge = ChromeExtensionBridge.__new__(ChromeExtensionBridge)
        seen = {}
        bridge._command = lambda command, args, timeout=20: seen.update(args=args) or {"ok": True}
        bridge.drag("@e3", value=3.5)
        self.assertEqual(seen["args"]["value"], 3.5)

    def test_provider_drag_is_honest_without_extension(self):
        from src.automation.browser_provider import BrowserProvider
        provider = BrowserProvider.__new__(BrowserProvider)
        res = provider.drag("@e1", dx=100)
        self.assertFalse(res["ok"])
        self.assertTrue(res["doNotClaimDone"])
        self.assertIn("extension", res["error"])


if __name__ == "__main__":
    unittest.main()
