import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from promo_audit import _batch_text, _keyboard_for_batch


class PromoButtonLabelTests(unittest.TestCase):
    def test_keep_button_preserves_skip_action(self):
        state = {
            "batches": {"batch": {"keys": ["post"]}},
            "candidates": {"post": {"status": "pending", "callback_key": "abc"}},
        }
        buttons = _keyboard_for_batch(state, "batch")["inline_keyboard"]
        self.assertEqual(buttons[0][1]["text"], "✅ Оставить")
        self.assertEqual(buttons[0][1]["callback_data"], "pa:i:abc")

    def test_batch_explains_keep_action(self):
        entry = {"group_name": "Голос", "platform": "TG", "title": "Пост",
                 "text": "Текст", "url": "https://t.me/example/1"}
        self.assertIn("✅ Оставить", _batch_text("ad", [entry]))


if __name__ == "__main__":
    unittest.main()
