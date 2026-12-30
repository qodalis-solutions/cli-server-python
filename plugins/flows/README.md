# qodalis-server-plugin-flows

Flows for the Qodalis Python server: automations of one trigger (manual, event, schedule) and steps that run commands,
call HTTP APIs, publish events, notify, wait and branch. A flow is a draft you edit and published versions that run;
runs are durable (retries, waits, history survive a restart). Built in the Console's Flows page, through the API, or in
code.

## Install

```python
from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_flows import QdFlowsBuilder
from qodalis_server_abstractions import COMMANDS_EXECUTOR_SERVICE

result = create_qd_server(QdServerOptions(...))
services = result.builder.plugin_services
result.mount_plugin(
    QdFlowsBuilder()
    .use_memory()  # or .use_database(databases_plugin.databases, "main")
    .set_scheduler(jobs_plugin.scheduler)
    .set_executor(lambda: services.get(COMMANDS_EXECUTOR_SERVICE))
    .set_notifications(lambda: result.builder.notifications)
    .build()
)
```

Or as a plugin entry (`flows`, the same package installed from the Plugin store, with the option `database`). Mount the jobs plugin before it to run
schedule triggers and the daily prune job (`flows:prune-runs`). The Python demo (`demo/main.py`) wires it with the example flows of `demo/flows`.


## Settings

| Key | Default | What it does |
|---|---|---|
| `database` | empty | A database of the databases plugin keeping flows and runs (tables `QdFlow*`, migration source `qd-flows`); empty: in memory, lost on a restart (the Console shows a notice) |
| `definitionFiles`, `definitionDirectory`, `definitionMode` | empty, empty, `code` | Flows from `*.flow.yaml` files and folders (see "Flows from files and code") |
| `httpAllowedHosts` | empty | Hosts the HTTP step may call (`*.example.com` allowed); empty: any public host |
| `cacheNamespaces` | empty | Cache namespaces besides `flows.steps` that a `cache.invalidate` step may name (see "More blocks"); empty: only `flows.steps` |
| `maxRunSeconds` | 86400 | A run that was active (since it started or was last resumed after a wait, a task or an event wait) for longer than this ends `timed_out`; waiting does not use it up |
| `maxRunDays` | 30 (max 365) | A run older than this, waits and tasks included, ends `timed_out`; a task `due`, a wait or an event wait longer than this is an issue when the flow is published |
| `maxRunSteps` | 10000 (max 100000) | The steps one run may enter (each pass of a loop counts); over it the run fails with `step_limit` |
| `runRetentionDays` | 30 | Finished runs older than this are deleted daily |
| `workerIntervalMs` | 2000 | How often an instance looks for runs to advance |
| `maxParallelRuns` | 10 | Runs one instance advances at a time |

**Expression context.** `trigger`, `steps.<id>.output`, `vars`, `run` (`id`, `correlationId`, `hops`, `startedAt`) and `flow`. On an
error branch `run.error` is `{ step, code, message }` of the failure that led there (a `continue` too); it stays the last failure of
the run until another step fails, and is absent before any.

Options of code (a plugin entry): `steps` (host step types, `<prefix>.<name>`, not `trigger.`, `control.`, `action.` or `cache.`), `secrets` (a map or
function for `secrets.<NAME>`), `configure(builder)` (a function of the builder).

## Permissions

`flows:read` (see everything, reach the API), `flows:edit` (create, edit, duplicate, delete), `flows:publish` (publish,
enable, disable), `flows:run` (run, cancel, retry), `flows:tasks` (see and work on tasks for people), `flows:cache` (a flow may delete cache entries: the `cache.invalidate` step; the flow must grant it and its publisher must hold it), `flows:admin` (definition sources, pruning, every task: reassign, cancel). The API gate only needs
`flows:read`; the service checks the finer permission per action, so a `flows:run`-only token can run but not edit.

## A first flow with curl

```bash
BASE=http://localhost:8048/api/v1/qd/flows
curl -s $BASE/steps | head -c 300                     # the step catalog (ETag; 304 on If-None-Match)
curl -s -X POST $BASE -H 'content-type: application/json' -d '{
  "name": "hello", "title": "Say hello",
  "definition": { "schema": 1,
    "nodes": [
      { "id": "trigger", "type": "trigger.manual", "config": {} },
      { "id": "greeting", "type": "control.set", "config": { "values": { "text": "Hello, {{ coalesce(trigger.input.name, '"'"'world'"'"') }}!" } } },
      { "id": "done", "type": "control.end", "config": { "output": { "greeting": "{{ vars.text }}" } } } ],
    "edges": [
      { "id": "e1", "from": "trigger", "to": "greeting", "port": "out" },
      { "id": "e2", "from": "greeting", "to": "done", "port": "out" } ] } }'
curl -s -X POST $BASE/hello/publish -H 'content-type: application/json' -d '{}'
curl -s -X POST $BASE/hello/run -H 'content-type: application/json' -d '{"input":{"name":"Ana"}}'   # { "runId": "..." }
curl -s $BASE/runs/<runId>                             # status, output, state
```

Errors are `{ "error": "<code>", "message": "...", "field"?: "..." }` with details (for example `issues` of an invalid
definition). Lists are `{ items, total }`.

## Overview: `GET /stats`

`GET /api/v1/qd/flows/stats?range=1h|24h|7d` (`flows:read`; 24h by default, anything else, a repeated `range` too, is 400 `invalid_field` on `range`; the permission is checked first) answers whether the flows are healthy, computed from the stored runs (the same on every copy and after a restart, no sampler) and kept in the server's cache for 10 seconds per range (`flows:stats:<range>`, tag `flows:stats`). The route is declared before `/{id}`, so a flow named `stats` cannot be fetched at that path (as `runs` and `steps`).

