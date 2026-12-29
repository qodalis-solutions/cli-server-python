"""Sends push notifications through Firebase Cloud Messaging (HTTP v1) with a service account's OAuth token, cached until it
expires.  The RS256 assertion is signed with ``cryptography`` (no google-auth)."""

from __future__ import annotations

import asyncio
import base64
import json
import re
from datetime import datetime, timedelta
from typing import Any, Optional
from urllib.parse import quote

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from qodalis_server_messaging.model import (
    OutboundMessage,
    ProviderDeps,
    ProviderError,
    ProviderSendResult,
    ProviderSettingDefinition,
    ProviderSettingsError,
    ProviderType,
)

SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
DEFAULT_FCM = "https://fcm.googleapis.com"
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"


def _b64url(data: "bytes | str") -> str:
    raw = data.encode() if isinstance(data, str) else data
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def read_service_account(value: str, allow_files: bool = True) -> dict[str, Any]:
    """Parses the service account: its JSON text, or (only from code, ``allow_files``) the path of the file.  Any problem is a
    ``ProviderSettingsError('serviceAccount')``: never a message that could carry a file's content or path."""
    try:
        text = (value or "").strip()
        if not text.startswith("{"):
            if not allow_files or not text:
                raise ValueError
            with open(text, "r", encoding="utf-8") as fh:
                text = fh.read()
        sa = json.loads(text)
    except Exception:  # noqa: BLE001 - deliberately opaque
        raise ProviderSettingsError("serviceAccount") from None
    if not isinstance(sa, dict) or not all(isinstance(sa.get(k), str) and sa.get(k) for k in ("project_id", "client_email", "private_key")):
        raise ProviderSettingsError("serviceAccount")
    try:
        serialization.load_pem_private_key(sa["private_key"].encode(), password=None)
    except Exception:  # noqa: BLE001
        raise ProviderSettingsError("serviceAccount") from None
    return sa


def _retry_after(res: httpx.Response) -> Optional[float]:
    try:
        value = float(res.headers.get("retry-after", ""))
    except ValueError:
        return None
    return value if value > 0 else None


