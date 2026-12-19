# qodalis-cli-server-plugin-data-explorer

Data Explorer plugin for [Qodalis CLI Server (Python)](https://github.com/qodalis-solutions/cli-server-python). Provides a registry, executor, and REST API for querying multiple data sources through pluggable provider backends.

## Install

```bash
pip install qodalis-cli-server-plugin-data-explorer
```

## Quick Start

```python
from qodalis_cli import create_cli_server
from qodalis_cli_server_abstractions import DataExplorerProviderOptions
from qodalis_cli_data_explorer_sql import SqlDataExplorerProvider

def configure(builder):
    builder.add_data_explorer_provider(
        SqlDataExplorerProvider(":memory:"),
        DataExplorerProviderOptions(
            name="sql",
            description="In-memory SQLite database",
        ),
    )

app = create_cli_server(configure=configure)
```

## REST API

The Data Explorer endpoints are automatically mounted when providers are registered.

| Method | Endpoint | Description |
|---|---|---|
| GET | `/sources` | The sources the caller may use, with language, `dialect` (SQL sources: `postgres`, `mssql`, `mysql`, `sqlite`), output format, templates, `readOnly` and `canExport` |
| POST | `/execute` | Execute a query against a data source (403 without the source's permissions, 429 over its rate limit) |
| GET | `/schema?source=<name>` | A source's schema: allowed tables only, without dropped columns (403 without the source's permissions) |

### Execute Request Body

```json
{
  "source": "sql",
  "query": "SELECT * FROM users",
  "parameters": {}
}
```

A SQL query can use named parameters: `"query": "SELECT * FROM orders WHERE region IN (@regions) AND placed >= @from"`, `"parameters": { "regions": ["north", "south"], "from": "2026-12-01" }`. `@name` outside strings, quoted names and comments is bound as a value (never pasted into the text); an array expands to a list (an empty one to `NULL`); a name without a value fails with `errorCode: "missing_parameter"`. The Postgres, SQL Server, MySQL and SQLite sources bind them; a query sent without `parameters` runs as written.

## Plugins: the `data-explorer` service

A plugin queries the sources through the service the server shares as `data-explorer` (`context.services.get("data-explorer")`, an `ICliDataExplorerService` of `qodalis-cli-server-abstractions`). It exists from the start, whatever the plugin's load order, and reads the sources when called, so sources added later (the `SOURCE` phase) are seen. It needs this package to be installed (the server shares it when it is).

```python
from qodalis_cli_server_abstractions import DATA_EXPLORER_SERVICE, CliDataExplorerRequest

explorer = context.services.get(DATA_EXPLORER_SERVICE)
explorer.sources()                        # [CliDataExplorerSource(name, language, dialect, read_only=True, description)]
await explorer.schema("shop")             # allowed tables, without dropped columns (ValueError: unknown source, no schema support)
explorer.can_query(caller, "shop")        # the API's check: data:query and the source's required_permissions
result = await explorer.execute(CliDataExplorerRequest(
    source="shop",
    query="SELECT region, SUM(amount) AS total FROM sales GROUP BY region",
    max_rows=500,                         # lowers the source's cap, never raises it
    timeout_ms=10_000,                    # lowers the source's timeout; `signal` (an asyncio.Event) aborts too
    caller=caller,                        # permissions, rate limit and audit; none: trusted code, not rate-limited
    origin="reports",                     # in the audit entry's metadata
))
```

`execute` goes through the same executor as the API (permissions, rate limit, allowed objects, masked columns, row cap, audit) and is always read-only, whatever the source's own `read_only`: a write answers `error_code == "read_only"`. It never raises for a refused or failed query: see `success`, `error` and `error_code`.

## Provider Options

| Option | Type | Default | Description |
|---|---|---|---|
| `name` | `str` | (required) | Unique source identifier |
| `description` | `str` | `""` | Human-readable description |
| `language` | `str` | `"sql"` | Query language identifier |
| `default_output_format` | `str` | `"table"` | Default output format (`table`, `json`, etc.) |
| `max_rows` | `int` | `1000` | Maximum rows returned per query |
| `timeout` | `int` | `30000` | Query timeout in milliseconds |
| `required_permissions` | `list[str]` | -- | Permissions the caller needs besides `data:query`; other callers do not see the source (ignored on an open server) |
| `read_only` | `bool` | `True` | Only queries that read are accepted, and SQL providers run them in a read-only transaction. Set `False` for a source that must write |
| `allowed_objects` | `list[str]` | all | Glob patterns of the tables, collections, Redis keys or indices the source shows and accepts |
| `mask_columns` | `list[str]` | -- | Glob patterns of columns/fields whose values are shown as `***` |
| `drop_columns` | `list[str]` | -- | Glob patterns of columns/fields removed from results and the schema |
| `audit` | `bool` | `True` | Writes a `data_query` entry to the server's audit log for every execute |
| `rate_limit` | `DataExplorerRateLimit(max_queries, window_seconds)` | -- | Executes allowed per caller and window; more answer 429 |
| `export_permissions` | `list[str]` | -- | Permissions needed to export results (`canExport` in `/sources`; advisory) |
| `dialect` | `'postgres' \| 'mssql' \| 'mysql' \| 'sqlite'` | -- | The SQL dialect of a `sql` source (set by the Postgres, SQL Server, MySQL and SQLite plugins; listed in `/sources`) |
| `fix_name_case` | `bool` | `True` | A read-only SQL query failing on an unquoted name that differs only in case runs again with the name quoted as the schema spells it (`executedQuery` in the result); off: only a hint is added to the error |

Over HTTP the options keep the camelCase names of the other servers (`readOnly`, `canExport`, `errorCode`).

### Read-only sources

Sources are read-only unless they set `read_only=False`. The server checks each query before the provider runs it:

- SQL: one statement starting with `SELECT`, `WITH`, `EXPLAIN`, `SHOW`, `DESCRIBE`, `VALUES` or `TABLE`, without write keywords (comments and strings ignored, as MySQL, Postgres, SQL Server and SQLite each read them: a query must pass under every reading).
- MongoDB (`shell` or `json` language): `show collections` or `db.<collection>.find|findOne|countDocuments|estimatedDocumentCount|distinct|aggregate(...)` without `$out`/`$merge`.
- Redis: read commands only (`GET`, `HGETALL`, `LRANGE`, `KEYS`, `SCAN`, ...).
- Elasticsearch: `GET`/`HEAD`, or `POST` to `_search`, `_count`, `_msearch`, `_mget`, `_field_caps`, `_validate/query`.
- Other languages are refused unless the provider sets `read_only_queries = True` (it can only read).

The SQL providers also run the query in a read-only transaction (SQLite `PRAGMA query_only`, Postgres `BEGIN READ ONLY`, MySQL `START TRANSACTION READ ONLY`, SQL Server a transaction that is always rolled back). Postgres runs the query only as a prepared statement, which refuses several statements, so none can end the transaction. MySQL and SQL Server cannot do that: aiomysql always turns multi-statements on and has no option to turn them off, and SQL Server runs a whole batch. On these the server's one-statement check is the guard (a statement after a `COMMIT`, or DDL, which MySQL commits implicitly, would escape the transaction).

`allowed_objects` and the read-only check are a convenience filter. Give the source a database account that can only read what staff may see: that account is the real boundary.

### Masked columns

`mask_columns` and `drop_columns` match the column names of the result, so on SQL sources with either option a masked or dropped column may only be selected by its own name: as a plain item of the outer select list (`SELECT email`, `SELECT u.email, name`, `SELECT *`). Anything else is refused before the query runs with `errorCode: "masked_column"` and `Masked column 'email' can only be selected by its own name`:

- an alias or a computation (`SELECT email AS e`, `upper(email)`, `email || ''`),
- a filter, sort or join on it (`WHERE email = ...`, `ORDER BY email`), a subquery or CTE that names it, `UNION`/`EXCEPT`/`INTERSECT`;
- a whole row used as a value (Postgres `SELECT u FROM users u`, `row_to_json(u)`): `'u' is a whole row and this source masks columns: select its columns by name`;
- a Unicode-escaped name (`U&"..."`).

A result that names a selected masked column under another name (SQL Server `FOR JSON`) is withheld with the same error. Other languages (MongoDB, Redis, Elasticsearch) mask by field name only. This is still a filter on the query text: keep data that must stay hidden out of the database account's reach (a view, column grants).

```python
from qodalis_cli_server_abstractions import DataExplorerProviderOptions, DataExplorerRateLimit

builder.add_data_explorer_provider(
    provider,
    DataExplorerProviderOptions(
        name="billing",
        description="Billing database",
        required_permissions=["data:billing"],
        allowed_objects=["public.invoices", "public.customers"],
        mask_columns=["email", "*phone*"],
        drop_columns=["password_hash"],
        rate_limit=DataExplorerRateLimit(max_queries=30, window_seconds=60),
        export_permissions=["data:export"],
    ),
)
```

Queries run in order: permissions, rate limit (per user id, or client address when anonymous), read-only check, allowed objects, masked columns, the provider, `max_rows`, masking, then the audit entry (refused queries are audited too, with the refusal as `error`). A failing audit log never fails the query.

## Available Providers

| Package | Data Source |
|---|---|
| `qodalis-cli-server-plugin-data-explorer-sql` | SQLite |
| `qodalis-cli-server-plugin-data-explorer-postgres` | PostgreSQL |
| `qodalis-cli-server-plugin-data-explorer-mysql` | MySQL |
| `qodalis-cli-server-plugin-data-explorer-mssql` | MS SQL Server |
| `qodalis-cli-server-plugin-data-explorer-mongo` | MongoDB |
| `qodalis-cli-server-plugin-data-explorer-redis` | Redis |
| `qodalis-cli-server-plugin-data-explorer-elasticsearch` | Elasticsearch |

## Terminal commands

No server-side command: the web CLI plugin [`@qodalis/cli-data-explorer`](https://www.npmjs.com/package/@qodalis/cli-data-explorer)
opens a console on a source (`data-explorer [--server <name>]`, `data:query` on a protected server) with `\format`,
`\templates`, `\use`, `\schema`, `\history`, `\help` and `\quit`. With the MCP endpoint on, AI clients get the `data_*`
tools.

## Install from the Console

Installable at runtime from the server plugin store (the Console's Plugins → Store, or
`admin plugins install data-explorer`; it loads at the next start), or in code through the same entry, its options the
defaults of the settings below (a saved setting overrides them):

```python
from qodalis_cli_data_explorer import plugin as data_explorer

builder.add_plugin(data_explorer, {...})
```

Entry point `data-explorer = "qodalis_cli_data_explorer.plugin:create_plugin"` (group `qodalis_cli.plugins`), load order 30. Its settings
(provider `data-explorer`, section `settings`; `config set data-explorer.settings.<key> <value>`, then a restart):

| Setting | Type | Default | |
|---|---|---|---|
| `forceReadOnly` | boolean | `false` | Every source may only read, whatever its own setting |
| `maxRows` | number | `0` | The most rows any source returns; 0: each source its own |
| `rateLimitQueries` | number | `0` | Per caller and source, for sources without their own limit; 0: none |
| `rateLimitWindowSeconds` | number | `60` | Window (seconds) |

## License

MIT

## Console page

The Qodalis Console's Data explorer page (`@qodalis/console-module-data-explorer`, formerly
`@qodalis/cli-dashboard-module-data-explorer`) is embedded in this package (`qodalis_cli_data_explorer/console`,
copied at build by `scripts/copy_console.py`). The server serves it at `/qcli/modules/data-explorer` and lists it
(permission `data:query`) when a provider is registered; `CliServerOptions(console_pages={"data-explorer": path})`
serves another build, `False` leaves it out (`dashboard_pages`, the option's old name, still works).
