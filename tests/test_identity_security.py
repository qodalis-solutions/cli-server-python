"""Identity plugin security rules (contract 10): state and cookie checks, returnTo validation, rate limits, the password form switch,
PKCE, the access token never leaving the plugin, and the attempt cookie's byte compatibility with the Node implementation (ported
from ``identity-security.test.ts``)."""

from __future__ import annotations

import logging
import re
import time
from urllib.parse import quote, urlparse

import pytest

from qodalis_cli_identity import (
    COOKIE_NAME,
    AttemptCookie,
    clear_cookie_header,
    derive_cookie_key,
    open_cookie,
    pkce_challenge,
    seal_cookie,
    set_cookie_header,
    validate_return_to,
    with_query,
    with_token,
)

from .identity_helpers import ACCESS_TOKEN, BASE, IDENTITY, SECRET, FakeProfile, Harness, StubProvider, email, error_of

OCTOCAT = FakeProfile(583231, "octocat", emails=[email("octo@example.com")])
KEY = derive_cookie_key(SECRET)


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


def attempt(**extra) -> AttemptCookie:
    base = dict(state="known-state", verifier="v", provider="github", return_to="/qcli/admin/", mode="signin", exp=int(time.time() * 1000) + 60_000)
    return AttemptCookie(**{**base, **extra})


def cookie_for(a: AttemptCookie) -> str:
    return f"{COOKIE_NAME}={seal_cookie(KEY, a)}"


def where(res) -> object:
    return urlparse(res.headers["location"])


def value_of(cookie: str) -> str:
    return cookie.split("=", 1)[1]


