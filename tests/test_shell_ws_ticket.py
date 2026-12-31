"""WebSocket tickets for a shell in token mode (web-cli#275): ``POST /sessions/ws-ticket`` answered by the core
when the shell is protected by a static token and no users plugin is mounted."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from qodalis_server import QdServerOptions, QdShellOptions, create_qd_server
from qodalis_server_users import QdUsersBuilder

ROUTE = "/api/v1/qd/sessions/ws-ticket"
SHELL = "/ws/qd/shell"
SHELL_V1 = "/ws/v1/qd/shell"
SECRET = "s3cret-token"
BEARER = {"Authorization": f"Bearer {SECRET}"}


def _server(enable_shell: bool = True, **shell: Any):
    shell.setdefault("shell", "/bin/sh")
    return create_qd_server(QdServerOptions(enable_shell=enable_shell, shell=QdShellOptions(**shell)))


def _client(**kwargs: Any) -> tuple[TestClient, Any]:
    result = _server(**kwargs)
    return TestClient(result.app), result


def _ticket(client: TestClient) -> str:
    res = client.post(ROUTE, headers=BEARER, json={})
    assert res.status_code == 201, res.text
    return res.json()["ticket"]


def _ready(client: TestClient, url: str) -> None:
    with client.websocket_connect(url) as ws:
        assert json.loads(ws.receive_text())["type"] == "ready"


def _rejected(client: TestClient, url: str) -> WebSocketDisconnect:
    with client.websocket_connect(url) as ws:
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_text()
    return exc.value


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class TestRoute:
    def test_issues_a_ticket_for_the_right_bearer(self):
        client, _ = _client(token=SECRET)
        res = client.post(ROUTE, headers=BEARER, json={})
        assert res.status_code == 201
        body = res.json()
        assert re.fullmatch(r"[0-9a-f]{64}", body["ticket"])
        assert body["expiresIn"] == 30
        assert res.headers["cache-control"] == "no-store"

    def test_body_is_ignored(self):
        client, _ = _client(token=SECRET)
        assert client.post(ROUTE, headers=BEARER).status_code == 201

    def test_scheme_is_case_insensitive(self):
        client, _ = _client(token=SECRET)
        assert client.post(ROUTE, headers={"Authorization": f"bEaReR {SECRET}"}).status_code == 201

    def test_two_tickets_differ(self):
        client, _ = _client(token=SECRET)
        assert _ticket(client) != _ticket(client)

    @pytest.mark.parametrize("headers", [{}, {"Authorization": "Basic abc"}, {"Authorization": "Bearer "}])
    def test_missing_or_malformed_bearer_is_401(self, headers):
        client, _ = _client(token=SECRET)
        res = client.post(ROUTE, headers=headers)
        assert res.status_code == 401
        assert "error" in res.json()

    def test_wrong_token_is_403(self):
        client, _ = _client(token=SECRET)
        res = client.post(ROUTE, headers={"Authorization": "Bearer nope"})
        assert res.status_code == 403
        assert "error" in res.json()

    def test_query_parameter_is_not_read(self):
        client, _ = _client(token=SECRET)
        assert client.post(f"{ROUTE}?_header_Authorization=Bearer%20{SECRET}").status_code == 401

    def test_404_when_the_shell_is_disabled(self):
        client, _ = _client(enable_shell=False, token=SECRET)
        assert client.post(ROUTE, headers=BEARER).status_code == 404

    @pytest.mark.parametrize("shell", [{}, {"allow_anonymous": True}, {"authorize": lambda ws: True}])
    def test_404_without_a_token(self, shell):
        client, _ = _client(**shell)
        assert client.post(ROUTE, headers=BEARER).status_code == 404

    def test_cap_answers_503(self):
        client, result = _client(token=SECRET)
        result.shell_session_manager.tickets.max_tickets = 2
        _ticket(client)
        _ticket(client)
        res = client.post(ROUTE, headers=BEARER)
        assert res.status_code == 503
        assert "ticket" not in res.json()

    def test_cap_frees_up_after_expired_tickets_are_swept(self):
        client, result = _client(token=SECRET)
        clock = _Clock()
        store = result.shell_session_manager.tickets
        store.clock, store.max_tickets = clock, 1
        _ticket(client)
        assert client.post(ROUTE, headers=BEARER).status_code == 503
        clock.now += 31
        assert client.post(ROUTE, headers=BEARER).status_code == 201


class TestSocket:
    @pytest.mark.parametrize("path", [SHELL, SHELL_V1])
    def test_ticket_opens_the_shell(self, path):
        client, _ = _client(token=SECRET)
        _ready(client, f"{path}?ticket={_ticket(client)}")

    def test_ticket_is_single_use(self):
        client, _ = _client(token=SECRET)
        url = f"{SHELL}?ticket={_ticket(client)}"
        _ready(client, url)
        exc = _rejected(client, url)
        assert exc.code == 4401
        assert exc.reason == "login required"

    def test_unknown_ticket_is_refused(self):
        client, _ = _client(token=SECRET)
        exc = _rejected(client, f"{SHELL}?ticket={'0' * 64}")
        assert exc.code == 4401

    def test_ticket_decides_alone(self):
        """A bad ticket is refused even with a right header."""
        client, _ = _client(token=SECRET)
        with client.websocket_connect(f"{SHELL}?ticket=bad", headers=BEARER) as ws:
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_text()
        assert exc.value.code == 4401

    def test_expired_ticket_is_refused(self):
        client, result = _client(token=SECRET)
        clock = _Clock()
        result.shell_session_manager.tickets.clock = clock
        url = f"{SHELL}?ticket={_ticket(client)}"
        clock.now += 31
        assert _rejected(client, url).code == 4401

    def test_ticket_valid_just_before_expiry(self):
        client, result = _client(token=SECRET)
        clock = _Clock()
        result.shell_session_manager.tickets.clock = clock
        url = f"{SHELL}?ticket={_ticket(client)}"
        clock.now += 29
        _ready(client, url)

    def test_store_keeps_only_hashes(self):
        client, result = _client(token=SECRET)
        ticket = _ticket(client)
        assert ticket not in result.shell_session_manager.tickets._entries

    def test_header_and_query_token_still_open_the_shell(self):
        client, _ = _client(token=SECRET)
        with client.websocket_connect(SHELL, headers=BEARER) as ws:
            assert json.loads(ws.receive_text())["type"] == "ready"
        _ready(client, f"{SHELL}?_header_Authorization=Bearer%20{SECRET}")

    def test_no_credentials_still_4401_and_wrong_token_4403(self):
        client, _ = _client(token=SECRET)
        assert _rejected(client, SHELL).code == 4401
        with client.websocket_connect(SHELL, headers={"Authorization": "Bearer nope"}) as ws:
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_text()
        assert exc.value.code == 4403

    def test_ticket_does_not_bypass_authorize(self):
        client, _ = _client(token=SECRET, authorize=lambda ws: False)
        assert _rejected(client, f"{SHELL}?ticket={_ticket(client)}").code == 4403

    def test_ticket_is_ignored_in_other_modes(self):
        client, _ = _client(authorize=lambda ws: True)
        # custom mode: the stray parameter changes nothing
        _ready(client, f"{SHELL}?ticket=whatever")
        locked, _ = _client()
        assert _rejected(locked, f"{SHELL}?ticket=whatever").code == 4401


class TestUsersMode:
    def test_users_plugin_route_is_not_shadowed(self):
        result = _server(token=SECRET)
        result.mount_plugin(QdUsersBuilder().set_default_admin_password("rootpass1").set_rate_limit(1000).build())
        client = TestClient(result.app)
        client.__enter__()
        # the plugin answers: the shell token is no session
        res = client.post(ROUTE, headers=BEARER)
        assert res.status_code == 401
        login = client.post("/api/v1/qd/sessions", json={"username": "root", "password": "rootpass1"})
        assert login.status_code == 201, login.text
        res = client.post(ROUTE, headers={"Authorization": f"Bearer {login.json()['token']}"})
        assert res.status_code == 201
        assert result.shell_session_manager.tickets._entries == {}
        client.__exit__(None, None, None)
