# qodalis-cli-server-plugin-data-explorer-postgres

PostgreSQL Data Explorer provider plugin for [Qodalis server for Python](https://github.com/qodalis-solutions/cli-server-python). Executes SQL queries against a PostgreSQL database and returns structured results compatible with the Data Explorer API.

## Install

```bash
pip install qodalis-cli-server-plugin-data-explorer-postgres
```

## Quick Start

```python
from qodalis_cli import create_cli_server
from qodalis_cli_server_abstractions import DataExplorerProviderOptions
from qodalis_cli_data_explorer_postgres import PostgresDataExplorerProvider

def configure(builder):
    builder.add_data_explorer_provider(
        PostgresDataExplorerProvider("postgresql://user:password@localhost:5432/mydb"),
        DataExplorerProviderOptions(
            name="postgres",
            description="PostgreSQL database",
        ),
    )

app = create_cli_server(configure=configure)
```

## Connection String

Uses standard PostgreSQL URI format:

```
postgresql://user:password@host:port/database
```

## Source type and connections

As a server plugin it registers the source type `postgres` and a connection tester for `postgres` connections, and has no settings of its own. A source is made in the
Console (Data explorer, Sources) or with `data sources add <name> --connection <connection>` and names a **connection** (Connections page, `connections add`), which
holds the address and the credential; the source holds neither (read-only unless `--read-write`, `--max-rows`, `--timeout`). `data sources types|list|set|rm` manage them
and `POST /api/qcli/data-explorer/admin/sources` is the same API (permission `data:admin`).

The one source the older settings of this plugin described (PostgreSQL) is converted once, at the first start, into a connection and a stored source of the same name. Options given in
code (`builder.add_plugin(entry, {...})`) still work: they become a connection of origin `code` and a read-only source of origin `code`, with a deprecation warning; declare a
connection with `builder.add_connection(...)` instead. A server without the connections service keeps reading the old settings as before (`legacy_settings()`).

## Workbench

Besides queries, the provider gives the data explorer's workbench (the Console's Data explorer page, `GET /objects` and its siblings) what it asks of a source. It is tested against a real PostgreSQL (`tests/integration/test_data_explorer_real_postgres.py`, run when `DX_IT_POSTGRES` is set) and with a fake driver in `tests/test_data_explorer_postgres_workbench.py`. The driver is `asyncpg`.

