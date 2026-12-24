"""Identity plugin: the sign-in / sign-up / link flow against a fake GitHub (contract sections 4.3 and 11): linked user, sign-up on
and off, domain list, hook, unique names, link by email, disabled users, provider errors (ported from ``identity-flow.test.ts``)."""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import pytest

from .identity_helpers import (
    ACCESS_TOKEN, BASE, GITHUB, IDENTITY, FakeProfile, Harness, StubProvider, email, error_of, link,
)

OCTOCAT = FakeProfile(583231, "octocat", "The Octocat", "https://avatars.githubusercontent.com/u/583231", [email("Octo@Example.com")])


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


class TestSignInOfALinkedUser:
    def test_signs_in_redirects_with_a_token_fragment_and_creates_the_same_session_a_password_login_does(self, make):
        h = make()
        user_id = h.add_user("mona")
        h.run(h.store.add, link("l1", user_id, "github", "583231", "old"))
        signed = h.sign_in(OCTOCAT)
        assert signed.res.status_code == 302
        assert signed.location.path == "/qcli/admin/" and signed.location.query == ""
        token = h.token_of(signed.location)
        assert len(token) == 64
        current = h.get(f"{BASE}/sessions/current", token)
        assert current.status_code == 200 and current.json()["user"]["id"] == user_id and current.json()["user"]["name"] == "mona"
        assert h.user("mona").last_login_at > 0
        # the link is refreshed (login and email as the provider says now, lower-cased) and used
        [lnk] = h.run(h.store.list_for_user, user_id)
        assert lnk.login == "octocat" and lnk.email == "octo@example.com" and lnk.last_used_at > 1
        events = [e.event for e in h.audit()]
        assert "identity.signIn" in events and "login" in events
        assert "qcli_identity=; Max-Age=0" in signed.res.headers["set-cookie"]
        entry = next(e for e in h.audit() if e.event == "login" and e.user_id == user_id)
        assert entry.details == "Login with GitHub"

    def test_a_user_who_must_change_their_password_is_signed_in_as_usual(self, make):
        h = make()
        user_id = h.add_user("mona")
        h.run(h.users.user_store.update_user, user_id, must_change_password=True)
        h.run(h.store.add, link("l1", user_id, "github", "583231"))
        assert h.token_of(h.sign_in(OCTOCAT).location) != ""

    def test_a_disabled_user_gets_account_disabled_and_no_session(self, make):
        h = make()
        user_id = h.add_user("mona")
        h.run(h.store.add, link("l1", user_id, "github", "583231"))
        assert h.put(f"{BASE}/users/{user_id}", h.root, {"disabled": True}).status_code == 200
        signed = h.sign_in(OCTOCAT)
        assert error_of(signed.location) == {"code": "account_disabled", "provider": "github"}
        assert signed.location.fragment == ""
        assert any(e.event == "identity.failed" and e.details == "account_disabled" for e in h.audit())

    def test_a_link_whose_user_is_gone_is_removed_and_treated_as_no_link(self, make):
        h = make()
        h.run(h.store.add, link("l1", "ghost-user-id", "github", "583231"))
        signed = h.sign_in(OCTOCAT)
        assert error_of(signed.location)["code"] == "sign_up_disabled"
        assert h.run(h.store.find, "github", "583231") is None


