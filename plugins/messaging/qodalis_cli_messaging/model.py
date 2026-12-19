"""Messaging model and the provider contract (port of the Node reference ``plugins/messaging/model.ts``; the wire shapes are
those of the spec ``2026-12-14-messaging-plugin-design.md``).  Records are plain dicts with the API's camelCase keys, times as
``datetime``; a provider package imports only this module's contract (``ICliMessageProvider``, ``ProviderType``,
``ProviderError``, ``ProviderSettingsError``, ``OutboundMessage``, ``ProviderSendResult``, ``ProviderWebhookEvent``,
``ProviderWebhookRequest``, ``ProviderDeps``)."""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional, Protocol, Sequence

MESSAGING_SEND = "messaging:send"
MESSAGING_READ = "messaging:read"
MESSAGING_MANAGE = "messaging:manage"
MESSAGING_ADMIN = "messaging:admin"

CHANNELS = ("email", "sms", "push", "chat")
CATEGORIES = ("transactional", "marketing")
PRIORITIES = ("normal", "high")
MESSAGE_STATUSES = ("queued", "sending", "sent", "delivered", "bounced", "complained", "failed", "suppressed", "rate_limited", "cancelled")
#: Statuses after which nothing more is sent.
FINAL_STATUSES = ("delivered", "bounced", "complained", "failed", "suppressed", "rate_limited", "cancelled")
SUPPRESSION_REASONS = ("bounce", "complaint", "invalid", "manual", "unsubscribe")

#: Delays before the retries on one provider (the first try + 5 retries); after the last one the next provider is tried.
BACKOFF_SECONDS = (30, 120, 600, 1800, 7200)

MESSAGING_MIGRATION_SOURCE = "qcli-messaging"
MESSAGING_PREFIX = "/api/v1/qcli/messaging"
MESSAGING_PUBLIC_PREFIX = "/api/qcli/messaging"
#: The event on the server's event bus when a message changes status: ``{id, channel, status}``.
MESSAGING_STATUS_EVENT = "messaging:status"
SECRET_MASK_PREFIX = "••••"

Record = dict[str, Any]


class MessagingError(Exception):
    """A refused request: ``status`` and ``{"error", "field"?}`` (a template syntax error adds ``position``, ``line`` and ``column``)."""

    def __init__(self, message: str, status: int = 400, field: Optional[str] = None, position: Optional[int] = None,
                 line: Optional[int] = None, column: Optional[int] = None, code: Optional[str] = None) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.field = field
        self.position = position
        self.line = line
        self.column = column
        #: A machine-readable code the API adds to its answer (``attachments_too_large``, ``attachments_unsupported``, ...).
        self.code = code

    def body(self) -> Record:
        out: Record = {"error": self.message}
        for key in ("code", "field", "position", "line", "column"):
            if getattr(self, key) is not None:
                out[key] = getattr(self, key)
        return out


class ProviderSettingsError(Exception):
    """Raised by a provider type's ``create`` for a missing or wrong setting; the API answers ``invalid settings: <field>`` only."""

    def __init__(self, field: str) -> None:
        super().__init__(f"invalid settings: {field}")
        self.field = field


class ProviderError(Exception):
    """Raised by a provider: ``permanent`` errors are not retried on that provider; ``retry_after_seconds`` replaces the backoff
    (HTTP 429); ``invalid_addresses`` are the addresses (device tokens, chat ids) the provider says are not valid: they are
    suppressed with the reason ``invalid``."""

    def __init__(self, message: str, permanent: bool, code: Optional[str] = None, retry_after_seconds: Optional[float] = None,
                 invalid_addresses: Optional[list[str]] = None) -> None:
        super().__init__(message)
        self.permanent = permanent
        self.code = code or ("permanent" if permanent else "temporary")
        self.retry_after_seconds = retry_after_seconds
        self.invalid_addresses = invalid_addresses


#: The most attachments one message takes.
MAX_ATTACHMENTS = 10
#: The default of the ``maxAttachmentBytes`` setting: 10 MB of decoded content in all.
DEFAULT_MAX_ATTACHMENT_BYTES = 10_485_760


@dataclass
class MessageAttachment:
    """A file sent with a message: ``content`` is base64, ``size`` the decoded byte count (computed by the service, never
    trusted from the caller).  What a caller passes to ``send`` is a dict ``{name, contentType?, content (base64 text or bytes)}``;
    ``size`` is ignored."""

    name: str
    content_type: str
    #: Base64.
    content: str
    size: int

    def to_record(self) -> Record:
        return {"name": self.name, "contentType": self.content_type, "content": self.content, "size": self.size}

    @staticmethod
    def from_record(record: Record) -> "MessageAttachment":
        return MessageAttachment(str(record["name"]), str(record["contentType"]), str(record["content"]), int(record["size"]))


@dataclass
class OutboundMessage:
    """What a provider gets to send."""

    id: str
    channel: str
    to: list[str]
    subject: Optional[str] = None
    text: Optional[str] = None
    html: Optional[str] = None
    data: Optional[dict[str, Any]] = None
    category: str = "transactional"
    tags: list[str] = field(default_factory=list)
    priority: str = "normal"
    #: Headers a provider that sends mail should add (``List-Unsubscribe``, ...).
    headers: dict[str, str] = field(default_factory=dict)
    #: Files to send along (base64 content): only given to a provider with ``attachments = True``.
    attachments: list[MessageAttachment] = field(default_factory=list)


