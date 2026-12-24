"""The GitHub sign-in provider: OAuth authorization code with PKCE (contract 2.1 and decisions 28 to 32).

The access token is used for the calls of one callback and then dropped: never stored, never logged."""

from __future__ import annotations

from typing import Any, Optional
from urllib.parse import urlencode

import httpx
from qodalis_cli_identity import AuthorizeContext, ICliIdentityProvider, IdentityProfile, IdentityProviderError, ProfileContext
from qodalis_cli_server_abstractions.config import CliConfigSectionDefinition, CliConfigSettingDefinition, CliStoredConfigProvider

#: The id of the provider and of its settings.
GITHUB_PROVIDER_ID = "github"
GITHUB_SETTINGS_ID = "identity-github"
DEFAULT_GITHUB_SCOPES = ["read:user", "user:email"]
USER_AGENT = "qodalis-cli-server"


def github_setting_definitions(client_id: Optional[str] = None, client_secret: Optional[str] = None, enabled: bool = True,
                               allowed_organizations: Optional[list[str]] = None) -> list[CliConfigSettingDefinition]:
    """The settings of the provider (config provider ``identity-github``); options given in code are the defaults."""
    return [
        CliConfigSettingDefinition(key="clientId", label="Client ID", description="Of the GitHub OAuth app (callback: <server>/api/v1/qcli/identity/github/callback)",
                                   type="string", default=client_id or "", **({"source": "code"} if client_id else {})),
        CliConfigSettingDefinition(key="clientSecret", label="Client secret", description="Of the GitHub OAuth app (kept as a secret, never returned)",
                                   type="secret", default=client_secret or None, sensitive=True, **({"source": "code"} if client_secret else {})),
        CliConfigSettingDefinition(key="enabled", label="Enabled", description='Offer "Continue with GitHub"', type="boolean", default=enabled),
        CliConfigSettingDefinition(key="allowedOrganizations", label="Allowed organizations",
                                   description="Only members of these GitHub organizations may sign in; empty: anyone with a GitHub account",
                                   type="string[]", default=list(allowed_organizations or [])),
    ]


def create_github_settings_provider(**options: Any) -> CliStoredConfigProvider:
    """A provider of the settings, for the host that did not get the server's."""
    return CliStoredConfigProvider(
        id=GITHUB_SETTINGS_ID, title="Identity: GitHub", description="Sign in with GitHub", order=73,
        sections=[CliConfigSectionDefinition(id="settings", title="GitHub", settings=github_setting_definitions(
            options.get("client_id"), options.get("client_secret"), options.get("enabled", True), options.get("allowed_organizations")))],
    )


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _list(value: Any) -> list[str]:
    items = value if isinstance(value, (list, tuple)) else [value] if isinstance(value, str) and value else []
    return [s for s in (str(v).strip() for v in items) if s]


