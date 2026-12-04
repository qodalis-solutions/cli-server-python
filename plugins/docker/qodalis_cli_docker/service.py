"""All the logic of the Docker plugin: hosts, the hide / protect / read-only rules, container references and the shapes
of the contract.  The REST routes, the terminal commands, the exec socket and the MCP tools all call it, so the rules
hold for each of them."""

from __future__ import annotations

import asyncio
import codecs
import json
import logging
import math
import os
import re
import stat
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional, Union

from .engine import DockerError, DockerHostConfig, EngineClient, EngineUpgrade, encode_component
from .settings import DockerSettings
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
COMPOSE_FILE_CAP = 256 * 1024
CONTAINER_ACTIONS = ("start", "stop", "restart", "kill", "pause", "unpause")
_RESOURCE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,254}$")

logger = logging.getLogger("qcli.plugin.docker")



@dataclass
class DockerCaller:
    """Who asks: the audit log and the operations say who did it; ``signed_in`` feeds the sign-in rule."""

    name: Optional[str] = None
    signed_in: bool = False


# a plain string is the name of a signed-in user
Caller = Union[DockerCaller, str, None]
UNPROTECTED_TEXT = "the Docker plugin needs a protected server (sign-in); see its allowUnprotected setting"
MAX_RUNNING_OPERATIONS = 5
MAX_STATS_IDS = 100
STATS_AT_A_TIME = 10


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


