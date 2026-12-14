"""Resend email provider (port of the Node reference ``plugins/messaging-resend/provider.ts``): sends through the Resend API
and reads its delivery webhooks, signed with Svix headers."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
from typing import Any, Optional

import httpx

from qodalis_cli_messaging.model import (
    ICliMessageProvider,  # noqa: F401  (the contract this class implements)
    MessagingError,
    OutboundMessage,
    ProviderDeps,
    ProviderError,
    ProviderSendResult,
    ProviderSettingDefinition,
    ProviderSettingsError,
    ProviderType,
    ProviderWebhookEvent,
    ProviderWebhookRequest,
)

DEFAULT_BASE_URL = "https://api.resend.com"
TOLERANCE_SECONDS = 300


class ResendProvider:
    """Sends email through the Resend API and reads its delivery webhooks."""

    type = "resend"
    channels = ("email",)

    def __init__(self, id: str, api_key: str, from_address: str, webhook_secret: Optional[str], base_url: str, deps: ProviderDeps) -> None:
        self.id = id
        self._api_key = api_key
        self._from = from_address
        self._webhook_secret = webhook_secret
        self._base_url = base_url
        self._deps = deps

    async def _call(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json", **kwargs.pop("headers", {})}
        try:
            return await self._deps.http.request(method, f"{self._base_url}{path}", headers=headers, timeout=self._deps.timeout, **kwargs)
        except httpx.TimeoutException:
            raise ProviderError("Resend did not answer in time", False, "timeout") from None
        except httpx.HTTPError:
            raise ProviderError("Resend is unreachable", False, "network") from None

    async def send(self, message: OutboundMessage) -> ProviderSendResult:
        body: dict[str, Any] = {"from": self._from, "to": list(message.to), "subject": message.subject, "text": message.text, "html": message.html}
        if message.headers:
            body["headers"] = dict(message.headers)
        if message.tags:
            body["tags"] = [{"name": "tag", "value": re.sub(r"[^A-Za-z0-9_-]", "_", t)[:256]} for t in message.tags[:5]]
        res = await self._call("POST", "/emails", content=json.dumps(body), headers={"Idempotency-Key": message.id})
        payload: dict[str, Any] = {}
        try:
            parsed = res.json()
            if isinstance(parsed, dict):
                payload = parsed
        except ValueError:
            pass
        status = res.status_code
        if 200 <= status < 300 and payload.get("id"):
            return ProviderSendResult(provider_message_id=str(payload["id"]), status="sent")
        error = f"Resend answered HTTP {status}"
        name = payload.get("name") if isinstance(payload.get("name"), str) else None
        if status == 429 or status >= 500 or status == 408:
            retry_after: Optional[float] = None
            try:
                value = float(res.headers.get("retry-after", ""))
                if value > 0 and value != float("inf"):
                    retry_after = value
            except ValueError:
                pass
            raise ProviderError(error, False, f"http_{status}", retry_after)
        # 401/403 are the key or the sender domain: the next provider may work, so it is not an invalid address
        if status in (401, 403):
            raise ProviderError(error, False, f"http_{status}")
        text = payload.get("message") if isinstance(payload.get("message"), str) else ""
        invalid = name == "invalid_to_address" or re.search(r"invalid.*(to|recipient)", text, re.IGNORECASE) is not None
        raise ProviderError(error, True, name or f"http_{status}", None, list(message.to) if invalid else None)

    async def test(self) -> None:
        res = await self._call("GET", "/domains")
        if not res.is_success:
            raise ProviderError(f"Resend answered HTTP {res.status_code}{' (the API key is not valid)' if res.status_code == 401 else ''}", False)

    def parse_webhook(self, request: ProviderWebhookRequest) -> list[ProviderWebhookEvent]:
        secret = self._webhook_secret
        if not secret:
            raise MessagingError("the webhook signing secret is not set", 401)
        headers = request.headers
        msg_id = headers.get("svix-id")
        timestamp = headers.get("svix-timestamp")
        signatures = headers.get("svix-signature")
        if not msg_id or not timestamp or not signatures:
            raise MessagingError("missing signature headers", 401)
        try:
            age = abs(self._deps.now().timestamp() - float(timestamp))
        except ValueError:
            age = float("inf")
        if not age <= TOLERANCE_SECONDS:
            raise MessagingError("the webhook timestamp is too old or too new", 401)
        try:
            key = base64.b64decode(secret[6:] if secret.startswith("whsec_") else secret)
        except (binascii.Error, ValueError):
            raise MessagingError("the webhook signature is not valid", 401) from None
        expected = hmac.new(key, f"{msg_id}.{timestamp}.{request.body}".encode("utf-8"), hashlib.sha256).digest()
        valid = False
        for entry in signatures.split(" "):
            version, _, value = entry.partition(",")
            if version != "v1" or not value:
                continue
            try:
                given = base64.b64decode(value)
            except (binascii.Error, ValueError):
                continue
            if hmac.compare_digest(given, expected):
                valid = True
        if not valid:
            raise MessagingError("the webhook signature is not valid", 401)
        try:
            event = json.loads(request.body)
        except ValueError:
            raise MessagingError("the webhook body is not JSON", 400) from None
        if not isinstance(event, dict):
            raise MessagingError("the webhook body is not JSON", 400)
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        email_id = data.get("email_id")
        if not email_id:
            return []
        to = data.get("to")
        address = to[0] if isinstance(to, list) and to else None
        base = {"provider_message_id": str(email_id), "address": address}
        kind = event.get("type")
        if kind == "email.delivered":
            return [ProviderWebhookEvent(status="delivered", **base)]
        if kind == "email.bounced":
            bounce = data.get("bounce") if isinstance(data.get("bounce"), dict) else {}
            return [ProviderWebhookEvent(status="bounced", detail=bounce.get("message") or "bounced", hard=str(bounce.get("type") or "Permanent").lower() == "permanent", **base)]
        if kind == "email.complained":
            return [ProviderWebhookEvent(status="complained", detail="the recipient marked it as spam", **base)]
        if kind == "email.delivery_delayed":
            return [ProviderWebhookEvent(status="event", detail="delivery delayed", **base)]
        if kind == "email.failed":
            return [ProviderWebhookEvent(status="failed", detail=data.get("reason") or "failed", **base)]
        return []


def _create(id: str, settings: dict[str, Any], deps: ProviderDeps) -> ResendProvider:
    api_key = str(settings.get("apiKey") or "").strip()
    from_address = str(settings.get("from") or "").strip()
    if not api_key:
        raise ProviderSettingsError("apiKey")
    if not from_address:
        raise ProviderSettingsError("from")
    secret = settings.get("webhookSecret")
    base_url = str(settings.get("baseUrl") or DEFAULT_BASE_URL).rstrip("/")
    return ResendProvider(id, api_key, from_address, str(secret) if secret else None, base_url, deps)


PROVIDER_TYPE = ProviderType(
    type="resend",
    title="Resend (email)",
    channels=["email"],
    settings=[
        ProviderSettingDefinition(key="apiKey", label="API key", type="string", required=True, secret=True),
        ProviderSettingDefinition(key="from", label="From", type="string", required=True, description="Ana <ana@example.com>, a verified domain"),
        ProviderSettingDefinition(key="webhookSecret", label="Webhook signing secret", type="string", secret=True,
                                  description="whsec_...; the webhook URL is /api/qcli/messaging/webhooks/<provider id>"),
        ProviderSettingDefinition(key="baseUrl", label="API URL", type="string", default=DEFAULT_BASE_URL),
    ],
    create=_create,
)
