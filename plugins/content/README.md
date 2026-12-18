# qodalis-cli-server-plugin-content

Articles and news links for Qodalis CLI servers: slugs with redirects, statuses with scheduling, categories, tags and custom
taxonomies, SEO fields, revisions, **feed importers** (RSS and Atom, as jobs), **moderated comments**, a **public API** with
RSS/Atom feeds and a sitemap, and the admin API, terminal commands, MCP tools and Console page to manage it all. The same
plugin, API and JSON exist on the Node and .NET servers (design:
`web-cli/docs/superpowers/specs/2026-12-14-content-plugin-design.md`).

```bash
pip install qodalis-cli-server-plugin-content            # in memory
pip install "qodalis-cli-server-plugin-content[database]"  # + the databases plugin for a database store
```

## Use

```python
from qodalis_cli_content import CliContentBuilder

content = (
    CliContentBuilder()
    .use_database(databases, "main")                    # a database of the databases plugin; no call: in memory
    .public_base_url("https://example.com/blog")        # feed and sitemap links are <url>/<slug>
    .add_source(id="ecb", name="ECB", feed_url="https://example.com/feed.xml",
                require_approval=True, terms={"currencies": ["EUR"]})
    .build()
)
result.mount_plugin(jobs_plugin)     # the importer and the scheduled publishing are jobs (any order: found at startup)
result.mount_plugin(content)
await content.start()                # optional: creates the schema and registers the jobs before the first request
```