| Field | Meaning |
|---|---|
| `range`, `from`, `to`, `bucketSeconds` | `to` is the next bucket boundary after now (UTC), `from` is `to` minus the range; buckets are 60 s for `1h` and 3,600 s for `24h` and `7d` |
| `flows` | `total` and `enabled` flows |
| `now` | runs `running`, `waiting` and `queued` at this moment (not limited by the range) and `waitingSince`, the oldest time a waiting run has waited since (`null` when none waits) |
| `runs` | runs **created** in `[from, to)` by their status now: `completed`, `failed`, `timedOut`, `cancelled`, `active` (queued, running, waiting) and `total` (their sum); debug runs count |
| `durationMs` | `avg` (whole number, halves round up), `p95` (nearest rank) and `max` of `completedAt - startedAt` over the finished runs of the range that have both, the 5,000 most recently completed at most; `sample` is how many; all three `null` for an empty sample |
| `buckets` | one per bucket, dense, oldest first: `at`, `started` (every run created in it), `completed`, `failed` (failed and timed out) |
| `topFlows` | at most 10, most runs first, then name, then flow id: `runs`, `failed` (failed and timed out), `avgMs` (from the same sample, `null` without), `lastRunAt`; the name is the one stored on the flow's latest run, so a deleted flow keeps its name |
| `failing` | at most 10 flows with a failed or timed-out run, most failures first, then the most recent failure, then flow id: `failed`, `lastFailedAt` (`completedAt`, else `createdAt`, of the latest failure) and `lastError` (its error code, `null` without) |

The store groups the counts (`run_stats`: by flow and status, by bucket and status, active runs by status) and reads rows only for the duration sample; `last_failure_codes` reads one row per failing flow. Times are stored as ISO strings, so a bucket is a prefix of the string (`GROUP BY SUBSTR(CreatedAt, 1, 16)` per minute or `13` per hour; `SUBSTRING` on SQL Server) and the same statements run on SQLite, PostgreSQL, MySQL and SQL Server. The range uses the `CreatedAt` index. The answer is the Node server's, field for field (shared vectors `tests/fixtures/2026-12-26-flows-stats-vectors.json`).

## Flows as YAML

YAML is how flows are written by hand, shown as code and moved between servers; the server owns the format (reader,
writer and the JSON Schema), so every server writes the same bytes.

```yaml
name: big-orders
title: Tell sales about big orders
enabled: true
permissions: [messaging:send]
variables:
  region: eu
trigger:
  type: event
  event: store:order.created
  filter: data.total > 100
steps:
  - id: is_vip
    type: if
    condition: trigger.data.total > 1000
    then: tell_sales
    else: done
  - id: tell_sales
    type: messaging.send
    with:
      channel: email
      to: sales@example.com
      subject: Big order {{ trigger.data.id }}
    retry:
      times: 2
      delay: 30s
      strategy: exponential
    timeout: 1m
    on_error: done
  - id: done
    type: end
```

- **Keys of a document**, in this order when written: `name`, `title`, `description`, `enabled`, `permissions`,
  `variables`, `limits` (`max_concurrent_runs`, `overlap`, `max_queued`), `trigger`, `steps`, `layout`.
- **Types**: the built-in ones have short names (`set`, `if`, `switch`, `wait`, `command`, `http`, `publish_event`,
  `notify`, `end`, `fail`, `task`, `log`, `check`, `loop`, `wait_for_event`, `run_flow`; triggers `manual`, `event`, `schedule`, `webhook`); the full names (`control.if`) are read too. A plugin's
  step keeps its full name.
- **Settings** of a built-in type are written on the step in snake_case (`expect_status`); a plugin step's are under
  `with`, as the plugin names them.
- **Wiring**: without `next` a step goes to the following step in the list (the last one ends the flow); `next: <id>` or
  `next: end` says otherwise. `if` has `then` and `else`; `switch` a `cases` map (`case: step`) and `default`; `on_error` is a
  step id, `continue` or `fail`. The trigger goes to the first step unless it says `next`. `end` is not a usable step id.
- Plain scalars are read by the YAML 1.2 core rules (`yes`, `no`, `on` and `1_000` are strings). Anchors, aliases, tags
  and merge keys are refused (`yaml_unsupported`), as duplicate keys and texts over 256 KB. JSON is YAML, so it reads too.
- Errors are `{ line, column, code, message }` pointing at the key or value at fault.

**API**: `GET /flows/schema` (the JSON Schema of a document, built from the step types available now; `ETag`),
`POST /flows/yaml/check` (`{ yaml }` → `{ flows, errors }`, never writes), `POST /flows/yaml` (`{ name?, title?,
description?, enabled?, definition }` or `{ ids }` → `{ yaml }`), `POST /flows/import` (`{ yaml, overwrite? }` → `{ flows:
[{ id, name, created }] }`; all flows or none; new flows are drafts, disabled, unless the text says `enabled: true`, which
publishes and enables them and needs `flows:publish` and every permission the flow lists; `overwrite` replaces the draft of
a flow made in the Console; a flow of a file or of code is never overwritten). Bodies are at most 256 KB.

**Terminal**: `flows check --definition <yaml>`, `flows export <name> [--json]`, `flows show <name> --yaml`,
`flows import --definition <yaml|json> [--overwrite]`. **MCP**: `flows_schema`, `flows_check_yaml`, `flows_import`,
`flows_export`, and `flows_save_draft` accepts `yaml` instead of `definition`.

## Parameters

