import sys
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import member_cleanup as cleanup


class Left:
    pass


class Banned:
    def __init__(self, left):
        self.left = left


class UserNotParticipantError(Exception):
    pass


def fake_telethon():
    module = ModuleType("telethon")
    module.functions = SimpleNamespace(channels=SimpleNamespace(
        GetFullChannelRequest=lambda channel: ("full", channel),
        GetParticipantRequest=lambda **kw: ("get", kw["participant"]),
    ))
    module.types = SimpleNamespace(ChannelParticipantLeft=Left, ChannelParticipantBanned=Banned)
    return module


class PresenceTests(unittest.TestCase):
    def test_quick_scan_uses_telegram_participant_list(self):
        users = [SimpleNamespace(id=i, first_name="Имя", last_name="", username="", photo=None)
                 for i in range(1, 201)]
        client = Mock()
        client.is_user_authorized.return_value = True
        client.is_connected.return_value = True
        client.get_entity.return_value = "channel"
        client.return_value = SimpleNamespace(full_chat=SimpleNamespace(participants_count=65000))
        client.iter_participants.return_value = iter(users)
        external = ModuleType("external_sources")
        external._new_telegram_client = lambda: client
        lock = ModuleType("telegram_session_lock")
        lock.telegram_user_session_lock = nullcontext
        details = {}
        with patch.dict(sys.modules, {"telethon": fake_telethon(), "external_sources": external,
                                      "telegram_session_lock": lock}), \
             patch.object(cleanup, "_recent_telegram_members") as log, \
             patch.object(cleanup, "_telegram_reason", return_value=None):
            _, count = cleanup._scan_telegram("channel", "Канал", details, recent_limit=200)
        client.iter_participants.assert_called_once_with("channel", limit=200)
        log.assert_not_called()
        self.assertEqual(count, 200)
        self.assertEqual(details["list_count"], 200)

    def test_historical_weak_candidates_are_checked(self):
        users = {i: SimpleNamespace(id=i, first_name="Имя 💗", last_name="", username="")
                 for i in (1, 2)}
        client = Mock()
        client.is_user_authorized.return_value = True
        client.is_connected.return_value = True
        client.get_entity.return_value = "channel"
        client.iter_participants.return_value = []

        def request(req):
            kind, value = req
            if kind == "full":
                return SimpleNamespace(full_chat=SimpleNamespace(participants_count=10))
            if value.id == 1:
                raise UserNotParticipantError()
            return SimpleNamespace(participant=object())

        client.side_effect = request
        external = ModuleType("external_sources")
        external._new_telegram_client = lambda: client
        lock = ModuleType("telegram_session_lock")
        lock.telegram_user_session_lock = nullcontext
        modules = {"telethon": fake_telethon(), "external_sources": external,
                   "telegram_session_lock": lock}
        details = {}
        with patch.dict(sys.modules, modules), \
             patch.object(cleanup, "_recent_telegram_members", return_value=users), \
             patch.object(cleanup, "_telegram_reason", return_value=("nickname_review", "manual")), \
             patch.object(cleanup, "_mark_candidate_absent") as mark, \
             patch.object(cleanup.time, "sleep"):
            found, _ = cleanup._scan_telegram("channel", "Канал", details)
        mark.assert_called_once_with("Telegram:channel:1")
        self.assertEqual([item["user_id"] for item in found], [2])
        self.assertEqual(details["log_count"], 1)

    def test_unknown_error_is_not_treated_as_absence(self):
        client = Mock(side_effect=RuntimeError("network"))
        with patch.dict(sys.modules, {"telethon": fake_telethon()}):
            with self.assertRaisesRegex(RuntimeError, "network"):
                cleanup._current_telegram_participant(client, "channel", "user")

    def test_absent_action_closes_card_without_retry(self):
        state = {"candidates": {"key": {"status": "deleting"}}}
        callback = {"message": {"chat": {"id": 123}, "message_id": 45, "text": "Карточка"}}
        with patch.object(cleanup, "_remove_candidate", side_effect=cleanup._MemberAbsentError()), \
             patch.object(cleanup, "_load_state", return_value=state), \
             patch.object(cleanup, "_save_state"), \
             patch.object(cleanup, "_bot_call") as edit, \
             patch.object(cleanup, "_bot_message") as send:
            cleanup._finish_action("token", callback, {"key": "key"}, "delete")
        self.assertEqual(state["candidates"]["key"]["status"], "absent")
        self.assertEqual(edit.call_args.args[2]["reply_markup"]["inline_keyboard"], [])
        send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
