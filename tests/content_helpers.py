"""Helpers of the content plugin's tests: a clock, the stores (memory, SQLite, SQLite through the databases plugin), recorded
feed files, and an app with the admin and public routers behind a fake sign-in that enforces the declared route permissions."""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Optional

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from qodalis_server_content import (
    CONTENT_PREFIX,
    CONTENT_PUBLIC_PREFIX,
    QdContentBuilder,
    QdContentPlugin,
    MemoryContentStore,
)
from qodalis_server_content.sql_store import SqlContentStore
from qodalis_server_databases import QdDatabasesBuilder, QdMigrationDatabaseOptions, sqlite_connection
from qodalis_server_users.server_protection import declared_permission
from qodalis_server_users.services.auth_service import has_permission

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "content")
#: Real dialects, when a database is given: ``CONTENT_TEST_PG=postgresql://user:pw@host:port/db`` and
#: ``CONTENT_TEST_MYSQL=mysql://user:pw@host:port/db`` (every test gets tables of its own and drops them).
REAL_DIALECTS = {"postgres": "CONTENT_TEST_PG", "mysql": "CONTENT_TEST_MYSQL", "mssql": "CONTENT_TEST_MSSQL"}
STORE_KINDS = ["memory", "sqlite", "databases-plugin"] + [k for k, var in REAL_DIALECTS.items() if os.environ.get(var)]
_PENDING: list[Any] = []


class LazyConnection:
    """A ``QdSqlConnection`` that opens its pool in the running loop (a test's own) on first use."""

    def __init__(self, dialect: str, url: str) -> None:
        self.dialect = dialect
        self.url = url
        self.opened: Any = None
        self.close: Any = None

    def session(self) -> Any:
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def run():
            if self.opened is None:
                from qodalis_server_databases.plugin import open_connection

                self.opened, self.close = await open_connection(self.dialect, self.url, "")
            async with self.opened.session() as db:
                yield db

        return run()


async def drop_pending() -> None:
    """Drops the tables of the real-database tests that ran and closes their pools."""
    while _PENDING:
        connection, tables = _PENDING.pop()
        if connection.opened is not None:
            async with connection.opened.session() as db:
                for table in tables:
                    quoted = f"`{table}`" if db.dialect == "mysql" else f'"{table}"'
                    await db.exec(f"DROP TABLE IF EXISTS {quoted}")
            result = connection.close()
            if hasattr(result, "__await__"):
                await result
ADMIN = CONTENT_PREFIX
PUBLIC = CONTENT_PUBLIC_PREFIX


def fixture_bytes(name: str) -> bytes:
    with open(os.path.join(FIXTURES, name), "rb") as f:
        return f.read()


class Clock:
    """A clock the test moves."""

    def __init__(self, start: Optional[datetime] = None) -> None:
        self.value = start or datetime(2026, 12, 14, 10, 0, 0, tzinfo=timezone.utc)

    def now(self) -> datetime:
        return self.value

    def advance(self, **kwargs: float) -> None:
        self.value += timedelta(**kwargs)


class Feeds:
    """A fetcher serving recorded files by URL (never the network); counts the calls.  ``inline`` holds feeds given as bytes."""

    def __init__(self, files: Optional[dict[str, str]] = None) -> None:
        self.files = dict(files or {})
        self.inline: dict[str, bytes] = {}
        self.calls: list[str] = []

    async def __call__(self, url: str, timeout: float) -> bytes:
        self.calls.append(url)
        if url in self.inline:
            return self.inline[url]
        if url not in self.files:
            raise OSError(f"no recorded feed for {url}")
        return fixture_bytes(self.files[url])


def make_store(kind: str) -> tuple[Any, Optional[Any]]:
    """``(store or None, databases plugin or None)`` of a kind: memory, sqlite (own connection) or sqlite through the databases plugin."""
    if kind == "memory":
        return MemoryContentStore(), None
    if kind in REAL_DIALECTS:
        import secrets

        prefix = "T" + secrets.token_hex(4)
        connection = LazyConnection(kind, os.environ[REAL_DIALECTS[kind]])
        store = SqlContentStore(connection, table_prefix=prefix)
        _PENDING.append((connection, [*store.names.values(), f"{prefix}Migrations", f"{prefix}MigrationRuns"]))
        return store, None
    connection = sqlite_connection(sqlite3.connect(":memory:", check_same_thread=False))
    if kind == "sqlite":
        return SqlContentStore(connection), None
    databases = QdDatabasesBuilder().add_database("main", QdMigrationDatabaseOptions(connection)).build()
    return None, databases


def build_plugin(kind: str = "memory", clock: Optional[Clock] = None, feeds: Optional[Feeds] = None, **options: Any) -> QdContentPlugin:
    store, databases = make_store(kind)
    builder = QdContentBuilder().set_clock((clock or Clock()).now)
    if databases is not None:
        builder.use_database(databases, "main")
    else:
        builder.use_store(store)
    if feeds is not None:
        builder.set_fetcher(feeds)
    for key in ("audit", "notifications", "scheduler"):
        if key in options:
            getattr(builder, f"set_{key}")(options.pop(key))
    if "public_base_url" in options:
        builder.public_base_url(options.pop("public_base_url"))
    if "public_api_base_url" in options:
        builder.public_api_base_url(options.pop("public_api_base_url"))
    if "feed_title" in options:
        builder.feed_title(options.pop("feed_title"), options.pop("feed_description", None))
    if "on_import" in options:
        builder.on_import(options.pop("on_import"))
    if "background" in options:
        builder.background(options.pop("background"))
    for source in options.pop("sources", []):
        builder.add_source(**source)
    plugin = builder.build()
    plugin.databases = databases  # type: ignore[attr-defined]
    return plugin


class FakeAuth:
    """Pure ASGI middleware standing for the users plugin: ``X-User`` (name; the id is ``id-<name>``) and ``X-Perms``
    (comma-separated) make the caller; the admin routes enforce the plugin's declared route permissions (401/403)."""

    def __init__(self, app: Any, plugin: QdContentPlugin) -> None:
        self.app = app
        self.plugin = plugin

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
        user = headers.get("x-user")
        perms = [p for p in headers.get("x-perms", "").split(",") if p]
        ctx = None
        if user:
            ctx = SimpleNamespace(user=SimpleNamespace(name=user, id=f"id-{user}"), permissions=perms,
                                  can=lambda p, _perms=perms: has_permission(_perms, p))
            scope.setdefault("state", {})["qd_auth"] = ctx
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


def make_app(plugin: QdContentPlugin) -> FastAPI:
    app = FastAPI()
    app.include_router(plugin.router, prefix=plugin.prefix)
    for prefix, router in plugin.extra_routers:
        app.include_router(router, prefix=prefix)
    app.add_middleware(FakeAuth, plugin=plugin)
    return app


def client_of(plugin: QdContentPlugin, **kwargs: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=make_app(plugin)), base_url="http://test", **kwargs)


def editor(*perms: str, user: str = "ed") -> dict[str, str]:
    return {"X-User": user, "X-Perms": ",".join(perms or ("content:*", "comments:*"))}


EDITOR = editor("content:read", "content:write", "content:publish", "content:sources", "content:admin", "comments:moderate")
