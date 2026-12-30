"""All the logic of the Docker plugin: hosts, the hide / protect / read-only rules, container references and the shapes
of the contract.  The REST routes, the terminal commands, the exec socket and the MCP tools all call it, so the rules
hold for each of them."""

from __future__ import annotations

import asyncio
import base64
import codecs
import errno
import hashlib
import json
import logging
import math
import os
import re
import stat
import time
import secrets
import shutil
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, NoReturn, Optional, Union

from . import compose as cmp
from . import containers as spec_rules
from . import compose_rules as rules
from .engine import DockerError, DockerHostConfig, EngineClient, EngineUpgrade, assert_path_name, encode_component
from .registries import (
    MAX_REGISTRIES,
    RegistryEntry,
    RegistryStore,
    check_password,
    check_username,
    docker_config_json,
    normalize_registry_server,
    registry_auth_header,
    registry_of_image,
    registry_secrets,
    scrub,
    to_registry,
)
from .settings import DockerSettings
from .stats_history import EventCounter, StatsHistory, StatsInputError, effective_interval, parse_summary_hours
from qodalis_server_abstractions import register_plugin_health, split_shell_words
from qodalis_server_abstractions.cache import QdCacheOptions
from .shapes import (
    BUILTIN_NETWORKS,
    COMPOSE_CONFIG_FILES,
    COMPOSE_PROJECT,
    COMPOSE_WORKING_DIR,
    container_name,
    format_seconds,
    MAX_LOG_LINE,
    iso_seconds,
    js_str,
    map_container,
    map_detail,
    map_stats,
    matches_pattern,
    normalize_image_ref,
    number_of,
    parse_logs,
    parse_time,
    short_id,
    text_of,
)

HOST_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
LOCAL_HOST = "local"
OPERATION_EVENT = "docker:operation"
DEFAULT_SHELL = ["/bin/sh", "-c", "command -v bash >/dev/null 2>&1 && exec bash || exec sh"]
MAX_OPERATIONS = 50
EXEC_OUTPUT_CAP = 1024 * 1024
COMPOSE_FILE_CAP = cmp.COMPOSE_FILE_CAP
read_compose_file = cmp.read_compose_file
COMPOSE_NOT_FOUND = "the docker compose CLI was not found on this server"
COMPOSE_NO_ROOTS = "no composeRoots are set"
COMPOSE_DOWN_SECONDS = 120
COMPOSE_CONFIG_SECONDS = 60
COMPOSE_CHECK_CACHE_SECONDS = 60
MAX_COMPOSE_PROCESSES = 5
CONTAINER_ACTIONS = ("start", "stop", "restart", "kill", "pause", "unpause")
_RESOURCE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,254}$")

logger = logging.getLogger("qd.plugin.docker")


def unmanaged_warning(container: str, stack: str) -> str:
    """The warning of a container of a stack whose compose file the plugin does not manage (section 14.2)."""
    return f"container {container} belongs to stack {stack}, whose compose file the Console does not manage: docker compose up of that stack will undo these changes"





@dataclass
class DockerCaller:
    """Who asks: the audit log and the operations say who did it; ``signed_in`` feeds the sign-in rule."""

    name: Optional[str] = None
    signed_in: bool = False
    #: Holds ``docker:admin``; set explicitly (a server without sign-in, ``allowUnprotected``, sets it true).
    admin: bool = False


# a plain string is the name of a signed-in user
Caller = Union[DockerCaller, str, None]
UNPROTECTED_TEXT = "the Docker plugin needs a protected server (sign-in); see its allowUnprotected setting"
MAX_RUNNING_OPERATIONS = 5
MAX_STATS_IDS = 100
STATS_AT_A_TIME = 10
#: After this many failed ticks in a row a host is tried only every ``max(interval, 300)`` seconds.
SAMPLER_FAILURES = 3
SAMPLER_BACKOFF_SECONDS = 300
#: How often the sampler looks at the two stats settings and the host list (a change restarts it).
SAMPLER_WATCH_SECONDS = 5


def as_caller(caller: Caller) -> DockerCaller:
    if isinstance(caller, DockerCaller):
        return caller
    if isinstance(caller, str) and caller:
        return DockerCaller(name=caller, signed_in=True)
    return DockerCaller()

AuditFn = Callable[[dict[str, Any]], Awaitable[None]]
PublishFn = Callable[[str, dict[str, Any], str], Awaitable[None]]


def _message(err: BaseException) -> str:
    if isinstance(err, DockerError):
        return err.message
    return str(err) or type(err).__name__


def _sorted(items: list[Any], key: Callable[[Any], str]) -> list[Any]:
    return sorted(items, key=key)


read_compose_file = cmp.read_compose_file


class HostContext:
    def __init__(self, name: str, client: EngineClient) -> None:
        self.name = name
        self.client = client


class HostSampler:
    """What the sampler keeps of one host."""

    def __init__(self, history_hours: int) -> None:
        self.history = StatsHistory(history_hours)
        self.counter = EventCounter(history_hours)
        #: The raw engine sample of each container of the previous tick.
        self.previous: dict[str, Any] = {}
        self.running = False
        self.failures = 0
        #: ``t`` of the last attempt, and the ``until`` of the last events read that worked.
        self.last_attempt: Optional[int] = None
        self.last_events_until: Optional[int] = None
        self.task: Optional["asyncio.Task[Any]"] = None


class OperationRecord:
    def __init__(self, op: dict[str, Any]) -> None:
        self.op = op
        self.done: "asyncio.Future[None]" = asyncio.get_running_loop().create_future()
        self.last_progress_event = 0.0
        self.task: Optional["asyncio.Task[None]"] = None
        #: ``<host>/<stack>`` of a running ``stack-up``: one per stack.
        self.key: Optional[str] = None
        #: ``<host>/<container>`` names a running create or update holds: one operation per container name.
        self.names: Optional[list[str]] = None


def _dockerfile_path_of(build: Any, folder: str) -> Optional[str]:
    """The Dockerfile a ``build`` reads: ``dockerfile`` joined to the context (default ``Dockerfile``), None with ``dockerfile_inline`` or
    without a build."""
    if not isinstance(build, dict) or "dockerfile_inline" in build:
        return None
    dockerfile = build["dockerfile"] if isinstance(build.get("dockerfile"), str) and build["dockerfile"] else "Dockerfile"
    if dockerfile.startswith("/"):
        return dockerfile
    return os.path.normpath(os.path.join(build["context"] if isinstance(build.get("context"), str) else folder, dockerfile))


INLINE_CAP = 1024 * 1024


