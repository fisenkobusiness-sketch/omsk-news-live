import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import member_cleanup as cleanup


class ModerationTotalsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        paths = patch.multiple(cleanup, RUNTIME=root, STATE_FILE=root / "state.json")
        paths.start()
        self.addCleanup(paths.stop)

    def test_seed_and_persist_without_double_counting(self):
        state = {"candidates": {
            "a": {"platform": "Telegram", "group_key": "one", "status": "removed"},
            "b": {"platform": "Telegram", "group_key": "one", "status": "excluded"},
            "c": {"platform": "Telegram", "group_key": "two", "status": "removed"},
            "d": {"platform": "VK", "group_key": "one", "status": "removed"},
        }}
        cleanup._save_state(state)
        self.assertEqual(cleanup._moderation_totals("one"), {"blocked": 1, "amnestied": 1})
        self.assertEqual(cleanup._moderation_totals("two"), {"blocked": 1, "amnestied": 0})
        state = cleanup._load_state()
        candidate = {"platform": "Telegram", "group_key": "one", "status": "pending"}
        cleanup._transition_candidate(state, candidate, "deleting")
        cleanup._transition_candidate(state, candidate, "removed")
        cleanup._transition_candidate(state, candidate, "removed")
        cleanup._transition_candidate(state, candidate, "pending")
        cleanup._transition_candidate(state, candidate, "absent")
        cleanup._transition_candidate(state, candidate, "pending")
        cleanup._transition_candidate(state, candidate, "excluded")
        cleanup._transition_candidate(state, candidate, "excluded")
        cleanup._save_state(state)
        self.assertEqual(cleanup._moderation_totals("one"), {"blocked": 2, "amnestied": 2})
        self.assertEqual(cleanup._moderation_totals("two"), {"blocked": 1, "amnestied": 0})

    def test_failed_or_absent_actions_do_not_count(self):
        state = {"candidates": {}}
        candidate = {"platform": "Telegram", "group_key": "one", "status": "pending"}
        cleanup._transition_candidate(state, candidate, "deleting")
        cleanup._transition_candidate(state, candidate, "pending")
        cleanup._transition_candidate(state, candidate, "deleting")
        cleanup._transition_candidate(state, candidate, "absent")
        self.assertEqual(state["moderation_totals"]["groups"], {})

    def test_card_shows_group_totals(self):
        with patch.dict(cleanup.TELEGRAM_TARGETS, {"one": "Канал"}):
            text, _ = cleanup._deep_status_payload("one", {
                "status": "paused", "profiles": 10, "member_total": 20,
                "moderation_totals": {"blocked": 1234, "amnestied": 56},
            })
        self.assertIn("🚫 Заблокировано: 1 234", text)
        self.assertIn("🕊 Амнистировано: 56", text)

    def test_quick_and_deep_cards_refresh_together(self):
        cleanup._LIVE_MODERATION_CARDS.clear()
        self.addCleanup(cleanup._LIVE_MODERATION_CARDS.clear)
        markup = {"inline_keyboard": [[{"text": "Стоп", "callback_data": "stop"}]]}
        with patch.object(cleanup, "_bot_call") as call, \
                patch.object(cleanup, "_bot_message", return_value={"message_id": 11}):
            _, quick = cleanup._quick_status_message("token", "chat", "one", 0, "Быстрая")
            cleanup._remember_moderation_card("deep", "chat", "one", 12, "Глубокая\n" + cleanup._moderation_lines({}), markup)
            cleanup._remember_moderation_card("deep", "chat", "two", 13, "Другая\n" + cleanup._moderation_lines({}))
            self.assertIn("🚫 Заблокировано: 0", quick)
            state = cleanup._load_state()
            candidate = {"platform": "Telegram", "group_key": "one", "status": "pending"}
            cleanup._transition_candidate(state, candidate, "excluded")
            cleanup._save_state(state)
            cleanup._refresh_moderation_cards("token", "one")
            edits = [item.args[2] for item in call.call_args_list]
        self.assertEqual({edit["message_id"] for edit in edits}, {11, 12})
        self.assertTrue(all("🕊 Амнистировано: 1" in edit["text"] for edit in edits))
        self.assertEqual(next(edit for edit in edits if edit["message_id"] == 12)["reply_markup"], markup)

    def test_deep_candidate_count_tracks_remaining(self):
        with patch.dict(cleanup.TELEGRAM_TARGETS, {"one": "Канал"}):
            for remaining in (76, 86, 66, 0):
                stats = {"status": "paused", "profiles": 100, "member_total": 200,
                         "review_total": 100, "review_checked": 100 - remaining,
                         "review_remaining": remaining}
                text, _ = cleanup._deep_control_payload("one", stats, None, {})
                self.assertIn(f"📋 Кандидатов на проверку: {remaining}.", text)
                self.assertEqual(text.count("Осталось:"), 1)

    def test_pending_decisions_count_only_sent_unique_profiles_in_group(self):
        state = {"candidates": {
            "a": {"platform": "Telegram", "group_key": "one", "status": "pending", "notified_at": 1},
            "b": {"platform": "Telegram", "group_key": "one", "status": "pending"},
            "c": {"platform": "Telegram", "group_key": "one", "status": "excluded", "notified_at": 2},
            "d": {"platform": "Telegram", "group_key": "two", "status": "pending", "notified_at": 3},
            "e": {"platform": "VK", "group_key": "one", "status": "pending", "notified_at": 4},
        }}
        cleanup._save_state(state)
        self.assertEqual(cleanup._pending_decision_count(cleanup._load_state(), "one"), 1)
        cleanup._transition_candidate(state, state["candidates"]["a"], "excluded")
        cleanup._save_state(state)
        self.assertEqual(cleanup._pending_decision_count(cleanup._load_state(), "one"), 0)

    def test_legacy_nickname_matches_are_not_awaiting_decision(self):
        base = {"platform": "Telegram", "group_key": "one", "status": "pending", "notified_at": 1}
        state = {"candidates": {
            "a": {**base, "key": "a", "user_id": 1, "reason_code": "nickname_review"},
            "b": {**base, "key": "b", "user_id": 2, "reason_code": "profile_evidence"},
            "c": {**base, "key": "c", "user_id": 3, "reason_code": "suspicious"},
        }}
        self.assertEqual(cleanup._pending_decision_count(state, "one", {1, 2, 3}), 1)
        self.assertEqual([x["key"] for x in cleanup._pending_review_cards(state, "one", {1, 2, 3})], ["b"])

    def test_reopening_replaces_old_buttons_without_deciding(self):
        candidate = {"key": "a", "platform": "Telegram", "group_key": "one", "user_id": 2,
                     "status": "pending", "reason_code": "profile_evidence", "notified_at": 1,
                     "telegram_chat_id": "42", "telegram_message_id": 10}
        cleanup._save_state({"candidates": {"a": candidate}})
        page = cleanup._create_review_page("42", [candidate], replace_existing=True)
        with patch.object(cleanup, "_candidate_message", return_value=20), \
             patch.object(cleanup, "_bot_call") as edit, \
             patch.object(cleanup, "_refresh_moderation_cards"), patch.object(cleanup.time, "sleep"):
            self.assertTrue(cleanup._send_review_page("token", "42", page))
        saved = cleanup._load_state()["candidates"]["a"]
        self.assertEqual(saved["status"], "pending")
        self.assertEqual(saved["telegram_message_id"], 20)
        self.assertEqual(edit.call_args.args[2]["message_id"], 10)

    def test_deep_card_shows_pending_separately_from_sent(self):
        with patch.dict(cleanup.TELEGRAM_TARGETS, {"one": "Канал"}):
            text, _ = cleanup._deep_control_payload("one", {
                "status": "paused", "profiles": 100, "member_total": 200,
                "review_total": 76, "review_checked": 20, "review_remaining": 56,
                "awaiting_decisions": 3,
            }, None, {"version": cleanup.DEEP_REVIEW_VERSION, "sent": 8})
        self.assertIn("🟠 Требуют решения: 3.", text)
        self.assertIn("Карточек отправлено: 8.", text)

    def test_live_card_refreshes_pending_decisions(self):
        cleanup._LIVE_MODERATION_CARDS.clear()
        self.addCleanup(cleanup._LIVE_MODERATION_CARDS.clear)
        cleanup._save_state({"candidates": {
            "a": {"platform": "Telegram", "group_key": "one", "user_id": 123, "status": "pending", "notified_at": 1}
        }})
        cleanup._remember_moderation_card("deep", "chat", "one", 12,
            cleanup._moderation_lines({}) + "\n🟠 Требуют решения: 0.")
        with patch.object(cleanup, "_bot_call") as call, \
             patch.object(cleanup, "_review_ids", return_value={123}):
            cleanup._refresh_moderation_cards("token", "one")
        self.assertIn("🟠 Требуют решения: 1.", call.call_args.args[2]["text"])


if __name__ == "__main__":
    unittest.main()
