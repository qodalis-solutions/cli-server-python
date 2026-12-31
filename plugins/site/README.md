# qodalis-server-plugin-site

A site builder for the Qodalis server: several sites, each a tree of pages made of blocks, with drafts and publishing,
revisions, site versions with rollback, automatic redirects, menus, forms, uploads, a sitemap and a `robots.txt`, a zip
export, and the published sites themselves, served by the server at its root by host name or path. Managed from the
Qodalis Console (a Site page, the module `@qodalis/console-module-site`), the web terminal (`site`), MCP and the admin
API. The same plugin, API and JSON exist on the Node and .NET servers (design:
`web-cli/docs/superpowers/specs/2026-12-30-site-builder-design.md`, pinned by `tests/test_site_contract.py`).

**This server does not render pages.** `@qodalis/site-engine` runs in the client (the Console, or `site-engine publish`):
the client asks for the bundle, builds the site and uploads the files (see Publishing). `GET /info` answers `render: "client"`
and `POST /sites/{id}/publish` is 409 `render_on_client`. Pages are still validated here, by `qodalis_server_site.documents`
(`load_catalog`, `normalize_document`, `validate_document`), a re-implementation of the engine's rules proven by the engine's
vectors (`tests/fixtures/site/`); the block catalogue (`catalog.json`) and engine version (`engine_version.txt`) are copied
from the engine by `scripts/sync-site-engine.py`.

```bash
pip install qodalis-server-plugin-site              # in memory
pip install "qodalis-server-plugin-site[database]"  # + the databases plugin for a database store
```

## Use

```python
from qodalis_server_site import QdSiteBuilder

site = (
    QdSiteBuilder()
    .use_database(databases, "main")      # a database of the databases plugin; no call: in memory
    .media_dir("/data/site-media")         # uploads are files here (default <data dir>/site/media)
    .use_jobs(jobs_plugin.scheduler)       # the job site-purge-submissions (hourly); without it a timer runs it
    .set_audit(users_plugin.audit_store)
    .set_notifications(lambda: result.builder.notifications)  # holders of site:forms hear of new submissions
    .build()
)
result.mount_plugin(site)
await site.start()                         # optional: creates the schema before the first request
```

or from the plugin loader, next to the databases and jobs plugins (load order 60): `builder.add_plugin(site_entry, {"database": "main"})`.

| Setting (`site.settings.<key>`) | Default | Meaning |
|---|---|---|
| `database` | empty | A SQL connection (kind `sql`); empty: the default SQL connection; `none`: in memory (lost on a restart, uploads included) |
| `mediaDir` | empty | Where uploaded files are kept, one file per media id; empty: `<data dir>/site/media` |
| `maxUploadMb` | 10 | The largest upload |
| `cacheSeconds` | 60 | `Cache-Control: public, max-age` of the served pages |
| `submissionsPerHour` | 10 | Form posts from one address to one form per hour (exact within one process; with several workers on one SQL store approximate: at most workers x the limit) |
| `dataMaxRows` | 1000 | The most rows a site fetches of a collection of a data source (1..5000) |
| `dataCacheSeconds` | 30 | How long the rows of a collection are kept per process (0: not at all) |
| `keepVersions` | 20 | Versions kept per site, newest first (the live one is never deleted) |

Code options of the same names (`.max_upload_mb(...)`, `.cache_seconds(...)`, ...) are the defaults of the settings; `.background(False)`
turns off the purge job or timer in this process, `.render("client")` is the only mode.

A server **without sign-in** refuses host names it does not know before any plugin sees the request, so the hosts of
your sites must be in the server's allowed hosts (`allowed_hosts` or `QD_ALLOWED_HOSTS`). The admin plugin's
`redirectRoot` should be off when a site is served at `/`.

## What a site is

- **Address.** `pathPrefix` is empty or one to three segments like `/blog` (`[a-z0-9-]`, up to 63 characters each; never
  `api`, `ws` or `qd` first), `hosts` are up to 20 lowercase host names. Two sites conflict (409 `address_taken`) when their
  prefixes are equal and either has no hosts or they share a host. `baseUrl` is empty or the full public address
  (`https://example.com/blog`, no trailing slash); it only feeds absolute links (canonical, sitemap).
- **Pages.** A site has a home page (empty slug, made with the site; it cannot be deleted, moved or be a parent) and
  pages in a tree up to four levels deep, 2000 at most. A slug is `[a-z0-9-]{1,100}`, made from the title when not given
  (`-2`, `-3` on a collision); `api`, `ws`, `qd`, `assets` and `404` are refused at the root. A page's `path` is its
  parent's path + `/` + slug.
- **Saving.** Every save writes a revision (the last 50 and the published one are kept); the body carries the `revision` it
  read and a stale one is 409 `conflict`. The document is normalized and validated (`qodalis_server_site.documents`) with the references of
  the site (media, forms and pages); errors are 400 `invalid_document` with `errors: [{ path, blockId?, code, message }]`.
- **State.** `draft` (never published), `published`, or `changed` (saved after its last publish).
- **Menus, forms, uploads, redirects.** Menus hold up to 50 items with one level of children; forms 1 to 30 typed fields;
  uploads are PNG, JPEG, GIF, WebP, AVIF or PDF recognised by their first bytes (the declared type and extension are
  ignored; SVG is refused), images need an alt text; a file, form or menu in use cannot be deleted (409 `in_use` with
  `usage: { pages: [{ id, title, path }], parts: [{ id, name, kind }], siteFields: [...] }`).