class GitHubIdentityProvider(ICliIdentityProvider):
    id = GITHUB_PROVIDER_ID
    title = "GitHub"
    icon = "github"

    def __init__(self, settings: Any, config_providers: list[Any], base_url: str, api_url: str, scopes: list[str], timeout_ms: int,
                 http_client: Optional[httpx.AsyncClient]) -> None:
        self._settings = settings
        self.config_providers = config_providers
        self._base = base_url.rstrip("/")
        self._api = api_url.rstrip("/")
        self._scopes = scopes
        self._timeout = timeout_ms / 1000
        self._client = http_client

    def _value(self, key: str) -> Any:
        return self._settings.value("settings", key)

    def _client_id(self) -> str:
        return _text(self._value("clientId"))

    def _client_secret(self) -> str:
        return _text(self._value("clientSecret"))

    def _organizations(self) -> list[str]:
        return _list(self._value("allowedOrganizations"))

    def scopes(self) -> list[str]:
        scopes = list(self._scopes)
        if self._organizations() and "read:org" not in scopes:
            scopes.append("read:org")
        return scopes

    def configured(self) -> bool:
        return bool(self._client_id()) and bool(self._client_secret())

    def enabled(self) -> bool:
        return self._value("enabled") is not False

    def authorize_url(self, ctx: AuthorizeContext) -> str:
        query = urlencode({
            "client_id": self._client_id(), "redirect_uri": ctx.redirect_uri, "state": ctx.state, "scope": " ".join(self.scopes()),
            "code_challenge": ctx.code_challenge, "code_challenge_method": "S256", "allow_signup": "true",
        })
        return f"{self._base}/login/oauth/authorize?{query}"

    async def _call(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        try:
            if self._client is not None:
                return await self._client.request(method, url, timeout=self._timeout, **kwargs)
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                return await client.request(method, url, **kwargs)
        except httpx.HTTPError:
            raise IdentityProviderError("provider_error", "GitHub could not be reached") from None

    async def _api_get(self, path: str, token: str) -> httpx.Response:
        return await self._call("GET", f"{self._api}{path}", headers={
            "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "User-Agent": USER_AGENT, "X-GitHub-Api-Version": "2022-11-28"})

    @staticmethod
    def _json(response: httpx.Response, fallback: Any) -> Any:
        try:
            return response.json()
        except ValueError:
            return fallback

    async def profile(self, ctx: ProfileContext) -> IdentityProfile:
        code = ctx.query.get("code")
        if not code:
            raise IdentityProviderError("provider_error", "GitHub sent no code")
        token_response = await self._call("POST", f"{self._base}/login/oauth/access_token", headers={
            "Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded", "User-Agent": USER_AGENT,
        }, content=urlencode({"client_id": self._client_id(), "client_secret": self._client_secret(), "code": code,
                              "redirect_uri": ctx.redirect_uri, "code_verifier": ctx.code_verifier}))
        body = self._json(token_response, None)
        token = None
        if isinstance(body, dict) and token_response.is_success and not body.get("error") and isinstance(body.get("access_token"), str) and body["access_token"]:
            token = body["access_token"]
        if not token:
            raise IdentityProviderError("provider_error", "GitHub did not issue an access token")
        # The token is used for these calls and dropped: never stored, never logged
        user_response = await self._api_get("/user", token)
        if not user_response.is_success:
            raise IdentityProviderError("provider_error", f"GitHub answered {user_response.status_code} for the profile")
        user = self._json(user_response, None)
        if not isinstance(user, dict) or isinstance(user.get("id"), bool) or not isinstance(user.get("id"), (int, str)):
            raise IdentityProviderError("provider_error", "GitHub returned no profile")

        wanted = [o.lower() for o in self._organizations()]
        if wanted:
            member: set[str] = set()
            for page in range(1, 6):
                orgs = await self._api_get(f"/user/orgs?per_page=100&page={page}", token)
                if not orgs.is_success:
                    raise IdentityProviderError("provider_error", f"GitHub answered {orgs.status_code} for the organizations")
                rows = self._json(orgs, [])
                rows = rows if isinstance(rows, list) else []
                for row in rows:
                    if isinstance(row, dict) and isinstance(row.get("login"), str):
                        member.add(row["login"].lower())
                if len(rows) < 100:
                    break
            if not any(o in member for o in wanted):
                raise IdentityProviderError("not_allowed", "the account is not a member of an allowed organization")

        # The primary address, only when GitHub says it is verified (a failure here means no email, not a failed sign-in)
        email: Optional[str] = None
        emails = await self._api_get("/user/emails", token)
        if emails.is_success:
            rows = self._json(emails, [])
            primary = next((r for r in rows if isinstance(r, dict) and r.get("primary") is True and r.get("verified") is True
                            and isinstance(r.get("email"), str)), None) if isinstance(rows, list) else None
            if primary:
                email = str(primary["email"]).lower()
        avatar = user.get("avatar_url")
        return IdentityProfile(
            subject=str(user["id"]),
            login=user["login"] if isinstance(user.get("login"), str) and user["login"] else None,
            email=email,
            name=user["name"] if isinstance(user.get("name"), str) and user["name"] else None,
            avatar_url=avatar if isinstance(avatar, str) and avatar.startswith("https://") else None,
        )


def github_identity_provider(client_id: Optional[str] = None, client_secret: Optional[str] = None, *, scopes: Optional[list[str]] = None,
                             base_url: str = "https://github.com", api_url: str = "https://api.github.com",
                             allowed_organizations: Optional[list[str]] = None, timeout_ms: int = 10_000, enabled: bool = True,
                             settings: Any = None, http_client: Optional[httpx.AsyncClient] = None) -> GitHubIdentityProvider:
    """The GitHub sign-in provider.  ``settings``: the live settings provider (the plugin entry hands the server's); by default one of
    its own is built and brought along (``config_providers``).  ``http_client``: an ``httpx.AsyncClient`` (tests use a mock transport)."""
    own = None if settings is not None else create_github_settings_provider(
        client_id=client_id, client_secret=client_secret, enabled=enabled, allowed_organizations=allowed_organizations)
    return GitHubIdentityProvider(settings if settings is not None else own, [own] if own is not None else [], base_url, api_url,
                                  list(scopes) if scopes else list(DEFAULT_GITHUB_SCOPES), timeout_ms, http_client)
