# Qodalis Server (Python)

The Qodalis server for Python: a FastAPI server you extend with plugins, operated from the Qodalis Console and the Qodalis CLI.

[![PyPI](https://img.shields.io/pypi/v/qodalis-server?label=qodalis-server)](https://pypi.org/project/qodalis-server/)
[![PyPI abstractions](https://img.shields.io/pypi/v/qodalis-server-abstractions?label=abstractions)](https://pypi.org/project/qodalis-server-abstractions/)
[![Build & Test](https://github.com/qodalis-solutions/server-python/actions/workflows/build.yml/badge.svg?branch=develop)](https://github.com/qodalis-solutions/server-python/actions/workflows/build.yml)
[![Python](https://img.shields.io/pypi/pyversions/qodalis-server)](https://pypi.org/project/qodalis-server/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

## Overview

A **Qodalis server** runs commands and plugins behind your application. Two products by Qodalis Solutions work with it: **Qodalis Console**, the web interface to operate it, and **Qodalis CLI**, the terminal where every server feature is also a command.

- **The server** (Node.js, .NET or Python, the same API on all three) runs inside your application or on its own. Plugins add users and sign-in, jobs, flows (automation with a visual builder), content, reports, messaging, files, databases, Docker, a public API, and your own.
- **Qodalis Console** is the web interface of a server: pages for every plugin, permissions per person and group, 11 languages, light and dark themes.
- **Qodalis CLI** is the terminal: a web terminal you embed in Angular, React, Vue or plain TypeScript, where every server feature is also a command. It also works with no server at all, as a terminal with its own plugins.
- **Where it runs:** on your own machines (on premise, your cloud account, a container next to your app). A hosted service with a private instance per organization is planned and is not available yet.

This repository is the Python server, `qodalis-server` on PyPI. You write command processors in Python, register them on a FastAPI app, and the browser terminal discovers and runs them over REST, Server-Sent Events and WebSockets. Plugins add authentication, a file system, data explorers, scheduled jobs, flows, the Qodalis Console and an MCP endpoint for AI clients.

| Project | Role |
|---|---|
| [web-cli](https://github.com/qodalis-solutions/web-cli) | Qodalis CLI: the terminal (Angular, React, Vue, vanilla) that connects to this server |
| **server-python** | This server (FastAPI) |
| [server-node](https://github.com/qodalis-solutions/server-node) / [server-dotnet](https://github.com/qodalis-solutions/server-dotnet) | The same API in Node.js and .NET |
| [Qodalis Console](https://github.com/qodalis-solutions/qodalis-console) | The web interface of a server, served by the admin plugin |
| [mcp-cli](https://github.com/qodalis-solutions/mcp-cli) | `@qodalis/mcp-cli`, a stdio bridge from Claude Code to this server's MCP endpoint |

## Features

- **Command processors** with typed parameters, sub-commands, modules and permission requirements
- **Streaming output** over SSE (`/execute/stream`) for processors implementing `ICliStreamCommandProcessor`
- **WebSockets** for server events, live logs and an opt-in PTY shell with access control and process cleanup
- **File system API** with in-memory, OS, JSON, SQLite and S3 storage providers
- **Data explorer** providers for SQLite, PostgreSQL, MySQL, SQL Server, MongoDB, Redis and Elasticsearch
- **Users plugin**: sign-in, groups and permissions, sessions, API tokens; protects every route and socket
- **Audit plugin**: the audit log and its API, added by the users plugin or used on its own
- **MCP endpoint** exposing commands, files, data and jobs as tools for AI clients
- **Jobs**, **Qodalis Console**, **AWS**, **Docker** and **weather** (example) plugins

## Installation

```bash
pip install qodalis-server
```

Requires Python 3.10+. Plugin authors who only need the base types (`CliCommandProcessor`, `CliProcessCommand`, `CliModule`, ...) can depend on the zero-dependency [`qodalis-server-abstractions`](https://pypi.org/project/qodalis-server-abstractions/) package instead.

## Quick Start

```python
import uvicorn

from qodalis_server import (
    CliCommandProcessor,
    CliProcessCommand,
    QdServerOptions,
    create_qd_server,
    install_log_redaction,
)


class GreetProcessor(CliCommandProcessor):
    @property
    def command(self) -> str:
        return "greet"

    @property
    def description(self) -> str:
        return "Says hello"

    async def handle_async(self, command: CliProcessCommand, cancellation_event=None) -> str:
        return f"Hello, {command.value or 'World'}!"


result = create_qd_server(
    QdServerOptions(
        configure=lambda builder: builder.add_processor(GreetProcessor()),
        allowed_origins=["http://localhost:4200"],  # your web-cli app
    )
)

install_log_redaction()  # keep tickets, tokens and shell commands out of uvicorn logs
uvicorn.run(result.app, host="0.0.0.0", port=8048)
```

Point the web terminal at `http://localhost:8048` and run `greet Ada`.

uvicorn logs request paths with their query strings, which can contain WebSocket tickets (`ticket=`), tokens (`token=`, `access_token=`, `_header_Authorization=`) and shell commands (`cmd=`). `install_log_redaction()` adds a `RedactingLogFilter` to the `uvicorn`, `uvicorn.access` and `uvicorn.error` loggers; the filter class is exported for your own handlers.

## Writing Commands

### Processors

Extend `CliCommandProcessor` and implement `command`, `description` and `handle_async`. Optional properties:

| Property | Type | Default | Description |
|---|---|---|---|
| `parameters` | `list[ICliCommandParameterDescriptor] \| None` | `None` | Declared parameters (used for help, autocompletion and MCP tool schemas) |
| `processors` | `list[ICliCommandProcessor] \| None` | `None` | Sub-commands |
| `allow_unlisted_commands` | `bool \| None` | `None` | Accept sub-commands not in `processors` |
| `value_required` | `bool \| None` | `None` | `True`: a positional value is required; `False`: optional |
| `required_permissions` | `list[str] \| None` | `None` | Permissions enforced when the users plugin protects the server |
| `aliases` | `list[str] \| None` | `None` | Other names; the server resolves them (and their permissions) like the command |
| `examples` | `list[CliCommandExample] \| None` | `None` | Example lines (`CliCommandExample("time --utc", "UTC time")`) shown by `help <command>` in the web CLI |
| `documentation` | `str \| None` | `None` | Longer help text for `help <command>` (paragraphs separated by a blank line) |
| `module`, `icon` | `str \| None` | `server:<name>`, 🖥 | The group and emoji the web CLI's `help` lists the command under |
| `version` | `str` | `"1.0.0"` | Processor version |
| `author` | `ICliCommandAuthor` | library author | Author metadata |

Override `handle_structured_async` to return a `CliServerResponse` (tables, lists, JSON, key-value outputs) instead of plain text; `CliResponseBuilder` helps build one. Implement `ICliStreamCommandProcessor.handle_stream_async(command, emit, cancellation_event)` to emit output chunks over `/execute/stream`.

Every processor receives a `CliProcessCommand`:

| Field | Type | Description |
|---|---|---|
| `command` | `str` | Command name (`"time"`) |
| `value` | `str \| None` | Positional input (`"hello"` in `echo hello`) |
| `args` | `dict[str, Any]` | Named parameters (`--format "%H:%M"`) |
| `chain_commands` | `list[str]` | Sub-command chain (`["add"]` in `math add`) |
| `positionals` | `list[str] \| None` | Positional words, when the client sends them |
| `raw_command` | `str` | Original input |
| `data` | `Any` | Arbitrary payload from the client |

### Parameters

Declare parameters with names, types, aliases, and defaults. The CLI client uses this metadata for autocompletion and validation. `allowed_values` lists the only values a parameter takes: the web CLI shows them in help, completes them with Tab and refuses others before sending; MCP tools list them as an `enum`. `examples` lists example values, shown in help and as `examples` in MCP.

```python
from qodalis_server import (
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliProcessCommand,
    ICliCommandParameterDescriptor,
)


class TimeProcessor(CliCommandProcessor):
    @property
    def command(self) -> str:
        return "time"

    @property
    def description(self) -> str:
        return "Shows the current server time"

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(
                name="utc",
                description="Show UTC time",
                type="boolean",
            ),
            CliCommandParameterDescriptor(
                name="format",
                description="Date/time format string",
                type="string",
                aliases=["-f"],
                default_value="%Y-%m-%d %H:%M:%S",
            ),
        ]

    async def handle_async(self, command: CliProcessCommand, cancellation_event=None) -> str:
        from datetime import datetime, timezone

        use_utc = "utc" in command.args
        fmt = command.args.get("format", "%Y-%m-%d %H:%M:%S")
        now = datetime.now(timezone.utc) if use_utc else datetime.now()
        label = "UTC" if use_utc else "Local"
        return f"{label}: {now.strftime(fmt)}"
```

Parameter types: `"string"`, `"number"`, `"boolean"`.

### Paging

List commands that can return many rows page them: declare `QdPaging.parameters()` (`--skip`, default 0, and `--take`, default 50, at most 500), read the request with `QdPaging.from_command(command)` and write the rows with `write_paged_table`. The table carries a `page` (`{"skip": 50, "take": 50, "total": 120, "hasMore": true}`), which the terminal shows under it with the command for the next rows.

```python
from qodalis_server import (
    CliCommandProcessor,
    QdPaging,
    CliProcessCommand,
    CliResponseBuilder,
    CliServerResponse,
)


class OrdersProcessor(CliCommandProcessor):
    # command, description ...

    @property
    def parameters(self):
        return [*QdPaging.parameters()]

    async def handle_structured_async(self, command: CliProcessCommand, cancellation_event=None) -> CliServerResponse:
        page = QdPaging.from_command(command)
        total, rows = await orders.query(offset=page.skip, limit=page.take)
        builder = CliResponseBuilder()
        builder.write_paged_table(["Id", "Customer", "Total"], rows, page, total=total)
        return builder.build()
```

Without a `total`, pass `has_more` (query `take + 1` rows to find out). Tables from commands that do not page are cut at `QdServerOptions.max_table_rows` (default 200, `0` = no limit) and marked `truncated`, for `/execute`, `/execute/stream` and MCP tool calls; paged tables are never cut.

### Rich output (output v2)

Write `handle_output(self, command, out)` instead of `handle_async` to send typed blocks: headings, typed tables, key-value entries, panels, trees, code, charts, callouts, links, follow-up actions, live progress, prompts and interactive sessions (`out.session(path, params, title)`, only when the client sent `sessions: true`; else `QdSessionUnavailableError`, exit code 1). The web CLI colors, aligns and shortens them; an older client (and MCP, and jobs) gets the same command downgraded to the v1 blocks, so a command is written once. `CliCommandProcessor` derives `handle_async` from it (the plain text of the downgraded blocks). The output method comes first on every path: output, then stream, then structured, then text. Returning `None` means exit code 0.

```python
from qodalis_server import CliCommandProcessor, CliOutput, CliProcessCommand, col, span


class JobsProcessor(CliCommandProcessor):
    command = "jobs"
    description = "Lists the jobs"

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int | None:
        jobs = await load_jobs()
        out.heading("Jobs", level=2, icon="clock")
        out.rich([span(str(len(jobs)), bold=True), span(" jobs")])
        out.table(
            jobs,  # dicts (cells read by column key) or lists
            [col.text("Name"), col.status("State", {"running": "success", "failed": "error"}),
             col.bytes("Size"), col.duration("Took"), col.datetime("Last run")],  # keys: name, state, size, took, lastRun
            row_command=lambda job: f"jobs show {job['name']}",
        )
        if any(j["state"] == "failed" for j in jobs):
            out.callout("warning", "Some jobs failed", title="Heads up")
        if not await out.confirm("Prune old runs?", default=False):  # --yes answers it
            return 0
        progress = out.progress("Pruning", total=len(jobs))
        for i, job in enumerate(jobs, 1):
            await prune(job)
            progress.update(i)
        progress.done("Pruned")
        out.actions([{"label": "Logs", "command": "server logs"}])
```

- Cells are raw values formatted by the column type (`bytes`: number of bytes, `duration`: milliseconds, `datetime`: ISO 8601, `bool`, `number`, `tags`: list, `link`: URL or `{text, url}`, `status`: a string with `tones`). `format_cell(type, value)` gives the plain text a v1 client sees.
- Other blocks: `text`, `success`/`error`/`info`/`warning`, `list`, `json`, `key_value` (a value may be `{"value": 7500000, "type": "duration"}`), `panel(title, build)`, `badges`, `tree`, `code`, `diff`, `sparkline`, `bar`, `link`, `emit(block)` (a raw block), `update(id, block)` (replaces the block sent under that id).
- Prompts (`confirm`, `select`, `multi_select`, `input`, `password`) are asked only on an interactive `/execute/stream` request (`event: prompt`, answered on `POST /execute/stream/answer`). `confirm` returns `True` without asking when the command line has its flag (`--yes` by default). Without a terminal a prompt answers its default, or raises `CliPromptUnavailableError` (exit code 1, `This command needs an answer (...)`). Cancelled or timed-out prompts answer `False` / `None`. `QdServerOptions.prompt_timeout_seconds` (default 300) bounds the wait; prompts are in-process state, so several instances behind a load balancer need sticky sessions.
- `demo output` in [`demo/processors`](demo/processors/cli_demo_command_processor.py) writes one of every block (`--prompt` asks one confirm).

### Sub-commands

Return child processors from `processors` to build hierarchies such as `math add --a 5 --b 3`; `chain_commands` tells the handler which one ran. See [`demo/processors`](demo/processors) for complete examples (`math`, `time`, `hello`, `status`, `echo`, `system`, `hash`, `base64`, `demo output`).

### Modules

A module bundles processors under a name and version. Extend `CliModule` and register it with `builder.add_module(...)`, which registers each of its processors:

```python
from qodalis_server import CliModule, ICliCommandProcessor


class GreetingsModule(CliModule):
    @property
    def name(self) -> str:
        return "greetings"

    @property
    def version(self) -> str:
        return "1.0.0"

    @property
    def description(self) -> str:
        return "Greeting commands"

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return [GreetProcessor()]


create_qd_server(QdServerOptions(configure=lambda b: b.add_module(GreetingsModule())))
```

[`plugins/weather`](plugins/weather) is a complete module (`weather current`, `weather forecast`).

### Built-in processors

`qodalis_server` ships one command, added only when the host adds it:

| Command | Class | Description |
|---|---|---|
| `http` | `CliHttpCommandProcessor` | HTTP requests from the server (`get`, `post`), streamed. Requires `http:request` (core permission, group Commands) and is listed under module `core` |

```python
from qodalis_server import CliHttpCommandProcessor

create_qd_server(QdServerOptions(configure=lambda b: b.add_processor(CliHttpCommandProcessor())))
```

The demo's example commands (`echo`, `status`, `time`, `hello`, `math`, `system`, `hash`, `base64`) are the `demo` module in [`demo/demo_module.py`](demo/demo_module.py); copy them into your app if you want them.

## Configuration

`create_qd_server(options)` takes a `QdServerOptions`:

| Option | Default | Description |
|---|---|---|
| `configure` | `None` | `Callable[[QdBuilder], None]` that registers processors, modules and providers |
| `allowed_origins` | `None` | Origins accepted for CORS and WebSocket upgrades (`*` globs allowed, e.g. `http://127.0.0.1:*`); `None` disables the Origin check |
| `cors` | `None` | `True`/`False` forces CORS on/off; `None` enables it only when origins are configured |
| `cors_origins` | `None` | CORS origins, when they differ from `allowed_origins` |
| `base_path` | `"/api/qd"` | Additional mount point of the command routes (always also at `/api/v1/qd`) |
| `enable_shell` | `False` | Enable the PTY shell WebSocket, see [Remote Shell Security](#remote-shell-security) |
| `shell` | `QdShellOptions()` | Shell access, limits and environment |
| `mcp` | `None` | `True`, a `QdMcpOptions` or a `dict` enables the [MCP endpoint](#mcp-endpoint) |
| `max_table_rows` | `200` | Rows an unpaged table may return; longer ones are cut and marked `truncated` (`0` = no limit), see [Paging](#paging) |
| `prompt_timeout_seconds` | `300` | Seconds a command's prompt waits for its answer before it is cancelled, see [Rich output](#rich-output-output-v2) |
| `qd_routes` | `True` | `False` serves none of the CLI's routes and sockets (`/api/qd/*`, `/api/v1/qd/*`, `/ws/*`, MCP, files, data explorer): a service that only validates tokens (users plugin `set_guard_only()`) and serves the host's public API. `mount_plugin` then mounts only host-route plugins (`qd_routes = False`) and logs `[qd] CLI routes are turned off; <prefix> is not mounted` for the others; the permission catalog, events and services stay |
| `app_docs` | `True` | `False` turns off FastAPI's own `/docs`, `/redoc` and `/openapi.json` for the whole app |

CORS never combines `*` with credentials. With `allowed_origins` set, a WebSocket upgrade from another origin is closed with 4403 (a missing `Origin`, as sent by non-browser clients, is accepted; protected sockets still need a ticket). Same-origin requests, such as the bundled Qodalis Console, always pass Origin and CSRF checks (`X-Forwarded-Proto`/`X-Forwarded-Host` are honoured only with `trust_proxy`).

**Environment variables** (the one table: every `QD_*` variable of the server and its plugins, with `PORT`):

| Variable | Default | Description |
|---|---|---|
| `PORT` | `8048` | Listening port of the demo |
| `QD_ALLOWED_ORIGINS` | none | Comma-separated origins allowed for CORS and WebSockets |
| `QD_ALLOWED_HOSTS` | none | Comma-separated host names (`app.example.com`, `*.example.com`, `*`; option `allowed_hosts`) a server **without sign-in** answers besides `localhost`, `*.localhost` and IP addresses; any other domain `Host` gets 403 `host_not_allowed` on HTTP and socket upgrades (a defence against DNS rebinding). Servers with sign-in are not affected |
| `QD_SHELL_TOKEN` | none | Read by the demo only: the shared token of the remote shell (`QdShellOptions(token=...)`; the library never reads it). The demo mounts the users plugin, so the token is then required besides the session ticket; a host without the users plugin gets token mode |
| `QD_INSTANCE_ID` | a UUID made at start | This copy's id (option `instance_id`); in `GET /status` (`instanceId`) and the v2 events `hello`; never in an event |
| `QD_EVENTS_TRANSPORT` | the mounted transport plugin, else `memory` | `memory`, `database` or `rabbitmq` (option `events={"transport": ...}`): `memory` ignores transport plugins, the others fail the start when their plugin is not mounted |
| `QD_EVENT_STATS` | on | `0` turns off the event numbers (option `event_stats=False`): the counters per type and per subscriber and the sampler stop, and the stats routes answer `{ enabled: false }` |
| `QD_DEPLOYMENT_ID` | `default` | This deployment's id (option `deployment_id`; letters, digits, `-` and `_`, at most 32): part of `cache-redis`'s default key prefix and `events-rabbitmq`'s default exchange. **Every deployment that shares a Redis or a broker with another needs its own** |
| `QD_CACHE_BACKEND` | the mounted store plugin, else `memory` | `memory`, `redis` or `hybrid` (option `cache={"backend": ...}`): `memory` ignores store plugins; `redis` and `hybrid` fail the start without the `cache-redis` plugin and set its mode |
| `QD_CACHE_MAX_ENTRIES` / `QD_CACHE_MAX_BYTES` | 10,000 / 64 MB | Bounds of the memory store (least recently used out first) |
| `QD_CACHE_DEFAULT_TTL` | 300 | Seconds an entry lives when the caller gives no `ttl` |
| `QD_CACHE_REDIS_URL` | none | Redis url of the `cache-redis` plugin (setting `url`) |
| `QD_RABBITMQ_URL` | none | Broker url of the `events-rabbitmq` plugin (setting `url`) |
| `QD_EVENTS_SECRET` | none | Signing secret of the `events-rabbitmq` plugin, at least 32 characters (setting `secret`) |
| `QD_DATA_DIR` | `./qd-data` | The server's data directory when `QdServerOptions` has no `data_dir`: runtime-installed server plugins, Console plugins, plugin data and settings. Must be writable |
| `QD_FLOW_SECRET_<NAME>` | none | The value of the secret `NAME` for flows and jobs (`secrets.NAME`), read only as a bare reference in steps that allow secrets |
| `QD_SHELL_ID` | set by the server | Marker in the environment of every remote shell, used to collect processes that escaped it on cleanup; not a setting |
| `QD_TEST_POSTGRES` / `QD_TEST_REDIS` / `QD_TEST_RABBITMQ` | none | Tests only: a PostgreSQL, Redis or RabbitMQ url that turns on the tests of the events-database, cache-redis and events-rabbitmq plugins |

`QdBuilder` methods (all chainable):

| Method | Description |
|---|---|
| `add_processor(processor)` | Register a command processor |
| `add_module(module)` | Register every processor of a module |
| `set_file_storage_provider(provider)` | Enable the file system API with a storage provider |
| `add_filesystem(FileSystemOptions(allowed_paths=[...], max_upload_bytes=...))` | Enable the file system API on whitelisted OS paths |
| `add_data_explorer_provider(provider, options)` | Register a data explorer source |
| `add_permissions(entries, surface="host")` | Declare permissions tokens can be given (`QdPermission` or dicts with `name`, `description`, `group`), see [Token permissions and host tokens](#token-permissions-and-host-tokens) |

`builder.permissions` is the permission catalog (`all()`, `find(name)`).

`create_qd_server` returns a `QdServerResult` with `app` (FastAPI), `registry`, `builder`, `executor`, `event_socket_manager`, `log_socket_manager`, `shell_session_manager`, `mcp` (the MCP tool registry), `mount_plugin(plugin)` for router-based plugins (users, jobs, admin), `qd_route_prefixes` (the CLI's own path prefixes: the core's, `base_path` and every mounted plugin's API and Console prefix), `add_qd_route_prefix(prefix)` for a plugin router you include by hand, `public_paths` (paths of host-route plugins served without sign-in, GET and HEAD: portal, docs, the public API document; each under the plugin's own mount and never a CLI route, else `mount_plugin` raises `ValueError("invalid public path: <path>")`) and `set_shell_access_provider(...)` used by auth plugins. A plugin with `qd_routes = False` serves host routes: its prefix is never a CLI route.

## API

| Method | Path | Description |
|---|---|---|
| GET | `/api/qd/versions` | Version discovery (supported and preferred version) |
| GET | `/api/v1/qd/version` | The server's package version |
| GET | `/api/v1/qd/capabilities` | OS, shell, streaming, `shellAuth`, `outputVersion` (2), `prompts`, `sessions`, and the fields plugins add (`jobs`, ...: a mounted plugin object's `capabilities()` returns its own dict, e.g. `{"reports": {"formats": [...]}}`, read on every request) |
| GET | `/api/v1/qd/status/live` | 200 `{ "status": "ok" }` while the process serves; no sign-in, nothing revealed (liveness probe) |
| GET | `/api/v1/qd/status/ready` | 200 `{ "status": "ok" }` once the events transport, the cache and the plugins' startup hooks are done; 503 with no body otherwise (readiness probe; no sign-in) |
| GET | `/api/v1/qd/status/services` | The health list (`admin:access`): what the server depends on outside the process, see [The health list](#the-health-list) |
| GET | `/api/v1/qd/status/copies` | The copies of this server and what each runs (`admin:access`), see [Copies](#copies-heartbeats-and-problems) |
| GET | `/api/v1/qd/commands` | Registered processors with their parameters |
| GET | `/api/v1/qd/commands/stats` | Command usage since start: executions, failures, average duration (ms), last execution and failure per root command (REST, stream and MCP) |
| POST | `/api/v1/qd/execute` | Execute a command (`outputVersion: 2` for v2 blocks; without it they are downgraded to v1) |
| POST | `/api/v1/qd/execute/stream` | Execute a command, output as Server-Sent Events (`output`, `done`, `error`, and `prompt` with `interactive: true`) |
| POST | `/api/v1/qd/execute/stream/answer` | Answer a prompt: `{streamId, id, value}` or `{streamId, id, cancelled: true}`; 204, or 404 for an unknown or finished stream or prompt, or another user's |
| GET/POST/DELETE | `/api/qd/fs/*` | File system: `ls`, `cat`, `stat`, `download`, `upload`, `mkdir`, `rm` (when enabled) |
| GET/POST/PUT/DELETE | `/api/qd/data-explorer/*` | `sources`, `schema`, `objects`, `objects/describe`, `objects/browse`, `objects/count`, `relations`, `access`, `execute`, `explain`, `cancel`, `export`, `saved-queries[/{id}]` (when a provider is registered) |
| POST | `/api/qd/mcp` | MCP endpoint (opt-in) |
| WS | `/ws/v1/qd/events` | Server-push events |
| WS | `/ws/v1/qd/logs` | Server log stream (`?level=` filter) |
| WS | `/ws/v1/qd/shell` | PTY shell (`?cols=&rows=&cmd=`), opt-in |

Every WebSocket is also served without the version (`/ws/qd/events`, ...). Plugins add their own routes, e.g. the users plugin's `/api/v1/qd/sessions`, `/users`, `/groups` and `/tokens`.

`GET /api/v1/qd/commands` lists each command, and each sub-command in `processors`, with the permissions it declares
itself as `requiredPermissions`; the field is left out when it declares none. Running a command also needs the
permissions of the commands above it and, on a protected server, `commands:execute`; neither is repeated:

```json
{
  "command": "aws",
  "module": "aws",
  "requiredPermissions": ["aws:read"],
  "processors": [
    {
      "command": "s3",
      "processors": [
        { "command": "ls" },
        { "command": "rm", "requiredPermissions": ["aws:write"] }
      ]
    }
  ]
}
```

## Server Events

`create_qd_server` creates one event bus, `result.event_bus` (`QdEventBus`, protocol `IQdEventBus` in
`qodalis_server_abstractions.events`). Changes made through the REST API, the MCP tools or the plugins are published
on it; the events WebSocket (`/ws/v1/qd/events`) is one subscriber, and host code can be another:

```python
from qodalis_server import QdEventAudience

# React to events in code (every event, whatever its audience)
unsubscribe = result.event_bus.subscribe("job:*", lambda event: print(event.type, event.data))

# Publish your own (to the sockets with that permission)
await result.event_bus.publish("order:shipped", {"orderId": "o-1"}, QdEventAudience(permission="orders:read"))
```

Patterns: `*` matches every event, `ns:*` every type starting with `ns:`, anything else one exact type. Handlers run in
subscription order and may be sync or async; `publish` returns when they all ran. A handler that raises is logged and
never fails the action that published.

**Wire format.** One flat camelCase JSON object per message: `type` (`namespace:name`), `timestamp` (ISO 8601 UTC, added
by the bus unless the publisher set one) and the publisher's fields:

```json
{ "type": "job:completed", "timestamp": "2026-11-06T10:15:00.000Z", "jobId": "cleanup", "executionId": "…", "duration": 1520 }
```

**Audience.** Every event has one (`QdEventAudience`), never sent: everyone (default), `permission` (sockets whose
user has it), `user_id` (that user's sockets) or both (the user **or** anyone with the permission). On a server without
authentication every socket receives every event; whether the server requires authentication is read on every event
(`event_socket_manager.set_authentication_required(check)`, installed by the users plugin). Publishing never waits on a
client: each socket has its own queue and sender, so its events keep their order and a slow client delays no request
(at most 1000 events wait per socket). `connected`, `disconnect` and the users plugin's `session-kicked`,
`session-ended` and `access-changed` are unchanged; `event_socket_manager.broadcast_message(text)` still sends to every
socket.

| Event | Fields | Audience | Published by |
|---|---|---|---|
| `job:started`, `job:cancelled`, `job:timed_out` | `jobId`, `executionId` | `jobs:read` | jobs scheduler |
| `job:completed` | `jobId`, `executionId`, `duration` | `jobs:read` | jobs scheduler |
| `job:failed` | `jobId`, `executionId`, `error` | `jobs:read` | jobs scheduler |
| `job:retrying` | `jobId`, `executionId`, `attempt`, `maxRetries`, `delayMs` | `jobs:read` | jobs scheduler |
| `job:paused`, `job:resumed`, `job:stopped` | `jobId`, `status` (`paused`, `active`, `stopped`) | `jobs:read` | jobs scheduler |
| `job:triggered`, `job:updated` | `jobId` | `jobs:read` | jobs scheduler (`trigger`, `update_options`) |
| `job:runs-deleted` | `jobId`, `executionId` (one run) or `count` | `jobs:read` | jobs scheduler (`delete_execution(s)`) |
| `user:created`, `user:updated`, `user:deleted` | `userId`, `username`, `actor` | `users:read` | users plugin |
| `group:created`, `group:updated`, `group:deleted` | `group`, `actor` | `groups:read` | users plugin |
| `token:created`, `token:revoked` | `tokenId`, `name`, `userId`, `actor` | `tokens:read` or the owner | users plugin |
| `session:opened`, `session:closed` | `userId`, `username`, `sessionId`, `actor` | `sessions:read` | users plugin |
| `fs:changed` | `action` (`upload`, `mkdir`, `delete`, `write`, `move`, `copy`), `path`, `newPath` | `files:read` | file storage (API and MCP `fs_*`) |
| `command:executed` | `command` (processor name only), `success`, `durationMs`, `userId` | `audit:read` | REST execute and stream, MCP |
| `audit:recorded` | the audit entry as `GET /audit` returns it | `audit:read` | audit plugin |
| `log:entry` | `timestamp`, `level`, `message`, `source` (a log line of this process) | `logs:read` | admin plugin (its log buffer, once mounted) |

`actor` is the user who made the change, when known. `user:updated` covers profile, password, enabled/disabled and group
membership changes; `session:closed` covers sign-out, kicks and expiry. The jobs events are published by the scheduler,
which the REST API, the MCP tools and host code all go through, so each action is published once. `fs:changed` comes
from the server's file storage provider, wrapped by `create_qd_server` (`EventPublishingFileStorageProvider`); the
filesystem API and the MCP `fs_*` tools share it, and `path`/`newPath` are the paths as the API takes and lists them. `command:executed` names the root processor and is not published for
unknown commands.

### Event envelope and catalog

In-process subscribers receive each event with an envelope: `id` (UUID v4), `source` (the publisher: `core` for the server itself, a plugin's distribution name for the bus a plugin receives (`context.event_bus`, `server.event_bus` in `on_mount`, `set_event_bus`), `manual` for `events publish`),
`correlation_id` and `causation_id` (optional, to follow a chain of work) and `hops` (how many events caused this one,
0 for a first event; a consumer that republishes passes `hops + 1`). Publishers set them with the keyword `options`:

```python
await event_bus.publish(
    "invoice:paid", {"invoiceId": "inv-42"}, QdEventAudience(permission="billing:read"),
    options=QdEventPublishOptions(source="billing", correlation_id="order-7", hops=1),
)
```

The envelope is **not** part of the WebSocket message (a data field such as `id` would collide); the flat message
above does not change.

Plugins and the core declare the event types they publish; the catalog lists them. A plugin result's `events` is
a list of `QdEventDeclaration(type, description, group, permission=None, schema=None, sample=None)` (`permission` is the
audience's permission, `schema` a JSON Schema of the data, `sample` an example), added when the plugin is mounted.
Declaring one type from two sources fails the mount (`ValueError`), naming both. The catalog is the plugin service
`events.catalog` (`add(source, entries)`, `all()`, `find(type)`, `search(q)`).

- `GET /api/v1/qd/events/catalog?q=&page=&size=` (permission `events:read`) answers `{ items: [{ type, description, group, source, permission?, schema?, sample? }], total }`, sorted by type; `q` matches the type and the description, case-insensitively.
- `events catalog [--q text] [--page n] [--size n] [--json]` lists it in the terminal (`events:read`).
- `events publish <type> [--data <json>]` publishes an event with source `manual`, so it can be told from a real one (`events:publish`): the audience is the catalog entry's `permission` when the type declares one, else everyone.
- `GET /api/v1/qd/events/subscribers?type=&kind=&q=&page=&size=` (`events:admin`) answers who reacts to events: `{ items: [{ kind, pattern, source, key?, id?, title?, link?, group?, count?, system? }], total, incomplete? }` with `kind` one of `flow` (an enabled, published flow with an event trigger), `flow-wait` (runs waiting for an event type), `job` (an enabled job with `on_event`), `handler` (code of the core or a plugin, with its group) and `socket` (this copy's events sockets by pattern, with the number of connections, never who). `size` is up to 500; `incomplete: true` says a plugin did not answer in 2 s. A flow or job the caller may not read (`flows:read`, `jobs:read`) is listed without `id`, `title`, `link` and `key`; entries with the same `key` are listed once with their `count`. Plugins say what their catch-all groups do through the service `events.subscribers` (`register(group, provider)`, handed to a plugin as `set_event_subscribers(registrar)` on its result or `context.event_subscribers`); `QdEventSubscribeOptions(title=..., system=True)` names a subscription (`system` is honoured for the core and the official `qodalis-server-...` plugins).
- `events subscribers [--type <type>] [--kind <kind>] [--q text] [--page n] [--size n] [--json]` prints the same list (`events:admin`).
- `GET /api/v1/qd/events/stats?types=&subscribers=&copy=&internal=` (`events:admin`) answers the numbers **summed over the copies** (`copy=<instance id>`: one copy's, from its heartbeat, 404 `unknown_copy`; `copies` says how many heartbeats are counted; rows of `types` carry `internal: true` for a type declared with the audience `internal`, and `internal=0|false` leaves them out of `types`, any other value than 0, 1, true or false is 400, the totals still count them; a `local` event such as `log:entry` is not counted at all): `{ enabled, instanceId, instances, since, totals: { published, delivered, failed, pending, inFlight, dead, socketsSent, socketsDropped, connections, rates: { published, delivered, failed } }, types: [{ type, published, delivered, rate, lastPublishedAt? }], subscribers: [{ key, kind, source, group?, id?, title?, delivered, failed, retried, deadLettered, pending, inFlight, dead, rate, lastDeliveredAt?, lastFailedAt?, lastError? }] }`. `rates` are per second over the last minute; `types` and `subscribers` are the busiest first (10 by default, 100 at most; the subscribers with failures, dead letters or a backlog come first); a subscriber key is the one `GET /events/subscribers` gives, and a flow or job counter is shown only to a caller who may see that flow or job. `{ "enabled": false }` when the numbers are off (`event_stats=False` or `QD_EVENT_STATS=0`).
- `GET /api/v1/qd/events/stats/history?from=&to=&step=&type=&subscriber=` (`events:admin`) answers `{ enabled, step, points: [{ t, published, delivered, failed, pending, inFlight, dead }] }` for the totals, one type or one subscriber key (404 `no_history` when it was never among the 50 busiest of an interval, 400 `invalid_request` with `field` for a bad window). `from` and `to` are epoch seconds (default: the last hour); `step` is 10 within the last hour, else 300 (10 to 86,400 when given); `published`, `delivered` and `failed` count what happened in the interval that ends at `t`, the rest are gauges. The server keeps full resolution for an hour and 5-minute buckets for 24 hours.
- `GET /api/v1/qd/events/types/<type>/stats` and `GET /api/v1/qd/events/subscribers/<key>/stats` (`events:admin`) answer the numbers of one, with the last hour of its history (`points` is empty when it was not among the busiest); 404 `unknown_type` / `unknown_subscriber`. `GET /api/v1/qd/events/history?subscriber=<key>` (`events:admin`) says what one subscriber received for a transport that records its deliveries; the memory, database and RabbitMQ transports do not, and answer `{ items: [], total: 0, recorded: false }`.
- `events stats [--type <type>] [--subscriber <key>] [--top n] [--json]` prints the same numbers (`events:admin`). Counting is in memory and per copy: `pending`, `inFlight` and `dead` are the transport's group numbers (shared between copies on a durable transport), the other numbers are this copy's. Flows and jobs report what an event did to them through the `events.subscribers` handle: `count(id, "started" | "resumed" | "failed", kind=None)`; a transport tells the bus about each delivery through the optional `observe(group, outcome, event, error=None)` of its host.
- **Groups are the queues** (`events:operate` operates them; `events:admin` reads them). `GET /api/v1/qd/events/groups` lists `{ items: [{ group, pattern, source, title?, system, purge, pauseEffect?, state, durable, parallel, ratePerSecond?, maxAttempts, pending, inFlight, dead, consumers }], total }` (a copy's own `instance.*` broadcast groups are never listed and every action on them is 404). `POST /events/groups/<group>/pause|resume|purge` and `POST /events/groups/<group>/dead-letters/replay-all|discard-all` act on a group; a system group needs `?confirm=<group>` (409 `confirm_required`), a group that declares `purge=False` answers 409 `not_purgeable`, an unknown group 404 `unknown_group`, and a transport that cannot pause answers 409. A group nobody declared is treated as system. Replay all and discard all take 500 dead letters per call and answer `{ count, more, before }`: send `before` back with the next call. Every action is audited (`events.group.*`: who, group, the outcome or the states), refusals and failures too. A paused group starts nothing new (what runs finishes); `QdEventSubscribeOptions(rate_per_second=0.1..1000)` rations a group with a token bucket that never dead-letters a delivery that did not start. On the memory transport a pause lives in the process; on a database transport it is a column every copy reads; on RabbitMQ the consumer is cancelled and the state is a durable marker queue per paused group in the broker (`<exchange>.paused.<group>`; every copy on any host reads it, at start, when a group is added, on `events:group-changed` and every 60 s, and never consumes a group before it knows its state). An anonymous caller of a server without sign-in has no `events:operate` unless `allow_anonymous_admin` is set. The older `POST /events/dead-letters/replay|discard` take `{ group, ids?, before?, confirm? }`: the permission is checked before the body, `ids` absent is the whole group, present it is a non-empty list of strings (at most 500; `[]` and `null` are 400 `invalid_request`), `before` present must be a readable time (also on replay-all and discard-all), and a refused body is audited. A group name may not start with `paused.` or `instance.`, end with `.dead` or contain `.retry.` followed by more.
- **Delayed events**: `POST /events/publish` takes `notBefore` (an ISO time with a zone) or `delaySeconds`, never both, at most 7 days; `QdEventPublishOptions(not_before=...)` and `bus.publish_checked(...)` do the same in code, and the flow step `action.publishEvent` has `delaySeconds`. A delayed event waits in a store (memory: 10,000 events and 16 MB; a database: 100,000 rows, in the `ScheduledEvents` table the events-database plugin migrates; RabbitMQ: the new setting `scheduleDatabase` names a database of the databases plugin, without it 409 `delay_needs_database`), at most 16 KB of data and 500 events per caller (429 `too_many_scheduled`). A sweep every 5 s releases what is due, with the same id, `timestamp` = the release time and `requestedAt` = when it was asked for. `GET /events/scheduled` lists them (seen like the history) and `DELETE /events/scheduled/<id>` cancels one (`events:operate`, 404 once released). `events scheduled`, `events cancel <id>`, `events publish --delay <seconds>`, `events groups`, `events group <pause|resume|purge|replay-all|discard-all> <group> [--confirm <group>]` are the commands.

### Transports, groups and dead letters

The bus delivers through a **transport**. The default is `memory`: one process, so every copy of the server sees only its own events. Mount a transport
plugin for several copies: `qodalis-server-plugin-events-database` (the server's PostgreSQL, MySQL, SQL Server or SQLite database) or
`qodalis-server-plugin-events-rabbitmq` (RabbitMQ, events as signed CloudEvents). `QD_EVENTS_TRANSPORT` names the one you want and fails the start
without its plugin; one transport plugin only.

```python
# Broadcast: every copy that subscribes gets the event
result.event_bus.subscribe("job:failed", lambda event: alerts.send(event.data["jobId"]))

# A group: of all copies that subscribe with the group, one gets each event, at least once
async def record(event):
    await ledger.record(event.id, event.data)   # idempotent: event.id is stable

result.event_bus.subscribe("invoice:paid", record, QdEventSubscribeOptions(group="billing.ledger", max_attempts=5))
```

A group name is `<plugin>.<purpose>`. A failed delivery is retried with a growing delay; after `max_attempts` (default 5, at most 10) the event is a
**dead letter** of the group: `event_bus.dead_letters(group, page, size)` lists them.
Handlers of a group must be idempotent. With the memory transport a group is a plain subscriber of this copy.

The **outbox** (`qodalis_server_databases`) writes an event in the caller's own database transaction and relays it once the transaction commits, so a change and
its event happen together or not at all.

#### Copies, heartbeats and problems

Every copy publishes the internal broadcast `server:heartbeat` every 15 seconds on a shared transport (database, RabbitMQ); on the memory transport there is one copy and nothing is sent. The event is declared `internal`, `triggers: False`, `history: False`: it reaches no socket and no history. It carries `{ instanceId, role: "all", version, startedAt, host, plugins: ["id@version"], runs: { jobs, flows, outbox, groups: [consumed groups] }, health: [{ id, name, error? }], status: { cpu, cores, memory }, events: { published, delivered, failed, groups: [{ group, delivered, failed, retried, dead }], types: [{ type, published }] } }`. `cpu` is the process's CPU time per wall time in **percent of one core** (200 means two cores busy), the same unit as `cpuUsagePercent` of `GET /status`; divide it by `cores` (`cpuCores` in `GET /status`) for the machine's share. `memory` is the resident MB. The heartbeat comes from another process, so it is data: dropped when malformed or over 64 KB, text cleaned, lists cut, at most 200 copies, never logged or shown raw. The last heartbeat of each copy is kept for 2 minutes.

- `GET /api/v1/qd/status/copies` (`admin:access`): `{ instanceId, transport, heartbeatSeconds, keptSeconds, droppedHeartbeats, items: [{ instanceId, self, role, version, startedAt, host, heartbeatAge, plugins, runs, health, status }], problems: [{ kind, key, title, detail, since }] }`.
- `GET /events/stats` adds the other copies' numbers and `consumers` of `GET /events/groups` is the number of copies whose heartbeat lists the group.
- **Problems** (health entries `copies:<key>`, attention items with the path `/events`): `no_consumer:<group>` (a group has a backlog and no copy consumes it; an error), `jobs_not_run`, `flows_not_run`, `outbox_not_run` (the plugin is mounted on some copy and none runs it), `versions`, `plugin_sets`. A problem is reported only after it held 60 seconds without a break, never in the first 60 seconds after this copy started, and not while the events service fails or the transport does not answer.
- A copy's warnings and errors are forwarded as the internal broadcast `log:remote` (at most 20 a second per copy, also enforced by the receiver) and join the receiving copy's log buffer with `copy` (the host name) and `instanceId`, so the logs page shows where a line came from. A forwarded line is never forwarded again.
- The heartbeat, the expiry and the problem check run on asyncio tasks started with the app's lifespan, cancelled on shutdown; a failing beat is logged once and the next one still runs. Plugins say what they run with `copy_runs` (`{"jobs" | "flows" | "outbox": callable returning True, False or None}`) on the object they mount. The role is always `all`.

### Who receives an event: declarations decide

A type nobody declared is `internal`: in-process subscribers get it, no socket does. A plugin that publishes events declares each type with an `audience`
(`internal`, `authenticated`, `{"permission": ...}` or the user the event names) and a `schema`; only the top-level fields of the schema leave the
server. Types that must not start a flow or job are declared with `triggers=False`, and those that are not worth keeping in the history with
`history=False`. Sockets need a ticket whenever the server has sign-in, and an upgrade from another origin gets 403.

### Run commands and HTTP calls from a plugin

A plugin that acts for a user (a flow, a scheduled job) runs terminal commands and makes HTTP calls through two
actions in `qodalis_server_abstractions`, so the permission and network rules are the server's, not its own.

```python
from qodalis_server_abstractions import (
    COMMANDS_EXECUTOR_SERVICE, QdActionError, QdCaller, CommandActionDeps, CommandActionInput,
    HttpActionDeps, HttpActionInput, run_command_action, run_http_action,
)

executor = context.services.get(COMMANDS_EXECUTOR_SERVICE)  # "commands.executor"
caller = QdCaller(user_id="u1", user_name="ann", permissions=["commands:execute", "jobs:read"])

# Commands, as a caller: refused without their permissions (exit code 1, text `permission_denied: a:b, c:d`)
result = await run_command_action(
    CommandActionDeps(executor), CommandActionInput(["echo hi", "jobs list --json"], continue_on_error=False), caller, cancellation_event,
)
result.exit_code, result.outputs, result.text

# HTTP, SSRF-guarded
try:
    answer = await run_http_action(HttpActionDeps(), HttpActionInput(
        method="POST", url="https://api.example.com/x", body={"a": 1}, allowed_hosts=["*.example.com"],
        idempotency_key="run1:step:0", expect_status=["2xx", 404], timeout_ms=10_000,
    ), cancellation_event)
    answer.status, answer.headers, answer.body, answer.truncated
except QdActionError as err:
    err.code, err.message, err.output  # http_blocked | http_status | http_error
```

- `commands.executor` (`execute(raw_command, caller, cancellation_event=None)`, `required_permissions(raw_command)`, `text(response)`) is present before any plugin mounts, also in the `context.services` a plugin's `create_plugin` gets. It parses the line like the terminal, needs `commands:execute` plus the permissions of the command's processors (`missing_permissions(required, granted)` is the server's matcher: trailing `*`, renamed permissions), runs the command with the caller as `get_qd_caller()`, honours disabled processors, and publishes `command:executed`. An unknown command answers exit code 1. Flags are read by the command's parameter types: a boolean flag never takes the next word (`--yes nightly` leaves `nightly` a positional), `--yes=false` sets it explicitly, `-5` is a value, `--` ends the flags, quoted words stay one word.
- `run_command_action` runs the lines in order and stops at the first non-zero exit code unless `continue_on_error`; `exit_code` is the first non-zero one, `outputs` (the blocks as dicts) and `text` (joined with a newline) are those of every command that ran.
- `run_http_action`: `method` defaults to `GET`; a string `body` is sent as is, `None` sends none, any other value as JSON (`Content-Type: application/json` unless `headers` set one); `idempotency_key` is sent as `Idempotency-Key`. Only `http` and `https`; every address the name resolves to is checked (no loopback, private or link-local), redirects are not followed (a 3xx is the answer), and `allowed_hosts`, when not empty, must match the host (`*.example.com` matches `sub.example.com`, not `example.com`). The answer has lower-case `headers`, a `body` parsed from JSON when the content type says so (else text) and at most 256 KB of it (`truncated` is `True` beyond). `expect_status` (default `["2xx"]`) lists codes or classes, as strings or numbers; another status is `http_status` and the answer is the error's `output`. `http_blocked` is a refused target, `http_error` a network failure, a cancellation or a timeout (`timeout_ms`, default 30000).
- `guarded_fetch` (the guarded client the messaging webhook uses; needs `httpx`) lives in the abstractions now; the messaging plugin re-exports it from `qodalis_server_messaging.builtin_providers`.

## The health list

`GET /api/v1/qd/status/services` (the Console's System page, Health tab) is never empty on a running server: what the server depends on is registered **when it starts**, with an id, a name and a description that says what it is, and has the state it has. An entry is `unknown` only for something not used or checked yet; `failing` entries (and only those) are what the attention list and the Overview's "Needs attention" show, so a healthy server shows nothing there.

| id | name | description | `ok` when | `failing` when |
|---|---|---|---|---|
| `events` | Events | the transport in use: `memory`, `database (PostgreSQL)`, `RabbitMQ` | the transport started | it cannot start or a publish or read fails; `ok` again after it recovered |
| `cache` | Cache | the store in use: `memory`, `Redis`, `hybrid (memory and Redis)` | the store started; a Redis or hybrid store answered a ping at start | the ping failed, or a store call fails |
| `config` | Settings store | the store in use (`JSON file (qd-config.json)`, `Redis (...)`); listed only when settings are stored, not while they stay in memory | the store was read | it could not be read |
| `config:reload` | Settings reload | only while a section is behind | | a section could not be reloaded |
| `copies:<key>` | | the problems of [Copies](#copies-heartbeats-and-problems) | | the problem holds |

`events` is `ok` as soon as it started and `cache` once its store answered (memory: at once; Redis and the hybrid store: after a ping, `failing` when it fails, the start goes on). After `unregister` reports for an id are ignored until it is registered again; `weather`, `plugin-store` and `pypi-registry` leave the list when their plugin stops. A transport or store describes itself with an optional `describe()` (never a connection string); without it the description is worded from its `name`. Plugins list what they reach outside the process the same way, with `register_plugin_health(services, id, name, description)` (`qodalis_server_abstractions`; `services` is `builder.plugin_services`, where the registry is the plugin service `health`): registered at start, `ok` after the first successful use or an existing cheap check, `failing` after a failed one, removed when the plugin stops. No plugin adds a periodic network check of its own for this. Ids are `<plugin>` or `<plugin>:<what>`:

A description or a `last_error` of the health list never shows a URL's credentials: of every `scheme://...` in them only the scheme, host, port and path stay (no user info, query or fragment), and a configured value that is not a URL shows as `configured`. `redact_url(value)` and `redact_urls_in_text(text)` (`qodalis_server_abstractions`) are the helpers; the health list applies the second to every description and error it gets, and the Plugin store and PyPI registry entries apply the first to their configured URLs.

| plugin | id | name | description | `ok` after | `failing` after |
|---|---|---|---|---|---|
| databases | `databases:<name>` | Database: `<name>` | `PostgreSQL`, `MySQL`, `SQL Server`, `SQLite` | a session was opened on it (any user of the connection: the jobs, flows, reports, content and messaging stores, the events transport) | opening a session failed (the connection; a query that fails inside a session does not count) |
| messaging | `messaging:<provider id>` | Messaging: `<provider id>` | `<type> provider` (not for `console` and `capture`) | the provider accepted a send | a send failed with a temporary error (a permanent one is about the message) |
| docker | `docker:<host>` | Docker: `<host>` | the endpoint | the engine answered (any status) | the connection could not be made (a timeout or abort after it connected does not count); a host removed from the settings leaves the list |
| weather | `weather` | Weather | Open-Meteo | a call was answered | a call failed or answered 5xx |
| identity | `identity:<provider id>` | Sign-in: `<title>` | `<title> sign-in` | a profile was read | the provider failed (not a person's refusal) |
| admin | `plugin-store` | Plugin store | its URL | an update check read it | an update check could not |
| admin | `pypi-registry` | PyPI registry | its URL | an update check read it | an update check could not |

The Python server checks PyPI (`qodalis-server`) for its own update; the Node server's entry for the same check is `npm-registry` (npm registry). The jobs, flows, reports, content and users stores and the events-database transport reach their database through a `databases:<name>` entry; the Redis cache and settings stores and the RabbitMQ transport are `cache`, `config` and `events`.

## Cache

The server has one cache (`result.cache`, the plugin service `cache`; a plugin gets `context.cache`, already the namespace of its id). Values are JSON
(serialized on write, parsed on every read, so two readers never share an object); a key is 1 to 512 characters without control characters and its
**namespace** is the text before the first `:` (`default` without one).

```python
from qodalis_server_abstractions.cache import CACHE_MISS, QdCacheOptions

cache = context.cache                                   # keys are "<plugin id>:..." underneath
await cache.set("rates:EUR", rates, QdCacheOptions(ttl=600, tags=["rates"]))
hit = await cache.get("rates:EUR")                      # CACHE_MISS: not there (None is a value)
value = await cache.get_or_create("rates:EUR", fetch_rates, QdCacheOptions(ttl=600, stale_while_revalidate=60))
await cache.delete_by_tag("rates")                      # also delete_by_prefix("rates:"), delete(key)
cache.invalidate_on("rates:*", lambda event: ["rates"])  # tags to delete when a (broadcast) event arrives
```

**Plugin identity is not a boundary against a hostile plugin.** The server stamps what a plugin publishes with the package the loader loaded, gives it its own cache namespace
(`users` and `http` are refused to every other plugin), hands it a read-only event catalog and an outbox handle stamped with its package, and never hands it the root
cache or `cache.local` through the `cache` service. That stops mistakes and plugins that follow the rules. It does not stop code that runs in the server's own process
and chooses to reach for the host's objects: install only plugins you trust. Also: every deployment has an id (`default` without the option), so the Redis prefix is always `qd:cache:<id>:` and
the RabbitMQ exchange `qd.events.<id>`: one deployment's prefix is never the start of another's.

Options: `ttl` (seconds, default `QD_CACHE_DEFAULT_TTL`; 0 or less: not stored), `sliding_ttl`, `tags` (at most 16), `stale_while_revalidate`,
`factory_timeout` (default 30 s). `get_or_create` runs the factory once for concurrent callers (single flight; a shared store adds a lock), a failing
factory caches nothing, and inside the stale window callers get the old value while one refresh runs. A value read before an invalidation is not stored
after it. `cache.local` is a second cache that is always this process's memory (5,000 entries, 16 MB); what must not come from a shared store lives there.
If the service `cache` is failing (see the health routes) the cache behaves as empty.

**The rule for a plugin author.** Anything kept only to avoid recomputing or refetching a value that can be written as JSON goes through `context.cache` (or
`context.cache.local` when the value is about this machine), with `get_or_create`, a TTL and tags, and is invalidated with `invalidate_on(<the change event>)`,
never by a local delete alone.  What stays in the process: live handles and clients, secrets, synchronous hot paths (compiled flow graphs, expression
caches), state that is not derived from anything (trigger indexes, lockouts, rate limits), durable fallbacks (a last good file) and everything inside the
events machinery (transports, the bus, the subscribers list, event numbers): **the events code never uses the cache**, because the cache's invalidation
travels over events.

**Several copies.** An explicit `delete`, `delete_by_tag`, `delete_by_prefix` or clear of a store that is not shared (memory), on an event transport the copies
share (database or RabbitMQ), is announced as the internal event `cache:invalidated` (`{origin, namespace, keys? | tags? | prefixes? | all}`, at most 100
keys an event, more become `all` for the namespace; declared by the core, never in the history, no flow triggers) and every other copy applies it to its own
store; a copy ignores its own, and an apply is never announced again.  The Plugin store's `refresh=1` and the data explorer's refresh therefore clear every
copy.  With the Redis store nothing is announced by the service (the store is shared; the two-level mode announces its memory in front with the same event),
and `invalidate_on` is unchanged.  With the memory events transport there is nothing to tell.

**Caches kept in the process register** (contract 35.4). A plugin that keeps something in its own memory (compiled code, parsed text, a few seconds of rows) makes it visible with
`cache.register_local(QdLocalCacheRegistration(name, title, stats, clear=None))` (`stats` answers `{"entries", "bytes"?, "hits"?, "misses"?}`, `clear` may be a coroutine function; `name` is
`<plugin>.<what>`, one per name; it returns the function that unregisters it, and the host drops a plugin's registrations when it stops). `GET /cache/stats` lists them in `stores` with
`kind: "registered"`, `title`, `plugin`, `canClear` (and `unavailable: true` with zeros when `stats()` raises), never keys or values; they are this copy's numbers and cannot be chosen with
`?store=`. One with a `clear` is emptied with `POST /cache/clear {"registered": "<name>"}` (answers `{cleared: true, copy, deleted}`: the copy cleared and the entries it held less the ones it holds) or
`cache clear --registered <name> --yes`; both need `cache:manage`, are audited (`cache.clear`, "registered <name> (this copy only)") and touch this copy only. `cache stats` prints them
under "Kept in this process". Registered by the server's own plugins: `flows.compiled-graphs`, `flows.expressions`, `events-database.groups` (stats only: the plugin passes the function,
the events code never calls the cache) and `docker.folder-checks`.

**Private namespaces** (contract 36). `cache.namespace("vault", private=True)` declares a namespace (and every namespace inside it) private: `GET /cache/entry`, `cache get` and the Console show its
entries' key, size, expiry and tags, never the value (`private: true`; the keys list marks them). The flows plugin keeps the results of cached steps in the private namespace `flows.steps` and the key their entry names are keyed with in `flows.steps-key` (clearing it is harmless: a new key is made and the earlier results are never hit). The value is stored
as it was produced (a masked value would break the steps that use it): with a Redis store it is at rest there like any cached answer, so keep that Redis where only the server can reach it.

**A lost announcement is visible.** When `cache:invalidated` cannot be published, the cache logs a warning (once a minute) and counts it: `announceFailures` in `GET /cache/stats`.

**Stores.** The default is memory (bounded, least recently used out first). The `qodalis-server-plugin-cache-redis` plugin keeps the cache in Redis
(`redis`) or in Redis with a small memory in front that the other copies empty through the event `cache:invalidated` (`hybrid`, the default mode; use a
shared events transport with several copies). One store plugin only. Redis Cluster is not supported.

**HTTP.** `qd_etag`, `qd_weak_etag`, `qd_not_modified`, `qd_send_cached` and `QdCacheControl` answer ETag, `Last-Modified`, `Cache-Control` and 304s.
`QdResponseCacheMiddleware` stores whole GET answers (key `http:GET:<host>:<path>?<sorted query>|<vary values>`) and never stores or serves a request
with `Authorization`, `Cookie`, `X-Api-Key` or a signed-in caller, nor an answer that is not a 200, sets a cookie or is `private`, `no-store` or
`no-cache`; it answers `X-Cache: HIT` or `MISS`, `Age` and 304s. The content plugin's public routes use it (tag `content:articles`).

**What uses it.** The users plugin keeps who a session or token is on `cache.local` for `principal_cache_seconds` (0 to 60, default 10, 0 turns it off);
the Plugin store's lists (`admin:marketplace:*`, 300 s, `?refresh=1` honoured at most once every 10 s), a data source's schema
(`data-explorer:schema:<source>`, 600 s), the weather answers (10 min), the last update check (`admin:updates`, twice the check interval: one copy checks under the cache's lock `admin:updates-check` (held 30 s longer than the check's budget, its fetches' timeouts summed: 345 s with the default 15 s), without deleting the kept result first, and
the others read; a failed check is not stored, `<data_dir>/updates.json` stays as the cold start), `GET /flows/stats` (`flows:stats:<range>`, 10 s, tag `flows:stats`) and, on `cache.local` because they are
about this machine, the attention list (`attention:items`, 30 s) and the docker compose-version check (`docker:compose-check:*`, 60 s).

**API and terminal.** Permissions `cache:read` (stats, keys) and `cache:manage` (values, clear). `GET /api/v1/qd/cache/stats`, `/keys`, `/entry`,
`POST /clear`; the terminal command `cache stats|keys|get|clear`. Every route and the command take `store` (`main`, `memory` in two-level mode, `local`); see the Node README for the contract.

## MCP Endpoint

The server can expose **the whole system** to AI clients such as Claude Code as [MCP](https://modelcontextprotocol.io) tools: CLI commands, the filesystem API, the data explorer, background jobs and tools contributed by plugins — each with the same permissions as a CLI user. It works with or without the users plugin (which only supplies identities and API tokens).

### Enabling

MCP is off by default. Enable it with the `mcp` server option (`True`, a `QdMcpOptions` or an equivalent `dict`):

```python
from qodalis_server import QdMcpOptions, QdServerOptions, create_qd_server

result = create_qd_server(QdServerOptions(
    configure=configure,
    mcp=QdMcpOptions(
        tools=None,            # allow-list of tool names, trailing * allowed ("weather_*")
        exclude=["fs_delete"], # deny-list (same syntax), applied after `tools`
        token=None,            # only WITHOUT the users plugin: required static bearer token
        instructions="Qodalis CLI server tools",  # returned by `initialize`
    ),
))
```

### Route and transport

`POST /api/qd/mcp` speaks MCP *Streamable HTTP* in its **stateless, JSON-only** form: each request carries one JSON-RPC 2.0 message and gets an `application/json` answer (no `Mcp-Session-Id`, no SSE stream). Methods: `initialize` (protocol versions `2025-11-25`, `2025-06-18`, `2025-03-26`; the client's version is echoed when supported, otherwise `2025-11-25`; a missing `protocolVersion` is `-32602`), `ping`, `tools/list`, `tools/call`; notifications get `202` with an empty body. JSON-RPC errors (`-32700` parse error, `-32600` invalid request or batch, `-32601` unknown method, `-32602` invalid params / unknown tool / invalid arguments) use HTTP 200. `GET` and `DELETE` answer `405` (`Allow: POST`). No particular `Accept` header is required.

A request with an `Origin` header must come from one of the server's `allowed_origins` or from the server's own origin, otherwise `403` (DNS-rebinding protection). The Origin check and the `405`s run before authentication.

### Authentication and permissions

- **With the users plugin protecting the server** (`set_protect_server(True)`, the default): the server protection authenticates the request (a session token or an [API token](plugins/users/README.md#api-tokens)) and requires `commands:execute`; `401`/`403` are plain `{ "error": … }` responses. Tools are filtered per caller: a tool is listed — and callable — only when the caller holds its permissions.
- **Without an auth provider** (or with `set_protect_server(False)`): tools are not filtered; when `token` is set, `Authorization: Bearer <token>` is required (constant-time compare, else `401`); otherwise the endpoint is as open as `/execute`.

### Tools

Tools are collected from **tool providers** on every request, so registrations, enabled features and the caller's permissions are always current. `tools` / `exclude` apply to every tool.

| Provider | Tools | Permissions |
|---|---|---|
| server (always) | `server_info` — version, capabilities, enabled features, command names | — |
| commands (always) | one tool per command (below) | `commands:execute` + every `required_permissions` along the command chain |
| filesystem (when `/api/qd/fs` is enabled) | `fs_list {path}`, `fs_stat {path}`, `fs_read {path, maxBytes?=262144}` (UTF-8 text, longer files end with `[truncated: N of M bytes]`; binary files → error `binary file, N bytes`) | `files:read` |
| | `fs_write {path, content}`, `fs_mkdir {path}`, `fs_delete {path, recursive?=false}` | `files:write` |
| data explorer (when a provider is registered) | 18 tools: `data_sources`, `data_schema`, `data_query {source, query, parameters?, statement?, requestId?, confirmationToken?}`, `data_objects`, `data_describe`, `data_browse`, `data_count`, `data_explain`, `data_relations`, `data_access`, `data_cancel`, `data_export` and (when saved queries are kept) `data_saved_*`; a statement that changes data runs only with the `confirmationToken` of its first answer (see the [data explorer README](plugins/data-explorer/README.md#mcp-tools)) | `data:query` plus the source's `required_permissions` |
| jobs (jobs plugin mounted) | `jobs_list`, `jobs_get {id}`, `jobs_history {id, limit?=20}` | `jobs:read` |
| | `jobs_trigger` (answers `Job queued` when the run waits for a slot), `jobs_pause`, `jobs_resume`, `jobs_stop`, `jobs_cancel` (every running run) `{id}` | `jobs:manage` |
| | `jobs_delete_runs {id, execution?, status?}`: one run, or every finished run (optionally of a status) | `jobs:manage` |

Read-only tools carry the MCP annotation `readOnlyHint`, `fs_delete` / `jobs_stop` / `jobs_cancel` / `jobs_delete_runs` carry `destructiveHint`. Feature tools reuse the same services as the HTTP routes (file storage provider and its path whitelist, data-explorer executor and its limits, job scheduler); their errors come back as `isError: true` results. The interactive shell is never a tool.

### Tool classes, previews and blocks

Every tool has a **class**: `read` (changes nothing), `change` or `destructive` (deletes or cannot be undone). The class comes from the tool's own
`classify(arguments, context)` function when it has one, else from the annotations: `destructiveHint` is `destructive`, `readOnlyHint` is `read`, anything
else is `change`. A command is `change` unless its processor sets `read_only` (lists, gets, searches, status) or `destructive` (a processor cannot set
both; a sub-command inherits its parent's mark unless it sets its own). The commands tool provider turns the marks into `readOnlyHint` and
`destructiveHint`. The MCP endpoint does not use the class itself (it keeps the annotations and `read_only` above); the AI assistant uses it to decide what
asks for the person's approval. A tool whose class depends on its arguments sets `classify`: `data_query` answers per statement (a read for a `SELECT` or
a read-only source, `change` for a write, `destructive` for a `DROP`, a `DELETE` without a `WHERE` or several statements at once).

A tool may also set `preview(arguments, context)`: a dry run that changes nothing and answers `{"blocks": [...]}`, output v2 blocks (text, table,
key-value, code, diff, callout). It is shown to the person in an approval card (the flows, reports, jobs, messaging, config and plugin tools have one).
**A preview is for the person only: it is never sent to the model.**

`McpToolResult` carries an optional `blocks`, the output v2 blocks behind `text`. The commands provider fills it; the MCP endpoint ignores it, so what a
client receives is unchanged.

The shell has tools too (`shell_run`, `shell_start`, `shell_read`, `shell_stop`, permission `shell:execute`; `shell_run` takes an optional
`timeoutSeconds`, default 60 seconds, capped by the shell's maximum duration; a whole number). They exist when the shell is on in
the `users` or `anonymous` access mode, and the MCP endpoint hides them unless `QdMcpOptions(shell=True)` (default `False`). The tool service the AI assistant
uses has them whenever the shell allows them.

**Command tools that hold only sub-commands.** A parent command that only prints its sub-commands (`value_required = None`) is not a tool of its own, as on
the Node server. Eight tools that earlier versions offered are gone from the endpoint: `content`, `content_articles`, `content_comments`,
`content_sources`, `reports_blocks`, `reports_datasets`, `reports_params` and `reports_schedule`. Call their sub-commands instead (for example `content_articles_list`).

**Command tools.** Every root processor and its sub-processors are walked; a node becomes a tool when it has no sub-processors, declares `parameters`, or takes a value (`value_required` is `True` — required — or `False` — optional). The name is the command path joined with `_` (`weather`, `weather_current`), lower-cased, characters outside `[a-z0-9_-]` replaced by `-`, at most 64 characters. The input schema has one property per parameter (`string`/`number`/`boolean`, `array` → array of strings, anything else → string; with `description`, `default` and `required`) plus `value` (the positional input) when the command takes a value, and `additionalProperties: false`. A call is validated against the schema, then runs through the same executor as `/execute`; the result is `{ content: [{ type: "text", text }], isError }` with the outputs rendered as text (tables as `a | b` rows, followed by a line such as `(rows 51-100 of 120; next: skip=100)` when paged or cut, lists one item per line, JSON pretty-printed, key-value as `key: value`) and `isError` = `exitCode != 0`. A single JSON-object output is also returned as `structuredContent`.

Name collisions: built-in feature tools (server, filesystem, data explorer, jobs) win, then plugin/host providers in registration order, then command tools (a warning is logged for each skipped tool).

### Adding tools (provider API)

Plugins and host apps contribute tools with `result.mcp.add_provider(provider)` (available whether or not the endpoint is enabled). A provider has a `get_tools(context)` method (sync or async) returning `McpTool` definitions:

```python
from qodalis_server import McpTool, McpToolResult
from qodalis_server.mcp import object_schema

class DeployToolProvider:
    def get_tools(self, context):          # context.auth: caller (None without an auth provider)
        async def call(arguments, ctx):    # arguments are validated against input_schema first
            version = await deploy(arguments["version"])
            return McpToolResult(text=f"deployed {version}", structured={"version": version})

        return [McpTool(
            name="deploy_release",                         # [a-z0-9_-], max 64
            description="Deploy a release",
            input_schema=object_schema({"version": {"type": "string"}}, ["version"]),
            call=call,
            required_permissions=["deploy:run"],           # checked for list and call
            annotations={"destructiveHint": True},         # optional MCP tool annotations
        )]

result.mcp.add_provider(DeployToolProvider())
```

A plugin can register its provider from its `on_mount(server)` hook (`server.mcp.add_provider(...)`), as the jobs plugin does.

### Using the MCP endpoint from an MCP client

Step by step, against the demo server (`cd demo && python main.py`, or Docker: `http://localhost:8048`, users plugin with `root` / `admin`).

#### 1. Enable MCP on the server

```python
from qodalis_server import QdMcpOptions, QdServerOptions, create_qd_server

result = create_qd_server(QdServerOptions(
    configure=configure,
    mcp=True,  # or QdMcpOptions(tools=..., exclude=..., token=..., instructions=...)
))
```

The endpoint is `POST http://<host>:<port>/api/qd/mcp`.

#### 2. Get a credential

**With the users plugin** (protected server), sign in and create an [API token](plugins/users/README.md#api-tokens). Tokens are created with a session (a password sign-in), never with another token:

```bash
# 1) sign in → session token
SESSION=$(curl -s -X POST http://localhost:8048/api/v1/qd/sessions \
  -H "Content-Type: application/json" \
  -d '{"username": "root", "password": "root"}' \
  | python3 -c 'import json, sys; print(json.load(sys.stdin)["token"])')

# 2) create an API token (shown once; expires in 30 days)
TOKEN=$(curl -s -X POST http://localhost:8048/api/v1/qd/tokens \
  -H "Authorization: Bearer $SESSION" \
  -H "Content-Type: application/json" \
  -d '{"name": "mcp-client", "expiresInDays": 30}' \
  | python3 -c 'import json, sys; print(json.load(sys.stdin)["token"])')

echo "$TOKEN"   # qd_pat_…
```

Add `"permissions": ["commands:execute", "files:read"]` to the token body to restrict what the client may do (every entry must be a permission you hold). From the Qodalis CLI connected to the server, `token create mcp-client` does the same.

**Without the users plugin**, set a static token with `mcp=QdMcpOptions(token="<long random secret>")` and use it as `<token>` below. With neither, the endpoint is open (as open as `/execute`) and the `Authorization` header can be left out.

#### 3. Connect Claude Code

**a) Directly over HTTP** with the API token (Claude Code speaks Streamable HTTP):

```bash
claude mcp add --transport http qd http://localhost:8048/api/qd/mcp \
  --header "Authorization: Bearer <token>"
```

**b) Through the [`@qodalis/mcp-cli`](https://github.com/qodalis-solutions/mcp-cli) bridge**, a local stdio MCP server configured with environment variables:

```bash
claude mcp add qd -e QD_URL=http://localhost:8048 -e QD_TOKEN=<token> -- npx -y @qodalis/mcp-cli
```

Use `-e QD_USER=<name> -e QD_PASSWORD=<password>` instead of `QD_TOKEN` to sign in with a user, and `-e QD_READ_ONLY=true` to expose only read-only tools.

Check the connection with `claude mcp list` (or `/mcp` inside Claude Code); `qd` should be listed as connected, with the server's tools.

#### 4. Raw requests with curl

Every request is one JSON-RPC message; the answer is plain JSON (no session id, no event stream):

```bash
# initialize
curl -s http://localhost:8048/api/qd/mcp \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "curl", "version": "1.0"}}}'

# tools/list
curl -s http://localhost:8048/api/qd/mcp \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc": "2.0", "id": 2, "method": "tools/list"}'

# tools/call
curl -s http://localhost:8048/api/qd/mcp \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "hello", "arguments": {"name": "MCP"}}}'
```

Responses (abridged):

```json
{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-06-18","capabilities":{"tools":{"listChanged":false}},"serverInfo":{"name":"qodalis-server","version":"1.0.0b8"},"instructions":"…"}}
{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"server_info","description":"…","inputSchema":{…},"annotations":{"readOnlyHint":true}}, …]}}
{"jsonrpc":"2.0","id":3,"result":{"content":[{"type":"text","text":"Hello, MCP!"}],"isError":false}}
```

#### 5. Troubleshooting

| Symptom | Cause |
|---|---|
| `401 {"error": …}` | Missing `Authorization` header, or the token is unknown, expired or revoked (or its user is disabled/deleted). Create a new token. Without the users plugin: the static `token` does not match. |
| `403 {"error": "forbidden: origin not allowed"}` | The request has an `Origin` header that is not in the server's `allowed_origins` and is not the server's own origin (browser-based clients). Add the origin to `allowed_origins`. |
| `403 {"error": "missing permission: commands:execute"}` | The user (or the token's scope) lacks `commands:execute`, required for the endpoint. |
| `403 {"error": "password change required"}` | The account must change its password first. |
| `405` | `GET`/`DELETE`: the endpoint only accepts `POST` (stateless, no SSE stream). |
| A tool is missing from `tools/list` | The caller lacks the tool's permissions (`files:read`/`files:write`, `data:query`, `jobs:read`/`jobs:manage`, a command's `required_permissions`, or the token's scope), the tool is filtered by the `tools`/`exclude` options, or its feature is not enabled (filesystem, data explorer, jobs plugin). |
| `-32602 Unknown tool: <name>` | Same as above: the tool is not visible to this caller. |
| `-32602 Invalid arguments for tool <name>: …` | The arguments do not match the tool's `inputSchema`. |
| `claude mcp list` shows `qd` as failed, or `/mcp` lists no tools | Run the curl checks of step 4 with the same URL and token: they show the HTTP status and error. Re-add the server after creating a new token (`claude mcp remove qd`, then `claude mcp add …`). |

## Config providers

The server's configuration is read and changed through **config providers** that the server, its plugins and the
host application register: the Qodalis Console's Config page, the `config` command and the `config_*` MCP tools all
show what they return. The Node and .NET servers implement the same contract and JSON (qodalis-console#61).

A provider has sections; a section has entries (settings). A provider is read-only unless it also implements the
writer; each entry says whether it can change (`mutable`) and whether a change needs a restart. Writable settings are
kept in a **config store** and applied again at startup. Every provider may have its own store, some in the app's
JSON settings file, some in a database, some in Redis; the others use the default store (in memory unless set).

### The contract

In `qodalis_server_abstractions.config` (also exported from `qodalis_server_abstractions`):

```python
class IQdConfigProvider(ABC):
    id: str                                   # lower case: letters, digits, _ and -
    title: str
    description: str | None = None
    order: int | None = None                  # default 100
    required_permission: str | None = None    # needed besides config:read / config:write

    def get_sections(self, context: QdConfigContext) -> list[QdConfigSection]: ...   # sync or async


class IQdConfigWriter(ABC):                  # optional, on the same object
    def validate(self, section_id, changes, context) -> dict[str, str]: ...           # sync or async
    async def update(self, section_id, changes, expected_version, context) -> QdConfigUpdateResult: ...
```

`QdConfigSection(id, entries, title, description, version, allow_custom_keys)` and `QdConfigEntry(key, type, label,
description, value, default, source, mutable, requires_restart, sensitive, is_set, validation, editor)` are
dataclasses (a provider may also return plain dicts with the JSON's camelCase keys). Types: `string`, `number`,
`boolean`, `string[]`, `enum`, `secret`, `json`, `duration`, `url`; sources: `default`, `file`, `environment`,
`database`, `runtime`; `QdConfigValidation(min, max, pattern, options, required)`. `QdConfigContext` carries the
`caller` (`QdConfigCaller(user_id, user_name, permissions)`), `via` (`api`, `terminal`, `mcp`) and
`has_permission(permission)` (always true on a server without authentication).

`None` in `changes` resets a setting to its default (clears a secret, removes a free key). Before calling the writer
the server checks the permissions, that each key exists (or the section allows custom keys) and is mutable, and the
value's type and rules; then the writer's `validate`, then `update`. A writer raises
`QdConfigConflictError(current_version)` for a stale version and `QdConfigValidationError(errors)` for late errors.

Validation, the same on every server (`validate_qd_config_value(entry, value)`):

| Type | Value | `min` / `max` | `pattern` | `options` |
|---|---|---|---|---|
| `string`, `secret` | string | length | the value | allowed values |
| `url` | absolute URL (`scheme://...`) | length | the value | |
| `number` | finite number (not a bool) | value | | |
| `boolean` | `true` / `false` | | | |
| `enum` | one of `options` | | | required |
| `string[]` | list of strings | item count | each item | each item |
| `duration` | `<integer><ms\|s\|m\|h\|d>` (`500ms`, `30s`, `15m`, `12h`, `7d`) | milliseconds | | |
| `json` | any JSON value | | | |

`required` refuses `''` and `[]`, and `None` when there is no default.

### Registering providers

```python
from qodalis_server import QdServerConfigOptions, QdServerOptions, create_qd_server
from qodalis_server_abstractions.config import (
    QdConfigSectionDefinition, QdConfigSettingDefinition, QdConfigValidation,
    QdStoredConfigProvider, JsonFileConfigStore,
)

billing_settings = QdStoredConfigProvider(
    id="billing",
    title="Billing",
    sections=[QdConfigSectionDefinition(id="invoices", title="Invoices", settings=[
        QdConfigSettingDefinition(key="dueDays", type="number", default=30,
                                   validation=QdConfigValidation(min=1, max=90),
                                   apply=lambda v: setattr(billing, "due_days", v)),
        QdConfigSettingDefinition(key="apiKey", type="secret", apply=billing.set_key),
        QdConfigSettingDefinition(key="region", type="string", mutable=False, value=lambda: billing.region),
    ])],
)

result = create_qd_server(QdServerOptions(
    config=QdServerConfigOptions(store=JsonFileConfigStore("./data/config.json")),
    configure=lambda builder: builder.add_config_provider(billing_settings),
))
```

`QdStoredConfigProvider` describes settings in code: the server attaches its store ([which one](#stores)) and calls
`apply` with every stored value, then after each change (with the default after a reset). `provider.value(section, key)` reads a
setting, secrets included, for the host's own code. Any object implementing `IQdConfigProvider` (and
`IQdConfigWriter`) works too. Modules bring providers in `config_providers` (`builder.add_module`), plugins in their
`config_providers` (`mount_plugin`). A provider registered under a built-in id replaces the built-in one.

### Stores

| Store | Source | Where |
|---|---|---|
| `InMemoryConfigStore` (default) | `runtime` | memory: changes apply at once and are lost on restart |
| `JsonFileConfigStore(path)` | `file` | one JSON file, rewritten on every change (temp file + rename, mode 0600) |
| `JsonFileConfigStore(path, section="qd")` | `file` | a section of the app's own JSON settings file: `qd`, or nested as `app.qd` / `app:qd`. The file is re-read on every write and only the section replaced: the other keys, their order, the indentation and the file's mode stay |
| `QdDatabaseConfigStore(connection)` (databases plugin) | `database` | table `QdConfig` (PostgreSQL, MySQL, SQL Server, SQLite), one row per section, changes in a transaction with the row locked; migration source `qd-config` |
| `QdRedisConfigStore(url=... \| client=...)` ([config-redis plugin](plugins/config-redis/README.md)) | `database` | one Redis hash per section (`qd:config:<provider>:<section>`), writes checked against the version by a Lua script |

A store keeps only the values changed from their defaults, with a version per section, keyed by provider and
section: one store can serve several providers. **Each provider can have its own store.** The store a provider gets,
in this order:

1. the host's store for its id: `QdServerConfigOptions(stores={"jobs": redis_store})` or
   `builder.set_config_store(redis_store, "jobs")`;
2. the provider's own: `QdStoredConfigProvider(..., store=store)` (or `provider.set_store(store)` before it is
   registered), or `set_config_store(store)` on the builder of the plugin that adds it: `QdJobsBuilder` (`jobs`),
   `QdUsersBuilder` (`users`), `QdPortalBuilder` (`portal`), `QdAdminBuilder` (`logs`);
   `create_custom_config_provider(store=store)`;
3. the default store: `QdServerConfigOptions(store=store)` or `builder.set_config_store(store)`;
4. in memory.

```python
import os

from qodalis_server_config_redis import QdRedisConfigStore
from qodalis_server_databases import QdDatabaseConfigStore, postgres_connection

database = QdDatabaseConfigStore(postgres_connection(pool))
result = create_qd_server(QdServerOptions(
    config=QdServerConfigOptions(
        store=JsonFileConfigStore("config/app.json", section="qd"),  # every other provider
        stores={
            "jobs": QdRedisConfigStore(url=os.environ["REDIS_URL"]),
            "users": database,
            "billing": database,                                       # one store, two providers
        },
    ),
))
```

Set the default store before the server is created; a store for an id before that provider is registered (plugins
mounted later can still get one after the server is created; once the provider is registered, setting it raises).
Stored values are applied at the app's startup (its lifespan) or on the first config request, whichever comes first;
`await result.config.ready()` applies them by hand: it waits for every store (its optional `ready`, e.g. a database
store's table) and every provider's values (a store that cannot be read fails startup). Versions and conflicts are
per store and section. Implement `IQdConfigStore` (`read(provider, section)`, `write(provider, section, changes,
expected_version)`, optional `describe()` and `ready`: a method returning an awaitable, or a future) to keep them
elsewhere. Secrets are stored as given: keep the file, table or keys readable by the server only.

Every store says where it keeps the settings with `describe()`: a `QdConfigStoreDescription`
(`{kind, title, detail, persistent}`, `kind` `memory`, `file`, `database`, `redis` or `custom`), shown as each stored
provider's `store` and as `defaultStore` by `GET /api/v1/qd/config`, on the Console's Config page and by
`config list`. `detail` names the file (relative to the working directory, or its name only outside it) and its
section, the dialect, database name and table (`PostgreSQL database qd, table QdConfig`), or the Redis host, port,
database and key prefix, never credentials or a connection string. A custom store without `describe()` is shown as
`{"kind": "custom", "title": "Custom store", "detail": "<class name>"}`, persistent unless its `source` is `runtime`
(`describe_qd_config_store`, `describe_qd_config_store_line`, `describe_qd_config_store_name`).

| Store | `describe()` | In `config list` |
|---|---|---|
| `InMemoryConfigStore` | `{"kind": "memory", "title": "In memory", "detail": "", "persistent": false}` | `In memory` |
| `JsonFileConfigStore` | `{"kind": "file", "title": "JSON file", "detail": "qd-demo-config.json", "persistent": true}` | `JSON file (qd-demo-config.json)` |
| `JsonFileConfigStore` with `section` | `{"kind": "file", "title": "JSON file", "detail": "config/app.json, section qd", "persistent": true}` | `JSON file (config/app.json, section qd)` |
| `QdDatabaseConfigStore` | `{"kind": "database", "title": "Database", "detail": "PostgreSQL database qd, table QdConfig", "persistent": true}` | `Database (PostgreSQL database qd, table QdConfig)` |
| `QdRedisConfigStore` | `{"kind": "redis", "title": "Redis", "detail": "cache:6379/0, prefix qd:config", "persistent": true}` | `Redis (cache:6379/0, prefix qd:config)` |

### Built-in providers

| Provider | Order | Sections and settings | Writable |
|---|---|---|---|
| `server` | 0 | `runtime`: platform, platformVersion, version, environment, pid, hostname, os, startedAt, uptime | no |
| `auth` (admin plugin) | 10 | `admin`: mode (`password`, `users`, `external`), username, defaultCredentials, jwtSecretConfigured, signInUrl | no |
| `host` | 20 | `options`: basePath, cliRoutes, enableShell, shellAuth, trustProxy, maxTableRows, externalAuthentication, protected; `environment`: the allowed environment variables, secrets masked | no |
| `cors` | 30 | `cors`: mode (read-only), allowedOrigins | allowedOrigins: CORS (in `origins` mode), WebSocket upgrades, the MCP endpoint and the users plugin's CSRF check follow it at once |
| `mcp` | 40 | `mcp`: enabled, path (read-only), tools, exclude, instructions, readOnly | when MCP is on |
| `filesystem` | 50 | `filesystem`: storage, allowedPaths (read-only), maxUploadBytes | maxUploadBytes |
| `jobs` (jobs plugin) | 60 | `history`: maxAge, maxRunsPerJob, failedMaxAge, failedMaxRunsPerJob, pruneInterval (read-only) | the retention defaults (the next prune applies them) |
| `users` (users plugin) | 70 | `sessions`: sessionTimeout, maxSessionLifetime; `security`: maxLoginAttempts, lockout, minPasswordLength; `access`: protectServer, signIn, allowNonExpiringTokens, apiTokensWithExternalAuth, usersReadOnly, groupsReadOnly (read-only) | sessions and security |
| `portal` (portal plugin) | 80 | `branding`: name, logoUrl, themeMode, footerLinks; `site`: path, siteFound, sections (read-only) | the branding (the next `/portal.json` shows it) |
| `logs` (admin plugin) | 80 | `buffer`: capacity (100-100000), minLevel | yes |
| `custom` | 1000 | `custom`: free keys (the admin plugin's former `custom` section) | yes |

CORS modes: `origins` (the allowed origins, also when `cors=True` with origins), `permissive` (`cors=True` without
origins), `custom` (`cors_origins` given: fixed) and `disabled` (`cors=False`).

The `host` provider lists only an allowlist of environment variables: `QD_*`, `PYTHON_ENV`, `ENVIRONMENT`, `PORT`,
`HOST`, `TZ` and `LANG` (`DEFAULT_ENVIRONMENT_ALLOW`). Add names with
`QdServerConfigOptions(environment=QdHostEnvironmentOptions(allow=["APP_*", "REGION"]))`, or replace the list with
`include` (`include=["*"]` shows every variable; `exclude` applies after it). A variable that is shown is a secret
(value never returned, `isSet` only) when its name contains SECRET, PASS, PWD_, TOKEN, KEY, SESSION, CREDENTIAL,
AUTH, PRIVATE, CONN, DSN, COOKIE, SALT, SIGNATURE or CERT, in any case, when it matches a `secrets` pattern, or when
its value is a URL with credentials (`scheme://user:password@host`). The filesystem roots stay read-only on purpose:
widening what the server may read is a deployment decision. `QdServerConfigOptions(command=False)` leaves the
`config` command out.

Each provider says where its settings come from (`storage`: `{kind, description, sources}`; a provider sets it with
its optional `storage` attribute, a `QdConfigProviderStorage`):

| `kind` | Providers | Meaning |
|---|---|---|
| `store` | `cors`, `mcp`, `filesystem`, `jobs`, `users`, `logs`, `portal`, `custom` (every `QdStoredConfigProvider`) | changes are saved to its config store (the provider's `store`) |
| `runtime` | `server` | read from the running server process |
| `options` | `host` (sources `Server options`, `Environment variables`), `auth` | the options the server or plugin was created with |
| `environment`, `configuration` | (the .NET server's `host` lists its IConfiguration sources) | environment variables; the host's configuration |
| `custom` | a provider without `storage` | `Saved by the provider` (a writer) or `Read by the provider` |

### API

Served by the admin plugin (`/api/v1/qd/config`, behind the Console's sign-in; on a server protected by the users
plugin the route also needs `config:read` for GET and `config:write` for PATCH). It replaces the former
`GET/PUT /api/v1/qd/config`.

| Method | Path | Answer |
|---|---|---|
| GET | `/api/v1/qd/config` | `{"defaultStore": {...}, "providers": [provider, ...]}`: the store providers use unless they have their own, and the providers the caller may see, by `order` then id, each stored one with its `store` |
| GET | `/api/v1/qd/config/{provider}` | one provider (with its `store`) |
| PATCH | `/api/v1/qd/config/{provider}/{section}` | body `{"changes": {"key": value}, "version": "3"}` (`version` optional) |

```json
{
  "id": "cors", "title": "CORS", "description": "...", "order": 30, "writable": true,
  "storage": {"kind": "store", "description": "Changes are saved to its config store", "sources": []},
  "store": {"kind": "database", "title": "Database", "detail": "PostgreSQL database qd, table QdConfig", "persistent": true},
  "sections": [{
    "id": "cors", "title": "CORS", "description": "", "mutable": true, "version": "2", "allowCustomKeys": false,
    "entries": [{
      "key": "allowedOrigins", "label": "Allowed origins", "description": "Exact origins ...",
      "type": "string[]", "value": ["https://app.example"], "default": [], "source": "database",
      "mutable": true, "requiresRestart": false, "sensitive": false, "editor": "origins"
    }]
  }]
}
```

Every entry has all of `key`, `label`, `description`, `type`, `value`, `default`, `source`, `mutable`,
`requiresRestart` and `sensitive`; `validation` and `editor` when set; `isSet` for sensitive entries, whose `value`
and `default` are always `null`. A section's `version` is `null` when it is read-only. A provider's `writable` is true
when it implements the writer and the caller holds `config:write`; its `storage` says where its settings come from
(`sources` always present, `[]` when none). A provider that saves to a store (`storage.kind` `store`) has its
`store` (`{kind, title, detail, persistent}`), in the list and in `GET /config/{provider}`; other providers have none.
`defaultStore` is in the list only:

```json
{"defaultStore": {"kind": "file", "title": "JSON file", "detail": "config/app.json, section qd", "persistent": true}, "providers": [...]}
```

| PATCH answer | Body |
|---|---|
| 200 | `{"provider": "cors", "section": {...}, "applied": ["allowedOrigins"], "requiresRestart": false, "version": "3"}` |
| 400 | `{"error": "validation failed", "errors": {"allowedOrigins": "'x' is not an origin (...)"}}`; also `changes must be a non-empty object`, `version must be a string`, `config provider server is read-only`, `config section users.access is read-only` |
| 403 | `{"error": "forbidden: missing permission config:write"}` (or the provider's `required_permission`) |
| 404 | `{"error": "unknown config provider: x"}`, `{"error": "unknown config section: cors.x"}` |
| 409 | `{"error": "version conflict", "version": "4"}` |

### Permissions, audit, events, MCP, terminal

- **Permissions** (core's catalog, group `Config`): `config:read` to see the providers (secrets stay hidden),
  `config:write` to change them, plus a provider's own `required_permission` for both.
- **Audit**: every change writes `config.update` to the server's audit log (the audit plugin, mounted by the users
  plugin), or to `builder.set_config_audit_store(store)`: `username`/`actor` the caller (`anonymous` without one),
  `target` `config:<provider>.<section>`, `details` `<provider>.<section>: key1, key2`, `properties`
  `{provider, section, version, store, via, changes: [{key, old, new}]}` with secrets as `***` (`null` when unset);
  `store` is the kind of store written (`file`, `database`, `redis`, ...), never its detail, and absent for a provider
  that saves itself.
- **Event**: `config:changed` `{provider, section, keys, version, requiresRestart, store, user, origin}` (`store`: the kind
  written; `origin`: the id of the copy that saved), audience `config:read`, never values.  **Settings reach every copy**: on a `config:changed` from another
  copy, the core's stored providers and the Console plugins' settings (admin plugin) read the named section again from the store and run its `apply` as a
  local save does; a copy ignores its own event.  A section that cannot be read or applied keeps its old value, logs a warning and fails the health entry
  `config:reload` until a later reload of it works.  The subscription is a system one titled "Reloads changed settings" (source `core`, and the admin
  plugin's for `console-plugins`) in `GET /events/subscribers`.  **A reload never puts an older value over a newer one**: reloads and saves of one section run
  one at a time, and a snapshot is applied when its version differs from the one the copy holds (a store that lost a section counts again from 1, and the copies follow it).  **Settings catch up**: a failed reload is tried again after
  5 s, 10 s, 20 s ... at most 5 minutes, until it works, and every 5 minutes each copy compares the versions of its sections with the store (one query for all
  sections when the store has `versions(sections)`: the database, Redis, memory and JSON file stores do; a store without it makes the copy read every section) and
  reloads the ones that are behind, so a lost `config:changed` is repaired; `config:reload` fails while a section is behind.  `QdServerConfigOptions(catch_up={...})`
  (`retry_base_ms`, `retry_max_ms`, `check_interval_ms`) is for tests.
- **MCP** (when `mcp` is on): `config_list` (the default store, providers with their `storage` and `store`, and section summaries) and `config_get` (`provider`, `section?`, `key?`), read-only, need
  `config:read`; `config_set` (`provider`, `section`, `changes`, `version?`) needs `config:write` and is not
  read-only, so the MCP client's `QD_READ_ONLY` and the endpoint's own `QdMcpOptions(read_only=True)` hide and
  refuse it. Errors come back as `isError` with `{error, errors?, version?}`. The `config` command is not also served
  as command tools.
- **Terminal**: `config list`, `config get <provider>[.<section>[.<key>]]`,
  `config set <provider>.<section>.<key> <value> [--expected-version v]` (lists as `a,b` or a JSON array) and
  `config reset <provider>.<section>.<key>`; `config:read`, set and reset `config:write`. Secrets are accepted, never
  printed. `config list` starts with the default store, then the providers (each stored one with its store) and their
  sections, and shows read-only providers' sources:

```text
Default store: JSON file (config/app.json, section qd), kept across restarts
server  Server  (read-only)
host  Host  (read-only; from Server options, Environment variables)
cors  CORS  · JSON file (config/app.json, section qd)
  cors               2 setting(s)  version 1
jobs  Jobs  · Redis (cache:6379/0, prefix qd:config)
  history            5 setting(s)  version 3
custom  Custom  · Database (PostgreSQL database qd, table QdConfig)
  custom             0 setting(s)  version 0
```

## Restart

Some changes take effect only after a restart: a setting with `requires_restart`, a plugin installed later. The
server keeps the list of them and can restart itself, from the Console, `admin restart --yes` (admin plugin) or the
API. Same contract and JSON as the Node and .NET servers.

```python
from qodalis_server import QdServerOptions, QdServerRestartOptions, create_qd_server

server = create_qd_server(QdServerOptions(
    # "auto" (default): "exit" under a detected supervisor, else not supported
    # "exit": exit with exit_code (default 75) for Docker (restart policy), systemd (Restart=always), PM2 or Kubernetes
    # "self": run the same command again in this process (sys.executable, same arguments, environment, working directory)
    # "handler": your function (sync or async), after the graceful shutdown
    restart=QdServerRestartOptions(mode="self"),
))
server.restart.mark_required("plugin:tickets", "tickets", "Tickets plugin installed")
server.restart.clear_required("plugin:tickets")
server.restart.on_shutdown("pool", pool.close)  # your own clean-up, in registration order (sync or async)
```

- **Pending list**: `mark_required(id, source, description)` (once per id), `clear_required(id)`; empty after every
  start. The config service marks a changed entry with `requires_restart` as `config:<provider>.<section>.<key>`
  (source `config`, `CORS: Mode changed`) and clears it when the value is set back to what it was at start.
- **Supervisor detection** (`auto`): PM2 (`pm_id`), systemd (`INVOCATION_ID`), Kubernetes (`KUBERNETES_SERVICE_HOST`,
  `kubepods` in `/proc/1/cgroup`), Docker (`/.dockerenv`, `docker` in `/proc/1/cgroup`). Without one, restarting is
  not supported until `restart.mode` is set.
- **Graceful shutdown under uvicorn**: the uvicorn server running the app (found through its signal handler, or
  `server.restart.attach_server(uvicorn_server)` when it runs outside the main thread) is asked to exit: it stops
  accepting connections, closes the WebSockets with **1012** (service restart) and waits for in-flight requests (its
  `timeout_graceful_shutdown`, set to `drain_timeout`, 10 s, when unset). Then the app's lifespan shutdown closes
  what is left (events, logs and shell sockets with 1012) and runs the hooks: mounted job schedulers' `stop()`,
  mounted plugins' `dispose()`, `on_shutdown` functions. Then the mode's action: `exit` ends the process with the exit
  code (logs and output flushed first); `self` replaces it with the same command (`sys.executable` with
  `sys.orig_argv`, so `python -m ...` and interpreter options keep working, same environment and working directory,
  same pid and output: under `nohup ... >> server.log` it keeps writing there).
- **Without uvicorn** (another ASGI server, tests): the service waits for the in-flight requests itself (up to
  `drain_timeout`), closes the sockets with 1012, runs the hooks and the action.
- The action runs at the end of the server's own lifespan: clean-up a host does after it (its own lifespan wrapper)
  belongs in `on_shutdown` so it also runs before a restart.
- **Sign-in**: on a server without an auth provider protecting it, restarting is refused (403) unless
  `allow_anonymous=True` or the server's `allow_anonymous_admin=True`.
- **Tests**: `QdServerRestartOptions(runtime={...})` replaces what the process does (`exit`, `exec`, `env`, `exists`,
  `read_file`, `executable`, `argv`, `cwd`, `find_server`), so a test never exits or execs.

| Route | Permission | Does |
|---|---|---|
| `GET /api/v1/qd/server/restart` | `admin:access` | The status below |
| `POST /api/v1/qd/server/restart` `{ reason? }` | `server:restart` | 202 `{ restarting: true, pending: [ids] }`, then the restart; 409 `{ error: 'restart not supported: no supervisor detected; set restart.mode' }` or `restart already in progress`; 403 without sign-in |

```json
{
  "supported": true,
  "mode": "self",
  "supervisor": null,
  "startedAt": "2026-11-25T10:00:00.000Z",
  "pending": [
    { "id": "config:cors.cors.mode", "source": "config", "description": "CORS: Mode changed", "since": "2026-11-25T10:04:05.000Z" }
  ]
}
```

`mode` is the mode in effect (`auto` shows `exit`), null when not supported, with `reason`
(`no supervisor detected; set restart.mode`). `startedAt` changes once the server is back: poll it (or
`GET /api/qd/versions`) to know when.

- **Permission** `server:restart` (core catalog, group `Server`).
- **Audit** `server.restart`: `target` `server`, `details` the reason, `properties` `{ reason, by, pending, mode, supervisor, via }`.
- **Events** (audience `admin:access`): `server:restart-required` `{ pending }` whenever the list changes,
  `server:restarting` `{ reason, by, pending, mode }` before the shutdown.

## Notifications

The server's system notifications (the Qodalis Console's bell and Notifications page): a source publishes with a
key naming the condition, so publishing it again updates the notification, and resolves it once the condition ended.

```python
result.notifications.notify({
    "key": "billing:quota", "kind": "billing", "severity": "warning",  # info, warning or error
    "title": "Quota at 90%", "message": "Raise the plan before the 1st.",
    "link": "/config", "requiredPermission": "admin:access",  # optional, as is "data" (8 KB of JSON)
})
result.notifications.resolve("billing:quota")
```

Plugins publish through `context.notifications` (their entry) or `builder.notifications`. A notification whose
content changed is unread again for everyone. Kept in `<data_dir>/notifications.json` with each user's read and
dismissed state, at most 200 for each recipient (`audienceUsers`) and 500 addressed to everyone, 30 days after their last
change, written 250 ms after a change and when the server shuts down (call `notifications.flush()` to write at once)
(`QdServerOptions(notifications={"file": False | path, "max_items": 500, "max_items_per_user": 200, "max_age_days": 30})`). A user sees those
whose `requiredPermission` they hold; on a server without sign-in everyone sees everything with one shared read state.

| Route | Answer |
|---|---|
| `GET /api/v1/qd/notifications?unread=true&severity=warning&limit=50` | `{ items, unreadCount }`, newest first (`unreadCount` ignores the filters) |
| `POST /api/v1/qd/notifications/{id}/read` | `{ item, unreadCount }`; 404 for an unknown or hidden one |
| `POST /api/v1/qd/notifications/read-all` | `{ marked, unreadCount }` |
| `DELETE /api/v1/qd/notifications/{id}` | Dismisses it for the caller: `{ dismissed: true, unreadCount }` |
| `DELETE /api/v1/qd/notifications/{id}?scope=all` | Clears it for everyone (`notifications:manage`): `{ cleared: true, unreadCount }` |

Every change is published as `notification:changed` (`action`: `created`, `updated`, `resolved`, `cleared`, `read`,
`read-all`, `dismissed`; `id`, `key`, `item`), each events socket receiving its own `unreadCount` and `item.read`. The
terminal has `notifications [list [--unread] [--severity s] | read <id>|--all | clear <id> [--all]]`, MCP the
`notifications_list` tool. The server's own sources: `server.restart-required` (changes wait for a restart),
`security.anonymous-admin` (`allow_anonymous_admin` is on), `plugin.failed:<name>` and
`plugin.needs-configuration:<name>` (resolved at the next start that loads the plugin); the admin plugin adds the
available updates (`update:*`, permission `updates:read`).

## Use with your app's sign-in

When your application already signs users in (cookies, JWT, an identity provider), the users plugin can take its users from your app instead of its own logins. The browser terminal, the MCP endpoint and the Qodalis Console then all use your session.

```python
from contextlib import asynccontextmanager

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_admin import AdminBuildDeps, QdAdminBuilder
from qodalis_server_users import QdUsersBuilder, ExternalAuthResult, User

# Your app's origin: the browser terminal and the Console call the API and open sockets from it
result = create_qd_server(QdServerOptions(allowed_origins=["https://app.example.com"]))
app = result.app

# Your sign-in (optional): outer middleware run before the users plugin's protection
app.add_middleware(HostSessionMiddleware)


# Runs on every CLI request and ticket request, and again on open sockets (see below)
async def host_auth(request):
    account = await accounts.from_request(request)   # read your session cookie / bearer token
    if account is None:
        return None
    return ExternalAuthResult(
        user=User(id=account.id, name=account.email, email=account.email, disabled=account.disabled),
        permissions=account.qd_permissions,   # e.g. ["commands:execute", "logs:read"]
        is_admin=account.is_admin,
    )


users_plugin = (
    QdUsersBuilder()
    .set_auth_adapter(host_auth)
    # Your app owns accounts and roles: the CLI's user and group endpoints answer 501
    .set_read_only_users()
    .set_read_only_groups()
    .build()
)
result.mount_plugin(users_plugin)   # protects every CLI route and socket (innermost middleware)

admin_plugin = (
    QdAdminBuilder()
    .set_users_plugin(users_plugin)
    .set_sign_in_url("https://app.example.com/sign-in")
    .build(AdminBuildDeps(registry=result.registry, event_socket_manager=result.event_socket_manager,
                          builder=result.builder))
)
result.mount_plugin(admin_plugin)

original_lifespan = app.router.lifespan_context


@asynccontextmanager
async def lifespan(app):
    await users_plugin.startup()   # seeding, session sweep and the socket re-checks
    try:
        async with original_lifespan(app) as state:
            yield state
    finally:
        await users_plugin.shutdown()


app.router.lifespan_context = lifespan
```

The order matters: `mount_plugin(users_plugin)` installs the users protection as the **innermost** middleware, and `app.add_middleware(...)` adds yours outside it (with CORS and the WebSocket origin check), so your sign-in middleware runs first and the adapter sees what it set on the request. Mount the plugins before the app starts, and call `startup()`/`shutdown()` from the lifespan: without `startup()` open sockets are not re-checked.

- **The adapter** (`set_auth_adapter`) returns an `ExternalAuthResult` for a request, or `None` when it is not signed in. It can be `async`, so it can load the account, its roles and its disabled state from your database. A user returned with `disabled=True` is refused (401 `account disabled`).
- **Re-checks run on a copy of the request:** open sockets are re-checked by running the adapter again on a snapshot of the request that opened them (the ticket request): its headers, cookies, path and client, but none of the state your middleware set. Authenticate from the headers or cookies inside the adapter (verify the cookie or JWT there) rather than only reading `request.state`/`request.user`, or every re-check ends the socket.
- **Permissions:** a command's `required_permissions` are checked against the user's permissions: those in `ExternalAuthResult.permissions`, those of the groups the user is in (`User.groups`, from the group store; unknown names grant nothing), and every permission when `is_admin` is set. Running commands needs `commands:execute`, the logs stream needs `logs:read`.
- **CSRF:** with cookie sessions, state-changing requests without a bearer token must come from one of the `allowed_origins` (or the server's own origin).
- **WebSockets:** the browser cannot send headers on a WebSocket, so clients first get a single-use ticket (`POST /api/v1/qd/sessions/ws-ticket` with your session) and connect with `?ticket=`; the web CLI does this by itself. Open sockets are checked again through the adapter every `QdShellOptions.session_check_interval` (30 s by default, at most 60 s) and closed with `4401` when the user is gone, disabled, or lost the socket's permission.
- **Read-only stores:** with `set_read_only_users()` / `set_read_only_groups()` the CLI's create, update and delete endpoints answer `501` instead of writing; the session response carries `usersReadOnly` / `groupsReadOnly` so clients can hide those commands.
- **Qodalis Console:** with an external adapter the users plugin sets `QdServerOptions.external_authentication` and the Console signs in through your app: `GET /api/v1/qd/auth/mode` answers `external` with the `set_sign_in_url` value, its own username/password form is off, and your app opens it as `/qd/admin/#token=<your bearer token>` (a URL fragment, never sent to servers or logs). See [plugins/admin/README.md](plugins/admin/README.md#sign-in-with-the-host-apps-session).

Details: [plugins/users/README.md](plugins/users/README.md#external-auth-adapter).

### The caller in your own code (`get_qd_caller`)

Code that a CLI request runs (a processor and the services it calls) reads the authenticated caller with
`get_qd_caller()`: a `QdCaller(user_id, user_name, permissions, session_id, token_id)`, the identity your
sign-in adapter or the users plugin established, whether it came from a session, an API token (`token_id` set,
e.g. a terminal linked with `server add`) or your adapter. It is `None` outside an authenticated CLI request (an
unprotected server, a background job). A command's `required_permissions` are checked against the caller's
permissions before it runs.

```python
from qodalis_server import get_qd_caller

class MyCommand(CliCommandProcessor):
    async def handle_async(self, command, cancellation_event=None) -> str:
        caller = get_qd_caller()
        return f"hello {caller.user_name}" if caller else "not signed in"
```

### Token permissions and host tokens

The server keeps a catalog of the permissions an API token can be given: core's 11 (`commands:execute`, `files:read`, ...), the users plugin's 12 and your own. The Qodalis Console and the web CLI build their token pickers from it (`GET /api/v1/qd/permissions`). Declare your routes' permissions in `configure`:

```python
from qodalis_server import QdPermission, QdServerOptions, create_qd_server

result = create_qd_server(QdServerOptions(configure=lambda b: b.add_permissions([
    QdPermission(name="rates:read", description="Official exchange rates", group="Rates"),
    QdPermission(name="banks:read", description="Banks and their buy and sell rates", group="Rates"),
])))
```

Entries are `area:action` in lower case. A malformed entry or a name that is already registered fails startup (`invalid permission entry: <name>`, `permission already registered: <name>`). `/permissions` lists every `cli` entry first (core, then plugins), then your `host` entries.

Your users can then hold **host tokens**: API tokens with the audience `host`, which you create with `users_plugin.api_tokens.create(user_id, ApiTokenCreateOptions(name=..., audience="host", permissions=["rates:read"]))` and which carry only `host` permissions. They are accepted only by `users_plugin.require_auth` / `require_permission(...)` on your routes, and refused with `403 forbidden: host tokens cannot use CLI routes` on every CLI route and socket, whether or not the server is protected:

```python
@app.get("/api/rates", dependencies=[Depends(users_plugin.require_permission("rates:read"))])
async def rates(): ...
```

On a route without a guard, `qodalis_server.security.get_auth_context(request).is_host_token` tells the two kinds of token apart. Details, the manager's rules and errors: [plugins/users/README.md](plugins/users/README.md#host-tokens).

## Installs and Config Changes Need Sign-in

On a server no auth provider protects (no users plugin), commands run without a caller. Such an anonymous caller is
refused what installs code or changes the server's configuration, through `POST /api/v1/qd/execute`, the shell and
the MCP endpoint alike:

| Permission | Commands and tools |
|---|---|
| `plugins:install` | `admin plugins install\|update\|remove` (and `admin updates`) |
| `console:install` | `admin console install\|update\|remove` |
| `config:write` | `config set\|reset`, the `config_set` MCP tool |
| `server:restart` | `admin restart`, `POST /api/v1/qd/server/restart` |

The answer is `sign-in required: protect the server (users plugin) or set allow_anonymous_admin=True (<permission>)`
(403). Reads stay open (`config list|get`, `config_list`, `config_get`, `admin plugins search|info|installed|show`,
`admin console search|info|config`, `admin updates`), secrets stay masked. A server nobody else can reach (local development) may opt in with
`QdServerOptions(allow_anonymous_admin=True)`; it logs a startup WARNING. `restart.allow_anonymous` still allows
restarting alone. The admin plugin's own routes are not affected: its Console signs in.

## Remote Shell Security

The PTY shell (`/ws/v1/qd/shell`, `/ws/qd/shell`) gives OS-level access. It is **off** unless `enable_shell=True`, and once enabled every connection must pass exactly one access mode (reported as `shellAuth` by `/capabilities`):

| Mode (`shellAuth`) | When | Client must |
|---|---|---|
| `users` | the users plugin is mounted | connect with a WebSocket ticket (`?ticket=`) of a session holding `shell:execute` |
| `token` | no users plugin, `shell=QdShellOptions(token="...")` | send `Authorization: Bearer <token>` (header, or the `_header_Authorization` query parameter browser clients use), or connect with `?ticket=` from `POST /api/v1/qd/sessions/ws-ticket` (bearer = the token; 30 seconds, single use) |
| `custom` | no users plugin, `shell=QdShellOptions(authorize=fn)` | pass `fn(websocket) -> bool \| Awaitable[bool]` (exceptions deny) |
| `anonymous` | only with `shell=QdShellOptions(allow_anonymous=True)` | nothing — logs a startup WARNING; never expose such a server |
| `locked` | enabled, none of the above | — every connection is closed with 4401 and an ERROR is logged at startup |

Precedence: users plugin, then `token`, then `authorize`, then `allow_anonymous`. Every *configured* check must pass: with the users plugin a configured `token` / `authorize` is required as well, and `token` + `authorize` together both apply. `allow_anonymous` is ignored as soon as another mode is configured.

**With the users plugin** (recommended) nothing else is needed:

```python
result = create_qd_server(QdServerOptions(enable_shell=True, allowed_origins=[...]))
result.mount_plugin(QdUsersBuilder().build())  # shell needs a ticket + shell:execute
```

An open shell belongs to the session that opened it: logout, session expiry, an admin revoke (kick), the user being disabled or deleted, or losing `shell:execute` closes it with 4401 `session ended` and kills its process tree (checked once right after the shell is registered — so a logout racing the connection is not missed — then immediately on every session/user/group change and every `session_check_interval`, default 30 s, at most 60 s). Opens and closes are audited as `shell_opened` / `shell_closed` with `userId`, `actorId` and `metadata: { mode: "interactive"|"command", sessionId, durationMs, exitCode, reason }` — never the command text or stdin. `reason` is one of `exited`, `closed` (by the client), `session ended`, `permission removed`, `shell timed out`, `server shutdown`, `error`; `exitCode` is only present for `exited`. Re-checks never extend the session, but stdin since the last check touches it (at most once per 30 s) so an active shell user is not logged out for inactivity.

**Without the users plugin**, use a shared token (keep it out of source control):

```python
from qodalis_server import QdServerOptions, QdShellOptions, create_qd_server

result = create_qd_server(QdServerOptions(
    enable_shell=True,
    shell=QdShellOptions(token=os.environ["QD_SHELL_TOKEN"]),
))
```

Browsers cannot set WebSocket headers, so the server also accepts the token as the `_header_Authorization` query parameter for the shell.

From server 3.5.0 a `token`-mode server answers `POST /api/v1/qd/sessions/ws-ticket` (bearer = the shell token) with a single-use ticket that lives 30 seconds (`{"ticket": "...", "expiresIn": 30}`); the web terminal 3.0 and later asks for it by itself when the token is in the server entry's `headers` and opens the socket with `?ticket=`, so the token is never in a URL. An older server (3.0 to 3.4) still needs the users plugin or an `ICliServerAuthTokenProvider` whose `getWebSocketParams` returns `{ _header_Authorization: 'Bearer <token>' }` (the token is then in the URL: serve over TLS).

Or plug in your own check:

```python
async def authorize(websocket) -> bool:
    return websocket.client.host == "127.0.0.1" and await my_sso.verify(websocket.cookies.get("sid"))

QdServerOptions(enable_shell=True, shell=QdShellOptions(authorize=authorize))
```

Outside users mode each open/close is logged at INFO with the remote address and mode (no command text).

`QdShellOptions` (times in seconds, `None` disables a timeout):

| Option | Default | Description |
|---|---|---|
| `token` | `None` | Shared secret for `token` mode (SHA-256 + constant-time compare, never logged) |
| `authorize` | `None` | `callable(websocket) -> bool \| Awaitable[bool]` for `custom` mode |
| `allow_anonymous` | `False` | Open shell without authentication (`anonymous` mode) |
| `max_sessions_per_user` | `3` | Concurrent shells per user (users mode) or per remote address |
| `max_sessions` | `20` | Concurrent shells in total |
| `idle_timeout` | `900` | Close after this long without stdin |
| `max_duration` | `None` | Close after this long regardless of activity |
| `cwd` | `None` | Shell working directory (default: the server's) |
| `shell` | `None` | Shell executable (default: `$SHELL`, then bash, then sh) |
| `env_allow` | `[]` | Extra server environment variables copied into the shell |
| `env_set` | `{}` | Variables set in the shell environment |
| `session_check_interval` | `30` | Users mode: periodic session re-check (capped at 60) |
| `trust_proxy` | `False` | Trusted proxy hops for per-address limits and logs: `False`/`0` = socket peer (header ignored), `True` = 1, `n` = n hops; the client is the `X-Forwarded-For` entry at `len - n` (rightmost for one proxy, leftmost if fewer entries) |

The shell does **not** inherit the server environment: it gets only `PATH`, `HOME`, `USER`, `LANG`, `TERM`, `COLUMNS`, `LINES`, `SHELL`, plus `env_allow` names and `env_set` values, so server secrets (database passwords, API keys) do not leak into it.

Whenever a shell closes (client gone, timeout, session ended, shutdown, error) the server kills everything the shell started. Every shell gets a unique marker `QD_SHELL_ID=<random 128-bit hex>` in its environment, set after the `env_allow` / `env_set` filtering so it cannot be overridden, and inherited by every process the shell starts. The target set is collected **before** signalling: the shell's descendant tree, its process group, its session (Linux), and every process whose environment contains exactly that marker. On Linux all lookups use `/proc` (`/proc/<pid>/stat`, `/proc/<pid>/environ`), so no `ps` binary is needed (e.g. slim container images); on macOS `ps -A -o pid=,ppid=,pgid=` and `ps -A -E -ww -o pid=,command=` are used. Targets get HUP and TERM, then — after a short grace period and a second collection — KILL; the server's own process and group are never signalled. This covers `&` jobs in their own process groups, `nohup` children, and `setsid` / double-forked daemons already re-parented to init (PID 1). Limitations: a process escapes only by deliberately unsetting or changing `QD_SHELL_ID` before detaching, or by running as another user (its environment is unreadable); on macOS the environment of platform binaries (e.g. `/bin/sleep`) is hidden from `ps -E`, so re-parented platform binaries in a new session are not found there. If that matters, run the shell in a container or cgroup that is torn down with it.

Shell output is forwarded with backpressure: the next chunk is read from the PTY only after the previous one was sent, so a slow client makes the producing process block on the full PTY buffer instead of the server buffering its output in memory.

Refusals are sent after accepting the upgrade, so browsers can read the close code:

| Code | Reason | When |
|---|---|---|
| 4401 | `login required` / `session ended` / `shell access is not configured` | no ticket or no/non-Bearer token; session ended or `shell:execute` removed; no access mode configured |
| 4403 | `forbidden` | missing `shell:execute`, wrong token, `authorize` returned false or raised |
| 4404 | `shell disabled` | `enable_shell` is false |
| 4408 | `shell timed out` | idle timeout or max duration reached |
| 4429 | `too many shell sessions` | per-user/per-address or global limit reached |
| 1001 | `server shutdown` | the server is stopping |

A disallowed `Origin` (when `allowed_origins` is set) is closed with 4403 before any of the above.

## File Storage

Enable the file system API (`/api/qd/fs/*`) with a storage provider:

```python
from qodalis_server import InMemoryFileStorageProvider, OsFileStorageProvider, OsProviderOptions
from qodalis_server_filesystem_json import JsonFileStorageProvider, JsonFileProviderOptions
from qodalis_server_filesystem_sqlite import SqliteFileStorageProvider, SqliteProviderOptions
from qodalis_server_filesystem_s3 import S3FileStorageProvider, S3ProviderOptions

# pick one
builder.set_file_storage_provider(InMemoryFileStorageProvider())
builder.set_file_storage_provider(OsFileStorageProvider(OsProviderOptions(allowed_paths=["/srv/files"])))
builder.set_file_storage_provider(JsonFileStorageProvider(JsonFileProviderOptions(file_path="./data/files.json")))
builder.set_file_storage_provider(SqliteFileStorageProvider(SqliteProviderOptions(db_path="./data/files.db")))
builder.set_file_storage_provider(S3FileStorageProvider(S3ProviderOptions(bucket="my-cli-files", region="us-east-1")))
```

### Upload size limit

`POST /api/qd/fs/upload` accepts files up to `max_upload_bytes` (default 100 MiB = `104857600`). A larger upload is answered with `413` (`{"detail": "File exceeds the maximum upload size of <n> bytes"}`); the body is read in chunks and never buffered beyond the cap. Set it with `FileSystemOptions` (also when a custom storage provider is set):

```python
from qodalis_server import FileSystemOptions

builder.add_filesystem(FileSystemOptions(allowed_paths=["/srv/files"], max_upload_bytes=500 * 1024 * 1024))
```

### Custom Provider

Implement `IFileStorageProvider` to add your own backend:

```python
from qodalis_server_filesystem import IFileStorageProvider, FileEntry, FileStat

class MyProvider(IFileStorageProvider):
    @property
    def name(self) -> str:
        return "my-provider"

    async def list(self, path: str) -> list[FileEntry]: ...
    async def read_file(self, path: str) -> str: ...
    async def write_file(self, path: str, content: str | bytes) -> None: ...
    async def stat(self, path: str) -> FileStat: ...
    async def mkdir(self, path: str, recursive: bool = False) -> None: ...
    async def remove(self, path: str, recursive: bool = False) -> None: ...
    async def copy(self, src: str, dest: str) -> None: ...
    async def move(self, src: str, dest: str) -> None: ...
    async def exists(self, path: str) -> bool: ...
    async def get_download_stream(self, path: str) -> AsyncIterator[bytes]: ...
    async def upload_file(self, path: str, content: bytes) -> None: ...

builder.set_file_storage_provider(MyProvider())
```

## Data Explorer

Register data sources with `builder.add_data_explorer_provider(provider, options)`; the web terminal queries them through `/api/qd/data-explorer` (`sources`, `schema`, `execute`). Each source type is a separate plugin implementing `IDataExplorerProvider` (`execute_async`, optional `get_schema_async`); one provider class can be registered several times under different names.

Sources are **read-only by default**: set `read_only=False` on a source that must write. Per source you can also require permissions (`required_permissions`), limit the tables, collections or keys it shows (`allowed_objects`), mask or drop columns (`mask_columns`, `drop_columns`), limit queries per user (`rate_limit`) and gate exports (`export_permissions`). Every query is written to the audit log as `data_query` unless `audit=False`. See the [data explorer README](plugins/data-explorer/README.md#read-only-sources).

### SQL Provider

```python
from qodalis_server_data_explorer_sql import SqlDataExplorerProvider
from qodalis_server_abstractions import (
    DataExplorerProviderOptions,
    DataExplorerLanguage,
    DataExplorerOutputFormat,
    DataExplorerTemplate,
)

result = create_qd_server(
    QdServerOptions(
        configure=lambda builder: builder.add_data_explorer_provider(
            SqlDataExplorerProvider("app.db"),
            DataExplorerProviderOptions(
                name="app-database",
                description="Application database",
                language=DataExplorerLanguage.SQL,
                default_output_format=DataExplorerOutputFormat.TABLE,
                timeout=30000,
                max_rows=1000,
                templates=[
                    DataExplorerTemplate(
                        "list_tables",
                        "SELECT name FROM sqlite_master WHERE type='table'",
                        "List all tables",
                    ),
                ],
            ),
        ),
    )
)
```

### MongoDB Provider

```python
from qodalis_server_data_explorer_mongo import MongoDataExplorerProvider

builder.add_data_explorer_provider(
    MongoDataExplorerProvider("mongodb://localhost:27017", "myapp"),
    DataExplorerProviderOptions(
        name="mongo-primary",
        description="Primary MongoDB database",
        language=DataExplorerLanguage.JSON,
        default_output_format=DataExplorerOutputFormat.JSON,
        templates=[
            DataExplorerTemplate("show_collections", "show collections", "List all collections"),
            DataExplorerTemplate("find_users", "db.users.find({})", "Find all users"),
        ],
    ),
)
```

**Supported MongoDB operations:** `db.collection.find({...})`, `findOne`, `aggregate([...])`, `insertOne`, `insertMany`, `updateOne`, `updateMany`, `deleteOne`, `deleteMany`, `countDocuments`, `distinct`. Convenience commands: `show collections`, `show dbs`.

### Custom Provider

Implement `IDataExplorerProvider` to add your own data source:

```python
from qodalis_server_abstractions import (
    IDataExplorerProvider,
    DataExplorerExecutionContext,
    DataExplorerResult,
)

class MyProvider(IDataExplorerProvider):
    async def execute_async(
        self, context: DataExplorerExecutionContext
    ) -> DataExplorerResult:
        # context.query — the user's query string
        # context.parameters — key-value parameters
        # context.options — provider options (name, language, etc.)
        return DataExplorerResult(
            success=True,
            source=context.options.name,
            language=context.options.language,
            default_output_format=context.options.default_output_format,
            execution_time=0,
            columns=["id", "name"],       # None for document-oriented results
            rows=[[1, "Alice"], [2, "Bob"]],  # dicts when columns is None
            row_count=2,
            truncated=False,
            error=None,
        )

builder.add_data_explorer_provider(
    MyProvider(),
    DataExplorerProviderOptions(name="custom", description="My custom source"),
)
```

The same provider class can be registered multiple times with different configurations (e.g., two databases with different names).

## Plugins

Each plugin is a separate package under [`plugins/`](plugins) with its own README.

| Package | Import | Description |
|---|---|---|
| [`qodalis-server-plugin-users`](plugins/users/README.md) | `qodalis_server_users` | Sign-in, users, groups and permissions, sessions, API tokens; protects the whole server; mounts the audit plugin |
| [`qodalis-server-plugin-identity`](plugins/identity/README.md) | `qodalis_server_identity` | Sign in with external providers on top of the users plugin: sign-in, sign-up and linked accounts, a provider contract (each provider is its own plugin); the API (`/api/v1/qd/identity`) and terminal `identity`; links in memory |
| [`qodalis-server-plugin-identity-github`](plugins/identity-github/README.md) | `qodalis_server_identity_github` | "Continue with GitHub" for the identity plugin: OAuth with PKCE, optional organization allow-list |
| [`qodalis-server-plugin-secrets-hashicorp`](plugins/secrets-hashicorp/README.md) | `qodalis_server_secrets_hashicorp` | HashiCorp Vault (KV 2 or 1, token or AppRole) as an external backend of the secrets vault, attached to a folder by a mount |
| [`qodalis-server-plugin-secrets-aws`](plugins/secrets-aws/README.md) | `qodalis_server_secrets_aws` | AWS Secrets Manager as an external backend of the secrets vault (SigV4, no SDK) |
| [`qodalis-server-plugin-secrets-azure`](plugins/secrets-azure/README.md) | `qodalis_server_secrets_azure` | Azure Key Vault as an external backend of the secrets vault (client credentials) |
| [`qodalis-server-plugin-audit`](plugins/audit/README.md) | `qodalis_server_audit` | Audit log and its API (`/api/v1/qd/audit`), in memory or a store of your own |
| [`qodalis-server-plugin-admin`](plugins/admin/README.md) | `qodalis_server_admin` | Qodalis Console at `/qd/admin` and its API (status, configuration through the [config providers](#config-providers), logs) and the `admin` command |
| [`qodalis-server-plugin-jobs`](plugins/jobs/README.md) | `qodalis_server_jobs` | Scheduled background jobs with history and logs; per-job `max_concurrent_runs` and overlap policy (skip, queue, cancel), retries holding their slot ([Concurrency](plugins/jobs/README.md#concurrency)) |
| [`qodalis-server-plugin-events-database`](plugins/events-database/README.md) | `qodalis_server_events_database` | Events over the server's database: broadcast between copies, groups with retries and dead letters, and the outbox |
| [`qodalis-server-plugin-events-rabbitmq`](plugins/events-rabbitmq/README.md) | `qodalis_server_events_rabbitmq` | Events over RabbitMQ: signed CloudEvents, broadcast between copies, groups with retry queues and dead letters in the broker |
| [`qodalis-server-plugin-cache-redis`](plugins/cache-redis/README.md) | `qodalis_server_cache_redis` | The server's cache in Redis, shared by every copy, with a two-level mode (memory in front) |
| [`qodalis-server-plugin-logs-seq`](plugins/logs-seq/README.md) | `qodalis_server_logs_seq` | The server's logs shipped to [Seq](https://datalust.co/seq) (`logging` capture, batched, retried, redacted) and the Console's Logs page and `admin logs` reading their history from there (the plugin service `logs.store`): persistent, shared by several services |
| [`qodalis-server-plugin-config-redis`](plugins/config-redis/README.md) | `qodalis_server_config_redis` | `QdRedisConfigStore`: a [config provider](#config-providers)'s settings in Redis, one hash per section, versioned writes checked atomically |
| [`qodalis-server-plugin-databases`](plugins/databases/README.md) | `qodalis_server_databases` | The server's PostgreSQL, MySQL, SQL Server and SQLite databases: stats (size, connections, load, largest tables) and versioned schema migrations under a lock with history and runs; the API (`/api/v1/qd/databases`), terminal `databases`, MCP tools and the Console's Databases page |
| [`qodalis-server-plugin-content`](plugins/content/README.md) | `qodalis_server_content` | Articles and news links (slugs with redirects, scheduling, categories, tags, taxonomies, revisions), RSS/Atom feed importers as jobs, moderated comments and a public API with feeds and a sitemap; in memory or in a database of the databases plugin; the API (`/api/v1/qd/content`, public `/api/qd/content/public`), terminal `content`, MCP tools and the Console's Content page |
| [`qodalis-server-plugin-reports`](plugins/reports/README.md) | `qodalis_server_reports` | Reports: definitions with parameters, datasets (any data provider: the data explorer's sources, the visual query builder, code handlers) and blocks (stats, tables, charts, text), runs with stored history, CSV, JSON, HTML and SVG exports with signed download links, schedules on the jobs plugin delivered by hook or messaging, the API (`/api/v1/qd/reports`), terminal `reports` (read, create and edit), MCP tools and the Console's Reports page; in memory or in a database of the databases plugin |
| [`qodalis-server-plugin-reports-xlsx`](plugins/reports-xlsx/README.md) | `qodalis_server_reports_xlsx` | The `xlsx` export of reports (typed cells, a Summary sheet; openpyxl) |
| [`qodalis-server-plugin-reports-pdf`](plugins/reports-pdf/README.md) | `qodalis_server_reports_pdf` | The `pdf` and `png` exports of reports (the HTML export printed by headless Chromium; Playwright) |
| [`qodalis-server-plugin-flows`](plugins/flows/README.md) | `qodalis_server_flows` | Flows: automations of a trigger (manual, event, schedule, webhook) and steps (commands, HTTP calls, events, notifications, waits, branches, loops, subflows, tasks for people), kept as drafts and published versions, run durably with retries and history; HTTP API at `/api/v1/qd/flows` and the Console's Flows page. Steps: `set`, `if`, `switch`, `wait`, `command`, `http`, `publish_event`, `notify`, `end`, `fail`, `task`, `log`, `check`, `loop`, `wait_for_event`, `run_flow`, plus those other plugins share as `flows.steps:<pluginId>` (`messaging.send`, `jobs.trigger`, `users.notify`, `filesystem.read`/`write`, `databases.query`, `reports.generate`, `docker.container`) and the host's `add_step`; custom actions made without code |
| [`qodalis-server-plugin-tasks`](plugins/tasks/README.md) | `qodalis_server_tasks` | Tasks: projects with boards, workflow statuses, labels, members and roles, tasks with refs (`RB-42`), subtasks, comments and mentions, activity, watchers, and a My work list other plugins add kinds to; HTTP API at `/api/v1/qd/tasks`, the `todo` commands, `tasks_*` MCP tools, notifications and a daily reminders digest; permissions `tasks:use` and `tasks:admin`; needs the users and databases plugins |
| [`qodalis-server-plugin-messaging`](plugins/messaging/README.md) | `qodalis_server_messaging` | `IQdMessaging.send` for email, push and chat: queued, retried delivery with provider failover, idempotency keys, templates per type and language, a delivery log, suppression list, provider webhooks and unsubscribe links; built-in `console`, `capture` and `webhook` providers; the API (`/api/v1/qd/messaging`, anonymous `/api/qd/messaging`), terminal `messaging`, MCP tools and the Console's Messaging page. Providers: [`-smtp`](plugins/messaging-smtp/README.md), [`-resend`](plugins/messaging-resend/README.md), [`-fcm`](plugins/messaging-fcm/README.md), [`-telegram`](plugins/messaging-telegram/README.md) |
| [`qodalis-server-plugin-filesystem`](plugins/filesystem/README.md) | `qodalis_server_filesystem` | `IFileStorageProvider` with in-memory and OS providers (installed with the server) |
| [`...-filesystem-json`](plugins/filesystem-json/README.md), [`-sqlite`](plugins/filesystem-sqlite/README.md), [`-s3`](plugins/filesystem-s3/README.md) | `qodalis_server_filesystem_json`, `_sqlite`, `_s3` | Persistent file storage |
| [`qodalis-server-plugin-data-explorer`](plugins/data-explorer/README.md) | `qodalis_server_data_explorer` | Data explorer routes and executor |
| [`...-data-explorer-sql`](plugins/data-explorer-sql/README.md), [`-postgres`](plugins/data-explorer-postgres/README.md), [`-mysql`](plugins/data-explorer-mysql/README.md), [`-mssql`](plugins/data-explorer-mssql/README.md), [`-mongo`](plugins/data-explorer-mongo/README.md), [`-redis`](plugins/data-explorer-redis/README.md), [`-elasticsearch`](plugins/data-explorer-elasticsearch/README.md) | `qodalis_server_data_explorer_<name>` | Data explorer providers |
| [`qodalis-server-plugin-docker`](plugins/docker/README.md) | `qodalis_server_docker` | Docker containers, images, compose stacks, volumes and networks of one or more hosts through the Docker Engine API: the API (`/api/v1/qd/docker`), terminal `docker`, MCP tools, an interactive exec socket and the Console's Docker page; opt-in (needs an `endpoint`) |
| [`qodalis-server-plugin-weather`](plugins/weather/README.md) | `qodalis_server_weather` | Example module (`weather current`, `weather forecast`) |
| [`qodalis-server-plugin-public-api`](plugins/public-api/README.md) | `qodalis_server_public_api` | A public REST API of the host: routes guarded by `host` tokens with per-account quotas and `X-RateLimit-*` headers, usage per token, the public OpenAPI document and Swagger UI (`/qd/api`) |
| [`qodalis-server-plugin-docs`](plugins/docs/README.md) | `qodalis_server_docs` | Markdown guides from folders or code, with front matter and variables, served as JSON (`/qd/docs`) and read with `docs` |
| [`qodalis-server-plugin-portal`](plugins/portal/README.md) | `qodalis_server_portal` | The prebuilt portal site (guides and API reference) at one mount (`/qd/portal`), with `portal.json` |
| [AWS](plugins/aws/README.md) | `qodalis_server_aws` | `aws` commands for S3, EC2, Lambda, CloudWatch, SNS, SQS, IAM, DynamoDB, ECS (boto3) |

Router-based plugins are built with a builder and mounted on the server; run their `startup()` / `shutdown()` from the app lifespan:

```python
from qodalis_server_users import QdUsersBuilder

users_plugin = QdUsersBuilder().build()
result.mount_plugin(users_plugin)  # protects every route and socket of the server
# app lifespan: await users_plugin.startup() ... await users_plugin.shutdown()
```

The users plugin README shows the full lifespan wiring, server protection, permissions and [API tokens](plugins/users/README.md#api-tokens).

### Server plugins installed from code or the Console

Every official plugin but the admin plugin has an **entry point** (`qodalis_server.plugins` in its `pyproject.toml`,
`create_plugin(context)` in its `plugin` module) that reads all its options from its **settings**. The same entry
serves both ways of installing it, so the Console's Config page shows the same settings either way:

- **From the Console** (Plugins → Store, or `admin plugins install weather`): the admin plugin's server
  plugin store downloads the wheel, checks it and installs it into `<data dir>/server-plugins` (see the
  [admin README](plugins/admin/README.md#server-plugins-from-the-plugin-store)); it loads at the next start.
- **In code**: `builder.add_plugin(entry, options)`. The options are the defaults of the settings of the same keys
  (origin `code`); a saved setting overrides them (origin `setting`). Options that are not settings (a pool, a store,
  a function) reach the plugin as `context.options`.

```python
from qodalis_server_users import plugin as users
from qodalis_server_weather import plugin as weather

def configure(builder):
    builder.add_plugin(users, {"defaultAdminPassword": os.environ["ROOT_PASSWORD"], "auth_adapter": my_adapter})
    builder.add_plugin(weather, {"defaultLocation": "Paris"})

result = create_qd_server(QdServerOptions(data_dir="./qd-data", configure=configure))
```

The data directory (`QdServerOptions(data_dir=...)`; default: the `QD_DATA_DIR` environment variable, else
`./qd-data`, from the working directory) holds everything the server writes at runtime: `server-plugins/`, the admin
plugin's `console-plugins/`,
`plugin-data/<id>/` and `plugin-settings.json`, so it must be writable. In a container
that runs as a non-root user, point it at a volume. When the admin plugin store is on and a plugins folder cannot be
created or written, the server logs one startup WARNING naming it, and installing, updating or removing a plugin answers
500 with `{ "error": "cannot write the plugins folder <folder>: permission denied (EACCES). Set data_dir (or
QD_DATA_DIR) to a writable folder" }` (the `admin console|plugins install` commands print the same).

`QdServerOptions(data_dir="./qd-data", server_plugins=None | {"dir": ...} | False)`: `False` ignores the plugins
installed at runtime (those added in code still load). At startup (the app's lifespan, before it serves; or
`await result.server_plugins.ready()`), `<data dir>/server-plugins` is added to `sys.path` **after** the server's own
packages, then every plugin loads in its declared **order** (the entry module's `order`, `QD_PLUGIN_LOAD_ORDER`:
`AUTH` 10 for the users plugin, `CONFIG_STORE` 20 for config-redis, `CORE` 30 for databases and the data explorer,
`DEFAULT` 50, portal 60, `SOURCE` 70 for the data explorer sources, identity 72 and the identity providers 73; code plugins first on a tie). What an entry returns
is mounted (a plugin result with `prefix` and `router`) or added (a module). A plugin's declared dependencies
([below](#plugin-dependencies)) come first: a plugin required by another loads before it, and a plugin takes the lowest
order of the plugins that require it (its *effective order*, which the `CONFIG_STORE` threshold uses). Without
declarations the order is exactly the one above.

States (`result.server_plugins.states()`, `GET /api/v1/qd/plugins/installed` with `source`, `status`, `missing` and
`settings`, `installed.json` for the installed ones):

| Status | |
|---|---|
| `loaded` | Running |
| `needs-configuration` | Required settings have no value (`missing`): it registered nothing; save them (`config set weather.settings.defaultLocation Paris` or the Console), then restart |
| `needs-dependencies` | A plugin it requires is missing, incompatible or did not load (`dependencies`; [plugin dependencies](#plugin-dependencies)): it registered nothing |
| `failed` | It raised (`error`, kept in `installed.json` until it loads); startup goes on |
| `skipped` | The host has the same package (set up in code, or installed in the server's environment) |

Settings: a plugin registers them with `await context.settings(title=..., settings=[...])`, a `QdStoredConfigProvider`
(default id: the plugin's id, section `settings`). While the server keeps its settings in memory, the plugins' are kept
in `<data dir>/plugin-settings.json` (mode 0600) so they survive the restart they wait for; a store the host set wins.
A setting marked `required=True` (or `validation.required`) without a value makes the plugin need configuration:
`return context.needs_configuration(provider.missing_required())`. Config entries carry `origin`
(`code`, `setting` or `default`) besides `source` (the store kind).

A third-party plugin:

```toml
[project.entry-points."qodalis_server.plugins"]
kanban = "acme_kanban.plugin:create_plugin"
```

```python
# acme_kanban/plugin.py
from qodalis_server_abstractions import QdPluginEntryInfo
from qodalis_server_abstractions.config import QdConfigSettingDefinition

plugin = QdPluginEntryInfo(id="kanban", package="acme-kanban", title="Kanban", icon="🗂️")
order = 50

async def create_plugin(context):
    settings = await context.settings(title="Kanban", settings=[
        QdConfigSettingDefinition(key="boardUrl", type="url", required=True),
    ])
    if settings.missing_required():
        return context.needs_configuration(settings.missing_required())
    return KanbanModule(url=lambda: settings.value("settings", "boardUrl"))
```

The context also has `builder`, `config`, `logger`, `data_dir` (`<data dir>/plugin-data/<id>`), `server_data_dir`,
`event_bus`, `restart`, `source` (`marketplace` or `code`) and `services` (what plugins share: the `users` plugin,
`databases`, `public-api`, `data-explorer.policy`, the portal's sections). Python packages carry no `qodalis.config`
block: the plugin store derives a Python version's settings from the plugin's Node package.

### Plugin dependencies

A plugin declares the plugins (or capabilities) it needs; the server loads them first, and a plugin whose dependencies
are missing is not loaded instead of failing at runtime. The plugin store installer installs them with it and protects
the plugins that need them. The same contract on the Node and .NET servers (shared test vectors).

**Declaring.** Four fields on the entry module's `plugin` (`QdPluginEntryInfo`; in JSON and on the wire the same
names in camelCase: `requiresCapability`). The plugin store lists them per version (read from the plugin's Node
package) and the installer copies them into `installed.json`; a field on the entry wins over the record's:

```python
plugin = QdPluginEntryInfo(
    id="store", package="acme-store",
    requires={"contacts": ">=1.2", "users": "before:*"},  # hard: not loaded without them
    optional={"search": "*"},                             # loaded first when present and in range; never blocks
    requires_capability=["messaging.email"],              # hard: any loaded plugin that provides it
    provides=["store"],                                   # capabilities (its own id always)
)
```

- Keys are plugin store ids (`users`, `data-explorer-postgres`); capabilities match `^[a-z0-9][a-z0-9._-]{0,63}$`
  (`messaging.email`) and are, by convention, the name of the service the provider shares.
- `before:<range>` (or `{"range": "*", "order": "before"}`): the plugin extends the other one and loads **before** it
  (users-postgres gives users its stores). Presence and version are checked the same way.
- A package the host installed without an entry (`mount_plugin`, `add_module`) counts as a loaded plugin whose id is its
  distribution name without `qodalis-server-plugin-` (`qodalis-server-plugin-users` -> `users`).
- An invalid declaration (bad id or capability, a range that cannot be read, a plugin requiring itself) never raises:
  the dependency is `invalid` (and, when hard, the plugin `needs-dependencies`).

**Ranges.** `*` or empty (anything); comparators separated by spaces, all of which must hold: `>=1.2`, `>1.0`, `<2`,
`<=1.2.3`, `=1.2.3`, `^1.2` (`>=1.2.0 <2.0.0`; `^0.3` = `>=0.3.0 <0.4.0`), `~1.2` (`>=1.2.0 <1.3.0`), `1.2.3` (exact),
`1.2` (a prefix: `>=1.2.0 <1.3.0`). Alternatives with `||` (`^1.0.0-beta.30 || ^3.0.0`; an empty alternative is invalid); no `x`. A comparator without a prerelease tag compares the release only, so
`1.0.0b35` satisfies `>=1.0`; one with a tag uses semver precedence (`>=1.0.0-beta.36` refuses `1.0.0b35`). Versions
are normalized first (`1.0.0b35` is `1.0.0-beta.35`, `a` alpha, `rc` rc; a leading `v` and `+build` dropped); a version
that cannot be read satisfies only `*`. `satisfies_plugin_version_range(version, range)` in the abstractions (not PEP
440 specifiers: the same grammar on every server).

**Statuses.** A plugin with a hard dependency `missing`, `incompatible` (outside the range), `invalid` or in a `cycle`
is `needs-dependencies`: it registers nothing and startup goes on. So is a plugin whose dependency did not load at its
turn (failed, needs configuration, needs dependencies itself): `not-loaded`. `result.server_plugins.states()` and the
installed plugins (`GET /api/v1/qd/plugins/installed`, with `pluginId`) carry `requires`, `optional`,
`requiresCapability`, `provides`, `dependencies` (each `{ kind, id, range, order?, status, version?, providedBy?,
message? }`) and `dependents`; `installed.json` keeps `status: "needs-dependencies"` with `unmetDependencies`. The log
says `store needs dependencies: contacts (missing), messaging >=1.2 (found 1.1.0)`, and the notification
`plugin.needs-dependencies:<id>` ("Plugin store needs other plugins") is resolved once it loads.

**Services between plugins.** `context.services` stays; `context.provide(name, value)` shares a service remembering
its provider (a warning when another plugin replaces it), and `context.plugin(id)` describes a plugin or host package
of this start, `QdPluginInfo(id, status, version)` (`None` when none, or one that loads later): how a plugin checks an
optional dependency, `info = context.plugin("search"); if info and info.status == "loaded": ...`. Interfaces of shared
services belong in small `*-abstractions` packages versioned with their provider (a convention).

**Installing.** The admin plugin's server plugin store (`/api/v1/qd/server/marketplace`) reads the four fields from
the plugin store's version records (an older plugin store without them: no dependencies, as before):

- `GET /plan?action=install|update|remove&name=<id>&version=<v>`: what the change does: `install` and `update` (the
  plugins installed or updated with it: the newest version in range that this server can install), `satisfied`,
  `optional` (listed, never installed), `capabilities`, `conflicts` (`missing`, `incompatible`, `invalid`,
  `needs-setup`, `blocked`, `capability`, `breaks-dependent`) and `dependents`; `ok` is false with conflicts (install,
  update) or dependents (remove). A capability nobody present provides is never installed automatically: the
  conflict names the plugin store's providers.
- `POST /installed { name, version?, dependencies? }` installs what it requires first (dependencies before
  dependents, each wheel's integrity checked, marked `auto: true`), then the plugin; `installed` lists them in order.
  `dependencies: false` installs it alone (it shows `needs-dependencies`). A conflict: `409 { error, code:
  "dependency-conflict", plan }`; a failure stops there: `{ error, code: "dependency-failed", failed, installed }`.
- `PUT /installed/{name} { version?, force? }` installs what the new version requires; `409 { code:
  "breaks-dependents", plan }` when an installed plugin requires a range it leaves, unless `force`.
- `DELETE /installed/{name}?force=true`: `409 { code: "has-dependents", dependents }` while installed or loaded
  plugins require it (or a capability only it provides), unless `force`.
- `GET /api/v1/qd/plugins/dependencies`: the graph, `{ nodes: [{ id, package, version, status, source, provides }],
  edges: [{ from, to, kind, range, order?, capability?, status, version?, message? }] }`; a dependency nobody has is a
  node with `status: "missing"`.

**Commands.** `admin plugins deps [id]`: what a plugin requires (a status per line) and what requires it; without an
id, every plugin with dependencies and the problems. `admin plugins install <name> [--no-deps]` installs the plugins it
requires with it (`--dry-run` shows the plan); `admin plugins remove|update <name> [--force]` refuse while installed plugins need it.

**Official plugins.** The data explorer sources declare `data-explorer` optional (a source works without it; with it,
its rules apply), `public-api` declares `users` optional (code may pass `users` instead) and `portal` `docs` and
`public-api` optional (it needs one of them, or `sections` in code). The filesystem storages declare nothing: each
refuses to load when another storage (the `filesystem` plugin's included) is set. (users-postgres, which requires
`users` on Node, has no Python package.)

### Plugin commands

Every plugin README has a `Terminal commands` section. Commands served by this server (registered by `mount_plugin`
from a plugin's `module`, or by `add_module`; permissions enforced on a protected server, along the command chain):

| Plugin | Commands | Permission |
|---|---|---|
| [admin](plugins/admin/README.md#terminal-commands) | `admin status [--history]`, `admin plugins [list\|show\|enable\|disable <id>\|deps\|search\|info\|installed\|install\|update\|remove]` (plan with `--dry-run`; disable and remove ask first), `admin updates [check]`, `admin console [list\|search\|info\|config\|install\|update\|remove]` (remove asks first), `admin clients`, `admin logs [--level] [--search] [--service] [--since] [-n]`, `admin restart [--yes]` (asks first) | `admin:access`; `logs` also `logs:read`; `restart` also `server:restart`; plugin changes `plugins:install`, Console plugin changes `console:install`; `updates` `updates:read` or `plugins:install` |
| [databases](plugins/databases/README.md#terminal-commands) | `databases list\|stats\|migrations\|runs\|up\|down` | `databases:read`; `up`/`down` `databases:migrate` |
| [content](plugins/content/README.md#terminal-commands) | `content articles list\|show\|publish\|hide\|rm`, `content sources list\|fetch`, `content comments queue\|approve\|spam\|rm`, `content stats` | `content:read`; `publish` `content:publish`; `hide` `content:write`; `rm` `content:admin`; sources `content:sources`; comments `comments:moderate` |
| [reports](plugins/reports/README.md#terminal-and-mcp) | `reports list\|show\|run\|export\|runs\|schedules`, authoring `reports create\|edit\|set\|params\|datasets\|blocks\|import\|definition\|duplicate\|rm\|preview`, `reports schedules add\|rm\|enable\|disable\|run` | `reports:read`; `run`, `export` `reports:run`; authoring `reports:write`; schedules `reports:schedule` |
| [messaging](plugins/messaging/README.md#terminal-commands) | `messaging send\|log\|show\|retry`, `messaging providers list\|test`, `messaging templates list\|preview`, `messaging suppress list\|add\|rm` | `messaging:send` send; `messaging:read` log, show; `messaging:manage` retry, templates; `messaging:admin` providers, suppress |
| [docs](plugins/docs/README.md#terminal-commands) | `docs list [--group]`, `docs read <slug>` | none |
| [public-api](plugins/public-api/README.md#terminal-commands) | `api usage [--user <name\|id>] [--days N]` | none for your own; `tokens:read` for another account |
| [aws](plugins/aws/README.md#terminal-commands) | `aws configure\|status\|s3\|ec2\|lambda\|cloudwatch\|sns\|sqs\|iam\|ecs\|dynamodb ...` | `aws:read`; changes also `aws:write` |
| [docker](plugins/docker/README.md#terminal-commands) | `docker [hosts\|ps\|inspect\|logs\|stats\|start\|stop\|restart\|kill\|pause\|unpause\|rm\|exec\|images\|pull\|rmi\|stacks\|volumes\|networks\|system] ...` | `docker:read`; actions `docker:manage`; `exec` `docker:exec`; removals, prunes, volumes and networks `docker:admin` |
| [weather](plugins/weather/README.md#terminal-commands) | `weather [current\|forecast] [location]` | none |

Lists take `--json`. Plugins driven by web CLI plugins: jobs (`server jobs ...`, `@qodalis/cli-server-jobs`), users
and audit (`adduser`, `token`, `link approve`, `audit`, ..., `@qodalis/cli-users`), data explorer (`data-explorer`,
`@qodalis/cli-data-explorer`), filesystem (`scp`, `@qodalis/cli-scp`), live logs (`server logs`,
`@qodalis/cli-server-logs`). Commands a module declares can bring their permissions to the catalog:
`ICliModule.permissions` (`{"name", "description", "group"}` dicts, added by `add_module` with surface `cli`).

## Console Extensions

A plugin can add its own pages to the Qodalis Console. It serves an ES module (built with the Console's kit,
`@qodalis/console-kit`, `@qodalis/console-kit` once published, so it looks like the Console) and
registers it; the Console lists the page in its navigation for users holding `permission`, loads the module when the
page is opened and mounts it.
Contract: [the Console's `docs/extensions.md`](https://github.com/qodalis-solutions/qodalis-console/blob/develop/docs/extensions.md).

```python
from qodalis_server.models import QdConsoleExtension

result.builder.add_console_extension(QdConsoleExtension(
    id="billing",                          # /qd/admin/x/billing
    title="Billing",
    titles={"de": "Abrechnung"},
    icon="💳",
    group="data",                          # overview, operations, data, insights, access, system; account: the account menu
    permission="billing:read",
    entry="/billing/admin/extension.js",   # served by your plugin, same origin
    styles=("/billing/admin/extension.css",),
    widgets=("overview",),                 # optional: cards on the Console's Overview ("palette": palette entries)
    search="/?q=",                         # optional: the command palette's "Search Billing for ..."
))
# or from a plugin object: console_extensions = [...] (read by mount_plugin)
```

A page built in the Console's repo (`modules/<name>`, npm `@qodalis/console-module-<name>`, formerly
`@qodalis/console-module-<name>`) is embedded in the plugin that serves its API and served with
`qodalis_server_abstractions.console_modules`: `module_page_of(package_dir, directory, prefix, registration)`
finds the build (the package's `console/` copy) and returns a page (files served without caching at `prefix`, outside
the API, and the extension with hashed `entry` and `styles`); a plugin lists it in `console_pages` and `mount_plugin`
serves and registers it (`result.add_console_page(page)` for a page of your own). The Jobs, Audit, Users, Account, API
tokens, Filesystem, Data explorer and Databases pages are served this way, at `/qd/modules/<id>` (Databases at
`/qd/databases`; Account from the Users build). The group `account` lists a page in the Console's account menu (the
signed-in user's menu) instead of the sidebar.

The admin plugin lists them at `GET /api/v1/qd/console/extensions` (also at the old
`/api/v1/qd/console/extensions`, behind the Console's sign-in). Every page is listed whatever the caller's
permissions; the Console hides what the user may not see and the plugin's own API enforces access. Invalid entries
raise `ValueError` (`invalid Console extension: <reason>`, `Console extension already registered: <id>`).

## Docker

```bash
docker run -p 8048:8048 ghcr.io/qodalis-solutions/server-python
```

The image runs the demo server (all plugins, users plugin with `root` / `admin`). To build it from source: `docker compose up --build` (or `./docker-run.sh`).

## Versioning

Every package in this repository (`qodalis-server`, `qodalis-server-abstractions` and every `qodalis-server-plugin-*`) has the same version, and so do the .NET and Node servers' packages: `3.6.1` today (the same in PEP 440 and semver; the version line follows Qodalis CLI 3 and the Qodalis Console, and before 3.0.0 it was `1.0.0b59`, PEP 440 for `1.0.0-beta.59`). A release bumps all of them together, even packages that did not change, so one version number describes a whole server release. Install the same version of every `qodalis-server*` package you use.

## Development

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e packages/abstractions/ -e plugins/filesystem/ -e plugins/filesystem-json/ \
    -e plugins/databases/ -e plugins/filesystem-sqlite/ -e plugins/filesystem-s3/ -e plugins/weather/ -e plugins/docker/ \
    -e plugins/jobs/ -e plugins/content/ -e plugins/reports/ -e plugins/reports-xlsx/ -e plugins/reports-pdf/ -e plugins/messaging/ -e plugins/flows/ -e plugins/tasks/ -e plugins/audit/ -e plugins/users/ -e plugins/identity/ -e plugins/identity-github/ -e plugins/secrets-hashicorp/ -e plugins/secrets-aws/ -e plugins/secrets-azure/ -e plugins/admin/ -e plugins/config-redis/
pip install -e ".[test]"
pytest tests/ plugins/aws/tests/ plugins/config-redis/tests/   # the suite CI runs (QD_TEST_REDIS adds a real Redis)
# The data explorer's wall-clock ratio tests run locally; where CI is set they only check that each input completes (under 60 s): DX_TIMING=1 asserts the ratios there too.
```

**Heavy tests.** A test whose purpose is scale or timing (hostile inputs of hundreds of thousands of characters, tens of thousands of rows, performance bounds) carries the marker `heavy`. A plain `pytest` and CI's Build & Test leave them out (a small run of the same check stays in the normal suite); run them with `pytest -m heavy` (any `-m` expression you give wins, `QD_RUN_HEAVY=1` adds them to a normal run) or from the "Heavy tests" workflow (Actions, run by hand). Run them before a release.

**Shards.** Build & Test runs four parallel jobs; `QD_TEST_SHARD=2/4 pytest ...` runs the second quarter of the test files, balanced by the approximate seconds in `tests/shard_weights.json` (a file without an entry is assigned by its number of tests; see `tests/shard_plan.py`).

Run the demo server (port 8048, `root` / `admin`):

```bash
cd demo
pip install -r requirements.txt
python main.py
```

| Path | Contents |
|---|---|
| `src/qodalis_server/` | Server: `create_qd_server`, controllers, services, MCP, shell security, the `http` command |
| `packages/abstractions/` | `qodalis-server-abstractions`, zero-dependency base types |
| `plugins/` | Plugin packages |
| `demo/` | Demo server with sample processors and every plugin |
| `tests/` | pytest suite |

Branches: work on `feature/*`, open pull requests into `develop`; pushes to `main` publish to PyPI and ghcr.io.

**Publishing to PyPI.** A push to `main` runs `scripts/publish_packages.py`: it asks PyPI what is missing at the version, builds and uploads only that, dependencies first (`python scripts/publish_packages.py --plan --check-pypi` shows the order and what PyPI has; `--dry-run --only <name>` builds without uploading). PyPI refuses more than about four *new* projects per account within 24 hours (`429 Too many new projects created`); uploads to projects that exist are not limited. A package that hits the limit is reported as *waiting*: the release run stays green and lists the waiting packages in its summary and as a warning. The workflow *Publish backfill* (every three hours, or started by hand from the Actions tab) runs the same script on `main` and uploads what is still missing; with nothing missing it only asks PyPI. Once every package exists on PyPI, disable *Publish backfill* in the Actions tab. A new plugin with a `scripts/copy_console.py`, `copy_portal.py` or `pack_themes.py` needs an entry in `PREP` of the script (the `--plan` check in Build & Test fails otherwise).

## License

[MIT](LICENSE)

### Demo: example flows and jobs

`demo/flows/*.flow.yaml` (hello, roll-dice, weather-check, welcome-user, failed-job-alert, refund-approval, nightly-report, order-fulfilment, incident-response,
notify-on-call, employee-onboarding, task-follow-up) and `demo/jobs/*.job.yaml` (prune-flow-runs, ping-site, daily-hello, greet, pack-order) are read-only definitions that follow their files;
`hello-from-code`, the step `demo.roll_dice` and the custom actions `greet` and `create_account` are added in `demo/demo_flows.py`. The tasks of these flows go to the
groups `admin`, `finance` and `it` and to the user named in the input. The demo seeds the groups `finance` and `it` and two users on every start (the users plugin keeps its data
in memory): `ann` (finance) and `bob` (it), both with the password `demo`; `root` (password `root`) is in `admin`, `finance` and `it`. Try `flows run refund-approval --input
'{"amount":120,"order":"A-17"}'`, then `flows tasks`; `GET /api/v1/qd/flows/order-fulfilment/webhook` gives the URL an order is posted to.
