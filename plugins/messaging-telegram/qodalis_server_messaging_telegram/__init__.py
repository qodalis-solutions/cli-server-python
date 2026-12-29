"""Telegram bot provider for the messaging plugin (port of the Node ``plugins/messaging-telegram``)."""

from __future__ import annotations

import base64
import re
from typing import Any, Optional

import httpx

from qodalis_server_messaging.model import (
    IQdMessageProvider,
    OutboundMessage,
    ProviderDeps,
    ProviderError,
    ProviderSendResult,
    ProviderSettingDefinition,
    ProviderSettingsError,
    ProviderType,
)

PARSE_MODES = ("Markdown", "MarkdownV2", "HTML")
DEFAULT_BASE_URL = "https://api.telegram.org"
_TOKEN_SHAPE = re.compile(r"^\d+:[A-Za-z0-9_\-]+$")
_DEAD_CHAT = re.compile(r"chat not found|user is deactivated|bot was blocked|bot was kicked|have no rights to send", re.I)


class TelegramProvider:
    """Sends chat messages through a Telegram bot (``sendMessage``; the recipients are chat ids)."""

    type = "telegram"
    channels = ("chat",)
    attachments = True

    def __init__(self, id: str, bot_token: str, deps: ProviderDeps, base_url: str = DEFAULT_BASE_URL) -> None:
        self.id = id
        self._token = bot_token
        self._deps = deps
        self._base = base_url.rstrip("/")

    def _redact(self, text: str) -> str:
        return text.replace(self._token, "***") if self._token else text

    async def _call(self, method: str, body: Optional[dict] = None, files: Optional[dict] = None) -> tuple[int, dict]:
        # The token is part of the URL: never put the URL (or the token) in an error
        try:
            if files is not None:
                # Multipart: the content type (with the boundary) is set by the client
                res = await self._deps.http.post(
                    f"{self._base}/bot{self._token}/{method}", data=body or {}, files=files, timeout=self._deps.timeout
                )
            else:
                res = await self._deps.http.post(
                    f"{self._base}/bot{self._token}/{method}", json=body or {}, timeout=self._deps.timeout
                )
        except httpx.TimeoutException:
            raise ProviderError("Telegram timed out", False, "timeout") from None
        except Exception as err:  # noqa: BLE001 - any transport failure is temporary
            raise ProviderError(f"Telegram is unreachable: {self._redact(str(err))}", False, "network") from None
        try:
            data = res.json()
        except Exception:  # noqa: BLE001
            data = {}
        return res.status_code, data if isinstance(data, dict) else {}

    def _result(self, status: int, data: dict, chat_id: str) -> str:
        """Reads a Telegram answer into the id of the message it made, or raises the :class:`ProviderError` the answer means."""
        result = data.get("result")
        if data.get("ok") and isinstance(result, dict) and result.get("message_id") is not None:
            return f"{chat_id}:{result['message_id']}"
        description = str(data.get("description") or "")
        message = f"Telegram answered HTTP {status}" + (f": {self._redact(description)}" if description else "")
        if status == 429:
            retry = (data.get("parameters") or {}).get("retry_after") or 1
            raise ProviderError(message, False, "rate_limited", retry)
        if status == 403 or _DEAD_CHAT.search(description):
            raise ProviderError(message, True, "blocked" if status == 403 else "chat_not_found", None, [chat_id])
        if status >= 500 or status == 0:
            raise ProviderError(message, False, f"http_{status}")
        # 401 is the bot token: the next provider may work
        if status == 401:
            raise ProviderError(message, False, "unauthorized")
        raise ProviderError(message, True, f"http_{status}")

    async def _send_one(self, m: OutboundMessage, chat_id: str) -> str:
        mode = (m.data or {}).get("parseMode")
        text = "\n".join(p for p in (m.subject, m.text or "") if p)
        body: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if isinstance(mode, str) and mode in PARSE_MODES:
            body["parse_mode"] = mode
        status, data = await self._call("sendMessage", body)
        sent = self._result(status, data, chat_id)
        # The files follow the text, one ``sendDocument`` each (multipart); a failure is handled like the text's
        for a in m.attachments or []:
            status, data = await self._call(
                "sendDocument", {"chat_id": chat_id}, {"document": (a.name, base64.b64decode(a.content), a.content_type)}
            )
            self._result(status, data, chat_id)
        return sent

    async def send(self, message: OutboundMessage) -> ProviderSendResult:
        ids: list[str] = []
        invalid: list[str] = []
        last: Optional[ProviderError] = None
        for chat in message.to:
            try:
                ids.append(await self._send_one(message, chat))
            except ProviderError as err:
                if not err.permanent:
                    raise
                invalid.extend(err.invalid_addresses or [])
                last = err
        if not ids and last is not None:
            raise ProviderError(str(last), True, last.code, None, invalid)
        return ProviderSendResult(provider_message_id=ids[0], status="sent", invalid_addresses=invalid or None)

    async def test(self) -> None:
        status, data = await self._call("getMe")
        if not data.get("ok"):
            description = data.get("description")
            raise RuntimeError(f"Telegram answered HTTP {status}" + (f": {self._redact(str(description))}" if description else ""))


def _create(id: str, settings: dict[str, Any], deps: ProviderDeps) -> IQdMessageProvider:
    token = str(settings.get("botToken") or "").strip()
    if not _TOKEN_SHAPE.match(token):
        raise ProviderSettingsError("botToken")
    base = str(settings.get("baseUrl") or "").strip() or DEFAULT_BASE_URL
    if not re.match(r"^https?://", base):
        raise ProviderSettingsError("baseUrl")
    return TelegramProvider(id, token, deps, base)


PROVIDER_TYPE = ProviderType(
    type="telegram",
    title="Telegram bot (chat)",
    channels=("chat",),
    settings=[
        ProviderSettingDefinition(key="botToken", label="Bot token", type="string", required=True, secret=True, description="From @BotFather"),
        ProviderSettingDefinition(key="baseUrl", label="API base URL", type="string", default=DEFAULT_BASE_URL, description="Only changed in tests"),
    ],
    create=_create,
)

__all__ = ["PROVIDER_TYPE", "TelegramProvider"]