- **Parts, header and footer.** A part is a reusable document of kind `header`, `footer`, `shared`, `snippet` or `template`
  (100 per site, a name unique per site and kind). The site and each page choose a header and footer part (`default` follows
  the site, `none` shows nothing). Header and footer parts, the site's `header`, `footer` and `theme`, and the menus a header
  or footer part shows need `site:design`; the other kinds need `site:edit`. A part in use is 409 `in_use`. The theme can hold a
  palette (removing a colour still used is 409 `in_use`) and custom `font/woff2` fonts (up to 2 MB). Every write that changes
  what refers to what takes the per-site lock. A version can carry `warnings` sent by the client (cleaned, 100 at most).

## Publishing

Publishing always builds the whole site and makes the result the active version. A request names the page ids to
`publish` and to `unpublish` (both may be empty to publish the site again after a menu or theme change); the pages named in
`publish` are taken at their current revision, the others at their published revision.

- `POST /sites/{id}/bundle { publish, unpublish }` answers `{ bundle, stamp }` (the stamp identifies the bundle: the same state gives
  the same stamp); the client builds with `buildSite`, and `POST /sites/{id}/versions { stamp, publish, unpublish, note?, files, routes }`
  uploads the build. The server makes the bundle again: a different stamp is 409 `stale` (field `stamp`). One transaction writes the
  pages' status and published revision, the version and its files, the site's active version and the redirects, then prunes old versions.
  The body of `/versions` may be up to about 26 MB (the build is at most 20 MB); other JSON bodies are limited to 2 MB.
- `POST /sites/{id}/publish` is 409 `render_on_client` here (Node, which renders, builds and stores in one call).
- An uploaded build is checked (400 `invalid_build`): at most 2500 files and 20 MB, paths `^/[A-Za-z0-9._~/-]*$` without
  `//` or `..`, content types `text/html`, `text/css`, `application/xml`, `text/plain`, `status` only 404 and only on `/404`,
  every route's page in the bundle with a file.
- **Redirects.** A page whose path changed between the previous and the new active version gets an automatic redirect
  old -> new (older redirects to it are retargeted); a redirect whose path is a live page again is removed; manual
  redirects (a path or an absolute http(s) URL) are never overwritten.
- **Rollback.** `POST /versions/{id}/activate` switches the live version; it does not change the pages in the editor.
- `POST /sites/{id}/bundle { draft: true }` (permission `site:read`) returns every page at its current revision, without a
  stamp: the Console's preview.
- **Export.** `GET /versions/{id}/export` is a zip of the version (`/` -> `index.html`, `/about` -> `about/index.html`,
  `/404` -> `404.html`, assets, and the uploads the pages use at `api/qd/site/public/media/<id>/<name>`).

## Serving

