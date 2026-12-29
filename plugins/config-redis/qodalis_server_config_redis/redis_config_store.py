"""Writable config settings kept in Redis: one hash per provider section."""

from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Mapping, Optional, Sequence

from .fail_fast import RedisFailFast, redis_not_reached
from qodalis_server_abstractions.config import (
    QdConfigConflictError,
    QdConfigStoreDescription,
    QdConfigStoredSection,
    QdConfigStoreUnavailableError,
    QdConfigValue,
    IQdConfigStore,
    apply_qd_config_changes,
)

#: The key prefix when none is given: ``qd:config:<provider>:<section>``.
DEFAULT_REDIS_CONFIG_KEY_PREFIX = "qd:config:"
#: The default prefix of 3.0.0 and the provider ids it stored settings under: only the 3.1.0 upgrade reads them (``QdRedisConfigStore.upgrade_old_keys``).
OLD_REDIS_CONFIG_KEY_PREFIX = "qcli:config:"
OLD_PROVIDER_IDS = {"qcli.secrets": "qd.secrets", "qcli.data-sources": "qd.data-sources"}
#: Connections the store opens to Redis at most, and the milliseconds a connect, a read or a wait for a free connection may take.
REDIS_CONFIG_POOL_CONNECTIONS = 32
REDIS_CONFIG_COMMAND_TIMEOUT_MS = 2000

#: The atomic write: sets the section's values and the next version only when
#: the stored version is still the one the change was computed from
#: (``ARGV[1]``); answers ``{1, newVersion}``, or ``{0, currentVersion}`` when
#: another write came first.  ``ARGV[2]`` the values as JSON, ``ARGV[3]`` the
#: time (ISO 8601), ``ARGV[4]`` the TTL in seconds (0: none).  The same script
#: as the Node and .NET servers', so they can share one Redis.
REDIS_CONFIG_WRITE_SCRIPT = """
local current = tonumber(redis.call('HGET', KEYS[1], 'version') or '0') or 0
if current ~= tonumber(ARGV[1]) then
    return {0, current}
end
local nextVersion = current + 1
redis.call('HSET', KEYS[1], 'version', nextVersion, 'values', ARGV[2], 'updatedAt', ARGV[3])
local ttl = tonumber(ARGV[4]) or 0
if ttl > 0 then
    redis.call('EXPIRE', KEYS[1], ttl)
end
return {1, nextVersion}
"""

#: The versions of the keys in ``KEYS``, in order (``0`` for a key without one): one round trip, no values.  The same script as the Node
#: server's.
REDIS_CONFIG_VERSIONS_SCRIPT = """
local out = {}
for i, key in ipairs(KEYS) do
    out[i] = tonumber(redis.call('HGET', key, 'version') or '0') or 0
end
return out
"""


def _reason(err: BaseException) -> str:
    return str(err) or type(err).__name__


def _text(value: Any) -> str:
    return value.decode("utf-8") if isinstance(value, (bytes, bytearray)) else str(value)


def _parse_hash(raw: Optional[Mapping[Any, Any]]) -> QdConfigStoredSection:
    """A section from its hash: ``({}, 0)`` when missing; unreadable values read as empty."""
    if not raw:
        return QdConfigStoredSection()
    fields = {_text(k): _text(v) for k, v in raw.items()}
    values: dict[str, QdConfigValue] = {}
    try:
        parsed = json.loads(fields.get("values", "{}"))
        if isinstance(parsed, dict):
            values = parsed
    except ValueError:
        values = {}
    try:
        version = int(fields.get("version", ""))
    except ValueError:
        version = 0
    return QdConfigStoredSection(values, version if version >= 0 else 0)


