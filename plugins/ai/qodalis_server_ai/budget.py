"""Token budgets (spec section 4.1): what a call bills and the UTC day and month a budget counts over."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Optional

from .model import billable_tokens
from .sentences import SENTENCES
from .store import AiStore

__all__ = ["billable_tokens", "budget_problem", "iso", "used_today_by", "utc_day_range", "utc_month_range"]


def _utc(now: datetime) -> datetime:
    return now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)


def iso(moment: datetime) -> str:
    """``YYYY-MM-DDTHH:MM:SS.mmmZ``, what ``Date.toISOString`` gives (the stored dates and the usage ranges are compared as text)."""
    m = _utc(moment)
    return m.strftime("%Y-%m-%dT%H:%M:%S.") + f"{m.microsecond // 1000:03d}Z"


def utc_day_range(now: datetime) -> tuple[datetime, datetime]:
    """The UTC calendar day that contains ``now``: its first instant and the first instant of the next day (exclusive)."""
    n = _utc(now)
    start = datetime(n.year, n.month, n.day, tzinfo=timezone.utc)
    return start, start + timedelta(days=1)


def utc_month_range(now: datetime) -> tuple[datetime, datetime]:
    """The UTC calendar month that contains ``now``."""
    n = _utc(now)
    start = datetime(n.year, n.month, 1, tzinfo=timezone.utc)
    end = datetime(n.year + 1, 1, 1, tzinfo=timezone.utc) if n.month == 12 else datetime(n.year, n.month + 1, 1, tzinfo=timezone.utc)
    return start, end


async def used_today_by(store: AiStore, now: datetime, user_id: str) -> int:
    """Billable tokens a person used in the UTC day of ``now``."""
    start, end = utc_day_range(now)
    return await store.usage.sum_billable(user_id, iso(start), iso(end))


async def budget_problem(store: AiStore, settings: Callable[[], dict[str, Any]], now: Callable[[], datetime], user_id: str, used_today: Optional[int] = None) -> Optional[dict[str, str]]:
    """The budget that is used up (the person's day first, then the server's month): its code and what the person is told; ``None`` when there is room."""
    s = settings()
    if s["dailyTokensPerUser"] > 0:
        used = used_today if used_today is not None else await used_today_by(store, now(), user_id)
        if used >= s["dailyTokensPerUser"]:
            return {"code": "budget_user", "message": SENTENCES["budgetUser"]}
    if s["monthlyTokens"] > 0:
        start, end = utc_month_range(now())
        if await store.usage.sum_billable(None, iso(start), iso(end)) >= s["monthlyTokens"]:
            return {"code": "budget_server", "message": SENTENCES["budgetServer"]}
    return None
