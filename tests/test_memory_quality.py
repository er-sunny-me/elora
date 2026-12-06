from contextlib import closing
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.memory.memory_store import MemoryVectorStore, _effective_importance  # noqa: E402


def _backdate(db_path, mem_id, days):
    # A fully old memory: created, last saved AND last touched that long ago.
    ms = int(time.time() * 1000) - int(days) * 86400000
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("UPDATE memories SET created_at=?, updated_at=?, last_accessed_at=? WHERE id=?", (ms, ms, ms, mem_id))


def _set_last_accessed(db_path, mem_id, days_ago=0):
    """Move only the last-touch clock (creation/save stay where they were)."""
    ms = int(time.time() * 1000) - int(days_ago) * 86400000
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("UPDATE memories SET last_accessed_at=? WHERE id=?", (ms, mem_id))


def _row(db_path, mem_id):
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.row_factory = sqlite3.Row
        return dict(conn.execute("SELECT * FROM memories WHERE id=?", (mem_id,)).fetchone())


def _insert_raw(db_path, content, category="fact", importance=3):
    from src.memory.memory_store import compute_local_vector
    import json

    vec = compute_local_vector(content)
    now = int(time.time() * 1000)
    with closing(sqlite3.connect(db_path)) as conn, conn:
        cur = conn.execute(
            "INSERT INTO memories (category, content, tags, importance, local_vec, created_at, updated_at)"
            " VALUES (?, ?, '', ?, ?, ?, ?)",
            (category, content, importance, json.dumps(vec), now, now),
        )
        return cur.lastrowid


