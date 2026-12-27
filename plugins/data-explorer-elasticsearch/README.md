# qodalis-cli-server-plugin-data-explorer-elasticsearch

Elasticsearch Data Explorer provider plugin for [Qodalis CLI Server (Python)](https://github.com/qodalis-solutions/cli-server-python). Executes HTTP requests against an Elasticsearch cluster and returns structured results compatible with the Data Explorer API.

## Install

```bash
pip install qodalis-cli-server-plugin-data-explorer-elasticsearch
```

## Quick Start

```python
from qodalis_cli import create_cli_server
from qodalis_cli_server_abstractions import (
    DataExplorerProviderOptions,
    DataExplorerLanguage,
    DataExplorerOutputFormat,
)
from qodalis_cli_data_explorer_elasticsearch import ElasticsearchDataExplorerProvider

def configure(builder):
    builder.add_data_explorer_provider(
        ElasticsearchDataExplorerProvider("http://localhost:9200"),
        DataExplorerProviderOptions(
            name="elasticsearch",
            description="Elasticsearch cluster",
            language=DataExplorerLanguage.ELASTICSEARCH,
            default_output_format=DataExplorerOutputFormat.JSON,
        ),
    )

app = create_cli_server(configure=configure)
```

## Query Syntax

Queries follow the Elasticsearch HTTP API format. The first line specifies the method and path, and subsequent lines contain the optional JSON body:

```
GET /my-index/_search
{
  "query": { "match_all": {} },
  "size": 10
}
```

If no method is specified, `GET` is used by default. The `_cat` endpoints automatically append `format=json`.

## Configuration

| Parameter | Type | Default | Description |
|---|---|---|---|
| `node` | `str` | `http://localhost:9200` | Elasticsearch node URL |

## Workbench

The provider is tested against a real Elasticsearch (`tests/integration/test_data_explorer_real_elasticsearch.py`, run when `DX_IT_ELASTICSEARCH` is set) and on a fake client in `tests/test_data_explorer_elasticsearch_workbench.py`. The driver is `elasticsearch[async]`; requests go through the client's transport, not its generated methods, because the 9.x client sends `compatible-with=9` media types that an 8.x cluster refuses.

| Capability | Value |
|---|---|
| Objects | indices (`type: index`, the health as `subtype`, the document count as `rows`) |
| Browse | by page (`from`/`size`), sort yes |
| Count | yes, exact (`_count`) |
| Explain | yes, for a `_search` request |
| Cancel | `request` (the HTTP request is closed and the cluster cancels the search task) |

- **Objects.** `_cat/indices` (open indices, without the dot-indices), filtered by `q` (case-insensitive substring), sorted by name and paged, with a total.
- **Describe.** Fields from `_mapping`, flattened with dots (objects, nested properties, multi-fields as `name.keyword`), `_id` first as the primary key. Properties: documents, store size, primary shards, replicas, health, status (`_cat/indices`), aliases (`_alias`), creation date (`_settings`). A call that fails leaves its properties out.
- **Browse.** `POST /<index>/_search` with `from`, `size`, `track_total_hits`, the sort and `match_all`. The default order is `_doc`. A sort field must be in the mapping; a `text` field sorts by its `.keyword` sub-field and has no sort without one. Columns are `_id` then the top-level `_source` keys; objects stay objects.
- **The 10,000 limit.** A page past `from + size` of 10,000 documents is refused with "Elasticsearch pages stop at 10,000 documents. Write a query with a filter or use search_after."
- **Execute.** An answer that is no table is one `response` cell holding the text the engine sent. The request timeout is the source's timeout, as on the other servers. A `_search` without `size` gets the row cap (plus one) as its `size` and the source's timeout as its `timeout`, so the cluster stops too. Hits and aggregations are two result sets (`hits` and `aggregations`). A 4xx or 5xx answer is an error result: `Elasticsearch answered <status>: <reason> (<type>)`. Python reads integers of any size, so a `long` above 2^53 is exact.
- **Explain.** The `query` of a `_search` request goes to `GET /<index>/_validate/query?explain=true&rewrite=true`; the plan is one text line per index. Another request is refused.
- **Export.** A `_search` request is streamed in chunks of 500 hits with `search_after` on a point in time (`_shard_doc` as the tiebreaker; the point in time is closed at the end), falling back to `from`/`size` up to 10,000 documents when the cluster gives none or the request has URL parameters. A request with a sort carries a `sort` column. The columns are those of the first chunk. Any other request is one execute.
- **Index names** are percent-encoded in every path the provider builds. Requests are made once (no retries), so a write is never repeated.

### Access

The source has no `relations` capability. `describe_access_async` calls `GET /_security/_authenticate` (the user and its roles) and `POST /_security/user/_has_privileges` for the listed indices (`read`, `write`, `create_index`, `delete_index`, `manage`) and the cluster privileges, so the answer holds what the account may do per index. A cluster with security off (the endpoint answers 400, 404 or 405) is reported as such, with every request allowed. The answer is cached for 60 seconds per source (`refresh=true` reads again); the integration tests in `tests/integration/test_data_explorer_real_elasticsearch.py` cover it.

## Dependencies

- `qodalis-cli-server-plugin-data-explorer`
- `elasticsearch[async]>=8.16.0`

## Terminal commands

None of its own: the provider is queried through the [data explorer plugin](../data-explorer/README.md#terminal-commands)
(`data-explorer` in the web CLI).

## Install from the Console

Installable at runtime from the server plugin store (the Console's Plugins → Store, or
`admin plugins install data-explorer-elasticsearch`; it loads at the next start), or in code through the same entry, its options the
defaults of the settings below (a saved setting overrides them):

```python
from qodalis_cli_data_explorer_elasticsearch import plugin as data_explorer_elasticsearch

builder.add_plugin(data_explorer_elasticsearch, {...})
```

Entry point `data-explorer-elasticsearch = "qodalis_cli_data_explorer_elasticsearch.plugin:create_plugin"` (group `qodalis_cli.plugins`), load order 70. Its settings
(provider `data-explorer-elasticsearch`, section `settings`; `config set data-explorer-elasticsearch.settings.<key> <value>`, then a restart):

| Setting | Type | Default | |
|---|---|---|---|
| `name` | string | `"elasticsearch"` | Shown in the data explorer |
| `description` | string | `"Elasticsearch database"` | Description |
| `node` | secret (required) |  | e.g. https://user:password@host:9200 (kept as a secret, never returned) |
| `readOnly` | boolean | `true` | Queries may only read |
| `timeoutMs` | number | `30000` | Timeout (ms) |
| `maxRows` | number | `1000` | Rows at most |

## License

MIT
