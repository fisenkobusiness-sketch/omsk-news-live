import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from community_inbox import service


class SuggestionPublishTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.journal = patch.object(service, "PUBLISH_JOURNAL", Path(self.temp.name) / "publish.db")
        self.journal.start()
        self.addCleanup(self.journal.stop)
        self.item = {"kind": "suggestion", "platform": "ВК · Говорящий Омск",
                     "group_id": 123, "post_id": 45}

    def test_publishes_original_with_id_and_deduplicates(self):
        with patch.object(service, "with_vk_inbox_token", side_effect=lambda f: f("token")), \
             patch.object(service, "_vk_call", return_value={"post_id": 46}) as call:
            url = service._publish_vk_suggestion(self.item)
            self.assertEqual(service._publish_vk_suggestion(self.item), url)
        self.assertEqual(url, "https://vk.ru/wall-123_46")
        call.assert_called_once_with("token", "wall.post", owner_id=-123, post_id=45, from_group=1)

    def test_uncertain_result_cannot_be_retried(self):
        with patch.object(service, "with_vk_inbox_token", side_effect=TimeoutError()):
            with self.assertRaises(TimeoutError):
                service._publish_vk_suggestion(self.item)
        with patch.object(service, "with_vk_inbox_token") as call:
            with self.assertRaisesRegex(RuntimeError, "Проверьте стену"):
                service._publish_vk_suggestion(self.item)
            call.assert_not_called()

    def test_only_vk_suggestions_get_publish_button(self):
        buttons = service._suggestion_buttons("abc", "https://vk.ru/wall-123_45", vk=True)
        self.assertEqual(buttons[1][0]["callback_data"], "ci:publish:abc")
        buttons = service._suggestion_buttons("abc", "https://ok.ru/messages", vk=False)
        self.assertFalse(any("ci:publish" in str(row) for row in buttons))
        with self.assertRaises(ValueError):
            service._publish_vk_suggestion({**self.item, "platform": "ОК"})

    def test_old_card_can_be_upgraded(self):
        item = {**self.item, "telegram_chat_id": "-1001", "telegram_message_id": 7}
        state = {"items": {"abc": item}}
        with patch.object(service, "_telegram_call") as telegram, patch.object(service, "_save_state") as save:
            service._upgrade_suggestion_buttons("token", state)
        self.assertEqual(item["publish_button_version"], 1)
        self.assertEqual(telegram.call_args.args[1], "editMessageReplyMarkup")
        save.assert_called_once_with(state)


if __name__ == "__main__":
    unittest.main()
