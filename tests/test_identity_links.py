"""Identity plugin: link intents, link mode, linked accounts, unlinking and the administrator's routes (contract 4.2, 4.4; ported
from ``identity-links.test.ts``)."""

from __future__ import annotations

import re
from urllib.parse import parse_qs, quote

import pytest

from .identity_helpers import BASE, IDENTITY, FakeProfile, Harness, StubProvider, auth, email, error_of, link

OCTOCAT = FakeProfile(583231, "octocat", emails=[email("octo@example.com")])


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


def intent(h: Harness, token: str, provider: str = "github"):
    return h.post(f"{IDENTITY}/link-intents", token, json={"provider": provider})


def api_token(h: Harness, session: str) -> str:
    res = h.post(f"{BASE}/tokens", session, json={"name": "t"})
    assert res.status_code == 201, res.text
    return res.json()["token"]


def start_link(h: Harness, token: str, profile: FakeProfile = OCTOCAT, extra: str = ""):
    """The browser's side of a link: the intent, ``/start?mode=link``, the approval at the fake GitHub and the callback."""
    i = intent(h, token).json()["intent"]
    return h.sign_in(profile, f"?mode=link&intent={i}{extra}")


def code_of(signed) -> str:
    return parse_qs(signed.location.query)["code"][0]


def confirm(h: Harness, token: str, code: str):
    return h.post(f"{IDENTITY}/links/confirm", token, json={"code": code})


class TestLinkIntents:
    def test_are_issued_to_signed_in_callers_for_a_usable_provider_sealed(self, make):
        h = make()
        h.add_user("mona")
        token = h.login_as("mona")
        res = intent(h, token)
        assert res.status_code == 200
        body = res.json()
        assert re.fullmatch(r"v1\.[A-Za-z0-9_-]+", body["intent"]) and body["expiresIn"] == 120 and set(body) == {"intent", "expiresIn"}
        assert res.headers["cache-control"] == "no-store"
        assert intent(h, token, "nope").json() == {"error": "unknown provider", "code": "unknown_provider"}
        assert h.post(f"{IDENTITY}/link-intents", json={"provider": "github"}).status_code == 401
        assert h.post(f"{IDENTITY}/link-intents", token, json={}).json() == {"error": "provider is required", "code": "invalid_provider"}
        assert h.post(f"{IDENTITY}/link-intents", token, json={"provider": "Bad Id"}).json()["code"] == "invalid_provider"
        bad = h.client.post(f"{IDENTITY}/link-intents", headers={**auth(token), "content-type": "application/json"}, content=b"{nope")
        assert bad.status_code == 400 and bad.json() == {"error": "invalid JSON body", "code": "bad_request"}
        assert h.client.post(f"{IDENTITY}/link-intents", headers={**auth(token), "content-type": "application/json"}, content=b"{" + b" " * 5000 + b"}").status_code == 413

    def test_are_stateless_not_single_use_and_for_the_provider_they_were_made_for(self, make, monkeypatch):
        h = make(extra_providers=[StubProvider("acme")])
        h.add_user("mona")
        token = h.login_as("mona")
        first = intent(h, token).json()["intent"]
        assert h.begin(f"?mode=link&intent={first}").res.status_code == 302
        assert h.begin(f"?mode=link&intent={first}").res.status_code == 302  # not single use (A2): only the signed-in user can confirm
        assert h.begin("?mode=link").res.json() == {"error": "the link intent is missing, expired or already used", "code": "invalid_intent"}
        assert h.begin("?mode=link&intent=made-up").res.json()["code"] == "invalid_intent"
        assert h.begin(f"?mode=link&intent={first[:-3]}abc").res.json()["code"] == "invalid_intent"
        assert h.begin(f"?mode=link&intent={first}", "acme").res.json()["code"] == "invalid_intent"
        # a link code is not an intent (other additional data)
        code = code_of(start_link(h, token))
        assert h.begin(f"?mode=link&intent={code}").res.json()["code"] == "invalid_intent"
        stale = intent(h, token).json()["intent"]
        import time

        from qodalis_server_identity import service

        monkeypatch.setattr(service, "now_ms", lambda: int(time.time() * 1000) + 121_000)
        assert h.begin(f"?mode=link&intent={stale}").res.json()["code"] == "invalid_intent"

    def test_nothing_is_kept_on_the_server(self, make):
        h = make()
        h.add_user("mona")
        token = h.login_as("mona")
        before = dict(vars(h.identity.service))
        intent(h, token)
        assert set(vars(h.identity.service)) == set(before)
        assert not any(isinstance(v, dict) and v and all(isinstance(k, str) and len(k) > 40 for k in v) for v in vars(h.identity.service).values())

    def test_at_most_10_a_minute_per_user(self, make):
        h = make()
        h.add_user("mona")
        token = h.login_as("mona")
        for _ in range(10):
            assert intent(h, token).status_code == 200
        limited = intent(h, token)
        assert limited.status_code == 429 and limited.json() == {"error": "too many requests, try again later", "code": "rate_limited"}
        # another user has their own allowance
        h.add_user("lisa")
        assert intent(h, h.login_as("lisa")).status_code == 200