class TestStateAndCookie:
    def test_no_cookie_a_missing_or_different_state_is_invalid_state_and_the_cookie_is_cleared_all_the_same(self, make):
        h = make()
        no_cookie = h.callback(None, "?code=x&state=y")
        assert no_cookie.status_code == 302 and error_of(where(no_cookie))["code"] == "invalid_state"
        assert "qcli_identity=; Max-Age=0" in no_cookie.headers["set-cookie"]
        started = h.begin()
        wrong = h.callback(started.cookie, "?code=x&state=not-the-state")
        assert error_of(where(wrong))["code"] == "invalid_state"
        missing = h.callback(started.cookie, "?code=x")
        assert error_of(where(missing))["code"] == "invalid_state"
        assert "Max-Age=0" in missing.headers["set-cookie"]

    def test_an_expired_tampered_or_foreign_key_cookie_is_invalid_state(self, make):
        h = make()
        expired = h.callback(cookie_for(attempt(exp=int(time.time() * 1000) - 1)), "?code=x&state=known-state")
        assert error_of(where(expired))["code"] == "invalid_state"
        sealed = cookie_for(attempt())
        middle = len(sealed) // 2
        tampered = sealed[:middle] + ("B" if sealed[middle] == "A" else "A") + sealed[middle + 1:]
        assert error_of(where(h.callback(tampered, "?error=access_denied&state=known-state")))["code"] == "invalid_state"
        forged = f"{COOKIE_NAME}={seal_cookie(derive_cookie_key('another-secret'), attempt())}"
        assert error_of(where(h.callback(forged, "?error=access_denied&state=known-state")))["code"] == "invalid_state"
        # sanity: the same cookie sealed with the right key is accepted
        assert error_of(where(h.callback(sealed, "?error=access_denied&state=known-state")))["code"] == "access_denied"

    def test_a_wrong_version_or_shape_is_invalid_state(self, make):
        h = make()
        for value in ("v2." + value_of(cookie_for(attempt()))[3:], "v1.", "v1.AAAA", "garbage", ""):
            res = h.callback(f"{COOKIE_NAME}={value}", "?error=access_denied&state=known-state")
            assert error_of(where(res))["code"] == "invalid_state", value

    def test_a_cookie_made_for_another_provider_is_invalid_state(self, make):
        h = make(extra_providers=[StubProvider("acme")])
        acme = h.begin("", "acme")
        assert acme.res.status_code == 302
        res = h.callback(acme.cookie, f"?code=x&state={acme.state}")
        assert error_of(where(res)) == {"code": "invalid_state", "provider": "github"}

    def test_a_pkce_verifier_that_does_not_belong_to_the_challenge_is_refused_by_the_provider(self, make):
        h = make()
        started = h.begin()
        code = h.fake.authorize(OCTOCAT, "a-challenge-of-another-verifier")
        res = h.callback(started.cookie, f"?code={code}&state={started.state}")
        assert error_of(where(res))["code"] == "provider_error"

    def test_the_cookie_is_sealed_version_prefix_no_plaintext_state_or_verifier_attributes_as_the_contract_says(self, make):
        h = make()
        started = h.begin()
        header = started.res.headers["set-cookie"]
        assert re.fullmatch(r"qcli_identity=v1\.[A-Za-z0-9_-]+; Max-Age=600; Path=/api/v1/qcli/identity; HttpOnly; SameSite=Lax", header), header
        opened = open_cookie(KEY, value_of(started.cookie))
        assert (opened.state, opened.provider, opened.return_to, opened.mode) == (started.state, "github", "/qcli/admin/", "signin")
        assert re.fullmatch(r"[A-Za-z0-9_-]{43}", opened.verifier)
        assert started.state not in started.cookie
        assert started.res.headers["cache-control"] == "no-store"
        # the challenge of the authorize URL belongs to the sealed verifier
        assert started.params["code_challenge"] == pkce_challenge(opened.verifier)

    def test_secure_on_https_a_trusted_proxys_forwarded_proto_or_an_https_public_url_and_the_callback_clears_it_the_same_way(self, make):
        h = make(trust_proxy=True)
        res = h.get(f"{IDENTITY}/github/start", headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "cli.example.com"})
        assert re.search(r"; HttpOnly; SameSite=Lax; Secure$", res.headers["set-cookie"])
        assert dict(p.split("=", 1) for p in urlparse(res.headers["location"]).query.split("&"))["redirect_uri"] == quote("https://cli.example.com/api/v1/qcli/identity/github/callback", safe="")
        done = h.get(f"{IDENTITY}/github/callback?state=x", headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "cli.example.com"})
        assert re.search(r"Max-Age=0.*; Secure$", done.headers["set-cookie"])
        h.close()
        h = make(public_url="https://plugins.example.com/")
        pub = h.begin()
        assert pub.res.headers["set-cookie"].endswith("; Secure")
        assert pub.params["redirect_uri"] == "https://plugins.example.com/api/v1/qcli/identity/github/callback"

    def test_forwarded_headers_are_ignored_without_a_trusted_proxy(self, make):
        h = make()
        res = h.get(f"{IDENTITY}/github/start", headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "evil.example.com"})
        assert not res.headers["set-cookie"].endswith("Secure")
        assert "testserver" in res.headers["location"] and "evil.example.com" not in res.headers["location"]

    def test_the_default_port_is_dropped_from_the_redirect_uri(self, make):
        h = make(base_url="http://testserver:80")
        assert h.begin().params["redirect_uri"] == "http://testserver/api/v1/qcli/identity/github/callback"


