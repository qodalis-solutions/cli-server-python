"""Where the messaging plugin keeps its data: :class:`MessagingStore` (an ABC) with an in-memory and a SQL implementation.
Records are plain dicts (camelCase keys as in :mod:`model`, times as ``datetime``): a message has ``id, channel, to,
userId, subject, text, html, template, data, language, category, tags, priority, sendAt, idempotencyKey, providerForced,
provider (an id), providerMessageId, status, attempts, providerAttempts, nextAttemptAt, error, createdAt, updatedAt,
createdBy``; an event ``messageId, status, at, detail``; a template ``key, language, channel, subject, text, html, version,
updatedAt, updatedBy``; a suppression ``channel, address, reason, createdAt, detail``; a provider ``id, type, channels,
settings, priority, enabled``; a capture item ``id, messageId, channel, to, subject, text, html, data, attachments, createdAt``.  A message and a capture
item also have ``attachments``: ``[{name, contentType, size}]`` (what the record keeps); the content (``{name, contentType,
content (base64), size}``) is kept apart per owner and read with ``get_attachments(owner_id)``."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

Record = dict[str, Any]

#: Statuses that do not count for the per-recipient rate limit.
NOT_COUNTED = ("suppressed", "rate_limited", "cancelled")


@dataclass
class MessageQuery:
    status: Optional[str] = None
    channel: Optional[str] = None
    #: A substring of a recipient address.
    to: Optional[str] = None
    template: Optional[str] = None
    tag: Optional[str] = None
    since: Optional[datetime] = None
    until: Optional[datetime] = None
    skip: int = 0
    take: int = 20


class DuplicateIdempotencyKey(Exception):
    """A message with this idempotency key exists already (two sends of one key raced)."""


class MessagingStore(ABC):
    #: ``memory`` or ``database``.
    kind = "memory"

    async def ready(self) -> None:
        """Returns when the store can be used (the tables exist)."""

    # -- messages -------------------------------------------------------------------------------------------------

    @abstractmethod
    async def insert_message(self, message: Record, event: Record, attachments: Optional[list[Record]] = None) -> None:
        """Saves a new message with its first event, its recipients (rate limit and the ``to`` filter) and the content of its
        attachments, together.  Raises :class:`DuplicateIdempotencyKey` when its key is taken (the index is unique where not null)."""

    async def insert_messages(self, items: list[tuple]) -> None:
        """Saves several new messages in ONE transaction: all or none (a split push/chat send).  An item is ``(message, event)``
        or ``(message, event, attachments)``."""
        raise NotImplementedError

    @abstractmethod
    async def get_attachments(self, owner_id: str) -> list[Record]:
        """The content of a message's (or a capture item's) attachments, in order; empty when it has none or they are gone."""

    @abstractmethod
    async def release_idempotency_keys(self, key: str, before: datetime) -> int:
        """Frees ``key`` (and its split ``key#2``, ``key#3`` ...) of messages created before ``before``: their key is set to null,
        so the key can be used again (the index is unique where not null).  The count."""

    @abstractmethod
    async def get_message(self, message_id: str) -> Optional[Record]: ...

    @abstractmethod
    async def find_by_idempotency_key(self, key: str, since: datetime) -> Optional[Record]:
        """The message with this key created at or after ``since`` (the oldest one)."""

    @abstractmethod
    async def list_due(self, now: datetime, limit: int) -> list[Record]:
        """Queued messages due at ``now`` (``sendAt`` and ``nextAttemptAt`` passed or absent), oldest first."""

    @abstractmethod
    async def claim(self, message_id: str, now: datetime, ignore_due: bool = False, token: Optional[str] = None,
                    lease_until: Optional[datetime] = None) -> Optional[Record]:
        """Moves a message to ``sending`` when it is still ``queued`` and (unless ``ignore_due``) due, in one conditional
        step, with a lease: ``claimToken`` (``token`` or a new ULID) and ``leaseUntil`` (``lease_until`` or now + 5 minutes);
        returns the row as claimed (re-read), ``None`` when another worker, a cancel or a retry got there first."""

    @abstractmethod
    async def update_message(self, message: Record, event: Optional[Record] = None, *, expect_token: Optional[str] = None,
                             expect_statuses: Optional[tuple[str, ...]] = None) -> bool:
        """Replaces the mutable fields (status, provider, providerMessageId, attempts, providerAttempts, nextAttemptAt, error,
        claimToken, leaseUntil, updatedAt) and appends the event, together — conditionally when asked: with ``expect_token`` only
        while the row is ``sending`` with that claim token (a lost lease writes nothing), with ``expect_statuses`` only while the
        row is in one of them.  ``False`` when the condition did not hold (nothing was written)."""

    @abstractmethod
    async def requeue_stuck(self, before: datetime, now: datetime) -> int:
        """Puts messages whose lease ran out back to ``queued`` (a crash): ``sending`` with ``leaseUntil < now`` (or, without a
        lease, ``updatedAt < before``); the count."""

    @abstractmethod
    async def list_messages(self, query: MessageQuery) -> tuple[list[Record], int]:
        """Newest first."""

    @abstractmethod
    async def list_events(self, message_id: str) -> list[Record]:
        """Oldest first."""

    @abstractmethod
    async def count_recent(self, channel: str, address: str, since: datetime) -> int:
        """Messages to this address on this channel created at or after ``since`` that count for the rate limit (not
        suppressed, rate limited or cancelled)."""

    @abstractmethod
    async def find_by_provider_message_id(self, provider_id: str, provider_message_id: str) -> Optional[Record]: ...

    @abstractmethod
    async def stats(self, since: datetime) -> Record:
        """``{byStatus: {status: n}, byProvider: [{provider, sent, delivered, failed, bounced}]}``."""

    @abstractmethod
    async def delete_older_than(self, before: datetime) -> int:
        """Deletes finished messages (sent, delivered, failed, bounced, complained, suppressed, rate_limited, cancelled) last
        changed before ``before``, with their events and recipients; the count."""

    # -- templates ------------------------------------------------------------------------------------------------

    @abstractmethod
    async def get_template(self, key: str, channel: str, language: str) -> Optional[Record]: ...

    @abstractmethod
    async def list_templates(self) -> list[Record]: ...

    @abstractmethod
    async def save_template(self, template: Record) -> None: ...

    @abstractmethod
    async def delete_template(self, key: str, channel: str, language: str) -> bool: ...

    # -- suppressions ---------------------------------------------------------------------------------------------

    @abstractmethod
    async def get_suppression(self, channel: str, address: str) -> Optional[Record]: ...

    @abstractmethod
    async def list_suppressions(self, channel: Optional[str], q: Optional[str], skip: int, take: int) -> tuple[list[Record], int]: ...

    @abstractmethod
    async def add_suppression(self, record: Record) -> bool:
        """Adds it; a second one for the same (channel, address) keeps the first.  ``True`` when it was added."""

    @abstractmethod
    async def remove_suppression(self, channel: str, address: str) -> bool: ...

    # -- providers ------------------------------------------------------------------------------------------------

    @abstractmethod
    async def list_providers(self) -> list[Record]: ...

    @abstractmethod
    async def save_provider(self, provider: Record) -> None: ...

    @abstractmethod
    async def delete_provider(self, provider_id: str) -> bool: ...

    # -- capture --------------------------------------------------------------------------------------------------

    @abstractmethod
    async def add_capture(self, record: Record, attachments: Optional[list[Record]] = None) -> None: ...

    @abstractmethod
    async def get_capture(self, capture_id: str) -> Optional[Record]: ...

    @abstractmethod
    async def list_capture(self, limit: int) -> list[Record]:
        """Newest first."""

    async def list_capture_page(self, skip: int, take: int) -> tuple[list[Record], int]:
        """A page of the capture inbox, newest first, and the total."""
        raise NotImplementedError

    @abstractmethod
    async def clear_capture(self) -> None: ...

    @abstractmethod
    async def delete_capture_older_than(self, before: datetime) -> int: ...
