"""``server_access_permission`` of the users plugin: a permission to use the server at all."""

from __future__ import annotations

import pytest
from fastapi import APIRouter, Depends, Request
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_admin import AdminBuildDeps, CliAdminBuilder
from qodalis_cli_jobs import CliJobsBuilder
from qodalis_cli_users import CliUsersBuilder, ExternalAuthResult, User
from qodalis_cli_users._http import get_scope_auth

from .demo_processors import CliEchoCommandProcessor

BASE = "/api/v1/qcli"
ROOT_PASS = "rootpass1"
ACCESS = "server:use"
DENIED = {"error": "forbidden: this account cannot use this server", "code": "server_access"}


def h(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


class Srv:
    def __init__(self, c: TestClient, result, users) -> None:
        self.c, self.result, self.users = c, result, users

    def login(self, name: str, password: str = "pass1234") -> str:
        res = self.c.post(BASE + "/sessions", json={"username": name, "password": password})
        assert res.status_code == 201, res.text
        return res.json()["token"]

    @property
    def root(self) -> str:
        return self.login("root", ROOT_PASS)

    def user(self, name: str, perms: list[str] | None = None, **extra) -> str:
        admin = self.root
        groups: list[str] = []
        if perms is not None:
            res = self.c.post(BASE + "/groups", headers=h(admin), json={"name": f"{name}-g", "permissions": perms})
            assert res.status_code == 201, res.text
            groups.append(f"{name}-g")
        res = self.c.post(BASE + "/users", headers=h(admin), json={
            "name": name, "email": f"{name}@example.com", "password": "pass1234", "groups": groups, **extra,
        })
        assert res.status_code == 201, res.text
        return self.login(name)


def build(permission: str | None = ACCESS):
    result = create_cli_server(CliServerOptions(
        mcp=True, configure=lambda b: b.add_processor(CliEchoCommandProcessor()),
    ))
    result.mount_plugin(CliJobsBuilder().build())
    builder = CliUsersBuilder().set_default_admin_password(ROOT_PASS).set_rate_limit(1000)
    if permission is not None:
        builder.set_server_access_permission(permission)
    users = builder.build()
    result.mount_plugin(users)
    admin = CliAdminBuilder().set_users_plugin(users).build(AdminBuildDeps(
        registry=result.registry, event_socket_manager=result.event_socket_manager, builder=result.builder,
    ))
    result.mount_plugin(admin)
    # A plugin route of the host that is self-service, and one that is not
    extra = APIRouter()

    @extra.get("/api/v1/qcli/hostplugin/mine")
    async def mine():
        return {"ok": True}

    @extra.get("/api/v1/qcli/hostplugin/other")
    async def other():
        return {"ok": True}

    @extra.get("/api/v1/qcli/hostplugin/public")
    async def public(request: Request):
        ctx = get_scope_auth(request.scope)
        return {"user": ctx.user.name if ctx is not None else None}

    @extra.get("/api/hostapp/ping")
    async def ping(ctx=Depends(users.require_auth)):
        return {"ok": True}

    result.builder.add_permissions([{"name": "rates:read", "description": "Read rates", "group": "Rates"}], surface="host")
    result.app.include_router(extra)
    result.public_cli_routes.append("/api/v1/qcli/hostplugin/public")
    result.add_cli_route_prefix("/api/v1/qcli/hostplugin")
    result.add_self_service_route("GET", "/api/v1/qcli/hostplugin/mine")
    return result, users, admin


@pytest.fixture()
def srv():
    result, users, admin = build()
    try:
        with TestClient(result.app) as c:
            yield Srv(c, result, users)
    finally:
        admin.log_buffer.uninstall_handler()


@pytest.fixture()
def unset():
    result, users, admin = build(None)
    try:
        with TestClient(result.app) as c:
            yield Srv(c, result, users)
    finally:
        admin.log_buffer.uninstall_handler()


PROTECTED = [
    ("GET", "/commands"), ("GET", "/version"), ("GET", "/capabilities"), ("GET", "/permissions"),
    ("GET", "/groups"), ("GET", "/jobs"), ("GET", "/users"), ("GET", "/sessions/current"),
    ("POST", "/sessions/ws-ticket"), ("GET", "/config"),
]


class TestOptionSet:
    @pytest.mark.parametrize("method,path", PROTECTED)
    def test_refused_without_the_permission(self, srv: Srv, method, path):
        token = srv.user("pub", ["other:thing"])
        res = srv.c.request(method, BASE + path, headers=h(token))
        if path in ("/version", "/capabilities"):
            # public routes (no sign-in) are not affected
            assert res.status_code == 200
            return
        assert res.status_code == 403 and res.json() == DENIED, (path, res.text)

    def test_execute_mcp_and_host_route_refused(self, srv: Srv):
        token = srv.user("pub", ["commands:execute"])
        res = srv.c.post(BASE + "/execute", headers=h(token), json={"command": "echo", "value": "hi"})
        assert res.status_code == 403 and res.json() == DENIED
        res = srv.c.post("/api/qcli/mcp", headers=h(token), json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert res.status_code == 403 and res.json() == DENIED
        res = srv.c.get(BASE + "/hostplugin/other", headers=h(token))
        assert res.status_code == 403 and res.json() == DENIED

    def test_anonymous_is_still_401(self, srv: Srv):
        assert srv.c.get(BASE + "/commands").status_code == 401

    def test_sockets_of_an_account_that_lost_access(self, srv: Srv):
        token = srv.user("pub", [ACCESS, "shell:execute", "logs:read"])
        tickets = {name: srv.c.post(BASE + "/sessions/ws-ticket", headers=h(token)).json()["ticket"]
                   for name in ("events", "logs", "shell")}
        srv.users.auth_service.options.server_access_permission = "never:held"
        # events and logs: the upgrade is refused; the others close 4403 with the reason
        for name in ("events", "logs"):
            with pytest.raises(WebSocketDisconnect) as exc:
                with srv.c.websocket_connect(f"/ws/qcli/{name}?ticket={tickets[name]}") as ws:
                    ws.receive_text()
            assert exc.value.code == 4403
        with srv.c.websocket_connect(f"/ws/qcli/shell?ticket={tickets['shell']}") as ws:
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_text()
        assert exc.value.code == 4403 and exc.value.reason == DENIED["error"]

    def test_a_ticket_cannot_be_issued_without_access(self, srv: Srv):
        token = srv.user("pub", ["other:thing"])
        res = srv.c.post(BASE + "/sessions/ws-ticket", headers=h(token))
        assert res.status_code == 403 and res.json() == DENIED

    def test_open_events_and_logs_sockets_close_when_the_account_loses_access(self, srv: Srv):
        token = srv.user("pub", [ACCESS, "logs:read"])
        root = h(srv.root)
        for name in ("events", "logs"):
            ticket = srv.c.post(BASE + "/sessions/ws-ticket", headers=h(token)).json()["ticket"]
            with srv.c.websocket_connect(f"/ws/qcli/{name}?ticket={ticket}") as ws:
                assert ws.receive_text()
                res = srv.c.put(BASE + "/groups/pub-g", headers=root, json={"permissions": ["logs:read"]})
                assert res.status_code == 200, res.text
                with pytest.raises(WebSocketDisconnect) as exc:
                    while True:
                        ws.receive_text()
                assert exc.value.code == 4401 and exc.value.reason == "permission removed"
            res = srv.c.put(BASE + "/groups/pub-g", headers=root, json={"permissions": [ACCESS, "logs:read"]})
            assert res.status_code == 200, res.text

    def test_self_service_routes_work(self, srv: Srv):
        token = srv.user("pub", ["other:thing"])
        me = srv.c.get(BASE + "/auth/me", headers=h(token))
        assert me.status_code == 200, me.text
        assert me.json()["serverAccess"] is False and me.json()["username"] == "pub"
        # own API tokens
        res = srv.c.post(BASE + "/tokens", headers=h(token), json={"name": "mine", "expiresInDays": 1})
        assert res.status_code == 201, res.text
        assert srv.c.get(BASE + "/tokens", headers=h(token)).status_code == 200
        assert srv.c.delete(BASE + f"/tokens/{res.json()['apiToken']['id']}", headers=h(token)).status_code == 204
        # own password
        users = srv.c.get(BASE + "/users", headers=h(srv.root)).json()
        mine = next(u for u in users if u["name"] == "pub")
        res = srv.c.put(BASE + f"/users/{mine['id']}/password", headers=h(token),
                        json={"password": "newpass123", "currentPassword": "pass1234"})
        assert res.status_code == 204, res.text
        # somebody else's password is not self-service
        root_id = next(u for u in users if u["name"] == "root")["id"]
        res = srv.c.put(BASE + f"/users/{root_id}/password", headers=h(token), json={"password": "x" * 12})
        assert res.status_code == 403 and res.json() == DENIED
        # sign out
        assert srv.c.delete(BASE + "/sessions/current", headers=h(token)).status_code == 204

    def test_self_service_means_the_callers_own_things(self, srv: Srv):
        # holds the permissions to manage others, but not the server access
        token = srv.user("mgr", ["users:update", "users:read", "tokens:read", "tokens:revoke"])
        root = h(srv.root)
        users = {u["name"]: u for u in srv.c.get(BASE + "/users", headers=root).json()}
        res = srv.c.put(BASE + f"/users/{users['root']['id']}/password", headers=h(token), json={"password": "x" * 12})
        assert res.status_code == 403 and res.json() == DENIED
        # the name of another account, and the caller's own name
        res = srv.c.put(BASE + "/users/root/password", headers=h(token), json={"password": "x" * 12})
        assert res.status_code == 403 and res.json() == DENIED
        res = srv.c.put(BASE + "/users/mgr/password", headers=h(token),
                        json={"password": "newpass123", "currentPassword": "pass1234"})
        assert res.status_code == 204, res.text
        # tokens: own only
        mine = srv.c.post(BASE + "/tokens", headers=h(srv.login("mgr", "newpass123")), json={"name": "m"})
        assert mine.status_code == 201, mine.text
        theirs = srv.c.post(BASE + "/tokens", headers=root, json={"name": "t"}).json()["apiToken"]["id"]
        token = srv.login("mgr", "newpass123")
        res = srv.c.get(BASE + "/tokens?all=true", headers=h(token))
        assert res.status_code == 403 and res.json() == DENIED
        assert srv.c.get(BASE + "/tokens", headers=h(token)).status_code == 200
        res = srv.c.delete(BASE + f"/tokens/{theirs}", headers=h(token))
        assert res.status_code == 403 and res.json() == DENIED
        assert srv.c.delete(BASE + f"/tokens/{mine.json()['apiToken']['id']}", headers=h(token)).status_code == 204

    def test_public_prefix_treats_a_caller_without_access_as_anonymous(self, srv: Srv):
        pub = srv.user("pub", ["other:thing"])
        member = srv.user("member", [ACCESS])
        assert srv.c.get(BASE + "/hostplugin/public").json() == {"user": None}
        assert srv.c.get(BASE + "/hostplugin/public", headers=h(pub)).json() == {"user": None}
        assert srv.c.get(BASE + "/hostplugin/public", headers=h(member)).json() == {"user": "member"}

    def test_host_tokens_are_never_subject_to_the_rule(self, srv: Srv):
        pub = srv.user("pub", ["rates:read"])
        from qodalis_cli_users.services.api_token_manager import ApiTokenCreateOptions

        owner = next(u for u in srv.c.get(BASE + "/users", headers=h(srv.root)).json() if u["name"] == "pub")
        created = srv.c.portal.call(srv.users.api_tokens.create, owner["id"], ApiTokenCreateOptions(
            name="rates", audience="host", permissions=["rates:read"],
        ))
        host = created.token
        assert srv.c.get("/api/hostapp/ping", headers=h(host)).status_code == 200
        # a session of the same account is a host route's business, not the CLI gate's: it is refused like any route under it
        res = srv.c.get("/api/hostapp/ping", headers=h(pub))
        assert res.status_code == 403 and res.json() == DENIED

    def test_admin_group_members_always_have_access(self, srv: Srv):
        from types import SimpleNamespace

        access = srv.users.auth_service.server_access
        srv.users.auth_service.options.server_access_permission = "nobody:holds"
        member = SimpleNamespace(groups=["Admin"], can=lambda p: False, is_host_token=False)
        assert access.has_access(member)
        assert not access.has_access(SimpleNamespace(groups=["users"], can=lambda p: False, is_host_token=False))
        assert access.has_user_access(SimpleNamespace(groups=["ADMIN"]), [])
        assert not access.has_user_access(SimpleNamespace(groups=[]), ["a:b"])

    def test_the_setting_refuses_a_value_the_caller_does_not_hold(self, srv: Srv):
        token = srv.user("cfg", [ACCESS, "admin:access", "config:read", "config:write"])
        res = srv.c.patch(BASE + "/config/users/serverAccess", headers=h(token),
                          json={"changes": {"serverAccessPermission": "zzz:top"}})
        assert res.status_code == 400, res.text
        assert res.json()["errors"] == {"serverAccessPermission": "you do not hold this permission yourself"}
        assert srv.users.auth_service.options.server_access_permission == ACCESS
        # a permission they hold, and an empty value, are accepted
        res = srv.c.patch(BASE + "/config/users/serverAccess", headers=h(token),
                          json={"changes": {"serverAccessPermission": "config:read"}})
        assert res.status_code == 200, res.text
        res = srv.c.patch(BASE + "/config/users/serverAccess", headers=h(token),
                          json={"changes": {"serverAccessPermission": ""}})
        assert res.status_code == 200, res.text

    def test_head_auth_me_and_the_setting_section(self, srv: Srv):
        token = srv.user("pub", ["other:thing"])
        res = srv.c.head(BASE + "/auth/me", headers=h(token))
        assert res.status_code == 200 and res.content == b""
        cfg = srv.c.get(BASE + "/config/users", headers=h(srv.root)).json()
        section = next(x for x in cfg["sections"] if x["id"] == "serverAccess")
        entry = section["entries"][0]
        assert (entry["key"], entry["type"], entry["mutable"], entry["requiresRestart"]) == (
            "serverAccessPermission", "string", True, False)
        access = next(x for x in cfg["sections"] if x["id"] == "access")
        assert all(not e["mutable"] for e in access["entries"])

    def test_the_console_is_framed_by_itself_only(self, srv: Srv):
        res = srv.c.get("/qcli/admin/anything")
        assert res.headers["content-security-policy"] == "frame-ancestors 'self'"
        assert res.headers["x-frame-options"] == "SAMEORIGIN"
        assert "content-security-policy" not in srv.c.get(BASE + "/version").headers

    def test_registered_self_service_route_still_needs_sign_in(self, srv: Srv):
        token = srv.user("pub", ["other:thing"])
        assert srv.c.get(BASE + "/hostplugin/mine", headers=h(token)).status_code == 200
        assert srv.c.get(BASE + "/hostplugin/mine").status_code == 401

    def test_plugin_registration_call(self, srv: Srv):
        srv.users.add_self_service_route("GET", "/api/v1/qcli/hostplugin/other")
        token = srv.user("pub", ["other:thing"])
        assert srv.c.get(BASE + "/hostplugin/other", headers=h(token)).status_code == 200
        with pytest.raises(ValueError):
            srv.users.add_self_service_route("GETT", "/api/v1/qcli/x")
        with pytest.raises(ValueError):
            srv.result.add_self_service_route("GET", "no-slash")

    def test_registration_is_normalised_and_prefixes_cover_the_path_itself(self, srv: Srv):
        srv.result.add_self_service_route("GET", "/api/v1/qcli/Hostplugin/*")
        token = srv.user("pub", ["other:thing"])
        assert srv.c.get(BASE + "/hostplugin/other/", headers=h(token)).status_code == 200
        assert srv.c.get(BASE + "/HostPlugin/other", headers=h(token)).status_code == 404  # past the gate; no such route
        # the method is part of the entry
        assert srv.c.post(BASE + "/execute", headers=h(token), json={"command": "echo"}).status_code == 403

    def test_a_plugin_declares_its_routes_under_its_own_mount(self):
        class P:
            prefix = "/api/v1/qcli/mine"
            router = APIRouter()
            self_service_routes = ["GET /api/v1/qcli/mine/me"]

        result = create_cli_server(CliServerOptions())
        result.mount_plugin(P())
        assert result.self_service_routes == ["GET /api/v1/qcli/mine/me"]
        P.self_service_routes = ["GET /api/v1/qcli/commands"]
        with pytest.raises(ValueError, match="invalid self-service route"):
            create_cli_server(CliServerOptions()).mount_plugin(P())

    def test_the_identity_plugin_declares_its_signed_in_link_routes(self):
        from qodalis_cli_identity import CliIdentityBuilder

        result = create_cli_server(CliServerOptions())
        users = CliUsersBuilder().set_default_admin_password(ROOT_PASS).set_server_access_permission(ACCESS).build()
        result.mount_plugin(users)
        result.mount_plugin(CliIdentityBuilder().set_public_url("http://localhost").set_secret("s" * 32).build(users))
        base = "/api/v1/qcli/identity"
        assert result.self_service_routes == [
            f"GET {base}/links", f"POST {base}/link-intents", f"POST {base}/links/confirm", f"DELETE {base}/links/*",
        ]
        with TestClient(result.app) as c:
            s = Srv(c, result, users)
            token = s.user("pub", ["other:thing"])
            assert c.get(base + "/links", headers=h(token)).status_code == 200
            res = c.get(base + "/users/x/links", headers=h(token))
            assert res.status_code == 403 and res.json() == DENIED
            assert c.get(base + "/providers").status_code == 200

    def test_auth_me_field_for_holders_and_admins(self, srv: Srv):
        holder = srv.user("member", [ACCESS, "admin:access"])
        res = srv.c.get(BASE + "/auth/me", headers=h(holder))
        assert res.status_code == 200 and res.json()["serverAccess"] is True
        res = srv.c.get(BASE + "/auth/me", headers=h(srv.root))
        assert res.status_code == 200 and res.json()["serverAccess"] is True

    def test_holders_and_admins_are_unaffected(self, srv: Srv):
        holder = srv.user("member", [ACCESS, "commands:execute"])
        assert srv.c.get(BASE + "/commands", headers=h(holder)).status_code == 200
        res = srv.c.post(BASE + "/execute", headers=h(holder), json={"command": "echo", "value": "hi"})
        assert res.status_code == 200, res.text
        assert srv.c.get(BASE + "/commands", headers=h(srv.root)).status_code == 200
        # an `admin` group member holds `*`
        admin = srv.user("opsadmin", None, groups=["admin"])
        assert srv.c.get(BASE + "/commands", headers=h(admin)).status_code == 200

    def test_api_token_of_such_a_user_is_refused_the_same_way(self, srv: Srv):
        token = srv.user("pub", ["other:thing"])
        res = srv.c.post(BASE + "/tokens", headers=h(token), json={"name": "ci", "expiresInDays": 1})
        raw = res.json()["token"]
        assert raw.startswith("qcli_pat_")
        for path in ("/commands", "/jobs"):
            res = srv.c.get(BASE + path, headers=h(raw))
            assert res.status_code == 403 and res.json() == DENIED
        assert srv.c.get(BASE + "/tokens", headers=h(raw)).status_code == 200
        assert srv.c.get(BASE + "/auth/me", headers=h(raw)).json()["serverAccess"] is False

    def test_password_change_required_wins(self, srv: Srv):
        srv.user("pub", ["other:thing"])
        root = h(srv.root)
        pub = next(u for u in srv.c.get(BASE + "/users", headers=root).json() if u["name"] == "pub")
        # an administrator's password reset is temporary: the account must change it
        res = srv.c.put(BASE + f"/users/{pub['id']}/password", headers=root, json={"password": "temp-pass-1"})
        assert res.status_code == 204, res.text
        token = srv.login("pub", "temp-pass-1")
        res = srv.c.get(BASE + "/commands", headers=h(token))
        assert res.status_code == 403 and res.json()["error"] == "password change required"

    def test_changed_at_run_time(self, srv: Srv):
        token = srv.user("pub", ["other:thing"])
        assert srv.c.get(BASE + "/commands", headers=h(token)).status_code == 403
        root = h(srv.root)
        res = srv.c.patch(BASE + "/config/users/serverAccess", headers=root,
                          json={"changes": {"serverAccessPermission": "other:thing"}})
        assert res.status_code == 200, res.text
        assert srv.c.get(BASE + "/commands", headers=h(token)).status_code == 200
        res = srv.c.patch(BASE + "/config/users/serverAccess", headers=root,
                          json={"changes": {"serverAccessPermission": ""}})
        assert res.status_code == 200, res.text
        assert srv.users.auth_service.options.server_access_permission is None
        res = srv.c.patch(BASE + "/config/users/serverAccess", headers=root,
                          json={"changes": {"serverAccessPermission": "bad name!"}})
        assert res.status_code == 400, res.text
        assert "serverAccess" not in srv.c.get(BASE + "/auth/me", headers=h(token)).json()


class TestFraming:
    def test_allowed_origins_replace_self_and_drop_x_frame_options(self):
        result = create_cli_server(CliServerOptions())
        admin = CliAdminBuilder().set_allow_framing(["https://store.example", "http://localhost:3000"]).build(AdminBuildDeps(
            registry=result.registry, event_socket_manager=result.event_socket_manager, builder=result.builder,
        ))
        result.mount_plugin(admin)
        try:
            with TestClient(result.app) as c:
                res = c.get("/qcli/admin/")
                assert res.headers["content-security-policy"] == \
                    "frame-ancestors 'self' https://store.example http://localhost:3000"
                assert "x-frame-options" not in res.headers
        finally:
            admin.log_buffer.uninstall_handler()

    @pytest.mark.parametrize("origin", ["store.example", "https://a b", "https://a;b", "https://a.example/", 5])
    def test_a_bad_origin_is_refused(self, origin):
        with pytest.raises(ValueError):
            CliAdminBuilder().set_allow_framing([origin])


class TestExternalSignIn:
    def test_auth_me_carries_the_field_with_a_host_sign_in(self):
        def adapter(request):
            name = request.headers.get("x-user")
            if not name:
                return None
            return ExternalAuthResult(user=User(id=f"ext-{name}", name=name, email=f"{name}@x"), permissions=[])

        result = create_cli_server(CliServerOptions())
        users = CliUsersBuilder().set_auth_adapter(adapter).set_server_access_permission(ACCESS).build()
        result.mount_plugin(users)
        admin = CliAdminBuilder().set_users_plugin(users).build(AdminBuildDeps(
            registry=result.registry, event_socket_manager=result.event_socket_manager, builder=result.builder,
        ))
        result.mount_plugin(admin)
        try:
            with TestClient(result.app) as c:
                me = c.get(BASE + "/auth/me", headers={"x-user": "pub"})
                assert me.status_code == 200, me.text
                assert me.json()["serverAccess"] is False
                res = c.get(BASE + "/commands", headers={"x-user": "pub"})
                assert res.status_code == 403 and res.json() == DENIED
        finally:
            admin.log_buffer.uninstall_handler()


class TestUnprotectedServer:
    def test_the_rule_needs_server_protection(self):
        result = create_cli_server(CliServerOptions())
        users = CliUsersBuilder().set_default_admin_password(ROOT_PASS).set_protect_server(False) \
            .set_server_access_permission(ACCESS).build()
        result.mount_plugin(users)
        admin = CliAdminBuilder().set_users_plugin(users).build(AdminBuildDeps(
            registry=result.registry, event_socket_manager=result.event_socket_manager, builder=result.builder,
        ))
        result.mount_plugin(admin)
        try:
            with TestClient(result.app) as c:
                s = Srv(c, result, users)
                token = s.user("pub", ["other:thing"])
                assert c.get(BASE + "/commands", headers=h(token)).status_code == 200
                assert c.get(BASE + "/permissions", headers=h(token)).status_code == 200
                assert "serverAccess" not in c.get(BASE + "/auth/me", headers=h(s.root)).json()
        finally:
            admin.log_buffer.uninstall_handler()


class TestOptionUnset:
    def test_nothing_changes(self, unset: Srv):
        token = unset.user("pub", ["other:thing"])
        assert unset.c.get(BASE + "/commands", headers=h(token)).status_code == 200
        assert unset.c.get(BASE + "/permissions", headers=h(token)).status_code == 200
        me = unset.c.get(BASE + "/auth/me", headers=h(unset.root))
        assert me.status_code == 200 and "serverAccess" not in me.json()