class TestLinkMode:
    def test_the_callback_proves_the_account_and_writes_nothing_the_signed_in_user_confirms_then_it_is_listed(self, make):
        h = make()
        user_id = h.add_user("mona")
        token = h.login_as("mona")
        signed = start_link(h, token, OCTOCAT, f"&returnTo={quote('/qd/admin/account?tab=signin', safe='')}")
        assert signed.res.status_code == 302
        q = parse_qs(signed.location.query)
        assert signed.location.path == "/qd/admin/account" and q["tab"] == ["signin"] and q["identity"] == ["confirm"] and q["provider"] == ["github"]
        assert re.fullmatch(r"v1\.[A-Za-z0-9_-]+", q["code"][0]) and signed.location.fragment == ""
        # the callback never writes a link (A2)
        assert h.run(h.store.list_for_user, user_id) == []
        assert not any(e.event == "identity.link" for e in h.audit())
        res = confirm(h, token, q["code"][0])
        assert res.status_code == 200 and res.headers["cache-control"] == "no-store"
        link_view = res.json()["link"]
        assert {k: link_view[k] for k in ("provider", "id", "title", "icon", "login", "email")} == {
            "provider": "github", "id": "github", "title": "GitHub", "icon": "github", "login": "octocat", "email": "octo@example.com"}
        assert isinstance(link_view["createdAt"], int) and isinstance(link_view["lastUsedAt"], int)
        links = h.get(f"{IDENTITY}/links", token).json()
        assert links["providers"] == [{"id": "github", "title": "GitHub", "icon": "github"}] and links["hasPassword"] is True and links["links"] == [link_view]
        assert h.run(h.store.find, "github", "583231").user_id == user_id
        entry = next(e for e in h.audit() if e.event == "identity.link")
        assert (entry.user_id, entry.username, entry.properties, entry.metadata["remoteAddress"]) == (user_id, "mona", {"provider": "github", "login": "octocat"}, "testclient")
        # the person can now sign in with it
        assert h.token_of(h.sign_in(OCTOCAT).location)

    def test_confirming_by_another_account_is_refused_and_so_is_a_bad_code(self, make):
        h = make()
        mona = h.add_user("mona")
        h.add_user("lisa")
        code = code_of(start_link(h, h.login_as("mona")))
        lisa = h.login_as("lisa")
        refused = confirm(h, lisa, code)
        assert refused.status_code == 403 and refused.json() == {"error": "this link was started by another account", "code": "forbidden"}
        assert h.run(h.store.list_for_user, mona) == [] and h.run(h.store.list_for_user, h.user("lisa").id) == []
        for bad in ("", "made-up", code[:-3] + "abc", None):
            res = h.post(f"{IDENTITY}/links/confirm", lisa, json={"code": bad} if bad is not None else {})
            assert res.status_code == 400 and res.json() == {"error": "the link confirmation is missing, expired or invalid", "code": "invalid_code"}
        # an intent is not a link code
        assert confirm(h, h.login_as("mona"), intent(h, h.login_as("mona")).json()["intent"]).json()["code"] == "invalid_code"

    def test_an_expired_code_is_invalid_and_replaying_a_code_only_repeats_the_same_link(self, make, monkeypatch):
        h = make()
        mona = h.add_user("mona")
        token = h.login_as("mona")
        code = code_of(start_link(h, token))
        assert confirm(h, token, code).status_code == 200
        assert confirm(h, token, code).status_code == 200  # the same account again refreshes it
        assert len(h.run(h.store.list_for_user, mona)) == 1
        fresh = code_of(start_link(h, token))
        import time

        from qodalis_server_identity import service

        monkeypatch.setattr(service, "now_ms", lambda: int(time.time() * 1000) + 121_000)
        assert confirm(h, token, fresh).json()["code"] == "invalid_code"

    def test_the_link_goes_to_the_intents_user_whoever_else_is_signed_in(self, make):
        h = make()
        mona = h.add_user("mona")
        lisa = h.add_user("lisa")
        signed = start_link(h, h.login_as("mona"))
        code = code_of(signed)
        assert confirm(h, h.login_as("mona"), code).status_code == 200
        assert [l.subject for l in h.run(h.store.list_for_user, mona)] == ["583231"]
        assert h.run(h.store.list_for_user, lisa) == []

    def test_already_linked_and_provider_already_linked_at_the_callback_and_at_the_confirmation(self, make):
        h = make()
        mona = h.add_user("mona")
        lisa = h.add_user("lisa")
        h.run(h.store.add, link("b", mona, "github", "999"))
        token = h.login_as("mona")
        taken = start_link(h, token)
        assert error_of(taken.location)["code"] == "provider_already_linked"
        assert h.run(h.store.find, "github", "999").user_id == mona
        h.run(h.store.remove, mona, "github")
        h.run(h.store.add, link("a", lisa, "github", "583231"))
        assert error_of(start_link(h, token).location)["code"] == "already_linked"
        assert h.run(h.store.find, "github", "583231").user_id == lisa
        # what changes between the callback and the confirmation is checked again (409 with the contract's texts)
        h.run(h.store.remove, lisa, "github")
        code = code_of(start_link(h, token))
        h.run(h.store.add, link("c", lisa, "github", "583231"))
        res = confirm(h, token, code)
        assert res.status_code == 409 and res.json() == {"error": "this GitHub account is already linked to another user", "code": "already_linked"}
        h.run(h.store.remove, lisa, "github")
        code = code_of(start_link(h, token))
        h.run(h.store.add, link("d", mona, "github", "12345"))
        res = confirm(h, token, code)
        assert res.status_code == 409 and res.json() == {"error": "this account already has a GitHub account linked: unlink it first", "code": "provider_already_linked"}

    def test_linking_the_same_account_again_refreshes_it_and_a_disabled_user_cannot_link(self, make):
        h = make()
        mona = h.add_user("mona")
        token = h.login_as("mona")
        assert confirm(h, token, code_of(start_link(h, token))).status_code == 200
        assert confirm(h, token, code_of(start_link(h, token, OCTOCAT.with_(login="renamed")))).status_code == 200
        assert len(h.run(h.store.list_for_user, mona)) == 1
        assert h.run(h.store.find, "github", "583231").login == "renamed"
        h.run(h.store.remove, mona, "github")
        i = intent(h, token).json()["intent"]
        h.put(f"{BASE}/users/{mona}", h.root, {"disabled": True})
        refused = h.sign_in(OCTOCAT, f"?mode=link&intent={i}")
        assert error_of(refused.location)["code"] == "account_disabled"
        assert h.run(h.store.list_for_user, mona) == []

    def test_a_link_for_a_user_that_no_longer_exists_is_invalid_state(self, make):
        h = make()
        mona = h.add_user("mona")
        i = intent(h, h.login_as("mona")).json()["intent"]
        started = h.begin(f"?mode=link&intent={i}")
        assert h.client.delete(f"{BASE}/users/{mona}", headers=auth(h.root)).status_code == 204
        code = h.fake.authorize(OCTOCAT, started.params["code_challenge"])
        res = h.callback(started.cookie, f"?code={code}&state={started.state}")
        assert "identityError=invalid_state" in res.headers["location"]

    def test_the_confirmation_is_limited_to_10_a_minute_per_user(self, make):
        h = make()
        h.add_user("mona")
        token = h.login_as("mona")
        for _ in range(10):
            assert confirm(h, token, "nope").status_code == 400
        limited = confirm(h, token, "nope")
        assert limited.status_code == 429 and limited.json()["code"] == "rate_limited"


