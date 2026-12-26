# qodalis-cli-server-plugin-admin

Qodalis Console plugin for [Qodalis server for Python](https://github.com/qodalis-solutions/cli-server-python). Provides a JWT-authenticated REST API for server monitoring, plugin management, configuration, log streaming, and an optional single-page Console UI.

## Install

```bash
pip install qodalis-cli-server-plugin-admin
```

## Quick Start

```python
from qodalis_cli import create_cli_server
from qodalis_cli_admin import CliAdminBuilder, AdminBuildDeps

result = create_cli_server(configure=lambda builder: builder)

admin_plugin = (
    CliAdminBuilder()
    .set_credentials("myuser", "mypassword")
    .set_jwt_secret("my-secret-key")
    .build(deps=AdminBuildDeps(
        registry=result.registry,
        event_socket_manager=result.event_socket_manager,
        builder=result.builder,
    ))
)

# Using create_cli_server:
result.mount_plugin(admin_plugin)

# Or on an existing FastAPI app:
result.app.include_router(admin_plugin.router, prefix=admin_plugin.prefix)
if admin_plugin.console_app:
    result.app.mount(admin_plugin.console_prefix, admin_plugin.console_app)
```

Once mounted, every log line the plugin captures is published on the server's event bus as `log:entry` (`timestamp`,
`level`, `message`, `source`; audience `logs:read`), which the Console's Logs page follows live. `AdminBuildDeps`
takes `event_bus` to name a bus, or `broadcast_fn` (an async function receiving the JSON message) to send the entries
yourself.

## Configuration

Credentials can be set via the builder or environment variables:

| Environment Variable | Default | Description |
|---|---|---|
| `QCLI_ADMIN_USERNAME` | `admin` | Admin login username |
| `QCLI_ADMIN_PASSWORD` | `admin` | Admin login password |
| `QCLI_ADMIN_JWT_SECRET` | (auto) | JWT signing secret |

## REST API

All endpoints are mounted at the plugin's built-in prefix (`/api/v1/qcli`). Except for `/auth/mode` and `/auth/login`, all endpoints require a valid JWT token.

| Method | Endpoint | Description |
|---|---|---|
| GET | `/auth/mode` | Public. Which sign-in the Console shows: `{ "mode": "password" \| "external", "signInUrl": string \| null }` |
| POST | `/auth/login` | Authenticate and receive a JWT token (501 in external mode) |
| GET, HEAD | `/auth/me` | Get current authenticated user info. With the users plugin's `server_access_permission` set it also carries `serverAccess` (and answers 200 with `"serverAccess": false` to a signed-in account without that permission, even without `admin:access`, so the Console can tell them) |
| GET | `/status` | Server status, uptime, process memory (`memoryUsageMb`), the machine's memory (`systemMemoryTotalMb`, `systemMemoryUsedMb`, `memoryLimited`), connected clients, enabled features |
| GET | `/status/history?minutes=` | Status samples (every 15 s, kept 24 h in memory), oldest first: `memoryMb`, `systemMemoryUsedMb`, `systemMemoryTotalMb`, `cpuPercent`, `activeWsConnections`, `activeShellSessions`; `minutes` defaults to 60, clamped to 1..1440 |
| GET | `/plugins` | List registered plugin modules |
| GET | `/plugins/installed` | List the installed server plugin packages (`id`, `name`, `version`, `description`, `pluginId`); a plugin loaded through its entry adds its dependencies (`requires`, `dependencies`, `dependents`, ...) |
| GET | `/plugins/dependencies` | The plugins' dependency graph: `{ nodes, edges }` ([plugin dependencies](../../README.md#plugin-dependencies)) |
| GET | `/plugins/{id}` | One plugin module by name (ignoring case); 404 `PLUGIN_NOT_FOUND` |
| POST | `/plugins/{id}/toggle` | Enable or disable a plugin module |
| GET | `/config` | The store providers use unless they have their own and the server's config providers the caller may see (`config:read`), each with its `storage` and, when it saves to a store, its `store`: `{"defaultStore": {"kind", "title", "detail", "persistent"}, "providers": [...]}` |
| GET | `/config/{provider}` | One config provider, with its `store` |
| PATCH | `/config/{provider}/{section}` | Change settings (`config:write`): `{"changes": {...}, "version": "3"}`; 400 per-key errors, 409 stale version |
| GET | `/logs` | Retrieve buffered log entries: `?level=` (one or comma-separated `DEBUG`, `INFO`, `WARN`, `ERROR`), `search=` (message or source), `service=`, `from=`/`to=` (ISO 8601, no offset = UTC), `limit=`, `offset=`; answers `entries`, `total`, `limit`, `offset`, `hasMore`, `store` (`memory`), `persistent` (`false`), `services` (`[]`) |
| GET | `/logs/histogram` | Buffered log entries per level in equal time columns: `?from=&to=&buckets=` (default the last 24 h in 24 columns, `buckets` clamped to 1..200) with the filters of `/logs` |
| GET | `/ws/clients` | List connected WebSocket clients |

`systemMemoryTotalMb` is the RAM the server can use: the container (cgroup) limit when one is set below the installed RAM (`memory.max`, v1 `memory.limit_in_bytes`), then `memoryLimited` is true, otherwise the installed RAM (`psutil.virtual_memory().total`). `systemMemoryUsedMb` is the memory in use: the container's usage when limited (`memory.current`, v1 `memory.usage_in_bytes`), otherwise total minus available (`psutil.virtual_memory().available`, MemAvailable of `/proc/meminfo` on Linux). Each is null when it cannot be read.

The status sampler runs with the app's lifespan once the plugin is mounted (`result.mount_plugin(admin)`), first
sample at start, and is cancelled on shutdown. `cpuPercent` is the process CPU time over the last interval as a
percentage of one core (`null` for the first sample). Bad `from`/`to`/`buckets`/`level`/`minutes` values answer
`400 { "error": "..." }`.

With the users plugin (`set_users_plugin(...)`), the Console signs in through it (sessions, lockout, audit) and
needs the `admin:access` permission; the static `QCLI_ADMIN_USERNAME`/`QCLI_ADMIN_PASSWORD` are only used without it.

### Sign in with the host app's session

