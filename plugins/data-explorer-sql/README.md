# qodalis-cli-server-plugin-data-explorer-sql

SQLite Data Explorer provider plugin for [Qodalis server for Python](https://github.com/qodalis-solutions/cli-server-python). Executes SQL queries against a SQLite database and returns structured results compatible with the Data Explorer API.

## Install

```bash
pip install qodalis-cli-server-plugin-data-explorer-sql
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
            description="In-memory SQLite database for ad-hoc queries",
        ),
    )

app = create_cli_server(configure=configure)
```

## Configuration

| Parameter | Type | Default | Description |
|---|---|---|---|
| `filename` | `str` | `":memory:"` | Path to the SQLite database file, or `":memory:"` for an in-memory database |

Uses Python's built-in `sqlite3` module with no external dependencies. Supports both SELECT queries (returns rows) and write statements (returns affected row count).

## Source type and connections

As a server plugin it registers the source type `sqlite` and a connection tester for `sqlite` connections, and has no settings of its own. A source is made in the
Console (Data explorer, Sources) or with `data sources add <name> --connection <connection>` and names a **connection** (Connections page, `connections add`), which
holds the address and the credential; the source holds neither (read-only unless `--read-write`, `--max-rows`, `--timeout`). `data sources types|list|set|rm` manage them
and `POST /api/qcli/data-explorer/admin/sources` is the same API (permission `data:admin`).

The one source the older settings of this plugin described (SQLite) is converted once, at the first start, into a connection and a stored source of the same name (`data.db` of the plugin's data folder when no file was set). Options given in
code (`builder.add_plugin(entry, {...})`) still work: they become a connection of origin `code` and a read-only source of origin `code`, with a deprecation warning; declare a
connection with `builder.add_connection(...)` instead. A server without the connections service keeps reading the old settings as before (`legacy_settings()`).

## Workbench operations

Besides `execute_async` the provider lists, describes, browses (by page, with a sort), counts and explains the tables and views of the file, runs a script of statements on one connection inside one transaction (rolled back for a read-only source), and streams an export in chunks of 500 rows. Every operation opens the file, runs in a thread (the event loop stays free) and closes it again. A cancel or a timeout stops the running statement with `Connection.interrupt()`, so the capability `cancel` is `database`. A read-only source opens an existing file read-only (`mode=ro`) and sets `PRAGMA query_only`. Object and sort names are never put into SQL: the executor passes only objects the source lists, and the provider checks each against the catalog and quotes it. Integers beyond 2^53 and blobs are normalised by the server (strings and `{ "$binary", "size" }`); the declared type of each result column is reported as `column_types`.

### Read-only is the database's job

"Read-only" is SQLite's `query_only` plus the policy's checks of the text; `ATTACH`, `load_extension`, `readfile` and `writefile` are refused by name from a list, and the checks are a best effort over text. **When the data matters, open the file with a read-only connection (`mode=ro`) or give the process no write permission on it.**

### Relations and access

`list_relations_async` reads the foreign keys with `PRAGMA foreign_key_list` for every table and view that passes the source's allowed objects. A SQLite file has no accounts, so `describe_access_async` answers from what the process can do with the file: whether the database is in memory, exists and is writable (`os.access`), which decides `read`, `write` and `ddl`; there are no grants or roles, and a source that is read-only here says so in `notes`. The answer is cached for 60 seconds per source (`refresh=true` reads again); it is covered by unit tests (`tests/test_data_explorer_relations_catalogs.py`, over a real SQLite file in `tests/test_data_explorer_relations_access.py`).

## Dependencies

- `qodalis-cli-server-plugin-data-explorer`

## Terminal commands

None of its own: the provider is queried through the [data explorer plugin](../data-explorer/README.md#terminal-commands)
(`data-explorer` in the web CLI).

## Install from the Console

Installable at runtime from the server plugin store (the Console's Plugins → Store, or
`admin plugins install data-explorer-sql`; it loads at the next start), or in code through the same entry (options under the old keys still work, with a deprecation warning):

```python
from qodalis_cli_data_explorer_sql import plugin as data_explorer_sql

builder.add_plugin(data_explorer_sql, {...})
```

Entry point `data-explorer-sql = "qodalis_cli_data_explorer_sql.plugin:create_plugin"` (group `qodalis_cli.plugins`), load order 70. It has no settings: see [Source type and connections](#source-type-and-connections).

- Reports its `dialect` (`sqlite`) in the data explorer's source list.
- Named parameters: `@name` in a query is bound from the request's `parameters` (an array expands to a list for `IN (@ids)`, an empty one to `NULL`; dates as ISO strings, booleans as 0/1; a missing name fails with `error_code == "missing_parameter"`). `:name` and `$name` keep working as before; without parameters the query runs as written.

## License

MIT
