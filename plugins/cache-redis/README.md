# qodalis-cli-server-plugin-cache-redis

The server's cache in Redis, so every copy of the server shares one cache: the entries, the tags, the single-flight lock of `get_or_create`.
Two modes:

- **`hybrid`** (default): Redis with a small memory in front (at most 2,000 entries, each at most 30 seconds there). Reads try memory, then
  Redis. A delete drops this copy's memory first, then Redis, then publishes the broadcast event `cache:invalidated`
  `{ origin, keys?, tags?, prefixes? }`; every other copy drops those from its memory. Announced are deletes and writes that replaced an entry, never
  a new key, and never a delete that answers an event (`invalidate_on`: every copy received it). The event is internal (no socket), never starts
  automation and is not kept in the events history. When Redis refuses a delete, the keys, tags or prefixes stay pending (reads of them miss) and the
  delete is retried with backoff (1 s up to 30 s) until it succeeds; the announcement goes out all the same.
  **Use a shared event transport** (`events-database` or `events-rabbitmq`) with several copies: on the memory transport the other copies
  learn nothing and their memory is stale for up to 30 seconds.
- **`redis`**: Redis only; every read goes to Redis.

Without a Redis url the plugin reports `needs-configuration` and the cache stays in memory.

```python
builder.add_plugin(cache_redis_plugin_entry, {"url": "redis://localhost:6379"})
# QCLI_CACHE_BACKEND=redis|hybrid makes the server fail the start without the plugin and sets the mode
```

| Setting | Default | |
|---|---|---|
| `url` (secret) | `QCLI_CACHE_REDIS_URL` | `redis://[:password@]host:6379/0`, `rediss://` for TLS |
| `key_prefix` | `qcli:cache:<id>:` (the deployment id is `default` when not set) | prepended to every key |
| `mode` | `hybrid` | `hybrid` or `redis` (`QCLI_CACHE_BACKEND` overrides it) |

From code, `client` (a `redis.asyncio.Redis`) replaces `url`; the plugin never closes a client it did not create.

## Layout in Redis

- An entry is `<keyPrefix><key>` holding the stored entry as JSON, with `PX` = its life (with stale-while-revalidate included).
- A tag is the sorted set `<keyPrefix>~tag:<tag>` of keys scored by the time their entry ends, given the longest expiry of its members. Writes and
  deletes go through Lua scripts that keep entry and sets in step (a rewrite with other tags removes the key from the old ones; every write removes
  the members whose time passed). `delete_by_tag` removes members in batches of 500, never one script over a whole set, and counts only the entries
  that existed.
- `lock` is `SET <keyPrefix>~lock:<key> <token> NX PX`, released by a compare-and-delete script (a late release never frees another holder).
- `delete_by_prefix`, `keys` and the sizes use `SCAN` (the Console's Cache page and `cache keys` are for people, not for hot paths). Keys
  starting with `~` are refused by every operation (a write throws, a read or delete finds nothing): they would collide with the plugin's own keys.

Tests need a Redis: `docker run --rm -d -p 56381:6379 redis:7` and `QCLI_TEST_REDIS=redis://localhost:56381 pytest tests/test_cache_redis.py tests/test_cache_redis_real.py`
(the restart and idle-health tests also need `QCLI_TEST_REDIS_CONTAINER`, the name of that container; the `maxmemory` test changes the Redis's `maxmemory` while it runs, so
give it a Redis of its own).

## When Redis is slow, restarts or hangs

Measured with three copies of the server on one Redis (200 requests in flight, 100,000 keys; a restart, and `docker pause` for 20 seconds):

- **The cache fails soft.** A read that cannot reach Redis is a miss, a write is dropped, `get_or_create` runs the factory and serves the caller uncached; no request
  fails. The `cache` health entry turns `failing` at the first failed call and `ok` again by itself within a few seconds of Redis answering (the cache pings it
  every 2, 5, 10, then 30 seconds while it is failing, so a quiet server does not stay `failing`). In hybrid mode a delete Redis refused is retried with backoff and
  announced all the same.
- **A Redis that hangs, not refuses,** costs each cache call 2 seconds (the socket timeout), then it is a miss. Routes that do not use the cache are not slowed
  (`/status/live` answered in under 0.1 s throughout), and nothing blocks the event loop: every Redis call is `redis.asyncio`.
- **At most 100 connections per process** (`max_connections`); a call beyond them waits up to 5 seconds for a free one instead of failing (redis-py's own default pool
  raises at the 101st). Size `maxclients` of the Redis for copies × 100.
- **Redis evicting keys** (`maxmemory` with `allkeys-lru`) is safe but not free: an evicted entry is a miss; an evicted **tag set** leaves its entries in Redis until
  their own expiry, so `delete_by_tag` no longer removes them (it answers 0). Give the cache's Redis enough memory, or short TTLs on tagged entries, or
  `noeviction` (writes then fail soft instead). An evicted step-cache key (`flows.steps-key:key`) makes the next copy that needs it create a new one: the old
  entries are never found again, nothing else happens.
- **Several copies and one missing key** (`get_or_create`): one run of the factory per key (the in-process single flight and the Redis lock); only a Redis that cannot be
  reached lets every copy run it once.

## Security and sharing a Redis

- **Every deployment that shares a Redis with another needs its own `deployment_id`** (option `deployment_id` of `create_cli_server` or
  `QCLI_DEPLOYMENT_ID`: letters, digits, `-` and `_`, at most 32), which becomes part of the default key prefix: staging and production on one
  Redis would otherwise read each other's entries (answers, schemas, Plugin store lists).
- **Whoever can write to the Redis can change what the server answers from it** (public answers, schemas, store lists). Give the Redis a
  password, keep it on a private network, and do not share it with a less trusted deployment.
- Who a caller is is never kept in Redis: the users plugin's principals live in each server's own memory (`cache.local`), so Redis cannot
  sign anyone in or decide a permission.
- Redis Cluster is not supported (the scripts touch keys beyond their arguments); use one Redis, or a primary with replicas.
