"""Agent skills — the OpenClaw / OpenHands SKILL.md system in Rose
(Run 70, NEW MANDATE #1).

Tests the registry end to end: frontmatter parsing, discovery + precedence,
gating, matching (calibration battery pinned from the probe), reading, and
the planner/engine wiring. All offline — no network, no model.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.intelligence.goal_decomposer import GoalDecomposer  # noqa: E402
from src.intelligence.planner import TaskPlanner  # noqa: E402
from src.intelligence.skills import (  # noqa: E402
    SkillRegistry,
    _MATCH_THRESHOLD,
    parse_frontmatter,
)


def _write_skill(root, dirname, content):
    d = Path(root) / dirname
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(content, encoding="utf-8")
    return d


_BASIC = """---
name: research-topic
description: Use when the user asks to research a topic.
---

# Research

Do the research.
"""

_FOLDED = """---
name: folded-skill
description: >
  Use when the user asks to do a folded
  multi-line thing.
---

Body here.
"""

_LITERAL = """---
name: literal-skill
description: |
  Line one.
  Line two.
---

Body here.
"""

_NESTED = """---
name: gated-skill
description: Needs a binary and an env var.
metadata:
  openclaw:
    requires:
      bins: ["python3"]
      env: ["SKILLS_TEST_ENV_PRESENT"]
    os: ["linux", "win32"]
---

Body here.
"""

_INLINE_JSON = """---
name: json-skill
description: Metadata as inline JSON.
metadata: {"openclaw": {"requires": {"bins": ["python3"]}, "always": true}}
---

Body here.
"""


_BLOCK_LISTS = """---
name: block-skill
description: Block lists in frontmatter.
metadata:
  openclaw:
    requires:
      bins:
        - python3
        - git
    install:
      - kind: go
        module: github.com/example/tool/cmd/tool@latest
        bins:
          - tool
tags:
  - research
  - "quoted: value"
---

Body here.
"""

# The real OpenClaw shape (local clone: .agents/skills/discrawl/SKILL.md,
# MIT-licensed) — block-list `bins` + block-list `install` of mappings.
_DISCRAWL_STYLE = """---
name: discrawl
description: "Discord archive: search, sync freshness, DMs, summaries."
metadata:
  openclaw:
    homepage: https://github.com/openclaw/discrawl
    requires:
      bins:
        - discrawl
    install:
      - kind: go
        module: github.com/openclaw/discrawl/cmd/discrawl@latest
        bins:
          - discrawl
---

