import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import member_cleanup as cleanup


class ReviewPageTests(unittest.TestCase):
    def test_quick_scan_updates_one_status_card(self):
        def scan(platform, group, details):
            details["_progress"]("collecting", {"found": 50, "total": 100})
            details["_profile_pool"] = [{"user_id": 1}]
            return [], 50

        def enrich(found, probes, *, quick, progress):
            progress({"processed": 0, "total": 1})
            return [], {"checked": 1}

        with patch.object(cleanup, "_scan_group", side_effect=scan), \
             patch.object(cleanup, "_enrich_profile_candidates", side_effect=enrich), \
             patch.object(cleanup, "_store_candidates", return_value=([], [])), \
             patch.object(cleanup, "_record_coverage"), \
             patch.object(cleanup, "_bot_message", return_value={"message_id": 42}) as send, \
             patch.object(cleanup, "_bot_call") as edit:
            cleanup._scan_and_report("token", "123", "Telegram", next(iter(cleanup.TELEGRAM_TARGETS)))
        send.assert_called_once()
        texts = [call.args[2]["text"] for call in edit.call_args_list]
        self.assertTrue(any("Проверено профилей: 0 из 1" in text for text in texts))
        self.assertIn("Проверено профилей: 1", texts[-1])

    def test_pending_cards_can_be_sent_again_and_paged(self):
        candidates = [
            {"key": str(i), "status": "pending", "notified_at": 123}
            for i in range(23)
        ]
        state = {"candidates": {c["key"]: c for c in candidates}, "batches": {}}
        with patch.object(cleanup, "_load_state", side_effect=lambda: state), \
             patch.object(cleanup, "_save_state"), \
             patch.object(cleanup, "_candidate_message", return_value=42) as send, \
             patch.object(cleanup, "_bot_message") as message, \
             patch.object(cleanup.time, "sleep"):
            key = cleanup._create_review_page("123", candidates)
            cleanup._send_review_page("token", "123", key)
            self.assertEqual(send.call_count, cleanup.REVIEW_PAGE_SIZE)
            self.assertEqual(message.call_args.args[3]["inline_keyboard"][0][0]["callback_data"], f"mc:n:{key}")
            state["candidates"]["21"]["status"] = "excluded"
            cleanup._send_review_page("token", "123", key)
            self.assertEqual(send.call_count, 22)
            self.assertEqual(state["candidates"]["22"]["telegram_message_id"], 42)
            cleanup._send_review_page("token", "123", key)
            self.assertEqual(send.call_count, 22)

    def test_manual_scan_reopens_previously_notified_pending_cards(self):
        candidate = {"key": "old", "status": "pending", "notified_at": 123, "reason_code": "suspicious"}
        with patch.object(cleanup, "_scan_group", return_value=([], 1)), \
             patch.object(cleanup, "_store_candidates", return_value=([], [candidate])), \
             patch.object(cleanup, "_record_coverage"), \
             patch.object(cleanup, "_bot_call"), \
             patch.object(cleanup, "_bot_message"), \
             patch.object(cleanup, "_create_review_page", return_value="page") as create, \
             patch.object(cleanup, "_send_review_page") as send:
            key = next(iter(cleanup.TELEGRAM_TARGETS))
            cleanup._scan_and_report("token", "123", "Telegram", key)
            create.assert_called_once_with("123", [candidate])
            send.assert_called_once_with("token", "123", "page")

    def test_weak_nicknames_are_not_returned_or_stored(self):
        weak = {"key": "weak", "status": "pending", "reason_code": "nickname_review"}
        strong = {"key": "strong", "status": "pending", "reason_code": "profile_evidence"}
        with patch.object(cleanup, "_scan_group", return_value=([weak, strong], 2)), \
             patch.object(cleanup, "_enrich_profile_candidates", return_value=([weak, strong], {"checked": 1})), \
             patch.object(cleanup, "_store_candidates", return_value=([], [strong])) as store, \
             patch.object(cleanup, "_record_coverage"), \
             patch.object(cleanup, "_bot_call"), \
             patch.object(cleanup, "_bot_message") as message, \
             patch.object(cleanup, "_create_review_page", return_value="page"), \
             patch.object(cleanup, "_send_review_page") as send:
            key = next(iter(cleanup.TELEGRAM_TARGETS))
            cleanup._scan_and_report("token", "123", "Telegram", key)
            store.assert_called_once_with([strong])
            send.assert_called_once_with("token", "123", "page")
            self.assertNotIn("слабые", str(message.call_args).lower())
            self.assertNotIn("Ники без", str(message.call_args))

    def test_old_weak_telegram_cards_are_skipped(self):
        candidate = {"key": "weak", "status": "pending", "platform": "Telegram",
                     "reason_code": "nickname_review"}
        state = {"candidates": {"weak": candidate}}
        with patch.object(cleanup, "_load_state", side_effect=lambda: state), \
             patch.object(cleanup, "_save_state"), \
             patch.object(cleanup, "_candidate_message") as send, \
             patch.object(cleanup, "_bot_message"):
            key = cleanup._create_review_page("123", [candidate])
            cleanup._send_review_page("token", "123", key)
            send.assert_not_called()

    def test_page_cannot_be_used_in_another_chat(self):
        state = {"candidates": {"1": {"key": "1", "status": "pending"}}}
        with patch.object(cleanup, "_load_state", side_effect=lambda: state), \
             patch.object(cleanup, "_save_state"), \
             patch.object(cleanup, "_candidate_message") as send, \
             patch.object(cleanup, "_bot_message"):
            key = cleanup._create_review_page("123", [state["candidates"]["1"]])
            cleanup._send_review_page("token", "999", key)
            send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
