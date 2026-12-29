"""Test harness of the identity plugin: a fake GitHub (token, user, emails, orgs; ``httpx.MockTransport``) and a real server
(``create_qd_server``) with the users plugin (protected), the identity plugin and the GitHub provider pointed at the fake."""

from __future__ import annotations

import base64
import functools
import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlparse

import httpx
from fastapi.testclient import TestClient

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_identity import (
    QdIdentityBuilder,
    AuthorizeContext,
    IQdIdentityProvider,
    IdentityProfile,
    ProfileContext,
)
from qodalis_server_identity_github import github_identity_provider
from qodalis_server_users import QdUsersBuilder

BASE = "/api/v1/qd"
IDENTITY = f"{BASE}/identity"
ROOT_PASS = "rootpass1"
SECRET = "test-identity-secret"
#: What the fake issues as an access token: it must never appear in a response, a redirect or a log.
ACCESS_TOKEN = "gho_FAKE_ACCESS_TOKEN_must_never_leak"
GITHUB = "https://github.test"
GITHUB_API = "https://api.github.test"


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@dataclass
class FakeProfile:
    id: int
    login: str
    name: Optional[str] = None
    avatar_url: Optional[str] = None
    #: ``/user/emails``; ``None``: 404 (the scope was not granted).
    emails: Optional[list[dict[str, Any]]] = None
    orgs: list[str] = field(default_factory=list)

    def with_(self, **changes: Any) -> "FakeProfile":
        return FakeProfile(**{**self.__dict__, **changes})


def email(address: str, primary: bool = True, verified: bool = True) -> dict[str, Any]:
    return {"email": address, "primary": primary, "verified": verified}


@dataclass
class Recorded:
    method: str
    url: str
    headers: httpx.Headers
    body: str


class FakeGitHub:
    """GitHub as far as the provider uses it."""

    def __init__(self) -> None:
        self.requests: list[Recorded] = []
        self._codes: dict[str, tuple[FakeProfile, str]] = {}
        self._issued: dict[str, FakeProfile] = {}
        #: The token endpoint answers this body (status 200) instead of a token.
        self.token_error: Optional[dict[str, Any]] = None
        #: ``/user`` answers this status.
        self.user_status: Optional[int] = None
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    def authorize(self, profile: FakeProfile, challenge: str) -> str:
        """The person approved at GitHub: a code bound to the PKCE challenge the authorize URL carried."""
        code = f"code-{len(self._codes) + 1}"
        self._codes[code] = (profile, challenge)
        return code

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = request.content.decode("utf-8") if request.content else ""
        self.requests.append(Recorded(request.method, request.url.raw_path.decode("ascii"), request.headers, body))
        path = request.url.path

        def reply(status: int, value: Any) -> httpx.Response:
            return httpx.Response(status, json=value)

        m = re.match(r"^Bearer (.+)$", request.headers.get("authorization", ""))
        if request.method == "POST" and path == "/login/oauth/access_token":
            if self.token_error is not None:
                return reply(200, self.token_error)
            form = {k: v[0] for k, v in parse_qs(body).items()}
            entry = self._codes.get(form.get("code", ""))
            verifier = form.get("code_verifier", "")
            digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
            if not (entry and form.get("client_id") == "client-id" and form.get("client_secret") == "client-secret" and digest == entry[1]):
                return reply(200, {"error": "bad_verification_code"})
            del self._codes[form["code"]]
            self._issued[ACCESS_TOKEN] = entry[0]
            return reply(200, {"access_token": ACCESS_TOKEN, "token_type": "bearer", "scope": "read:user,user:email"})
        profile = self._issued.get(m.group(1)) if m else None
        if profile is None:
            return reply(401, {"message": "Bad credentials"})
        if path == "/user":
            if self.user_status:
                return reply(self.user_status, {"message": "nope"})
            return reply(200, {"id": profile.id, "login": profile.login, "name": profile.name, "avatar_url": profile.avatar_url})
        if path == "/user/emails":
            return reply(200, profile.emails) if profile.emails is not None else reply(404, {"message": "Not Found"})
        if path == "/user/orgs":
            return reply(200, [{"login": login} for login in profile.orgs])
        return reply(404, {"message": "Not Found"})


class StubProvider(IQdIdentityProvider):
    """A provider with a fixed id that is configured and never signs anyone in (the cookie of another provider)."""

    title = "Acme"
    icon = "unknown-icon"

    def __init__(self, id: str = "acme", configured: bool = True, enabled: bool = True) -> None:
        self.id = id
        self.config_providers = []
        self._configured = configured
        self._enabled = enabled

    def authorize_url(self, ctx: AuthorizeContext) -> str:
        from urllib.parse import quote

        return f"https://acme.example/authorize?state={ctx.state}&redirect_uri={quote(ctx.redirect_uri, safe='')}"

    async def profile(self, ctx: ProfileContext) -> IdentityProfile:
        return IdentityProfile(subject="acme-1")

    def configured(self) -> bool:
        return self._configured

    def enabled(self) -> bool:
        return self._enabled


def cookie_of(res: httpx.Response) -> str:
    return res.headers.get("set-cookie", "").split(";")[0]


