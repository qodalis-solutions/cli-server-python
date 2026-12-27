# qodalis-cli-server-plugin-data-explorer

Data Explorer plugin for [Qodalis server for Python](https://github.com/qodalis-solutions/cli-server-python). Provides a registry, executor, and REST API for querying multiple data sources through pluggable provider backends.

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
| GET | `/schema?source=<name>` | A source's schema: allowed tables only, without dropped columns (403 without the source's permissions); kept in the private cache namespace `data-explorer` (the Cache page shows its keys, never the values) |

### Execute Request Body

```json
{
  "source": "sql",
  "query": "SELECT * FROM users",
  "parameters": {}
}
```

A SQL query can use named parameters: `"query": "SELECT * FROM orders WHERE region IN (@regions) AND placed >= @from"`, `"parameters": { "regions": ["north", "south"], "from": "2026-12-01" }`. `@name` outside strings, quoted names and comments is bound as a value (never pasted into the text); an array expands to a list (an empty one to `NULL`); a name without a value fails with `errorCode: "missing_parameter"`. The Postgres, SQL Server, MySQL and SQLite sources bind them; a query sent without `parameters` runs as written.

**Names a statement declares itself are not parameters.** A `@name` that the statement itself declares or assigns is the statement's own variable: it stays in the SQL as written, needs no value (never `missing_parameter`), and names compare without regard to case. A value supplied for such a name is not used, and the answer's `messages` says so, one line per name in the order the statement first writes them: `The value given for @x is not used: the statement declares or assigns @x itself.` `@@name` (a system variable) is never a parameter, and PostgreSQL (`$1` style) has no declared names. What declares or assigns (strings, quoted names and comments are skipped as for any parameter):

- T-SQL `DECLARE`: the name after `DECLARE` and each one after a comma at the list's own parenthesis depth. The list ends at `;` or at a word that starts another statement (`SELECT SET INSERT UPDATE DELETE MERGE EXEC EXECUTE IF ELSE WHILE BEGIN END RETURN PRINT WITH DECLARE CREATE ALTER DROP TRUNCATE THROW RAISERROR USE GO OPEN CLOSE FETCH DEALLOCATE FOR CALL PREPARE WAITFOR BACKUP RESTORE`); a `CASE ... END` inside it does not end it.
- `SET` (T-SQL and MySQL): an item of the list that starts with the name followed by `=`, `:=`, `+=`, `-=`, `*=`, `/=`, `%=`, `&=`, `^=` or `|=`. The list ends at `;`, at `FROM WHERE OUTPUT OPTION ORDER LIMIT` or at a statement word, so `UPDATE t SET @v = col, c = @p` declares `v` only.
- T-SQL `SELECT`: an item of the select list that starts with the name followed by an assignment operator (`ALL`, `DISTINCT`, `TOP n [PERCENT] [WITH TIES]` may come first). The list ends at `; FROM WHERE GROUP HAVING ORDER UNION INTERSECT EXCEPT INTO OPTION LIMIT OFFSET WINDOW` or a statement word. In MySQL `SELECT @x = 1` is a comparison, not an assignment.
- MySQL `:=`: a name directly followed by `:=`.
- `INTO @a, @b` (also `FETCH c INTO @a`): the names of the list after `INTO`.
- A `SELECT`, `SET` or `DECLARE` inside parentheses (a subquery) neither ends nor starts a list of the outer statement. In a script, a name one statement declares is the script's own variable in the others too.

`declared_names(query, style)` and `ignored_parameter_messages(query, parameters, style)` of `qodalis_cli_server_abstractions` are the rule; `bind_named_parameters(query, parameters, style, declared=None)` answers `declared` and `ignored` besides `sql` and `values`. The cases are shared with the Node and .NET servers (`2026-12-27-sql-declared-names-vectors.json`).

A script, or one statement whose provider answers several result sets (several recordsets of a SQL Server batch, the hits and the `aggregations` of an Elasticsearch search), is answered in `results`, one set each with its `statement` label; the top-level `columns` and `rows` mirror the first set. Every set gets the row cap, the column policy and the value normalisation.

## Query length

A query text may have at most 100,000 characters (`MAX_QUERY_LENGTH`). `/execute`, `/explain`, `/export` (by query) and the
write confirmation's count queries check it first, before the text is split or read in any other way, and refuse a longer
text with `errorCode: "query_too_long"`: HTTP 200 with `success: false` on `/execute` (like its other refusals), 413
`{ error, errorCode }` on `/explain` and `/export`. A `query` that is not a string is 400. A saved query keeps its own
limit of 100,000 characters.

## Workbench API

Besides running queries, the routes below browse a source like a database tool: its objects, their structure, their
rows, plans, exports and cancel. Every route needs `data:query` and the source's own `required_permissions`, takes the
caller from the server's authentication, and goes through the same executor as `/execute`: the source's allowed
objects, masked and dropped columns, read-only rules, rate limit, timeout, row limit and audit apply to all of them.
Object and sort names a client sends are never put into a query: the object must be one the filtered object list holds
and the sort field one that `describe` lists, and the provider quotes the names itself.

| Method | Route | Input | Answer |
|---|---|---|---|
| GET | `/sources` | | Each source also has `kind`, `terms`, `capabilities` and `max_rows` |
| GET | `/objects` | query: `source`, `namespace?`, `q?`, `page?` and `size?` (1 to 100), or `cursor?` | `{ source, items, total?, nextCursor? }`; an item is `{ name, namespace?, label, type, subtype?, rows? }` |
| GET | `/objects/describe` | query: `source`, `object` | `{ source, object, fields, indexes, references, properties, sample? }` |
| POST | `/objects/browse` | `{ source, object, page?, size?, cursor?, sort?: { field, descending? }, requestId? }` (`size` 1 to 200) | `{ success, source, error, errorCode?, columns, columnTypes?, rows, rowCount, truncated, page?, size, total?, nextCursor? }` |
| POST | `/objects/count` | `{ source, object }` | `{ source, object, count, estimated }` |
| POST | `/execute` | as above, plus `requestId?`, `statement?` (`'all'` or the number of a statement), `parameterTypes?`, `confirmationToken?` (`confirmWrites` and `confirmed` are ignored) | The result as before, plus `results` (one result set per statement), `messages`, `columnTypes?`, `affectedRows?` and `confirmation?` (`{ statements, token }`) |
| POST | `/explain` | `{ source, query, parameters?, parameterTypes?, requestId? }` | `{ source, format: 'tree' \| 'text', plan?, text?, raw }`; a plan node is `{ label, detail?, cost?, rows?, properties?, children }`. The statement is never run |
| POST | `/cancel` | `{ requestId }` | 204 when the caller's own running request was stopped, else 404 |
| POST | `/export` | `{ source, query? or object?, parameters?, parameterTypes?, format: 'csv' \| 'json' \| 'ndjson', requestId? }` | A download (see Export) |
| GET | `/relations` | query: `source`, `namespace?`, `q?`, `limit?` (1 to 500, default 200) | `{ source, truncated, total, objects, relations }`, see Relations and access |
| GET | `/access` | query: `source`, `q?`, `page?`, `size?` (1 to 100), `refresh?` | `{ source, account, roles?, server, readOnlySource, summary: { read, write, ddl, admin }, objects: { items, total }, grants?, grantsHidden?, notes }`, see Relations and access |

A text of several SQL statements (up to 20) runs as one request when the provider can run a batch: every statement is
checked on its own before any runs, `results` holds a set per statement, and a failure stops the rest. The statements that did
not run are still in the answer: each is a result set with `error: "Not run: an earlier statement failed"` (or `"Not run: the
source stopped before this statement"`), the failing one carries the database's message, and the request is `success: false` (a
script that is rolled back says so). A source whose provider cannot run a batch answers `single_statement`. A request that holds a
statement that changes data is not run on its first call: see "Confirming a write". `parameterTypes` sends numbers a double
cannot hold: see "Exact numbers". Every POST body (also of the MCP endpoint) is limited to 1 MiB: a larger one is 413
`{ "error": "request body too large" }`. A number that is not finite (`1e400`, `NaN`, `Infinity`) is a 400. The policy checks of a
request whose query text is longer than 2,000 characters run in a worker thread, so a long query does not stall the event loop.

