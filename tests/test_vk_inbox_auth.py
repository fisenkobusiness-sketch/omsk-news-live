import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import vk_inbox_auth as auth
from community_inbox import service


class VKAuthTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        directory = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        for key, value in {
            "SECRETS": directory, "OAUTH_FILE": directory / "oauth.json",
            "LEGACY_FILE": directory / "legacy.txt", "LOCK_FILE": directory / "lock",
            "_FAILURE": None,
        }.items():
            self.stack.enter_context(patch.object(auth, key, value))
        self.stack.enter_context(patch.dict(os.environ, {"VK_INBOX_USER_TOKEN": ""}))

    def record(self, expires_at):
        return {"access_token": "old", "refresh_token": "refresh-old", "device_id": "device",
                "client_id": "123", "redirect_uri": auth.DEFAULT_REDIRECT, "expires_at": expires_at}

    def test_refresh_rotates_credentials_atomically(self):
        auth.save_record(self.record(1))
        def respond(url, *, params, data, timeout):
            self.assertEqual(params["grant_type"], "refresh_token")
            self.assertEqual(data["refresh_token"], "refresh-old")
            response = Mock(status_code=200)
            response.json.return_value = {"state": params["state"], "access_token": "new",
                                          "refresh_token": "refresh-new", "expires_in": 3600}
            return response
        with patch.object(auth.requests, "post", side_effect=respond) as post:
            self.assertEqual(auth.get_vk_inbox_token(), "new")
            self.assertEqual(auth.get_vk_inbox_token(), "new")
            self.assertEqual(post.call_count, 1)
        self.assertEqual(json.loads(auth.OAUTH_FILE.read_text())["refresh_token"], "refresh-new")

    def test_retry_only_on_auth_error(self):
        operation = Mock(side_effect=[auth.VKAPIError("wall.get", 5, "expired"), "ok"])
        with patch.object(auth, "get_vk_inbox_token", side_effect=["old", "new"]) as get:
            self.assertEqual(auth.with_vk_inbox_token(operation), "ok")
            get.assert_called_with(force_refresh=True, rejected_token="old")
        operation = Mock(side_effect=auth.VKAPIError("wall.get", 15, "denied"))
        with patch.object(auth, "get_vk_inbox_token", return_value="old") as get:
            with self.assertRaises(auth.VKAPIError):
                auth.with_vk_inbox_token(operation)
            self.assertEqual(get.call_count, 1)

    def test_second_auth_failure_is_reported_safely(self):
        operation = Mock(side_effect=auth.VKAPIError("wall.get", 5, "expired"))
        with patch.object(auth, "get_vk_inbox_token", side_effect=["old", "new"]):
            with self.assertRaises(auth.VKAuthError):
                auth.with_vk_inbox_token(operation)
        self.assertEqual(operation.call_count, 2)

    def test_concurrent_refresh_uses_already_updated_token(self):
        auth.save_record({**self.record(int(time.time()) + 3600), "access_token": "new"})
        with patch.object(auth, "_refresh") as refresh:
            self.assertEqual(auth.get_vk_inbox_token(force_refresh=True, rejected_token="old"), "new")
            refresh.assert_not_called()

    def test_legacy_and_environment_cannot_refresh(self):
        auth.LEGACY_FILE.write_text("legacy", encoding="utf-8")
        self.assertEqual(auth.get_vk_inbox_token(), "legacy")
        with self.assertRaises(auth.VKAuthError):
            auth.get_vk_inbox_token(force_refresh=True, rejected_token="legacy")
        with patch.dict(os.environ, {"VK_INBOX_USER_TOKEN": "override"}):
            self.assertEqual(auth.get_vk_inbox_token(), "override")
            with self.assertRaises(auth.VKAuthError):
                auth.get_vk_inbox_token(force_refresh=True)

    def test_refresh_failure_preserves_record_and_cools_down(self):
        auth.save_record(self.record(1))
        with patch.object(auth, "_refresh", side_effect=auth.VKAuthError("ВК отклонил вход")) as refresh:
            for _ in range(2):
                with self.assertRaises(auth.VKAuthError):
                    auth.get_vk_inbox_token()
            self.assertEqual(refresh.call_count, 1)
        self.assertEqual(json.loads(auth.OAUTH_FILE.read_text())["access_token"], "old")

    def test_callback_requires_matching_state_and_redirect(self):
        url = auth.DEFAULT_REDIRECT + "?code=abc&device_id=dev&state=state"
        self.assertEqual(auth.parse_callback(url, "state"), ("abc", "dev"))
        with self.assertRaises(auth.VKAuthError):
            auth.parse_callback(url, "wrong")
        with self.assertRaises(auth.VKAuthError):
            auth.parse_callback(url.replace("oauth.vk.com", "example.com"), "state")

    def test_authorize_uses_pkce(self):
        query = parse_qs(urlparse(auth.authorization_url("123", auth.DEFAULT_REDIRECT, "s", "v" * 64)).query)
        self.assertEqual(query["code_challenge_method"], ["s256"])
        self.assertNotEqual(query["code_challenge"], ["v" * 64])
        self.assertEqual(query["scope"], ["wall"])
        self.assertNotIn("app_id", query)

    def test_validation_reports_vk_reason_without_token(self):
        response = Mock(status_code=200)
        response.json.return_value = {"error": {"error_code": 5,
                                               "error_msg": "access_token expired: secret"}}
        with patch.object(auth.requests, "post", return_value=response):
            with self.assertRaises(auth.VKAccessCheckError) as caught:
                auth.validate_suggestions("secret", ["group"])
        self.assertEqual(caught.exception.vk_error_code, 5)
        self.assertIn("expired", str(caught.exception))
        self.assertNotIn("secret", str(caught.exception))

    def test_validation_denial_does_not_replace_credentials(self):
        auth.save_record(self.record(1))
        groups = Mock(status_code=200)
        groups.json.return_value = {"response": {"groups": [{"id": 42, "screen_name": "group"}]}}
        denied = Mock(status_code=200)
        denied.json.return_value = {"error": {"error_code": 15}}
        with patch.object(auth.requests, "post", side_effect=[groups, denied]):
            with self.assertRaises(auth.VKAuthError):
                auth.validate_suggestions("new", ["group"])
        self.assertEqual(json.loads(auth.OAUTH_FILE.read_text())["access_token"], "old")

    def test_one_notification_per_outage(self):
        state = {}
        with patch.object(service, "_telegram_call") as send, patch.object(service, "_save_state"), \
             patch.object(service, "_warned", set()):
            service._warn_vk_auth_once(state, "bot", "chat", "Повторный вход")
            service._warn_vk_auth_once(state, "bot", "chat", "Повторный вход")
            self.assertEqual(send.call_count, 1)
            self.assertTrue(state["vk_auth_warning_sent"])


if __name__ == "__main__":
    unittest.main()
