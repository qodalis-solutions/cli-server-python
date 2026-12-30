"""The admin plugin's root redirect: ``address.redirectRoot`` of the ``console`` config provider (default from ``set_redirect_root``, a stored value wins)
sends ``GET`` and ``HEAD`` of exactly ``/`` to the Console; nothing else is touched; a change applies without a restart."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator

from fastapi.testclient import TestClient

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_admin import AdminBuildDeps, QdAdminBuilder

from .command_helpers import V1

SECTION = f"{V1}/config/console/address"


class Host:
    def __init__(self, client: TestClient, headers: dict[str, str]) -> None:
        self.client, self.headers = client, headers

    def set(self, value: Any) -> Any:
        return self.client.patch(SECTION, headers=self.headers, json={"changes": {"redirectRoot": value}})

    def get(self, path: str = "/", method: str = "GET"):
        return self.client.request(method, path, follow_redirects=False)


@contextmanager
def start(default: bool | None = None) -> Iterator[Host]:
    result = create_qd_server(QdServerOptions())
    builder = QdAdminBuilder().set_credentials("admin", "adminpass").set_jwt_secret("redirect-root-test")
    if default is not None:
        builder.set_redirect_root(default)
    admin = builder.build(AdminBuildDeps(registry=result.registry, event_socket_manager=result.event_socket_manager, builder=result.builder))
    result.mount_plugin(admin)
    try:
        with TestClient(result.app) as client:
            res = client.post(f"{V1}/auth/login", json={"username": "admin", "password": "adminpass"})
            assert res.status_code == 200, res.text
            yield Host(client, {"Authorization": f"Bearer {res.json()['token']}"})
    finally:
        admin.log_buffer.uninstall_handler()


def test_the_setting_is_one_boolean_in_the_address_section_off_by_default():
    with start() as h:
        sections = h.client.get(f"{V1}/config/console", headers=h.headers).json()["sections"]
        section = next(s for s in sections if s["id"] == "address")
        (entry,) = section["entries"]
        assert (entry["key"], entry["type"], entry["value"], entry["default"]) == ("redirectRoot", "boolean", False, False)
        assert entry["label"] == "Open the Console at the server's address"
        assert entry["description"] == "For a server that only serves the Console: its root address (/) redirects to the Console."


def test_off_the_plugin_does_not_handle_the_root_and_the_host_answers():
    with start() as h:
        assert h.get("/").status_code == 404


def test_on_the_root_redirects_to_the_console_with_or_without_a_query_string_for_get_and_head():
    with start(True) as h:
        for method in ("GET", "HEAD"):
            for path in ("/", "/?utm=1&x=%2F"):
                res = h.get(path, method)
                assert (res.status_code, res.headers["location"]) == (302, "/qd/admin/"), (method, path)


def test_other_paths_and_methods_are_not_touched_while_it_is_on():
    with start(True) as h:
        assert h.get("/elsewhere").status_code == 404
        assert h.get("/qd/admin/").status_code != 302 or h.get("/qd/admin/").headers["location"] != "/qd/admin/"  # the Console itself is not redirected to itself
        assert h.client.post("/", follow_redirects=False).status_code in (404, 405)
        assert h.client.get(f"{V1}/version").status_code == 200


def test_a_change_applies_at_run_time_without_a_restart():
    with start() as h:
        assert h.get("/").status_code == 404
        assert h.set(True).status_code == 200
        assert h.get("/").status_code == 302
        assert h.set(False).status_code == 200
        assert h.get("/").status_code == 404


def test_a_stored_setting_wins_over_the_builder_default():
    with start(True) as h:
        assert h.get("/").status_code == 302
        assert h.set(False).status_code == 200
        assert h.get("/").status_code == 404


async def test_behind_a_proxy_path_the_redirect_keeps_it():
    from qodalis_server_admin.root_redirect import RootRedirect

    sent: list[dict] = []

    async def send(message: dict) -> None:
        sent.append(message)

    async def never(scope, receive, send):  # the host: must not be reached
        raise AssertionError("the root is the plugin's while it is on")

    app = RootRedirect(never, lambda: True, "/qd/admin")
    await app({"type": "http", "method": "GET", "path": "/", "root_path": "/tools/"}, None, send)
    assert dict(sent[0]["headers"])[b"location"] == b"/tools/qd/admin/"


def test_an_owner_of_the_root_wins_over_the_redirect_whatever_the_order():
    result = create_qd_server(QdServerOptions())
    root = result.builder.plugin_services.get("server.root")
    assert root is not None and root.owners == [] and root.console_redirect is None
    builder = QdAdminBuilder().set_credentials("admin", "adminpass").set_jwt_secret("redirect-root-test").set_redirect_root(True)
    admin = builder.build(AdminBuildDeps(registry=result.registry, event_socket_manager=result.event_socket_manager, builder=result.builder))
    result.mount_plugin(admin)
    calls: list[str] = []

    async def owner(scope: Any) -> bool:
        calls.append(dict(scope["headers"]).get(b"host", b"").decode())
        return dict(scope["headers"]).get(b"host", b"").decode() == "owned.localhost"

    try:
        assert root.redirects_to_console() is True
        root.owners.append(owner)
        with TestClient(result.app) as client:
            assert client.get("/", follow_redirects=False).status_code == 302  # testserver: nobody owns it
            res = client.get("/", headers={"host": "owned.localhost"}, follow_redirects=False)
            assert res.status_code == 404  # the owner wins: the request goes on to the host (no site mounted here)
        assert "owned.localhost" in calls
    finally:
        admin.log_buffer.uninstall_handler()
