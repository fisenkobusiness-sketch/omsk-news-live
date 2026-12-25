import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import member_cleanup as cleanup


class ModerationTotalsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        paths = patch.multiple(cleanup, RUNTIME=root, STATE_FILE=root / "state.json")
        paths.start()
        self.addCleanup(paths.stop)

    def test_seed_and_persist_without_double_counting(self):
        state = {"candidates": {
            "a": {"platform": "Telegram", "group_key": "one", "status": "removed"},
            "b": {"platform": "Telegram", "group_key": "one", "status": "excluded"},
            "c": {"platform": "Telegram", "group_key": "two", "status": "removed"},
            "d": {"platform": "VK", "group_key": "one", "status": "removed"},
        }}
        cleanup._save_state(state)
        self.assertEqual(cleanup._moderation_totals("one"), {"blocked": 1, "amnestied": 1})
        self.assertEqual(cleanup._moderation_totals("two"), {"blocked": 1, "amnestied": 0})
        state = cleanup._load_state()
        candidate = {"platform": "Telegram", "group_key": "one", "status": "pending"}
        cleanup._transition_candidate(state, candidate, "deleting")
        cleanup._transition_candidate(state, candidate, "removed")
        cleanup._transition_candidate(state, candidate, "removed")
        cleanup._transition_candidate(state, candidate, "pending")
        cleanup._transition_candidate(state, candidate, "absent")
        cleanup._transition_candidate(state, candidate, "pending")
        cleanup._transition_candidate(state, candidate, "excluded")
        cleanup._transition_candidate(state, candidate, "excluded")
        cleanup._save_state(state)
        self.assertEqual(cleanup._moderation_totals("one"), {"blocked": 2, "amnestied": 2})
        self.assertEqual(cleanup._moderation_totals("two"), {"blocked": 1, "amnestied": 0})

    def test_failed_or_absent_actions_do_not_count(self):
        state = {"candidates": {}}
        candidate = {"platform": "Telegram", "group_key": "one", "status": "pending"}
        cleanup._transition_candidate(state, candidate, "deleting")
        cleanup._transition_candidate(state, candidate, "pending")
        cleanup._transition_candidate(state, candidate, "deleting")
        cleanup._transition_candidate(state, candidate, "absent")
        self.assertEqual(state["moderation_totals"]["groups"], {})

    def test_card_shows_group_totals(self):
        with patch.dict(cleanup.TELEGRAM_TARGETS, {"one": "Канал"}):
            text, _ = cleanup._deep_status_payload("one", {
                "status": "paused", "profiles": 10, "member_total": 20,
                "moderation_totals": {"blocked": 1234, "amnestied": 56},
            })
        self.assertIn("🚫 Заблокировано: 1 234", text)
        self.assertIn("🕊 Амнистировано: 56", text)


if __name__ == "__main__":
    unittest.main()
