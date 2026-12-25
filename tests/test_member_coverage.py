import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from member_cleanup import _recent_telegram_members


def action(name, **fields):
    obj = type("ChannelAdminLogEventActionParticipant" + name, (), {})()
    for key, value in fields.items():
        setattr(obj, key, value)
    return obj


class CoverageTests(unittest.TestCase):
    def test_quick_scan_backfills_absent_members_from_older_pages(self):
        users = [SimpleNamespace(id=i) for i in range(1, 6)]
        pages = {
            0: [
                SimpleNamespace(id=10, user_id=1, action=action("Leave")),
                SimpleNamespace(id=9, user_id=2, action=action("Join")),
                SimpleNamespace(id=8, user_id=3, action=action("Join")),
            ],
            8: [
                SimpleNamespace(id=7, user_id=1, action=action("Join")),
                SimpleNamespace(id=6, user_id=4, action=action("Join")),
                SimpleNamespace(id=5, user_id=5, action=action("Join")),
            ],
        }

        def client(request):
            return SimpleNamespace(events=pages[request.max_id], users=users)

        def membership(client, entity, user):
            return None if user.id == 2 else object()

        with patch("member_cleanup._current_telegram_participant", side_effect=membership) as check, \
             patch("member_cleanup.time.sleep"):
            result = _recent_telegram_members(client, "channel", limit=2, current_only=True)
        self.assertEqual(list(result), [3, 4])
        self.assertEqual([call.args[2].id for call in check.call_args_list], [2, 3, 4])

    def test_quick_scan_stops_on_unconfirmed_membership(self):
        users = [SimpleNamespace(id=i) for i in (1, 2)]
        events = [SimpleNamespace(id=4, user_id=1, action=action("Join")),
                  SimpleNamespace(id=3, user_id=2, action=action("Join"))]
        details = {}
        with patch("member_cleanup._current_telegram_participant", side_effect=[object(), RuntimeError("network")]), \
             patch("member_cleanup.time.sleep"):
            result = _recent_telegram_members(lambda req: SimpleNamespace(events=events, users=users),
                                              "channel", limit=2, current_only=True, details=details)
        self.assertEqual(list(result), [1])
        self.assertIn("RuntimeError", details["log_warning"])

    def test_recent_log_respects_latest_leave_and_invites(self):
        users = [SimpleNamespace(id=i) for i in (1, 2, 3)]
        pages = {
            0: [
                SimpleNamespace(id=9, user_id=1, action=action("Leave")),
                SimpleNamespace(id=8, user_id=2, action=action("Join")),
                SimpleNamespace(id=7, user_id=99, action=action(
                    "Invite", participant=SimpleNamespace(user_id=3))),
            ],
            7: [SimpleNamespace(id=6, user_id=1, action=action("Join"))],
            6: [],
        }

        def client(request):
            return SimpleNamespace(events=pages[request.max_id], users=users)

        self.assertEqual(set(_recent_telegram_members(client, "channel")), {2, 3})


if __name__ == "__main__":
    unittest.main()
