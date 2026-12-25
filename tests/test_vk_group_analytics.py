import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from vk_group_analytics import collect_community_stats, normalize_period, resolve_communities, save_periods


class GroupAnalyticsTests(unittest.TestCase):
    def test_normalizes_and_preserves_unknowns(self):
        row = normalize_period({
            "period_from": 10, "period_to": 20,
            "reach": {"reach": 100, "reach_subscribers": 70},
            "visitors": {"visitors": 8, "views": 12},
            "activity": {"subscribed": 3, "unsubscribed": 0, "copies": 2},
        })
        self.assertEqual(row["reach_non_subscribers"], 30)
        self.assertEqual(row["unsubscribed"], 0)
        self.assertEqual(row["reposts"], 2)
        self.assertIsNone(row["likes"])
        self.assertIsNone(normalize_period({"period_from": 1}))
        self.assertIsNone(normalize_period({"period_from": 1, "period_to": 2,
                                           "reach": {"reach": 1, "reach_subscribers": 2}})["reach_non_subscribers"])

    def test_refresh_updates_same_day_and_keeps_raw(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "stats.sqlite3"
            for count in (1, 4):
                save_periods(path, 42, "Test", [{"period_from": 10, "period_to": 20,
                             "activity": {"subscribed": count}, "extra": "kept"}], 30)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT count(*), subscribed FROM vk_community_daily").fetchone(), (1, 4))
                self.assertIn("kept", db.execute("SELECT raw_json FROM vk_community_daily").fetchone()[0])

    def test_failure_does_not_stop_other_groups_or_expose_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = Mock(side_effect=[RuntimeError("secret denied"),
                                    [{"period_from": 10, "period_to": 20}]])
            messages = []
            collect_community_stats("secret", {"a": {"group_id": 1, "name": "A"},
                                             "b": {"group_id": 2, "name": "B"}},
                                    Path(tmp) / "stats.db", api, messages.append, now=1000000)
            self.assertEqual(api.call_count, 2)
            self.assertNotIn("secret", " ".join(messages))
            self.assertEqual(api.call_args.kwargs["group_id"], 2)

    def test_resolves_configured_groups_and_deduplicates_ids(self):
        configured = {"a": {"screen_name": "a", "label": "A"},
                      "b": {"screen_name": "b", "label": "B"}}
        api = Mock(return_value={"groups": [{"id": 1, "screen_name": "a"},
                                             {"id": 2, "screen_name": "b"}]})
        groups = resolve_communities(configured, {"original": {"group_id": 1, "name": "A"}},
                                     "token", api, lambda _: None)
        self.assertEqual({v["group_id"] for v in groups.values()}, {1, 2})
        self.assertEqual(len(groups), 2)


if __name__ == "__main__":
    unittest.main()
