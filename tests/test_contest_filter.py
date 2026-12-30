"""Regression coverage for completed contests and mixed-source clusters."""
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import ad_classifier
from analysis import prefer_news_source
from editorial_rules import is_promotional
from predictor import predict

RESULTS = (
    "В Омске подвели итоги конкурса на лучшее оформление троллейбусов. "
    "Участникам вручили грамоты и ценные подарки, а призёрам — денежные сертификаты. "
    "Праздничные троллейбусы вышли на городские маршруты."
)
NEWS = "Троллейбусы в Омске преобразились к Новому году. На маршруты вышли девять украшенных машин."
PROMO = "Розыгрыш билетов на матч! Подпишитесь и сделайте репост, чтобы участвовать."


class ContestFilterTests(unittest.TestCase):
    def setUp(self):
        # Keep test decisions out of the operational audit log.
        self.audit = patch.object(ad_classifier, "_audit_decision")
        self.audit.start()
        self.addCleanup(self.audit.stop)

    def test_completed_awards_are_news(self):
        for text in (
            RESULTS,
            "Итоги розыгрыша билетов: победителям вручили призы.",
            "В Омске завершился конкурс. Победители получили подарки.",
            "Участникам вручили подарки, а призёрам денежные сертификаты.",
        ):
            with self.subTest(text=text):
                self.assertFalse(is_promotional({"text": text}))

    def test_active_giveaways_remain_filtered(self):
        for text in (
            PROMO,
            "Дарим четыре сертификата. Подписывайтесь и участвуйте!",
            "Подвели итоги прошлого конкурса. Новый розыгрыш билетов! Участвуйте.",
            "Мы разыгрываем билеты на матч. Условия участия по ссылке.",
        ):
            with self.subTest(text=text):
                self.assertTrue(is_promotional({"text": text}))

    def test_mixed_cluster_does_not_inherit_one_source_ad(self):
        topic = {"text": PROMO, "members": [
            {"text": PROMO, "url": "https://example.org/ad"},
            {"post": {"text": RESULTS, "url": "https://example.org/news"}},
        ]}
        self.assertFalse(is_promotional(topic))
        self.assertTrue(is_promotional({"members": [{"text": PROMO}, {"text": PROMO}]}))

    def test_predictor_accepts_real_trolleybus_story(self):
        now = time.time()
        topic = {
            "text": NEWS, "content_type": "news", "newest_source_timestamp": now,
            "members": [
                {"text": NEWS, "source": "a", "timestamp": now},
                {"text": RESULTS, "source": "b", "timestamp": now},
            ],
        }
        self.assertTrue(predict(topic)["eligible"])

    def test_news_source_is_preferred_without_mutating_input(self):
        members = [{"text": PROMO}, {"text": NEWS}]
        infos = [{"advertising_signal": True}, {"advertising_signal": False}]
        selected, classified = prefer_news_source(members, infos)
        self.assertEqual(selected[0]["text"], NEWS)
        self.assertFalse(classified[0]["advertising_signal"])
        self.assertEqual(members[0]["text"], PROMO)


if __name__ == "__main__":
    unittest.main()
