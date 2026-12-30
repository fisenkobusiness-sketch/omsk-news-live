import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from editorial_audience import animal_rescue_evidence, classify_editorial_audience
import editorial_telegram_bot as bot


def rescue_topic(text="Омичи спасли ястреба, попавшего в плен на производстве", media="video"):
    return {
        "text": text,
        "members": [{"text": text, "media_type": media, "url": "https://t.me/example/123"}],
        "primary_url": "https://t.me/example/123",
        "newest_source_timestamp": time.time() - 60,
        "status": "reject",
        "prediction": {
            "eligible": True, "priority_score": 30, "editorial_exclusion_reason": "below_priority_threshold",
            "signals": {"local_relevance": 80, "event_impact": 20},
        },
    }


class AnimalRescueReviewTests(unittest.TestCase):
    def test_local_rescue_reaches_manual_review_even_at_low_score(self):
        topic = rescue_topic()
        self.assertTrue(animal_rescue_evidence(topic))
        self.assertEqual(classify_editorial_audience(topic)["audience"], "golos")
        self.assertTrue(bot.is_actionable(topic))
        self.assertTrue(bot.editorial_quality(topic)["animal_rescue_override"])
        self.assertTrue(bot.editorial_quality(topic)["eligible"])

    def test_other_local_rescues(self):
        self.assertTrue(animal_rescue_evidence(rescue_topic("В Омске освободили кота из подвала", "photo")))
        self.assertTrue(animal_rescue_evidence(rescue_topic("В Черлаке спасли лебедя", "image")))

    def test_requires_locality_media_and_rescue_of_animal(self):
        for text, media in [
            ("В Москве спасли ястреба", "video"),
            ("Омичи спасли ястреба", ""),
            ("В Омске спасли ребёнка от собаки", "video"),
            ("В Омске не удалось спасти ястреба", "video"),
            ("Омичи ищут дом, чтобы пристроить кота", "photo"),
            ("В Омске открыли выставку птиц", "photo"),
        ]:
            with self.subTest(text=text):
                self.assertFalse(animal_rescue_evidence(rescue_topic(text, media)))

    def test_old_story_still_expires(self):
        topic = rescue_topic()
        topic["newest_source_timestamp"] = time.time() - 181 * 60
        self.assertFalse(bot.is_actionable(topic))

    def test_promotion_still_excluded(self):
        topic = rescue_topic("Омичи спасли ястреба. Разыгрываем 4 ящика мандаринов. "
                             "Подпишись на канал. Нажми кнопку «Участвовать». Итоги подведём 30 декабря.")
        self.assertFalse(bot.is_actionable(topic))
        self.assertFalse(bot.editorial_quality(topic)["animal_rescue_override"])


if __name__ == "__main__":
    unittest.main()
