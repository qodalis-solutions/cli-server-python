"""The report the users plugin ships ("Sign-ups per week"), added to the reports plugin when it is installed. No import of the
reports package: ``reports`` is its ``ICliReports`` service (``add``, ``add_data_source``)."""

from __future__ import annotations

import datetime
from typing import Any, Callable


def _ms(text: Any) -> float:
    d = datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    return (d if d.tzinfo else d.replace(tzinfo=datetime.timezone.utc)).timestamp() * 1000


def register_users_reports(reports: Any, users: Any) -> None:
    """``users``: the user store, or a function returning it."""
    get: Callable[[], Any] = users if callable(users) and not hasattr(users, "get_users") else (lambda: users)

    async def signups(params: dict[str, Any], _context: Any) -> dict[str, Any]:
        rng = params.get("range")
        lo, hi = (_ms(rng["from"]), _ms(rng["to"])) if isinstance(rng, dict) and rng.get("from") and rng.get("to") else (float("-inf"), float("inf"))
        counts: dict[str, int] = {}
        for u in await get().get_users():
            if u.created_at < lo or u.created_at >= hi:
                continue
            day = datetime.datetime.fromtimestamp(u.created_at / 1000, datetime.timezone.utc).strftime("%Y-%m-%d")
            counts[day] = counts.get(day, 0) + 1
        return {"columns": ["day", "signups"], "rows": [[d, n] for d, n in sorted(counts.items())]}

    reports.add_data_source("users.signups", signups, {"title": "Users: sign-ups per day"})
    reports.add({
        "id": "users.signups-per-week", "title": "Sign-ups per week", "description": "New users per week (weeks start on Monday)",
        "category": "Users", "icon": "👥", "requiredPermission": "users:read",
        "parameters": [{"key": "range", "label": "Range", "type": "dateRange", "default": "last-90-days"}],
        "datasets": [{"id": "signups", "source": {"provider": "code", "source": "users.signups"}, "columns": [
            {"key": "day", "type": "date", "label": "Day"}, {"key": "signups", "type": "integer", "label": "Sign-ups"}]}],
        "blocks": [
            {"id": "total", "type": "stat", "dataset": "signups", "value": "signups", "aggregate": "sum", "label": "Sign-ups", "width": 4, "compare": "previous-period"},
            {"id": "by-week", "type": "chart", "dataset": "signups", "title": "Sign-ups per week",
             "chart": {"kind": "bar", "x": "day", "bucket": "week", "series": [{"column": "signups", "aggregate": "sum", "label": "Sign-ups"}]}},
        ],
    })
