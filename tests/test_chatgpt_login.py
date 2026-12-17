import base64
import hashlib
import io
import json
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from okxbot.chatgpt_login import CALLBACK, SCOPE, ChatGPTLogin
from okxbot.research import OpenAIClient
from okxbot.strategy import UserError
from test_workbench import Vault


class ChatGPTPlanTests(unittest.TestCase):
    def test_plan_model_reads_large_catalog(self):
        client = OpenAIClient("test-oauth-token", chatgpt_plan=True)
        catalog = {"models": [{"slug": "test-model", "visibility": "list", "metadata": "x" * 950_000}]}
        with patch.object(client.opener, "open", return_value=io.BytesIO(json.dumps(catalog).encode())):
            self.assertEqual(client.plan_model(), "test-model")

    def test_browser_flow_uses_pkce_and_discards_cancelled_attempt(self):
        login = ChatGPTLogin(Vault(), "12345678123412341234123456789012")
        url = urlsplit(login.begin(8765)["url"])
        params = {key: value[0] for key, value in parse_qs(url.query).items()}
        self.assertEqual(url.hostname, "auth.openai.com")
        self.assertEqual(params["redirect_uri"], f"http://127.0.0.1:8765{CALLBACK}")
        self.assertIn(SCOPE, params["scope"].split())
        challenge = base64.urlsafe_b64encode(hashlib.sha256(login.pending[2].encode()).digest()).decode().rstrip("=")
        self.assertEqual(params["code_challenge"], challenge)
        with self.assertRaises(UserError):
            login.complete({"state": "wrong"})
        with self.assertRaisesRegex(UserError, "取消"):
            login.complete({"state": params["state"], "error": "access_denied"})
        self.assertIsNone(login.pending)

    def test_callback_saves_only_verified_plan_session(self):
        import jwt
        from cryptography.hazmat.primitives.asymmetric import rsa
        from time import time
        from types import SimpleNamespace

        vault = Vault()
        login = ChatGPTLogin(vault, "12345678123412341234123456789012")
        login.begin(8765)
        state, nonce = login.pending[:2]
        signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        now = int(time())
        token = jwt.encode({"iss": "https://auth.openai.com", "aud": "oaiapp_test", "sub": "account",
                            "nonce": nonce, "iat": now, "exp": now + 300}, signing_key,
                           algorithm="RS256", headers={"kid": "test"})
        response = {"id_token": token, "access_token": "test-access", "refresh_token": "test-refresh",
                    "expires_in": 300, "scope": SCOPE}
        jwks = SimpleNamespace(get_signing_key_from_jwt=lambda _: SimpleNamespace(key=signing_key.public_key()))
        with patch.object(login, "token", return_value=response), patch.object(jwt, "PyJWKClient", return_value=jwks):
            login.complete({"state": state, "code": "test-code", "client_id": "oaiapp_test"})
        self.assertTrue(login.status()["connected"])
        self.assertEqual(login.access_token(), "test-access")
        self.assertNotIn("access_token", login.status())

    def test_plan_request_uses_completed_stream_without_api_only_settings(self):
        client = OpenAIClient("test-oauth-token", chatgpt_plan=True)
        plan = {"action": "answer", "reply": "测试"}
        event = {"type": "response.completed", "response": {"status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": json.dumps(plan)}]},
        ]}}
        fake_response = io.BytesIO(b"data: " + json.dumps(event).encode() + b"\n\n")
        with patch.object(client.opener, "open", return_value=fake_response) as opened:
            self.assertEqual(client.plan("test-model", {}, [{"role": "user", "content": "测试"}]), plan)
        payload = json.loads(opened.call_args.args[0].data)
        self.assertTrue(payload["stream"])
        self.assertFalse(payload["store"])
        self.assertNotIn("max_output_tokens", payload)
