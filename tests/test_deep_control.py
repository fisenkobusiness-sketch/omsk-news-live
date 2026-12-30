import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import member_cleanup as cleanup


class DeepControlTests(unittest.TestCase):
    def setUp(self):
        target = patch.dict(cleanup.TELEGRAM_TARGETS, {"test": "Тест"})
        target.start()
        self.addCleanup(target.stop)
        self.stats = {"status": "paused", "profiles": 120, "member_total": 500}

    def test_controls_reflect_both_workflows(self):
        cursor = {"version": cleanup.DEEP_REVIEW_VERSION, "status": "paused", "offset": 4, "total": 10, "sent": 2}
        text, markup = cleanup._deep_control_payload("test", self.stats, None, cursor)
        buttons = [button["callback_data"] for row in markup["inline_keyboard"] for button in row]
        self.assertIn("Проверено записей: 4 из 10", text)
        self.assertNotIn("Осталось: 6.", text)
        self.assertEqual(text.count("Осталось:"), 1)
        self.assertIn("mc:ds:test", buttons)
        self.assertIn("mc:dv:test", buttons)
        with patch.object(cleanup, "_DEEP_REVIEW_GROUP", "test"), \
             patch.object(cleanup, "_DEEP_REVIEW_MODE", "deep"), \
             patch.object(cleanup, "_DEEP_REVIEW_STOP") as stop:
            stop.is_set.return_value = False
            text, markup = cleanup._deep_control_payload("test", self.stats, "running", cursor)
            buttons = [button["callback_data"] for row in markup["inline_keyboard"] for button in row]
            self.assertIn("mc:dp:test", buttons)
            self.assertIn("mc:dx:test", buttons)
            self.assertNotIn("mc:dv:test", buttons)
            self.assertIn("🟢 Выполняется", text)

    def test_live_totals_include_new_candidates_without_marking_them_checked(self):
        cursor = {"version": cleanup.DEEP_REVIEW_VERSION, "status": "completed",
                  "offset": 270, "total": 270, "sent": 0}
        stats = {**self.stats, "review_total": 275, "review_checked": 270, "review_remaining": 5}
        text, markup = cleanup._deep_control_payload("test", stats, None, cursor)
        self.assertIn("Проверено записей: 270 из 275", text)
        self.assertNotIn("Осталось: 5.", text)
        self.assertIn("mc:dv:test", str(markup))

    def test_total_is_visible_before_first_review(self):
        stats = {**self.stats, "review_total": 3, "review_checked": 0, "review_remaining": 3}
        text, _ = cleanup._deep_control_payload("test", stats, "running", {})
        self.assertIn("Проверено записей: 0 из 3", text)
        self.assertNotIn("Осталось: 3.", text)

    def test_quick_new_check_requires_confirmation_and_starts_fresh(self):
        state = {}
        def update(action, message_id):
            return {"callback_query": {"id": "cb", "from": {"id": 7},
                    "data": f"mc:{action}:test",
                    "message": {"message_id": message_id, "chat": {"id": 42}}}}
        with patch.object(cleanup, "_load_state", return_value=state), \
             patch.object(cleanup, "_save_state"), patch.object(cleanup, "_answer_callback"), \
             patch.object(cleanup, "_bot_message", return_value={"message_id": 11}), \
             patch.object(cleanup, "_bot_call"), \
             patch.object(cleanup, "_deep_status_message"), \
             patch.object(cleanup, "_control_views"), \
             patch("profile_evidence.invalidate_evidence") as invalidate:
            cleanup.handle_member_cleanup_callback(update("qr", 10), "token", {"42"}, "7")
            invalidate.assert_not_called()
            cleanup.handle_member_cleanup_callback(update("qc", 11), "token", {"42"}, "7")
            invalidate.assert_called_once_with([])

    def test_completed_review_can_run_again_when_collection_grows(self):
        cursor = {"version": cleanup.DEEP_REVIEW_VERSION, "status": "completed", "source_profiles": 100, "offset": 5, "total": 5}
        _, markup = cleanup._deep_control_payload("test", self.stats, None, cursor)
        self.assertIn("mc:dv:test", str(markup))
        _, markup = cleanup._deep_control_payload("test", {**self.stats, "profiles": 100}, None, cursor)
        self.assertIn("mc:dv:test", str(markup))

    def test_quick_and_deep_hide_reset_until_both_workers_stop(self):
        stats = {**self.stats, "quick_collection": {"found": 99, "total": 118, "status": "paused"},
                 "review_total": 10, "review_checked": 4, "review_remaining": 6}
        for mode, start, stop, reset in (("quick", "qs", "qp", "qr"), ("deep", "ds", "dp", "dr")):
            with self.subTest(mode=mode):
                _, markup = cleanup._deep_control_payload("test", stats, None, {}, mode)
                self.assertIn(f"mc:{start}:test", str(markup))
                self.assertIn(f"mc:{reset}:test", str(markup))
                with patch.object(cleanup, "_QUICK_ACTIVE_GROUP", "test"), \
                     patch.object(cleanup, "_DEEP_ACTIVE_GROUP", "test"), \
                     patch.object(cleanup, "_DEEP_REVIEW_GROUP", "test"), \
                     patch.object(cleanup, "_DEEP_REVIEW_MODE", mode):
                    _, markup = cleanup._deep_control_payload("test", stats, "running", {}, mode)
                    self.assertIn(f"mc:{stop}:test", str(markup))
                    self.assertIn(f"mc:{'qx' if mode == 'quick' else 'dx'}:test", str(markup))
                    self.assertNotIn(f"mc:{reset}:test", str(markup))

    def test_quick_and_deep_have_separate_review_ids(self):
        state = {"quick_collections": {"test": {"items": [
            {"user_id": 1, "reason_code": "profile_probe"},
            {"user_id": 2, "reason_code": "nickname_review", "photo_visible": False},
            {"user_id": 3, "reason_code": "nickname_review"}]}}}
        with patch.object(cleanup, "_load_state", return_value=state), \
             patch("deep_member_scan.review_name_rows", return_value=[(1, "А"), (4, "Б")]):
            self.assertEqual(cleanup._review_ids("test", "quick"), {1, 3})
            self.assertEqual(cleanup._review_ids("test", "deep"), {1, 4})

    def test_quick_card_uses_only_quick_queue_and_cursor(self):
        state = {
            "quick_collections": {"test": {"found": 200, "total": 200, "status": "completed",
                "items": [{"user_id": n, "reason_code": "profile_probe"} for n in (1, 2, 3)]}},
            "quick_review": {"test": {"version": cleanup.DEEP_REVIEW_VERSION,
                "status": "paused", "reviewed_ids": [1], "sent": 1}},
            "deep_review": {"test": {"version": cleanup.DEEP_REVIEW_VERSION,
                "status": "completed", "reviewed_ids": list(range(1000)), "sent": 99}},
            "candidates": {},
        }
        with patch.object(cleanup, "_load_state", return_value=state), \
             patch("deep_member_scan.scan_stats", side_effect=AssertionError("deep stats used")), \
             patch("deep_member_scan.review_name_rows", side_effect=AssertionError("deep queue used")), \
             patch.object(cleanup, "_moderation_totals", return_value={"blocked": 50, "amnestied": 98}), \
             patch.object(cleanup, "_control_message_id", return_value=0), \
             patch.object(cleanup, "_save_control_message_id"), \
             patch.object(cleanup, "_bot_message", return_value={"message_id": 9}) as send:
            cleanup._deep_status_message("token", "42", "test", mode="quick")
        text = send.call_args.args[2]
        self.assertIn("Кандидатов на проверку: 2.", text)
        self.assertIn("Проверено записей: 1 из 3", text)
        self.assertIn("Карточек отправлено: 1.", text)
        self.assertIn("Заблокировано: 50", text)
        self.assertIn("mc:qv:test", str(send.call_args.args[3]))

    def test_control_card_omits_error_details(self):
        cursor = {"version": cleanup.DEEP_REVIEW_VERSION, "status": "error", "offset": 4, "total": 10,
                  "error": "Telegram sendMessage (400): BUTTON_USER_INVALID"}
        text, markup = cleanup._deep_control_payload("test", self.stats, None, cursor)
        self.assertIn("Прервана", text)
        self.assertIn("Проверено записей: 4 из 10", text)
        self.assertNotIn("Причина остановки", text)
        self.assertNotIn("BUTTON_USER_INVALID", text)
        self.assertIn("mc:dv:test", str(markup))

    def test_profile_buttons_for_username_and_id(self):
        candidate = {"platform": "Telegram", "group_name": "Тест", "user_id": 123,
                     "display_name": "Алина", "button_key": "abc"}
        for url, expected in (("", "tg://user?id=123"), ("https://t.me/example", "https://t.me/example")):
            with patch.object(cleanup, "_bot_message", return_value={"message_id": 1}) as send:
                cleanup._candidate_message("token", "42", {**candidate, "profile_url": url})
            _, _, text, markup = send.call_args.args
            self.assertIn("ID: 123", text)
            self.assertNotIn("Профиль:", text)
            self.assertEqual(markup["inline_keyboard"][-1][0]["url"], expected)

    def test_rotating_control_disables_previous_keyboard(self):
        state = {"candidates": {}, "deep_control_cards": {"42:test": 10}}
        with patch.object(cleanup, "_load_state", return_value=state), \
             patch.object(cleanup, "_save_state"), \
             patch.object(cleanup, "_moderation_totals", return_value={}), \
             patch.object(cleanup, "_bot_message", return_value={"message_id": 20}), \
             patch.object(cleanup, "_bot_call") as call:
            result = cleanup._deep_status_message("token", "42", "test", stats=self.stats, final=True)
        self.assertEqual(result, 20)
        self.assertEqual(state["deep_control_cards"]["42:test"], 20)
        self.assertEqual(call.call_args.args[1], "editMessageReplyMarkup")
        self.assertEqual(call.call_args.args[2]["message_id"], 10)

    def test_selecting_quick_group_posts_a_fresh_card(self):
        for group in ("ghest_omska", "golosomska"):
            with self.subTest(group=group), patch.object(cleanup, "_answer_callback"), \
                 patch.object(cleanup, "_deep_status_message") as card:
                update = {"callback_query": {"id": "cb", "from": {"id": 7},
                    "data": f"mc:s:tg:{group}", "message": {"message_id": 10, "chat": {"id": 42}}}}
                self.assertTrue(cleanup.handle_member_cleanup_callback(update, "token", {"42"}, "7"))
                card.assert_called_once_with("token", "42", group, mode="quick", final=True)


if __name__ == "__main__":
    unittest.main()