# Discrawl
"""


class TestFrontmatter(unittest.TestCase):
    def test_plain_name_and_description(self):
        fm, body = parse_frontmatter(_BASIC)
        self.assertEqual(fm["name"], "research-topic")
        self.assertEqual(fm["description"], "Use when the user asks to research a topic.")
        self.assertIn("Do the research.", body)

    def test_folded_block_scalar_joins_with_spaces(self):
        fm, _ = parse_frontmatter(_FOLDED)
        self.assertEqual(
            fm["description"], "Use when the user asks to do a folded multi-line thing."
        )

    def test_literal_block_scalar_keeps_newlines(self):
        fm, _ = parse_frontmatter(_LITERAL)
        self.assertEqual(fm["description"], "Line one.\nLine two.")

    def test_nested_metadata_mapping(self):
        fm, _ = parse_frontmatter(_NESTED)
        openclaw = fm["metadata"]["openclaw"]
        self.assertEqual(openclaw["requires"]["bins"], ["python3"])
        self.assertEqual(openclaw["requires"]["env"], ["SKILLS_TEST_ENV_PRESENT"])
        self.assertEqual(openclaw["os"], ["linux", "win32"])

    def test_inline_json_metadata(self):
        fm, _ = parse_frontmatter(_INLINE_JSON)
        self.assertEqual(fm["metadata"]["openclaw"]["requires"]["bins"], ["python3"])
        self.assertIs(fm["metadata"]["openclaw"]["always"], True)

    def test_booleans_and_flow_lists(self):
        fm, _ = parse_frontmatter(
            "---\nname: x\nuser-invocable: false\ndescription: d\nos: [\"linux\"]\n---\nB\n"
        )
        self.assertIs(fm["user-invocable"], False)
        self.assertEqual(fm["os"], ["linux"])

    def test_block_sequence_of_scalars(self):
        fm, _ = parse_frontmatter(_BLOCK_LISTS)
        self.assertEqual(fm["metadata"]["openclaw"]["requires"]["bins"], ["python3", "git"])
        # A sibling key after the sequence still parses.
        self.assertEqual(fm["tags"], ["research", "quoted: value"])

    def test_block_sequence_of_mappings(self):
        fm, _ = parse_frontmatter(_BLOCK_LISTS)
        install = fm["metadata"]["openclaw"]["install"]
        self.assertEqual(len(install), 1)
        self.assertEqual(install[0]["kind"], "go")
        self.assertEqual(install[0]["module"], "github.com/example/tool/cmd/tool@latest")
        # A nested block list inside a mapping item parses too.
        self.assertEqual(install[0]["bins"], ["tool"])

    def test_discrawl_style_frontmatter(self):
        # The shape OpenClaw's own bundled skills actually ship in.
        fm, body = parse_frontmatter(_DISCRAWL_STYLE)
        openclaw = fm["metadata"]["openclaw"]
        self.assertEqual(openclaw["homepage"], "https://github.com/openclaw/discrawl")
        self.assertEqual(openclaw["requires"]["bins"], ["discrawl"])
        self.assertEqual(openclaw["install"][0]["kind"], "go")
        self.assertEqual(openclaw["install"][0]["bins"], ["discrawl"])
        self.assertTrue(body.startswith("# Discrawl"))

    def test_block_sequence_same_indent_as_key(self):
        # YAML allows the sequence at the key's own indent.
        fm, _ = parse_frontmatter(
            "---\nname: x\ndescription: d\nevents:\n- session:start\n- message:replied\n---\nB\n"
        )
        self.assertEqual(fm["events"], ["session:start", "message:replied"])

    def test_block_sequence_scalar_items(self):
        fm, _ = parse_frontmatter(
            "---\nname: x\ndescription: d\ntags:\n  - plain\n  - 'quoted: colon'\n  - [a, b]\n  - http://example.com/x\n  -\n---\nB\n"
        )
        # A colon without a following space is a plain scalar, not a key.
        self.assertEqual(fm["tags"], ["plain", "quoted: colon", ["a", "b"],
                                       "http://example.com/x", ""])

    def test_block_sequence_bare_dash_mapping_item(self):
        fm, _ = parse_frontmatter(
            "---\nname: x\ndescription: d\ninstall:\n  -\n    kind: go\n    module: example/tool\n---\nB\n"
        )
        self.assertEqual(fm["install"], [{"kind": "go", "module": "example/tool"}])

    def test_nested_block_sequence_refused(self):
        with self.assertRaises(ValueError):
            parse_frontmatter(
                "---\nname: x\ndescription: d\ntags:\n  - - nested\n---\nB\n"
            )

    def test_sequence_item_with_deeper_stray_line_raises(self):
        with self.assertRaises(ValueError):
            parse_frontmatter(
                "---\nname: x\ndescription: d\ntags:\n  - git\n    not: a key\n---\nB\n"
            )

    def test_missing_opening_fence(self):
        with self.assertRaises(ValueError):
            parse_frontmatter("name: x\ndescription: d\n")

    def test_unclosed_fence(self):
        with self.assertRaises(ValueError):
            parse_frontmatter("---\nname: x\ndescription: d\n")

    def test_bad_line_raises(self):
        with self.assertRaises(ValueError):
            parse_frontmatter("---\nname: x\nnot a mapping line\ndescription: d\n---\nB\n")

    def test_duplicate_key_raises(self):
        with self.assertRaises(ValueError):
            parse_frontmatter("---\nname: x\nname: y\ndescription: d\n---\nB\n")

    def test_no_frontmatter_body_kept_whole(self):
        _, body = parse_frontmatter(_BASIC)
        self.assertTrue(body.startswith("# Research"))


class TestDiscovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _reg(self, *dirs):
        reg = SkillRegistry(dirs=list(dirs) if dirs else [str(self.root)])
        reg.discover()
        return reg

    def test_bundled_skills_load(self):
        reg = SkillRegistry()
        reg.discover()
        names = sorted(reg.skills)
        self.assertEqual(
            names,
            [
                "browser-automation",
                "compare-two-things",
                "github-workflow",
                "organise-folder",
                "pc-agents-orchestration",
                "research-topic",
                "vault-memory-cron",
                "windows-desktop-control",
                "windows-troubleshoot",
                "youtube-studio-upload",
            ],
        )
        for skill in reg.skills.values():
            self.assertEqual(skill.source, "bundled")
            self.assertTrue(skill.eligible)
        self.assertEqual(reg.errors, {})

    def test_grouped_layout_found_by_frontmatter_name(self):
        _write_skill(self.root, "personal/research", _BASIC)
        reg = self._reg()
        self.assertIn("research-topic", reg.skills)
        self.assertEqual(reg.skills["research-topic"].skill_dir, str(self.root / "personal" / "research"))

    def test_name_falls_back_to_directory_name(self):
        _write_skill(self.root, "my-skill", "---\ndescription: No name here.\n---\nBody.\n")
        reg = self._reg()
        self.assertIn("my-skill", reg.skills)

    def test_invalid_files_skipped_and_reported(self):
        _write_skill(
            self.root, "good-one", "---\nname: good-one\ndescription: A good skill.\n---\nGood.\n"
        )
        _write_skill(self.root, "no-desc", "---\nname: no-desc\n---\nBody.\n")
        _write_skill(self.root, "bad-name", "---\nname: Bad Name!\ndescription: d\n---\nB\n")
        _write_skill(self.root, "bad-fm", "no frontmatter at all\n")
        _write_skill(self.root, "empty-desc", "---\nname: empty-desc\ndescription: '   '\n---\nB\n")
        reg = self._reg()
        self.assertEqual(sorted(reg.skills), ["good-one"])
        self.assertIn("no-desc", reg.errors)
        self.assertIn("bad-name", reg.errors)
        self.assertIn("bad-fm", reg.errors)
        self.assertIn("empty-desc", reg.errors)

    def test_non_utf8_and_oversize_skipped(self):
        d = self.root / "binary-skill"
        d.mkdir()
        (d / "SKILL.md").write_bytes(b"---\nname: binary-skill\n\xff\xfe\n")
        big = self.root / "big-skill"
        big.mkdir()
        (big / "SKILL.md").write_bytes(b"x" * (256 * 1024 + 1))
        reg = self._reg()
        self.assertNotIn("binary-skill", reg.skills)
        self.assertNotIn("big-skill", reg.skills)
        self.assertIn("binary-skill", reg.errors)
        self.assertIn("big-skill", reg.errors)

    def test_hidden_dirs_and_node_modules_skipped(self):
        _write_skill(self.root, ".hidden/secret-skill", _BASIC)
        _write_skill(self.root, "node_modules/nm-skill", _BASIC)
        reg = self._reg()
        self.assertNotIn("research-topic", reg.skills)
        self.assertEqual(reg.skills, {})

    def test_deep_skill_beyond_six_levels_not_found(self):
        deep = self.root
        for part in ["a", "b", "c", "d", "e", "f", "g"]:
            deep = deep / part
        deep.mkdir(parents=True)
        (deep / "SKILL.md").write_text(_BASIC, encoding="utf-8")
        reg = self._reg()
        self.assertNotIn("research-topic", reg.skills)

    def test_first_root_wins_on_name_collision(self):
        first = self.root / "first"
        second = self.root / "second"
        _write_skill(first, "dup", "---\nname: dup\ndescription: First copy.\n---\nFirst.\n")
        _write_skill(second, "dup", "---\nname: dup\ndescription: Second copy.\n---\nSecond.\n")
        reg = self._reg(str(first), str(second))
        self.assertEqual(reg.skills["dup"].body.strip(), "First.")
        self.assertEqual(len(reg.collisions), 1)
        self.assertEqual(reg.collisions[0][0], "dup")

    def test_missing_dir_recorded_not_an_error(self):
        reg = self._reg(str(self.root / "does-not-exist"))
        self.assertEqual(reg.skills, {})
        self.assertEqual(reg.missing_dirs, [str(self.root / "does-not-exist")])
        self.assertEqual(reg.errors, {})

    def test_refresh_picks_up_changes(self):
        d = _write_skill(self.root, "flex", "---\nname: flex\ndescription: v1.\n---\nOne.\n")
        reg = self._reg()
        self.assertEqual(reg.skills["flex"].description, "v1.")
        (d / "SKILL.md").write_text("---\nname: flex\ndescription: v2.\n---\nTwo.\n", encoding="utf-8")
        reg.refresh()
        self.assertEqual(reg.skills["flex"].description, "v2.")


class TestGating(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("SKILLS_TEST_ENV_PRESENT", None)

    def _reg_with(self, content):
        _write_skill(self.root, "gated", content)
        reg = SkillRegistry(dirs=[str(self.root)])
        reg.discover()
        self.assertEqual(len(reg.skills), 1)
        return next(iter(reg.skills.values()))

    def test_os_filter_makes_skill_ineligible_but_listed(self):
        skill = self._reg_with(
            "---\nname: gated-skill\ndescription: d\nmetadata:\n  openclaw:\n    os: [\"darwin\"]\n---\nB\n"
        )
        self.assertIsNotNone(skill)
        self.assertFalse(skill.eligible)
        self.assertIn("linux", skill.ineligible_reason)
        reg = SkillRegistry(dirs=[str(self.root)])
        reg.discover()
        self.assertIn("gated-skill", [s["name"] for s in reg.list()])
        self.assertEqual(reg.match("gated-skill"), [])

    def test_macos_alias_accepted(self):
        skill = self._reg_with(
            "---\nname: gated-skill\ndescription: d\nmetadata:\n  openclaw:\n    os: [\"macos\"]\n---\nB\n"
        )
        self.assertFalse(skill.eligible)

    def test_missing_binary_gates(self):
        skill = self._reg_with(
            "---\nname: gated-skill\ndescription: d\nmetadata:\n  openclaw:\n    requires:\n      bins: [\"definitely-not-a-real-binary-xyz\"]\n---\nB\n"
        )
        self.assertFalse(skill.eligible)
        self.assertIn("not on PATH", skill.ineligible_reason)

    def test_block_list_requires_bins_gates(self):
        skill = self._reg_with(
            "---\nname: gated-skill\ndescription: d\nmetadata:\n  openclaw:\n"
            "    requires:\n      bins:\n        - definitely-not-a-real-binary-xyz\n---\nB\n"
        )
        self.assertFalse(skill.eligible)
        self.assertIn("not on PATH", skill.ineligible_reason)

    def test_block_list_requires_bins_present_passes(self):
        skill = self._reg_with(_BLOCK_LISTS)
        # python3 + git are on PATH here; the block list is read, not ignored.
        self.assertTrue(skill.eligible)
        self.assertEqual(skill.ineligible_reason, "")

    def test_present_binary_and_env_pass(self):
        os.environ["SKILLS_TEST_ENV_PRESENT"] = "1"
        skill = self._reg_with(_NESTED)
        self.assertTrue(skill.eligible)
        self.assertEqual(skill.ineligible_reason, "")

    def test_missing_env_gates(self):
        skill = self._reg_with(_NESTED)
        self.assertFalse(skill.eligible)
        self.assertIn("SKILLS_TEST_ENV_PRESENT", skill.ineligible_reason)

    def test_always_bypasses_requires_not_os(self):
        skill = self._reg_with(_INLINE_JSON)
        self.assertTrue(skill.eligible)
        skill = self._reg_with(
            "---\nname: gated-skill\ndescription: d\nmetadata:\n  openclaw:\n    always: true\n    os: [\"darwin\"]\n---\nB\n"
        )
        self.assertFalse(skill.eligible)


class TestMatching(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reg = SkillRegistry()
        cls.reg.discover()

    def test_exact_name_ranks_first_at_full_score(self):
        hits = self.reg.match("use the research-topic skill please")
        self.assertEqual(hits[0][0].name, "research-topic")
        self.assertEqual(hits[0][1], 1.0)

    def test_calibration_battery(self):
        cases = [
            ("research quantum computing breakthroughs", "research-topic", 0.5),
            ("find out about black holes", "research-topic", 0.25),
            ("learn how photosynthesis works", "research-topic", 0.3),
            ("tell me about the Roman empire", "research-topic", 0.15),
            ("compare Gemini and Claude", "compare-two-things", 0.6),
            ("compare VS Code with Cursor", "compare-two-things", 0.5),
            ("which is better, Python or JavaScript?", "compare-two-things", 0.25),
            ("organize the Downloads folder", "organise-folder", 0.9),
            ("clean up my notes folder", "organise-folder", 0.8),
            ("tidy up the desktop", "organise-folder", 0.3),
        ]
        for goal, want, floor in cases:
            with self.subTest(goal=goal):
                best = self.reg.best_match(goal)
                self.assertIsNotNone(best, goal)
                self.assertEqual(best[0].name, want)
                self.assertGreaterEqual(best[1], floor)

    def test_unrelated_goals_match_nothing(self):
        for goal in [
            "write a summary of the meeting notes",
            "summarise this document",
            "write a birthday note for mum",
            "download the report pdf",
            "what is the weather today",
            "play some music",
            "open Chrome",
        ]:
            with self.subTest(goal=goal):
                self.assertEqual(self.reg.match(goal), [])

    def test_threshold_is_the_calibrated_bar(self):
        # The thinnest true match in the battery ("tell me about ...")
        # scores 0.167; the bar sits just below it.
        self.assertLess(_MATCH_THRESHOLD, 0.167)
        self.assertGreaterEqual(_MATCH_THRESHOLD, 0.10)

    def test_documented_false_positives(self):
        # A keyword matcher cannot tell a comparison from a verb with
        # another object ("compare notes with my friend") or "find" as in
        # locate ("find my keys"). Both are pinned, not hidden: the
        # planner's own template reads the compare goal the same way.
        self.assertEqual(self.reg.best_match("compare notes with my friend")[0].name, "compare-two-things")
        self.assertEqual(self.reg.best_match("find my keys")[0].name, "research-topic")

    def test_empty_and_non_string_goals_match_nothing(self):
        self.assertEqual(self.reg.match(""), [])
        self.assertEqual(self.reg.match("   "), [])
        self.assertEqual(self.reg.match(None), [])
        self.assertEqual(self.reg.match(123), [])

    def test_disable_model_invocation_excluded_but_readable(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write_skill(
                tmp,
                "quiet-skill",
                "---\nname: quiet-skill\ndescription: Research quiet things.\ndisable-model-invocation: true\n---\nQuiet body.\n",
            )
            reg = SkillRegistry(dirs=[tmp])
            reg.discover()
            self.assertEqual(reg.match("research quiet things"), [])
            self.assertIn("quiet-skill", [s["name"] for s in reg.list()])
            self.assertEqual(reg.read("quiet-skill"), "Quiet body.")

    def test_match_limit_and_deterministic_order(self):
        hits = self.reg.match("research the best way to organise my desk", limit=2)
        self.assertEqual([s.name for s, _ in hits], ["organise-folder", "research-topic"])
        self.assertEqual(hits[0][1], hits[1][1])


class TestReading(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.dir = _write_skill(
            self.root,
            "reader",
            "---\nname: reader\ndescription: Reads things.\n---\nBase is {baseDir}.\n",
        )
        (self.dir / "references").mkdir()
        (self.dir / "references" / "guide.md").write_text("Guide text.\n", encoding="utf-8")
        self.reg = SkillRegistry(dirs=[str(self.root)])
        self.reg.discover()

    def tearDown(self):
        self.tmp.cleanup()

    def test_read_resolves_base_dir(self):
        body = self.reg.read("reader")
        self.assertIn(str(self.dir), body)
        self.assertNotIn("{baseDir}", body)

    def test_read_unknown_raises(self):
        with self.assertRaises(KeyError):
            self.reg.read("nope")

    def test_read_reference_ok(self):
        self.assertEqual(self.reg.read_reference("reader", "references/guide.md"), "Guide text.\n")

    def test_read_reference_rejects_traversal(self):
        for bad in ["../SKILL.md", "../../etc/passwd", "/etc/passwd", "references/../../secret"]:
            with self.subTest(path=bad):
                with self.assertRaises(ValueError):
                    self.reg.read_reference("reader", bad)

    def test_read_reference_missing_raises(self):
        with self.assertRaises(FileNotFoundError):
            self.reg.read_reference("reader", "references/nope.md")

    def test_list_summaries_sorted_and_capped(self):
        summaries = self.reg.list()
        self.assertEqual([s["name"] for s in summaries], ["reader"])
        self.assertTrue(summaries[0]["eligible"])
        self.assertEqual(summaries[0]["source"], str(self.root))

    def test_stats(self):
        stats = self.reg.get_stats()
        self.assertEqual(stats["skills"], 1)
        self.assertEqual(stats["eligible"], 1)
        self.assertEqual(stats["errors"], 0)


class _StubOrchestrator:
    """Records the prompt; answers the LLM decomposition with canned steps."""

    def __init__(self, steps=None):
        self.prompts = []
        self.steps = steps or [
            {"name": "gather_sources", "input": "x", "capability": "context_analysis", "required": True},
            {"name": "extract_facts", "input": "x", "capability": "context_analysis", "required": True},
        ]

    def run_subtask(self, capability, prompt, local_fn, **kwargs):
        self.prompts.append(prompt)
        import json as _json

        return {
            "ok": True,
            "provider": "gemini",
            "result": {"text": _json.dumps(self.steps), "confidence": 0.8},
        }


class TestDecomposerWiring(unittest.TestCase):
    def test_template_goal_records_skill(self):
        dec = GoalDecomposer(_StubOrchestrator(), skills=SkillRegistry())
        out = dec.decompose("research quantum computing breakthroughs")
        self.assertEqual(out["source"], "template")
        self.assertEqual(out["skill"]["name"], "research-topic")
        self.assertGreaterEqual(out["skill"]["score"], 0.5)

    def test_unrelated_goal_records_no_skill(self):
        dec = GoalDecomposer(_StubOrchestrator(), skills=SkillRegistry())
        out = dec.decompose("write a birthday note for mum")
        self.assertIsNone(out["skill"])

    def test_no_registry_means_no_skill_key_value(self):
        dec = GoalDecomposer(_StubOrchestrator())
        out = dec.decompose("research quantum computing breakthroughs")
        self.assertIsNone(out["skill"])

    def test_llm_path_gets_skill_body_in_prompt(self):
        # "learn how ..." matches no template (the research template needs
        # "learn about"), but matches the research skill on two words.
        dec = GoalDecomposer(_StubOrchestrator(), skills=SkillRegistry())
        out = dec.decompose("learn how photosynthesis works in depth")
        self.assertEqual(out["source"], "llm")
        self.assertEqual(out["skill"]["name"], "research-topic")
        prompt = dec.orchestrator.prompts[-1]
        self.assertIn("research-topic", prompt)
        self.assertIn("Gather sources first", prompt)

    def test_raising_registry_never_breaks_decomposition(self):
        class Boom:
            def best_match(self, goal):
                raise RuntimeError("boom")

        dec = GoalDecomposer(_StubOrchestrator(), skills=Boom())
        out = dec.decompose("research quantum computing breakthroughs")
        self.assertTrue(out["ok"])
        self.assertIsNone(out["skill"])

    def test_skill_matched_stat_counts(self):
        dec = GoalDecomposer(_StubOrchestrator(), skills=SkillRegistry())
        dec.decompose("research quantum computing breakthroughs")
        dec.decompose("write a birthday note for mum")
        self.assertEqual(dec.get_stats()["skillMatched"], 1)


class TestPlannerWiring(unittest.TestCase):
    def test_plan_report_carries_skill_beside_decomposition(self):
        stub = _StubOrchestrator()

        def _handler(text):
            return {"ok": True}

        planner = TaskPlanner(stub, skills=SkillRegistry())
        report = planner.plan_goal("research quantum computing", default_handler=lambda n, t: {"ok": True})
        self.assertEqual(report["status"], "completed")
        # The decomposition dict's shape is pinned by older tests.
        self.assertEqual(report["decomposition"], {"source": "template", "confidence": 0.85})
        self.assertEqual(report["skill"]["name"], "research-topic")

    def test_plan_without_skill_reports_none(self):
        stub = _StubOrchestrator()
        planner = TaskPlanner(stub, skills=SkillRegistry())
        report = planner.plan_goal("write a birthday note for mum", default_handler=lambda n, t: {"ok": True})
        self.assertIsNone(report["skill"])


class TestEngineWiring(unittest.TestCase):
    def test_engine_lists_bundled_skills_and_plan_carries_skill(self):
        from src.memory.memory_store import MemoryVectorStore
        from src.intelligence.engine import UserIntelligenceEngine

        with tempfile.TemporaryDirectory() as tmp:
            store = MemoryVectorStore(db_path=os.path.join(tmp, "mem.db"))
            eng = UserIntelligenceEngine(store, start_worker=False, workspace_root=tmp)
            try:
                catalog = eng.list_skills()
                self.assertTrue(catalog["ok"])
                names = [s["name"] for s in catalog["skills"]]
                self.assertEqual(
                    names,
                    [
                        "browser-automation",
                        "compare-two-things",
                        "github-workflow",
                        "organise-folder",
                        "pc-agents-orchestration",
                        "research-topic",
                        "vault-memory-cron",
                        "windows-desktop-control",
                        "windows-troubleshoot",
                        "youtube-studio-upload",
                    ],
                )
                self.assertEqual(catalog["errors"], {})
                self.assertEqual(catalog["stats"]["skills"], 10)

                from tests.test_step_handlers import _canned_search, _CANNED_QC

                eng.step_handlers.search_fn = _canned_search(_CANNED_QC)
                report = eng.execute_goal("research quantum computing")
                self.assertEqual(report["status"], "completed")
                self.assertEqual(report["skill"]["name"], "research-topic")
            finally:
                eng.stop()

    def test_workspace_skill_beats_bundled_on_same_name(self):
        from src.memory.memory_store import MemoryVectorStore
        from src.intelligence.engine import UserIntelligenceEngine

        with tempfile.TemporaryDirectory() as tmp:
            ws_skills = Path(tmp) / "skills" / "research-topic"
            ws_skills.mkdir(parents=True)
            (ws_skills / "SKILL.md").write_text(
                "---\nname: research-topic\ndescription: Workspace override copy.\n---\nOverride body.\n",
                encoding="utf-8",
            )
            store = MemoryVectorStore(db_path=os.path.join(tmp, "mem.db"))
            eng = UserIntelligenceEngine(store, start_worker=False, workspace_root=tmp)
            try:
                catalog = eng.list_skills()
                research = [s for s in catalog["skills"] if s["name"] == "research-topic"][0]
                self.assertEqual(research["description"], "Workspace override copy.")
                self.assertEqual(len(catalog["collisions"]), 1)
            finally:
                eng.stop()


if __name__ == "__main__":
    unittest.main()
