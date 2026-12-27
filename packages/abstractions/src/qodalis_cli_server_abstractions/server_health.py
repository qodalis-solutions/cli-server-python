"""Server health: the app's own info, the outside services the host depends on and what needs attention.

The same contract and JSON (camelCase) as the Node and .NET servers (spec ``2026-12-17-server-health-design.md``):

- :class:`CliAppInfo`: name, version and build time of the host application (``GET /status`` ``app``);
- :class:`CliServiceHealth`: a registry of outside services (mail, Telegram, push, stores, ...): ``register``,
  ``report_ok``, ``report_failure``; ``GET /api/v1/qcli/status/services``;
- :class:`CliAttentionService`: contributors (:class:`ICliAttentionProvider`) tell what needs attention;
  ``GET /api/v1/qcli/attention`` and the ``attention`` command.

Plugins reach them through ``builder.service_health`` and ``builder.attention``; this module has no dependency, so a
plugin can contribute without the admin plugin."""

from __future__ import annotations

import asyncio
import datetime
import inspect
import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from .data_explorer_scrub import scrub_secrets
from .redact_url import redact_urls_in_text

__all__ = [
    "ATTENTION_CACHE_SECONDS",
    "ATTENTION_PROVIDER_TIMEOUT_SECONDS",
    "APP_BUILT_AT_ENV",
    "APP_VERSION_ENV",
    "CLI_ATTENTION_LEVELS",
    "CLI_SERVICE_ERROR_MAX_LENGTH",
    "CLI_SERVICE_STATES",
    "HEALTH_SERVICE",
    "CliAppInfo",
    "CliAttentionItem",
    "CliAttentionService",
    "CliPluginHealthHandle",
    "CliServiceHealth",
    "ICliAttentionProvider",
    "iso_time",
    "normalize_time",
    "register_plugin_health",
]

#: Environment fallbacks of the app info (read once at start): a Docker build arg is enough.
APP_VERSION_ENV = "QCLI_APP_VERSION"
APP_BUILT_AT_ENV = "QCLI_APP_BUILT_AT"

#: A service's last error is cut to this many characters.
CLI_SERVICE_ERROR_MAX_LENGTH = 500
CLI_SERVICE_STATES: tuple[str, ...] = ("ok", "failing", "unknown")
CLI_ATTENTION_LEVELS: tuple[str, ...] = ("error", "warning")
#: A contributor that takes longer is skipped (and listed as "could not be checked").
ATTENTION_PROVIDER_TIMEOUT_SECONDS = 5.0
#: The aggregated result is cached for this long, per process.
ATTENTION_CACHE_SECONDS = 30.0
#: The key of the list in the cache (the namespace ``attention``, this machine's cache).
ATTENTION_CACHE_KEY = "items"

_HOUR = 3600
_HOURS_KEPT = 24


def iso_time(value: datetime.datetime | float | None) -> str | None:
    """``2026-12-17T10:00:00.000Z`` (UTC, milliseconds) from a datetime or epoch seconds; ``None`` for ``None``."""
    if value is None:
        return None
    if not isinstance(value, datetime.datetime):
        value = datetime.datetime.fromtimestamp(float(value), tz=datetime.timezone.utc)
    utc = value.astimezone(datetime.timezone.utc) if value.tzinfo else value.replace(tzinfo=datetime.timezone.utc)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


def normalize_time(value: Optional[str]) -> Optional[str]:
    """An ISO 8601 time as the servers write it (``2026-12-17T08:00:00.000Z``); ``None`` when it is not a date (as
    .NET).  A time without an offset is UTC."""
    if not value:
        return None
    text = value.strip()
    if text[-1:] in ("Z", "z"):
        text = text[:-1] + "+00:00"
    # Python 3.10's fromisoformat takes 3 or 6 decimals only: keep at most 6, padded
    text = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], text, count=1)
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    return iso_time(parsed)


# --------------------------------------------------------------------------------------------------- app info


