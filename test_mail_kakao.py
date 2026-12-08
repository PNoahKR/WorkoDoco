import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from mail_kakao import CALLBACK, TEXT_LIMIT, KakaoAccount, make_kakao_sender


class KakaoTest(unittest.TestCase):
    def test_oauth_saves_and_refreshes_token_without_losing_old_refresh_token(self):
        path = Path(".mail-agent") / f"kakao-test-{uuid4().hex}.sqlite3"
        self.addCleanup(path.unlink, missing_ok=True)
        account = KakaoAccount("test-app", "test-secret", path)
        with patch("mail_kakao.authorize", return_value="test-code"), patch("mail_kakao.post_form") as post:
            post.side_effect = [
                (200, {"access_token": "first", "refresh_token": "refresh", "expires_in": 3600,
                       "scope": "talk_message"}),
                (200, {"access_token": "second", "expires_in": 3600}),
                (200, {"access_token": "third", "expires_in": 3600}),
            ]
            account.connect()
            self.assertEqual(account.access_token(), "first")
            self.assertEqual(account.access_token(rejected="first"), "second")
            self.assertEqual(account.access_token(rejected="second"), "third")
            initial = post.call_args_list[0].args[2]
            self.assertEqual(initial["redirect_uri"], CALLBACK)
            self.assertEqual(initial["grant_type"], "authorization_code")
            for request in post.call_args_list[1:]:
                fields = request.args[2]
                self.assertEqual(fields["refresh_token"], "refresh")
                self.assertEqual(fields["client_secret"], "test-secret")

    def test_self_message_uses_kakao_template_and_refreshes_on_unauthorized(self):
        account = Mock()
        account.access_token.side_effect = ["preflight", "expired", "renewed"]
        with patch("mail_kakao.post_form", side_effect=[(401, {}), (200, {"result_code": 0})]) as post:
            send = make_kakao_sender(account, "https://example.invalid")
            self.assertEqual(send("test-id", "요" * 250), (200, 0))
            host, path, fields, access = post.call_args.args
            self.assertEqual((host, path, access),
                             ("kapi.kakao.com", "/v2/api/talk/memo/default/send", "renewed"))
            payload = json.loads(fields["template_object"])
            self.assertEqual(payload["object_type"], "text")
            self.assertEqual(len(payload["text"]), TEXT_LIMIT)
            self.assertEqual(payload["link"]["web_url"], "https://example.invalid")
            account.access_token.assert_called_with(rejected="expired")
