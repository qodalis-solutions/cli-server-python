"""The report the audit plugin ships ("Actions per user and day"), added to the reports plugin when it is installed. No import
of the reports package: ``reports`` is its ``ICliReports`` service (``add``, ``add_data_source``)."""

from __future__ import annotations

import datetime
from typing import Any, Callable

from qodalis_cli_server_abstractions import AuditQueryOptions

MAX_ENTRIES = 100_000


def _ms(text: Any) -> int:
    d = datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    return int((d if d.tzinfo else d.replace(tzinfo=datetime.timezone.utc)).timestamp() * 1000)


def register_audit_reports(reports: Any, store: Any) -> None:
    """``store``: the audit store, or a function returning the current one (it can be replaced)."""
    get: Callable[[], Any] = store if callable(store) and not hasattr(store, "get_entries") else (lambda: store)

    async def actions_per_user(params: dict[str, Any], _context: Any) -> dict[str, Any]:
        rng = params.get("range")
        options = AuditQueryOptions(limit=MAX_ENTRIES)
        if isinstance(rng, dict) and rng.get("from") and rng.get("to"):
            options.from_, options.to = _ms(rng["from"]), _ms(rng["to"])
        counts: dict[tuple[str, str], int] = {}
        for e in await get().get_entries(options):
            day = datetime.datetime.fromtimestamp(e.timestamp / 1000, datetime.timezone.utc).strftime("%Y-%m-%d")
            key = (day, e.actor or e.username or "")
            counts[key] = counts.get(key, 0) + 1
        return {"columns": ["day", "user", "actions"], "rows": [[d, u, n] for (d, u), n in sorted(counts.items())]}

    reports.add_data_source("audit.actions-per-user", actions_per_user, {"title": "Audit: actions per user and day"})
    reports.add({
        "id": "audit.actions-per-user", "title": "Actions per user and day", "description": "What each user did, per day, from the audit log",
        "category": "Audit", "icon": "📋", "requiredPermission": "audit:read",
        "parameters": [{"key": "range", "label": "Range", "type": "dateRange", "default": "last-30-days"}],
        "datasets": [{"id": "actions", "source": {"provider": "code", "source": "audit.actions-per-user"}, "columns": [
            {"key": "day", "type": "date", "label": "Day"}, {"key": "user", "type": "string", "label": "User"}, {"key": "actions", "type": "integer", "label": "Actions"}]}],
        "blocks": [
            {"id": "total", "type": "stat", "dataset": "actions", "value": "actions", "aggregate": "sum", "label": "Actions", "width": 4},
            {"id": "by-day", "type": "chart", "dataset": "actions", "title": "Actions per day",
             "chart": {"kind": "bar", "x": "day", "bucket": "day", "stacked": True, "splitBy": "user", "series": [{"column": "actions", "aggregate": "sum", "label": "Actions"}]}},
            {"id": "table", "type": "table", "dataset": "actions", "sort": {"column": "day", "desc": True}},
        ],
    })
