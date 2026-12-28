# qodalis-cli-server-plugin-data-explorer-mongo

MongoDB Data Explorer provider plugin for [Qodalis server for Python](https://github.com/qodalis-solutions/cli-server-python). Executes MongoDB queries and commands against a database and returns structured results compatible with the Data Explorer API.

## Install

```bash
pip install qodalis-cli-server-plugin-data-explorer-mongo
```

## Quick Start

```python
from qodalis_cli import create_cli_server
from qodalis_cli_server_abstractions import (
    DataExplorerProviderOptions,
    DataExplorerLanguage,
    DataExplorerOutputFormat,
)
from qodalis_cli_data_explorer_mongo import MongoDataExplorerProvider

def configure(builder):
    builder.add_data_explorer_provider(
        MongoDataExplorerProvider("mongodb://localhost:27017", "mydb"),
        DataExplorerProviderOptions(
            name="mongo",
            description="MongoDB database",
            language=DataExplorerLanguage.JSON,
            default_output_format=DataExplorerOutputFormat.JSON,
        ),
    )

app = create_cli_server(configure=configure)
```

## Query Syntax

```
show collections | show dbs
db.<name>.<op>(<args>)[.sort(<doc>)][.skip(<n>)][.limit(<n>)]     only after find
db.getCollection('<name>').<op>(...)
```

`<name>` allows letters, digits, `_`, `-` and `.`. Arguments are **data, never code**: a relaxed JSON reader accepts
unquoted keys, single-quoted strings, trailing commas and these constructors as values:

| Constructor | Example |
|---|---|
| `ObjectId("...")` | `db.users.find({_id: ObjectId("507f1f77bcf86cd799439011")})` |
| `ISODate("...")` | `db.logs.find({at: {$gte: ISODate("2024-01-01T00:00:00Z")}})` |
| `NumberLong(...)` | `db.stats.find({hits: NumberLong("9007199254740993")})` |
| `NumberDecimal("...")` | `db.prices.find({amount: NumberDecimal("19.99")})` |

Anything else is a parse error. The constructors become extended JSON and are turned into driver values (`ObjectId`,
`Date`, `Long`, `Decimal128`) by the driver's own EJSON reader; an invalid ObjectId or date is an error result.
Operations:

| Operation | Example |
|---|---|
| `find` | `db.users.find({active: true}, {name: 1}).sort({age: -1}).skip(10).limit(5)` |
| `findOne` | `db.users.findOne({_id: 1})` |
| `aggregate` | `db.orders.aggregate([{$group: {_id: "$status", count: {$sum: 1}}}])` |
| `countDocuments` | `db.users.countDocuments({active: true})` |
| `estimatedDocumentCount` | `db.users.estimatedDocumentCount()` |
| `distinct` | `db.users.distinct("status", {active: true})` |
| `insertOne` | `db.users.insertOne({name: "Alice"})` |
| `insertMany` | `db.users.insertMany([{name: "Bob"}, {name: "Carol"}])` |
| `updateOne` | `db.users.updateOne({name: "Alice"}, {$set: {active: true}})` |
| `updateMany` | `db.users.updateMany({}, {$set: {active: true}})` |
| `deleteOne` | `db.users.deleteOne({name: "Alice"})` |
| `deleteMany` | `db.users.deleteMany({active: false})` |

`.sort()`, `.skip()` and `.limit()` are allowed only after `find` (sort directions are `1` or `-1`). A collection whose
name has other characters is written `db.getCollection('order-items.v2').find({})`. `show collections` lists the
collections, `show dbs` the databases. The writes answer no rows, `affectedRows` and a message.

Reads stop at the source's row limit: `find` and `aggregate` pull at most `maxRows + 1` documents through the cursor
(never all of them), `distinct` is cut the same way.

### Changed

Arguments used to be read with `json.loads`. They are now read by the same relaxed reader as on the other servers: unquoted keys, single-quoted strings, trailing commas and the four constructors are accepted, so a query that was strict JSON behaves as before. `NaN`, `Infinity`, `-Infinity` and numbers beyond the double range (which `json.loads` took) and anything with JavaScript in it (`new Date()`, a function, `1 + 1`, a template string, a `/regex/` literal) return a parse error that names the supported forms: write `ISODate("...")`, `ObjectId("...")`, `NumberLong(...)`, `NumberDecimal("...")` or `{"$regex": "..."}`.

## Configuration

| Parameter | Type | Description |
|---|---|---|
| `connection_string` | `str` | MongoDB connection URI (e.g., `mongodb://localhost:27017`) |
| `database` | `str` | Database name to query |

## Source type and connections

As a server plugin it registers the source type `mongodb` and a connection tester for `mongodb` connections, and has no settings of its own. A source is made in the
Console (Data explorer, Sources) or with `data sources add <name> --connection <connection>` and names a **connection** (Connections page, `connections add`), which
holds the address and the credential; the source holds neither (read-only unless `--read-write`, `--max-rows`, `--timeout`). `data sources types|list|set|rm` manage them
and `POST /api/qcli/data-explorer/admin/sources` is the same API (permission `data:admin`).

The one source the older settings of this plugin described (MongoDB) is converted once, at the first start, into a connection and a stored source of the same name. Options given in
code (`builder.add_plugin(entry, {...})`) still work: they become a connection of origin `code` and a read-only source of origin `code`, with a deprecation warning; declare a
connection with `builder.add_connection(...)` instead. A server without the connections service keeps reading the old settings as before (`legacy_settings()`).

## Workbench

The source declares `kind: document`, `terms: collection / field` and these capabilities. It is tested against a real MongoDB (`tests/integration/test_data_explorer_real_mongo.py`, run when `DX_IT_MONGO` is set; the database `demo`) and with a fake Motor client in `tests/test_data_explorer_mongo_workbench.py`. The driver is `motor`.

| Capability | Value |
|---|---|
| objects | yes: `list_collections` (collections, views, time series; `system.` collections left out), filtered, sorted and paged; `rows` from `estimated_document_count` for the collections of the returned page |
| describe | yes: fields, indexes (`list_indexes`), storage properties (`$collStats`, else `collStats`) |
| browse | by page, sortable: `find({}).sort(...).skip().limit()`, default order `_id` |
| count | yes: `estimated_document_count` (estimated); `count_documents` (exact) for a view |
| explain | yes, `find` and `aggregate`: the server's `explain` with `queryPlanner` verbosity, shown as a tree; the query is not run |
| cancel | `database` |
| several results | no (one operation per request) |
| parameters | no |
| export | yes: `find` and `aggregate` through the cursor in chunks of 500 documents |

### Describe

Fields are inferred from up to 20 sampled documents (`$sample`, or `find().limit(20)` where the server refuses `$sample`, such as on a view). The result is the union of the top-level keys in first-seen order; keys of an embedded object are listed one level down with dots (`address.city`). A field's type is the sorted, `|`-joined set of BSON type names seen (`string`, `int`, `long`, `double`, `decimal`, `bool`, `date`, `objectId`, `object`, `array`, `binData`, `null`, ...). A field is nullable when it was missing or null in any sampled document; `_id` is the primary key.

### Row cap

`find` and `aggregate` read at most `max_rows + 1` documents through the cursor (never all of them), and `distinct` is cut the same way. A call without a limit (a trusted call of another plugin, with no `max_rows` on the source or the call) is still read up to 1000 documents: MongoDB keeps its default of 1000 for every caller, while the other sources do not cap those calls. A browse, an export by object and the describe sample never list a path together with one of its parents in the projection (`a` and `a.b`, which MongoDB refuses), and a browse sorted by a masked field is refused.

### Cancel and time limits

Every driver call carries `maxTimeMS` (the source's timeout) and a `comment` that is unique to the call (a write is run inside `pymongo.timeout`, which sends `maxTimeMS` with the command). When the request is cancelled the open cursors are closed and the operation is killed: a second client finds it with `$currentOp` by its comment and sends `killOp`. A failing kill is ignored (the account may lack the privilege; `maxTimeMS` still bounds the work).

### Values

Queries are data, not code: arguments are JSON plus `ObjectId(...)`, `ISODate(...)`, `NumberLong(...)` and `NumberDecimal(...)`, and the server refuses `$where`, `$function` and `$accumulator`. The driver's types become what JSON carries: a `Long` an integer (an exact string outside the safe range), a `Decimal128` its text, an `ObjectId` 24 hex digits, a UUID its text, other binary `{"$binary": ..., "size": ...}`, a `Timestamp` `{"$timestamp": {"t", "i"}}`, `MinKey` and `MaxKey` `{"$minKey": 1}` and `{"$maxKey": 1}`, a regular expression `{"$regex", "$options"}`, in documents and arrays at any depth.

### Access

The source has no `relations` capability (a document store has no foreign keys), so `GET /relations` answers `not_supported`. `describe_access_async` runs `connectionStatus` with `showPrivileges: true` and answers the authenticated user, its roles and the actions it may take on each collection (`find`, `insert`, `update`, `remove`, `createCollection`, ...) in the server's own order; a connection without authentication is reported as such and counted as able to do everything. The `grants` and `roles` are shown only to a caller with `data:manage`. The answer is cached for 60 seconds per source (`refresh=true` reads again); the integration tests in `tests/integration/test_data_explorer_real_mongo.py` cover it.

## Dependencies

- `qodalis-cli-server-plugin-data-explorer`
- `motor>=3.0.0`

## Terminal commands

None of its own: the provider is queried through the [data explorer plugin](../data-explorer/README.md#terminal-commands)
(`data-explorer` in the web CLI).

## Install from the Console

Installable at runtime from the server plugin store (the Console's Plugins → Store, or
`admin plugins install data-explorer-mongo`; it loads at the next start), or in code through the same entry (options under the old keys still work, with a deprecation warning):

```python
from qodalis_cli_data_explorer_mongo import plugin as data_explorer_mongo

builder.add_plugin(data_explorer_mongo, {...})
```

Entry point `data-explorer-mongo = "qodalis_cli_data_explorer_mongo.plugin:create_plugin"` (group `qodalis_cli.plugins`), load order 70. It has no settings: see [Source type and connections](#source-type-and-connections).

## License

MIT
