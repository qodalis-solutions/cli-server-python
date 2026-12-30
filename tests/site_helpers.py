"""Helpers of the site plugin's tests: a server with the plugin mounted on a store (memory, SQLite), a controllable clock, a
recording audit, notifications and event bus, a small fake of the site engine's ``buildSite`` (this server does not render: the
client builds and uploads), and shortcuts for the usual calls."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import json
import os
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from starlette.testclient import TestClient

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server import InMemoryFileStorageProvider
from qodalis_server_databases import QdDatabasesBuilder, QdMigrationDatabaseOptions, sqlite_connection
from qodalis_server_site import QdSiteBuilder

ADMIN = "/api/v1/qd/site"
PUBLIC = "/api/qd/site/public"
#: The real engines the site tests also run on when their connection strings are set (see "Testing against real databases" in the plugin's README).
REAL_ENV = {"postgres": "QD_TEST_POSTGRES", "mysql": "QD_TEST_MYSQL", "mssql": "QD_TEST_MSSQL"}
REAL_STORES = [kind for kind, name in REAL_ENV.items() if os.environ.get(name)]
#: The stores the site tests run on: memory and SQLite, and every real engine whose variable is set.
STORES = ["memory", "sqlite", *REAL_STORES]


def real_prefix() -> str:
    """A table prefix of its own for one test on a real engine."""
    return "v" + uuid.uuid4().hex[:8]


def real_lazy_connection(kind: str) -> Any:
    """A connection to the real engine that opens at its first session, in the loop of whoever uses it."""
    from qodalis_server_databases.lazy_connection import LazySqlConnection
    from qodalis_server_databases.plugin import open_connection

    url = os.environ[REAL_ENV[kind]]
    return LazySqlConnection(kind, lambda: open_connection(kind, url, ""), None)


async def drop_real_tables(kind: str, prefix: str) -> None:
    """Drops the tables of a prefix on a real engine (a connection of its own)."""
    from qodalis_server_databases.plugin import open_connection

    conn, close = await open_connection(kind, os.environ[REAL_ENV[kind]], "")
    try:
        async with conn.session() as db:
            if kind == "mssql":
                rows = await db.query("SELECT name AS t FROM sys.tables WHERE name LIKE ?", [prefix + "%"])
                quote = lambda n: f"[{n}]"  # noqa: E731
            elif kind == "mysql":
                rows = await db.query("SELECT table_name AS t FROM information_schema.tables WHERE table_schema = DATABASE() AND table_name LIKE ?", [prefix + "%"])
                quote = lambda n: f"`{n}`"  # noqa: E731
            else:
                rows = await db.query("SELECT table_name AS t FROM information_schema.tables WHERE table_schema = current_schema() AND table_name LIKE ?", [prefix + "%"])
                quote = lambda n: f'"{n}"'  # noqa: E731
            for row in rows:
                await db.exec(f"DROP TABLE {quote(row['t'])}")
    finally:
        result = close()
        if asyncio.iscoroutine(result):
            await result

#: A 1x1 transparent PNG.
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")


class Clock:
    def __init__(self) -> None:
        self.now = datetime.now(timezone.utc)

    def __call__(self) -> datetime:
        return self.now


class Notes:
    def __init__(self) -> None:
        self.notify: list[Any] = []

    def notify_(self, value: Any) -> Any:  # pragma: no cover - replaced below
        return value


class _Notifications:
    def __init__(self, notes: Notes) -> None:
        self._notes = notes

    async def notify(self, notification: Any) -> Any:
        self._notes.notify.append(notification)
        return notification


@dataclass
class Harness:
    cli: Any
    plugin: Any
    client: TestClient
    clock: Clock
    audit: list = field(default_factory=list)
    notes: Notes = field(default_factory=Notes)
    events: list = field(default_factory=list)
    #: What a real engine needs after the test: closes its connection (in the server's loop) and drops the tables.
    lazy: Any = None
    real: Optional[tuple] = None

    def dispose(self) -> None:
        self.plugin.dispose()
        if self.lazy is not None:
            self.client.portal.call(self.lazy.close)
        self.client.__exit__(None, None, None)
        if self.real is not None:
            asyncio.run(drop_real_tables(*self.real))


def start_site(kind: str = "memory", *, server: Optional[dict] = None, configure: Optional[Callable[[QdSiteBuilder], None]] = None,
               base_url: str = "http://testserver", files: Any = True, also: Any = ()) -> Harness:
    """A server with the site plugin on the store of ``kind``, a controllable clock, a recording audit and notifications.  The media of a
    site are files of Files: the server gets an in-memory file storage (``files``: a provider of your own, or ``False`` for none)."""
    cli = create_qd_server(QdServerOptions(**(server or {})))
    if files:
        cli.builder.set_file_storage_provider(InMemoryFileStorageProvider() if files is True else files)
    clock = Clock()
    audit: list = []
    notes = Notes()
    events: list = []

    async def record(entry: dict) -> None:
        audit.append(entry)

    async def collect(event: Any) -> None:
        events.append({"type": getattr(event, "type", None) or event.get("type"), "data": getattr(event, "data", None) or event.get("data")})

    builder = QdSiteBuilder().set_clock(clock).set_audit(record).set_notifications(_Notifications(notes)).background(False).set_console_dir(False)
    if kind == "sqlite":
        databases = QdDatabasesBuilder().add_database("main", QdMigrationDatabaseOptions(sqlite_connection(sqlite3.connect(":memory:", check_same_thread=False)))).build()
        builder.use_database(databases, "main")
    lazy = real = None
    if kind in REAL_ENV:
        prefix = real_prefix()
        lazy = real_lazy_connection(kind)
        real = (kind, prefix)
        builder.use_connection(lazy, table_prefix=prefix)
    builder.use_services(cli.builder.plugin_services)
    if configure:
        configure(builder)
    plugin = builder.build()
    cli.event_bus.subscribe("*", collect)
    cli.mount_plugin(plugin)
    for other in also:  # plugins that mount after the site (the flows plugin reads the site's steps when it mounts)
        cli.mount_plugin(other)
    client = TestClient(cli.app, base_url=base_url)
    client.__enter__()
    return Harness(cli, plugin, client, clock, audit, notes, events, lazy=lazy, real=real)


class Api:
    """The usual calls of a test on the admin API (a server without sign-in: the caller may do everything)."""

    def __init__(self, h: Harness) -> None:
        self.h = h
        self.client = h.client

    def get(self, path: str, **kw: Any) -> Any:
        return self.client.get(f"{ADMIN}{path}", **kw)

    def post(self, path: str, body: Any = None, **kw: Any) -> Any:
        return self.client.post(f"{ADMIN}{path}", json=body, **kw)

    def put(self, path: str, body: Any = None, **kw: Any) -> Any:
        return self.client.put(f"{ADMIN}{path}", json=body, **kw)

    def patch(self, path: str, body: Any = None, **kw: Any) -> Any:
        return self.client.patch(f"{ADMIN}{path}", json=body, **kw)

    def delete(self, path: str, **kw: Any) -> Any:
        return self.client.delete(f"{ADMIN}{path}", **kw)

    def site(self, **body: Any) -> dict:
        res = self.client.post(f"{ADMIN}/sites", json={"name": "Demo", "pathPrefix": "/demo", **body})
        if res.status_code != 201:
            raise AssertionError(f"create site: {res.status_code} {res.text}")
        return res.json()

    def page(self, site_id: str, **body: Any) -> dict:
        res = self.client.post(f"{ADMIN}/sites/{site_id}/pages", json={"title": "Page", **body})
        if res.status_code != 201:
            raise AssertionError(f"create page: {res.status_code} {res.text}")
        return res.json()


def doc(*blocks: tuple) -> dict:
    """A page document with rich text blocks (``(id, body)``)."""
    return {"version": 1, "blocks": [{"id": i, "type": "richText", "settings": {"body": b}} for i, b in blocks]}


def image_block(block_id: str, media_id: str) -> dict:
    return {"id": block_id, "type": "image", "settings": {"image": media_id}}


def form_block(block_id: str, form_id: str) -> dict:
    return {"id": block_id, "type": "form", "settings": {"form": form_id}}


def upload(a: Api, site_id: str, data: bytes, file_name: str = "pic.png", fields: Optional[dict] = None) -> Any:
    """A multipart upload of ``data`` (field ``file``) with an alt text."""
    fields = {"alt": "A picture"} if fields is None else fields
    return a.client.post(f"{ADMIN}/sites/{site_id}/media", data=fields, files={"file": (file_name, data, "application/octet-stream")})


def fake_build_site(bundle: dict) -> dict:
    """A stand-in for the site engine's ``buildSite`` (the engine runs in the client, not in Python): one HTML file per
    page with its title and the text of its blocks, ``/404``, ``/robots.txt``, a ``/sitemap.xml`` when ``baseUrl`` is
    set and a stylesheet.  Returns ``{files, routes, warnings}`` as the engine does."""
    site = bundle["site"]
    base = site["basePath"]
    css = "body{margin:0}"
    css_path = f"/assets/site.{hashlib.sha256(css.encode()).hexdigest()[:12]}.css"

    def render(page: dict) -> str:
        parts = [f"<!doctype html><html><head><title>{html.escape(page['title'])}</title><link rel=\"stylesheet\" href=\"{base}{css_path}\"></head><body>"]

        def block(b: dict) -> None:
            s = b.get("settings", {})
            for key in ("title", "body", "text", "heading"):
                if isinstance(s.get(key), str):
                    parts.append(f"<p>{html.escape(s[key])}</p>")
            if b["type"] == "image" and s.get("image") in bundle["media"]:
                parts.append(f"<img src=\"{html.escape(bundle['media'][s['image']]['url'])}\">")
            if b["type"] == "form":
                form = next((f for f in bundle["forms"] if f["id"] == s.get("form")), None)
                if form:
                    parts.append(f"<form method=\"post\" action=\"{html.escape(form['action'])}\"><input type=\"hidden\" name=\"_page\" value=\"{page['path']}\"><input type=\"hidden\" name=\"_block\" value=\"{b['id']}\"></form>")
            for child in b.get("children", []) or []:
                block(child)

        for b in page["document"]["blocks"]:
            block(b)
        parts.append("</body></html>")
        return "".join(parts)

    files = []
    routes = []
    for page in sorted(bundle["pages"], key=lambda p: p["path"]):
        files.append({"path": page["path"], "contentType": "text/html", "content": render(page)})
        routes.append({"pageId": page["id"], "path": page["path"]})
    files.append({"path": "/404", "contentType": "text/html", "content": "<!doctype html><title>Not found</title><h1>Not found</h1>", "status": 404})
    files.append({"path": "/robots.txt", "contentType": "text/plain", "content": ("User-agent: *\nAllow: /\n" if site["indexable"] else "User-agent: *\nDisallow: /\n")})
    if site["baseUrl"]:
        urls = "".join(f"<url><loc>{site['baseUrl']}{p['path'] if p['path'] != '/' else ''}</loc></url>" for p in bundle["pages"] if p["inSitemap"] and not p["seo"]["noindex"])
        files.append({"path": "/sitemap.xml", "contentType": "application/xml", "content": f"<?xml version=\"1.0\"?><urlset>{urls}</urlset>"})
    files.append({"path": css_path, "contentType": "text/css", "content": css})
    return {"files": files, "routes": routes, "warnings": []}


def publish_on_client(a: Api, site_id: str, pages: Optional[list] = None, unpublish: Optional[list] = None, note: Optional[str] = None) -> Any:
    """The client path of publishing: bundle, build (the fake engine), upload.  Returns the response of ``POST /versions``."""
    pages, unpublish = pages or [], unpublish or []
    res = a.post(f"/sites/{site_id}/bundle", {"publish": pages, "unpublish": unpublish})
    if res.status_code != 200:
        raise AssertionError(f"bundle: {res.status_code} {res.text}")
    body = res.json()
    built = fake_build_site(body["bundle"])
    payload = {"stamp": body["stamp"], "publish": pages, "unpublish": unpublish, "files": built["files"], "routes": built["routes"]}
    if note:
        payload["note"] = note
    return a.post(f"/sites/{site_id}/versions", payload)


def publish(a: Api, site_id: str, pages: Optional[list] = None, unpublish: Optional[list] = None) -> dict:
    """Publishes the named pages (the client path); returns the new version."""
    res = publish_on_client(a, site_id, pages, unpublish)
    if res.status_code != 201:
        raise AssertionError(f"publish: {res.status_code} {res.text}")
    return res.json()
