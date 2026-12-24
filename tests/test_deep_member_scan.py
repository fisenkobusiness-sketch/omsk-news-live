import json
import sys
import tempfile
import threading
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import deep_member_scan as deep


def result_for(users):
    return SimpleNamespace(
        participants=[SimpleNamespace(user_id=u.id) for u in users],
        users=users,
    )


class DeepScanTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.paths = patch.multiple(deep, DATA_DIR=root, DB_FILE=root / "scan.sqlite3")
        self.paths.start()
        self.addCleanup(self.paths.stop)

    def test_saturated_query_expands_and_deduplicates_profiles(self):
        users = [SimpleNamespace(id=i, first_name="Федор", last_name="", username="", access_hash=99)
                 for i in range(1, 201)]
        with deep.closing(deep._connect()) as db:
            deep._ensure_job(db, "channel")
            row = db.execute("SELECT id,query FROM queries WHERE group_key=? AND query=?",
                             ("channel", "ф")).fetchone()
            for _ in range(2):
                deep._record_result(db, "channel", row["id"], "ф", result_for(users),
                                    lambda u: ("nickname_review", "manual"))
            self.assertEqual(deep._stats(db, "channel")["profiles"], 200)
            self.assertIsNotNone(db.execute(
                "SELECT 1 FROM queries WHERE group_key=? AND query=?", ("channel", "фе")
            ).fetchone())
            path = deep._export_json(db, "channel")
        rows = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(len(rows), 200)
        self.assertNotIn("access_hash", rows[0])
        self.assertEqual(rows[0]["reason_code"], "nickname_review")

    def test_depth_limit_is_reported(self):
        users = [SimpleNamespace(id=i, first_name="a", last_name="", username="") for i in range(200)]
        with deep.closing(deep._connect()) as db, patch.object(deep, "MAX_DEPTH", 1):
            deep._ensure_job(db, "channel")
            row = db.execute("SELECT id FROM queries WHERE group_key=? AND query=?", ("channel", "a")).fetchone()
            deep._record_result(db, "channel", row["id"], "a", result_for(users), lambda u: None)
            self.assertEqual(deep._stats(db, "channel")["saturated"], 1)

    def test_rate_limit_keeps_pending_query_and_checkpoint(self):
        class FloodWaitError(Exception):
            seconds = 120

        client = Mock()
        client.is_user_authorized.return_value = True
        client.is_connected.return_value = True
        client.side_effect = FloodWaitError()
        telethon = ModuleType("telethon")
        telethon.functions = SimpleNamespace(channels=SimpleNamespace(GetParticipantsRequest=lambda **kw: kw))
        telethon.types = SimpleNamespace(ChannelParticipantsSearch=lambda **kw: kw)
        with patch.dict(sys.modules, {"telethon": telethon}):
            stats = deep.run_scan("channel", threading.Event(), lambda u: None, lambda: client, nullcontext)
        self.assertEqual(stats["status"], "rate_limited")
        self.assertGreater(stats["next_allowed"], 0)
        self.assertGreater(stats["pending"], 0)
        self.assertEqual(stats["done"], 0)
        client.disconnect.assert_called_once()

    def test_pause_and_reset_are_scoped_to_one_channel(self):
        telethon = ModuleType("telethon")
        telethon.functions = SimpleNamespace()
        telethon.types = SimpleNamespace()
        stop = threading.Event()
        stop.set()
        with patch.dict(sys.modules, {"telethon": telethon}):
            stats = deep.run_scan("first", stop, lambda u: None, Mock(), nullcontext)
        self.assertEqual(stats["status"], "paused")
        with deep.closing(deep._connect()) as db:
            deep._ensure_job(db, "second")
        deep.reset_scan("first")
        self.assertEqual(deep.scan_stats("first")["status"], "new")
        self.assertEqual(deep.scan_stats("second")["status"], "paused")


if __name__ == "__main__":
    unittest.main()
