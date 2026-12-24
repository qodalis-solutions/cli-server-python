"""Providers that need no package: ``console`` (logs), ``capture`` (a fake inbox) and ``webhook`` (chat, signed JSON POST)."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import hmac
import json
import re
import socket
import urllib.parse
from typing import Any

import httpx

# The guarded HTTP client moved into the abstractions (the HTTP action of flows and jobs uses it too); re-exported here
from qodalis_cli_server_abstractions.guarded_http import (  # noqa: F401
    GuardedBlockedError,
    GuardedFetchFn,
    GuardedResponse,
    guarded_fetch,
    is_public_address,
    resolve_public_address,
)

from .model import (CHANNELS, ICliMessageProvider, OutboundMessage, ProviderDeps, ProviderError, ProviderSendResult,
                    ProviderSettingDefinition, ProviderSettingsError, ProviderType, mask_address)


def _blocked(ip: Any) -> bool:
    """Loopback, private, link-local, CGNAT, ULA, multicast, unspecified, reserved, documentation (IPv4-mapped, NAT64, 6to4
    and Teredo IPv6 judged by the IPv4): the guard of the abstractions."""
    return not is_public_address(str(ip))


async def check_public_target(url: str) -> str:
    """Refuses a URL whose host resolves to a non-public address (the same rule as the content importer's feed guard; a temporary
    error, so failover can deliver); returns the address that was checked: the connection goes to it, with no second DNS lookup."""
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, parts.port or (443 if parts.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ProviderError("the webhook host does not resolve", False, "network") from exc
    if not infos or any(_blocked(ipaddress.ip_address(i[4][0].split("%")[0])) for i in infos):
        raise ProviderError("the webhook target is not a public address", False, "blocked_target")
    return infos[0][4][0].split("%")[0]


class ConsoleProvider:
    """Logs the message and counts it delivered (development)."""

    type = "console"
    channels = CHANNELS
    attachments = True

    def __init__(self, provider_id: str, deps: ProviderDeps) -> None:
        self.id = provider_id
        self._deps = deps

    async def send(self, m: OutboundMessage) -> ProviderSendResult:
        logger = self._deps.logger
        if logger is not None:
            files = f" [attachments: {', '.join(f'{a.name} ({a.size} bytes)' for a in m.attachments)}]" if m.attachments else ""
            logger.info(f"messaging[{self.id}]: {m.channel} to {', '.join(mask_address(a) for a in m.to)}: {m.subject or ''} {(m.text or '')[:200]}{files}".strip())
        return ProviderSendResult(f"console-{m.id}", "delivered")


class CaptureProvider:
    """Keeps the message in the capture inbox (a Console tab, ``GET /capture``): a fake inbox for development and tests."""

    type = "capture"
    channels = CHANNELS
    attachments = True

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
    attachments = True

    def __init__(self, provider_id: str, url: str, secret: str, deps: ProviderDeps) -> None:
        self.id = provider_id
        self._url = url
        self._secret = secret
        self._deps = deps

    async def send(self, m: OutboundMessage) -> ProviderSendResult:
        payload: dict[str, Any] = {"id": m.id, "channel": m.channel, "to": m.to, "subject": m.subject, "text": m.text, "html": m.html, "data": m.data}
        if m.attachments:  # base64 in the JSON, covered by the signature
            payload["attachments"] = [{"name": a.name, "contentType": a.content_type, "size": a.size, "content": a.content} for a in m.attachments]
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self._secret:
            headers["X-Qcli-Signature"] = "sha256=" + hmac.new(self._secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        url, extensions = self._url, {}
        if not self._deps.allow_private_hosts:
            ip = await check_public_target(self._url)
            parts = urllib.parse.urlsplit(self._url)
            host = parts.hostname or ""
            netloc = f"[{ip}]" if ":" in ip else ip
            if parts.port:
                netloc += f":{parts.port}"
            # Connect to the address that was checked; the Host header and the TLS server name stay the original host
            url = urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, parts.query, ""))
            headers["Host"] = host + (f":{parts.port}" if parts.port else "")
            extensions = {"sni_hostname": host}
        try:
            res = await self._deps.http.post(url, content=body, headers=headers, extensions=extensions)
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
