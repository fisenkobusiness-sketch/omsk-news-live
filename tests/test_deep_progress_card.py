import sqlite3
from contextlib import nullcontext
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

    def test_channel_entity_is_used_when_full_count_is_missing(self):
        functions = SimpleNamespace(channels=SimpleNamespace(GetFullChannelRequest=lambda **kw: kw))
        client = Mock(return_value=SimpleNamespace(full_chat=SimpleNamespace(participants_count=None),
                                                     chats=[]))
        entity = SimpleNamespace(id=1, participants_count=1234)
        with deep.closing(deep._connect()) as db:
            deep._ensure_job(db, "channel")
            deep._refresh_member_total(db, "channel", client, entity, functions)
            self.assertEqual(deep._stats(db, "channel")["member_total"], 1234)

    def test_returned_channel_can_supply_count(self):
        functions = SimpleNamespace(channels=SimpleNamespace(GetFullChannelRequest=lambda **kw: kw))
        client = Mock(return_value=SimpleNamespace(full_chat=SimpleNamespace(participants_count=None),
                     chats=[SimpleNamespace(id=1, participants_count=4321)]))
        with deep.closing(deep._connect()) as db:
            deep._ensure_job(db, "channel")
            deep._refresh_member_total(db, "channel", client, SimpleNamespace(id=1), functions)
            self.assertEqual(deep._stats(db, "channel")["member_total"], 4321)

    def test_status_uses_live_phase_instead_of_old_paused_record(self):
        with patch.dict(cleanup.TELEGRAM_TARGETS, {"channel": "Канал"}):
            stats = {"status": "paused", "profiles": 7716, "member_total": 8584}
            for phase, label in (("starting", "Запускается"), ("running", "Выполняется"),
                                 ("stopping", "Останавливается")):
                text, markup = cleanup._deep_status_payload("channel", stats, phase)
                self.assertIn(label, text)
                self.assertIn("89,9%", text)
                if phase == "stopping":
                    self.assertEqual(markup["inline_keyboard"], [])
                else:
                    self.assertIn("mc:dp:", markup["inline_keyboard"][0][0]["callback_data"])

    def test_all_saved_states_have_distinct_statuses(self):
        with patch.dict(cleanup.TELEGRAM_TARGETS, {"channel": "Канал"}):
            titles = set()
            for status in ("new", "paused", "running", "rate_limited", "completed", "limit", "error"):
                text, _ = cleanup._deep_status_payload(
                    "channel", {"status": status, "profiles": 10, "member_total": 20}
                )
                titles.add(text.splitlines()[0])
                self.assertIn("50,0%", text)
            self.assertEqual(len(titles), 7)


    def test_scan_publishes_count_before_periodic_progress(self):
        import threading
        import types
        stop = threading.Event()
        client = Mock()
        client.is_user_authorized.return_value = True
        client.is_connected.return_value = True
        client.get_entity.return_value = SimpleNamespace(id=1, participants_count=12)

        def request(kind):
            if kind == "full":
                return SimpleNamespace(full_chat=SimpleNamespace(participants_count=15), chats=[])
            stop.set()
            return SimpleNamespace(participants=[], users=[])

        client.side_effect = request
        telethon = types.ModuleType("telethon")
        telethon.functions = SimpleNamespace(channels=SimpleNamespace(
            GetFullChannelRequest=lambda **kw: "full",
            GetParticipantsRequest=lambda **kw: "participants"))
        telethon.types = SimpleNamespace(ChannelParticipantsSearch=lambda **kw: kw)
        progress = Mock()
        with patch.dict(sys.modules, {"telethon": telethon}), \
             patch.object(deep.time, "sleep"):
            result = deep.run_scan("channel", stop, lambda user: None, lambda: client,
                                   nullcontext, progress=progress)
        self.assertEqual(result["status"], "paused")
        self.assertEqual(result["member_total"], 15)
        self.assertEqual(progress.call_args_list[0].args[0]["member_total"], 15)
        self.assertEqual(progress.call_args_list[0].args[0]["status"], "running")


if __name__ == "__main__":
    unittest.main()
