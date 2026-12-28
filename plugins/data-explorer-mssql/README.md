# qodalis-cli-server-plugin-data-explorer-mssql

MS SQL Server Data Explorer provider plugin for [Qodalis server for Python](https://github.com/qodalis-solutions/cli-server-python). Executes SQL queries against a Microsoft SQL Server database and returns structured results compatible with the Data Explorer API.

## Install

```bash
pip install qodalis-cli-server-plugin-data-explorer-mssql
```

## Quick Start

```python
from qodalis_cli import create_cli_server
from qodalis_cli_server_abstractions import DataExplorerProviderOptions
from qodalis_cli_data_explorer_mssql import MssqlDataExplorerProvider

def configure(builder):
    builder.add_data_explorer_provider(
        MssqlDataExplorerProvider(
            "Server=localhost,1433;Database=mydb;User Id=sa;Password=secret"
        ),
        DataExplorerProviderOptions(
            name="mssql",
            description="SQL Server database",
        ),
    )

app = create_cli_server(configure=configure)
```

## Connection String

Uses ADO.NET-style connection strings:

```
Server=host,1433;Database=mydb;User Id=sa;Password=secret;TrustServerCertificate=true
```

| Key | Default | Description |
|---|---|---|
| `Server` | `localhost` | Host and optional port (comma-separated) |
| `Database` | `master` | Database name |
| `User Id` | `sa` | Login username |
| `Password` | (empty) | Login password |

## Source type and connections

As a server plugin it registers the source type `mssql` and a connection tester for `mssql` connections, and has no settings of its own. A source is made in the
Console (Data explorer, Sources) or with `data sources add <name> --connection <connection>` and names a **connection** (Connections page, `connections add`), which
holds the address and the credential; the source holds neither (read-only unless `--read-write`, `--max-rows`, `--timeout`). `data sources types|list|set|rm` manage them
and `POST /api/qcli/data-explorer/admin/sources` is the same API (permission `data:admin`).

The one source the older settings of this plugin described (SQL Server) is converted once, at the first start, into a connection and a stored source of the same name. Options given in
code (`builder.add_plugin(entry, {...})`) still work: they become a connection of origin `code` and a read-only source of origin `code`, with a deprecation warning; declare a
connection with `builder.add_connection(...)` instead. A server without the connections service keeps reading the old settings as before (`legacy_settings()`).

## Workbench

Besides queries, the provider gives the data explorer's workbench what it asks of a source. It was run against a real SQL Server (Azure SQL Edge 15.0 in a container) by `tests/integration/test_data_explorer_real_mssql.py` (set `DX_IT_MSSQL`, for example `mssql://sa:<password>@127.0.0.1:11433/mydb`; it creates only `it_py5_...` objects and drops them), next to the unit tests with a fake `pymssql` connection (`tests/test_data_explorer_mssql_workbench.py`). What the real server showed: a connection holds one statement at a time, so the column types are asked of the server (`sys.dm_exec_describe_first_result_set`) after the batch was read, never between the statement and its rows; the browse page bounds are written into the text, so the statement carries no parameters and can be analysed; and the grants of the access report leave out the `public` grants on the objects of the system. The driver is `pymssql`, which blocks: every request runs in a worker thread with a connection of its own.

| Capability | Value |
|---|---|
| kind, terms | relational, table / column, namespace `schema` |
| objects | tables and views of every schema the account can see (`sys`, `INFORMATION_SCHEMA`, `guest` and the fixed `db_*` role schemas left out), from one catalog query; the primary key is `sys.indexes.is_primary_key`, not the identity column |
| describe | columns (`varchar(120)`, `nvarchar(max)`, `numeric(10,2)`; identity and computed marked), primary, unique and foreign keys, indexes (clustered, nonclustered, ...), row count and data and index size from `sys.dm_db_partition_stats` (left out when the account may not read it), the `MS_Description` comment, view definition |
| browse | by page (`ORDER BY ... OFFSET %s ROWS FETCH NEXT %s ROWS ONLY`), one sort field |
| count | exact (`COUNT_BIG`), or the catalog's estimate (`estimated: true`) when the count does not finish in half the timeout |
| explain | yes, a tree from the showplan XML (`SET SHOWPLAN_XML ON`; the statement is not run) |
| several statements | yes, one connection and one transaction; every recordset of a batch is a result set |
| parameters | yes (`@name`, sent by name as `%(name)s`) |
| cancel | `database` |

A table of the `dbo` schema keeps its bare name; a table of another schema is named `schema.table`. Names are quoted per part with brackets (a closing bracket doubled) and values are always parameters.

### Cancel and timeouts

When a request is cancelled or times out, the provider calls the driver's cancel on the running connection (the TDS attention signal) and, as a second chance, runs `KILL <spid>` from a second connection (the session id is an integer from `SELECT @@SPID`, checked before it is formatted), then waits at most five seconds for the worker thread. A failing cancel is ignored. The source's timeout is the connection's query timeout in whole seconds, rounded up.

### Row cap, batches and export

Rows are read with `fetchmany(max_rows + 1)`. A batch that is one `SELECT` has the rest of the result cancelled with the driver's cancel (the later recordsets are dropped); a batch that may hold more statements (`INSERT`, `EXEC`, `;`, ...) has the rest of the rows read and dropped, so no later statement is skipped. A `%` in a table or column name is escaped for the driver (`%%`). A cancel kills the session only when `sys.dm_exec_requests` still shows a request on this very connection (`IF EXISTS ... KILL`), so a reused session id is never killed. `decimal`, `numeric` and `money` values arrive as exact text. SQL Server has no read-only transaction, so a read-only source runs in `BEGIN TRANSACTION` that is always rolled back; a batch of a writable source is one transaction committed at the end, and a single statement of a writable source runs on the autocommitting connection. An export reads the first recordset in chunks of 500 rows and pauses the thread while the receiver works. Column types are asked of the server for a statement without parameters (`sys.dm_exec_describe_first_result_set`) and are `null` where it cannot say.

### Read-only is the database's job

SQL Server has no read-only transaction, so a read-only source runs in a transaction that is always rolled back, and a rollback does not undo everything: `SHUTDOWN`, `KILL`, `DBCC`, `RECONFIGURE`, `BACKUP` and `RESTORE` are not transactional, sequence steps and identity values survive, effects outside the database survive, and a `COMMIT` that slips through the text checks ends the transaction, so everything after it is committed (SQL Server runs a statement after another with no `;`: `SELECT 1 x COMMIT` and `SELECT 1 SHUTDOWN` both run; verified on a live server). The policy refuses these with T-SQL's own rules (every reserved statement word after the first word makes a text a write, no name exceptions; see the data explorer README, "How the SQL checks read a text"), but it is a best effort over text. **Give a read-only source a login that is only in `db_datareader`, and `DENY` on what must stay hidden:** that, not the transaction and not the checks, is what keeps the data safe.

### Relations and access

`list_relations_async` reads `sys.foreign_keys` (composite keys, the delete and update actions) and `describe_access_async` reads the connected user, its database role membership (`sys.database_role_members`) and its rights with `fn_my_permissions` and `HAS_PERMS_BY_NAME` per object. Both are tested with a fake `pymssql` connection and against a real SQL Server (the integration test above). The answer is cached for 60 seconds per source (`refresh=true` reads again); it is covered by unit tests (`tests/test_data_explorer_relations_catalogs.py`, with a fake driver).

## Dependencies

- `qodalis-cli-server-plugin-data-explorer`
- `pymssql>=2.3.0`

## Terminal commands

None of its own: the provider is queried through the [data explorer plugin](../data-explorer/README.md#terminal-commands)
(`data-explorer` in the web CLI).

## Install from the Console

Installable at runtime from the server plugin store (the Console's Plugins → Store, or
`admin plugins install data-explorer-mssql`; it loads at the next start), or in code through the same entry (options under the old keys still work, with a deprecation warning):

```python
from qodalis_cli_data_explorer_mssql import plugin as data_explorer_mssql

builder.add_plugin(data_explorer_mssql, {...})
```

Entry point `data-explorer-mssql = "qodalis_cli_data_explorer_mssql.plugin:create_plugin"` (group `qodalis_cli.plugins`), load order 70. It has no settings: see [Source type and connections](#source-type-and-connections).

- Reports its `dialect` (`mssql`) in the data explorer's source list.
- Named parameters: `@name` in a query is bound from the request's `parameters` (sent by name as `%(name)s` to pymssql; an array becomes `ids_0, ids_1, ...`; a literal `%` of the query is doubled for the driver). An array expands to a list for `IN (@ids)`, an empty one to `NULL`; a missing name fails with `error_code == "missing_parameter"` (`errorCode` over HTTP); `@@` stays. Without parameters the query runs as written.

## License

MIT
