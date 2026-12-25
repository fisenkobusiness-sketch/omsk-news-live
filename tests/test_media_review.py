import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from analysis import similar
from editorial_telegram_bot import build_message, editorial_quality, is_duplicate_story
from media_review import fast_traffic_media_review


class MediaReviewTests(unittest.TestCase):
    def topic(self):
        return {
            "text": "Предновогодний движ 😒\n\n—\nАварийный Омск ТГ @aomsk и MAX.ru/aomsk",
            "primary_url": "https://t.me/aomsk/80108",
            "newest_source_timestamp": time.time() - 10,
            "members": [{"source_name": "Аварийный Омск", "media_type": "photo"}],
            "prediction": {"signals": {"local_relevance": 80}, "priority_score": 30},
        }

    def test_short_traffic_photo_gets_review_priority(self):
        topic = self.topic()
        self.assertTrue(fast_traffic_media_review(topic))
        self.assertTrue(editorial_quality(topic)["fast_media_override"])
        self.assertIn("Срочно проверить фото/видео", build_message(topic, 1)[0])

    def test_recommendation_omits_group_explanation(self):
        message, _ = build_message(self.topic(), 1)
        self.assertIn("Источник:", message)
        self.assertNotIn("Группа:", message)

    def test_old_nonlocal_or_text_only_posts_do_not_get_priority(self):
        for field in ("old", "nonlocal", "text_only", "other_source"):
            with self.subTest(field=field):
                topic = self.topic()
                if field == "old":
                    topic["newest_source_timestamp"] = time.time() - 3600
                elif field == "nonlocal":
                    topic["prediction"]["signals"]["local_relevance"] = 20
                elif field == "text_only":
                    topic["members"][0].pop("media_type")
                else:
                    topic["members"][0]["source_name"] = "Городской театр"
                self.assertFalse(fast_traffic_media_review(topic))

    def test_short_captions_do_not_prove_a_duplicate(self):
        caption = "Предновогодний движ 😒 — Аварийный Омск ТГ @aomsk и MAX.ru/aomsk"
        other = "Вот такой арт-объект за школой 73. Детки любуются. — Аварийный Омск ТГ @aomsk"
        self.assertFalse(similar(caption, other))
        self.assertEqual(is_duplicate_story(
            {"title": "Предновогодний движ", "story_text": caption, "source_url": "a"},
            {"title": "Арт-объект", "story_text": other, "source_url": "b"},
        ), "")
        self.assertTrue(is_duplicate_story(
            {"title": "Коротко", "source_url": "a"},
            {"title": "Коротко", "source_url": "a"},
        ))


if __name__ == "__main__":
    unittest.main()
