"""Sockets (contract 3A.4): origin, limits, bounded queues, live permissions, protocol v2."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDenialResponse
from starlette.websockets import WebSocketDisconnect

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.events import EVENTS_CATALOG_SERVICE
from qodalis_cli_server_abstractions import CliEventDeclaration, event_fields
from qodalis_cli_users import CliUsersBuilder

from .command_helpers import run_command

V1 = "/api/v1/qcli"


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def declare(cli: Any, type_: str, audience: Any, *fields: str, publishable: bool = False) -> None:
    cli.builder.plugin_services.get(EVENTS_CATALOG_SERVICE).add(
        "test", [CliEventDeclaration(type_, type_, "Test", audience=audience, publishable=publishable, schema=event_fields(*fields))],
    )


def publish(client: TestClient, cli: Any, type_: str, data: dict | None = None) -> None:
    client.portal.call(cli.event_bus.publish, type_, data or {})


def refused(client: TestClient, path: str, headers: dict | None = None) -> int:
    """The HTTP status a socket upgrade is refused with (0 when it was accepted)."""
    try:
        with client.websocket_connect(path, headers=headers or {}):
            return 0
    except WebSocketDenialResponse as err:
        return err.status_code
    except WebSocketDisconnect as err:
        return err.code


def next_event(ws: Any) -> dict:
    return json.loads(ws.receive_text())


class TestProtocolV2WithoutSignIn:
    def make(self, **options: Any):
        cli = create_cli_server(CliServerOptions(instance_id="inst-1", **options))
        declare(cli, "demo:one", "authenticated", "n")
        declare(cli, "other:two", "authenticated", "n")
        declare(cli, "demo:marker", "authenticated")
        return cli

    def test_hello_nothing_until_subscribe_then_events_carry_the_matching_subscription_ids(self):
        cli = self.make()
        with TestClient(cli.app) as client, client.websocket_connect("/ws/v2/qcli/events") as ws:
            assert next_event(ws) == {"op": "hello", "v": 2, "instanceId": "inst-1", "limits": {"subscriptions": 32, "patterns": 16}}
            # nothing arrives before a subscribe
            publish(client, cli, "demo:one", {"n": "1", "secret": "x"})
            ws.send_text(json.dumps({"op": "subscribe", "id": "a", "patterns": ["demo:*"]}))
            ws.send_text(json.dumps({"op": "subscribe", "id": "b", "patterns": ["demo:one", "nothing:here"]}))
            assert next_event(ws)["op"] == "subscribed" and next_event(ws)["op"] == "subscribed"
            publish(client, cli, "demo:one", {"n": "2", "secret": "x"})
            publish(client, cli, "other:two", {"n": "3"})
            publish(client, cli, "demo:marker")
            frame = next_event(ws)
            assert frame["op"] == "event" and sorted(frame["subs"]) == ["a", "b"]
            assert frame["event"]["type"] == "demo:one" and frame["event"]["source"] == "core"
            assert frame["event"]["data"] == {"n": "2"} and frame["event"]["id"] and frame["event"]["time"]
            assert next_event(ws)["event"]["type"] == "demo:marker"
            ws.send_text(json.dumps({"op": "unsubscribe", "id": "a"}))
            assert next_event(ws) == {"op": "unsubscribed", "id": "a"}
            publish(client, cli, "demo:one", {"n": "4"})
            assert next_event(ws)["subs"] == ["b"]
            ws.send_text(json.dumps({"op": "ping"}))
            assert next_event(ws) == {"op": "pong"}

    def test_errors_and_the_inbound_rate_limit_then_v1_stays_flat(self):
        cli = self.make()
        with TestClient(cli.app) as client:
            with client.websocket_connect("/ws/v2/qcli/events") as ws:
                next_event(ws)
                ws.send_text("not json")
                ws.send_text(json.dumps({"op": "subscribe", "id": "x", "patterns": ["bad pattern!"]}))
                ws.send_text(json.dumps({"op": "subscribe", "id": "x", "patterns": []}))
                ws.send_text(json.dumps({"op": "dance"}))
                codes = [next_event(ws)["code"] for _ in range(4)]
                assert codes == ["bad_frame", "bad_pattern", "bad_pattern", "bad_frame"]
                for i in range(20):
                    ws.send_text(json.dumps({"op": "subscribe", "id": f"s{i}", "patterns": ["demo:*"]}))
                # 4 frames above + 20 = 24 in 10 s: the socket is closed 4408 after the 20th
                with pytest.raises(WebSocketDisconnect) as closed:
                    while True:
                        ws.receive_text()
                assert closed.value.code == 4408
            with client.websocket_connect("/ws/v1/qcli/events") as v1:
                assert next_event(v1) == {"type": "connected"}
                publish(client, cli, "demo:one", {"n": "9", "secret": "x"})
                message = next_event(v1)
                assert message["type"] == "demo:one" and message["n"] == "9" and "secret" not in message and set(message) == {"type", "timestamp", "n"}

    def test_a_frame_over_8_kb_closes_the_socket(self):
        cli = self.make()
        with TestClient(cli.app) as client, client.websocket_connect("/ws/v2/qcli/events") as ws:
            next_event(ws)
            ws.send_text("x" * 9000)
            with pytest.raises(WebSocketDisconnect) as closed:
                while True:
                    ws.receive_text()
            assert closed.value.code == 1009


class TestOriginAndLimits:
    def test_a_foreign_origin_is_refused_with_403_without_sign_in_too(self):
        cli = create_cli_server()
        with TestClient(cli.app) as client:
            assert refused(client, "/ws/v1/qcli/events", {"origin": "https://evil.example"}) == 403
            assert refused(client, "/ws/v2/qcli/events", {"origin": "https://evil.example"}) == 403
            assert refused(client, "/ws/v1/qcli/events", {"origin": "http://testserver"}) == 0
            assert refused(client, "/ws/v1/qcli/events") == 0

    def test_a_listed_origin_passes(self):
        cli = create_cli_server(CliServerOptions(allowed_origins=["https://app.example"]))
        with TestClient(cli.app) as client:
            assert refused(client, "/ws/v1/qcli/events", {"origin": "https://app.example"}) == 0
            assert refused(client, "/ws/v1/qcli/events", {"origin": "https://evil.example"}) == 403

    def test_the_total_limit_answers_429(self):
        cli = create_cli_server(CliServerOptions(sockets={"total": 2}))
        with TestClient(cli.app) as client, client.websocket_connect("/ws/v1/qcli/events") as a, client.websocket_connect("/ws/v2/qcli/events") as b:
            next_event(a)
            next_event(b)
            assert refused(client, "/ws/v1/qcli/events") == 429

    def test_a_socket_that_is_full_drops_counts_and_is_told_when_it_drains_and_order_is_kept(self):
        class SlowSocket:
            class _State:
                name = "CONNECTED"

            client = None
            client_state = _State()

            def __init__(self) -> None:
                self.sent: list[dict] = []
                self.release = asyncio.Event()
                self._closed = asyncio.Event()

            async def send_text(self, text: str) -> None:
                await self.release.wait()
                self.sent.append(json.loads(text))

            async def receive_text(self) -> str:
                await self._closed.wait()
                raise RuntimeError("closed")

            async def close(self, *args: Any, **kwargs: Any) -> None:
                self._closed.set()

        async def run() -> None:
            cli = create_cli_server(CliServerOptions(sockets={"queueEvents": 5}))
            declare(cli, "demo:burst", "authenticated", "n")
            manager = cli.event_socket_manager
            socket = SlowSocket()
            task = asyncio.ensure_future(manager.handle_connection(socket, None, v2=True))
            await asyncio.sleep(0)
            manager._by_socket[socket].protocol.handle(json.dumps({"op": "subscribe", "id": "a", "patterns": ["demo:burst"]}))
            for i in range(200):
                await cli.event_bus.publish("demo:burst", {"n": str(i)})
            # the socket is stalled: the queue held 5 frames, the rest were dropped and counted, and nothing was awaited
            assert manager.get_connections()[0]["dropped"] > 0
            socket.release.set()
            for _ in range(50):
                await asyncio.sleep(0.01)
                if any(m.get("op") == "lagged" for m in socket.sent):
                    break
            got = [int(m["event"]["data"]["n"]) for m in socket.sent if m.get("op") == "event"]
            lagged = next(m for m in socket.sent if m.get("op") == "lagged")
            assert len(got) < 200 and len(got) + lagged["dropped"] == 200
            assert got == sorted(got)
            await socket.close()
            await task

        asyncio.run(run())


@pytest.fixture()
def protected():
    cli = create_cli_server()
    users = CliUsersBuilder().set_default_admin_password("rootpass1").set_rate_limit(10_000).build()
    cli.mount_plugin(users)
    declare(cli, "demo:secret", {"permission": "jobs:read"}, "n")
    with TestClient(cli.app) as client:
        yield cli, client


def login(client: TestClient, name: str, password: str) -> str:
    res = client.post(f"{V1}/sessions", json={"username": name, "password": password})
    assert res.status_code == 201, res.text
    return res.json()["token"]


def ticket(client: TestClient, token: str) -> str:
    res = client.post(f"{V1}/sessions/ws-ticket", headers=bearer(token))
    assert res.status_code == 201, res.text
    return res.json()["ticket"]


class TestSignInAndLivePermissions:
    def test_a_server_with_an_auth_provider_refuses_a_socket_without_a_ticket_and_permissions_follow_a_group_change_at_once(self, protected):
        cli, client = protected
        root = login(client, "root", "rootpass1")
        assert client.post(f"{V1}/groups", headers=bearer(root), json={"name": "readers", "permissions": ["jobs:read"]}).status_code == 201
        assert client.post(f"{V1}/users", headers=bearer(root), json={
            "name": "reader", "email": "r@x.io", "password": "readerpass", "groups": ["users", "readers"],
        }).status_code == 201
        reader = login(client, "reader", "readerpass")
        # no ticket: the socket is accepted and closed with 4401, a code a browser can read
        with client.websocket_connect("/ws/v2/qcli/events") as nope, pytest.raises(WebSocketDisconnect) as closed:
            nope.receive_text()
        assert closed.value.code == 4401
        with client.websocket_connect(f"/ws/v2/qcli/events?ticket={ticket(client, reader)}") as ws:
            next_event(ws)
            ws.send_text(json.dumps({"op": "subscribe", "id": "a", "patterns": ["demo:*"]}))
            assert next_event(ws)["op"] == "subscribed"
            publish(client, cli, "demo:secret", {"n": "1"})
            assert next_event(ws)["event"]["data"] == {"n": "1"}
            # the group loses the permission: the next event is not for this socket (the change resolves the principal again at once)
            assert client.put(f"{V1}/groups/readers", headers=bearer(root), json={"permissions": []}).status_code == 200
            publish(client, cli, "demo:secret", {"n": "2"})
            declare(cli, "demo:after", "authenticated", "n")
            publish(client, cli, "demo:after", {"n": "3"})
            frame = next_event(ws)
            assert frame["event"]["type"] == "demo:after"

    def test_a_user_who_is_disabled_loses_the_socket_with_4401(self, protected):
        cli, client = protected
        root = login(client, "root", "rootpass1")
        assert client.post(f"{V1}/users", headers=bearer(root), json={"name": "ann", "email": "a@x.io", "password": "annpass123", "groups": ["users"]}).status_code == 201
        ann = login(client, "ann", "annpass123")
        with client.websocket_connect(f"/ws/v1/qcli/events?ticket={ticket(client, ann)}") as ws:
            next_event(ws)
            assert client.put(f"{V1}/users/ann", headers=bearer(root), json={"disabled": True}).status_code == 200
            deadline = time.time() + 5
            with pytest.raises(WebSocketDisconnect) as closed:
                while time.time() < deadline:
                    ws.receive_text()
            assert closed.value.code == 4401

    @pytest.mark.parametrize("how", ["the HTTP route", "the events publish command"])
    def test_an_authenticated_type_reaches_every_signed_in_user(self, protected, how):
        cli, client = protected
        declare(cli, "demo:ping", "authenticated", "note", publishable=True)
        root = login(client, "root", "rootpass1")
        assert client.post(f"{V1}/groups", headers=bearer(root), json={"name": "watchers", "permissions": ["admin:access", "events:read"]}).status_code == 201
        assert client.post(f"{V1}/users", headers=bearer(root), json={"name": "ann", "email": "a@x.io", "password": "annpass123", "groups": ["users", "watchers"]}).status_code == 201
        ann = login(client, "ann", "annpass123")
        with client.websocket_connect(f"/ws/v2/qcli/events?ticket={ticket(client, ann)}") as v2, client.websocket_connect(f"/ws/qcli/events?ticket={ticket(client, ann)}") as v1:
            next_event(v2)
            next_event(v1)
            v2.send_text(json.dumps({"op": "subscribe", "id": "all", "patterns": ["*"]}))
            assert next_event(v2)["op"] == "subscribed"
            if how == "the HTTP route":
                assert client.post(f"{V1}/events/publish", headers=bearer(root), json={"type": "demo:ping", "data": {"note": "http"}}).status_code == 201
            else:
                assert run_command(client, cli, "events publish demo:ping --data '{\"note\": \"http\"}'", root).exit_code == 0
            frame = next_event(v2)
            while frame.get("event", {}).get("type") != "demo:ping":
                frame = next_event(v2)
            assert frame["event"]["data"] == {"note": "http"}
            flat = next_event(v1)
            while flat["type"] != "demo:ping":
                flat = next_event(v1)
            history = client.get(f"{V1}/events/history?type=demo:ping", headers=bearer(ann))
            assert history.status_code == 200
            assert [e["data"] for e in history.json()["items"]] == [{"note": "http"}]


def test_capabilities_list_the_events_protocols():
    cli = create_cli_server()
    with TestClient(cli.app) as client:
        assert client.get(f"{V1}/capabilities").json()["sockets"] == {"events": [1, 2]}


class TestAPrincipalThatIsGoneOnAnotherCopy:
    """The store changed on another copy (a write straight on it is what that looks like: no local event) and only the users event arrives on the bus."""

    @staticmethod
    def rig():
        from qodalis_cli_users import InMemoryApiTokenStore, InMemoryUserStore

        cli = create_cli_server()
        raw_users, raw_tokens = InMemoryUserStore(), InMemoryApiTokenStore()
        cli.mount_plugin(CliUsersBuilder().set_user_store(raw_users).set_api_token_store(raw_tokens).set_default_admin_password("rootpass1").set_rate_limit(10_000).build())
        return cli, raw_users, raw_tokens

    def test_the_store_changed_the_users_event_arrives_and_the_socket_closes_with_4401(self):
        cli, raw_users, _ = self.rig()
        with TestClient(cli.app) as client:
            root = login(client, "root", "rootpass1")
            created = client.post(f"{V1}/users", headers=bearer(root), json={"name": "reader", "email": "r@x.io", "password": "readerpass", "groups": ["users"]})
            assert created.status_code == 201
            reader = login(client, "reader", "readerpass")
            with client.websocket_connect(f"/ws/v2/qcli/events?ticket={ticket(client, reader)}") as ws:
                next_event(ws)
                client.portal.call(lambda: raw_users.update_user(created.json()["id"], disabled=True))
                client.portal.call(lambda: cli.event_bus.publish("user:updated", {"userId": created.json()["id"], "username": "reader"}))
                deadline = time.time() + 5
                with pytest.raises(WebSocketDisconnect) as closed:
                    while time.time() < deadline:
                        ws.receive_text()
                assert closed.value.code == 4401

    def test_an_api_token_socket_closes_with_4401_when_the_token_was_revoked_on_another_copy(self):
        cli, _, raw_tokens = self.rig()
        with TestClient(cli.app) as client:
            root = login(client, "root", "rootpass1")
            created = client.post(f"{V1}/tokens", headers=bearer(root), json={"name": "ci"})
            assert created.status_code == 201
            body = created.json()
            with client.websocket_connect(f"/ws/v2/qcli/events?ticket={ticket(client, body['token'])}") as ws:
                next_event(ws)
                client.portal.call(lambda: raw_tokens.delete_token(body["apiToken"]["id"]))
                client.portal.call(lambda: cli.event_bus.publish("token:revoked", {"userId": body["apiToken"].get("userId", ""), "tokenId": body["apiToken"]["id"]}))
                deadline = time.time() + 5
                with pytest.raises(WebSocketDisconnect) as closed:
                    while time.time() < deadline:
                        ws.receive_text()
                assert closed.value.code == 4401
