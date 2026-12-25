import tempfile
from contextlib import closing
import unittest
import sys
import sqlite3
from unittest.mock import Mock
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import smm_poiskovik_engagement_tracker as tracker
from smm_poiskovik_engagement_tracker import (
    AUDIENCES, init_db, unseen_posts,
    process_due_observations,
)



class VkCallTests(unittest.TestCase):
    @patch.object(tracker.requests, "get")
    def test_vk_call_returns_response_payload(self, mock_get):
        mock_response = Mock()
        mock_response.json.return_value = {"response": {"items": [1]}}
        mock_get.return_value = mock_response
        self.assertEqual(tracker.vk_call("token", "wall.get", count=1), {"items": [1]})

    @patch.object(tracker.requests, "get")
    def test_vk_call_handles_string_error_without_attribute_error(self, mock_get):
        mock_response = Mock()
        mock_response.json.return_value = {"error": "access denied"}
        mock_get.return_value = mock_response
        with self.assertRaisesRegex(RuntimeError, "access denied"):
            tracker.vk_call("token", "wall.get")

    @patch.object(tracker.requests, "get")
    def test_vk_call_rejects_response_without_response_field(self, mock_get):
        mock_response = Mock()
        mock_response.json.return_value = {"unexpected": "payload"}
        mock_get.return_value = mock_response
        with self.assertRaisesRegex(RuntimeError, "отсутствует поле response"):
            tracker.vk_call("token", "wall.get")


    @patch.object(tracker, "vk_call")
    def test_fetch_post_counters_accepts_items_envelope(self, mock_vk_call):
        mock_vk_call.return_value = {"items": [
            {"id": 123, "views": {"count": 9}, "likes": {"count": 2},
             "comments": {"count": 1}, "reposts": {"count": 0}}
        ]}
        audience = next(iter(AUDIENCES))
        counters = tracker.fetch_post_counters("token", audience, [123])
        self.assertEqual(counters[123]["views"], 9)
        self.assertEqual(counters[123]["likes"], 2)

    @patch.object(tracker, "vk_call")
    def test_missing_reactions_are_unknown(self, mock_vk_call):
        mock_vk_call.return_value = [{"id": 123, "views": {"count": 9}}]
        counters = tracker.fetch_post_counters("token", "golos", [123])
        self.assertEqual(counters[123]["views"], 9)
        self.assertIsNone(counters[123]["comments"])


class TrackerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "tracker.sqlite3"
        init_db(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def add_observation(self, audience, predicted_at):
        with closing(sqlite3.connect(self.db)) as db:
            db.execute(
                """INSERT INTO observations (
                    observation_id, audience, audience_name, member_posts_json,
                    member_ids_json, predicted_at, published_at, score, prediction, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (f"{audience}-{predicted_at}", audience, AUDIENCES[audience]["name"],
                 "[]", "[123]", predicted_at, predicted_at, 42.0, "НАБЛЮДАТЬ", predicted_at),
            )
            db.commit()

    def test_first_poll_bootstraps_without_evaluation(self):
        self.assertEqual(unseen_posts(self.db, "golos", [{"id": 1}, {"id": 2}]), [])
        self.assertEqual(unseen_posts(self.db, "golos", [{"id": 1}, {"id": 2}]), [])

    def test_new_posts_are_returned_once(self):
        unseen_posts(self.db, "golos", [{"id": 1}])
        self.assertEqual([p["id"] for p in unseen_posts(self.db, "golos", [{"id": 1}, {"id": 2}])], [2])
        self.assertEqual(unseen_posts(self.db, "golos", [{"id": 2}]), [])

    def test_due_one_hour_checkpoint_is_recorded(self):
        predicted_at = 10_000
        self.add_observation("golos", predicted_at)
        counters = {123: {"views": 100, "likes": 10, "comments": 2, "reposts": 1}}
        with patch.object(tracker, "fetch_post_counters", return_value=counters), patch.object(tracker, "log"):
            process_due_observations("token", self.db, now=predicted_at + 3600)
        with closing(sqlite3.connect(self.db)) as db:
            row = db.execute("SELECT completed_1h, score_at_1h, completed_3h FROM observations").fetchone()
        self.assertEqual(row[0], 1)
        self.assertAlmostEqual(row[1], (10 + 2 * 2 + 4 * 1) / 100)
        self.assertEqual(row[2], 0)

    def test_late_one_hour_checkpoint_is_marked_missed_not_completed(self):
        predicted_at = 10_000
        self.add_observation("golos", predicted_at)
        with patch.object(tracker, "fetch_post_counters") as fetch, patch.object(tracker, "log"):
            process_due_observations("token", self.db, now=predicted_at + 3600 + 601)
        with closing(sqlite3.connect(self.db)) as db:
            row = db.execute("SELECT completed_1h, missed_1h FROM observations").fetchone()
        self.assertEqual(row, (0, 1))
        fetch.assert_not_called()

    def test_partial_counter_response_does_not_complete_checkpoint(self):
        predicted_at = 10_000
        self.add_observation("golos", predicted_at)
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("UPDATE observations SET member_ids_json='[123,456]'")
            db.commit()
        counters = {123: {"views": 100, "likes": 10, "comments": 2, "reposts": 1}}
        with patch.object(tracker, "fetch_post_counters", return_value=counters), patch.object(tracker, "log"):
            process_due_observations("token", self.db, now=predicted_at + 3600)
        with closing(sqlite3.connect(self.db)) as db:
            row = db.execute("SELECT completed_1h, views_at_1h FROM observations").fetchone()
        self.assertEqual(row, (0, None))

    def test_checkpoint_uses_publication_not_detection(self):
        published_at = 10_000
        self.add_observation("golos", published_at)
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("UPDATE observations SET predicted_at=?", (published_at + 7200,))
            db.commit()
        counters = {123: {"views": 100, "likes": 1, "comments": 0, "reposts": 0}}
        with patch.object(tracker, "fetch_post_counters", return_value=counters), patch.object(tracker, "log"):
            process_due_observations("token", self.db, now=published_at + 10800)
        with closing(sqlite3.connect(self.db)) as db:
            row = db.execute("SELECT completed_1h, missed_1h, completed_3h FROM observations").fetchone()
        self.assertEqual(row, (0, 1, 1))

    def test_unscored_posts_are_still_measured(self):
        posts = [{"id": 1, "timestamp": 1000}, {"id": 2, "timestamp": 2000}]
        topics = [{"members": [posts[0]], "prediction": {"priority_score": 50}}]
        result = tracker.include_unscored_posts(posts, topics)
        self.assertEqual(len(result), 2)
        self.assertEqual(result[1]["members"][0]["id"], 2)
        self.assertEqual(result[1]["prediction"]["prediction"], "unscored")

    def test_twenty_four_hour_checkpoint_and_optional_reach(self):
        self.add_observation("golos", 10_000)
        counters = {123: {"views": 200, "likes": 4, "comments": 1, "reposts": 2}}
        reach = {"reach_total": 150, "reach_subscribers": 100, "reach_non_subscribers": 50}
        with patch.object(tracker, "fetch_post_counters", return_value=counters), \
             patch.object(tracker, "fetch_post_reach", return_value=reach), patch.object(tracker, "log"):
            process_due_observations("token", self.db, now=10_000 + 86400, stats_token="stats")
        with closing(sqlite3.connect(self.db)) as db:
            row = db.execute("SELECT completed_24h, views_at_24h, reach_non_subscribers_at_24h FROM observations").fetchone()
        self.assertEqual(row, (1, 200, 50))

    def test_unavailable_stats_does_not_block_public_counters(self):
        self.add_observation("golos", 10_000)
        counters = {123: {"views": 100, "likes": 1, "comments": 0, "reposts": 0}}
        with patch.object(tracker, "fetch_post_counters", return_value=counters), \
             patch.object(tracker, "fetch_post_reach", side_effect=RuntimeError("denied")), patch.object(tracker, "log"):
            process_due_observations("token", self.db, now=10_000 + 10800, stats_token="stats")
        with closing(sqlite3.connect(self.db)) as db:
            row = db.execute("SELECT completed_3h, reach_non_subscribers_at_3h FROM observations").fetchone()
        self.assertEqual(row, (1, None))

    def test_reach_parser_preserves_missing_values(self):
        self.assertEqual(tracker.parse_post_reach([{"post_id": 1, "reach_total": 90}], 1),
                         {"reach_total": 90, "reach_subscribers": None, "reach_non_subscribers": None})
        self.assertIsNone(tracker.parse_post_reach([{"post_id": 2}], 1))
        self.assertIsNone(tracker.parse_post_reach([{"post_id": 1, "reach_total": 2, "reach_subscribers": 5}], 1)["reach_non_subscribers"])

    def test_migration_backfills_only_single_post(self):
        self.add_observation("golos", 10_000)
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("UPDATE observations SET published_at=NULL, member_posts_json=?", ('[{"id":123,"timestamp":9000}]',))
            db.commit()
        init_db(self.db)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT published_at FROM observations").fetchone()[0], 9000)

    def test_target_audience_ids(self):
        self.assertEqual(AUDIENCES["golos"]["group_id"], 133335843)
        self.assertEqual(AUDIENCES["zhest"]["group_id"], 76091195)


if __name__ == "__main__":
    unittest.main()