Added as a plugin (`builder.add_plugin(entry, options)`, or installed from the marketplace) its settings are `database`
(the databases plugin's database name; empty: in memory), `publicBaseUrl` and `cacheMaxAge`; code options are `store`,
`sources` (list of `add_source` fields) and `fetcher`.

`use_connection(sqlite_connection(...))` keeps the content in a database without the databases plugin (the tables are
created by the store itself). `use_store(MemoryContentStore())` / any `ContentStore` is also possible. Other builder
methods: `set_audit` (an `async def audit(entry)` or an `IAuditStore`), `set_notifications`, `set_fetcher`, `set_scheduler`,
`set_console_dir`, `cache_max_age`.

Sources given in code are upserted at startup: the fields set in code win over the stored ones, `last_fetched_at` and
`last_error` are kept. Sources made in the Console live only in the store.

## Data

Tables follow the plugin table rule (`Qcli` + PascalCase; `table_prefix`, `schema` and per-table `tables` come from the
databases runner): `QcliContentArticles`, `QcliContentSlugs`, `QcliContentCategories`, `QcliContentArticleCategories`,
`QcliContentTags`, `QcliContentTerms`, `QcliContentRevisions`, `QcliContentSources`, `QcliContentComments`,
`QcliContentReports`, `QcliContentSettings`. They are the migration source **`qcli-content`** (a `code` source of the
databases plugin) on PostgreSQL, MySQL, SQL Server and SQLite; the store applies it before its first use, and `use_database`
adds it to the database's runner so the databases plugin shows it. `SourceUrl` is unique (at most 450 characters).

- **Slugs**: `[a-z0-9-]`, 1-200, generated from the title (`ț` becomes `t`, `ä` becomes `a`), `-2`, `-3` on collision. A changed
  slug keeps the old one: `GET /articles/{old}` answers `301` on the public API and the article with `redirectedFrom` on the
  admin API; an old slug can only be taken by its own article.
- **Statuses**: `draft`, `scheduled` (needs `publishAt`; the job `content-publish-scheduled` runs every minute),
  `published` (`publishedAt` set to now when missing), `hidden` (a tombstone: never public, never re-imported), `archived`.
- **Revisions**: every create and update stores a snapshot and bumps `revision` (the last 50 are kept); a restore is an update
  with the snapshot. `PUT` with a stale `revision` is `409`.
- A restore brings back content, categories, tags and terms and keeps the current status and schedule. A write checks the
  revision in the store (the row is locked): a stale `PUT` is `409`, and the scheduler skips an article edited meanwhile.
- Slugs and source URLs compare case-sensitively (binary collation on MySQL and SQL Server); tag and term duplicates are
  dropped ignoring case, keeping the first spelling.
- `PUT /articles/{id}` is a patch: a field left out keeps its value, `null` clears it.

## Importer

A source is the job `content-import:<sourceId>` (interval `intervalMinutes`, default 60; `POST /sources/{id}/fetch` runs it
inline, also without the jobs plugin). RSS 2.0, RSS 1.0 and Atom 1.0 are read with the standard library's XML parser; a
document with a DTD or entities is refused (no entity expansion), as is a non-http(s) URL. **SSRF guard**: the host is resolved and
refused unless every answer is a public address (loopback, private, link-local, CGNAT, ULA, multicast, unspecified; IPv4-mapped
included), the connection goes to the checked address, up to 5 redirects are followed by hand and each hop is checked again
(`allow_private_feed_hosts()` turns the guard off for tests and intranets). A request has a 20 s timeout, an 8 MB limit (read as
it streams) and error texts that say `not a valid RSS/Atom feed (HTTP <status>, <content-type>)` without echoing the body, and `User-Agent: QodalisCLI-Content/1.0`. Per item: the link is the `SourceUrl`; an article with that URL in any
status (dedupe, tombstones) is skipped. A new item becomes a `link` article: excerpt = the summary without HTML, cut at a word
boundary to `summaryLength` (default 300) with `…`, cover from an enclosure or media element only with `allowImages`,
`language`, `terms` and `categories` of the source, `publishedAt` = the item's date, `draft` with `requireApproval` (a source made without it defaults to `true`), else
`published`, `createdBy` `importer:<id>`. The run returns `{ fetched, added, skipped }` (`error` too when the fetch failed; the
job fails and the source keeps `lastError`).

## Comments

Signed-in readers comment on `open` articles; guests only with the setting `allowGuests` (then `authorName` is required).
Status: `approved` for a user holding `comments:moderate` or with `autoApproveUsers`; `pending` otherwise and always when the
body has a `wordFilter` word or more than `maxLinks` links; a filled honeypot field `website` answers `201` but stores `spam`.
Guests are limited to `guestRateLimitPerHour` per hashed address (`429`; the address is the connection's: behind a proxy the
host should set the client address). One level of replies (the parent is an approved top-level comment of the article). The
author edits or deletes within `editWindowMinutes` (deleted comments are kept). `POST /comments/{id}/report` counts reports;
one report counts per reporter (the user, else the hashed address; a repeat answers 204 and changes nothing) and reports are rate
limited per address like guest comments; at `reportThreshold` an approved comment goes back to `pending` (audit
`content.comment.reported`). `GET /comments` sorts `newest` (default) or `reported`. `commentCount` on the article is the approved comments. A new
pending comment notifies moderators (kind `content.comment.pending`, permission `comments:moderate`) when the server has
notifications. Settings: `GET|PUT /settings` (`content:admin`).

**Author pictures.** A comment stores the author's id and name, not a picture (it changes when the user changes it). The host
resolves it when comments are listed: `builder.author_avatars(hook)` with `async def hook(user_ids: list[str]) -> dict[str, str | None]`
(sync or async; user id to URL, absolute or relative to the API host; `None` or missing: none). The hook runs once per list (the
public comments of an article, the admin comment list) with the page's distinct author ids, never per comment and not when the page
has no author ids. The public and admin comment answers (also the one comment a post or edit answers) carry `authorAvatarUrl`: the
URL, or `null` for guests, without a hook, or when the hook has no answer. A raising hook is logged and the comments are answered
without pictures (unlike the `commenter` hook: pictures are decoration).

## Permissions

| Permission | Allows |
|---|---|
| `content:read` | Articles of every status, categories, taxonomies, revisions, stats |
| `content:write` | Create, edit and hide articles, categories |
| `content:publish` | Set `published` or `scheduled`, restore revisions |
| `content:sources` | Sources and fetching them |
| `comments:moderate` | The queue, status changes, reports |
| `content:admin` | Settings, delete articles and sources |

Route rules (on a protected server): the admin API needs `content:read` (GET) / `content:write` (other); `/sources` needs
`content:sources`, `/comments` `comments:moderate`, `/settings` `content:admin`; the finer rules above are checked by the plugin.
Every change is audited: `content.article.create|update|publish|hide|delete|restore`, `content.category.*`,
`content.source.create|update|delete|fetch`, `content.comment.approve|spam|delete|pending`, `content.settings.update`.

## Admin API — `/api/v1/qcli/content`

`GET|POST /articles`, `GET|PUT|DELETE /articles/{id}` (the slug works for a read), `POST /articles/bulk`,
`GET /articles/{id}/revisions`, `GET /articles/{id}/revisions/{rev}`, `POST /articles/{id}/revisions/{rev}/restore`,
`GET|POST /categories`, `PUT|DELETE /categories/{id}`, `GET /taxonomies`, `GET|POST /sources`, `GET|PUT|DELETE /sources/{id}`,
`POST /sources/{id}/fetch`, `GET /comments`, `POST /comments/bulk`, `GET|PUT /settings`, `GET /stats`. JSON is camelCase;
errors are `{ "error", "field"? }` (400 invalid, 404, 409 slug taken or stale revision, 403 missing permission).
List filters: `status`, `kind`, `language`, `category` (id or slug), `tag`, `source`, `q` (title, excerpt, body),
`taxonomy.<key>=<value>`, `page`, `size` (at most 100), `sort` (`publishedAt`, `-publishedAt`, `updatedAt`, `-updatedAt`, `title`).

### Import options

Source fields (all optional, also `add_source` arguments in snake_case): `excludeUrlPatterns` (up to 20 case-insensitive substrings of
the link, 1-200 chars; matching items are skipped), `maxAgeDays` (1-3650 or `null`; older items are skipped), `shortName` (max 32),
`color` (`#rrggbb`), `website` (absolute http(s), max 300), `group` (same pattern as source ids, max 64: sources of one group are
language variants of one publication). Skipped items are not stored (no tombstone) and are skipped before the dedupe. `publishedAt` is
`min(item date, now)`. With `allowImages`, an item without an enclosure or media image takes the first absolute http(s)
`<img src>` (max 700 chars) of its description or content. `CliContentBuilder().on_import(hook)` (or the `on_import` plugin option)
registers one sync or async callback for every new item before it is saved: `hook(ctx: ContentImportContext)` with `ctx.source`,
`title`, `excerpt`, `source_url`, `language`, mutable `terms` and `categories`, and `skip`; an exception fails that item only
(logged, counted in the source's `lastError`). `CliContentBuilder().background(False)` (option `background=False`) registers no
`content-import:*` / `content-publish-scheduled` jobs in this process (another process with the same store runs them); "fetch now"
still imports inline and code sources are still upserted. Schema: migration `2` of `qcli-content` adds the nullable columns
`ExcludeUrlPatterns`, `MaxAgeDays`, `ShortName`, `Color`, `Website` and `Group` to `QcliContentSources`.

## Public API — `/api/qcli/content/public`

Anonymous, published articles with `publishedAt <= now` only: `GET /articles`, `GET /articles/{slug}`,
`GET /articles/{slug}/comments`, `POST /articles/{slug}/comments`, `PATCH|DELETE /comments/{id}`,
`POST /comments/{id}/report`, `GET /feed.xml` (RSS 2.0, newest 50; `language`, `category`), `GET /atom.xml`,
`GET /sitemap.xml`. Responses carry `ETag` and `Cache-Control: public, max-age=60` (`cache_max_age`); `If-None-Match` gets
`304`. Articles and the detail carry `source: { id, name, shortName, color, website }` (`null` without a source). `GET /articles`:
`taxonomy.<key>=A,B` (OR within a key), `match=any|all` (default `all`; `400` otherwise), and `languageFallback=<lang>` with `language`
(per source group: the sources in `language`, else in the fallback language, else the group's first source by id; articles without a
source use the plain language filter). On a server protected by the users plugin these paths are served without sign-in (the plugin declares them as
`public_cli_routes`, which must lie under the plugin's own extra router and never on the CLI's own API or another plugin's mount); a valid sign-in is still recognized, so a signed-in reader comments as themselves.

## Terminal commands

| Command | Permission |
|---|---|
| `content articles list [--status] [--source] [--q] [--json] [--skip] [--take]` | `content:read` |
| `content articles show <id\|slug> [--json]` | `content:read` |
| `content articles publish <id>...` | `content:publish` |
| `content articles hide <id>...` | `content:write` |
| `content articles rm <id>... [--yes]` (asks first) | `content:admin` |
| `content sources list [--json]`, `content sources fetch <id>...` | `content:sources` |
| `content comments queue [--json] [--skip] [--take]`, `content comments approve\|spam\|rm <id>...` | `comments:moderate` |
| `content stats [--json]` | `content:read` |

## MCP tools

`content_articles_list`, `content_article_get`, `content_comments_queue` (read only), `content_articles_update_status`,
`content_comments_moderate`, `content_sources_fetch` (left out in read-only mode). Each needs the permission of its command.

## Console page

`@qodalis/console-module-content` (group `content`, permission `content:read`) is embedded in the package (`console/`) and
served at `/qcli/modules/content` when mounted. `python scripts/copy_console.py` copies it from the sibling `qodalis-console`
checkout or the npm package; without a build the plugin works and logs a warning.

## Tests

`CONTENT_TEST_PG=postgresql://user:pw@host:port/db` and `CONTENT_TEST_MYSQL=mysql://user:pw@host:port/db` add PostgreSQL and MySQL
(drivers `asyncpg`, `aiomysql` + `cryptography`) to the store matrix; every test gets tables of its own and drops them.

`pytest tests/test_content_*.py` (from the repository root): every store (memory, SQLite, SQLite through the databases
plugin), recorded RSS/Atom files (no network), permissions on every route, jobs, commands, MCP and a protected server.

## Review round (parity rules)

- Settings of the plugin entry: `publicBaseUrl`, `publicApiBaseUrl`, `cacheSeconds`, `feedTitle`, `feedDescription` (builder: `public_base_url`, `public_api_base_url`, `cache_seconds`, `feed_title(title, description)`).
- Reports are unique per reporter (index on `CommentId, ReporterKey`), the counter goes up in the same transaction and moderation changes update only the status columns (no whole-row rewrites). An author's edit is screened again (word filter, link limit).
- `PUT`/`POST` bodies ignore unknown fields; `size` outside 1..100 is 400; `language` defaults to `en`; NUL characters are dropped; value limits: URLs 700, excerpt 2000, `summaryLength` 20..2000; source ids up to 64.
- Public routes answer `HEAD`, writes and errors carry `Cache-Control: no-store`, a 301 for an old slug is cacheable.
- Feeds are parsed with expat directly (a DOCTYPE is read past, declared entities are refused, any encoding), the whole download is bounded by 20 s, a deleted source's job is removed (`scheduler.unregister`).
- Tests on real databases: `CONTENT_TEST_PG`, `CONTENT_TEST_MYSQL`, `CONTENT_TEST_MSSQL` (connection strings).