class TestSignUp:
    def test_is_off_by_default_sign_up_disabled_nothing_created(self, make):
        h = make()
        signed = h.sign_in(OCTOCAT)
        assert error_of(signed.location) == {"code": "sign_up_disabled", "provider": "github"}
        assert [u.name for u in h.run(h.users.user_store.get_users)] == ["root"]
        assert h.get(f"{IDENTITY}/providers").json()["signUp"] is False

    def test_creates_the_user_from_the_profile_then_signs_in_as_that_user(self, make):
        h = make(sign_up={"groups": ["users"]})
        token = h.token_of(h.sign_in(OCTOCAT).location)
        assert token
        user = h.user("octocat")
        assert (user.name, user.email, user.groups, user.disabled, user.must_change_password) == ("octocat", "octo@example.com", ["users"], False, False)
        assert user.data == {"avatarUrl": OCTOCAT.avatar_url, "displayName": "The Octocat"}
        assert h.run(h.users.auth_service.has_password, user.id) is False
        [lnk] = h.run(h.store.list_for_user, user.id)
        assert (lnk.provider, lnk.subject, lnk.login, lnk.email) == ("github", "583231", "octocat", "octo@example.com")
        events = [e.event for e in h.audit()]
        assert {"identity.signUp", "identity.signIn", "user_created"} <= set(events)
        created = next(e for e in h.audit() if e.event == "user_created" and e.username == "octocat")
        assert created.actor == "identity:github" and created.actor_id == "identity:github"
        # the second sign-in is the same user, not a second account
        assert h.token_of(h.sign_in(OCTOCAT).location)
        assert len([u for u in h.run(h.users.user_store.get_users) if u.name.startswith("octocat")]) == 1

    def test_uses_a_noreply_address_without_a_verified_email_and_never_an_unverified_one(self, make):
        h = make(sign_up=True)
        h.sign_in(FakeProfile(1, "Mona", emails=[email("mona@example.com", verified=False)]))
        assert h.user("mona").email == "mona@github.users.invalid"
        # no /user/emails at all (the scope was not granted): the same
        h.sign_in(FakeProfile(2, "lisa"))
        assert h.user("lisa").email == "lisa@github.users.invalid"

    def test_the_placeholder_address_has_the_provider_id_and_is_reserved(self, make):
        h = make(sign_up=True)
        h.sign_in(FakeProfile(1, "Mona"))
        assert h.user("mona").email == "mona@github.users.invalid"

    def test_makes_the_name_unique_against_names_and_emails_and_sanitizes_the_handle(self, make):
        h = make(sign_up=True)
        h.add_user("octocat")
        h.run(h.users.user_store.create_user, "zed", "octocat-2", ["users"])
        h.sign_in(FakeProfile(10, "OctoCat"))
        assert h.user("octocat-3") is not None
        h.sign_in(FakeProfile(11, "Mona_Lisa+x y"))
        assert h.user("mona_lisa-x-y") is not None
        h.sign_in(FakeProfile(12, "---"))
        assert h.user("user") is not None

    def test_does_not_take_a_verified_email_another_account_has(self, make):
        h = make(sign_up=True)
        h.add_user("owner", email="octo@example.com")
        h.sign_in(OCTOCAT)
        assert h.user("octocat").email == "octocat@github.users.invalid"

    def test_enforces_allowed_email_domains(self, make):
        h = make(sign_up=True, email_domains=["@Acme.com"])
        assert error_of(h.sign_in(OCTOCAT).location)["code"] == "domain_not_allowed"
        assert error_of(h.sign_in(FakeProfile(5, "nomail")).location)["code"] == "domain_not_allowed"
        ok = h.sign_in(FakeProfile(6, "worker", emails=[email("w@acme.com")]))
        assert h.token_of(ok.location)

    def test_lets_the_on_sign_up_hook_refuse_or_change_the_groups_and_the_name(self, make):
        seen: list[str] = []

        async def hook(profile, provider):
            seen.append(f"{provider}:{profile.login}")
            if profile.login == "banned":
                return False
            if profile.login == "maker":
                return {"groups": ["admin"], "name": "Maker One"}
            return None

        h = make(sign_up=True, on_sign_up=hook)
        assert error_of(h.sign_in(FakeProfile(1, "banned")).location)["code"] == "sign_up_refused"
        assert h.user("banned") is None
        h.sign_in(FakeProfile(2, "maker"))
        assert h.user("maker-one").groups == ["admin"]
        assert seen == ["github:banned", "github:maker"]

    def test_does_not_create_users_when_the_host_owns_them(self, make):
        h = make(sign_up=True, users=lambda b: b.set_read_only_users())
        assert h.get(f"{IDENTITY}/providers").json()["signUp"] is False
        assert error_of(h.sign_in(OCTOCAT).location)["code"] == "sign_up_disabled"

    def test_an_unknown_sign_up_group_fails_the_sign_up_as_provider_error_and_creates_nothing(self, make):
        h = make(sign_up={"groups": ["nope"]})
        assert error_of(h.sign_in(OCTOCAT).location)["code"] == "provider_error"
        assert [u.name for u in h.run(h.users.user_store.get_users)] == ["root"]
        assert h.run(h.store.find, "github", "583231") is None


