"""Providers that need no package: ``console`` (logs), ``capture`` (a fake inbox) and ``webhook`` (chat, signed JSON POST)."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from typing import Any

import httpx

from .model import (CHANNELS, ICliMessageProvider, OutboundMessage, ProviderDeps, ProviderError, ProviderSendResult,
                    ProviderSettingDefinition, ProviderSettingsError, ProviderType)


class ConsoleProvider:
    """Logs the message and counts it delivered (development)."""

    type = "console"
    channels = CHANNELS

    def __init__(self, provider_id: str, deps: ProviderDeps) -> None:
        self.id = provider_id
        self._deps = deps

    async def send(self, m: OutboundMessage) -> ProviderSendResult:
        logger = self._deps.logger
        if logger is not None:
            logger.info(f"messaging[{self.id}]: {m.channel} to {', '.join(m.to)}: {m.subject or ''} {(m.text or '')[:200]}".strip())
        return ProviderSendResult(f"console-{m.id}", "delivered")


class CaptureProvider:
    """Keeps the message in the capture inbox (a Console tab, ``GET /capture``): a fake inbox for development and tests."""

    type = "capture"
    channels = CHANNELS

    def __init__(self, provider_id: str, deps: ProviderDeps) -> None:
        self.id = provider_id
        self._deps = deps

    async def send(self, m: OutboundMessage) -> ProviderSendResult:
        if self._deps.capture is not None:
            await self._deps.capture(m)
        return ProviderSendResult(f"capture-{m.id}", "delivered")


class WebhookProvider:
    """POSTs the message as JSON to a URL, signed: ``X-Qcli-Signature: sha256=<hex HMAC of the body with the secret>``."""

    type = "webhook"
    channels = ("chat",)

    def __init__(self, provider_id: str, url: str, secret: str, deps: ProviderDeps) -> None:
        self.id = provider_id
        self._url = url
        self._secret = secret
        self._deps = deps

    async def send(self, m: OutboundMessage) -> ProviderSendResult:
        body = json.dumps({"id": m.id, "channel": m.channel, "to": m.to, "subject": m.subject, "text": m.text, "html": m.html, "data": m.data},
                          ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self._secret:
            headers["X-Qcli-Signature"] = "sha256=" + hmac.new(self._secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        try:
            res = await self._deps.http.post(self._url, content=body, headers=headers)
        except httpx.TimeoutException as exc:
            raise ProviderError("the webhook timed out", False, "timeout") from exc
        except httpx.HTTPError as exc:
            raise ProviderError(f"the webhook is unreachable: {type(exc).__name__}", False, "network") from exc
        if res.is_success:
            return ProviderSendResult(res.headers.get("x-message-id") or f"webhook-{m.id}", "sent")
        retryable = res.status_code >= 500 or res.status_code in (429, 408)
        try:
            retry_after = float(res.headers.get("retry-after", ""))
        except ValueError:
            retry_after = 0.0
        raise ProviderError(f"the webhook answered HTTP {res.status_code}", not retryable, f"http_{res.status_code}",
                            retry_after if retry_after > 0 else None)

    async def test(self) -> None:
        if not re.match(r"^https?://", self._url, re.IGNORECASE):
            raise ValueError("the URL must be http or https")


CONSOLE_PROVIDER_TYPE = ProviderType("console", "Console (log)", CHANNELS, [], lambda i, _s, deps: ConsoleProvider(i, deps))
CAPTURE_PROVIDER_TYPE = ProviderType("capture", "Capture inbox (fake, for development)", CHANNELS, [], lambda i, _s, deps: CaptureProvider(i, deps))


def _create_webhook(provider_id: str, settings: dict[str, Any], deps: ProviderDeps) -> ICliMessageProvider:
    url = str(settings.get("url") or "").strip()
    if not re.match(r"^https?://\S+$", url, re.IGNORECASE):
        raise ProviderSettingsError("url")
    return WebhookProvider(provider_id, url, str(settings.get("secret") or ""), deps)


WEBHOOK_PROVIDER_TYPE = ProviderType("webhook", "Webhook (chat)", ("chat",), [
    ProviderSettingDefinition("url", "URL", "string", required=True, description="Receives a JSON POST per message"),
    ProviderSettingDefinition("secret", "Secret", "string", secret=True, description="Signs the body: X-Qcli-Signature: sha256=<hex HMAC>"),
], _create_webhook)

BUILTIN_PROVIDER_TYPES = [CONSOLE_PROVIDER_TYPE, CAPTURE_PROVIDER_TYPE, WEBHOOK_PROVIDER_TYPE]
