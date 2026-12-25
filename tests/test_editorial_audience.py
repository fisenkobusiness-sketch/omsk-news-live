"""Regression tests for editorial audience selection."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from editorial_audience import classify_editorial_audience, editorial_audience_for
from editorial_telegram_bot import audience_label, audience_model_score


def models(golos=55, zhest=55):
    return {
        "golos": {"priority_score": golos, "training_samples_3h": 100},
        "zhest": {"priority_score": zhest, "training_samples_3h": 100},
    }


class EditorialAudienceTests(unittest.TestCase):
    def test_traffic_impact_and_incident_leads_use_shared_decision(self):
        traffic = {"text": "Перекрыли мост с левого берега, ДТП 3 машины. Пробка от остановки."}
        incident = {"text": "На мосту столкнулись три машины, двое пострадали. Движение перекрыли."}
        self.assertEqual(classify_editorial_audience(traffic, models(20, 90))["audience"], "golos")
        self.assertEqual(classify_editorial_audience(incident, models(90, 20))["audience"], "zhest")
        decision = classify_editorial_audience(traffic)
        traffic["prediction"] = {"editorial_audience": decision}
        self.assertIs(editorial_audience_for(traffic), decision)
        self.assertEqual(audience_label(traffic), "Голос Омска")

    def test_daily_services_favor_golos_even_with_higher_zhest_prediction(self):
        topic = {"text": "В Омске подорожает проезд в автобусах. С января изменят тарифы."}
        self.assertEqual(classify_editorial_audience(topic, models(55, 85))["audience"], "golos")

    def test_incident_favors_zhest_even_with_higher_golos_prediction(self):
        topic = {"text": "В Омске водитель погиб в ДТП. На месте работают спасатели."}
        self.assertEqual(classify_editorial_audience(topic, models(85, 55))["audience"], "zhest")

    def test_local_human_conflict(self):
        topic = {"text": "Пенсионерка села на колени омичке в автобусе. Очевидцы сняли конфликт на видео."}
        self.assertEqual(classify_editorial_audience(topic, models())["audience"], "zhest")

    def test_service_problem_can_fit_both(self):
        topic = {"text": "Омичи жалуются на отключение горячей воды. В домах ремонтируют отопление."}
        result = classify_editorial_audience(topic, models())
        self.assertIn(result["audience"], ("golos", "both"))
        self.assertGreater(result["fit_scores"]["golos"], 40)

    def test_repeated_words_do_not_inflate_fit(self):
        one = classify_editorial_audience({"text": "В Омске изменят тарифы"})
        repeated = classify_editorial_audience({"text": "В Омске изменят тарифы " + "тарифы " * 30})
        self.assertEqual(one["fit_scores"], repeated["fit_scores"])

    def test_no_evidence_and_untrained_model_remain_unknown(self):
        result = classify_editorial_audience(
            {"text": "В Омске наступил ноябрь"},
            {"golos": {"priority_score": 90, "training_samples_3h": 2}},
        )
        self.assertEqual(result["audience"], "unknown")

    def test_bot_uses_profile_and_matching_audience_score(self):
        topic = {
            "text": "В Омске подорожает проезд в автобусах. С января изменят тарифы.",
            "prediction": {"audience_model_predictions": models(55, 85)},
        }
        self.assertEqual(audience_label(topic), "Голос Омска")
        self.assertEqual(audience_model_score(topic), 55)

    def test_primary_title_and_unstructured_source_posts(self):
        result = classify_editorial_audience({
            "members": [{"text": "В Омске случился пожар. Пострадали люди, очевидцы сняли видео."}]
        })
        self.assertEqual(result["audience"], "zhest")


if __name__ == "__main__":
    unittest.main()
