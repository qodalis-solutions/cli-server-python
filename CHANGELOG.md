# Change Log

Notable changes to the Python CLI server packages (`qodalis-cli-server`, `qodalis-cli-server-abstractions`,
`qodalis-cli-server-plugin-*`). Every package shares one version with the .NET and Node servers (`1.0.0b19` is
PEP 440 for `1.0.0-beta.19`).

## Unreleased

- **Events: envelope and catalog** (prerequisite of the flows plugin, spec web-cli `docs/superpowers/specs/2026-12-24-flows-and-events-design.md`): `CliEvent` gains `id` (UUID v4), `source` (`core` by default), `correlation_id`, `causation_id` and `hops` (0); `publish(type, data=None, audience=None, *, options=None)` takes them as `CliEventPublishOptions`. The flat WebSocket message does not change. Plugins declare their events (the plugin result's `events`: `CliEventDeclaration(type, description, group, permission, schema, sample)`) into `CliEventCatalog` (plugin service `events.catalog`); declaring one type from two sources fails the mount. New: `GET /api/v1/qcli/events/catalog` (paged, `q`; `events:read`), the `events` command (`events catalog`, `events publish <type> [--data <json>]`) and the permissions `events:read` and `events:publish` (group Events). The bus a plugin receives stamps the plugin's id (its distribution) as `source` (`cli_event_bus_with_source(bus, source)`), `events publish` uses `manual`, the host's own `event_bus` stays `core`. The core and the jobs, users, audit, admin, messaging, reports, docker and databases plugins declare their events (`reports.schedules.changed` and `session-kicked` stay internal).

## 1.0.0b55

- **Admin and portal theme: the Console's `field` and `fieldBorder` tokens** (Console 1.0.0-beta.46): the admin plugin's `theme` option (`set_theme`) and the portal's accept the two new tokens (background and border of text fields, selects and editors; `--qcli-field`, `--qcli-field-border`) and return them in `theme.json`. The admin plugin embeds Console 1.0.0-beta.46: light and dark themes that pass WCAG AA (new default colors, listed in the admin README), clearer form fields, a new sign-in page and a readable terminal (qodalis-console#98).

## 1.0.0b54

- **Identity plugin** (`qodalis-cli-server-plugin-identity`, new; first slice of cli-server-python#114): sign in to the server with an external provider, on top of the users plugin. A provider contract (`ICliIdentityProvider`: `authorize_url`, `profile`, `configured`, `enabled`), the builder `CliIdentityBuilder` (`set_public_url`, `set_secret`, `allow_sign_up(groups=...)`, `link_by_email`, `allow_email_domains`, `password_sign_in`, `on_sign_up`, `allow_return_origins`, `set_store`, `add_provider`), and the flow routes under `/api/v1/qcli/identity`: `GET /providers`, `GET /{provider}/start` and `/callback` (state and PKCE S256 in an AES-256-GCM sealed `qcli_identity` cookie, byte-compatible with the Node server's; the session token travels in the redirect's fragment `#token=`), `GET /links`, `POST /link-intents` (link mode: sealed, stateless 120 s intents), `POST /links/confirm` (the callback in link mode only proves the account and redirects with `identity=confirm` and a sealed code; the signed-in Console confirms, so a forged callback cannot link an account: no login CSRF), `DELETE /links/{provider}` (409 `last_sign_in_method`, checked and deleted atomically), and the administrator's `GET|DELETE /users/{id}/links`. Link intents, confirmation and the own unlink need a session (API tokens are refused), the administrator's unlink respects the users routes' "can act on" rule, `returnTo` never points under `/api`, and the placeholder email of a sign-up is `<name>@<provider>.users.invalid`. Sign-up is off by default, linking by email is off by default (only a provider-verified email ever counts), names are made unique (`-2`, `-3`), `returnTo` is checked at start and again at callback, and every step is audited (`identity.signIn`, `identity.signUp`, `identity.link`, `identity.unlink`, `identity.failed`). Settings in the config provider `identity` (sign-up, groups, link by email, email domains, password sign-in); the terminal command `identity providers|links|unlink`. Links live in memory (the Python users plugin has no database store); a store of your own implements `ICliIdentityStore`. The plugin starts no routes when the users plugin is in guard-only or external-auth mode. A provider added after the plugin was mounted opens its public `start` and `callback` routes on the server's live `public_cli_routes` (no core change).
- **Identity GitHub plugin** (`qodalis-cli-server-plugin-identity-github`, new): "Continue with GitHub" (OAuth authorization code with PKCE, primary verified email only, optional `allowedOrganizations` checked with `GET /user/orgs`, GitHub Enterprise through `base_url` and `api_url`); the access token is used for the calls of the callback and dropped. Settings in the config provider `identity-github` (`clientId`, `clientSecret`, `enabled`, `allowedOrganizations`). Each provider is its own plugin; the entries load users, identity (72), then the providers (73).
- **Users plugin**: `auth_service.create_session_for(user_id, metadata)` (the session a password login creates, without a password), `auth_service.has_password(user_id)`, the sign-in policy hook `auth_service.set_sign_in_policy(...)` (`POST /sessions` answers 403 `password_sign_in_disabled` after a verified password when the identity plugin turned the password form off; members of `admin` are exempt), a user without a password may set one without `currentPassword`, `UsersApiError` and the error answers carry an optional `code` (`{ error, code }`; answers without one are unchanged), `CliUsersPlugin.external_auth` and `.options`, and the audit entry of a password login now carries `details` `Login successful`.
- **Users plugin: a permission to use the server** (`set_server_access_permission(name)`, the `serverAccessPermission` setting of the `users` config provider, changeable at run time): when set, a signed-in account (session or `cli` API token) without that permission is refused on every route and socket the plugin protects, with 403 `{"error": "forbidden: this account cannot use this server", "code": "server_access"}` (sockets close 4403 with that text), except the self-service routes: `GET /auth/me` (which gains `serverAccess` when the option is set), sign-out, the account's own password, its own API tokens, the identity plugin's link routes, and routes registered with `result.add_self_service_route(method, path)` (or a plugin's `self_service_routes`, `"METHOD /path"` entries under its own mount). Order of checks: sign-in, password change, server access, the route's own permission. Open events, logs, shell and plugin sockets are closed (4401 `permission removed`) when the account loses access; members of the group `admin` always have access, `host` tokens are never subject to the rule, and a caller cannot set a value they do not hold (the setting lives in the `serverAccess` section). The Console's admin plugin answers `HEAD /auth/me`, and serves everything under `/qcli/admin` with `Content-Security-Policy: frame-ancestors 'self'` and `X-Frame-Options: SAMEORIGIN` (`CliAdminBuilder().set_allow_framing([origins])` replaces `'self'` with `'self' <origins>` and drops `X-Frame-Options`). Driver: the Plugin store's publishers (cli-marketplace#14). Spec: `web-cli/docs/superpowers/specs/2026-12-24-server-access-permission-design.md`.
- **Console 1.0.0-beta.45**: the admin plugin serves it.

## 1.0.0b53

- **Reports link secret shared** (cli-server-node#139): when no `link_secret` is configured, the generated secret is kept once in the SQL store (table `ReportSettings`, key `reports.linkSecret`, created by the store's migration 3 on start), so an API and its workers sign and check the same links. An existing `link-secret` file in the state directory seeds it; the memory store keeps a per-process secret as before.

## 1.0.0b52

- **Reports definition sources**: where report definitions come from, configuration, files and globs, a drop-in directory, embedded/package reports, https URLs with refresh, and custom sources, in `code` and `seed` modes, with reload, conflict handling, startup errors and attention items. `reports origins` in the terminal, MCP `reports_origins`, `GET /reports/definition-sources` and a reload route. Settings `definitionFiles`, `definitionDirectory`, `definitionUrls`, `definitionUrlToken` and `definitionMode`; reports carry `originSource`, `originTitle` and `originDetail`.
- **Work handed to the worker** (cli-server-node#137): exports in a format only a worker has and run-now from an API process are queued: 202, `GET /reports/runs/{runId}`, `reports run-status` in the terminal, MCP `reports_run_status`, and `queuedFormats` plus `timeoutSeconds` in the capabilities. The API and the worker must share `filesDir`. Store schema: the runs table gets a `Worker` column and there is a new `ReportWorkers` table, created by the SQL store's own migration on start.
- **URL fetches** are pinned to the checked address (DNS rebinding) and more private ranges are refused, also for `reports import --url`.
- **Reserved report ids**: `runs` and `definition-sources`.
- **Console 1.0.0-beta.44**: the admin plugin serves it and the plugin pages embed `@qodalis/console-module-reports`.

## 1.0.0b51

- **Reports plugin** (`qodalis-cli-server-plugin-reports`, `-reports-xlsx`, `-reports-pdf`): reports as data, built from datasets and blocks (stats, tables, charts, text) over pluggable data providers (the `data-explorer` and `code` providers are built in, custom providers can be registered), with a visual query builder next to raw queries, typed parameters with presets and a `from..to` range, every export format (CSV, JSON, HTML, SVG, Excel with typed cells, PDF and PNG), signed download links, schedules with time zones whose results are delivered by a hook or through messaging (as attachments), the `reports` terminal command (read, a `create` wizard and flag grammar, edit, import, duplicate, preview, schedules), MCP tools to author, preview and run reports, and a Console page (Console 1.0.0-beta.43). Storage: a memory store and a SQL store with migrations (`qcli-reports`; Postgres, MySQL, SQL Server, SQLite). The jobs, audit and users plugins ship their own reports.
- **Prerequisites that landed with it**: a data explorer service for plugins (sources with dialect and schema, read-only execute), named `@param` binding in the data explorer SQL sources, messaging attachments (size and count limits, provider capability), a time zone for the template `date` filter, a jobs cron `timeZone` (IANA, evaluated in that zone), and plugins adding fields to `/capabilities`.
- **Jobs**: `activeRuns` in job info, the runs holding a slot (before their first attempt, between retries), counted by the running filter (cli-server-dotnet#166).
- **Forwarded headers**: honoured only when the proxy is trusted (`trust_proxy`), and the request origin now reaches terminal commands and MCP tools (absolute links).
- **Console 1.0.0-beta.43**: the admin plugin serves it and the plugin pages embed `@qodalis/console-module-reports`.

## 1.0.0b50

- **Content**: comments carry the author's picture, `authorAvatarUrl` on the public and admin comment answers, resolved by an optional host hook `author_avatars(user_ids)` (sync or async, user id to URL) on the content builder, called once per list with the page's distinct author ids (a raising hook is logged and the comments are answered without pictures).

## 1.0.0b49

- **Server health** (spec web-cli `docs/superpowers/specs/2026-12-17-server-health-design.md`): `/status` carries the app's name, version and build time (host option or `QCLI_APP_VERSION` / `QCLI_APP_BUILT_AT`); a registry of the outside services the host depends on (report OK or failure; `GET /status/services`); a server-side **needs attention** list (`GET /attention`, the `attention` command) that plugins and the host contribute to, with failing outside services and failing jobs built in.
- **Console 1.0.0-beta.42**: the Overview shows the app, the outside services and the server's attention items.

## 1.0.0b48

- **Content, one article per address**: imported and edited articles store `sourceUrl` in a canonical form (https, lower-case host, single slashes, no fragment; `canonicalSourceUrl` / `ContentUrls.Canonical` / `canonical_source_url` exported) and the importer's dedupe and the 409 check compare canonical forms, also matching addresses stored before this version (spec web-cli `docs/superpowers/specs/2026-12-17-content-url-identity-design.md`).

## 1.0.0b47

- **Content**: `importOnStart` runs each source's import shortly after start instead of a full interval later; comment list answers send `Vary: Authorization, Cookie` (spec web-cli `docs/superpowers/specs/2026-12-16-content-import-on-start-design.md`).
- **Jobs**: a job registered after the scheduler started honours `runOnStart`, as at start.

## 1.0.0b46

- **Content, who comments**: a `commenter` option lets the host say who the caller of the public comment routes is (`{ userId, name }`, or none when signed out), for sites whose readers are not CLI users; the name is the public author name, so an account's email never has to be shown. Without it nothing changes (spec web-cli `docs/superpowers/specs/2026-12-16-content-commenter-design.md`).

## 1.0.0b45

- **Content, public comments**: each comment carries `mine` (the signed-in caller wrote it) and `editableUntil` (when the author's edit window ends, null when not theirs or editing is off); every error answer carries a stable `code` to translate by (`sign_in_required`, `comment_body_invalid`, `edit_window_over`, ...; spec web-cli `docs/superpowers/specs/2026-12-16-content-public-comments-design.md`). Reporting a comment needs sign-in unless guests are allowed.

## 1.0.0b44

- **Console 1.0.0-beta.41**: the admin plugin serves it (the content Sources form edits the new import options; source badges on the article lists).
- **Content: source import options** (spec web-cli `docs/superpowers/specs/2026-12-16-content-import-options-design.md`): a source takes `excludeUrlPatterns` (links containing an entry are skipped, max 20), `maxAgeDays` (older items are skipped), and the display fields `shortName`, `color` (`#rrggbb`), `website` and `group` (sources with one group are language variants of one publication); code sources (`add_source`) take the same fields. `published_at` is never later than the import time; skipped items are not stored. With `allowImages` an item without an enclosure image takes the first absolute `<img>` of its description or content.
- **Content: import hook and background option**: `on_import(ctx)` (sync or async) runs for every new item before it is saved (`ctx.terms`, `ctx.categories` and `ctx.skip` are mutable; an exception fails that item only and is reported in the source's last error). `background=False` registers no import or scheduled-publish jobs in a process, so another process on the same store runs them; "fetch now" still imports inline.
- **Content: public API**: articles carry a `source` block (`id`, `name`, `shortName`, `color`, `website`; also on the admin article list); `GET articles` takes several comma-separated values per taxonomy key (`taxonomy.currency=MDL,EUR`), `match=any|all` (400 otherwise) and `languageFallback=<lang>` together with `language` (per source group: the sources in `language`, else in `languageFallback`, else the first by id; a source without a language never matches either). The storage column of `group` is `GroupKey`.

## 1.0.0b43

- **Console 1.0.0-beta.40**: the admin plugin serves it (Content and Messaging pages, paging on every list, Save disabled while a form is invalid).
- **Pagination on every list** (spec web-cli `docs/superpowers/specs/2026-12-15-pagination-everywhere-design.md`): users, sessions, groups, tokens, `fs/ls`, commands, connected clients, Docker lists, notifications, jobs, run log lines, audit, data explorer schema and database migrations take `page` (≥ 1) and `size` (1..100, default 20; anything else is 400 `{ error, field }`) and answer `{ items, total }`, with the filters applied on the server before paging; without `page` every existing endpoint answers as before. New counting endpoints: `GET /users/stats`, `GET /jobs/facets`, `GET /audit/stats` (counted in the store over the whole range), and a paged `GET /jobs/executions` (`runStatus`, `jobState`, `byStatus`; `jobs.filters` in `/capabilities` lists them). Deleting runs with an unknown, repeated or comma-separated `status` is refused instead of deleting every finished run. Run status is written `timed_out` everywhere.
- **Messaging plugin** (`qodalis-cli-server-plugin-messaging`, `qodalis_cli_messaging`, new; design `web-cli/docs/superpowers/specs/2026-12-14-messaging-plugin-design.md`, issue #112) with the provider packages `qodalis-cli-server-plugin-messaging-smtp` (aiosmtplib), `-resend`, `-fcm` and `-telegram` (httpx, injectable client). `ICliMessaging.send` (`context.services.get("messaging")`) queues, retries (first try + 5 retries per provider: 30 s, 2 m, 10 m, 30 m, 2 h, Retry-After honoured) and fails over between providers on an asyncio worker (claim by conditional update, stuck `sending` rows requeued every minute); idempotency keys (24 h; push and chat split per recipient with `#2`, `#3` keys), `sendAt`, suppression list (bounce, complaint, invalid, manual, unsubscribe) fed by hard bounces, complaints and refused addresses, per-recipient rate limit, templates per key, channel and language with a safe renderer (`{{ }}`, `{{{ }}}`, `if`/`else`, `each`, filters `number`, `date`, `upper`, `lower`; the shared vectors pass) with overrides, versions, fallback `pt-BR` to `pt` to `en`, preview and test send, signed unsubscribe links (GET asks, POST unsubscribes, RFC 8058 one-click) and `List-Unsubscribe` headers on marketing email, provider webhooks (Resend: Svix signature), stored providers with AES-256-GCM sealed secrets (`enc1:`), masked in every response, endpoint changes needing the secrets again, personal data masked without `messaging:manage`. The API `/api/v1/qcli/messaging` (`messaging:send|read|manage|admin`), anonymous `/api/qcli/messaging` (webhooks, unsubscribe), event `messaging:status`, daily job `messaging-cleanup`, terminal `messaging`, MCP tools `messaging_*`, the Console's Messaging page. In memory or in a database of the databases plugin (tables `QcliMessage*`, migration source `qcli-messaging`). Provider packages register their types by themselves (entry point group `qodalis_cli.messaging.providers`).
- **Content plugin review round**: feeds are parsed with expat (DOCTYPE read past, declared entities refused, any encoding), SSRF guard with pinned connections and a whole-download deadline, atomic report counts and targeted comment updates, screened author edits, column limits (URLs 700), public `HEAD`, `no-store` on writes and errors, feed options `publicApiBaseUrl`, `feedTitle`, `feedDescription`, `cacheSeconds`, `scheduler.unregister` in the jobs plugin.
- **Content plugin** (`qodalis-cli-server-plugin-content`, `qodalis_cli_content`, new; design `web-cli/docs/superpowers/specs/2026-12-14-content-plugin-design.md`, issue #102): articles and news links with slugs and old-slug redirects, statuses with scheduling (`content-publish-scheduled` job), categories (tree), tags, custom taxonomies, SEO fields and revisions (the last 50, restorable); feed importers (RSS 2.0, RSS 1.0, Atom 1.0; one job `content-import:<id>` per source, dedupe and tombstones, approval, summary cut, images flag; the standard library's XML parser, documents with a DTD refused); comments with moderation (queue, word filter, link limit, guest rate limit, honeypot, reports, one level of replies, moderator notifications); permissions `content:read|write|publish|sources`, `comments:moderate`, `content:admin`; audit events `content.*`; the admin API `/api/v1/qcli/content`, the public API `/api/qcli/content/public` (anonymous, `ETag`/`max-age`, RSS and Atom feeds, sitemap), terminal `content`, MCP tools `content_*` and the Console's Content page (`@qodalis/console-module-content`, embedded like the others). In memory, or in a database of the databases plugin (tables `QcliContent*`, migration source `qcli-content`: PostgreSQL, MySQL, SQL Server, SQLite). `CliContentBuilder().use_database(databases, "main").public_base_url(...).add_source(...).build()`; added as a plugin its settings are `database`, `publicBaseUrl` and `cacheMaxAge`.
- **Server: extra routers and anonymous CLI-API paths for plugins**: a plugin may carry `extra_routers` (`(prefix, router)` pairs mounted next to its own) and `public_cli_routes` (paths ending in `/*` allowed, always under `/api/`) served without sign-in, any method, on a server protected by the users plugin (`CliServerResult.public_cli_routes`); a valid sign-in is still handed to the route, a bad one is anonymous.
- **Jobs: server-side filters** (qodalis-console#91): `GET /api/v1/qcli/jobs/stats` and `/executions` accept `search` (id, name, description, group), `status` (a job state: `all`, `active`, `running`, `paused`, `stopped`, `failing`; on `/executions` `running` and other values stay run statuses, on `/stats` anything else is 400 `INVALID_QUERY`), `search` also matches tags, `tag` and `group`, combined with AND and with `job`, so a host with hundreds of jobs needs no id list. `/capabilities` (both) announces `jobs: { filters: ["search", "status", "tag", "group"] }` when the jobs plugin is mounted (`CliJobsPlugin.job_filters`, `JOB_FILTERS`, `job_matches_search`, `job_matches_state`).

## 1.0.0b42

- The admin plugin embeds Qodalis Console 1.0.0-beta.39.
- **Weather: Open-Meteo instead of wttr.in** (design `web-cli/docs/superpowers/specs/2026-12-07-console-overview-plugin-settings-weather-design.md`, section 1): wttr.in answered 500 to every JSON request, so the commands and `GET /api/v1/qcli/weather/*` always failed. The plugin now geocodes the place (`geocoding-api.open-meteo.com`; `Paris, France` is a name and a qualifier matched against country, country code or region; `<lat>,<lon>` is not geocoded) and reads the forecast (`api.open-meteo.com`, no key). The output shapes are unchanged; conditions are WMO codes as text, numbers are rounded half away from zero, `observedAt` is Open-Meteo's observation time in UTC. A place that is not found is a 404 `{ "error": "place not found: <place>" }` from the API (the commands print it as `Error: failed to fetch weather data: place not found: <place>`); other failures stay 502. Cache unchanged (per place, 10 minutes, 100 places). The plugin's `fetch` (`set_fetch`, `WeatherModule(fetch=...)`) now takes a URL and returns its JSON; `map_weather` and `fetch_weather_data` are replaced by `map_current_weather`, `map_weather_forecast`, `fetch_weather_answer` and `fetch_json`. Fixtures and expected answers are the Node server's (`plugins/weather/fixtures`), replayed in the tests. Weather data by Open-Meteo.com (CC BY 4.0).
- **Console: the `console` config provider**: settings of the Qodalis Console for every user (title `Qodalis Console`, order 85, kept in the config store like `logs`). Section `navigation`, entry `hiddenPages` (`string[]`, default `[]`, at most 100 ids of 1 to 100 characters of `[A-Za-z0-9._-]`, line breaks refused): Console pages left out of the left menu; duplicates stay in the stored value and are removed when it is read. `GET /api/v1/qcli/console/extensions` (and `/dashboard/extensions`) adds `"menu": false` to the extensions in `hiddenPages` and nothing to the others, so the answer is unchanged when nothing is hidden. A change publishes `config:changed` (provider `console`, section `navigation`) like every config change.

## 1.0.0b41

- The admin plugin embeds Qodalis Console 1.0.0-beta.38 (the Docker page's Registries tab, actions on every list, Edit stack, stack logs).
- **Docker: registries, stack containers and the Console's lists** (section 14 of the Docker design): private registry logins kept in `<plugin data dir>/registries.json` (0600, atomic writes, normalized servers, at most 50, never answered, logged or audited): `GET|POST /admin/registries`, `PUT|DELETE /admin/registries/{server}`, `POST /admin/registries/{server}/test` (a login is checked with the engine's `POST /auth` first), commands `docker registries`, `docker login <server> [--username <u>]` (asks the password) and `docker logout <server>`, `X-Registry-Auth` on every Engine API pull and a `DOCKER_CONFIG` folder for compose `up`. Audit `docker.registry.add|update|remove|test`.
- **Docker: containers of stacks**: a container of a stack whose compose file the plugin does not manage can be edited (the spec read says `editable: true` and a `warning`; a recreate keeps its `com.docker.compose.*` labels); one of a managed stack still cannot (`container <name> belongs to stack <stack>; edit the stack`, `stackEditable`). `Stack` has `editable` and `reason`, and `configFiles`/`composeFile` never name the plugin's private files. `GET /stacks/{name}/logs` merges the logs of a stack's containers by time. The `config_files` label of a container (and of an event) that points into the private folder is answered as the managed file, or dropped. A compose `up` with logins gets `DOCKER_CONFIG/cli-plugins` linked to `$HOME/.docker/cli-plugins` so the compose plugin stays findable.
- **Docker: rules found in review of section 14**: a stack folder that is, contains or lies inside the server's or the plugin's data folder (device and inode, 4 levels, 2000 entries) is ignored (warning in the log); `PUT`/`DELETE /admin/stacks/{name}/compose` are refused for stacks with protected (409 `container <name> is protected`) or hidden containers (409 `stack <name> has containers this plugin may not change`); the registry of an image follows Docker's `splitDockerDomain` (an upper-case first part is a registry host); a recreate of an unmanaged stack's container drops `com.docker.compose.config-hash`; every stored password (clear and base64) is blanked in the compose output of a run with logins; stale `registries.json.*.tmp` files are removed on start. Documented: logins go to the engine of every pulling host (use TLS), and while a login exists `DOCKER_CONFIG` replaces the server user's `~/.docker/config.json` for compose runs.
- **Docker: volumes and networks**: `GET /volumes/{name}` has `containers`; `POST /admin/networks/{id}/connect|disconnect` (audit `docker.network.connect|disconnect`) and the commands `docker networks connect|disconnect`.

## 1.0.0b40

- **Docker: creating and editing containers** (section 13 of the Docker design): `POST /admin/containers` (a ContainerSpec; 202 with an operation of kind `container-create`: pull as asked, create, connect networks, start), `PUT /admin/containers/{id}` (kind `container-update`: the engine's in-place update for the restart policy and resource limits, otherwise a recreate under the same name that keeps the volumes and puts the old container back when it fails) and `GET /admin/containers/{id}/spec` (the container as a spec: image defaults left out, secret-like env values masked and kept when sent back, `editable` and `reason`). Commands `docker run`, `docker create` (the Docker CLI's options) and `docker update` (in-place options). New settings `bindMounts` (host folders containers may bind-mount; empty refuses bind mounts) and `allowPrivileged` (`privileged`, `capAdd`, `devices`, `securityOpt` and the `host` network, pid, ipc, userns and cgroupns modes; an edit keeps what the container already has); `GET /compose` reports both. `docker:admin`, refused in read-only mode, audited as `docker.container.create` and `docker.container.update` (the spec is never recorded); hidden, protected and stack containers cannot be edited, and a new name or label that a `hide` or `protect` pattern would match is refused. An edit's spec is the whole desired state (a field left out is the image's or engine's default; only settings a spec cannot express are kept), existing bind mounts are kept without the `bindMounts` check, and health check durations may be fractional seconds.
- **Docker: rules found in review**: an `autoRemove` container cannot be recreated (409); `container:<x>` modes and
  volumes are resolved through the visible list (hidden 404, protected 409, read-only volumes of protected containers),
  privileged targets need `allowPrivileged`; editing the image, command, entrypoint or user of a container with
  `allowPrivileged` fields needs the setting; a create refuses a masked env value; the spec read drops
  `hostname`/`domainname` with a shared network; a create or update locks the container's names (409 `container <name>
  is being updated`), reads the new container back before it commits and pauses a paused container again;
  `stopTimeoutSeconds` up to 2147483647 and Go compound durations (`1m30s`). Compose files follow the same rules:
  `config --format json` is checked on every write and `up` (a refused write changes nothing, a refused `up` starts
  nothing).
- **Docker: rules found in the second review**: a network named `host` is the host network (`allowPrivileged`);
  `container:` chains are followed (5 steps) and the last target's powers count; a container with powers over the host
  needs `allowPrivileged` for every edit that recreates it (in-place stays free); an edit is checked against the name
  lock; compose: `device_cgroup_rules`, `uts: host`, `runtime`, `cgroup_parent`, `gpus`, reserved devices, volumes with
  `driver_opts` or another driver need `allowPrivileged`; secrets and configs with `file` follow the bind rule; the
  stack folder is a bind root only for `<root>/<name>` on the local host, with real paths resolved; `build` contexts
  stay in the stack folder and `ssh`/`secrets`/`entitlements`/`privileged`/`network: host` are refused; `volumes_from
  container:<x>` is checked; replica names are checked against hide/protect.
- **Docker: rules found in the third review**: compose files are checked against allowed keys (top level, service,
  `build`, `networks`, `volumes`; anything else needs `allowPrivileged`) and `env_file`, `label_file` and
  `build.dockerfile` (from `config --no-env-resolution`, compose 2.24+) must lie in the stack folder; `up` runs the
  checked `config --format json` output from a private temp file with `--project-directory` and `--env-file=/dev/null`;
  the stack folder itself is never a bind source and no bind lies inside another read-write bind (stacks and container
  specs); a container's existing powers for the edit rule include device cgroup rules, device requests, UTS host, a
  non-default runtime, cgroup parent, group add and binds outside `bindMounts`; a compose error in a 400 is cut to its
  first line (300 characters).
- **Docker: rules found in the fourth review**: compose is resolved once and `up` runs what was checked (`config
  --no-env-resolution`, paths checked, label files and Dockerfile inlined, the result resolved from a private file with
  `--project-directory` and `--env-file=/dev/null`, checked, and run from a second private file); build contexts, secret
  and config files may not lie inside a read-write bind of the stack; logging drivers other than `json-file`, `local`,
  `journald`, `none`, `run.oci.*`/`io.containerd.*` annotations and external networks of another driver than
  `bridge`/`overlay` need `allowPrivileged` (also for a container spec's `logDriver` and networks); the private files
  live under `<dataDir>/plugin-data/docker/tmp`; a `bindMounts` entry covering the server's data folder is ignored and
  logged.
- **Docker: inlined compose files are read safely and kept literal**: Dockerfile, label files and env files are opened
  with `O_NOFOLLOW`, checked on the open file and by device/inode against their real path under the stack folder; `$` in
  inlined text is doubled so the second `config` does not interpolate it; env files are copied into the private folder;
  without a data folder the private files use a fresh 0700 folder under the system temporary folder.
- The admin plugin embeds Qodalis Console 1.0.0-beta.37.

## 1.0.0b39

- **Install fix**: every package that depends on `fastapi` (the core and the plugins) now requires `opentelemetry-api<1.46`. FastAPI 0.165.x pulls `opentelemetry-api>=1.44.0` with no upper bound and calls its logs API with the pre-1.46 signature, so with `opentelemetry-api` 1.46.0 (released 2026-12-04) every request failed with `TypeError: get_logger() takes 1 positional argument`. The cap is lifted once FastAPI supports 1.46.
- **Docker plugin** (`qodalis-cli-server-plugin-docker`, package `qodalis_cli_docker`): containers, images, compose stacks, volumes and networks of one or more Docker hosts through the Docker Engine API (unix socket, TCP, TLS), as a Console page (`@qodalis/console-module-docker`), the `docker` terminal commands (output v2: `hosts`, `ps`, `inspect`, `logs`, `stats`, `start|stop|restart|kill|pause|unpause`, `rm`, `exec`, `images`, `pull`, `rmi`, `stacks`, `volumes`, `networks`, `system`), structured MCP tools (`docker_list_containers`, `docker_exec`, ...), a REST API at `/api/v1/qcli/docker` and an interactive exec WebSocket at `/ws/v1/qcli/docker/exec`. Opt-in: no default endpoint (without one it is `needs-configuration`), the demo server enables it with `QCLI_DOCKER_ENDPOINT`. Permissions `docker:read`, `docker:manage`, `docker:exec`, `docker:admin`; every change is audited (`docker.<object>.<action>`). The same fixtures and expected transcripts as the Node server: the commands' `/execute` answers are byte for byte the same.
- **Docker compose**: stacks are found under `composeRoots` (the compose file of a stack is read only there; the label that names it is never trusted); `docker stacks up|down|rm` (alias `docker compose`), `GET /compose`, `PUT /admin/stacks/{name}/compose` (checked with `config --quiet`, atomic write), `POST .../up`, `POST .../down`, `DELETE .../compose`. Settings `composeCommand`, `composeHosts` (default `["local"]`), `composeEnv`, `composeTimeoutSeconds`. The compose CLI is started without a shell, with a minimal environment, at most 5 processes at once, killed with their process group at the time limit; one change per stack at a time.
- **Docker security rules**: unless `allowUnprotected` is on, a call without a signed-in caller is refused on every entry (403, exec socket 4401); with `allowUnprotected`, a cross-site change by a caller without a principal is refused (403 / 4403); the exec socket needs `docker:exec` and closes when its user loses it or the session ends (re-checked on every change and every 30 s); an exec session that cannot be supervised is refused (extra `qodalis-cli-server-plugin-docker[users]`); settings `readOnly`, `hide` and `protect` hide or protect containers (`stacks down` is refused whole for a protected container); the `log` and `message` of a `stack-up` go to admins only; TLS file paths never appear in shown or logged compose text; pulls (5 at once), stats (100 ids, 10 at a time), log lines (16 KB), the exec inbox and engine answers are bounded.
- **`docker exec` syntax**: options (`-i`, `-t`, `--user`, `--workdir`, `--timeout`, `--host`) only before the container; everything after it is the command, flags included (`docker exec web uname -a`).
- **`context.audit`** for server plugins: a plugin records an audit entry (a dict or `AuditEntry`) in the server's audit log; a no-op without a log, and a failing log never fails the plugin. `quote_shell_word` joins `split_shell_words` in the abstractions.
- **Event personalizers**: a plugin can personalise an event per socket with `event_personalizers` (they get the event, the socket and the principal; a personalizer that raises sends nothing to that socket, the first of an event type wins).
- **Interactive sessions in output v2**: a command can open a session in the terminal (`out.session(path, params, title=None)`, a `session` block; `out.sessions` is true when the client can run them; `/execute` and `/execute/stream` take `sessions: true`; `/capabilities` reports `sessions: true`). A command whose request cannot run sessions ends with `CliSessionUnavailableError` (exit 1); v1 clients see `Interactive session: <title>`. `docker exec -it` uses it.
- **Users plugin**: on a server that does not enforce sign-in, a valid ticket still attaches its principal to a socket (4403 `forbidden` otherwise), and `socket_access_state`, `add_change_listener` and `remove_change_listener` let plugins with their own sockets supervise access.
- The admin plugin embeds Qodalis Console 1.0.0-beta.36.

## 1.0.0b38

- **Output v2 for commands** (web CLI 2.11.0): a command can write typed tables (status, number, bytes, duration, datetime, bool, link, code, tags columns), rich text, headings, panels, badges, trees, progress, code, diffs, sparkline and bar charts, callouts, links and follow-up actions through the new output method (`handle_output(self, command, out)`), and ask questions while it runs (confirm, select, multi-select, input, password; `event: prompt` on `/execute/stream`, answered on `POST /execute/stream/answer`). Older clients, MCP and scripts get the same information as plain text and tables. `/capabilities` reports `outputVersion: 2` and `prompts: true`.
- Every built-in command uses it: `admin` (status, plugins, console, clients, logs, restart), `config`, `notifications`, `databases`, `aws`, `docs`, `portal`, `api usage`, `weather`. `--json` output is unchanged.
- **Plugins are fully managed from the terminal**: `admin plugins show <id>` (the plugin's page, with what it needs and the next actions), `admin plugins info <name>` (its plugin store entry), `--dry-run` and the plan before install, update and remove, `admin updates` and `admin updates check`, `admin console config <name>`, `admin console info <name> --store`, and `--json` on the commands that change something.
- **Destructive commands ask first**: `admin restart`, `admin plugins disable` and `remove`, `admin console remove`, `databases down`, `aws s3 rm`, `s3 rb`, `ec2 stop`, `sqs purge`. A script, MCP or an older client passes `--yes`; without it the command ends with exit code 1. Install and update ask with yes as the default, so they still run without it.
- `admin logs` prints a table (time, level, source, message). Usage and validation errors of `docs`, `api` and `weather` now end with exit code 1.
- **Weather plugin**: a REST API (`GET /api/v1/qcli/weather/current` and `/forecast`, answers cached for 10 minutes) and a page in Qodalis Console (`@qodalis/console-module-weather`: current conditions, 3-day forecast, a card on the Overview).
- The admin plugin embeds Qodalis Console 1.0.0-beta.35.

## 1.0.0b37

- The marketplace is now called the plugin store in every text a person reads (command descriptions and output, messages of the admin plugin's API, permission descriptions, logs, READMEs). Paths, permissions, settings and option names keep their names.
- The admin plugin embeds Qodalis Console 1.0.0-beta.34 (the same wording in the 11 languages).

## 1.0.0b36

- The admin plugin embeds Qodalis Console 1.0.0-beta.33 (`@qodalis/console`): the rename from the dashboard, the Dependencies tab and dialogs.
- **Plugin dependencies** (ported from the Node server; design `web-cli/docs/superpowers/specs/2026-12-02-plugin-dependencies-design.md`, shared test vectors in `tests/fixtures/plugin-dependencies-vectors.json`). A server plugin declares `requires` (`{id: range}`; `before:<range>` for a plugin that extends another and loads before it), `optional`, `requires_capability` and `provides` on its entry's `CliPluginEntryInfo` (an installed record's copy of the marketplace's declarations otherwise; the entry wins). The loader loads dependencies first (a stable topological order: without declarations exactly the order by `order`; a plugin takes the lowest order of the plugins that require it, which the `CONFIG_STORE` threshold uses); a plugin whose hard dependency is missing, incompatible, invalid, in a cycle or did not load is **`needs-dependencies`** (registers nothing; `dependencies` in `server_plugins.states()` and the installed plugins, `unmetDependencies` in `installed.json`, notification `plugin.needs-dependencies:<id>`). Host packages (`mount_plugin`, `add_module`) count as loaded plugins. New in the plugin context: `provide(name, value)` and `plugin(id)`. Ranges are one small grammar shared with Node and .NET (`*`, `>=1.2`, `<2`, `^1.2`, `~1.2`, `1.2.3`, `1.2`; a comparator without a prerelease tag compares the release only, so `1.0.0b35` satisfies `>=1.0`): `satisfies_plugin_version_range`, `resolve_plugin_dependencies` and the rest in `qodalis-cli-server-abstractions` (`plugin_dependencies.py`, pure).
- Admin plugin: `GET /server/marketplace/plan?action=install|update|remove&name=&version=`; `POST /installed` installs the plugins a plugin requires first (each wheel checked; `auto: true` in `installed.json`; `dependencies: false` installs it alone; 409 `dependency-conflict` with the plan); `PUT /installed/{name}` refuses an update that leaves a dependent's range (409 `breaks-dependents`) and `DELETE` a plugin others require (409 `has-dependents`) unless `force`. `GET /api/v1/qcli/plugins/dependencies` serves the graph and every item of `GET /api/v1/qcli/plugins/installed` has its `pluginId`; `admin plugins deps [id]`, `admin plugins install --no-deps`, `admin plugins update|remove --force`.
- Official declarations: the data explorer sources `optional={"data-explorer": "*"}`, public-api `optional={"users": "*"}`, portal `optional={"docs": "*", "public-api": "*"}`. Today's official set loads in the same order as before (a test).
- **The admin dashboard is the Qodalis Console** (ported from the Node server; design `web-cli/docs/superpowers/specs/2026-12-02-qodalis-console-rename-design.md`). New names everywhere (code, docs, terminal, logs); the wire behaviour is the Node server's, and nothing that works today breaks:
  - Routes `/api/v1/qcli/console/extensions` and `/api/v1/qcli/console/marketplace/*`; the old `/api/v1/qcli/dashboard/...` paths are served too, with the same route permissions.
  - Permission **`console:install`** (in the catalog, required, named in the 403). `dashboard:install` is equivalent wherever a permission is checked or granted: users' groups, API tokens, a host's auth adapter (`auth_can` tries every name), event audiences, `dashboard:*` / `console:*`; session and token permission lists add `console:install` for holders of `dashboard:install`. Stored grants need no change. `cli_permission_matches` and the users plugin's `permission_matches` compare `canonical_cli_permission` forms; new `equivalent_cli_permissions`, `with_cli_permission_aliases` (`qodalis-cli-server-abstractions`).
  - Events: `console:extensions-changed` and `dashboard:extensions-changed` (same payload) are both published. Audit events are `console.plugin.install|update|remove` (old entries stay as written).
  - Config provider **`console-plugins`** ("Console plugins"); `dashboard-plugins` is an alias (REST, `config get|set|reset`, MCP, a host's store set for it), new `ICliConfigProvider.aliases` (the config registry finds a provider by id, then alias, and refuses an id or alias already taken). Values saved under `dashboard-plugins` are copied to `console-plugins` once (old values left for a rollback; logged).
  - Data folder `<data_dir>/console-plugins/`: an old `<data_dir>/dashboard-plugins/` is renamed on the first start (logged; when both exist the new one is used; an explicit marketplace `dir` is used as given). `installed.json` is unchanged.
  - Official modules `@qodalis/console-module-<id>` and the old `@qodalis/cli-dashboard-module-<id>` are the same plugin (page id, official detection, added-in-code matching); a marketplace install under the old name is offered the update to the new package (also at the same version), which replaces its record and folder. The Console is found as `@qodalis/console` / sibling `qodalis-console`, then the old names; the module pages likewise (`scripts/copy_console.py`, package folders `console/` and `console_users/`, which replace `copy_dashboard.py`, `dashboard/` and `dashboard_users/`). The admin plugin's npm pin and CI keep installing `@qodalis/cli-server-dashboard` and the old module names until the new packages are published.
  - Marketplace: the server still asks `kind=dashboard&dashboardApi=<n>`, reads `consoleApi`, else `dashboardApi`, accepts records of kind `console`; `GET /console/marketplace` answers `consoleApi` and `dashboardApi`.
  - Updates: `consolePlugins` and `dashboardPlugins` (the same list); items keep `kind: "dashboard"`, notification keys `update:dashboard:<pkg>` are unchanged; an `updates.json` written before is read.
  - Terminal: `admin console ...`; `admin dashboard ...` is an alias. Config section title `Qodalis Console`.
  - **Hosts and plugin authors** should move to the new names; the old ones stay as deprecated aliases (same values, no runtime warning) for at least one release, and every old module path re-exports the new module: `CliBuilder.add_console_extension` / `remove_console_extension` / `console_extensions`, `CliServerOptions(console_pages=...)` (`dashboard_pages` still works), `add_console_page`, plugin members `console_prefix` / `console_app` / `console_extensions` / `console_pages` (the old ones are still read), `CliConsoleExtension` (`qodalis_cli.models.cli_console_extension`), `qodalis_cli.console_modules` and `qodalis_cli_server_abstractions.console_modules` (`find_console_module`, `console_module_page`, `ConsoleModulePage`, `CONSOLE_MODULES_PREFIX`, ...), `CONSOLE_INSTALL_PERMISSION`, `set_console_dir` (jobs, audit, databases, users) and `set_users_console_dir`, `*_CONSOLE_PAGE`, `DATABASES_CONSOLE_PREFIX` (`qodalis_cli_databases.console_page`), and the admin plugin's `set_console_path`, `ConsoleMarketplace*`, `ConsolePlugin*`, `console_*` and `CONSOLE_*` names (`qodalis_cli_admin.services.console_marketplace`, `.services.console_plugin_config`, `.controllers.console_marketplace_controller`, `.console_resolver`). Three old constants keep their old values (still published or accepted): `DASHBOARD_EXTENSIONS_CHANGED_EVENT`, `DASHBOARD_PLUGINS_CONFIG_PROVIDER_ID`, `DASHBOARD_INSTALL_PERMISSION`. `find_dashboard_module` still looks in a `dashboard/` folder. Grants of `dashboard:install` keep working; new grants should use `console:install`.

## 1.0.0b35

- No changes in the Python packages: every server package moves to the version of the Node and .NET releases (the .NET database driver packages, the admin plugin's typed MCP tools on Node).

## 1.0.0b34

- The admin plugin embeds dashboard 1.0.0-beta.32: notification bell and page, Plugins → Updates, rendered plugin readmes, a link to the marketplace site.
- **The MySQL data source signs in to MySQL 8**: `qodalis-cli-server-plugin-data-explorer-mysql` depends on `cryptography`, which PyMySQL needs for the default `caching_sha2_password` authentication (installs from the marketplace failed to connect without it).
- **System notifications** (the contract of the Node server, `docs/notifications-spec.md` of `cli-server-node`). Core keeps the server's notifications (`builder.notifications`, `result.notifications`, `context.notifications` of plugin entries): `notify({"key", "kind", "severity", "title", "message", "link"?, "requiredPermission"?, "data"?})` adds the notification of a key or updates it (unread again when its content changed), `resolve(key)` and `resolve_missing(prefix, keep)` remove it once the condition ended. Kept in `<data_dir>/notifications.json` (at most 500, 30 days after their last change; `CliServerOptions(notifications={"file", "max_items", "max_age_days"})`, `file=False` in memory) with each user's read and dismissed state; a user sees those whose permission they hold (everyone everything on a server without sign-in). `GET /api/v1/qcli/notifications?unread=&severity=&limit=` (`{ items, unreadCount }`), `POST /{id}/read`, `POST /read-all`, `DELETE /{id}` (dismiss; `?scope=all` clears it for everyone with the new permission **`notifications:manage`**). Event `notification:changed` (`action`, `id`, `key`, `item`) with each socket's own `unreadCount` (`event_socket_manager.set_personalizer`). Terminal `notifications [list|read|clear]`, MCP tool `notifications_list`. The server's own sources: restart required (`server.restart-required`), `allow_anonymous_admin` on (`security.anonymous-admin`), plugins that failed to load (`plugin.failed:<name>`) or need configuration (`plugin.needs-configuration:<name>`), resolved at the next start that loads them.
- **Updates** (admin plugin): an update checker every 6 hours (a job `updates:check` of the jobs plugin when one is mounted, else a task; first check 60 s after the app started; `CliAdminBuilder.set_update_checks(enabled=, interval=, initial_delay=)` in seconds, `False` for no periodic checks) finds dashboard and server plugins installed from the marketplace with a newer version, plugins added in code whose package has a newer version (with the install command per platform), and a newer `qodalis-cli-server` on PyPI. `GET /api/v1/qcli/updates` (the last result, kept in `<data_dir>/updates.json`; a category that does not answer keeps its last items) and `POST /api/v1/qcli/updates/check` need the new permission **`updates:read`** or `plugins:install`; every update is an `update:*` notification (permission `updates:read`), resolved once it no longer applies or right after the plugin is updated or removed. MCP tool `updates_list`.
- Jobs plugin: **a job registered after the scheduler started is scheduled at once** (it waited for a restart that re-ran `start()`).

- **The data explorer installed without a source no longer reads as missing.** Its API (`/api/qcli/data-explorer/*`) and dashboard page were served only once a source was added, so with the `data-explorer` plugin alone `GET /sources` was FastAPI's 404 and the dashboard's Data explorer page said "This page needs the server plugin Data explorer… not installed". The API (an empty list of sources), the `data_*` MCP tools and the page are now served as soon as the plugin is loaded (`CliBuilder.data_explorer_enabled`).
- **public-api loads from the marketplace on a host that mounts the users plugin in code** (as production hosts do). It failed with "Cannot add middleware after an application has started": its `X-RateLimit-*` middleware is added to the running app's stack, which is built again on the next request.
- Server marketplace: **a dependency pinned at a wheel per platform** (asyncpg, pymssql, pymongo): the pin's `hashes` (every wheel's sha256, SRI form) all go to `pip --require-hashes`, which picks this platform's; `integrity` alone as before. One pin per package: the same package pinned twice at one version is installed once, at two versions refused (`conflicting dependency: the marketplace pins …`).
- Server marketplace: **a dependency already in the plugins folder at another version is replaced, not doubled.** Installing `aws` (boto3 1.34) after `filesystem-s3` (boto3 1.26) left both `.dist-info` and aws running boto3 1.26's files. A package there meeting the pin's range is kept; one that does not is uninstalled and the pinned version moved in, unless another installed package needs a version the pin does not meet (400 `conflicting dependency: <package> <version> (installed) needs …`).
- Server marketplace: a plugin needing another server plugin that is not installed (`filesystem-sqlite` needs `databases`) answers 400 `needs the server plugin databases (…): install it first, then this one` instead of "untrusted dependency".
- filesystem (server disk): **a folder above the roots lists the folders leading to them** (`ls /` with the root `/srv/files` answers `srv`), so the dashboard's Files page, which opens at `/`, no longer shows "Access denied: /"; a folder above no root and files outside the roots stay refused.
- data-explorer-redis: needs `redis>=5.0.1` and closes its client with `close()` where `aclose()` is missing; with redis 5.0.0 every query answered "'Redis' object has no attribute 'aclose'".

## 1.0.0b33

- The admin plugin embeds dashboard 1.0.0-beta.31: a failed install, update or remove shows the server's message, error texts never show an HTML page, a page whose server plugin is missing says so, and installing a dashboard plugin offers its missing server plugin.
- **The data directory holds the dashboard plugins too** (as the Node server). The admin plugin keeps dashboard plugins in `<data_dir>/dashboard-plugins` (the server's `data_dir`), so one option moves every folder the server writes; an explicit `dir` still wins. New environment variable **`QCLI_DATA_DIR`**: the data directory when `CliServerOptions` gets no `data_dir` (its default is now `None`; `resolve_data_dir`, `QCLI_DATA_DIR_ENV`).
- **Clear errors when the plugins folder cannot be written.** A file system failure while installing, updating or removing a dashboard or server plugin answered 500 `internal server error`; it now answers 500 `{ "error": "cannot write the plugins folder <folder>: permission denied (EACCES). Set data_dir (or QCLI_DATA_DIR) to a writable folder" }` (only the folder and the error code), and `admin dashboard install` and `admin plugins install` print it. At startup, when the marketplace is on and a plugins folder cannot be created or written, the admin plugin logs one WARNING naming it and the option.

## 1.0.0b32

- The admin plugin embeds dashboard 1.0.0-beta.30: its version on the Overview, Marketplace filters (server plugins by platform, installed or not), plugins added in code shown as installed, skeletons while pages load, and Qodalis CLI 2.9.0 in its Terminal.
- Server marketplace (as the Node server): `GET /server/marketplace/plugins` takes `platform=this|all|node|python|dotnet` (the dashboard's platform chips; `admin plugins search --platform`). `this` (default) lists as before, `all` asks the marketplace for every server plugin, `node`, `python` and `dotnet` are passed on as its `platform` filter; anything else is a 400. Items keep this server's annotation: one without a Python package is `allowed: false`, `blockedReason: "not available for python"` (also from a marketplace that ignores the filter), and the marketplace's view of another platform never becomes this server's.
- **A plugin added in code shows as installed on the marketplace tabs** (as the Node server; the dashboard showed Install). The admin plugin's marketplace items carry `installed: { version, source: "code" | "marketplace" }` (it was `{ version }`, marketplace installs only): a dashboard page added in code matches by its new `package` (an official module without one by its id), a server plugin by this platform's package among the host's installed plugins; `version` is null when the code does not say it; `updateAvailable` also for code (update it in code). Installing such a plugin is refused with 409 `already added in code: <package>[@version]` (server plugins said `already installed by the host`). `CliDashboardExtension.package`; `dashboard_module_page` reads the module's package and version from the banner of its `extension.js` (`/*! <package> <version> */`) or the npm package around `dist` (`dashboard_module_identity`); `DashboardMarketplaceDeps.extensions`. `admin dashboard search` and `admin plugins search` say `added in code`.
- Server marketplace: the installed list has `settings` (the plugin's settings provider, from this process or `installed.json`) and `loadedVersion` while a plugin waits for its settings (it was null), as on Node; such a plugin removed is listed as still running.
- Server marketplace: removing a plugin deletes the bytecode Python wrote for its modules (`__pycache__/<module>.*.pyc`, never in `RECORD`), so its package folder goes too (`qodalis_cli_databases/__pycache__` was left behind).
- Server marketplace: trusted dependencies (no pins) are resolved by the server from PyPI, the whole tree, every package checked against `trusted_dependencies` (an untrusted transitive dependency is refused) and installed with `--require-hashes --no-deps` (pip resolved them before, unchecked); a requirement with a URL is refused, pinned or trusted; conflicts are refused.
- Server marketplace: the wheel is the one the marketplace lists (`files`: the exact filename, its sha256 equal to PyPI's), else (an older marketplace without `files`) the PyPI wheel of its `integrity`; refused when it lists no wheel for this Python, has no sha256 or disagrees with PyPI. A wheel it did not list was checked against PyPI's hash alone.
- Dashboard marketplace: `kind=dashboard` on every plugin lookup (the details and the version records; the marketplace answers 404 for another kind, or none, so installs from the dashboard failed). The fake marketplaces answer as it does; tests check the kind of every lookup, server lookups (`kind=server`) included.
- **Installs and config changes need sign-in** on a server without an auth provider (as on Node): anonymous callers of `/execute`, the shell and MCP are refused `admin plugins install|update|remove` (`plugins:install`), `admin dashboard install|update|remove` (`dashboard:install`), `config set|reset` and the `config_set` MCP tool (`config:write`) with "sign-in required: protect the server (users plugin) or set allow_anonymous_admin=True (<permission>)"; reads stay open. `CliServerOptions(allow_anonymous_admin=True)` opts in (also for restarting) and logs a startup WARNING.
- **Server plugins installed from code or the dashboard** (ported from the Node server, same JSON). Every official plugin but admin has an entry point (`qodalis_cli.plugins`, `create_plugin(context)` in its `plugin` module, `plugin = CliPluginEntryInfo(...)` and `order`) reading all its options from its settings: weather, jobs, audit, docs, aws, filesystem (folders required), filesystem-json, -s3, -sqlite, the data explorer (its rules: read-only for all, a row cap, a rate limit) and its sources (the connection a required secret), users (`AUTH`, its setup as settings, the builder's setters from code options), public-api, portal, databases and config-redis (replacing the default store). `builder.add_plugin(entry, options)` loads one added in code: the options are the defaults of the settings of the same keys (origin `code`), saved settings override them. Plugins load in their declared order (`CLI_PLUGIN_LOAD_ORDER`: AUTH 10, CONFIG_STORE 20, CORE 30, DEFAULT 50, portal 60, SOURCE 70). A plugin whose required settings (`required=True`) have no value is `needs-configuration` (`context.needs_configuration(missing)`; registers nothing); failures are kept apart and in `installed.json`. Config entries carry `origin` (`code`, `setting`, `default`) and `required`; installed plugins `source`, `status`, `missing` and `settings`. Plugins' settings live in `<data dir>/plugin-settings.json` (0600) while the server keeps its own in memory. `CliServerOptions(data_dir, server_plugins)`, `result.server_plugins`, `builder.plugin_services`, `builder.replace_config_store`, `ReadOnlyFileStorage`.
- **Server plugins from the marketplace** (admin plugin, `/api/v1/qcli/server/marketplace`, `admin plugins search|installed|install|update|remove`): the Python package of a `kind=server` plugin, its wheel checked against PyPI's and the marketplace's sha256, its entry point and server range, installed with `pip install --target --no-deps` through a staging directory into `<data dir>/server-plugins` and loaded at the next start; its dependencies pinned by the marketplace (`--require-hashes`) or allowed by `trusted_dependencies`, never the server's own packages; a package the server's environment has is enabled without a download (`bundled`). New permission **`plugins:install`**; a restart marked per change, audit `server.plugin.*`, event `server:plugins-changed`. `DashboardMarketplaceOptions` adds `pypi_url`, `pip`, `download`, `server_version` and `trusted_dependencies`; the admin plugin depends on `packaging`.
- **Restart required and Restart server** (ported from the Node server, same endpoints and JSON). Core keeps the changes waiting for a restart (`builder.restart` / `result.restart`: `mark_required(id, source, description)`, idempotent by id, `clear_required(id)`, empty on every start); the config service marks a changed `requires_restart` entry as `config:<provider>.<section>.<key>` and clears it when the value is set back. `CliServerOptions(restart=CliServerRestartOptions(mode, exit_code, handler, allow_anonymous, drain_timeout, runtime))`: `auto` (default; `exit` when PM2, systemd, Kubernetes or Docker is detected, else not supported), `exit` (exit code 75 by default, for the supervisor), `self` (the same command run again in this process: `sys.executable` with `sys.orig_argv`, same environment and working directory), `handler`. Graceful shutdown: the uvicorn server (found through its signal handler, or `restart.attach_server`) stops accepting, drains in-flight requests up to 10 s and closes WebSockets with 1012; the app's lifespan shutdown then closes the remaining sockets with 1012, stops mounted job schedulers, calls mounted plugins' `dispose()` and `restart.on_shutdown(name, fn)` hooks, then runs the mode's action (without uvicorn the service drains and closes on its own). `GET /api/v1/qcli/server/restart` (`admin:access`): `{ supported, mode, supervisor, reason?, startedAt, pending: [{ id, source, description, since }] }`; `POST` `{ reason? }` (new permission **`server:restart`**, core catalog, group Server): 202 `{ restarting: true, pending }`, 409 when not supported or already restarting, 403 on a server without sign-in unless `allow_anonymous`. Audit `server.restart`, events `server:restart-required` and `server:restarting` (audience `admin:access`). The events, logs and shell sockets' `broadcast_disconnect` / `close_all` take a close code. Admin plugin: `admin restart [--yes] [--reason]` and `admin restart status [--json]`. The demo restarts in `self` mode; the runtime is injectable, so tests never exit or exec.
- **Settings of dashboard plugins** (ported from the Node server). A marketplace dashboard plugin's `config.entries` (the config providers' entry model, no `secret`, at most 50 entries, 32 KB, defaults valid) become a section of the new config provider **`dashboard-plugins`** (one per installed plugin with settings; its store resolved like every provider's: the host's store for `dashboard-plugins`, else the default store). `POST /installed` and `PUT /installed/{name}` take `config: { key: value }`, checked before anything is downloaded (400 `validation failed` with per-key `errors`); an update keeps the stored values the new version still accepts and answers `configDropped`; a removal deletes the section's values; the entries are kept in `installed.json` so sections come back after a restart offline; a version whose settings are invalid installs without them, with `warnings`. `GET /installed/{name}/config` answers `{ values, version }`; installed plugins carry `hasConfig`; changes made by an install, update or removal publish `config:changed`. `admin dashboard install|update --config '<json>'` and `admin dashboard info <name>`.
- Tests: exit diagnostics in `tests/conftest.py` (non-daemon threads still running after the session, listed with their stacks; every thread's stack every minute while the process has not exited).
- **Dashboard plugins from the marketplace** (ported from the Node server, same endpoints and JSON). The admin plugin lists the marketplace's `kind=dashboard` plugins and installs, updates and removes them at runtime: `set_marketplace(DashboardMarketplaceOptions(url="https://plugins.qodalis.com", install="verified" | "listed" | "off", dir="./qcli-data/dashboard-plugins", fetch=None))` (on by default; `False` turns it off). Routes under `/api/v1/qcli/dashboard/marketplace`: `GET /` (`{marketplaceUrl, install, dashboardApi: 1}`), `GET /plugins?query=&page=&pageSize=` (asked with `kind=dashboard&dashboardApi=1`, other kinds dropped) and `GET /plugins/{name}` (the marketplace's items with `installed`, `updateAvailable`, `allowed`, `blockedReason` incl. `version flagged`, `requires: {serverPackage, installed}` from `serverPackages.python` or the `pypi` entry; 502 `marketplace unreachable`), `GET /installed`, `POST /installed` `{name, version?}` (201; the newest listed version with `dashboardApi` <= 1), `PUT /installed/{name}` (same version: 200, nothing changed), `DELETE /installed/{name}`. Bundles come from jsDelivr, then unpkg (5 MB each), and are checked against the marketplace's sha384 before anything is stored (a mismatch is a 502); they are kept in `<dir>/<name>/<version>/` (`@scope/name` as `@scope+name`) with `<dir>/installed.json` written atomically, registered as dashboard extensions at once (`GET /dashboard/extensions` marks them `source: "marketplace"`; an id already registered is a 409; updates keep the id), served at `/qcli/modules/<id>/extension.js|css` with an ETag, and registered again at startup (files whose hash changed and taken ids skipped). Changes run one at a time, need the new permission **`dashboard:install`** (core catalog, group Server), are audited as `dashboard.plugin.install|update|remove` and published as `dashboard:extensions-changed` (audience `admin:access`). Terminal: `admin dashboard [list|search <query>|install <name>[@version]|update <name>|remove <name>]`.
- Core: `builder.remove_dashboard_extension(id)` (extensions added and removed at runtime; the extensions list reads them live), `builder.audit_sink` (the audit sink of the config changes, for plugins' own changes), and a mounted plugin's `asset_routes` (`prefix`, `app` and an optional `handles(path)`: files served outside the API without sign-in, other routes under the prefix answering what it declines).
- **Config providers** (#80, cli-server-dashboard#61; the same contract and JSON as the Node and .NET servers). The server's configuration is read and changed through providers that the server, plugins and the host register (`builder.add_config_provider`, a module's `config_providers`, a plugin's `config_providers`): `ICliConfigProvider` (read) and `ICliConfigWriter` (write) in the abstractions, with entries typed `string`, `number`, `boolean`, `string[]`, `enum`, `secret`, `json`, `duration` or `url`, sources, `mutable`, `requires_restart`, `sensitive`, validation (`min`, `max`, `pattern`, `options`, `required`) and an `editor` hint. `CliStoredConfigProvider` describes settings in code and keeps changes in the server's config store: `InMemoryConfigStore` (default), `JsonFileConfigStore` or the databases plugin's `CliDatabaseConfigStore` (table `QcliConfig`, migration source `qcli-config`); `builder.set_config_store`, `CliServerOptions(config=CliServerConfigOptions(store, environment, command))`, `result.config.ready()`. Built-in providers: `server`, `host` (options and an allowlist of environment variables, secrets masked), `cors` (allowed origins at runtime), `mcp` (tool lists, instructions, read-only), `filesystem` (upload limit), `custom`, and from plugins `auth` and `logs` (admin), `jobs` (history retention) and `users` (sessions, lockout, passwords).
- **The admin plugin's config API is converted**: `GET /api/v1/qcli/config` answers `{providers}`, `GET /config/{provider}` one provider, `PATCH /config/{provider}/{section}` with `{changes, version}` changes a section (400 with per-key errors, 409 with the current version when stale). The former `GET`/`PUT` and `AdminConfig`'s `get_config_sections`, `update_settings` and `get_settings` are gone. Secrets are never returned (`value: null`, `isSet`); `null` resets a setting.
- **Permissions `config:read` and `config:write`** in core's catalog (plus a provider's `required_permission`); every change is audited as `config.update` (old and new values, secrets as `***`) and published as `config:changed` (audience `config:read`).
- **`config` command** (`list`, `get`, `set ... [--expected-version v]`, `reset`) and **MCP tools** `config_list`, `config_get`, `config_set`. New MCP option `CliMcpOptions.read_only`: only tools annotated read-only are listed and callable.
- **Plugin terminal commands** (ported from the Node server). Admin plugin: `admin status [--history [--minutes N]]`, `admin plugins [list|enable|disable <id>]` (idempotent, the admin module itself not disabled), `admin clients`, `admin logs [--level] [--search] [--service] [--since 5m|1h|7d|<ISO>] [-n N]` (`admin:access`; `logs` also `logs:read`); the plugin has a `module`, and mounting it lets the module registry filter the executor. Databases plugin: `databases runs [<db>] [-n N]` (`databases:read`). Docs plugin: `docs list [--group]`, `docs read <slug>` (no permission, like the pages); the plugin has a `module`. Public-api plugin: `api usage [--user <name|id>] [--days N]` (your own; `tokens:read` for another account); the plugin has a `module`. Lists take `--json`. Shared services: `status_snapshot` (`GET /status` now has `cpuUsagePercent`), `summarize_status_history`, `ModuleRegistry.set_enabled`, `parse_since`.
- **AWS permissions**: `aws:read` on the `aws` command, `aws:write` on `s3 cp|rm|mb|rb`, `ec2 start|stop|reboot`, `lambda invoke`, `sqs send|purge`, `sns publish` and `configure set`, in the catalog under group `AWS`.
- **`ICliModule.permissions`**: a module's permissions, added to the catalog by `add_module` (surface `cli`; a name already there stays as registered).
- **The machine's memory in the admin status** (as on the Node server): `GET /api/v1/qcli/status` and `admin status --json` add `systemMemoryTotalMb` (the RAM the server can use: a cgroup limit below the installed RAM, else the installed RAM), `systemMemoryUsedMb` (the cgroup's usage when limited, else total minus available, from psutil, already a dependency) and `memoryLimited`; each status history sample adds `systemMemoryUsedMb` and `systemMemoryTotalMb`. None when unknown. `admin status` shows `Memory      146 MB (process) · machine 9.8 GB of 16 GB used (61%)` (or `container 300 MB of 512 MB used (59%)`).
- Every plugin README has a `Terminal commands` section (server-side commands, or the web CLI plugin commands that drive the plugin).
- The allowed origins are one live list (`result.allowed_origins`: CORS, WebSocket upgrades, MCP, the users plugin's CSRF check); the filesystem API reads its upload limit per upload; `LogRingBuffer.resize`/`min_level`; `CliJobScheduler.set_history_defaults`; the users plugin's session, lockout and password settings change at runtime.
- **A module's commands carry its name**: `GET /api/v1/qcli/commands` lists a command added with `add_module` under the module's name (`module`) unless the command names one itself (`ICliCommandRegistry.register(processor, module=None)`, `module_of`), so `aws` shows `module: "aws"`. The demo's own commands (`echo`, `status`, `time`, `hello`, `math`, `system`, `hash`, `base64`) are the `demo` module (`demo/demo_module.py`): the dashboard's Plugins page lists them as the demo plugin, which can be disabled like the others. The built-in `http` command names `core`.
- **Commands list their permissions** (the same JSON as the Node and .NET servers): `GET /api/v1/qcli/commands` gives every command and every sub-command in `processors` the permissions it declares itself as `requiredPermissions`, e.g. `aws:read` on `aws` and `aws:write` on `aws s3 rm`; left out when there are none. The parents' permissions and `commands:execute` are not repeated. The dashboard shows them on the Commands and plugin details pages.
- **Where settings come from and where changes are saved** (as on the Node server). `GET /api/v1/qcli/config` adds `store` (`{kind: memory|file|database|custom, title, detail, persistent}`) and every provider view `storage` (`{kind: store|runtime|options|environment|configuration|custom, description, sources}`). Stores describe themselves with the optional `ICliConfigStore.describe()` (`CliConfigStoreDescription`): `InMemoryConfigStore` `In memory` (not persistent), `JsonFileConfigStore` `JSON file` with the path relative to the working directory (or the file name only), `CliDatabaseConfigStore` `Database` with the dialect, database name and table (`PostgreSQL database qcli, table QcliConfig`; new argument `database`, `connection.database` from the drivers or the adapters' `database` argument, `cli_database_name`), never credentials; a store without it is a `custom` store named after its class (`describe_cli_config_store`). Providers declare the optional `storage` (`CliConfigProviderStorage`): `CliStoredConfigProvider` `store`, `server` `runtime`, `host` `options` (sources `Server options`, `Environment variables`), `auth` `options`; others `custom`. `ICliConfigService.describe_store()`; `config list` starts with `Store: JSON file (qcli-demo-config.json), kept across restarts` (or `Store: In memory, changes are lost on restart`) and shows read-only providers' sources; MCP `config_list` returns `store` and each provider's `storage`.
- **The portal plugin's `portal` command and config provider** (as on the Node server). `portal` (= `portal status`) `[--json]`, `config:read`: the mount, whether the site was found and where from (`set_site_dir`, `@qodalis/cli-server-portal`, the sibling checkout or the bundled copy; `resolve_site`), the sections (docs with its page count, the API's title and OpenAPI URL) and the current branding; `--json` is `portal.json` with `docs.pageCount` and `site: {path, found, source, dir}`. The `portal` config provider: `branding` (`name`, `logoUrl`, `themeMode`, `footerLinks`; the builder's values are the defaults, changes apply to the next `/portal.json` without a restart) and the read-only `site` (`path`, `siteFound`, `sections`); the theme colours stay in code. The built plugin has `config_providers`, `module`, `site_source` and `status()`.
- **A config store per provider** (as on the Node server): settings can live in several stores at once, some in the app's settings file, some in a database, some in Redis. A provider's store is, in this order: the host's store for its id (`CliServerConfigOptions(stores={"jobs": redis_store})`, `builder.set_config_store(store, "jobs")`), the provider's own (`CliStoredConfigProvider(..., store=store)`, `provider.set_store(store)`, `create_custom_config_provider(store=store)`, or `set_config_store(store)` on `CliJobsBuilder`, `CliUsersBuilder`, `CliPortalBuilder` and `CliAdminBuilder` for `jobs`, `users`, `portal` and `logs`), the default store (`CliServerConfigOptions(store=...)`, `builder.set_config_store(store)`), else memory. One store can serve several providers (keyed by provider and section); versions and conflicts stay per store and section. A store for an id can be set after the server is created, until that provider is registered. `result.config.ready()` waits for every store (and a store's optional `ready`). **Breaking (unreleased):** `GET /api/v1/qcli/config` answers `defaultStore` instead of `store`, and every stored provider (also `GET /config/{provider}` and MCP `config_list`/`config_get`) its own `store` (`{kind, title, detail, persistent}`; none on read-only providers); `ICliConfigService.describe_store()` is `describe_default_store()`; store kind `redis`; `describe_cli_config_store_name`. `config list` starts with `Default store: JSON file (qcli-demo-config.json), kept across restarts` and ends each stored provider's line with its store (`jobs  Jobs  · Redis (cache:6379/0, prefix qcli:config)`). The audit entry `config.update` (`properties.store`) and the `config:changed` event (`store`) carry the kind of store written.
- **`JsonFileConfigStore` in a section of the app's settings file**: `JsonFileConfigStore("config/app.json", section="qcli")` (nested `app.qcli` or `app:qcli`) keeps the settings under that key: the file is re-read on every write and only the section replaced (other keys, their order, the indentation and the file's mode kept; written to a temporary file and renamed); described as `JSON file (config/app.json, section qcli)`.
- **New package `qodalis-cli-server-plugin-config-redis`**: `CliRedisConfigStore(url=... | client=..., key_prefix, ttl_seconds, max_retries)` (redis-py's asyncio client, `redis>=5`) keeps settings in one Redis hash per provider section (`qcli:config:<provider>:<section>`: `values` as JSON, `version`, `updatedAt`); a write is checked against the version by the same Lua script as the Node server (`CliConfigConflictError` on a stale expected version, retried without one), so servers sharing the Redis never lose a change. Described by host, port, database and key prefix (`cache:6379/0, prefix qcli:config`), never the password.
- The demo keeps its settings in up to three stores: the JSON file (`QCLI_DEMO_CONFIG`) by default, `jobs` in a SQLite database when `QCLI_DEMO_DB` is set (`CliDatabaseConfigStore`) and the `demo` provider in Redis when `QCLI_DEMO_REDIS_URL` is set.
- **Breaking**: `CliEchoCommandProcessor`, `CliStatusCommandProcessor`, `CliSystemCommandProcessor`, `CliHashCommandProcessor` and `CliBase64CommandProcessor` are removed from `qodalis_cli` (they moved to the demo app, `demo/processors`), and so is the standalone server (`qodalis_cli/server.py`, the `qodalis-cli-server` command and the root `Dockerfile`; the ghcr.io image is built from `demo/Dockerfile`). `http` stays in core and now requires `http:request`, a new core permission (group Commands, "Make HTTP requests from the server"): grant it to the users and tokens that run `http`.

## 1.0.0b31

- The admin plugin embeds dashboard 1.0.0-beta.28: plugin pages no longer change the dashboard's layout (the modules' styles are scoped to their own elements, so Server resources, Events and the other pages keep their columns); the portal plugin serves `@qodalis/cli-server-portal` 1.0.0-beta.28.

## 1.0.0b30

- The admin plugin embeds dashboard 1.0.0-beta.27 (plugins' pages as modules, Users and Account pages, a forced password change at sign-in, Qodalis CLI 2.8.0 in its Terminal); the portal plugin serves `@qodalis/cli-server-portal` 1.0.0-beta.27.
- **Users and Account pages.** The users plugin serves the dashboard's Users page (users, groups, sessions; `users:read`, at `/qcli/modules/users`) and Account page (the signed-in user's profile and password change; every user, at `/qcli/modules/account`), both from `@qodalis/cli-dashboard-module-users` (embedded in `qodalis_cli_users/dashboard_users`; `set_users_dashboard_dir(path | False)`), also when the host application signs users in. New dashboard extension group `account`: listed in the dashboard's account menu (the signed-in user's menu) instead of the sidebar.
- **Job history without logs in lists, and a run summary** (cli-server-dotnet#96, as on the .NET and Node servers). `JobExecutionQuery.include_logs` (default `False`) and `JobExecution.log_count` / `log_entry_count`: a store may list runs without their log entries and set `log_count` instead; `get_execution` (the run detail endpoint, `server jobs logs`, the dashboard's log panel) always has them, and the list endpoints' `logCount` uses the store's count. The scheduler asks for the logs when it finishes the runs a previous process left running. New `ICliJobStorageProvider.summarize_executions(since, job_ids=None)`: per job and status, the number of runs and the start of the newest one (`JobExecutionSummary`, `summarize_job_runs`); in memory in the in-memory store, by default from `query_executions` a page at a time. The in-memory store keeps the logs in its lists. (The Python server has no SQL job store, so there are no indexes to add.)
- **Dashboard pages move into the plugins** that serve their APIs: the dashboard's Jobs, Audit, API tokens,
  Filesystem and Data explorer pages are modules (`@qodalis/cli-dashboard-module-<name>`) embedded in
  `qodalis-cli-server-plugin-jobs`, `-audit`, `-users`, `-filesystem` and `-data-explorer`
  (`scripts/copy_dashboard.py`) and served at `/qcli/modules/<id>` as dashboard extensions, with the permissions the
  pages need (`jobs:read`, `audit:read`, `files:read`, `data:query`; tokens none). The core serves Filesystem and
  Data explorer with their APIs (`CliServerOptions.dashboard_pages` points at another build or leaves one out); the
  plugins have `set_dashboard_dir(path | False)`. A plugin lists its pages in `dashboard_pages`; the helper is
  `qodalis_cli_server_abstractions.dashboard_modules` (re-exported as `qodalis_cli.dashboard_modules`), and the
  databases plugin uses it too.
- **Dashboard extensions: `widgets` and `search`.** An extension may name slots it fills besides its page
  (`overview`: cards on the dashboard's Overview, `palette`: entries in its command palette) and a `search` path
  (`/?q=`) the command palette opens. Jobs declares both slots and a search, Audit a search, Databases `overview`.
- **Databases** (`qodalis-cli-server-plugin-databases`, `qodalis_cli_databases`, new): the server's PostgreSQL (`asyncpg`), MySQL/MariaDB (`aiomysql`), SQL Server (`pymssql`) and SQLite (`sqlite3`) databases, with their stats and migrations. `CliDatabasesBuilder().add_database(...).add_sql_folder(...).build()`, mounted with `mount_plugin`.
  - **Stats** (`GET /api/v1/qcli/databases/{db}/stats`, terminal `databases stats`, MCP `databases_stats`):
    - server version and uptime;
    - size (data, indexes, log);
    - connections (active, open, max);
    - cumulative counters (queries, transactions, commits, rollbacks, rows read and written; `countersScope` `database` or `server`);
    - cache hit ratio;
    - the 10 largest tables.

    Each group is read on its own, and one the user may not read is listed in `unavailable` (e.g. SQL Server without `VIEW SERVER STATE`). The list carries each database's `sizeBytes`.
  - **Migrations** come from a folder of SQL files (`NNNN_name.up.sql` / `.down.sql`, `-- qcli:no-transaction`) or from code (`CliMigration`: SQL, SQL per dialect or a coroutine).
    - They apply in order under a per-database lock (`pg_advisory_lock`, `GET_LOCK`, `sp_getapplock`), each in a transaction with its history row.
    - History is in `QcliMigrations` and every run in `QcliMigrationRuns`.
    - Statuses are `applied`, `pending`, `changed`, `missing` and `failed`. Runs are refused while one is changed or missing, unless `force`.
    - Dry runs show the SQL; `apply_on_startup()` applies pending migrations at startup.
    - Every run publishes the `databases:migration-run` event and writes `migrations.up` / `migrations.down` audit entries.
  - **API** at `/api/v1/qcli/databases` (`databases:read` to read, `databases:migrate` to run migrations):
    - `GET /`, `GET /{db}`, `/{db}/stats`, `/{db}/migrations`, `/{db}/migrations/runs`, `/{db}/migrations/sql`;
    - `POST /{db}/migrations/up`, `/{db}/migrations/down`.
  - **Terminal** `databases` (alias `db`): `list`, `stats`, `migrations`, `up`, `down`.
  - **MCP tools**: `databases_list`, `databases_stats`, `migrations_status|runs|sql|up|down`.
  - **Dashboard page** `@qodalis/cli-dashboard-module-databases`: embedded in the package, served at `/qcli/databases` and registered as a dashboard extension when mounted (`set_dashboard_dir`).
- **Plugin table names** (#83): tables plugins create are `Qcli` + PascalCase with PascalCase columns, the same in the three servers: filesystem-sqlite's `files` is `QcliFiles` (`CreatedAt`, `ParentPath`, index `IX_QcliFiles_ParentPath`), its schema the databases plugin's migrations source `qcli-filesystem`; an existing `files` table is renamed with its data on the first start. Options `table_prefix`, `tables`, `legacy_table_names` (keep the old names). Abstractions: `qcli_table_name(base, CliTableNameOptions, legacy)`, `is_sql_identifier`, `DEFAULT_TABLE_PREFIX`.
- **Plugins declare more when mounted**: `route_permissions` (`CliRoutePermission(path, read, write)`: `read` for GET/HEAD, `write` otherwise, the longest path wins, enforced by the users plugin on a protected server; a path outside the plugin's prefix fails with `invalid route permission: <path>`), `module` (its terminal commands), `permissions` (added to the catalog) and `mcp_providers` (its MCP tools).
- **Dashboard extensions** (cli-server-dashboard `docs/extensions.md`): `builder.add_dashboard_extension(CliDashboardExtension(...))` (or a mapping with the JSON field names), or a mounted plugin's `dashboard_extensions`, adds a page to the admin dashboard, which loads `entry` (an ES module the plugin serves) and mounts it. The admin plugin lists them at `GET /api/v1/qcli/dashboard/extensions` (`{"extensions": [...]}`, registration order, unset optional fields left out, behind the dashboard's sign-in and `admin:access`, `Cache-Control: no-cache`). Invalid entries raise `ValueError` `invalid dashboard extension: <reason>`, a repeated id `dashboard extension already registered: <id>`.

## 1.0.0b29

- The admin plugin embeds dashboard 1.0.0-beta.26: pick a new token's permissions from the server's list, host tokens marked, and a Requests today column when the server counts API usage. The portal plugin embeds `@qodalis/cli-server-portal` 1.0.0-beta.26.
- **Permission catalog.** The server keeps the permissions an API token can be given, each with a description and a group: core registers 11 (`commands:execute`, `shell:execute`, `files:read|write`, `data:query`, `jobs:read|manage`, `logs:read`, `admin:access`, `audit:read|clear`), the users plugin 12 when mounted, and the host its own with `builder.add_permissions([CliPermission(name="rates:read", description="Official exchange rates", group="Rates")])` (plain dicts too; `surface="host"` by default, plugins pass `"cli"`). `builder.permissions` reads it. A malformed entry or a name already registered (case-insensitive) fails startup with `invalid permission entry: <name>` / `permission already registered: <name>`; a host that registers `users:read` makes mounting the users plugin raise. The catalog is for choosing: groups and `cli` tokens accept any permission as before.
- **Users: `GET /api/v1/qcli/permissions`.** The catalog entries the caller holds (`?all=true` with `users:read`: every entry; else `403 permission denied: users:read`), every `cli` entry first, then the host's. The dashboard and the web CLI build their token pickers from it.
- **Users: token `audience`.** Every token is `cli` (the default; existing tokens and stores without the field read as `cli`) or `host`; token views carry `audience`. `POST /tokens` creates `cli` tokens only (`"host"` → `400 host tokens can only be created by the host application`, anything else → `400 audience must be cli or host`). A stored value other than `cli` (or none) counts as host. Custom `IApiTokenStore`s must persist `audience`.
- **Users: host tokens (`users_plugin.api_tokens`).** `ApiTokenManager.create(user_id, ApiTokenCreateOptions(name, expires_in_days, never_expires, permissions, audience, actor))`, `list`, `revoke` and `grantable_permissions(user_id, audience)` let a host application create, list and revoke its users' tokens with the validation, limits, audit entries and events of `POST /tokens`; errors are `UsersApiError` with the route's status and text. Host tokens need permissions that are `host` entries of the catalog (stored in its spelling) and held by the user.
- **Users: host tokens are refused on every CLI route and socket** with `403 forbidden: host tokens cannot use CLI routes` (sockets close 4403 with that text), also with `set_protect_server(False)`, and accepted only by `require_auth` / `require_permission` on the host's routes. CLI routes are the core's, `base_path` and every plugin mounted with `mount_plugin` (`CliServerResult.cli_route_prefixes`, `add_cli_route_prefix(prefix)` for routers included by hand). `users_plugin.require_cli_auth` refuses host tokens for other plugins' routes; the admin API uses it. On an unguarded host route, `get_auth_context(request).is_host_token` tells them apart.
- Users: sockets refused for a pending password change close with 4403 `password change required` (was `forbidden`).
- **Users: the caller of a guarded host route.** `require_auth`, `require_permission` and `require_host_token` set `request.state.qcli_caller`, a frozen `QcliCaller(user_id, user_name, token_id, audience, permissions)`; the returned `AuthContext` has `.caller`.
- **Users: `require_host_token(permission=None)`** accepts only `host` tokens: a session, an adapter user or a `cli` token gets `403 forbidden: a host token is required`, checked before the permission. Its refusals answer `{"error": ...}`.
- **Users: guard tags.** The guards carry `qcli_permission` and `qcli_host_token_only`, read by the public OpenAPI document.
- **Users: token usage.** `users_plugin.set_token_usage_provider(provider)` adds `usage` (`today`, `last30Days`, 30 `days`) to the token views of `GET /tokens` and `api_tokens.list`, last; a failing provider is logged and the views are returned without it. Nothing changes without a provider.
- **Users: guard-only mode** (`set_guard_only()`): no routes, no seeding, no sweeps, no server protection; the guards validate tokens of shared stores. It needs `CliServerOptions(cli_routes=False)` (`ValueError("guard-only needs cli_routes=False")` otherwise; its guards answer 500 until mounted on such a server).
- **Core: `CliServerOptions(cli_routes=False)`** serves none of the CLI's routes and sockets; `mount_plugin` mounts only host-route plugins (`cli_routes = False`) and logs `[qcli] CLI routes are turned off; <prefix> is not mounted` for the others (the admin dashboard is not served either). **`app_docs=False`** turns off FastAPI's `/docs`, `/redoc` and `/openapi.json`. Plugins with `cli_routes = False` are never CLI routes; their `public_paths` are served without sign-in (GET and HEAD), also under `/api/` (`CliServerResult.public_paths`; each under the plugin's own mount and never a CLI route, `invalid public path: <path>` otherwise), and the plugin answers every path under them itself.
- **New plugin: public API** (`qodalis-cli-server-plugin-public-api`). `public_api.guard(permission)` guards the host's public routes: host tokens only, the permission, then per-account quotas from `set_quota(resolver)` (`requests_per_day`, `requests_per_minute`; `403 forbidden: no API access` for 0, `429 quota exceeded: <n> requests per day` / `429 too many requests: <n> per minute` with `Retry-After`) counted over every token of the account (revoked ones included) per UTC day and minute, with `X-RateLimit-Limit/Remaining/Reset` headers; a failing resolver or store answers 500 `internal server error`. Counters live in an `IPublicApiUsageStore` (in memory by default) and feed the token views' `usage` and `public_api.usage.account(user_id)`. The host's public OpenAPI document (a router, an app or a schema) is served at `/qcli/api/openapi.json` with the `qcliToken` bearer scheme, `servers` and `x-required-permission` / `x-host-token-only`, and Swagger UI at `/qcli/api/swagger`, served from a vendored swagger-ui-dist 5.35.1 (nothing loaded from another origin).
- **New plugin: docs** (`qodalis-cli-server-plugin-docs`). Markdown guides from folders or code, with front matter (`title`, `group`, `order`) and variables (`{{baseUrl}}`, `{{name}}`, the host's), served at `/qcli/docs/pages` and `/qcli/docs/pages/<slug>`.
- **New plugin: portal** (`qodalis-cli-server-plugin-portal`). The prebuilt portal site `@qodalis/cli-server-portal` at one mount (`/qcli/portal`, `/` allowed without shadowing the host's routes) with `portal.json` (name, logo, theme, footer links, the docs and API sections).
- The demo serves a public route (`GET /v1/demo/time`, `demo:read`), its OpenAPI document and Swagger UI, guides from `demo/docs` and the portal.

## 1.0.0b28

- The admin plugin embeds dashboard 1.0.0-beta.24: history retention on the job page and the pruning job's last run, collapsible job filters, Jobs and Recent runs tabs, paged lists, tag colours, run controls and row actions as button groups, last-runs tooltips that open the run, a navigation drawer on phones and tablets, shared selects, menus and dialogs, plugin icons, and uploads into folders.
- **Jobs: built-in history retention** (#94). `CliJobsBuilder().set_history_retention(JobHistoryRetention(max_age, max_runs_per_job, failed_max_age, failed_max_runs_per_job, prune_interval))`, off by default; a job overrides them with `CliJobOptions.history` (or keeps everything with `keep_all`). The built-in system job `jobs:prune-history` (group `system`, runs on start when due) deletes the runs past the limits and records how many in its run's `deleted` property. Failed runs are counted on their own when `failed_max_runs_per_job` is set; running runs and each job's newest run are never deleted; runs of jobs no longer registered follow the global limits. Storage providers get an optional `prune_history(limits, default, now)`. Job info carries `historyRetention` (the limits in force, `null` when none apply), for the dashboard.
- **Jobs: run ids in the statistics.** Each recent run in `GET /api/v1/qcli/jobs/stats` carries its execution `id`, so the dashboard's last-runs bars open the run.
- **`get_cli_caller()`**: code a CLI request runs (a processor and the services it calls) reads the authenticated caller (`CliCaller`: `user_id`, `user_name`, `permissions`, `session_id`, `token_id`) for sessions, API tokens (a terminal linked with `server add`) and the host's adapter sign-ins; `None` outside an authenticated CLI request.
- **Icons for the installed plugins.** `/api/v1/qcli/plugins/installed` returns each package's `icon` (one emoji or an image URL, `null` when it has none): `CliInstalledPlugin.icon`, the `__plugin_icon__ = "💳"` of the package's top-level `__init__.py`, or `builder.add_installed_plugin(..., icon="💳")`. Every package has one: Core 🖥️, Abstractions 🧱, Admin 🎛️, Audit 🛡️, Aws ☁️, Jobs ⏱️, Users 👥, Weather 🌤️, Data Explorer 📊, Filesystem 📁 (Json 📄, Sqlite 🪶, S3 🪣) and the data explorer providers (Sql 🪶, Postgres 🐘, Mysql 🐬, Mssql 🗃️, Mongo 🍃, Redis 🔴, Elasticsearch 🔍). The weather and aws modules have icons too (`ICliModule.icon`: 🌤️, ☁️).

## 1.0.0b27

- The admin plugin embeds dashboard 1.0.0-beta.23: built with Qodalis CLI 2.5.2; New token dialog, SQL editor with completion, the query as run ("Ran as"), module icons on the Plugins page, and the return to the dashboard after an external sign-in.

- **API tokens and terminal links with an external auth adapter (opt-in).** `CliUsersBuilder.set_allow_api_tokens()` (`AuthServiceOptions.api_tokens_with_external_auth`): a host that signs users in itself (`set_auth_adapter`) can also accept the plugin's API tokens. `qcli_pat_` bearer tokens are checked before the adapter, users signed in by the host create tokens (`POST /tokens`) and approve terminal links (`POST /link/code/{code}/approve`); both answered 501 before and still do without the option. The token's user comes from the user store by id (it must find the adapter's users and report `disabled`); keep tokens in a persistent `IApiTokenStore`.
- Admin: `set_sign_in_url()` / `AdminConfig.sign_in_url` documents how the dashboard (1.0.0-beta.23) sends users back after the host's sign-in: `{returnTo}` in the URL, or a `returnTo=` parameter, to open again with `#token=`.
- **Data explorer: names with capitals just work.** When a read-only SQL source answers that a table or column does not exist because the query wrote it without quotes (PostgreSQL folds such names to lower case: `SELECT count(*) FROM Users` looks for `users`), the query runs again with the name as the schema spells it, quoted the source's way: `"Users"` (PostgreSQL, SQLite), `[Users]` (SQL Server with a case-sensitive collation), `` `Users` `` (MySQL on a case-sensitive file system). The result's new `executed_query` (`executedQuery` in JSON) shows the query that ran, and the audit entry keeps both. Only a name that matches exactly one table the source shows or column it does not drop is changed, never inside strings or comments, nor a function name (`count(`). Off with `DataExplorerProviderOptions(fix_name_case=False)`; writable sources (`read_only=False`) are never run twice. Providers quote with `IDataExplorerProvider.quote_name` (default ANSI double quotes). When nothing can be fixed, the error adds the hint `Names with capital letters need double quotes: "Users"`.
- **Command modules on the Plugins page for commands registered on their own.** Commands added with `builder.add_processor(...)` are listed under the module their `module` attribute names (ignoring case), and the page's switch disables them too; before, only `add_module` modules were listed. A module with the same name and no processors describes the group (description, version, icon); without one, the group takes its version and description from the commands' package. `ICliModule.icon` (one emoji or an image URL, default `None`) is returned as `icon` by `GET /api/v1/qcli/plugins` and the new `GET /api/v1/qcli/plugins/{id}` for the dashboard's module cards. `CliBuilder.processors` lists every registered command processor.

## 1.0.0b26

- The admin plugin embeds dashboard 1.0.0-beta.22: built with Qodalis CLI 2.5.1 (touch scrolling of the terminal page on phones, page no longer scrolls under the panel).

- Fix: data explorer sources with `AllowedObjects` or `MaskColumns` refused ordinary queries on quoted names, such as PostgreSQL's mixed-case tables: `SELECT "Id" FROM "Users" WHERE ...` answered `'WHERE' is not available on this source` (and `FROM "Users" u` named `u`). Under the MySQL reading, where `"..."` is a string, the string was dropped, so the next word was taken as the table. It now stays one name token, so the table is checked by its name, and a quoted masked column in `WHERE` is still refused.

## 1.0.0b25

- The admin plugin embeds dashboard 1.0.0-beta.20: job tags, command metadata, the terminal link page, API tokens, a data explorer page and audit details.

- **Jobs: tags.** `tags` on a job (`CliJobOptions.tags`: free-form labels such as `country:ro`, `bank`; each 1-64
  characters without commas, at most 20, duplicates ignoring case dropped), always present in job info (`[]` when
  none). `GET /api/v1/qcli/jobs?tag=a&tag=b` (repeatable or comma-separated) lists the jobs that have every tag,
  ignoring case; `/executions` and `/stats` take `tag=` too. `PUT /jobs/{id}` accepts `tags` (replaces them, `null`
  clears, invalid ones are 400 `INVALID_VALUE`). MCP `jobs_list` takes `tags` and shows them. Same on the .NET and
  Node servers.
- **Commands as rich as web commands.** Processors may define `aliases`, `examples` (`CliCommandExample`),
  `documentation`, `module` and `icon`, and parameters `allowed_values` and `examples` (example values); `GET /api/v1/qcli/commands` sends them
  (absent when unset), so the web CLI's `help` shows examples and documentation, groups and decorates the command, and
  completes and checks allowed values. The server resolves aliases of commands and sub-commands for `/execute`,
  streaming and permission checks (a command name wins over another command's alias). MCP command tools list allowed
  values as an `enum` (and parameter examples as `examples`) and refuse other values. The built-in processors and the weather plugin carry examples and
  documentation (`hash --algorithm` its algorithms). Same on the .NET and Node servers (spec: web-cli
  `docs/superpowers/specs/2026-11-12-server-command-metadata-design.md`).
- **Data explorer: per-source permissions, read-only mode, masking, audit and limits**, the same on the .NET and Node servers
  (spec: web-cli `docs/superpowers/specs/2026-11-12-data-explorer-hardening-design.md`):
  - **Breaking:** sources are read-only by default. Writes, DDL and several statements are refused before the provider runs
    (`errorCode: "read_only"`), and the SQL providers run queries in a read-only transaction (SQLite `PRAGMA query_only`,
    Postgres `BEGIN READ ONLY`, MySQL `START TRANSACTION READ ONLY`, SQL Server a transaction that is always rolled back).
    Set `read_only=False` on a source that must write.
    The SQL check reads quotes and comments as MySQL (`--` before a space, `#`, `/*! ... */`, `"..."` strings), Postgres
    (`E'...'`, `$$...$$`, nested comments), SQL Server (nested comments, `[...]`) and SQLite each do, and a query must
    pass under every reading, so a quote or comment one database skips cannot hide a statement another runs.
    `COMMIT`, `ROLLBACK` and `DENY` count as writes (SQL Server runs statements without `;`), a lone carriage return is
    refused, and names may hold non-ASCII letters.
  - `allowed_objects` reads every item of a `FROM`/`USING` list, CTE names only within their scope, `db..table`, and the
    table after a leading `DESCRIBE`/`EXPLAIN`; MongoDB `$lookup`, `$graphLookup`, `$unionWith`, `$out` and `$merge`
    (with `\uXXXX` escapes decoded); Elasticsearch paths cut at `?`/`#` and index names in the body; Redis keys split as
    the provider splits them. The same rules as the Node and .NET servers.
  - On SQL sources with `mask_columns` or `drop_columns`, those columns can only be selected by their own name (a plain
    item of the outer select list, or `*`): aliases, expressions, filters, sorts, subqueries, set operations, Postgres
    whole-row values and `U&"..."` names are refused before the query runs (`errorCode: "masked_column"`, `Masked column
    'email' can only be selected by its own name`), and a result that returns such a column under another name is withheld.
  - Masking also applies inside JSON text (a JSON column, an Elasticsearch answer): it is masked like a document.
  - The Postgres provider runs queries only as prepared statements (one statement each, also when they return no rows).
  - The schema's columns use camelCase keys (`primaryKey`) over HTTP and in MCP `data_schema`, as on the other servers.
  - New `DataExplorerProviderOptions` fields: `required_permissions` (403, and the source is hidden from `/sources` and MCP
    `data_sources`), `allowed_objects` (globs of tables, collections, keys or indices), `mask_columns` (`***`), `drop_columns`,
    `audit` (default `True`: a `data_query` entry in the audit log per execute), `rate_limit=DataExplorerRateLimit(max_queries,
    window_seconds)` (429) and `export_permissions`.
  - `GET /sources` adds `readOnly` and `canExport` (and no longer lists the source's policy options); the schema lists only
    allowed tables without dropped columns; results carry `errorCode` when refused. The MCP `data_*` tools apply the same rules.
  - `DataExplorerExecutor(registry, audit=..., rate_limiter=...)`, `execute_async(request, caller=None)`,
    `create_data_explorer_router(registry, executor, caller=...)`; new abstractions `DataExplorerCaller`,
    `DataExplorerAuditEntry`, `DataExplorerRateLimit`, `is_read_only_source`; providers that only read can set
    `read_only_queries = True`. The plugins read the new options with `getattr`, so they still work with older abstractions.
- **Link a terminal through the browser** (users plugin), the same on the .NET and Node servers
  (spec: web-cli `docs/superpowers/specs/2026-11-12-server-linking-design.md`): `POST /api/v1/qcli/link` (public,
  rate limited) returns a code and the approval page, `GET /link/{linkId}` hands the terminal its API token once the
  user approved at `/qcli/admin/link?code=…` (`GET /link/code/{code}`, `POST …/approve`, `POST …/deny`). The token is
  the approver's, named `link <client>`, scoped to the requested permissions. `set_link_approval_url` points to a
  host's own page; `link_approved` and `link_denied` are audited. A request is approved once (a parallel approval gets
  404); one that expires while its token is created gets 404 and the token is revoked.

## 1.0.0b24

- The admin plugin embeds dashboard 1.0.0-beta.19: a phone layout (below 768 px the sidebar is a drawer, stat cards wrap, panels stack and tables scroll in their container) and tests for the live log tail.
- **Admin: live log entries.** Every log line the admin plugin captures is published as `log:entry` (`timestamp`,
  `level`, `message`, `source`, audience `logs:read`) on the server's event bus once the plugin is mounted (through
  `AdminBuildDeps.broadcast_fn` when set; `AdminBuildDeps.event_bus` names a bus explicitly), so the dashboard's Logs
  page follows the log live. The buffer stored its `broadcast_fn` but never called it, so new entries showed only after
  a refresh. A line logged while an entry is delivered is kept but not published; lines from worker threads are
  published on the loop seen before. `qodalis-cli-server-plugin-admin` now depends on
  `qodalis-cli-server-abstractions`.

## 1.0.0b23

- The admin plugin embeds dashboard 1.0.0-beta.18: pages update live from the server events (jobs, job detail, files, audit, overview, events), a run's full error in a details dialog, max concurrent runs in the job editor, and no session token in WebSocket URLs when the ticket request fails.

- **Server events**, the same design on the .NET, Node and Python servers:
  - `create_cli_server` creates an event bus, `CliServerResult.event_bus` (`CliEventBus`; `ICliEventBus`, `CliEvent`,
    `CliEventAudience` and `cli_event_pattern_matches` in `qodalis_cli_server_abstractions.events`).
    `publish(type, data=None, audience=None)` and `subscribe(pattern, handler)` (`*`, `ns:*` or a type; returns the
    unsubscribe function). Handler errors are logged and never fail the publisher.
  - Every event is one flat camelCase JSON object on `/ws/v1/qcli/events` (`type`, `timestamp` in ISO 8601 UTC, the
    fields) and has an audience: everyone, a permission, a user, or the user or the permission. Sockets get only the
    events of their audience; on a server without authentication every socket gets every event. Each socket has its own
    send queue, so publishing (and the request that published) never waits on a slow client.
    `broadcast_message` keeps working.
  - New events: `job:triggered`, `job:updated`, `job:runs-deleted`; `user:*`, `group:*`, `token:*`, `session:*`
    (users plugin); `fs:changed` (filesystem API and MCP `fs_*` tools); `command:executed` (REST execute, stream and MCP;
    the processor name only); `audit:recorded` (audit plugin). `job:paused`, `job:resumed` and `job:stopped` carry
    `status`. See the README, *Server Events*.
  - Jobs events have the audience `jobs:read`. The jobs and users plugins publish on the server's bus once mounted;
    their `build(broadcast_fn=...)` keeps working without a bus and takes `event_bus=`.
  - `CliAuditPlugin.log(entry)` stores an entry and publishes `audit:recorded`.
- **Jobs: max concurrent runs, and no job started twice** (jobs plugin), the same design on every server:
  - New option `max_concurrent_runs` (`CliJobOptions`, default 1; `PUT /jobs/{id}` `maxConcurrentRuns`, an integer
    >= 1, else 400 `INVALID_VALUE`). A run holds its slot from start to end, retries and retry delays included. When every slot is
    taken, `overlap_policy` decides: `skip` drops the due run (a trigger answers 409), `queue` keeps one run waiting
    (coalesced; a trigger answers `{"message": "Job queued", "queued": true}`), `cancel` cancels the oldest run and
    starts the new one once that run has ended (queued meanwhile; further due runs merge into it).
  - Job info adds `maxConcurrentRuns`, `runningExecutionIds` (oldest first) and `queued`; `currentExecutionId` is the
    newest running run. `cancel` cancels every running run and drops a queued one.
  - Fixes: run on start skips a job that ran recently (interval not yet passed, no missed cron occurrence); a retry
    delay no longer frees the job; `queue` no longer builds a backlog and `cancel` no longer runs two "current"
    executions; due runs at the same moment can no longer both start; a cron timer that fires early no longer runs the
    occurrence twice; runs left `running` by a previous process are finished as `cancelled` (`Interrupted: the server
    stopped during the run`) when the scheduler starts.
  - A run of a job with a timeout that is cancelled by hand (cancel, stop, overlap `cancel`) is recorded as
    `cancelled` with `job:cancelled`, also when the job ignores its cancellation until the timeout; only a real timeout
    is `timed_out`.
  - `JobRegistration` has `runs`, `queued` and `running_execution_ids`; `current_execution_id` and
    `current_cancellation` are read-only properties now, and the `queue` field is gone. `trigger()` returns `"started"`
    or `"queued"`.

## 1.0.0b22

- The admin plugin embeds dashboard 1.0.0-beta.17: logs jump to newest, pause, copy an entry and collapsed exceptions; jobs run again and delete runs from the recent runs table.

## 1.0.0b21

- The admin plugin embeds dashboard 1.0.0-beta.16: delete job runs (one, a result's or every finished one), older log
  entries load when scrolling up with stable paging, and themed dropdown arrows.
- **Delete job runs** (jobs plugin), the same API on the .NET, Node and Python servers:
  - `DELETE /api/v1/qcli/jobs/{id}/history/{exec_id}` deletes one run and its logs: `200 { "message": "Run deleted" }`,
    `404` `JOB_NOT_FOUND` / `EXECUTION_NOT_FOUND` (missing, or a run of another job), `409 EXECUTION_RUNNING`, `501
    NOT_SUPPORTED` when the storage cannot delete runs.
  - `DELETE /api/v1/qcli/jobs/{id}/history?status=` deletes every finished run of the job, or only those with that
    status; running runs are kept. Answers `200 { "deleted": n }`, with the same 404 and 501 answers.
  - `CliJobScheduler.delete_execution(job_id, exec_id)` and `delete_executions(job_id, status=None)` (also on
    `ICliJobScheduler`); they delete through the storage's `delete_execution`, and a storage that keeps the base
    implementation gets `NotSupportedError` (501).
  - MCP tool `jobs_delete_runs {id, execution?, status?}` (`jobs:manage`, `destructiveHint`).

## 1.0.0b20

- Version only, to keep every server package on one version: the .NET jobs EF Core store fix of this release has no Node/Python counterpart.

## 1.0.0b19

- The admin plugin embeds dashboard 1.0.0-beta.15: charts on the Overview, Jobs, Logs, Audit and Commands pages, filters kept in the URL, sortable tables and a Ctrl+K command palette, using the endpoints below.

Read-only endpoints for the admin dashboard's charts, the same JSON on the .NET, Node and Python servers. Times are ISO
8601 UTC (`2026-11-05T21:00:00.000Z`), durations milliseconds; bad times or numbers answer `400 { "error": "..." }`.

- **Jobs** (jobs plugin): `GET /api/v1/qcli/jobs/stats?since=&until=&buckets=&job=&group=` counts every run started in
  the range (default the last 24 hours; `buckets` 1..200, default 24) per time column by outcome, with totals and per-job
  `successRate`, `avgDuration`, `p95Duration`, `maxDuration`, `lastFailureAt` and the 12 newest runs. It pages through
  the storage's execution query, so it works with every storage provider.
- **Log histogram** (admin plugin): `GET /api/v1/qcli/logs/histogram?from=&to=&buckets=&level=&search=&service=` counts
  the buffered log entries per level (`DEBUG`, `INFO`, `WARN`, `ERROR`) and time column. `GET /api/v1/qcli/logs` now
  takes several levels (comma-separated), searches the source too and takes `service` (the in-memory buffer has no
  services, so a service matches nothing) and `from`/`to`; it answers `hasMore`, `store: "memory"`, `persistent: false`
  and `services: []` like the .NET server, so the dashboard filters on the server.
- **Status history** (admin plugin): `GET /api/v1/qcli/status/history?minutes=` (default 60, 1..1440). The plugin
  samples memory, CPU (process CPU time over wall time, % of one core), WebSocket clients and shell sessions every 15
  seconds and keeps 24 hours in memory; the sampler is an asyncio task started with the app's lifespan and cancelled on
  shutdown.
- **Command usage** (server): `GET /api/v1/qcli/commands/stats` lists executions, failures (exit code != 0 or an
  exception), average duration and the last execution and failure per root command since the server started, counted
  for `/execute`, `/execute/stream` and the MCP tools (`known: false` for unknown commands). The executor's `usage`
  (`CliCommandUsageTracker`) holds the counters.
- **Audit** (audit plugin): `GET /api/v1/qcli/audit` takes `from` and `to` (ISO 8601 or epoch milliseconds,
  `from <= timestamp < to`). `AuditQueryOptions` gains `from_` and `to` (Unix time in ms); `InMemoryAuditStore` filters
  by them. A store of your own should filter by them too.

## 1.0.0b18

Every package moves to the version of the .NET server's release, which adds a Seq logs plugin
(`Qodalis.Cli.Plugin.Logs.Seq`) and new filters on `GET /api/v1/qcli/logs` (`service`, `from`, `to`, several levels).
This server's logs API keeps its current filters.

- The admin plugin ships dashboard 1.0.0-beta.14. Its Logs page shows this server's logs oldest first, so older pages
  load on top and live entries arrive at the bottom.

## 1.0.0b17

### Audit plugin

- The audit log is a plugin of its own, **qodalis-cli-server-plugin-audit** (`qodalis_cli_audit`,
  `result.mount_plugin(CliAuditBuilder().build())`): the entries, the in-memory store and `GET/DELETE
  /api/v1/qcli/audit`, listed on the dashboard's Plugins page and shown as its Audit page. The users plugin depends on
  it and mounts it, so existing hosts keep their audit log; a host can use it without the users plugin. A server serves
  one audit log: mounting the audit plugin again, or a second one, adds no routes (the new `before_mount(server)` hook
  of `mount_plugin`). See [its README](plugins/audit/README.md).
- The contract moves to **qodalis-cli-server-abstractions** (`qodalis_cli_server_abstractions.audit`: `AuditEntry`,
  `AuditMetadata`, `AuditQueryOptions`, `IAuditStore`), so a store of your own needs only the abstractions.
  `InMemoryAuditStore` is in `qodalis_cli_audit`. `qodalis_cli_users` (and its `models`, `stores` and
  `stores.in_memory_audit_store` modules) still re-exports `AuditEntry`, `AuditQueryOptions`, `IAuditStore` and
  `InMemoryAuditStore`, so existing imports keep working. **Breaking**: `qodalis_cli_users.controllers` no longer has
  `create_audit_router` (use `qodalis_cli_audit.create_audit_router`), and the users plugin's `router` no longer serves
  `/audit`: mount the users plugin with `result.mount_plugin(...)` (which mounts the audit plugin), or include
  `users_plugin.audit_plugin.router` yourself.
- `CliAuditBuilder().set_store(store)` keeps the log elsewhere; the users plugin's `set_audit_store(store)` still works
  and does the same. A store set on either side is kept, whichever plugin is mounted first; of two set stores the one
  mounted last. `users_plugin.audit_plugin` is the audit plugin, `users_plugin.audit_store` its store.
- The server protection's route policy protects the audit API itself (`audit:read` for `GET`, `audit:clear` for
  `DELETE`); without server protection the users plugin still guards it. Clearing records `audit_cleared` with the
  caller (`userId`, `actorId`, `remoteAddress`). A `limit` or `offset` that is not an integer >= 0 answers `400
  {error}`; `limit=0` returns no entries (it returned up to the whole log).
- The admin status reports the `audit` feature when the audit plugin is installed.
- There is no database audit store in this server (the .NET server's Audit.EfCore has no Python counterpart):
  implement `IAuditStore` for one.

### Admin

- The admin plugin ships dashboard 1.0.0-beta.13: the Terminal page is shown on every server again (it was hidden
  without an OS shell).

## 1.0.0b15

### Installed plugins

- The admin plugin lists the installed server plugin packages at `GET /api/v1/qcli/plugins/installed` (`id`, `name`,
  `version`, `description`), shown on the dashboard's Plugins page (dashboard 1.0.0-beta.12). Mounted plugins
  (`mount_plugin`), filesystem and data-explorer providers list themselves; a package of your own calls
  `builder.add_installed_plugin(...)`.
- The admin status reports the `audit` feature when the users plugin is installed (the dashboard's Audit page), and
  `jobs` when the jobs plugin is mounted.

### Audit log

- Audit entries gain `target` (what the event is about when it is not a user; the group events set `group:<name>`)
  and `properties` (the application's own values); `AuthService.audit(..., target=, properties=)`.
- `GET /audit` and `AuditQueryOptions` gain `actor` and `offset`. Without a `limit` the newest 100 entries are
  returned (all before), at most 1000.
- `IAuditStore.prune(before)` deletes old entries (the default keeps everything; the in-memory store implements it).

### Jobs

- Stable job ids: `CliJobOptions.id`, by default the name (`name-2`, ... for duplicates), so saved pauses and history
  find their job again after a restart. Ids may not contain `/`, `\`, `?` or `#`; a default id replaces them.
- A saved pause or stop is kept across restarts, but `enabled=False` in the code always keeps a job stopped.
- Interval jobs keep their rhythm across restarts and pauses (next run = last run + interval); `run_on_start` runs a
  job once right after the scheduler starts. The scheduler saves the last run after every run.
- Inside a job: `context.properties` (saved with the run and returned by the API and the `jobs_history` MCP tool) and
  `context.discard()` (leave a completed run that found nothing to do out of the history). Implementers of
  `ICliJobExecutionContext` must add them. A run whose properties cannot be saved is saved without them.
- `GET /api/v1/qcli/jobs/executions?job=&group=&status=&since=&limit=&offset=`: runs across jobs, newest first;
  `JobExecutionQuery`, `ICliJobStorageProvider.query_executions`, `prune(before)` and `delete_execution(id)` (with
  defaults), and `CliJobScheduler.query_executions`.
- `ICliJobScheduler` (a Protocol) for the host's own code; `CliJobScheduler.jobs` is read-only and `JobRegistration`
  public.

### Other packages

- Released at `1.0.0b15` with the .NET and Node servers; the admin plugin ships dashboard 1.0.0-beta.12.

## 1.0.0b14

### Dashboard name and icon

- `CliAdminBuilder.set_branding({"name", "icon_url", "cli_name"})`: the name and icon an application ships the
  dashboard under, and its terminal's name, served in `/qcli/admin/theme.json` and validated when set. Defaults:
  Qodalis Cli Admin with the Qodalis Solutions logo. See [Name and icon](plugins/admin/README.md#name-and-icon).

### Other packages

- Released at `1.0.0b14` with the .NET and Node servers; no other change.
