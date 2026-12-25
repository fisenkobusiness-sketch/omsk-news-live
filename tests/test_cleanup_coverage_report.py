import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import member_cleanup as cleanup


class CoverageReportTests(unittest.TestCase):
    def test_summary_omits_subscriber_count_and_completeness(self):
        for total in (None, 3, 65000):
            summary = cleanup._coverage_summary({"total": total, "list_count": 200, "log_count": 12})
            self.assertIn("Из списка Telegram: 200", summary)
            self.assertIn("из журнала: 12", summary)
            self.assertNotIn("Подписчиков", summary)
            self.assertNotIn("неполный", summary)
            self.assertNotIn("счётчик", summary)

    def test_actual_read_errors_are_visible(self):
        summary = cleanup._coverage_summary({"list_count": 1, "list_warning": "Чтение прервано"})
        self.assertIn("Чтение прервано", summary)

    def test_local_report_contains_only_aggregate_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "coverage.json"
            with patch.object(cleanup, "COVERAGE_FILE", path), patch.object(cleanup, "RUNTIME", path.parent):
                cleanup._record_coverage("channel", {"total": 10, "list_count": 2, "log_count": 1, "user_id": 123})
                entry = json.loads(path.read_text(encoding="utf-8"))["channel"]
                self.assertEqual(entry["list_count"], 2)
                self.assertNotIn("user_id", entry)
                self.assertIn("checked_at_unix", entry)


if __name__ == "__main__":
    unittest.main()
