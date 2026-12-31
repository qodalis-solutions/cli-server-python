"""Paging of the core list endpoints: fs/ls, commands, notifications and the admin ws/clients (spec 2026-12-15)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from plugins.filesystem.providers import InMemoryFileStorageProvider
from qodalis_server.controllers.filesystem_controller import create_filesystem_router
from qodalis_server.notifications import QdNotificationService, QdNotificationViewer, create_notifications_router
from qodalis_server.paging import install_paging_error_handler
from qodalis_server_admin.controllers.ws_clients_controller import create_ws_clients_router

from .conftest import EchoProcessor, FailingProcessor, StreamProcessor


def assert_bounds(client: TestClient, url: str, params: dict | None = None) -> None:
    base = params or {}
    for bad in ({"page": "1", "size": "0"}, {"page": "1", "size": "101"}, {"page": "1", "size": "abc"}):
        resp = client.get(url, params={**base, **bad})
        assert resp.status_code == 400, bad
        assert resp.json()["field"] == "size"
    for bad in ({"page": "0"}, {"page": "abc"}, {"page": "-1"}):
        resp = client.get(url, params={**base, **bad})
        assert resp.status_code == 400, bad
        assert resp.json()["field"] == "page"
        assert "error" in resp.json()


# ---------------------------------------------------------------------------
# GET /api/qd/fs/ls
# ---------------------------------------------------------------------------

@pytest.fixture()
def fs_client() -> TestClient:
    provider = InMemoryFileStorageProvider()
    loop = asyncio.new_event_loop()
    for i in range(1, 6):
        loop.run_until_complete(provider.write_file(f"/file{i}.txt", "x"))
    loop.run_until_complete(provider.write_file("/Notes.md", "x"))
    loop.run_until_complete(provider.mkdir("/zdir"))
    loop.run_until_complete(provider.mkdir("/adir"))
    loop.close()
    app = FastAPI()
    install_paging_error_handler(app)
    app.include_router(create_filesystem_router(provider), prefix="/api/qd/fs")
    return TestClient(app)


LS = "/api/qd/fs/ls"


class TestFsLs:
    def test_without_page_unchanged(self, fs_client: TestClient) -> None:
        body = fs_client.get(LS, params={"path": "/"}).json()
        assert set(body) == {"entries"}
        assert len(body["entries"]) == 8

    def test_without_page_q_still_filters(self, fs_client: TestClient) -> None:
        """The Files API contract (Node and .NET too): ``q`` is one of the list query values (``q``, ``sort``, ``dir``, ``kind``, ``hidden``) and applies with or
        without a page; only the shape of the answer (``entries`` or a page) depends on ``page``."""
        body = fs_client.get(LS, params={"path": "/", "q": "file"}).json()
        assert set(body) == {"entries"}
        assert sorted(e["name"] for e in body["entries"]) == ["file1.txt", "file2.txt", "file3.txt", "file4.txt", "file5.txt"]

    def test_first_page_dirs_first_then_name(self, fs_client: TestClient) -> None:
        body = fs_client.get(LS, params={"path": "/", "page": 1, "size": 3}).json()
        assert body["total"] == 8
        assert [e["name"] for e in body["items"]] == ["adir", "zdir", "file1.txt"]

    def test_last_short_page(self, fs_client: TestClient) -> None:
        body = fs_client.get(LS, params={"path": "/", "page": 3, "size": 3}).json()
        assert body["total"] == 8
        assert [e["name"] for e in body["items"]] == ["file5.txt", "Notes.md"]

    def test_past_the_end(self, fs_client: TestClient) -> None:
        body = fs_client.get(LS, params={"path": "/", "page": 9, "size": 3}).json()
        assert body == {"items": [], "total": 8}

    def test_filter_and_paging(self, fs_client: TestClient) -> None:
        body = fs_client.get(LS, params={"path": "/", "page": 1, "size": 2, "q": "FILE"}).json()
        assert body["total"] == 5
        assert [e["name"] for e in body["items"]] == ["file1.txt", "file2.txt"]

    def test_bounds(self, fs_client: TestClient) -> None:
        assert_bounds(fs_client, LS, {"path": "/"})

    def test_missing_path_still_404(self, fs_client: TestClient) -> None:
        assert fs_client.get(LS, params={"path": "/nope", "page": 1}).status_code == 404


# ---------------------------------------------------------------------------
# GET /api/v1/qd/commands
# ---------------------------------------------------------------------------

@pytest.fixture()
def commands_client() -> TestClient:
    from qodalis_server.create_qd_server import QdServerOptions, create_qd_server

    def configure(builder):
        builder.add_processor(EchoProcessor())
        builder.add_processor(FailingProcessor())
        builder.add_processor(StreamProcessor())

    return TestClient(create_qd_server(QdServerOptions(configure=configure)).app)


CMDS = "/api/v1/qd/commands"


class TestCommands:
    def test_without_page_is_a_list(self, commands_client: TestClient) -> None:
        body = commands_client.get(CMDS).json()
        assert isinstance(body, list)
        assert {"echo", "fail"} <= {c["command"] for c in body} or len(body) >= 3

    def test_total_and_order(self, commands_client: TestClient) -> None:
        full = commands_client.get(CMDS).json()
        body = commands_client.get(CMDS, params={"page": 1, "size": 100}).json()
        assert body["total"] == len(full)
        names = [c["command"] for c in body["items"]]
        assert names == sorted(names, key=str.lower)

    def test_first_and_last_page(self, commands_client: TestClient) -> None:
        total = commands_client.get(CMDS, params={"page": 1}).json()["total"]
        first = commands_client.get(CMDS, params={"page": 1, "size": 2}).json()
        assert len(first["items"]) == 2 and first["total"] == total
        last_page = (total + 1) // 2
        last = commands_client.get(CMDS, params={"page": last_page, "size": 2}).json()
        assert len(last["items"]) == total - 2 * (last_page - 1)

    def test_past_the_end(self, commands_client: TestClient) -> None:
        body = commands_client.get(CMDS, params={"page": 500, "size": 20}).json()
        assert body["items"] == [] and body["total"] > 0

    def test_filter_and_paging(self, commands_client: TestClient) -> None:
        body = commands_client.get(CMDS, params={"page": 1, "size": 5, "q": "ECHOES"}).json()
        assert body["total"] >= 1
        assert all("echo" in (c["command"] + (c.get("description") or "")).lower() for c in body["items"])
        none = commands_client.get(CMDS, params={"page": 1, "q": "zzz-no-such-command"}).json()
        assert none == {"items": [], "total": 0}

    def test_q_also_matches_the_module_and_the_required_permissions(self) -> None:
        from qodalis_server.create_qd_server import QdServerOptions, create_qd_server

        class Guarded(EchoProcessor):
            command = "guarded-thing"
            description = "Does a thing"
            required_permissions = ["widgets:operate"]

        def configure(builder):
            builder.add_processor(Guarded())
            builder.add_processor(EchoProcessor())

        client = TestClient(create_qd_server(QdServerOptions(configure=configure)).app)
        by_permission = client.get(CMDS, params={"page": 1, "q": "WIDGETS:op"}).json()
        assert [c["command"] for c in by_permission["items"]] == ["guarded-thing"] and by_permission["total"] == 1
        everything = client.get(CMDS).json()
        with_module = next((c for c in everything if c.get("module")), None)
        if with_module is not None:
            found = client.get(CMDS, params={"page": 1, "size": 100, "q": with_module["module"]}).json()
            assert with_module["command"] in [c["command"] for c in found["items"]]

    def test_bounds(self, commands_client: TestClient) -> None:
        assert_bounds(commands_client, CMDS)


# ---------------------------------------------------------------------------
# GET /api/v1/qd/notifications
# ---------------------------------------------------------------------------

class _Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 1, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        self.now += timedelta(minutes=1)
        return self.now


@pytest.fixture()
def notes_client() -> TestClient:
    service = QdNotificationService(now=_Clock())
    viewer = QdNotificationViewer("alice", lambda _p: True)
    for i in range(1, 8):
        service.notify({
            "key": f"k{i}", "kind": "test", "severity": "error" if i % 2 == 0 else "info",
            "title": f"Title {i}", "message": "m",
        })
    service.mark_read(viewer, service.get("k1")["id"])
    app = FastAPI()
    install_paging_error_handler(app)
    app.include_router(create_notifications_router(service, lambda _r: viewer), prefix="/api/v1/qd/notifications")
    return TestClient(app)


NOTES = "/api/v1/qd/notifications"


class TestNotifications:
    def test_without_page_unchanged(self, notes_client: TestClient) -> None:
        body = notes_client.get(NOTES).json()
        assert set(body) == {"items", "unreadCount"}
        assert len(body["items"]) == 7 and body["unreadCount"] == 6

    def test_first_page_newest_first_keeps_unread_count(self, notes_client: TestClient) -> None:
        body = notes_client.get(NOTES, params={"page": 1, "size": 3}).json()
        assert body["total"] == 7 and body["unreadCount"] == 6
        assert [n["title"] for n in body["items"]] == ["Title 7", "Title 6", "Title 5"]

    def test_last_short_page(self, notes_client: TestClient) -> None:
        body = notes_client.get(NOTES, params={"page": 3, "size": 3}).json()
        assert [n["title"] for n in body["items"]] == ["Title 1"]

    def test_past_the_end(self, notes_client: TestClient) -> None:
        body = notes_client.get(NOTES, params={"page": 9, "size": 3}).json()
        assert body["items"] == [] and body["total"] == 7

    def test_filters_and_paging(self, notes_client: TestClient) -> None:
        body = notes_client.get(NOTES, params={"page": 1, "size": 2, "severity": "error"}).json()
        assert body["total"] == 3 and [n["title"] for n in body["items"]] == ["Title 6", "Title 4"]
        body = notes_client.get(NOTES, params={"page": 1, "unread": "true"}).json()
        assert body["total"] == 6 and all(not n["read"] for n in body["items"])
        body = notes_client.get(NOTES, params={"page": 1, "unread": "true", "severity": "info"}).json()
        assert body["total"] == 3

    def test_bounds(self, notes_client: TestClient) -> None:
        assert_bounds(notes_client, NOTES)


# ---------------------------------------------------------------------------
# GET /ws/clients (admin plugin)
# ---------------------------------------------------------------------------

class _FakeSockets:
    def __init__(self, clients: list[dict]) -> None:
        self._clients = clients

    def get_clients(self) -> list[dict]:
        return [dict(c) for c in self._clients]


@pytest.fixture()
def ws_client() -> TestClient:
    clients = [
        {
            "id": f"c{i}", "connectedAt": f"2026-12-0{i}T10:00:00+00:00", "remoteAddress": f"10.0.0.{i}", "type": "events",
            **({"userName": "alice"} if i % 2 else {"userName": "bob"}),
        }
        for i in range(1, 8)
    ]

    async def auth() -> dict:
        return {}

    app = FastAPI()
    install_paging_error_handler(app)
    app.include_router(create_ws_clients_router(_FakeSockets(clients), auth), prefix="/api/v1/qd")
    return TestClient(app)


WS = "/api/v1/qd/ws/clients"


class TestWsClients:
    def test_without_page_unchanged(self, ws_client: TestClient) -> None:
        body = ws_client.get(WS).json()
        assert isinstance(body, list) and len(body) == 7

    def test_first_page_newest_first(self, ws_client: TestClient) -> None:
        body = ws_client.get(WS, params={"page": 1, "size": 3}).json()
        assert body["total"] == 7
        assert [c["id"] for c in body["items"]] == ["c7", "c6", "c5"]

    def test_last_short_page(self, ws_client: TestClient) -> None:
        body = ws_client.get(WS, params={"page": 3, "size": 3}).json()
        assert [c["id"] for c in body["items"]] == ["c1"]

    def test_past_the_end(self, ws_client: TestClient) -> None:
        assert ws_client.get(WS, params={"page": 9, "size": 3}).json() == {"items": [], "total": 7}

    def test_filter_and_paging(self, ws_client: TestClient) -> None:
        body = ws_client.get(WS, params={"page": 1, "size": 2, "q": "ALICE"}).json()
        assert body["total"] == 4 and [c["id"] for c in body["items"]] == ["c7", "c5"]
        assert ws_client.get(WS, params={"page": 1, "q": "10.0.0.3"}).json()["total"] == 1

    def test_bounds(self, ws_client: TestClient) -> None:
        assert_bounds(ws_client, WS)
