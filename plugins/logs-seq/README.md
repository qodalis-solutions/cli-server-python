# qodalis-server-plugin-logs-seq

Keeps the server's logs in [Seq](https://datalust.co/seq): every `logging` record is sent there, tagged with the service that wrote it, and the Qodalis
Console's **Logs** page reads its history from there. Without this plugin the history is the admin plugin's in-memory buffer: the latest 1000 entries of
one process, gone when it stops. With it the history survives restarts and outages, and several services (an API and its jobs worker, say) share one
log, filtered by service, level, text and time. The live tail is unchanged.

## Install

```bash
pip install qodalis-server-plugin-logs-seq
```

## Quick Start

```python
import os

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_logs_seq import plugin as logs_seq

def configure(builder):
    builder.add_plugin(logs_seq, {
        "serverUrl": "http://seq:5341",
        "apiKey": os.environ["SEQ_API_KEY"],
        "serviceName": "ratebell-api",
    })

result = create_qd_server(QdServerOptions(configure=configure))
```

In a service that only writes (a worker) turn the history off, or use the options object directly, which needs no server:

```python
from qodalis_server_logs_seq import SeqLogsOptions, start_seq_logs

seq = start_seq_logs(SeqLogsOptions(
    server_url="http://seq:5341",
    api_key=os.environ["SEQ_API_KEY"],
    service_name="ratebell-jobs",
    read_history=False,
))
# ... on shutdown: sends what is queued, waiting at most 5 seconds
seq.stop()
```

`start_seq_logs` adds a `logging.Handler` to the root logger and works without the admin plugin. `seq.store` is the log store (`None` with
`read_history=False`); the plugin publishes it as the plugin service `logs.store`. Records reach the handler only if their logger lets them through, as for the admin
plugin's log buffer: set the level of the root logger (`logging.basicConfig(level=logging.INFO)`).

## Options

| Option | Default | Meaning |
|---|---|---|
| `server_url` (setting `serverUrl`) | (required) | The Seq server, an absolute http(s) URL |
| `api_key` (`apiKey`) | none | Sent as `X-Seq-ApiKey`; needs Ingest, and Read when `read_history` is on |
| `service_name` (`serviceName`) | the host's project name | The `Service` property of every entry, and the Console's service filter. The default is `[project] name` of the nearest `pyproject.toml` above the program's main script (else above the working directory), `qodalis-server` when there is none |
| `minimum_level` (`minimumLevel`) | `INFO` | The lowest level sent: `DEBUG`, `INFO`, `WARN` or `ERROR` (Python has no Trace; `CRITICAL` is `ERROR`) |
| `read_history` (`readHistory`) | `true` | Whether the Logs page reads its history from Seq |
| `queue_limit` | 10000 | Entries kept while Seq is slow or down; the oldest are dropped beyond it |
| `batch_size` | 500 | Entries per request |
| `flush_interval_seconds` | 2 | How long entries wait to go together |
| `request_timeout_seconds` | 10 | Timeout of a request to Seq |

The first five are the plugin's settings (camel-case keys, as in the Console); the rest are code options (`add_plugin` options, or the fields of `SeqLogsOptions`).

## What is sent

Each entry is a CLEF event: `@t`, the message `@m`, the level `@l` (`Debug`, `Information`, `Warning`, `Error`), the traceback `@x` when the record has `exc_info`,
`SourceContext` (the logger's name) and `Service`. The levels are the admin plugin's log buffer's: `WARNING` is WARN, `CRITICAL` is ERROR. Messages and tracebacks are
redacted like the buffer's (`password=...`, `token=...`, bearer tokens and the values of the secrets vault). Entries another copy of the server forwards to the admin buffer
(`logs.remote`) are not sent: each copy ships its own. Records flagged `qd_sensitive` are not sent, and neither is what the plugin's own requests to Seq make `httpx` log.

Logging never waits for Seq and never fails because of it: entries are sent from a background daemon thread (it does not keep the process alive), a failed batch is
retried with a growing delay (up to a minute), a batch Seq rejects (400) is dropped, and problems are written to the original standard error (`sys.__stderr__`), at most
once a minute, as `[qodalis] Could not send logs to Seq at <url>: <message>`. On a graceful shutdown the queued entries are sent, waiting at most 5 seconds. A script that
uses `start_seq_logs` calls `stop()` itself.

## Reading

`GET /api/v1/qd/logs` (admin plugin, `logs:read`) takes `level` (one or a comma list of `DEBUG`, `INFO`, `WARN`, `ERROR`), `search` (in the message or the source,
ignoring case), `service`, `from` and `to` (ISO 8601), `limit` (at most 500) and `offset`. With Seq it answers `store: "seq"`, `persistent: true`, the `services` in Seq,
and `total: null` with `hasMore`, because Seq does not count matches; paging reaches 10000 entries back (narrow the filters or the time range to look further).
When Seq cannot be reached the endpoint answers 502 with `{ "error": "The log store (seq) is unavailable: ..." }`.

`GET /api/v1/qd/logs/histogram` (the Console's log chart) takes the same filters, `from`/`to` and `buckets`, and asks Seq to count (`/api/data`:
`select count(*) ... group by @Level, <column>`) instead of reading the events, so it covers the whole range however many entries it holds. It answers `store: "seq"`,
and 502 when Seq cannot be reached.

The admin plugin looks the store up in the plugin services (`logs.store`) at each request, so the order the plugins load in does not matter.

## Running Seq

```yaml
services:
  seq:
    image: datalust/seq:2026.1
    environment:
      ACCEPT_EULA: "Y"
      SEQ_FIRSTRUN_ADMINPASSWORDHASH: ${SEQ_ADMIN_PASSWORD_HASH}
    volumes:
      - seq-data:/data
    mem_limit: 1g
volumes:
  seq-data:
```

Create an API key with Ingest and Read in Seq (Settings > API keys) for the services. Set a retention policy (Settings > Retention) so the disk does not fill up.

## Terminal commands

No command of its own. With this plugin installed, `admin logs` of the [admin plugin](../admin/README.md) (`admin:access` and `logs:read`) reads the history from Seq,
and `server logs` (the web CLI's server-logs plugin) follows the live log (`/ws/v1/qd/logs`, `logs:read`).

## Install from the Console or in code

The package declares an entry point (plugin id `logs-seq`), so it can be installed from the Console's plugin store (the admin plugin's server plugins, loaded at the next
start) or added in code through the same entry:

```python
builder.add_plugin(logs_seq, {"serverUrl": "http://seq:5341"})
```

Its settings (config provider `logs-seq`; code options are their defaults, saved settings override them): `serverUrl` (required), `apiKey` (secret), `serviceName`,
`minimumLevel`, `readHistory`; read at start. Without a `serverUrl` the plugin is listed as `needs-configuration` with `missing` and does nothing (no handler is installed);
see [Server plugins](../../README.md#server-plugins-installed-from-code-or-the-console).