| Capability | Value |
|---|---|
| kind, terms | relational, table / column, namespace `schema` |
| objects | tables, views, materialized views, foreign tables and partitioned tables of every schema the account can use (`pg_catalog`, `information_schema`, `pg_toast*` and `pg_temp*` left out), from one catalog query |
| describe | columns (the database's type text such as `numeric(10,2)`, identity and generated marked), primary, unique and foreign keys, indexes with their access method, the planner's row estimate, table, index and total size, comment, view definition |
| browse | by page, one sort field |
| count | exact, or the planner's estimate (`estimated: true`) when the count does not finish in half the timeout |
| explain | yes, a tree from `EXPLAIN (FORMAT JSON)` (never ANALYZE: the statement is not run) |
| several statements | yes, one connection and one transaction |
| parameters | yes (`@name`, sent as `$1`...) |
| cancel | `database` |

A table of the `public` schema keeps its bare name (`orders`); a table of another schema is named `schema.table` (`sales.orders`), and every object carries `namespace`. Names are quoted per part (`"sales"."orders"`, a quote inside a name doubled) and values are always parameters.

### Cancel and timeouts

Cancel is `database`: when a request is cancelled or times out, the provider runs `SELECT pg_cancel_backend($1)` with the running connection's process id on a second short-lived connection, drops the first connection and answers at once. A failing cancel is ignored. The source's timeout is also the database's own `statement_timeout` (set with `set_config` inside the transaction), so PostgreSQL stops the work even if the server process does not.

### Row cap, batches and export

A read-only source runs in `BEGIN READ ONLY` that is always rolled back; a writable one commits. A query is read through a server-side cursor (`stmt.cursor(...).fetch(max_rows + 1)`), so at most `max_rows + 1` rows leave the database. An export fetches 500 rows at a time and asks for the next chunk only after the receiver finished the last. Statements a cursor cannot wrap (`INSERT ... RETURNING`, a data-modifying `WITH`, `SELECT ... INTO`, `EXPLAIN`, `SHOW`) are read through a portal that answers at most `max_rows + 1` rows (inside a transaction of its own when none is open), so a statement that returns millions of rows is never read whole; its effects are complete when the first rows arrive. An exact number (`parameterTypes`) bound where the statement says `text` is bound as its own digits. Every statement goes through `prepare` (the extended protocol takes one statement, so a hidden `COMMIT; ...` cannot end the read-only transaction). A batch runs in order on one connection; the first failure raises an error whose message is `Statement <n> failed: ...` and whose `results` are the sets that completed.

### Values

Rows are lists with `columns` (two columns may share a name) and `column_types` (`int4`, `int8`, `numeric`, `text`, `timestamptz`, `jsonb`, ...; the name the driver gives for another type, `oid:<n>` when it gives none). `json` and `jsonb` arrive as parsed JSON, `interval` as PostgreSQL's own text (`1 day 02:00:00`), `numeric` of any precision as exact text (`NaN`, `Infinity` and `-Infinity` too), `timetz` as `03:04:05+02`, `date` as `YYYY-MM-DD`, `infinity` and `-infinity` of a date or timestamp as that text (a real `9999-12-31` stays a date), a `timestamp` without a zone is read as UTC, `bytea` as bytes. The server turns integers beyond 2^53 and decimals into strings. A parameter that arrives as text (a client sends JSON) is converted to the type the statement needs (integers, floats, numeric, booleans, dates, timestamps, times, uuids, bytea).

### Needs

The catalog queries use `pg_index.indnkeyatts` and `pg_attribute.attgenerated`, so PostgreSQL 12 or later.

### Read-only is the database's job

"Read-only" is the database's own `BEGIN READ ONLY` transaction plus the policy's checks of the text, and neither is a promise: functions outside the transaction (`pg_sleep`, advisory locks, `dblink`, `lo_*`, `set_config` on a pooled connection, sequence steps with `nextval`) are refused by name from a list, and a list misses what extensions add. The checks are a best effort over text. **When the data matters, connect with a role that has `SELECT` only on what the source is for.**

### Relations and access

`list_relations_async` reads the foreign keys from `pg_catalog` (composite keys, the delete and update rules and the key flags of each field) and `describe_access_async` reads who the connection is (`current_user`, the roles it belongs to through `pg_auth_members`, superuser, the database) and what it may do on each table (`has_table_privilege` and the grants of the object's ACL; the `grants` and `roles` of the answer are shown only to a caller with `data:manage`). Every read runs in its own read-only transaction, and a read that fails is left out and said in `notes`. The answer is cached for 60 seconds per source (`refresh=true` reads again); the integration tests in `tests/integration/test_data_explorer_real_postgres.py` cover it.

## Dependencies

- `qodalis-cli-server-plugin-data-explorer`
- `asyncpg>=0.29.0`

## Terminal commands

None of its own: the provider is queried through the [data explorer plugin](../data-explorer/README.md#terminal-commands)
(`data-explorer` in the web CLI).

## Install from the Console

Installable at runtime from the server plugin store (the Console's Plugins → Store, or
`admin plugins install data-explorer-postgres`; it loads at the next start), or in code through the same entry (options under the old keys still work, with a deprecation warning):

```python
from qodalis_cli_data_explorer_postgres import plugin as data_explorer_postgres

builder.add_plugin(data_explorer_postgres, {...})
```

Entry point `data-explorer-postgres = "qodalis_cli_data_explorer_postgres.plugin:create_plugin"` (group `qodalis_cli.plugins`), load order 70. It has no settings: see [Source type and connections](#source-type-and-connections).

- Reports its `dialect` (`postgres`) in the data explorer's source list.
- Named parameters: `@name` in a query is bound from the request's `parameters` (sent as `$1, $2, ...` to asyncpg). An array expands to a list for `IN (@ids)`, an empty one to `NULL`; a missing name fails with `error_code == "missing_parameter"` (`errorCode` over HTTP); `@@` stays. Without parameters the query runs as written.

## License

MIT