class TestMemoryQuality(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "mem.db")
        self.store = MemoryVectorStore(db_path=self.db_path)

    def tearDown(self):
        self.tmp.cleanup()

    def _count(self):
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            return conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]

    def test_exact_duplicate_save_returns_same_id(self):
        r1 = self.store.save_memory("Mera favourite coffee cold brew hai", category="preference", importance=5, use_api_embedding=False)
        r2 = self.store.save_memory("Mera favourite coffee cold brew hai", category="preference", importance=3, use_api_embedding=False)
        self.assertTrue(r1["ok"] and r2["ok"])
        self.assertEqual(r1["id"], r2["id"])
        self.assertTrue(r2.get("deduped"))
        self.assertEqual(self._count(), 1)

    def test_case_and_punctuation_variant_is_duplicate(self):
        r1 = self.store.save_memory("Rahul ka phone number 9876543210 hai", category="person", use_api_embedding=False)
        r2 = self.store.save_memory("  RAHUL ka phone number 9876543210 hai! ", category="person", use_api_embedding=False)
        self.assertEqual(r1["id"], r2["id"])
        self.assertTrue(r2.get("deduped"))
        self.assertEqual(self._count(), 1)

    def test_distinct_memories_are_not_merged(self):
        self.store.save_memory("Mera favourite coffee cold brew hai", category="preference", use_api_embedding=False)
        self.store.save_memory("Rahul ka phone number 9876543210 hai", category="person", use_api_embedding=False)
        self.store.save_memory("Gym subah 7 baje jana hai", category="routine", use_api_embedding=False)
        self.assertEqual(self._count(), 3)

    def test_same_words_different_category_not_duplicate(self):
        r1 = self.store.save_memory("alpha beta gamma delta", category="fact", use_api_embedding=False)
        r2 = self.store.save_memory("alpha beta gamma delta", category="note", use_api_embedding=False)
        self.assertNotEqual(r1["id"], r2["id"])
        self.assertFalse(r2.get("deduped", False))
        self.assertEqual(self._count(), 2)

    def test_recency_breaks_relevance_tie(self):
        old = self.store.save_memory("alpha beta gamma delta", category="fact", importance=3, use_api_embedding=False)
        new = self.store.save_memory("alpha beta gamma delta", category="note", importance=3, use_api_embedding=False)
        _backdate(self.db_path, old["id"], 300)
        hits = self.store.search_memories("alpha beta gamma", limit=2, use_api_embedding=False)
        self.assertEqual(len(hits), 2)
        self.assertEqual(hits[0]["id"], new["id"])
        self.assertEqual(hits[1]["id"], old["id"])

    def test_prune_removes_stale_memories_below_effective_bar(self):
        # Run 21: the keep-gate is the EFFECTIVE importance now, not the
        # stored peak. A 200-day-untouched importance-5 fact has decayed
        # to ~2.85 — below the keep bar of 4 — so prune deletes it along
        # with the stale low-importance one. Only the fresh row survives.
        stale_low = self.store.save_memory("purana sasta note ek", category="fact", importance=2, use_api_embedding=False)
        stale_high = self.store.save_memory("purana important note do", category="fact", importance=5, use_api_embedding=False)
        fresh_low = self.store.save_memory("naya sasta note teen", category="fact", importance=1, use_api_embedding=False)
        _backdate(self.db_path, stale_low["id"], 200)
        _backdate(self.db_path, stale_high["id"], 200)

        dry = self.store.prune_memories(max_age_days=180, keep_importance=4, dry_run=True)
        self.assertEqual(dry["wouldDelete"], 2)
        self.assertEqual(dry["deleted"], 0)
        self.assertEqual(self._count(), 3)

        res = self.store.prune_memories(max_age_days=180, keep_importance=4)
        self.assertEqual(res["deleted"], 2)
        self.assertEqual(res["kept"], 1)
        self.assertEqual(self._count(), 1)
        remaining = self.store.list_recent_memories(limit=10)
        remaining_ids = {m["id"] for m in remaining}
        self.assertNotIn(stale_high["id"], remaining_ids)
        self.assertIn(fresh_low["id"], remaining_ids)

    def test_prune_keeps_stale_memory_while_effective_importance_above_bar(self):
        # The keep-gate still saves a stale fact while its decayed weight
        # is at the bar: with max_age_days=30, a 40-day-untouched
        # importance-5 fact sits at ~4.43 (>= 4) and survives, while a
        # 40-day-untouched importance-3 fact sits at ~2.71 and is deleted.
        stale_high = self.store.save_memory("purana important note ek", category="fact", importance=5, use_api_embedding=False)
        stale_mid = self.store.save_memory("purana beech note do", category="fact", importance=3, use_api_embedding=False)
        fresh_low = self.store.save_memory("naya sasta note teen", category="fact", importance=1, use_api_embedding=False)
        _backdate(self.db_path, stale_high["id"], 40)
        _backdate(self.db_path, stale_mid["id"], 40)

        res = self.store.prune_memories(max_age_days=30, keep_importance=4)
        self.assertEqual(res["deleted"], 1)
        self.assertEqual(res["kept"], 2)
        self.assertEqual(self._count(), 2)
        remaining = self.store.list_recent_memories(limit=10)
        remaining_ids = {m["id"] for m in remaining}
        self.assertIn(stale_high["id"], remaining_ids)
        self.assertNotIn(stale_mid["id"], remaining_ids)
        self.assertIn(fresh_low["id"], remaining_ids)

    def test_prune_keep_bar_follows_decay_not_stored_peak(self):
        # Same stored importance, different decay: with keep_importance=3
        # and max_age_days=30, a 100-day-untouched importance-5 fact is
        # still ~3.72 and kept, while a 200-day-untouched one is ~2.85
        # and deleted. The bar is the current weight, not the peak.
        kept = self.store.save_memory("sau din purana delhi metro card recharge note", category="fact", importance=5, use_api_embedding=False)
        dropped = self.store.save_memory("do sau din purana monsoon harvest festival note", category="fact", importance=5, use_api_embedding=False)
        self.assertNotEqual(kept["id"], dropped["id"])
        _backdate(self.db_path, kept["id"], 100)
        _backdate(self.db_path, dropped["id"], 200)

        res = self.store.prune_memories(max_age_days=30, keep_importance=3)
        self.assertEqual(res["deleted"], 1)
        self.assertEqual(self._count(), 1)
        self.assertEqual(_row(self.db_path, kept["id"])["id"], kept["id"])

    def test_prune_effective_gate_with_null_touch_clock(self):
        # Rows written before last_accessed_at existed: the effective
        # gate still applies, with the touch falling back to updated_at.
        stale_high = _insert_raw(self.db_path, "bina touch clock purana important note", importance=5)
        recent_high = _insert_raw(self.db_path, "bina touch clock halka purana important note", importance=5)
        self.assertIsNone(_row(self.db_path, stale_high)["last_accessed_at"])
        now = int(time.time() * 1000)
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("UPDATE memories SET created_at=?, updated_at=? WHERE id=?", (now - 200 * 86400000, now - 200 * 86400000, stale_high))
            conn.execute("UPDATE memories SET created_at=?, updated_at=? WHERE id=?", (now - 40 * 86400000, now - 40 * 86400000, recent_high))
        res = self.store.prune_memories(max_age_days=30, keep_importance=4)
        self.assertEqual(res["deleted"], 1)
        self.assertEqual(self._count(), 1)
        self.assertEqual(_row(self.db_path, recent_high)["id"], recent_high)

    def test_prune_dry_run_reports_effective_gate(self):
        # Dry run counts only the stale rows whose effective importance
        # is below the bar — the still-heavy stale one is not counted.
        kept = self.store.save_memory("chalis din purana important note", category="fact", importance=5, use_api_embedding=False)
        dropped = self.store.save_memory("chalis din purana sasta note", category="fact", importance=2, use_api_embedding=False)
        _backdate(self.db_path, kept["id"], 40)
        _backdate(self.db_path, dropped["id"], 40)
        dry = self.store.prune_memories(max_age_days=30, keep_importance=4, dry_run=True)
        self.assertEqual(dry["wouldDelete"], 1)
        self.assertEqual(dry["deleted"], 0)
        self.assertEqual(self._count(), 2)

    def test_merge_duplicate_memories_collapses_existing_copies(self):
        _insert_raw(self.db_path, "duplicate fact about delhi metro timings", "fact", 3)
        _insert_raw(self.db_path, "duplicate fact about delhi metro timings", "fact", 3)
        _insert_raw(self.db_path, "duplicate fact about delhi metro timings!", "fact", 5)
        _insert_raw(self.db_path, "totally different fact about monsoon", "fact", 3)
        self.assertEqual(self._count(), 4)

        dry = self.store.merge_duplicate_memories(dry_run=True)
        self.assertEqual(dry["wouldMerge"], 2)
        self.assertEqual(self._count(), 4)

        res = self.store.merge_duplicate_memories()
        self.assertEqual(res["merged"], 2)
        self.assertEqual(self._count(), 2)
        kept = self.store.list_recent_memories(limit=10)
        kept_contents = {m["content"] for m in kept}
        self.assertIn("duplicate fact about delhi metro timings!", kept_contents)
        self.assertIn("totally different fact about monsoon", kept_contents)

    # ---- Last-touch decay (recall ranking) ----

    def test_effective_importance_decay_math(self):
        now = int(time.time() * 1000)
        day = 86400000
        self.assertAlmostEqual(_effective_importance(5, now, now), 5.0)
        self.assertAlmostEqual(_effective_importance(5, now - 180 * day, now), 3.0)
        self.assertAlmostEqual(_effective_importance(5, now - 360 * day, now), 2.0)
        self.assertAlmostEqual(_effective_importance(3, now - 180 * day, now), 2.0)
        self.assertAlmostEqual(_effective_importance(1, now - 1000 * day, now), 1.0)
        # Future timestamps never inflate importance; out-of-range clamps.
        self.assertAlmostEqual(_effective_importance(5, now + day, now), 5.0)
        self.assertAlmostEqual(_effective_importance(0, now, now), 1.0)
        self.assertAlmostEqual(_effective_importance(9, now, now), 5.0)

    def test_save_sets_last_accessed_at(self):
        r = self.store.save_memory("mera naya phone number 11111 hai", category="fact", importance=4, use_api_embedding=False)
        row = _row(self.db_path, r["id"])
        self.assertEqual(row["last_accessed_at"], row["created_at"])
        self.assertEqual(row["last_accessed_at"], row["updated_at"])
        self.assertGreater(row["last_accessed_at"], int(time.time() * 1000) - 5000)

    def test_migration_adds_column_and_backfills_old_db(self):
        old_db = os.path.join(self.tmp.name, "old.db")
        old_ms = int(time.time() * 1000) - 50 * 86400000
        from src.memory.memory_store import compute_local_vector

        with closing(sqlite3.connect(old_db)) as conn, conn:
            conn.execute(
                "CREATE TABLE memories (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " category TEXT NOT NULL DEFAULT 'fact', content TEXT NOT NULL,"
                " tags TEXT NOT NULL DEFAULT '', importance INTEGER NOT NULL DEFAULT 3,"
                " local_vec TEXT NOT NULL, api_vec TEXT,"
                " created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)"
            )
            conn.execute(
                "INSERT INTO memories (category, content, tags, importance, local_vec, created_at, updated_at)"
                " VALUES ('fact', 'purani yaad delhi ki', '', 4, ?, ?, ?)",
                (json.dumps(compute_local_vector("purani yaad delhi ki")), old_ms, old_ms),
            )
        store = MemoryVectorStore(db_path=old_db)
        with closing(sqlite3.connect(old_db)) as conn, conn:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(memories)")]
            self.assertIn("last_accessed_at", cols)
            row = conn.execute("SELECT last_accessed_at, updated_at FROM memories").fetchone()
            self.assertEqual(row[0], old_ms)
            self.assertEqual(row[0], row[1])
        hits = store.search_memories("purani yaad delhi", use_api_embedding=False)
        self.assertEqual(len(hits), 1)
        self.assertAlmostEqual(hits[0]["effectiveImportance"], 1 + 3 * (0.5 ** (50 / 180.0)), places=2)

    def test_decay_flips_ranking_old_important_vs_fresh_mid(self):
        # Identical text in two categories: same vector match, same overlap —
        # only importance + age decide. Old code ranked the 200-day-old
        # importance-5 memory first (0.12 boost beats 0.06 + recency gap);
        # with decay the fresh importance-3 memory wins.
        old = self.store.save_memory("alpha beta gamma delta", category="fact", importance=5, use_api_embedding=False)
        new = self.store.save_memory("alpha beta gamma delta", category="note", importance=3, use_api_embedding=False)
        _backdate(self.db_path, old["id"], 200)
        hits = self.store.search_memories("alpha beta gamma", limit=2, use_api_embedding=False)
        self.assertEqual(len(hits), 2)
        self.assertEqual(hits[0]["id"], new["id"])
        self.assertEqual(hits[1]["id"], old["id"])
        self.assertAlmostEqual(hits[1]["effectiveImportance"], 1 + 4 * (0.5 ** (200 / 180.0)), places=2)
        self.assertEqual(hits[0]["effectiveImportance"], 3.0)
        # Stored importance never changes — only the ranking weight decays.
        self.assertEqual(_row(self.db_path, old["id"])["importance"], 5)

    def test_recency_follows_last_touch_not_creation(self):
        # Both memories were created 300 days ago; only one was recalled
        # recently. Same text, same importance — the touched one must win.
        stale = self.store.save_memory("alpha beta gamma delta", category="fact", importance=3, use_api_embedding=False)
        touched = self.store.save_memory("alpha beta gamma delta", category="note", importance=3, use_api_embedding=False)
        _backdate(self.db_path, stale["id"], 300)
        _backdate(self.db_path, touched["id"], 300)
        _set_last_accessed(self.db_path, touched["id"], days_ago=0)
        hits = self.store.search_memories("alpha beta gamma", limit=2, use_api_embedding=False)
        self.assertEqual(len(hits), 2)
        self.assertEqual(hits[0]["id"], touched["id"])
        self.assertEqual(hits[0]["effectiveImportance"], 3.0)
        self.assertLess(hits[1]["effectiveImportance"], 2.0)

    def test_search_touches_only_returned_memories(self):
        top = self.store.save_memory("alpha beta gamma delta", category="fact", importance=5, use_api_embedding=False)
        other = self.store.save_memory("alpha beta gamma delta", category="note", importance=3, use_api_embedding=False)
        _backdate(self.db_path, top["id"], 100)
        _backdate(self.db_path, other["id"], 100)
        before_other = _row(self.db_path, other["id"])["last_accessed_at"]
        hits = self.store.search_memories("alpha beta gamma", limit=1, use_api_embedding=False)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["id"], top["id"])
        now = int(time.time() * 1000)
        self.assertGreater(_row(self.db_path, top["id"])["last_accessed_at"], now - 5000)
        # Scanned but not returned: untouched, and its stored importance kept.
        self.assertEqual(_row(self.db_path, other["id"])["last_accessed_at"], before_other)
        self.assertEqual(_row(self.db_path, other["id"])["importance"], 3)

    def test_dedup_refresh_restarts_decay_clock(self):
        r1 = self.store.save_memory("mera favourite coffee cold brew hai", category="preference", importance=3, use_api_embedding=False)
        _backdate(self.db_path, r1["id"], 100)
        created = _row(self.db_path, r1["id"])["created_at"]
        r2 = self.store.save_memory("mera favourite coffee cold brew hai", category="preference", importance=5, use_api_embedding=False)
        self.assertTrue(r2.get("deduped"))
        self.assertEqual(r2["id"], r1["id"])
        row = _row(self.db_path, r1["id"])
        now = int(time.time() * 1000)
        self.assertGreater(row["last_accessed_at"], now - 5000)
        self.assertGreater(row["updated_at"], now - 5000)
        self.assertEqual(row["created_at"], created)
        self.assertEqual(row["importance"], 5)

    def test_prune_keeps_recently_touched_old_memory(self):
        # Run 19 pinned the old behaviour (prune by created_at); Run 20 is
        # the deliberate follow-up that lifts it: a 200-day-old
        # low-importance fact recalled yesterday is still in use, so prune
        # must not delete it. Use it or lose it applies to deletion too.
        old = self.store.save_memory("purana sasta note ek", category="fact", importance=2, use_api_embedding=False)
        _backdate(self.db_path, old["id"], 200)
        _set_last_accessed(self.db_path, old["id"], days_ago=0)
        res = self.store.prune_memories(max_age_days=180, keep_importance=4)
        self.assertEqual(res["deleted"], 0)
        self.assertEqual(self._count(), 1)

    def test_prune_deletes_untouched_old_memory(self):
        old = self.store.save_memory("purana sasta note ek", category="fact", importance=2, use_api_embedding=False)
        _backdate(self.db_path, old["id"], 200)
        res = self.store.prune_memories(max_age_days=180, keep_importance=4)
        self.assertEqual(res["deleted"], 1)
        self.assertEqual(self._count(), 0)

    def test_prune_touch_comes_from_recall_not_just_save(self):
        # The touch that rescues a memory can be a recall: search it, then
        # prune — the search itself refreshed last_accessed_at (Run 19).
        old = self.store.save_memory("purana sasta note ek", category="fact", importance=2, use_api_embedding=False)
        _backdate(self.db_path, old["id"], 200)
        hits = self.store.search_memories("purana sasta note", limit=1, use_api_embedding=False)
        self.assertEqual(len(hits), 1)
        res = self.store.prune_memories(max_age_days=180, keep_importance=4)
        self.assertEqual(res["deleted"], 0)
        self.assertEqual(self._count(), 1)

    def test_prune_falls_back_to_updated_at_without_touch_clock(self):
        # Rows written before last_accessed_at existed carry NULL there
        # (raw insert, no touch clock): prune falls back to updated_at.
        # Old save -> pruned; old creation but recent save -> kept.
        stale_id = _insert_raw(self.db_path, "bina touch clock purana note", importance=2)
        kept_id = _insert_raw(self.db_path, "bina touch clock naya save note", importance=2)
        self.assertIsNone(_row(self.db_path, stale_id)["last_accessed_at"])
        old_ms = int(time.time() * 1000) - 200 * 86400000
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("UPDATE memories SET created_at=?, updated_at=? WHERE id=?", (old_ms, old_ms, stale_id))
            conn.execute("UPDATE memories SET created_at=? WHERE id=?", (old_ms, kept_id))
        res = self.store.prune_memories(max_age_days=180, keep_importance=4)
        self.assertEqual(res["deleted"], 1)
        self.assertEqual(res["kept"], 1)
        self.assertEqual(self._count(), 1)
        self.assertEqual(_row(self.db_path, kept_id)["id"], kept_id)

    def test_prune_dry_run_reports_touch_based_stale(self):
        touched = self.store.save_memory("purana chhua note ek", category="fact", importance=2, use_api_embedding=False)
        untouched = self.store.save_memory("purana achhua note do", category="fact", importance=2, use_api_embedding=False)
        _backdate(self.db_path, touched["id"], 200)
        _backdate(self.db_path, untouched["id"], 200)
        _set_last_accessed(self.db_path, touched["id"], days_ago=0)
        dry = self.store.prune_memories(max_age_days=180, keep_importance=4, dry_run=True)
        self.assertEqual(dry["wouldDelete"], 1)
        self.assertEqual(dry["deleted"], 0)
        self.assertEqual(self._count(), 2)


if __name__ == "__main__":
    unittest.main()
