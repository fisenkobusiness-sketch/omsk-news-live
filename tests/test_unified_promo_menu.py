import sys
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import maintenance_telegram_bot as bot
from promo_audit import _expired_announcement


class UnifiedPromoMenuTests(unittest.TestCase):
    def test_only_supported_commands_are_registered(self):
        self.assertEqual({name for name, _ in bot.BOT_COMMANDS},
                         {"start", "clean", "ad", "gift"})
        self.assertIn("Реклама и анонсы", bot.MENU_ACTIONS["ad"])

    def test_past_dated_announcement(self):
        today = date(2026, 12, 25)
        self.assertTrue(_expired_announcement("Приглашаем на концерт 20 декабря 2026", today))
        self.assertTrue(_expired_announcement("Концерт состоится 20.12.2026", today))

    def test_future_today_and_ambiguous_dates_are_not_expired(self):
        today = date(2026, 12, 25)
        for text in ("Концерт пройдёт 26 декабря 2026", "Афиша на 25.12.2026",
                     "Приглашаем 20 декабря", "В 2020 году открыли музей"):
            with self.subTest(text=text):
                self.assertFalse(_expired_announcement(text, today))

    def test_invalid_date_is_ignored(self):
        self.assertFalse(_expired_announcement("Анонс 31.02.2026", date(2026, 12, 25)))


if __name__ == "__main__":
    unittest.main()