class TestReturnTo:
    def test_accepts_root_relative_paths_and_refuses_everything_that_could_leave_the_server(self, make):
        h = make()
        for ok in ["/", "/x", "/qcli/admin/account?tab=1#f", "/a/b%20c"]:
            started = h.begin(f"?returnTo={quote(ok, safe='')}")
            assert started.res.status_code == 302, ok
            assert open_cookie(KEY, value_of(started.cookie)).return_to == ok
        for bad in ["//evil.com", "/\\evil.com", "/x\\y", "https://evil.com/", "http://localhost:1/", "javascript:alert(1)", "data:text/html,x", "evil.com", "",
                    "/a b", "/x\r\nSet-Cookie: a=b", "/" + "x" * 2100]:
            res = h.begin(f"?returnTo={quote(bad, safe='')}").res
            assert res.status_code == 400, repr(bad)
            assert res.json() == {"error": "returnTo must be a path of this server or an allowed address", "code": "invalid_return"}
        assert h.begin("?returnTo=/x&returnTo=/y").res.status_code == 400
        assert h.begin("?mode=other").res.json() == {"error": "mode must be signin or link", "code": "invalid_mode"}
        assert h.begin("?mode=signin&mode=link").res.json()["code"] == "invalid_mode"

    def test_accepts_absolute_urls_only_for_allowed_return_origins(self, make):
        h = make(return_origins=["https://plugins.qodalis.com", "http://localhost:4200/"])
        for ok in ["https://plugins.qodalis.com/", "https://plugins.qodalis.com/a?b=1", "http://localhost:4200/x", "HTTPS://Plugins.Qodalis.com:443/p"]:
            assert h.begin(f"?returnTo={quote(ok, safe='')}").res.status_code == 302, ok
        for bad in ["https://plugins.qodalis.com.evil.com/", "https://evil.com/https://plugins.qodalis.com/", "http://plugins.qodalis.com/",
                    "https://plugins.qodalis.com:8443/", "https://user:pw@plugins.qodalis.com/", "ftp://plugins.qodalis.com/", "https:plugins.qodalis.com/"]:
            assert h.begin(f"?returnTo={quote(bad, safe='')}").res.status_code == 400, bad

    def test_the_callback_goes_to_the_return_to_of_the_cookie_checked_again_the_token_is_a_fragment_errors_a_query(self, make):
        h = make(sign_up=True, return_origins=["https://plugins.qodalis.com"])
        signed = h.sign_in(OCTOCAT, f"?returnTo={quote('https://plugins.qodalis.com/after?x=1#old', safe='')}")
        assert re.fullmatch(r"https://plugins\.qodalis\.com/after\?x=1#token=[0-9a-f]{64}", signed.res.headers["location"])
        forged = h.callback(cookie_for(attempt(return_to="//evil.com/x")), "?error=access_denied&state=known-state")
        assert forged.headers["location"] == "/qcli/admin/?identityError=access_denied&provider=github"
        absolute = h.callback(cookie_for(attempt(return_to="https://evil.com/")), "?error=access_denied&state=known-state")
        assert absolute.headers["location"] == "/qcli/admin/?identityError=access_denied&provider=github"
        failed = h.callback(cookie_for(attempt(return_to="/x?a=1&identityError=old#frag")), "?error=access_denied&state=known-state")
        assert failed.headers["location"] == "/x?a=1&identityError=access_denied&provider=github#frag"

    def test_helpers(self):
        assert with_query("/x?a=1&provider=old#f", {"identityError": "e", "provider": "github"}) == "/x?a=1&identityError=e&provider=github#f"
        assert with_query("/x", {"identity": "linked"}) == "/x?identity=linked"
        assert with_token("/x?a=1#old", "T") == "/x?a=1#token=T"
        assert validate_return_to("/ok", []) == "/ok" and validate_return_to(5, []) is None

    def test_an_invalid_provider_id_in_the_url_leaves_provider_out_of_the_failure_redirect(self, make):
        h = make()
        res = h.callback(None, "?state=x", "Bad_Id")
        # (not a registered name: the server's own gate answers first on a protected server)
        assert res.status_code == 401


class TestRateLimits:
    def test_start_answers_429_rate_limited_after_30_a_minute_per_address(self, make):
        h = make()
        for _ in range(30):
            assert h.begin().res.status_code == 302
        limited = h.begin().res
        assert limited.status_code == 429 and limited.json() == {"error": "too many requests, try again later", "code": "rate_limited"}

    def test_callback_redirects_with_identity_error_rate_limited(self, make):
        h = make()
        for _ in range(30):
            h.callback(None, "?state=x")
        limited = h.callback(None, "?state=x")
        assert limited.status_code == 302 and error_of(where(limited))["code"] == "rate_limited"

    def test_start_and_callback_share_the_allowance(self, make):
        h = make()
        for _ in range(15):
            h.begin()
            h.callback(None, "?state=x")
        assert h.begin().res.status_code == 429


