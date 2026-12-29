"""The mounts of the vault (spec 1b.8): folders bound to external backends (HashiCorp Vault, AWS Secrets Manager, Azure Key Vault).

A mount reads its backend's secrets into the memory of the vault at start and every ``refreshSeconds`` (and on demand); what it holds is never written to a
file.  While the backend cannot be reached the last values are served, marked stale, until ``maxStaleSeconds`` after the last good read.  Its configuration
lives in a store like the connections', its credentials as managed secrets.  Mount records are plain dicts with the camelCase keys of the stored form."""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field as _field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional, Union

from qodalis_cli_server_abstractions import (
    CLI_SECRET_SEGMENT_PATTERN,
    CliSecretBackendItem,
    CliSecretBackendVersion,
    CliSecretError,
    CliSecretMountError,
    ICliSecretBackend,
    ICliSecretMountStore,
    is_valid_secret_name,
)
from qodalis_cli_server_abstractions.config import is_cli_config_secret_ref, validate_cli_config_value

from ..connections.connection_probe import scrub_message
from .secret_references import ENDPOINT_CHANGED, secrets_to_enter_again
from .secret_types import SecretContent, build_secret_content

MOUNT_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
MOUNT_DEFAULT_REFRESH_SECONDS = 300
MOUNT_MIN_REFRESH_SECONDS = 30
MOUNT_MAX_REFRESH_SECONDS = 86_400
MOUNT_DEFAULT_MAX_STALE_SECONDS = 86_400
MOUNT_MIN_MAX_STALE_SECONDS = 60
MOUNT_MAX_MAX_STALE_SECONDS = 2_592_000


def mount_secret_name(id: str, key: str) -> str:  # noqa: A002
    """The name of the managed secret that holds a secret field of a mount."""
    return f"mount:{id}:{key}"


_SAFE = re.compile(r"[A-Za-z0-9._-]")


def mounted_name(mount_path: str, from_: str) -> Optional[str]:
    """The vault name of a backend's secret (fixture ``mountNames``): the backend's name is split on ``/``, empty segments dropped, a character outside
    ``[A-Za-z0-9._-]`` (a code point) becomes ``_``, ``-``, ``.`` and ``..`` become ``_``, a segment is cut to 64; the result sits under the mount's path.
    ``None`` when nothing is left or the full name is not a valid secret name."""
    segments: list[str] = []
    for raw in str(from_).split("/"):
        if raw == "":
            continue
        seg = "".join(ch if _SAFE.fullmatch(ch) else "_" for ch in raw)
        if seg in ("-", ".", ".."):
            seg = "_"
        segments.append(seg[:64])
    if not segments:
        return None
    full = f"{mount_path}/{'/'.join(segments)}"
    return full if is_valid_secret_name(full) else None


def _code_unit_key(text: str) -> bytes:
    """Sorts as JavaScript's default sort does: by UTF-16 code unit."""
    return text.encode("utf-16-be", "surrogatepass")


def map_mounted_names(mount_path: str, names: list[str]) -> dict[str, Any]:
    """The names a backend lists, mapped: the first of two that give the same vault name (backend names in code unit order) is kept.
    ``{"kept": [{"name", "from"}], "skipped": [backend name]}``."""
    kept: list[dict[str, str]] = []
    skipped: list[str] = []
    taken: set[str] = set()
    for from_ in sorted(names, key=_code_unit_key):
        name = mounted_name(mount_path, from_)
        if name is None or name in taken:
            skipped.append(from_)
            continue
        taken.add(name)
        kept.append({"name": name, "from": from_})
    return {"kept": kept, "skipped": skipped}


def mount_path_problem(path: Any) -> Optional[str]:
    """Why a path cannot be a mount's, or ``None``: 1 to 7 segments of a name (a secret needs at least one more), at most 150 characters."""
    message = "a mount path is a folder of 1 to 7 segments of letters, digits and _ . - (at most 64 characters each)"
    if not isinstance(path, str) or path == "" or len(path) > 150:
        return message
    parts = path.split("/")
    if len(parts) > 7 or not all(CLI_SECRET_SEGMENT_PATTERN.match(p) and p not in ("-", ".", "..") for p in parts):
        return message
    return None


def _text(v: Any) -> str:
    return v if isinstance(v, str) else "" if v is None else str(v)


def _is_empty(v: Any) -> bool:
    return v is None or (isinstance(v, str) and v.strip() == "") or (isinstance(v, list) and len(v) == 0)


def _iso(ms: float) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass
class _Cached:
    from_: str
    item: CliSecretBackendItem
    content: SecretContent
    first_seen: float
    changed_at: float


@dataclass
class _Runtime:
    record: dict[str, Any]
    origin: str
    #: Code and plugin mounts: the settings as given (a secret field as text or a ``{ secretRef }``), kept in memory only.
    external: Optional[dict[str, Any]] = None
    client: Any = None
    timer: Optional["asyncio.Task[None]"] = None
    refreshing: Optional["asyncio.Future[None]"] = None
    attempt_at: Optional[float] = None
    attempt_ok: Optional[bool] = None
    success_at: Optional[float] = None
    error: Optional[str] = None
    cache: dict[str, _Cached] = _field(default_factory=dict)
    skipped: int = 0
    reported: Optional[str] = None


