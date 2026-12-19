# qodalis-cli-jobs

Background job scheduling plugin for [Qodalis CLI Server (Python)](https://github.com/qodalis-solutions/cli-server-python). Provides cron and interval-based job scheduling, execution history, retry policies, and a REST API for management.

## Install

```bash
pip install qodalis-cli-jobs
```

## Quick Start

1. Implement `ICliJob`:

```python
from qodalis_cli_server_abstractions.jobs import ICliJob, ICliJobExecutionContext
import asyncio

class HealthCheckJob(ICliJob):
    async def execute_async(
        self, context: ICliJobExecutionContext, cancellation_event: asyncio.Event
    ) -> None:
        context.logger.info("Running health check...")
        # your logic here
        context.logger.info("Health check passed")
```

2. Build the plugin and mount it:

```python
from qodalis_cli_server_abstractions.jobs import CliJobOptions
from qodalis_cli_jobs import CliJobsBuilder

jobs_plugin = (
    CliJobsBuilder()
    .add_job(
        HealthCheckJob(),
        CliJobOptions(
            name="health-check",
            description="Periodic health check",
            group="monitoring",
            tags=["health", "nightly"],
            interval="30s",
        ),
    )
    .build()
)

# Using create_cli_server:
result.mount_plugin(jobs_plugin)

# Or on an existing FastAPI app:
app.include_router(jobs_plugin.router, prefix=jobs_plugin.prefix)

await jobs_plugin.scheduler.start()
```

### Inside a job

The `ICliJobExecutionContext` gives a run:

- `logger`: the run's log lines (`info`, `warning`, ...), kept with the execution.
- `properties`: the run's own values, saved with the execution (whatever its outcome) and returned by the API, e.g. `context.properties["items"] = 32`. Values must serialize to JSON.
- `discard()`: leaves a completed run out of the history, for a frequent job whose run found nothing to do. Failed runs are always kept; the job's last run is still updated.

```python
class SyncOrdersJob(ICliJob):
    async def execute_async(self, context, cancellation_event):
        synced = await sync_orders()
        if synced == 0:
            context.discard()
            return
        context.properties["synced"] = synced
```

To run a job from your own code (e.g. when something happened), use the plugin's scheduler (`ICliJobScheduler`):
`await jobs_plugin.scheduler.trigger("sync-orders")`; `scheduler.jobs` lists the registrations with their status.
Python has no service container, so there is no per-run service scope (the .NET `context.Services`).

## Configuration Options

| Option | Type | Default | Description |
|--------|------|---------|-------------|
| `id` | `str \| None` | Name (`name-2`, ... for duplicates) | Stable id in the API, the history and the saved state; an explicit duplicate raises |
| `name` | `str \| None` | Class name | Job display name |
| `description` | `str \| None` | Name | Human-readable description |
| `group` | `str \| None` | `None` | Logical grouping |
| `tags` | `list[str]` | `[]` | Free-form labels to filter jobs by (`country:ro`, `bank`): each 1-64 characters without commas, at most 20, trimmed, duplicates (ignoring case) dropped. Job info always carries `tags` |
| `schedule` | `str \| None` | `None` | Cron expression (5-field) |
| `time_zone` | `str \| None` | `None` (UTC) | IANA time zone the cron `schedule` is evaluated in (`Europe/Chisinau`; see [Time zone of a cron schedule](#time-zone-of-a-cron-schedule)) |
| `interval` | `str \| None` | `None` | Fixed interval (`30s`, `5m`, `1h`, `1d`); across restarts and pauses the next run is the last run plus the interval (right away when that has passed) |
| `run_on_start` | `bool` | `False` | Run when the scheduler starts unless the job ran recently (active jobs only): an interval job when it never ran or its interval has passed, a cron job when it never ran or missed an occurrence, a job without a schedule on every start |
| `enabled` | `bool` | `True` | Whether the job starts active. `False` keeps it stopped whatever state was saved; otherwise a saved pause or stop (made from the API) is kept across restarts |
| `max_retries` | `int` | `1` | Retry count on failure |
| `timeout` | `str \| None` | `None` | Max execution duration (same format as interval) |
| `overlap_policy` | `str` | `skip` | What a due run does when every slot is taken: `skip`, `queue` or `cancel` (see [Concurrency](#concurrency)) |
| `max_concurrent_runs` | `int` | `1` | Runs of the job at the same time (an integer >= 1) |
| `history` | `CliJobHistoryOptions \| None` | `None` | The job's own history retention (see [History Retention](#history-retention)) |

## Time zone of a cron schedule

`time_zone` (an IANA name such as `Europe/Chisinau`) in the job options is the zone the `schedule` cron is evaluated in, across daylight
saving changes: `0 9 * * *` with `America/New_York` runs at 09:00 New York time all year. Default: UTC, as before. It applies to the next
run, the missed-run check at start, `update_options(job_id, time_zone=...)` (`None` goes back to UTC) and validation; job info
(`GET /jobs`) shows `timeZone` for a cron job (`null` otherwise), and `PUT /jobs/{id} { "timeZone": "Europe/Chisinau" }` sets it like
`schedule` (an unknown zone answers 400 `INVALID_TIME_ZONE`; leaving it out keeps it). A fixed hour that happens twice when the clocks go
back runs once (at its first pass); a cron with a wildcard hour (`0 * * * *`) runs in both passes; an hour that is skipped runs right
after the change.

## Concurrency

A job runs at most `max_concurrent_runs` times at once. A run holds its slot from its start to its end, **its retries
and the delays between them included**, so a timer tick or a trigger during a retry delay never starts a second run.
When a run is due (timer, trigger, run on start) and every slot is taken, `overlap_policy` decides:

- `skip`: the due run is dropped; a trigger is refused (`409 JOB_ALREADY_RUNNING`).
- `queue`: one run waits and starts when a slot frees. Queued runs coalesce: several due runs while full make one more
  run, not a backlog. A trigger answers `200 { "message": "Job queued", "queued": true }`.
- `cancel`: the oldest run is cancelled and the new run waits (`queued: true`) until that run has ended, so the limit
  holds even for a job that ignores its cancellation. Due runs while it waits merge into it and cancel nothing else.
  A trigger answers `{ "message": "Job queued", "queued": true }`.

Taking a slot happens without yielding to the event loop, so due runs at the same moment never exceed the limit.
Lowering `max_concurrent_runs` cancels nothing: running runs finish and new ones start once fewer are running; raising
it starts a queued run at once. `POST /{id}/cancel` (`cancel_current`) cancels every running run (and a retry to come)
and drops a queued run; `stop` does the same and disables the schedule.

A cron job's next run follows the occurrence that fired (the next occurrence after now when that has passed), so a
timer that fires early never runs one occurrence twice. When the scheduler starts, runs of its jobs that the store
still has as `running` (cut off by a previous process) are finished as `cancelled` with the error
`Interrupted: the server stopped during the run`, completed at their last log entry (else their start); no events are
published for them.

## History Retention

The plugin keeps every run unless history retention is configured (off by default). Set it on the builder:

```python
from qodalis_cli_server_abstractions.jobs import CliJobHistoryOptions, JobHistoryRetention

plugin = (
    CliJobsBuilder()
    .set_history_retention(JobHistoryRetention(
        max_age="30d",              # delete runs older than this
        max_runs_per_job=500,       # keep at most this many runs per job (newest kept)
        failed_max_age="90d",       # optional: failed runs kept longer
        failed_max_runs_per_job=None,
        prune_interval="6h",        # how often the plugin prunes (default "1d")
    ))
    .add_job(FetchJob(), CliJobOptions(id="fetch", interval="30m",
                                       history=CliJobHistoryOptions(max_runs_per_job=50)))
    .add_job(ReportJob(), CliJobOptions(id="monthly-report", schedule="0 0 1 * *",
                                        history=CliJobHistoryOptions(keep_all=True)))
    .build()
)
```

- Durations take the `interval` format (`30s`, `5m`, `12h`, `30d`) or a `datetime.timedelta` and must be positive;
  counts are integers >= 1. Invalid values raise `ValueError` (at `set_history_retention`, or when the job registers).
- A run is deleted when it breaks **any** limit that is set: older than `max_age`, or not among the newest
  `max_runs_per_job` runs of its job.
- Failed runs (status `failed`) use `failed_max_age` / `failed_max_runs_per_job` when set, else the normal limits;
  timed-out and cancelled runs follow the normal limits. With `failed_max_runs_per_job` the newest N failed runs are
  kept and the other runs counted on their own against `max_runs_per_job`; without it every run of the job counts
  against `max_runs_per_job`, newest first.
- **Never deleted:** running executions and the latest run of each job (they still take a place in the count).
- Runs of job ids that are no longer registered follow the global limits, so the history of removed jobs does not grow.
- **Per job:** `CliJobOptions.history` (`CliJobHistoryOptions`, the same four limits plus `keep_all`). A field set there
  replaces the global one for that job; `keep_all=True` keeps every run. Per-job limits work without global ones.
- With any limit in effect (global, or a job's `history` with a limit; `keep_all` alone does not count), the plugin
  registers the system job **`jobs:prune-history`** (id and name, group `system`, tag `system`, interval
  `prune_interval`, default one day, and `run_on_start`: it runs at startup when due or never ran). Each run deletes the runs that break the limits, sets its
  `deleted` property to how many and logs it, and publishes `job:runs-deleted` (`count`) per job it pruned. Pause,
  resume or trigger it like any job; its own history follows the global limits. Call
  `await scheduler.prune_history()` to prune from your own code.
- Job info (`GET /`, `GET /{id}`, `jobs_list`, `jobs_get`) carries `historyRetention`: the limits in effect,
  `{ "maxAge": "30d", "maxRunsPerJob": 50, "failedMaxAge": "90d", "failedMaxRunsPerJob": null, "overridden": true,
  "keepAll": false }` (unset limits are `null`; a `keep_all` job has every limit `null` with `overridden` and `keepAll`
  `true`), or `null` when nothing applies.

### At runtime: the `jobs` config provider

The plugin brings the `jobs` config provider (`config_providers`, registered by `mount_plugin`): section `history`
with `maxAge`, `maxRunsPerJob`, `failedMaxAge` and `failedMaxRunsPerJob`, changeable from the Console's Config page,
`config set jobs.history.maxAge 30d` or MCP `config_set`; the next `jobs:prune-history` run applies them
(`scheduler.set_history_defaults(retention)`). `pruneInterval` is read-only (set in code). Changes are kept in the
server's config store, so they survive a restart with a file, database or Redis store;
`CliJobsBuilder().set_config_store(store)` gives the provider a store of its own instead of the server's default one
(the host's `CliServerConfigOptions(stores={"jobs": ...})` still wins).

## REST API

All endpoints are mounted at the plugin's built-in prefix (`/api/v1/qcli/jobs`).

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/` | List the jobs; `?tag=a&tag=b` (repeatable or comma-separated) lists only those that have every tag, ignoring case |
| GET | `/{id}` | Get job details |
| POST | `/{id}/trigger` | Trigger immediate execution |
| POST | `/{id}/pause` | Pause scheduled execution |
| POST | `/{id}/resume` | Resume a paused job |
| POST | `/{id}/stop` | Stop job and cancel if running |
| POST | `/{id}/cancel` | Cancel current execution only |
| PUT | `/{id}` | Update job options (`description`, `group`, `tags` (replaces them, `null` clears, invalid tags are 400 `INVALID_VALUE`), `schedule`, `timeZone` (`null` goes back to UTC; an unknown zone is 400 `INVALID_TIME_ZONE`), `interval`, `maxRetries`, `retryDelay`, `retryStrategy`, `timeout`, `overlapPolicy`, `maxConcurrentRuns`); an invalid value answers 400 (`INVALID_VALUE` for `maxConcurrentRuns`) |
| GET | `/{id}/history` | Paginated execution history |
| GET | `/{id}/history/{exec_id}` | Execution detail with logs |
| DELETE | `/{id}/history/{exec_id}` | Delete one finished run and its logs |
| DELETE | `/{id}/history` | Delete every finished run of the job: `?status=` deletes only the runs with that status (e.g. `failed`) |
| GET | `/executions` | Executions across jobs, newest first: `?job=a,b&group=&tag=&search=&status=&since=&limit=&offset=` |
| GET | `/stats` | Run statistics for charts: `?since=&until=&buckets=&job=&group=&tag=&search=&status=` (default the last 24 h in 24 columns) |

A job (`GET /`, `GET /{id}`, MCP `jobs_get`/`jobs_list`) has `tags`, `maxConcurrentRuns`, `runningExecutionIds` (the running
runs' executions, oldest first; empty when idle), `currentExecutionId` (the newest of them, or `null`) and `queued`
(a run waits for a slot). `activeRuns` counts the runs holding a slot: also those before their first attempt and between
attempts (retry delays), when `runningExecutionIds` is empty; a trigger is refused once it reaches `maxConcurrentRuns`.

`job` may be repeated or comma separated; `group` selects the jobs of that group (case-insensitive, intersected with
`job`); `tag` (repeated or comma separated) keeps the jobs that have every tag (case-insensitive); MCP `jobs_list` takes
`tags` the same way; `since` is an ISO 8601 time; `limit` is clamped to 1..100.

**Job filters on the server** (`GET /stats` and `GET /executions`, for hosts with many jobs: no id list in the URL). Besides
`job`: `search` (case-insensitive substring of the job's id, name, description, group or a tag), `status` (a job state: `all`, `active`,
`running`, `paused`, `stopped` or `failing` (the last run failed); anything else on `/stats` is 400 `INVALID_QUERY`), `tag` (repeatable, all must match) and
`group`. They combine with AND and with `job`; a filter that matches no job answers empty results, not every job. On
`/executions` only `all`, `active`, `paused`, `stopped` and `failing` pick jobs; `running` and every other value (`failed`,
`completed`, ...) is the run-status filter as before. The server announces the filters in `GET /api/qcli/capabilities` (and the versioned one) as
`"jobs": { "filters": ["search", "status", "tag", "group"] }` when the jobs plugin is mounted (the plugin result's `job_filters`). Executions carry `properties`, the job's own
values. `GET /stats` counts every run started in `[since, until)` (it pages through the storage's execution query, so
any storage works) per time column by outcome (`succeeded`, `failed`, `cancelled`, `running`), with totals and per-job
figures (`successRate`, `avgDuration`, `p95Duration`, `maxDuration`, `lastFailureAt`, the 12 newest runs as `recent`: `{ id, status, startedAt, duration }`, `id` being the execution id for `GET /{jobId}/history/{id}`); `buckets` is
clamped to 1..200 and a bad time answers `400 { "error": "..." }`.

`DELETE /{id}/history/{exec_id}` answers `200 { "message": "Run deleted" }`, `404 { "error", "code": "JOB_NOT_FOUND" }`
for an unknown job, `404 { "error", "code": "EXECUTION_NOT_FOUND" }` for a run that is missing or belongs to another
job, `409 { "error", "code": "EXECUTION_RUNNING" }` for a running run and `501 { "error", "code": "NOT_SUPPORTED" }`
when the storage cannot delete runs. `DELETE /{id}/history` never deletes running runs and answers `200 { "deleted": n }`,
with the same 404 and 501 answers. From code: `await scheduler.delete_execution(job_id, exec_id)` and
`await scheduler.delete_executions(job_id, status=None)` (returns the count). Keep job ids stable (`id`): saved pauses and history are found again by id after a restart.

## Events

Mounted with `result.mount_plugin(jobs_plugin)`, the scheduler publishes its events on the server's event bus
(`result.event_bus`) with the audience `jobs:read`: `job:started`, `job:completed`, `job:failed`, `job:cancelled`,
`job:timed_out`, `job:retrying`, `job:paused` / `job:resumed` / `job:stopped` (with `status`: `paused`, `active`,
`stopped`), `job:triggered`, `job:updated` (after an options change) and `job:runs-deleted` (`executionId` for one run,
`count` for a bulk delete). They come from the scheduler's methods, which the REST API, the MCP tools and your own code
all call, so each action is published once. See the server README, *Server Events*, for the wire format.

`build(broadcast_fn=None, event_bus=None)`: `event_bus` sets a bus of your own (mounting keeps it). `broadcast_fn`
(an async function taking a JSON string) still works for a scheduler used without a bus: it receives the same events,
flat, for every socket.

## MCP tools

When mounted with `result.mount_plugin(jobs_plugin)` on a server with the MCP endpoint enabled, the plugin adds the `jobs_list`, `jobs_get {id}`, `jobs_history {id, limit?}` (`jobs:read`) and `jobs_trigger`, `jobs_pause`, `jobs_resume`, `jobs_stop`, `jobs_cancel` `{id}` and `jobs_delete_runs {id, execution?, status?}` (`jobs:manage`) tools. They use the same scheduler as the REST API. See the server README, *MCP endpoint*.

## Custom Storage

By default, execution history is stored in memory. Provide a custom `ICliJobStorageProvider` for persistence:

```python
plugin = (
    CliJobsBuilder()
    .set_storage_provider(MyDatabaseStorageProvider())
    .add_job(HealthCheckJob(), CliJobOptions(name="health-check", interval="30s"))
    .build()
)
```

Besides saving and reading executions and states, a store may implement `query_executions(query)` (executions
across jobs; the default merges `get_executions` per job and raises `NotImplementedError` for every job, where the
scheduler merges the registered jobs instead), `delete_execution(id)` (deletes the run and its logs, for `discard()` and the `DELETE .../history` routes; the
default keeps the run, and the routes then answer `501 NOT_SUPPORTED`),
`prune(before)` (delete executions older than `before`; the default keeps everything) and
`prune_history(limits, default, now)` (delete the runs that break their job's limits: `limits` maps each registered
job id to its `JobHistoryLimits`, `None` to keep all; other job ids use `default`, the global limits; never a running run
or a job's latest; returns the count per job id. `JobHistoryLimits.expired_ids(executions, now)` selects one job's runs
in memory, a database store should delete set-based). History retention uses `prune_history`; for a store without it, it falls back to `prune(before)` with the
global `max_age` (the longer `failed_max_age` when set), without count limits, per-job overrides or the kept latest run.
A store may also implement `summarize_executions(since, job_ids=None)`: per job and status, the number of runs started
since a time and the start of the newest one (`JobExecutionSummary`), without loading the runs (a database store uses a
`GROUP BY`); the default reads the runs through `query_executions` a page at a time and groups them.

Lists may leave the log entries out: `JobExecutionQuery.include_logs` (default `False`) asks for them, and a store that
leaves them out sets `log_count` on each run (the API's `logCount` reads `log_entry_count`, either one).
`get_execution` returns one run with its logs; the run detail endpoint, `server jobs logs` and the Console read logs
through it, and the scheduler asks for the logs of the runs it finishes after a restart. The in-memory store keeps the
logs in its lists.

## Console page

The Qodalis Console's Jobs page is the module `@qodalis/console-module-jobs` (formerly
`@qodalis/cli-dashboard-module-jobs`), embedded in this package (`qodalis_cli_jobs/console`, copied at build by
`scripts/copy_console.py` from the sibling `qodalis-console` repo (or `cli-server-dashboard`), else the npm package
under either name) and served at `/qcli/modules/jobs`, outside the API, when the plugin is mounted; it is listed as a
Console extension (permission `jobs:read`), with cards on the Overview (`widgets`: `overview`), entries in the command
palette (`palette`) and a search (`/?q=`). `CliJobsBuilder().set_console_dir(path)` serves another build,
`set_console_dir(False)` leaves the page out.

The old names still work: `set_dashboard_dir`, the result's `dashboard_pages` and `JOBS_DASHBOARD_PAGE`.

## Terminal commands

The plugin has no server-side command: the web CLI plugin [`@qodalis/cli-server-jobs`](https://www.npmjs.com/package/@qodalis/cli-server-jobs)
drives its REST API as `server jobs`. Permissions on a protected server: `jobs:read` for reading, `jobs:manage` for
changes.

| Command | Permission | Does |
|---|---|---|
| `server jobs list` (`ls`) | `jobs:read` | Jobs of every connected server (`--group`, `--tag`) |
| `server jobs info <name\|id>` | `jobs:read` | Schedule, retries, timeout, overlap policy, current and last run |
| `server jobs history <name\|id>` | `jobs:read` | Past runs: status, start, duration, attempt, error |
| `server jobs runs [--job <id>] [--status failed] [-n 20]` | `jobs:read` | The latest runs of every job, newest first (`GET /executions`) |
| `server jobs stats` | `jobs:read` | Runs of the last 24 hours: outcomes, success rate, average and p95 duration, per job (`GET /stats`) |
| `server jobs logs <name\|id>` | `jobs:read` | Log entries of the latest run, or of one run |
| `server jobs watch` | `jobs:read` | Job events live (Ctrl+C stops) |
| `server jobs trigger <name\|id>` | `jobs:manage` | Runs a job now |
| `server jobs pause <name\|id>`, `server jobs resume <name\|id>` | `jobs:manage` | Takes a job off its schedule, puts it back |
| `server jobs stop <name\|id>`, `server jobs cancel <name\|id>` | `jobs:manage` | Stops the job (schedule off, run cancelled), or cancels only the run in progress |
| `server jobs edit <name\|id>` | `jobs:manage` | Edits description, group, tags, schedule, retries, timeout, overlap policy |
| `server jobs history clear <name\|id> [--status failed] [--yes]` | `jobs:manage` | Deletes the finished runs of a job (`DELETE /{id}/history`); asks unless `--yes` |
| `server jobs history rm <name\|id> <run-id> [--yes]` | `jobs:manage` | Deletes one run (`DELETE /{id}/history/{execId}`); asks unless `--yes` |

History retention is also a setting: `config get jobs` / `config set jobs.history.<key> <value>` (core `config` command).

## Install from the Console

Installable at runtime from the server plugin store (the Console's Plugins → Store, or
`admin plugins install jobs`; it loads at the next start), or in code through the same entry, its options the
defaults of the settings below (a saved setting overrides them):

```python
from qodalis_cli_jobs import plugin as jobs

builder.add_plugin(jobs, {...})
```

Entry point `jobs = "qodalis_cli_jobs.plugin:create_plugin"` (group `qodalis_cli.plugins`), load order 50. Its settings
(provider `jobs`, section `settings`; `config set jobs.settings.<key> <value>`, then a restart):

No settings of its own.

## License

MIT