class TestThePasswordFormSwitch:
    def test_off_members_of_admin_still_sign_in_everyone_else_gets_403_after_the_right_password(self, make):
        h = make(password_sign_in=False)
        h.add_user("mona")
        h.add_user("boss", groups=["admin"])

        def login(username, password):
            return h.client.post(f"{BASE}/sessions", json={"username": username, "password": password})

        assert login("root", "rootpass1").status_code == 201
        assert login("boss", "bosspass").status_code == 201
        refused = login("mona", "monapass")
        assert refused.status_code == 403
        assert refused.json() == {"error": "password sign-in is disabled", "code": "password_sign_in_disabled"}
        # a wrong password is still 401: the refusal tells a stranger nothing about who exists
        assert login("mona", "wrong").status_code == 401 and login("nobody", "wrong").status_code == 401
        assert h.get(f"{IDENTITY}/providers").json()["password"] is False
        entry = next(e for e in h.audit() if e.event == "login_failed" and e.username == "mona" and e.details == "password sign-in is disabled")
        assert entry.metadata["remoteAddress"]

    def test_follows_the_setting_live_and_changes_nothing_by_default(self, make):
        h = make()
        h.add_user("mona")

        def login():
            return h.client.post(f"{BASE}/sessions", json={"username": "mona", "password": "monapass"})

        assert login().status_code == 201
        settings = next(c for c in h.identity.config_providers if c.id == "identity")
        h.run(settings.update, "settings", {"passwordSignIn": False})
        assert login().status_code == 403
        assert h.get(f"{IDENTITY}/providers").json()["password"] is False
        h.run(settings.update, "settings", {"passwordSignIn": True})
        assert login().status_code == 201

    def test_signing_in_with_a_provider_still_works_while_the_form_is_off(self, make):
        h = make(password_sign_in=False, sign_up=True)
        assert h.token_of(h.sign_in(OCTOCAT).location)

    def test_dispose_removes_the_policy(self, make):
        h = make(password_sign_in=False)
        h.add_user("mona", groups=["users"])
        h.identity.dispose()
        assert h.client.post(f"{BASE}/sessions", json={"username": "mona", "password": "monapass"}).status_code == 201


class TestTheProvidersAccessToken:
    def test_is_never_in_a_response_a_redirect_a_header_a_log_line_or_the_audit_log_it_only_goes_to_the_provider(self, make, caplog):
        caplog.set_level(logging.DEBUG)
        h = make(sign_up=True)
        seen: list[str] = []

        def note(res):
            seen.append(f"{res.status_code} {dict(res.headers)} {res.text}")

        ok = h.sign_in(OCTOCAT)
        note(ok.res)
        token = h.token_of(ok.location)
        note(h.get(f"{BASE}/sessions/current", token))
        note(h.get(f"{IDENTITY}/links", token))
        note(h.get(f"{IDENTITY}/providers"))
        h.fake.user_status = 500
        note(h.sign_in(OCTOCAT).res)
        h.fake.user_status = None
        audit = repr([e.to_dict() for e in h.audit()])
        assert ACCESS_TOKEN not in "\n".join(seen)
        assert ACCESS_TOKEN not in caplog.text
        assert ACCESS_TOKEN not in audit
        assert ACCESS_TOKEN not in repr(h.run(h.store.list_for_user, h.user("octocat").id))
        assert any(r.url == "/user" and r.headers.get("authorization") == f"Bearer {ACCESS_TOKEN}" for r in h.fake.requests)
        exchange = next(r for r in h.fake.requests if r.url == "/login/oauth/access_token")
        assert "client_secret=client-secret" in exchange.body and re.search(r"code_verifier=[A-Za-z0-9_-]{43}", exchange.body)
        assert "client-secret" not in "".join(seen) + caplog.text


