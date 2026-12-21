# qodalis-cli-server-plugin-reports

Reports for the Qodalis CLI server: define a report once (datasets from any **data provider**: the data explorer's sources, the
visual query builder, code handlers or a provider a plugin adds; parameters; stats, tables and charts), view it in the Qodalis
Console (a Reports page), download it (CSV, JSON, HTML, SVG; XLSX with `qodalis-cli-server-plugin-reports-xlsx`, PDF and PNG with
`qodalis-cli-server-plugin-reports-pdf`) and send it on a schedule. Managed from the Console, the web terminal (`reports`, including
creating and editing reports), MCP and the admin API. The same plugin exists on the Node and .NET servers; the contract is
`web-cli/docs/superpowers/specs/2026-12-19-reports-plugin-design.md`, and shared vectors (`2026-12-19-reports-vectors.json`) pin the
chart data, parameter presets, builder SQL and CSV output of all three.

```bash
pip install qodalis-cli-server-plugin-reports
pip install "qodalis-cli-server-plugin-reports[database]"   # reports kept in a database of the databases plugin
```

## Use

From the plugin loader (a server that discovers `qodalis_cli.plugins`) the plugin loads after the databases and jobs plugins and
picks the database, the scheduler, the data explorer and messaging services from the server. In code:

```python
from qodalis_cli import create_cli_server
from qodalis_cli_reports import CliReportsBuilder


async def stats(params, ctx):  # (params, context) -> rows | {"columns": [...], "rows": [...]}, sync or async
    return [{"plan": "free", "n": 12}, {"plan": "pro", "n": 5}]


result = create_cli_server()
# result.mount_plugin(jobs_plugin)                   # first, to run schedules: they are jobs

reports = (
    CliReportsBuilder()
    # .use_database(databases, "main")               # a database of the databases plugin; default: in memory
    # .use_jobs(jobs_plugin.scheduler)               # schedules are jobs; also use_data_explorer(...) and use_messaging(...)
    .public_base_url("https://example.com")          # links in messages
    .add_data_source("app.stats", stats)             # a source of the built-in "code" provider
    .add_report({
        "id": "app.plans", "title": "Plans", "parameters": [],
        "datasets": [{"id": "plans", "source": {"provider": "code", "source": "app.stats"}}],
        "blocks": [{"id": "by", "type": "chart", "dataset": "plans",
                    "chart": {"kind": "donut", "x": "plan", "series": [{"column": "n"}]}}],
    })
    # .use_delivery(my_delivery)                     # for schedules with delivery {"kind": "hook"}
    .build()
)
result.mount_plugin(reports)
# await reports.start()                              # optional, in your lifespan: fails early on a bad schema
```

`mount_plugin` publishes the service as `reports` and starts it in the background (the first request does it otherwise). The demo
(`demo/main.py`, with `demo/demo_reports.py`) wires all of it: the jobs and messaging plugins, the data explorer, the xlsx and
pdf exporters, two reports on seeded `customers` and `orders` tables of its SQLite source, and a custom data provider.

Reports are plain dicts with the wire's camelCase keys (`requiredPermission`, `datasets[].source`, ...); Python names (functions,
arguments, settings of the builder) are snake_case.

| Setting (`reports.settings.<key>`) | Default | Meaning |
|---|---|---|
| `database` | `""` | A database of the databases plugin for definitions, runs, schedules and favorites (`QcliReport*` tables, migration source `qcli-reports`; PostgreSQL, MySQL, SQL Server, SQLite); empty: in memory (lost on a restart) |
| `maxRows` | `50000` | Rows per dataset; more and the dataset is `truncated` |
| `timeoutSeconds` | `60` | Per run (every dataset shares it) |
| `runRetentionDays` | `30` | Stored runs and their files are deleted after this many days (at start and every hour) |
| `filesDir` | `""` | Export files, `<filesDir>/<runId>/<name>`; empty: `<dataDir>/reports/files` |
| `linkSecret` | `""` | HMAC key of download links; empty: generated once and kept in the reports database (table `QcliReportSettings`, key `reports.linkSecret`), or in `<dataDir>/plugin-data/reports/link-secret` with the in-memory store |

Options of the same names are their defaults; `public_base_url`, `data_sources`, `data_providers`, `exporters`, `reports`,
`delivery`, `background` (`False` in an API process, see below) and `configure(builder)` are read from code only
(`builder.add_plugin(entry, options)`).

## Definitions, datasets and runs

