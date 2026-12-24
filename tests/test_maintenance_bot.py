"""The maintenance bot must be isolated from the editorial bot."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import maintenance_config as config
import maintenance_telegram_bot as bot
import editorial_telegram_bot as news


class MaintenanceConfigTests(unittest.TestCase):
    def settings(self, values):
        return patch.object(config, "read_setting", side_effect=lambda filename, env: values.get(env, ""))

    def test_unconfigured_is_optional(self):
        with self.settings({}):
            self.assertIsNone(config.load_maintenance_config())

    def test_separate_token_required(self):
        with self.settings({"MAINTENANCE_TELEGRAM_BOT_TOKEN": "same", "TELEGRAM_BOT_TOKEN": "same"}):
            with self.assertRaises(ValueError):
                config.load_maintenance_config()

    def test_private_chat_defaults_to_owner(self):
        with self.settings({"MAINTENANCE_TELEGRAM_BOT_TOKEN": "test", "TELEGRAM_CHAT_ID": "123"}):
            result = config.load_maintenance_config()
            self.assertEqual((result.chat_id, result.owner_id), ("123", "123"))
            self.assertNotIn("test", repr(result))

    def test_group_requires_explicit_owner(self):
        settings = {"MAINTENANCE_TELEGRAM_BOT_TOKEN": "test", "MAINTENANCE_TELEGRAM_CHAT_ID": "-100123"}
        with self.settings(settings):
            with self.assertRaises(ValueError):
                config.load_maintenance_config()
        with self.settings({**settings, "MAINTENANCE_TELEGRAM_OWNER_ID": "123"}):
            result = config.load_maintenance_config()
            self.assertEqual((result.chat_id, result.owner_id), ("-100123", "123"))


class MaintenanceRoutingTests(unittest.TestCase):
    def message(self, command, sender=123, chat=-100123):
        return {"message": {"text": command, "chat": {"id": chat}, "from": {"id": sender}}}

    def test_commands_use_maintenance_menu(self):
        with patch.object(bot, "promo_selection_menu", return_value={"text": "menu", "reply_markup": {}}) as menu, patch.object(bot, "telegram_call") as call:
            bot.handle_update(self.message("/gift"), "token", "-100123", "123")
            menu.assert_called_once_with("gift")
            call.assert_called_once()

    def test_unauthorized_cannot_trigger_scan(self):
        with patch.object(bot, "member_cleanup_menu") as menu, patch.object(bot, "telegram_call") as call:
            bot.handle_update(self.message("/clean", sender=456), "token", "-100123", "123")
            menu.assert_not_called()
            call.assert_not_called()

    def test_unauthorized_callback_cannot_delete(self):
        update = {"callback_query": {"id": "q", "data": "pa:d:key", "from": {"id": 456}, "message": {"chat": {"id": -100123}}}}
        with patch.object(bot, "handle_promo_callback") as delete, patch.object(bot, "answer_callback_query"):
            bot.handle_update(update, "token", "-100123", "123")
            delete.assert_not_called()

    def test_news_bot_redirects_old_commands(self):
        with patch.object(news, "send_message") as send:
            self.assertTrue(news.handle_update(self.message("/clean"), "token", "-100123", news.initial_state()))
            self.assertIn("отдельного бота", send.call_args.args[2])


if __name__ == "__main__":
    unittest.main()
