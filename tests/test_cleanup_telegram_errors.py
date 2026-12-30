import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import member_cleanup as cleanup


class TelegramErrorTests(unittest.TestCase):
    def test_api_error_reports_reason_without_token(self):
        token = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ_123456789"
        response = Mock(status_code=400)
        response.json.return_value = {"ok": False, "error_code": 400,
                                      "description": f"Bad Request: BUTTON_URL_INVALID {token}"}
        with patch.object(cleanup.requests, "post", return_value=response):
            with self.assertRaises(cleanup.TelegramAPIError) as caught:
                cleanup._bot_call(token, "sendMessage", {})
        self.assertIn("400", str(caught.exception))
        self.assertIn("BUTTON_URL_INVALID", str(caught.exception))
        self.assertNotIn(token, str(caught.exception))
        self.assertTrue(caught.exception.invalid_button_url())

    def test_network_exception_does_not_expose_request_url(self):
        token = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ_123456789"
        with patch.object(cleanup.requests, "post",
                          side_effect=cleanup.requests.exceptions.Timeout(f"bot{token}")):
            with self.assertRaises(cleanup.TelegramAPIError) as caught:
                cleanup._bot_call(token, "sendMessage", {})
        self.assertNotIn(token, str(caught.exception))
        self.assertIn("Timeout", str(caught.exception))

    def test_rate_limit_is_not_treated_as_invalid_link(self):
        response = Mock(status_code=429)
        response.json.return_value = {"ok": False, "error_code": 429,
                                      "description": "Too Many Requests",
                                      "parameters": {"retry_after": 15}}
        with patch.object(cleanup.requests, "post", return_value=response):
            with self.assertRaises(cleanup.TelegramAPIError) as caught:
                cleanup._bot_call("secret", "sendMessage", {})
        self.assertEqual(caught.exception.retry_after, 15)
        self.assertFalse(caught.exception.invalid_button_url())
        self.assertIn("15", str(caught.exception))

    def test_invalid_profile_link_falls_back_to_moderation_buttons(self):
        candidate = {"platform": "Telegram", "user_id": 123, "button_key": "abc"}
        error = cleanup.TelegramAPIError("sendMessage", 400, "Bad Request: BUTTON_URL_INVALID")
        with patch.object(cleanup, "_bot_message", side_effect=[error, {"message_id": 77}]) as send:
            self.assertEqual(cleanup._candidate_message("token", "42", candidate), 77)
        self.assertEqual(send.call_count, 2)
        _, _, text, markup = send.call_args.args
        self.assertIn("ID: 123", text)
        self.assertIn("недоступна", text)
        self.assertEqual(len(markup["inline_keyboard"]), 1)
        self.assertEqual(len(markup["inline_keyboard"][0]), 2)

    def test_invalid_user_button_falls_back_without_stopping_review(self):
        candidate = {"platform": "Telegram", "user_id": 123, "button_key": "abc"}
        error = cleanup.TelegramAPIError("sendMessage", 400, "Bad Request: BUTTON_USER_INVALID")
        with patch.object(cleanup, "_bot_message", side_effect=[error, {"message_id": 78}]) as send:
            self.assertEqual(cleanup._candidate_message("token", "42", candidate), 78)
        self.assertEqual(send.call_count, 2)
        markup = send.call_args.args[3]["inline_keyboard"]
        self.assertEqual(len(markup), 1)
        self.assertEqual(len(markup[0]), 2)

    def test_copy_name_is_available_when_public_username_is_missing(self):
        candidate = {"platform": "Telegram", "user_id": 123, "button_key": "abc",
                     "display_name": "Алина 🌸", "profile_url": "tg://user?id=123"}
        with patch.object(cleanup, "_bot_message", return_value={"message_id": 1}) as send:
            cleanup._candidate_message("token", "42", candidate)
        row = send.call_args.args[3]["inline_keyboard"][1]
        self.assertEqual(row[1], {"text": "📋 Копировать имя", "copy_text": {"text": "Алина 🌸"}})

    def test_copy_name_survives_rejected_profile_button(self):
        candidate = {"platform": "Telegram", "user_id": 123, "button_key": "abc",
                     "display_name": "Алина 🌸"}
        error = cleanup.TelegramAPIError("sendMessage", 400, "Bad Request: BUTTON_USER_INVALID")
        with patch.object(cleanup, "_bot_message", side_effect=[error, {"message_id": 2}]) as send:
            cleanup._candidate_message("token", "42", candidate)
        rows = send.call_args.args[3]["inline_keyboard"]
        self.assertEqual(rows[1][0]["copy_text"]["text"], "Алина 🌸")
        self.assertNotIn("url", rows[1][0])

    def test_public_profile_does_not_need_copy_button(self):
        candidate = {"platform": "Telegram", "user_id": 123, "button_key": "abc",
                     "display_name": "Алина", "profile_url": "https://t.me/example"}
        with patch.object(cleanup, "_bot_message", return_value={"message_id": 1}) as send:
            cleanup._candidate_message("token", "42", candidate)
        self.assertEqual(len(send.call_args.args[3]["inline_keyboard"][1]), 1)

    def test_other_errors_do_not_trigger_duplicate_send(self):
        candidate = {"platform": "Telegram", "user_id": 123, "button_key": "abc"}
        error = cleanup.TelegramAPIError("sendMessage", 403, "Forbidden")
        with patch.object(cleanup, "_bot_message", side_effect=error) as send:
            with self.assertRaises(cleanup.TelegramAPIError):
                cleanup._candidate_message("token", "42", candidate)
        self.assertEqual(send.call_count, 1)

    def test_partial_page_resumes_without_repeating_sent_cards(self):
        candidates = [{"key": str(i), "status": "pending", "reason_code": "profile_evidence"}
                      for i in (1, 2)]
        state = {"candidates": {c["key"]: c for c in candidates}}
        error = cleanup.TelegramAPIError("sendMessage", 429, "Too Many Requests", 10)
        with patch.object(cleanup, "_load_state", side_effect=lambda: state), \
             patch.object(cleanup, "_save_state"), \
             patch.object(cleanup, "_candidate_message", side_effect=[11, error, 22]) as send, \
             patch.object(cleanup.time, "sleep"):
            first = cleanup._create_review_page("42", candidates, skip_notified=True)
            with self.assertRaises(cleanup.TelegramAPIError):
                cleanup._send_review_page("token", "42", first)
            self.assertEqual(cleanup._review_page_sent_count(first), 1)
            second = cleanup._create_review_page("42", candidates, skip_notified=True)
            self.assertTrue(cleanup._send_review_page("token", "42", second))
            self.assertEqual(cleanup._review_page_sent_count(second), 1)
        self.assertEqual(send.call_count, 3)
        self.assertEqual([call.args[2]["key"] for call in send.call_args_list], ["1", "2", "2"])


if __name__ == "__main__":
    unittest.main()
