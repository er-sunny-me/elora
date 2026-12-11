"""Skills v2: allowed-tools, resources, usage stats, validator,
installer, script runner, and pc_controller enforcement."""
import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("ROSE_DISABLE_CLICK_OVERLAY", "1")
os.environ.setdefault("ROSE_DISABLE_DESKTOP_HUD", "1")

from src.intelligence.skills import (
    SkillRegistry,
    install_skill,
    run_skill_script,
    save_skill_markdown,
    validate_skill_dir,
)


def _write_skill(root: Path, name: str, frontmatter_extra: str = "", body: str = "# Do the thing\n\nSteps.") -> Path:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Use when testing {name} workflows and triggers.\n"
        f"{frontmatter_extra}---\n\n{body}\n",
        encoding="utf-8",
    )
    return d


class TestFrontmatterV2(unittest.TestCase):
    def test_parses_allowed_tools_license_compatibility_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_skill(root, "demo-skill",
                         'allowed-tools: [browser_click, read_file]\nlicense: MIT\n'
                         'compatibility: Windows 11\nmetadata:\n  version: "2.1.0"\n')
            _write_skill(root, "string-tools", "allowed-tools: browser_open, browser_snapshot read_file\n")
            reg = SkillRegistry(dirs=[tmp]).discover()
            demo = reg.get("demo-skill")
            self.assertEqual(demo.allowed_tools, ["browser_click", "read_file"])
            self.assertEqual(demo.license, "MIT")
            self.assertEqual(demo.compatibility, "Windows 11")
            self.assertEqual(demo.version, "2.1.0")
            self.assertEqual(reg.get("string-tools").allowed_tools,
                             ["browser_open", "browser_snapshot", "read_file"])
            summary = demo.summary()
            self.assertEqual(summary["allowedTools"], ["browser_click", "read_file"])
            self.assertEqual(summary["version"], "2.1.0")

    def test_resources_listed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d = _write_skill(root, "res-skill")
            (d / "scripts").mkdir()
            (d / "scripts" / "check.py").write_text("print('hi')\n")
            (d / "references").mkdir()
            (d / "references" / "guide.md").write_text("guide\n")
            reg = SkillRegistry(dirs=[tmp]).discover()
            res = reg.get("res-skill").resources()
            self.assertEqual(res["scripts"], ["scripts/check.py"])
            self.assertEqual(res["references"], ["references/guide.md"])
            self.assertEqual(res["assets"], [])

    def test_save_skill_markdown_roundtrips_v2_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            save_skill_markdown(tmp, "saved-skill", "Use when saving skills in tests.",
                                "# Body\n\nSteps.", allowed_tools=["read_file"],
                                license="MIT", compatibility="Windows", version="1.0.0")
            reg = SkillRegistry(dirs=[tmp]).discover()
            sk = reg.get("saved-skill")
            self.assertEqual(sk.allowed_tools, ["read_file"])
            self.assertEqual((sk.license, sk.compatibility, sk.version), ("MIT", "Windows", "1.0.0"))


class TestUsageStats(unittest.TestCase):
    def test_persists_and_tiebreaks_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_skill(root, "alpha-flow")
            _write_skill(root, "beta-flow")
            # Make descriptions identical so lexical scores tie.
            for name in ("alpha-flow", "beta-flow"):
                p = root / name / "SKILL.md"
                text = p.read_text().replace(f"testing {name} workflows", "testing shared workflows")
                p.write_text(text)
            stats = str(root / "usage.json")
            reg = SkillRegistry(dirs=[tmp], stats_path=stats).discover()
            for _ in range(4):
                reg.record_activation("beta-flow")
                reg.record_outcome("beta-flow", True)
            hits = reg.match("testing shared workflows triggers")
            self.assertEqual(hits[0][0].name, "beta-flow")
            usage = {s["name"]: s["usage"] for s in reg.list()}
            self.assertEqual(usage["beta-flow"]["activations"], 4)
            self.assertEqual(usage["beta-flow"]["successRate"], 1.0)
            # Persisted across registry instances.
            reg2 = SkillRegistry(dirs=[tmp], stats_path=stats).discover()
            self.assertEqual(reg2.usage_store.usage("beta-flow")["successes"], 4)


class TestValidatorAndInstall(unittest.TestCase):
    def test_validator_catches_name_mismatch_and_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d = _write_skill(root, "real-name")
            (d / "SKILL.md").write_text(
                "---\nname: other-name\ndescription: Use when testing validation errors.\n---\n\n# Body\n")
            (d / ".env").write_text("SECRET=1\n")
            report = validate_skill_dir(str(d))
            self.assertFalse(report["ok"])
            joined = " ".join(report["errors"])
            self.assertIn("must match its folder name", joined)
            self.assertIn("secret-like", joined)

    def test_install_from_local_folder_and_zip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = _write_skill(root / "src", "install-me")
            (src / "references").mkdir()
            (src / "references" / "r.md").write_text("ref\n")
            target = root / "installed"
            res = install_skill(str(src), str(target))
            self.assertTrue(res["ok"], res)
            self.assertTrue((target / "install-me" / "references" / "r.md").is_file())
            # Second install without overwrite refuses.
            self.assertFalse(install_skill(str(src), str(target))["ok"])
            self.assertTrue(install_skill(str(src), str(target), overwrite=True)["ok"])
            # Zip source.
            zip_path = root / "skill.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.write(src / "SKILL.md", "install-me/SKILL.md")
            res2 = install_skill(str(zip_path), str(root / "installed2"))
            self.assertTrue(res2["ok"], res2)

    def test_install_rejects_zip_slip_and_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            evil = root / "evil.zip"
            with zipfile.ZipFile(evil, "w") as zf:
                zf.writestr("../escape/SKILL.md", "---\nname: escape\ndescription: x y z\n---\n\n# B\n")
            res = install_skill(str(evil), str(root / "t"))
            self.assertFalse(res["ok"])
            self.assertFalse((root / "escape").exists())

    def test_install_from_github_url_with_fake_fetcher(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("repo-main/skills/gh-skill/SKILL.md",
                            "---\nname: gh-skill\ndescription: Use when testing GitHub skill installs.\n---\n\n# Body\n")
            seen = []

            def fetcher(url):
                seen.append(url)
                return buf.getvalue()

            res = install_skill("https://github.com/someone/repo/tree/main/skills/gh-skill",
                                str(root / "t"), fetcher=fetcher)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["installed"], "gh-skill")
            self.assertIn("codeload.github.com/someone/repo", seen[0])


