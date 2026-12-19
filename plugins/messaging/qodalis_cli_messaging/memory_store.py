"""The messaging data in memory (lost on a restart): the default without a database and the store of most tests."""

from __future__ import annotations

import asyncio
import copy
from datetime import datetime, timedelta
from typing import Optional

from .model import new_id
from .store import DuplicateIdempotencyKey, NOT_COUNTED, MessageQuery, MessagingStore, Record



def _c(value):
    copied = copy.deepcopy(value)
    if isinstance(copied, dict) and isinstance(copied.get("tags"), list):
        copied["tags"] = sorted(copied["tags"])  # tags come back sorted from every store
    return copied


class MemoryMessagingStore(MessagingStore):
    kind = "memory"

    def __init__(self) -> None:
        self._messages: dict[str, Record] = {}
        self._events: list[Record] = []
        self._templates: dict[tuple[str, str, str], Record] = {}
        self._suppressions: dict[tuple[str, str], Record] = {}
        self._providers: dict[str, Record] = {}
        self._capture: list[Record] = []
        #: Attachment content by owner (a message or a capture item).
        self._attachments: dict[str, list[Record]] = {}
        self._lock = asyncio.Lock()

    # -- messages -----------------------------------------------------------------------------------------------

    async def insert_message(self, message: Record, event: Record, attachments: Optional[list[Record]] = None) -> None:
        await self.insert_messages([(message, event, attachments)])

    async def insert_messages(self, items: list[tuple]) -> None:
        async with self._lock:
            keys = [item[0].get("idempotencyKey") for item in items if item[0].get("idempotencyKey")]
            taken = {m.get("idempotencyKey") for m in self._messages.values()}
            for k in keys:
                if k in taken:
                    raise DuplicateIdempotencyKey(k)
            for message, event, *rest in items:
                self._messages[message["id"]] = _c(message)
                self._events.append(_c(event))
                if rest and rest[0]:
                    self._attachments[message["id"]] = _c(rest[0])

    async def get_attachments(self, owner_id: str) -> list[Record]:
        return _c(self._attachments.get(owner_id, []))

    async def release_idempotency_keys(self, key: str, before: datetime) -> int:
        n = 0
        async with self._lock:
            for m in self._messages.values():
                k = m.get("idempotencyKey")
                if k and (k == key or (k.startswith(key + "#") and k[len(key) + 1:].isdigit())) and m["createdAt"] < before:
                    m["idempotencyKey"] = None
                    n += 1
        return n

    async def get_message(self, message_id: str) -> Optional[Record]:
        m = self._messages.get(message_id)
        return _c(m) if m else None

    async def find_by_idempotency_key(self, key: str, since: datetime) -> Optional[Record]:
        found = [m for m in self._messages.values() if m.get("idempotencyKey") == key and m["createdAt"] >= since]
        found.sort(key=lambda m: (m["createdAt"], m["id"]))
        return _c(found[0]) if found else None

    @staticmethod
    def _due(m: Record, now: datetime) -> bool:
        return (m.get("sendAt") is None or m["sendAt"] <= now) and (m.get("nextAttemptAt") is None or m["nextAttemptAt"] <= now)

    async def list_due(self, now: datetime, limit: int) -> list[Record]:
        due = [m for m in self._messages.values() if m["status"] == "queued" and self._due(m, now)]
        due.sort(key=lambda m: (m["createdAt"], m["id"]))
        return [_c(m) for m in due[:limit]]

    async def claim(self, message_id: str, now: datetime, ignore_due: bool = False, token: Optional[str] = None,
                    lease_until: Optional[datetime] = None) -> Optional[Record]:
        async with self._lock:
            m = self._messages.get(message_id)
            if m is None or m["status"] != "queued":
                return None
            if not ignore_due and not self._due(m, now):
                return None
            m["status"] = "sending"
            m["updatedAt"] = now
            m["claimToken"] = token or new_id()
            m["leaseUntil"] = lease_until or now + timedelta(minutes=5)
            return _c(m)

    async def update_message(self, message: Record, event: Optional[Record] = None, *, expect_token: Optional[str] = None,
                             expect_statuses: Optional[tuple[str, ...]] = None) -> bool:
        async with self._lock:
            current = self._messages.get(message["id"])
            if current is None:
                return False
            if expect_token is not None and not (current["status"] == "sending" and current.get("claimToken") == expect_token):
                return False
            if expect_statuses and current["status"] not in expect_statuses:
                return False
            self._messages[message["id"]] = _c(message)
            if event:
                self._events.append(_c(event))
            return True

    async def requeue_stuck(self, before: datetime, now: datetime) -> int:
        n = 0
        for m in self._messages.values():
            expired = m["leaseUntil"] < now if m.get("leaseUntil") else m["updatedAt"] < before
            if m["status"] == "sending" and expired:
                m["status"] = "queued"
                m["updatedAt"] = now
                m["claimToken"] = m["leaseUntil"] = None
                n += 1
        return n

    async def list_messages(self, query: MessageQuery) -> tuple[list[Record], int]:
        items = list(self._messages.values())
        if query.status:
            items = [m for m in items if m["status"] == query.status]
        if query.channel:
            items = [m for m in items if m["channel"] == query.channel]
        if query.to:
            needle = query.to.lower()
            items = [m for m in items if any(needle in a.lower() for a in m.get("to") or [])]
        if query.template:
            items = [m for m in items if m.get("template") == query.template]
        if query.tag:
            items = [m for m in items if query.tag in (m.get("tags") or [])]
        if query.since:
            items = [m for m in items if m["createdAt"] >= query.since]
        if query.until:
            items = [m for m in items if m["createdAt"] <= query.until]
        items.sort(key=lambda m: (m["createdAt"], m["id"]), reverse=True)
        return [_c(m) for m in items[query.skip:query.skip + query.take]], len(items)

    async def list_events(self, message_id: str) -> list[Record]:
        return [_c(e) for e in self._events if e["messageId"] == message_id]

    async def count_recent(self, channel: str, address: str, since: datetime) -> int:
        a = address.lower()
        return sum(
            1 for m in self._messages.values()
            if m["channel"] == channel and m["createdAt"] >= since and m["status"] not in NOT_COUNTED
            and any(t.lower() == a for t in m.get("to") or [])
        )

    async def find_by_provider_message_id(self, provider_id: str, provider_message_id: str) -> Optional[Record]:
        for m in self._messages.values():
            if m.get("provider") == provider_id and m.get("providerMessageId") == provider_message_id:
                return _c(m)
        return None

    async def stats(self, since: datetime) -> Record:
        by_status: dict[str, int] = {}
        providers: dict[str, Record] = {}
        for m in self._messages.values():
            if m["createdAt"] < since:
                continue
            by_status[m["status"]] = by_status.get(m["status"], 0) + 1
            pid = m.get("provider")
            if not pid:
                continue
            p = providers.setdefault(pid, {"provider": pid, "sent": 0, "delivered": 0, "failed": 0, "bounced": 0})
            s = m["status"]
            if s in ("sent", "delivered", "failed"):
                p[s] += 1
            elif s in ("bounced", "complained"):
                p["bounced"] += 1
        return {"byStatus": by_status, "byProvider": sorted(providers.values(), key=lambda p: p["provider"])}

    async def delete_older_than(self, before: datetime) -> int:
        gone = [i for i, m in self._messages.items() if m["updatedAt"] < before and m["status"] not in ("queued", "sending")]
        for i in gone:
            del self._messages[i]
            self._attachments.pop(i, None)
        self._events = [e for e in self._events if e["messageId"] in self._messages]
        return len(gone)

    # -- templates ----------------------------------------------------------------------------------------------

    async def get_template(self, key: str, channel: str, language: str) -> Optional[Record]:
        t = self._templates.get((key, channel, language))
        return _c(t) if t else None

    async def list_templates(self) -> list[Record]:
        return [_c(t) for _, t in sorted(self._templates.items())]

    async def save_template(self, template: Record) -> None:
        self._templates[(template["key"], template["channel"], template["language"])] = _c(template)

    async def delete_template(self, key: str, channel: str, language: str) -> bool:
        return self._templates.pop((key, channel, language), None) is not None

    # -- suppressions -------------------------------------------------------------------------------------------

    async def get_suppression(self, channel: str, address: str) -> Optional[Record]:
        s = self._suppressions.get((channel, address))
        return _c(s) if s else None

    async def list_suppressions(self, channel: Optional[str], q: Optional[str], skip: int, take: int) -> tuple[list[Record], int]:
        items = list(self._suppressions.values())
        if channel:
            items = [s for s in items if s["channel"] == channel]
        if q:
            items = [s for s in items if q.lower() in s["address"].lower()]
        items.sort(key=lambda s: s["address"])
        items.sort(key=lambda s: s["createdAt"], reverse=True)
        return [_c(s) for s in items[skip:skip + take]], len(items)

    async def add_suppression(self, record: Record) -> bool:
        key = (record["channel"], record["address"])
        if key in self._suppressions:
            return False
        self._suppressions[key] = _c(record)
        return True

    async def remove_suppression(self, channel: str, address: str) -> bool:
        return self._suppressions.pop((channel, address), None) is not None

    # -- providers ----------------------------------------------------------------------------------------------

    async def list_providers(self) -> list[Record]:
        return [_c(p) for p in sorted(self._providers.values(), key=lambda p: (p.get("priority", 0), p["id"]))]

    async def save_provider(self, provider: Record) -> None:
        self._providers[provider["id"]] = _c(provider)

    async def delete_provider(self, provider_id: str) -> bool:
        return self._providers.pop(provider_id, None) is not None

    # -- capture ------------------------------------------------------------------------------------------------

    async def add_capture(self, record: Record, attachments: Optional[list[Record]] = None) -> None:
        self._capture.append(_c(record))
        if attachments:
            self._attachments[record["id"]] = _c(attachments)
        if len(self._capture) > 500:
            for old in self._capture[:len(self._capture) - 500]:
                self._attachments.pop(old["id"], None)
            del self._capture[:len(self._capture) - 500]

    async def get_capture(self, capture_id: str) -> Optional[Record]:
        found = next((c for c in self._capture if c["id"] == capture_id), None)
        return _c(found) if found else None

    async def list_capture(self, limit: int) -> list[Record]:
        return [_c(c) for c in reversed(self._capture[-limit:])] if limit > 0 else []

    async def list_capture_page(self, skip: int, take: int) -> tuple[list[Record], int]:
        newest = list(reversed(self._capture))
        return [_c(c) for c in newest[skip:skip + take]], len(newest)

    async def clear_capture(self) -> None:
        for c in self._capture:
            self._attachments.pop(c["id"], None)
        self._capture = []

    async def delete_capture_older_than(self, before: datetime) -> int:
        n = len(self._capture)
        for c in self._capture:
            if c["createdAt"] < before:
                self._attachments.pop(c["id"], None)
        self._capture = [c for c in self._capture if c["createdAt"] >= before]
        return n - len(self._capture)