def read_compose_file(path: str, roots: list[str], max_bytes: int) -> Optional[str]:
    """A compose file that may be shown: an absolute path ending in .yml/.yaml whose real path lies under the real path
    of one of ``roots``, a regular file of at most ``max_bytes`` bytes (checked on the open file, which is read for at
    most that many bytes).  Anything else is ``None``, without an error: the label that names the file is written by
    whoever created the container."""
    if not isinstance(path, str) or not os.path.isabs(path) or not re.search(r"\.ya?ml$", path, re.IGNORECASE):
        return None
    try:
        real = os.path.realpath(path)
        if not re.search(r"\.ya?ml$", real, re.IGNORECASE):
            return None
        inside = False
        for root in roots:
            if not isinstance(root, str) or not os.path.isabs(root):
                continue
            try:
                r = os.path.realpath(root)
            except OSError:
                continue
            if not os.path.exists(r):
                continue
            if real == r or real.startswith(r if r.endswith(os.sep) else r + os.sep):
                inside = True
                break
        if not inside:
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(real, flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
                return None
            data = b""
            while len(data) < max_bytes:
                chunk = os.read(fd, max_bytes - len(data))
                if not chunk:
                    break
                data += chunk
            return data.decode("utf-8", errors="replace")
        finally:
            os.close(fd)
    except OSError:
        return None


class HostContext:
    def __init__(self, name: str, client: EngineClient) -> None:
        self.name = name
        self.client = client


class OperationRecord:
    def __init__(self, op: dict[str, Any]) -> None:
        self.op = op
        self.done: "asyncio.Future[None]" = asyncio.get_running_loop().create_future()
        self.last_progress_event = 0.0
        self.task: Optional["asyncio.Task[None]"] = None


class DockerService:
    """The Docker plugin's service."""

    def __init__(
        self, settings: Callable[[], DockerSettings], *, audit: Optional[AuditFn] = None, publish: Optional[PublishFn] = None,
        log: Optional[logging.Logger] = None, now: Optional[Callable[[], datetime]] = None,
        new_id: Optional[Callable[[], str]] = None, stats_gap_seconds: Optional[float] = None,
        pull_silence_seconds: Optional[float] = None,
    ) -> None:
        self._settings = settings
        self._audit = audit
        self._publish = publish
        self._log = log or logger
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._new_id = new_id or (lambda: str(uuid.uuid4()))
        self._stats_gap = 1.0 if stats_gap_seconds is None else stats_gap_seconds
        self._pull_silence = 120.0 if pull_silence_seconds is None else pull_silence_seconds
        self._clients: dict[str, tuple[Any, EngineClient]] = {}
        self._operations: list[OperationRecord] = []
        self._warned: set[str] = set()
        self._tasks: set["asyncio.Task[Any]"] = set()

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
        return result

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
        return client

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
        return map_container(raw, self.is_protected(container_name(raw), raw.get("Labels") or {}))

    def assert_caller(self, caller: Caller) -> None:
        """The sign-in rule: the socket is root-equivalent, so unless ``allowUnprotected`` is on a call without a
        signed-in caller (a server that is not protected) is refused: 403 with :data:`UNPROTECTED_TEXT`.  Every entry
        (routes, commands, the socket, MCP tools) calls it once per call."""
        if self.settings.allow_unprotected is True or as_caller(caller).signed_in:
            return
        raise DockerError(403, UNPROTECTED_TEXT)

    def assert_writable(self) -> None:
        """403 while read-only."""
        if self.read_only:
            raise DockerError(403, "the Docker plugin is read-only")

    @staticmethod
    def _assert_not_protected(container: dict[str, Any]) -> None:
        if container["protected"]:
            raise DockerError(409, f"container {container['name']} is protected")

    # -- audit ------------------------------------------------------------------------------------------------------

    async def _audited(
        self, caller: Caller, host: str, event: str, kind: str, name: str, details: str, properties: dict[str, Any],
        run: Callable[[], Awaitable[Any]], extra: Optional[Callable[[Any], dict[str, Any]]] = None,
    ) -> Any:
        """Runs a change and records it: the entry on success, with ``properties.error`` on failure (the error re-raised)."""

        async def record(props: dict[str, Any], text: str) -> None:
            if self._audit is None:
                return
            user = as_caller(caller).name or "anonymous"
            try:
                await self._audit({
                    "event": event, "username": user, "actor": user, "target": f"docker:{host}/{kind}/{name}",
                    "details": text, "properties": {"host": host, **props},
                })
            except Exception as err:  # noqa: BLE001 - the audit log is best effort
                self._log.warning("docker: audit failed: %s", _message(err))

        try:
            result = await run()
        except asyncio.CancelledError:
            raise
        except Exception as err:
            await record({**properties, "error": _message(err)}, f"{details} (failed: {_message(err)})")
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

    @staticmethod
    def _map_event(raw: dict[str, Any]) -> dict[str, Any]:
        actor = raw.get("Actor") or {}
        attributes = {k: js_str(v) for k, v in (actor.get("Attributes") or {}).items()}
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
                events = [e for e in self._parse_events("\n".join(parts)) if not self._is_hidden_event(e, hidden)]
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
            {"container": container["name"], "id": container["shortId"]}, lambda: self._assert_not_protected(container),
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
            {"container": container["name"], "id": container["shortId"]}, lambda: self._assert_not_protected(container),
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
        stopped = [c for c in await self._raw_containers(h, True, True) if c.get("State") in ("exited", "dead", "created") and not self._map(c)["protected"]]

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
            {"container": container["name"], "command": data["command"]}, lambda: self._assert_not_protected(container),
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
            {"container": container["name"]}, lambda: self._assert_not_protected(container),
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
        h = self.host(host_name)
        container = self._map(await self._resolve(h, ref))
        await self._refusing(
            caller, h.name, "docker.exec.session", "container", container["name"], f"interactive session in {container['name']}",
            {"container": container["name"]}, lambda: self._assert_not_protected(container),
        )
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

    def operations(self) -> dict[str, Any]:
        return {"operations": [dict(r.op) for r in reversed(self._operations[-MAX_OPERATIONS:])]}

    def operation(self, op_id: str) -> dict[str, Any]:
        record = next((r for r in self._operations if r.op["id"] == op_id), None)
        if record is None:
            raise DockerError(404, f"no such operation: {op_id}")
        return {"operation": dict(record.op)}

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
    ) -> dict[str, Any]:
        if len([r for r in self._operations if r.op["state"] == "running"]) >= MAX_RUNNING_OPERATIONS:
            raise DockerError(409, f"too many operations are running ({MAX_RUNNING_OPERATIONS} at most)")
        op: dict[str, Any] = {"id": self._new_id(), "kind": kind, "title": title, "state": "running", "startedAt": self._iso(), "progress": None}
        if as_caller(caller).name:
            op["user"] = as_caller(caller).name
        op["host"] = host
        record = OperationRecord(op)

        async def publish() -> None:
            try:
                if self._publish is not None:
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
            del self._operations[:len(self._operations) - MAX_OPERATIONS]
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
        stream = await h.client.stream("POST", "/images/create", query=query, timeout=60)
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

    # -- stacks -----------------------------------------------------------------------------------------------------

    @staticmethod
    def _stack_of(name: str, containers: list[dict[str, Any]]) -> dict[str, Any]:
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
            "configFiles": [s.strip() for s in files.split(",") if s.strip()],
        }

    async def stacks(self, host_name: Optional[str] = None) -> dict[str, Any]:
        h = self.host(host_name)
        containers = [self._map(c) for c in await self._raw_containers(h)]
        groups: dict[str, list[dict[str, Any]]] = {}
        for c in containers:
            if c["stack"]:
                groups.setdefault(c["stack"], []).append(c)
        stacks = [self._stack_of(name, items) for name, items in groups.items()]
        return {"host": h.name, "stacks": _sorted(stacks, lambda s: s["name"])}

    async def _stack_containers(self, h: HostContext, name: str) -> list[dict[str, Any]]:
        containers = [c for c in (self._map(r) for r in await self._raw_containers(h)) if c["stack"] == name]
        if not containers:
            raise DockerError(404, f"no such stack: {name}")
        return _sorted(containers, lambda c: c["name"])

    async def stack(self, host_name: Optional[str], name: str) -> dict[str, Any]:
        h = self.host(host_name)
        containers = await self._stack_containers(h, name)
        stack = self._stack_of(name, containers)
        compose_file = None
        path = stack["configFiles"][0] if stack["configFiles"] else None
        roots = self.settings.compose_roots if isinstance(self.settings.compose_roots, list) else []
        if path and h.client.is_unix_socket and roots:
            content = read_compose_file(path, roots, COMPOSE_FILE_CAP)
            if content is not None:
                compose_file = {"path": path, "content": content}
        return {"host": h.name, "stack": stack, "containers": containers, "composeFile": compose_file}

    async def stack_action(self, host_name: Optional[str], name: str, action: str, caller: Caller = None) -> dict[str, Any]:
        await self._refusing(
            caller, host_name, f"docker.stack.{action}", "stack", name, f"{action} stack {name}", {"stack": name}, self.assert_writable,
        )
        h = self.host(host_name)
        containers = await self._stack_containers(h, name)

        async def one(c: dict[str, Any]) -> dict[str, Any]:
            if c["protected"]:
                return {"container": c["name"], "ok": False, "error": f"container {c['name']} is protected"}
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

    async def stack_down(self, host_name: Optional[str], name: str, caller: Caller = None) -> dict[str, Any]:
        await self._refusing(
            caller, host_name, "docker.stack.down", "stack", name, f"take down stack {name}", {"stack": name}, self.assert_writable,
        )
        h = self.host(host_name)
        containers = await self._stack_containers(h, name)
        blocked = next((c for c in containers if c["protected"]), None)

        def check_protected() -> None:
            if blocked:
                raise DockerError(409, f"container {blocked['name']} is protected")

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
        raw, used = await asyncio.gather(h.client.json("GET", f"/volumes/{encode_component(name)}"), self._volumes_in_use(h))
        return {"host": h.name, "volume": self._map_volume(raw, used)}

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

    async def remove_network(self, host_name: Optional[str], network_id: str, caller: Caller = None) -> dict[str, Any]:
        await self._refusing(
            caller, host_name, "docker.network.remove", "network", network_id, f"remove network {network_id}", {"network": network_id}, self.assert_writable,
        )
        h = self.host(host_name)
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
