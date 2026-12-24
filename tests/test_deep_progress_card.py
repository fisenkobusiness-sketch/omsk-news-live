import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import deep_member_scan as deep
import member_cleanup as cleanup


class DeepProgressTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.paths = patch.multiple(deep, DATA_DIR=root, DB_FILE=root / "scan.sqlite3")
        self.paths.start()
        self.addCleanup(self.paths.stop)

    def test_existing_database_is_migrated_without_losing_progress(self):
        with deep.closing(sqlite3.connect(deep.DB_FILE)) as db:
            db.execute("CREATE TABLE jobs (group_key TEXT PRIMARY KEY, status TEXT NOT NULL, "
                       "next_allowed INTEGER NOT NULL DEFAULT 0, updated_at INTEGER NOT NULL)")
            db.execute("INSERT INTO jobs VALUES ('channel', 'paused', 0, 123)")
            db.commit()
        stats = deep.scan_stats("channel")
        self.assertEqual(stats["status"], "paused")
        self.assertIsNone(stats["member_total"])

    def test_member_count_is_saved_when_available(self):
        functions = SimpleNamespace(channels=SimpleNamespace(GetFullChannelRequest=lambda **kw: kw))
        client = Mock(return_value=SimpleNamespace(full_chat=SimpleNamespace(participants_count=8584)))
        with deep.closing(deep._connect()) as db:
            deep._ensure_job(db, "channel")
            deep._refresh_member_total(db, "channel", client, "entity", functions)
            self.assertEqual(deep._stats(db, "channel")["member_total"], 8584)
            client.side_effect = RuntimeError("unavailable")
            deep._refresh_member_total(db, "channel", client, "entity", functions)
            self.assertEqual(deep._stats(db, "channel")["member_total"], 8584)

    def test_progress_card_handles_missing_and_changing_totals(self):
        card = cleanup._format_deep_progress(7716, 8584)
        self.assertIn("7 716 из 8 584 (89,9%)", card)
        self.assertIn("868 (10,1%)", card)
        self.assertIn("неизвестен", cleanup._format_deep_progress(10, None))
        self.assertIn("неизвестен", cleanup._format_deep_progress(11, 10))
        self.assertIn("0 из 0", cleanup._format_deep_progress(0, 0))


if __name__ == "__main__":
    unittest.main()
