# qodalis-cli-server-plugin-identity

Sign in to the [Qodalis server for Python](https://github.com/qodalis-solutions/cli-server-python) with an external provider (GitHub first), on top of the [users plugin](../users/README.md): sign-in, sign-up and linked accounts. The plugin holds the provider contract and the flow; it ships **no provider**: each one is its own plugin ([`identity-github`](../identity-github/README.md)). Implements the same contract as the Node.js and .NET servers (spec `web-cli/docs/superpowers/specs/2026-12-23-identity-providers-design.md`).

A person presses "Continue with GitHub" on the sign-in page, signs in at GitHub, and comes back to the server signed in: with the account their GitHub account is linked to, or (when sign-up is on) with a new one.

## Install

```bash
pip install qodalis-cli-server-plugin-identity qodalis-cli-server-plugin-identity-github
```

## Usage

```python
from qodalis_cli_identity import CliIdentityBuilder
from qodalis_cli_identity_github import github_identity_provider

identity = (
    CliIdentityBuilder()
    .set_public_url("https://plugins.qodalis.com")  # optional: the address providers redirect to (default: the request's own)
    .allow_sign_up(groups=["publishers"])             # off by default
    .add_provider(github_identity_provider(client_id, client_secret))
    .build(users_plugin)
)

server.mount_plugin(users_plugin)
server.mount_plugin(identity)
```

Register the callback `<server>/api/v1/qcli/identity/github/callback` at GitHub (an OAuth app).

With the users plugin in **guard-only** or **external-auth** mode the host owns sign-in: the plugin starts no routes (it logs one warning) and `identity.active` is false.

## Builder

| Method | Default | Description |
|---|---|---|
| `add_provider(provider)` | none | An `ICliIdentityProvider` |
| `set_public_url(url)` | the request's origin (`X-Forwarded-Proto`/`-Host` read with the users plugin's `trust_proxy` hop rule: the entry that many hops from the right) | The address the provider redirects to. **Set it in production** |
| `set_secret(secret)` | 32 random bytes per process | Key material of the attempt cookie, the link intents and the link codes; **set it when several processes share one address** (without one a warning is logged at start) |
| `allow_return_origins(*origins)` | none | Origins other than the server's own a `returnTo` may point at |
| `allow_sign_up(groups=None)` | off; groups `users` | A person with no account gets one |
| `allow_email_domains(*domains)` | any | Sign-up only for these email domains |
| `link_by_email(on)` | off | See below |
| `password_sign_in(on)` | on | Off: the password form answers 403 `password_sign_in_disabled` for everyone but members of `admin` |
| `on_sign_up(hook)` | none | `hook(profile, provider_id)` (sync or async) returns `False` or `{"groups"?, "name"?}` before a user is created |
| `set_store(store)` | in memory | An `ICliIdentityStore` (see Storage) |
| `build(users_plugin)` | | `CliIdentityPlugin`: `prefix`, `router`, `public_routes`, `module`, `config_providers`, `service`, `store`, `active`, `add_provider`, `dispose` |

The values given in code are the **defaults of the settings** (config provider `identity`, section `settings`): `signUp`, `signUpGroups`, `linkByEmail`, `allowedEmailDomains`, `passwordSignIn`. An administrator changes them live on the Console's Config page or with `config set identity.settings.signUp true`. `public_url`, `secret` and `allowed_return_origins` are code (or environment) only.

## The flow