Status codes. A missing or wrongly typed field is 400 `{ error }` (`page` at least 1, a `cursor` of at most 512
characters, `requestId` at most 128). A refusal that is about the caller or the target has its own status: 403
`forbidden` (also an export without `export_permissions`), 404 `unknown_source` and `unknown_object` (an object the
list does not hold, or that `allowed_objects` hides), 409 `duplicate_request` (the same caller's `requestId` is still
running), 413 `query_too_long` (on `/explain` and `/export`), 429 `rate_limited`; these answer `{ error, errorCode }` (on `/execute` only 403 and 429 answer `{ error }`,
as before, an unknown source still answers 200 with `success: false`, and so does `query_too_long`). Every other refusal (`not_supported`,
`read_only`, `object_not_allowed`, `masked_column`, `single_statement`, `cancelled`, `timeout`, `invalid_parameter`, `confirmation_required`, a provider's error) is
400 `{ error, errorCode }` on the GET routes and 200 with `success: false` on the POST routes, like `/execute`.
Messages are the provider's or the policy's text, never a stack trace or a connection string: one scrubber masks `scheme://user:pass@host`,
`password=`, `pwd=`, `secret=`, `token=`, `api key=` and `authorization:` values and `Bearer`, `Basic` and `ApiKey` tokens (`***`) in every
error message, audit note and relations note, whichever provider produced it. A browse sorted by a masked column is `masked_column`; a sort by a field
that describe does not list is `not_supported`; the fields a browse reads come from the server, never from the client. The rate limit counts one
query per operation (a script is one, the estimates of a confirmation are free) and does not count listing objects.

### Confirming a write

A request from the API or MCP that holds a statement that changes data is not run on its first call. The server answers
`success: false`, `errorCode: "confirmation_required"` and `confirmation`: `statements` (each with `statement`, `kind`,
`object?` and `estimatedRows?`, counted without running the write) and a `token`. After the person has seen them, the
client sends the same request again with `confirmationToken`. Nothing else makes a write run: `confirmed: true` and
`confirmWrites` are ignored, so a request that sends only `confirmed: true` gets a fresh `confirmation_required`.

- **What a token is.** Opaque (`v1.<expiry>.<nonce>.<signature>`), signed with HMAC-SHA256, valid for 5 minutes and single
  use. It belongs to one request: the same caller (the API token, else the user, else the client address), the same source,
  the same statements (a script has one token for its whole text), the same `parameters` and the same `parameterTypes`. A token
  for other text or parameters, for another source or caller, a used one and an expired one are each refused with a new
  `confirmation_required` and a new token.
- **What needs none.** Reads, and statements that only assign or declare the statement's own `@name` variables (see "Read-only
  sources"). A plugin that calls the `data-explorer` service in process is trusted and is not asked. `/explain` and `/export` never run a write.
- **Several copies of the server.** The signing key is made when the process starts, so a token works only on the copy that
  issued it. A deployment of several copies behind a proxy sets the plugin setting `confirmationSecret` (a secret; set it
  on the Config page, or `config set data-explorer.settings.confirmationSecret <value>`, then a restart) to the same value on each copy: a token is then valid on any copy and single use on the copy that receives
  it. The set of used tokens is in memory, so a restart means confirming again.
- **Breaking change.** Before this release a write on a writable source ran on the first call, on the REST API and over MCP.
  A script, a CI job or an AI client that writes has to read the token of the first answer and send it back.

First call (nothing runs):

```bash
curl -s -X POST "$SERVER/api/qcli/data-explorer/execute" \
  -H "Authorization: Bearer $QCLI_TOKEN" -H "Content-Type: application/json" \
  -d '{"source":"crm","query":"DELETE FROM orders WHERE status = @status","parameters":{"status":"void"}}'
```

```json
{
  "success": false,
  "source": "crm",
  "error": "This request changes data and needs confirmation",
  "errorCode": "confirmation_required",
  "confirmation": {
    "statements": [
      { "statement": "DELETE FROM orders WHERE status = @status", "kind": "delete", "object": "orders", "estimatedRows": 12 }
    ],
    "token": "v1.m5k2x9ab.3f9c1d7a5e2b4c60a1d8e7f2.9b1e...(64 hex characters)"
  }
}
```

Second call, after the person agreed: the same source, text and parameters, plus the token of that answer.

```bash
curl -s -X POST "$SERVER/api/qcli/data-explorer/execute" \
  -H "Authorization: Bearer $QCLI_TOKEN" -H "Content-Type: application/json" \
  -d '{"source":"crm","query":"DELETE FROM orders WHERE status = @status","parameters":{"status":"void"},"confirmationToken":"v1.m5k2x9ab.3f9c1d7a5e2b4c60a1d8e7f2.9b1e..."}'
# { "success": true, "source": "crm", "columns": [], "rows": [], "affectedRows": 12, ... }
```

Over MCP the tools `data_query` and `data_saved_run` do the same. The first `tools/call` is answered, not as an error, with a
text that starts `NOT EXECUTED` and the same `confirmation` in the structured content; the second call repeats the
`arguments` and adds `confirmationToken` (`confirmed` stays in the tool schema as deprecated and is ignored):

```json
{ "jsonrpc": "2.0", "id": 7, "method": "tools/call",
  "params": { "name": "data_query", "arguments": {
    "source": "crm", "query": "DELETE FROM orders WHERE status = @status", "parameters": { "status": "void" },
    "confirmationToken": "v1.m5k2x9ab.3f9c1d7a5e2b4c60a1d8e7f2.9b1e..." } } }
```

The web CLI does both calls with `--yes` (without it a script stops with exit status 2 and prints the statements); the
Console shows the statements and sends the token when the person presses "Run anyway".

### Exact numbers: `parameterTypes`

A JSON number is a double. A client sends an integer beyond 2^53, or a decimal with more than 15 significant digits, as a string
together with `parameterTypes` (on `/execute`, `/explain` and `/export`):

```json
{ "source": "ledger", "query": "SELECT * FROM entries WHERE id = @id AND amount = @amount",
  "parameters": { "id": "9007199254740993", "amount": "12345678901234567890.12" },
  "parameterTypes": { "id": "integer", "amount": "decimal" } }
```

- The type names are `text`, `integer`, `decimal`, `number`, `boolean`, `date`, `datetime`, `null` and `json`; another name is a 400 `{ error }`.
  Only `integer`, `decimal` and `number` change how a value is bound, and only for a string (a JSON number is bound as it is; an
  array is converted item by item).
- The literal is `[+-]?digits` for `integer` and `[+-]?(digits[.digits*]|.digits)` for `decimal` and `number`, with no exponent;
  blanks around it are ignored.
- The string is bound as a native Python `int` or `Decimal`, so no SQL cast is written: PostgreSQL binds an exact number even where the statement says `text`, MySQL `DECIMAL(65,s)` (`s` at most 30), SQL Server 38 digits, SQLite a 64-bit integer (a decimal stays text: SQLite has no exact decimal).
- A value that is not a literal of its type, or that the database cannot hold (MySQL more than 65 digits, SQL Server more than 38,
  SQLite beyond 64 bits), is refused with `errorCode: "invalid_parameter"` and the message `Invalid parameter @name: ...`.
- `parameterTypes` is part of what a confirmation token covers. The MCP tools have no `parameterTypes` input (a string parameter is bound as text). MongoDB reads `NumberLong("...")` and `NumberDecimal("...")` in the
  query text instead; Redis and Elasticsearch have no parameters.

### Capabilities

`GET /sources` tells what a source supports, so a client shows only what works: `objects`, `describe`, `browse`
(`false`, `'page'` or `'cursor'`), `browseSort`, `count`, `explain`, `cancel`, `multipleResults`, `parameters`,
`export` (the caller may export), `relations`, `access`, `savedQueries` and `manageSavedQueries`. A provider sets its own in
`capabilities`; the executor fills the rest from the methods it has (`relations` and `access` are true when the provider has
`list_relations_async` and `describe_access_async`, and a source option can switch either off).

What each provider of this server declares (`export` is about the caller, not the provider: it is true when the caller may export):

| Provider | objects, describe | browse | count | explain | cancel | several statements | parameters | relations | access |
|---|---|---|---|---|---|---|---|---|---|
| SQLite | yes | page, sort | exact | tree (`EXPLAIN QUERY PLAN`) | `database` | yes | yes | yes | yes |
| PostgreSQL | yes | page, sort | exact, or an estimate | tree (`EXPLAIN (FORMAT JSON)`) | `database` | yes | yes | yes | yes |
| MySQL | yes | page, sort | exact, or an estimate | tree (`EXPLAIN FORMAT=JSON`) | `database` | yes | yes | yes | yes |
| SQL Server | yes | page, sort | exact, or an estimate | tree (showplan XML) | `database` | yes | yes | yes | yes |
| MongoDB | yes (fields are sampled) | page, sort | estimated (exact for a view) | `find` and `aggregate` | `database` | no | no | no | yes |
| Redis | yes (keys; describe adds type, TTL, size) | cursor, no sort | exact | no | `request` | no | no | no | yes (no per-key rows) |
| Elasticsearch | yes (indices; describe reads the mapping) | page, sort | exact (`_count`) | `_search` requests | `request` | no (one search can answer two sets) | no | no | yes |

The Node and .NET servers declare the same, except that on Node the SQLite source is `cancel: request` (Node's SQLite driver cannot interrupt a running statement, so the server stops waiting); here it is `database`. A third-party provider declares only what it has.


### Relations and access

Two read operations for a diagram of how the objects relate and for what the connection's database account may do. Both
need `data:query` and the source's own permissions, count as one query against the source's rate limit, are audited
(`data_relations`, `data_access`) and stop at the source's timeout. A source whose provider cannot answer, or that switches the
capability off with the option `relations=False` or `access=False`, answers 400 `not_supported`.

`GET /relations?source=&namespace=&q=&limit=` answers (`total` is how many objects matched `namespace`, `q` and `allowed_objects` before `limit` cut the list, so a client can say "first 200 of 612" without a second request)

```
{ source, truncated,
  objects:   [ { name, namespace?, label, type, fields: [ { name, type, key?, nullable? } ], moreFields? } ],
  relations: [ { name?, from: { object, fields }, to: { object, fields }, onDelete?, onUpdate? } ] }
```

`objects` are named exactly as `/objects` names them, so a node opens the object's tab. The provider reads its catalog with
one query per kind of thing (tables with columns, keys, foreign keys), never one per object. The server then keeps the
objects `allowed_objects` allows and that `namespace` and `q` match, at most `limit` of them by name, the order `/objects` uses
(`truncated: true` when more exist), and lists at most 60 fields per object (key fields are kept first, the rest is
counted in `moreFields`). Masked and dropped columns are left out of `fields`, and a relation is listed only when both its
ends are listed and none of its fields is masked or dropped. A composite key keeps its fields in order; `onDelete` and `onUpdate`
are `no action`, `restrict`, `cascade`, `set null` or `set default`. Only the SQL engines have relations (SQLite, PostgreSQL,
MySQL, SQL Server); MongoDB, Redis and Elasticsearch declare none.

`GET /access?source=&q=&page=&size=&refresh=` answers who the source connects as and what that account may do:

```
{ source, account: { name, host?, database?, superuser? }, roles?, server: { product, version },
  readOnlySource, summary: { read, write, ddl, admin }, objects: { items: [ { object, namespace?, privileges } ], total },
  grants?, notes }
```

`summary.read` and `summary.write` are `all`, `some`, `none` or `unknown` (`unknown` when a catalog call failed: the call's
failure is a note, not an error), `ddl` and `admin` are `yes`, `no` or `unknown`. Each provider says in its README how it decides them from the
engine's real privileges. `readOnlySource` repeats the source's own `readOnly`, so a page shows both layers; a note says
when the source is read-only although the account may write. `objects` lists only the objects `allowed_objects` allows and
that the account has a privilege on, named as `/objects` names them, paged and searched by `q` (the summary is about all
allowed objects). The answer is kept 60 seconds per source (`refresh=true` reads again).

Who sees what: `data:query` gets the summary, the account and the objects. `grants` (the engine's own statements or
documents, such as `SHOW GRANTS`, `ACL GETUSER`, the ACL entries of PostgreSQL) and `roles` are sent only to a caller with
`data:manage`; they are left out otherwise, and the answer then says `grantsHidden: true` when the account has roles or grants
(absent when there is nothing to hide, so a client can tell "hidden" from "none"). A trusted in-process caller and an open
server (no user permissions) get both. The MCP tools `data_relations` and `data_access` follow the same rules and answer the same fields.


### Cancel

`POST /cancel` stops a running request by the `requestId` the client sent with it (`/execute`, `/explain`, browse and
export take one). A client that disconnects before the answer ended stops its request too: `/execute`, `/explain`,
browse, count and `/export` pass an abort signal to the provider. A stopped run answers `errorCode: 'cancelled'`, a run
past its timeout `timeout`. The capability `cancel` tells what stopping does: `database` means the provider cancels
the query on the database (PostgreSQL `pg_cancel_backend`, MySQL `KILL QUERY`, SQLite `interrupt()`, and so on), `request` means the server
stops waiting and abandons the work (Redis, for example, which cannot interrupt a running command); the SQLite source is `database`: it runs in a thread and stops the statement with `Connection.interrupt()`. The
requests that are running are kept in the memory of one server process. With several copies of the server behind a
proxy, `/cancel` can reach another copy and answer 404, so clients abort their own request first: the copy that runs
the query sees the disconnect and stops it. Behind a proxy that hides a disconnect, cancel may only stop the waiting.
A 404 from `/cancel` is not an error for a client.

### Export

`POST /export` streams the rows as a download. The server checks the request first (permissions, objects, read-only
rules, one statement) and sends the status line and headers only when the first rows, or a successful empty result,
are ready, so a refusal is still a JSON error with its status (the answer then has `Content-Type: application/json`
and no `Content-Disposition`). A failure after the first rows ends the stream and drops the connection, so the client
sees a broken download and not a silently short file. Headers: `Content-Type` (`text/csv; charset=utf-8`,
`application/json` or `application/x-ndjson`), `Content-Disposition: attachment; filename="<source>-<yyyyMMdd-HHmmss>.<ext>"`
(UTC; the source name keeps only letters, digits, `-` and `_`), `X-Qcli-Export-Max-Rows` (the source's `export_max_rows`)
and `Cache-Control: no-store`. The export stops at `export_max_rows` rows, so a client that received exactly that many
knows there may be more. The column policy applies, and the audit log gets a `data_export` entry.

Only a query that reads can be exported, on every source, whatever its `read_only`: a statement that writes (an
`INSERT ... RETURNING`, an `UPDATE`, a MongoDB `insertOne`) answers `errorCode: 'not_supported'` with "Only a query that
reads can be exported", and a text of several statements answers `single_statement`; both are a JSON body, not a file.

- CSV: RFC 4180 with a UTF-8 byte order mark, a header row and `\r\n` line ends. A null is an empty field, objects and
  arrays are JSON text, bytes are their base64 text. Spreadsheet injection guard: a text cell that starts with `=`,
  `+`, `-`, `@`, a tab or a carriage return is written with a single quote in front (`'=1+1`), so a spreadsheet shows it
  as text and does not run it as a formula. A text that is a plain number (64-bit integers and decimals travel as
  strings) is left as it is. A result with no rows is only the byte order mark. CSV cannot change its columns midway:
  the header is fixed by the first chunk, and a value for a column that is not in it is dropped (the export still
  succeeds). CSV takes its columns from the first 500 rows; use JSON or NDJSON for documents with varying fields.
- JSON: one array with one object per line. Rows that are arrays become objects keyed by column name; a repeated name
  gets the suffix `_2`, `_3`. The keys of each row are its own, with no fixed column list, so a field that first
  appears in a later chunk is exported. An empty result is `[]`.
- NDJSON: one such object per line, keyed the same way.

### Bounded reads

The row cap bounds what the server reads from the database, not only what it returns, so a result is never read into memory in full
(`truncated: true` says the cut). A source without `max_rows` returns at most 1000 rows to the API and MCP. A trusted call from a
plugin (the reports plugin through the data explorer service) is not capped unless the source or the call sets `max_rows`, except on
MongoDB, which keeps its default of 1000 rows for every caller. What each engine does:

| Engine | How a read is bounded |
|---|---|
| PostgreSQL | a server-side cursor or, for a statement a cursor cannot wrap (`INSERT ... RETURNING`, a data-modifying `WITH`, `SELECT ... INTO`, `EXPLAIN`, `SHOW`), a portal that answers `max_rows + 1` rows, with its effects complete; browse `LIMIT`, export in chunks of 500 on a cursor |
| MySQL | an unbuffered cursor read with `fetchmany`; the connection is dropped after `max_rows + 1` rows; browse `LIMIT %s OFFSET %s` |
| SQL Server | `fetchmany(max_rows + 1)` per result set; the rest of a lone `SELECT` is cancelled, any other batch is read to its end and the rows past the cap are dropped, so later statements still run; browse `OFFSET`/`FETCH`, export in chunks of 500 |
| SQLite | `fetchmany(limit)` in a thread, `Connection.interrupt()` on cancel; export in chunks of 500 |
| MongoDB | `find` and `aggregate` read `max_rows + 1` documents (`_read_up_to`); `limit` and `skip` on browse; `maxTimeMS` on every command, writes included |
| Redis | commands rewritten or clamped (below); a string is read as `GETRANGE 0 1048575` (1 MiB) and flagged `truncated` with a message; `HGET` and `HMGET` refuse a field over 1 MiB; `XREAD BLOCK` is refused and `XREAD` reads at most 20 streams |
| Elasticsearch | an explicit `size` is lowered to `max_rows + 1`; the window is 10,000; an answer is parsed up to 64 MiB (the client library has read the whole body by then, so this bounds parsing and rows, not the memory the transport holds); an export uses a point in time and `search_after` in chunks of 500 and drops `scroll` and `aggs` |

An export is bounded by `exportMaxRows` (`ExportMaxRows`). Redis commands that could answer without limit are rewritten to cursor forms or clamped: `HGETALL`, `HKEYS` and `HVALS` run as `HSCAN`
loops (`COUNT 1000`) until the cap, `SMEMBERS` as `SSCAN`, `KEYS <pattern>` as `SCAN MATCH` (at most 2000 steps), `LRANGE`, `ZRANGE`
and `ZREVRANGE` get a stop of at most the start plus the cap (negative indexes are resolved with `LLEN` and `ZCARD`), `ZRANGEBYSCORE`,
`ZREVRANGEBYSCORE` and `ZRANGEBYLEX` get `LIMIT 0 <cap + 1>`, `XRANGE`, `XREVRANGE` and `XREAD` get `COUNT`, the `COUNT` of a scan is at
most 10,000, `SRANDMEMBER` is clamped and a `LPOP` or `RPOP` with a count above the cap is refused. A batch of statements that fails
or is cut reports every statement that did not run (see "Execute"). Every POST body is limited to 1 MB (413), and a query text to
100,000 characters.

### Saved queries

Named queries a person keeps on the server, private by default and optionally shared with everyone who may use the
source. Routes (under `/api/qcli/data-explorer`, each needs `data:query` like every route there):

| Route | Answer |
|---|---|
| `GET /saved-queries?source=&q=&scope=mine\|shared\|all&page=&size=` | `{ items, total }` (page from 1, size 1 to 100, default 20; scope default `all`) |
| `GET /saved-queries/{id}` | the query, or 404 |
| `POST /saved-queries` `{ name, description?, source?, language?, query, parameters?, shared? }` | 201 with the query |
| `PUT /saved-queries/{id}` the same fields plus `version` | 200, 404, or 409 `{ error, current }` when the stored version differs |
| `DELETE /saved-queries/{id}` | 204, or 404 |

A saved query is `{ id, name, description, source, language, query, parameters?, shared, ownerId, ownerName, createdAt,
updatedAt, version }`. `source` is a source name or `null` for any source of its `language`.

- **Who sees what.** A caller sees their own queries, the shared queries of sources they may use (the source's
  `required_permissions`), and shared any-source queries of a language for which they may use at least one source.
  `scope=mine` is their own only, `scope=shared` the shared ones (their own included). `source=<name>` narrows to that
  source plus the any-source queries of its language. `q` is a case-insensitive substring of name and description.
  The order is name (case-insensitive), then `updatedAt` newest first. A query the caller may not see answers 404 on
  GET, PUT and DELETE, never 403, so its existence is not revealed.
- **Who writes.** A private query is changed and deleted by its owner only; saving one needs only `data:query`.
  Saving a shared query, changing any field of a shared query, deleting one, and switching `shared` on or off need the
  permission `data:manage` (403 `forbidden` for a query the caller can see). The owner never changes on update.
  `version` starts at 1 and grows by 1 with every update; an update with another version is a 409 that carries the
  current query and changes nothing.
- **Sources that went away.** A query of a source that is no longer registered stays stored, keeps its source name,
  and is listed for its owner and, when shared, for callers with `data:manage`.
- **Validation (400).** `name` 1 to 120 characters after trimming, `description` at most 500, `query` required and at
  most 100,000 characters, `parameters` an object of at most 20,000 characters of JSON, `source` a source the caller
  may use. `language` is required when `source` is `null` and must be a language of one of the server's sources; with a
  `source` it comes from that source and a different one sent by the client is ignored. `ownerId`, `ownerName`, `id`,
  `version` (on create) and the timestamps are never taken from the client. An owner keeps at most 500 saved queries.
- **Open server.** Without sign-in everything is allowed and the owner is `anonymous` (`ownerName` empty).
- **Audit.** Create, update and delete write a `data_saved_query` entry with the id, name, `shared` and the action;
  never the query text. Refused writes are not audited. Saving does not count against a source's query rate limit.

`data:manage` is declared with `data:query` (group Data). The administrator group (`*`) and any group with `data:*`
hold it; no other default group does. Setting `savedQueries` of the plugin picks the store:

| Value | Store |
|---|---|
| `auto` (default) | `database` when the setting `database` names a database of the databases plugin, else `json` |
| `json` | one file, `<plugin data dir>/saved-queries.json`, rewritten through a temp file and a rename after each change; one server process owns it; a corrupt file is renamed to `saved-queries.corrupt-<timestamp>.json` and the store starts empty (one warning) |
| `database` | a table of the named database (`QcliDataExplorerSavedQueries`, made by the databases plugin's migrations, source `qcli-data-explorer`; PostgreSQL, MySQL, SQL Server, SQLite); an update is `UPDATE ... WHERE Id = ? AND Version = ?`, so a lost race is a conflict |
| `memory` | in memory, lost on a restart |
| `off` | no saved queries: the routes answer 404 and `capabilities.savedQueries` is `false` |

The plugin shares the store as the service `data-explorer.saved-queries`, which the server's routes read; the engine
used without the plugin entry has no store (capability `false`, routes 404). `GET /sources` reports
`savedQueries` (the server has a store) and `manageSavedQueries` (the caller holds `data:manage`, or the server is open).
With `database` named, the databases plugin must be loaded; if it is not, the saved query routes answer 500 with the
reason and nothing is written to a file instead.

### What a provider can implement

Every method below is optional: a provider that implements none of them keeps working through `execute_async` and
`get_schema_async`, and the executor fills in what it can.

| Provider member | If it is missing |
|---|---|
| `capabilities` | Derived from the methods the provider has; `cancel` is `'request'` |
| `list_objects_async(request, context)` | Objects come from `get_schema_async` (name, namespace, type), filtered by `q`, sorted by name and paged; no schema means `objects: false` |
| `resolve_object_async(name, context)` | The executor looks the name up in `list_objects_async` (asked with `q` = the name) or in the schema |
| `describe_object_async(object, context)` | Fields from the schema entry, no indexes, references or properties |
| `browse_object_async(object, request, fields, context)` | `not_supported`, capability `browse: false` |
| `count_object_async(object, context)` (returns `(count, estimated)`) | `not_supported`, capability `count: false` |
| `explain_async(context)` | `not_supported`, capability `explain: false` |
| `execute_batch_async(context, statements)` | A script of several statements answers `single_statement`. To report a failure after some statements, raise an error whose `results` holds the sets that completed |
| `export_rows_async(context, on_rows)` | One `execute_async` with `max_rows` set to `export_max_rows`; export by object needs `browse_object_async` |
| `list_relations_async(request, context)` | `not_supported`, capability `relations: false` (the executor filters the provider's answer by the source's allowed objects and hidden columns) |
| `describe_access_async(request, context)` | `not_supported`, capability `access: false` (the executor pages the objects, caches the answer for 60 seconds and removes `grants` and `roles` for a caller without `data:manage`) |

A provider should read at most `context.max_rows + 1` rows (the executor cuts the rest and sets `truncated`), honour
`context.signal` (an `asyncio.Event`) as far as its driver allows, and name the type of each column in `column_types`. SQL rows travel as
arrays with `columns`, so two columns with the same name keep both values. Integers beyond 2^53 and decimals travel as
strings, dates as ISO 8601 text and bytes as `{ "$binary", "size" }`.

### MCP tools

With the MCP endpoint on (`/api/qcli/mcp`), every operation above is a tool. They call the same functions as the `data`
server command (`DataExplorerFacade`: the input rules, limits and confirmation logic exist once), over the same executor and saved
query service as the routes, as the same caller, so permissions, the source's rules, masked columns, rate limit and audit
are the routes'. Every tool needs `data:query` (an API token's scopes decide who sees them). An answer is the route's
answer as structured JSON (a big integer stays a string); a failure is a tool error whose structured content has `error`
and, when there is one, `errorCode`. The definitions (names, descriptions, input schemas, annotations) are shared with the
Node and .NET servers in `docs/superpowers/specs/mcp-data-tools.json` of the web-cli repository (`tests/fixtures/mcp-data-tools.json`
here; `UPDATE_MCP_FIXTURE=1 pytest tests/test_data_explorer_mcp_tools.py` rewrites it).

| Tool | Does | Annotation |
|---|---|---|
| `data_sources` | The sources with `kind`, `terms`, `capabilities`, `readOnly`, `maxRows` | read-only |
| `data_schema` | Tables and columns of a source | read-only |
| `data_query` | Runs a query or script (`parameters`, `statement`, `requestId`, `confirmationToken`) | destructive |
| `data_objects`, `data_describe`, `data_browse`, `data_count`, `data_explain` | `/objects`, `/objects/describe`, `/objects/browse`, `/objects/count`, `/explain` | read-only |
| `data_relations`, `data_access` | `/relations`, `/access` (`grants` and `roles` need `data:manage`) | read-only |
| `data_cancel` | Stops a running request by `requestId` | none |
| `data_export` | Rows of a query or object as text (`csv`, `json`, `ndjson`), at most `maxRows` (default 1000, up to 10000) and the source's export limit; needs the source's `export_permissions` | read-only |
| `data_saved_list`, `data_saved_get` | Saved queries the caller may see | read-only |
| `data_saved_create`, `data_saved_update`, `data_saved_delete` | Save, change (with `version`; a `version_conflict` error holds the current query) and delete; `shared` and every change to a shared query need `data:manage` | update and delete: destructive |
| `data_saved_run` | Runs a saved query by `id` or `name` with parameter values (they replace the saved defaults) | destructive |

The saved query tools are listed only when the server keeps saved queries. **A tool never runs a statement that changes data
unasked**: `data_query` and `data_saved_run` always ask the executor for a confirmation, so the first call answers (not as an
error) `success: false`, `errorCode: "confirmation_required"` and `confirmation.statements`, with a text that starts
`NOT EXECUTED`, and runs nothing. The answer holds `confirmation.token`: only the same call with that `confirmationToken` (single use, 5 minutes), after the person agreed, runs it. `confirmed` stays in the schema as deprecated and is ignored. A call stops its query when the client goes away.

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
| `max_rows` | `int` | `1000` for the API and MCP | Maximum rows returned per query (excess rows are cut and the result says `truncated: true`). A trusted run through the `data-explorer` service, used by reports, has no cap unless the source or the run sets one (MongoDB keeps 1000 for every caller) |
| `timeout` | `int` | `30000` | Query timeout in milliseconds |
| `required_permissions` | `list[str]` | -- | Permissions the caller needs besides `data:query`; other callers do not see the source (ignored on an open server) |
| `read_only` | `bool` | `True` | Only queries that read are accepted, and SQL providers run them in a read-only transaction. Set `False` for a source that must write |
| `allowed_objects` | `list[str]` | all | Glob patterns of the tables, collections, Redis keys or indices the source shows and accepts |
| `mask_columns` | `list[str]` | -- | Glob patterns of columns/fields whose values are shown as `***` |
| `drop_columns` | `list[str]` | -- | Glob patterns of columns/fields removed from results and the schema |
| `audit` | `bool` | `True` | Writes a `data_query` entry to the server's audit log for every execute |
| `rate_limit` | `DataExplorerRateLimit(max_queries, window_seconds)` | -- | Executes allowed per caller and window; more answer 429 |
| `export_permissions` | `list[str]` | -- | Permissions needed to export (`canExport` in `/sources`). `POST /export` enforces them: 403 without |
| `export_max_rows` | `int` | `100000` | Most rows an export delivers (sent up front in `X-Qcli-Export-Max-Rows`) |
| `kind` | `str` | from `language` | What the source holds (`relational`, `document`, `keyvalue`, `search`, `other`); the Console picks its tree and actions from it |
| `terms` | `DataExplorerTerms(object, field, namespace=None)` | from `kind` | What the source calls its objects and fields (`table`/`column`, `collection`/`field`, `key`, `index`); a SQL source with the dialect `postgres` or `mssql` also names the namespace `schema` |
| `relations` | `bool` | `True` | Set `False` to switch the relations diagram off on a source whose provider can list relations |
| `access` | `bool` | `True` | Set `False` to switch the access report off |
| `dialect` | `'postgres' \| 'mssql' \| 'mysql' \| 'sqlite'` | -- | The SQL dialect of a `sql` source (set by the Postgres, SQL Server, MySQL and SQLite plugins; listed in `/sources`) |
| `fix_name_case` | `bool` | `True` | A read-only SQL query failing on an unquoted name that differs only in case runs again with the name quoted as the schema spells it (`executedQuery` in the result); off: only a hint is added to the error |

Over HTTP the options keep the camelCase names of the other servers (`readOnly`, `canExport`, `errorCode`).

### Restrictions: a filter over query text, not a security boundary

`allowed_objects`, `mask_columns`, `drop_columns` and `read_only` are a best-effort filter over query text. They are **not a security boundary**: a database has more ways to name a table, a column or a value than any checker reads, and what the checks cannot read they cannot stop. Keep data that must stay hidden out of the database account's reach: column grants, views that leave the columns out, a read-only login. Everything below describes what the filter does, not what it guarantees. The same is true of `masking="results"` (only a result column whose name is a rule is masked or dropped, so an alias or an expression returns the real value) and of `masking="off"` (no rule applies at all).

#### What strict mode accepts

On a SQL source with `allowed_objects`, or with `mask_columns` or `drop_columns` in `strict` masking (the default), the checks accept only the texts their recogniser can parse. That is a best-effort filter over text, not a guarantee: engines differ in how they read names and tokens (collations, words that are both keywords and column names, operators), so a text the recogniser reads one way an engine may read another, and the filter is not a security boundary. One small grammar reads the whole text under every reading of the source's dialect (a source with no `dialect` must pass the grammar of all four, so give every source its dialect: the plugins do); whatever it cannot follow is refused with `cannot follow <construct> at position N (expected ...)` and runs nowhere. Accepted:

- **One statement** (a trailing `;` is fine): `SELECT`, `WITH [RECURSIVE] ... SELECT`, `VALUES`, `UNION [ALL]`, `INTERSECT`, `EXCEPT` and parenthesised queries (a text that starts with `EXPLAIN` or `ANALYZE` is refused: the explain operation, which never runs the statement, is the way to a plan); on a writable source also `INSERT`, `UPDATE` and `DELETE` (their target must be allowed, their subqueries and `RETURNING`/`OUTPUT` items follow the rules below). A second statement, a data-modifying CTE, `SELECT ... INTO`, `FOR UPDATE`, `FOR JSON`/`FOR XML`, `SHOW`, `DESCRIBE`, `TABLE x`, `COPY` and any DDL or `MERGE` that holds a query are refused (statements that hold none, such as `CREATE TABLE t (...)`, keep their separate checks).
- **FROM**: tables `[catalog.][schema.]name` (at most three parts, plain or quoted, each read as the engine resolves it), CTE names and subqueries with an alias, each with an optional alias; `[INNER|LEFT|RIGHT|FULL [OUTER]|CROSS] JOIN` with `ON`, `USING (columns)` and `NATURAL JOIN` (not on a source that masks columns); SQL Server `CROSS|OUTER APPLY (subquery) alias`, `WITH (hint, ...)` and one hint in parentheses from a fixed list (`NOLOCK`, `READUNCOMMITTED`, `ROWLOCK`, ...), join hints after a join type (`INNER HASH JOIN`, `LEFT OUTER LOOP JOIN`, `MERGE`) and a closing `OPTION (RECOMPILE, MAXDOP n, FAST n, MAXRECURSION n, FORCE ORDER, KEEP PLAN, HASH|MERGE|CONCAT UNION, HASH|ORDER GROUP, HASH|LOOP|MERGE JOIN, ...)` from a fixed list; MySQL `FROM DUAL`, index hints and `PARTITION (...)`; `FOR SHARE [OF t] [NOWAIT|SKIP LOCKED]` (PostgreSQL, MySQL) and MySQL `LOCK IN SHARE MODE` (a read-only source still decides whether a locking read may run); PostgreSQL and MySQL `LATERAL (subquery) alias`; PostgreSQL and SQL Server `TABLESAMPLE`; SQLite `INDEXED BY`. Refused: function calls (`generate_series(...)`, `OPENROWSET(...)`), `VALUES`, `ONLY`, `PIVOT`, `FOR SYSTEM_TIME`, an alias column list (`AS x(a, b)`), linked-server names of four parts, `##global` temporary tables.
- **Expressions** (select items, `WHERE`, `ON`, `GROUP BY`, `HAVING`, `ORDER BY`, `LIMIT`/`OFFSET`/`TOP`, window clauses): operators, literals, parameters, function calls (also `DISTINCT`, `ORDER BY`, `FILTER`, `WITHIN GROUP`, `OVER (...)`), `CASE`, casts in each dialect's syntax, `BETWEEN`, `IN`, `EXISTS`, `ANY`/`ALL`, `LIKE`, `IS [NOT] DISTINCT FROM`, `COLLATE`, `AT TIME ZONE`, subscripts, array and JSON operators, subqueries anywhere. Typed literals (`date '2020-01-01'`, `uuid '...'`, `interval '1 day'`) and prefixed strings (`N'x'`, `X'41'`, `B'01'`, `E'x'`, `_utf8'x'`) are read only in the dialects that have the form (verified live: PostgreSQL has the typed ones, MySQL only `DATE`, `TIME` and `TIMESTAMP`; SQL Server and SQLite none); elsewhere `date 'x'` is the column `date` with the alias `'x'`. A word an engine can read as a column although SQL takes it for a constant (`user`, `unknown`, `true`, `localtime`, `current_role`, `value`, ..., per dialect) is a column mention where the engine reads it as one. On PostgreSQL `@` is the prefix operator "absolute value", so `@id` reads the column `id`; `@name` is a parameter only when `name` is in the request's `parameters` (the binder rewrites exactly those to `$n`). T-SQL `$IDENTITY`, `$ROWGUID` and `$action` are refused. Refused: a cast to `regclass` and the other `reg*` types (quoted or not), `IN <table>` (SQLite), typed literals the checks do not know, ODBC escapes.
- **Names** match `allowed_objects` the way the engine resolves them (verified on live servers): a pattern with a dot matches a name of as many parts, `*` never crosses a dot, a pattern without one matches the last part (a table of that name in any schema or database). PostgreSQL folds an unquoted name to lower case and compares a quoted one exactly (`"Users"` is not `users`); MySQL compares exactly (table names are case-sensitive on Linux); SQL Server and SQLite ignore ASCII case, and SQL Server ignores spaces at the end of a name. A wildcard pattern (`*`, `c*`, `sys.*`) never allows a system catalog or information schema (`sys.*`, `information_schema.*`, `pg_catalog.*`, `pg_*`, `mysql.*`, `performance_schema.*`, `sqlite_*`, SQL Server's `sysobjects` family): they need an exact entry (`sys.columns`).
- **Non-ASCII names are refused.** On a restricted source an identifier (quoted or not, in any position: column, table, alias, function) that holds a character outside printable ASCII is refused in every dialect, with a message that names it (`Names with non-ASCII characters cannot be checked on a restricted source; this source restricts what may be read`): SQL Server's collations read small capitals, `ß`, `æ`, `œ`, `þ` and thousands of ignorable code points as plain letters, and other engines fold in their own ways, so a rule by spelling cannot tell what the engine resolves. A rule may itself spell a name with such characters (`mask_columns=["prénom"]`): exactly that name, code point for code point with no folding, is then accepted and treated per the rule. **Cost:** a source whose schema uses non-ASCII table or column names must list each such name exactly in its rules, or use `masking="results"` (which never refuses text), or no restriction. Identifiers longer than the engine keeps (PostgreSQL 63 bytes, which it cuts silently; MySQL 64 characters; SQL Server 128) are refused too.
- **Aliases are names too.** A select-item alias, table alias, derived-table alias or CTE name equal to a masked or dropped column's name is refused on a source that masks.
- **Limits**: nesting (parentheses, subqueries, calls, `CASE`) deeper than 64 steps is refused instead of read (each nested call counts two); the text may be at most 100,000 characters, and reading it takes time linear in its length.
- Function lists stay deny-lists (see below), and views and functions are the documented limit: a function or view named in an accepted query reads what it reads.

### Read-only sources

Sources are read-only unless they set `read_only=False`. The server checks each query before the provider runs it:

- SQL: statements starting with `SELECT`, `WITH`, `EXPLAIN`, `SHOW`, `DESCRIBE`, `VALUES` or `TABLE`, without write keywords (comments and strings ignored, as MySQL, Postgres, SQL Server and SQLite each read them: a query must pass under every reading; a word counts only in statement position and only for its own dialect, so a column named `backup` is fine). `COMMIT`, `ROLLBACK`, `DENY`, `EXECUTE AS`, `REVERT` and `SETUSER` count as writes (SQL Server runs statements without `;`), a hidden second statement (MySQL `/*! ... */`) is refused, and a carriage return not followed by a newline is refused (`end lines with \n or \r\n`).
- Functions that reach outside the query are refused on every read-only source: `pg_sleep`, `SLEEP`, `WAITFOR`, the PostgreSQL `dblink` family, `OPENQUERY`, `OPENROWSET`, `set_config` and the like. On a source with allowed objects or masks, so are functions that run query text (`query_to_xml`, `sp_executesql` and the like).
- MongoDB (`shell` or `json` language): `show collections` or `db.<collection>.find|findOne|countDocuments|estimatedDocumentCount|distinct|aggregate(...)` without `$out`/`$merge`.
- Redis: read commands only (`GET`, `HGETALL`, `LRANGE`, `KEYS`, `SCAN`, ...).
- Elasticsearch: `GET`/`HEAD`, or `POST` to `_search`, `_count`, `_msearch`, `_mget`, `_field_caps`, `_validate/query`.
- Other languages are refused unless the provider sets `read_only_queries = True` (it can only read).

A read-only source refuses every `SET` and `DECLARE`, also one that only sets its own `@name` variables (they are not a read: only a statement that starts with `SELECT`, `WITH`, `EXPLAIN`, `SHOW`, `DESCRIBE`, `VALUES` or `TABLE` passes).

The SQL providers also run the query in a read-only transaction (SQLite `PRAGMA query_only`, Postgres `BEGIN READ ONLY`, MySQL `SET SESSION TRANSACTION READ ONLY` and then `START TRANSACTION READ ONLY` (a DDL statement or `COMMIT` ends a transaction by an implicit commit, so the session is made read-only first; the statement check is the first layer and this the second), SQL Server a transaction that is always rolled back). The statements of a script run one after the other in one transaction. Postgres sends each statement as a prepared statement, which refuses a second statement the checks did not see. MySQL's driver would run several statements in one text, so the connection does not allow them and a hidden second statement is refused (`Read-only source: run one statement at a time`); SQL Server runs a whole batch, so there the server's statement checks are the guard (a statement after a `COMMIT`, or DDL, which MySQL commits implicitly, would escape the transaction).

`allowed_objects` and the read-only check are a convenience filter. Give the source a database account that can only read what staff may see: that account is the real boundary. `allowed_objects` reads every item of a SQL `FROM`/`USING` list, `db..table`, `DESCRIBE`/`EXPLAIN <table>` and CTE names only where they are in scope; MongoDB `$lookup`, `$graphLookup`, `$unionWith`, `$out` and `$merge` collections; Elasticsearch indices from the path (a body naming `index` or `_index` cannot be told); Redis keys split as the provider splits them. A query whose objects cannot be told is refused.

### Writable sources

A source that must change data sets `read_only=False`. Everything else still applies: allowed objects, masks, the rate limit, the timeout, the row cap and the audit. A request that holds a statement that changes data is answered with `confirmation_required` and the statements (with the rows each would touch, counted without running it) with a `confirmation.token` until the client repeats it with that `confirmationToken` (see "Confirming a write"): the Console, the web CLI and the MCP tools all do this.

What counts as a write: `INSERT`, `UPDATE`, `DELETE`, `MERGE`, DDL and the other statements that change data or settings. A statement that only assigns or declares the statement's own `@name` variables (`SET @x := 2`, `SET @a = 1, @b = 2`, `DECLARE @x int`) is as severe as its values, so it needs no token when they only read (`SET @x = sleep(1)` stays a write, and so does `SET @x := 2; DELETE FROM t`, which has one token for the whole text). Every other `SET` is a write: `SET GLOBAL`, `SET SESSION`, `SET ROLE`, `SET IDENTITY_INSERT`, `SET NOCOUNT`, `@@x`, `SET @x += 1`, `SET @x = 1, GLOBAL y = 2`, a PostgreSQL setting, also in a script (`SELECT 1; SET GLOBAL x = 1`). A `SELECT` that calls a function the checks list as reaching outside the query or holding the connection (`pg_sleep`, `SLEEP`, `WAITFOR`, `set_config`, `nextval`, advisory locks, `dblink`, `pg_terminate_backend` and the like), or that ends in `FOR UPDATE`, is asked about as a possible write (kind `other-write`, no object, no row estimate). A function that is not on the list, a user-defined one included, counts as a read. A write answers `affectedRows` and no rows, a script runs in one transaction that is rolled back when a statement fails, `/export` and `/explain` never run a write, and `INSERT ... SELECT` into an allowed table can still move data around (see "What these checks cannot stop"). Prefer a database account that may write only the tables the source is for.

```python
builder.add_data_explorer_provider(
    provider,
    DataExplorerProviderOptions(
        name="crm",
        description="CRM database",
        read_only=False,                       # the source may write; the account is the real boundary
        required_permissions=["data:crm"],     # only people with this permission see the source
        allowed_objects=["public.*"],
        max_rows=500,
        timeout=15000,
    ),
)
```

### Masked columns

`mask_columns` and `drop_columns` match the column names of the result. In `strict` masking (see "What strict mode accepts") a masked or dropped column may appear in a SQL text only as **a plain item of the outermost select list**: its own name, optionally qualified (`SELECT email`, `SELECT u.email, name`, `SELECT [email]`, `SELECT TOP (10) email`), with no alias. `*` and `alias.*` are allowed as a complete item of that list (nothing before or after within the item). A text that uses a masked column any other way, or that the recogniser cannot read, is refused before the query runs (this is a filter over spelling, not a guarantee: see above) with `errorCode: 'masked_column'` and a message that says where the column stood and what to change (`Masked column 'email' can only be selected by its own name: it is in WHERE. Select it as a plain item of the outermost SELECT list, without an alias, ...`):

- an alias or a computation (`SELECT email AS e`, `upper(email)`, `email || ''`, a cast, a method such as `email.value(...)`, a subscript), and an alias that is itself a masked name (`SELECT id AS email`);
- any other clause: a filter, sort, group or join on it (`WHERE email = ...`, `ORDER BY email`, `USING (email)`, a window clause), a subquery, CTE or derived table that names it, `UNION`/`EXCEPT`/`INTERSECT`; a positional `ORDER BY 2`, `GROUP BY 2` or `DISTINCT ON (2)` that points at it (also `+2`, `(2)`, `2 COLLATE x`, and any numeric expression when the list holds a masked item), and any positional one after a `*` (the position is not known);
- a whole row used as a value: `*` or `alias.*` anywhere but as a complete item of the outermost select list (so not in a cast, an operator, `ARRAY[...]`, a comparison, a subquery, a CTE, a derived table or a set operation; the only other places are the whole argument of `count(*)` / `count(alias.*)` and the lone `*` or `alias.*` item of the select list of an `EXISTS (...)` subquery, where nothing is applied to it), and a bare table or alias name used as a value, quoted or not (`SELECT u FROM users u`, `row_to_json(u)`, `SELECT "x"::text FROM users "x"`): `'u' is a whole row and this source masks columns: select its columns by name`;
- `NATURAL JOIN`, a column alias list (`FROM t AS x(a, b)`, `WITH r(n) AS ...`), `FOR XML` and `FOR JSON`, `SELECT ... INTO` and `CREATE ... AS SELECT`;
- JSON operators and functions (`->`, `->>`, `#>>`, `@>`, `JSON_VALUE`, `json_extract`, `jsonb_*`, `OPENJSON`, ...) anywhere in the text: a string holding a JSON object is masked by key only when the whole value is selected (`SELECT profile`), and the checks cannot know which column holds JSON, so they refuse the operators and functions that would extract a key (any other function over a JSON column, a cast to text with a text function, still returns what it returns: see below);
- a Unicode-escaped name (`U&"..."`).

A browse or an object listing never sorts by a masked column or by the parent of a masked document field (`masked_column`: the order of the rows would give away what the mask hides), and `describe` leaves the `sql` and `definition` properties out when columns are dropped or masked. A result that names a selected masked column under another name (SQL Server `FOR JSON`) is withheld with the same error. Other languages (MongoDB, Redis, Elasticsearch) mask by field name only; on Elasticsearch a wildcard in a field name, a `q` that names a masked field, a path of more than 32 parts and a `+field` sort are refused; a string holding a JSON object or array (a JSON column, an Elasticsearch answer) is masked like a document. This is still a filter on the query text: keep data that must stay hidden out of the database account's reach (a view, column grants).

What counts as an alias on a masked column is every form the databases accept, not only `AS`: `email x`, `email AS x`, `email 'x'` (SQL Server, MySQL and SQLite read a string after a name as its alias), `email "x"`, `email [x]` (SQL Server, SQLite), `` email `x` `` (MySQL, SQLite), and the T-SQL `x = email`, `'x' = email`, `[x] = email`; the grammar reads each of them as an alias, so the item is not a plain mention. A mention with spaces at the end of its name (`"email "`) is the same name (SQL Server ignores them). On PostgreSQL a row used by functional notation (`u.quote_literal`, `u.to_jsonb`, `u.concat`: `quote_literal(u)` is the whole row as text) is refused: the names of the PostgreSQL core functions that take a row are refused after `<alias>.`, a column of the same name is refused too without the schema, write it quoted.

#### Masking modes

`masking` on the source options chooses what a source does with `mask_columns` and `drop_columns` (an unknown value is a configuration error, `ValueError` when the source is registered; `GET /sources` and the MCP `data_sources` tool report the effective mode of a source that has rules):

| Mode | Query text | Result columns |
|---|---|---|
| `"strict"` (default when the source has rules) | refuses what the checks cannot follow (everything above) | masked or dropped by name |
| `"results"` | never refused because of a mask or drop | masked or dropped by name, in every operation (execute, browse, export, describe, relations, MCP) |
| `"off"` | never refused | rules ignored (kept in the configuration, not applied) |

`"results"` is a convenience, not protection: an alias or an expression returns the real value (`SELECT email AS e` shows it), and a browse sort or a filter on a masked column is allowed and its order leaks (the values still come back masked). Browse `sort` and `fields` on a masked column are refused in `"strict"` only. `allowed_objects` and read-only are separate and unaffected by the mode.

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

### What these checks cannot stop

The checks read query text and every list they use is a denylist: it misses what extensions and later versions of
a database add. What they cannot see, they cannot stop:

- Functions and procedures run code the checks cannot read. A user-defined function (also one in the `WHERE` of a
  write, which the confirmation count runs first) can read, write or call anything its owner can. Grant `EXECUTE`
  sparingly.
- Views, synonyms, inheritance children, foreign tables, Elasticsearch aliases and field aliases read what they point
  at. Allow a view only if everything under it may be shown.
- A bare SQL pattern (`orders`) matches that table in any schema or database of the server (`otherdb.dbo.orders`; a
  four-part linked-server name is refused). Use qualified patterns (`public.orders`) to pin one.
- Functions and views are the documented limit of the SQL checks, and JSON keys are hidden only when the whole JSON
  value is selected (the checks refuse the JSON operators and functions on a source that masks columns, not every
  function that could return a key).
- Filters on a masked field are allowed (SQL refuses them, Mongo and Elasticsearch do not): `find({email: /^a/})`
  and a `term` query tell, row by row, whether a value matches. Grant the field away if that matters.
- Catalogs and listings show names: `SHOW TABLES`, `SHOW TRIGGERS` (with their bodies), `information_schema` where it
  is allowed, `GET /_cat/indices` on a source without `allowed_objects`.
- Superuser and administrator functions are not all listed (`pg_file_settings`, `pg_hba_file_rules`,
  `pg_replication_origin_create`, `OPTION (QUERYTRACEON)`, `EXECUTE AS` with IMPERSONATE). Never connect with an
  administrator account.
- A mask in SQL works by the name of a result column: a table pattern such as `users.*` names no column of a result
  and masks nothing (use `allowed_objects` to hide a table), and a mask on a writable source can be defeated by
  copying a column into another table with `INSERT ... SELECT`.
- Writes on a writable source with `allowed_objects` can reach other tables through `ON DELETE CASCADE`, triggers
  and `INSERT ... SELECT` into an allowed table followed by a read. Use `read_only=True` (the default) for masked
  data.
- "Read-only" is only as strong as the database makes it. On SQL Server it is a transaction that is rolled back, which
  does not undo `SHUTDOWN`, `KILL`, `DBCC`, `RECONFIGURE`, `BACKUP`, `RESTORE`, sequence steps or a `COMMIT` hidden in a
  text the checks missed; the other engines have the same kind of gap (DDL that commits, functions outside the
  transaction). The checks are best effort over text. Give the source a login that is only `db_datareader` (and `DENY`
  on what must stay hidden) on SQL Server, `SELECT` only elsewhere, when the data matters. Details of what the SQL
  checks read, and how, are in "How the SQL checks read a text" below.
- Redis evaluates `KEYS` and `SCAN MATCH` patterns itself: a pattern of many `*` is slow on Redis before 7.0.9, and
  `KEYS` on a large database blocks Redis. Prefer `SCAN`.
- A mask works by spelling: a database can read a different spelling, keyword or operator as the masked column (a collation that equates letters, a word that is both a keyword and a column name, PostgreSQL's `@` operator). The checks refuse every name with a non-ASCII character and read the words they know, but a column grant is the only certain mask.
- Masking is a convenience, not protection, where it cannot follow the text. `masking="results"` never refuses query text:
  only a result column whose name is a rule is masked or dropped, so an alias or an expression returns the real value and a
  sort or filter on a masked column tells its order (`masking="off"` applies no rule). In `strict`, PostgreSQL reads
  `u.quote_literal` as `quote_literal(u)`, a whole row as text: the checks refuse the names of the core functions that take a
  row, and cannot know a user-defined or extension function that does. Every function list (outside the transaction, query
  text, whole rows) is a deny-list that cannot be complete: the read-only transaction and the database account are the real
  protection.

Give the source a database account that cannot read or change what must be protected.

## How the SQL checks read a text

The rules below were checked against live servers (SQL Server 2019, MySQL 8.4) and are the same in the Node, Python and .NET servers (the shared vectors pin them).

- **Keywords match on ASCII letters only.** `Aſ` (long s, U+017F), `ı`, `ﬁ` and the Kelvin sign are ordinary letters of a name on every database, never `AS`, `I`, `FI` or `K`.
- **SQL Server (`dialect="mssql"`) and a source whose dialect is not known read T-SQL's reserved words with no name rule.** SQL Server never takes a reserved word as an unquoted name and runs a statement after a read with no `;` (`SELECT 1 x COMMIT`, `SELECT 1 KILL 53`, `SELECT 1 SHUTDOWN`, `SELECT 1 DELETE ..t` all run). So a reserved statement word (`INSERT UPDATE DELETE MERGE DROP CREATE ALTER TRUNCATE GRANT REVOKE DENY SET INTO COMMIT ROLLBACK EXEC EXECUTE USE KILL DBCC SHUTDOWN BACKUP RESTORE WAITFOR DECLARE BEGIN IF WHILE RETURN OPEN CLOSE PRINT ...`) at the top level after the first word makes the text a write, as an alias, an operand, after `AS` or after a dot alike. The exceptions are the grammar's: `OFFSET ... FETCH {NEXT|FIRST} ... ROWS ONLY`, `CASE ... END`, and `MERGE` as a join hint (`INNER|LEFT|RIGHT|FULL [OUTER] MERGE JOIN`, `OPTION (... MERGE JOIN|UNION ...)`). A column that is called like one is written `[open]`. Only `SELECT` and `WITH` (and `(` leading to one of them) start a read on SQL Server: `SHOW`, `DESCRIBE`, `EXPLAIN` start a procedure call there, `TABLE` and `VALUES` are syntax errors. A leading `SET NOCOUNT ON;` or `DECLARE ...;` is refused on a read-only source (one statement at a time). The words SQL Server does not reserve (`LIMIT`, `OFFSET`, `WINDOW`, `USING`, `ILIKE`, `LOCK`, `SHOW`, ...) are names there, so `FROM allowed limit, secret` reads two tables.
- **Characters that databases read differently are refused.** Outside strings, quoted names and comments, a Unicode space (U+00A0, U+3000, U+2028, ...), a zero-width character, a control character other than tab, line feed, carriage return and space, a fullwidth form, a symbol or a combining mark is refused on a read-only source and on a source with `allowed_objects`, `mask_columns` or `drop_columns` (the error names the character and its position), and is a write (`other-write`) on a writable one. SQL Server reads most of them as white space, MySQL as part of a name; MySQL's `--` starts a comment only before an ASCII space or control character, so `-- x UNION SELECT ...` after a no-break space runs the `UNION`.
- **Literals follow the server.** On SQL Server `1e` and `1e+` are complete numbers (`SELECT 1eSELECT 2` runs two statements) and every currency symbol starts a money literal; on MySQL a name may start with digits (`9logs`, `1e`).
- **Names are compared the way the database resolves them.** A masked or dropped column matches every spelling that folds to its own (Unicode compatibility form, no combining marks, no case, `ı` as `i`): SQL Server's default collations resolve `ｅｍａｉｌ` and, accent-insensitive ones, `émail` to `email`. The result's column names are compared the same way. On a source with `allowed_objects`, `mask_columns` or `drop_columns` a name written with characters that change under that normalisation (a fullwidth letter, a ligature, the long s) is refused.
- **Objects.** A SQL Server temporary table is an object named `#name`, and the pattern list decides on it; `##name` (readable by every session) and a name that starts with dots (`..t`, which SQL Server reads) or a table variable (`@t`) are refused on a source with `allowed_objects`.
- **"Read-only" is not the same thing on every database.** PostgreSQL and MySQL start a `READ ONLY` transaction, which the database itself enforces. SQL Server has no such transaction: a read-only SQL Server source runs in a transaction that is always rolled back, and a rollback does not undo everything: `SHUTDOWN`, `KILL`, `DBCC`, `RECONFIGURE`, `BACKUP` and `RESTORE` are not transactional, sequence steps (`NEXT VALUE FOR`) and identity values stay, effects outside the database stay, and a `COMMIT` hidden in a text the checks missed ends the transaction, so every statement after it is committed. SQLite's read-only flag (`query_only`) is enforced by the database; Mongo, Elasticsearch and Redis have no transaction at all, and their read-only mode is the policy's list of read operations. For SQL Server the policy reads the text with the rules of T-SQL (above) and refuses what it cannot be sure of, but it is best effort over text: **when the data matters, give the source a login that is only in `db_datareader` (plus `DENY` on what must stay hidden), and an account on the other engines that has `SELECT` only.** The database's own permissions are the boundary; `read_only`, `allowed_objects`, `mask_columns` and `drop_columns` are a second layer.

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

## Console page

The Qodalis Console's Data explorer page (`@qodalis/console-module-data-explorer`, formerly
`@qodalis/cli-dashboard-module-data-explorer`) is embedded in this package (`qodalis_cli_data_explorer/console`,
copied at build by `scripts/copy_console.py`). The server serves it at `/qcli/modules/data-explorer` and lists it
(permission `data:query`) when a provider is registered; `CliServerOptions(console_pages={"data-explorer": path})`
serves another build, `False` leaves it out (`dashboard_pages`, the option's old name, still works).

## Terminal commands

### Server command

The server registers the command `data` whenever the data explorer is in use (a source is added or the plugin is loaded;
nothing else to set up). It is the data explorer for anything that runs **server commands**: the web terminal through
`/api/v1/qcli/execute`, scripts, and an AI plugin that executes server commands. It is not the browser-side
[`data-explorer`](https://www.npmjs.com/package/@qodalis/cli-data-explorer) plugin: that one runs in the browser and talks to
the HTTP API; `data` runs on the server, as the calling user. It needs `data:query`, and every sub-command goes through the
same functions as the `data_*` MCP tools (`DataExplorerFacade`, shared as the service `data-explorer.facade`), so the source's
permissions, `allowed_objects`, masks, read-only rule, row cap, rate limit and audit are the REST routes' (`grants` and
`roles` of `data access` only for a caller with `data:manage`; a shared saved query only with `data:manage`).

```text
data sources
data schema <source>
data objects <source> [--search <text>] [--namespace <name>] [--kind <type>] [--page <n>] [--size <n>] [--cursor <c>]
data describe <source> <object>
data count <source> <object>
data browse <source> <object> [--fields a,b] [--sort <field> [--desc]] [--page <n>] [--size <n>] [--cursor <c>] [--request-id <id>]
data query <source> <text...> [--param name[:type]=value ...] [--max-rows <n>] [--statement <n|all>] [--request-id <id>] [--confirm <token>]
data explain <source> <text...> [--param ...] [--request-id <id>]
data cancel <requestId>
data export <source> (<text...> | --object <name>) [--format csv|json|ndjson] [--max-rows <n>] [--param ...] [--request-id <id>]
data relations <source> [--namespace <name>] [--search <text>] [--limit <n>]
data access <source> [--search <text>] [--page <n>] [--size <n>] [--refresh]
data saved list [--scope mine|shared|all] [--source <name>] [--search <text>] [--page <n>] [--size <n>]
data saved show <id>          (alias: get)
data saved create <name> <text...> [--source <name>] [--language <l>] [--description <t>] [--shared] [--param name=value ...]
data saved update <id> [--name <n>] [--query <text>] [--source <name> | --clear-source] [--language <l>] [--description <t>] [--shared] [--param ...] [--version <n>]
data saved delete <id>
data saved run (<id> | --name <name>) [--source <name>] [--param ...] [--max-rows <n>] [--statement <n|all>] [--request-id <id>] [--confirm <token>]
```

Every sub-command takes `--json`. `data --help` and `help data <sub-command>` show the options and examples.

```bash
data query crm "select id, email from users where id = @id" --param id:integer=9007199254740993
data query crm "select count(*) as n from orders" --json
data export crm "select id, total from orders" --format csv --max-rows 500
data browse crm users --sort created --desc --size 20 --fields id,email
```

- **Output** is output v2: a result set is a table whose headers carry the column types (`id (int4)`), several result sets follow
  one after another, a `Truncated` note says when the row cap cut the rows, `describe`, `count` and `access` are key-value blocks
  and tables, `explain` a tree or code, `export` the content as a code block (at most `--max-rows` rows, default 1000, up to
  10,000; large exports belong to `POST /api/qcli/data-explorer/export`, which streams a file). Text from the database is written
  with control sequences spelled out (`\x1b`), never sent to the terminal. Errors name the code (`read_only: ...`) and never carry
  a connection string.
- **`--json`** prints exactly the JSON the matching REST route answers, nothing else (a 64-bit integer or a decimal stays the string
  the API sends); for `export` it is `{ source, format, rows, truncated, maxRows, content }`, for `cancel` and `saved delete` the
  MCP tools' answer (the routes answer 204).
- **Exit codes:** 0 done; 1 failed or refused (`forbidden`, `read_only`, `masked_column`, `invalid_parameter`, an unknown source, ...);
  2 a statement that changes data needs confirmation, or the command line is wrong (a missing argument, an unknown option value,
  a malformed `--param`, an option the sub-command does not declare: `unknown option --max-row`, nothing runs; `--` ends the options; names are compared without case and dashes, so `--maxRows` is `--max-rows`; an option is printed as typed, `-z` or `--zz`; `data` and `data saved` refuse it too). This server's commands had only 0 and 1 before: 2 is new, for `data`.
- **Parameters:** `--param name=value` is text; `--param name:type=value` names one of `text`, `integer`, `decimal`, `number`,
  `boolean`, `date`, `datetime`, `null`, `json` (`boolean` takes `true` or `false`, `json` a JSON value, `null` no value). An
  `integer`, `decimal` or `number` stays text on the wire and is bound exactly (beyond 2^53, or more than 15 digits); a value that
  is not of its type is `invalid_parameter`. Give each name once.
- **Writes:** identical to REST. A request that changes data is **not run**: the exit code is 2, the output lists the statements,
  the token and the command line to run (`... --confirm <token>`), and `--json` prints the `confirmation_required` answer with
  `confirmation.token`. Run the identical source, text and parameters with `--confirm <token>` (single use, 5 minutes, bound to
  the caller); another text, another caller or a used token is refused. There is **no `--yes`** on the server: a client (a
  terminal UI, an agent) makes the two calls itself after the person agreed; `--yes` is a usage error.
- **Cancel:** `--request-id <id>` names a run so `data cancel <id>` (same caller) stops it; the client going away (the
  `/execute` route sets the command's cancellation event when the connection closes, and only then) stops the running data
  request as well. A command written with `handle_output(command, out, cancellation_event=None)` receives that event.
- **Help text is English:** server commands have no translation mechanism.

### Browser plugin

Two ways to work with the sources from a terminal. The web CLI plugin [`@qodalis/cli-data-explorer`](https://www.npmjs.com/package/@qodalis/cli-data-explorer)
runs in the browser and is the terminal UI of the server command `data` (below): `data [--server <name>]` opens a console on a source
(`data:query` on a protected server; `data-explorer` is its deprecated alias) with `\objects`, `\describe`, `\browse`, `\count`, `\explain`, `\saved`, `\save`, `\run`,
`\unsave`, `\export`, `\format`, `\templates`, `\use`, `\schema`, `\history`, `\help` and `\quit`; every operation is also a command that
needs no person and prints one line of JSON with `--json` (`data sources|use|schema|objects|...`; exit status 0, 1, or 2 when a
write needs `--yes`, which that client answers itself by running the server command again with `--confirm <token>`). It runs the server
command `data` (see "Server command") through the engine when the server has it and falls back to the HTTP API when not. The server
command runs on the server, as the calling user, and is what scripts and agents that execute server commands use. With the MCP endpoint on, AI clients get the 18 `data_*` tools.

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
| `confirmationSecret` | secret | empty | Signs the tokens that confirm a write; the same value on every copy of a server behind a load balancer (empty: a key made when the process starts) |

## Upgrade notes

From a server before the workbench release (1.0.0bN):

- **A write needs the `confirmationToken` of its first answer** (REST and MCP; breaking). `confirmed: true` and `confirmWrites` are ignored; set `confirmationSecret` when several instances serve one deployment. A statement that only sets its own `@name` variables is not a write.
- **A browse sorted by a masked column is refused** (`masked_column`), and a statement of a script that did not run is reported as not run, with an error on its result set.
- **Error messages never carry a secret:** `user:pass@` in URLs, `password=` values and bearer tokens are replaced by `***` in every answer, audit note and relations note.
- **Reads are bounded** (see "Bounded reads" and the Redis README): the cap limits what the server reads. SQL Server decimals keep every digit, PostgreSQL reads a data-modifying `WITH` through a capped portal, and a request body over 1 MiB is refused (413).
- **`parameterTypes`** sends numbers beyond 2^53 or with more than 15 digits as exact strings; a bad literal is `invalid_parameter`.
- **Export only reads.** `/export` and `data_export` refuse a query that is not a read, as a JSON body.
- **MongoDB arguments are read by the shared relaxed reader.** `NaN`, `Infinity`, numbers beyond the double range, function calls, expressions, identifiers and `/regex/` literals are a parse error: write `ISODate("...")`, `ObjectId("...")`, `NumberLong(...)`, `NumberDecimal("...")` and `{ "$regex": "..." }`.
- **Redis allows one list of 81 commands** (48 reads and 33 writes, the same on the three servers; the list is in the Redis README): `DEBUG` is refused, `CLIENT` is limited to `ID`, `GETNAME`, `INFO` and `LIST`, `SELECT` and the server-wide and script commands are refused, `HSCAN`, `SSCAN`, `ZSCAN` and `MEMORY` are new, and a command line is read as redis-cli reads it.
- **Write results** answer `columns: []`, `rows: []` and `affectedRows`; Redis scores come as `member` and `score`; Elasticsearch `_search` rows start with `_id`, `_index`, `_score`.
- **The row cap applies to every API and MCP result** (1000 when a source has no `max_rows`); trusted plugin calls are not capped unless the source or the call sets `max_rows` (MongoDB keeps 1000 for every caller).
- **A query text may have at most 100,000 characters.** **Restricted sources are read by a recogniser** (breaking): on a source with `allowed_objects`, or with masks or drops in `strict` masking, a text the recogniser cannot read is refused (see "What strict mode accepts"): `EXPLAIN` text, `SHOW`, `DESCRIBE`, `TABLE x`, functions in `FROM`, JSON operators and readers on a masked source, `NATURAL JOIN`, alias lists, `FOR UPDATE`, names with non-ASCII characters, a masked column outside a plain item of the outermost select list. About 5 to 10% of ordinary reads are refused on a source with allowed objects only and up to about 15% with masks as well. Name the columns, use the explain operation, set `dialect` on every source, or set `masking="results"` when the database account is the boundary.
- **`data-explorer-sql` is SQLite only** (as it always was in Python).
- **Reserved words as bare names on SQL Server sources** (breaking): on `dialect: 'mssql'` (and with no dialect) a reserved T-SQL word used as an unquoted alias, column or table name is a write (`SELECT 1 open`, `SELECT id, execute FROM t`), and only `SELECT` and `WITH` start a read, so `SHOW`, `DESCRIBE` and `EXPLAIN` are not reads there. Write `[open]` or `AS [open]`, set `dialect`, and use the explain operation for plans; the same texts keep their answers under `postgres`, `mysql` and `sqlite`.
- **The server command `data` exits with 2** when a statement that changes data needs confirmation and for a usage error (server commands answered 0 or 1 before): read 2 as "not run, repeat with `--confirm <token>`".
- **New permission `data:manage`** (shared saved queries, roles and grants of `/access`): the administrators group has it through `*`; add it to a group that lists permissions by name.
- **Needs PostgreSQL 12 or newer** for the catalog queries.
- **Run the data explorer's account with the least rights it needs:** the checks are a filter over query text (see "What these checks cannot stop").

## License

MIT
