import json
import sqlite3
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

    def fake_telegram(self, handler):
        client = Mock(side_effect=handler)
        client.is_user_authorized.return_value = True
        client.is_connected.return_value = True
        client.get_entity.return_value = "channel"
        telethon = ModuleType("telethon")
        telethon.functions = SimpleNamespace(channels=SimpleNamespace(GetParticipantsRequest=lambda **kw: kw))
        telethon.types = SimpleNamespace(ChannelParticipantsSearch=lambda **kw: kw)
        return client, telethon

    def test_pagination_resumes_without_losing_existing_profiles(self):
        stop = threading.Event()
        users = [SimpleNamespace(id=i, first_name="Имя", last_name="", username="") for i in range(1, 5)]
        offsets = []

        def page(request):
            offset = request["offset"]
            offsets.append(offset)
            if offset == 0:
                stop.set()
            return result_for(users[offset:offset + 2])

        client, telethon = self.fake_telegram(page)

        def total(db, key, *_):
            db.execute("UPDATE jobs SET member_total=4 WHERE group_key=?", (key,))
            db.commit()

        with patch.dict(sys.modules, {"telethon": telethon}), \
             patch.object(deep, "_refresh_member_total", side_effect=total), \
             patch.object(deep, "REQUEST_GAP", 0):
            first = deep.run_scan("channel", stop, lambda u: None, lambda: client, nullcontext)
            self.assertEqual((first["status"], first["profiles"], first["page_offset"]), ("paused", 2, 2))
            stop.clear()
            second = deep.run_scan("channel", stop, lambda u: None, lambda: client, nullcontext)
        self.assertEqual(offsets, [0, 2])
        self.assertEqual((second["status"], second["profiles"], second["page_state"]), ("completed", 4, "complete"))

    def test_repeated_page_falls_back_to_saved_name_queue(self):
        users = [SimpleNamespace(id=i, first_name="Федор", last_name="", username="") for i in (1, 2)]
        client, telethon = self.fake_telegram(lambda request: result_for(users))
        with patch.dict(sys.modules, {"telethon": telethon}), \
             patch.object(deep, "_refresh_member_total"), \
             patch.object(deep, "REQUEST_GAP", 0), patch.object(deep, "RESULT_LIMIT", 2), \
             patch.object(deep, "MAX_QUERIES", 3):
            stats = deep.run_scan("channel", threading.Event(), lambda u: None, lambda: client, nullcontext)
        self.assertEqual(stats["page_state"], "partial")
        self.assertEqual(stats["profiles"], 2)
        self.assertEqual(stats["status"], "limit")
        self.assertGreater(stats["pending"], 0)

    def test_permission_error_does_not_trigger_alternative_search(self):
        class ChatAdminRequiredError(Exception):
            pass

        client, telethon = self.fake_telegram(lambda request: (_ for _ in ()).throw(ChatAdminRequiredError()))
        with patch.dict(sys.modules, {"telethon": telethon}), patch.object(deep, "_refresh_member_total"):
            with self.assertRaises(ChatAdminRequiredError):
                deep.run_scan("channel", threading.Event(), lambda u: None, lambda: client, nullcontext)
        stats = deep.scan_stats("channel")
        self.assertEqual(stats["status"], "error")
        self.assertEqual(stats["page_state"], "new")
        self.assertEqual(client.call_count, 1)

    def test_query_limit_can_resume_in_a_new_run(self):
        client, telethon = self.fake_telegram(lambda request: result_for([]))
        with deep.closing(deep._connect()) as db:
            deep._ensure_job(db, "channel")
            deep._disable_paging(db, "channel")
        with patch.dict(sys.modules, {"telethon": telethon}), \
             patch.object(deep, "_refresh_member_total"), \
             patch.object(deep, "REQUEST_GAP", 0), patch.object(deep, "MAX_QUERIES", 2):
            first = deep.run_scan("channel", threading.Event(), lambda u: None, lambda: client, nullcontext)
            second = deep.run_scan("channel", threading.Event(), lambda u: None, lambda: client, nullcontext)
        self.assertEqual((first["status"], first["done"]), ("limit", 2))
        self.assertEqual((second["status"], second["done"]), ("limit", 4))

    def test_observed_continuations_are_prioritized_without_dropping_others(self):
        users = [SimpleNamespace(id=i, first_name="Федор", last_name="", username="") for i in (1, 2)]
        with deep.closing(deep._connect()) as db, patch.object(deep, "RESULT_LIMIT", 2):
            deep._ensure_job(db, "channel")
            row = db.execute("SELECT id FROM queries WHERE group_key=? AND query=?", ("channel", "ф")).fetchone()
            deep._record_result(db, "channel", row["id"], "ф", result_for(users), lambda u: None)
            priorities = dict(db.execute("SELECT query,priority FROM queries WHERE group_key=?", ("channel",)))
        self.assertEqual(priorities["фе"], 0)
        self.assertEqual(priorities["фя"], 1)

    def test_legacy_checkpoint_migrates_without_losing_profiles(self):
        with deep.closing(sqlite3.connect(deep.DB_FILE)) as db:
            db.execute("CREATE TABLE jobs (group_key TEXT PRIMARY KEY, status TEXT NOT NULL, "
                       "next_allowed INTEGER NOT NULL DEFAULT 0, updated_at INTEGER NOT NULL, member_total INTEGER)")
            db.execute("INSERT INTO jobs VALUES ('channel','paused',0,1,20)")
            db.execute("CREATE TABLE queries (id INTEGER PRIMARY KEY AUTOINCREMENT, group_key TEXT NOT NULL, "
                       "query TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending', UNIQUE(group_key,query))")
            db.execute("INSERT INTO queries(group_key,query,state) VALUES ('channel','а','done')")
            db.commit()
        with deep.closing(deep._connect()) as db:
            stats = deep._stats(db, "channel")
            row = db.execute("SELECT priority FROM queries WHERE group_key='channel'").fetchone()
        self.assertEqual((stats["page_state"], stats["page_offset"], stats["done"]), ("new", 0, 1))
        self.assertEqual(row["priority"], 1)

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