class SecretMounts:
    """See the module's text.  ``backends()`` are the backends installed now (plugins add theirs as they start); ``now()`` the clock in ms; a call to a backend
    that takes longer than ``timeout_ms`` fails (default 10000); ``publish(id, change)`` tells the other copies a mount's configuration changed;
    ``on_state(info, previous)`` is called when a mount's state changed (the health list and the notification); ``sleep`` is how the refresh timers wait
    (tests replace it)."""

    def __init__(
        self,
        secrets: Any,
        store: ICliSecretMountStore,
        backends: Callable[[], list[ICliSecretBackend]],
        logger: Any,
        now: Optional[Callable[[], float]] = None,
        timeout_ms: Optional[int] = None,
        publish: Optional[Callable[[str, str], None]] = None,
        on_state: Optional[Callable[[dict[str, Any], Optional[str]], None]] = None,
        sleep: Optional[Callable[[float], Awaitable[None]]] = None,
    ) -> None:
        self._secrets = secrets
        self._store = store
        self._backends = backends
        self._logger = logger
        self._clock = now
        self._timeout_ms = timeout_ms
        self._publish = publish
        self._on_state = on_state
        self._sleep = sleep or asyncio.sleep
        self._runtimes: dict[str, _Runtime] = {}
        self._meta: dict[str, dict[str, Any]] = {}
        self._queue: "asyncio.Lock | None" = None
        self._last_stamp = 0.0
        self._started = False
        secrets.attach_mounts(self)
        secrets.add_usage_provider(lambda name: self.secret_usage(name))

        async def rewrite(renames: dict[str, str]) -> dict[str, Any]:
            return {"kind": "mounts", **(await self.rewrite_secret_refs(renames))}

        secrets.add_rename_rewriter(rewrite)

    # --- helpers ------------------------------------------------------------------------------------------------------------------------------------

    def _now(self) -> float:
        return self._clock() if self._clock is not None else time.time() * 1000

    def _stamp(self) -> str:
        t = max(self._now(), self._last_stamp + 1)
        self._last_stamp = t
        return _iso(t)

    async def _write(self, fn: Callable[[], Awaitable[Any]]) -> Any:
        if self._queue is None:
            self._queue = asyncio.Lock()
        async with self._queue:
            return await fn()

    def _limit_ms(self) -> int:
        return self._timeout_ms or 10_000

    async def _timed(self, awaitable: Awaitable[Any], what: str) -> Any:
        limit = self._limit_ms()
        try:
            return await asyncio.wait_for(awaitable, limit / 1000)
        except asyncio.TimeoutError:
            raise Exception(f"{what} timed out after {limit} ms") from None

    # --- life cycle ---------------------------------------------------------------------------------------------------------------------------------

    async def start(self) -> None:
        """Loads the stored mounts and reads each of them once (a backend that cannot be reached leaves its mount in error; the server still starts)."""
        self._started = True
        doc = await self._store.load()
        self._meta = doc["meta"]
        for record in doc["items"]:
            self._add(record, "stored")
        await asyncio.gather(*(self.refresh_runtime(r) for r in list(self._runtimes.values()) if r.origin == "stored"), return_exceptions=True)

    def stop(self) -> None:
        """Stops the timers; what the mounts hold stays served until its age runs out."""
        for rt in self._runtimes.values():
            self._unschedule(rt)

    async def reload(self) -> None:
        """Reads the store again (a change by another copy) and what it holds that this copy lacks."""
        doc = await self._store.load()
        self._meta = doc["meta"]
        seen: set[str] = set()
        for record in doc["items"]:
            seen.add(record["id"])
            rt = self._runtimes.get(record["id"])
            if rt is not None and rt.origin == "stored" and rt.record.get("version") == record.get("version"):
                continue
            if rt is not None:
                self._drop(rt, False)
            added = self._add(record, "stored")
            asyncio.ensure_future(self._quiet(added))
        for rt in list(self._runtimes.values()):
            if rt.origin == "stored" and rt.record["id"] not in seen:
                self._drop(rt, True)

    async def _quiet(self, rt: _Runtime) -> None:
        try:
            await self.refresh_runtime(rt)
        except Exception:  # noqa: BLE001
            pass

    async def backends_changed(self) -> None:
        """A backend was added (a plugin started): the mounts that waited for it read now."""
        await asyncio.gather(*(self.refresh_runtime(r) for r in list(self._runtimes.values()) if r.attempt_ok is False or r.attempt_at is None), return_exceptions=True)

    def _add(self, record: dict[str, Any], origin: str, external: Optional[dict[str, Any]] = None) -> _Runtime:
        rt = _Runtime(record=record, origin=origin, external=external)
        self._runtimes[record["id"]] = rt
        self._schedule(rt)
        return rt

    def _schedule(self, rt: _Runtime) -> None:
        self._unschedule(rt)
        if not self._started:
            return

        async def loop() -> None:
            while True:
                await self._sleep(rt.record["refreshSeconds"])
                try:
                    await self.refresh_runtime(rt)
                except Exception:  # noqa: BLE001
                    pass

        rt.timer = asyncio.ensure_future(loop())

    @staticmethod
    def _unschedule(rt: _Runtime) -> None:
        if rt.timer is not None:
            rt.timer.cancel()
        rt.timer = None

    def _dispose(self, rt: _Runtime) -> None:
        client, rt.client = rt.client, None
        dispose = getattr(client, "dispose", None)
        if dispose is not None:
            async def run() -> None:
                try:
                    result = dispose()
                    if asyncio.iscoroutine(result):
                        await result
                except Exception:  # noqa: BLE001
                    pass

            asyncio.ensure_future(run())

    def _drop(self, rt: _Runtime, forget: bool) -> None:
        self._unschedule(rt)
        self._dispose(rt)
        self._runtimes.pop(rt.record["id"], None)
        if forget:
            self._secrets.clear_mounted(rt.record["id"])

    # --- reading the backend -----------------------------------------------------------------------------------------------------------------------

    def _backend(self, id: Any) -> Optional[ICliSecretBackend]:  # noqa: A002
        return next((b for b in self._backends() if b.id == id), None)

    def _settings_of(self, rt: _Runtime, backend: ICliSecretBackend) -> tuple[dict[str, Any], list[str]]:
        """The settings of a mount as the backend takes them: defaults filled, the secret fields resolved from their managed secrets or references."""
        settings: dict[str, Any] = {}
        secret_values: list[str] = []
        for f in backend.settings:
            if f.type == "secret":
                value: Optional[str] = None
                if rt.external is not None:
                    raw = rt.external.get(f.key)
                    value = self._secrets.get_sync(raw["secretRef"]) if is_cli_config_secret_ref(raw) else raw if isinstance(raw, str) else None
                else:
                    own = rt.record["secrets"].get(f.key)
                    if own is not None:
                        value = self._secrets.get_sync(own.get("secretRef") or mount_secret_name(rt.record["id"], f.key))
                if value is not None:
                    settings[f.key] = value
                    secret_values.append(value)
                continue
            given = rt.external.get(f.key) if rt.external is not None else rt.record["settings"].get(f.key)
            value = given if given is not None and not is_cli_config_secret_ref(given) else f.default
            if value is not None:
                settings[f.key] = value
        return settings, secret_values

    def _client_of(self, rt: _Runtime, backend: ICliSecretBackend) -> tuple[Any, list[str]]:
        from qodalis_cli_server_abstractions import CliSecretBackendContext

        settings, secret_values = self._settings_of(rt, backend)
        if rt.client is None:
            rt.client = backend.connect(settings, CliSecretBackendContext(mount=rt.record["id"], read_only=bool(rt.record["readOnly"]), timeout_ms=self._limit_ms(), logger=self._logger))
        return rt.client, secret_values

    def _secret_values_of(self, rt: _Runtime) -> list[str]:
        backend = self._backend(rt.record["backend"])
        return self._settings_of(rt, backend)[1] if backend is not None else []

    def _scrub(self, rt: _Runtime, err: Any) -> str:
        raw = str(err)
        return scrub_message(raw or "the backend did not answer", self._secret_values_of(rt))[:500]

    @staticmethod
    def _content_of(item: CliSecretBackendItem) -> Optional[SecretContent]:
        """Checks and builds what the vault holds of an item; ``None`` when it cannot be one."""
        type_ = item.type or ("keyvalue" if item.fields else "text")
        try:
            return build_secret_content(type_, {"value": item.value or ""} if type_ == "text" else (item.fields or {}))
        except Exception:  # noqa: BLE001
            return None

    def refresh_runtime(self, rt: _Runtime) -> "asyncio.Future[None]":
        if rt.refreshing is not None:
            return rt.refreshing

        async def run() -> None:
            try:
                await self._attempt(rt)
            finally:
                rt.refreshing = None

        rt.refreshing = asyncio.ensure_future(run())
        return rt.refreshing

    async def _attempt(self, rt: _Runtime) -> None:
        try:
            backend = self._backend(rt.record["backend"])
            if backend is None:
                raise Exception(f"the backend {rt.record['backend']} is not installed")
            client, _ = self._client_of(rt, backend)
            listed: list[CliSecretBackendItem] = await self._timed(client.list(""), "listing the secrets")
            mapped = map_mounted_names(rt.record["path"], [i.name for i in listed])
            kept, skipped = mapped["kept"], mapped["skipped"]
            by_from = {i.name: i for i in listed}
            nxt: dict[str, _Cached] = {}
            bad = 0
            now = self._now()

            async def read(entry: dict[str, str]) -> None:
                nonlocal bad
                name, from_ = entry["name"], entry["from"]
                item = by_from[from_]
                if item.value is None and item.fields is None:
                    item = (await self._timed(client.get(from_), f"reading {from_}")) or item
                content = self._content_of(item)
                if content is None:
                    bad += 1
                    return
                prev = rt.cache.get(name)
                nxt[name] = _Cached(from_, item, content, prev.first_seen if prev else now, prev.changed_at if prev and prev.content.sealed == content.sealed else now)

            for i in range(0, len(kept), 8):
                await asyncio.gather(*(read(e) for e in kept[i:i + 8]))
            # Keep the order of the listing (the gather finishes in any order)
            rt.cache = {e["name"]: nxt[e["name"]] for e in kept if e["name"] in nxt}
            rt.skipped = len(skipped) + bad
            rt.success_at = self._now()
            rt.attempt_ok = True
            rt.error = None
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            rt.attempt_ok = False
            rt.error = self._scrub(rt, err)
            # A client that failed may hold a dead session: the next try connects again
            self._dispose(rt)
            self._logger.warning(f"secrets: the mount {rt.record['id']} could not be read: {rt.error}")
        rt.attempt_at = self._now()
        self._sync(rt)
        self._report(rt)

    def _sync(self, rt: _Runtime) -> None:
        """Hands what the mount holds to the vault."""
        from .cli_secrets import SecretMountedEntry

        path = rt.record["path"]
        entries: list[SecretMountedEntry] = []
        for name, c in rt.cache.items():
            meta = self._meta.get(name) or {}
            entries.append(SecretMountedEntry(
                name=name, type=c.content.type, sealed=c.content.sealed, field_names=list(c.content.field_names), certificate=c.content.certificate, file=c.content.file,
                version=c.item.version or 1, created_at=c.item.created_at or _iso(c.first_seen), updated_at=c.item.updated_at or _iso(c.changed_at),
                rotated_at=c.item.updated_at or _iso(c.changed_at), backend_expires_at=c.item.expires_at, backend_description=c.item.description, meta=meta,
            ))
        # Local metadata of a secret the backend no longer has: kept, listed as missing
        if rt.success_at is not None:
            for name, meta in self._meta.items():
                if name.startswith(f"{path}/") and name not in rt.cache:
                    at = _iso(rt.success_at)
                    entries.append(SecretMountedEntry(name=name, type="text", field_names=[], version=1, created_at=at, updated_at=at, rotated_at=at, meta=meta, missing=True))
        self._secrets.set_mounted(rt.record["id"], entries)

    def _report(self, rt: _Runtime) -> None:
        info = self._info_of(rt)
        previous = rt.reported
        if previous == info["state"]:
            return
        rt.reported = info["state"]
        try:
            if self._on_state is not None:
                self._on_state(info, previous)
        except Exception as err:  # noqa: BLE001
            self._logger.warning(f"secrets: a mount state listener failed: {err}")

    # --- state --------------------------------------------------------------------------------------------------------------------------------------

    def _state_of(self, rt: _Runtime) -> dict[str, Any]:
        if rt.success_at is None:
            return {"state": "pending" if rt.attempt_at is None else "error", "serving": False, "stale": False}
        too_old = self._now() - rt.success_at > rt.record["maxStaleSeconds"] * 1000
        if too_old:
            return {"state": "error", "serving": False, "stale": True}
        if rt.attempt_ok is False:
            return {"state": "stale", "serving": True, "stale": True}
        return {"state": "ok", "serving": True, "stale": False}

    def _writable_of(self, rt: _Runtime) -> bool:
        backend = self._backend(rt.record["backend"])
        return not rt.record["readOnly"] and backend is not None and backend.capabilities.write is True

    # --- the vault's side (SecretMountHost) ---------------------------------------------------------------------------------------------------------

    def mount_at(self, name: str) -> Optional[str]:
        """The mount a name sits in (or is the path of)."""
        for rt in self._runtimes.values():
            if name == rt.record["path"] or name.startswith(f"{rt.record['path']}/"):
                return rt.record["id"]
        return None

    def overlapping(self, path: str) -> list[str]:
        """The mounts whose path is ``path``, inside it or above it."""
        return [
            r.record["id"] for r in self._runtimes.values()
            if r.record["path"] == path or r.record["path"].startswith(f"{path}/") or path.startswith(f"{r.record['path']}/")
        ]

    def paths(self) -> list[dict[str, str]]:
        return [{"id": r.record["id"], "path": r.record["path"]} for r in self._runtimes.values()]

    def status(self, id: str) -> Optional[dict[str, Any]]:  # noqa: A002
        """What the vault needs to know of a mount on every read."""
        rt = self._runtimes.get(id)
        if rt is None:
            return None
        s = self._state_of(rt)
        backend = self._backend(rt.record["backend"])
        writable = self._writable_of(rt)
        return {"serving": s["serving"], "stale": s["stale"], "writable": writable, "readOnly": not writable, "versions": backend is not None and backend.capabilities.versions is True}

    def _runtime_of(self, id: str) -> _Runtime:  # noqa: A002
        rt = self._runtimes.get(id)
        if rt is None:
            raise CliSecretMountError("not_found", f"there is no mount {id}")
        return rt

    def _client_for_write(self, rt: _Runtime) -> Any:
        backend = self._backend(rt.record["backend"])
        if backend is None:
            raise CliSecretError("backend", f"the backend {rt.record['backend']} is not installed")
        return self._client_of(rt, backend)[0]

    def _refusal(self, rt: _Runtime, what: str) -> CliSecretError:
        backend = self._backend(rt.record["backend"])
        if rt.record["readOnly"]:
            why = f"the mount {rt.record['id']} is read-only"
        elif backend is None:
            why = f"the backend {rt.record['backend']} is not installed"
        else:
            why = f"{backend.title} cannot {what} here"
        return CliSecretError("mounted", f"{why}: change it in the backend")

    def _backend_error(self, rt: _Runtime, err: Any) -> CliSecretError:
        return CliSecretError("backend", self._scrub(rt, err))

    async def put_secret(self, id: str, name: str, content: dict[str, Any]) -> None:  # noqa: A002
        """Writes a secret to the backend (a new one or a new value) and takes the answer into the cache."""
        rt = self._runtime_of(id)
        if not self._writable_of(rt):
            raise self._refusal(rt, "write")
        cached = rt.cache.get(name)
        from_ = cached.from_ if cached else name[len(rt.record["path"]) + 1:]
        if not from_ or name == rt.record["path"]:
            raise CliSecretError("invalid", f"{name} is the mount itself: a secret has a name below it")
        try:
            client = self._client_for_write(rt)
            put = getattr(client, "put", None)
            if put is None:
                raise self._refusal(rt, "write")
            await self._timed(put(from_, content), f"writing {from_}")
            try:
                written = await self._timed(client.get(from_), f"reading {from_}")
            except Exception:  # noqa: BLE001
                written = None
            item = written or CliSecretBackendItem(
                name=from_, type=content["type"], value=content.get("value"), fields=content.get("fields"), version=((cached.item.version if cached else 0) or 0) + 1,
            )
            built = self._content_of(item)
            if built is None:
                raise Exception("the backend answered with a secret the vault cannot hold")
            now = self._now()
            rt.cache[name] = _Cached(from_, item, built, cached.first_seen if cached else now, now)
        except CliSecretError:
            raise
        except Exception as err:  # noqa: BLE001
            raise self._backend_error(rt, err) from None
        self._sync(rt)

    async def remove_secret(self, id: str, name: str) -> bool:  # noqa: A002
        """Deletes a secret in the backend; a secret the backend no longer has (listed as missing) only loses its local metadata."""
        rt = self._runtime_of(id)
        cached = rt.cache.get(name)
        if cached is not None:
            if not self._writable_of(rt):
                raise self._refusal(rt, "delete")
            try:
                client = self._client_for_write(rt)
                delete = getattr(client, "delete", None)
                if delete is None:
                    raise self._refusal(rt, "delete")
                await self._timed(delete(cached.from_), f"deleting {cached.from_}")
            except CliSecretError:
                raise
            except Exception as err:  # noqa: BLE001
                raise self._backend_error(rt, err) from None
            del rt.cache[name]
        elif name not in self._meta:
            return False
        await self.set_meta(name, None)
        self._sync(rt)
        return True

    async def set_meta(self, name: str, meta: Optional[dict[str, Any]]) -> None:
        """Keeps the dates and the description of a mounted secret here (never in the backend).  ``None`` removes them all."""
        clean = {k: v for k, v in meta.items() if v is not None} if meta else None
        await self._store.put_meta(name, clean if clean else None)
        if clean:
            self._meta[name] = clean
        else:
            self._meta.pop(name, None)
        id_ = self.mount_at(name)
        rt = self._runtimes.get(id_) if id_ else None
        if rt is not None:
            self._sync(rt)

    def meta_of(self, name: str) -> Optional[dict[str, Any]]:
        return self._meta.get(name)

    async def versions_of(self, id: str, name: str) -> list[CliSecretBackendVersion]:  # noqa: A002
        """The versions the backend keeps (a backend that keeps none is a 409 for the caller: see :meth:`status`)."""
        rt = self._runtime_of(id)
        cached = rt.cache.get(name)
        client = self._client_for_write(rt)
        versions = getattr(client, "versions", None)
        if versions is None or cached is None:
            raise self._refusal(rt, "list versions")
        try:
            return await self._timed(versions(cached.from_), "listing versions")
        except Exception as err:  # noqa: BLE001
            raise self._backend_error(rt, err) from None

    async def version_content(self, id: str, name: str, version: int) -> Optional[CliSecretBackendItem]:  # noqa: A002
        rt = self._runtime_of(id)
        cached = rt.cache.get(name)
        client = self._client_for_write(rt)
        get_version = getattr(client, "get_version", None)
        if get_version is None or cached is None:
            raise self._refusal(rt, "read a version")
        try:
            return await self._timed(get_version(cached.from_, version), f"reading version {version}")
        except Exception as err:  # noqa: BLE001
            raise self._backend_error(rt, err) from None

    # --- configuration ------------------------------------------------------------------------------------------------------------------------------

    def backends(self) -> list[dict[str, Any]]:
        out = []
        for b in self._backends():
            entry: dict[str, Any] = {"id": b.id, "title": b.title}
            if b.description:
                entry["description"] = b.description
            entry["capabilities"] = b.capabilities.to_dict()
            entry["settings"] = b.settings
            out.append(entry)
        return out

    def _info_of(self, rt: _Runtime) -> dict[str, Any]:
        backend = self._backend(rt.record["backend"])
        s = self._state_of(rt)
        r = rt.record
        secrets: dict[str, Any] = {}
        for f in (backend.settings if backend else []):
            if f.type != "secret":
                continue
            if rt.external is not None:
                raw = rt.external.get(f.key)
                entry: dict[str, Any] = {"isSet": not _is_empty(raw)}
                if is_cli_config_secret_ref(raw):
                    entry["secretRef"] = raw["secretRef"]
            else:
                own = r["secrets"].get(f.key)
                entry = {"isSet": own is not None}
                if own is not None and own.get("secretRef"):
                    entry["secretRef"] = own["secretRef"]
            secrets[f.key] = entry
        settings: dict[str, Any] = {}
        for f in (backend.settings if backend else []):
            if f.type == "secret":
                continue
            v = rt.external.get(f.key) if rt.external is not None else r["settings"].get(f.key)
            settings[f.key] = v if v is not None else f.default
        info: dict[str, Any] = {"id": r["id"], "path": r["path"], "backend": r["backend"]}
        if backend:
            info["backendTitle"] = backend.title
        if r.get("description"):
            info["description"] = r["description"]
        info.update({
            "origin": rt.origin, "settings": settings, "secrets": secrets, "refreshSeconds": r["refreshSeconds"], "maxStaleSeconds": r["maxStaleSeconds"],
            "writable": self._writable_of(rt), "readOnly": r["readOnly"], "state": s["state"],
        })
        if rt.success_at is not None:
            info["lastRefreshAt"] = _iso(rt.success_at)
        if rt.attempt_at is not None:
            info["lastAttemptAt"] = _iso(rt.attempt_at)
        if rt.error and rt.attempt_ok is False:
            info["lastError"] = rt.error
        info.update({
            "count": len(rt.cache), "skipped": rt.skipped, "capabilities": backend.capabilities.to_dict() if backend else {"write": False, "versions": False, "list": False},
            "version": r["version"], "createdAt": r["createdAt"], "updatedAt": r["updatedAt"],
        })
        if r.get("lastTest"):
            info["lastTest"] = r["lastTest"]
        return info

    def get(self, id: str) -> Optional[dict[str, Any]]:  # noqa: A002
        rt = self._runtimes.get(id)
        return self._info_of(rt) if rt is not None else None

    def list(self, page: Optional[int] = None, size: Optional[int] = None, q: Optional[str] = None) -> dict[str, Any]:
        needle = q.lower() if q else None
        everything = [self._info_of(rt) for rt in self._runtimes.values()]
        everything = [
            m for m in everything
            if not needle or needle in m["id"].lower() or needle in m["path"].lower() or needle in (m.get("description") or "").lower()
        ]
        everything.sort(key=lambda m: m["path"])
        if page is None and size is None:
            return {"items": everything, "total": len(everything)}
        n = size if size is not None else 20
        p = page if page is not None else 1
        return {"items": everything[(p - 1) * n:p * n], "total": len(everything)}

    def summaries(self) -> list[dict[str, Any]]:
        """The page header's view: id, path, backend, state and count."""
        out = []
        for rt in self._runtimes.values():
            i = self._info_of(rt)
            entry: dict[str, Any] = {"id": i["id"], "path": i["path"], "backend": i["backend"], "state": i["state"], "count": i["count"]}
            if self._state_of(rt)["stale"]:
                entry["stale"] = True
            if i.get("lastRefreshAt"):
                entry["lastRefreshAt"] = i["lastRefreshAt"]
            out.append(entry)
        return out

    def secret_usage(self, secret_name: str) -> list[dict[str, Any]]:
        """The mounts that point at a shared secret (the vault's usage of it)."""
        uses: list[dict[str, Any]] = []
        for rt in self._runtimes.values():
            holds = any(own.get("secretRef") == secret_name for own in rt.record["secrets"].values()) or any(
                is_cli_config_secret_ref(v) and v["secretRef"] == secret_name for v in (rt.external or {}).values()
            )
            if holds:
                uses.append({"kind": "mount", "mount": rt.record["id"]})
        return uses

    @staticmethod
    def _invalid(fields: dict[str, str]) -> CliSecretMountError:
        message = "; ".join(f"{k} {p}" for k, p in fields.items())
        return CliSecretMountError("invalid", message or "invalid mount", fields)

    def _ref_problem(self, name: str) -> Optional[str]:
        if "@" in name:
            return f"there is no secret {name}"
        info = self._secrets.describe_sync(name)
        if info is None:
            return f"there is no secret {name}"
        if info.managed:
            return f"{name} is managed by the server and cannot be used by a mount"
        if info.mount:
            return f"{name} is itself in a mount"
        if info.owner is not None:
            return f"{name} belongs to the plugin {info.owner}"
        if not info.readable:
            return f"{name} cannot be read with this server's keys"
        return None

    def _plan(self, backend: ICliSecretBackend, existing: Optional[dict[str, Any]], patch: dict[str, Any]) -> dict[str, Any]:
        """Applies a patch to the settings of a mount and checks the result."""
        errors: dict[str, str] = {}
        settings: dict[str, Any] = dict(existing["settings"]) if existing else {}
        secrets: dict[str, Any] = dict(existing["secrets"]) if existing else {}
        ops: list[dict[str, Any]] = []
        for key, raw in (patch or {}).items():
            f = next((x for x in backend.settings if x.key == key), None)
            if f is None:
                errors[key] = "unknown field"
                continue
            if f.type == "secret":
                if raw is None or raw == "":
                    secrets.pop(key, None)
                    ops.append({"key": key, "op": "clear"})
                elif isinstance(raw, str):
                    problem = validate_cli_config_value(f, raw)
                    if problem:
                        errors[key] = problem
                    else:
                        secrets[key] = {}
                        ops.append({"key": key, "op": "set", "value": raw})
                elif is_cli_config_secret_ref(raw):
                    problem = self._ref_problem(raw["secretRef"])
                    if problem:
                        errors[key] = problem
                    else:
                        secrets[key] = {"secretRef": raw["secretRef"]}
                        ops.append({"key": key, "op": "ref", "ref": raw["secretRef"]})
                else:
                    errors[key] = 'must be text or { "secretRef": "<name>" }'
                continue
            if raw is None or raw == "":
                settings.pop(key, None)
                continue
            if is_cli_config_secret_ref(raw):
                errors[key] = "is not a secret field"
                continue
            problem = validate_cli_config_value(f, raw)
            if problem:
                errors[key] = problem
            else:
                settings[key] = raw
        # The credentials stored with a saved mount are not sent to a new address: the request enters them again
        if existing is not None:
            for key in secrets_to_enter_again(backend.settings, existing["settings"], existing["secrets"], settings, patch or {}):
                errors[key] = ENDPOINT_CHANGED
        for f in backend.settings:
            if f.key in errors or not (f.validation is not None and f.validation.required is True):
                continue
            is_set = (f.key in secrets) if f.type == "secret" else (not _is_empty(settings.get(f.key)) or not _is_empty(f.default))
            if not is_set:
                errors[f.key] = "is required"
        if errors:
            raise self._invalid(errors)
        return {"settings": settings, "secrets": secrets, "ops": ops}

    async def _apply_ops(self, id: str, ops: list[dict[str, Any]]) -> Callable[[], Awaitable[None]]:  # noqa: A002
        vault = self._secrets
        written: list[str] = []

        async def undo() -> None:
            for name in written:
                try:
                    await vault.delete(name)
                except Exception:  # noqa: BLE001
                    pass

        try:
            for op in ops:
                name = mount_secret_name(id, op["key"])
                if op["op"] == "set":
                    from qodalis_cli_server_abstractions import CliSecretSetOptions

                    await vault.set(name, op["value"], CliSecretSetOptions(owner=None, managed=True, description=f"Mount {id}: {op['key']}"))
                    written.append(name)
                elif vault.describe_sync(name) is not None:
                    await vault.delete(name)
        except BaseException:
            await undo()
            raise
        return undo

    def _limits(self, input: dict[str, Any], existing: Optional[dict[str, Any]] = None) -> dict[str, int]:  # noqa: A002
        errors: dict[str, str] = {}

        def whole(v: Any, low: int, high: int, key: str, fallback: int) -> int:
            if v is None:
                return fallback
            ok = isinstance(v, int) and not isinstance(v, bool) or (isinstance(v, float) and v.is_integer())
            if not ok or v < low or v > high:
                errors[key] = f"is a whole number of seconds from {low} to {high}"
                return fallback
            return int(v)

        refresh = whole(input.get("refreshSeconds"), MOUNT_MIN_REFRESH_SECONDS, MOUNT_MAX_REFRESH_SECONDS, "refreshSeconds", existing["refreshSeconds"] if existing else MOUNT_DEFAULT_REFRESH_SECONDS)
        max_stale = whole(input.get("maxStaleSeconds"), MOUNT_MIN_MAX_STALE_SECONDS, MOUNT_MAX_MAX_STALE_SECONDS, "maxStaleSeconds", existing["maxStaleSeconds"] if existing else MOUNT_DEFAULT_MAX_STALE_SECONDS)
        if "maxStaleSeconds" not in errors and max_stale < refresh:
            errors["maxStaleSeconds"] = "cannot be shorter than refreshSeconds"
        if errors:
            raise self._invalid(errors)
        return {"refreshSeconds": refresh, "maxStaleSeconds": max_stale}

    def _check_path(self, path: str, own_id: Optional[str] = None) -> None:
        problem = mount_path_problem(path)
        if problem:
            raise self._invalid({"path": problem})
        for rt in self._runtimes.values():
            if rt.record["id"] == own_id:
                continue
            other = rt.record["path"]
            if other == path or other.startswith(f"{path}/") or path.startswith(f"{other}/"):
                raise CliSecretMountError("overlaps", f"the path {path} overlaps the mount {rt.record['id']} ({other}): mounts do not nest")
        for k in self._secrets.keys_sync():
            if "@" in k:
                continue
            described = self._secrets.describe_sync(k)
            if described is not None and described.mount:
                continue
            if k == path or k.startswith(f"{path}/"):
                raise CliSecretMountError("not_empty", f"the folder {path} already holds secrets of the vault: move them away first")

    def _id_of(self, input: dict[str, Any]) -> str:  # noqa: A002
        id_ = input.get("id")
        if id_ is None:
            id_ = _text(input.get("path")).replace("/", "-")
        if id_ == "test" or not isinstance(id_, str) or not MOUNT_ID_PATTERN.match(id_):
            raise self._invalid({"id": "is reserved (a route)" if id_ == "test" else "is letters, digits and _ . - (1 to 64 characters, starting with a letter or digit)"})
        return id_

    async def create(self, input: dict[str, Any]) -> dict[str, Any]:  # noqa: A002
        async def run() -> _Runtime:
            if not isinstance(input, dict):
                raise self._invalid({"body": "must be an object"})
            path_problem = mount_path_problem(input.get("path"))
            if path_problem:
                raise self._invalid({"path": path_problem})
            id_ = self._id_of(input)
            if id_ in self._runtimes:
                raise CliSecretMountError("exists", f"there is already a mount {id_}")
            backend = self._backend(input.get("backend"))
            if backend is None:
                raise self._invalid({"backend": f"unknown backend {_text(input.get('backend'))}"})
            self._check_path(input["path"])
            limits = self._limits(input)
            if input.get("readOnly") is not None and not isinstance(input["readOnly"], bool):
                raise self._invalid({"readOnly": "must be true or false"})
            if input.get("description") is not None and not isinstance(input["description"], str):
                raise self._invalid({"description": "must be text"})
            plan = self._plan(backend, None, input.get("settings") or {})
            now = self._stamp()
            record: dict[str, Any] = {"id": id_, "path": input["path"], "backend": backend.id}
            if input.get("description"):
                record["description"] = input["description"]
            record.update({"settings": plan["settings"], "secrets": plan["secrets"], **limits, "readOnly": input.get("readOnly") is True, "version": 1, "createdAt": now, "updatedAt": now})
            undo = await self._apply_ops(id_, plan["ops"])
            try:
                await self._store.put_item(record, 0)
            except BaseException as err:
                await undo()
                if isinstance(err, CliSecretMountError) and err.code == "version_conflict":
                    raise CliSecretMountError("exists", f"there is already a mount {id_}") from None
                raise
            rt = self._add(record, "stored")
            if self._publish is not None:
                self._publish(id_, "created")
            return rt

        created: _Runtime = await self._write(run)
        if input.get("deferFirstRefresh") is not True:
            try:
                await self.refresh_runtime(created)
            except Exception:  # noqa: BLE001
                pass
        return self._info_of(created)

    def register_external(self, input: dict[str, Any]) -> None:  # noqa: A002
        """A mount declared in code or by a plugin: in memory only, never stored, read-only for the API.  Its secrets are read at the next refresh (or now, when started)."""
        path_problem = mount_path_problem(input.get("path"))
        if path_problem:
            raise Exception(f"mount {input.get('id')}: {path_problem}")
        id_ = input.get("id")
        if not isinstance(id_, str) or not MOUNT_ID_PATTERN.match(id_):
            raise Exception(f"mount {id_}: not a valid id")
        if id_ in self._runtimes:
            raise Exception(f"there is already a mount {id_}")
        self._check_path(input["path"])
        limits = self._limits(input)
        now = self._stamp()
        record: dict[str, Any] = {"id": id_, "path": input["path"], "backend": input["backend"]}
        if input.get("description"):
            record["description"] = input["description"]
        record.update({"settings": {}, "secrets": {}, **limits, "readOnly": input.get("readOnly") is True, "version": 1, "createdAt": now, "updatedAt": now})
        rt = self._add(record, input.get("origin") or "code", dict(input.get("settings") or {}))
        if self._started:
            asyncio.ensure_future(self._quiet(rt))

    async def update(self, id: str, patch: dict[str, Any], expected_version: int) -> dict[str, Any]:  # noqa: A002
        async def run() -> _Runtime:
            rt = self._runtime_of(id)
            if rt.origin != "stored":
                raise CliSecretMountError("read_only_origin", f"the mount {id} is declared in {'code' if rt.origin == 'code' else 'a plugin'} and cannot be changed here")
            if rt.record["version"] != expected_version:
                raise CliSecretMountError("version_conflict", f"the mount {id} was changed meanwhile")
            backend = self._backend(rt.record["backend"])
            if backend is None:
                raise CliSecretMountError("unavailable", f"the backend {rt.record['backend']} is not installed")
            limits = self._limits(patch, rt.record)
            if patch.get("readOnly") is not None and not isinstance(patch["readOnly"], bool):
                raise self._invalid({"readOnly": "must be true or false"})
            if patch.get("description") is not None and not isinstance(patch["description"], str):
                raise self._invalid({"description": "must be text"})
            plan = self._plan(backend, rt.record, patch.get("settings") or {})
            undo = await self._apply_ops(id, plan["ops"])
            nxt: dict[str, Any] = dict(rt.record)
            if patch.get("description"):
                nxt["description"] = patch["description"]
            nxt.update({
                "settings": plan["settings"], "secrets": plan["secrets"], **limits,
                "readOnly": patch["readOnly"] if patch.get("readOnly") is not None else rt.record["readOnly"], "version": rt.record["version"] + 1, "updatedAt": self._stamp(),
            })
            if patch.get("description") == "":
                nxt.pop("description", None)
            try:
                await self._store.put_item(nxt, rt.record["version"])
            except BaseException:
                await undo()
                raise
            rt.record = nxt
            self._dispose(rt)
            self._schedule(rt)
            if self._publish is not None:
                self._publish(id, "updated")
            return rt

        rt = await self._write(run)
        try:
            await self.refresh_runtime(rt)
        except Exception:  # noqa: BLE001
            pass
        return self._info_of(rt)

    async def delete(self, id: str) -> bool:  # noqa: A002
        async def run() -> bool:
            rt = self._runtimes.get(id)
            if rt is None:
                return False
            if rt.origin != "stored":
                raise CliSecretMountError("read_only_origin", f"the mount {id} is declared in {'code' if rt.origin == 'code' else 'a plugin'} and cannot be removed here")
            await self._store.delete_item(id)
            for key, own in list(rt.record["secrets"].items()):
                name = mount_secret_name(id, key)
                if not own.get("secretRef") and self._secrets.describe_sync(name) is not None:
                    try:
                        await self._secrets.delete(name)
                    except Exception:  # noqa: BLE001
                        pass
            for name in list(self._meta):
                if name.startswith(f"{rt.record['path']}/"):
                    await self._store.put_meta(name, None)
                    del self._meta[name]
            self._drop(rt, True)
            if self._publish is not None:
                self._publish(id, "deleted")
            return True

        return await self._write(run)

    async def refresh(self, id: str) -> dict[str, Any]:  # noqa: A002
        """Reads the mount's backend now (the "Refresh now" of the Console)."""
        rt = self._runtime_of(id)
        await self.refresh_runtime(rt)
        return self._info_of(rt)

    async def test(self, target: Union[str, dict[str, Any]]) -> dict[str, Any]:
        """Tries a backend with settings (not saved yet) or a saved mount: connects, asks its health and counts what it lists.  A message holds no credential.
        ``{backend, settings, id?}``: with an ``id`` the saved settings of that mount fill what is left out (a secret field not sent keeps its stored value)."""
        named: Optional[_Runtime] = None
        if isinstance(target, str):
            named = self._runtime_of(target)
            rt = named
        else:
            backend = self._backend((target or {}).get("backend"))
            if backend is None:
                raise self._invalid({"backend": f"unknown backend {_text((target or {}).get('backend'))}"})
            existing = self._runtimes.get(target["id"]) if target.get("id") else None
            base = existing.record if existing is not None and existing.record["backend"] == backend.id and existing.origin == "stored" else None
            plan = self._plan(backend, base, target.get("settings") or {})
            external: dict[str, Any] = dict(plan["settings"])
            for f in backend.settings:
                if f.type != "secret":
                    continue
                op = next((o for o in reversed(plan["ops"]) if o["key"] == f.key), None)
                if op is not None and op["op"] == "set":
                    external[f.key] = op["value"]
                elif op is not None and op["op"] == "ref":
                    external[f.key] = {"secretRef": op["ref"]}
                elif (op is None or op["op"] != "clear") and base is not None and base["secrets"].get(f.key) is not None:
                    own = base["secrets"][f.key]
                    v = self._secrets.get_sync(own.get("secretRef") or mount_secret_name(base["id"], f.key))
                    if v is not None:
                        external[f.key] = v
            now = self._stamp()
            rt = _Runtime(
                record={"id": target.get("id") or "(test)", "path": "(test)", "backend": backend.id, "settings": {}, "secrets": {}, "refreshSeconds": 300, "maxStaleSeconds": 3600,
                        "readOnly": True, "version": 0, "createdAt": now, "updatedAt": now},
                origin="code", external=external,
            )
        started = time.time() * 1000
        outcome: dict[str, Any]
        backend = self._backend(rt.record["backend"])
        try:
            if backend is None:
                raise Exception(f"the backend {rt.record['backend']} is not installed")
            from qodalis_cli_server_abstractions import CliSecretBackendContext

            settings, _ = self._settings_of(rt, backend)
            client = self._client_of(rt, backend)[0] if named is not None else backend.connect(
                settings, CliSecretBackendContext(mount=rt.record["id"], read_only=True, timeout_ms=self._limit_ms(), logger=self._logger))
            try:
                health = await self._timed(client.health(), "the health check")
                if not health.ok:
                    outcome = {"ok": False, "message": self._scrub(rt, health.message or "the backend says it is not healthy")}
                else:
                    listed = await self._timed(client.list(""), "listing the secrets")
                    outcome = {"ok": True}
                    if health.server_version:
                        outcome["serverVersion"] = self._scrub(rt, health.server_version)
                    outcome["secrets"] = len(listed)
            finally:
                if named is None:
                    dispose = getattr(client, "dispose", None)
                    if dispose is not None:
                        try:
                            r = dispose()
                            if asyncio.iscoroutine(r):
                                await r
                        except Exception:  # noqa: BLE001
                            pass
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            outcome = {"ok": False, "message": self._scrub(rt, err)}
        result = {**outcome, "latencyMs": int(time.time() * 1000 - started)}
        if named is not None and named.origin == "stored":
            last_test: dict[str, Any] = {"ok": result["ok"], "at": _iso(time.time() * 1000)}
            if result.get("message"):
                last_test["message"] = result["message"]
            named.record = {**named.record, "lastTest": last_test}
            record = named.record
            try:
                await self._write(lambda: self._store.put_item(record))
            except Exception:  # noqa: BLE001
                pass
        return result

    async def rewrite_secret_refs(self, renames: dict[str, str]) -> dict[str, Any]:
        """Rewrites the references to shared secrets that a folder rename moved."""
        changed: list[tuple[dict[str, Any], dict[str, Any]]] = []

        async def rollback() -> None:
            for before, after in reversed(changed):
                back = {**before, "version": after["version"] + 1}
                try:
                    await self._store.put_item(back, after["version"])
                except Exception:  # noqa: BLE001
                    pass
                rt = self._runtimes.get(back["id"])
                if rt is not None:
                    rt.record = back

        try:
            for rt in list(self._runtimes.values()):
                if rt.origin != "stored":
                    continue
                secrets: dict[str, Any] = {}
                touched = False
                for key, own in rt.record["secrets"].items():
                    to = renames.get(own["secretRef"]) if own.get("secretRef") else None
                    secrets[key] = {"secretRef": to} if to else own
                    if to:
                        touched = True
                if not touched:
                    continue
                after = {**rt.record, "secrets": secrets, "version": rt.record["version"] + 1, "updatedAt": self._stamp()}
                await self._store.put_item(after, rt.record["version"])
                changed.append((rt.record, after))
                rt.record = after
        except BaseException:
            await rollback()
            raise
        return {"updated": len(changed), "undo": rollback}
