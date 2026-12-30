import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from editorial_audience import (
    classify_editorial_audience, eyewitness_media_evidence, local_incident_evidence,
)
import editorial_telegram_bot as bot


def topic(text, media="", local=80):
    return {
        "text": text,
        "members": [{"text": text, "media_type": media, "url": "https://t.me/example/123"}],
        "primary_url": "https://t.me/example/123",
        "newest_source_timestamp": time.time() - 60,
        "status": "reject",
        "prediction": {
            "eligible": True, "priority_score": 25, "editorial_exclusion_reason": "below_priority_threshold",
            "signals": {"local_relevance": local, "event_impact": 20},
        },
    }


class PublicEventReviewTests(unittest.TestCase):
    def assert_reviewable(self, item, audience, flag):
        self.assertEqual(classify_editorial_audience(item)["audience"], audience)
        self.assertTrue(bot.is_actionable(item))
        assessment = bot.editorial_quality(item)
        self.assertTrue(assessment[flag])
        self.assertTrue(assessment["eligible"])

    def test_local_fire_without_media_or_strong_forecast(self):
        item = topic("Ночью на трассе Тюмень — Омск сгорело придорожное кафе 777 и магазин автотоваров возле Крутинки.")
        self.assertTrue(local_incident_evidence(item))
        self.assert_reviewable(item, "zhest", "incident_override")

    def test_local_crash_with_injuries(self):
        self.assert_reviewable(topic("В Омске на бульваре произошло ДТП, пострадали четыре человека."),
                               "zhest", "incident_override")

    def test_reader_video_of_queues(self):
        item = topic("Омичи массово бросились в магазины перед Новым годом. "
                     "Видео колоссальных очередей прислала из «Ленты» на Московке наша читательница.", "video")
        self.assertTrue(eyewitness_media_evidence(item))
        self.assert_reviewable(item, "golos", "eyewitness_override")

    def test_local_visual_scene_with_no_witness_is_not_override(self):
        self.assertFalse(eyewitness_media_evidence(topic("Очереди в магазинах Омска", "video")))
        self.assertFalse(eyewitness_media_evidence(topic("Очереди в магазинах Омска сняла читательница")))

    def test_nonlocal_drill_and_denial_do_not_override(self):
        for text in ["В Москве сгорело кафе", "В Омске прошли пожарные учения в здании",
                     "В Омске не было пожара в магазине"]:
            with self.subTest(text=text):
                self.assertFalse(local_incident_evidence(topic(text, "video")))

    def test_existing_safety_and_freshness_filters_remain(self):
        item = topic("В Омске сгорело кафе")
        item["newest_source_timestamp"] = time.time() - 181 * 60
        self.assertFalse(bot.is_actionable(item))
        item = topic("В Омске сгорело кафе", local=30)
        self.assertFalse(bot.is_actionable(item))
        item = topic("В Омске сгорело кафе")
        item["prediction"]["eligible"] = False
        self.assertFalse(bot.is_actionable(item))

    def test_giveaway_cannot_bypass_promotion_filter(self):
        item = topic("В Омске сгорело кафе. Разыгрываем 4 ящика мандаринов. "
                     "Подпишись на канал. Нажми кнопку «Участвовать». Итоги подведём 30 декабря.", "video")
        self.assertFalse(bot.is_actionable(item))


if __name__ == "__main__":
    unittest.main()
