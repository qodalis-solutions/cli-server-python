"""Helpers of the reports plugin's API tests: a clock, a fake data explorer service (real SQLite or canned rows, every request
recorded), a recording audit, the plugin on a memory or SQLite store, and an app behind a fake sign-in that enforces the
declared route permissions."""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Callable, Optional

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from qodalis_cli_databases import sqlite_connection
from qodalis_cli_reports import (
    REPORTS_FILES_PREFIX,
    REPORTS_PREFIX,
    CliReportsBuilder,
    CliReportsPlugin,
    MemoryReportsStore,
    ReportsSettings,
)
from qodalis_cli_reports.sql_store import SqlReportsStore
from qodalis_cli_server_abstractions import (
    CliDataExplorerRequest,
    CliDataExplorerSource,
    DataExplorerResult,
    DataExplorerSchemaColumn,
    DataExplorerSchemaResult,
    DataExplorerSchemaTable,
    ICliDataExplorerService,
)
from qodalis_cli_server_abstractions.data_explorer_types import DataExplorerLanguage, DataExplorerOutputFormat
from qodalis_cli_users.server_protection import declared_permission
from qodalis_cli_users.services.auth_service import has_permission

ADMIN = REPORTS_PREFIX
FILES = REPORTS_FILES_PREFIX
STORE_KINDS = ["memory", "sqlite"]


class Clock:
    """A clock the test moves."""

    def __init__(self, start: Optional[datetime] = None) -> None:
        self.value = start or datetime(2026, 12, 19, 10, 30, 0, tzinfo=timezone.utc)

    def now(self) -> datetime:
        return self.value

    def set(self, iso: str) -> None:
        self.value = datetime.fromisoformat(iso.replace("Z", "+00:00"))

    def advance(self, **kwargs: float) -> None:
        self.value += timedelta(**kwargs)


class FakeExplorer(ICliDataExplorerService):
    """Three sources: ``main`` (SQLite), ``secret`` (PostgreSQL, needs ``data:secret``) and ``cache`` (Redis, no builder).  Every
    request is recorded in ``calls``.  ``answer(request)`` may return a dict of ``DataExplorerResult`` fields to override; with
    ``db`` (a sqlite3 connection) the SQL of ``main`` really runs there (``@name`` bound as ``:name``)."""

    def __init__(self) -> None:
        self.calls: list[CliDataExplorerRequest] = []
        self.db: Optional[sqlite3.Connection] = None
        self.answer: Callable[[CliDataExplorerRequest], dict] = lambda request: {}
        self.removed: set[str] = set()

    def sources(self) -> list[CliDataExplorerSource]:
        all_ = [
            CliDataExplorerSource(name="main", language=DataExplorerLanguage.SQL, dialect="sqlite"),
            CliDataExplorerSource(name="secret", language=DataExplorerLanguage.SQL, dialect="postgres"),
            CliDataExplorerSource(name="cache", language=DataExplorerLanguage.REDIS),
        ]
        return [s for s in all_ if s.name not in self.removed]

    async def schema(self, name: str) -> DataExplorerSchemaResult:
        if name not in {s.name for s in self.sources()}:
            raise ValueError(f"unknown source {name}")
        cols = [DataExplorerSchemaColumn("id", "integer", False, True), DataExplorerSchemaColumn("total", "numeric", False, False),
                DataExplorerSchemaColumn("created_at", "timestamp with time zone", False, False)]
        return DataExplorerSchemaResult(source=name, tables=[DataExplorerSchemaTable(name="orders", type="table", columns=cols)])

    async def execute(self, request: CliDataExplorerRequest) -> DataExplorerResult:
        self.calls.append(request)
        columns: Optional[list[str]] = ["day", "amount"]
        rows: list[Any] = [["2026-12-14T10:00:00Z", 10], ["2026-12-15T10:00:00Z", 5]]
        if self.db is not None and request.source == "main":
            cursor = self.db.execute(re.sub(r"@(\w+)", r":\1", request.query), request.parameters or {})
            columns = [c[0] for c in cursor.description]
            rows = [list(r) for r in cursor.fetchall()]
        fields: dict[str, Any] = {"success": True, "source": request.source, "language": DataExplorerLanguage.SQL, "default_output_format": DataExplorerOutputFormat.TABLE,
                                  "execution_time": 1, "columns": columns, "rows": rows, "row_count": len(rows), "truncated": False, "error": None}
        fields.update(self.answer(request))
        if "rows" in fields and "row_count" not in self.answer(request):
            fields["row_count"] = len(fields["rows"])
        return DataExplorerResult(**fields)

    def can_query(self, caller: Any, source: str) -> bool:
        has = getattr(caller, "has_permission", None)
        if has is None:
            return True
        return bool(has("data:query")) and (source != "secret" or bool(has("data:secret")))


class Harness:
    def __init__(self, plugin: CliReportsPlugin, explorer: FakeExplorer, clock: Clock, audit: list, directory: str) -> None:
        self.plugin = plugin
        self.service = plugin.service
        self.explorer = explorer
        self.clock = clock
        self.audit = audit
        self.dir = directory


