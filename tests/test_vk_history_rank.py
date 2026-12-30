import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from vk_history_rank import historical_hints, load_report, ranking_adjustment
from editorial_audience import classify_editorial_audience
from editorial_telegram_bot import candidate_rank_score


def report():
    def audience(value, n=100):
        return {"cumulative_medians": {"all": {"reach_total": {"median": 100, "n": 300}},
            "transport": {"reach_total": {"median": value, "n": n}}}}
    return {"version": 1, "audiences": {"golos": audience(300), "zhest": audience(30)}}


class HistoryTests(unittest.TestCase):
    def test_group_relative_and_bounded(self):
        hints = historical_hints("Новый маршрут автобуса", report())
        self.assertGreater(hints["golos"]["adjustment"], 0)
        self.assertLess(hints["zhest"]["adjustment"], 0)
        self.assertLessEqual(abs(ranking_adjustment(hints, "golos")), 5)
        self.assertAlmostEqual(ranking_adjustment(hints, "both"), 0)

    def test_small_or_missing_samples_do_not_count(self):
        data = report()
        data["audiences"]["golos"]["cumulative_medians"]["transport"]["reach_total"]["n"] = 2
        self.assertNotIn("golos", historical_hints("маршрут", data))
        self.assertEqual(historical_hints("маршрут", {}), {})

    def test_report_is_optional_and_reloaded(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "analysis.json"
            self.assertEqual(load_report(path), {})
            path.write_text(json.dumps(report()), encoding="utf-8")
            self.assertEqual(load_report(path)["version"], 1)
            path.write_text("broken", encoding="utf-8")
            self.assertEqual(load_report(path), {})

    def test_primary_event_still_wins(self):
        with patch("editorial_audience.historical_hints", return_value={"golos": {"adjustment": 5}}):
            result = classify_editorial_audience({"text": "На мосту ДТП, люди пострадали"})
        self.assertEqual(result["audience"], "zhest")
        self.assertEqual(result["historical_hints"]["golos"]["adjustment"], 5)

    def test_bot_rank_uses_adjustment(self):
        topic = {"prediction": {"historical_score_adjustment": 3}}
        with patch("editorial_telegram_bot.editorial_quality", return_value={"score": 50}), \
             patch("editorial_telegram_bot.audience_views_rank_score", return_value=None), \
             patch("editorial_telegram_bot.secondary_metric_rank_score", return_value=None), \
             patch("editorial_telegram_bot.editorial_audience_for", return_value={}):
            self.assertEqual(candidate_rank_score(topic), 53)


if __name__ == "__main__":
    unittest.main()