class TestLinkByEmail:
    def test_is_off_by_default_a_matching_verified_email_does_not_give_the_account_away(self, make):
        h = make()
        h.add_user("mona", email="octo@example.com")
        assert error_of(h.sign_in(OCTOCAT).location)["code"] == "sign_up_disabled"
        assert h.run(h.store.find, "github", "583231") is None

    def test_on_links_to_the_one_user_with_that_verified_email_and_only_a_verified_one(self, make):
        h = make(link_by_email=True)
        uid = h.add_user("mona", email="octo@example.com")
        unverified = h.sign_in(FakeProfile(9, "imposter", emails=[email("octo@example.com", verified=False)]))
        assert error_of(unverified.location)["code"] == "sign_up_disabled"
        signed = h.sign_in(OCTOCAT)
        assert h.get(f"{BASE}/sessions/current", h.token_of(signed.location)).json()["user"]["id"] == uid
        assert h.run(h.store.find, "github", "583231").user_id == uid

    def test_on_a_disabled_match_is_account_disabled(self, make):
        h = make(link_by_email=True)
        uid = h.add_user("mona", email="octo@example.com")
        h.put(f"{BASE}/users/{uid}", h.root, {"disabled": True})
        assert error_of(h.sign_in(OCTOCAT).location)["code"] == "account_disabled"

    def test_on_a_user_with_another_account_of_the_provider_is_provider_already_linked(self, make):
        h = make(link_by_email=True)
        uid = h.add_user("mona", email="octo@example.com")
        h.run(h.store.add, link("b", uid, "github", "999"))
        assert error_of(h.sign_in(OCTOCAT).location)["code"] == "provider_already_linked"