1. `GET /api/v1/qcli/identity/github/start?returnTo=/qcli/admin/` builds `state` and a PKCE verifier, keeps them in the cookie `qcli_identity` (HttpOnly, `SameSite=Lax`, `Secure` on https, 10 minutes, AES-256-GCM sealed with a key derived from the secret) and redirects to the provider.
2. The provider redirects to `/github/callback`. The plugin checks the cookie and the `state`, exchanges the code for the profile (the provider's access token is used for that and dropped), finds or creates the user, opens the session exactly as a password login does, and redirects to `returnTo#token=<session token>` (a fragment never reaches servers or logs). A failure redirects to `returnTo?identityError=<code>&provider=github`.
3. **Linking** (an account that is already signed in): `POST /link-intents` gives a sealed intent, the browser goes to `/start?mode=link&intent=…`, and the callback only *proves* which provider account the browser holds: it writes nothing and redirects to `returnTo?identity=confirm&provider=github&code=<sealed>`. The signed-in Console then posts the code to `POST /links/confirm`, which adds the link. A forged callback therefore cannot link someone else's account to yours (login CSRF), and nothing is kept in memory.

Failure codes: `invalid_state`, `access_denied`, `provider_error`, `not_allowed`, `sign_up_disabled`, `domain_not_allowed`, `sign_up_refused`, `account_disabled`, `already_linked`, `provider_already_linked`, `rate_limited`.

`returnTo` is a root-relative path (`/x`, never `//x` or `/\x`) or an absolute http(s) URL of an allowed origin, never a path under `/api` (a token fragment must not travel to an API route) and never one with `.` or `..` segments; it is checked at `start` and again at `callback`. The rules are tested with the shared vectors file `tests/fixtures/identity/2026-12-23-identity-vectors.json` (the same file runs on every server).

### Who signs in

1. The account already linked to (provider, subject).
2. With `linkByEmail` on: the one user whose email equals the provider's **verified** email. It is off by default: an email match hands an existing account to whoever controls that email at the provider.
3. With sign-up on (and the email domain allowed, and `on_sign_up` not refusing): a new user named after the handle (lower-case, `[a-z0-9._-]`, `-2`, `-3` when taken), with the verified email or the placeholder `<name>@<provider id>.users.invalid` (a reserved top-level domain: never a real mailbox), in `signUpGroups`, without a password. If the link cannot be saved, the user is removed again through the users plugin's own delete. A user created this way may set a password on the Account page without a current one (`PUT /users/{id}/password`, own session).

An email the provider does not mark as verified is never used. A disabled user is `account_disabled`.

## API

| Method | Path | Who | Description |
|---|---|---|---|
| GET | `/identity/providers` | public | `{ providers: [{ id, title, icon }], signUp, password }`; only configured and enabled providers; `Cache-Control: no-store` |
| GET | `/identity/{provider}/start` | public | `?returnTo=`, `?mode=signin\|link`, `?intent=`; 302 to the provider; 404 `unknown_provider`, 400 `invalid_return`, `invalid_mode`, `invalid_intent`, 429 `rate_limited` |
| GET | `/identity/{provider}/callback` | public | Always a 302 and always clears the cookie |
| GET | `/identity/links` | signed in | `{ links: [{ provider, id, title, icon, login, email, createdAt, lastUsedAt }], providers, hasPassword }` |
| POST | `/identity/link-intents` | session | `{ provider }` → `{ intent, expiresIn: 120 }`: a sealed intent (120 s, bound to the user and provider): navigate to `/start?mode=link&intent=…` |
| POST | `/identity/links/confirm` | session | `{ code }` from the callback's redirect → `{ link }`; 400 `invalid_code`, 403 `forbidden` (started by another account), 409 `already_linked` / `provider_already_linked` |
| DELETE | `/identity/links/{provider}` | session | 204; 409 `last_sign_in_method` (no password and the only link; checked and deleted in one atomic step); 404 `not_linked` |
| GET | `/identity/users/{id}/links` | `users:read` | The links of a user |
| DELETE | `/identity/users/{id}/links/{provider}` | `users:update` | Removes a link (no last-method check), only for a user the caller can act on (the users routes' rule) |

**API tokens never change sign-in methods**: `link-intents`, `links/confirm` and the own unlink need a session (403 `API tokens cannot change sign-in methods`); reading links and the administrator routes accept tokens with the permissions.

Errors are `{ "error": "<text>", "code": "<code>" }`. On a protected server the server's own gate answers a missing or refused sign-in first (`{ "error": ... }` without a code). `/start` and `/callback` allow 30 a minute per client address, `/link-intents` and `/links/confirm` 10 a minute per user. **The limits are per process** (behind several processes each has its own count).

**Self-service routes**: when the users plugin has a `server_access_permission`, an account without it can still use the plugin's signed-in routes for its own account (`GET /links`, `POST /link-intents`, `POST /links/confirm`, `DELETE /links/{provider}`): the plugin declares them as `self_service_routes`. The admin routes (`/users/{id}/links...`) are refused to such an account.

**The public routes**: `GET /providers` and, for every provider registered when the plugin is mounted, its `start` and `callback` are served without sign-in. A provider added later (`identity.add_provider(...)`, which is what a provider plugin does) has its two routes opened on the server's live `public_cli_routes` list at that moment (no change to the core). A name nobody registered is not public: on a protected server it answers the server's 401, not 404 `unknown_provider`.

Intents and link codes are sealed with the key derived from the secret (nothing is kept in memory), so they work across processes that share the `secret`. **Without a `secret`** a random per-process key is used and one warning is logged at start: sign-in attempts then only survive within one process.

## Terminal and audit

`identity providers` (id, title, configured, enabled), `identity links [--user <name>]`, `identity unlink <provider> [--user <name>]` (another user's: `users:read`, `users:update`, and only a user you can act on). A server that is not protected lets a caller-less terminal do everything; on a protected one it must sign in. Your own unlink needs a session, not an API token.

Audit events (the users plugin's log): `identity.signIn`, `identity.signUp`, `identity.link` (when the link is confirmed), `identity.unlink`, `identity.failed` (code, provider, address), next to the usual `login` and `user_created`.

## Storage

Links are kept in memory (`InMemoryIdentityStore`; lost on a restart). **The Python users plugin has no database store** (its users, sessions and credentials are in memory unless the host supplies its own stores), so there is no database store for the links either, and a user who signed up through a provider and has no password cannot come back after a restart: give the users plugin persistent stores and an `ICliIdentityStore` of your own for production (`set_store(store)`, or the option `store`, or the service `identity.store` a store plugin shares). The Node.js server keeps them in PostgreSQL (table `QcliIdentities`: `Id` uuid, `UserId` → users with `ON DELETE CASCADE`, `Provider`, `Subject`, `Login`, `Email`, `CreatedAt`, `LastUsedAt`; unique (`Provider`, `Subject`) and (`UserId`, `Provider`)); a store written for Python should keep the same shape.

An `ICliIdentityStore` has `find`, `list_for_user` (oldest first), `add` (raises `IdentityLinkConflictError` when (provider, subject) is taken or the user has a link for the provider), `touch`, `remove`, `unlink(user_id, provider, keep_one)` (**one atomic step**: `"removed"`, `"not_linked"` or `"last"`), `count_for_user` and optionally `remove_all_for_user`.

## Writing a provider

```python
class AcmeProvider(ICliIdentityProvider):
    id = "acme"
    title = "Acme"
    icon = "key"
    config_providers = []

    def configured(self) -> bool:
        return True

    def authorize_url(self, ctx: AuthorizeContext) -> str:
        return f"https://sso.acme.test/authorize?...&state={ctx.state}&code_challenge={ctx.code_challenge}"

    async def profile(self, ctx: ProfileContext) -> IdentityProfile:
        return IdentityProfile(subject="42", login="mona", email="mona@acme.test")  # the email only when verified
```

Raise `IdentityProviderError("not_allowed", "...")` to refuse a person; any other failure is `provider_error` (logged, never shown). `config_providers` brings the provider's own settings; `enabled()` hides it.

## Install from the Console

An entry (`qodalis_cli.plugins`, `qodalis_cli_identity.plugin`, order 72) loads after the users plugin and shares the `identity` service the provider plugins register on (`identity-github`, order 73). Settings: provider `identity` (above). Code options: `public_url`, `secret`, `allowed_return_origins`, `on_sign_up`, `store`, `providers` (also the environment: `QCLI_IDENTITY_PUBLIC_URL`, `QCLI_IDENTITY_SECRET`, `QCLI_IDENTITY_RETURN_ORIGINS`).

```python
from qodalis_cli_users import plugin as users_entry
from qodalis_cli_identity import plugin as identity_entry
from qodalis_cli_identity_github import plugin as github_entry

builder.add_plugin(users_entry, {"defaultAdminPassword": password})
builder.add_plugin(identity_entry, {"signUp": True, "secret": secret})
builder.add_plugin(github_entry, {"clientId": client_id, "clientSecret": client_secret})
```

## Health

Every sign-in provider is listed in the server's health list at start as `identity:<provider id>` (name `Sign-in: <title>`, description `<title> sign-in`): `unknown` until its first profile read, `ok` after one, `failing` when the provider could not be read; a person's refusal (access denied, not allowed) says the provider answered and does not fail it.