A report has parameters (`string`, `number`, `integer`, `boolean`, `date`, `datetime`, `dateRange`, `enum`, `multiEnum`), datasets
and blocks on a 12-column grid (`stat`, `table`, `chart`, `text`). Every dataset reads through a **data provider**:
`source: {provider, source, query?, model?, options?}`.

- `data-explorer` (built in): every source of the data explorer (SQL, Mongo, Elasticsearch, Redis, ...), through the server's
  `data-explorer` service with origin `reports`. A SQL **query** uses `@name` parameters (a `dateRange` `range` is bound as
  `@range_from` and `@range_to`; only the names the query uses are bound); a **model** (the visual builder) is compiled to SQL for the
  source's dialect (postgres, mssql, mysql, sqlite). Without the data explorer package the provider lists no sources.
- `code` (built in): handlers registered with `add_data_source(id, handler, info=None)`:
  `handler(params, context) -> rows | {"columns", "rows"}`, sync or async; `context` has `user`, `signal`, `max_rows`, `time_zone`,
  `services`; `params` holds the resolved parameters (`{from, to}` for a `dateRange`) and the bound names (`range_from`, `range_to`);
  `info` gives a title, a description and declared `params` the Console offers to add to the report. Using one needs `reports:admin`.
- Any other provider: subclass `IReportDataProvider` (`id`, `title`, `sources`, `can_use`, `execute`, optionally `schema`, `compile`,
  `validate`) and register it with `builder.add_data_provider(...)` or `reports.add_data_provider(...)` (a plugin that loads before
  reports shares it as `reports.providers:<its id>`). A provider id registered twice: the later replaces the earlier, logged.

A `dateRange` value is a preset (`last-7-days`, ...), a `{from, to}` object (`to` exclusive) or the text `from..to` people type
(terminal `--param range=2026-01-01..2026-01-31`, share links): there a date-only `to` is the last day **included**.

A run reads sources with the plugin's access, not the caller's (`reports:run` is enough to see the result), which is why writing
reports needs `reports:write` and the right to query the source. Chart data (bucketing in the run's time zone, aggregation, split,
top-N, percent) is computed by the server, so the Console, the terminal and every export draw the same numbers. Runs are stored
without rows; the rows and files are kept only for runs that were exported or scheduled.

## API (`/api/v1/qcli/reports`)

Lists answer `{ items, total }` (`page`, `size`). Errors answer `{ error, code, ... }` with the codes `not_found`, `invalid_definition`
(`path`), `invalid_parameter` (`parameter`), `unknown_column` (`column`), `unknown_source`, `builder_unsupported`,
`query_unsupported`, `source_forbidden`, `parameters_unsupported`, `stale_version`, `code_report`, `id_taken`, `jobs_unavailable`,
`format_unavailable`, `timeout`, `forbidden`, `link_expired`, `interrupted`, `no_worker`, `schedule_running`, `file_unavailable`.

