# qodalis-cli-server-plugin-identity-github

"Continue with GitHub" for the [identity plugin](../identity/README.md) of the [Qodalis CLI Server (Python)](https://github.com/qodalis-solutions/cli-server-python): OAuth authorization code with PKCE (S256), the profile and primary verified email, an optional organization allow-list.

## Install

```bash
pip install qodalis-cli-server-plugin-identity qodalis-cli-server-plugin-identity-github
```

Create an OAuth app at GitHub (Settings → Developer settings) with the callback `<server>/api/v1/qcli/identity/github/callback`.

## Usage

```python
from qodalis_cli_identity import CliIdentityBuilder
from qodalis_cli_identity_github import github_identity_provider

CliIdentityBuilder().add_provider(github_identity_provider(client_id, client_secret)).build(users_plugin)
```

| Option | Default | Description |
|---|---|---|
| `client_id`, `client_secret` | none | The OAuth app. Without both the provider is not offered |
| `scopes` | `read:user user:email` | `read:org` is added with `allowed_organizations` |
| `allowed_organizations` | any | The person must be a member of one of these organizations (`GET /user/orgs`), else the sign-in fails with `not_allowed`. It **fails closed** for an organization that restricts OAuth app access: until the app is approved there, its members are `not_allowed` |
| `base_url`, `api_url` | `https://github.com`, `https://api.github.com` | A GitHub Enterprise server (or the fake of a test) |
| `timeout_ms` | 10000 | Per request to GitHub |
| `enabled` | true | Offer the button |
| `http_client` | none | An `httpx.AsyncClient` (tests pass one with a mock transport) |

The email is the primary address **GitHub marks verified** (`GET /user/emails`); without one the profile has no email. The subject is the numeric account id. The access token is used for the calls of the callback and then dropped: never stored, never logged.

## Settings

Config provider `identity-github` (section `settings`), edited on the Console's Config page or with `config set`: `clientId`, `clientSecret` (a secret, never returned), `enabled` (default true), `allowedOrganizations`. Options given in code are the defaults.

## Install from the Console

The entry (`qodalis_cli.plugins`, `qodalis_cli_identity_github.plugin`, order 73) requires the identity plugin and registers the provider on it. Options: `base_url`, `api_url`, `scopes`, `timeout_ms`, `http_client`; the settings above are also options (their defaults).

```python
from qodalis_cli_identity_github import plugin as github_entry

builder.add_plugin(github_entry, {"clientId": client_id, "clientSecret": client_secret})
```
