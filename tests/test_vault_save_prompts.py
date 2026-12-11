"""Save-password prompt flow: extension sign-in -> blind dashboard
popup -> human Save / Not now / Never.

Security assertions throughout: the password and the full username
must never appear in a broadcast payload or a manager return value.
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# vault_manager imports Windows desktop deps at module level; stub them
# on machines that don't have them (Linux VM) so the vault logic itself
# is still testable. On X's Windows PC the real modules load.
for _mod in ("pyautogui", "pyperclip"):
    try:
        __import__(_mod)
    except Exception:
        sys.modules[_mod] = MagicMock()

from src.memory.memory_store import MemoryVectorStore
from src.core.vault_manager import BlindPasswordVault, mask_username
from src.core.vault_save_prompts import VaultSavePromptManager

SECRET = "Tr0ub4dor&3-secret"
USER = "private.owner@gmail.com"


class FakeClock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class TestVaultSavePrompts(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        db_path = os.path.join(self._tmp.name, "vault.db")
        self.store = MemoryVectorStore(db_path)
        self.vault = BlindPasswordVault(self.store)
        self.broadcasts = []
        self.clock = FakeClock()
        self.prompts = VaultSavePromptManager(
            self.vault, self.broadcasts.append, clock=self.clock
        )

    def tearDown(self):
        self._tmp.cleanup()

    def assert_blind(self, payload):
        blob = json.dumps(payload)
        self.assertNotIn(SECRET, blob)
        self.assertNotIn(USER, blob)

    def submit(self, url="https://github.com/login", user=USER, password=SECRET):
        return self.prompts.submit(url, user, password)

    def test_mask_username(self):
        self.assertEqual(mask_username(USER), "p•••@gmail.com")
        self.assertEqual(mask_username("hidden_coder_99"), "h•••9")
        self.assertEqual(mask_username(""), "")

    def test_prompt_broadcast_is_blind_and_masked(self):
        res = self.submit()
        self.assertTrue(res["prompted"], res)
        self.assert_blind(res)
        self.assertEqual(len(self.broadcasts), 1)
        payload = self.broadcasts[0]
        self.assertEqual(payload["type"], "vault_save_prompt")
        self.assertEqual(payload["domain"], "github.com")
        self.assertEqual(payload["usernameMasked"], "p•••@gmail.com")
        self.assertFalse(payload["isUpdate"])
        self.assert_blind(payload)
        # Nothing saved until the human approves.
        self.assertEqual(self.vault.list_entries_blind(), [])

    def test_accept_saves_and_clears(self):
        prompt_id = self.submit()["promptId"]
        res = self.prompts.accept(prompt_id)
        self.assertTrue(res["ok"], res)
        self.assert_blind(res)
        entries = self.vault.list_entries_blind()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["domain"], "github.com")
        self.assertTrue(entries[0]["hasEmail"])
        self.assertTrue(entries[0]["hasPassword"])
        revealed = self.vault.reveal_for_local_ui(entries[0]["id"])
        self.assertEqual(revealed["email"], USER)
        self.assertEqual(revealed["password"], SECRET)
        types = [b["type"] for b in self.broadcasts]
        self.assertIn("vault_save_prompt_closed", types)
        self.assertIn("vault_changed", types)
        self.assertEqual(self.prompts.pending_count(), 0)
        # Second accept of the same id is a clean error.
        self.assertFalse(self.prompts.accept(prompt_id)["ok"])

    def test_identical_login_is_dropped_silently(self):
        self.vault.save_entry(
            label="github.com",
            site_url="https://github.com/login",
            email=USER,
            password=SECRET,
        )
        res = self.submit()
        self.assertFalse(res["prompted"])
        self.assertEqual(res["reason"], "already-saved")
        self.assertEqual(self.broadcasts, [])

    def test_changed_password_prompts_update_and_updates_in_place(self):
        saved = self.vault.save_entry(
            label="GitHub Personal",
            site_url="https://github.com/login",
            email=USER,
            password="old-password",
            notes="2FA on phone",
        )
        res = self.submit()
        self.assertTrue(res["prompted"], res)
        self.assertTrue(self.broadcasts[0]["isUpdate"])
        out = self.prompts.accept(res["promptId"])
        self.assertTrue(out["ok"], out)
        entries = self.vault.list_entries_blind()
        self.assertEqual(len(entries), 1)  # updated, not duplicated
        revealed = self.vault.reveal_for_local_ui(saved["entry"]["id"])
        self.assertEqual(revealed["password"], SECRET)
        self.assertEqual(revealed["label"], "GitHub Personal")
        self.assertEqual(revealed["notes"], "2FA on phone")

    def test_dismiss_never_persists_and_blocks_future_prompts(self):
        prompt_id = self.submit()["promptId"]
        res = self.prompts.dismiss(prompt_id, never=True)
        self.assertTrue(res["ok"], res)
        self.assertEqual(self.vault.list_never_sites(), ["github.com"])
        self.assertEqual(self.vault.list_entries_blind(), [])
        again = self.submit()
        self.assertFalse(again["prompted"])
        self.assertEqual(again["reason"], "never")
        # Removing from the never list re-enables prompting.
        self.vault.remove_never_site("github.com")
        self.assertTrue(self.submit()["prompted"])

    def test_dismiss_not_now_saves_nothing_and_can_prompt_again(self):
        prompt_id = self.submit()["promptId"]
        self.assertTrue(self.prompts.dismiss(prompt_id)["ok"])
        self.assertEqual(self.vault.list_entries_blind(), [])
        self.assertEqual(self.vault.list_never_sites(), [])
        self.assertTrue(self.submit()["prompted"])

    def test_expiry_drops_password_and_accept_fails(self):
        prompt_id = self.submit()["promptId"]
        self.clock.advance(121)
        res = self.prompts.accept(prompt_id)
        self.assertFalse(res["ok"])
        self.assertEqual(self.vault.list_entries_blind(), [])
        self.assertEqual(self.prompts.pending_count(), 0)
        closed = [b for b in self.broadcasts if b["type"] == "vault_save_prompt_closed"]
        self.assertTrue(closed)

    def test_unknown_prompt_id_is_clean_error(self):
        self.assertFalse(self.prompts.accept("nope")["ok"])
        self.assertFalse(self.prompts.dismiss("nope", never=True)["ok"])
        self.assertEqual(self.vault.list_never_sites(), [])

    def test_duplicate_pending_and_cap(self):
        first = self.submit()
        dup = self.submit()
        self.assertTrue(first["prompted"])
        self.assertFalse(dup["prompted"])
        self.assertEqual(dup["reason"], "duplicate")
        self.submit("https://example.com/login", "a@b.com")
        self.submit("https://example.org/login", "a@b.com")
        capped = self.submit("https://example.net/login", "a@b.com")
        self.assertFalse(capped["prompted"])
        self.assertEqual(capped["reason"], "busy")
        self.assertEqual(self.prompts.pending_count(), 3)

    def test_empty_password_or_domain_dropped(self):
        self.assertFalse(self.prompts.submit("https://github.com", USER, "")["prompted"])
        self.assertFalse(self.prompts.submit("", USER, SECRET)["prompted"])
        self.assertEqual(self.broadcasts, [])

    def test_plain_username_saved_as_username_not_email(self):
        prompt_id = self.submit(user="hidden_coder_99")["promptId"]
        self.assertEqual(self.broadcasts[0]["usernameMasked"], "h•••9")
        self.assertTrue(self.prompts.accept(prompt_id)["ok"])
        entry = self.vault.list_entries_blind()[0]
        self.assertTrue(entry["hasUsername"])
        self.assertFalse(entry["hasEmail"])


if __name__ == "__main__":
    unittest.main()
