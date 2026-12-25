import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from vk_export_store import import_csv, post_id, read_csv
from vk_export_automation import export_period, replay, safe_step, vk_url


class ExportStoreTests(unittest.TestCase):
    def test_csv_and_group_link(self):
        data = "ID публикации;Охват\n42;100\n".encode("cp1251")
        self.assertEqual(read_csv(data)[0]["Охват"], "100")
        self.assertEqual(post_id({"Ссылка": "https://vk.ru/wall-123_42"}, 123), 42)
        self.assertIsNone(post_id({"Ссылка": "https://vk.ru/wall-456_42"}, 123))

    def test_import_is_idempotent_and_preserves_raw(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, db = Path(tmp) / "posts.csv", Path(tmp) / "stats.db"
            path.write_text("ID публикации;Охват\n42;100\n", encoding="utf-8-sig")
            self.assertEqual(import_csv(path, db, 123, "posts"), (True, 1))
            self.assertEqual(import_csv(path, db, 123, "posts"), (False, 1))
            with closing(sqlite3.connect(db)) as conn:
                self.assertEqual(conn.execute("SELECT post_id FROM vk_export_rows").fetchall(), [(42,)])
                self.assertIn("Охват", conn.execute("SELECT raw_json FROM vk_export_rows").fetchone()[0])

    def test_rejects_non_csv_and_untrusted_urls(self):
        with self.assertRaises(ValueError):
            read_csv(b"<html>not a report</html>")
        self.assertTrue(vk_url("https://vk.ru/club123"))
        self.assertFalse(vk_url("https://vk.ru.example.org/"))
        self.assertFalse(vk_url("https://vk.com@evil.example/"))

    def test_export_period_and_export_button(self):
        self.assertEqual(export_period(30, date(2026, 12, 25)),
                         (date(2026, 11, 26), date(2026, 12, 25)))
        self.assertTrue(safe_step("Экспортировать"))
        with self.assertRaises(ValueError):
            export_period(0)

    def test_replay_checks_export_icon_before_setting_dates(self):
        page = MagicMock()
        page.url = "https://vk.com/stats"
        icon = page.locator.return_value
        icon.count.return_value = 1
        icon.evaluate.return_value = "signature"
        text = page.get_by_text.return_value
        text.count.return_value = 1
        text.nth.return_value.is_visible.return_value = True
        flow = {"group_id": 123, "kind": "posts", "steps": [
            {"action": "open_export", "selector": "#export", "signature": "signature", "path": "/stats"},
            {"text": "Экспортировать"}]}
        with patch("vk_export_automation.set_export_dates") as dates, \
             patch("vk_export_automation.configure_export_form") as form:
            replay(page, flow)
        icon.click.assert_called_once()
        dates.assert_called_once()
        form.assert_called_once_with(page, "posts")
        icon.evaluate.return_value = "changed"
        with self.assertRaises(ValueError):
            replay(page, flow)


if __name__ == "__main__":
    unittest.main()
