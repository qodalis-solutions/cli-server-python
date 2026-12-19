"""Sample data and reports for the reports plugin.

* ``seed_demo_sales_data``: ``customers`` and ``orders`` in the demo SQLite database (``demo.db``, the data explorer source
  ``demo-sqlite``). Created once; the orders cover the last 120 days (deterministic, so every start shows the same shape).
* ``DEMO_REPORTS``: two code reports on that data, ``demo.sales`` and ``demo.orders``, plus ``demo.signups`` on a custom data
  provider.
* ``RestJsonProvider``: a custom data provider (``rest``) that reads JSON from HTTP endpoints; the demo serves its own
  ``/qcli/demo-api/signups`` list for it, so no external network is needed. Registered with ``add_data_provider``.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

import httpx

from qodalis_cli_reports import IReportDataProvider, ReportError


def seed_demo_sales_data(file: str) -> None:
    conn = sqlite3.connect(file)
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS customers (id INTEGER PRIMARY KEY, name TEXT NOT NULL, country TEXT NOT NULL, plan TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY,
                customer_id INTEGER NOT NULL REFERENCES customers(id),
                status TEXT NOT NULL,
                amount REAL NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )
        if conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] > 0:
            return
        countries = ["Moldova", "Romania", "Germany", "France", "Italy", "Spain"]
        plans = ["free", "pro", "team"]
        state = [7]

        def rnd() -> float:
            state[0] = (state[0] * 1103515245 + 12345) % 2147483648
            return state[0] / 2147483648

        for i in range(1, 25):
            conn.execute("INSERT INTO customers (id, name, country, plan) VALUES (?, ?, ?, ?)", (i, f"Customer {i}", countries[i % len(countries)], plans[i % len(plans)]))
        today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        for d in range(120, -1, -1):
            orders = 2 + int(rnd() * 6) + (0 if d % 7 == 0 else 1)
            for _ in range(orders):
                at = today - timedelta(days=d) + timedelta(milliseconds=int(rnd() * 86_400_000))
                r = rnd()
                status = "paid" if r < 0.8 else "pending" if r < 0.92 else "refunded"
                conn.execute(
                    "INSERT INTO orders (customer_id, status, amount, created_at) VALUES (?, ?, ?, ?)",
                    (1 + int(rnd() * 24), status, round((10 + rnd() * 190) * 100) / 100, at.strftime("%Y-%m-%dT%H:%M:%S.") + f"{at.microsecond // 1000:03d}Z"),
                )
        conn.commit()
    finally:
        conn.close()


def demo_signups(days: int = 120) -> List[Dict[str, Any]]:
    """The list the demo serves at ``/qcli/demo-api/signups``: sign-ups per day (deterministic)."""
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return [
        {"day": (today - timedelta(days=d)).strftime("%Y-%m-%d"), "signups": 3 + (d * 7) % 11 + (4 if d % 7 in (1, 2) else 0)}
        for d in range(days, -1, -1)
    ]


class RestJsonProvider(IReportDataProvider):
    id = "rest"
    title = "REST / JSON"

    def __init__(self, sources):
        # name -> {"title", "url", "rows", "fields": [{"name", "type"}], "query": {qs name: parameter name}, "params", "headers"}
        self._sources = sources

    def sources(self, caller=None):
        if caller is not None and not caller.can("reports:admin"):
            return []
        return [
            {
                "id": sid,
                "title": s["title"],
                "description": s["url"],
                "language": "text",
                "capabilities": {"query": False, "builder": False, "schema": True, "parameters": True, "params": s.get("params")},
            }
            for sid, s in self._sources.items()
        ]

    def can_use(self, caller, source):
        return caller.can("reports:admin")

    def schema(self, source, caller=None):
        s = self._require(source)
        return {"tables": [{"name": source, "columns": [{"name": f["name"], "type": f["type"]} for f in s["fields"]]}]}

    def validate(self, dataset, caller=None):
        self._require(dataset["source"]["source"])
        rows = (dataset["source"].get("options") or {}).get("rows")
        if rows is not None and not isinstance(rows, str):
            raise ReportError.of("invalid_definition", 'options.rows must be a dot path such as "data.items"',
                                 {"path": f'datasets.{dataset["id"]}.source.options.rows'})

    async def execute(self, request):
        s = self._require(request.source)
        query = {name: request.parameters[frm] for name, frm in (s.get("query") or {}).items()
                 if request.parameters.get(frm) is not None}
        async with httpx.AsyncClient(timeout=request.timeout_ms / 1000) as client:
            response = await client.get(s["url"], params=query, headers={"accept": "application/json", **s.get("headers", {})})
        if response.status_code >= 400:
            raise ReportError.of("dataset_failed", f'{s["title"]}: HTTP {response.status_code}')
        node = response.json()
        path = (request.options or {}).get("rows") or s.get("rows") or ""
        for key in [k for k in path.split(".") if k]:
            node = node.get(key) if isinstance(node, dict) else None
        if not isinstance(node, list):
            raise ReportError.of("dataset_failed", f'{s["title"]}: no array at "{path}"')
        truncated = len(node) > request.max_rows
        rows = [[item.get(f["name"]) for f in s["fields"]] for item in node[: request.max_rows]]
        return {"columns": [{"key": f["name"], "type": f["type"]} for f in s["fields"]], "rows": rows, "truncated": truncated}

    def _require(self, source):
        s = self._sources.get(source)
        if s is None:
            raise ReportError.of("unknown_source", f'unknown rest source "{source}"')
        return s


def rest_sources(base_url: str) -> Dict[str, Dict[str, Any]]:
    """The provider's sources: the demo's own sign-ups list."""
    return {
        "signups": {
            "title": "Sign-ups API", "url": f"{base_url}/qcli/demo-api/signups", "rows": "data.items",
            "fields": [{"name": "day", "type": "date"}, {"name": "signups", "type": "integer"}],
            "query": {"from": "range_from", "to": "range_to"},
            "params": [{"key": "range", "label": "Period", "type": "dateRange", "default": "last-30-days"}],
        },
    }


_RANGE = {"key": "range", "label": "Period", "type": "dateRange", "default": "last-30-days"}
_IN_RANGE = "o.created_at >= @range_from AND o.created_at < @range_to"
_USD = {"type": "number", "format": "currency", "currency": "USD"}


def _sql(query: str) -> Dict[str, Any]:
    return {"provider": "data-explorer", "source": "demo-sqlite", "query": query}


DEMO_REPORTS: List[Dict[str, Any]] = [
    {
        "id": "demo.sales",
        "title": "Sales overview",
        "description": "Paid revenue and orders of the demo shop",
        "category": "Demo",
        "icon": "💶",
        "parameters": [_RANGE],
        "datasets": [
            {
                "id": "totals",
                "source": _sql(f"SELECT SUM(o.amount) AS revenue, COUNT(*) AS orders, AVG(o.amount) AS average FROM orders o WHERE o.status = 'paid' AND {_IN_RANGE}"),
                "columns": [
                    {"key": "revenue", "label": "Revenue", **_USD},
                    {"key": "orders", "type": "integer", "label": "Orders"},
                    {"key": "average", "label": "Average order", **_USD},
                ],
            },
            {
                "id": "daily",
                "source": _sql(f"SELECT substr(o.created_at, 1, 10) AS day, SUM(o.amount) AS revenue, COUNT(*) AS orders FROM orders o WHERE o.status = 'paid' AND {_IN_RANGE} GROUP BY day ORDER BY day"),
                "columns": [{"key": "day", "type": "date", "label": "Day"}, {"key": "revenue", "label": "Revenue", **_USD}, {"key": "orders", "type": "integer", "label": "Orders"}],
            },
            {
                "id": "byCountry",
                "source": _sql(f"SELECT c.country AS country, SUM(o.amount) AS revenue FROM orders o JOIN customers c ON c.id = o.customer_id WHERE o.status = 'paid' AND {_IN_RANGE} GROUP BY c.country ORDER BY revenue DESC"),
                "columns": [{"key": "country", "type": "string", "label": "Country"}, {"key": "revenue", "label": "Revenue", **_USD}],
            },
            {
                "id": "top",
                "source": _sql(f"SELECT c.name AS customer, c.plan AS plan, COUNT(*) AS orders, SUM(o.amount) AS revenue FROM orders o JOIN customers c ON c.id = o.customer_id WHERE o.status = 'paid' AND {_IN_RANGE} GROUP BY c.id ORDER BY revenue DESC LIMIT 10"),
                "columns": [
                    {"key": "customer", "type": "string", "label": "Customer"},
                    {"key": "plan", "type": "string", "label": "Plan", "format": "badge"},
                    {"key": "orders", "type": "integer", "label": "Orders"},
                    {"key": "revenue", "label": "Revenue", **_USD},
                ],
            },
        ],
        "blocks": [
            {"id": "revenue", "type": "stat", "dataset": "totals", "value": "revenue", "label": "Revenue", "format": "currency", "compare": "previous-period", "width": 4},
            {"id": "orders", "type": "stat", "dataset": "totals", "value": "orders", "label": "Paid orders", "compare": "previous-period", "width": 4},
            {"id": "average", "type": "stat", "dataset": "totals", "value": "average", "label": "Average order", "format": "currency", "width": 4},
            {"id": "weekly", "type": "chart", "dataset": "daily", "title": "Revenue per week", "width": 8,
             "chart": {"kind": "bar", "x": "day", "bucket": "week", "series": [{"column": "revenue", "aggregate": "sum", "label": "Revenue"}], "yFormat": "currency"}},
            {"id": "countries", "type": "chart", "dataset": "byCountry", "title": "Revenue by country", "width": 4,
             "chart": {"kind": "donut", "x": "country", "series": [{"column": "revenue"}]}},
            {"id": "top", "type": "table", "dataset": "top", "title": "Top customers", "totals": ["orders", "revenue"]},
            {"id": "note", "type": "text", "markdown": "Paid orders of the period: **{{ datasets.daily.rowCount }}** days with sales, {{ datasets.top.rowCount }} customers in the table. Run on {{ run.date }} ({{ run.timeZone }}) by {{ run.user }}."},
        ],
    },
    {
        "id": "demo.orders",
        "title": "Orders by status",
        "description": "All orders of the period, by status and day",
        "category": "Demo",
        "icon": "🧾",
        "parameters": [_RANGE, {"key": "minAmount", "label": "Minimum amount", "type": "number", "default": 0, "min": 0}],
        "datasets": [
            {"id": "byStatus", "source": _sql(f"SELECT o.status AS status, COUNT(*) AS orders FROM orders o WHERE {_IN_RANGE} AND o.amount >= @minAmount GROUP BY o.status")},
            {
                "id": "daily",
                "source": _sql(f"SELECT substr(o.created_at, 1, 10) AS day, o.status AS status, COUNT(*) AS orders FROM orders o WHERE {_IN_RANGE} AND o.amount >= @minAmount GROUP BY day, o.status ORDER BY day"),
                "columns": [{"key": "day", "type": "date"}, {"key": "status", "type": "string"}, {"key": "orders", "type": "integer"}],
            },
            {
                "id": "latest",
                "source": _sql(f"SELECT o.id AS id, o.created_at AS created, c.name AS customer, o.status AS status, o.amount AS amount FROM orders o JOIN customers c ON c.id = o.customer_id WHERE {_IN_RANGE} AND o.amount >= @minAmount ORDER BY o.created_at DESC LIMIT 50"),
                "columns": [
                    {"key": "id", "type": "integer", "label": "#"},
                    {"key": "created", "type": "datetime", "label": "Created"},
                    {"key": "customer", "type": "string", "label": "Customer"},
                    {"key": "status", "type": "string", "label": "Status", "format": "badge"},
                    {"key": "amount", "label": "Amount", **_USD},
                ],
            },
        ],
        "blocks": [
            {"id": "count", "type": "stat", "dataset": "byStatus", "value": "orders", "aggregate": "sum", "label": "Orders", "compare": "previous-period", "width": 3},
            {"id": "status", "type": "chart", "dataset": "byStatus", "title": "By status", "width": 4, "chart": {"kind": "donut", "x": "status", "series": [{"column": "orders"}]}},
            {"id": "perDay", "type": "chart", "dataset": "daily", "title": "Orders per day", "width": 5,
             "chart": {"kind": "bar", "x": "day", "splitBy": "status", "stacked": True, "series": [{"column": "orders", "aggregate": "sum"}]}},
            {"id": "latest", "type": "table", "dataset": "latest", "title": "Latest orders", "pageSize": 10},
        ],
    },
    {
        # Reads through the custom `rest` data provider (RestJsonProvider above); the dataset only names the provider and source
        "id": "demo.signups",
        "title": "Sign-ups (REST provider)",
        "description": "Sign-ups per day, read from a JSON endpoint by a custom data provider",
        "category": "Demo",
        "icon": "🙋",
        "parameters": [_RANGE],
        "datasets": [{"id": "signups", "source": {"provider": "rest", "source": "signups"}}],
        "blocks": [
            {"id": "total", "type": "stat", "dataset": "signups", "value": "signups", "aggregate": "sum", "label": "Sign-ups", "compare": "previous-period", "width": 4},
            {"id": "weekly", "type": "chart", "dataset": "signups", "title": "Sign-ups per week", "width": 8,
             "chart": {"kind": "bar", "x": "day", "bucket": "week", "series": [{"column": "signups", "aggregate": "sum", "label": "Sign-ups"}]}},
            {"id": "table", "type": "table", "dataset": "signups", "title": "Per day", "pageSize": 10},
        ],
    },
]
