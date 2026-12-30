import importlib.util
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
spec = importlib.util.spec_from_file_location("connect_vk_admin", ROOT / "tools" / "connect_vk_admin.py")
connect = importlib.util.module_from_spec(spec)
spec.loader.exec_module(connect)


class ConnectVKAdminTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        directory = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(patch.multiple(connect, APP_ID_FILE=directory / "id",
            APP_SECRET_FILE=directory / "secret", TOKEN_FILE=directory / "token"))
        self.stack.enter_context(patch.object(connect.auth, "OAUTH_FILE", directory / "oauth"))
        self.stack.enter_context(patch.dict(os.environ, {"VK_INBOX_USER_TOKEN": ""}))
        connect.APP_ID_FILE.write_text("54801573")
        connect.APP_SECRET_FILE.write_text("secret")
        connect.TOKEN_FILE.write_text("old")
        self.open = self.stack.enter_context(patch.object(connect.webbrowser, "open"))
        self.stack.enter_context(patch("builtins.print"))
        self.stack.enter_context(patch("builtins.input", side_effect=self.answer))
        response = Mock(status_code=200)
        response.json.return_value = {"access_token": "new"}
        self.stack.enter_context(patch.object(connect.requests, "post", return_value=response))

    def answer(self, prompt):
        if "REPLACE" in prompt:
            return "REPLACE"
        state = parse_qs(urlparse(self.open.call_args.args[0]).query)["state"][0]
        return connect.REDIRECT_URI + "?code=abc&state=" + state

    def test_saves_only_after_validation(self):
        with patch.object(connect.auth, "validate_suggestions") as validate:
            self.assertEqual(connect.legacy_main(), 0)
        validate.assert_called_once_with("new", ["omskgolos", "ghest_omska"])
        self.assertEqual(connect.TOKEN_FILE.read_text().strip(), "new")

    def test_denial_keeps_old_token(self):
        with patch.object(connect.auth, "validate_suggestions", side_effect=connect.auth.VKAuthError("denied")):
            self.assertEqual(connect.legacy_main(), 1)
        self.assertEqual(connect.TOKEN_FILE.read_text(), "old")

    def test_callback_requires_correct_state_and_origin(self):
        with self.assertRaises(RuntimeError):
            connect.authorization_code(connect.REDIRECT_URI + "?code=x&state=wrong", "right")
        with self.assertRaises(RuntimeError):
            connect.authorization_code("https://example.com/?code=x&state=right", "right")
        with self.assertRaises(RuntimeError):
            connect.authorization_code("x", "right")

    def test_callback_accepts_vk_ru_fragment_and_com_query(self):
        self.assertEqual(connect.authorization_code(
            "https://oauth.vk.ru/blank.html#code=abc&state=right", "right"), "abc")
        self.assertEqual(connect.authorization_code(
            "https://oauth.vk.com/blank.html?code=abc&state=right", "right"), "abc")
        with self.assertRaises(RuntimeError):
            connect.authorization_code("https://oauth.vk.ru/blank.html#code=abc&state=wrong", "right")
        with self.assertRaises(RuntimeError):
            connect.authorization_code("https://oauth.vk.ru/blank.html?state=right#code=abc&state=right", "right")
        with self.assertRaises(RuntimeError):
            connect.authorization_code("https://oauth.vk.ru.evil.example/blank.html#code=abc&state=right", "right")

    def test_vk_exchange_error_preserves_token(self):
        response = Mock(status_code=400)
        response.json.return_value = {"error": "invalid_request"}
        with patch.object(connect.requests, "post", return_value=response), \
             patch.object(connect.auth, "validate_suggestions") as validate:
            self.assertEqual(connect.legacy_main(), 1)
        validate.assert_not_called()
        self.assertEqual(connect.TOKEN_FILE.read_text(), "old")

    def test_vk_id_uses_separate_application_id(self):
        path = connect.APP_ID_FILE.with_name("vk-id")
        path.write_text("98765")
        with patch.object(connect, "VK_ID_CLIENT_ID_FILE", path), \
             patch.dict(os.environ, {"VK_ID_CLIENT_ID": ""}):
            self.assertEqual(connect.vk_id_client_id(), "98765")
            self.assertEqual(connect.vk_id_client_id("12345"), "12345")
            with self.assertRaises(RuntimeError):
                connect.vk_id_client_id("invalid")

    def test_vk_id_does_not_fall_back_to_legacy_id(self):
        with patch.object(connect, "VK_ID_CLIENT_ID_FILE", connect.APP_ID_FILE.with_name("missing")), \
             patch.dict(os.environ, {"VK_ID_CLIENT_ID": ""}):
            with self.assertRaises(RuntimeError):
                connect.vk_id_client_id()

    def test_check_reports_denial_without_replacing_credentials(self):
        with patch.object(connect.auth, "get_vk_inbox_token", return_value="secret"), \
             patch.object(connect.auth, "validate_suggestions",
                          side_effect=connect.auth.VKAccessCheckError("expired", 5)), \
             patch.object(connect.auth, "OAUTH_FILE", connect.APP_ID_FILE.with_name("missing")):
            self.assertEqual(connect.check_current_access(), 1)
        self.assertEqual(connect.TOKEN_FILE.read_text(), "old")

    def test_check_refreshes_oauth_once_on_auth_error(self):
        with patch.object(connect.auth, "get_vk_inbox_token", side_effect=["old", "new"]) as get, \
             patch.object(connect.auth, "validate_suggestions",
                          side_effect=[connect.auth.VKAccessCheckError("expired", 5), None]), \
             patch.object(connect.auth, "OAUTH_FILE", connect.APP_ID_FILE):
            self.assertEqual(connect.check_current_access(), 0)
            get.assert_called_with(force_refresh=True, rejected_token="old")


if __name__ == "__main__":
    unittest.main()