class TestProviderFailures:
    def test_access_denied_from_the_provider_provider_error_for_any_other_error(self, make):
        h = make()
        a = h.begin()
        denied = h.callback(a.cookie, f"?error=access_denied&state={a.state}")
        assert error_of(urlparse(denied.headers["location"]))["code"] == "access_denied"
        b = h.begin()
        other = h.callback(b.cookie, f"?error=server_error&state={b.state}")
        assert error_of(urlparse(other.headers["location"]))["code"] == "provider_error"

    def test_a_failing_token_exchange_or_profile_is_provider_error(self, make):
        h = make()
        h.fake.token_error = {"error": "bad_verification_code"}
        assert error_of(h.sign_in(OCTOCAT).location)["code"] == "provider_error"
        h.fake.token_error = None
        h.fake.user_status = 500
        assert error_of(h.sign_in(OCTOCAT).location)["code"] == "provider_error"

    def test_a_provider_that_cannot_be_reached_is_provider_error(self, make):
        import httpx

        h = make()

        def boom(request):
            raise httpx.ConnectError("down")

        h.fake.client._transport = httpx.MockTransport(boom)
        assert error_of(h.sign_in(OCTOCAT).location)["code"] == "provider_error"

    def test_allowed_organizations_a_member_signs_in_anyone_else_is_not_allowed(self, make):
        h = make(sign_up=True, github={"allowed_organizations": ["Qodalis"]})
        started = h.begin()
        assert started.params["scope"] == "read:user user:email read:org"
        outsider = h.sign_in(OCTOCAT.with_(orgs=["other"]))
        assert error_of(outsider.location)["code"] == "not_allowed"
        assert h.user("octocat") is None
        member = h.sign_in(OCTOCAT.with_(orgs=["other", "qodalis"]))
        assert h.token_of(member.location)
        # the organizations are checked before the email call
        paths = [r.url.split("?")[0] for r in h.fake.requests]
        assert paths.index("/user/orgs") < paths.index("/user/emails")

    def test_the_authorize_url_carries_client_id_redirect_uri_state_scope_and_a_pkce_s256_challenge_in_order(self, make):
        h = make()
        started = h.begin()
        q = started.params
        assert f"{started.authorize.scheme}://{started.authorize.netloc}{started.authorize.path}" == f"{GITHUB}/login/oauth/authorize"
        assert q["client_id"] == "client-id"
        assert q["redirect_uri"].endswith("/api/v1/qcli/identity/github/callback")
        assert q["redirect_uri"] == "http://testserver/api/v1/qcli/identity/github/callback"
        assert q["scope"] == "read:user user:email"
        assert q["code_challenge_method"] == "S256" and q["allow_signup"] == "true"
        import re

        assert re.fullmatch(r"[A-Za-z0-9_-]{43}", q["code_challenge"]) and re.fullmatch(r"[A-Za-z0-9_-]{43}", started.state)
        assert list(q) == ["client_id", "redirect_uri", "state", "scope", "code_challenge", "code_challenge_method", "allow_signup"]

    def test_the_token_request_and_the_api_calls_are_made_as_the_contract_says(self, make):
        h = make(sign_up=True)
        h.sign_in(OCTOCAT)
        exchange = next(r for r in h.fake.requests if r.url == "/login/oauth/access_token")
        form = {k: v[0] for k, v in parse_qs(exchange.body).items()}
        assert list(form) == ["client_id", "client_secret", "code", "redirect_uri", "code_verifier"]
        assert exchange.headers["accept"] == "application/json" and exchange.headers["content-type"] == "application/x-www-form-urlencoded"
        assert exchange.headers["user-agent"] == "qodalis-cli-server"
        user = next(r for r in h.fake.requests if r.url == "/user")
        assert user.headers["authorization"] == f"Bearer {ACCESS_TOKEN}"
        assert user.headers["accept"] == "application/vnd.github+json" and user.headers["x-github-api-version"] == "2022-11-28"
        assert user.headers["user-agent"] == "qodalis-cli-server"


class TestProviderList:
    def test_lists_configured_and_enabled_providers_in_registration_order_no_store_and_the_password_flag(self, make):
        h = make(extra_providers=[StubProvider("acme"), StubProvider("off", configured=False), StubProvider("paused", enabled=False)])
        res = h.get(f"{IDENTITY}/providers")
        assert res.status_code == 200 and res.headers["cache-control"] == "no-store"
        assert res.json() == {"providers": [{"id": "github", "title": "GitHub", "icon": "github"}, {"id": "acme", "title": "Acme", "icon": "key"}],
                              "signUp": False, "password": True}
        # an unconfigured or disabled provider is as unknown as a misspelled one
        for pid in ("off", "paused"):
            assert h.begin("", pid).res.status_code == 404
        assert h.begin("", "off").res.json() == {"error": "unknown provider", "code": "unknown_provider"}
        # a name nobody registered never reaches the plugin on a protected server: the server's own 401
        assert h.begin("", "nope").res.status_code == 401

    def test_a_github_provider_without_a_secret_is_not_listed_the_setting_enabled_turns_it_off_and_on(self, make):
        h = make(github={"client_secret": ""})
        assert h.get(f"{IDENTITY}/providers").json()["providers"] == []
        h.close()
        h = make()
        settings = h.identity.service.registered()[0].config_providers[0]
        assert settings.id == "identity-github"
        h.run(settings.update, "settings", {"enabled": False})
        assert h.get(f"{IDENTITY}/providers").json()["providers"] == []
        assert h.begin().res.status_code == 404
        h.run(settings.update, "settings", {"enabled": True})
        assert len(h.get(f"{IDENTITY}/providers").json()["providers"]) == 1