The full setup (adapter, middleware order, permissions) is in [Use with your app's sign-in](../../README.md#use-with-your-apps-sign-in).

When the users plugin delegates authentication to your application (`CliUsersBuilder().set_auth_adapter(...)`), it
sets the server option `external_authentication` when mounted and the Console runs in **external** mode:

- `GET /api/v1/qcli/auth/mode` answers `{ "mode": "external", "signInUrl": "<sign_in_url>" }` with
  `Cache-Control: no-store`. It is public, also on protected servers, so the Console can call it before anyone signs
  in. Otherwise it answers `"password"`.
- The Console hides its username/password form and shows "Sign in at `<signInUrl>`" with a Retry button (or tells
  users to sign in through the host application when no sign-in URL is set). Any 401 leads to that screen.
- `POST /api/v1/qcli/auth/login` signs no one in: it answers `501` with `code: "EXTERNAL_AUTH"`, a message pointing
  to the host's sign-in and `signInUrl`. The static admin credentials are never accepted in this mode.
- The admin routes accept whatever your adapter accepts (for example the bearer token handed over below) and still
  need `admin:access` (`is_admin=True` grants it).

```python
admin_plugin = (
    CliAdminBuilder()
    .set_users_plugin(users_plugin)
    .set_sign_in_url("https://app.example.com/sign-in")
    .build(deps)
)
result.mount_plugin(admin_plugin)   # reads result.options.external_authentication
```

`set_sign_in_url()` takes an absolute `http`/`https` URL or a root-relative path (`/sign-in`); anything else (for
example `javascript:` or `//host`) raises `ValueError` in `build()`. The mode is read from the server's options:
`mount_plugin` hands them to the plugin; when you include the router yourself, pass
`AdminBuildDeps(server_options=result.options, ...)`.

**Coming back.** The Console (1.0.0-beta.23 and later) sends users to the sign-in URL with the Console page they
were on (for example a terminal link's approval page): it fills `{returnTo}` in the URL
(`https://app.example.com/sign-in?next={returnTo}`), or appends a `returnTo=` parameter. After signing the user in,
the host opens that URL with `#token=<host bearer token>` (see the handoff below).

**Handoff.** Send signed-in users to the Console with your bearer token in the URL fragment:

```
/qcli/admin/#token=<host bearer token>
```

A fragment is never sent to servers or written to access logs. The Console reads it on startup, stores it as its
admin token, removes it from the address bar (`history.replaceState`) and sends it as `Authorization: Bearer …` on
every API call, where your external auth adapter validates it like any other request from your app.

```python
# Host app: the adapter accepts the app's own JWT.
async def host_auth(request):
    claims = await verify_jwt(request.headers.get("authorization"))   # your own validation
    if claims is None:
        return None
    return ExternalAuthResult(
        user=User(id=claims["sub"], name=claims["name"], email=claims.get("email", "")),
        is_admin="admin" in claims.get("roles", []),
    )

users_plugin = CliUsersBuilder().set_auth_adapter(host_auth).build()
admin_plugin = CliAdminBuilder().set_users_plugin(users_plugin) \
    .set_sign_in_url("/sign-in?returnUrl=%2Fadmin%2Fconsole").build(deps)
```

```ts
// Host front end: an "Open console" button for a signed-in admin.
window.location.href = `/qcli/admin/#token=${encodeURIComponent(accessToken)}`;
```

When the token expires, the next API call answers 401 and the Console shows the sign-in screen; after signing in
again, the host repeats the handoff.

## Config providers

The `/config` routes serve the server's config providers (`builder.config`; see the
[server README](https://github.com/qodalis-solutions/cli-server-python#config-providers)). The plugin adds two: `auth`
(read-only: the Console's sign-in mode, the admin username, whether the default credentials or an explicit JWT
secret are in use, the sign-in URL; never a password or the secret) and `logs` (the log buffer's `capacity`,
100-100000, and its lowest level `minLevel`, changeable at runtime; kept in the server's default config store, or in
its own with `CliAdminBuilder().set_config_store(store)`). They are registered with the server when the
plugin is built (`config_providers` on the result). On a server protected by the users plugin the routes need
`config:read` (GET) and `config:write` (PATCH); a users session's permissions are checked too, while the static admin
of password mode may do everything. The former `GET`/`PUT /config` and `AdminConfig.get_config_sections`/
`update_settings` are gone: the free settings live in the `custom` provider.

## Command modules

The Plugins page also lists the command modules, each with its commands and a switch that disables them
(`/api/v1/qcli/plugins`). A module added with `builder.add_module(...)` is listed with its name, version, description
and `icon` (one emoji or an image URL). Commands registered on their own (`builder.add_processor(...)`) are listed
under the module their `module` attribute names (ignoring case); without such a module, the group takes its version
and description from the commands' package (empty for the application's own code). To describe such a group, add a
module of the same name with no processors of its own:

```python
class ShopModule(CliModule):
    name = "shop"
    version = "1.0.0"
    description = "Shop administration"
    icon = "🛒"
    processors = []  # StatsCommand etc. set module = "shop"


builder.add_module(ShopModule()).add_processor(StatsCommand()).add_processor(OrdersCommand())
```

## Installed plugins

The Console's Plugins page lists the server plugins the host installed: the core server, and each plugin package
mounted with `result.mount_plugin(...)` (users, admin, jobs) or added through the builder (`add_module`,
`set_file_storage_provider`, `add_filesystem`, `add_data_explorer_provider`), with the distribution's version and
summary. A plugin of your own lists itself:

```python
builder.add_installed_plugin("acme-cli-billing")        # a distribution name
builder.add_installed_plugin(BillingModule())           # or an object of the package
```

The status reports the `audit` feature when the audit plugin is installed (the Console's Audit page; the users plugin
mounts it), and `jobs`
when the jobs plugin is.

## The Console

The plugin serves the Qodalis Console (the admin SPA) at `/qcli/admin`. Its build is found in this order: the
directory given to `set_console_path()`, the package's bundled `console/` directory (`scripts/copy_console.py`), the
npm package `@qodalis/console` (else its old name `@qodalis/cli-server-dashboard`), then a sibling `qodalis-console/dist`
build (development; else the repo's old name `cli-server-dashboard/dist`). `set_dashboard_path()` is the deprecated old
name of `set_console_path()`.

**Framing.** Everything under `/qcli/admin` (pages and assets) answers `Content-Security-Policy: frame-ancestors 'self'` and `X-Frame-Options: SAMEORIGIN`: only the Console's own origin may put it in a frame. `set_allow_framing(["https://store.example"])` (origins, no paths) replaces `'self'` with `'self' <origins>` and drops `X-Frame-Options`.

The Console was called the admin dashboard before; see [Renamed from "dashboard"](#renamed-from-dashboard) for what
keeps working under the old names.

## Console plugins from the plugin store

A *Console plugin* is an npm package whose bundle is a Console extension (`extension.js`, optional
`extension.css`, built with `@qodalis/console-kit`'s `defineExtension`), listed in the
[plugin store](https://plugins.qodalis.com) with `kind: "dashboard"` (the wire value; `kind: "console"` is
accepted too). The admin plugin lists them, installs,
updates and removes them at runtime, and serves them from the server's own origin. A plugin runs inside the Console
with the signed-in user's rights, so by default only verified publishers' plugins can be installed. The plugin store is
on by default; the same contract and JSON as the Node and .NET servers.

```python
from qodalis_cli_admin import CliAdminBuilder, ConsoleMarketplaceOptions

admin = (
    CliAdminBuilder()
    .set_users_plugin(users_plugin)
    .set_marketplace(ConsoleMarketplaceOptions(
        url="https://plugins.qodalis.com",   # default
        install="verified",                  # default; "listed": any listed version; "off": browse only
        dir="./qcli-data/console-plugins",   # default: <data_dir>/console-plugins
    ))
    .build(AdminBuildDeps(registry=..., event_socket_manager=..., builder=...))
)
```

| Option | Default | Description |
|---|---|---|
| `url` | `https://plugins.qodalis.com` | The plugin store (its public API at `/api/v1/qcli/marketplace`) |
| `install` | `verified` | `verified`: listed versions of verified publishers only; `listed`: any listed version; `off`: browse only |
| `dir` | `<data_dir>/console-plugins` | Where installed plugins are kept: the server's `data_dir` (`CliServerOptions(data_dir=...)`, else `QCLI_DATA_DIR`, else `./qcli-data`), so one option moves every folder; an explicit `dir` wins and is used as given. An old `<data_dir>/dashboard-plugins` is renamed to `console-plugins` on the first start (logged once by the `qcli-admin` logger: `moved the Console plugins folder <old> to <new>`); when both exist, `console-plugins` is used |
| `fetch` | the standard library (`urllib`, in a thread) | The HTTP client for the plugin store and the CDNs: `async fetch(url, headers, timeout) -> MarketplaceResponse(status, body, headers)` (tests pass a fake) |
| `cdns` | jsDelivr, unpkg | Where bundles are downloaded from, in order |
| `timeout` | `15` | Timeout of each request, in seconds |

`set_marketplace` also takes a dict of these fields. `set_marketplace(False)` serves none of the routes below, adds no
`admin console` command and loads no installed plugin. An invalid `url` or `install` raises `ValueError` in `build`.

The folders must be writable. When one cannot be created or written (a container running as a non-root user with the
default `./qcli-data` in a read-only app folder), the plugin logs one WARNING at startup naming it, and installing,
updating or removing a Console or server plugin answers 500 with the folder and what to set:
`{ "error": "cannot write the plugins folder /app/qcli-data/console-plugins: permission denied (EACCES). Set data_dir (or QCLI_DATA_DIR) to a writable folder" }`
(with an explicit `dir`: `Set the plugin store's dir to a writable folder`). `admin console install` and `admin
plugins install` print it as `Error: ...`. Only the folder and the error code are named.

**Installing** reads the plugin (`GET /plugins/{name}` of the plugin store) and takes the newest listed version this
Console runs (`consoleApi`, else `dashboardApi`, 1 or less) unless one is given, checks the trust policy, downloads each file of the
version record (`files: [{ path, integrity, size }]`, read from `/plugins/{name}/versions/{version}` when the details
leave them out) from jsDelivr, then unpkg (5 MB at most each), and checks its bytes against the plugin store's `sha384-`
integrity before anything is written: a mismatch on every CDN is a 502 and stores nothing. The files are stored as
`<dir>/<name>/<version>/extension.js|css` (a scoped name `@scope/name` as the directory `@scope+name`; names and
versions are validated, so nothing leaves `dir`) and listed in `<dir>/installed.json`, written atomically (a temporary
file renamed over it). Changes run one at a time.

```json
{
  "plugins": [
    {
      "name": "@qodalis/console-module-jobs",
      "version": "1.1.0",
      "id": "jobs",
      "title": "Jobs",
      "icon": "⏱️",
      "files": [
        { "file": "extension.js", "path": "dist/extension.js", "integrity": "sha384-…", "size": 48211 },
        { "file": "extension.css", "path": "dist/extension.css", "integrity": "sha384-…", "size": 5120 }
      ],
      "installedAt": "2026-11-25T10:04:05.123Z",
      "installedBy": "admin",
      "config": { "entries": [{ "key": "refreshSeconds", "type": "number", "default": 30, "validation": { "min": 5, "max": 3600 } }] }
    }
  ]
}
```

`config` (the installed version's settings, see [Settings of Console plugins](#settings-of-console-plugins)) is
absent for a plugin without settings.

The plugin is then registered as a Console extension at once (no restart): its page id is the package's suffix for
an official module (`@qodalis/console-module-<id>`, or its old name `@qodalis/cli-dashboard-module-<id>`), else the
extension's own id (`extension.id` of the version record, then of the plugin), else the package name without its scope
and a `console-module-`, `console-plugin-` or `cli-dashboard-` prefix. An id another extension already has is a
409. Its files are served at `/qcli/modules/<id>/extension.js|css` (no sign-in, `Cache-Control: no-cache` with an ETag,
the entry carrying `?v=<hash>`; the plugin's `asset_routes`, mounted by `mount_plugin`), and
`GET /console/extensions` (and its old path `/dashboard/extensions`) lists it with `source: "marketplace"`. An update keeps the page id and deletes the
previous version's files (updating to the installed version does nothing); a removal unregisters the page and deletes
the files. `installedBy` is the signed-in user, `anonymous` for a command on a server without sign-in.

At startup the plugin registers what `installed.json` lists, without the plugin store; a plugin whose files are missing
or no longer match their integrity, or whose id another extension took, is skipped with a warning. Plugins mounted
after the admin plugin cannot take a plugin store page's id, so mount the admin plugin after the plugins with pages of
their own.

Every change is audited (`console.plugin.install`, `console.plugin.update`, `console.plugin.remove`: target the
package, `properties: { name, version, id, previousVersion?, config?, configDropped? }`, the keys of the settings
given and dropped) in the server's audit log (the users plugin mounts it;
or the store set with `builder.set_config_audit_store`) and published as `console:extensions-changed` and,
with the same payload, under its old name `dashboard:extensions-changed` (`{ action, name, version, id,
previousVersion? }`, audience `admin:access`), so open Consoles (new and old) reload their pages. Audit entries written
before the rename keep their `dashboard.plugin.*` names.

**Official modules under their old package name.** A plugin installed as `@qodalis/cli-dashboard-module-<id>` is the
same plugin as `@qodalis/console-module-<id>`: the plugin store answers the old name with the entry under the new one
(listing the old name in its `aliases`), `GET /installed` and the update checker offer the new package as its update
(also at the same version), and updating replaces the old record and its folder with the new package (same page id,
so open pages and links keep working). Installing the new name while the old one is installed answers 409 `already
installed: @qodalis/cli-dashboard-module-<id>@<version>`. A page the host adds in code from either package name
counts as added in code for both.

### Settings of Console plugins

A Console plugin may declare settings with defaults, in the config providers' entry model: `qodalis.config.entries`
of its package.json, published by the plugin store as `config: { entries }` of the version record:

```json
{
  "entries": [
    { "key": "refreshSeconds", "label": "Refresh every", "type": "number", "default": 30, "validation": { "min": 5, "max": 3600 } },
    { "key": "columns", "type": "string[]", "default": ["name", "status"] },
    { "key": "mode", "type": "enum", "default": "compact", "validation": { "options": ["compact", "full"] } }
  ]
}
```

Types `string`, `number`, `boolean`, `string[]`, `enum`, `json`, `duration` and `url`, **never `secret`** (a Console
plugin runs in the browser: it cannot keep one). Keys match `^[a-zA-Z][a-zA-Z0-9_.-]{0,63}$`, at most 50 entries, an
`enum` has `validation.options`, every default passes its own validation, at most 32 KB of JSON. The plugin store
rejects versions breaking these rules; the server checks them again (`parse_console_plugin_config`), and a version
whose settings fail installs **without settings**, the response carrying
`"warnings": ["the settings of <name>@<version> are invalid and were ignored: <reason>"]`. Settings missing from the
details' versions are read from the version record.

The admin plugin registers the config provider **`console-plugins`** ("Console plugins", writable,
`ConsolePluginsConfigProvider`) with **one section per installed plugin with settings**: the section id is the page
id, its title the plugin's title, its entries the installed version's with their defaults. A plugin without settings
gets no section. Its old id `dashboard-plugins` is an alias: requests, `config get|set|reset dashboard-plugins...` and
MCP find the provider under it (views and events carry `console-plugins`). Its store is resolved like every
provider's: the host's store for `console-plugins`
(`CliServerOptions(config=CliServerConfigOptions(stores={"console-plugins": store}))`,
`builder.set_config_store(store, "console-plugins")`; a store set for `dashboard-plugins` still counts), else the
default store, else memory. Values saved under `dashboard-plugins` before the rename are copied to `console-plugins`
(when the plugin's section was never written under the new id; at start, or when the section is first read), logged
by the `qcli-admin` logger as `copied the settings of Console plugin <id> from dashboard-plugins to console-plugins`;
the old values are left in place for a rollback. `GET /api/v1/qcli/config/console-plugins`:

```json
{
  "id": "console-plugins",
  "title": "Console plugins",
  "description": "Settings of the Console plugins installed from the marketplace",
  "order": 85,
  "writable": true,
  "storage": { "kind": "store", "description": "Changes are saved to its config store", "sources": [] },
  "store": { "kind": "file", "title": "JSON file", "detail": "qcli-config.json", "persistent": true },
  "sections": [
    {
      "id": "tickets",
      "title": "Tickets",
      "description": "@acme/cli-dashboard-tickets@1.0.0",
      "mutable": true,
      "version": "1",
      "allowCustomKeys": false,
      "entries": [
        { "key": "refreshSeconds", "label": "Refresh every", "description": "", "type": "number", "value": 60, "default": 30, "source": "file", "mutable": true, "requiresRestart": false, "sensitive": false, "validation": { "min": 5, "max": 3600 } },
        { "key": "columns", "label": "columns", "description": "", "type": "string[]", "value": ["name", "status"], "default": ["name", "status"], "source": "default", "mutable": true, "requiresRestart": false, "sensitive": false },
        { "key": "mode", "label": "mode", "description": "", "type": "enum", "value": "compact", "default": "compact", "source": "default", "mutable": true, "requiresRestart": false, "sensitive": false, "validation": { "options": ["compact", "full"] } }
      ]
    }
  ]
}
```

Settings are changed like any other: `PATCH /api/v1/qcli/config/console-plugins/<id>` (`config:write`), `config set
console-plugins.<id>.<key> <value>`, MCP `config_set`; the same validation (400 with per-key errors), versions (409),
audit (`config.update`) and `config:changed` event.

- **Install**: `POST /installed` takes `config: { key: value }`, checked against the version's settings **before
  anything is downloaded or stored** (400 `{ "error": "validation failed", "errors": { "refreshSeconds": "must be at
  least 5", "nope": "unknown setting" } }`; `config must be an object` for anything else) and stored with the install
  (`null` keeps the default). Values left in the store for that page id by an earlier install are cleared.
  Install-time values need `console:install`, not `config:write`.
- **Update**: `PUT /installed/{name}` takes `config` too, checked against the new version's settings. Stored values
  whose key the new version still has and whose value it still accepts are kept, the others deleted and listed in the
  response as `configDropped` (`[]` when none); a value given for a key replaces it, `null` resets it. The same version
  with `config` applies the values. A version without settings removes the section.
- **Remove**: deletes the section and every value stored for it.
- **Restart**: the sections are re-created from `installed.json` (it keeps each installed version's `config`), so
  they come back offline with their stored values.
- Changing stored values publishes `config:changed` (`{ provider: "console-plugins", section, keys, version,
  requiresRestart: false, store, user }`, audience `config:read`).

The page reads its values from `GET /installed/{name}/config` (`admin:access`): the stored values over the defaults
and the section's version, `{ "values": {}, "version": null }` for a plugin without settings, 404 when not installed:

```json
{ "values": { "refreshSeconds": 60, "columns": ["name", "status"], "mode": "compact" }, "version": "1" }
```

### Plugin store API

Mounted at `/api/v1/qcli/console/marketplace`, and at its old path `/api/v1/qcli/dashboard/marketplace` with the same
route permissions. Reading needs `admin:access`; `POST`, `PUT` and `DELETE` need `console:install` (core catalog,
group Server; its old name `dashboard:install` is equivalent; the static admin of password sign-in holds every
permission). Errors
are `{ "error": "..." }` (with `errors`, per key, when settings are refused).

| Method | Endpoint | Description |
|---|---|---|
| GET | `/` | `{ "marketplaceUrl": "https://plugins.qodalis.com", "install": "verified", "consoleApi": 1, "dashboardApi": 1 }` (`dashboardApi`: the same value, for older Consoles) |
| GET | `/plugins?query=&page=&pageSize=` | The plugin store's Console plugins (asked as `kind=dashboard&dashboardApi=1`, which every plugin store answers; items of kind `dashboard` or `console`) (`{ items, total, page, pageSize }`); items of another kind are dropped (an older plugin store ignores `kind`; `total` is then the number of Console items), each item annotated (below); 502 `{ "error": "plugin store unreachable" }` |
| GET | `/plugins/{name}` | One plugin with its `versions`, annotated; each version also `allowed` and `blockedReason`; 404 when not listed |
| GET | `/installed` | The installed plugins (below); `updateAvailable` when the plugin store answers |
| GET | `/installed/{name}/config` | `{ values, version }`: the values of its settings (stored over defaults) and the section's version; `{ values: {}, version: null }` without settings |
| POST | `/installed` | `{ name, version?, config? }`: 201 with the installed plugin (`warnings` when its settings were ignored); 400 invalid name or version, `needs Console API 2`, `validation failed` with `errors`; 403 `publisher not verified`, `install disabled`; 404 unknown plugin or version; 409 already installed, id taken; 502 `plugin store unreachable`, `integrity mismatch: <path>`, `download failed: <path>` |
| PUT | `/installed/{name}` | `{ version?, config? }`: updates (default: the newest fitting version), same checks; the plugin with `configDropped`; 404 when not installed |
| DELETE | `/installed/{name}` | Removes the plugin and its settings; 404 when not installed |

Scoped names go in the path raw (`/installed/@acme/tickets`) or encoded (`/installed/%40acme%2Ftickets`).

A `GET /plugins` item is the plugin store's item plus:

```json
{
  "name": "@qodalis/console-module-jobs",
  "kind": "dashboard",
  "publisher": { "name": "@qodalis", "verified": true },
  "version": "1.1.0",
  "installed": { "version": "1.0.0" },
  "updateAvailable": true,
  "allowed": true,
  "requires": { "serverPackage": "qodalis-cli-server-plugin-jobs", "installed": true }
}
```

`installed` is null when not installed; `blockedReason` (only when `allowed` is false) is `install disabled`,
`unverified publisher` or `needs Console API <n>` (a version of the details may also be `version flagged`);
`requires` is null when the plugin names no Python server package (`serverPackages.python`, or the `pypi` entry of
the list form `[{ "ecosystem": "pypi", "name": ... }]`), else whether the server has it (`GET /plugins/installed`).

`GET /installed`:

```json
[
  {
    "name": "@qodalis/console-module-jobs",
    "version": "1.1.0",
    "title": "Jobs",
    "icon": "⏱️",
    "id": "jobs",
    "installedAt": "2026-11-25T10:04:05.123Z",
    "installedBy": "admin",
    "hasConfig": false,
    "updateAvailable": false
  }
]
```

`hasConfig`: the plugin has settings (the section `console-plugins.<id>`).

## Server plugins from the plugin store

Server plugins (`kind: "server"` in the [plugin store](https://plugins.qodalis.com)) have a package per server
platform; this server installs the **Python** one (`platforms.python`) at runtime, into
`<data dir>/server-plugins`, and loads it at the next start (see the server's README,
[Server plugins installed from code or the Console](../../README.md#server-plugins-installed-from-code-or-the-console)).
The same `set_marketplace` options as Console plugins, plus:

```python
CliAdminBuilder().set_marketplace(ConsoleMarketplaceOptions(
    install="verified",                     # verified publishers only (default), "listed", or "off"
    pypi_url="https://pypi.org",            # the package index (JSON API /pypi/<name>/<version>/json)
    trusted_dependencies=["httpx", "acme-*"],  # dependencies a plugin may bring when the marketplace pins none
    pip=None,                               # runs pip (default: sys.executable -m pip; tests pass a fake)
))
```

An install (`POST /installed` or `admin plugins install <name>[@version]`), refused before anything is stored when a
check fails:

1. The plugin must be a server plugin with a Python package, allowed by the trust policy, installable at runtime
   (`autoInstall`), its version's server range satisfied (`serverVersion` is sent to the plugin store), and not set up
   by the host (409 `already installed by the host`).
2. The wheel is one the plugin store lists for the version (`files`: the exact filename, a pure-Python wheel first, else
   the most specific one for this Python; an older plugin store without `files`: the PyPI wheel of its `integrity`). Its
   sha256 must match the plugin store's and PyPI's (502 `integrity mismatch`), and a version the plugin store lists no
   wheel of for this Python is refused (502): PyPI's hash alone is never enough.
3. The wheel must be that package and version, declare a `qodalis_cli.plugins` entry point and accept this server's
   version in its `Requires-Dist` on `qodalis-cli-server` / `qodalis-cli-server-abstractions` (400 otherwise).
4. Its **dependencies**: the server's own packages and those the server's environment satisfies are never installed
   (another version of one is refused, 400 `incompatible dependency`). When the version record pins them
   (`dependencies: [{ id, version, integrity, range }]`, sha256), pip installs exactly those with
   `--require-hashes --no-deps` from a generated requirements file; a requirement without a pin is refused. Without
   pins the server resolves the whole tree itself from PyPI (the newest version with a wheel for this Python, each
   package's own `Requires-Dist`, extras and markers applied) and every package of it must be one
   `trusted_dependencies` allows (names, or prefixes `acme-*`), else 400 `untrusted dependency: <name> (needed by
   …)`; pip then installs exactly that tree with `--require-hashes --no-deps` (PyPI's sha256 of its wheels), so it
   brings nothing unchecked. A conflict is refused (400 `conflicting dependency`), and so is any requirement with a
   URL (`name @ https://…`, 400 `direct-URL dependency refused`), pinned or trusted. Only wheels (`--only-binary
   :all:`).
5. `pip install --target <staging> --no-deps <wheel>` (and the dependencies) runs in a staging directory; anything pip
   brought that the server's environment has is dropped, the rest moved into `<data dir>/server-plugins` (the wheel
   kept in `wheels/`).

A package the server's environment already has (the filesystem plugin, which the server depends on) is **enabled**
without a download: recorded with `"bundled": true` and loaded from the environment; it is updated with the server.

Every change is recorded in `installed.json`, marks a restart as required (`plugin:<name>`, cleared when the list is
back to what runs: [Restart](../../README.md#restart)), is audited as `server.plugin.install|update|remove`
(`{ name, package, version, previousVersion? }`) and published as `server:plugins-changed` (audience `admin:access`).
A removal deletes the files listed in the package's `RECORD` (its dependencies stay); the plugin runs until a restart.

`installed.json`:

```json
{ "plugins": [{
  "name": "weather", "package": "qodalis-cli-server-plugin-weather", "version": "1.0.0b31",
  "integrity": "sha256-…", "file": "qodalis_cli_server_plugin_weather-1.0.0b31-py3-none-any.whl",
  "title": "Weather", "icon": "🌤️", "description": "…", "installedAt": "2026-11-26T10:04:05.123Z", "installedBy": "root",
  "settings": "weather", "status": "needs-configuration", "missing": ["settings.defaultLocation"], "error": "…"
}] }
```

### Server plugin store API

Mounted at `/api/v1/qcli/server/marketplace`. Reading needs `admin:access`; changes need **`plugins:install`** (core
catalog, group Server). Errors are `{ "error": "..." }`.

| Method | Endpoint | Description |
|---|---|---|
| GET | `/` | `{ marketplaceUrl, install, platform: "python", serverVersion, enabled }` |
| GET | `/plugins?query=&page=&pageSize=&platform=` | The plugin store's server plugins: `platform` `this` (default: asked with `kind=server&platform=python&serverVersion=`), `all` (`kind=server`, every server plugin), `node`, `python` or `dotnet` (passed on as `platform=`), 400 for anything else; a plugin without a Python package is listed with `platform: null`, `allowed: false`, `blockedReason: "not available for python"`. Each with `platform` (`{ package, latest, installed, compatible, reason? }`), `otherPlatforms`, `autoInstall`, `needsConfiguration`, `updateAvailable`, `allowed`, `blockedReason` |
| GET | `/plugins/{name}` | One plugin with its platforms and versions (Python versions with `allowed` and `blockedReason`) |
| GET | `/installed` | The installed plugins: `status` `loaded`, `pending` (runs after a restart), `needs-configuration` (`missing`), `needs-dependencies` (`dependencies`), `failed` (`error`), `skipped` or `removed` (still running), `loadedVersion` (the version this process runs, also while it waits for its settings), `settings` (its settings provider, `config get <id>`, once it registered one), `updateAvailable`; its plugin dependencies (`requires`, `optional`, `requiresCapability`, `provides`, `dependencies`, `dependents`, `auto` for one installed as a dependency) |
| GET | `/plan?action=install\|update\|remove&name=&version=` | What the change does to the other plugins: `install`, `update`, `satisfied`, `optional`, `capabilities`, `conflicts`, `dependents`, `ok` ([plugin dependencies](../../README.md#plugin-dependencies)) |
| POST | `/installed` | `{ name, version?, dependencies? }`: 202 with the plugin, `restartRequired`, `needsConfiguration` (its settings to fill in after the restart) and `installed` (the plugins it requires first, then it); `dependencies: false` installs it alone; 409 `{ code: "dependency-conflict", plan }` |
| PUT | `/installed/{name}` | `{ version?, force? }`: 202 with `previousVersion` and `installed` (200 `changed: false` when it already is that version); 409 `{ code: "breaks-dependents", plan }` unless `force` |
| DELETE | `/installed/{name}?force=true` | 202 with the removed plugin; 409 `{ code: "has-dependents", dependents }` while installed plugins require it, unless `force` |

## Updates

With the plugin store on, the admin plugin checks for updates every 6 hours (a job `updates:check` of the jobs plugin
when one is mounted, else a task; the first check 60 s after the app started, or once the last result is 6 hours old):
Console and server plugins installed from the plugin store with a newer version (updated from the Console),
plugins the host adds in code whose package has a newer version (with the install command per platform), and a newer
`qodalis-cli-server` on PyPI. Each update is a notification (`update:*`, permission `updates:read`), resolved once it
no longer applies or right after the plugin is updated or removed. The last result is kept in
`<data_dir>/updates.json` (the cold start); a category that does not answer keeps its last items and says so in `error`.  With several copies the last result
is also kept in the server's cache (`admin:updates`, twice the interval): one copy checks and the others read it (`UpdateChecker.current()`; a scheduled
check is skipped when a copy checked less than 0.9 intervals ago).  A Console plugin's settings saved on another copy are read again here on `config:changed`.

```python
CliAdminBuilder().set_update_checks({"interval": 3 * 3600, "initial_delay": 120})  # seconds
CliAdminBuilder().set_update_checks(False)  # no periodic checks; Check now still works
```

| Route | Answer |
|---|---|
| `GET /api/v1/qcli/updates` | The last result: `{ checkedAt, checking, error?, server, consolePlugins, dashboardPlugins, serverPlugins, codePlugins, count }` (`dashboardPlugins`: the same list under its old name) |
| `POST /api/v1/qcli/updates/check` | Checks now (a check already running is joined) and answers the new result; 502 `{ error }` when the check fails |

Both need the admin sign-in and, on a protected server, `updates:read` or `plugins:install` (403
`forbidden: missing permission updates:read`). The MCP tool `updates_list` (`{ check? }`) answers the same.

## Color scheme

Match the Console to your own design with `set_theme()`:

```python
admin_plugin = (
    CliAdminBuilder()
    .set_credentials("admin", "my-secret-password")
    .set_theme({
        "mode": "system",
        "light": {
            "primary": "#2a6bba", "primaryHover": "#1f5596", "accent": "#2a6bba",
            "background": "#f1f6fa", "backgroundAccent": "#f1f6fa", "surface": "#ffffff",
            "border": "#d9e3ec", "heading": "#142231", "text": "#142231", "muted": "#5d6f82",
        },
        "dark": {
            "primary": "#4f9be0", "primaryHover": "#3f8ad3", "onPrimary": "#0d1823", "accent": "#4f9be0",
            "background": "#0d1823", "backgroundAccent": "#0d1823", "surface": "#13212f", "popover": "#13212f",
            "border": "#22364a", "text": "#e6eef6", "muted": "#93a6b9",
        },
    })
    .build(deps)
)
```

Token keys are camelCase as on the wire, or snake_case (`primary_hover`). `set_theme()` raises `ValueError` on an
invalid theme; `validate_admin_theme()` and `ADMIN_THEME_TOKENS` are exported.

`mode` is `dark` (default), `light`, or `system` to follow the browser's `prefers-color-scheme`. Each scheme takes any
subset of the tokens below; the ones you leave out keep their defaults.

Values must be plain CSS colors: hex (`#rgb`, `#rgba`, `#rrggbb`, `#rrggbbaa`), a color function with numeric arguments
(`rgb()`, `rgba()`, `hsl()`, `hsla()`, `hwb()`, `lab()`, `lch()`, `oklab()`, `oklch()`) or a named color. Anything else
(an unknown mode or token, `var()`, `url()`, `;` ...) is rejected at startup with an error naming the token, so a theme
cannot inject CSS.

The plugin serves the validated scheme at `GET /qcli/admin/theme.json` (public, like the Console files, since the
sign-in page uses it), e.g. `{"mode":"system","dark":{"primary":"#4f9be0"},"light":{"primary":"#2a6bba"}}`. The
Console applies it before its first render.

The defaults match the Qodalis CLI panel: its grays, indigo accent with the violet glow, and status colors in dark; the same palette for light backgrounds in light.

| Token | CSS variable | Used for | Dark default | Light default |
| --- | --- | --- | --- | --- |
| `primary` | `--qcli-primary` | Primary buttons, active navigation, toggles, focus rings | `#8a95f8` | `#4a41e0` |
| `primaryHover` | `--qcli-primary-hover` | Primary buttons on hover | `#a5b4fc` | `#4338ca` |
| `onPrimary` | `--qcli-on-primary` | Text and icons on `primary` | `#0f1524` | `#ffffff` |
| `accent` | `--qcli-accent` | Highlighted text: links, command names, active items | `#a78bfa` | `#6d28d9` |
| `background` | `--qcli-background` | Page background | `#0f1524` | `#e6e9f0` |
| `backgroundAccent` | `--qcli-background-accent` | Start of the page background gradient (set it to `background` for a flat page) | `#141b2b` | `#eceef4` |
| `sidebar` | `--qcli-sidebar` | Sidebar background | `#171f30` | `#f1f3f8` |
| `surface` | `--qcli-surface` | Cards, panels and tables | `rgba(255, 255, 255, 0.05)` | `#f9fafc` |
| `popover` | `--qcli-popover` | Dialogs and dropdown menus (opaque) | `#1a2233` | `#ffffff` |
| `control` | `--qcli-control` | Inputs, secondary buttons, chips | `rgba(255, 255, 255, 0.09)` | `rgba(15, 23, 42, 0.08)` |
| `controlHover` | `--qcli-control-hover` | Inputs and secondary buttons on hover | `rgba(255, 255, 255, 0.14)` | `rgba(15, 23, 42, 0.14)` |
| `field` | `--qcli-field` | Background of text fields, selects and editors | `rgba(255, 255, 255, 0.05)` | `#ffffff` |
| `fieldBorder` | `--qcli-field-border` | Border of text fields, selects and editors (keep it at 3:1 against the field and the page) | `#7a8393` | `#767f8d` |
| `border` | `--qcli-border` | Borders and dividers | `#2c3648` | `#ced4de` |
| `overlay` | `--qcli-overlay` | Backdrop behind dialogs | `rgba(0, 0, 0, 0.6)` | `rgba(17, 24, 39, 0.5)` |
| `heading` | `--qcli-heading` | Headings and values | `#ffffff` | `#0b1220` |
| `text` | `--qcli-text` | Body text | `rgba(255, 255, 255, 0.87)` | `#172033` |
| `muted` | `--qcli-muted` | Secondary text and labels | `rgba(255, 255, 255, 0.66)` | `#3b4658` |
| `subtle` | `--qcli-subtle` | Hints, placeholders, timestamps | `rgba(255, 255, 255, 0.54)` | `#515b6b` |
| `success` | `--qcli-success` | Success states | `#42ba53` | `#15682d` |
| `warning` | `--qcli-warning` | Warning states | `#f08a42` | `#993d00` |
| `error` | `--qcli-error` | Errors and destructive actions | `#fa7d77` | `#ab1c26` |
| `info` | `--qcli-info` | Informational states | `#5ea9ff` | `#0856b4` |

## Name and icon

By default the Console is "Qodalis Cli Admin" with the Qodalis Solutions logo. An application that ships it
under its own name sets `set_branding()`:

```python
CliAdminBuilder().set_branding({
    "name": "RateBell",          # browser tab, sidebar, sign-in page
    "icon_url": "/favicon.svg",  # http(s) URL, root-relative path or base64 data:image URL
    "cli_name": "RateBell CLI",  # the terminal's welcome banner
})
```

Anything left unset keeps the Qodalis default. The terminal's copyright line, docs link and `version` stay Qodalis
CLI's. The values are served with the color scheme at `/qcli/admin/theme.json`; `set_branding()` raises
`ValueError` on an invalid value.

## Dependencies

- `PyJWT>=2.0.0`
- `fastapi>=0.100.0`
- `psutil>=5.9.0`

## Terminal commands

The plugin brings the `admin` command (registered by `mount_plugin`, which also lets the module registry filter the executor). It reads the same services as the admin routes.
On a protected server every sub-command needs `admin:access`; `admin logs` also needs `logs:read`, `admin console
install|update|remove` also `console:install`, `admin plugins install|update|remove` `plugins:install`, `admin restart` (but not `admin restart status`) `server:restart`. Server settings are
the core [`config`](../../README.md#config-providers) command; a Console plugin's settings are changed after its install with
`config set console-plugins.<id>.<key> <value>` (`config:write`). Lists take `--json` (the payload of the matching route). Every sub-command
writes output v2: typed tables and key-values (statuses, dates, durations, numbers), callouts, progress for installs
and checks, and follow-up actions (a row opens its detail command); an older web CLI or MCP gets the same information
as text and tables. Commands that remove or stop something ask first (`--yes` / `-y` answers; where the command
cannot ask, MCP or a script, it ends with exit code 1 and asks for `--yes`). `admin updates` needs `updates:read` or
`plugins:install`, like `GET /updates`. `admin dashboard ...`, the command's name before the rename, is an alias of `admin console ...`.

Everything the Console's plugin pages do has a command: the module list and toggle (`admin plugins`, `show`,
`enable`, `disable`), a plugin's page (`admin plugins show`), the dependency graph (`deps`), the plugin store's server
plugins (`search`, `info`, the plan before `install`/`update`/`remove`, `installed`), its Console plugins (`admin
console ...`, `config` for their settings), and the Updates tab (`admin updates [check]`).

| Command | Permission | Does |
|---|---|---|
| `admin`, `admin status [--json]` | `admin:access` | Server package and version, platform, uptime, memory, CPU, connections, commands, jobs, features (`GET /status`) |
| `admin status --history [--minutes 60] [--json]` | `admin:access` | Summary of the status samples of the last minutes (1-1440): count, min/avg/max memory and CPU, peak connections (`GET /status/history`) |
| `admin plugins`, `admin plugins list [--json]` | `admin:access` | Command modules: id, name, version, enabled or disabled, commands; each row opens `admin plugins show <id>` (`GET /plugins`) |
| `admin plugins show <id> [--json]` | `admin:access` | One plugin as its Console page shows it: version, status (with a callout when it needs configuration, other plugins or a restart, or failed), source, package, module state and commands, settings provider, requires, required by, install record; actions Configure (`config get <provider>`), Enable/Disable, Dependencies, Restart, Remove (`GET /plugins/{id}`, `/plugins/installed`, `/server/marketplace/installed`) |
| `admin plugins enable <id> [--json]`, `admin plugins disable <id> [--yes] [--json]` | `admin:access` | Turns a module's commands on or off, like `POST /plugins/{id}/toggle` but idempotent (`... is already enabled.`); disabling asks first; the `admin` module itself cannot be disabled from the terminal |
| `admin plugins search [<query>] [--platform this\|all\|node\|python\|dotnet] [--json]` | `admin:access` | The plugin store's server plugins: plugin, this server's package, version, platforms, publisher, verified, status (installed, update available, installable, blocked, in code) and why; each row opens `admin plugins info <name>` (`GET /server/marketplace/plugins`) |
| `admin plugins info <name> [--json]` | `admin:access` | One server plugin of the plugin store: package, latest, installed, status, publisher, platforms, and this server's versions with the server range each needs, what it requires, whether it may be installed (`GET /server/marketplace/plugins/{name}`) |
| `admin plugins installed [--json]` | `admin:access` | The server plugins installed from the plugin store: package, version, update available, status (loaded, pending restart, needs configuration, failed with its error, removed), when and by whom; callouts for the ones needing settings or a restart |
| `admin plugins deps [<id>] [--json]` | `admin:access` | Plugin dependencies: what a plugin requires (a status per line) and what requires it; without an id, every plugin with dependencies and the problems (`GET /plugins/dependencies`) |
| `admin plugins install <name>[@version] [--no-deps] [--dry-run] [--yes] [--json]` | `admin:access`, `plugins:install` | Shows the plan when other plugins come with it (`GET /server/marketplace/plan`), asks (default yes), then installs this server's package with the API's checks, and the plugins it requires first (`--no-deps`: alone); it runs after a restart (`POST /server/marketplace/installed`). `--dry-run`: the plan only (exit 1 when it cannot be done) |
| `admin plugins update <name>[@version] [--force] [--dry-run] [--yes] [--json]` | `admin:access`, `plugins:install` | The plan, a confirm (default yes), then the newest compatible version or the one given, with what it requires; refused when installed plugins need the current version, unless `--force` (`PUT /server/marketplace/installed/{name}`) |
| `admin plugins remove <name> [--force] [--dry-run] [--yes] [--json]` | `admin:access`, `plugins:install` | The plugins that require it, then asks; refused while installed plugins require it, unless `--force` (which also answers the confirm); it runs until a restart (`DELETE /server/marketplace/installed/{name}`) |
| `admin updates [--json]` | `admin:access`, `updates:read` or `plugins:install` | The last update check: server and Console plugins from the plugin store, plugins added in code, the server package, each with the command (or the install line) that updates it (`GET /updates`) |
| `admin updates check [--json]` | `admin:access`, `updates:read` or `plugins:install` | Checks the plugin store and PyPI now, then lists the updates (`POST /updates/check`) |
| `admin clients [--json]` | `admin:access` | Connected WebSocket clients: id, type, connected since, address (`GET /ws/clients`) |
| `admin logs [--level warn,error] [--search <text>] [--service <source>] [--since 5m\|1h\|7d\|<ISO date>] [-n 50] [--json]` | `admin:access`, `logs:read` | The newest matching log entries (1-1000), oldest first, as a table time, level, source, message (`GET /logs`) |
| `admin console`, `admin console list [--json]` | `admin:access` | The Console plugins installed from the plugin store: page id, package, version, update available, when and by whom (`GET /console/marketplace/installed`) |
| `admin console search [<query>] [--json]` | `admin:access` | The plugin store's Console plugins: package, version, publisher, verified, status and why, a missing server plugin (`GET /console/marketplace/plugins`) |
| `admin console info <name> [--store] [--json]` | `admin:access` | An installed plugin: page, files, and its settings with their values, defaults and rules; `--store`: the plugin store's entry and versions, installed or not (`GET /console/marketplace/plugins/{name}`) |
| `admin console config <name> [--json]` | `admin:access` | Its settings and values, where they live (provider `console-plugins`, section `<id>`) and the `config set` that changes one (`GET /console/marketplace/installed/{name}/config`) |
| `admin console install <name>[@version] [--config '<json>'] [--json]` | `admin:access`, `console:install` | Installs the newest version this Console runs, or the one given, with values for its settings, with the API's checks (`POST /console/marketplace/installed`) |
| `admin console update <name> [--config '<json>'] [--json]` | `admin:access`, `console:install` | Updates to the newest version, reporting the settings it drops (`PUT /console/marketplace/installed/{name}`) |
| `admin console remove <name> [--yes] [--json]` | `admin:access`, `console:install` | Asks, then removes the page, its files and its settings (`DELETE /console/marketplace/installed/{name}`) |
| `admin restart [--yes] [--reason <text>]` | `admin:access`, `server:restart` | The changes waiting for a restart and the mode, then asks `Restart the server now?` (`--yes` / `-y` answers it; where the command cannot ask, MCP or a script, it ends with exit code 1 and asks for `--yes`); restarts the server like `POST /server/restart` (audited with `via: command`) |
| `admin restart status [--json]` | `admin:access` | Start time, restart mode and supervisor (or why it cannot restart), the pending changes (`GET /server/restart`) |

On a server without the users plugin, `/execute` is open, and so are these commands. To follow the log live, use
`server logs` of the web CLI plugin `@qodalis/cli-server-logs` (the `/ws/v1/qcli/logs` socket, `logs:read`).

```text
$ admin status
Server       qodalis-cli-server 1.0.0b31
Platform     python 3.13.1 (Linux 6.8.0)
Uptime       2h 5m
Started      2 hours ago
Memory       84.2 MB (process) · machine 9.8 GB of 16 GB used (61%)
CPU          1.3%
Connections  2 WebSocket, 0 shell
Commands     41
Jobs         1
Features     [filesystem] [jobs] [audit]
1 History · 2 Logs

$ admin status --history --minutes 15
Last 15 min
Samples   60
Interval  15 s
From      15 min ago
To        just now
Memory    min 80.1 MB  avg 82.4 MB  max 85.3 MB
CPU       min 0.2%  avg 1.1%  max 5.4%
Peak      3 WebSocket, 1 shell

$ admin plugins
ID         Name       Version  Status      Commands
weather    weather    1.0.0    ● enabled          1
databases  databases  1.0.0    ● enabled          1
admin      admin      1.0.0    ● enabled          1

$ admin plugins show weather
🔌 weather 1.0.0
Source    code
Module    ● enabled
Commands  [weather]
Settings  none
Required by  none
1 Disable

$ admin plugins disable weather
? Disable weather? Its 1 command is refused until it is enabled again. (y/N) y
Disabled weather (1 command).

$ admin logs --level warn,error -n 2
Last 2 of 7 entries
Time                 Level    Source  Message
2026-11-25 10:01:12  ● WARN   jobs    cleanup took 12 s
2026-11-25 10:03:40  ● ERROR  db      connection timeout

$ admin console search
Package                       Version  Publisher  Verified  Status         Detail
@qodalis/console-module-jobs  1.1.0    @qodalis   ✓         ● installable
@acme/cli-dashboard-tickets   2.0.0    @acme      ✗         ● blocked      unverified publisher

$ admin console install @qodalis/console-module-jobs@1.0.0
✓ Installed @qodalis/console-module-jobs@1.0.0: the Console page "Jobs" (/x/jobs).
1 Info

$ admin console
1 Console plugin(s) from https://plugins.qodalis.com (install: verified)
ID    Package                       Version  Update  Installed      By
jobs  @qodalis/console-module-jobs  1.0.0    ✓       2 minutes ago  admin
1 Update @qodalis/console-module-jobs

$ admin console update @qodalis/console-module-jobs
✓ Updated @qodalis/console-module-jobs from 1.0.0 to 1.1.0.

$ admin console install @acme/cli-dashboard-tickets --config '{"refreshSeconds":1,"mode":"huge"}'
Error: validation failed
  refreshSeconds: must be at least 5
  mode: must be one of: compact, full

$ admin console install @acme/cli-dashboard-tickets --config '{"refreshSeconds":60}'
✓ Installed @acme/cli-dashboard-tickets@1.0.0: the Console page "Tickets" (/x/tickets).
1 Settings · 2 Info

$ admin console config @acme/cli-dashboard-tickets
🔑 @acme/cli-dashboard-tickets settings
Key             Value              Type      Default            Rule                  Changed
refreshSeconds  60                 number    30                 min 5; max 3600       ✓
columns         ["name","status"]  string[]  ["name","status"]                        ✗
mode            compact            enum      compact            one of compact, full  ✗
ℹ Changing them
  They live in the config provider console-plugins, section tickets (version 1): config set
  console-plugins.tickets.<key> <value> changes one, config reset console-plugins.tickets.<key> restores its default.
1 Show in config · 2 Change

$ config set console-plugins.tickets.mode full
Updated console-plugins.tickets.mode = full (version 2)

$ admin console update @acme/cli-dashboard-tickets --config '{"theme":"dark"}'
Updated @acme/cli-dashboard-tickets from 1.0.0 to 2.0.0.
⚠ Settings dropped (the new version no longer accepts them): refreshSeconds, mode
1 Settings

$ admin console remove @qodalis/console-module-jobs
? Remove the Console plugin @qodalis/console-module-jobs@1.1.0 (the page jobs) and its settings? (y/N) y
Removed @qodalis/console-module-jobs@1.1.0 (the page jobs).

$ admin console install @acme/cli-dashboard-tickets
Error: publisher not verified

$ admin restart
1 change(s) take effect after a restart
Change              Source  Since
CORS: Mode changed  config  2 min ago
Mode  self (starts itself again)
? Restart the server now? (y/N)

$ admin restart --yes --reason "apply CORS"
⚠ Restarting the server to apply 1 pending change(s) (self mode)
  The connection drops and comes back once it runs again.

$ admin restart status
Running since  5 min ago
Mode           exit (exits for docker to start it again)
Supported      ✓
No changes are waiting for a restart.
```

Server plugins (the restart between the two `admin plugins installed`):

```text
$ admin plugins search
Plugin   Package                            Version   Platforms             Publisher  Verified  Status         Detail
weather  qodalis-cli-server-plugin-weather  1.0.0b31  python, node, dotnet  qodalis    ✓         ● installable
users    qodalis-cli-server-plugin-users    1.0.0b31  python, node, dotnet  qodalis    ✓         ● installable
kanban   (not for python)                             node                  acme       ✗         ● blocked      not available for python

$ admin plugins install store --dry-run
Plugin    Action      Version  From  Detail
store     ● install   2.0.0
contacts  ● install   1.3.0          required by store (>=1.2)
ℹ The plan can be carried out
  Nothing was changed (--dry-run).

$ admin plugins install weather@1.0.0b30
? Install weather 1.0.0b30? (Y/n)
✓ Installed weather: qodalis-cli-server-plugin-weather==1.0.0b30.
⚠ Restart required
  Restart the server to apply it: admin restart (or the Console).
1 Restart

$ admin plugins install admin
✗ Error: needs setup in code: hosts the Console and the plugin store itself: mount it in code (CliAdminBuilder)

$ admin plugins installed
1 server plugin(s) from https://plugins.qodalis.com (install: verified)
Plugin   Package                            Version   Update  Status     Error  Installed     By
weather  qodalis-cli-server-plugin-weather  1.0.0b30  ✓       ● pending         1 minute ago  anonymous
⚠ Restart required
  weather: Restart the server to apply it: admin restart (or the Console).
1 Update weather · 2 Restart

$ admin plugins update weather
? Update weather from 1.0.0b30 to 1.0.0b31? (Y/n)
✓ Updated weather from 1.0.0b30 to 1.0.0b31.
⚠ Restart required
  Restart the server to apply it: admin restart (or the Console).
1 Restart

$ admin plugins remove weather
? Remove the server plugin weather 1.0.0b31? (y/N) y
Removed weather (qodalis-cli-server-plugin-weather==1.0.0b31).
⚠ Restart required
  Restart the server to apply it: admin restart (or the Console).
1 Restart

$ admin updates
Last checked  10 minutes ago
Updates       1
Kind           Name     Package                            Current   Latest    Update with
server plugin  weather  qodalis-cli-server-plugin-weather  1.0.0b30  1.0.0b31  admin plugins update weather
1 Check now
```

Python differs from Node in two texts: a server plugin's package and version read `<package>==<version>` (pip's
notation, as `admin plugins install name==version` accepts), and the plugin store's `needsConfiguration` (the settings
a plugin needs once installed) shows in the Detail of an installable plugin (`then set <keys>`) and, after an install
or update, as the info line `Settings to fill in after the restart: <keys> (config, or the Console).`

## Renamed from "dashboard"

The admin UI was the "admin dashboard" before it became the **Qodalis Console**. Everything named after the dashboard
keeps working; new code uses the new names. The wire behaviour is the same as the Node and .NET servers'.

| Old | New | Old name afterwards |
|---|---|---|
| `GET /api/v1/qcli/dashboard/extensions`, `/api/v1/qcli/dashboard/marketplace/*` | `/api/v1/qcli/console/...` | served too, with the same route permissions (401/403 alike) |
| permission `dashboard:install` | `console:install` | equivalent wherever a permission is checked or granted (users' groups, API tokens, a host's auth adapter, `dashboard:*` / `console:*`, event audiences); session lists include `console:install` for holders of either; the 403 names `console:install` |
| event `dashboard:extensions-changed` | `console:extensions-changed` | both published, same payload |
| config provider `dashboard-plugins` | `console-plugins` ("Console plugins") | an alias; saved values copied once |
| `<data_dir>/dashboard-plugins/` | `<data_dir>/console-plugins/` | moved on the first start (an explicit `dir` is used as given) |
| audit events `dashboard.plugin.install|update|remove` | `console.plugin.*` | old entries stay as written |
| `admin dashboard ...` | `admin console ...` | an alias of the command |
| `@qodalis/cli-dashboard-module-<id>` | `@qodalis/console-module-<id>` | recognised everywhere (same page id); an install under the old name is updated to the new package |
| `@qodalis/cli-server-dashboard` | `@qodalis/console` | looked up after the new name (npm and sibling repo `cli-server-dashboard`) |
| updates result `dashboardPlugins` | `consolePlugins` | both sent, the same list; update items keep `kind: "dashboard"`, notification keys `update:dashboard:<pkg>` unchanged |
| plugin store info `dashboardApi` | `consoleApi` | both sent; records are read as `consoleApi`, else `dashboardApi` |
| bundled folder `dashboard/`, script `copy_dashboard.py` | `console/`, `copy_console.py` | none (internal) |

Python: every renamed name keeps its old one as a deprecated alias, without a runtime warning
(`DashboardMarketplace`, `DashboardMarketplaceOptions`, `DashboardMarketplaceError`, `DashboardPluginsConfigProvider`,
`create_dashboard_marketplace_router`, `DASHBOARD_API_VERSION`, `compare_dashboard_plugin_versions`,
`dashboard_plugin_id`, `parse_dashboard_plugin_config`, `resolve_dashboard_dir`, ...), and the old modules
(`qodalis_cli_admin.services.dashboard_marketplace`, `.services.dashboard_plugin_config`,
`.controllers.dashboard_marketplace_controller`, `.dashboard_resolver`) re-export the new ones. `set_dashboard_path`
calls `set_console_path`; the plugin has `console_prefix` / `console_app` and, with the same values,
`dashboard_prefix` / `dashboard_app`; `UpdateCheckerDeps(dashboard=...)` still works. Three old constants keep their
old values because they name what is still published or accepted: `DASHBOARD_EXTENSIONS_CHANGED_EVENT`
(`dashboard:extensions-changed`), `DASHBOARD_PLUGINS_CONFIG_PROVIDER_ID` (`dashboard-plugins`) and
`DASHBOARD_INSTALL_PERMISSION` (`dashboard:install`); `DEFAULT_DASHBOARD_PLUGINS_DIR` is the old folder.

## License

MIT

## Health

The update check is also the check of what it reads: `plugin-store` (the Plugin store, description its URL) and `pypi-registry` (the PyPI registry) are listed in the server's health list at start, `unknown` until the first check, `ok` after a check that read them, `failing` after one that could not (the error is the entry's `lastError`).
