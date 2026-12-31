"""What the plugin keeps: conversations with their messages, approvals and events, and the usage rows.

Records are dicts with the Node server's camelCase keys (see :mod:`.model`).  A conversation patch is a dict of the fields to write; a ``None`` value
clears an optional one.  Times are ISO 8601 UTC text (fixed width, so they sort and compare as text)."""

from __future__ import annotations

import abc
from dataclasses import dataclass
from typing import Any, Optional

Record = dict[str, Any]
Page = dict[str, Any]


@dataclass
class PageRequest:
    page: int = 1
    size: int = 20
    skip: int = 0

    @staticmethod
    def of(page: int = 1, size: int = 20) -> "PageRequest":
        return PageRequest(page, size, (page - 1) * size)


def expectation_holds(current: Record, expect: Optional[dict[str, Any]]) -> bool:
    """A write's expectation: ``status`` and ``ownerId`` (``None``: nobody owns it); a key left out is not checked."""
    if not expect:
        return True
    if "status" in expect and expect["status"] is not None and current.get("status") != expect["status"]:
        return False
    return not ("ownerId" in expect and current.get("ownerId") != expect["ownerId"])


class AiConversationStore(abc.ABC):
    @abc.abstractmethod
    async def create(self, conversation: Record) -> None: ...

    @abc.abstractmethod
    async def get(self, id: str) -> Optional[Record]: ...  # noqa: A002

    @abc.abstractmethod
    async def update(self, id: str, patch: Record, expect: Optional[dict[str, Any]] = None) -> bool:  # noqa: A002
        """Writes the patch; with ``expect``, only while the conversation has that status and that owner (``ownerId: None``: nobody owns it; a key left
        out is not checked), compared under the same lock as the write.  False: not found, or an expectation did not match (nothing written)."""

    @abc.abstractmethod
    async def list(self, user_id: str, paging: PageRequest, q: Optional[str] = None) -> Page:
        """One person's conversations, the most recently updated first; ``q`` matches the title (case-insensitive)."""

    @abc.abstractmethod
    async def delete(self, id: str) -> bool:  # noqa: A002
        """With its messages, approvals and events."""

    @abc.abstractmethod
    async def take_over_candidates(self, now: str) -> list[Record]:
        """``running`` or ``restarting`` conversations whose lease ended before ``now``."""

    @abc.abstractmethod
    async def delete_older_than(self, before: str) -> int:
        """Removes the idle and interrupted conversations not updated since ``before`` (with their messages, approvals and events); the count."""

    @abc.abstractmethod
    async def delete_for_user(self, user_id: str) -> int:
        """Removes every conversation of the person (usage rows stay); the count."""

    @abc.abstractmethod
    async def latest_user_names(self, user_ids: list[str]) -> dict[str, str]:
        """The name stored on each person's latest conversation (people without a conversation, or without a name, are left out)."""


class AiMessageStore(abc.ABC):
    @abc.abstractmethod
    async def append(self, message: Record) -> Record:
        """Gives the message the next index of its conversation."""

    @abc.abstractmethod
    async def list(self, conversation_id: str, paging: PageRequest) -> Page: ...

    @abc.abstractmethod
    async def all(self, conversation_id: str) -> list[Record]: ...


class AiApprovalStore(abc.ABC):
    @abc.abstractmethod
    async def create(self, approval: Record) -> None: ...

    @abc.abstractmethod
    async def get(self, id: str) -> Optional[Record]: ...  # noqa: A002

    @abc.abstractmethod
    async def decide(self, id: str, decision: Record) -> bool:  # noqa: A002
        """Decides a pending approval (``status``, ``scope?``, ``reason?``, ``decidedBy``, ``decidedAt``, and the edited ``args``, ``argsHash`` and
        ``class``): true once, false when it is not pending (or does not exist)."""

    @abc.abstractmethod
    async def pending(self, conversation_id: str) -> list[Record]: ...

    @abc.abstractmethod
    async def list(self, conversation_id: str) -> list[Record]:
        """Every approval of the conversation, whatever its status, in the order they were created."""

    @abc.abstractmethod
    async def expire(self, conversation_id: str) -> int:
        """Marks the pending approvals of the conversation ``expired``; the count."""

    @abc.abstractmethod
    async def expire_approved(self, conversation_id: str, call_ids: list[str]) -> int:
        """Marks the approved approvals of these calls ``expired`` (the call never ran: the decision no longer stands); the count."""


class AiEventStore(abc.ABC):
    @abc.abstractmethod
    async def append(self, conversation_id: str, type: str, data: Any) -> int:  # noqa: A002
        """Stores an event with the next number of the conversation (1, 2, 3...), never reused."""

    @abc.abstractmethod
    async def after(self, conversation_id: str, seq: int, limit: int) -> list[Record]: ...

    @abc.abstractmethod
    async def prune(self, before: str) -> int:
        """Removes the events recorded before ``before`` of conversations that are not running; the count."""


class AiUsageStore(abc.ABC):
    @abc.abstractmethod
    async def add(self, row: Record) -> None: ...

    @abc.abstractmethod
    async def sum_billable(self, user_id: Optional[str], from_: str, to: str) -> int:
        """Billable tokens of one person (or of everyone, ``None``) from ``from_`` (inclusive) to ``to`` (exclusive)."""

    @abc.abstractmethod
    async def by_day(self, user_id: str, from_: str, to: str) -> list[Record]:
        """One row per UTC day, oldest first."""

    @abc.abstractmethod
    async def by_day_model(self, user_id: Optional[str], from_: str, to: str) -> list[Record]:
        """One row per UTC day and model, oldest day first; ``user_id`` ``None``: everyone."""

    @abc.abstractmethod
    async def by_user(self, from_: str, to: str, paging: PageRequest) -> Page:
        """One row per person, the most tokens first."""


class AiStore(abc.ABC):
    kind: str
    conversations: AiConversationStore
    messages: AiMessageStore
    approvals: AiApprovalStore
    events: AiEventStore
    usage: AiUsageStore

    async def ready(self) -> None:
        return None

    async def close(self) -> None:
        return None