| Method | Path | Permission |
|---|---|---|
| GET | `/?q=&category=&origin=&favorite=true` · `/categories` · `/{id}` · `/{id}/definition` | `reports:read` (+ the report's `requiredPermission`) |
| POST | `/` · `/import` · `/{id}/duplicate` · PUT `/{id}` (`version`, 409 when stale) · DELETE `/{id}` | `reports:write` |
| POST | `/preview` · `/compile {provider, source, model}` · GET `/providers` · `/sources?provider=` · `/sources/{provider}/{source}/schema` | `reports:write` (and the right to use the source) |
| POST | `/{id}/run` · GET `/{id}/export?format=&params=&timeZone=&dataset=&block=` · POST `/{id}/export` `{ format, params, timeZone, dataset, block, separator }` (202 when handed to a worker) | `reports:run` |
| GET | `/{id}/runs` · `/{id}/runs/{runId}` · `/{id}/runs/{runId}/export` · POST `.../link` · GET `/runs/{runId}` (a run handed to a worker) | `reports:read` / `reports:run` |
| GET, POST | `/definition-sources` · POST `/definition-sources/{id}/reload` | `reports:admin` |
| GET, POST, PUT, DELETE | `/{id}/schedules[/{sid}]` · POST `/{id}/schedules/{sid}/run-now` | `reports:schedule` |
| PUT, DELETE | `/{id}/favorite` | `reports:read` |
| GET | `/api/qcli/reports/files/{token}` | none (signed link) |

Permissions in the catalog: `reports:read`, `reports:run`, `reports:write`, `reports:schedule`, `reports:admin` (handler data sources
in UI reports). Audit events: `reports.report.create|update|delete|import|duplicate`, `reports.export`,
`reports.schedule.create|update|delete|run`, `reports.link.create`. `GET /capabilities` has a `reports` block:
`{ formats, queuedFormats, timeoutSeconds, schedules, delivery, builder, attachments }`.

## Exporters

| Format | Content |
|---|---|
| `csv` | One dataset (`dataset=`), or a zip with one CSV per dataset; UTF-8 with BOM, RFC 4180, `,` (`separator=semicolon` for `;`) |
| `json` | The run |
| `html` | One self-contained page (stats, tables, inline SVG charts, text); no external URL |
| `svg` | One chart block (`block=`) |
| `xlsx`, `pdf`, `png` | The `reports-xlsx` and `reports-pdf` plugins add them with `reports.add_exporter` |

A CSV cell of a text column that starts with `=`, `+`, `-`, `@`, a tab or a carriage return gets a leading `'`; XLSX writes such a
value as a string cell, never as a formula. File names are `<report-id>-<yyyy-MM-dd-HHmm>.<ext>` in the run's time zone. Links are
absolute: `public_base_url` when set, else the origin of the request that made them (the API, the terminal, MCP; the request's own scheme and `Host`; `X-Forwarded-Proto` and `X-Forwarded-Host` only with the server's `shell.trust_proxy` set; default ports dropped). A signed link (`base64url(runId.format.expiry).hmac`, HMAC-SHA256 with
`linkSecret`, at most `runRetentionDays`) serves a stored file without sign-in: `POST /{id}/runs/{runId}/link {format, expiresInHours?}`.

## Schedules and delivery

A schedule is `{ name, cron (5 fields), timeZone, params, formats, delivery, enabled }`. Each enabled schedule is a job of the jobs plugin,
`reports:schedule:<id>` (group `reports`, tags `reports`, `report:<id>`, overlap skip, evaluated in the schedule's `timeZone`); without
the jobs plugin the schedule routes answer 409 `jobs_unavailable`. A scheduled run resolves presets when it runs, keeps its rows, makes
each format's file and delivers:

- `{"kind": "hook"}`: the host's `delivery.deliver(run, files, schedule)` (`ICliReportDelivery`; files carry `bytes` and a signed `url`);
- `{"kind": "messaging", "channel", "to": [address | "user:<id>"], "attach"}`: the messaging plugin sends the template
  `reports.run.delivered` (defaults for email and chat; an admin's template wins). With `attach` and a provider that supports attachments
  the files are attached, else the message holds signed links (a scheduled delivery has no request, so links need `public_base_url`);
- `None`: stored only.

**Split API and worker**: register the plugin in both processes with the same database; give the API `background=False` so only the worker
registers jobs and cleans up. A schedule change publishes `reports.schedules.changed` on the server's event bus; the worker reloads on it
and every 5 minutes. What the API cannot do itself goes to the worker: see [API and worker](#api-and-worker).

## API and worker

A host that keeps Chromium (and the background work) out of its API runs the plugin twice: in the API with `background=False` and
no `reports-pdf`, in a worker with `background=True` and `reports-pdf`. Both use the same reports database, the same jobs plugin
and **the same files directory** (`filesDir`: a shared volume, the worker writes the file and the API serves its link). A process
that cannot do a piece of work hands it to one that can; without the jobs plugin nothing changes. The signed links need one key in both
processes: with a database store and no `linkSecret` it is generated once into `QcliReportSettings` (key `reports.linkSecret`), so
the API accepts the worker's links (an older `link-secret` file seeds it); a configured `linkSecret` always wins.

- **The channel** is a queue in the reports store, not the jobs scheduler (a scheduler only runs the jobs registered in its own
  process): a run in status `queued` that carries its request (`summary.work`). Every process with `background=True` and the jobs
  plugin looks at the queue every 5 seconds and takes the runs it can do (the claim is one atomic `UPDATE`, so two workers never run
  one). A queued run nobody takes fails after 10 minutes (`no_worker`), a `running` one of a worker that stopped fails as `interrupted`.
- **Which formats a worker has**: each worker writes a heartbeat row (`QcliReportWorkers`: its exporter formats and the time) at
  start and every minute, and deletes it on shutdown. One younger than 3 minutes is alive. `/capabilities` → `reports.formats`
  (this process), `reports.queuedFormats` (names of the formats only a live worker has; the API reads them every 30 seconds) and
  `reports.timeoutSeconds` (how long a client waits for queued work, plus 30 seconds).
- **Exports**: `GET` or `POST /{id}/export` (and `GET /{id}/runs/{runId}/export`, which reuses the stored run's rows) in a format this
  process lacks and a live worker has answers **202** `{ runId, reportId, status: 'queued', format }`. `GET /runs/{runId}` answers
  `{ runId, reportId, kind, status: 'queued' | 'running' | 'done' | 'failed', format?, queuedAt, error?, file? }`; `done` carries
  `file: { format, name, size, url, expiresAt }` with a signed link that works without signing in. A worker whose file is not in the
  API's `filesDir` ends the run as `failed` with `file_unavailable`. The worker publishes `reports:export-ready` (`runId`,
  `reportId`, `format`, `user`, `name`) or `reports:export-failed` (`error`) to the user who asked. With no live worker that has the
  format the answer stays 400 `format_unavailable` (`... and no worker that can make it is running`).
- **Run now** (`POST /{id}/schedules/{sid}/run-now`) from a process that does not run the background work, or whose schedule has a
  format only a worker makes, answers **202** `{ queued: true, job: 'reports:schedule:<sid>', runId }`; the worker triggers that
  job, which takes the run id, so its history and logs are in the jobs plugin and the run shows in `GET /runs/{runId}`. A schedule
  can use a format only the worker has.
- **Terminal and MCP**: `reports export <id> --format pdf` shows a progress line while the worker works (up to `timeoutSeconds` + 30
  seconds) and prints the link; `reports run-status <runId>` shows a run later. `reports_export` answers `{ status: 'queued', runId }`
  and `reports_run_status` (`reports:read`) follows it.

Builder: `work_poll(ms)` (default 5000, 0: no loop, call `service.process_work()`), `wait_poll(ms)` (default 1000).

## Definition sources

Code reports come from `add_report`, from other plugins and from **definition sources**: where a definition is a JSON file, a
configuration value, a folder of a package or an https address instead of code. A source answers its whole set on every load; the plugin
validates each definition like `add_report`, diffs it against the previous load and keeps the reports.

```python
(CliReportsBuilder()
    .definitions_from_config({"sales": {...}, "ops": json_string})                    # id "configuration"
    .add_definition_files(["reports/*.json", "extra/**/*.json"], base_dir=app_dir)    # id "files"; relative to the cwd by default; watched
    .add_definition_directory("/etc/app/reports", recursive=True)                     # id "directory"; every *.json; watched
    .add_package_definitions("my_package", "reports")                                 # id "embedded.my-package"; importlib.resources
    .add_definition_url("https://example.com/reports.json", refresh_minutes=15,       # id "url.example.com"; https only, refreshed
                        headers={"Authorization": "Bearer ..."})
    .add_definition_source(MySource())                                                # your own
    .state_dir("/var/lib/app/reports")                                                # seeded ids, last good copies of URLs
    .build())
```

A source is `id`, optional `title` (the Console's origin badge) and `mode`, `async load(ctx)` answering definitions (dicts, or
`LoadedDefinition(definition, detail)` to say where each came from) and optionally `watch(on_change) -> unsubscribe`:

```python
class DbSource:
    id = "db"
    title = "Reports table"
    mode = "code"                                   # or "seed"

    async def load(self, ctx):
        return [json.loads(row.json) for row in await fetch_rows()]

    def watch(self, on_change):                     # optional: call on_change() when the set may have changed
        return listen(on_change)                    # returns the unsubscribe function
```

Content of a file, URL or configuration value: one definition (an object), a list of them, or the export's `{ "definition": ... }` /
`{ "definitions": [...] }`; UTF-8 JSON; a `.json` that is not a definition is an error, other extensions are ignored.

- **Modes**: `code` (default): the reports are `origin: "code"` (read-only; edit and delete answer 409 `code_report`, *Duplicate*
  makes an editable copy), with `originSource` (the source id) and `originDetail` (file relative to the base directory, configuration
  key, URL without its query); a reload replaces changed reports and removes the ones the source no longer has. `seed`: a definition whose
  id is not in the store is imported once as a UI report (`origin: "ui"`); an existing id is never touched, and a report deleted in the
  Console is not created again (the seeded ids are kept per source in `<state dir>/seeded.json` as `seeded:<source>`; with an in-memory store they are forgotten with the reports).
- **Conflicts**: the same id in two `code` sources (or a source and `add_report`) stops the start, naming both; on a reload the new
  duplicate is refused. A `seed` id that is a code report is skipped with a warning.
- **Errors**: at the start, an invalid definition, an unreadable file, an unreachable URL without a cached copy or a failing `load` stops
  the server: `Reports: source <id>: <file|key|url>: <path>: <message>`. `fail_on_error=False` (the default of URL sources) logs it and goes on without that source's reports. On a reload the source keeps its previous reports; the error
  is logged once, shown as the attention item `reports.source:<id>` (level `error`, cleared by the next good load) and published as the event
  `reports:source-error` (`{ source, message, startup }`); `POST .../reload` answers 422 `source_error` then. A URL source keeps its last good
  copy in `<state dir>/url-cache/` and uses it when the address is down at the start.
- **URL**: the limits of `reports import --url` (https only, no localhost or private address, every resolved address checked, no
  redirects, 15 s, 1 MB).
- **Settings** (restart not needed): `definitionFiles`, `definitionDirectory` (relative to the server's data directory),
  `definitionUrls`, `definitionUrlToken` (secret, sent as `Authorization: Bearer`) and `definitionMode` build sources `settings.files`,
  `settings.directory` and `settings.url.<host>` that are rebuilt within seconds of a change (a failure at the start stops the server, as for
  a code source; a URL source does not).
- **Plugin options / other plugins**: the option `definition_sources` (a list of sources), and a plugin that loads before reports shares
  sources under `reports.definitionSources:<id>` (one source or a list).
- **See them**: `GET /definition-sources` (the built-in rows `code` and `plugins` first, which have nothing to reload), `POST /definition-sources/{id}/reload` (`reports:admin`), `reports origins` and
  `reports origins reload <id>` in the terminal, the MCP tool `reports_origins`. `GET /` accepts `origin=<source id>` as well as `code` / `ui`.

## Other plugins' reports

The plugin shares `ICliReports` as the `reports` service (`add`, `add_data_provider`, `add_data_source`, `add_exporter`, `run`). A plugin
that loads **after** reports uses it; one that loads **before** shares a function under `reports.definitions:<id>` (reports calls it
once with the service) and providers under `reports.providers:<id>`. The jobs ("Runs by outcome per day", "Failed runs by job"), audit
("Actions per user and day") and users ("Sign-ups per week") plugins ship reports this way.

## Terminal and MCP

The `reports` command works from the web terminal of any client. Reading: `reports list|show|run|export|runs|schedules`
(`reports run <id> --param range=last-30-days --tz Europe/Chisinau`; `reports export <id> --format csv` answers a signed link).
Authoring, as prompts with a flag of the same name each (interactive in the web terminal, flags only in scripts and jobs):
`reports create`, `edit`, `set`, `params`, `datasets`, `blocks`, `import`, `definition`, `duplicate`, `rm`, `preview`,
`schedules add|rm|enable|disable|run`. `reports origins` lists the definition sources and `reports origins reload <id>` reloads one
(`reports:admin`).

- `--param-options` (with `--param-def key:enum`): `key=a,b,c`, comma separated values, each optionally `value=Label`
  (`--param-options "status=open=Open,closed=Closed,archived"`); the same on the Node and .NET servers, and for `--options` of `params add`.
- `reports import --json '<definition>' | --url <https url> | --file <path> [--overwrite]`: `--file` is read **through the server's file
  storage** (the filesystem plugin; its allowed paths apply, a local path is never opened) and is refused when the server has none.
- A schedule runs now with `reports schedules run <schedule-id>` or `reports schedule run <report-id> <schedule-id>`.

MCP: `reports_list`, `reports_get`, `reports_run`, `reports_export` (a signed link, or `{ status: 'queued', runId }` when a worker makes the format), `reports_run_status`, `reports_providers`,
`reports_sources`, `reports_schema`, `reports_origins`, and, unless read-only, `reports_create`, `reports_update`, `reports_delete`, `reports_preview`,
`reports_compile`, `reports_schedule_create|update|delete`.

## Console page

The Console's Reports page (`@qodalis/console-module-reports`, group `insights`) is copied into the package by
`python scripts/copy_console.py` and served by the server at `/qcli/modules/reports` (Python servers serve every plugin page under `/qcli/modules/<id>`); a server without the build has no page.

## Engine API

```python
from qodalis_cli_reports import validate_definition, resolve_params, compile_query, run_report, compute_chart_data, render_chart_svg, BUILTIN_EXPORTERS
```

The engine (validation, presets, the builder's compiler for four dialects, the run engine, chart data, the SVG renderer and the csv,
json, html and svg exporters) is importable without the rest.
