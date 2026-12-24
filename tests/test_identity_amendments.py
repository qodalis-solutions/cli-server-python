"""Review amendments (contract section 13): the shared vectors (A10), returnTo under /api (A5), the administrator's reach (A3), a user
without a password (A4), atomic unlinking (A7), the sign-up rollback (A8), the missing-secret warning and the terminal's operator rule
(A9) (ported from ``identity-amendments.test.ts``)."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

import pytest
from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_identity import (
    CliIdentityBuilder, InMemoryIdentityStore, pick_user_name, validate_return_to, with_query,
)
from qodalis_cli_identity.return_to import normalize_origins
from qodalis_cli_server_abstractions import CliProcessCommand
from qodalis_cli_users import CliUsersBuilder, UsersApiError

from .command_helpers import run_command
from .identity_helpers import BASE, IDENTITY, FakeProfile, Harness, StubProvider, email, error_of, link

OCTOCAT = FakeProfile(583231, "octocat", emails=[email("octo@example.com")])
VECTORS = json.loads((Path(__file__).parent / "fixtures" / "identity" / "2026-12-23-identity-vectors.json").read_text("utf-8"))


@pytest.fixture()
def make():
    made: list[Harness] = []

    def build(**o):
        h = Harness(**o)
        made.append(h)
        return h

    yield build
    for h in made:
        h.close()


class TestTheSharedVectors:
    @pytest.mark.parametrize("v", VECTORS["returnTo"], ids=lambda v: f"{v['value'][:40]!r}")
    def test_return_to(self, v):
        assert (validate_return_to(v["value"], normalize_origins(v["allowedOrigins"])) is not None) is v["valid"]

    @pytest.mark.parametrize("v", VECTORS["query"], ids=lambda v: v["returnTo"][:50])
    def test_query(self, v):
        # Through the real redirect path: the Location header is ASCII (A14)
        from qodalis_cli_identity.controller import _redirect
        location = _redirect(with_query(v["returnTo"], v["params"]), {}).headers["location"]
        assert location.isascii() and location == v["result"]

    @pytest.mark.parametrize("v", VECTORS["names"], ids=lambda v: json.dumps({**v, "taken": len(v["taken"])})[:60])
    def test_names(self, v):
        picked = pick_user_name({"name": v.get("hookName"), "login": v.get("login"), "email": v.get("email")}, {t.lower() for t in v["taken"]}, v.get("provider", "github"))
        assert picked == v["name"]

    def test_the_file_covers_what_it_should(self):
        assert len(VECTORS["returnTo"]) > 50
        assert any(any(n in q["returnTo"] for n in ("constructor", "__proto__", "toString")) for q in VECTORS["query"])


class TestReturnToUnderApi:
    def test_start_refuses_it(self, make):
        h = make()
        for bad in ["/api", "/API/x", "/api/v1/qcli/sessions", "/x/../api/y"]:
            res = h.begin(f"?returnTo={quote(bad, safe='')}").res
            assert res.status_code == 400 and res.json()["code"] == "invalid_return", bad
        assert h.begin(f"?returnTo={quote('/apix', safe='')}").res.status_code == 302


class TestTheAdministratorsReach:
    def setup_server(self, h: Harness):
        target = h.run(h.users.user_store.create_user, "boss", "boss@example.com", ["admin"]).id
        h.run(h.store.add, link("l1", target, "github", "1"))
        assert h.post(f"{BASE}/groups", h.root, json={"name": "managers", "permissions": ["users:read", "users:update", "commands:execute"]}).status_code == 201
        h.add_user("manager", groups=["managers"])
        return target, h.login_as("manager")

    def test_a_caller_who_lacks_the_targets_permissions_cannot_unlink_them(self, make):
        h = make(sign_up=True)
        target, manager = self.setup_server(h)
        res = h.delete(f"{IDENTITY}/users/{target}/links/github", manager)
        assert res.status_code == 403 and res.json() == {"error": "insufficient privileges for this user", "code": "forbidden"}
        assert h.run(h.store.count_for_user, target) == 1
        # the same rule as the users route
        users = h.put(f"{BASE}/users/{target}", manager, {"disabled": True})
        assert (users.status_code, users.json()["error"]) == (403, "insufficient privileges for this user")
        # a user of a smaller group is fine
        lowly = h.run(h.users.user_store.create_user, "lowly", "low@example.com", ["users"]).id
        h.run(h.store.add, link("l2", lowly, "github", "2"))
        assert h.delete(f"{IDENTITY}/users/{lowly}/links/github", manager).status_code == 204
        # root covers everything
        assert h.delete(f"{IDENTITY}/users/{target}/links/github", h.root).status_code == 204

    def test_and_the_terminal_refuses_it_the_same_way(self, make):
        h = make(sign_up=True)
        target, manager = self.setup_server(h)
        assert "insufficient privileges for this user" in run_command(h.client, h.cli, "identity unlink github --user boss", manager).plain
        assert h.run(h.store.count_for_user, target) == 1


class TestAUserWithoutAPasswordSetsOne:
    def test_needs_no_current_password_while_they_have_none_and_then_does(self, make):
        h = make(sign_up=True)
        token = h.token_of(h.sign_in(OCTOCAT).location)
        uid = h.user("octocat").id
        assert h.get(f"{IDENTITY}/links", token).json()["hasPassword"] is False
        assert h.put(f"{BASE}/users/{uid}/password", token, {"password": "brand-new-pass"}).status_code == 204
        assert h.run(h.users.auth_service.has_password, uid) is True
        assert h.client.post(f"{BASE}/sessions", json={"username": "octocat", "password": "brand-new-pass"}).status_code == 201
        # other sessions end (as for any password change); the current one stays, and now a current password is needed
        again = h.token_of(h.sign_in(OCTOCAT).location)
        missing = h.put(f"{BASE}/users/{uid}/password", again, {"password": "another-new-pass"})
        assert (missing.status_code, missing.json()["error"]) == (400, "currentPassword is required")
        assert h.put(f"{BASE}/users/{uid}/password", again, {"password": "another-new-pass", "currentPassword": "brand-new-pass"}).status_code == 204

    def test_a_user_with_a_password_still_needs_it(self, make):
        h = make()
        uid = h.add_user("mona")
        token = h.login_as("mona")
        assert h.put(f"{BASE}/users/{uid}/password", token, {"password": "whatever-pass"}).status_code == 400


class TestUnlinkingIsAtomic:
    def test_two_concurrent_unlinks_of_the_last_two_links_of_a_user_without_a_password_one_wins_one_is_409(self, make):
        h = make(sign_up=True, extra_providers=[StubProvider("acme")])
        token = h.token_of(h.sign_in(OCTOCAT).location)
        uid = h.user("octocat").id
        h.run(h.store.add, link("second", uid, "acme", "a1", None, 5, 5))

        async def both():
            service = h.identity.service
            return await asyncio.gather(service.unlink(uid, "github", "octocat", uid, True), service.unlink(uid, "acme", "octocat", uid, True), return_exceptions=True)

        for rnd in range(3):
            a, b = h.run(both)
            failures = [x for x in (a, b) if isinstance(x, UsersApiError)]
            assert len(failures) == 1 and failures[0].status_code == 409 and failures[0].code == "last_sign_in_method"
            assert h.run(h.store.count_for_user, uid) == 1
            left = h.run(h.store.list_for_user, uid)[0].provider
            gone = "acme" if left == "github" else "github"
            h.run(h.store.add, link(f"r{rnd}", uid, gone, f"s{rnd}", None, 9 + rnd, 9))
        assert token

    def test_the_stores_unlink_removed_not_linked_last_nothing_removed_when_last(self):
        async def go():
            store = InMemoryIdentityStore()
            await store.add(link("a", "u", "github", "a"))
            assert await store.unlink("u", "github", True) == "last"
            assert await store.count_for_user("u") == 1
            assert await store.unlink("u", "gitlab", True) == "not_linked"
            await store.add(link("b", "u", "gitlab", "b"))
            assert await asyncio.gather(store.unlink("u", "github", True), store.unlink("u", "gitlab", True)) == ["removed", "last"]
            assert await store.unlink("u", "gitlab", False) == "removed"
            assert await store.count_for_user("u") == 0

        asyncio.run(go())


class TestTheSignUpRollback:
    def test_removes_the_new_user_through_the_users_plugins_delete_audit_entry_and_event_when_the_link_cannot_be_added(self, make):
        class FailingStore(InMemoryIdentityStore):
            async def add(self, link_):
                raise RuntimeError("disk full")

        h = make(sign_up=True, store=FailingStore())
        events: list[str] = []
        h.cli.event_bus.subscribe("user:*", lambda e: events.append(e.type))
        signed = h.sign_in(OCTOCAT)
        assert error_of(signed.location)["code"] == "provider_error"
        assert h.user("octocat") is None
        audit = [e.event for e in h.audit()]
        assert "user_created" in audit and "user_deleted" in audit
        assert "user:created" in events and "user:deleted" in events


class TestTheMissingSecretAndTheOperatorRule:
    def test_without_a_secret_one_warning_says_so_with_one_none(self, caplog):
        users = CliUsersBuilder().build()
        with caplog.at_level(logging.WARNING, logger="qcli.plugin.identity"):
            no_secret = CliIdentityBuilder().add_provider(StubProvider("acme")).build(users)
        lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("[identity]")]
        assert lines == ["[identity] no secret is set: sign-in attempts only survive within this process; set the identity secret when the server runs as several processes"]
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="qcli.plugin.identity"):
            with_secret = CliIdentityBuilder().set_secret("s").build(users)
        assert [r for r in caplog.records if r.getMessage().startswith("[identity]")] == []
        no_secret.dispose()
        with_secret.dispose()

    def test_on_a_protected_server_a_caller_less_terminal_is_not_the_operator_on_an_unprotected_one_it_is(self, make):
        h = make()
        h.add_user("mona")

        async def run(result, line: str) -> str:
            processor = result.registry.find_processor("identity")
            sub, *rest = line.split()
            child = next(p for p in processor.processors if p.command == sub)
            args = {"user": rest[rest.index("--user") + 1]} if "--user" in rest else {}
            positionals = [w for w in rest if not w.startswith("--") and w != args.get("user")]
            return await child.handle_async(CliProcessCommand(command=sub, raw_command=line, args=args, positionals=positionals))

        assert "sign in first" in h.run(run, h.cli, "links --user mona")

        cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True))
        users = CliUsersBuilder().set_protect_server(False).set_default_admin_password("rootpass1").build()
        cli.mount_plugin(users)
        identity = CliIdentityBuilder().set_secret("s").add_provider(StubProvider("acme")).build(users)
        cli.mount_plugin(identity)
        with TestClient(cli.app):
            mona = asyncio.run(users.user_store.create_user("mona", "m@example.com", ["users"]))
            asyncio.run(identity.store.add(link("l", mona.id, "acme", "1", "mona-acme")))
            assert "mona-acme" in asyncio.run(run(cli, "links --user mona"))
            assert "Unlinked acme from mona" in asyncio.run(run(cli, "unlink acme --user mona"))
        identity.dispose()


class TestSecondReview:
    def test_a12_the_administrator_route_on_ones_own_account_is_the_own_unlink(self, make):
        h = make()
        # an administrator with an API token cannot remove its own account's link
        root = h.user("root").id
        h.run(h.store.add, link("r1", root, "github", "9"))
        token = h.post(f"{BASE}/tokens", h.root, json={"name": "t"}).json()["token"]
        res = h.delete(f"{IDENTITY}/users/{root}/links/github", token)
        assert res.status_code == 403 and res.json() == {"error": "API tokens cannot change sign-in methods", "code": "forbidden"}
        assert h.run(h.store.count_for_user, root) == 1
        # a passwordless administrator cannot remove their last link through the administrator route
        uid = h.add_user("adm", groups=["admin"])
        session = h.login_as("adm")
        h.run(h.store.add, link("a1", uid, "github", "10"))
        h.run(h.users.auth_service.credential_store.delete_credentials, uid)
        res = h.delete(f"{IDENTITY}/users/{uid}/links/github", session)
        assert res.status_code == 409 and res.json()["code"] == "last_sign_in_method"
        assert h.run(h.store.count_for_user, uid) == 1
        # with a password it works, and another user's link is still removable by the administrator
        h.run(h.users.auth_service.set_password, uid, "a-new-password")
        assert h.delete(f"{IDENTITY}/users/{uid}/links/github", session).status_code == 204
        other = h.add_user("other")
        h.run(h.store.add, link("o1", other, "github", "11"))
        assert h.delete(f"{IDENTITY}/users/{other}/links/github", session).status_code == 204

    def test_a13_a_link_of_a_deleted_user_never_blocks(self, make):
        h = make()
        ghost = "no-such-user"
        h.run(h.store.add, link("g1", ghost, "github", "583231"))
        h.add_user("mona")
        mona = h.user("mona").id
        assert h.run(h.identity.service._link_conflict, mona, "github", "583231") is None
        assert h.run(h.store.count_for_user, ghost) == 0
        # a live owner still blocks
        h.run(h.store.add, link("m1", mona, "github", "1"))
        other = h.add_user("zed")
        assert h.run(h.identity.service._link_conflict, h.user("zed").id, "github", "1") == "already_linked"

    def test_a13_deleting_a_user_drops_their_links(self, make):
        h = make()
        uid = h.add_user("mona")
        h.run(h.store.add, link("m1", uid, "github", "1"))
        assert h.delete(f"{BASE}/users/{uid}", h.root).status_code == 204
        assert h.run(h.store.count_for_user, uid) == 0

    @pytest.mark.parametrize("hops,xfp,xfh,expected", [
        (1, "http, https", "evil.example, cli.example.com", "https://cli.example.com"),
        (2, "https, http, https", "a.example, b.example, c.example", "http://b.example"),
        (3, "https", "only.example", "https://only.example"),
    ])
    def test_a15_the_forwarded_origin_uses_the_hop_rule_from_the_right(self, make, hops, xfp, xfh, expected):
        h = make(trust_proxy=hops)
        res = h.get(f"{IDENTITY}/github/start", headers={"X-Forwarded-Proto": xfp, "X-Forwarded-Host": xfh})
        redirect_uri = dict(p.split("=", 1) for p in urlparse(res.headers["location"]).query.split("&"))["redirect_uri"]
        assert unquote(redirect_uri) == f"{expected}/api/v1/qcli/identity/github/callback"

    def test_a17_an_oversize_body_is_413(self, make):
        h = make(sign_up=True)
        h.add_user("mona")
        session = h.login_as("mona")
        expected = {"error": "request body too large", "code": "payload_too_large"}
        for path, limit in (("link-intents", 4096), ("links/confirm", 8192)):
            big = json.dumps({"provider": "github", "code": "x" * limit})
            res = h.post(f"{IDENTITY}/{path}", session, content=big)
            assert res.status_code == 413 and res.json() == expected, path
            # chunked (no Content-Length): the real size counts
            def gen():
                yield big[:100].encode()
                yield big[100:].encode()
            res = h.client.post(f"{IDENTITY}/{path}", headers={"Authorization": f"Bearer {session}", "Content-Type": "application/json"}, content=gen())
            assert res.status_code == 413 and res.json() == expected, path
        assert h.post(f"{IDENTITY}/link-intents", session, json={"provider": "github"}).status_code == 200
