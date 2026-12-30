"""Regression tests for local life and medical editorial routing."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from editorial_audience import classify_editorial_audience, local_life_evidence
from editorial_telegram_bot import editorial_quality
from medical_editorial_policy import medical_editorial_decision


class LocalLifeTests(unittest.TestCase):
    def test_unusual_local_catch_can_pass_quality(self):
        topic = {
            "text": "Сутки на 30-градусном морозе — и 70 кг рыбы! "
                    "Омичи похвастались уловом. Рыбаки провели сутки на озере.",
            "prediction": {
                "priority_score": 68.4,
                "signals": {"local_relevance": 80, "event_impact": 20},
                "audience_model_predictions": {
                    "golos": {"priority_score": 25.9, "training_samples_3h": 326},
                    "zhest": {"priority_score": 20, "training_samples_3h": 326},
                },
            },
        }
        self.assertTrue(local_life_evidence(topic))
        self.assertEqual(classify_editorial_audience(topic)["audience"], "golos")
        self.assertTrue(editorial_quality(topic)["eligible"])

    def test_routine_fishing_and_sales_are_not_life_override(self):
        self.assertFalse(local_life_evidence({"text": "Омичи ездили на рыбалку"}))
        self.assertFalse(local_life_evidence({"text": "В Москве рыбаки поймали 70 кг рыбы"}))


class MedicalPolicyTests(unittest.TestCase):
    def test_positive_local_result(self):
        self.assertEqual(medical_editorial_decision(
            "В Омске открыли новую поликлинику"), "positive")

    def test_complaint_and_mixed_news_require_review(self):
        for text in (
            "Омичка пожаловалась на отсутствие томографа в больнице",
            "В Омске открыли больницу, но пациенты жалуются на очереди",
            "В Омске не открыли новую больницу",
            "В Омске обсудили работу поликлиники",
        ):
            with self.subTest(text=text):
                self.assertEqual(medical_editorial_decision(text), "review")

    def test_other_topics_and_nonlocal_medicine_untouched(self):
        self.assertEqual(medical_editorial_decision("Омичи поймали 70 кг рыбы"), "outside")
        self.assertEqual(medical_editorial_decision("В Москве открыли больницу"), "outside")


if __name__ == "__main__":
    unittest.main()