class TestScriptRunner(unittest.TestCase):
    def _registry_with_script(self, root: Path):
        d = _write_skill(root, "script-skill")
        (d / "scripts").mkdir()
        (d / "scripts" / "hello.py").write_text(
            "import sys\nprint('hello ' + (sys.argv[1] if len(sys.argv) > 1 else 'world'))\n")
        (d / "outside.py").write_text("print('nope')\n")
        return SkillRegistry(dirs=[str(root)]).discover()

    def test_runs_script_inside_scripts_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = self._registry_with_script(Path(tmp))
            res = run_skill_script(reg.get("script-skill"), "scripts/hello.py", ["rose"])
            self.assertTrue(res["ok"], res)
            self.assertIn("hello rose", res["stdout"])

    def test_rejects_traversal_and_outside_scripts(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = self._registry_with_script(Path(tmp))
            sk = reg.get("script-skill")
            self.assertFalse(run_skill_script(sk, "../outside.py")["ok"])
            self.assertFalse(run_skill_script(sk, "scripts/../../outside.py")["ok"])
            self.assertFalse(run_skill_script(sk, "scripts/missing.py")["ok"])


class TestControllerEnforcement(unittest.TestCase):
    def _controller(self, tmp: str):
        from src.automation.pc_controller import PcController

        root = Path(tmp)
        _write_skill(root, "scoped-skill", "allowed-tools: [get_system_status]\n")
        reg = SkillRegistry(dirs=[tmp], stats_path=str(root / "u.json")).discover()
        ctrl = PcController(lambda: False, lambda _: None, approval_level=lambda: "balanced")
        ctrl.intelligence = type("I", (), {"skills": reg})()
        return ctrl, reg

    def test_allowed_tool_runs_outside_tool_needs_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctrl, reg = self._controller(tmp)
            res = ctrl.execute("use_skill", {"slug": "scoped-skill"})
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["allowedTools"], ["get_system_status"])
            # Outside scope + approval declined => blocked, honest error.
            with patch.object(ctrl.approval, "ask", return_value="declined") as ask:
                blocked = ctrl.execute("browser_click", {"target": "Save"})
            self.assertTrue(ask.called)
            self.assertFalse(blocked["ok"])
            self.assertTrue(blocked["doNotClaimDone"])
            self.assertEqual(blocked["skillScope"], "scoped-skill")
            # Outside scope + approval granted => runs (mock inner).
            with patch.object(ctrl.approval, "ask", return_value="approved"), \
                 patch.object(ctrl, "_execute_inner", return_value={"ok": True}) as inner:
                allowed = ctrl.execute("browser_click", {"target": "Save"})
            self.assertTrue(allowed["ok"])
            self.assertTrue(inner.called)
            # Usage recorded: activation + one success outcome.
            usage = reg.usage_store.usage("scoped-skill")
            self.assertEqual(usage["activations"], 1)
            self.assertEqual(usage["successes"], 1)

    def test_unrestricted_skill_and_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_skill(root, "free-skill")
            reg = SkillRegistry(dirs=[tmp]).discover()
            from src.automation.pc_controller import PcController

            ctrl = PcController(lambda: False, lambda _: None, approval_level=lambda: "balanced")
            ctrl.intelligence = type("I", (), {"skills": reg})()
            self.assertTrue(ctrl.execute("use_skill", {"slug": "free-skill"})["ok"])
            self.assertIsNone(ctrl._active_skill_allowed)
            ctrl.reset_active_skills()
            self.assertIsNone(ctrl._active_skill_name)

    def test_manage_skills_install_action(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = _write_skill(root / "src", "tool-installed")
            ws = root / "ws-skills"
            ws.mkdir()
            from src.automation.pc_controller import PcController

            ctrl = PcController(lambda: False, lambda _: None, approval_level=lambda: "full_access")
            reg = SkillRegistry(dirs=[str(ws)]).discover()
            ctrl.intelligence = type("I", (), {"skills": reg})()
            with patch("src.automation.pc_controller.get_workspace_paths",
                       return_value={"skills_dir": str(ws)}):
                res = ctrl.execute("manage_skills", {"action": "install", "source": str(src)})
            self.assertTrue(res["ok"], res)
            self.assertTrue(res["verified"])


class TestBundledSkillsV2(unittest.TestCase):
    def test_new_bundled_skills_load_and_validate(self):
        repo_skills = Path(__file__).resolve().parents[1] / "skills"
        reg = SkillRegistry(dirs=[str(repo_skills)]).discover()
        for name in ("youtube-studio-upload", "github-workflow", "windows-troubleshoot"):
            sk = reg.get(name)
            self.assertIsNotNone(sk, f"{name} missing; errors={reg.errors}")
            self.assertTrue(sk.allowed_tools, name)
            self.assertTrue(validate_skill_dir(sk.skill_dir)["ok"], name)
            self.assertTrue(sk.resources()["references"], name)


if __name__ == "__main__":
    unittest.main()