@dataclass
class CliAppInfo:
    """The host application: ``CliServerOptions(app=CliAppInfo(name="RateBell", version="1.6.0"))``.  ``built_at`` is
    ISO 8601 (a string or a datetime).  A missing version or build time falls back to the environment
    (``QCLI_APP_VERSION``, ``QCLI_APP_BUILT_AT``), read once at start."""

    name: Optional[str] = None
    version: Optional[str] = None
    built_at: Optional[str | datetime.datetime] = None

    @classmethod
    def resolve(cls, app: "CliAppInfo | dict[str, Any] | None" = None, env: Optional[dict[str, str]] = None) -> "CliAppInfo":
        """The app info with the environment fallbacks applied."""
        environ = os.environ if env is None else env
        if isinstance(app, dict):
            app = cls(
                name=app.get("name"), version=app.get("version"),
                built_at=app.get("built_at", app.get("builtAt")),
            )
        app = app or cls()

        def clean(value: Any) -> Optional[str]:
            if isinstance(value, datetime.datetime):
                return iso_time(value)
            text = str(value).strip() if value is not None else ""
            return text or None

        built = clean(app.built_at)
        return cls(
            name=clean(app.name),
            version=clean(app.version) or clean(environ.get(APP_VERSION_ENV)),
            built_at=normalize_time(built if built is not None else clean(environ.get(APP_BUILT_AT_ENV))),
        )

    def to_dict(self, started_at: str | None = None) -> dict[str, Any]:
        """``{ name, version, builtAt, startedAt }`` (``startedAt``: the process start)."""
        built = self.built_at
        return {
            "name": self.name,
            "version": self.version,
            "builtAt": iso_time(built) if isinstance(built, datetime.datetime) else built,
            "startedAt": started_at,
        }


# --------------------------------------------------------------------------------------------- service health


class _Service:
    def __init__(self, service_id: str, name: str, description: Optional[str], since: float = 0.0) -> None:
        self.id = service_id
        self.name = name
        self.description = description
        self.last_ok_at: Optional[float] = None
        self.last_failure_at: Optional[float] = None
        self.last_error: Optional[str] = None
        self.failures_in_row = 0
        self.state = "unknown"
        #: When the service entered its current state (registered, for ``unknown``).
        self.since = since
        #: epoch hour -> [checks, failures]
        self.buckets: dict[int, list[int]] = {}