The manual trigger takes `params`, the shared parameter list (`name`, `title`, `description`, `type` string|text|number|boolean|select|json, `required`, `default`, `options`), instead of a raw `inputSchema` (both at once is an issue). A run's input is checked against it with the defaults applied (400 `invalid_input` with the `field`; a name the list does not have is refused) and arrives as `trigger.input`. The flow detail carries `inputSchema` (built from `params`, or the written schema) for the run dialog. A schedule trigger takes `input`, an object passed to every run as `trigger.input` (next to `scheduledAt`). In YAML they are `trigger.params` and `trigger.input`; keys are written in the order `params`, `input_schema` (manual) and `cron`, `time_zone`, `input` (schedule).

## Tasks for people

The step `human.task` (YAML `type: task`) asks people and waits. Settings: `title`, `description`, `actors` (`users`, `groups`,
`permission`; templates allowed), `form` (parameters, as in 7b), `outcomes` (default `approve` and `reject`; each name is a port),
`due` (the run leaves by port `timeout`; at most 30 days) and `remind`. A task does not use up
`maxRunSeconds`; only `maxRunDays` (30) bounds how long a run may wait.

Outcomes carry their wiring in YAML: `outcomes: [{ name, title, style, next }]`, `next` a step id or `end`. The writer always writes
`next` there (the `timeout` branch stays the step key `timeout:`); the reader also takes the outcome name as a step key (`approve:
pay`) when it does not collide with a key of the step or the task (`title`, `due`, `retry`, ...). Any outcome name is allowed
except `timeout` and `error`; the JSON model is unchanged (edges by port). Without an `outcomes` list the default `approve` and
`reject` are step keys.

The task's notification (key `flows:task:<id>`, link `/x/flows/tasks/<id>`) is seen only by the users named in `actors` and the
members of its groups, resolved when it is made; a permission actor gets a second one for everyone who holds the permission.

```yaml
- id: approve
  type: task
  title: "Approve the refund of {{ trigger.input.amount }}"
  actors: { groups: [finance] }
  form: [{ name: note, type: text }]
  due: 2d
  approve: pay
  reject: end
  timeout: escalate
```

API (permission `flows:tasks`): `GET /flows/tasks` (yours: named by user id or name, group or permission, or claimed by you;
`status`, `flow`, `run`, paging; `scope=all` needs `flows:admin`), `GET /flows/tasks/count` (`{ open, claimedByMe }`), `GET /tasks/{id}`,
`POST /tasks/{id}/claim|release|complete` (`{ outcome, values?, comment? }`), and for `flows:admin` `reassign` (`{ actors }`) and
`cancel` (the step fails with `task_cancelled`). Notifications can be addressed by permission only, so a task notifies the
holders of its `permission` (else `flows:tasks`). Terminal: `flows tasks [--all]`, `show`, `claim`, `release`,
`complete <id> --outcome <name> [--values <json>] [--comment <text>]`.

### Who may start a flow, lanes

`runners` (users, groups, permission) limits who may start the flow by hand; empty means anyone with `flows:run`, and
`flows:admin` always may. Triggers (schedule, event, webhook) are not checked. Runners are for people: a job of kind
`flow`, a custom action of kind `flow` and a `run_flow` step are **not** checked when they run; they are checked when they are
saved (a job or action when it is created or updated, a flow when it is published or imported as published): the person saving
must be allowed to start the target flow (a name written out, not a template), else 403 `permission_escalation` with
`details.flow`. `GET /flows` and `GET /flows/{id}` answer `canRun`
for the caller, so a UI can hide the Run button. A node's `lane` (YAML `lane: Finance` on a step) names the role that does it;
it is kept with the layout and has no effect on a run.

## More blocks

