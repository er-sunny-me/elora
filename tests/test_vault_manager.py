import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.memory.memory_store import MemoryVectorStore
from src.automation.pc_controller import PcController
from src.core.vault_manager import BlindPasswordVault, normalize_domain


class TestBlindPasswordVault(unittest.TestCase):
    def test_zero_eyes_storage_listing_and_blind_copy_paste_autofill(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "vault.db")
            store = MemoryVectorStore(db_path)
            vault = BlindPasswordVault(store)

            secret_user = "hidden_coder_99"
            secret_email = "private.owner@gmail.com"
            secret_pass = "Super$ecretPass!2026"

            saved = vault.save_entry(
                label="GitHub Account",
                site_url="https://github.com/login",
                username=secret_user,
                email=secret_email,
                password=secret_pass,
                notes="2FA on phone",
            )
            self.assertTrue(saved["ok"], saved)
            self.assertEqual(normalize_domain("https://www.GitHub.com/login"), "github.com")

            # 1. Database rows on disk must NEVER store plaintext credentials
            conn = sqlite3.connect(db_path)
            raw_row = conn.execute(
                "SELECT username_enc, email_enc, password_enc FROM vault_credentials WHERE id=?",
                (saved["entry"]["id"],),
            ).fetchone()
            conn.close()
            for col in raw_row:
                self.assertTrue(col.startswith(("dpapi:", "b64:")))
            raw_blob = " ".join(raw_row)
            self.assertNotIn(secret_user, raw_blob)
            self.assertNotIn(secret_email, raw_blob)
            self.assertNotIn(secret_pass, raw_blob)

            # 2. Blind LLM tool output NEVER reveals username, gmail, password, or notes
            ctrl = PcController(lambda: False, lambda _: None, memory_store=store, vault_manager=vault)
            listed = ctrl.execute("vault_list_sites", {"query": "github"})
            listed_json = json.dumps(listed)
            self.assertTrue(listed["ok"])
            self.assertTrue(listed["agentBlind"])
            self.assertEqual(len(listed["entries"]), 1)
            self.assertNotIn(secret_user, listed_json)
            self.assertNotIn(secret_email, listed_json)
            self.assertNotIn(secret_pass, listed_json)
            self.assertNotIn("2FA on phone", listed_json)

            # 3. Copy-Paste blind autofill pastes via Ctrl+V and wipes clipboard cleanly
            clipboard_history = []
            with patch("src.core.vault_manager.pyperclip.copy", side_effect=lambda s: clipboard_history.append(s)), patch(
                "src.core.vault_manager.pyautogui.hotkey"
            ) as mock_hotkey, patch("src.core.vault_manager.pyautogui.press") as mock_press:
                fill_res = ctrl.execute(
                    "vault_blind_autofill",
                    {"siteOrUrl": "github.com", "field": "both", "method": "copy_paste", "autoSubmit": True},
                )
            fill_json = json.dumps(fill_res)
            self.assertTrue(fill_res["ok"], fill_res)
            self.assertTrue(fill_res["agentBlind"])
            self.assertTrue(fill_res["usernameFilled"])
            self.assertTrue(fill_res["passwordFilled"])
            self.assertTrue(fill_res["clipboardWiped"])
            self.assertNotIn(secret_user, fill_json)
            self.assertNotIn(secret_email, fill_json)
            self.assertNotIn(secret_pass, fill_json)
            self.assertIn(secret_email, clipboard_history)
            self.assertIn(secret_pass, clipboard_history)
            self.assertEqual(clipboard_history[-1], "")
            mock_hotkey.assert_called_with("ctrl", "v")
            mock_press.assert_any_call("tab")
            mock_press.assert_any_call("enter")

            # 4. Browser-direct blind autofill fills DOM refs without returning form text or secrets
            fake_bp = MagicMock()
            fake_bp.is_available.return_value = True
            fake_bp.snapshot.return_value = {
                "ok": True,
                "snapshot": '- textbox "Email or username" [ref=e1]\n- textbox "Password" [ref=e2]\n- button "Sign in" [ref=e3]',
            }
            fake_bp._run.return_value = {"ok": True}
            ctrl.browser = fake_bp
            with patch("src.core.vault_manager.pyperclip.copy"):
                b_res = ctrl.execute(
                    "vault_blind_autofill",
                    {"siteOrUrl": "https://github.com/login", "field": "both", "method": "browser", "autoSubmit": True},
                )
            b_json = json.dumps(b_res)
            self.assertTrue(b_res["ok"], b_res)
            self.assertEqual(b_res["method"], "browser_direct")
            self.assertNotIn(secret_email, b_json)
            self.assertNotIn(secret_pass, b_json)
            fake_bp._run.assert_any_call(["fill", "@e1", secret_email], timeout=15)
            fake_bp._run.assert_any_call(["fill", "@e2", secret_pass], timeout=15)
            fake_bp._run.assert_any_call(["click", "@e3"], timeout=15)

            # 5. Human-only UI reveal returns original credentials accurately
            rev = vault.reveal_for_local_ui(saved["entry"]["id"])
            self.assertTrue(rev["ok"])
            self.assertEqual(rev["username"], secret_user)
            self.assertEqual(rev["email"], secret_email)
            self.assertEqual(rev["password"], secret_pass)


if __name__ == "__main__":
    unittest.main()
