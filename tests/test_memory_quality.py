import os
import sqlite3
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from memory_store import MemoryVectorStore  # noqa: E402


def _backdate(db_path, mem_id, days):
    ms = int(time.time() * 1000) - int(days) * 86400000
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE memories SET created_at=?, updated_at=? WHERE id=?", (ms, ms, mem_id))


def _insert_raw(db_path, content, category="fact", importance=3):
    from memory_store import compute_local_vector
    import json

    vec = compute_local_vector(content)
    now = int(time.time() * 1000)
    with sqlite3.connect(db_path) as conn:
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
        with sqlite3.connect(self.db_path) as conn:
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

    def test_prune_removes_only_stale_low_importance(self):
        stale_low = self.store.save_memory("purana sasta note ek", category="fact", importance=2, use_api_embedding=False)
        stale_high = self.store.save_memory("purana important note do", category="fact", importance=5, use_api_embedding=False)
        fresh_low = self.store.save_memory("naya sasta note teen", category="fact", importance=1, use_api_embedding=False)
        _backdate(self.db_path, stale_low["id"], 200)
        _backdate(self.db_path, stale_high["id"], 200)

        dry = self.store.prune_memories(max_age_days=180, keep_importance=4, dry_run=True)
        self.assertEqual(dry["wouldDelete"], 1)
        self.assertEqual(dry["deleted"], 0)
        self.assertEqual(self._count(), 3)

        res = self.store.prune_memories(max_age_days=180, keep_importance=4)
        self.assertEqual(res["deleted"], 1)
        self.assertEqual(res["kept"], 2)
        self.assertEqual(self._count(), 2)
        remaining = self.store.list_recent_memories(limit=10)
        remaining_ids = {m["id"] for m in remaining}
        self.assertIn(stale_high["id"], remaining_ids)
        self.assertIn(fresh_low["id"], remaining_ids)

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


if __name__ == "__main__":
    unittest.main()