@dataclass
class ProviderSendResult:
    provider_message_id: str
    #: ``sent`` or ``delivered``.
    status: str = "sent"
    #: Recipients the provider refused as invalid while it sent to the others: suppressed with the reason ``invalid``.
    invalid_addresses: Optional[list[str]] = None
    #: Recorded as an event detail (SMTP: the recipients the server did not accept while it sent to the others).
    note: Optional[str] = None


@dataclass
class ProviderWebhookEvent:
    """An event a provider's webhook reports."""

    provider_message_id: str
    #: ``delivered``, ``bounced``, ``complained``, ``failed`` or ``event`` (recorded on the timeline only).
    status: str
    detail: Optional[str] = None
    address: Optional[str] = None
    #: A hard bounce: the address is suppressed.
    hard: bool = False


@dataclass
class ProviderWebhookRequest:
    """A webhook request as the plugin hands it to a provider (``body`` is the raw text, for the signature; header names lowercase)."""

    headers: dict[str, str]
    body: str


class ICliMessageProvider(Protocol):
    """A provider instance: ``id`` is its instance name (``resend``, ``resend-eu``), ``type`` its kind (``resend``)."""

    id: str
    type: str
    channels: Sequence[str]

    async def send(self, message: OutboundMessage) -> ProviderSendResult:
        """Sends or raises :class:`ProviderError`.  Must not block the event loop (blocking clients run on a thread)."""
        ...

    # Optional:
    #   attachments = True
    #       the provider sends ``OutboundMessage.attachments``; a message with attachments only goes to such providers (a
    #       provider without this member does not)
    #   def parse_webhook(self, request: ProviderWebhookRequest) -> list[ProviderWebhookEvent]
    #       verifies the signature (raises MessagingError(..., 401) for a bad one) and returns the events
    #   async def test(self) -> None
    #       checks the credentials; raises with the reason


@dataclass
class ProviderSettingDefinition:
    """A setting of a provider type (the Console renders the form from these)."""

    key: str
    label: str
    #: ``string``, ``number``, ``boolean`` or ``text``.
    type: str = "string"
    required: bool = False
    secret: bool = False
    default: Any = None
    description: Optional[str] = None

    def to_dict(self) -> Record:
        out: Record = {"key": self.key, "label": self.label, "type": self.type, "required": self.required, "secret": self.secret}
        if self.default is not None:
            out["default"] = self.default
        if self.description:
            out["description"] = self.description
        return out


@dataclass
class ProviderDeps:
    """What a provider type's ``create`` gets."""

    #: The HTTP client of providers (an ``httpx.AsyncClient`` with a 30 s timeout; tests give one over ``httpx.MockTransport``).
    http: Any
    now: Callable[[], datetime]
    logger: Any = None
    #: False for a provider made from stored settings (the API): it never reads files.  True in code.
    allow_files: bool = True
    #: Keeps a message in the capture inbox.
    capture: Optional[Callable[[OutboundMessage], Awaitable[None]]] = None
    #: Seconds a provider call may take (default 30).
    timeout: float = 30.0
    #: Lets a provider that calls a configured URL (``webhook``) reach loopback and private addresses (off by default).
    allow_private_hosts: bool = False


@dataclass
class ProviderType:
    """A kind of provider the server can create from stored settings (``smtp``, ``resend``, ...).  A provider package exposes one
    ``PROVIDER_TYPE`` and lists it in the entry point group ``qodalis_cli.messaging.providers`` (``name = "module:PROVIDER_TYPE"``)."""

    type: str
    title: str
    channels: Sequence[str]
    settings: list[ProviderSettingDefinition]
    #: ``create(id, settings, deps) -> ICliMessageProvider``; raises :class:`ProviderSettingsError` naming the field.
    create: Callable[[str, dict[str, Any], ProviderDeps], Any]


# -- helpers -------------------------------------------------------------------------------------------------------------

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_last_ulid = [0, 0]


def new_id() -> str:
    """An uppercase ULID, monotonic within a millisecond."""
    millis = int(time.time() * 1000)
    if millis <= _last_ulid[0]:
        millis, rand = _last_ulid[0], _last_ulid[1] + 1
    else:
        rand = int.from_bytes(secrets.token_bytes(10), "big") >> 1
    _last_ulid[0], _last_ulid[1] = millis, rand
    value = (millis << 80) | rand
    chars = []
    for _ in range(26):
        chars.append(_CROCKFORD[value & 31])
        value >>= 5
    return "".join(reversed(chars))


def utcnow() -> datetime:
    now = datetime.now(timezone.utc)
    return now.replace(microsecond=now.microsecond // 1000 * 1000)


def iso(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    value = value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return value.strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"


def parse_time(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text.replace(" ", "T", 1) if " " in text and "T" not in text else text)
        except ValueError:
            return None
    else:
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def mask_address(address: str) -> str:
    """For callers without ``messaging:manage``: ``j***@example.com``, ``12***89``."""
    at = address.find("@")
    if at > 0:
        return f"{address[0]}***{address[at:]}"
    if len(address) <= 4:
        return "***"
    return f"{address[:2]}***{address[-2:]}"


def mask_secret(value: Any) -> str:
    """``••••`` + the last 4 characters of a secret of 12 or more characters, else ``••••``; empty stays empty."""
    s = str(value if value is not None else "")
    if not s:
        return ""
    return f"{SECRET_MASK_PREFIX}{s[-4:]}" if len(s) >= 12 else SECRET_MASK_PREFIX