class Harness:
    def __init__(self, **o: Any) -> None:
        self.fake = FakeGitHub()
        self.cli = create_qd_server(QdServerOptions(allow_anonymous_admin=True))
        users_builder = QdUsersBuilder().set_default_admin_password(ROOT_PASS).set_rate_limit(10_000).set_min_password_length(4)
        if o.get("trust_proxy"):
            users_builder.set_trust_proxy(o["trust_proxy"])
        if o.get("users"):
            o["users"](users_builder)
        self.users = users_builder.build()
        self.cli.mount_plugin(self.users)
        builder = QdIdentityBuilder().set_secret(SECRET)
        if o.get("public_url"):
            builder.set_public_url(o["public_url"])
        if o.get("sign_up"):
            builder.allow_sign_up(**(o["sign_up"] if isinstance(o["sign_up"], dict) else {}))
        if o.get("link_by_email"):
            builder.link_by_email()
        if o.get("email_domains"):
            builder.allow_email_domains(*o["email_domains"])
        if o.get("password_sign_in") is not None:
            builder.password_sign_in(o["password_sign_in"])
        if o.get("on_sign_up"):
            builder.on_sign_up(o["on_sign_up"])
        if o.get("return_origins"):
            builder.allow_return_origins(*o["return_origins"])
        if o.get("store"):
            builder.set_store(o["store"])
        if o.get("github", True) is not False:
            builder.add_provider(github_identity_provider(**{"client_id": "client-id", "client_secret": "client-secret", "base_url": GITHUB,
                                                            "api_url": GITHUB_API, "http_client": self.fake.client, **(o.get("github") or {})}))
        for p in o.get("extra_providers", []):
            builder.add_provider(p)
        self.identity = builder.build(self.users)
        self.cli.mount_plugin(self.identity)
        self._client = TestClient(self.cli.app, base_url=o.get("base_url", "http://testserver"))
        self.client = self._client.__enter__()
        self.store = self.identity.store
        login = self.client.post(f"{BASE}/sessions", json={"username": "root", "password": ROOT_PASS})
        self.root = login.json()["token"] if login.status_code == 201 else ""

    # ------------------------------------------------------------------

    def run(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Runs a coroutine function on the server's event loop."""
        return self.client.portal.call(functools.partial(fn, **kwargs) if kwargs else fn, *args)  # type: ignore[union-attr]

    def get(self, path: str, token: Optional[str] = None, **kw: Any) -> httpx.Response:
        self.client.cookies.clear()
        return self.client.get(path, headers={**(auth(token) if token else {}), **kw.pop("headers", {})}, follow_redirects=False, **kw)

    def post(self, path: str, token: Optional[str] = None, json: Any = None, **kw: Any) -> httpx.Response:
        self.client.cookies.clear()
        return self.client.post(path, headers={**(auth(token) if token else {}), **kw.pop("headers", {})}, json=json, follow_redirects=False, **kw)

    def put(self, path: str, token: str, json: Any = None) -> httpx.Response:
        return self.client.put(path, headers=auth(token), json=json)

    def delete(self, path: str, token: Optional[str] = None, **kw: Any) -> httpx.Response:
        self.client.cookies.clear()
        return self.client.delete(path, headers=auth(token) if token else {}, follow_redirects=False, **kw)

    def begin(self, query: str = "", provider: str = "github", **kw: Any) -> "Started":
        res = self.get(f"{IDENTITY}/{provider}/start{query}", **kw)
        location = res.headers.get("location")
        authorize = urlparse(location) if res.status_code == 302 and location else None
        params = {k: v[0] for k, v in parse_qs(authorize.query).items()} if authorize else {}
        return Started(res, cookie_of(res), authorize, params, params.get("state"))

    def callback(self, cookie: Optional[str], query: str, provider: str = "github", **kw: Any) -> httpx.Response:
        headers = {**kw.pop("headers", {}), **({"Cookie": cookie} if cookie else {})}
        return self.get(f"{IDENTITY}/{provider}/callback{query}", headers=headers, **kw)

    def sign_in(self, profile: FakeProfile, query: str = "", extra_callback_query: str = "") -> "SignedIn":
        started = self.begin(query)
        assert started.authorize is not None, f"start answered {started.res.status_code} {started.res.text}"
        code = self.fake.authorize(profile, started.params["code_challenge"])
        res = self.callback(started.cookie, f"?code={code}&state={started.state}{extra_callback_query}")
        return SignedIn(res, urlparse(res.headers["location"]))

    @staticmethod
    def token_of(location: Any) -> str:
        return parse_qs(location.fragment).get("token", [""])[0]

    # ------------------------------------------------------------------

    def add_user(self, name: str, **extra: Any) -> str:
        res = self.client.post(f"{BASE}/users", headers=auth(self.root), json={"name": name, "email": f"{name}@example.com", "password": f"{name}pass", **extra})
        assert res.status_code == 201, res.text
        return res.json()["id"]

    def login_as(self, name: str, password: Optional[str] = None) -> str:
        res = self.client.post(f"{BASE}/sessions", json={"username": name, "password": password or f"{name}pass"})
        assert res.status_code == 201, res.text
        return res.json()["token"]

    def user(self, name: str) -> Any:
        return self.run(self.users.user_store.get_user, name)

    def audit(self) -> list[Any]:
        return self.run(self.users.audit_store.get_entries, None)

    def close(self) -> None:
        self.identity.dispose()
        self._client.__exit__(None, None, None)


@dataclass
class Started:
    res: httpx.Response
    cookie: str
    authorize: Any
    params: dict[str, str]
    state: Optional[str]


@dataclass
class SignedIn:
    res: httpx.Response
    location: Any


def error_of(location: Any) -> dict[str, Optional[str]]:
    q = parse_qs(location.query)
    return {"code": (q.get("identityError") or [None])[0], "provider": (q.get("provider") or [None])[0]}


def link(id: str, user_id: str, provider: str, subject: str, login: Optional[str] = None, created_at: int = 1, last_used_at: int = 1) -> Any:
    from qodalis_server_identity import IdentityLink

    return IdentityLink(id=id, user_id=user_id, provider=provider, subject=subject, login=login, created_at=created_at, last_used_at=last_used_at)
