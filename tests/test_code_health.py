"""Code health gate — dead-code sweep (Run 13, roadmap #8).

Two guards, both fully offline (AST only, no imports executed):

1. pyflakes gate: every source file must be free of unused imports,
   unused names and undefined names. Skipped when pyflakes is not
   installed (e.g. X's Windows machine) — the AST guards below still run.
2. removed-names guard: the names deleted in the Run 13 dead-code sweep
   must stay gone. If a future change re-adds one, this fails on purpose —
   re-adding needs a caller, not a revival.
3. kept-names guard: two names the sweep investigated and DELIBERATELY
   kept must still exist — deleting either would silently destroy a
   capability, not dead code:
   - audio_engine.PcAudioEngine.play_audio_chunk: the ONLY enqueue path
     for the local-speaker output stream (the _out_callback drains
     _out_chunks and nothing else writes it). It is currently unwired —
     app.py's on_audio only broadcasts PCM to the web UI — so local
     speaker playback is a known gap for a future run to wire, not code
     to delete.
   - browser_provider.BrowserProvider.stop_dashboard: the ONLY stop path
     for the dashboard start_dashboard() launches (app.py:435).
"""
import ast
import io
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

REPO_ROOT = Path(__file__).resolve().parents[1]

# Files the gate covers: root launcher + src packages.
# tests/ are excluded (test helpers may legitimately hold unused names),
# web/ is TypeScript, __pycache__ is not source.
SOURCE_FILES = sorted(
    [p for p in REPO_ROOT.glob("*.py")]
    + [p for p in (REPO_ROOT / "src").rglob("*.py")]
)

# (name, file, kind) deleted in the Run 13 sweep — verified zero callers
# repo-wide (source + tests + web UI) before removal.
REMOVED_NAMES = [
    ("local_iso_timestamp", "src/intelligence/schema.py", "func"),
    ("assess_claim", "src/intelligence/reasoning_uncertainty.py", "method"),
    ("embed_text", "src/intelligence/orchestrator.py", "method"),
]

# Names deliberately kept (see module docstring) — must still exist.
KEPT_NAMES = [
    ("play_audio_chunk", "src/voice/audio_engine.py", "method"),
    ("stop_dashboard", "src/automation/browser_provider.py", "method"),
]


def _defined_names(path: Path):
    """All function/method names defined in one file (AST, no import)."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


class TestPyflakesClean(unittest.TestCase):
    def test_no_pyflakes_findings_in_source(self):
        try:
            from pyflakes.api import check
            from pyflakes.reporter import Reporter
        except ImportError:
            self.skipTest("pyflakes not installed")
        failures = []
        for path in SOURCE_FILES:
            out, err = io.StringIO(), io.StringIO()
            count = check(path.read_text(encoding="utf-8"), str(path), Reporter(out, err))
            if count:
                failures.append(f"{path.name}: {out.getvalue().strip()}")
        self.assertEqual(
            failures,
            [],
            "pyflakes findings (unused imports / undefined names):\n" + "\n".join(failures),
        )


class TestRemovedNamesStayGone(unittest.TestCase):
    def test_removed_dead_code_not_back(self):
        for name, rel, _kind in REMOVED_NAMES:
            path = REPO_ROOT / rel
            self.assertNotIn(
                name,
                _defined_names(path),
                f"{name} was removed as dead code in Run 13 ({rel}) — "
                "it must not come back without a caller",
            )

    def test_removed_names_not_referenced_anywhere(self):
        # Belt and braces: no source file may even mention the removed
        # names (e.g. as a string in a dispatch table) without a test
        # noticing — a re-add would have to touch this file first.
        for name, _rel, _kind in REMOVED_NAMES:
            for path in SOURCE_FILES:
                text = path.read_text(encoding="utf-8")
                self.assertNotIn(
                    name, text, f"{name} reappeared in {path.relative_to(REPO_ROOT)}"
                )


class TestKeptCapabilitiesStillExist(unittest.TestCase):
    def test_unwired_but_live_paths_kept(self):
        for name, rel, _kind in KEPT_NAMES:
            path = REPO_ROOT / rel
            self.assertIn(
                name,
                _defined_names(path),
                f"{name} in {rel} is the only path for its capability "
                "(see module docstring) — do not delete it as dead code",
            )


if __name__ == "__main__":
    unittest.main()
