"""Third review of the Docker plugin (shared with the Node and .NET servers): a principal needs docker:exec on the exec socket
also when the server is not protected, the compose log goes to a caller without a principal only with ``allowUnprotected``,
cross-site changes are refused under ``allowUnprotected``, the roots belong to the hosts of ``composeHosts``, follow-mode
events do not leak hidden containers created later, an exec on a stopped container answers on the socket, ``.`` and ``..``
are no names, and ``GET /operations`` lists every running operation."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Iterator

import pytest
from starlette.testclient import WebSocketDisconnect

from qodalis_cli_docker import DockerCaller, DockerService, DockerSettings
from qodalis_cli_docker.engine import DockerError

from .command_helpers import ROOT_PASS, add_users, login
from .docker_helpers import DOCKER, start_docker, until

EXEC = "/ws/v1/qcli/docker/exec"
CROSS = {"error": "cross-site requests are refused"}


@pytest.fixture()
def start() -> Iterator[Any]:
    started: list[Any] = []

    def make(**options: Any) -> Any:
        h = start_docker(**options)
        started.append(h)
        return h

    yield make
    for h in reversed(started):
        h.close()


def _users_without_protection(result: Any) -> Any:
    from qodalis_cli_users import CliUsersBuilder

    users = CliUsersBuilder().set_default_admin_password(ROOT_PASS).set_rate_limit(10_000).set_min_password_length(4).set_protect_server(False).build()
    result.mount_plugin(users)
    return users


def _drain(ws: Any) -> tuple[int, str]:
    while True:
        try:
            ws.receive_json()
        except WebSocketDisconnect as err:
            return err.code, err.reason or ""


# -- A: a principal needs docker:exec, protected server or not ----------------------------------------------------------


def test_a_principal_without_docker_exec_is_refused_4403_on_a_server_that_is_not_protected_and_one_with_it_is_supervised(start: Any) -> None:
    h = start(protect=_users_without_protection, testing={"exec_check_interval_seconds": 0.1})
    tokens = add_users(h.client, {"reader": ["commands:execute", "docker:read"], "exec": ["commands:execute", "docker:exec"]})

    def ticket(who: str) -> str:
        res = h.client.post("/api/v1/qcli/sessions/ws-ticket", headers={"Authorization": f"Bearer {tokens[who]}"})
        assert res.status_code == 201, res.text
        return res.json()["ticket"]

    with h.client.websocket_connect(f"{EXEC}?container=web&ticket={ticket('reader')}") as ws:
        assert _drain(ws) == (4403, "forbidden")
    with h.client.websocket_connect(f"{EXEC}?container=web&ticket={ticket('exec')}") as ws:
        assert ws.receive_json()["type"] == "ready"
        ws.receive_json()
        root = {"Authorization": f"Bearer {tokens['root']}"}
        assert h.client.put("/api/v1/qcli/groups/execs", headers=root, json={"permissions": ["commands:execute"]}).status_code == 200
        assert _drain(ws) == (4401, "permission removed")


# -- B: the compose log of a caller without a principal ------------------------------------------------------------------


def test_a_caller_without_a_principal_sees_the_compose_log_only_with_allow_unprotected(start: Any) -> None:
    h = start()
    service = h.plugin.service
    h.settings.allow_unprotected = True
    assert service.is_admin(DockerCaller()) is True
    assert service.is_admin(DockerCaller(signed_in=True)) is False
    assert service.is_admin(DockerCaller(signed_in=True, admin=True)) is True
    op = {"kind": "stack-up", "log": ["secret"], "message": "secret", "state": "done"}
    personalize = dict(h.plugin.event_personalizers)["docker:operation"]
    assert personalize(dict(op), lambda p: True, None)["log"] == ["secret"]
    h.settings.allow_unprotected = False
    assert service.is_admin(DockerCaller()) is False
    blanked = personalize(dict(op), lambda p: True, None)
    assert blanked["log"] == [] and "message" not in blanked
    assert personalize(dict(op), lambda p: True, object())["log"] == ["secret"]  # a principal with docker:admin
    assert personalize(dict(op), lambda p: False, object())["log"] == []


# -- C: cross-site requests under allowUnprotected -----------------------------------------------------------------------


def test_a_change_without_a_principal_that_carries_a_foreign_origin_is_refused_403_a_read_or_a_missing_origin_passes(start: Any) -> None:
    h = start()
    post = lambda origin=None, path="/containers/web/restart": h.client.post(f"{DOCKER}{path}", headers={"Origin": origin} if origin else {})  # noqa: E731
    assert post().status_code == 200  # an absent Origin passes
    for origin in ("https://evil.example", "http://testserver:9999", "null", "http://"):
        res = post(origin)
        assert (res.status_code, res.json()) == (403, CROSS), origin
    assert post("http://testserver").status_code == 200  # the request's own host
    assert h.client.get(f"{DOCKER}/containers", headers={"Origin": "https://evil.example"}).status_code == 200
    assert h.client.delete(f"{DOCKER}/admin/volumes/shop_cache", headers={"Origin": "https://evil.example"}).json() == CROSS
    for method in ("PUT", "DELETE"):
        assert h.client.request(method, f"{DOCKER}/admin/stacks/analytics/compose", headers={"Origin": "https://evil.example"}, json={"content": "x"}).json() == CROSS


def test_the_exec_socket_refuses_a_foreign_origin_with_4403_under_allow_unprotected(start: Any) -> None:
    h = start()
    with h.client.websocket_connect(f"{EXEC}?container=web", headers={"Origin": "https://evil.example"}) as ws:
        assert _drain(ws) == (4403, "cross-site requests are refused")
    assert h.engine.calls("POST", "/containers/") == []
    with h.client.websocket_connect(f"{EXEC}?container=web", headers={"Origin": "http://testserver"}) as ws:
        assert ws.receive_json()["type"] == "ready"


def test_a_signed_in_caller_is_not_subject_to_the_cross_site_rule_here(start: Any) -> None:
    # the users plugin's own origin guard handles signed-in callers; the plugin's rule is for callers without a principal
    h = start()
    service = h.plugin.service
    service.assert_same_site(DockerCaller(signed_in=True), "https://evil.example", "testserver")
    h.settings.allow_unprotected = False
    service.assert_same_site(DockerCaller(), "https://evil.example", "testserver")  # refused earlier by the sign-in rule


# -- D: the roots belong to the hosts of composeHosts -----------------------------------------------------------------------


def test_for_a_host_outside_compose_hosts_no_root_file_is_used_and_stacks_work_the_engine_way(start: Any) -> None:
    h = start()
    h.settings.hosts = {"other": {"endpoint": h.engine.endpoint}}
    local = h.client.get(f"{DOCKER}/stacks").json()["stacks"]
    assert next(s for s in local if s["name"] == "analytics")["state"] == "down"
    assert next(s for s in local if s["name"] == "shop")["composeFile"]
    other = h.client.get(f"{DOCKER}/stacks?host=other").json()["stacks"]
    assert not any(s["name"] == "analytics" for s in other)
    assert next(s for s in other if s["name"] == "shop")["composeFile"] is None
    detail = h.client.get(f"{DOCKER}/stacks/shop?host=other").json()
    assert [detail["stack"]["composeFile"], detail["composeFile"]] == [None, None]
    assert h.client.get(f"{DOCKER}/stacks/analytics?host=other").status_code == 404
    down = h.client.post(f"{DOCKER}/admin/stacks/shop/down?host=other", json={})
    assert down.status_code == 200 and len(down.json()["removedContainers"]) > 0
    assert [c for c in h.compose_calls() if "version" not in c.args] == []  # the CLI never ran
    assert h.client.post(f"{DOCKER}/admin/stacks/shop/down?host=other", json={"volumes": True}).json() == {"error": "volumes needs a compose file"}


# -- the rest of the batch --------------------------------------------------------------------------------------------------


def test_an_exec_on_a_stopped_or_paused_container_answers_on_the_socket_before_an_exec_is_created(start: Any) -> None:
    h = start()
    for container, text in (("worker", "container worker is not running"), ("cache", "container cache is paused, unpause it before exec")):
        with h.client.websocket_connect(f"{EXEC}?container={container}") as ws:
            assert ws.receive_json() == {"type": "error", "message": text}
    assert h.engine.calls("POST", "/containers/") == []


async def test_dot_and_dotdot_are_404_not_found_before_an_engine_path_is_built(start: Any) -> None:
    h = start()
    service = h.plugin.service
    admin = DockerCaller(admin=True)
    calls = (
        ("volume", lambda x: service.volume(None, x)),
        ("volume", lambda x: service.remove_volume(None, x, caller=admin)),
        ("network", lambda x: service.network(None, x)),
        ("network", lambda x: service.remove_network(None, x, caller=admin)),
        ("image", lambda x: service.remove_image(None, x, caller=admin)),
    )
    for kind, call in calls:
        for bad in (".", ".."):
            with pytest.raises(DockerError) as err:
                await call(bad)
            assert (err.value.status, err.value.message) == (404, f"no such {kind}: {bad}")
    assert h.engine.requests == []


def test_dot_and_dotdot_answer_404_on_the_rest_routes(start: Any) -> None:
    h = start()
    for kind, method, path in (
        ("volume", "get", "/volumes/%s"),
        ("volume", "delete", "/admin/volumes/%s"),
        ("network", "get", "/networks/%s"),
        ("network", "delete", "/admin/networks/%s"),
        ("image", "delete", "/admin/images/%s"),
    ):
        for bad in (".", ".."):
            res = getattr(h.client, method)(f"{DOCKER}{path % bad.replace('.', '%2E')}")
            assert (res.status_code, res.json()) == (404, {"error": f"no such {kind}: {bad}"})
    assert h.engine.requests == []


def test_get_operations_lists_every_running_operation_and_the_newest_finished_ones_up_to_fifty(start: Any) -> None:
    h = start()
    service = h.plugin.service

    async def go() -> None:
        gate = asyncio.Event()

        async def hold(update: Any) -> None:
            await gate.wait()

        async def quick(update: Any) -> None:
            return None

        running = [await service._start_operation("pull", f"held {i}", "local", None, hold) for i in range(3)]
        for i in range(70):
            op = await service._start_operation("pull", f"quick {i}", "local", None, quick)
            await service.wait_operation(op["id"])
        listed = service.operations(DockerCaller(admin=True))["operations"]
        assert len(listed) == 50
        assert [o["id"] for o in listed if o["state"] == "running"] == [r["id"] for r in reversed(running)]
        finished = [o for o in listed if o["state"] != "running"]
        assert [o["title"] for o in finished[:2]] == ["quick 69", "quick 68"] and len(finished) == 47
        gate.set()

    asyncio.run(go())


async def test_follow_mode_hides_the_events_that_name_a_container_created_hidden_after_the_follow_started() -> None:
    created = {"id": "f" * 64, "Type": "container", "Action": "create", "Actor": {"ID": "f" * 64, "Attributes": {"name": "internal-new"}}, "time": 1}
    leak = {"Type": "network", "Action": "connect", "Actor": {"ID": "n1", "Attributes": {"container": "f" * 64, "name": "bridge"}}, "time": 2}
    shown = {"Type": "network", "Action": "connect", "Actor": {"ID": "n1", "Attributes": {"container": "a" * 64, "name": "bridge"}}, "time": 3}

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        if head.startswith("GET /containers/json"):
            body = b"[]"
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % len(body) + body)
        else:
            writer.write(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n")
            for event in (created, leak, shown):
                line = (json.dumps(event) + "\n").encode()
                writer.write(b"%x\r\n" % len(line) + line + b"\r\n")
                await writer.drain()
                await asyncio.sleep(0.05)
            writer.write(b"0\r\n\r\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    settings = DockerSettings(endpoint=f"tcp://127.0.0.1:{port}", hide=["internal-*"], allow_unprotected=True)
    service = DockerService(lambda: settings)
    got: list[dict[str, Any]] = []
    try:
        await service.follow_events(None, 60, lambda events: got.extend(events))
    finally:
        server.close()
        await server.wait_closed()
    assert [(e["type"], e["attributes"].get("container")) for e in got] == [("network", "a" * 64)]
