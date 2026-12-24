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

    def test_admin_ids_include_owner_and_accept_separators(self):
        settings = {
            "MAINTENANCE_TELEGRAM_BOT_TOKEN": "test", "TELEGRAM_CHAT_ID": "123",
            "MAINTENANCE_TELEGRAM_ADMIN_IDS": "456, 789\n456 # duplicate",
        }
        with self.settings(settings):
            result = config.load_maintenance_config()
            self.assertEqual(result.admin_ids, frozenset({"123", "456", "789"}))

    def test_invalid_admin_ids_fail_closed(self):
        with self.assertRaises(ValueError):
            config.parse_admin_ids("456, @somebody", "123")
        with self.assertRaises(ValueError):
            config.parse_admin_ids("-456", "123")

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

    def test_start_shows_command_buttons(self):
        with patch.object(bot, "telegram_call") as call:
            bot.handle_update(self.message("/start"), "token", "-100123", "123")
            payload = call.call_args.kwargs["data"]
            import json
            keyboard = json.loads(payload["reply_markup"])["inline_keyboard"]
            self.assertEqual(
                [row[0]["callback_data"] for row in keyboard],
                ["maint:cmd:clean", "maint:cmd:gift", "maint:cmd:ad"],
            )
            self.assertIn("Чистилище Жести", payload["text"])

    def test_menu_button_opens_same_command(self):
        update = {"callback_query": {"id": "q", "data": "maint:cmd:ad",
                  "from": {"id": 123}, "message": {"chat": {"id": -100123}}}}
        with patch.object(bot, "answer_callback_query") as answer, patch.object(bot, "show_command") as show:
            bot.handle_update(update, "token", "-100123", "123")
            answer.assert_called_once()
            show.assert_called_once_with("token", "-100123", "/ad")

    def test_native_command_registration(self):
        with patch.object(bot, "telegram_call") as call:
            self.assertTrue(bot.register_command_menu("token"))
            self.assertEqual([c.args[0] for c in call.call_args_list], ["setMyCommands", "setChatMenuButton"])
            import json
            commands = json.loads(call.call_args_list[0].kwargs["data"]["commands"])
            self.assertEqual({c["command"] for c in commands}, {"start", "help", "clean", "gift", "ad"})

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

    def test_allowlisted_admin_can_use_configured_group_and_private_chat(self):
        admins = frozenset({"123", "456"})
        private = {"message": {"text": "/start", "chat": {"id": 456, "type": "private"}, "from": {"id": 456}}}
        with patch.object(bot, "show_command") as show:
            bot.handle_update(self.message("/clean", sender=456), "token", "-100123", "123", admins)
            bot.handle_update(private, "token", "-100123", "123", admins)
            self.assertEqual(show.call_args_list[0].args, ("token", "-100123", "/clean"))
            self.assertEqual(show.call_args_list[1].args, ("token", "456", "/start"))

    def test_allowlisted_admin_cannot_use_another_group(self):
        with patch.object(bot, "show_command") as show:
            bot.handle_update(self.message("/clean", sender=456, chat=-100999),
                              "token", "-100123", "123", frozenset({"123", "456"}))
            show.assert_not_called()

    def test_owner_can_discover_group_id_without_granting_access(self):
        update = {"message": {"text": "/start", "chat": {"id": -100999, "type": "supergroup"}, "from": {"id": 123}}}
        with patch.object(bot, "send_message") as send, patch.object(bot, "show_command") as show:
            bot.handle_update(update, "token", "123", "123")
            self.assertIn("-100999", send.call_args.args[2])
            show.assert_not_called()

    def test_unknown_user_can_get_only_their_own_id_in_private(self):
        update = {"message": {"text": "/start", "chat": {"id": 456, "type": "private"}, "from": {"id": 456}}}
        with patch.object(bot, "send_message") as send, patch.object(bot, "show_command") as show:
            bot.handle_update(update, "token", "-100123", "123")
            self.assertIn("456", send.call_args.args[2])
            show.assert_not_called()

    def test_allowlisted_callback_passes_acting_admin_id(self):
        update = {"callback_query": {"id": "q", "data": "pa:d:key", "from": {"id": 456},
                  "message": {"chat": {"id": -100123}}}}
        with patch.object(bot, "handle_member_cleanup_callback", return_value=False), \
             patch.object(bot, "handle_promo_selection_callback", return_value=False), \
             patch.object(bot, "handle_promo_callback", return_value=True) as action:
            bot.handle_update(update, "token", "-100123", "123", frozenset({"123", "456"}))
            action.assert_called_once_with(update, "token", {"-100123"}, "456")

    def test_news_bot_redirects_old_commands(self):
        with patch.object(news, "send_message") as send:
            self.assertTrue(news.handle_update(self.message("/clean"), "token", "-100123", news.initial_state()))
            self.assertIn("отдельного бота", send.call_args.args[2])


if __name__ == "__main__":
    unittest.main()
