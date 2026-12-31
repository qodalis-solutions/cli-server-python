"""The AI data in memory (lost on a restart): the store of a plugin without a database."""

from __future__ import annotations

import copy
from datetime import datetime, timezone
from typing import Any, Optional

from .model import billable_tokens
from .store import (
    AiApprovalStore, AiConversationStore, AiEventStore, AiMessageStore, AiStore, AiUsageStore, PageRequest, Record, expectation_holds,
)

LIVE = ("running", "waiting_approval", "restarting")


def _copy(value: Any) -> Any:
    return copy.deepcopy(value)


def _page(items: list[Any], paging: PageRequest) -> dict[str, Any]:
    return {"items": [_copy(i) for i in items[paging.skip:paging.skip + paging.size]], "total": len(items)}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _add(totals: dict[str, dict[str, Any]], key: str, row: Record) -> None:
    t = totals.setdefault(key, {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "billable": 0, "cost": None})
    if row.get("cost") is not None:
        t["cost"] = (t["cost"] or 0) + row["cost"]
    t["input"] += row["input"]
    t["output"] += row["output"]
    t["cacheRead"] += row["cacheRead"]
    t["cacheWrite"] += row["cacheWrite"]
    t["billable"] += billable_tokens(row)


class MemoryAiStore(AiStore):
    kind = "memory"

    def __init__(self) -> None:
        self._convs: dict[str, Record] = {}
        self._msgs: dict[str, list[Record]] = {}
        self._apps: dict[str, Record] = {}
        self._evs: dict[str, list[Record]] = {}
        #: Last number given per conversation (never goes back, whatever is pruned).
        self._seqs: dict[str, int] = {}
        self.rows: list[Record] = []
        self.conversations = _Conversations(self)
        self.messages = _Messages(self)
        self.approvals = _Approvals(self)
        self.events = _Events(self)
        self.usage = _Usage(self)

    def remove_all(self, id: str) -> None:  # noqa: A002
        self._convs.pop(id, None)
        self._msgs.pop(id, None)
        self._evs.pop(id, None)
        self._seqs.pop(id, None)
        for key in [k for k, a in self._apps.items() if a["conversationId"] == id]:
            del self._apps[key]

    def range(self, user_id: Optional[str], from_: str, to: str) -> list[Record]:
        return [r for r in self.rows if (user_id is None or r["userId"] == user_id) and from_ <= r["at"] < to]


class _Conversations(AiConversationStore):
    def __init__(self, s: MemoryAiStore) -> None:
        self.s = s

    async def create(self, conversation: Record) -> None:
        if conversation["id"] in self.s._convs:
            raise ValueError(f"conversation {conversation['id']} exists")
        self.s._convs[conversation["id"]] = _copy(conversation)

    async def get(self, id: str) -> Optional[Record]:  # noqa: A002
        return _copy(self.s._convs.get(id))

    async def update(self, id: str, patch: Record, expect: Optional[dict[str, Any]] = None) -> bool:  # noqa: A002
        current = self.s._convs.get(id)
        if current is None or not expectation_holds(current, expect):
            return False
        for key, value in patch.items():
            if value is None:
                current.pop(key, None)
            else:
                current[key] = _copy(value)
        return True

    async def list(self, user_id: str, paging: PageRequest, q: Optional[str] = None) -> dict[str, Any]:
        needle = (q or "").strip().lower()
        mine = [c for c in self.s._convs.values() if c["userId"] == user_id and (not needle or needle in c["title"].lower())]
        mine.sort(key=lambda c: (c["updatedAt"], c["id"]), reverse=True)
        return _page(mine, paging)

    async def delete(self, id: str) -> bool:  # noqa: A002
        had = id in self.s._convs
        self.s.remove_all(id)
        return had

    async def take_over_candidates(self, now: str) -> list[Record]:
        return [_copy(c) for c in self.s._convs.values() if c["status"] in ("running", "restarting") and c.get("leaseUntil") is not None and c["leaseUntil"] < now]

    async def delete_older_than(self, before: str) -> int:
        old = [c["id"] for c in self.s._convs.values() if c["status"] not in LIVE and c["updatedAt"] < before]
        for id in old:  # noqa: A001
            self.s.remove_all(id)
        return len(old)

    async def delete_for_user(self, user_id: str) -> int:
        mine = [c["id"] for c in self.s._convs.values() if c["userId"] == user_id]
        for id in mine:  # noqa: A001
            self.s.remove_all(id)
        return len(mine)

    async def latest_user_names(self, user_ids: list[str]) -> dict[str, str]:
        out: dict[str, tuple[str, str]] = {}
        for c in self.s._convs.values():
            if c["userId"] not in user_ids or not c.get("userName"):
                continue
            had = out.get(c["userId"])
            if had is None or c["updatedAt"] > had[0]:
                out[c["userId"]] = (c["updatedAt"], c["userName"])
        return {k: v[1] for k, v in out.items()}


