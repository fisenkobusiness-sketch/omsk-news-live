import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import member_cleanup as cleanup


class NicknameSearchTests(unittest.TestCase):
    def test_search_deduplicates_and_only_accepts_participants(self):
        module = ModuleType("telethon")
        module.functions = SimpleNamespace(channels=SimpleNamespace(GetParticipantsRequest=lambda **kw: kw))
        module.types = SimpleNamespace(ChannelParticipantsSearch=lambda **kw: kw)
        result = SimpleNamespace(
            participants=[SimpleNamespace(user_id=1), SimpleNamespace(user_id=2)],
            users=[SimpleNamespace(id=1), SimpleNamespace(id=2), SimpleNamespace(id=3)],
        )
        client = Mock(return_value=result)
        seen = {1}
        details = {"search_count": 0}
        inspect = Mock()
        with patch.dict(sys.modules, {"telethon": module}), \
             patch.object(cleanup, "NICKNAME_SEARCH_TERMS", ("зайка", "киса")), \
             patch.object(cleanup.time, "sleep"):
            cleanup._search_nickname_members(client, "channel", seen, inspect, details)
        self.assertEqual(seen, {1, 2})
        self.assertEqual(details["search_count"], 1)
        inspect.assert_called_once_with(result.users[1])

    def test_search_stops_on_flood_wait(self):
        class FloodWaitError(Exception):
            pass

        module = ModuleType("telethon")
        module.functions = SimpleNamespace(channels=SimpleNamespace(GetParticipantsRequest=lambda **kw: kw))
        module.types = SimpleNamespace(ChannelParticipantsSearch=lambda **kw: kw)
        client = Mock(side_effect=FloodWaitError())
        details = {}
        with patch.dict(sys.modules, {"telethon": module}), patch.object(cleanup.time, "sleep"):
            cleanup._search_nickname_members(client, "channel", set(), Mock(), details)
        self.assertEqual(client.call_count, 1)
        self.assertIn("FloodWaitError", details["search_warning"])


if __name__ == "__main__":
    unittest.main()
