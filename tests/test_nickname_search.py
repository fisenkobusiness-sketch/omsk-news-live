import sys
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import member_cleanup as cleanup


class OrdinaryScanTests(unittest.TestCase):
    def test_quick_scan_uses_recent_join_limit(self):
        key = next(iter(cleanup.TELEGRAM_TARGETS))
        with patch.object(cleanup, "_scan_telegram", return_value=([], 0)) as scan:
            cleanup._scan_group("Telegram", key, {})
        self.assertEqual(scan.call_args.kwargs["recent_limit"], 200)

    def test_normal_scan_does_not_run_prefix_searches(self):
        channels = SimpleNamespace(GetFullChannelRequest=Mock(return_value="full"),
                                   GetParticipantsRequest=Mock())
        telethon = ModuleType("telethon")
        telethon.functions = SimpleNamespace(channels=channels)
        telethon.types = SimpleNamespace()
        external = ModuleType("external_sources")
        client = Mock()
        external._new_telegram_client = lambda: client
        lock = ModuleType("telegram_session_lock")
        lock.telegram_user_session_lock = nullcontext
        client.is_user_authorized.return_value = True
        client.is_connected.return_value = True
        client.get_entity.return_value = "channel"
        client.iter_participants.return_value = [SimpleNamespace(id=1, first_name="Оля")]
        client.return_value = SimpleNamespace(full_chat=SimpleNamespace(participants_count=10))
        details = {}
        with patch.dict(sys.modules, {"telethon": telethon, "external_sources": external,
                                      "telegram_session_lock": lock}), \
             patch.object(cleanup, "_recent_telegram_members", return_value={}):
            _, count = cleanup._scan_telegram("channel", "Канал", details)
        self.assertEqual(count, 1)
        self.assertEqual(details["search_count"], 0)
        channels.GetParticipantsRequest.assert_not_called()


if __name__ == "__main__":
    unittest.main()