class CliServiceHealth:
    """The outside services the host depends on, and whether they work.  Thread-safe, in memory, per process.

    ``register(id, name, description?)`` (optional: reporting an unknown id registers it with name = id),
    ``report_ok(id)``, ``report_failure(id, error)``; ``state()`` (every service) and ``failing()``."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._services: dict[str, _Service] = {}
        #: Ids that were unregistered and not registered since: a late report (a request still running on a removed host) must not bring the entry back.
        self._removed: set[str] = set()

    def register(self, service_id: str, name: Optional[str] = None, description: Optional[str] = None) -> None:
        """Adds a service (state ``unknown`` until it reports); registering again updates the name and description."""
        key = _id(service_id)
        with self._lock:
            self._removed.discard(key)
            service = self._services.get(key)
            if service is None:
                self._services[key] = _Service(key, name or key, None if description is None else _clean(description), self._clock())
                return
            if name:
                service.name = name
            if description is not None:
                service.description = _clean(description)

    def unregister(self, service_id: str) -> None:
        """Forgets a service (a plugin that stopped, a provider that was removed).  Reports for the id are ignored from now until it is registered again."""
        key = _id(service_id)
        with self._lock:
            if self._services.pop(key, None) is not None:
                self._removed.add(key)

    def report_ok(self, service_id: str) -> None:
        now = self._clock()
        with self._lock:
            service = self._get(service_id)
            if service is None:
                return
            if service.state != "ok":
                service.since = now
            service.state = "ok"
            service.last_ok_at = now
            service.failures_in_row = 0
            self._count(service, now, failed=False)

    def report_failure(self, service_id: str, error: Any = None) -> None:
        now = self._clock()
        text = _error_text(error)
        with self._lock:
            service = self._get(service_id)
            if service is None:
                return
            if service.state != "failing":
                service.since = now
            service.state = "failing"
            service.last_failure_at = now
            service.last_error = text
            service.failures_in_row += 1
            self._count(service, now, failed=True)

    def state(self) -> list[dict[str, Any]]:
        """Every service, failing first, then by name (case-insensitive)."""
        now = self._clock()
        with self._lock:
            items = [self._dict(service, now) for service in self._services.values()]
        items.sort(key=lambda s: (0 if s["state"] == "failing" else 1, s["name"].lower(), s["id"]))
        return items

    def failing(self) -> list[dict[str, Any]]:
        return [s for s in self.state() if s["state"] == "failing"]

    def _get(self, service_id: str) -> Optional[_Service]:
        key = _id(service_id)
        service = self._services.get(key)
        if service is None and key in self._removed:
            return None
        if service is None:
            service = self._services[key] = _Service(key, key, None, self._clock())
        return service

    def _count(self, service: _Service, now: float, *, failed: bool) -> None:
        hour = int(now // _HOUR)
        bucket = service.buckets.setdefault(hour, [0, 0])
        bucket[0] += 1
        if failed:
            bucket[1] += 1
        for old in [h for h in service.buckets if h <= hour - _HOURS_KEPT]:
            del service.buckets[old]

    def _dict(self, service: _Service, now: float) -> dict[str, Any]:
        hour = int(now // _HOUR)
        live = [b for h, b in service.buckets.items() if hour - _HOURS_KEPT < h <= hour]
        return {
            "id": service.id,
            "name": service.name,
            "description": service.description,
            "state": service.state,
            "lastOkAt": iso_time(service.last_ok_at),
            "lastFailureAt": iso_time(service.last_failure_at),
            "lastError": service.last_error,
            "failuresInRow": service.failures_in_row,
            "since": iso_time(service.since),
            "checks24h": sum(b[0] for b in live),
            "failures24h": sum(b[1] for b in live),
        }


#: The plugin service that holds the registry (:class:`CliServiceHealth`): ``services.get(HEALTH_SERVICE)``.
HEALTH_SERVICE = "health"


class CliPluginHealthHandle:
    """One entry of the health list as a plugin holds it: ``ok()`` after a successful use, ``failing(error)`` after a failed
    one, ``unregister()`` when the plugin stops.  Does nothing without a registry."""

    def __init__(self, health: Optional[CliServiceHealth], service_id: str) -> None:
        self._health = health
        self._id = service_id
        self._gone = False

    def ok(self) -> None:
        if self._health is not None and not self._gone:
            self._health.report_ok(self._id)

    def failing(self, error: Any = None) -> None:
        if self._health is not None and not self._gone:
            self._health.report_failure(self._id, error)

    def unregister(self) -> None:
        """Takes the entry off the list; this handle's later reports are ignored for good, also once a newer handle registered the id again (a request
        still running on the old client must not report for the new one)."""
        self._gone = True
        if self._health is not None:
            self._health.unregister(self._id)


def register_plugin_health(services: Any, service_id: str, name: str, description: Optional[str] = None) -> CliPluginHealthHandle:
    """Lists something the plugin depends on outside the process in the server's health list (contract 37): registered now
    with a name and a description, ``unknown`` until the first ``ok()`` or ``failing()``.  Without a registry (a test that
    mounts the plugin alone) the handle does nothing.  Ids are stable and short: ``<plugin>`` or ``<plugin>:<what>``.
    ``services`` is ``builder.plugin_services`` (or ``None``)."""
    health = None
    if services is not None:
        try:
            health = services.get(HEALTH_SERVICE)
        except Exception:  # noqa: BLE001
            health = None
    if health is not None:
        health.register(service_id, name, description)
    return CliPluginHealthHandle(health, service_id)


def _id(service_id: Any) -> str:
    text = str(service_id).strip() if service_id is not None else ""
    if not text:
        raise ValueError("a service needs an id")
    return text


def _clean(text: str) -> str:
    """A description or error text as the health list shows it: URLs without user info or query, then the data explorer's scrubber over the rest
    (``Password=``, ``pwd=``, tokens, ``Bearer ...``)."""
    return scrub_secrets(redact_urls_in_text(text))


def _error_text(error: Any) -> Optional[str]:
    if error is None:
        return None
    if isinstance(error, BaseException):
        text = str(error) or type(error).__name__
    else:
        text = str(error)
    return _clean(text)[:CLI_SERVICE_ERROR_MAX_LENGTH]


# ------------------------------------------------------------------------------------------------- attention


@dataclass
class CliAttentionItem:
    """Something that needs attention.  ``id`` is stable, ``level`` ``error`` or ``warning``, ``path`` a link the
    client may open (a Console path starting with ``/`` or an absolute URL), ``source`` the contributor's name
    (filled by the service when the contributor leaves it out)."""

    id: str
    level: str
    title: str
    detail: Optional[str] = None
    count: Optional[int] = None
    time: Optional[str | datetime.datetime] = None
    path: Optional[str] = None
    source: str = ""

    def to_dict(self) -> dict[str, Any]:
        """camelCase; the optional members are left out when not set."""
        out: dict[str, Any] = {"id": self.id, "level": self.level, "title": self.title}
        if self.detail is not None:
            out["detail"] = self.detail
        if self.count is not None:
            out["count"] = self.count
        if self.time is not None:
            out["time"] = iso_time(self.time) if isinstance(self.time, datetime.datetime) else self.time
        if self.path is not None:
            out["path"] = self.path
        out["source"] = self.source
        return out


class ICliAttentionProvider:
    """A contributor to "needs attention".  ``source`` names it; ``get()`` (a coroutine, or a plain method) returns
    its :class:`CliAttentionItem` list.  Register with ``builder.attention.register(provider)``."""

    #: The contributor's name (``source`` of its items).
    source: str = ""

    async def get(self) -> list[CliAttentionItem]:  # pragma: no cover - interface
        raise NotImplementedError


class CliAttentionService:
    """Aggregates the contributors: errors first, then newest first.  A contributor that throws or takes over
    :attr:`timeout` seconds is skipped and listed as one warning "<source> could not be checked".  The result is cached
    for :attr:`cache_seconds` (30) per process; ``invalidate()`` drops it."""

    def __init__(
        self,
        timeout: float = ATTENTION_PROVIDER_TIMEOUT_SECONDS,
        cache_seconds: float = ATTENTION_CACHE_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.timeout = timeout
        self.cache_seconds = cache_seconds
        self._clock = clock
        self._providers: list[ICliAttentionProvider] = []
        self._cached: Optional[dict[str, Any]] = None
        self._cached_at = 0.0
        self._cache_of: Optional[Callable[[], Any]] = None
        #: Set by ``invalidate()``: the kept list is dropped before the next read (``invalidate`` is synchronous and may run off the serving loop).
        self._dropped = False

    def use_cache(self, cache: Callable[[], Any]) -> None:
        """Keeps the list in the cache (``cache.local``, the namespace ``attention``: about this machine's health, so never shared) instead of in this
        object: ``get_or_create`` is the single flight, a registration or a forced read drops it (contract 35.5)."""
        self._cache_of = cache

    def register(self, provider: ICliAttentionProvider) -> None:
        """Adds a contributor (any number)."""
        self._providers.append(provider)
        self.invalidate()

    @property
    def providers(self) -> list[ICliAttentionProvider]:
        return list(self._providers)

    def invalidate(self) -> None:
        self._cached = None
        kept = self._cache_of() if self._cache_of is not None else None
        if kept is not None:
            self._dropped = True
            try:
                task = asyncio.get_running_loop().create_task(kept.delete(ATTENTION_CACHE_KEY))
            except RuntimeError:
                return  # no loop yet: nothing was kept
            task.add_done_callback(lambda t: t.cancelled() or t.exception())

    async def get(self, *, refresh: bool = False) -> dict[str, Any]:
        """``{ items, generatedAt }``."""
        kept = self._cache_of() if self._cache_of is not None else None
        if kept is not None:
            from .cache import CliCacheOptions

            if refresh or self._dropped:
                self._dropped = False
                await kept.delete(ATTENTION_CACHE_KEY)
            return await kept.get_or_create(ATTENTION_CACHE_KEY, self._collect, CliCacheOptions(ttl=self.cache_seconds))
        now = self._clock()
        if not refresh and self._cached is not None and now - self._cached_at < self.cache_seconds:
            return self._cached
        value = await self._collect()
        self._cached, self._cached_at = value, now
        return value

    async def _collect(self) -> dict[str, Any]:
        results = await asyncio.gather(*(self._one(p) for p in list(self._providers)))
        items = [item for group in results for item in group]
        items.sort(key=_sort_key)
        return {"items": [i.to_dict() for i in items], "generatedAt": iso_time(self._clock())}

    async def _one(self, provider: ICliAttentionProvider) -> list[CliAttentionItem]:
        source = (getattr(provider, "source", "") or type(provider).__name__).strip()
        try:
            result = provider.get()
            if inspect.isawaitable(result):
                result = await asyncio.wait_for(result, timeout=self.timeout)
            items = []
            for item in result or []:
                if not item.source:
                    item.source = source
                items.append(item)
            return items
        except Exception:  # noqa: BLE001 - includes the timeout: a contributor must never break the list
            return [CliAttentionItem(
                id=f"attention:{source}", level="warning", title=f"{source} could not be checked", source=source,
            )]


def _time_value(item: CliAttentionItem) -> float:
    value = item.time
    if value is None:
        return float("-inf")
    if isinstance(value, datetime.datetime):
        return (value if value.tzinfo else value.replace(tzinfo=datetime.timezone.utc)).timestamp()
    try:
        text = str(value)
        return datetime.datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text).timestamp()
    except ValueError:
        return float("-inf")


def _sort_key(item: CliAttentionItem) -> tuple[int, float]:
    return (0 if item.level == "error" else 1, -_time_value(item))
