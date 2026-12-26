import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import member_cleanup as cleanup


def name(user_id):
    return {"platform": "Telegram", "group_key": "test", "group_name": "Тест",
            "user_id": user_id, "display_name": "Оля Зайка",
            "profile_url": "", "reason_code": "nickname_review", "reason": "Ник"}


class DeepReviewTests(unittest.TestCase):
    def setUp(self):
        self.state = {"candidates": {}, "batches": {}}
        self.patches = [
            patch.dict(cleanup.TELEGRAM_TARGETS, {"test": "Тест"}),
            patch.object(cleanup, "_load_state", side_effect=lambda: self.state),
            patch.object(cleanup, "_save_state"),
            patch.object(cleanup, "_bot_message", return_value={"message_id": 42}),
            patch.object(cleanup, "_deep_status_message"),
            patch("deep_member_scan.scan_stats", return_value={"profiles": 3}),
            patch.object(cleanup, "_send_review_page", return_value=True),
            patch.object(cleanup, "DEEP_REVIEW_BATCH", 1),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    def test_deep_review_requests_all_names_with_possible_photos(self):
        items = [
            {**name(1), "photo_visible": True},
            {**name(2), "display_name": "Елена Морозова", "photo_visible": True},
            {**name(3), "photo_visible": False},
            {**name(4), "display_name": "Катенька", "photo_visible": None},
        ]
        checked = []
        def enrich(candidates, **kwargs):
            self.assertTrue(kwargs["review_all"])
            checked.extend(item["user_id"] for item in candidates)
            return [], {"checked": len(candidates)}
        with patch("deep_member_scan.get_candidates", return_value=items), \
             patch.object(cleanup, "_enrich_profile_candidates", side_effect=enrich):
            cleanup._show_deep_candidates("token", "123", "test")
        self.assertEqual(checked, [1, 2, 4])
        self.assertEqual(self.state["deep_review"]["test"]["total"], 3)

    def test_quick_review_never_reads_deep_candidates_or_cursor(self):
        self.state["quick_collections"] = {"test": {"items": [name(1), name(2)]}}
        self.state["deep_review"] = {"test": {"version": cleanup.DEEP_REVIEW_VERSION,
                                               "reviewed_ids": [1, 2, 3]}}
        checked = []
        def enrich(items, **kwargs):
            checked.extend(item["user_id"] for item in items)
            return [], {}
        with patch("deep_member_scan.get_candidates", side_effect=AssertionError("deep queue used")), \
             patch.object(cleanup, "_control_views"), \
             patch.object(cleanup, "_enrich_profile_candidates", side_effect=enrich):
            cleanup._show_deep_candidates("token", "123", "test", "quick")
        self.assertEqual(checked, [1, 2])
        self.assertEqual(self.state["quick_review"]["test"]["reviewed_ids"], [1, 2])
        self.assertEqual(self.state["deep_review"]["test"]["reviewed_ids"], [1, 2, 3])

    def test_old_review_is_rechecked_with_new_rules(self):
        self.state["deep_review"] = {"test": {"version": 4, "status": "completed",
                                            "reviewed_ids": [1], "offset": 1}}
        with patch("deep_member_scan.get_candidates", return_value=[name(1)]), \
             patch.object(cleanup, "_enrich_profile_candidates", return_value=([], {})) as enrich:
            cleanup._show_deep_candidates("token", "123", "test")
        self.assertEqual(enrich.call_count, 1)
        self.assertEqual(self.state["deep_review"]["test"]["version"], cleanup.DEEP_REVIEW_VERSION)

    def test_old_completed_review_can_be_started_again(self):
        stats = {"status": "completed", "profiles": 10, "member_total": 10}
        old = {"status": "completed", "source_profiles": 10, "offset": 4, "total": 4}
        text, keyboard = cleanup._deep_control_payload("test", stats, None, old)
        self.assertIn("Не запускалась", text)
        self.assertIn("mc:dv:test", str(keyboard))

    def test_incremental_review_resumes_without_rechecking_previous_names(self):
        checked = []

        def enrich(items, **kwargs):
            checked.extend(item["user_id"] for item in items)
            if checked == [1, 2]:
                cleanup._DEEP_REVIEW_STOP.set()
            matches = [{**item, "reason_code": "profile_evidence"} for item in items
                       if item["user_id"] != 2]
            return matches, {"checked": len(items)}

        with patch("deep_member_scan.get_candidates", return_value=[name(i) for i in (1, 2, 3)]), \
             patch.object(cleanup, "_enrich_profile_candidates", side_effect=enrich):
            cleanup._show_deep_candidates("token", "123", "test")
            self.assertEqual(self.state["deep_review"]["test"]["offset"], 2)
            self.assertEqual(self.state["deep_review"]["test"]["status"], "paused")
            cleanup._show_deep_candidates("token", "123", "test")
        self.assertEqual(checked, [1, 2, 3])
        self.assertEqual(self.state["deep_review"]["test"]["offset"], 3)
        self.assertEqual(len(self.state["review_pages"]), 2)

    def test_new_names_do_not_reset_or_shift_previous_review(self):
        checked = []
        def enrich(items, **kwargs):
            checked.extend(item["user_id"] for item in items)
            return [], {}
        with patch("deep_member_scan.get_candidates", side_effect=[
                [name(10), name(20)], [name(1), name(10), name(20), name(30)]]), \
             patch.object(cleanup, "_enrich_profile_candidates", side_effect=enrich):
            cleanup._show_deep_candidates("token", "123", "test")
            cleanup._show_deep_candidates("token", "123", "test")
        self.assertEqual(checked, [10, 20, 1, 30])
        self.assertEqual(self.state["deep_review"]["test"]["offset"], 4)

    def test_automatically_processes_all_batches_without_another_click(self):
        checked = []

        def enrich(items, **kwargs):
            checked.extend(item["user_id"] for item in items)
            return [], {"checked": len(items)}

        with patch("deep_member_scan.get_candidates", return_value=[name(i) for i in range(1, 92)]), \
             patch.object(cleanup, "_enrich_profile_candidates", side_effect=enrich):
            cleanup._show_deep_candidates("token", "123", "test")
        self.assertEqual(len(checked), 91)
        self.assertEqual(self.state["deep_review"]["test"]["status"], "completed")
        self.assertEqual(self.state["deep_review"]["test"]["offset"], 91)

    def test_unavailable_profile_keeps_cursor_for_retry(self):
        with patch("deep_member_scan.get_candidates", return_value=[name(1)]), \
             patch.object(cleanup, "_enrich_profile_candidates",
                          side_effect=[([name(1)], {"unavailable": 1}),
                                       ([{**name(1), "reason_code": "profile_evidence"}], {"checked": 1})]):
            cleanup._show_deep_candidates("token", "123", "test")
            self.assertEqual(self.state["deep_review"]["test"]["offset"], 0)
            cleanup._show_deep_candidates("token", "123", "test")
        self.assertEqual(self.state["deep_review"]["test"]["offset"], 1)

    def test_deleted_accounts_are_offered_once_when_snapshot_changes(self):
        deleted = {**name(1), "reason_code": "deleted"}
        with patch("deep_member_scan.get_candidates", side_effect=[[deleted], [deleted, name(2)]]), \
             patch.object(cleanup, "_enrich_profile_candidates", return_value=([], {})), \
             patch.object(cleanup, "_create_deleted_batch", return_value="batch") as batch, \
             patch.object(cleanup, "_bind_deleted_batch_message"):
            cleanup._show_deep_candidates("token", "123", "test")
            cleanup._show_deep_candidates("token", "123", "test")
        self.assertEqual(batch.call_count, 1)


if __name__ == "__main__":
    unittest.main()