class TestApiTokensNeverChangeSignInMethods:
    """Review amendment A1: a session only."""

    def test_link_intents_confirm_and_own_unlink_refuse_an_api_token(self, make):
        h = make(sign_up=True)
        h.add_user("mona")
        session = h.login_as("mona")
        code = code_of(start_link(h, session))
        assert confirm(h, session, code).status_code == 200
        token = api_token(h, session)
        refused = {"error": "API tokens cannot change sign-in methods", "code": "forbidden"}
        for res in (intent(h, token), confirm(h, token, code), h.delete(f"{IDENTITY}/links/github", token)):
            assert res.status_code == 403 and res.json() == refused
        assert h.run(h.store.count_for_user, h.user("mona").id) == 1
        # reading the links is still allowed with a token
        assert h.get(f"{IDENTITY}/links", token).status_code == 200
        # and the session still can
        h.run(h.users.auth_service.set_password, h.user("mona").id, "a-new-password")
        assert h.delete(f"{IDENTITY}/links/github", session).status_code == 204


class TestUnlink:
    def signed_up(self, make):
        h = make(sign_up=True)
        token = h.token_of(h.sign_in(OCTOCAT).location)
        return h, token, h.user("octocat").id

    def test_the_last_way_to_sign_in_cannot_go_with_a_password_it_can(self, make):
        h, token, user_id = self.signed_up(make)
        refused = h.delete(f"{IDENTITY}/links/github", token)
        assert refused.status_code == 409 and refused.json()["code"] == "last_sign_in_method"
        assert refused.json()["error"] == "this is the only way to sign in to this account: set a password or link another provider first"
        assert h.run(h.store.count_for_user, user_id) == 1
        assert h.get(f"{IDENTITY}/links", token).json()["hasPassword"] is False
        h.run(h.users.auth_service.set_password, user_id, "a-new-password")
        assert h.delete(f"{IDENTITY}/links/github", token).status_code == 204
        assert h.run(h.store.count_for_user, user_id) == 0
        missing = h.delete(f"{IDENTITY}/links/github", token)
        assert missing.status_code == 404 and missing.json() == {"error": "this account is not linked to that provider", "code": "not_linked"}
        entry = next(e for e in h.audit() if e.event == "identity.unlink")
        assert (entry.username, entry.actor, entry.actor_id, entry.details, entry.properties) == ("octocat", "octocat", user_id, "Unlinked github", {"provider": "github"})

    def test_an_administrator_may_remove_someones_last_link(self, make):
        h, token, user_id = self.signed_up(make)
        h.add_user("plain")
        plain = h.login_as("plain")
        peek = h.get(f"{IDENTITY}/users/{user_id}/links", h.root)
        assert peek.status_code == 200 and [l["provider"] for l in peek.json()["links"]] == ["github"]
        denied = h.get(f"{IDENTITY}/users/{user_id}/links", plain)
        assert denied.status_code == 403 and denied.json() == {"error": "forbidden: missing permission users:read", "code": "forbidden"}
        assert h.delete(f"{IDENTITY}/users/{user_id}/links/github", plain).status_code == 403
        assert h.get(f"{IDENTITY}/users/nobody/links", h.root).json()["code"] == "user_not_found"
        assert h.delete(f"{IDENTITY}/users/{user_id}/links/github", h.root).status_code == 204
        assert h.run(h.store.count_for_user, user_id) == 0
        entry = next(e for e in h.audit() if e.event == "identity.unlink")
        assert (entry.username, entry.actor) == ("octocat", "root")

    def test_the_signed_in_routes_need_a_sign_in(self, make):
        h = make()
        for method, path in (("get", "/links"), ("delete", "/links/github"), ("get", "/users/x/links"), ("delete", "/users/x/links/github")):
            assert getattr(h, method)(f"{IDENTITY}{path}").status_code == 401, path

    def test_a_user_who_must_change_their_password_is_blocked_on_the_signed_in_routes(self, make):
        h = make()
        uid = h.add_user("mona")
        h.run(h.users.user_store.update_user, uid, must_change_password=True)
        token = h.login_as("mona")
        # (on a protected server the server's gate answers first: 403 without a code)
        assert h.get(f"{IDENTITY}/links", token).status_code == 403