class FcmProvider:
    type = "fcm"
    channels = ("push",)

    def __init__(self, id: str, account: dict[str, Any], deps: ProviderDeps, fcm_url: str = DEFAULT_FCM, token_url: Optional[str] = None) -> None:
        self.id = id
        self._account = account
        self._deps = deps
        self._fcm = fcm_url.rstrip("/")
        self._token_url = token_url or account.get("token_uri") or DEFAULT_TOKEN_URI
        self._key = serialization.load_pem_private_key(account["private_key"].encode(), password=None)
        self._token: Optional[tuple[str, datetime]] = None  # (value, expires at)
        self._lock = asyncio.Lock()

    # -- OAuth ---------------------------------------------------------------------------------------------------------

    def _assertion(self, now: datetime) -> str:
        iat = int(now.timestamp())
        header = _b64url(_json({"alg": "RS256", "typ": "JWT"}))
        claims = _b64url(_json({"iss": self._account["client_email"], "scope": SCOPE, "aud": self._token_url, "iat": iat, "exp": iat + 3600}))
        signature = self._key.sign(f"{header}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256())  # type: ignore[union-attr]
        return f"{header}.{claims}.{_b64url(signature)}"

    async def _access_token(self, force: bool = False) -> str:
        async with self._lock:  # single flight: concurrent sends share one fetch
            now = self._deps.now()
            if not force and self._token and (self._token[1] - now).total_seconds() > 60:
                return self._token[0]
            self._token = None
            data = {"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": self._assertion(now)}
            try:
                res = await self._deps.http.post(self._token_url, data=data, timeout=self._deps.timeout)
            except httpx.HTTPError as err:
                raise ProviderError(f"Google sign-in is unreachable: {type(err).__name__}", False, "network") from None
            if res.status_code >= 400:
                # 400/401 may be a clock or key hiccup: temporary like the Node provider; other 4xx permanent
                permanent = res.status_code not in (400, 401) and res.status_code < 500 and res.status_code != 429
                raise ProviderError(f"Google sign-in answered HTTP {res.status_code}", permanent, f"oauth_{res.status_code}",
                                    _retry_after(res) if res.status_code == 429 else None)
            try:
                body = res.json()
            except ValueError:
                body = {}
            if not isinstance(body, dict) or not body.get("access_token"):
                raise ProviderError("Google sign-in returned no token", True, "oauth")
            expires_in = body.get("expires_in")
            seconds = expires_in if isinstance(expires_in, (int, float)) else 3600
            self._token = (str(body["access_token"]), now + timedelta(seconds=seconds))
            return self._token[0]

    # -- send ----------------------------------------------------------------------------------------------------------

    @staticmethod
    def _payload(m: OutboundMessage, token: str) -> dict[str, Any]:
        data = {k: v if isinstance(v, str) else _json(v) for k, v in (m.data or {}).items()}
        message: dict[str, Any] = {"token": token}
        if m.subject or m.text:
            notification: dict[str, str] = {}
            if m.subject:
                notification["title"] = m.subject
            if m.text:
                notification["body"] = m.text
            message["notification"] = notification
        if data:
            message["data"] = data
        if m.priority == "high":
            message["android"] = {"priority": "HIGH"}
        return {"message": message}

    async def _send_one(self, m: OutboundMessage, token: str, retried: bool = False) -> str:
        auth = await self._access_token(retried)
        url = f"{self._fcm}/v1/projects/{quote(self._account['project_id'], safe='')}/messages:send"
        try:
            res = await self._deps.http.post(url, json=self._payload(m, token), headers={"Authorization": f"Bearer {auth}"}, timeout=self._deps.timeout)
        except httpx.HTTPError as err:
            raise ProviderError(f"FCM is unreachable: {type(err).__name__}", False, "network") from None
        try:
            body = res.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        if res.status_code < 300 and body.get("name"):
            return str(body["name"])
        error = body.get("error") if isinstance(body.get("error"), dict) else {}
        details = [d for d in (error.get("details") or []) if isinstance(d, dict)]
        status = error.get("status") or ""
        code = next((d["errorCode"] for d in details if d.get("errorCode")), status)
        text = error.get("message") if isinstance(error.get("message"), str) else ""
        message = f"FCM answered HTTP {res.status_code} {code}" + (f": {text}" if text else "")
        if res.status_code in (401, 403):
            # 403 (wrong project, SENDER_ID_MISMATCH, permission denied) is a configuration error, never the token's fault
            self._token = None  # drop the cached token
            if res.status_code == 401 and not retried:
                return await self._send_one(m, token, True)
            raise ProviderError(message, False, code or f"http_{res.status_code}")
        if code == "UNREGISTERED":
            raise ProviderError(message, True, "UNREGISTERED", None, [token])
        if res.status_code == 404:  # a 404 without UNREGISTERED (project not found, ...) is a configuration error
            raise ProviderError(message, False, code or "http_404")
        if code == "INVALID_ARGUMENT" or res.status_code == 400:
            # Only a complaint about the token marks it invalid; a bad payload is the message's fault
            about_token = any(re.search("token", str(v.get("field", "")), re.I) for d in details for v in (d.get("fieldViolations") or []) if isinstance(v, dict)) \
                or bool(re.search("registration token|not a valid FCM", text, re.I))
            raise ProviderError(message, True, "INVALID_ARGUMENT", None, [token] if about_token else [])
        if res.status_code in (429, 408) or res.status_code >= 500:
            raise ProviderError(message, False, code or f"http_{res.status_code}", _retry_after(res))
        raise ProviderError(message, True, code or f"http_{res.status_code}")

    async def send(self, message: OutboundMessage) -> ProviderSendResult:
        # One overall deadline for the token fetch and every per-token call
        try:
            return await asyncio.wait_for(self._send_all(message), self._deps.timeout)
        except asyncio.TimeoutError:
            raise ProviderError("FCM did not answer in time", False, "timeout") from None

    async def _send_all(self, message: OutboundMessage) -> ProviderSendResult:
        names: list[str] = []
        invalid: list[str] = []
        last: Optional[ProviderError] = None
        for token in message.to:
            try:
                names.append(await self._send_one(message, token))
            except ProviderError as err:
                if not err.permanent:
                    raise  # a temporary error retries the whole message
                invalid.extend(err.invalid_addresses or [])
                last = err
        if not names and last is not None:
            raise ProviderError(str(last), True, last.code, None, invalid)
        return ProviderSendResult(names[0], "sent", invalid or None)

    async def test(self) -> None:
        await self._access_token(True)


def _create(id: str, settings: dict[str, Any], deps: ProviderDeps) -> FcmProvider:
    account = read_service_account(str(settings.get("serviceAccount") or ""), deps.allow_files is not False)
    return FcmProvider(id, account, deps, str(settings.get("baseUrl") or DEFAULT_FCM), str(settings.get("tokenUrl") or "") or None)


PROVIDER_TYPE = ProviderType(
    type="fcm",
    title="Firebase Cloud Messaging (push)",
    channels=("push",),
    settings=[
        ProviderSettingDefinition("serviceAccount", "Service account", "text", True, True,
                                  description="The JSON text of the service account key (a file path only works for a provider made in code)"),
        ProviderSettingDefinition("baseUrl", "FCM base URL", "string", False, False, description="Override of https://fcm.googleapis.com (for tests)"),
        ProviderSettingDefinition("tokenUrl", "OAuth token URL", "string", False, False, description="Override of the service account's token_uri (for tests)"),
    ],
    create=_create,
)
