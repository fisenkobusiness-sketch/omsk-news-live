import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from member_cleanup import _profile_signal, _telegram_reason


class NicknameReviewTests(unittest.TestCase):
    def test_decorated_and_affectionate_names_are_only_weak_reviews(self):
        for name, username in (
            ("Сашуля 🍼", ""),
            ("Мира 🔮", ""),
            ("Ника Конфетка", ""),
            ("Оля Зайка", ""),
            ("Тася Зайка", ""),
            ("Ника Киса", ""),
            ("Катенька", ""),
            ("Миленочка", ""),
            ("Mira City 🐚", "mira_name_c332j"),
        ):
            with self.subTest(name=name):
                result = _telegram_reason(SimpleNamespace(first_name=name, username=username))
                self.assertEqual(result[0], "nickname_review")
                self.assertIn("не доказывает", result[1])

    def test_plain_name_and_numeric_handle_are_not_evidence(self):
        user = SimpleNamespace(first_name="Мира", last_name="Иванова", username="mira_1234")
        self.assertIsNone(_telegram_reason(user))

    def test_deleted_is_separate_and_explicit_names_need_review(self):
        self.assertEqual(_telegram_reason(SimpleNamespace(deleted=True))[0], "deleted")
        self.assertIsNotNone(_profile_signal("pоrn"))
        user = SimpleNamespace(first_name="Мира 🔮", username="onlyfans")
        self.assertEqual(_telegram_reason(user)[0], "nickname_review")


if __name__ == "__main__":
    unittest.main()
