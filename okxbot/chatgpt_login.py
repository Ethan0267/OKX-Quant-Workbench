"""Loopback OAuth for using the owner's ChatGPT plan."""

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from .okx import NoRedirect
from .strategy import UserError

ISSUER = "https://auth.openai.com"
RESOURCE = "https://api.openai.com/v1"
CALLBACK = "/auth/chatgpt/callback"
ACCOUNT = "chatgpt-plan"
SCOPE = "chatgpt.tokens.use.direct"
SCOPES = f"openid profile email offline_access resource.invoke {SCOPE}"


def require_jwt():
    try:
        import jwt
        return jwt
    except ImportError:
        raise UserError("请先从项目目录运行 .venv/bin/python3 -m pip install -r requirements.txt。") from None


class ChatGPTLogin:
    def __init__(self, vault, instance):
        self.vault = vault
        self.host_id = f"urn:uuid:{instance[:8]}-{instance[8:12]}-{instance[12:16]}-{instance[16:20]}-{instance[20:]}"
        self.lock = threading.Lock()
        self.pending = None
        self.message = ""

    def status(self):
        current = self.vault.load(ACCOUNT) or {}
        return {"connected": bool(current.get("access_token")), "email": current.get("email", ""),
                "message": self.message}

    def begin(self, port):
        require_jwt()
        with self.lock:
            self.message = ""
            saved = self.vault.load(ACCOUNT) or {}
            state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
            redirect = f"http://127.0.0.1:{port}{CALLBACK}"
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
            self.pending = (state, nonce, verifier, redirect, saved, time.monotonic() + 600)
            params = dict(client_id=saved.get("client_id") or "dynamic_agent_client", ext_agent_host_id=self.host_id,
                          response_type="code", redirect_uri=redirect, scope=SCOPES, resource=RESOURCE,
                          state=state, nonce=nonce, code_challenge_method="S256", code_challenge=challenge)
            if not saved.get("client_id"):
                params["agent_name_hint"] = "OKX 量化交易台"
            elif saved.get("email"):
                params["login_hint"] = saved["email"]
            return {"url": ISSUER + "/api/accounts/authorize?" + urlencode(params)}

    @staticmethod
    def token(**params):
        request = Request(ISSUER + "/api/accounts/oauth/token", data=urlencode(
            dict(params, resource=RESOURCE)).encode(), headers={"Content-Type": "application/x-www-form-urlencoded"})
        try:
            with build_opener(NoRedirect()).open(request, timeout=18) as response:
                value = json.loads(response.read(262_144))
            if not isinstance(value, dict) or not value.get("access_token") or not value.get("refresh_token"):
                raise ValueError
            return value
        except (OSError, ValueError):
            raise UserError("ChatGPT 会话未能建立或续期，请重新登录。") from None

    def complete(self, query):
        with self.lock:
            pending = self.pending
            if not pending or not hmac.compare_digest(query.get("state", "").encode(), pending[0].encode()):
                raise UserError("ChatGPT 登录请求已失效，请从交易台重新开始。")
            self.pending = None
            _, nonce, verifier, redirect, saved, deadline = pending
            if time.monotonic() > deadline or not query.get("code"):
                raise UserError("ChatGPT 登录已取消或超时，请从交易台重试。")
            client_id = saved.get("client_id") or query.get("client_id", "")
            if not client_id.startswith("oaiapp_") or query.get("client_id", client_id) != client_id:
                raise UserError("ChatGPT 未返回有效的应用授权。")
            tokens = self.token(grant_type="authorization_code", client_id=client_id, code=query["code"],
                                code_verifier=verifier, redirect_uri=redirect)
            jwt = require_jwt()
            try:
                raw = tokens["id_token"]
                signing_key = jwt.PyJWKClient(ISSUER + "/.well-known/jwks.json", timeout=8).get_signing_key_from_jwt(raw)
                identity = jwt.decode(raw, signing_key.key, issuer=ISSUER, audience=client_id, algorithms=["RS256"],
                                      options={"require": ["sub", "exp", "iat", "nonce"]}, leeway=5)
                if identity["nonce"] != nonce or not identity["sub"] or saved.get("sub", identity["sub"]) != identity["sub"]:
                    raise ValueError
            except (KeyError, ValueError, TypeError, jwt.PyJWTError):
                raise UserError("无法验证 ChatGPT 账号身份，请重新登录。") from None
            self.save_tokens({"client_id": client_id, "email": identity.get("email", ""), "sub": identity["sub"]}, tokens)
            self.message = ""

    def save_tokens(self, profile, tokens):
        if SCOPE not in tokens.get("scope", profile.get("scope", "")).split():
            raise UserError("请在 ChatGPT 授权页允许使用订阅额度。")
        session = dict(profile, access_token=tokens["access_token"], refresh_token=tokens["refresh_token"],
                       scope=tokens.get("scope", profile.get("scope")), expiry=time.time() + int(tokens["expires_in"]))
        self.vault.save(ACCOUNT, session)
        return session

    def access_token(self):
        with self.lock:
            session = self.vault.load(ACCOUNT) or {}
            if not session.get("access_token"):
                raise UserError("请先在「AI 接口设置」使用 ChatGPT 登录。")
            if session["expiry"] <= time.time() + 60:
                tokens = self.token(grant_type="refresh_token", client_id=session["client_id"],
                                    refresh_token=session["refresh_token"])
                session = self.save_tokens(session, tokens)
            return session["access_token"]