One ASGI middleware of the plugin (innermost: the host check, CORS and sign-in run first), for `GET` and `HEAD`, never for `/api/`, `/ws/` or `/qd/`.
Among the sites with a live version whose prefix matches, a site listing the request's host wins over one with no hosts,
then the longest prefix; no site: the request goes on to the host application (a site wins over the host's own routes, except under `/api/`, `/ws/` and `/qd/`). Inside the site: a trailing slash is a 301 to
the path without it; a file of the live version is 200 (`ETag`, 304 on `If-None-Match`); else a redirect is a 301 (to the
site's prefix + target, or the external URL); else an item page (below); else the version's `/404` file with status 404 (except for a site with no prefix
and no hosts, where the request goes on). Every response has the site's `Content-Security-Policy`
(`default-src 'none'; img-src 'self' data: https:; style-src 'self'; frame-src https://www.youtube-nocookie.com
https://player.vimeo.com; form-action 'self'; base-uri 'none'; frame-ancestors 'self'`), `X-Content-Type-Options: nosniff`
and `Referrer-Policy: strict-origin-when-cross-origin`; `Cache-Control` is `public, max-age=<cacheSeconds>` for pages and
`public, max-age=31536000, immutable` under `/assets/`. The routing table (sites, prefixes, hosts, live version) is kept for
5 seconds and dropped on every write and on the internal event `site:changed`, so other copies of the server follow.

The order inside a site is: file, then the static child, then a stored redirect, then an item page, then 404. A file whose path ends in
`/[key]` (an item page's template) is never sent as it is. A file with regions (`<!--qs:list ...-->`, `<!--qs:item ...-->`; found once per
etag, at most 2000 kept) is filled on every request: the collections its regions name are fetched first (rows of a collection the site may
not use are "unavailable", whatever the file says), `?p=` is the page number of a pager (digits, 1..999999999, else 1), the answer is 200
with `Cache-Control: public, max-age=min(cacheSeconds, dataCacheSeconds)` and an `ETag` of the filled body (304 on a match). An item page
`<parent>/<key>` (key `[A-Za-z0-9._~-]{1,200}`, not only dots) is the file `<parent>/[key]` filled with the row of that key: no row is the
site's 404 (with the same max-age), a source that is down is a 503 with `Retry-After: 30` and `Cache-Control: no-store`, with the 404 design.

## Public routes (`/api/qd/site/public`, no sign-in)

- `GET /media/{id}/{fileName}`: the uploaded file (`immutable`, `nosniff`, `Content-Security-Policy: default-src 'none'; sandbox`).
  A file of Files that is linked to a site (`site media link`, the Console's picker) is public at this address **at once**, like a file uploaded to the media library of the site: it needs no publish, no page that uses it and no live version, and anyone who has the address can read it. Link only files that may be public.
- `POST /forms/{formId}` (`application/x-www-form-urlencoded`, at most 64 KB): a filled `website` field is stored as `spam` and
  answered as a success; more than `submissionsPerHour` from one hashed address is 429; values are validated against the form;
  unknown fields are dropped. The answer is `303` to the site's prefix + `_page` (when it is a path of the live version, else the
  site's root) + `#<_block>-sent` or `-error`; with `Accept: application/json` it is `201 { ok: true }` or
  `{ error, code, field? }` with 400 / 429. A stored submission publishes `site:form-submitted` and, when the form has `notify`,
  a notification `site.form.submission` for the holders of `site:forms`.

## Behind a proxy and several workers

- The visitor's address (for the form rate limit) and the host that picks a site are read the way the server reads them everywhere:
  with `trust_proxy` set (a number of proxy hops), the address is the `X-Forwarded-For` entry before those hops and the host is the first
  `X-Forwarded-Host`; without it the socket peer and the `Host` header. Set the number of hops of your chain (CDN, nginx, ...), or every
  visitor behind the CDN shares one address.
- The form rate limit counts and stores under one lock **in one process**: it is exact within a process and approximate across
  workers (`uvicorn --workers N` on a shared SQL store can store up to N x `submissionsPerHour` from one burst). There is no
  distributed lock.
- The checks of an uploaded build (content types, no script, `http-equiv`, `<base`, `javascript:` or foreign iframe in the HTML) run in
  time linear in the page, and are proven against the output of the real engine (`tests/fixtures/site/engine_build.json`).

## Security, in plain words

- Pages are **generated by the engine** (in the client): text is escaped, links are limited to http(s), mailto, tel, `/` and `#`, videos to
  YouTube (no-cookie) and Vimeo, and the site's CSP forbids every script and inline style, so a page cannot run code even if a
  value slipped through.
- **Uploads** are typed by their first bytes, never by name or declared type; SVG (which can carry script) is refused; they are
  served with `nosniff` and a `sandbox` CSP, under a file name reduced to `[A-Za-z0-9._-]`; the bytes are on disk under
  `mediaDir`, one file per id, and never executed.
- **Form posts** are anonymous by design, so they are small (64 KB), validated field by field, rate limited per hashed address
  (a salted SHA-256: the address itself is not kept), caught by a honeypot, and never echoed. CSV exports neutralise cells that
  start with `=`, `+`, `-`, `@`, tab or carriage return.
- The admin API is behind the server's sign-in: every route needs `site:read`, and each action its own permission (below).
  Changing a site's address needs `site:admin`: whoever sets it decides what the server serves at that address.
- Public pages are served without sign-in; they only carry what was published, never drafts.

## Permissions

| Permission | Allows |
|---|---|
| `site:read` | read everything except submissions; the Console page. Every admin route needs it |
| `site:edit` | pages (create, save, move, delete, restore), menus, forms' definitions, uploads |
| `site:publish` | publish and unpublish, activate versions, redirects, a bundle for publishing |
| `site:design` | a site's name, texts, logo, theme, and menus in use |
| `site:forms` | submissions (read, mark, delete, export), with `site:read` |
| `site:admin` | create and delete sites, addresses (`pathPrefix`, `hosts`, `baseUrl`, `indexable`), delete versions, export |
| `site:scripts` | a site's own scripts and the consent banner texts (`scripts`, `consent`): whoever has it runs code in every visitor's browser; also activating a version that carries scripts the site no longer has |

`PUT /sites/{id}` checks the permission per changed field (a field sent with its current value is not a change).

## Admin API (`/api/v1/qd/site`)

Every list takes `page` (>= 1) and `size` (1..100, default 20; anything else is 400) and answers `{ items, total }`; errors are
`{ error, code, field? }`. Creates answer 201 (so do publish and `/versions`), deletes 204.

```
GET    /info   /catalog   /stats
GET|POST /sites                      GET|PUT|DELETE /sites/{id}
GET|POST /sites/{id}/pages           GET|PUT|DELETE /pages/{id}          POST /pages/{id}/move|duplicate
GET    /pages/{id}/revisions[/{rev}] POST /pages/{id}/revisions/{rev}/restore
POST   /sites/{id}/bundle|publish|versions   GET /sites/{id}/versions   GET|DELETE /versions/{id}
POST   /versions/{id}/activate       GET /versions/{id}/export
GET|POST /sites/{id}/menus           GET|PUT|DELETE /menus/{id}
GET|POST /sites/{id}/forms           GET|PUT|DELETE /forms/{id}
GET    /forms/{id}/submissions[/export]    PATCH|DELETE /submissions/{id}
GET|POST /sites/{id}/media (multipart: file, alt, width?, height?)     GET|PUT|DELETE /media/{id}     GET /media/{id}/usage
GET|POST /sites/{id}/redirects       DELETE /redirects/{id}
GET    /sites/{id}/data/collections  POST /sites/{id}/data/rows       (dynamic data)
GET|POST /datasets   POST /datasets/test   GET|PUT|DELETE /datasets/{id}   (site:admin, need the data explorer)
```

Events: `site:changed` and `site:data-changed` (internal; `{ source, collection? }`, other plugins may publish it), `site:published` (`{ siteId, versionId, number }`), `site:form-submitted` (`{ siteId, formId,
submissionId }`), the last two usable as flow triggers. Audit events: `site.site.*`, `site.page.*`, `site.publish`,
`site.version.*`, `site.menu.*`, `site.form.*`, `site.submission.delete`, `site.media.*`, `site.redirect.*`.

## Terminal commands

Everything the Console does to a site, the `site` command does too, with the same permissions, validation and errors as the routes (a command calls the
service with the calling user, never the store). `site` alone lists the groups, `help site <group>` the commands (each has its parameters and one example).

Conventions: every list is paged (`--page`/`--size` of 1 to 100, or `--skip`/`--take`, default 20) and prints the total; `--json` prints the route's JSON.
A site is named by its id, its name or its address (path prefix, host or base URL), a page as `<site>:<path>` (or its id), a part, menu or form as
`<site>:<name>` (or its id), a file as `<site>:<path in Files>`, a version as `<site>:<number>`; a name that fits several is an error that lists the
candidates. Simple values are `key=value` words (`site sites set shop name="Shop" language=de`; an unknown key says the allowed ones). Structured values
(a page document, menu items, form fields, a theme) come as `--json '<text>'` or `--file <path in Files>` (read with the caller's `files:read`), and
`show --json` prints what `set --json` accepts, so a round trip changes nothing. A command that deletes or replaces live content asks for `--yes`;
without it, it prints what it would do and ends with 1. `--revision <n>` makes a change fail when the item changed meanwhile (without it the last writer
wins). On a server that does not render, the publishing commands end with 1 and say to publish from the Console or with `site-engine publish`.

| Command | What it does | Permission |
|---|---|---|
| `site info`, `site stats` | the engine and render mode; the counts | `site:read` |
| `site sites list [--q]` / `show <site>` | sites; one site (its `--json` is what `set` takes) | `site:read` |
| `site sites create <name> [key=value] [--json/--file]` | creates a site with its home page | `site:admin` |
| `site sites set <site> key=value... [--json/--file] [--revision]` | name, title, description, language, `path=`, `hosts=`, `base-url=`, `indexable=`, `logo=`, `favicon=`, `header=`, `footer=`, `header-menu=`, `footer-menu=`, `footer-text=`, `media-folder=`, `data-collections=`; moving a live site needs `--yes` and says whether it was rebuilt | `site:design`, `site:admin` (by field) |
| `site sites rm <site> --yes`, `site sites check-address path= hosts= [site=]` | deletes a site; checks an address | `site:admin`; `site:read` |
| `site pages list <site> [--state] [--q]` / `show <page>` | pages in tree order; one page | `site:read` |
| `site pages create <site> <title> [key=value] [--json/--file]`, `set`, `mv <page> parent= position=`, `cp`, `rm --yes` | creates, changes (title, slug, layout, kind, collection, in-sitemap, header, footer, seo-*), moves, duplicates, deletes pages | `site:edit` |
| `site pages publish <page>... [--note]`, `unpublish <page>... --yes` | publishes or takes pages off (a new version) | `site:publish` |
| `site pages revisions <page> [<n>]`, `restore <page> <n>`, `doc get <page>`, `doc set <page> --json/--file` | revisions; the document of a page | `site:read`; `site:edit` |
| `site parts list <site> [--kind] [--q]`, `show`, `usage` | parts and where they are used | `site:read` |
| `site parts create <site> <kind> <name> [--json/--file]`, `set`, `cp`, `rm --yes`, `doc get`, `doc set` | headers and footers need `site:design` | `site:edit` |
| `site menus list <site>`, `show <menu>` | menus | `site:read` |
| `site menus create <site> <name> [--json/--file]`, `set`, `rm --yes`, `items get`, `items set --json/--file` | a menu of the site's design needs `site:design` | `site:edit` |
| `site media list <site> [--q]`, `show`, `usage` | files of Files linked to the site | `site:read` |
| `site media link <site> <path in Files> alt=`, `set <file> alt=`, `rm <file>... --yes` | a terminal cannot upload: put the file in Files, then link it | `site:edit` (+ `files:read` to link) |
| `site forms list <site>`, `show <form>` | forms | `site:read` |
| `site forms create <site> <name> --json/--file`, `set <form> key=value`, `rm --yes` | `submit-label=`, `success-message=`, `error-message=`, `consent-label=`, `notify=`, `retention-days=`, `public-fields=`, fields by `--json` | `site:edit` |
| `site forms submissions <form> [--status]`, `submission show <form> <id>`, `submission mark <status> <id>...`, `submission rm <id>... --yes`, `export <form>` | submissions and their CSV | `site:forms` |
| `site data collections <site>`, `site data rows <site> <collection> [--limit]` | what a site may show; sample rows | `site:read` |
| `site data sets list`, `show <id>`, `create <id> name= source= query= key= --json fields`, `set`, `rm --yes`, `test source= query=` | data sets (need the data explorer) | `site:admin` |
| `site theme show <site>`, `presets` | the theme as JSON; the ready-made themes | `site:read` |
| `site theme set <site> --json/--file`, `apply-preset <site> <preset>` | replaces the theme | `site:design` |
| `site themes list [--q]`, `show <theme>` | installed themes; one theme (what it brings, who uses it) | `site:read` |
| `site themes install <file in Files> [--replace] [--downgrade]`, `download <theme>`, `rm <theme> --yes` | installs a zip (needs `files:read`, at most 20 MB); prints the address of the zip; removes | `site:themes` |
| `site themes apply <site> <theme> [--scheme] [--keep-tokens] [--keep-chrome] [--header-menu] [--footer-menu] [--pages a,b] [--sections a,b]` | puts a theme on a site (nothing is published) | `site:design` |
| `site themes add <site> <theme> [--pages a,b] [--sections a,b]`, `apply ... --pages --sections` | adds ready pages and sections of a theme (drafts) | `site:edit` |
| `site themes preview <site> <page> [<theme>] [--scheme]` | always `render_on_client` here (this server does not render; the Console shows the preview) | `site:read` |
| `site scripts list <site>`, `presets` | the owner's scripts of a site and whether the theme's own script runs; the ready-made scripts (analytics and the like) | `site:read` |
| `site scripts add <site> <id> name= kind=preset\|external\|code [preset= value.<name>= src= code= attr.<name>= placement= consent= pages=]`, `set`, `enable`, `disable`, `remove --yes` | changes the scripts (nothing is published) | `site:scripts` |
| `site themes export <site> <id> --name [--version --author --description --pages --sections --replace]` | saves a site as a theme | `site:design` + `site:themes` |
| `site publish <site> [--pages] [--unpublish --yes] [--all] [--note]` | a new version (the pages named, every draft with `--all`) | `site:publish` |
| `site versions list <site>`, `show <version>` | versions, newest first | `site:read` |
| `site versions activate <version> --yes`, `site redirects add <site> <from> <to>`, `site redirects rm <id> --yes` | rollback; redirects | `site:publish` |
| `site redirects list <site>` | redirects | `site:read` |
| `site versions rm <version> --yes`, `site versions export <version>`, `site export <site>` | deletes a version; prints the address of the zip | `site:admin` |
| `site flows list <site>` | the flows scoped to the site (only with the flows plugin) | `site:read` (+ `flows:read`) |
| `site actions list\|recipes\|add\|set\|enable\|disable\|remove\|stats\|test\|usage <site> …`, `site automations list\|set\|remove\|test <site> …` | buttons that start a flow (`usage`: the buttons that use an action) and everything a site does by itself (`automations list [kind=action\|form\|event\|schedule] [form=<id>] [action=<id>]`, `set <id> param-<field>=…`, `remove <id> --yes`, `test <form> <flow> [<field>=<value>…]`) | `site:read` to look, `site:edit` to change or test |

The themes of `site theme presets` are the engine's (`engine_data.json`, from `themePresets`). `admin maintenance status|on|off` and `admin error-pages show|set|reset` are commands of the admin plugin.

## MCP tools

`site_sites_list`, `site_pages_list`, `site_page_get`, `site_parts_list`, `site_part_get`, `site_blocks_catalog`, `site_form_submissions_list`, `site_data_collections`, `site_datasets_list` (read-only) and
`site_themes_list`, `site_themes_store_list` (`site:themes`), `site_scripts_list`, `site_actions_list`, `site_automations_list` (read-only), `site_theme_apply`, `site_script_set` (`site:scripts`: adds or replaces one script by id) and
`site_page_create`, `site_page_update`, `site_publish` (not on a read-only server; `site_publish` is always an error here).

## Themes

A theme is a **package** (a zip, one version per server) that gives a site a look: colours and fonts, a header and footer, pages and shared sections to start
from, own blocks, styles and scripts. The built-in look is the theme `base` (no files, cannot be removed; stored as `themeId` null, shown as `"base"`). The
format and the checks belong to the engine (`readThemePackage`); the plugin stores, serves and applies packages. Every rule is in the Node plugin's `CHOICES.md`,
"Themes rules".

| Route | What it does | Permission |
|---|---|---|
| `GET /themes?q&page&size` | `{ items, total }`: `id, name, version, author, description, source, builtin, hasScripts, scriptsActive, cover, usedBy, size, installedAt` | `site:read` |
| `GET /themes/{id}` | the item plus `license, homepage, demo, engine, integrity, contents { pages, sections, parts, blocks, schemes }, screenshots, manifest, files, sites` | `site:read` |
| `GET /themes/{id}/files/{path}` | a file of the package that a browser may be sent: `screenshots/`, `assets/`, `fonts/`, `css/`, `js/`; any other path is 404 | `site:read` |
| `GET /themes/{id}/download` | the zip as installed (the same bytes) | `site:themes` |
| `POST /themes/check` (multipart `file`) | `{ ok, manifest, errors[], warnings[], replaces? }`; installs nothing | `site:themes` |
| `POST /themes/upload?replace=1&downgrade=1` (multipart `file`) | installs: 201 new, 200 replaced. 400 `invalid_package`, 409 `theme_exists`, `theme_newer`, `theme_builtin` | `site:themes` |
| `DELETE /themes/{id}` | 204; 409 `theme_builtin` (bundled), `theme_in_use` (with the sites) | `site:themes` |
| `POST /sites/{id}/theme` `{ themeId, scheme?, tokens: theme\|keep, chrome: theme\|keep, headerMenuId?, footerMenuId?, revision? }` or `{ restore, revision? }` | applies a theme (never publishes): `{ site, changes { theme, tokens, chrome }, addedParts, warnings, unpublished: true, undo }` | `site:design` |
| `POST /sites/{id}/theme/add` `{ themeId?, pages?, sections? }` | adds ready pages (drafts) and sections (shared parts) of an installed theme | `site:edit` |
| `POST /sites/{id}/theme/export` `{ id, name, version, author, description?, licence?, pages[], sections[], replace? }` | the site as a package, installed with source `export` | `site:design` + `site:themes` |
| `POST /sites/{id}/preview`, `POST /themes/{id}/preview` | **409 `render_on_client`** here: Python does not render, the Console shows the preview (`site themes preview` prints that error) | `site:read` |

Limits: 20 MB packed, 40 MB unpacked, 400 files, 5 MB a file. The ten bundled themes are installed at start when missing or older (`source: bundled`).
Events: `site:theme-applied` (`{ siteId, siteName, themeId, themeVersion, scheme, change: apply|restore|create|tokens }`), `site:theme-installed`,
`site:theme-removed`. Audit: `site.theme.install|update|remove|apply|export`. Flow step `site.theme.apply` (needs `site:design`; config `site`, `theme`, `scheme?`,
`tokens?`, `chrome?`; output `themeId`, `themeVersion`, `tokens`, `chrome`).

### Themes from the Plugin store, and trust

Kind `site-theme` of the Plugin store (the one client of the server: the admin plugin shares it as the service `plugin-store`, or `QdSiteBuilder().use_plugin_store(client)`;
without it every store route is 503 `store_unavailable`, `reason: not_configured`; a store that does not answer is `reason: unreachable`). Code: `theme_store.py`; the rules are the
Node plugin's `CHOICES.md`, "Themes from the Plugin store". There is no second client and no second tarball reader: a tarball is read by the admin plugin's strict reader
(`npm_tarball.py`, the shared corpus `tests/fixtures/site/npm-tarballs.json`), after its sha512 integrity was checked and from an address the store resolved (an allowed host only).

| Route | Answer | Needs |
|---|---|---|
| `GET /themes/store?page&size&q` | the store's themes (named fields only; never `tarball` or `integrity`), each with `installed { version, id } \| null`, `update`, `willTrustScripts`; the pictures are addresses of the next route | `site:themes` |
| `GET /themes/store/pictures?name&version&file=cover\|<name>` | a PNG, JPEG, WebP or AVIF the store lists for the theme (never SVG, at most 2 MB, fetched by this server; `Cache-Control: private`, `nosniff`, sandbox CSP) | `site:read` |
| `POST /themes/store/install` `{ name, version?, replace?, downgrade? }` | resolve, download, check the integrity, unpack, install as an upload does with `source: store`; 201 or 200 | `site:themes` |
| `POST /themes/{id}/update` | the newest version of a store theme (`updated: false` when none); 409 `not_a_store_theme` | `site:themes` |
| `POST /themes/{id}/trust` `{ trusted, version, integrity }` | the administrator's decision for the package they saw: 409 `theme_changed` inside the theme lock when another package is installed | `site:admin` |

Terminal: `site themes store [q]`, `install <name>[@version] --store`, `update <theme>` (all `site:themes`), `trust <theme> on|off` (`site:admin`); MCP: `site_themes_store_list`.
Errors: `theme_not_found` (404, also for a version the store lists differently or not at all), `theme_incompatible` (409), `integrity_unsupported` (only sha512), `integrity_mismatch`,
`download_refused`, `too_large`, `invalid_package`, `not_a_theme`, `store_invalid`; the ids `store`, `check` and `upload` are reserved (`reserved_id`); installs go one at a time.

**Trust** (a trusted theme's scripts run without the sandbox, so this is a security boundary). A store theme is trusted only when the store is `https://`, says `theme.scriptsReviewed`
for exactly the installed version, **and** the installed `js` files (the manifest's `js` and every file under `js/`) are exactly `theme.scripts` of the store item by path and
SHA-256 (a missing or malformed list is no trust). `publisher.verified` is only recorded. An administrator's "yes" is kept across an update only for identical script hashes (else
dropped and audited), an "no" always. The record keeps `trust` (`trusted`, `givenBy` `store|admin`, `scripts`, `verified`, `reviewed`, `publisher`, `by`, `at`, `unconfirmedSince`;
the nullable JSON column `Trust` of `SiteThemes`, step 7); a bundled theme is always trusted; every decision point (script activation under `themeScripts: official`, the page
policy, the build cache, the version's `themeTrusted`) goes through `model.is_trusted_theme`. The store's word is not a snapshot: a timer (at start and every 10 minutes, monotonic
clock, ended by `dispose()`; only where the process does the background work) asks again for the installed version: a definite no (not listed, not offered, another version, not
reviewed, other scripts) withdraws the trust at once and audits `site.theme.trust` ("withdrawn: ..."); "I do not know" (404, an empty list, another package, an unknown shape) keeps
it and notes `unconfirmedSince`, and withdraws it only after 7 days of nothing else; a network failure or a 5xx changes nothing; trust the store withdrew returns on a later yes for
the installed scripts; an administrator's decision is never touched; a change is written only if the record still has the version and integrity that were checked.

**By design:** a store "yes" for a theme that was installed untrusted grants trust (a first grant, meant, as in the spec's "a later yes gives trust back"): its scripts then run unsandboxed on visitors' pages up to 10 minutes after the store's review flips, with no administrator action.

## Site scripts

A site holds the owner's own scripts (an analytics preset such as Google Analytics 4, an external `https` script, or code up to 64 KB, at most 20) and the texts of the
consent banner (`consent: { text?, accept?, reject? }`, each at most 300 characters). They are saved with `PUT /sites/{id}` (`scripts`, `consent`) and need `site:scripts`
(403 before anything is parsed; a value equal to the stored one is not a change; audit `site.scripts.change` with a hash of what each script runs, never the code);
`GET /sites/{id}/scripts` (`scripts`, `consent`, `themeScripts`) and `GET /script-presets` need `site:read`. The checks are the engine's (`site_scripts.validate_site_scripts`,
400 `invalid_scripts` with the list of problems, proven by the engine's vectors); the presets and the engine's two files (consent banner, forms) are read from `catalog.json`.
**Python does not render**: the Console builds the site (each script with code or a preset becomes `/assets/site.<hash>.js`, linked from the pages) and uploads it; the upload
may hold only the site script files the server knows byte for byte (`script_unknown`), `scriptHosts` only hosts the site's scripts name (an external address's host, a
preset's hosts, the host of an address a preset is given, the preset's default), and every page is checked against the engine's plan of tags (`built_plan`). A version records the
identity of each of its scripts, the source of its theme and the hashes of its theme scripts (column `Meta` of step 7). Activating a version that has a script the site does not have
now needs `site:scripts` (403 `scripts_differ`, naming them: `id`, `name`, `kind`, `change: added|changed`). The page policy is decided when the page is served: owner scripts are never
sandboxed (exact `script-src`, `https://<host>` for the version's `scriptHosts`, `connect-src 'self'`); a theme's script runs unsandboxed only if the version was built with a trusted
theme (bundled, or marked trusted) and the installed theme is still trusted and still has that script; any other theme script of the version runs sandboxed, or not at all next
to owner scripts (`themeScripts.reason: "site_scripts"`). A theme is trusted when bundled, or by the Plugin store's or an administrator's decision (see "Themes from the Plugin store, and trust").

## Data

Tables (step 2 of the migration adds `SiteDatasets`) `QdSiteSites`, `QdSitePages`, `QdSiteRevisions`, `QdSiteMenus`, `QdSiteForms`, `QdSiteSubmissions`, `QdSiteMedia`,
`QdSiteVersions`, `QdSiteVersionFiles`, `QdSiteRedirects` (the `tablePrefix` option applies), migration source `qd-site`,
created when the plugin starts; SQLite, PostgreSQL, MySQL and SQL Server through the databases plugin. Ids are uppercase
ULIDs, times UTC ISO text. A page's `ParentId` is `''` at the root in the table and `null` in the API. Slug and path columns
are case-sensitive.

## Dynamic data

A page can show rows of **collections**: articles of the content plugin, data sets (a query of the data explorer, made in `POST /datasets`),
the approved submissions of the site's own forms (the form's `publicFields`), or anything another plugin shares as a service named
`site.sources:<id>` (`SiteDataSource` in `qodalis_server_abstractions`). The site names the collections it may use in `dataCollections`
(`site:admin`), the blocks `data-list`, `data-text` and `data-image` show them, and an **item page** (`kind: "item"`, one collection with a
key field) serves `<parent path>/<key>` under its parent page, for example `/blog/<slug>`. Page writes run one at a time per site in a process; across processes the one-item-page-per-parent check is best effort (two servers can briefly create two item pages under one parent; serving then uses the oldest).

Python renders on the client only: the engine (in the Console or `site-engine publish`) builds the page shell and writes the regions into the
files; this server fills them on every request, with the rows cached for `dataCacheSeconds` per process and dropped on `site:data-changed`.
A source that is down shows "unavailable" in a list and a 503 on an item page. A synchronous source method runs in a worker thread so it never blocks the event loop (the contract still recommends `async`). Settings `dataMaxRows` (1000) and `dataCacheSeconds` (30).
Every rule is in the Node plugin's `CHOICES.md`, "Dynamic data".

```python
builder.use_services(services)  # the plugin entry does this; sources are looked up on every use
services.set("site.sources:inventory", inventory_source)  # an object with id, label, async collections() and async rows(collection, limit)
```

## Site flows (with the flows plugin)

Every event carries `siteId` and `siteName`: `site:published` (`versionId`, `number`, `note`), `site:page-published` (once per page, `pageId`, `title`, `path`, `revision`, `versionId`),
`site:page-saved` (`pageId`, `title`, `slug`, `revision`, `action`: `create`, `update` or `restore`), `site:form-submitted` (`formId`, `formName`, `submissionId`, `data`, `pagePath`;
never for spam), `site:theme-applied` (`themeId`) and `site:address-changed` (`pathPrefix`, `hosts`, `previousPathPrefix`, `previousHosts`, `rebuilt`: always `false` here, this server
does not build).  The steps (group `Site`, shared as `flows.steps:site`) are `site.publish`, `site.page.unpublish`, `site.rebuild`, `site.theme.apply` and `site.submission.mark`.  **Python does not render
a site**, so the three steps that build a version look up the site and the page, check `site:publish` and then fail with a `step_error` (`render_on_client`, as the publish route
answers 409); `site.submission.mark` works as on Node.  A flow made for a site has `scope: { plugin: "site", id }`; deleting a site disables its enabled flows and
`DELETE /sites/{id}` answers `200 { "disabledFlows": n }` when some were disabled, else `204`.

## Site actions: buttons that start a flow (with the flows plugin)

A site keeps up to 50 actions (`site.actions`, the engine's `SiteAction`, column `Actions`; the site JSON does not carry them). A page links a button to one with `{ "type": "action", "actionId" }`;
the bundle carries `site.actions` and `site.flows` (true when the flows plugin is there: without it the engine leaves the buttons out). **Python does not render**: the engine's build of the buttons
is the client's job, the server stores and validates the actions, makes their flows and answers the press. Pinned by `tests/test_site_actions.py` and `tests/test_site_actions_press.py`.

- **Admin routes** (`/api/v1/qd/site`): `GET /action-recipes`; `GET|POST /sites/{id}/actions` (the id is random and never reused: `act-<12 hex>`, a POST cannot choose it); `POST /sites/{id}/actions/from-recipe`;
  `GET|PUT|DELETE /sites/{id}/actions/{id}` (PUT replaces an action that exists; DELETE is 409 `in_use` while a button uses it, removes the flow a recipe made, switches off any other flow that filters on the
  action, and answers 403 before anything changes when the person may not do that); `PUT .../enabled`, `PUT .../recipe`, `POST .../test`, `GET .../usage`; `GET /sites/{id}/automations` (filters
  `formId`, `actionId`, `kind`); `PUT /sites/{id}/automations/{flow:<id>|action:<id>}/recipe`; `DELETE /sites/{id}/automations/{id}`; `POST /sites/{id}/forms/{formId}/flows/{flowId}/test`.
  Commands `site actions list|recipes|add|set|enable|disable|remove|stats|test|usage` and `site automations list|set|remove|test`; MCP tools `site_actions_list` and `site_automations_list`.
- **Recipes**: `email-me`, `notify-me`, `create-task`, `call-url`, `run-flow`, `add-row` (never available), and the event recipes `entry-approved`, `page-not-found`, `publish-failed` (field `do`:
  `email-me`, `notify-me` or `create-task`). `to`, `url`, `flow` and `project` are literals (no `{{ }}`); `url` is `https` and a host the HTTP step may call (`FlowsService.check_http_target`); a recipe
  that makes tasks adds its flow to the project's members as the person (409 `recipe_needs` when they may not). The flows plugin keeps the marker `{recipe, params, hash}`; the flows HTTP API cannot set it.
- **The press** `POST /api/qd/site/public/sites/{siteId}/actions/{actionId}` (anonymous, urlencoded or JSON, 64 KB). Unknown, switched-off or unbound: 404. A site in maintenance: 503 with `Retry-After`;
  never published: a refusal. Every other refusal is counted (in memory, written to the action's counter row at most once a second) and answers one body
  `{ ok: false, message, redirect: null, code: "refused" }`: `origin` (the site's own addresses), `too_fast` (`_t` under 600 ms), `invalid_field`, `limit_visitor` / `limit_site` (per hour, in memory, bounded; an IPv6
  visitor counts by its /56 and a second bucket by its /48), `flow_unavailable`. A filled honeypot (`website`) is told it worked and starts nothing. A good press is a row kept 90 days (the purge job removes it)
  and the event `site:action-pressed` (audience `site:edit`; the page comes from `_page` or the `Referer` and may be forged). A browser form gets 303 and the cookie `qs_action`.

## Maintenance and the root site's 404

With the server's `server.errorPages` service (the core publishes it), a site answers the server's 503 page (`Retry-After: 120`) while Maintenance is on, and a live site at the root without hosts hands an unmatched address on first (a route of another plugin may serve it) and then answers **its own** 404 page for every address except `/api`, `/ws` and `/qd` (those get the server's page for a browser). A site under a path or host answers its own 404 as before. Without the service the root site answers its 404 directly. Pinned by `tests/test_site_root_not_found.py`.

## Console

The Site page (`@qodalis/console-module-site`) is copied into the package at build time (`npm run copy-console`, looking in
the sibling `qodalis-console/modules/site/dist` first and then in the npm package) and served at `/qd/modules/site`; without
it the plugin works the same, only without the page.

## Notes for the Python and .NET ports

See `src/__tests__/site-contract.test.ts` for what must be identical, and the notes in the final report of the Node
implementation: choices where the spec was silent are listed in `CHOICES.md` next to this file.

Python differences (with the reason):
- A route that raises `HTTPException(404)` outside `/api` also gets the server's 404 page for a browser (Starlette routes errors through one handler).
- Python does not render: publish, unpublish and rebuild (route and flow steps) answer 409 `render_on_client`; the client builds and uploads versions.

## Testing against real databases

`tests/test_site_real_databases.py` runs the store on a real PostgreSQL, MySQL or SQL Server when `QD_TEST_POSTGRES`, `QD_TEST_MYSQL` or `QD_TEST_MSSQL` is set (connection strings as the databases plugin takes them) and is skipped otherwise. Each case gets its own table prefix and drops its tables. With the variables set, `STORES` of the test helpers also holds the real engines, so every site test file that runs on memory and SQLite runs on them too (`pytest tests/test_site_*.py -k postgres`, `-k mysql`, `-k mssql`; one engine at a time, SQL Server serially).

```bash
docker run -d --name qd-site-verify-py-pg    -e POSTGRES_PASSWORD=pw -e POSTGRES_DB=site -p 127.0.0.1:56432:5432 postgres:17
docker run -d --name qd-site-verify-py-mysql -e MYSQL_ROOT_PASSWORD=pw -e MYSQL_DATABASE=site -p 127.0.0.1:56306:3306 mysql:8.4
docker run -d --name qd-site-verify-py-mssql -e ACCEPT_EULA=Y -e MSSQL_SA_PASSWORD='Verify_Pass1' -p 127.0.0.1:56433:1433 mcr.microsoft.com/mssql/server:2022-latest
# SQL Server: docker exec qd-site-verify-py-mssql /opt/mssql-tools18/bin/sqlcmd -S localhost -U sa -P Verify_Pass1 -C -Q "CREATE DATABASE site"
export QD_TEST_POSTGRES='postgres://postgres:pw@127.0.0.1:56432/site' QD_TEST_MYSQL='mysql://root:pw@127.0.0.1:56306/site'
export QD_TEST_MSSQL='Server=127.0.0.1,56433;Database=site;User Id=sa;Password=Verify_Pass1;TrustServerCertificate=true;Encrypt=false'
QD_TEST_REPORT=/tmp/step3.txt pytest tests/test_site_real_databases.py -p no:xdist   # QD_TEST_REPORT: the SQL Server step 3 before/after list
docker rm -f -v qd-site-verify-py-pg qd-site-verify-py-mysql qd-site-verify-py-mssql
```
Run the file alone and serially against SQL Server in an emulated container (an arm64 host runs the amd64 image).
