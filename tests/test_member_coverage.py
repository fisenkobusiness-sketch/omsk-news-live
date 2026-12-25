import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from member_cleanup import _recent_telegram_members


def action(name, **fields):
    obj = type("ChannelAdminLogEventActionParticipant" + name, (), {})()
    for key, value in fields.items():
        setattr(obj, key, value)
    return obj


class CoverageTests(unittest.TestCase):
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