class QdRedisConfigStore(IQdConfigStore):
    """Keeps writable config settings in Redis (source ``database``): one hash
    per provider section (``qd:config:<provider>:<section>``) with the
    fields ``values`` (JSON), ``version`` and ``updatedAt``.  A write reads
    the section, applies the changes and stores them with a Lua script that
    checks the version first (:data:`REDIS_CONFIG_WRITE_SCRIPT`), so servers
    sharing the Redis never lose a change: a stale expected version is
    refused (:class:`QdConfigConflictError`), a write without one is retried.

    Use it for every provider, or for some only, next to other stores::

        redis_store = QdRedisConfigStore(url=os.environ["REDIS_URL"])
        create_qd_server(QdServerOptions(config=QdServerConfigOptions(
            store=JsonFileConfigStore("config.json"), stores={"jobs": redis_store},
        )))

    ``client``: a connected ``redis.asyncio`` client shared with the app (the
    store never closes it); or ``url`` (``redis://[:password@]host:6379/0``,
    ``rediss://`` for TLS): the store creates its client and :meth:`close`
    ends it.  ``key_prefix`` is prepended to every key (default
    ``qd:config:``); ``ttl_seconds`` expires a section that long after its
    last change (default none); ``max_retries``: how often a write without an
    expected version is retried when another write came first (default 10);
    ``command_timeout_ms``: how long a connect, a read or a wait for a free connection (at most 32 are opened) may take before the call fails (default 2000)."""

    source = "database"

    def __init__(
        self,
        client: Any = None,
        url: Optional[str] = None,
        key_prefix: Optional[str] = None,
        ttl_seconds: Optional[int] = None,
        max_retries: int = 10,
        command_timeout_ms: float = REDIS_CONFIG_COMMAND_TIMEOUT_MS,
        fail_fast_seconds: Optional[float] = None,
    ) -> None:
        if client is not None:
            self.client = client
            self._owns_client = False
        elif url:
            import redis.asyncio as aioredis

            # Connects on the first command.  The pool waits for a free connection (redis-py's default pool raises at its 101st) and every wait on Redis ends
            pool = aioredis.BlockingConnectionPool.from_url(
                url, max_connections=REDIS_CONFIG_POOL_CONNECTIONS, timeout=command_timeout_ms / 1000,
                socket_timeout=command_timeout_ms / 1000, socket_connect_timeout=command_timeout_ms / 1000,
            )
            self.client = aioredis.Redis.from_pool(pool)
            self._owns_client = True
        else:
            raise ValueError("QdRedisConfigStore needs a client or a url")
        self.key_prefix = DEFAULT_REDIS_CONFIG_KEY_PREFIX if key_prefix is None else key_prefix
        if ttl_seconds is not None and (
            not isinstance(ttl_seconds, int) or isinstance(ttl_seconds, bool) or ttl_seconds < 0
        ):
            raise ValueError("ttl_seconds must be a whole number of seconds")
        self.ttl_seconds = ttl_seconds or 0
        self.max_retries = max(0, max_retries)
        #: After a command was not answered or the connection was refused, every call answers 503 at once for this long (default 1 second; 0: off; contract 40).
        self._gate = RedisFailFast(fail_fast_seconds)
        self._upgraded = False

    def _connection(self) -> dict[str, Any]:
        """Where the client connects (its pool's connection arguments); never shown whole."""
        pool = getattr(self.client, "connection_pool", None)
        kwargs = getattr(pool, "connection_kwargs", None)
        if isinstance(kwargs, Mapping):
            return dict(kwargs)
        options = getattr(self.client, "options", None)
        return dict(options) if isinstance(options, Mapping) else {}

    def describe(self) -> QdConfigStoreDescription:
        """``cache:6379/0, prefix qd:config``: host, port, database and key
        prefix; never the password or user."""
        o = self._connection()
        where = o.get("path") or f"{o.get('host') or 'localhost'}:{o.get('port') or 6379}"
        prefix = self.key_prefix.rstrip(":")
        detail = f"{where}/{o.get('db') or 0}{f', prefix {prefix}' if prefix else ''}"
        return QdConfigStoreDescription(kind="redis", title="Redis", detail=detail, persistent=True)

    def key_of(self, provider: str, section: str) -> str:
        """The section's key: ``<prefix><provider>:<section>``."""
        return f"{self.key_prefix}{provider}:{section}"

    async def _call(self, call: Callable[[], Awaitable[Any]]) -> Any:
        """One Redis command: a Redis that cannot be reached (a timeout, a refused connection, or the second after one) becomes :class:`QdConfigStoreUnavailableError`
        (the API answers 503 ``store_unavailable``); a reply of Redis, a wrong answer, stays what it is."""
        try:
            return await self._gate.run(call)
        except Exception as err:  # noqa: BLE001
            if redis_not_reached(err):
                raise QdConfigStoreUnavailableError(f"the settings store (Redis) cannot be reached: {_reason(err)}") from err
            raise

    async def ping(self) -> None:
        """Asks Redis (always, whatever the window): an answer closes the window, a failure opens it and raises :class:`QdConfigStoreUnavailableError`."""
        ping = getattr(self.client, "ping", None)
        try:
            await self._gate.probe(ping if ping is not None else (lambda: self.client.hgetall(f"{self.key_prefix}~ping")))
        except Exception as err:  # noqa: BLE001
            if redis_not_reached(err):
                raise QdConfigStoreUnavailableError(f"the settings store (Redis) cannot be reached: {_reason(err)}") from err
            raise

    async def upgrade_old_keys(self) -> int:
        """The 3.1.0 upgrade: ``qcli:config:<provider>:<section>`` becomes ``qd:config:<provider>:<section>`` (``qcli.secrets`` and ``qcli.data-sources``
        providers get their new ids) when the store has the default prefix; a key whose new name exists is left, nothing is merged.  Once per store;
        returns the keys it renamed.  A client without ``scan`` (a minimal fake) is skipped."""
        if self._upgraded or self.key_prefix != DEFAULT_REDIS_CONFIG_KEY_PREFIX or not hasattr(self.client, "scan"):
            self._upgraded = True
            return 0
        moved = 0
        cursor: Any = 0
        while True:
            cursor, keys = await self._call(lambda c=cursor: self.client.scan(c, match=f"{OLD_REDIS_CONFIG_KEY_PREFIX}*", count=200))
            for raw in keys:
                key = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
                rest = key[len(OLD_REDIS_CONFIG_KEY_PREFIX):]
                for old, new in OLD_PROVIDER_IDS.items():
                    if rest.startswith(f"{old}:"):
                        rest = f"{new}:{rest[len(old) + 1:]}"
                if await self._call(lambda k=key, r=rest: self.client.renamenx(k, f"{DEFAULT_REDIS_CONFIG_KEY_PREFIX}{r}")):
                    moved += 1
            if str(cursor) == "0":
                break
        self._upgraded = True
        return moved

    async def read(self, provider: str, section: str) -> QdConfigStoredSection:
        await self.upgrade_old_keys()
        return _parse_hash(await self._call(lambda: self.client.hgetall(self.key_of(provider, section))))

    async def versions(self, sections: Sequence[tuple[str, str]]) -> list[int]:
        """The versions of the sections asked for, in one script call over their keys (``0`` for a section with nothing stored)."""
        if not sections:
            return []
        await self.upgrade_old_keys()
        reply = await self._call(lambda: self.client.eval(REDIS_CONFIG_VERSIONS_SCRIPT, len(sections), *[self.key_of(p, s) for p, s in sections]))
        if not isinstance(reply, (list, tuple)):
            return [0] * len(sections)
        out: list[int] = []
        for v in reply:
            try:
                out.append(int(v))
            except (TypeError, ValueError):
                out.append(0)
        return out

    async def write(
        self,
        provider: str,
        section: str,
        changes: Mapping[str, Optional[QdConfigValue]],
        expected_version: Optional[int] = None,
    ) -> QdConfigStoredSection:
        await self.upgrade_old_keys()
        key = self.key_of(provider, section)
        attempt = 0
        while True:
            current = await self.read(provider, section)
            if expected_version is not None and expected_version != current.version:
                raise QdConfigConflictError(str(current.version))
            values = apply_qd_config_changes(current.values, changes)
            reply = await self._call(lambda: self.client.eval(
                REDIS_CONFIG_WRITE_SCRIPT,
                1,
                key,
                current.version,
                json.dumps(values, ensure_ascii=False),
                datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                self.ttl_seconds,
            ))
            ok, version = _reply(reply)
            if ok == 1:
                return QdConfigStoredSection(copy.deepcopy(values), version)
            if ok != 0:
                raise RuntimeError(f"unexpected reply from Redis: {reply!r}")
            # Another write came first
            if expected_version is not None:
                raise QdConfigConflictError(str(version))
            if attempt >= self.max_retries:
                raise RuntimeError(f"config section {provider}.{section}: too many concurrent writes")
            attempt += 1

    async def close(self) -> None:
        """Ends the client the store created from ``url``; a client given to it is left open."""
        if not self._owns_client:
            return
        close = getattr(self.client, "aclose", None) or getattr(self.client, "close", None)
        if close is not None:
            await close()


def _reply(reply: Any) -> tuple[Optional[int], Optional[int]]:
    """The script's ``{ok, version}``; ``(None, None)`` for anything else."""
    if not isinstance(reply, (list, tuple)) or len(reply) != 2:
        return None, None
    try:
        return int(reply[0]), int(reply[1])
    except (TypeError, ValueError):
        return None, None