def _read_safe(path: str, key: str, service: str, optional: bool, own_folder: Optional[str]) -> Optional[str]:
    """The text of a file a stack names, read safely: opened without following a final link (``O_NOFOLLOW``), checked on the open file
    (regular, 1 MB at most), its real path checked again under the stack folder and against the open file (same device and inode: a
    swap between the check and the read is caught), then read from that open file.  A missing optional file is None."""
    def outside() -> NoReturn:
        raise DockerError(400, f"service {service}: {key} {path} is outside the stack folder")

    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as err:
        if optional and err.errno == errno.ENOENT:
            return None
        outside()
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > INLINE_CAP:
            raise DockerError(400, f"service {service}: {key} {path} is not a file of 1 MB or less")
        try:
            real = os.path.realpath(path, strict=True)
            on_disk = os.stat(real)
            same = on_disk.st_dev == st.st_dev and on_disk.st_ino == st.st_ino
        except OSError:
            outside()
        if not same or own_folder is None or not spec_rules.is_under(real, own_folder):
            outside()
        with os.fdopen(os.dup(fd), "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    finally:
        os.close(fd)


def _literal(text: str) -> str:
    """Text that goes into the configuration that is resolved again: every ``$`` doubled, so compose does not interpolate it."""
    return text.replace("$", "$$")


def _real_or_text(path: str) -> str:
    """The real path of a path that exists, else the path normalized as text."""
    try:
        return os.path.realpath(path, strict=True)
    except OSError:
        return spec_rules.normalize_host_path(path) or path


class _Lock:
    """The names (``<name>``) and ids (``#<id>``) a create or update holds; counted, so two holders of a name release one by one."""

    def __init__(self, table: dict[str, int], host: str, keys: list[str]) -> None:
        self._table = table
        self._host = host
        self._held: list[str] = []
        self.add(*keys)

    def add(self, *more: str) -> None:
        for k in more:
            key = f"{self._host}/{k}"
            self._table[key] = self._table.get(key, 0) + 1
            self._held.append(key)

    def release(self) -> None:
        held, self._held = self._held, []
        for key in held:
            n = self._table.get(key, 1) - 1
            if n <= 0:
                self._table.pop(key, None)
            else:
                self._table[key] = n


def _js_truthy(v: Any) -> bool:
    if isinstance(v, (dict, list)):
        return True
    return bool(v) and v == v


def _js_number(v: Any) -> float:
    """``Number(v)`` of JSON values (NaN when it is not a number)."""
    if v is None:
        return 0.0
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        t = v.strip()
        if not t:
            return 0.0
        try:
            return float(t)
        except ValueError:
            return float("nan")
    return float("nan")


class DockerService:
    """The Docker plugin's service."""

    def __init__(
        self, settings: Callable[[], DockerSettings], *, audit: Optional[AuditFn] = None, publish: Optional[PublishFn] = None,
        log: Optional[logging.Logger] = None, now: Optional[Callable[[], datetime]] = None,
        new_id: Optional[Callable[[], str]] = None, stats_gap_seconds: Optional[float] = None,
        pull_silence_seconds: Optional[float] = None, compose_timeout_seconds: Optional[float] = None,
        compose_down_timeout_seconds: Optional[float] = None, suffix: Optional[Callable[[], str]] = None,
        progress_tick_seconds: Optional[float] = None, data_dir: Optional[str] = None, server_data_dir: Optional[str] = None,
        sampler: bool = True,
    ) -> None:
        self._sampler_allowed = sampler
        self._data_dir = data_dir
        self._server_data_dir = server_data_dir
        #: The registry logins (``<plugin data dir>/registries.json``).
        self._registry_store = RegistryStore(data_dir)
        #: ``<folder>`` -> (when, forbidden) of the data-folder search of section 14.7 (kept for 10 s).
        self._folder_checks: dict[str, tuple[float, bool]] = {}
        self._folder_check_hits = 0
        self._folder_check_misses = 0
        self._unregister_caches: list[Any] = []
        self._ignored_bind_mounts: set[str] = set()
        self._suffix = suffix
        self._progress_tick = progress_tick_seconds
        self._settings = settings
        self._audit = audit
        self._publish = publish
        self._log = log or logger
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._new_id = new_id or (lambda: str(uuid.uuid4()))
        self._stats_gap = 1.0 if stats_gap_seconds is None else stats_gap_seconds
        self._pull_silence = 120.0 if pull_silence_seconds is None else pull_silence_seconds
        self._clients: dict[str, tuple[Any, EngineClient]] = {}
        #: The health list (contract 37): one entry per Docker host, ``docker:<host>``.
        self._health_services: Any = None
        self._health_handles: dict[str, Any] = {}
        self._operations: list[OperationRecord] = []
        self._warned: set[str] = set()
        self._tasks: set["asyncio.Task[Any]"] = set()
        self._compose_timeout = compose_timeout_seconds
        self._compose_down_timeout = compose_down_timeout_seconds
        #: The compose processes that run now (killed when the service stops).
        self._compose_processes: set[Any] = set()
        self._compose_gate: Optional["asyncio.Semaphore"] = None
        #: The server's cache, the namespace ``docker`` (given when the plugin is mounted); without it the compose check is kept in this object.
        self.cache: Any = None
        self._compose_checks: dict[str, dict[str, Any]] = {}
        self._compose_checking: dict[str, "asyncio.Future[None]"] = {}
        #: ``<host>/<stack>`` of the compose changes that run now (an ``up`` blocks the others on the same stack).
        self._busy_stacks: set[str] = set()
        #: ``<host>/<name>`` and ``<host>/#<id>`` of the containers a running create or update works on: no change touches them.
        self._locks: dict[str, int] = {}
        # the stats sampler (Overview charts)
        self._samplers: dict[str, HostSampler] = {}
        self._sampler_key: Optional[str] = None
        self._sampler_started = False
        self._sampler_loop: Optional[asyncio.AbstractEventLoop] = None
        self._sampler_watch: Optional["asyncio.Task[Any]"] = None

    @property
    def progress_tick(self) -> float:
        """The interval (seconds) at which a command following an operation re-reads its progress (0: no tick)."""
        return 0.15 if self._progress_tick is None else self._progress_tick

    # -- basics -----------------------------------------------------------------------------------------------------

    @property
    def clock(self) -> datetime:
        """The service's clock (tests fix it)."""
        return self._now()

    @property
    def settings(self) -> DockerSettings:
        return self._settings()

    @property
    def read_only(self) -> bool:
        return self.settings.read_only is True

    def _iso(self) -> str:
        return format_seconds(self._now().timestamp())

    # -- hosts ------------------------------------------------------------------------------------------------------

    def _warn_once(self, key: str, text: str) -> None:
        if key in self._warned:
            return
        self._warned.add(key)
        self._log.warning(text)

    def host_configs(self) -> dict[str, DockerHostConfig]:
        """The configured hosts by name: ``local`` (the default) first, then the valid entries of ``hosts``."""
        settings = self.settings
        result: dict[str, DockerHostConfig] = {}
        if (settings.endpoint or "").strip():
            result[LOCAL_HOST] = settings.host_config()
        extra = settings.hosts if isinstance(settings.hosts, dict) else {}
        for name in sorted(extra):
            entry = extra[name]
            if not HOST_NAME_PATTERN.match(name) or name == LOCAL_HOST:
                self._warn_once(f"name:{name}", f'docker: ignoring the host "{name}": invalid or reserved name')
                continue
            if not isinstance(entry, dict) or not isinstance(entry.get("endpoint"), str) or not entry["endpoint"].strip():
                self._warn_once(f"entry:{name}", f'docker: ignoring the host "{name}": it needs an endpoint')
                continue
            result[name] = DockerHostConfig(
                endpoint=entry["endpoint"].strip(), tls_ca=entry.get("tlsCa") or None, tls_cert=entry.get("tlsCert") or None,
                tls_key=entry.get("tlsKey") or None, tls_verify=entry.get("tlsVerify") is not False,
            )
        self._drop_removed_health(result)
        return result

    def _drop_removed_health(self, wanted: dict[str, DockerHostConfig]) -> None:
        """A host that is no longer in the settings leaves the health list at once (the settings are read on every call and by the sampler's watch)."""
        for name in [n for n in self._health_handles if n not in wanted]:
            self._health_handles.pop(name).unregister()

    def _client(self, name: str, config: DockerHostConfig) -> Optional[EngineClient]:
        timeout = min(120.0, max(1.0, float(self.settings.timeout_seconds or 15)))
        key = (config.key(), timeout)
        cached = self._clients.get(name)
        if cached and cached[0] == key:
            return cached[1]
        try:
            client = EngineClient(name, config, timeout)
        except ValueError as err:
            self._warn_once(f"endpoint:{name}:{key}", f'docker: ignoring the host "{name}": {err}')
            return None
        self._clients[name] = (key, client)
        self._watch_health(name, client)
        return client

    def set_health_services(self, services: Any) -> None:
        """Gets the server's plugin services: every Docker host is listed in the health list (``docker:<host>``), ``unknown`` until the engine was asked once."""
        self._health_services = services
        for name in self.host_configs():
            try:
                self.host(name)
            except DockerError:
                pass  # a host that cannot be made is already warned about

    def _watch_health(self, name: str, client: EngineClient) -> None:
        if self._health_services is None:
            return
        previous = self._health_handles.get(name)
        if previous is not None:
            previous.unregister()
        handle = register_plugin_health(self._health_services, f"docker:{name}", f"Docker: {name}", client.display)
        self._health_handles[name] = handle
        client.reach = handle
        # A host removed from the settings leaves the list (``host_configs`` takes care of it)
        self.host_configs()

    def host(self, name: Optional[str] = None) -> HostContext:
        """The host called ``name`` (default ``local``); 404 when unknown."""
        wanted = name.strip() if name and name.strip() else LOCAL_HOST
        config = self.host_configs().get(wanted)
        client = self._client(wanted, config) if config else None
        if client is None:
            raise DockerError(404, f"unknown Docker host: {wanted}")
        return HostContext(wanted, client)

    async def hosts(self) -> dict[str, Any]:
        """Every host, probed with a 3 s timeout in parallel."""

        async def probe(name: str, config: DockerHostConfig) -> dict[str, Any]:
            client = self._client(name, config)
            base: dict[str, Any] = {"name": name, "endpoint": client.display if client else "", "default": name == LOCAL_HOST}
            if client is None:
                return {**base, "reachable": False, "error": "invalid endpoint"}
            try:
                version, containers = await asyncio.gather(
                    client.json("GET", "/version", timeout=3),
                    client.json("GET", "/containers/json", query={"all": 1}, timeout=3),
                )
                visible = self._visible(containers or [])
                return {
                    **base, "reachable": True, "version": text_of((version or {}).get("Version")),
                    "containers": len(visible), "running": len([c for c in visible if c.get("State") == "running"]),
                }
            except Exception as err:  # noqa: BLE001 - an unreachable host is an answer
                return {**base, "reachable": False, "error": _message(err)}

        entries = list(self.host_configs().items())
        hosts = await asyncio.gather(*(probe(name, config) for name, config in entries))
        return {"hosts": list(hosts), "readOnly": self.read_only}

    # -- rules ------------------------------------------------------------------------------------------------------

    @staticmethod
    def _matches_any(patterns: Optional[list[str]], name: str, labels: dict[str, str]) -> bool:
        return any(isinstance(p, str) and matches_pattern(p, name, labels) for p in (patterns or []))

    def is_hidden(self, name: str, labels: dict[str, str]) -> bool:
        return self._matches_any(self.settings.hide, name, labels)

    def is_protected(self, name: str, labels: dict[str, str]) -> bool:
        return self._matches_any(self.settings.protect, name, labels)

    def _visible(self, raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [c for c in raw if not self.is_hidden(container_name(c), c.get("Labels") or {})]

    def _map(self, raw: dict[str, Any]) -> dict[str, Any]:
        container = map_container(raw, self.is_protected(container_name(raw), raw.get("Labels") or {}))
        files = self._clean_config_files_label(container["stack"], container["labels"].get(COMPOSE_CONFIG_FILES))
        if files == container["labels"].get(COMPOSE_CONFIG_FILES):
            return container
        labels = dict(container["labels"])
        if files is None:
            labels.pop(COMPOSE_CONFIG_FILES, None)
        else:
            labels[COMPOSE_CONFIG_FILES] = files
        return {**container, "labels": labels}

    def _clean_config_files_label(self, stack: Optional[str], value: Optional[str]) -> Optional[str]:
        """The ``config_files`` label as an answer shows it: a file in the plugin's private folder is replaced by the stack's managed file
        (as ``Stack.configFiles`` does) or left out, and the label itself is dropped (None) when nothing is left."""
        if not value:
            return value
        files = [x.strip() for x in value.split(",") if x.strip()]
        if not any(self._is_private_path(f) for f in files):
            return value
        shown = self._shown_config_files(self._compose_roots(), stack or "", files)
        return ",".join(shown) if shown else None

    def assert_caller(self, caller: Caller) -> None:
        """The sign-in rule: the socket is root-equivalent, so unless ``allowUnprotected`` is on a call without a
        signed-in caller (a server that is not protected) is refused: 403 with :data:`UNPROTECTED_TEXT`.  Every entry
        (routes, commands, the socket, MCP tools) calls it once per call."""
        if self.settings.allow_unprotected is True or as_caller(caller).signed_in:
            return
        raise DockerError(403, UNPROTECTED_TEXT)

    CROSS_SITE_TEXT = "cross-site requests are refused"

    @staticmethod
    def is_cross_site(origin: Optional[str], host: Optional[str]) -> bool:
        """Whether an ``Origin`` header names another site than the request's own ``Host`` (host:port).  An absent origin
        passes; one that cannot be parsed (``null``) counts as cross-site."""
        if origin is None:
            return False
        from urllib.parse import urlsplit

        try:
            netloc = urlsplit(origin).netloc
        except ValueError:
            return True
        return not netloc or not host or netloc.lower() != host.strip().lower()

    def assert_same_site(self, caller: Caller, origin: Optional[str], host: Optional[str]) -> None:
        """With ``allowUnprotected``, a change by a caller without a principal that carries a foreign ``Origin`` is refused
        (403 ``cross-site requests are refused``): a page of another site cannot drive the plugin."""
        if not as_caller(caller).signed_in and self.settings.allow_unprotected is True and self.is_cross_site(origin, host):
            raise DockerError(403, self.CROSS_SITE_TEXT)

    def assert_writable(self) -> None:
        """403 while read-only."""
        if self.read_only:
            raise DockerError(403, "the Docker plugin is read-only")

    def _lock(self, host: str, keys: list[str]) -> "_Lock":
        """Holds the names (``<name>``) and ids (``#<id>``) a create or update works on, until ``release``."""
        return _Lock(self._locks, host, keys)

    def _is_locked(self, host: str, c: dict[str, Any]) -> bool:
        return f"{host}/{c['name']}" in self._locks or f"{host}/#{c['id']}" in self._locks

    def _assert_not_locked(self, host: str, c: dict[str, Any]) -> None:
        """409 while a create or update works on the container (its old, new and temporary names)."""
        if self._is_locked(host, c):
            raise DockerError(409, f"container {c['name']} is being updated")

    def _check_changeable(self, h: "HostContext", container: dict[str, Any]) -> None:
        self._assert_not_protected(container)
        self._assert_not_locked(h.name, container)

    @staticmethod
    def _assert_not_protected(container: dict[str, Any]) -> None:
        if container["protected"]:
            raise DockerError(409, f"container {container['name']} is protected")

    # -- audit ------------------------------------------------------------------------------------------------------

    async def _audited(
        self, caller: Caller, host: str, event: str, kind: str, name: "str | Callable[[], str]", details: str, properties: dict[str, Any],
        run: Callable[[], Awaitable[Any]], extra: Optional[Callable[[Any], dict[str, Any]]] = None,
    ) -> Any:
        """Runs a change and records it: the entry on success, with ``properties.error`` on failure (the error re-raised)."""

        async def record(props: dict[str, Any], text: str) -> None:
            if self._audit is None:
                return
            user = as_caller(caller).name or "anonymous"
            shown_name = name() if callable(name) else name
            try:
                await self._audit({
                    "event": event, "username": user, "actor": user, "target": f"docker:{host}/{kind}/{shown_name}",
                    "details": text, "properties": {"host": host, **props},
                })
            except Exception as err:  # noqa: BLE001 - the audit log is best effort
                self._log.warning("docker: audit failed: %s", _message(err))

        try:
            result = await run()
        except asyncio.CancelledError:
            raise
        except Exception as err:
            shown = getattr(err, "audit_message", None) or _message(err)
            await record({**properties, "error": shown}, f"{details} (failed: {shown})")
            raise
        await record({**properties, **(extra(result) if extra else {})}, details)
        return result

    async def _refusing(
        self, caller: Caller, host: Optional[str], event: str, kind: str, name: str, details: str, properties: dict[str, Any],
        check: Callable[[], None],
    ) -> None:
        """Runs a rule check of a change (read-only, protected); a refusal is recorded like any failed change
        (``properties.error``)."""
        try:
            check()
        except DockerError as err:
            failure = err

            async def fail() -> None:
                raise failure

            try:
                await self._audited(caller, (host or "").strip() or LOCAL_HOST, event, kind, name, details, properties, fail)
            except DockerError:
                pass
            raise

    # -- containers -------------------------------------------------------------------------------------------------

    async def _all_raw_containers(self, h: HostContext, all_: bool = True, size: bool = False) -> list[dict[str, Any]]:
        return (await h.client.json("GET", "/containers/json", query={"all": 1 if all_ else 0, "size": 1 if size else None})) or []

    async def _raw_containers(self, h: HostContext, all_: bool = True, size: bool = False) -> list[dict[str, Any]]:
        """The engine's raw container items without the hidden ones."""
        return self._visible(await self._all_raw_containers(h, all_, size))

    async def _hidden_ids(self, h: HostContext) -> set[str]:
        """The ids of the hidden containers (their events name them in their attributes)."""
        listing = await self._all_raw_containers(h)
        return {str(c.get("Id")) for c in listing if self.is_hidden(container_name(c), c.get("Labels") or {})}

    def _is_hidden_event(self, e: dict[str, Any], hidden: set[str]) -> bool:
        """Whether an event concerns a hidden container: a container event by its name and labels, any other by
        ``attributes.container``."""
        if e["type"] == "container":
            return self.is_hidden(e["name"], e["attributes"]) or e["id"] in hidden
        container = e["attributes"].get("container")
        return container is not None and container in hidden

    async def list_containers(self, host_name: Optional[str] = None, *, all: Optional[bool] = None, stack: Optional[str] = None) -> dict[str, Any]:  # noqa: A002
        h = self.host(host_name)
        containers = [self._map(c) for c in await self._raw_containers(h, all is not False)]
        if stack:
            containers = [c for c in containers if c["stack"] == stack]
        return {"host": h.name, "containers": _sorted(containers, lambda c: c["name"])}

    async def _resolve(self, h: HostContext, ref: Any) -> dict[str, Any]:
        """The visible container a reference (full id, id prefix of 3+ characters, or name) names; 404 / 400."""
        return self._resolve_in(await self._raw_containers(h), ref)

    @staticmethod
    def _resolve_in(listing: list[dict[str, Any]], ref: Any) -> dict[str, Any]:
        """:meth:`_resolve` against a container list already fetched."""
        wanted = str(ref if ref is not None else "").strip()
        if not wanted:
            raise DockerError(400, "a container is required")
        exact = [c for c in listing if c.get("Id") == wanted or container_name(c) == wanted]
        if len(exact) == 1:
            return exact[0]
        if len(exact) > 1:
            raise DockerError(400, f"more than one container matches {wanted}")
        if len(wanted) >= 3 and re.match(r"^[0-9a-f]+$", wanted, re.IGNORECASE):
            lower = wanted.lower()
            by_prefix = [c for c in listing if str(c.get("Id")).startswith(lower)]
            if len(by_prefix) == 1:
                return by_prefix[0]
            if len(by_prefix) > 1:
                raise DockerError(400, f"more than one container matches {wanted}")
        raise DockerError(404, f"no such container: {wanted}")

    async def get_container(self, host_name: Optional[str], ref: str) -> dict[str, Any]:
        h = self.host(host_name)
        raw = await self._resolve(h, ref)
        inspect = await h.client.json("GET", f"/containers/{raw['Id']}/json")
        return {"host": h.name, "container": map_detail(self._map(raw), inspect or {})}

    @staticmethod
    def _since_seconds(since: Optional[str]) -> Optional[float]:
        if since is None or since == "":
            return None
        seconds = parse_time(since)
        if seconds is None:
            raise DockerError(400, "since must be an ISO 8601 time")
        return seconds

    async def logs(
        self, host_name: Optional[str], ref: str, *, tail: Optional[int] = None, since: Optional[str] = None, timestamps: Optional[bool] = None,
    ) -> dict[str, Any]:
        h = self.host(host_name)
        tail = 100 if tail is None else tail
        if not isinstance(tail, int) or isinstance(tail, bool) or tail < 1 or tail > 2000:
            raise DockerError(400, "tail must be a whole number from 1 to 2000")
        since_seconds = self._since_seconds(since)
        stamps = timestamps is not False
        raw = await self._resolve(h, ref)
        inspect = await h.client.json("GET", f"/containers/{raw['Id']}/json")
        res = await h.client.request(
            "GET", f"/containers/{raw['Id']}/logs",
            query={"stdout": 1, "stderr": 1, "tail": tail, "since": since_seconds, "timestamps": 1 if stamps else 0}, timeout=30,
        )
        tty = ((inspect or {}).get("Config") or {}).get("Tty") is True
        return {"host": h.name, "lines": parse_logs(res.body, tty, stamps)}

    async def follow_logs(
        self, host_name: Optional[str], ref: str, on_lines: Callable[[list[dict[str, Any]]], None], *,
        tail: Optional[int] = None, since: Optional[str] = None, timestamps: Optional[bool] = None,
    ) -> None:
        """A live log stream for ``--follow``: lines as they come until the stream ends or the task is cancelled."""
        h = self.host(host_name)
        raw = await self._resolve(h, ref)
        inspect = await h.client.json("GET", f"/containers/{raw['Id']}/json")
        tty = ((inspect or {}).get("Config") or {}).get("Tty") is True
        stamps = timestamps is not False
        since_seconds = self._since_seconds(since)
        stream = await h.client.stream(
            "GET", f"/containers/{raw['Id']}/logs",
            query={"stdout": 1, "stderr": 1, "follow": 1, "tail": tail if tail is not None else 100, "since": since_seconds, "timestamps": 1 if stamps else 0},
            timeout=30,
        )
        buffer = b""
        try:
            async for chunk in stream:
                buffer += chunk
                # only whole frames (multiplexed) or whole lines (tty) are parsed; the rest waits for more
                if tty:
                    end = buffer.rfind(b"\n") + 1
                    # a line that never ends is flushed at the cut length
                    if end == 0 and len(buffer) >= MAX_LOG_LINE:
                        end = len(buffer)
                else:
                    end = 0
                    while end + 8 <= len(buffer) and end + 8 + int.from_bytes(buffer[end + 4:end + 8], "big") <= len(buffer):
                        end += 8 + int.from_bytes(buffer[end + 4:end + 8], "big")
                if end > 0:
                    lines = parse_logs(buffer[:end], tty, stamps)
                    buffer = buffer[end:]
                    if lines:
                        on_lines(lines)
        finally:
            stream.close()

    async def stats(self, host_name: Optional[str] = None, ids: Optional[list[str]] = None) -> dict[str, Any]:
        if ids and len(ids) > MAX_STATS_IDS:
            raise DockerError(400, f"too many ids ({MAX_STATS_IDS} at most)")
        h = self.host(host_name)
        # one container list for every reference; the same container named twice is sampled once
        listing = await self._raw_containers(h, bool(ids))
        targets = [c for c in listing if c.get("State") == "running"]
        if ids:
            targets = []
            for ref in ids:
                c = self._resolve_in(listing, ref)
                if not any(t.get("Id") == c.get("Id") for t in targets):
                    targets.append(c)

        async def sample(container_id: str) -> Any:
            return await h.client.json("GET", f"/containers/{container_id}/stats", query={"stream": 0, "one-shot": 1}, timeout=30)

        async def two_samples(c: dict[str, Any]) -> dict[str, Any]:
            first = await sample(c["Id"])
            if self._stats_gap > 0:
                await asyncio.sleep(self._stats_gap)
            second = await sample(c["Id"])
            return map_stats(c["Id"], container_name(c), first or {}, second or {})

        # at most STATS_AT_A_TIME containers are sampled at once
        stats: list[dict[str, Any]] = []
        for i in range(0, len(targets), STATS_AT_A_TIME):
            stats.extend(await asyncio.gather(*(two_samples(c) for c in targets[i:i + STATS_AT_A_TIME])))
        return {"host": h.name, "at": self._iso(), "stats": _sorted(list(stats), lambda s: s["name"])}

    # -- stats history and events summary (the Overview) ------------------------------------------------------------

    @property
    def _stats_interval(self) -> int:
        value = self.settings.stats_interval_seconds
        return effective_interval(30 if value is None else value)

    @property
    def _history_hours(self) -> int:
        try:
            n = math.floor(float(self.settings.stats_history_hours))
        except (TypeError, ValueError, OverflowError):
            return 24
        return min(168, max(1, n))

    def _now_seconds(self) -> int:
        return math.floor(self._now().timestamp())

    def _sampler_of(self, name: str) -> HostSampler:
        """The sampler's state of a host (created on first use)."""
        state = self._samplers.get(name)
        if state is None:
            state = HostSampler(self._history_hours)
            self._samplers[name] = state
        return state

    def start_sampler(self) -> None:
        """Starts the sampler with the plugin: one task per host, restarted (with empty buffers) when a stats setting or the host
        list changes.  Without a running event loop the first request starts it (:meth:`ensure_sampler`).  Never raises."""
        if not self._sampler_allowed:
            return
        self._sampler_started = True
        self._sampler_key = None
        self.ensure_sampler()

    def ensure_sampler(self) -> None:
        """Starts the sampler's tasks on the running loop when it was asked to start and they do not run yet.  Never raises."""
        if not self._sampler_started:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        try:
            if self._sampler_loop is not loop:
                # another loop (a restart in tests): the old tasks died with their loop
                self._sampler_loop = loop
                self._sampler_watch = None
                self._samplers.clear()
                self._sampler_key = None
            if self._sampler_watch is None or self._sampler_watch.done():
                self._sampler_watch = loop.create_task(self._watch_sampler())
            self._sync_sampler()
        except Exception as err:  # noqa: BLE001 - starting the sampler never fails the plugin
            self._log.warning("docker: the stats sampler did not start: %s", _message(err))

    def stop_sampler(self) -> None:
        """Stops the sampler's tasks and forgets its buffers (the server shuts down)."""
        self._sampler_started = False
        self._cancel_sampler_tasks(watch=True)
        self._samplers.clear()
        self._sampler_key = None

    def sampler_timers(self) -> list[str]:
        """The hosts whose sampler task runs (tests)."""
        return sorted(name for name, state in self._samplers.items() if state.task is not None and not state.task.done())

    def _cancel_sampler_tasks(self, watch: bool = False) -> None:
        current = None
        try:
            current = asyncio.current_task()
        except RuntimeError:
            pass
        tasks = [state.task for state in self._samplers.values() if state.task is not None]
        if watch and self._sampler_watch is not None:
            tasks.append(self._sampler_watch)
            self._sampler_watch = None
        for task in tasks:
            if task is not current:
                try:
                    task.cancel()
                except RuntimeError:  # its loop is closed
                    pass

    async def _watch_sampler(self) -> None:
        while True:
            await asyncio.sleep(SAMPLER_WATCH_SECONDS)
            self._sync_sampler()

    def _sync_sampler(self) -> None:
        """Applies a change of ``statsIntervalSeconds``, ``statsHistoryHours`` or of the hosts: empty buffers, new tasks.  A setting
        that cannot be read (or a host list that is not valid) means no sampling until it is; this never raises."""
        try:
            interval = self._stats_interval
            hosts = list(self.host_configs())
            key = json.dumps([interval, self._history_hours, hosts])
        except Exception as err:  # noqa: BLE001
            self._warn_once("sampler-settings", f"docker: the stats sampler is paused until the settings can be read: {_message(err)}")
            if self._sampler_key is not None:
                self._cancel_sampler_tasks()
                self._samplers.clear()
                self._sampler_key = None
            return
        if key == self._sampler_key:
            return
        self._cancel_sampler_tasks()
        self._samplers.clear()
        self._sampler_key = key
        if not interval or not self._sampler_started:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._sampler_key = None  # no loop: the next call with one starts the tasks
            return
        for name in hosts:
            state = self._sampler_of(name)
            state.task = loop.create_task(self._sample_forever(name, state, interval))

    async def _sample_forever(self, name: str, state: HostSampler, interval: int) -> None:
        while True:
            await asyncio.sleep(interval)
            if self._samplers.get(name) is not state:
                return  # replaced by a restart of the sampler
            try:
                await self.sample_tick(name)
            except Exception as err:  # noqa: BLE001 - nothing throws out of the sampler's task
                self._log.debug("docker: stats tick of %s failed: %s", name, _message(err))

    async def sample_tick(self, host_name: Optional[str] = None) -> str:
        """One tick of a host's sampler (the task calls it; tests call it directly): one engine sample of each running, visible
        container, a point for those with a previous sample, then the events since the previous tick.  A failing tick records
        nothing and never throws; after 3 failures in a row the host is tried only every ``max(interval, 300)`` seconds.
        Answers ``ok``, ``failed``, ``skipped`` or ``off``."""
        interval = self._stats_interval
        if not interval:
            return "off"
        h = self.host(host_name)
        self._sync_sampler()
        state = self._sampler_of(h.name)
        t = self._now_seconds()
        if state.running:
            return "skipped"
        if state.failures >= SAMPLER_FAILURES and state.last_attempt is not None and t < state.last_attempt + max(interval, SAMPLER_BACKOFF_SECONDS):
            return "skipped"
        state.running = True
        state.last_attempt = t
        try:
            try:
                running = [c for c in self._visible(await self._all_raw_containers(h, False)) if c.get("State") == "running"]
            except Exception:  # noqa: BLE001 - an unreachable host is a failed tick
                state.failures += 1
                return "failed"
            state.failures = 0
            current: dict[str, Any] = {}
            samples: list[dict[str, Any]] = []

            async def one(c: dict[str, Any]) -> None:
                try:
                    raw = await h.client.json("GET", f"/containers/{c['Id']}/stats", query={"stream": 0, "one-shot": 1}, timeout=30)
                    current[c["Id"]] = raw
                    before = state.previous.get(c["Id"])
                    if before:
                        samples.append(map_stats(c["Id"], container_name(c), before or {}, raw or {}))
                except Exception:  # noqa: BLE001 - a container that stopped between the list and the sample: no point, no remembered sample
                    pass

            for i in range(0, len(running), STATS_AT_A_TIME):
                await asyncio.gather(*(one(c) for c in running[i:i + STATS_AT_A_TIME]))
            state.previous = current
            state.history.tick(t, samples)
            await self._count_events(h, state, t)
            return "ok"
        finally:
            state.running = False

    async def _count_events(self, h: HostContext, state: HostSampler, t: int) -> None:
        """Reads the engine's events of the seconds after the previous read up to ``t - 1`` and counts them; a failed read
        leaves them for the next tick."""
        since = t - self._history_hours * 3600 if state.last_events_until is None else state.last_events_until + 1
        until = t - 1
        if until < since:
            return
        try:
            events, hidden = await self._read_counted_events(h, since, until)
            state.counter.add(events, hidden)
            state.counter.drop(t)
            state.last_events_until = until
        except Exception:  # noqa: BLE001 - the next tick reads from the same ``since``
            pass

    async def _read_counted_events(self, h: HostContext, since: int, until: int) -> tuple[list[dict[str, Any]], list[str]]:
        """The counted-event candidates between two instants (epoch seconds) and the ids of the hidden containers."""
        res = await h.client.request("GET", "/events", query={"since": since, "until": until}, timeout=30)
        hidden = await self._hidden_ids(h)
        events: list[dict[str, Any]] = []
        for e in self._parse_events(res.body.decode("utf-8", "replace")):
            when = parse_time(e["time"]) if e["time"] else None
            if when is None or self._is_hidden_event(e, hidden):
                continue
            events.append({"time": math.floor(when), "type": e["type"], "action": e["action"], "id": e["id"], "attributes": e["attributes"]})
        return events, list(hidden)

    async def stats_history(
        self, host_name: Optional[str] = None, *, ids: Optional[list[str]] = None, from_: Optional[str] = None, to: Optional[str] = None,
        step: Optional[str] = None,
    ) -> dict[str, Any]:
        """``GET /stats/history``: the answer of the host's history buffer (CONTRACT.md section 4)."""
        if ids and len(ids) > MAX_STATS_IDS:
            raise DockerError(400, f"too many ids ({MAX_STATS_IDS} at most)")
        h = self.host(host_name)
        self._sync_sampler()
        state = self._sampler_of(h.name)
        try:
            answer = state.history.answer({"ids": ids, "from": from_, "to": to, "step": step}, self._now_seconds(), self._stats_interval)
        except StatsInputError as err:
            raise DockerError(400, str(err)) from err
        return {"host": h.name, **answer}

    async def events_summary(self, host_name: Optional[str] = None, hours: Optional[str] = None) -> dict[str, Any]:
        """``GET /events/summary``: counted container events per hour (the sampler's counter, or on demand when it is off)."""
        h = self.host(host_name)
        self._sync_sampler()
        on = self._stats_interval > 0
        keep = self._history_hours
        limit = keep if on else min(24, keep)
        try:
            count = parse_summary_hours(hours, limit, 24)
        except StatsInputError as err:
            raise DockerError(400, str(err)) from err
        now = self._now_seconds()
        if on:
            return {"host": h.name, **self._sampler_of(h.name).counter.summary(now, count)}
        # the sampler is off: count the engine's events of the whole hours of the window now
        first = math.floor(now / 3600) * 3600 - (count - 1) * 3600
        events, hidden = await self._read_counted_events(h, first, now)
        counter = EventCounter(count)
        counter.add(events, hidden)
        return {"host": h.name, **counter.summary(now, count)}

    # -- info, disk usage, events -----------------------------------------------------------------------------------

    async def info(self, host_name: Optional[str] = None) -> dict[str, Any]:
        h = self.host(host_name)
        info, version, listing = await asyncio.gather(
            h.client.json("GET", "/info"), h.client.json("GET", "/version"), self._raw_containers(h),
        )
        info, version = info or {}, version or {}

        def count(state: str) -> int:
            return len([c for c in listing if c.get("State") == state])

        return {
            "host": h.name,
            "version": text_of(info.get("ServerVersion") if info.get("ServerVersion") is not None else version.get("Version")),
            "apiVersion": text_of(version.get("ApiVersion")),
            "os": text_of(info.get("OperatingSystem")),
            "kernel": text_of(info.get("KernelVersion")),
            "arch": text_of(info.get("Architecture")),
            "cpus": number_of(info.get("NCPU"), 0),
            "memoryBytes": number_of(info.get("MemTotal"), 0),
            "name": text_of(info.get("Name")),
            "storageDriver": text_of(info.get("Driver")),
            "rootDir": text_of(info.get("DockerRootDir")),
            "containers": {
                "total": len(listing),
                "running": count("running"),
                "paused": count("paused"),
                "stopped": len([c for c in listing if c.get("State") not in ("running", "paused")]),
            },
            "images": number_of(info.get("Images"), 0),
        }

    async def df(self, host_name: Optional[str] = None) -> dict[str, Any]:
        h = self.host(host_name)
        df, listing = await asyncio.gather(h.client.json("GET", "/system/df"), self._raw_containers(h))
        df = df or {}
        visible_ids = {c.get("Id") for c in listing}

        def total(items: list[Any], pick: Callable[[Any], Any]) -> float | int:
            result = 0
            for i in items:
                result += max(0, number_of(pick(i), 0))
            return result

        images: list[Any] = df.get("Images") or []
        containers = [c for c in (df.get("Containers") or []) if c.get("Id") in visible_ids]
        volumes: list[Any] = df.get("Volumes") or []
        cache: list[Any] = df.get("BuildCache") or []
        return {
            "host": h.name,
            "images": {
                "count": len(images),
                "sizeBytes": total(images, lambda i: i.get("Size")),
                "reclaimableBytes": total([i for i in images if number_of(i.get("Containers"), 0) == 0], lambda i: i.get("Size")),
            },
            "containers": {
                "count": len(containers),
                "sizeBytes": total(containers, lambda c: c.get("SizeRw")),
                "reclaimableBytes": total([c for c in containers if c.get("State") not in ("running", "paused")], lambda c: c.get("SizeRw")),
            },
            "volumes": {
                "count": len(volumes),
                "sizeBytes": total(volumes, lambda v: (v.get("UsageData") or {}).get("Size")),
                "reclaimableBytes": total(
                    [v for v in volumes if number_of((v.get("UsageData") or {}).get("RefCount"), 0) == 0], lambda v: (v.get("UsageData") or {}).get("Size"),
                ),
            },
            "buildCache": {
                "count": len(cache),
                "sizeBytes": total(cache, lambda c: c.get("Size")),
                "reclaimableBytes": total([c for c in cache if not c.get("InUse")], lambda c: c.get("Size")),
            },
        }

    def _map_event(self, raw: dict[str, Any]) -> dict[str, Any]:
        actor = raw.get("Actor") or {}
        attributes = {k: js_str(v) for k, v in (actor.get("Attributes") or {}).items()}
        files = self._clean_config_files_label(attributes.get(COMPOSE_PROJECT), attributes.get(COMPOSE_CONFIG_FILES))
        if files is None:
            attributes.pop(COMPOSE_CONFIG_FILES, None)
        else:
            attributes[COMPOSE_CONFIG_FILES] = files
        when = raw.get("time")
        if when is None and raw.get("timeNano"):
            when = raw["timeNano"] / 1e9
        return {
            "time": iso_seconds(when),
            "type": text_of(raw.get("Type") if raw.get("Type") is not None else raw.get("type")),
            "action": text_of(raw.get("Action") if raw.get("Action") is not None else raw.get("status")),
            "id": text_of(actor.get("ID") if actor.get("ID") is not None else raw.get("id")),
            "name": text_of(attributes.get("name")),
            "attributes": attributes,
        }

    def _parse_events(self, text: str) -> list[dict[str, Any]]:
        events = []
        for line in text.split("\n"):
            if not line.strip():
                continue
            try:
                events.append(self._map_event(json.loads(line)))
            except (ValueError, AttributeError):
                continue  # a partial line
        return events

    async def events(self, host_name: Optional[str] = None, *, since: Optional[int] = None, limit: Optional[int] = None) -> dict[str, Any]:
        h = self.host(host_name)
        since = 3600 if since is None else since
        limit = 200 if limit is None else limit
        if not isinstance(since, int) or since < 1 or since > 86400:
            raise DockerError(400, "since must be a whole number of seconds from 1 to 86400")
        if not isinstance(limit, int) or limit < 1 or limit > 1000:
            raise DockerError(400, "limit must be a whole number from 1 to 1000")
        now = math.floor(self._now().timestamp())
        res = await h.client.request("GET", "/events", query={"since": now - since, "until": now}, timeout=30)
        hidden = await self._hidden_ids(h)
        kept = [e for e in self._parse_events(res.body.decode("utf-8", "replace")) if not self._is_hidden_event(e, hidden)]
        # newest first; the engine's order is oldest first
        return {"host": h.name, "events": list(reversed(kept))[:limit]}

    async def follow_events(self, host_name: Optional[str], since: int, on_events: Callable[[list[dict[str, Any]]], None]) -> None:
        """Events as they happen, for ``docker system events --follow``."""
        h = self.host(host_name)
        now = math.floor(self._now().timestamp())
        hidden = await self._hidden_ids(h)
        stream = await h.client.stream("GET", "/events", query={"since": now - since}, timeout=30)
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        buffer = ""
        try:
            async for chunk in stream:
                buffer += decoder.decode(chunk)
                parts = buffer.split("\n")
                buffer = parts.pop()
                parsed = self._parse_events("\n".join(parts))
                # a hidden container created after the follow started: its id is hidden from then on (its network and
                # volume events name it in their attributes)
                for e in parsed:
                    if e.get("type") == "container" and e.get("id") and self.is_hidden(e.get("name") or "", e.get("attributes") or {}):
                        hidden.add(e["id"])
                events = [e for e in parsed if not self._is_hidden_event(e, hidden)]
                if events:
                    on_events(events)
        finally:
            stream.close()

    # -- container actions ------------------------------------------------------------------------------------------

    async def _refreshed(self, h: HostContext, container_id: str) -> dict[str, Any]:
        listing = await h.client.json("GET", "/containers/json", query={"all": 1, "filters": json.dumps({"id": [container_id]}, separators=(",", ":"))})
        raw = next((c for c in (listing or []) if c.get("Id") == container_id), None)
        if raw is None:
            raise DockerError(404, f"no such container: {container_id}")
        return self._map(raw)

    @staticmethod
    async def _run_action(h: HostContext, container_id: str, action: str) -> None:
        slow = action in ("stop", "restart")
        await h.client.request("POST", f"/containers/{container_id}/{action}", allow_304=True, timeout=90 if slow else None)

    async def container_action(self, host_name: Optional[str], ref: str, action: str, caller: Caller = None) -> dict[str, Any]:
        if action not in CONTAINER_ACTIONS:
            raise DockerError(400, f"unknown action: {action}")
        await self._refusing(
            caller, host_name, f"docker.container.{action}", "container", ref, f"{action} container {ref}", {"container": ref}, self.assert_writable,
        )
        h = self.host(host_name)
        raw = await self._resolve(h, ref)
        container = self._map(raw)
        await self._refusing(
            caller, h.name, f"docker.container.{action}", "container", container["name"], f"{action} container {container['name']}",
            {"container": container["name"], "id": container["shortId"]}, lambda: self._check_changeable(h, container),
        )
        await self._audited(
            caller, h.name, f"docker.container.{action}", "container", container["name"], f"{action} container {container['name']}",
            {"container": container["name"], "id": container["shortId"]}, lambda: self._run_action(h, container["id"], action),
        )
        return {"ok": True, "container": await self._refreshed(h, container["id"])}

    async def remove_container(self, host_name: Optional[str], ref: str, *, force: Optional[bool] = None, volumes: Optional[bool] = None, caller: Caller = None) -> dict[str, Any]:
        await self._refusing(
            caller, host_name, "docker.container.remove", "container", ref, f"remove container {ref}", {"container": ref}, self.assert_writable,
        )
        h = self.host(host_name)
        container = self._map(await self._resolve(h, ref))
        await self._refusing(
            caller, h.name, "docker.container.remove", "container", container["name"], f"remove container {container['name']}",
            {"container": container["name"], "id": container["shortId"]}, lambda: self._check_changeable(h, container),
        )
        await self._audited(
            caller, h.name, "docker.container.remove", "container", container["name"], f"remove container {container['name']}",
            {"container": container["name"], "id": container["shortId"], "force": force is True, "volumes": volumes is True},
            lambda: h.client.request("DELETE", f"/containers/{container['id']}", query={"force": 1 if force else 0, "v": 1 if volumes else 0}),
        )
        return {"ok": True}

    async def prune_containers(self, host_name: Optional[str] = None, caller: Caller = None) -> dict[str, Any]:
        await self._refusing(
            caller, host_name, "docker.containers.prune", "containers", "stopped", "prune stopped containers", {}, self.assert_writable,
        )
        h = self.host(host_name)
        stopped = [c for c in await self._raw_containers(h, True, True) if c.get("State") in ("exited", "dead", "created") and not self._map(c)["protected"] and not self._is_locked(h.name, {"id": c["Id"], "name": container_name(c)})]

        async def run() -> dict[str, Any]:
            removed: list[str] = []
            reclaimed: float | int = 0
            for c in _sorted(stopped, container_name):
                try:
                    await h.client.request("DELETE", f"/containers/{c['Id']}", query={"force": 0, "v": 0})
                    removed.append(container_name(c))
                    reclaimed += number_of(c.get("SizeRw"), 0)
                except Exception as err:  # noqa: BLE001
                    if not isinstance(err, DockerError) or err.status != 404:
                        self._log.warning("docker: prune skipped %s: %s", container_name(c), _message(err))
            return {"removed": removed, "reclaimedBytes": reclaimed}

        return await self._audited(
            caller, h.name, "docker.containers.prune", "containers", "stopped", "prune stopped containers", {}, run,
            lambda r: {"removed": len(r["removed"]), "reclaimedBytes": r["reclaimedBytes"]},
        )

    # -- exec -------------------------------------------------------------------------------------------------------

    @staticmethod
    def _validate_exec(options: dict[str, Any]) -> dict[str, Any]:
        command = options.get("command")
        if not isinstance(command, list) or len(command) == 0 or any(not isinstance(c, str) for c in command):
            raise DockerError(400, "command must be a non-empty array of strings")
        if len(command) > 256 or any(len(c) > 65536 for c in command):
            raise DockerError(400, "command is too long")
        for key in ("user", "workdir"):
            v = options.get(key)
            if v is not None and (not isinstance(v, str) or len(v) > 256):
                raise DockerError(400, f"{key} must be a string")
        raw_timeout = options.get("timeoutSeconds")
        timeout = 30 if raw_timeout is None else raw_timeout
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not float(timeout).is_integer() or timeout < 1 or timeout > 300:
            raise DockerError(400, "timeoutSeconds must be a whole number from 1 to 300")
        return {"command": command, "user": options.get("user") or None, "workdir": options.get("workdir") or None, "timeout": int(timeout)}

    async def exec(self, host_name: Optional[str], ref: str, options: dict[str, Any], caller: Caller = None) -> dict[str, Any]:
        """Runs a command in a container and returns its output (each stream capped at 1 MB)."""
        data = self._validate_exec(options)
        text = " ".join(data["command"])
        brief = text[:200] + "…" if len(text) > 200 else text
        await self._refusing(
            caller, host_name, "docker.exec.run", "container", ref, f"run in {ref}: {brief}", {"container": ref, "command": data["command"]}, self.assert_writable,
        )
        h = self.host(host_name)
        container = self._map(await self._resolve(h, ref))
        await self._refusing(
            caller, h.name, "docker.exec.run", "container", container["name"], f"run in {container['name']}: {brief}",
            {"container": container["name"], "command": data["command"]}, lambda: self._check_changeable(h, container),
        )
        properties: dict[str, Any] = {"container": container["name"], "command": data["command"]}
        if data["user"]:
            properties["user"] = data["user"]
        if data["workdir"]:
            properties["workdir"] = data["workdir"]

        async def run() -> dict[str, Any]:
            body: dict[str, Any] = {"AttachStdout": True, "AttachStderr": True, "Tty": False, "Cmd": data["command"]}
            if data["user"]:
                body["User"] = data["user"]
            if data["workdir"]:
                body["WorkingDir"] = data["workdir"]
            created = await h.client.json("POST", f"/containers/{container['id']}/exec", body=body)
            upgrade = await h.client.upgrade(f"/exec/{created['Id']}/start", {"Detach": False, "Tty": False})
            output = await self._collect_exec(upgrade, data["timeout"])
            return {"exitCode": await self._exec_exit_code(h, created["Id"]), **output}

        return await self._audited(
            caller, h.name, "docker.exec.run", "container", container["name"],
            f"run in {container['name']}: {brief}", properties, run,
            lambda r: {"exitCode": r["exitCode"]},
        )

    @staticmethod
    async def _exec_exit_code(h: HostContext, exec_id: str) -> int:
        """The exit code of an exec, read once the engine says it is no longer running (polled for up to 2 s; 1 when
        it never stops)."""
        deadline = time.monotonic() + 2
        while True:
            try:
                inspect = await h.client.json("GET", f"/exec/{exec_id}/json")
            except Exception:  # noqa: BLE001
                return 1
            if (inspect or {}).get("Running") is not True:
                return number_of((inspect or {}).get("ExitCode"), 0)
            if time.monotonic() >= deadline:
                return 1
            await asyncio.sleep(0.05)

    @staticmethod
    async def _collect_exec(upgrade: EngineUpgrade, timeout_seconds: int) -> dict[str, Any]:
        chunks: dict[str, list[bytes]] = {"stdout": [], "stderr": []}
        sizes = {"stdout": 0, "stderr": 0}
        truncated = False
        pending = b""

        async def read_all() -> None:
            nonlocal pending, truncated
            while True:
                data = await upgrade.read()
                if not data:
                    return
                pending += data
                while len(pending) >= 8:
                    size = int.from_bytes(pending[4:8], "big")
                    if len(pending) < 8 + size:
                        break
                    stream = "stderr" if pending[0] == 2 else "stdout"
                    payload = pending[8:8 + size]
                    pending = pending[8 + size:]
                    room = EXEC_OUTPUT_CAP - sizes[stream]
                    if len(payload) > room:
                        truncated = True
                    if room > 0:
                        part = payload[:room]
                        chunks[stream].append(part)
                        sizes[stream] += len(part)

        try:
            await asyncio.wait_for(read_all(), timeout_seconds)
        except (asyncio.TimeoutError, TimeoutError) as err:
            raise DockerError(504, f"the command did not finish in {timeout_seconds} s") from err
        finally:
            upgrade.close()
        return {
            "stdout": b"".join(chunks["stdout"]).decode("utf-8", "replace"),
            "stderr": b"".join(chunks["stderr"]).decode("utf-8", "replace"),
            "truncated": truncated,
        }

    async def check_exec(self, host_name: Optional[str], ref: str, caller: Caller = None) -> dict[str, Any]:
        """The rules an exec must pass (not read-only, a known host and container, not protected): the container, else the error."""
        await self._refusing(
            caller, host_name, "docker.exec.session", "container", ref, f"interactive session in {ref}", {"container": ref}, self.assert_writable,
        )
        h = self.host(host_name)
        container = self._map(await self._resolve(h, ref))
        await self._refusing(
            caller, h.name, "docker.exec.session", "container", container["name"], f"interactive session in {container['name']}",
            {"container": container["name"]}, lambda: self._check_changeable(h, container),
        )
        if container["state"] == "paused":
            raise DockerError(409, f"container {container['name']} is paused, unpause it before exec")
        if container["state"] != "running":
            raise DockerError(409, f"container {container['name']} is not running")
        return {"host": h.name, "container": container}

    async def prepare_exec_session(
        self, host_name: Optional[str], ref: str, *, command: Optional[list[str]] = None, user: Optional[str] = None, caller: Caller = None,
    ) -> dict[str, Any]:
        """Prepares an interactive exec session (a TTY): the rules, the container and the exec created."""
        await self._refusing(
            caller, host_name, "docker.exec.session", "container", ref, f"interactive session in {ref}", {"container": ref}, self.assert_writable,
        )
        if user is not None and len(user) > 256:
            raise DockerError(400, "user must be a string")
        h = self.host(host_name)
        container = self._map(await self._resolve(h, ref))
        await self._refusing(
            caller, h.name, "docker.exec.session", "container", container["name"], f"interactive session in {container['name']}",
            {"container": container["name"]}, lambda: self._check_changeable(h, container),
        )
        if container["state"] == "paused":
            raise DockerError(409, f"container {container['name']} is paused, unpause it before exec")
        if container["state"] != "running":
            raise DockerError(409, f"container {container['name']} is not running")
        argv = command if command else list(DEFAULT_SHELL)
        body: dict[str, Any] = {
            "AttachStdin": True, "AttachStdout": True, "AttachStderr": True, "Tty": True, "Cmd": argv, "Env": ["TERM=xterm-256color"],
        }
        if user:
            body["User"] = user
        created = await h.client.json("POST", f"/containers/{container['id']}/exec", body=body)
        session: dict[str, Any] = {"host": h.name, "container": container, "execId": created["Id"], "command": argv}
        if user:
            session["user"] = user
        return session

    async def start_exec_session(self, prepared: dict[str, Any], *, cols: Optional[int] = None, rows: Optional[int] = None, caller: Caller = None) -> tuple[EngineUpgrade, Callable[[int, int], Awaitable[None]], Callable[[], Awaitable[int]]]:
        """Starts a prepared exec and hands over the raw TTY stream (plus a ``resize`` and the ``exit_code`` reader)."""
        h = self.host(prepared["host"])

        async def resize(width: int, height: int) -> None:
            try:
                await h.client.request("POST", f"/exec/{prepared['execId']}/resize", query={"h": height, "w": width})
            except Exception:  # noqa: BLE001 - the exec may have ended
                pass

        properties: dict[str, Any] = {"container": prepared["container"]["name"], "command": prepared["command"]}
        if prepared.get("user"):
            properties["user"] = prepared["user"]
        upgrade = await self._audited(
            caller, h.name, "docker.exec.session", "container", prepared["container"]["name"],
            f"interactive session in {prepared['container']['name']}: {' '.join(prepared['command'])}", properties,
            lambda: h.client.upgrade(f"/exec/{prepared['execId']}/start", {"Detach": False, "Tty": True}),
        )
        if cols and rows:
            await resize(cols, rows)
        return upgrade, resize, lambda: self._exec_exit_code(h, prepared["execId"])

    # -- images -----------------------------------------------------------------------------------------------------

    async def images(self, host_name: Optional[str] = None) -> dict[str, Any]:
        h = self.host(host_name)
        raw, containers = await asyncio.gather(h.client.json("GET", "/images/json"), self._raw_containers(h))
        images = []
        for i in raw or []:
            tags = [t for t in (i.get("RepoTags") or []) if t and t != "<none>:<none>"]
            images.append({
                "id": js_str(i["Id"]),
                "shortId": short_id(i["Id"]),
                "tags": tags,
                "sizeBytes": number_of(i.get("Size"), 0),
                "createdAt": iso_seconds(i.get("Created")),
                "containers": len([c for c in containers if c.get("ImageID") == i["Id"]]),
                "dangling": len(tags) == 0,
            })
        # newest first, then by id
        images.sort(key=lambda i: i["id"])
        images.sort(key=lambda i: i["createdAt"] or "", reverse=True)
        return {"host": h.name, "images": images}

    async def remove_image(self, host_name: Optional[str], image_id: str, *, force: Optional[bool] = None, caller: Caller = None) -> dict[str, Any]:
        await self._refusing(
            caller, host_name, "docker.image.remove", "image", image_id, f"remove image {image_id}", {"image": image_id}, self.assert_writable,
        )
        h = self.host(host_name)
        if not image_id or not image_id.strip():
            raise DockerError(400, "an image is required")
        assert_path_name("image", image_id)

        async def run() -> dict[str, Any]:
            items = await h.client.json("DELETE", f"/images/{encode_component(image_id)}", query={"force": 1 if force else 0}) or []
            return {
                "ok": True,
                "untagged": [js_str(i["Untagged"]) for i in items if i.get("Untagged")],
                "deleted": [js_str(i["Deleted"]) for i in items if i.get("Deleted")],
            }

        return await self._audited(
            caller, h.name, "docker.image.remove", "image", image_id, f"remove image {image_id}", {"image": image_id, "force": force is True}, run,
        )

    async def prune_images(self, host_name: Optional[str] = None, *, all: Optional[bool] = None, caller: Caller = None) -> dict[str, Any]:  # noqa: A002
        await self._refusing(
            caller, host_name, "docker.images.prune", "images", "unused" if all else "dangling",
            "prune every unused image" if all else "prune dangling images", {"all": all is True}, self.assert_writable,
        )
        h = self.host(host_name)

        async def run() -> dict[str, Any]:
            res = await h.client.json(
                "POST", "/images/prune", query={"filters": json.dumps({"dangling": ["false" if all else "true"]}, separators=(",", ":"))}, timeout=120,
            ) or {}
            removed = [js_str(i.get("Untagged") if i.get("Untagged") is not None else i.get("Deleted")) for i in res.get("ImagesDeleted") or []]
            return {"removed": removed, "reclaimedBytes": number_of(res.get("SpaceReclaimed"), 0)}

        return await self._audited(
            caller, h.name, "docker.images.prune", "images", "unused" if all else "dangling",
            "prune every unused image" if all else "prune dangling images", {"all": all is True}, run,
            lambda r: {"removed": len(r["removed"]), "reclaimedBytes": r["reclaimedBytes"]},
        )

    # -- operations (pulls) -----------------------------------------------------------------------------------------

    def is_admin(self, caller: Caller) -> bool:
        """Whether a caller sees the log of a compose operation: it holds ``docker:admin``, or it has no principal and the
        server allows unprotected callers (``allowUnprotected``)."""
        c = as_caller(caller)
        if c.admin is True:
            return True
        return not c.signed_in and self.settings.allow_unprotected is True

    @staticmethod
    def public_operation(op: dict[str, Any], admin: bool = False) -> dict[str, Any]:
        """A copy of the operation; for a caller without ``docker:admin`` a ``stack-up`` has no log and no message."""
        copy = dict(op)
        if op.get("kind") == "stack-up" and not admin:
            copy["log"] = []
            copy.pop("message", None)
        return copy

    def operation_for_readers(self, op: dict[str, Any]) -> dict[str, Any]:
        """The operation as callers without ``docker:admin`` may see it (the event personalizer of the plugin uses it)."""
        return self.public_operation(op, False)

    def operations(self, caller: Caller = None) -> dict[str, Any]:
        """Every running operation and the newest finished ones, 50 in all, newest first."""
        admin = self.is_admin(caller)
        running = len([r for r in self._operations if r.op["state"] == "running"])
        budget = max(0, MAX_OPERATIONS - running)
        shown: list[OperationRecord] = []
        for r in reversed(self._operations):
            if r.op["state"] == "running":
                shown.append(r)
            elif budget > 0:
                shown.append(r)
                budget -= 1
        return {"operations": [self.public_operation(r.op, admin) for r in shown]}

    def operation(self, op_id: str, caller: Caller = None) -> dict[str, Any]:
        admin = self.is_admin(caller)
        record = next((r for r in self._operations if r.op["id"] == op_id), None)
        if record is None:
            raise DockerError(404, f"no such operation: {op_id}")
        return {"operation": self.public_operation(record.op, admin)}

    async def wait_operation(self, op_id: str) -> dict[str, Any]:
        """Resolves when the operation ended (done or failed)."""
        record = next((r for r in self._operations if r.op["id"] == op_id), None)
        if record is None:
            raise DockerError(404, f"no such operation: {op_id}")
        await asyncio.shield(record.done)
        return dict(record.op)

    def _spawn(self, coro: Awaitable[Any]) -> "asyncio.Task[Any]":
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _start_operation(
        self, kind: str, title: str, host: str, caller: Caller, run: Callable[[Callable[[dict[str, Any]], None]], Awaitable[Optional[str]]],
        key: Optional[str] = None, names: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        if len([r for r in self._operations if r.op["state"] == "running"]) >= MAX_RUNNING_OPERATIONS:
            raise DockerError(409, f"too many operations are running ({MAX_RUNNING_OPERATIONS} at most)")
        busy = next((n for n in names or [] if any(r.op["state"] == "running" and r.names and n in r.names for r in self._operations)), None)
        if busy is not None:
            raise DockerError(409, f"container {busy[busy.index('/') + 1:]} is already being updated")
        op: dict[str, Any] = {
            "id": self._new_id(), "kind": kind, "title": title, "state": "running", "startedAt": self._iso(), "progress": None, "log": [],
        }
        if as_caller(caller).name:
            op["user"] = as_caller(caller).name
        op["host"] = host
        record = OperationRecord(op)
        record.key = key
        record.names = names

        async def publish() -> None:
            try:
                if self._publish is not None:
                    # once, to docker:read; the plugin's personalizer reduces a stack-up for sockets without docker:admin
                    await self._publish(OPERATION_EVENT, dict(op), "docker:read")
            except Exception:  # noqa: BLE001 - an event nobody gets is not an error
                pass

        def emit(force: bool) -> None:
            now = time.monotonic()
            if not force and now - record.last_progress_event < 1.0:
                return
            record.last_progress_event = now
            self._spawn(publish())

        def update(patch: dict[str, Any]) -> None:
            op.update(patch)
            emit(False)

        self._operations.append(record)
        if len(self._operations) > MAX_OPERATIONS * 2:
            # only finished operations go: a running one still counts towards the cap of 5
            for old in [r for r in self._operations if r.op["state"] != "running"]:
                if len(self._operations) <= MAX_OPERATIONS:
                    break
                self._operations.remove(old)
        emit(True)

        async def work() -> None:
            try:
                final = await run(update)
                op["state"] = "done"
                op["finishedAt"] = self._iso()
                if final:
                    op["message"] = final
            except asyncio.CancelledError:
                op["state"] = "failed"
                op["finishedAt"] = self._iso()
                op["error"] = "cancelled"
                emit(True)
                record.done.set_result(None)
                raise
            except Exception as err:  # noqa: BLE001 - the operation failed, with the error
                op["state"] = "failed"
                op["finishedAt"] = self._iso()
                op["error"] = _message(err)
            emit(True)
            if not record.done.done():
                record.done.set_result(None)

        record.task = self._spawn(work())
        # the work runs up to its first wait, as the operation's first answer shows it (a JS promise body runs at once)
        await asyncio.sleep(0)
        return dict(op)

    async def _pull_into(self, h: HostContext, image: str, update: Callable[[dict[str, Any]], None]) -> Optional[str]:
        """Pulls one image (progress as bytes of the layers) and returns the last status line."""
        ref = normalize_image_ref(image)
        name, tag = ref["name"], ref["tag"]
        query = {"fromImage": f"{name}{tag}"} if tag.startswith("@") else {"fromImage": name, "tag": tag}
        login = self._registry_for(name)
        stream = await h.client.stream("POST", "/images/create", query=query, timeout=60, headers={"X-Registry-Auth": registry_auth_header(login)} if login else None)
        layers: dict[str, tuple[float, float]] = {}
        state: dict[str, Optional[str]] = {"last": None, "error": None}

        def line(text: str) -> None:
            if not text.strip():
                return
            try:
                item = json.loads(text)
            except ValueError:
                return
            if not isinstance(item, dict):
                return
            if item.get("error"):
                state["error"] = js_str(item["error"])
            if item.get("status"):
                state["last"] = js_str(item["status"])
            detail = item.get("progressDetail")
            if item.get("id") and isinstance(detail, dict) and number_of(detail.get("total"), 0) > 0:
                layers[js_str(item["id"])] = (number_of(detail.get("current"), 0), number_of(detail["total"]))
            if layers:
                current = total = 0
                for c, t in layers.values():
                    current += min(c, t)
                    total += t
                patch: dict[str, Any] = {"progress": {"current": current, "total": total}}
                if state["last"]:
                    patch["message"] = state["last"]
                update(patch)
            elif state["last"]:
                update({"message": state["last"]})

        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        buffer = ""
        iterator = stream.__aiter__()
        try:
            while True:
                # An engine that goes silent fails the pull
                try:
                    chunk = await asyncio.wait_for(iterator.__anext__(), self._pull_silence)
                except StopAsyncIteration:
                    break
                except (asyncio.TimeoutError, TimeoutError) as err:
                    raise RuntimeError(f"the engine sent nothing for {round(self._pull_silence)} s") from err
                buffer += decoder.decode(chunk)
                parts = buffer.split("\n")
                buffer = parts.pop()
                for part in parts:
                    line(part)
            # A connection that closes without the end of the stream ends without a result
            if stream.incomplete:
                raise RuntimeError("the engine closed the connection before the pull ended")
            line(buffer)
        finally:
            stream.close()
        if state["error"]:
            raise RuntimeError(state["error"])
        return state["last"]

    async def pull(self, host_name: Optional[str], image: Any, caller: Caller = None) -> dict[str, Any]:
        """Starts a pull in the background (202 with the operation)."""
        if not isinstance(image, str) or not image.strip() or len(image) > 512 or re.search(r"\s", image.strip()):
            raise DockerError(400, "image must be an image name, for example nginx:1.27")
        ref = normalize_image_ref(image)["ref"]
        await self._refusing(caller, host_name, "docker.image.pull", "image", ref, f"pull image {ref}", {"image": ref}, self.assert_writable)
        h = self.host(host_name)

        def run(update: Callable[[dict[str, Any]], None]) -> Awaitable[Optional[str]]:
            return self._audited(
                caller, h.name, "docker.image.pull", "image", ref, f"pull image {ref}", {"image": ref}, lambda: self._pull_into(h, ref, update),
            )

        return await self._start_operation("pull", f"Pull {ref}", h.name, caller, run)

    # -- registries (section 14.1) ----------------------------------------------------------------------------------

    def _registry_for(self, image_name: str) -> Optional[RegistryEntry]:
        """The login for the registry an image comes from (used by every Engine API pull); a registries file that cannot be read
        is warned about once and the pull goes without."""
        try:
            return self._registry_store.find(registry_of_image(image_name))
        except DockerError as err:
            self._warn_once("registries", f"docker: {err.message}; pulls go without registry logins")
            return None

    def _write_docker_config(self, private_dir: str) -> Optional[tuple[str, list[str]]]:
        """The logins as the engine hands them to compose: ``<private folder>/docker/config.json`` (0600) and its folder (0700), as
        (folder, secrets), or None without any login."""
        try:
            entries = self._registry_store.load()
        except DockerError as err:
            self._warn_once("registries", f"docker: {err.message}; compose runs go without registry logins")
            return None
        if not entries:
            return None
        folder = os.path.join(private_dir, "docker")
        os.mkdir(folder, 0o700)
        os.chmod(folder, 0o700)
        file = os.path.join(folder, "config.json")
        fd = os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, docker_config_json(entries).encode("utf-8"))
        finally:
            os.close(fd)
        os.chmod(file, 0o600)
        # the docker CLI finds its plugins (compose) under DOCKER_CONFIG: keep the server user's plugins findable through a link in the private folder
        plugins = os.path.join(os.environ.get("HOME") or os.path.expanduser("~"), ".docker", "cli-plugins")
        if os.path.isdir(plugins):
            os.symlink(plugins, os.path.join(folder, "cli-plugins"))
        return folder, registry_secrets(entries)

    @staticmethod
    def _registry_server(raw: Any) -> str:
        """The server of a registry named by a path or an argument; 404 ``no such registry`` for text that is not a server."""
        try:
            return normalize_registry_server(raw)
        except DockerError:
            raise DockerError(404, f"no such registry: {str(raw)[:253]}") from None

    @staticmethod
    def _registry_label(raw: Any) -> str:
        """The server a refused or failed change is audited under (a name that is not a server is ``(invalid)``)."""
        try:
            return normalize_registry_server(raw)
        except DockerError:
            return "(invalid)"

    @staticmethod
    async def _engine_login(h: HostContext, server: str, username: str, password: str) -> str:
        """Checks a login with the engine's ``POST /auth``: its status text, or 400 ``login to <server> failed: <engine message>``
        (an unreachable engine keeps its 502)."""
        try:
            res = await h.client.json("POST", "/auth", body={"username": username, "password": password, "serveraddress": server})
            status = res.get("Status") if isinstance(res, dict) else None
            return scrub(status, password) if isinstance(status, str) and status else "Login Succeeded"
        except DockerError as err:
            if err.message.startswith("cannot reach Docker at ") or err.message.startswith("cannot read the TLS files of "):
                raise
            raise DockerError(400, f"login to {server} failed: {scrub(err.message, password)}") from None

    def registries(self) -> dict[str, Any]:
        """The logins, without their passwords, sorted by server."""
        return {"registries": [to_registry(e) for e in self._registry_store.load()]}

    def registry(self, server: str) -> Optional[dict[str, str]]:
        """One login without its password, or None."""
        entry = self._registry_store.find(self._registry_server(server))
        return to_registry(entry) if entry else None

    async def add_registry(self, host_name: Optional[str], body: Any, caller: Caller = None) -> dict[str, Any]:
        """Adds a login after the engine of the host accepted it; 409 for a server that is already there."""
        event = "docker.registry.add"
        data = body if isinstance(body, dict) else {}
        label = self._registry_label(data.get("server"))
        await self._refusing(caller, host_name, event, "registry", label, f"add the login to registry {label}", {}, self.assert_writable)
        server = normalize_registry_server(data.get("server"))
        username = check_username(data.get("username"))
        password = check_password(data.get("password"))
        h = self.host(host_name)
        details = f"add the login to registry {server}"

        def check_free() -> None:
            entries = self._registry_store.load()
            if any(e.server == server for e in entries):
                raise DockerError(409, f"registry {server} already exists")
            if len(entries) >= MAX_REGISTRIES:
                raise DockerError(409, f"too many registries ({MAX_REGISTRIES} at most)")

        await self._refusing(caller, h.name, event, "registry", server, details, {"server": server, "username": username}, check_free)

        async def run() -> RegistryEntry:
            await self._engine_login(h, server, username, password)
            at = self._iso()
            created = RegistryEntry(server, username, password, as_caller(caller).name or "anonymous", at, at)

            def change(entries: list[RegistryEntry]) -> tuple[Optional[list[RegistryEntry]], RegistryEntry]:
                if any(e.server == server for e in entries):
                    raise DockerError(409, f"registry {server} already exists")
                if len(entries) >= MAX_REGISTRIES:
                    raise DockerError(409, f"too many registries ({MAX_REGISTRIES} at most)")
                return [*entries, created], created

            return self._registry_store.mutate(change)

        entry = await self._audited(caller, h.name, event, "registry", server, details, {"server": server, "username": username}, run)
        return {"registry": to_registry(entry)}

    async def update_registry(self, host_name: Optional[str], raw_server: str, body: Any, caller: Caller = None) -> dict[str, Any]:
        """Changes the username or the password of a login, checked with the engine like an add; 404 for an unknown server."""
        event = "docker.registry.update"
        server = self._registry_server(raw_server)
        details = f"update the login to registry {server}"
        await self._refusing(caller, host_name, event, "registry", server, details, {}, self.assert_writable)
        data = body if isinstance(body, dict) else {}
        if "username" not in data and "password" not in data:
            raise DockerError(400, "username or password is required")
        username = check_username(data["username"]) if "username" in data else None
        password = check_password(data["password"]) if "password" in data else None
        h = self.host(host_name)
        current = self._registry_store.find(server)
        if current is None:
            raise DockerError(404, f"no such registry: {server}")
        next_user = username if username is not None else current.username
        next_password = password if password is not None else current.password

        async def run() -> RegistryEntry:
            await self._engine_login(h, server, next_user, next_password)
            at = self._iso()

            def change(entries: list[RegistryEntry]) -> tuple[Optional[list[RegistryEntry]], RegistryEntry]:
                index = next((i for i, e in enumerate(entries) if e.server == server), -1)
                if index < 0:
                    raise DockerError(404, f"no such registry: {server}")
                updated = RegistryEntry(entries[index].server, next_user, next_password, entries[index].added_by, entries[index].added_at, at)
                return [updated if i == index else e for i, e in enumerate(entries)], updated

            return self._registry_store.mutate(change)

        entry = await self._audited(caller, h.name, event, "registry", server, details, {"server": server, "username": next_user}, run)
        return {"registry": to_registry(entry)}

    async def remove_registry(self, raw_server: str, caller: Caller = None) -> dict[str, Any]:
        """Removes a login (it applies to every host); 404 for an unknown server."""
        event = "docker.registry.remove"
        server = self._registry_server(raw_server)
        details = f"remove the login to registry {server}"
        await self._refusing(caller, None, event, "registry", server, details, {}, self.assert_writable)
        current = self._registry_store.find(server)
        if current is None:
            raise DockerError(404, f"no such registry: {server}")

        async def run() -> None:
            def change(entries: list[RegistryEntry]) -> tuple[Optional[list[RegistryEntry]], None]:
                if not any(e.server == server for e in entries):
                    raise DockerError(404, f"no such registry: {server}")
                return [e for e in entries if e.server != server], None

            self._registry_store.mutate(change)

        await self._audited(caller, LOCAL_HOST, event, "registry", server, details, {"server": server, "username": current.username}, run)
        return {"ok": True}

    async def test_registry(self, host_name: Optional[str], raw_server: str, caller: Caller = None) -> dict[str, Any]:
        """Tries a stored login with the engine of the host: ``ok`` false with the engine's message for a refused login (never a 4xx for that)."""
        server = self._registry_server(raw_server)
        h = self.host(host_name)
        current = self._registry_store.find(server)
        if current is None:
            raise DockerError(404, f"no such registry: {server}")
        prefix = f"login to {server} failed: "

        async def run() -> dict[str, Any]:
            try:
                return {"ok": True, "message": await self._engine_login(h, server, current.username, current.password)}
            except DockerError as err:
                if err.status == 400 and err.message.startswith(prefix):
                    return {"ok": False, "message": err.message[len(prefix):]}
                raise

        return await self._audited(
            caller, h.name, "docker.registry.test", "registry", server, f"test the login to registry {server}", {"server": server, "username": current.username}, run,
            lambda r: {"ok": r["ok"]},
        )

    # -- stacks -----------------------------------------------------------------------------------------------------

    def _compose_roots(self, h: Optional[HostContext] = None) -> list[str]:
        """The absolute ``composeRoots``; with a host only when it is one of ``composeHosts`` (the roots belong to those
        hosts: for any other no root file is used and no ``down`` stack is listed)."""
        if h is not None:
            hosts = self.settings.compose_hosts if isinstance(self.settings.compose_hosts, list) else [LOCAL_HOST]
            if h.name not in hosts:
                return []
        roots = self.settings.compose_roots
        return [r.strip() for r in roots if isinstance(r, str) and r.strip() and os.path.isabs(r.strip())] if isinstance(roots, list) else []

    def register_caches(self, cache: Any) -> None:
        """Shows the folder checks on the Cache tab (contract 35.4): their count and hit rate, clearable on this copy; dropped by :meth:`dispose`."""
        from qodalis_server_abstractions.cache import QdLocalCacheRegistration

        for off in self._unregister_caches:
            off()
        self._unregister_caches = [cache.register_local(QdLocalCacheRegistration(
            "docker.folder-checks", "Stack folder checks",
            lambda: {"entries": len(self._folder_checks), "hits": self._folder_check_hits, "misses": self._folder_check_misses}, self._folder_checks.clear))]

    def _forbidden_folder(self, folder: str) -> bool:
        """Section 14.7: a stack folder that is the server's data folder or the plugin's, lies inside one, or contains one (found by device
        and inode, searching at most 4 levels deep and 2000 entries, so another mount or a link to the same folder is found too) is never
        used: not found, not written, not deployed, not taken down.  One warning in the log.  The answer is kept for 10 s."""
        targets = [x for x in (self._server_data_dir, self._data_dir) if isinstance(x, str) and x]
        if not targets:
            return False
        cached = self._folder_checks.get(folder)
        if cached is not None and time.monotonic() - cached[0] < 10:
            self._folder_check_hits += 1
            return cached[1]
        self._folder_check_misses += 1
        ids: set[tuple[int, int]] = set()
        reals: list[str] = []
        for target in targets:
            try:
                st = os.stat(target)
                ids.add((st.st_dev, st.st_ino))
            except OSError:
                pass
            reals.append(_real_or_text(target))

        def same(path: str) -> bool:
            try:
                st = os.stat(path)
            except OSError:
                return False
            return (st.st_dev, st.st_ino) in ids

        def search() -> bool:
            if same(folder):
                return True
            real = _real_or_text(folder)
            if any(spec_rules.is_under(real, r) for r in reals):
                return True
            seen = 0
            level = [folder]
            depth = 1
            while depth <= 4 and level:
                following: list[str] = []
                for directory in level:
                    try:
                        entries = sorted(os.listdir(directory))
                    except OSError:
                        continue
                    for entry in entries:
                        seen += 1
                        if seen > 2000:
                            return False
                        path = os.path.join(directory, entry)
                        if same(path):
                            return True
                        # links are compared but not followed
                        if depth < 4:
                            try:
                                if stat.S_ISDIR(os.lstat(path).st_mode):
                                    following.append(path)
                            except OSError:
                                pass
                level = following
                depth += 1
            return False

        forbidden = search()
        self._folder_checks[folder] = (time.monotonic(), forbidden)
        if forbidden:
            self._warn_once(f"datafolder:{folder}", f"docker: ignoring the stack folder {folder}: it is, contains or lies inside the server's data folder")
        return forbidden

    def _root_compose_file(self, name: str, roots: list[str]) -> Optional[str]:
        """:func:`cmp.find_root_compose_file` without the folders the server's data may be in."""
        found = cmp.find_root_compose_file(name, roots)
        return found if found and not self._forbidden_folder(os.path.dirname(found)) else None

    def _compose_file_of(self, h: HostContext, name: str, config_files: list[str]) -> Optional[str]:
        """The compose file of a stack: the first of the stack's ``config_files`` label (only on a unix socket host, and it
        must pass the checks of the roots) and ``<root>/<name>/compose.yaml|compose.yml|docker-compose.yml|docker-compose.yaml``."""
        roots = self._compose_roots(h)
        if not roots:
            return None
        label = config_files[0] if config_files else None
        if label and h.client.is_unix_socket and cmp.check_compose_file(label, roots) and not self._forbidden_folder(os.path.dirname(label)):
            return label
        return self._root_compose_file(name, roots)

    def _is_private_path(self, path: str) -> bool:
        """Whether a path lies in one of the plugin's private folders (the compose files of a run: ``<dataDir>/tmp/...``, or ``qd-docker-*``
        under the system temporary folder)."""
        roots: list[str] = []
        if self._data_dir:
            own = os.path.join(self._data_dir, "tmp")
            roots += [own, _real_or_text(own)]
        for base in (tempfile.gettempdir(), _real_or_text(tempfile.gettempdir())):
            roots.append(os.path.join(base, "qd-docker-"))
        normalized = spec_rules.normalize_host_path(path) or path
        # ``<tmp>/qd-docker-<random>/...`` is a folder named by prefix, the others are folders
        return any(normalized.startswith(r) if r.endswith("qd-docker-") else spec_rules.is_under(normalized, r) for r in roots)

    def _shown_config_files(self, roots: list[str], name: str, label_files: list[str]) -> list[str]:
        """The compose files a label names, as they are shown: a file in the plugin's private folder is replaced by the stack's
        managed file (rule 2 of section 12) or left out, and a name shows once."""
        shown: list[str] = []
        managed: Optional[str] = None
        for file in label_files:
            path = file
            if self._is_private_path(file):
                if managed is None:
                    managed = self._root_compose_file(name, roots) or ""
                path = managed
            if path and path not in shown:
                shown.append(path)
        return shown

    @staticmethod
    def _label_files(containers: list[dict[str, Any]]) -> list[str]:
        first = next((c for c in containers if c["labels"].get(COMPOSE_CONFIG_FILES)), None)
        return [x.strip() for x in ((first["labels"][COMPOSE_CONFIG_FILES] if first else "") or "").split(",") if x.strip()]

    def _stack_of(self, h: HostContext, name: str, containers: list[dict[str, Any]], compose_file: Optional[str] = None) -> dict[str, Any]:
        running = len([c for c in containers if c["state"] == "running"])
        first = next((c for c in containers if c["labels"].get(COMPOSE_WORKING_DIR) or c["labels"].get(COMPOSE_CONFIG_FILES)), None)
        files = (first["labels"].get(COMPOSE_CONFIG_FILES) if first else None) or ""
        return {
            "name": name,
            "state": "stopped" if running == 0 else ("running" if running == len(containers) else "partial"),
            "containers": len(containers),
            "running": running,
            "services": sorted({c["service"] for c in containers if c["service"]}),
            "workingDir": (first["labels"].get(COMPOSE_WORKING_DIR) if first else None) or "",
            "configFiles": self._shown_config_files(self._compose_roots(h), name, [s.strip() for s in files.split(",") if s.strip()]),
            "composeFile": compose_file,
            "editable": False,
        }

    @staticmethod
    def _down_stack(name: str, file: str) -> dict[str, Any]:
        return {"name": name, "state": "down", "containers": 0, "running": 0, "services": [], "workingDir": os.path.dirname(file), "configFiles": [file], "composeFile": file, "editable": False}

    async def _compose_unavailable(self, h: HostContext) -> Optional[str]:
        """The ``GET /compose`` error of a host (why no stack can be edited there), or None when compose is available."""
        try:
            status = await self._compose_status(h.name)
            return None if status["available"] else (status.get("error") or COMPOSE_NOT_FOUND)
        except Exception as err:  # noqa: BLE001 - the reason is shown, never raised
            return _message(err)

    def _editability(self, name: str, raw: list[dict[str, Any]], found: Optional[str], label_file: Optional[str], unavailable: Optional[str]) -> dict[str, Any]:
        """Section 14.3: whether a stack may be edited and deployed, and why not (in this order: compose is not available, the
        compose file is not one the plugin may use, a protected container, a hidden one).  ``raw`` are the engine's containers
        of the project, hidden ones included."""
        if unavailable:
            return {"editable": False, "reason": unavailable}
        if not found:
            return {"editable": False, "reason": f"the compose file of stack {name} is outside the compose folders (composeRoots): {label_file}" if label_file else f"stack {name} has no compose file under composeRoots"}
        if any(self._map(c)["protected"] for c in raw):
            return {"editable": False, "reason": f"stack {name} has a protected container"}
        if any(self.is_hidden(container_name(c), c.get("Labels") or {}) for c in raw):
            return {"editable": False, "reason": f"stack {name} has containers this plugin may not change"}
        return {"editable": True}

    def _stack_with_containers(self, h: HostContext, name: str, items: list[dict[str, Any]], raw: list[dict[str, Any]], unavailable: Optional[str]) -> tuple[dict[str, Any], Optional[str]]:
        """A stack that has visible containers, with its compose file by the rule of section 12 and its editability."""
        stack = self._stack_of(h, name, items, None)
        found = self._compose_file_of(h, name, stack["configFiles"])
        stack["composeFile"] = found
        stack.update(self._editability(name, raw, found, stack["configFiles"][0] if stack["configFiles"] else None, unavailable))
        return stack, found

    def _down_stack_of(self, name: str, file: str, unavailable: Optional[str]) -> dict[str, Any]:
        """A stack of a root's folder that has no containers at all."""
        return {**self._down_stack(name, file), **self._editability(name, [], file, None, unavailable)}

    @staticmethod
    def _by_project(everything: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        """The compose project of each engine container, hidden ones included."""
        groups: dict[str, list[dict[str, Any]]] = {}
        for c in everything:
            project = (c.get("Labels") or {}).get(COMPOSE_PROJECT)
            if project:
                groups.setdefault(project, []).append(c)
        return groups

    def _down_stack_file(self, name: str, roots: list[str], everything: list[dict[str, Any]]) -> Optional[str]:
        """The compose file of the down stack that a root's folder ``name`` stands for, or None: a project of that name has containers
        (hidden ones too), no root has a compose file there, or the file is already the compose file of a project with containers under
        another name (``name:`` in the file or ``-p``), so the folder is not a second, down stack."""
        if any((c.get("Labels") or {}).get(COMPOSE_PROJECT) == name for c in everything):
            return None
        found = self._root_compose_file(name, roots)
        if not found:
            return None
        real = _real_or_text(found)
        for c in everything:
            labels = c.get("Labels") or {}
            project = labels.get(COMPOSE_PROJECT)
            if not project or project == name:
                continue
            files = [f.strip() for f in str(labels.get(COMPOSE_CONFIG_FILES) or "").split(",") if f.strip()]
            if any(f == found or _real_or_text(f) == real for f in files):
                return None
        return found

    async def stacks(self, host_name: Optional[str] = None) -> dict[str, Any]:
        h = self.host(host_name)
        everything = await self._all_raw_containers(h)
        unavailable = await self._compose_unavailable(h)
        containers = [self._map(c) for c in self._visible(everything)]
        groups: dict[str, list[dict[str, Any]]] = {}
        for c in containers:
            if c["stack"]:
                groups.setdefault(c["stack"], []).append(c)
        projects = self._by_project(everything)
        stacks = [self._stack_with_containers(h, name, items, projects.get(name, []), unavailable)[0] for name, items in groups.items()]
        # a folder of a root with a compose file is a stack even without containers; a project whose containers are all hidden is not, nor is a folder whose file runs as a project of another name
        roots = self._compose_roots(h)
        for name, _file in cmp.discover_compose_stacks(roots):
            file = self._down_stack_file(name, roots, everything)
            if file:
                stacks.append(self._down_stack_of(name, file, unavailable))
        return {"host": h.name, "stacks": _sorted(stacks, lambda s: s["name"])}

    async def _stack_containers(self, h: HostContext, name: str) -> list[dict[str, Any]]:
        containers = [c for c in (self._map(r) for r in await self._raw_containers(h)) if c["stack"] == name]
        if not containers:
            raise DockerError(404, f"no such stack: {name}")
        return _sorted(containers, lambda c: c["name"])

    async def stack(self, host_name: Optional[str], name: str) -> dict[str, Any]:
        h = self.host(host_name)
        everything = await self._all_raw_containers(h)
        unavailable = await self._compose_unavailable(h)
        containers = _sorted([c for c in (self._map(r) for r in self._visible(everything)) if c["stack"] == name], lambda c: c["name"])
        roots = self._compose_roots(h)
        if containers:
            stack, _found = self._stack_with_containers(h, name, containers, self._by_project(everything).get(name, []), unavailable)
        else:
            # no containers at all: a down stack (a project whose containers are all hidden does not exist)
            file = self._down_stack_file(name, roots, everything)
            if not file:
                raise DockerError(404, f"no such stack: {name}")
            stack = self._down_stack_of(name, file, unavailable)
        content = cmp.read_compose_file(stack["composeFile"], roots) if stack["composeFile"] else None
        compose_file = {"path": stack["composeFile"], "content": content} if stack["composeFile"] and content is not None else None
        return {"host": h.name, "stack": stack, "containers": containers, "composeFile": compose_file}

    async def stack_logs(self, host_name: Optional[str], name: str, *, tail: Optional[int] = None, since: Optional[str] = None) -> dict[str, Any]:
        """The merged logs of a stack's containers (each one's tail), oldest first: ``GET /stacks/:name/logs``."""
        h = self.host(host_name)
        tail = 100 if tail is None else tail
        if not isinstance(tail, int) or isinstance(tail, bool) or tail < 1 or tail > 2000:
            raise DockerError(400, "tail must be a whole number from 1 to 2000")
        everything = await self._all_raw_containers(h)
        containers = _sorted([c for c in (self._map(r) for r in self._visible(everything)) if c["stack"] == name], lambda c: c["name"])
        if not containers:
            # a stack of a root's folder has no containers and no logs; any other name does not exist
            known = self._down_stack_file(name, self._compose_roots(h), everything) is not None
            if not known:
                raise DockerError(404, f"no such stack: {name}")
            return {"host": h.name, "lines": []}
        per_container = await asyncio.gather(*(self.logs(h.name, c["id"], tail=tail, since=since, timestamps=True) for c in containers))

        # the engine's times have nine fractional digits; padded, the text compares like the time
        def key(value: Optional[str]) -> str:
            return re.sub(r"(\.\d*)?Z\Z", lambda m: "." + (m.group(1) or "")[1:].ljust(9, "0") + "Z", value) if value else ""

        merged = [(key(line.get("time")), ci, li, containers[ci], line) for ci, res in enumerate(per_container) for li, line in enumerate(res["lines"])]
        merged.sort(key=lambda m: (m[0], m[1], m[2]))
        return {
            "host": h.name,
            "lines": [
                {"container": container["name"], "service": container["service"], "stream": line["stream"], **({"time": line["time"]} if line.get("time") else {}), "text": line["text"]}
                for _key, _ci, _li, container, line in merged
            ],
        }

    # -- compose (the docker compose CLI of the server's machine) ---------------------------------------------------

    def _compose_words(self) -> list[str]:
        words = split_shell_words((self.settings.compose_command or "").strip() or "docker compose")
        return words or ["docker", "compose"]

    def _compose_env(self) -> dict[str, str]:
        return cmp.compose_environment(self.settings.compose_env if isinstance(self.settings.compose_env, list) else [])

    def _gate(self) -> "asyncio.Semaphore":
        if self._compose_gate is None:
            self._compose_gate = asyncio.Semaphore(MAX_COMPOSE_PROCESSES)
        return self._compose_gate

    async def _run_compose(self, argv: list[str], cwd: str, env: dict[str, str], timeout: float, on_lines: Optional[Callable[[list[str]], None]] = None, gated: bool = True, secrets: Optional[list[str]] = None) -> cmp.ComposeRunResult:
        """Runs the CLI (at most 5 compose processes at once besides the operations: more wait)."""
        if not gated:
            return await cmp.run_compose(argv, cwd, env, timeout, on_lines, self._compose_processes, secrets)
        async with self._gate():
            return await cmp.run_compose(argv, cwd, env, timeout, on_lines, self._compose_processes, secrets)

    @staticmethod
    def _scrub(h: HostContext, text: str) -> str:
        """Compose text shown or logged never names the host's TLS files (the docker CLI can print them)."""
        c = h.client.connection
        for key in ("tlsCa", "tlsCert", "tlsKey"):
            if c.get(key):
                text = text.replace(c[key], "<tls file>")
        return text

    def _assert_compose_host(self, name: str) -> None:
        """409 for a host compose may not change (``composeHosts``, default only ``local``)."""
        hosts = self.settings.compose_hosts if isinstance(self.settings.compose_hosts, list) else [LOCAL_HOST]
        if name not in hosts:
            raise DockerError(409, f"compose is not enabled for host {name}")

    async def compose(self, host_name: Optional[str] = None) -> dict[str, Any]:
        """Whether the compose CLI answers (``version --short``, 5 s, cached for 60 s, one check at a time) and the roots it
        works under, plus the folders containers may bind-mount and whether privileged settings are allowed (always, also when
        compose itself is not available)."""
        status = await self._compose_status(host_name)
        return {**status, "bindMounts": self.bind_mounts(), "allowPrivileged": self.settings.allow_privileged is True}

    def bind_mounts(self) -> list[str]:
        """The folders created and edited containers may bind-mount (absolute paths, normalized)."""
        roots = self.settings.bind_mounts if isinstance(self.settings.bind_mounts, list) else []
        normalized = [spec_rules.normalize_host_path(p.strip()) for p in roots if isinstance(p, str)]
        everything = [p for p in normalized if p is not None]
        # an entry that covers the server's data folder would let a container read and rewrite the server's own files: ignored
        data = spec_rules.normalize_host_path(self._server_data_dir) if self._server_data_dir else None
        real = _real_or_text(self._server_data_dir) if self._server_data_dir else None
        kept: list[str] = []
        for root in everything:
            covers = (data is not None and spec_rules.is_under(data, root)) or (real is not None and spec_rules.is_under(real, root))
            if covers and root not in self._ignored_bind_mounts:
                self._ignored_bind_mounts.add(root)
                self._log.warning("docker: the bindMounts entry %s covers the server's data folder and is ignored", root)
            if not covers:
                kept.append(root)
        return kept

    def _make_private_dir(self) -> str:
        """A new private folder (0700) for the compose files of one check or ``up``: ``<dataDir>/tmp/c-<random>``, never the system
        temporary folder."""
        # without a data folder (library use) a fresh 0700 folder straight under the system temporary folder, which only this user can open
        if not self._data_dir:
            return tempfile.mkdtemp(prefix="qd-docker-")
        root = os.path.join(self._data_dir, "tmp")
        os.makedirs(root, mode=0o700, exist_ok=True)
        os.chmod(root, 0o700)
        if hasattr(os, "getuid") and os.stat(root).st_uid != os.getuid():
            raise DockerError(500, f"the private folder {root} is not owned by the server's user")
        return tempfile.mkdtemp(prefix="c-", dir=root)

    async def _compose_status(self, host_name: Optional[str] = None) -> dict[str, Any]:
        roots = self._compose_roots()
        if not roots:
            return {"available": False, "roots": roots, "error": COMPOSE_NO_ROOTS}
        h = self.host(host_name)
        hosts = self.settings.compose_hosts if isinstance(self.settings.compose_hosts, list) else [LOCAL_HOST]
        if h.name not in hosts:
            return {"available": False, "roots": roots, "error": f"compose is not enabled for host {h.name}"}
        key = json.dumps([self._compose_words(), h.name])
        # About this machine's binary: the cache of this process (``cache.local``, the namespace ``docker``), one check at a time, for 60 seconds (contract 35.5)
        kept = getattr(self.cache, "local", None) if self.cache is not None else None
        if kept is not None:
            digest = base64.urlsafe_b64encode(hashlib.sha256(key.encode("utf-8")).digest()).decode("ascii").rstrip("=")[:32]
            checked = await kept.get_or_create(f"compose-check:{digest}", lambda: self._compose_check(h), QdCacheOptions(ttl=COMPOSE_CHECK_CACHE_SECONDS))
            if checked.get("error"):
                return {"available": False, "roots": roots, "error": checked["error"]}
            return {"available": True, "version": checked.get("version", ""), "roots": roots}
        cached = self._compose_checks.get(key)
        if cached is None or time.monotonic() - cached["at"] > COMPOSE_CHECK_CACHE_SECONDS:
            pending = self._compose_checking.get(key)
            if pending is None:
                async def check() -> None:
                    try:
                        entry = await self._compose_check(h)
                        entry["at"] = time.monotonic()
                        self._compose_checks[key] = entry
                    finally:
                        self._compose_checking.pop(key, None)

                pending = asyncio.ensure_future(check())
                self._compose_checking[key] = pending
            await asyncio.shield(pending)
        entry = self._compose_checks[key]
        if entry.get("error"):
            return {"available": False, "roots": roots, "error": entry["error"]}
        return {"available": True, "version": entry.get("version", ""), "roots": roots}

    async def _compose_check(self, h: Any) -> dict[str, Any]:
        """One ``compose version --short`` on a host: ``{version}`` or ``{error}``."""
        argv, env = self._compose_invocation(h, ["version", "--short"])
        res = await self._run_compose(argv, os.getcwd(), env, 5)
        entry: dict[str, Any] = {}
        if res.spawn_error is not None or res.timed_out or res.exit_code != 0:
            entry["error"] = COMPOSE_NOT_FOUND if res.spawn_error is not None or res.timed_out else (self._scrub(h, res.lines[-1]) if res.lines else COMPOSE_NOT_FOUND)
        else:
            entry["version"] = res.lines[-1] if res.lines else ""
        return entry

    async def _assert_compose(self, host_name: Optional[str]) -> None:
        info = await self.compose(host_name)
        if not info["available"]:
            raise DockerError(409, info.get("error") or COMPOSE_NOT_FOUND)

    def _compose_invocation(self, h: HostContext, args: list[str], extra_env: Optional[dict[str, str]] = None) -> tuple[list[str], dict[str, str]]:
        """The CLI's words and the host's connection as docker's global flags (always, the default socket included, so the
        server's own docker context or ``DOCKER_HOST`` can never pick another engine), in a minimal environment."""
        words = self._compose_words()
        c = h.client.connection
        env = {**self._compose_env(), **(extra_env or {})}
        if cmp.is_legacy_compose(words):
            # docker-compose has no global connection flags: DOCKER_HOST cannot carry separate TLS files
            if c["tls"]:
                raise DockerError(400, 'compose on a TLS host needs "docker compose"')
            env["DOCKER_HOST"] = c["tcp"] if c["tcp"] else f"unix://{c['unixPath']}"
            return [*words, *args], env
        flags = ["--host", c["tcp"] if c["tcp"] else f"unix://{c['unixPath']}"]
        if c["tls"]:
            flags.append("--tlsverify" if c["tlsVerify"] else "--tls")
            if c["tlsCa"]:
                flags += ["--tlscacert", c["tlsCa"]]
            if c["tlsCert"]:
                flags += ["--tlscert", c["tlsCert"]]
            if c["tlsKey"]:
                flags += ["--tlskey", c["tlsKey"]]
        # the global flags come right after the program (``docker --host x compose ...``)
        return [words[0], *flags, *words[1:], *args], env

    @staticmethod
    def _assert_stack_name(name: Any) -> None:
        if not isinstance(name, str) or not cmp.STACK_NAME.match(name):
            raise DockerError(400, "invalid stack name")

    async def _stack_containers_unfiltered(self, h: HostContext, name: str) -> list[dict[str, Any]]:
        """The containers of a stack as the engine lists them, hidden ones included (they decide what may be changed)."""
        return [c for c in await self._all_raw_containers(h) if (c.get("Labels") or {}).get(COMPOSE_PROJECT) == name]

    def _assert_stack_changeable(self, name: str, raw: list[dict[str, Any]], host: Optional[str] = None) -> None:
        """409 when a container of the stack is protected or hidden: compose would change it."""
        protected = next((m for m in (self._map(c) for c in raw) if m["protected"]), None)
        if protected:
            raise DockerError(409, f"container {protected['name']} is protected")
        if any(self.is_hidden(container_name(c), c.get("Labels") or {}) for c in raw):
            raise DockerError(409, f"stack {name} has containers this plugin may not change")
        busy = None if host is None else next((c for c in raw if self._is_locked(host, {"id": str(c.get("Id")), "name": container_name(c)})), None)
        if busy is not None:
            raise DockerError(409, f"container {container_name(busy)} is being updated")

    def _reserve(self, host_name: Optional[str], name: str) -> str:
        """Reserves ``<host>/<stack>`` for one change (up, down, write, delete) with no wait between the check and the
        reservation: a second change meanwhile is 409.  The caller releases it (``_busy_stacks.discard``)."""
        key = f"{(host_name or '').strip() or LOCAL_HOST}/{name}"
        if key in self._busy_stacks:
            raise DockerError(409, f"stack {name} is already being updated")
        self._busy_stacks.add(key)
        return key

    @staticmethod
    def _seconds(value: float) -> str:
        return str(int(value)) if float(value).is_integer() else str(value)

    async def up_stack(self, host_name: Optional[str], name: str, body: Optional[dict[str, Any]] = None, caller: Caller = None) -> dict[str, Any]:
        """Runs compose ``up`` of a stack in the background (kind ``stack-up``); 202 with the operation.  The stack stays
        reserved until the operation ends."""
        key = self._reserve(host_name, name) if isinstance(name, str) else ""
        try:
            return await self._up_stack(host_name, name, body, caller, key)
        except BaseException:
            self._busy_stacks.discard(key)
            raise

    async def _up_stack(self, host_name: Optional[str], name: str, body: Optional[dict[str, Any]], caller: Caller, key: str) -> dict[str, Any]:
        """Runs compose ``up`` of a stack in the background (kind ``stack-up``); 202 with the operation."""
        body = body or {}
        event = "docker.stack.up"
        await self._refusing(caller, host_name, event, "stack", name, f"deploy stack {name}", {"stack": name}, self.assert_writable)
        self._assert_stack_name(name)
        if body.get("pull") is not None and not isinstance(body.get("pull"), bool):
            raise DockerError(400, "pull must be true or false")
        if body.get("file") is not None and not isinstance(body.get("file"), str):
            raise DockerError(400, "file must be a path")
        h = self.host(host_name)
        self._assert_compose_host(h.name)
        await self._assert_compose(h.name)
        self._compose_invocation(h, [])  # a host the CLI cannot reach (docker-compose on a TLS host) is 400 before anything runs
        raw = await self._stack_containers_unfiltered(h, name)
        await self._refusing(caller, h.name, event, "stack", name, f"deploy stack {name}", {"stack": name}, lambda: self._assert_stack_changeable(name, raw, h.name))
        mapped = [self._map(c) for c in raw if not self.is_hidden(container_name(c), c.get("Labels") or {})]
        file = self._compose_file_of(h, name, self._label_files(mapped))
        if not file and body.get("file") is not None:
            # ``file`` is only for a stack that has no file by the rule, and it must pass the same checks
            if not cmp.check_compose_file(body["file"], self._compose_roots(h)) or self._forbidden_folder(os.path.dirname(body["file"])):
                raise DockerError(400, "file must be a compose file under composeRoots")
            file = body["file"]
        if not file:
            raise DockerError(400, f"stack {name} has no compose file under composeRoots")
        real = cmp.check_compose_file(file, self._compose_roots(h))
        if real is None:
            raise DockerError(400, f"stack {name} has no compose file under composeRoots")
        checked = ""
        try:
            checked = await self._check_compose_rules(h, name, real, os.path.dirname(real))
        except DockerError as err:
            def rethrow() -> None:
                raise err

            await self._refusing(caller, h.name, event, "stack", name, f"deploy stack {name}", {"stack": name}, rethrow)
            raise
        limit = self._compose_timeout if self._compose_timeout is not None else float(min(3600, max(10, float(self.settings.compose_timeout_seconds or 900))))
        pull = body.get("pull") is True
        # ``up`` runs exactly the configuration that was checked: from a private temporary file outside the stack folder, with the stack
        # folder as project directory and no .env (a container could rewrite the compose file, .env or included files meanwhile)
        private_dir = self._make_private_dir()

        def clean_private() -> None:
            shutil.rmtree(private_dir, ignore_errors=True)

        try:
            private_file = os.path.join(private_dir, "compose.json")
            fd = os.open(private_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.write(fd, checked.encode("utf-8"))
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
            # the registry logins go to compose as a docker config folder inside the private folder (removed with it): the pulls and builds of ``up`` use them
            docker_config = self._write_docker_config(private_dir)
            secret_texts = docker_config[1] if docker_config else []
            argv, env = self._compose_invocation(h, [
                f"--project-name={name}", f"--file={private_file}", f"--project-directory={os.path.dirname(real)}", "--env-file=/dev/null",
                "up", "-d", "--remove-orphans", *(["--pull", "always"] if pull else []),
            ], {"DOCKER_CONFIG": docker_config[0]} if docker_config else None)
        except BaseException:
            clean_private()
            raise

        def run(update: Callable[[dict[str, Any]], None]) -> Awaitable[Optional[str]]:
            async def go() -> Optional[str]:
                def on_lines(lines: list[str]) -> None:
                    shown = [self._scrub(h, x) for x in lines]
                    update({"log": shown, **({"message": shown[-1]} if shown else {})})

                res = await self._run_compose(argv, os.path.dirname(real), env, limit, on_lines, gated=False, secrets=secret_texts)
                shown = [self._scrub(h, x) for x in res.lines]
                update({"log": shown})
                self._compose_outcome(res, f"compose did not finish in {self._seconds(limit)} s")
                return shown[-1] if shown else None

            async def released() -> Optional[str]:
                try:
                    return await self._audited(caller, h.name, event, "stack", name, f"deploy stack {name}", {"stack": name, "file": file, "pull": pull}, go)
                finally:
                    self._busy_stacks.discard(key)
                    clean_private()

            return released()

        try:
            return await self._start_operation("stack-up", f"Deploy stack {name}", h.name, caller, run, key)
        except BaseException:
            clean_private()
            raise

    async def _compose_config(
        self, h: HostContext, name: str, file: str, folder: str, globals_: Optional[list[str]] = None, flags: Optional[list[str]] = None,
    ) -> tuple[str, Any]:
        """Runs ``config --format json`` (and the ``extra`` flags) for a compose file and parses it; the refusals are the CLI's first line
        (400) or a missing CLI (409)."""
        argv, env = self._compose_invocation(h, [f"--project-name={name}", f"--file={file}", *(globals_ or []), "config", "--format", "json", *(flags or [])])
        res = await self._run_compose(argv, folder, env, COMPOSE_CONFIG_SECONDS)
        if res.spawn_error is not None:
            raise DockerError(409, COMPOSE_NOT_FOUND)
        if res.timed_out:
            raise DockerError(504, f"compose config did not finish in {COMPOSE_CONFIG_SECONDS} s")
        if res.exit_code != 0:
            raise DockerError(400, rules.first_line(self._scrub(h, res.text.strip()) or f"compose exited with code {res.exit_code}"))
        try:
            return res.stdout, json.loads(res.stdout)
        except ValueError:
            raise DockerError(400, "compose config did not answer JSON") from None

    async def _check_compose_rules(self, h: HostContext, name: str, file: str, folder: str) -> str:
        """Checks a compose file before it is written or deployed, and returns the configuration ``up`` runs.  One resolution, checked
        and run: ``config --no-env-resolution`` once, the paths in it checked (``env_file``, ``label_file``, ``build.dockerfile``), what
        ``up`` would read again inlined (each ``label_file`` merged into ``labels``, the Dockerfile into ``build.dockerfile_inline``), that
        written to a private file and resolved again (``--project-directory``, ``--env-file=/dev/null``: it reads only the env files that
        were checked), and every key check run on that output (allow-lists, ``allowPrivileged``, ``container:`` modes, bind sources,
        volumes, names, ``volumes_from``, ``build``, logging, annotations, external networks).  Raises the refusal."""
        status = await self._compose_status(h.name)
        if rules.compose_too_old(status.get("version")):
            raise DockerError(409, f"compose {re.sub(r'^v', '', str(status.get('version')), flags=re.IGNORECASE)} is too old (2.24 or newer)")
        own_folder = None if self._forbidden_folder(folder) else self._stack_own_folder(name, folder)
        _raw_text, raw = await self._compose_config(h, name, file, folder, flags=["--no-env-resolution"])
        self._check_raw_paths(raw, own_folder, folder)
        private_dir = self._make_private_dir()
        try:
            inlined = self._inline_files(raw, own_folder, folder, private_dir)
            resolvable = os.path.join(private_dir, "stack.json")
            fd = os.open(resolvable, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.write(fd, json.dumps(inlined, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
            finally:
                os.close(fd)
            text, config = await self._compose_config(h, name, resolvable, folder, globals_=[f"--project-directory={folder}", "--env-file=/dev/null"])
        finally:
            shutil.rmtree(private_dir, ignore_errors=True)
        config = config if isinstance(config, dict) else {}
        allow_privileged = self.settings.allow_privileged is True
        bind_mounts = self.bind_mounts()
        local_disk = h.name == LOCAL_HOST
        bind_folder = own_folder if local_disk else None

        all_ = await self._all_raw_containers(h)
        visible = self._visible(all_)
        volume_names: dict[str, Any] = config["volumes"] if isinstance(config.get("volumes"), dict) else {}
        network_names: dict[str, Any] = config["networks"] if isinstance(config.get("networks"), dict) else {}
        engine_networks: list[Optional[list[dict[str, Any]]]] = [None]

        async def host_network_ids() -> set[str]:
            if engine_networks[0] is None:
                engine_networks[0] = (await h.client.json("GET", "/networks")) or []
            ids: set[str] = set()
            for n in engine_networks[0] or []:
                if n.get("Driver") == "host" or n.get("Name") == "host":
                    ids.add(js_str(n.get("Name")))
                    ids.add(js_str(n.get("Id")))
            return ids

        services = config.get("services") if isinstance(config.get("services"), dict) else {}
        rules.check_top_level_keys(config, allow_privileged)
        binds: list[dict[str, Any]] = []
        for service, d in services.items():
            d = d if isinstance(d, dict) else {}
            at = f"service {service}: "

            def refuse(field: str) -> None:
                raise DockerError(400, f"{at}{field} needs the allowPrivileged setting")

            rules.check_service_keys(service, d, allow_privileged)
            rules.check_build_keys(service, d.get("build"))
            if not allow_privileged:
                for field in ("network_mode", "pid", "ipc"):
                    if d.get(field) == "host":
                        refuse(field)
                used_raw = d.get("networks")
                used = list(used_raw) if isinstance(used_raw, list) else list(used_raw.keys()) if isinstance(used_raw, dict) else []
                if used:
                    host_ids = await host_network_ids()
                    for key in used:
                        entry = network_names.get(key)
                        given = entry.get("name") if isinstance(entry, dict) else None
                        actual = js_str(given if given is not None else ("host" if key == "host" else f"{name}_{key}"))
                        if actual == "host" or actual in host_ids:
                            refuse("network_mode")
            for field in ("network_mode", "pid", "ipc"):
                ref = spec_rules.container_mode_ref(d.get(field) if isinstance(d.get(field), str) else None)
                if ref is not None:
                    await self._check_container_mode(h, field, ref, at)
            for m in d.get("volumes") if isinstance(d.get("volumes"), list) else []:
                if not isinstance(m, dict):
                    continue
                if m.get("type") == "bind":
                    source = js_str(m.get("source")) if m.get("source") is not None else ""
                    if local_disk:
                        verdict = spec_rules.compose_source_verdict(source, bind_mounts, bind_folder)
                    else:
                        verdict = "ok" if spec_rules.bind_allowed(source, bind_mounts) else "outside"
                    if verdict == "folder":
                        raise DockerError(400, f"{at}bind mount {source} would expose the stack folder")
                    if verdict != "ok":
                        raise DockerError(400, f"{at}bind mount {source} is outside the allowed folders")
                    binds.append({"service": service, "source": source, "readOnly": m.get("read_only") is True})
                elif m.get("type") == "volume" and _js_truthy(m.get("source")):
                    entry = volume_names.get(m["source"])
                    given = entry.get("name") if isinstance(entry, dict) else None
                    actual = js_str(given if given is not None else f"{name}_{m['source']}")
                    self._check_volume_use(all_, actual, m.get("read_only") is True)
            self._check_compose_build(at, d.get("build"), own_folder)
            wanted = d["scale"] if d.get("scale") is not None else ((d.get("deploy") or {}).get("replicas") if isinstance(d.get("deploy"), dict) else None)
            n = _js_number(1 if wanted is None else wanted)
            replicas = min(100, max(1, (math.floor(n) if math.isfinite(n) else 0) or 1))
            labels = d["labels"] if isinstance(d.get("labels"), dict) else {}
            names = [d["container_name"]] if isinstance(d.get("container_name"), str) and d["container_name"] else [f"{name}-{service}-{i + 1}" for i in range(replicas)]
            for cname in names:
                if self.is_hidden(cname, labels) or self.is_protected(cname, labels):
                    raise DockerError(409, f"{at}container {cname} would be hidden or protected")
            for entry in d.get("volumes_from") if isinstance(d.get("volumes_from"), list) else []:
                ref = spec_rules.container_mode_ref(entry if isinstance(entry, str) else None)
                if ref is None:
                    continue
                shown = ref.split(":")[0]
                target = self._map(self._resolve_in(visible, shown))
                self._assert_not_protected(target)
                if allow_privileged:
                    continue
                inspect = (await h.client.json("GET", f"/containers/{target['id']}/json")) or {}
                allowed_roots = [*bind_mounts, *([bind_folder] if bind_folder else [])]
                if spec_rules.has_gated_powers(inspect) or spec_rules.has_bind_outside(inspect, allowed_roots):
                    raise DockerError(400, f"{at}volumes_from {shown} needs the allowPrivileged setting")
        # no bind of the stack lies inside the source of another read-write bind of it (a container could swap that folder)
        def real_of(source: str) -> str:
            return _real_or_text(source) if local_disk else source

        for inner in binds:
            outer = next((o for o in binds if not o["readOnly"] and real_of(o["source"]) != real_of(inner["source"]) and spec_rules.is_under(real_of(inner["source"]), real_of(o["source"]))), None)
            if outer is not None:
                raise DockerError(400, f"service {inner['service']}: bind mount {inner['source']} lies inside the read-write bind {outer['source']}")
        # files read at up time (build contexts, secret and config files) must not lie inside a read-write bind of the stack either
        def inside_bind(path: str) -> Optional[str]:
            here = _real_or_text(path) if local_disk else path
            for o in binds:
                if o["readOnly"]:
                    continue
                outer_path = _real_or_text(o["source"]) if local_disk else o["source"]
                if outer_path != here and spec_rules.is_under(here, outer_path):
                    return o["source"]
            return None

        for service, d in services.items():
            build = d.get("build") if isinstance(d, dict) else None
            if not isinstance(build, dict):
                continue
            extra = build.get("additional_contexts")
            if isinstance(extra, list):
                extras: list[Any] = ["=".join(js_str(x).split("=")[1:]) for x in extra]
            elif isinstance(extra, dict):
                extras = list(extra.values())
            else:
                extras = []
            for path in [build.get("context"), *extras]:
                if not isinstance(path, str) or not path.startswith("/"):
                    continue
                outer = inside_bind(path)
                if outer is not None:
                    raise DockerError(400, f"service {service}: build context {path} lies inside the read-write bind {outer}")
        for kind, entries in (("secret", config.get("secrets")), ("config", config.get("configs"))):
            for entry, d in (entries if isinstance(entries, dict) else {}).items():
                path = d.get("file") if isinstance(d, dict) and isinstance(d.get("file"), str) else None
                outer = inside_bind(path) if path else None
                if path and outer is not None:
                    raise DockerError(400, f"{kind} {entry}: file {path} lies inside the read-write bind {outer}")
        # an external network of another driver than bridge or overlay (macvlan, ipvlan, plugins) reaches the physical network
        if not allow_privileged:
            for key, d in network_names.items():
                if not isinstance(d, dict) or d.get("external") is not True:
                    continue
                external = js_str(d["name"] if d.get("name") is not None else key)
                driver = await self._network_driver(h, external)
                if driver is not None:
                    self._refuse_network_driver(external, driver)
        rules.check_volume_entries(config.get("volumes"), allow_privileged)
        rules.check_network_entries(config.get("networks"), allow_privileged)
        # secrets and configs with a file are bind mounts of the server's disk
        for kind, entries in (("secret", config.get("secrets")), ("config", config.get("configs"))):
            for entry, d in (entries if isinstance(entries, dict) else {}).items():
                secret_file = d.get("file") if isinstance(d, dict) else None
                if not isinstance(secret_file, str):
                    continue
                ok = spec_rules.compose_source_allowed(secret_file, bind_mounts, bind_folder) if local_disk else spec_rules.bind_allowed(secret_file, bind_mounts)
                if not ok:
                    raise DockerError(400, f"{kind} {entry}: file {secret_file} is outside the allowed folders")
        return text

    def _check_raw_paths(self, raw: Any, own_folder: Optional[str], folder: str) -> None:
        """The files ``up`` would read on the server (``env_file``, ``label_file``, ``build.dockerfile``): each must resolve under the
        stack's own folder."""
        services = raw.get("services") if isinstance(raw, dict) and isinstance(raw.get("services"), dict) else {}
        for service, d in services.items():
            def check(key: str, path: Any, optional: bool = False, service: str = service) -> None:
                if not isinstance(path, str) or not path:
                    return
                try:
                    real: Optional[str] = os.path.realpath(path, strict=True)
                except OSError:
                    real = None
                    if optional:
                        return
                if real is None or own_folder is None or not spec_rules.is_under(real, own_folder):
                    raise DockerError(400, f"service {service}: {key} {path} is outside the stack folder")

            for key in ("env_file", "label_file"):
                lst = d.get(key) if isinstance(d, dict) else None
                for entry in lst if isinstance(lst, list) else [] if lst is None else [lst]:
                    if isinstance(entry, str):
                        check(key, entry)
                    elif isinstance(entry, dict):
                        check(key, entry.get("path"), entry.get("required") is False)
            build = d.get("build") if isinstance(d, dict) else None
            # the context first (a Dockerfile outside the stack is then reported as the context)
            self._check_compose_build(f"service {service}: ", build, own_folder)
            dockerfile = _dockerfile_path_of(build, folder)
            if dockerfile is not None:
                check("build.dockerfile", dockerfile)

    def _inline_files(self, raw: Any, own_folder: Optional[str], folder: str, private_dir: str) -> Any:
        """What ``up`` would read again, put into the configuration that is resolved and run: each ``label_file`` merged into ``labels``
        (the explicit labels win) and removed, the Dockerfile (real path, 1 MB at most) into ``build.dockerfile_inline`` with
        ``dockerfile`` removed."""
        config = json.loads(json.dumps(raw if raw is not None else {}))
        services = config.get("services") if isinstance(config, dict) and isinstance(config.get("services"), dict) else {}
        for service, d in services.items():
            if not isinstance(d, dict):
                continue
            # env files are read the same safe way and copied into the private folder: the second config reads nothing from the stack folder
            if d.get("env_file") is not None:
                copies: list[Any] = []
                n = 0
                for entry in d["env_file"] if isinstance(d["env_file"], list) else [d["env_file"]]:
                    path = entry if isinstance(entry, str) else entry.get("path") if isinstance(entry, dict) else None
                    if not isinstance(path, str):
                        continue
                    content = _read_safe(path, "env_file", service, isinstance(entry, dict) and entry.get("required") is False, own_folder)
                    if content is None:
                        continue
                    copy = os.path.join(private_dir, f"env-{re.sub(r'[^A-Za-z0-9_.-]', '_', service)}-{n}")
                    n += 1
                    cfd = os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    try:
                        os.write(cfd, content.encode("utf-8"))
                    finally:
                        os.close(cfd)
                    copies.append({"path": copy} if isinstance(entry, str) else {**entry, "path": copy})
                if copies:
                    d["env_file"] = copies
                else:
                    del d["env_file"]
            lst = d.get("label_file")
            if "label_file" in d:
                labels: dict[str, str] = {}
                for entry in lst if isinstance(lst, list) else [lst]:
                    path = entry if isinstance(entry, str) else entry.get("path") if isinstance(entry, dict) else None
                    if not isinstance(path, str):
                        continue
                    content = _read_safe(path, "label_file", service, isinstance(entry, dict) and entry.get("required") is False, own_folder)
                    for line in [] if content is None else re.split(r"\r?\n", content):
                        m = re.match(r"^\s*([^#=\s][^=]*?)\s*=\s*(.*)$", line)
                        if m:
                            labels[m.group(1)] = _literal(m.group(2))
                explicit = d["labels"] if isinstance(d.get("labels"), dict) else {}
                d["labels"] = {**labels, **explicit}
                del d["label_file"]
            build = d.get("build")
            if isinstance(build, dict):
                if "dockerfile_inline" not in build:
                    path = _dockerfile_path_of(build, folder)
                    if path is not None:
                        inline = _read_safe(path, "build.dockerfile", service, False, own_folder)
                        build["dockerfile_inline"] = _literal("" if inline is None else inline)
                build.pop("dockerfile", None)
        return config

    def _stack_own_folder(self, name: str, folder: str) -> Optional[str]:
        """The real folder of the stack when it is exactly ``<root>/<name>`` (a root's real path), else None."""
        if not os.path.exists(folder):
            return None
        real = os.path.realpath(folder)
        for r in self._compose_roots():
            if os.path.exists(r) and os.path.join(os.path.realpath(r), name) == real:
                return real
        return None

    @staticmethod
    def _check_compose_build(at: str, build: Any, own_folder: Optional[str]) -> None:
        """Compose ``build``: the context and ``additional_contexts`` under the stack's own folder (the allowed keys are ``check_build_keys``)."""
        if build is None:
            return
        d = {"context": build} if isinstance(build, str) else build
        if not isinstance(d, dict):
            d = {}

        def inside(path: Any) -> bool:
            if not isinstance(path, str) or own_folder is None or not os.path.exists(path):
                return False
            return spec_rules.is_under(os.path.realpath(path), own_folder)

        contexts: list[Any] = [d["context"] if d.get("context") is not None else own_folder]
        extra = d.get("additional_contexts")
        if isinstance(extra, list):
            extras: list[Any] = ["=".join(js_str(x).split("=")[1:]) for x in extra]
        elif isinstance(extra, dict):
            extras = list(extra.values())
        else:
            extras = []
        for path in [*contexts, *[x for x in extras if not (isinstance(x, str) and (x.startswith("service:") or x.startswith("docker-image://")))]]:
            if not inside(path):
                raise DockerError(400, f"{at}build context {'undefined' if path is None else js_str(path)} is outside the stack folder")

    @staticmethod
    def _compose_outcome(res: cmp.ComposeRunResult, timeout_text: str) -> None:
        """Raises when a compose run failed: not started, over its time, or an exit code other than 0 (compose's own text is
        never part of the error: it can quote values)."""
        if res.spawn_error is not None:
            raise RuntimeError(COMPOSE_NOT_FOUND)
        if res.timed_out:
            raise RuntimeError(timeout_text)
        if res.exit_code != 0:
            raise RuntimeError(f"compose exited with code {res.exit_code}")

    async def write_stack_compose(self, host_name: Optional[str], name: str, body: Optional[dict[str, Any]] = None, caller: Caller = None) -> dict[str, Any]:
        key = self._reserve(host_name, name)
        try:
            return await self._write_stack_compose(host_name, name, body, caller)
        finally:
            self._busy_stacks.discard(key)

    async def _write_stack_compose(self, host_name: Optional[str], name: str, body: Optional[dict[str, Any]], caller: Caller) -> dict[str, Any]:
        """Writes the compose file of a stack (the existing one, or ``<first usable root>/<name>/compose.yaml``) after
        ``config --quiet`` accepted it."""
        event = "docker.stack.compose.write"
        details = f"write the compose file of stack {name}"
        await self._refusing(caller, host_name, event, "stack", name, details, {"stack": name}, self.assert_writable)
        self._assert_stack_name(name)
        content = (body or {}).get("content")
        if not isinstance(content, str) or not content.strip():
            raise DockerError(400, "content must be the compose file as text")
        if len(content.encode("utf-8")) > COMPOSE_FILE_CAP:
            raise DockerError(400, "the compose file is too large (256 KB at most)")
        h = self.host(host_name)
        self._assert_compose_host(h.name)
        await self._assert_compose(h.name)
        roots = self._compose_roots(h)
        # refused like ``up``: a protected container, or hidden ones, of the stack (a write would change what the next ``up`` does to them)
        unfiltered = await self._stack_containers_unfiltered(h, name)
        await self._refusing(caller, h.name, event, "stack", name, details, {"stack": name}, lambda: self._assert_stack_changeable(name, unfiltered, h.name))
        visible = [c for c in (self._map(r) for r in await self._raw_containers(h)) if c["stack"] == name]
        existing = self._compose_file_of(h, name, self._label_files(visible))
        # a new stack goes under the first root that exists
        root = None if existing else next((r for r in roots if os.path.isdir(r)), None)
        if not existing and root is None:
            raise DockerError(409, COMPOSE_NO_ROOTS)
        target = existing if existing else os.path.join(root, name, "compose.yaml")  # type: ignore[arg-type]
        folder = os.path.dirname(target)

        async def write() -> None:
            created = False
            temp: Optional[str] = None
            try:
                if not existing:
                    try:
                        os.mkdir(folder)
                        created = True
                    except FileExistsError:
                        pass
                    except OSError as err:
                        raise DockerError(500, f"cannot create the folder of stack {name}") from err
                # the folder and the target are never links, and the folder's real path is under a root
                if not cmp.is_plain_folder_under_root(folder, roots) or self._forbidden_folder(folder):
                    raise DockerError(400, "the folder of the compose file is not a plain folder under composeRoots")
                mode = 0o644
                try:
                    st = os.lstat(target)
                    if stat.S_ISLNK(st.st_mode):
                        raise DockerError(400, "the compose file is a symbolic link")
                    mode = stat.S_IMODE(st.st_mode)  # a replaced file keeps its permissions
                except FileNotFoundError:
                    pass
                # the CLI is given the real path of the folder it works in
                real_folder = os.path.realpath(folder)
                temp = os.path.join(real_folder, f".qd-{name}-{re.sub('[^a-z0-9]', '', self._new_id(), flags=re.IGNORECASE)[:12]}.yaml")
                fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode)
                try:
                    os.write(fd, content.encode("utf-8"))
                    os.fchmod(fd, mode)
                finally:
                    os.close(fd)
                argv, env = self._compose_invocation(h, [f"--project-name={name}", f"--file={temp}", "config", "--quiet"])
                res = await self._run_compose(argv, real_folder, env, COMPOSE_CONFIG_SECONDS)
                if res.spawn_error is not None:
                    raise DockerError(409, COMPOSE_NOT_FOUND)
                if res.timed_out:
                    raise DockerError(504, f"compose config did not finish in {COMPOSE_CONFIG_SECONDS} s")
                if res.exit_code != 0:
                    # the caller sees compose's message; the audit log only the exit code (the message can quote values)
                    shown_text = self._scrub(h, res.text.strip())
                    for x in {temp, os.path.join(folder, os.path.basename(temp)), os.path.join(real_folder, os.path.basename(temp))}:
                        shown_text = shown_text.replace(x, "compose.yaml")
                    err = DockerError(400, rules.first_line(shown_text or f"compose exited with code {res.exit_code}"))
                    err.audit_message = f"compose exited with code {res.exit_code}"  # type: ignore[attr-defined]
                    raise err
                await self._check_compose_rules(h, name, temp, real_folder)
                os.replace(temp, os.path.join(real_folder, os.path.basename(target)))
                temp = None
            except BaseException:
                if temp:
                    try:
                        os.unlink(temp)
                    except OSError:
                        pass
                # a folder this call made goes again when anything after it failed
                if created:
                    try:
                        os.rmdir(folder)
                    except OSError:
                        pass
                raise

        await self._audited(caller, h.name, event, "stack", name, details, {"stack": name, "file": target}, write)
        result = await self.stack(host_name, name)
        return {"stack": result["stack"], "composeFile": result["composeFile"] or {"path": target, "content": content}}

    async def delete_stack_compose(self, host_name: Optional[str], name: str, caller: Caller = None) -> dict[str, Any]:
        key = self._reserve(host_name, name)
        try:
            return await self._delete_stack_compose(host_name, name, caller)
        finally:
            self._busy_stacks.discard(key)

    async def _delete_stack_compose(self, host_name: Optional[str], name: str, caller: Caller) -> dict[str, Any]:
        """Removes the compose file (not the folder) of a stack that has no containers."""
        event = "docker.stack.compose.remove"
        details = f"remove the compose file of stack {name}"
        await self._refusing(caller, host_name, event, "stack", name, details, {"stack": name}, self.assert_writable)
        self._assert_stack_name(name)
        h = self.host(host_name)
        self._assert_compose_host(h.name)
        await self._assert_compose(h.name)
        raw = await self._stack_containers_unfiltered(h, name)
        await self._refusing(caller, h.name, event, "stack", name, details, {"stack": name}, lambda: self._assert_stack_changeable(name, raw, h.name))
        if raw:
            raise DockerError(409, f"stack {name} still has containers")
        file = self._root_compose_file(name, self._compose_roots(h))
        if not file:
            raise DockerError(404, f"stack {name} has no compose file under composeRoots")

        async def remove() -> None:
            os.unlink(file)

        await self._audited(caller, h.name, event, "stack", name, details, {"stack": name, "file": file}, remove)
        return {"ok": True}

    async def _compose_down(self, h: HostContext, name: str, file: str, volumes: bool, caller: Caller) -> dict[str, Any]:
        key = self._reserve(h.name, name)
        try:
            return await self._compose_down_locked(h, name, file, volumes, caller)
        finally:
            self._busy_stacks.discard(key)

    async def _compose_down_locked(self, h: HostContext, name: str, file: str, volumes: bool, caller: Caller) -> dict[str, Any]:
        """``compose down`` of a stack with a file; the answer lists what the engine no longer has (containers and networks of the project, before and after)."""
        event = "docker.stack.down"
        self._assert_stack_name(name)
        self._assert_compose_host(h.name)
        await self._assert_compose(h.name)
        raw = await self._stack_containers_unfiltered(h, name)
        await self._refusing(caller, h.name, event, "stack", name, f"take down stack {name}", {"stack": name}, lambda: self._assert_stack_changeable(name, raw, h.name))
        real = cmp.check_compose_file(file, self._compose_roots(h))
        if real is None:
            raise DockerError(400, f"stack {name} has no compose file under composeRoots")
        argv, env = self._compose_invocation(h, [f"--project-name={name}", f"--file={real}", "down", *(["--volumes"] if volumes else [])])

        async def lists() -> dict[str, list[str]]:
            networks = await h.client.json("GET", "/networks", query={"filters": json.dumps({"label": [f"{COMPOSE_PROJECT}={name}"]}, separators=(",", ":"))}) or []
            return {
                "containers": [container_name(c) for c in await self._stack_containers_unfiltered(h, name)],
                "networks": [js_str(n.get("Name")) for n in networks if js_str(n.get("Name")) not in BUILTIN_NETWORKS],
            }

        async def run() -> dict[str, Any]:
            before = await lists()
            limit = self._compose_down_timeout if self._compose_down_timeout is not None else COMPOSE_DOWN_SECONDS
            res = await self._run_compose(argv, os.path.dirname(real), env, limit)
            if res.spawn_error is not None:
                raise DockerError(409, COMPOSE_NOT_FOUND)
            if res.timed_out:
                raise DockerError(504, f"compose down did not finish in {self._seconds(limit)} s")
            after = await lists()
            errors = [] if res.exit_code == 0 else [f"compose exited with code {res.exit_code}"]
            return {
                "ok": len(errors) == 0,
                "removedContainers": sorted(c for c in before["containers"] if c not in after["containers"]),
                "removedNetworks": sorted(n for n in before["networks"] if n not in after["networks"]),
                "errors": errors,
            }

        return await self._audited(
            caller, h.name, event, "stack", name, f"take down stack {name}", {"stack": name, "containers": len(raw), "compose": True, "volumes": volumes}, run,
            lambda r: {"removedContainers": len(r["removedContainers"]), "removedNetworks": len(r["removedNetworks"]), "errors": len(r["errors"])},
        )

    def dispose(self) -> None:
        """Stops the stats sampler and kills the compose processes that run now (the server stops)."""
        for handle in self._health_handles.values():
            handle.unregister()
        self._health_handles.clear()
        for off in self._unregister_caches:
            off()
        self._unregister_caches.clear()
        self.stop_sampler()
        for proc in list(self._compose_processes):
            cmp._kill_group(proc)
        self._compose_processes.clear()

    async def stack_action(self, host_name: Optional[str], name: str, action: str, caller: Caller = None) -> dict[str, Any]:
        await self._refusing(
            caller, host_name, f"docker.stack.{action}", "stack", name, f"{action} stack {name}", {"stack": name}, self.assert_writable,
        )
        h = self.host(host_name)
        containers = await self._stack_containers(h, name)

        async def one(c: dict[str, Any]) -> dict[str, Any]:
            if c["protected"]:
                return {"container": c["name"], "ok": False, "error": f"container {c['name']} is protected"}
            if self._is_locked(h.name, c):
                return {"container": c["name"], "ok": False, "error": f"container {c['name']} is being updated"}
            try:
                await self._run_action(h, c["id"], action)
                return {"container": c["name"], "ok": True}
            except Exception as err:  # noqa: BLE001 - reported for this container
                return {"container": c["name"], "ok": False, "error": _message(err)}

        async def run() -> dict[str, Any]:
            results = await asyncio.gather(*(one(c) for c in containers))
            return {"ok": all(r["ok"] for r in results), "results": list(results)}

        return await self._audited(
            caller, h.name, f"docker.stack.{action}", "stack", name, f"{action} stack {name}", {"stack": name, "containers": len(containers)}, run,
            lambda r: {"failed": len([x for x in r["results"] if not x["ok"]])},
        )

    async def stack_pull(self, host_name: Optional[str], name: str, caller: Caller = None) -> dict[str, Any]:
        await self._refusing(
            caller, host_name, "docker.stack.pull", "stack", name, f"pull the images of stack {name}", {"stack": name}, self.assert_writable,
        )
        h = self.host(host_name)
        containers = await self._stack_containers(h, name)
        images = sorted({c["image"] for c in containers if c["image"] and not re.match(r"^(sha256:)?[0-9a-f]{12,64}$", c["image"])})

        def run(update: Callable[[dict[str, Any]], None]) -> Awaitable[Optional[str]]:
            async def pull_all() -> str:
                update({"progress": {"current": 0, "total": len(images)}})
                for i, image in enumerate(images):
                    update({"message": f"pulling {image} ({i + 1}/{len(images)})"})
                    await self._pull_into(h, image, lambda _patch: None)
                    update({"progress": {"current": i + 1, "total": len(images)}})
                return f"pulled {len(images)} image(s)" if images else "no image to pull"

            return self._audited(
                caller, h.name, "docker.stack.pull", "stack", name, f"pull the images of stack {name}", {"stack": name, "images": images}, pull_all,
            )

        return await self._start_operation("stack-pull", f"Pull stack {name}", h.name, caller, run)

    async def stack_down(self, host_name: Optional[str], name: str, caller: Caller = None, volumes: Any = None) -> dict[str, Any]:
        await self._refusing(
            caller, host_name, "docker.stack.down", "stack", name, f"take down stack {name}", {"stack": name}, self.assert_writable,
        )
        if volumes is not None and not isinstance(volumes, bool):
            raise DockerError(400, "volumes must be true or false")
        h = self.host(host_name)
        # a stack with a compose file goes down through the compose CLI (and ``volumes`` removes its volumes)
        if self._compose_roots(h):
            visible = [c for c in (self._map(r) for r in await self._raw_containers(h)) if c["stack"] == name]
            file = self._compose_file_of(h, name, self._label_files(visible))
            if file:
                return await self._compose_down(h, name, file, volumes is True, caller)
        if volumes is True:
            raise DockerError(400, "volumes needs a compose file")
        containers = await self._stack_containers(h, name)
        blocked = next((c for c in containers if c["protected"]), None)

        def check_protected() -> None:
            if blocked:
                raise DockerError(409, f"container {blocked['name']} is protected")
            busy = next((c for c in containers if self._is_locked(h.name, c)), None)
            if busy is not None:
                raise DockerError(409, f"container {busy['name']} is being updated")

        await self._refusing(caller, h.name, "docker.stack.down", "stack", name, f"take down stack {name}", {"stack": name}, check_protected)
        # Hidden containers are not removed and cannot be told about: with some, the stack's networks stay too
        has_hidden = any(
            (c.get("Labels") or {}).get(COMPOSE_PROJECT) == name and self.is_hidden(container_name(c), c.get("Labels") or {})
            for c in await self._all_raw_containers(h)
        )

        async def run() -> dict[str, Any]:
            removed_containers: list[str] = []
            removed_networks: list[str] = []
            errors: list[str] = []
            for c in containers:
                try:
                    if c["state"] in ("running", "paused", "restarting"):
                        if c["state"] == "paused":
                            await self._run_action(h, c["id"], "unpause")
                        await self._run_action(h, c["id"], "stop")
                    await h.client.request("DELETE", f"/containers/{c['id']}", query={"force": 0, "v": 0})
                    removed_containers.append(c["name"])
                except Exception as err:  # noqa: BLE001
                    errors.append(f"container {c['name']}: {_message(err)}")
            networks = [] if has_hidden else (await h.client.json(
                "GET", "/networks", query={"filters": json.dumps({"label": [f"{COMPOSE_PROJECT}={name}"]}, separators=(",", ":"))},
            ) or [])
            for n in _sorted([x for x in networks if x.get("Name") not in BUILTIN_NETWORKS], lambda x: js_str(x.get("Name"))):
                try:
                    await h.client.request("DELETE", f"/networks/{n['Id']}")
                    removed_networks.append(js_str(n["Name"]))
                except Exception as err:  # noqa: BLE001
                    errors.append(f"network {n.get('Name')}: {_message(err)}")
            return {"ok": len(errors) == 0, "removedContainers": removed_containers, "removedNetworks": removed_networks, "errors": errors}

        return await self._audited(
            caller, h.name, "docker.stack.down", "stack", name, f"take down stack {name}", {"stack": name, "containers": len(containers)}, run,
            lambda r: {"removedContainers": len(r["removedContainers"]), "removedNetworks": len(r["removedNetworks"]), "errors": len(r["errors"])},
        )

    # -- creating and editing containers (section 13) ----------------------------------------------------------------

    @staticmethod
    def _image_path(ref: str) -> str:
        return f"/images/{'/'.join(encode_component(part) for part in ref.split('/'))}/json"

    async def _image_config(self, h: HostContext, ref: str) -> Optional[dict[str, Any]]:
        """The image's ``Config`` (its defaults), or None when the host has no such image."""
        try:
            found = await h.client.json("GET", self._image_path(ref))
        except DockerError as err:
            if err.status == 404:
                return None
            raise
        return (found or {}).get("Config") or {}

    async def _spec_of(self, h: HostContext, inspect: dict[str, Any]) -> dict[str, Any]:
        """The spec of a container from its inspect answer (image defaults left out)."""
        image = inspect.get("Image")
        return spec_rules.spec_from_inspect(inspect, await self._image_config(h, str(image)) if image else None)

    async def container_spec(self, host_name: Optional[str], ref: str) -> dict[str, Any]:
        """``GET /admin/containers/:id/spec``: the container's configuration as a spec, secret-like env values masked."""
        h = self.host(host_name)
        container = self._map(await self._resolve(h, ref))
        inspect = await h.client.json("GET", f"/containers/{container['id']}/json")
        spec = spec_rules.mask_spec(await self._spec_of(h, inspect or {}))
        belongs = await self._stack_of_container(h, container["stack"]) if container["stack"] else None
        reason: Optional[str] = None
        warning: Optional[str] = None
        if container["protected"]:
            reason = f"container {container['name']} is protected"
        elif belongs is not None and belongs[1]:
            reason = f"container {container['name']} belongs to stack {container['stack']}; edit the stack"
        elif belongs is not None:
            warning = unmanaged_warning(container["name"], container["stack"])
        out: dict[str, Any] = {"host": h.name, "spec": spec, "stack": container["stack"]}
        if belongs is not None:
            out["stackEditable"] = belongs[0]["editable"]
        out["editable"] = reason is None
        if reason is not None:
            out["reason"] = reason
        if warning is not None:
            out["warning"] = warning
        return out

    async def _stack_of_container(self, h: HostContext, name: str) -> tuple[dict[str, Any], Optional[str]]:
        """The stack a container belongs to (visible containers) and the compose file the plugin may use for it (None: the stack is not managed)."""
        everything = await self._all_raw_containers(h)
        items = _sorted([c for c in (self._map(r) for r in self._visible(everything)) if c["stack"] == name], lambda c: c["name"])
        return self._stack_with_containers(h, name, items, self._by_project(everything).get(name, []), await self._compose_unavailable(h))

    async def _ensure_image(self, h: HostContext, image: str, pull: str, update: Callable[[dict[str, Any]], None]) -> None:
        """Pulls as asked (``missing``: only when the host does not have it; ``never`` fails without it)."""
        ref = normalize_image_ref(image)["ref"]
        if pull != "always":
            if await self._image_config(h, ref) is not None:
                return
            if pull == "never":
                raise RuntimeError(f"image {ref} is not on host {h.name}")
        update({"message": f"pulling {ref}"})

        def forward(patch: dict[str, Any]) -> None:
            if patch.get("progress"):
                update({"progress": patch["progress"]})

        await self._pull_into(h, ref, forward)
        update({"progress": None})

    async def _connect_networks(self, h: HostContext, container_id: str, networks: Optional[list[dict[str, Any]]]) -> None:
        for n in networks or []:
            await h.client.request("POST", f"/networks/{encode_component(n['name'])}/connect", body=spec_rules.connect_body(container_id, n))

    @staticmethod
    def _pull_policy(value: Any) -> str:
        if value is None:
            return "missing"
        if value in ("missing", "always", "never"):
            return value
        raise DockerError(400, "pull must be missing, always or never")

    async def _check_spec_rules(
        self, h: HostContext, spec: dict[str, Any], current: Optional[dict[str, Any]], other_than: Optional[str],
        refuse: Callable[[Callable[[], None]], Awaitable[None]],
    ) -> None:
        """The rules of section 13 that need the host: settings, hidden or protected names, name conflicts, unknown networks."""
        settings = self.settings

        def settings_rules() -> None:
            spec_rules.check_bind_mounts(spec, self.bind_mounts(), current)
            spec_rules.check_privileged(spec, settings.allow_privileged is True, current)

        await refuse(settings_rules)
        labels = spec.get("labels") or {}

        def hidden_rules() -> None:
            name = spec.get("name") or ""
            if self.is_hidden(name, labels) or self.is_protected(name, labels):
                raise DockerError(409, f"container {spec.get('name') or spec['image']} would be hidden or protected")

        await refuse(hidden_rules)
        if spec.get("name"):
            clash = next((c for c in await self._all_raw_containers(h) if container_name(c) == spec["name"] and c.get("Id") != other_than), None)
            if clash is not None:
                raise DockerError(409, f"a container named {spec['name']} already exists")
        await self._check_container_modes(h, spec, current, refuse)
        await self._check_volumes(h, spec, current, other_than, refuse)
        plan = spec_rules.network_plan(spec)
        mode = plan["mode"]
        wanted = [n["name"] for n in spec.get("networks") or []]
        if mode and not spec.get("networks") and mode not in ("bridge", "default", "host", "none") and not mode.startswith("container:"):
            wanted.append(mode)
        if wanted:
            networks = (await h.client.json("GET", "/networks")) or []
            known: set[str] = set()
            for n in networks:
                known.add(js_str(n.get("Name")))
                known.add(js_str(n.get("Id")))
            missing = next((n for n in wanted if n not in known and n not in ("bridge", "host", "none")), None)
            if missing is not None:
                raise DockerError(404, f"no such network: {missing}")
            # the host network by its id is the host network
            host_ids: set[str] = set()
            for n in networks:
                if n.get("Driver") == "host" or n.get("Name") == "host":
                    host_ids.add(js_str(n.get("Name")))
                    host_ids.add(js_str(n.get("Id")))

            def had(n: str) -> bool:
                return any(x.get("name") == n for x in (current or {}).get("networks") or []) or (current or {}).get("networkMode") == n

            added = next((n for n in wanted if n in host_ids and not had(n)), None)
            if added is not None and settings.allow_privileged is not True:
                def deny() -> None:
                    raise DockerError(400, "networkMode needs the allowPrivileged setting")

                await refuse(deny)
            # a network of another driver than bridge or overlay (macvlan, ipvlan, plugins) reaches the physical network
            if settings.allow_privileged is not True:
                for n in wanted:
                    if had(n):
                        continue
                    found = next((x for x in networks if js_str(x.get("Name")) == n or js_str(x.get("Id")) == n), None)
                    if found is not None:
                        driver = js_str(found.get("Driver") if found.get("Driver") is not None else "")

                        def refuse_driver(n: str = n, driver: str = driver) -> None:
                            self._refuse_network_driver(n, driver)

                        await refuse(refuse_driver)

    async def _network_driver(self, h: HostContext, ref: str) -> Optional[str]:
        """The driver of an engine network by name or id (None when there is none)."""
        networks = (await h.client.json("GET", "/networks")) or []
        found = next((n for n in networks if js_str(n.get("Name")) == ref or js_str(n.get("Id")) == ref), None)
        if found is None:
            found = next((n for n in networks if js_str(n.get("Id")).startswith(ref) and len(ref) >= 12), None)
        return None if found is None else js_str(found.get("Driver") if found.get("Driver") is not None else "")

    @staticmethod
    def _refuse_network_driver(name: str, driver: str) -> None:
        """400 ``network <name>: driver <driver> needs the allowPrivileged setting`` unless the driver is ``bridge`` or ``overlay`` (the
        built-in ``none`` network is free)."""
        if name == "none" or driver in ("bridge", "overlay"):
            return
        raise DockerError(400, f"network {name}: driver {driver or 'unknown'} needs the allowPrivileged setting")

    async def _check_container_mode(self, h: HostContext, field: str, ref: str, prefix: str = "") -> None:
        """``container:<x>``: resolved like a container reference (404 hidden or unknown, 409 protected); a target that (directly or down
        its ``container:`` chain) is privileged or on a host namespace needs ``allowPrivileged``."""
        target = self._map(self._resolve_in(await self._raw_containers(h), ref))
        self._assert_not_protected(target)
        if self.settings.allow_privileged is True:
            return
        if await self._chain_has_power(h, field, target["id"]):
            raise DockerError(400, f"{prefix}{field} needs the allowPrivileged setting")

    async def _chain_has_power(self, h: HostContext, field: str, first_id: str) -> bool:
        """Follows ``container:<y>`` modes of the same kind from a container (at most 5 steps) and tells whether any container on the way
        is privileged or uses a host namespace: the last target's powers count as the container's own.  A longer chain counts as powerful."""
        key = {"networkMode": "NetworkMode", "network_mode": "NetworkMode", "pidMode": "PidMode", "pid": "PidMode", "ipcMode": "IpcMode", "ipc": "IpcMode"}.get(field, "NetworkMode")
        cid: Optional[str] = first_id
        for _ in range(5):
            if cid is None:
                break
            inspect = (await h.client.json("GET", f"/containers/{cid}/json")) or {}
            if spec_rules.uses_host_power(inspect):
                return True
            nxt = spec_rules.container_mode_ref((inspect.get("HostConfig") or {}).get(key))
            if nxt is None:
                return False
            try:
                cid = str(self._resolve_in(await self._all_raw_containers(h), nxt).get("Id"))
            except DockerError:
                return False
        return True

    async def _current_has_gated_powers(self, h: HostContext, current: dict[str, Any], inspect: dict[str, Any]) -> bool:
        """Whether a container's current spec has powers ``allowPrivileged`` gates, directly or through a ``container:`` target."""
        if spec_rules.privileged_fields(current) or spec_rules.has_gated_powers(inspect):
            return True
        # a bind mount ``bindMounts`` would not allow is a power too
        if spec_rules.has_bind_outside(inspect, self.bind_mounts()):
            return True
        for field in ("networkMode", "pidMode", "ipcMode"):
            ref = spec_rules.container_mode_ref(current.get(field))
            if ref is None:
                continue
            try:
                cid = str(self._resolve_in(await self._all_raw_containers(h), ref).get("Id"))
            except DockerError:
                continue
            if await self._chain_has_power(h, field, cid):
                return True
        return False

    async def _check_container_modes(
        self, h: HostContext, spec: dict[str, Any], current: Optional[dict[str, Any]], refuse: Callable[[Callable[[], None]], Awaitable[None]],
    ) -> None:
        for field in ("networkMode", "pidMode", "ipcMode"):
            ref = spec_rules.container_mode_ref(spec.get(field))
            # a mode the container already has is kept
            if ref is None or (current or {}).get(field) == spec.get(field):
                continue
            try:
                await self._check_container_mode(h, field, ref)
            except DockerError as err:
                if err.status != 404:
                    def boom(e: DockerError = err) -> None:
                        raise e

                    await refuse(boom)
                raise

    def _check_volume_use(self, all_: list[dict[str, Any]], source: str, read_only: bool, except_id: Optional[str] = None) -> None:
        """A volume used by a hidden container is 404 ``no such volume``; one used by a protected container may only be mounted read-only."""
        users = [c for c in all_ if c.get("Id") != except_id and any(m.get("Type") == "volume" and m.get("Name") == source for m in c.get("Mounts") or [])]
        if any(self.is_hidden(container_name(c), c.get("Labels") or {}) for c in users):
            raise DockerError(404, f"no such volume: {source}")
        guarded = next((c for c in users if self.is_protected(container_name(c), c.get("Labels") or {})), None)
        if guarded is not None and not read_only:
            raise DockerError(409, f"volume {source} belongs to protected container {container_name(guarded)}")

    async def _check_volumes(
        self, h: HostContext, spec: dict[str, Any], current: Optional[dict[str, Any]], own_id: Optional[str], refuse: Callable[[Callable[[], None]], Awaitable[None]],
    ) -> None:
        wanted = [m for m in spec.get("mounts") or [] if m.get("type") == "volume" and m.get("source")]
        if not wanted:
            return
        all_ = await self._all_raw_containers(h)
        for m in wanted:
            # a mount the container already has (not widened to read-write) is kept
            if any(x.get("type") == "volume" and x.get("source") == m["source"] and x.get("destination") == m.get("destination") and (m.get("readOnly") is True or x.get("readOnly") is not True) for x in (current or {}).get("mounts") or []):
                continue
            try:
                self._check_volume_use(all_, m["source"], m.get("readOnly") is True, own_id)
            except DockerError as err:
                if err.status != 404:
                    def boom(e: DockerError = err) -> None:
                        raise e

                    await refuse(boom)
                raise

    @staticmethod
    def _body_of(body: Any) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise DockerError(400, "the body must be an object with a spec")
        return body

    @staticmethod
    def _spec_name(raw: Any) -> str:
        spec = raw if isinstance(raw, dict) else {}
        if isinstance(spec.get("name"), str) and spec["name"]:
            return spec["name"]
        return spec["image"] if isinstance(spec.get("image"), str) else "(unnamed)"

    async def create_container(self, host_name: Optional[str], body: Any, caller: Caller = None) -> dict[str, Any]:
        """``POST /admin/containers``: creates (and starts) a container in the background; 202 with the operation."""
        event = "docker.container.create"
        given = body if isinstance(body, dict) else {}
        shown = self._spec_name(given.get("spec"))
        await self._refusing(caller, host_name, event, "container", shown, f"create container {shown}", {}, self.assert_writable)
        self._body_of(body)
        spec = spec_rules.resolve_masked(spec_rules.validate_spec(given.get("spec")), [])  # nothing to keep on a create: NAME=•••••• is 400
        if "start" in given and not isinstance(given["start"], bool):
            raise DockerError(400, "start must be true or false")
        start = given.get("start") is not False
        pull = self._pull_policy(given.get("pull"))
        h = self.host(host_name)
        label = spec.get("name") or spec["image"]
        properties = {"image": spec["image"], "recreated": False}

        def refuse(check: Callable[[], None]) -> Awaitable[None]:
            return self._refusing(caller, h.name, event, "container", label, f"create container {label}", properties, check)

        await self._check_spec_rules(h, spec, None, None, refuse)
        target = {"name": label}
        names = [f"{h.name}/{spec['name']}"] if spec.get("name") else None

        def run(update: Callable[[dict[str, Any]], None]) -> Awaitable[Optional[str]]:
            lock = self._lock(h.name, [spec["name"]] if spec.get("name") else [])

            async def create() -> str:
                mapped = spec_rules.map_spec(spec)
                await self._ensure_image(h, spec["image"], pull, update)
                update({"message": f"creating {spec['name']}" if spec.get("name") else "creating the container"})
                created = await h.client.json(
                    "POST", "/containers/create", query={"name": mapped["name"], "platform": mapped["platform"]}, body=spec_rules.create_body(mapped), timeout=60,
                )
                made = await self._refreshed(h, created["Id"])
                lock.add(f"#{made['id']}", made["name"])
                target["name"] = made["name"]
                try:
                    await self._connect_networks(h, made["id"], mapped["extraNetworks"])
                except Exception:
                    try:
                        await h.client.request("DELETE", f"/containers/{made['id']}", query={"force": 1, "v": 0})
                    except Exception:  # noqa: BLE001 - the first error is the one that matters
                        pass
                    raise
                update({"result": {"container": made}})
                if start:
                    update({"message": f"starting {made['name']}"})
                    await self._run_action(h, made["id"], "start")
                    update({"result": {"container": await self._refreshed(h, made["id"])}})
                return f"created {made['name']}"

            async def guarded() -> Optional[str]:
                try:
                    return await self._audited(caller, h.name, event, "container", lambda: target["name"], f"create container {label}", properties, create)
                finally:
                    lock.release()

            return guarded()

        return await self._start_operation("container-create", f"Create {label}", h.name, caller, run, None, names)

    async def update_container(
        self, host_name: Optional[str], ref: str, body: Any, caller: Caller = None, *, in_place_only: bool = False,
    ) -> dict[str, Any]:
        """``PUT /admin/containers/:id``: an in-place update of the few settings the engine can change, else a recreate; 202 with
        the operation."""
        event = "docker.container.update"
        given = body if isinstance(body, dict) else {}
        await self._refusing(caller, host_name, event, "container", ref, f"update container {ref}", {}, self.assert_writable)
        self._body_of(body)
        submitted = spec_rules.validate_spec(given.get("spec"))
        pull = self._pull_policy(given.get("pull"))
        h = self.host(host_name)
        container = self._map(await self._resolve(h, ref))
        properties = {"image": submitted["image"], "recreated": False}
        # a container of a stack whose compose file the plugin manages is changed through the stack; any other is edited like a standalone one
        managed = (await self._stack_of_container(h, container["stack"]))[1] is not None if container["stack"] and not container["protected"] else False

        def stack_rules() -> None:
            self._assert_not_protected(container)
            if managed:
                raise DockerError(409, f"container {container['name']} belongs to stack {container['stack']}; edit the stack")
            self._assert_not_locked(h.name, container)

        await self._refusing(caller, h.name, event, "container", container["name"], f"update container {container['name']}", properties, stack_rules)
        inspect = await h.client.json("GET", f"/containers/{container['id']}/json") or {}
        current = await self._spec_of(h, inspect)
        spec = spec_rules.resolve_masked({**submitted, "name": submitted.get("name") or container["name"]}, (inspect.get("Config") or {}).get("Env") or [])

        def refuse(check: Callable[[], None]) -> Awaitable[None]:
            return self._refusing(caller, h.name, event, "container", container["name"], f"update container {container['name']}", properties, check)

        await self._check_spec_rules(h, spec, current, container["id"], refuse)
        changed = spec_rules.changed_fields(spec, current)
        in_place = all(k in spec_rules.IN_PLACE_FIELDS for k in changed) and not spec_rules.removes_limit(spec, current) and not (not changed and pull == "always")
        if not in_place and inspect.get("HostConfig", {}).get("AutoRemove") is True:
            def auto_remove() -> None:
                raise DockerError(409, f"container {container['name']} removes itself when stopped (autoRemove); it cannot be recreated")

            await refuse(auto_remove)
        if in_place_only and not in_place:
            raise DockerError(400, "the change cannot be applied in place (the engine cannot remove a limit; edit the container to recreate it)")
        # a container with powers over the host (its own, or through a ``container:`` target) keeps them: any edit that recreates it needs the setting; in-place updates do not
        if not in_place and self.settings.allow_privileged is not True and await self._current_has_gated_powers(h, current, inspect):
            gated = next((k for k in changed if k not in spec_rules.IN_PLACE_FIELDS), "image")

            def needs_setting() -> None:
                raise DockerError(400, f"{gated} needs the allowPrivileged setting")

            await refuse(needs_setting)
        final_name = spec["name"]
        details = f"update container {container['name']}"
        names = list(dict.fromkeys([f"{h.name}/{container['name']}", f"{h.name}/{final_name}"]))

        def run(update: Callable[[dict[str, Any]], None]) -> Awaitable[Optional[str]]:
            lock = self._lock(h.name, [container["name"], final_name, f"#{container['id']}"])

            async def work() -> str:
                if in_place:
                    patch = spec_rules.update_body(spec, current)
                    if patch:
                        await h.client.request("POST", f"/containers/{container['id']}/update", body=patch, timeout=60)
                    update({"result": {"container": await self._refreshed(h, container["id"])}})
                    return "updated in place"
                return await self._recreate(h, container, inspect, spec, pull, update, lock)

            async def guarded() -> Optional[str]:
                try:
                    return await self._audited(
                        caller, h.name, event, "container", container["name"], details, {"image": spec["image"], "recreated": not in_place}, work,
                    )
                finally:
                    lock.release()

            return guarded()

        return await self._start_operation("container-update", f"Update {container['name']}", h.name, caller, run, None, names)

    async def _recreate(
        self, h: HostContext, old: dict[str, Any], inspect: dict[str, Any], spec: dict[str, Any], pull: str, update: Callable[[dict[str, Any]], None], lock: _Lock,
    ) -> str:
        """Recreates a container under its name (or a new one) from its own configuration with the spec's fields applied; the old one
        is put back on a failure."""
        final_name = spec["name"]
        hex_ = (self._suffix or (lambda: secrets.token_hex(3)))()
        next_name = f"{final_name}-next-{hex_}"
        old_name = f"{old['name']}-old-{hex_}"
        was_running = old["state"] in ("running", "paused", "restarting")
        was_paused = old["state"] == "paused"
        lock.add(next_name, old_name)
        mapped = spec_rules.map_spec(spec)
        await self._ensure_image(h, spec["image"], pull, update)
        update({"message": f"creating {final_name}"})
        created = await h.client.json("POST", "/containers/create", query={"name": next_name}, body=spec_rules.recreate_body(inspect, mapped), timeout=60)
        new_id = created["Id"]
        lock.add(f"#{new_id}")
        stopped = False
        renamed_old = False

        async def rename(container_id: str, name: str) -> None:
            await h.client.request("POST", f"/containers/{container_id}/rename", query={"name": name})

        try:
            await self._connect_networks(h, new_id, mapped["extraNetworks"])
            if was_running:
                update({"message": f"stopping {old['name']}"})
                if old["state"] == "paused":
                    await self._run_action(h, old["id"], "unpause")
                await self._run_action(h, old["id"], "stop")
                stopped = True
            await rename(old["id"], old_name)
            renamed_old = True
            await rename(new_id, final_name)
            if was_running:
                update({"message": f"starting {final_name}"})
                await self._run_action(h, new_id, "start")
                if was_paused:
                    await h.client.request("POST", f"/containers/{new_id}/pause")
            # reading the new container back is part of the swap: a failure here puts the old one back
            update({"result": {"container": await self._refreshed(h, new_id)}})
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - put the old container back, whatever failed
            failures: list[str] = []

            async def attempt(step: Callable[[], Awaitable[Any]]) -> None:
                try:
                    await step()
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    failures.append(_message(e))

            await attempt(lambda: h.client.request("DELETE", f"/containers/{new_id}", query={"force": 1, "v": 0}))
            if renamed_old:
                await attempt(lambda: rename(old["id"], old["name"]))
            if stopped:
                await attempt(lambda: self._run_action(h, old["id"], "start"))
            if stopped and was_paused:
                await attempt(lambda: h.client.request("POST", f"/containers/{old['id']}/pause"))

            async def show_old() -> None:
                update({"result": {"container": await self._refreshed(h, old["id"])}})

            await attempt(show_old)
            if not stopped and not renamed_old:
                raise
            if failures:
                raise RuntimeError(f"{_message(err)}; restoring the old container failed: {'; '.join(failures)}") from err
            raise RuntimeError(f"{_message(err)}; the old container was restored") from err
        update({"message": "removing the old container"})
        try:
            await h.client.request("DELETE", f"/containers/{old['id']}", query={"force": 0, "v": 0})
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            raise RuntimeError(f"{_message(err)}; the old container remains as {old_name}") from err
        return f"recreated {final_name}"

    # -- volumes ----------------------------------------------------------------------------------------------------

    @staticmethod
    def _map_volume(raw: dict[str, Any], in_use: set[str]) -> dict[str, Any]:
        source = raw.get("Labels") or {}
        labels = {k: js_str(source[k]) for k in sorted(source)}
        return {
            "name": js_str(raw["Name"]),
            "driver": text_of(raw.get("Driver")),
            "mountpoint": text_of(raw.get("Mountpoint")),
            "createdAt": iso_seconds(raw.get("CreatedAt")),
            "labels": labels,
            "stack": labels.get(COMPOSE_PROJECT),
            "inUse": js_str(raw["Name"]) in in_use,
        }

    @staticmethod
    async def _volumes_in_use(h: HostContext) -> set[str]:
        """Volumes used by any container, hidden ones included (so a volume of a hidden container never looks unused)."""
        everything = await h.client.json("GET", "/containers/json", query={"all": 1}) or []
        used: set[str] = set()
        for c in everything:
            for m in c.get("Mounts") or []:
                if m.get("Type") == "volume" and m.get("Name"):
                    used.add(js_str(m["Name"]))
        return used

    async def volumes(self, host_name: Optional[str] = None) -> dict[str, Any]:
        h = self.host(host_name)
        res, used = await asyncio.gather(h.client.json("GET", "/volumes"), self._volumes_in_use(h))
        volumes = [self._map_volume(v, used) for v in (res or {}).get("Volumes") or []]
        return {"host": h.name, "volumes": _sorted(volumes, lambda v: v["name"])}

    async def volume(self, host_name: Optional[str], name: str) -> dict[str, Any]:
        h = self.host(host_name)
        assert_path_name("volume", name)
        raw, everything = await asyncio.gather(h.client.json("GET", f"/volumes/{encode_component(name)}"), self._all_raw_containers(h))
        used: set[str] = set()
        for c in everything:
            for m in c.get("Mounts") or []:
                if m.get("Type") == "volume" and m.get("Name"):
                    used.add(js_str(m["Name"]))
        # the containers that mount it: visible ones only (a hidden container does not exist)
        users = [c for c in self._visible(everything) if any(m.get("Type") == "volume" and m.get("Name") == js_str(raw["Name"]) for m in c.get("Mounts") or [])]
        return {"host": h.name, "volume": self._map_volume(raw, used), "containers": _sorted([{"id": js_str(c["Id"]), "name": container_name(c)} for c in users], lambda c: c["name"])}

    async def create_volume(self, host_name: Optional[str], body: dict[str, Any], caller: Caller = None) -> dict[str, Any]:
        name = body.get("name") if isinstance(body, dict) else None
        if not isinstance(name, str) or not _RESOURCE_NAME.match(name):
            raise DockerError(400, "name must start with a letter or digit and contain only letters, digits, _ . -")
        driver = body.get("driver")
        if driver is not None and (not isinstance(driver, str) or not driver.strip() or len(driver) > 64):
            raise DockerError(400, "driver must be a driver name")
        labels = None
        if body.get("labels") is not None:
            raw_labels = body["labels"]
            if not isinstance(raw_labels, dict) or any(not isinstance(v, str) for v in raw_labels.values()):
                raise DockerError(400, "labels must be an object of strings")
            labels = raw_labels
        await self._refusing(
            caller, host_name, "docker.volume.create", "volume", name, f"create volume {name}", {"volume": name}, self.assert_writable,
        )
        h = self.host(host_name)
        request_body: dict[str, Any] = {"Name": name}
        if driver:
            request_body["Driver"] = driver
        if labels:
            request_body["Labels"] = labels
        properties: dict[str, Any] = {"volume": name}
        if driver:
            properties["driver"] = driver
        raw = await self._audited(
            caller, h.name, "docker.volume.create", "volume", name, f"create volume {name}", properties,
            lambda: h.client.json("POST", "/volumes/create", body=request_body),
        )
        return {"volume": self._map_volume(raw, set())}

    async def remove_volume(self, host_name: Optional[str], name: str, *, force: Optional[bool] = None, caller: Caller = None) -> dict[str, Any]:
        await self._refusing(
            caller, host_name, "docker.volume.remove", "volume", name, f"remove volume {name}", {"volume": name}, self.assert_writable,
        )
        h = self.host(host_name)
        assert_path_name("volume", name)
        await self._audited(
            caller, h.name, "docker.volume.remove", "volume", name, f"remove volume {name}", {"volume": name, "force": force is True},
            lambda: h.client.request("DELETE", f"/volumes/{encode_component(name)}", query={"force": 1 if force else 0}),
        )
        return {"ok": True}

    async def prune_volumes(self, host_name: Optional[str] = None, caller: Caller = None) -> dict[str, Any]:
        await self._refusing(
            caller, host_name, "docker.volumes.prune", "volumes", "unused", "prune unused volumes", {}, self.assert_writable,
        )
        h = self.host(host_name)

        async def run() -> dict[str, Any]:
            try:
                res = await h.client.json("POST", "/volumes/prune", query={"filters": json.dumps({"all": ["true"]}, separators=(",", ":"))}, timeout=120)
            except DockerError as err:
                # engines before API 1.42 do not know the `all` filter (they prune every unused volume anyway)
                if err.status != 400:
                    raise
                res = await h.client.json("POST", "/volumes/prune", timeout=120)
            res = res or {}
            return {"removed": [js_str(v) for v in res.get("VolumesDeleted") or []], "reclaimedBytes": number_of(res.get("SpaceReclaimed"), 0)}

        return await self._audited(
            caller, h.name, "docker.volumes.prune", "volumes", "unused", "prune unused volumes", {}, run,
            lambda r: {"removed": len(r["removed"]), "reclaimedBytes": r["reclaimedBytes"]},
        )

    # -- networks ---------------------------------------------------------------------------------------------------

    @staticmethod
    def _map_network(raw: dict[str, Any], containers: list[dict[str, Any]]) -> dict[str, Any]:
        labels = raw.get("Labels") or {}
        count = len([
            c for c in containers
            if any(n.get("NetworkID") == raw.get("Id") for n in ((c.get("NetworkSettings") or {}).get("Networks") or {}).values())
        ])
        return {
            "id": js_str(raw["Id"]),
            "shortId": js_str(raw["Id"])[:12],
            "name": js_str(raw["Name"]),
            "driver": text_of(raw.get("Driver")),
            "scope": text_of(raw.get("Scope")),
            "internal": raw.get("Internal") is True,
            "createdAt": iso_seconds(raw.get("Created")),
            "subnets": [s for s in (text_of(c.get("Subnet")) for c in (raw.get("IPAM") or {}).get("Config") or []) if s],
            "containers": count,
            "stack": labels.get(COMPOSE_PROJECT),
            "builtin": js_str(raw["Name"]) in BUILTIN_NETWORKS,
        }

    async def networks(self, host_name: Optional[str] = None) -> dict[str, Any]:
        h = self.host(host_name)
        raw, containers = await asyncio.gather(h.client.json("GET", "/networks"), self._raw_containers(h))
        networks = [self._map_network(n, containers) for n in raw or []]
        return {"host": h.name, "networks": _sorted(networks, lambda n: n["name"])}

    async def network(self, host_name: Optional[str], network_id: str) -> dict[str, Any]:
        h = self.host(host_name)
        assert_path_name("network", network_id)
        raw, containers = await asyncio.gather(h.client.json("GET", f"/networks/{encode_component(network_id)}"), self._raw_containers(h))
        by_id = {c["Id"]: c for c in containers}
        attached = [
            {"id": cid, "name": text_of(c.get("Name") if c.get("Name") is not None else container_name(by_id[cid])), "ip": re.sub(r"/\d+$", "", text_of(c.get("IPv4Address")))}
            for cid, c in (raw.get("Containers") or {}).items() if cid in by_id
        ]
        return {"host": h.name, "network": self._map_network(raw, containers), "containers": _sorted(attached, lambda c: c["name"])}

    async def create_network(self, host_name: Optional[str], body: dict[str, Any], caller: Caller = None) -> dict[str, Any]:
        name = body.get("name") if isinstance(body, dict) else None
        if not isinstance(name, str) or not _RESOURCE_NAME.match(name):
            raise DockerError(400, "name must start with a letter or digit and contain only letters, digits, _ . -")
        driver = body.get("driver")
        if driver is not None and (not isinstance(driver, str) or not driver.strip() or len(driver) > 64):
            raise DockerError(400, "driver must be a driver name")
        internal = body.get("internal")
        if internal is not None and not isinstance(internal, bool):
            raise DockerError(400, "internal must be true or false")
        subnet = body.get("subnet")
        if subnet is not None and (not isinstance(subnet, str) or not re.match(r"^[0-9a-fA-F:.]+/\d{1,3}$", subnet)):
            raise DockerError(400, "subnet must be a CIDR, for example 10.20.0.0/24")
        await self._refusing(
            caller, host_name, "docker.network.create", "network", name, f"create network {name}", {"network": name}, self.assert_writable,
        )
        h = self.host(host_name)
        request_body: dict[str, Any] = {"Name": name, "Driver": driver if driver is not None else "bridge", "Internal": internal is True}
        if subnet:
            request_body["IPAM"] = {"Config": [{"Subnet": subnet}]}
        properties: dict[str, Any] = {"network": name, "driver": driver if driver is not None else "bridge", "internal": internal is True}
        if subnet:
            properties["subnet"] = subnet
        created = await self._audited(
            caller, h.name, "docker.network.create", "network", name, f"create network {name}", properties,
            lambda: h.client.json("POST", "/networks/create", body=request_body),
        )
        return {"network": (await self.network(h.name, created["Id"]))["network"]}

    async def change_network(self, host_name: Optional[str], network_id: str, action: str, body: Any, caller: Caller = None) -> dict[str, Any]:
        """Connects a container to a network (``POST /admin/networks/:id/connect``, body ``{ container, aliases? }``) or takes it off
        (``.../disconnect``, body ``{ container, force? }``).  The container is resolved like any reference (hidden: 404), a protected
        one is 409, a built-in network other than ``bridge`` is 409, and, without ``allowPrivileged``, a network of a driver that
        reaches the physical network (macvlan, ipvlan, plugins) is refused for a connect, as for a created container."""
        event = f"docker.network.{action}"
        data = body if isinstance(body, dict) else {}
        shown = str(network_id)[:255]
        direction = "to" if action == "connect" else "from"
        await self._refusing(caller, host_name, event, "network", shown, f"{action} a container {direction} network {shown}", {}, self.assert_writable)
        container_ref = data.get("container")
        if not isinstance(container_ref, str) or not container_ref.strip():
            raise DockerError(400, "container must be a container name or id")
        aliases: Optional[list[str]] = None
        if action == "connect" and data.get("aliases") is not None:
            given = data["aliases"]
            if not isinstance(given, list) or len(given) > 20 or any(not isinstance(a, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", a) for a in given):
                raise DockerError(400, "aliases must be a list of up to 20 names (letters, digits, _ . -)")
            aliases = given
        if action == "disconnect" and data.get("force") is not None and not isinstance(data.get("force"), bool):
            raise DockerError(400, "force must be true or false")
        h = self.host(host_name)
        assert_path_name("network", network_id)
        raw = await h.client.json("GET", f"/networks/{encode_component(network_id)}")
        network = js_str(raw["Name"])
        container = self._map(self._resolve_in(await self._raw_containers(h), container_ref))
        details = f"{action} container {container['name']} {direction} network {network}"
        force = data.get("force") is True
        properties: dict[str, Any] = {"network": network, "container": container["name"]}
        if aliases:
            properties["aliases"] = aliases
        if action == "disconnect":
            properties["force"] = force

        def rules_check() -> None:
            if network in BUILTIN_NETWORKS and network != "bridge":
                raise DockerError(409, f"{network} is a built-in network")
            self._assert_not_protected(container)
            self._assert_not_locked(h.name, container)
            if action == "connect" and self.settings.allow_privileged is not True:
                self._refuse_network_driver(network, js_str(raw.get("Driver") if raw.get("Driver") is not None else ""))

        await self._refusing(caller, h.name, event, "network", network, details, properties, rules_check)
        if action == "connect":
            request_body: dict[str, Any] = {"Container": container["id"], **({"EndpointConfig": {"Aliases": aliases}} if aliases else {})}
        else:
            request_body = {"Container": container["id"], "Force": force}
        await self._audited(caller, h.name, event, "network", network, details, properties, lambda: h.client.request("POST", f"/networks/{raw['Id']}/{action}", body=request_body))
        return {"ok": True}

    async def remove_network(self, host_name: Optional[str], network_id: str, caller: Caller = None) -> dict[str, Any]:
        await self._refusing(
            caller, host_name, "docker.network.remove", "network", network_id, f"remove network {network_id}", {"network": network_id}, self.assert_writable,
        )
        h = self.host(host_name)
        assert_path_name("network", network_id)
        raw = await h.client.json("GET", f"/networks/{encode_component(network_id)}")
        name = js_str(raw["Name"])
        if name in BUILTIN_NETWORKS:
            raise DockerError(409, f"{name} is a built-in network")
        await self._audited(
            caller, h.name, "docker.network.remove", "network", name, f"remove network {name}", {"network": name},
            lambda: h.client.request("DELETE", f"/networks/{raw['Id']}"),
        )
        return {"ok": True}

    async def prune_networks(self, host_name: Optional[str] = None, caller: Caller = None) -> dict[str, Any]:
        await self._refusing(
            caller, host_name, "docker.networks.prune", "networks", "unused", "prune unused networks", {}, self.assert_writable,
        )
        h = self.host(host_name)

        async def run() -> dict[str, Any]:
            # Not the engine's prune: it would remove the networks of hidden and protected containers too
            networks, containers = await asyncio.gather(h.client.json("GET", "/networks"), self._all_raw_containers(h))
            in_use: set[str] = set()
            kept: set[str] = set()
            for c in containers:
                nets = (c.get("NetworkSettings") or {}).get("Networks") or {}
                names = list(nets.keys())
                mode = (c.get("HostConfig") or {}).get("NetworkMode")
                if mode:
                    names.append(js_str(mode))
                ids = [js_str((n or {}).get("NetworkID") or "") for n in nets.values()]
                labels = c.get("Labels") or {}
                guarded = self.is_hidden(container_name(c), labels) or self.is_protected(container_name(c), labels)
                for k in names + ids:
                    if guarded:
                        kept.add(k)
                    if c.get("State") in ("running", "paused", "restarting"):
                        in_use.add(k)
            removed: list[str] = []
            for n in _sorted([x for x in (networks or []) if js_str(x.get("Name")) not in BUILTIN_NETWORKS], lambda x: js_str(x.get("Name"))):
                if any(k in in_use or k in kept for k in (js_str(n.get("Name")), js_str(n.get("Id")))):
                    continue
                try:
                    await h.client.request("DELETE", f"/networks/{n['Id']}")
                    removed.append(js_str(n["Name"]))
                except Exception as err:  # noqa: BLE001
                    if not isinstance(err, DockerError) or err.status != 404:
                        self._log.warning("docker: prune skipped network %s: %s", n.get("Name"), _message(err))
            return {"removed": removed}

        return await self._audited(
            caller, h.name, "docker.networks.prune", "networks", "unused", "prune unused networks", {}, run, lambda r: {"removed": len(r["removed"])},
        )