def sample_report(**over: Any) -> dict:
    return {
        "id": "sales", "title": "Sales", "category": "Finance",
        "parameters": [{"key": "range", "label": "Range", "type": "dateRange", "default": "last-30-days"}],
        "datasets": [{"id": "daily", "source": {"provider": "data-explorer", "source": "main", "query": "select day, amount from sales where day >= @range_from and day < @range_to"},
                      "columns": [{"key": "day", "type": "datetime", "label": "Day"}, {"key": "amount", "type": "number", "label": "Amount"}]}],
        "blocks": [
            {"id": "total", "type": "stat", "dataset": "daily", "value": "amount", "aggregate": "sum", "title": "Total"},
            {"id": "trend", "type": "chart", "dataset": "daily", "title": "Trend", "chart": {"kind": "bar", "x": "day", "bucket": "day", "series": [{"column": "amount"}]}},
            {"id": "rows", "type": "table", "dataset": "daily"},
        ],
        **over,
    }


def build_plugin(
    directory: str, kind: str = "memory", clock: Optional[Clock] = None, explorer: Optional[FakeExplorer] = None, *,
    configure: Optional[Callable[[CliReportsBuilder, FakeExplorer], None]] = None, no_explorer: bool = False, scheduler: Any = None,
    public_base_url: Optional[str] = None, settings: Optional[dict] = None, secret: str = "test-secret",
) -> Harness:
    clock = clock or Clock()
    explorer = explorer or FakeExplorer()
    audit: list = []

    async def record(entry: dict) -> None:
        audit.append(entry)

    config = ReportsSettings(**{"max_rows": 50_000, "timeout_seconds": 60, "run_retention_days": 30, **(settings or {})})
    builder = (CliReportsBuilder().set_clock(clock.now).set_audit(record).files_dir(f"{directory}/files").link_secret(secret)
               .set_console_dir(False).use_settings(lambda: config).background(False))
    if kind == "sqlite":
        builder.use_store(SqlReportsStore(sqlite_connection(sqlite3.connect(":memory:", check_same_thread=False))))
    else:
        builder.use_store(MemoryReportsStore())
    if not no_explorer:
        builder.use_data_explorer(explorer)
    if scheduler is not None:
        builder.use_jobs(scheduler)
    if public_base_url is not None:
        builder.public_base_url(public_base_url)
    if configure:
        configure(builder, explorer)
    return Harness(builder.build(), explorer, clock, audit, directory)


class FakeAuth:
    """Pure ASGI middleware standing for the users plugin: ``X-User`` (name; the id is ``id-<name>``) and ``X-Perms``
    (comma-separated) make the caller; the admin routes enforce the plugin's declared route permissions (401/403).
    ``open`` stands for a server without sign-in: no caller, every request passes."""

    def __init__(self, app: Any, plugin: CliReportsPlugin, open: bool = False) -> None:  # noqa: A002
        self.app, self.plugin, self.open = app, plugin, open

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or self.open:
            return await self.app(scope, receive, send)
        headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
        user = headers.get("x-user")
        perms = [p for p in headers.get("x-perms", "").split(",") if p]
        ctx = None
        if user:
            ctx = SimpleNamespace(user=SimpleNamespace(name=user, id=f"id-{user}"), permissions=perms, can=lambda p, _perms=perms: has_permission(_perms, p))
            scope.setdefault("state", {})["qcli_auth"] = ctx
        if scope["path"].startswith(ADMIN):
            needed = declared_permission(scope["path"], scope["method"], self.plugin.route_permissions)
            if ctx is None:
                return await _reply(send, 401, b'{"error":"unauthorized"}')
            if needed and not ctx.can(needed):
                return await _reply(send, 403, b'{"error":"missing permission"}')
        await self.app(scope, receive, send)


async def _reply(send: Any, status: int, body: bytes) -> None:
    await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", b"application/json")]})
    await send({"type": "http.response.body", "body": body})


def make_app(plugin: CliReportsPlugin, open: bool = False) -> FastAPI:  # noqa: A002
    app = FastAPI()
    app.include_router(plugin.router, prefix=plugin.prefix)
    for prefix, router in plugin.extra_routers:
        app.include_router(router, prefix=prefix)
    app.add_middleware(FakeAuth, plugin=plugin, open=open)
    return app


def client_of(plugin: CliReportsPlugin, *, open: bool = False, headers: Optional[dict] = None, **kwargs: Any) -> AsyncClient:  # noqa: A002
    return AsyncClient(transport=ASGITransport(app=make_app(plugin, open)), base_url="http://test", headers=headers, **kwargs)


def user(*perms: str, name: str = "ann") -> dict[str, str]:
    return {"X-User": name, "X-Perms": ",".join(perms)}


#: Everything the plugin and the data explorer check.
ALL = ["reports:read", "reports:run", "reports:write", "reports:schedule", "reports:admin", "data:query", "data:secret"]
EVERYTHING = user(*ALL)
