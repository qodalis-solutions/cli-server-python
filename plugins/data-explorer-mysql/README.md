# qodalis-cli-server-plugin-data-explorer-mysql

MySQL Data Explorer provider plugin for [Qodalis server for Python](https://github.com/qodalis-solutions/cli-server-python). Executes SQL queries against a MySQL database and returns structured results compatible with the Data Explorer API.

## Install

```bash
pip install qodalis-cli-server-plugin-data-explorer-mysql
```

## Quick Start

```python
from qodalis_cli import create_cli_server
from qodalis_cli_server_abstractions import DataExplorerProviderOptions
from qodalis_cli_data_explorer_mysql import MysqlDataExplorerProvider

def configure(builder):
    builder.add_data_explorer_provider(
        MysqlDataExplorerProvider("mysql://root:password@localhost:3306/mydb"),
        DataExplorerProviderOptions(
            name="mysql",
            description="MySQL database",
        ),
    )

app = create_cli_server(configure=configure)
```

## Connection String

Uses standard MySQL URI format:

```
mysql://user:password@host:port/database
```

| Component | Default | Description |
|---|---|---|
| `host` | `localhost` | MySQL server hostname |
| `port` | `3306` | MySQL server port |
| `user` | `root` | Login username |
| `password` | (empty) | Login password |
| `database` | (none) | Database name |

## Source type and connections

As a server plugin it registers the source type `mysql` and a connection tester for `mysql` connections, and has no settings of its own. A source is made in the
Console (Data explorer, Sources) or with `data sources add <name> --connection <connection>` and names a **connection** (Connections page, `connections add`), which
holds the address and the credential; the source holds neither (read-only unless `--read-write`, `--max-rows`, `--timeout`). `data sources types|list|set|rm` manage them
and `POST /api/qcli/data-explorer/admin/sources` is the same API (permission `data:admin`).

The one source the older settings of this plugin described (MySQL) is converted once, at the first start, into a connection and a stored source of the same name. Options given in
code (`builder.add_plugin(entry, {...})`) still work: they become a connection of origin `code` and a read-only source of origin `code`, with a deprecation warning; declare a
connection with `builder.add_connection(...)` instead. A server without the connections service keeps reading the old settings as before (`legacy_settings()`).

## Workbench

Besides queries, the provider gives the data explorer's workbench what it asks of a source. It is tested against a real MySQL (`tests/integration/test_data_explorer_real_mysql.py`, run when `DX_IT_MYSQL` is set) and with a fake driver in `tests/test_data_explorer_mysql_workbench.py`. The driver is `aiomysql` (PyMySQL).

| Capability | Value |
|---|---|
| kind, terms | relational, table / column |
| objects | the tables and views of the connection's current database (MySQL has no schemas inside a database, so names are bare and carry no namespace), from one catalog query |
| describe | columns (the database's type text such as `varchar(120)`, `auto_increment` and generated marked), primary, unique and foreign keys, indexes with their type, engine, collation, the engine's row estimate, data and index size, comment, view definition |
| browse | by page, one sort field |
| count | exact, or the engine's estimate (`estimated: true`) when the count does not finish in half the timeout |
| explain | yes, a tree from `EXPLAIN FORMAT=JSON` (never ANALYZE: the statement is not run); a shape it does not know (MariaDB's) is answered as the JSON text |
| several statements | yes, one connection and one transaction |
| parameters | yes (`@name`, sent as `%s`; the driver fills the values in) |
| cancel | `database` |

### Cancel and timeouts

Cancel is `database`: when a request is cancelled or times out, the provider runs `KILL QUERY <thread id>` on a second short-lived connection (`KILL` takes no parameter, so the thread id, an integer taken from the driver, is checked first and formatted into the text: the only value that is not bound), drops the first connection and answers at once. A failing kill is ignored. The source's timeout is also the session's `MAX_EXECUTION_TIME` (MariaDB: `max_statement_time`), which MySQL applies to SELECT statements.

### Row cap, batches and export

A query is read through an unbuffered cursor (`SSCursor`); after `max_rows + 1` rows the connection is dropped (closed without a protocol goodbye, never drained), which stops the statement on the server. An export reads the same cursor in chunks of 500 rows and drops the connection when the receiver stops it. A read-only source first sets `SET SESSION TRANSACTION READ ONLY` (so a DDL statement's implicit commit does not end the read-only mode) and runs in `START TRANSACTION READ ONLY` that is always rolled back; a `%` in a table or column name is escaped for the driver (`%%`), and a user's own text with `%` runs as written; a batch of a writable source is one transaction committed at the end (a DDL statement commits what came before it, as MySQL always does). The connection refuses several statements in one text (the driver's multi-statement flag is cleared), so a hidden `COMMIT; ...` cannot end the read-only transaction. The first failure of a batch raises an error naming the statement's number and carrying `results`.

### Values

The session time zone is set to UTC, so `DATETIME` and `TIMESTAMP` read the same on every server; `DATE` stays text. `BIGINT` beyond 2^53 and every `DECIMAL` are strings in the JSON the server answers, `TIME` is text (`01:02:03`), `JSON` columns are parsed JSON, a document parameter is sent as JSON text, and a write answers no rows and `affected_rows` (the rows matched, as `mysql2` answers). `column_types` name the type (`int`, `bigint unsigned`, `decimal`, `varchar`, `json`, ...).

### Read-only is the database's job

"Read-only" is the database's own `READ ONLY` transaction plus the policy's checks of the text, and neither is a promise: statements that end a transaction by an implicit commit (DDL), `SLEEP`, `GET_LOCK`, `SELECT ... INTO OUTFILE` and `LOAD_FILE` act outside it, and the checks are a best effort over text. **When the data matters, connect with an account that has `SELECT` only on what the source is for.**

### Relations and access

`list_relations_async` reads the foreign keys from `information_schema` (`KEY_COLUMN_USAGE` and `REFERENTIAL_CONSTRAINTS`, with the delete and update rules), and `describe_access_async` parses `SHOW GRANTS` of the connected account (global, schema, table and column grants) and, for roles the account holds, `SHOW GRANTS ... USING <role>`; the account's `user@host` and its roles are in the answer, and the raw `grants` and `roles` only for a caller with `data:manage`. The answer is cached for 60 seconds per source (`refresh=true` reads again); the integration tests in `tests/integration/test_data_explorer_real_mysql.py` cover it.

## Dependencies

- `qodalis-cli-server-plugin-data-explorer`
- `aiomysql>=0.2.0`

## Terminal commands

None of its own: the provider is queried through the [data explorer plugin](../data-explorer/README.md#terminal-commands)
(`data-explorer` in the web CLI).

## Install from the Console

Installable at runtime from the server plugin store (the Console's Plugins → Store, or
`admin plugins install data-explorer-mysql`; it loads at the next start), or in code through the same entry (options under the old keys still work, with a deprecation warning):

```python
from qodalis_cli_data_explorer_mysql import plugin as data_explorer_mysql

builder.add_plugin(data_explorer_mysql, {...})
```

Entry point `data-explorer-mysql = "qodalis_cli_data_explorer_mysql.plugin:create_plugin"` (group `qodalis_cli.plugins`), load order 70. It has no settings: see [Source type and connections](#source-type-and-connections).

- Reports its `dialect` (`mysql`) in the data explorer's source list.
- Named parameters: `@name` in a query is bound from the request's `parameters` (sent as `%s` to aiomysql, values repeated per occurrence; a literal `%` of the query is doubled for the driver). An array expands to a list for `IN (@ids)`, an empty one to `NULL`; a missing name fails with `error_code == "missing_parameter"` (`errorCode` over HTTP); `@@` stays. Without parameters the query runs as written.

## License

MIT