class TestTheGuardAnswersCarryACode:
    def test_401_and_403_of_the_identity_routes_with_the_router_mounted_without_the_server_gate(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from qodalis_server_identity import QdIdentityBuilder
        from qodalis_server_users import QdUsersBuilder

        users = QdUsersBuilder().set_default_admin_password("admin123").build()
        identity = QdIdentityBuilder().add_provider(StubProvider("acme")).build(users)
        app = FastAPI()
        app.include_router(users.router, prefix=users.prefix)
        app.include_router(identity.router, prefix=identity.prefix)
        client = TestClient(app)
        for method, path in (("get", "/links"), ("post", "/link-intents"), ("delete", "/links/acme"), ("get", "/users/x/links"), ("delete", "/users/x/links/acme")):
            res = getattr(client, method)(f"{IDENTITY}{path}")
            assert res.status_code == 401, path
            assert res.json() == {"error": "unauthorized", "code": "unauthorized"}, path
        root = client.post(f"{BASE}/sessions", json={"username": "root", "password": "admin123"}).json()["token"]
        assert client.post(f"{BASE}/users", headers=auth(root), json={"name": "plain", "email": "p@example.com", "password": "plainpass"}).status_code == 201
        plain = client.post(f"{BASE}/sessions", json={"username": "plain", "password": "plainpass"}).json()["token"]
        denied = client.get(f"{IDENTITY}/users/x/links", headers=auth(plain))
        assert denied.json() == {"error": "forbidden: missing permission users:read", "code": "forbidden"}
        identity.dispose()
