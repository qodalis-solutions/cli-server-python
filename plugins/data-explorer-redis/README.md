# qodalis-cli-server-plugin-data-explorer-redis

Redis Data Explorer provider plugin for [Qodalis CLI Server (Python)](https://github.com/qodalis-solutions/cli-server-python). Executes Redis commands and returns structured results compatible with the Data Explorer API.

## Install

```bash
pip install qodalis-cli-server-plugin-data-explorer-redis
```

## Quick Start

```python
from qodalis_cli import create_cli_server
from qodalis_cli_server_abstractions import (
    DataExplorerProviderOptions,
    DataExplorerLanguage,
    DataExplorerOutputFormat,
)
from qodalis_cli_data_explorer_redis import RedisDataExplorerProvider

def configure(builder):
    builder.add_data_explorer_provider(
        RedisDataExplorerProvider("redis://localhost:6379"),
        DataExplorerProviderOptions(
            name="redis",
            description="Redis database",
            language=DataExplorerLanguage.REDIS,
            default_output_format=DataExplorerOutputFormat.JSON,
        ),
    )

app = create_cli_server(configure=configure)
```

## Supported Commands

Queries use standard Redis command syntax (e.g., `GET mykey`, `HGETALL myhash`). Only a safe subset is permitted, the same on the Node, Python and .NET servers: every command the data explorer policy treats as a read runs, writes run on a writable source only.

| Category | Commands |
|---|---|
| Strings | `GET`, `SET`, `SETEX`, `PSETEX`, `SETNX`, `MGET`, `MSET`, `INCR`, `DECR`, `INCRBY`, `DECRBY`, `INCRBYFLOAT`, `APPEND`, `STRLEN`, `GETRANGE` |
| Hashes | `HGET`, `HSET`, `HMSET`, `HGETALL`, `HDEL`, `HKEYS`, `HVALS`, `HMGET`, `HLEN`, `HEXISTS`, `HSCAN` |
| Lists | `LPUSH`, `RPUSH`, `LPOP`, `RPOP`, `LSET`, `LREM`, `LRANGE`, `LLEN`, `LINDEX` |
| Sets | `SADD`, `SREM`, `SMOVE`, `SMEMBERS`, `SCARD`, `SISMEMBER`, `SRANDMEMBER`, `SSCAN` |
| Sorted Sets | `ZADD`, `ZREM`, `ZINCRBY`, `ZRANGE`, `ZRANGEBYSCORE`, `ZRANGEBYLEX`, `ZREVRANGE`, `ZREVRANGEBYSCORE`, `ZRANK`, `ZREVRANK`, `ZCOUNT`, `ZCARD`, `ZSCORE`, `ZSCAN` |
| Streams | `XRANGE`, `XREVRANGE`, `XREAD`, `XLEN` |
| Keys | `DEL`, `UNLINK`, `RENAME`, `EXPIRE`, `PEXPIRE`, `EXPIREAT`, `PERSIST`, `EXISTS`, `TTL`, `PTTL`, `TYPE`, `KEYS <pattern>`, `SCAN`, `OBJECT ENCODING\|IDLETIME\|REFCOUNT\|FREQ`, `MEMORY USAGE` |
| Server | `INFO`, `DBSIZE`, `TIME`, `PING`, `CLIENT ID\|GETNAME\|INFO\|LIST` |

The provider itself refuses, on every source, writable or not: `FLUSHDB`, `FLUSHALL`, `CONFIG`, `DEBUG`, `SHUTDOWN`, `EVAL`, `EVALSHA`, `SCRIPT`, `MODULE`, `REPLICAOF`, `SLAVEOF`, `MIGRATE`, `SELECT` (a source is one database), and `KEYS` without a pattern. Any other command is refused as well (`Command 'X' is not allowed. Allowed commands: ...`; on a read-only source `read_only`).

**Bounded replies.** A command is never allowed to make the server read more than the row cap (`max_rows + 1`): `HGETALL`, `HKEYS`, `HVALS` run as `HSCAN` steps, `SMEMBERS` as `SSCAN`, `KEYS <pattern>` as `SCAN MATCH` (at most 2000 steps), `LRANGE`, `ZRANGE`, `ZREVRANGE`, `ZRANGEBYSCORE`, `ZRANGEBYLEX` and `XRANGE` are clamped (or given a `LIMIT` or `COUNT`), a scan's `COUNT` is clamped to 10000, `SRANDMEMBER` is clamped and a `LPOP` or `RPOP` count above the cap is refused. A string is read at most 1 MiB (`GET`, `GETRANGE`, `MGET`), the answer says it was cut and `truncated` is set; `HGET` and `HMGET` refuse a field over 1 MiB. `XREAD BLOCK` is refused and `XREAD` reads at most 20 streams. A connection never retries: a Redis that is down fails the call once.

**Quoting** follows redis-cli, in the provider and in the policy alike. In double quotes a backslash escapes `\"`, `\\`, `\n`, `\r`, `\t`, `\b`, `\a` and `\xHH` (hex bytes, read as UTF-8); in single quotes everything is literal except `\'` and `\\`; outside quotes a backslash is literal. An unterminated quote runs to the end of the text, and an empty `""` is not an argument.

## Workbench

The workbench operations of the data explorer (the Console's Data explorer page, `GET /objects` and its siblings) work on keys. The provider is tested against a real Redis (`tests/integration/test_data_explorer_real_redis.py`, run when `DX_IT_REDIS` is set) and on a fake client in `tests/test_data_explorer_redis_workbench.py`. The driver is `redis` (`redis.asyncio`).

| Capability | Value |
|---|---|
| Objects | keys (`type: key`, the Redis type as `subtype`) |
| Browse | by cursor, no sort |
| Count | yes, exact |
| Explain | no |
| Cancel | `request` |

- **Objects.** `SCAN <cursor> MATCH <pattern> COUNT 200` is repeated until `size` keys are collected, the cursor returns to 0 or 20 round trips were made, then one `TYPE` pipeline of argument lists. No text matches `*`; plain text becomes `*text*` (glob characters escaped); text with `*`, `?` or `[` is the pattern as written. The answer has `items` and `next_cursor` and no total. A page never holds more than `size` keys: when one `SCAN` returned more, the cursor is `<scan cursor>:<keys already shown>`, so the next page repeats that call and skips what was shown. The listing never uses `KEYS`.
- **Describe.** One pipeline of `TYPE`, `TTL`, `PTTL`, `OBJECT ENCODING`, `MEMORY USAGE` and the length by type. Properties: type, ttl (`no expiry` or seconds), encoding, memory (bytes), length. A command that fails (for example `MEMORY` disabled on a managed service) leaves its property out.
- **Browse.** By the key's type, `size` items per call: a string is one row (`value`, cut at 1 MB with `GETRANGE 0 1048575` and `truncated: true`); a hash is `HSCAN` (`field`, `value`); a set `SSCAN` (`member`); a sorted set `ZSCAN` (`member`, `score`); a list `LRANGE` with the next offset as the cursor (`index`, `value`); a stream `XRANGE` with the last id as the cursor, one row per field (`id`, `field`, `value`). The stream cursor is the exclusive id `(<id>` (Redis 6.2 and later); on an older server the page is read again from the incremented id.
- **Count.** A string is one row (its length is in describe's properties); `HLEN`, `LLEN`, `SCARD`, `ZCARD` or `XLEN` by type.
- **Cancel.** A running command cannot be stopped on the server. On cancel the provider sends no further round trip of a multi-step operation, drops the connection and ends the call.
- **Replies.** The connection speaks RESP2 with the client's own reply conversions turned off, so a reply has the shape Redis sent. A reply is read as bytes: valid UTF-8 becomes text, anything else stays bytes (`{"$binary", "size"}` in the answer). Commands travel as argument lists, never as one text. Python reads an integer of any size, so an `INCR` past 2^53 is exact.
- **Refused commands.** `FLUSHDB`, `FLUSHALL`, `CONFIG`, `DEBUG`, `SHUTDOWN`, `EVAL`, `EVALSHA`, `SCRIPT`, `MODULE`, `REPLICAOF`, `SLAVEOF`, `MIGRATE` and `KEYS` without a pattern are refused on every source; only the reading subcommands of `OBJECT` (`ENCODING`, `IDLETIME`, `REFCOUNT`, `FREQ`) and `MEMORY` (`USAGE`) run. A result is cut at the source's row cap and flagged `truncated`.

### Access

The source has no `relations` capability. `describe_access_async` runs `ACL WHOAMI` and `ACL GETUSER` (the command rules, the key patterns and the channels) and `INFO server` for the version. Redis has no privileges per object, so `objects` is empty and the key patterns the account may use are in `grants` (shown only to a caller with `data:manage`); a server without ACLs (before Redis 6) answers `unknown` with a note. The answer is cached for 60 seconds per source (`refresh=true` reads again); the integration tests in `tests/integration/test_data_explorer_real_redis.py` cover it.

## Dependencies

- `qodalis-cli-server-plugin-data-explorer`
- `redis[hiredis]>=5.0.0`

## Terminal commands

None of its own: the provider is queried through the [data explorer plugin](../data-explorer/README.md#terminal-commands)
(`data-explorer` in the web CLI).

## Install from the Console

Installable at runtime from the server plugin store (the Console's Plugins → Store, or
`admin plugins install data-explorer-redis`; it loads at the next start), or in code through the same entry, its options the
defaults of the settings below (a saved setting overrides them):

```python
from qodalis_cli_data_explorer_redis import plugin as data_explorer_redis

builder.add_plugin(data_explorer_redis, {...})
```

Entry point `data-explorer-redis = "qodalis_cli_data_explorer_redis.plugin:create_plugin"` (group `qodalis_cli.plugins`), load order 70. Its settings
(provider `data-explorer-redis`, section `settings`; `config set data-explorer-redis.settings.<key> <value>`, then a restart):

| Setting | Type | Default | |
|---|---|---|---|
| `name` | string | `"redis"` | Shown in the data explorer |
| `description` | string | `"Redis database"` | Description |
| `connectionString` | secret (required) |  | e.g. redis://:password@host:6379/0 (kept as a secret, never returned) |
| `readOnly` | boolean | `true` | Queries may only read |
| `timeoutMs` | number | `30000` | Timeout (ms) |
| `maxRows` | number | `1000` | Rows at most |

## License

MIT
