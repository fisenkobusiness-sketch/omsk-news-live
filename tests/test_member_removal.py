import sys
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import member_cleanup as cleanup


class ParticipantLeft:
    pass


class ParticipantBanned:
    def __init__(self, left):
        self.left = left


class ParticipantAdmin:
    pass


class ParticipantCreator:
    pass


class BannedRights:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class InputPeerUser:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class RemovalTests(unittest.TestCase):
    def run_removal(self, participant):
        client = Mock()
        client.is_user_authorized.return_value = True
        client.is_connected.return_value = True
        client.get_entity.return_value = "channel"
        client.return_value = SimpleNamespace(participant=participant)
        external = ModuleType("external_sources")
        external._new_telegram_client = lambda: client
        lock = ModuleType("telegram_session_lock")
        lock.telegram_user_session_lock = nullcontext
        telethon = ModuleType("telethon")
        telethon.functions = SimpleNamespace(channels=SimpleNamespace(
            GetParticipantRequest=lambda **kw: ("get", kw),
            EditBannedRequest=lambda **kw: ("ban", kw),
        ))
        telethon.types = SimpleNamespace(
            ChannelParticipantLeft=ParticipantLeft, ChannelParticipantBanned=ParticipantBanned,
            ChannelParticipantAdmin=ParticipantAdmin, ChannelParticipantCreator=ParticipantCreator,
            ChatBannedRights=BannedRights,
        )
        tl_types = ModuleType("telethon.tl.types")
        tl_types.InputPeerUser = InputPeerUser
        modules = {"external_sources": external, "telegram_session_lock": lock,
                   "telethon": telethon, "telethon.tl.types": tl_types}
        with patch.dict(sys.modules, modules):
            try:
                cleanup._remove_candidate({"platform": "Telegram", "group_key": "channel", "user_id": 123, "access_hash": 456})
            finally:
                client.disconnect.assert_called_once()
        return client

    def test_member_is_checked_before_removal(self):
        client = self.run_removal(object())
        self.assertEqual(client.call_count, 2)
        request = client.call_args.args[0]
        self.assertEqual(request[0], "ban")
        self.assertTrue(request[1]["banned_rights"].view_messages)
        self.assertEqual(request[1]["banned_rights"].until_date, 0)
        client.kick_participant.assert_not_called()

    def test_left_member_is_not_removed(self):
        with self.assertRaisesRegex(RuntimeError, "уже не состоит"):
            self.run_removal(ParticipantLeft())

    def test_admin_is_not_banned(self):
        with self.assertRaisesRegex(RuntimeError, "администратора"):
            self.run_removal(ParticipantAdmin())

    def test_banned_and_left_member_is_not_removed(self):
        with self.assertRaisesRegex(RuntimeError, "уже не состоит"):
            self.run_removal(ParticipantBanned(True))


class CandidateButtonTests(unittest.TestCase):
    def test_labels_and_callbacks(self):
        with patch.object(cleanup, "_bot_message", return_value={"message_id": 1}) as send:
            cleanup._candidate_message("token", "chat", {"button_key": "abc"})
        buttons = send.call_args.args[3]["inline_keyboard"][0]
        self.assertEqual(buttons[0], {"text": "🚫 Забанить", "callback_data": "mc:b:abc"})
        self.assertEqual(buttons[1], {"text": "✅ Оставить", "callback_data": "mc:i:abc"})


if __name__ == "__main__":
    unittest.main()