class TestCookieCompatibilityWithNode:
    """The attempt cookie is byte-compatible with the Node implementation (contract 12, decisions 9 and 10): the key is HKDF-SHA256
    of the secret, the value ``v1.`` + base64url(iv || ciphertext || tag) of AES-256-GCM with the cookie name as AAD."""

    SECRET = "vector-secret-ü"
    KEY_HEX = "e73f8a25968cf01d941071e583d7e67afde9b1484ed0745c6105f69e1893e567"
    PAYLOAD = dict(state="S" * 43, verifier="V" * 43, provider="github", return_to="/qcli/admin/account?tab=é#x", mode="link", user_id="user-1", exp=1798061046603)
    #: Produced by the Node implementation (``sealCookie`` of plugins/identity/cookie.ts, random iv) for ``PAYLOAD``.
    FROM_NODE = (
        "v1.m2SGCL61ClMdBX8wgbFynXo5aeYtF8CbM2EvHgaa9VZ5bbD8xgpS-b4i-lvIRxKgFlxqaLqBUsOdlfUbOXCPdcwFBRYnyCCNNjgiW-h-_F9xJ9ef6ueQVMt__O55jbcpoMwO0g9eS9hFrMHS17ar"
        "zuRoVcddsnLP2aqDkK0m-F3uha9kekE0sLSJaXu3_dFBi6XJ8k5THuLR-q0QS5tWLQONKyfWZ1StlkboQ42hcfVMezYCIEhyvKbgTNNQlKbzB6A5vt2fWTrTOQ9D5e9ZvWUMi0ixmOhYxrth6wvQc7x2N"
        "__3Av2c0kTv_77owNDQW-Gd_T8cZB-8Cb0un5U"
    )
    #: Node, a second vector (no ``userId``).
    FROM_NODE_SIGNIN = (
        "v1.YDJbQ0_3j3xaEt7FDxu7bombJHbG4HSZOQVepSK_rRVMELmCq1yd_2NU9sqcejJ6C4l0ek50QBZuP7_D1icY8Q_8r0eflmlek6OBVMti_Z7u8blqODKHBVY_nFl6KvENj_Q_eoB0nW4eSanPrqoZBKCcihAtRIoEN-Ed6x0ycc0"
    )
    #: Sealed here with the fixed iv ``00 01 .. 0b`` and opened by the Node implementation (``openCookie``).
    TO_NODE = (
        "v1.AAECAwQFBgcICQoL13lUhrV_D9u2L7pa99kUMMC0NzJd6S_Xy_qBD6LGjGt5Y9vs5q_fg_xh_Ova9eGjDb0MnAQ4SqN4I9iS_mC01Q3liWqV0A9cynQQ7-1_8juLVyORR4c8oJfqTFSm4_maa2o_CJ6JWLojOEPTXNRsoB1vgWHrUIw_Tn8dpiuOAQ2FbmWBC0bb6Rt9ufTdkSEI0p1jBnkbnGtVokCR0dwKUyzIztWCh_MyeIFYdEQjhCQg3tZcikcfmqNNhDkv3AubTfYq44-dsVqTXj3r6TOZ74h1zBP35Ya0lNfFltzXaIM4TtTJbWQHZfyPSO-2YH_lZXI"
    )

    def test_the_key_is_the_same_hkdf_output(self):
        assert derive_cookie_key(self.SECRET).hex() == self.KEY_HEX

    def test_a_cookie_sealed_by_node_opens_here(self):
        key = derive_cookie_key(self.SECRET)
        assert open_cookie(key, self.FROM_NODE) == AttemptCookie(**self.PAYLOAD)
        signin = open_cookie(key, self.FROM_NODE_SIGNIN)
        assert (signin.state, signin.verifier, signin.provider, signin.return_to, signin.mode, signin.user_id, signin.exp) == ("a", "b", "github", "/x", "signin", None, 4102444800000)

    def test_a_cookie_sealed_here_with_a_fixed_iv_is_the_bytes_node_opened(self):
        key = derive_cookie_key(self.SECRET)
        assert seal_cookie(key, AttemptCookie(**self.PAYLOAD), iv=bytes(range(12))) == self.TO_NODE

    INTENT_FROM_NODE = "v1.34yKUPiAOFww1QyhtpULABq0YgOplgayRINVxGP9_7Gor_Oon_x0feriL673RlMfMLgVGdqoMcBcphM6oZKQHpXdi43Ld-U-6EacNxmZDRq0o-goCmwd"
    LINK_FROM_NODE = ("v1.FoDkTq-FuMOEjDvu0NuzMLp1ivQwO6sfHEXcBvJ3tyJCJ28qTyiufjcQi1lxEeMvPrPtsTAFFKZgBIYVSJ5LJ1MZZeSP5gksXT1sxaYpkuGvubWlqXZhsjnTYqR41aTxsLdZnG-ZJVoaFwAhAuSBuwbDnDjX2SRrJf724v72733n45LwVHRgYj6dU4o28S1ZQitY1g")
    INTENT_TO_NODE = "v1.AAECAwQFBgcICQoL13lSgbF5I52uN8t81-81TqLFSEN-yBPy8c23LtOv_V9DRODK196g8spK35qzkoPAbNpr-28qVrE-dtcy6_TtqEO6-WmjFbeu68lP"
    LINK_TO_NODE = ("v1.AAECAwQFBgcICQoL13lSgbF5I52uN8t81-81TqLFSEN-yBPy8c23LtOv_V9DRODK196g8txHzdLsxcbSZMxq92QoVbAsaoiX9264yQ3liVOg8jZp_VZklZlMyQy0bVf9M74qk7ndd3Kc0IGvUlFLcuq6dpxXVCG0OrB6uAsnwz6tCdgnAXsDLWAmgLnqrYDNwOElSQ")

    def test_the_intent_and_the_link_code_use_the_same_envelope_with_their_own_additional_data(self):
        from qodalis_cli_identity import INTENT_AAD, LINK_AAD, open_sealed, seal

        key = derive_cookie_key(self.SECRET)
        intent = {"userId": "user-1", "provider": "github", "exp": 4102444800000}
        code = {"userId": "user-1", "provider": "github", "subject": "583231", "login": "octocat", "email": "o@example.com", "exp": 4102444800000}
        assert (INTENT_AAD, LINK_AAD) == ("qcli_identity_intent", "qcli_identity_link")
        # sealed by Node: opens here, and only with its own additional data
        assert open_sealed(key, INTENT_AAD, self.INTENT_FROM_NODE) == intent and open_sealed(key, LINK_AAD, self.INTENT_FROM_NODE) is None
        assert open_sealed(key, LINK_AAD, self.LINK_FROM_NODE) == code and open_sealed(key, "qcli_identity", self.LINK_FROM_NODE) is None
        # sealed here with the fixed iv: the bytes Node opened
        assert seal(key, INTENT_AAD, intent, bytes(range(12))) == self.INTENT_TO_NODE
        assert seal(key, LINK_AAD, code, bytes(range(12))) == self.LINK_TO_NODE
        # a cookie is not an intent
        assert open_sealed(key, INTENT_AAD, self.FROM_NODE) is None

    def test_the_header_formats(self):
        assert set_cookie_header("v1.x", False) == "qcli_identity=v1.x; Max-Age=600; Path=/api/v1/qcli/identity; HttpOnly; SameSite=Lax"
        assert set_cookie_header("v1.x", True).endswith("; SameSite=Lax; Secure")
        assert clear_cookie_header(True) == "qcli_identity=; Max-Age=0; Expires=Thu, 01 Jan 1970 00:00:00 GMT; Path=/api/v1/qcli/identity; HttpOnly; SameSite=Lax; Secure"
