"""Local Sign in with ChatGPT for the optional ChatGPT plan gateway."""

import argparse
import base64
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import tempfile
import time
from urllib.parse import urlencode
from uuid import uuid4

import httpx
from jose import JWTError, jwt


ISSUER = "https://auth.openai.com"
RESOURCE = "https://api.openai.com/v1"
TOKEN_URL = f"{ISSUER}/api/accounts/oauth/token"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
DYNAMIC_CLIENT = "dynamic_agent_client"
CALLBACK_PORT = int(os.getenv("CHATGPT_PLAN_CALLBACK_PORT", "1455"))
if not 1 <= CALLBACK_PORT <= 65535:
    raise ValueError("CHATGPT_PLAN_CALLBACK_PORT must be a valid TCP port.")
CALLBACK_ORIGIN = f"http://127.0.0.1:{CALLBACK_PORT}"
CALLBACK = f"{CALLBACK_ORIGIN}/auth/callback"


class PlanError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class PlanConnection:
    def __init__(self, directory: Path | None = None):
        self.directory = directory or Path(os.getenv("CHATGPT_PLAN_DIR", "/state"))

    @contextmanager
    def lock(self):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.directory.chmod(0o700)
        fd = os.open(self.directory / "lock", os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def read(self, name):
        try:
            return json.loads((self.directory / f"{name}.json").read_text())
        except FileNotFoundError:
            return None

    def save(self, name, value):
        fd, path = tempfile.mkstemp(dir=self.directory)
        try:
            with os.fdopen(fd, "w") as target:
                json.dump(value, target)
            os.replace(path, self.directory / f"{name}.json")
        finally:
            Path(path).unlink(missing_ok=True)

    def create_sign_in_link(self):
        ticket = secrets.token_urlsafe(32)
        with self.lock():
            self.save("link", {"ticket": ticket, "expires": time.time() + 86400})
        return f"{CALLBACK_ORIGIN}/auth/start/{ticket}"

    def open_sign_in_link(self, ticket):
        with self.lock():
            link = self.read("link")
            if (not link or link["expires"] < time.time()
                    or not secrets.compare_digest(ticket.encode(), link["ticket"].encode())):
                raise PlanError(400, "This sign-in link is invalid or expired. Request a new link.")
            self.save("link", None)
        return self.login_url()

    def login_url(self):
        with self.lock():
            host = self.read("host") or f"urn:uuid:{uuid4()}"
            self.save("host", host)
            account = self.read("account") or {}
            attempt = {
                "state": secrets.token_urlsafe(32),
                "nonce": secrets.token_urlsafe(32),
                "verifier": secrets.token_urlsafe(48),
                "client_id": account.get("client_id", DYNAMIC_CLIENT),
                "subject": account.get("subject"),
                "expires": time.time() + 600,
            }
            self.save("pending", attempt)
        challenge = hashlib.sha256(attempt["verifier"].encode()).digest()
        params = {
            "client_id": attempt["client_id"], "ext_agent_host_id": host,
            "response_type": "code", "redirect_uri": CALLBACK, "resource": RESOURCE,
            "scope": f"openid profile email offline_access resource.invoke {PLAN_SCOPE}",
            "state": attempt["state"], "nonce": attempt["nonce"], "code_challenge_method": "S256",
            "code_challenge": base64.urlsafe_b64encode(challenge).decode().rstrip("="),
        }
        if attempt["client_id"] == DYNAMIC_CLIENT:
            params["agent_name_hint"] = "ChatterMate"
        return f"{ISSUER}/api/accounts/authorize?{urlencode(params)}"

    def complete(self, query):
        with self.lock():
            attempt = self.read("pending")
            if (not attempt or attempt["expires"] < time.time()
                    or not secrets.compare_digest(query.get("state", "").encode(), attempt["state"].encode())):
                raise PlanError(400, "The ChatGPT authorization request is invalid or expired.")
            self.save("pending", None)
            if query.get("error") or not query.get("code"):
                raise PlanError(400, "ChatGPT authorization was declined or interrupted.")
            client_id = query.get("client_id") or attempt["client_id"]
            if (not client_id.startswith("oaiapp_") or
                    attempt["client_id"] not in (DYNAMIC_CLIENT, client_id)):
                raise PlanError(400, "ChatGPT did not return the expected app registration.")
            reply = self.request_json("POST", TOKEN_URL, data={
                "grant_type": "authorization_code", "client_id": client_id, "code": query["code"],
                "code_verifier": attempt["verifier"], "redirect_uri": CALLBACK, "resource": RESOURCE,
            })
            claims = self.identity(reply.get("id_token"), client_id, attempt["nonce"])
            if attempt["subject"] and claims["sub"] != attempt["subject"]:
                raise PlanError(403, "Choose the ChatGPT account previously connected to ChatterMate.")
            account = {"client_id": client_id, "subject": claims["sub"], "id_token": reply["id_token"]}
            self.save("account", self.with_tokens(account, reply))

    @staticmethod
    def with_tokens(account, reply):
        scope = reply.get("scope")
        scopes = scope.split() if isinstance(scope, str) else account.get("scopes", [])
        if PLAN_SCOPE not in scopes:
            raise PlanError(403, "ChatGPT has not granted ChatterMate permission to use the plan.")
        access = reply.get("access_token")
        refresh = reply.get("refresh_token")
        expires = reply.get("expires_in")
        if (not isinstance(access, str) or not access or not isinstance(refresh, str) or not refresh
                or not isinstance(expires, (int, float)) or not 0 < expires <= 7 * 86400
                or str(reply.get("token_type", "")).casefold() != "bearer"):
            raise PlanError(502, "OpenAI returned incomplete authorization credentials.")
        return {**account, "access_token": access, "refresh_token": refresh,
                "expires": time.time() + expires, "scopes": scopes}

    @staticmethod
    def request_json(method, url, **kwargs):
        try:
            response = httpx.request(method, url, timeout=15, **kwargs)
            if response.status_code in (400, 401, 403) and url == TOKEN_URL:
                raise PlanError(401, "ChatGPT authorization was rejected. Reconnect the account.")
            response.raise_for_status()
            result = response.json()
            if not isinstance(result, dict):
                raise ValueError
            return result
        except (httpx.HTTPError, ValueError):
            raise PlanError(502, "OpenAI authorization or model discovery is unavailable.") from None

    def identity(self, token, client_id, nonce):
        jwks = self.request_json("GET", f"{ISSUER}/.well-known/jwks.json")
        try:
            claims = jwt.decode(token, jwks, algorithms=["RS256"], audience=client_id, issuer=ISSUER,
                                options={"require_exp": True, "require_sub": True,
                                         "require_iss": True, "require_aud": True, "verify_at_hash": False})
            if not claims["sub"] or claims.get("nonce") != nonce:
                raise JWTError
            if ((isinstance(claims["aud"], list) and len(claims["aud"]) > 1) or "azp" in claims):
                if claims.get("azp") != client_id:
                    raise JWTError
            return claims
        except (JWTError, TypeError, AttributeError):
            raise PlanError(403, "OpenAI account identity verification failed.") from None

    def access_token(self):
        with self.lock():
            account = self.read("account")
            if not account:
                raise PlanError(401, "Connect ChatterMate using Continue with ChatGPT first.")
            if account["expires"] <= time.time() + 60:
                reply = self.request_json("POST", TOKEN_URL, data={
                    "grant_type": "refresh_token", "client_id": account["client_id"],
                    "refresh_token": account["refresh_token"], "resource": RESOURCE,
                })
                account = self.with_tokens(account, reply)
                self.save("account", account)
            return account["access_token"]

    def models(self):
        result = self.request_json("GET", f"{RESOURCE}/models",
                                   headers={"Authorization": f"Bearer {self.access_token()}"})
        return [{"id": model["slug"], "name": model.get("display_name", model["slug"])}
                for model in result.get("models", []) if model.get("visibility") == "list" and model.get("slug")]

    def gateway_key(self):
        with self.lock():
            key = self.read("gateway")
            if not key:
                key = secrets.token_urlsafe(48)
                self.save("gateway", key)
            return key

    def disconnect(self):
        with self.lock():
            self.save("pending", None)
            self.save("link", None)
            account = self.read("account")
            if not account:
                return True
            try:
                result = httpx.post(f"{ISSUER}/api/accounts/oauth/revoke", timeout=15, data={
                    "token": account["refresh_token"], "token_type_hint": "refresh_token",
                    "client_id": account["client_id"],
                })
                return result.status_code == 200
            except httpx.HTTPError:
                return False
            finally:
                self.save("account", None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("connect", "models", "disconnect"))
    action = parser.parse_args().action
    connection = PlanConnection()
    try:
        if action == "connect":
            print(connection.create_sign_in_link())
        elif action == "models":
            print(json.dumps(connection.models(), ensure_ascii=False, indent=2))
        elif connection.disconnect():
            print("ChatGPT disconnected.")
        else:
            raise PlanError(502, "Local connection cleared. Revoke app access in ChatGPT Settings → Usage.")
    except PlanError as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