class _Messages(AiMessageStore):
    def __init__(self, s: MemoryAiStore) -> None:
        self.s = s

    async def append(self, message: Record) -> Record:
        items = self.s._msgs.setdefault(message["conversationId"], [])
        stored = {**_copy(message), "index": len(items)}
        items.append(stored)
        return _copy(stored)

    async def list(self, conversation_id: str, paging: PageRequest) -> dict[str, Any]:
        return _page(self.s._msgs.get(conversation_id, []), paging)

    async def all(self, conversation_id: str) -> list[Record]:
        return [_copy(m) for m in self.s._msgs.get(conversation_id, [])]


class _Approvals(AiApprovalStore):
    def __init__(self, s: MemoryAiStore) -> None:
        self.s = s

    async def create(self, approval: Record) -> None:
        if approval["id"] in self.s._apps:
            raise ValueError(f"approval {approval['id']} exists")
        self.s._apps[approval["id"]] = _copy(approval)

    async def get(self, id: str) -> Optional[Record]:  # noqa: A002
        return _copy(self.s._apps.get(id))

    async def decide(self, id: str, decision: Record) -> bool:  # noqa: A002
        a = self.s._apps.get(id)
        if a is None or a["status"] != "pending":
            return False
        a["status"] = decision["status"]
        for key in ("scope", "reason", "args", "argsHash", "class"):
            if decision.get(key) is not None:
                a[key] = _copy(decision[key])
        a["decidedBy"] = decision["decidedBy"]
        a["decidedAt"] = decision["decidedAt"]
        return True

    async def pending(self, conversation_id: str) -> list[Record]:
        return [_copy(a) for a in self.s._apps.values() if a["conversationId"] == conversation_id and a["status"] == "pending"]

    async def list(self, conversation_id: str) -> list[Record]:
        return [_copy(a) for a in self.s._apps.values() if a["conversationId"] == conversation_id]

    async def expire(self, conversation_id: str) -> int:
        count = 0
        for a in self.s._apps.values():
            if a["conversationId"] == conversation_id and a["status"] == "pending":
                a["status"] = "expired"
                count += 1
        return count

    async def expire_approved(self, conversation_id: str, call_ids: list[str]) -> int:
        count = 0
        for a in self.s._apps.values():
            if a["conversationId"] == conversation_id and a["status"] == "approved" and a["callId"] in call_ids:
                a["status"] = "expired"
                count += 1
        return count


class _Events(AiEventStore):
    def __init__(self, s: MemoryAiStore) -> None:
        self.s = s

    async def append(self, conversation_id: str, type: str, data: Any) -> int:  # noqa: A002
        conv = self.s._convs.get(conversation_id)
        seq = max(self.s._seqs.get(conversation_id, 0), conv["lastSeq"] if conv else 0) + 1
        self.s._seqs[conversation_id] = seq
        self.s._evs.setdefault(conversation_id, []).append({"conversationId": conversation_id, "seq": seq, "type": type, "data": _copy(data), "at": _now()})
        if conv is not None and conv["lastSeq"] < seq:
            conv["lastSeq"] = seq
        return seq

    async def after(self, conversation_id: str, seq: int, limit: int) -> list[Record]:
        return [_copy(e) for e in self.s._evs.get(conversation_id, []) if e["seq"] > seq][:limit]

    async def prune(self, before: str) -> int:
        count = 0
        for id, items in list(self.s._evs.items()):  # noqa: A001
            conv = self.s._convs.get(id)
            if conv is not None and conv["status"] in LIVE:
                continue
            keep = [e for e in items if e["at"] >= before]
            count += len(items) - len(keep)
            self.s._evs[id] = keep
        return count


class _Usage(AiUsageStore):
    def __init__(self, s: MemoryAiStore) -> None:
        self.s = s

    async def add(self, row: Record) -> None:
        self.s.rows.append(_copy(row))

    async def sum_billable(self, user_id: Optional[str], from_: str, to: str) -> int:
        return sum(billable_tokens(r) for r in self.s.range(user_id, from_, to))

    async def by_day(self, user_id: str, from_: str, to: str) -> list[Record]:
        days: dict[str, dict[str, int]] = {}
        for r in self.s.range(user_id, from_, to):
            _add(days, r["at"][:10], r)
        return [{"day": day, **t} for day, t in sorted(days.items())]

    async def by_day_model(self, user_id: Optional[str], from_: str, to: str) -> list[Record]:
        keys: dict[str, dict[str, int]] = {}
        for r in self.s.range(user_id, from_, to):
            _add(keys, f"{r['at'][:10]}\u0000{r['model']}", r)
        out = []
        for key, t in sorted(keys.items()):
            day, model = key.split("\u0000")
            out.append({"day": day, "model": model, **t})
        return out

    async def by_user(self, from_: str, to: str, paging: PageRequest) -> dict[str, Any]:
        users: dict[str, dict[str, int]] = {}
        for r in self.s.range(None, from_, to):
            _add(users, r["userId"], r)
        ordered = sorted(users.items(), key=lambda kv: (-kv[1]["billable"], kv[0]))
        return _page([{"userId": k, **t} for k, t in ordered], paging)