| Step (YAML) | What it does |
|---|---|
| `action.log` (`log`) | `level` (`info` default, `debug`, `warning`, `error`), `message` (template), `data` (object): writes to the server log and the step row. |
| `control.assert` (`check`) | `condition` (expression), `message`: continues by `out` when true, else fails with `check_failed` (the `error` port or `on_error` decides). |
| `control.subflow` (`run_flow`) | `flow` (name), `input` (object of templates), `wait` (default true): starts another flow; with `wait` the step ends with that run's output or fails with `subflow_failed` (its error in the message); cancelling this run cancels it. The child run keeps the correlation id with `hops + 1` (at most 7 levels, then `too_deep`). The flow must grant `flows:run`. A child that ends before its parent has parked is retried for about 45 seconds. |
| `control.loop` (`loop`) | `items` (an expression giving a list, at most 1,000), `as` (default `item`): leaves by `each` once per item with `vars.<as>` and `vars.<as>_index`; the body leads back to the loop (`next: <loop id>`), which is the one cycle allowed without a wait; after the last item it leaves by `done` with `{ count }`. YAML wiring: `each:` and `done:`. Every pass counts toward the 1,000 step limit of a run, so a body of three steps allows about 250 items. |
| `control.waitForEvent` (`wait_for_event`) | `event` (a type or `ns:*`), `match` (a map from an event path such as `data.jobId` to a value: templates are rendered when the wait starts and the value is compared by equality when an event arrives, no expression; a number equals its text; usable with or without `filter`), `filter` (an expression over `event` and `data`, written without braces), `timeout` (at most 30 days): parks the run; the first matching event resumes it by `out` with `{ event }`, else it leaves by `timeout`. Waiting runs are indexed by event type in memory (rebuilt at start from the waiting rows), so an event costs a lookup and, for a match, one signal. YAML: `timeout` is the setting, the port is `on_timeout:`. |
| `action.http` / `action.command` option `cache` | `cache: { key, ttlSeconds }` (YAML `cache:` with `key:` and `ttl_seconds:`), `ttlSeconds` 1 to 86,400, `key` a template evaluated per run (`{{ trigger.input.code }}`; text around a single placeholder keeps the key text). `action.http` only with method GET (written as `GET` or left out; any other method is `invalid_field` on `cache`). A successful result is kept in the cache namespace `flows.steps` under `<flowId>:<version>:<nodeId>:<HMAC-SHA-256 hex of (the key, a NUL byte, the sha256 hex of the request's canonical JSON)>` (keyed with a random key the server keeps, see below) with the tag `flow:<flowId>`; `version` is the flow version the run executes (0 for a draft) and the request is what the step is about to do after templates and secrets are resolved (`action.http`: method, URL, header names lower-cased, body; `action.command`: command, args, input), so another URL, a rotated secret or an edited draft never reads another request's result. The namespace is private: the Cache page and `GET /cache/entry` never show the values. An absent or null output is not stored; the next run with the same key skips the call and the step's output is the stored one plus `cached: true` (a debug run's trace says "from cache"). **One call per key**: the step's call is the factory of the cache's `get_or_create` with the store's lock, so concurrent first runs of one key (in one copy or in several copies of one Redis) make one call and the others read the stored result (`cached: true`, also for a run that joined another run's call in the same process); a failed call is not stored and the next waiter calls; the wait is bounded by the step's timeout; with the cache's store unavailable the step calls without the lock; a result that is not stored (not the `out` port, no output, over 256 KB) makes each concurrent caller call. Never stored: a failed step, a result whose JSON is over 256 KB, anything from a debug run (a debug run reads a hit but stores nothing). Publishing a new version, disabling and deleting the flow delete the tag, so the entries go on every copy. Nothing is cached when the server has no cache service. The entry names are keyed: the plugin keeps one random 32-byte key as the entry `key` of the private namespace `flows.steps-key` (made on first use under the cache's lock, so copies on a shared store use one key; read once per process and never shown by the Cache page, `cache get`, the API, events or logs), so nobody who can only read the cache's key names can tell what a request was. Clearing everything, or losing that entry, is harmless: a new key is made and the earlier results are never hit again, they expire by their TTL. |
| `cache.invalidate` (`invalidate_cache`) | `namespace` (written out, never a template), `tags` and/or `keys` (at most 50 each; at least one entry): deletes them in that namespace (tags and keys as the namespace's plugin wrote them, without the namespace) and answers `{ namespace, deleted }`. Allowed namespaces: `flows.steps` and those of the plugin setting `cacheNamespaces` (default none); another is `invalid_field` on `namespace` when the flow is saved and `namespace_not_allowed` if a setting change makes it so later. The flow must grant `flows:cache` (and whoever publishes it must hold it); the permission is in the catalog under "Flows". No cache steps to read or write exist, and a cache event cannot start a flow. |
| `trigger.webhook` (`webhook`) | `secret` (optional, may be `{{ secrets.NAME }}`): starts the flow when `POST /api/qd/flows/hooks/<token>` is called (public: the 64-hex-character token is the only credential; it lives outside `/api/v1/qd` because the server opens no public prefix there). The JSON body (at most 256 KB) is `trigger.data` (and `trigger.input`), the headers `trigger.headers` (lower case, without `authorization` and `cookie`). With a secret the call needs `X-Signature: sha256=<hmac-sha256 of the raw body>` (401 otherwise). Answers 202 `{ runId }`, 404 for an unknown token or a flow that is disabled or unpublished, 429 over 60 calls a minute per token or when the flow's limits refuse a run. `GET /flows/{id}/webhook` (`flows:edit`) returns `{ token, path, url, signed }`, `POST /flows/{id}/webhook/rotate` makes a new token. Tokens are stored in `QdFlowHooks` (migration 5). |

### Steps from plugins

Listed when the plugin is mounted (the plugin shares them as the service `flows.steps:<plugin>`); each runs as the flow's identity and needs the permission in the last column in the flow's `permissions`.

| Step | Settings → output | Needs |
|---|---|---|
| `databases.query` | `connection` (a database of the databases plugin), `sql` (one statement, `@name` parameters bound from `parameters`, never spliced), `maxRows` (default 100, at most 1,000), `write` → `{ rows, rowCount, truncated }`. Read-only means one SELECT, WITH, SHOW, DESCRIBE, EXPLAIN or VALUES statement with no writing keyword (`config_error` otherwise); a read also runs in a read-only transaction where the database has one (PostgreSQL `BEGIN READ ONLY`, MySQL `START TRANSACTION READ ONLY`, SQLite `PRAGMA query_only`, restored afterwards); on SQL Server the keyword check is the only guard, so give that connection a read-only login; `write: true` runs one statement of any kind and needs `databases:migrate` as well | `databases:query` |
| `filesystem.read` | `path`, `encoding` (`utf8` default, `base64`) → `{ content, size }`, at most 1 MB; goes through the server's file storage, so its folders and read-only rule apply (`permission_denied` otherwise) | `files:read` |
| `filesystem.write` | `path`, `content`, `encoding`, `overwrite` (default false; an existing file fails the step) → `{ size }`, at most 10 MB | `files:write` |
| `docker.container` | `container` (name or id), `action` (`start`, `stop`, `restart`), `host` (optional) → `{ state }`; the plugin's rules apply (protected, locked, hidden containers, read-only mode) and its audit log records the flow | `docker:manage` |
| `users.notify` | `actors` (`users`, `groups`, `permission`, as for tasks), `title`, `message`, `link` → `{ count }`: the notification (key `flows:<flow>:<node>`) is seen only by the named users, the current members of the groups and the holders of the permission through a group; nobody matched: nothing is sent | `users:read` |
| `reports.generate` | `report`, `parameters`, `format` (a file and a 24 h download link; formats this process can make: csv, xlsx) → `{ runId, status, fileId?, url? }` | `reports:run` |

### Steps and triggers that plugins add: event waits and trigger types

A plugin's step may park the run on events and a plugin may add a **trigger type**; the tasks plugin does both (`tasks.wait`, `trigger.task`).

- `FlowStepContext.events.wait(specs, until=..., data=...)` registers one wait per event type for the visit (replacing earlier ones) and
  `events.clear()` drops them; a spec is `FlowEventWaitSpec(event, match, filter)` as in `control.waitForEvent`. The step then returns
  `FlowStepWait(signal=True, until=...)`. The waits are rows of `QdFlowEventWaits`, so they survive a restart and any copy delivers. When an event
  reaches a row (after `match` and `filter`) the **step type's** `resolve_wait(event, parked)` (`FlowParkedWait`: `run_id`, `node_id`, `visit`, `flow`,
  `permissions`, `data`) judges it: a `{"port", "output"}` result resumes the run by that port, `None` keeps waiting; the other rows of the visit are
  dropped when one resumes it. A step type that does this sets `parks_on_events=True` (the run page says "waiting for an event", the run's end drops its
  waits, and a cycle through it is not a busy loop). The store takes `insert_event_waits(rows)` (replaces the visit's rows) and
  `delete_event_waits(run_id=, step_id=, token_id=)`.
- A trigger type is a step type with `group="trigger"` and `event_trigger=FlowEventTriggerSpec(events=..., max_hops=..., matches=..., accept=...)`; its name
  may be `trigger.<name>` (the one use of that prefix by a plugin; the built-in names are refused). The index of published flows listens to the types
  `events(config)` gives (the config is read from the published version, once per version); an event that matches calls `accept`, which answers
  `{"input": ...}` (the run's `trigger.input`) or `None` (no run), and may read a store; an event `max_hops` or more events deep is dropped and
  audited. A failure of `accept` starts nothing for that flow, is logged and kept as the flow's `lastTriggerError`, and never fails the batch of the other flows.
- **Guard warnings and the last trigger error.** Every answer that carries `issues` (create, save draft, restore, duplicate, get, validate) also carries the warnings of the registered guards (for the tasks plugin `tasks_use_missing` and `not_a_member`); publish answers `{ version, issues }`, import answers `{ flows: [{ id, name, created, issues }] }` and each flow of the YAML check carries its `issues`. The last trigger error is stored with the flow as `lastTriggerError { message, at, code? }` (column `LastTriggerErrorJson`, flows migration 11): it survives a restart and every copy sees it; it is written at most once a minute per flow (judged against the stored `at`), cleared by publishing and by a run the trigger starts, and writing it is not an edit (no `updatedAt`, draft revision or audit entry).
- `check_config(config)` on a step type adds problems of the values as written when a flow is validated (`invalid_field` on the node).
- YAML: a plugin trigger's settings are written flat under `trigger:`, a plugin step's under `with:`, and its ports other than `out` as `on_<port>`
  (`on_timeout`, `on_deleted`).
- **My work.** When a service `tasks` (the tasks plugin) is there, in either mounting order, flows registers the provider `flows` (kind `approval`,
  `invalidate_on` the events that open or close a task for people) with `tasks.my_work.register`. `FlowsService.flow_names(ids)` gives the tasks
  plugin the names of flows. Nothing changes without the tasks plugin.

## Add your own step

Where a step comes from: built in (`trigger.*`, `control.*`, `action.*`); **a plugin's own** (`<pluginId>.<name>`), the way to ship steps from code: any
plugin defines them with the abstractions and shares them as `flows.steps:<pluginId>`, with no dependency on this package (`messaging.send`,
`jobs.trigger`, `users.notify`, `filesystem.read`, `databases.query`, `reports.generate` and `docker.container` are made this way); the host's
(`add_step` on the builder); and [custom actions](#custom-actions) (`custom.<name>`), which a person defines in the Console without code.

```python
from qodalis_server_abstractions import FlowStepError, FlowStepPort, FlowStepType


async def shout(ctx):  # ctx.config is rendered and checked; ctx.caller is the flow (user id flow:<name>)
    if not ctx.config.get("text"):
        raise FlowStepError("config_error", "text is empty")
    return FlowStepPort(port="out", output={"shouted": str(ctx.config["text"]).upper()})


SHOUT = FlowStepType(
    type="acme.shout",  # <pluginId>.<name>, name: ^[a-z][a-zA-Z0-9_]{0,39}$
    title="Shout", group="acme", ports=["out"],
    config_schema={"type": "object", "properties": {"text": {"type": "string", "title": "Text"}}, "required": ["text"]},
    output_schema={"type": "object", "properties": {"shouted": {"type": "string"}}},
    required_permissions=["acme:shout"],  # the flow must list them in its `permissions`
    execute=shout,
)
```

- **A host** adds it in code: `QdFlowsBuilder().add_step(SHOUT)` (any prefix except `trigger.`, `control.` and `action.`).
- **A plugin** shares them as the plugin service `flows.steps:<pluginId>` (a list, or a function returning one): a plugin result with `flow_steps =
  {"plugin": "acme", "steps": [SHOUT]}` is shared by `mount_plugin`, or `context.services.set("flows.steps:acme", [SHOUT])` in a plugin entry. Flows
  collects them when it mounts and again on `server:plugins-changed`. A step whose plugin is gone stays in the catalog with `available: false`: flows
  that use it still read, publishing one answers `unknown_type`, and a run in flight fails the step with `step_unavailable`.
- **Steps are retried and resumed**: `ctx.idempotency_key` (`<runId>:<nodeId>:<visit>`) is the same for every try of one step; pass it to the service you call.
- **Errors**: raise `FlowStepError(code, message, output)`; `config_error`, `permission_denied` and `step_unavailable` are never retried, any other exception is `step_error`.
- **`inline=True`** marks a pure step (no side effect, may run again): the engine runs it without a store round trip of its own.
- `ctx.cancellation_event` is set when a step times out, when the server shuts down, when the run's claim is lost and when the run is cancelled (the worker looks
  for a cancel every `cancelPollMs`, 2 s, while a step executes; a step that ignores it is left to finish and its result is discarded); `ctx.timeout_ms` is the node's timeout.

In YAML the settings of a plugin step go under `with`.


## Custom actions

A custom action is a step type a person defines without code, in the Console, the terminal, the API or in the host's code. A
stored definition becomes the step `custom.<name>`: its `inputs` are the step's settings, `run` is one of the kinds of a runtime
job (`command`, `http`, `flow`) and runs through the same shared actions, `output` shapes the result.

```yaml
name: create_ticket            # ^[a-z][a-z0-9_]{0,39}$, unique; the type is custom.create_ticket
title: Create a ticket
description: Opens a ticket in the help desk.
icon: "🎫"
group: Help desk               # palette group, default "Custom"
inputs:
  - name: subject              # ^[a-z][a-zA-Z0-9_]{0,39}$
    title: Subject
    type: string               # string | text | number | boolean | select | json
    required: true
  - name: priority
    type: select
    options: [low, normal, high]
    default: normal
run:
  type: http                   # command | http | flow
  method: POST
  url: https://desk.example.com/api/tickets
  headers: { Authorization: "Bearer {{ secrets.desk }}" }
  body: { subject: "{{ input.subject }}", priority: "{{ input.priority }}" }
output: result.body.id         # optional; default: the whole result
```

- Every text of `run` is a template over `{ input, secrets, run, flow }` (`input`: the step's settings with the defaults filled
  in); secrets are masked in the stored run like everywhere. `output` is an expression over `{ input, result }`, or an object or
  list whose texts are templates over the same (`output: { id: "{{ result.body.id }}" }`): the expression language has no object
  literal. `result` is `{ exitCode, outputs, text }` (command), `{ status, headers, body }` (http) or `{ runId, status, output }`
  (flow; `wait: false` answers `{ runId, status: started }`).
- **Permissions**: an action has no identity, it runs as the flow (or job) that uses it, and has a permission list of its own,
  `permissions` (default none; `permissions: [http:request]` in YAML). Inside the action a permission is held only when the flow
  or job **and** the action's list both hold it, so an action with an empty list runs nothing that needs a permission, and editing
  an action never does more than its editor may: creating or updating one needs every permission it lists (403
  `permission_escalation`). The step also needs `http:request` (http) or `flows:run` (flow) in the flow's `permissions`.
  `POST /actions/{id}/test` runs the action as the caller (needs `flows:run` and the same permission; for the flow kind the caller
  must be a runner of the target flow), so a test cannot do what the caller may not. `GET /actions` and the step catalog
  (`actionPermissions`) return the list.
- A failure keeps its code (`http_status`, `command_failed`, `permission_denied`, ...) and output, so the error branch works as for
  the built-in actions. A flow may use an action before it is saved on this server: the type is then `unknown_type`.
- Not versioned with the flow: a run uses the action as it is when the step runs. Deleting one a flow uses answers 409 `in_use`
  with the flow names (drafts and published versions); `force=true` deletes it, publishing then answers `unknown_type` and a run
  fails the step with `step_unavailable`.
- API `/api/v1/qd/flows/actions`: `GET /` (`q`, paged), `GET /{idOrName}`, `POST /` (201), `PUT /{id}` (`expectedRevision`, 409
  `conflict` with the current `revision`), `DELETE /{id}?force=true`, `POST /{id}/test` (`{ input }` → `{ status, output?, error?,
  durationMs }`), `POST /validate`. Terminal `flows actions list|show|create|update|delete|test` (each `--json`; definitions are
  YAML or JSON text, `continue_on_error` and `expect_status` are accepted). MCP `flows_actions_list`, `flows_action_get`,
  `flows_action_save`, `flows_action_delete`, `flows_action_test`. Events `flow:action-created|updated|deleted`; audit
  `flows.action.create|update|delete|test`.
- In a flow's YAML: `type: custom.create_ticket` with its settings under `with`. In a runtime job the kind is `custom.<name>`.
- Stored in the table `QdFlowActions` (migration 2 of `qd-flows`) or in memory; a change moves the step catalog's `ETag`;
  other instances are told at once by the internal event `flows:actions-changed` (system subscription "Reloads the custom actions") and look at one cheap
  stamp every 30 seconds as the safety net (`setActionRefresh(ms)`).  `GET /flows/stats` is kept in the server's cache for 10 seconds per range (`flows:stats:<range>`, tag `flows:stats`).
- **In code**: `QdFlowsBuilder().add_action({"name": "greet", "inputs": [...], "run": {"type": "command", "commands": ["echo Hello, {{ input.name }}"]}})`.
  It has origin `code`: listed, usable, read-only (409 `code_action` on update and delete) and its name cannot be taken by a stored one.

## Rules of the code review (2026-12-25)

- **Drafts and runners**: running a draft needs every permission the draft declares (403 `permission_escalation`), as publishing
  does. Runners are those of the latest published version whatever version is run, and retry checks them (403 `not_runner`). A
  flow named by a template (`run_flow`, an action or job of kind flow) cannot be checked when saved, so at run time it only starts
  a flow that names no runners (`permission_denied` otherwise).
- **Secrets**: `secrets.NAME` (or `secrets["NAME"]`) is read only as that bare reference, alone inside its `{{ }}`: a function,
  operator or index around it is `secret_expression` (and the evaluator refuses it at run time). Only steps that send a value out
  can read it (`action.http`, `action.command`, `messaging.send`, `databases.query`, a custom action's `run`, the HTTP and command
  kinds of runtime jobs); anywhere else it is `secret_not_allowed` and the root is absent. A webhook's `secret` is exactly
  `{{ secrets.NAME }}` (`secret_literal` otherwise); a missing one answers 503 `not_configured`.
- **Commands**: the command line is split into words before values go in, each value stays inside its word, and a word that is
  one value and renders to text starting with `-` (not a number) fails the step with `config_error` ("a value cannot be a flag").
- **SQL**: the `sql` of `databases.query` is never a template (`sql_template`); values go in `parameters`. The read-only check
  reads each dialect's quoting (PostgreSQL `$$` and `E'...'`, MySQL backslashes and comments, SQL Server brackets) and refuses what
  it cannot read with certainty; PostgreSQL reads go as one statement (extended protocol); SQL Server refuses `openquery`,
  `openrowset`, `opendatasource` and `xp_`/`sp_` names.
- **Events**: `events publish` and `publish_event` cannot publish a type another plugin declares unless the declaration says
  `publishable=True` (`reserved_event_type`).
- **Webhook**: an unknown token leaves no rate-limit entry (the map is swept of expired entries), the body is read only after the
  token and flow checks passed and at most 256 KB (413), and text that is not JSON, nested too deep included, is 400 `invalid_json`.
- **Engine**: `maxRunDays` bounds every wait (a signal wait without a deadline times out); a cancel is never lost when a step
  parks; `maxRunSeconds` counts active time across claims (`state.activeMs`); what a run's end owes others (tasks, children,
  parent) is done before its final save and a parent also looks at its child every 5 minutes; a subflow is started once per step
  visit (key `<parent run>:<step>:<visit>`); a loop entered from outside its own body starts over; tasks go with their runs; the
  flow's row is written at a run's start and end only; on PostgreSQL, MySQL and SQL Server the claim counts the slots under a lock
  on the flows concerned, so `maxConcurrentRuns` holds across instances. Event waits still live in the memory of one instance.

## Flows made for something (scope)

A flow made for a thing another plugin owns (a site, ...) carries `scope: { plugin, id }` in its definition (after `limits`, before `runners`; YAML: a `scope` map after `runners`).
`plugin` matches `^[a-z][a-z0-9-]{0,39}$`, `id` is 1 to 100 characters without white space or control characters; anything else is `invalid_field` on `scope` (a malformed
value is kept as written and the row has `scope: null`).  List rows carry `scope`; `GET /flows?scope=<plugin>:<id>` filters (split at the first colon, a malformed value is 400
`invalid_field` on `scope`).  The store keeps it in the columns `ScopePlugin` and `ScopeId` (migration 12).  `service.disable_scope({plugin, id}, by)` disables the enabled flows
of a scope that a person switches (flows a definition source switches are left alone) and answers how many: audit `flows.disable`, event `flow:disabled`.  A step name of a
plugin may have up to three dot-separated segments (`site.page.unpublish`).

## Tracing and debugging a run

- **Why a run waits** (every run): `GET /runs/{id}` and each item of `GET /runs` carry `waitingFor` while a run is `queued` or
  `waiting`: `{ kind, nodeId?, since, until?, ref?, detail?, data? }` with `kind` one of `task`, `event`, `timer`, `retry`,
  `subflow`, `debugger`, `queue` (the flow has `maxConcurrentRuns` active runs) and `worker` (queued for more than 10 seconds for no
  other reason). The kind, the step, `since`, the reference, the line and the facts are columns of the run row (`WaitKind`,
  `WaitNodeId`, `WaitSince`, `WaitRef`, `WaitDetail`, `WaitDataJson`, migration 7), written when the run parks and cleared by the claim
  that resumes it; `queue` and `worker` are worked out when the answer is built. `detail` is an English line for terminals and logs;
  `data` holds the same facts as fields, for a client that writes its own sentence: `task` `{ title, actors }`, `event`
  `{ type, match }`, `retry` `{ attempt, maxAttempts, error }`, `subflow` `{ flow, status? }` (`status` on the single run only),
  `debugger` `{ step }`, `queue` `{ active, max }`. It is at most 2 KB: `error` is cut at 200 characters, a long `match` or `actors`
  becomes `{ "truncated": true }`. `GET /runs` filters with `waitingFor=<kinds>` (comma separated; `queue` and `worker` read the
  queued runs in the query, so the total is right), `waitingOver=<duration>` and `debug=true|false`, and sorts the longest-waiting
  first with `sort=waiting`.
- **Debug runs**: `POST /flows/{id}/run` with `debug: true` (needs `flows:edit` besides `flows:run`) makes a run that records a
  `trace` on each step row (column `TraceJson`, at most 64 KB; secrets masked): `evaluations` (each template or expression of the
  step's config with the value it gave, at most 50), `vars`, `decision` (`if`, `switch`, a loop's turn, a task's outcome), `mocked`
  and `events` (`started`, `retry scheduled`, `parked`, `resumed`, `timed out`, `aborted`, `mocked`). An ordinary run records
  nothing and costs nothing more. The run has `debug: true` and the lists filter on it.
- **Pause, step, mock**: the start also takes `pause` (`first` or `each`), `breakpoints` (step ids) and `mocks`
  (`{ "<step>": { "port": "out", "output": {} } }`: the step is not executed and ends by that port with that output; an unknown
  step or port is 400 `invalid_request`, a trigger, `end` and `fail` cannot be mocked); `fromRun` (also without `debug`) takes the
  input and trigger payload of another run. A paused run is `waiting` with `waitingFor.kind = "debugger"`, nothing of the step has
  run; the pause is a signal wait (it survives a restart and works across server copies) that ends by itself after one hour: the
  run is cancelled with the error `debug_timeout`. `POST /runs/{id}/debug` (`flows:edit` and `flows:run`) with
  `{ action: step | continue | stop, breakpoints?, mocks? }` answers it (409 `not_paused`, 409 `not_debug`); `step` runs the
  step and pauses before the next, `continue` runs to the next breakpoint, a wait or the end, `stop` cancels. The options are kept in
  the run's state (`state.debug`). The demo has `debug-me` to try it on.

## Flows from files and code

A flow can live in a file, a folder, a package or code instead of the Console. Such a flow has `origin: code`: its source owns it and the Console
shows it read-only (editing, publishing, deleting or importing over it answers `409 code_flow`; Duplicate makes an editable copy). Files are
`*.flow.yaml`, `*.flow.yml` or `*.flow.json` (one file may hold several flows, separated by `---`); other files are ignored.

```python
QdFlowsBuilder() \
    .add_flow(yaml_text_or_dict) \
    .add_flow_files(["flows/*.flow.yaml"], base_dir=base, mode="code") \
    .add_flow_directory("flows", recursive=True) \
    .add_package_flows("acme_flows_pack", "flows") \
    .add_definition_source(my_source)   # id, title, mode, async load(ctx) -> [{"text" | "definition", "detail"}], optional watch(on_change)
```

- **Settings** (a store install): `definitionFiles`, `definitionDirectory`, `definitionMode` (paths relative to the server data directory); they
  never stop the server (`fail_on_error=False`) and are rebuilt when a setting changes. Another plugin shares a source as the service
  `flows.definitionSources:<id>` (a source, a list, or a function returning either).
- **Mode `code`**: a new flow is created, published and enabled (unless the document says `enabled: false`); a changed document publishes a new
  version with the note `from <file>`, an unchanged one does nothing; a run in flight keeps its version. A flow the source no longer has is
  disabled and marked `missing`; it comes back with the file. A document with an `enabled` key decides the state (`409 code_flow` from the Console).
- **Mode `seed`**: a flow whose name does not exist is imported once as an editable flow; later edits of the file are ignored and a deleted seed is
  not re-created (the names are kept in `seeded.json` of the plugin's state directory with a database store).
- **Errors**: a source loads whole or not at all. At startup a fault stops the plugin unless the source has `fail_on_error=False`. On a reload the
  previous flows stay and the fault is an attention item (`flows.source`), a notification `flows:source:<id>` (resolved by the next good load) and
  the event `flow:source-error`: `Flows: source <id>: <file>: line <n>, column <m>: <message>`.
- `GET /flows/sources`, `POST /flows/sources/{id}/reload` (`flows:admin`), `flows sources [reload <id>]`, MCP `flows_sources`.
- The file sources watch by polling the files' signature every 2 s (like the reports plugin's), then debounce 500 ms.

## Terminal

```
flows list [--q text] [--enabled true|false] [--skip n] [--take n] [--json]
flows show <name> [--yaml] | flows validate <name> | flows steps
flows stats [--range 1h|24h|7d]       # the overview of GET /stats: flows, runs now, runs by status, durations, the busiest and the failing flows
flows check --definition '<yaml>' | flows export <name> | flows import --definition '<yaml|json>' [--overwrite]
flows publish <name> [--note text] | flows enable <name> | flows disable <name>
flows duplicate <name> --as <new-name>
flows delete <name> --yes [--force]
flows run <name> [--input '<json>'] [--draft] [--wait]     # --wait: the final status; exit code 1 unless completed
flows run <name> --debug [--pause first|each] [--break <step>] [--mock '<step>=<port>[:<json>]'] [--from-run <id>]
flows run show <id> | flows run trace <id> [--step <id>] | flows run debug <id> step|continue|stop
flows runs [--flow name] [--status s] [--waiting-for kind] [--waiting-over 1h] [--debug] [--skip n] [--take n] | flows runs show|cancel|retry <id>
flows runs prune --older 30d --yes
flows sources | flows sources reload
flows tasks [--all] [--status s] | flows tasks show|claim|release <id> | flows tasks complete <id> --outcome <name> [--values '<json>'] [--comment text]
flows actions list|show <name> | flows actions create|update|delete|test ...
```

Every command has `--json` (the service's answer, as the API gives it). Each sub-command declares its
`required_permissions` (read commands, `stats` too, `flows:read`, `duplicate` and `delete` `flows:edit`, `publish`, `enable`, `disable`
`flows:publish`, `run`, `runs cancel` and `retry` `flows:run`, `runs prune` `flows:admin`); the bare `flows` and `flows runs`
list and are checked by the service.

## MCP

With MCP enabled on the server the plugin adds: `flows_list`, `flows_get`, `flows_steps`, `flows_sources`, `flows_schema`,
`flows_check_yaml`, `flows_import`, `flows_export`, `flows_validate`, `flows_save_draft` (a definition object),
`flows_publish`, `flows_set_enabled`, `flows_run` (`wait: true` waits up to 60 seconds and returns the steps' statuses),
`flows_runs`, `flows_stats` (the overview, `range`), `flows_run_get` (with its first 100 steps), `flows_run_explain` (why a run failed or where it is stuck), `flows_run_retry`, `flows_run_cancel`, the custom actions
(`flows_actions_list`, `flows_action_get`, `flows_action_save`, `flows_action_delete`, `flows_action_test`) and the tasks
(`flows_tasks`, `flows_task_get`, `flows_task_complete`). They need the permissions of the matching API routes; there is no delete tool.

## Development

`pip install -e plugins/flows` next to the abstractions; the Console's Flows page is embedded from the sibling `qodalis-console` checkout or the folder named by
`FLOWS_CONSOLE_DIST`. Tests: `pytest tests -k flows` (shared vectors in `tests/fixtures/flows`).
