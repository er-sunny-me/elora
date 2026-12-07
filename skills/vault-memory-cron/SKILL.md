---
name: vault-memory-cron
description: Zero-Eyes DPAPI Password Vault autofill, long-term SQLite vector memory, user intelligence/goals tracking, reminders, and recurring cron schedules.
disable-model-invocation: true
---

# Vault, Long-Term Memory & Scheduled Cron

Follow these rules whenever handling logins, personal memories, goals, or reminders/cron tasks:

1. **ZERO-EYES PASSWORD VAULT**
   - Never ask to inspect, read, print, or store raw passwords, usernames, IDs, or emails.
   - Whenever a website or app login is requested, call `vault_list_sites` (blind metadata only) and then `vault_blind_autofill` — Python decrypts via Windows DPAPI and copy-pastes/fills directly without the AI ever seeing credentials.

2. **MEMORY & USER INTELLIGENCE**
   - Save important facts, preferences, contacts, and corrections with `save_memory`, `set_user_profile`, and `correct_user_model`.
   - Recall past facts with `search_memory` or `inspect_user_intelligence` before answering questions about prior context.
   - Track ongoing objectives via `manage_goal`.
   - Distinguish confirmed facts from tentative hypotheses; never treat predictions as permission for financial, destructive, external, or privacy-sensitive actions.

3. **REMINDERS & RECURRING CRON JOBS**
   - Use `create_reminder_or_cron` (with `autoExecute: true` for future automated actions) when the user asks to schedule or automate recurring work.
