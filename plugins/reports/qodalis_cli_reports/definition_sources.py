"""Report definition sources (contract "report definition sources"): where code reports come from besides ``add_report``.

A source (:class:`ReportDefinitionSource`) answers the whole set of its definitions on every ``load``; the
:class:`DefinitionSourceManager` validates them like ``add_report``, diffs them against the previous load and keeps them as code
reports (``mode="code"``) or imports the new ones as UI reports once (``mode="seed"``). Built-in sources: configuration (a dict),
files and directories (watched), the reports folder of a package, and an https URL (refreshed, last good copy cached)."""

from __future__ import annotations

import asyncio
import glob as globlib
import hashlib
import inspect
import json
import logging
import os
import re
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Protocol, Sequence, Tuple, Union, runtime_checkable

from .model import ReportError
from .validation import validate_definition

Json = Dict[str, Any]

SOURCE_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
RESERVED_SOURCES = ("code", "plugins")
MODES = ("code", "seed")
FILE_DEBOUNCE_SECONDS = 0.5
FILE_POLL_SECONDS = 2.0
URL_REFRESH_MINUTES = 15
SETTINGS_POLL_SECONDS = 5.0
SOURCE_ERROR_EVENT = "reports:source-error"
ATTENTION_SOURCE = "reports.source"


# ---------------------------------------------------------------------------------------------- interface


def sanitize_source_id(text: str) -> str:
    """``^[a-z0-9][a-z0-9._-]{0,63}$`` out of any text (``my_pkg`` is ``my-pkg``)."""
    out = re.sub(r"^[^a-z0-9]+", "", re.sub(r"[^a-z0-9._-]+", "-", text.lower()))[:64]
    return out if SOURCE_ID.fullmatch(out) else "source"


@dataclass
class ReportDefinitionLoadContext:
    """What ``load`` receives: a logger and the plugin's state directory (where a source may keep a copy)."""

    logger: logging.Logger
    state_dir: Optional[str] = None


@dataclass
class LoadedDefinition:
    """A definition with where it came from (``detail``: a file path relative to the base directory, a configuration key, a URL
    without its query). A source may answer plain dicts instead."""

    definition: Json
    detail: Optional[str] = None
    #: Already validated by the source (the built-ins check their content with the file's own paths).
    validated: bool = False


@runtime_checkable
class ReportDefinitionSource(Protocol):
    """``id`` (``^[a-z0-9][a-z0-9._-]{0,63}$``, unique per server; ``code`` and ``plugins`` are taken), ``title`` (the Console's origin badge), ``mode`` (``code`` or
    ``seed``), ``async load(ctx)`` (the whole set: dicts or :class:`LoadedDefinition`), and optionally ``watch(on_change)`` that
    calls ``on_change()`` when the set may have changed and returns an unsubscribe function."""

    id: str

    async def load(self, ctx: ReportDefinitionLoadContext) -> Sequence[Union[Json, LoadedDefinition]]: ...


class ReportSourceError(Exception):
    """``Reports: source <id>: <file|key|url>: <path>: <message>`` (the parts that are empty are left out)."""

    def __init__(self, source: str, message: str, detail: Optional[str] = None, path: Optional[str] = None) -> None:
        self.source = source
        self.reason = message
        self.detail = detail or None
        self.path = path or None
        parts = ["Reports", f"source {source}"]
        if self.detail:
            parts.append(self.detail)
        if self.path:
            parts.append(self.path)
        parts.append(message)
        super().__init__(": ".join(parts))


class SourceContentError(Exception):
    """Content that is not a definition or a list of them (``path`` inside the content, ``""`` for the whole)."""

    def __init__(self, message: str, path: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.path = path


def source_kind(source: Any) -> str:
    return str(getattr(source, "kind", None) or "custom")


def source_mode(source: Any) -> str:
    mode = getattr(source, "mode", None) or "code"
    return mode


# ---------------------------------------------------------------------------------------------- content


def validate_raw(raw: Any) -> Json:
    """A definition validated exactly like ``add_report`` (the old dataset shape is upgraded as ``import`` does): the code report."""
    from .service import upgrade_definition

    if not isinstance(raw, dict):
        raise ReportError.of("invalid_definition", "the definition must be an object", {"path": ""})
    d = validate_definition({**upgrade_definition(raw), "origin": "code", "version": raw.get("version", 1)})
    return {**d, "origin": "code"}


def _joined(prefix: str, path: str) -> str:
    if not prefix:
        return path
    return f"{prefix}.{path}" if path and not path.startswith("[") else f"{prefix}{path}"


def definitions_of_content(value: Any) -> List[Json]:
    """The validated definitions of parsed content: one definition (an object), a list of them, or the export's wrappers
    ``{ "definition": {...} }`` and ``{ "definitions": [...] }``. Raises :class:`SourceContentError` with the ``path`` of the first
    fault inside the content (prefixed ``[<index>]`` for a list or a ``definitions`` wrapper)."""
    items: List[Tuple[str, Any]]
    if isinstance(value, list):
        items = [(f"[{i}]", v) for i, v in enumerate(value)]
    elif isinstance(value, dict) and "id" not in value and "definitions" in value:
        if not isinstance(value["definitions"], list):
            raise SourceContentError("must be a list", "definitions")
        items = [(f"[{i}]", v) for i, v in enumerate(value["definitions"])]
    elif isinstance(value, dict) and "id" not in value and "definition" in value:
        if not isinstance(value["definition"], dict):
            raise SourceContentError("the definition must be an object", "definition")
        items = [("", value["definition"])]
    else:
        items = [("", value)]
    out: List[Json] = []
    seen: set = set()
    for prefix, raw in items:
        try:
            d = validate_raw(raw)
        except ReportError as e:
            raise SourceContentError(e.message, _joined(prefix, str(e.extra.get("path") or ""))) from None
        if d["id"] in seen:
            raise SourceContentError(f'duplicate id "{d["id"]}" in this file', _joined(prefix, "id"))
        seen.add(d["id"])
        out.append(d)
    return out


def definitions_of_text(text: str) -> List[Json]:
    try:
        value = json.loads(text.lstrip("\ufeff"))
    except ValueError:
        raise SourceContentError("is not valid JSON") from None
    return definitions_of_content(value)


def definitions_of_bytes(data: bytes) -> List[Json]:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise SourceContentError("is not valid UTF-8") from None
    return definitions_of_text(text)


def _relative(path: str, base: str) -> str:
    try:
        rel = os.path.relpath(path, base)
    except ValueError:  # another drive
        rel = path
    if rel.startswith(".."):
        rel = path
    return rel.replace(os.sep, "/")


def url_without_query(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    netloc = host + (f":{parts.port}" if parts.port else "")
    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, "", ""))


# ---------------------------------------------------------------------------------------------- built-in sources


class _BaseSource:
    kind = "custom"

    def __init__(self, id: str, title: str, mode: str = "code", fail_on_error: Optional[bool] = None) -> None:  # noqa: A002
        if not isinstance(id, str) or not SOURCE_ID.fullmatch(id) or id in RESERVED_SOURCES:
            raise ValueError(f'the definition source id "{id}" must match {SOURCE_ID.pattern} and not be code or plugins')
        if mode not in MODES:
            raise ValueError(f'the definition source mode "{mode}" is code or seed')
        self.id = id
        self.title = title
        self.mode = mode
        self.fail_on_error = fail_on_error


class ConfigurationSource(_BaseSource):
    """Definitions given as data: ``{key: definition}`` (the key is the origin detail; a value may be a JSON string), a list, a
    single definition, or the export's wrappers."""

    kind = "configuration"

    def __init__(self, definitions: Any, *, id: str = "configuration", mode: str = "code", title: str = "Configuration",  # noqa: A002
                 fail_on_error: Optional[bool] = None) -> None:
        super().__init__(id, title, mode, fail_on_error)
        self._definitions = definitions

    @staticmethod
    def _entries(data: Any) -> List[Tuple[str, Any]]:
        if isinstance(data, list):
            return [(f"[{i}]", v) for i, v in enumerate(data)]
        if isinstance(data, dict):
            if "id" in data:
                return [(str(data["id"]), data)]
            if isinstance(data.get("definitions"), list):
                return [(f"definitions[{i}]", v) for i, v in enumerate(data["definitions"])]
            if "definition" in data:
                return [("definition", data["definition"])]
            return [(str(k), v) for k, v in data.items()]
        raise ReportSourceError("", "the configuration must be a list of definitions or an object of them")

    async def load(self, ctx: ReportDefinitionLoadContext) -> List[LoadedDefinition]:
        data = self._definitions() if callable(self._definitions) else self._definitions
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except ValueError:
                raise ReportSourceError(self.id, "is not valid JSON") from None
        if data is None:
            return []
        out: List[LoadedDefinition] = []
        try:
            entries = self._entries(data)
        except ReportSourceError as e:
            raise ReportSourceError(self.id, e.reason) from None
        for key, value in entries:
            detail = f"configuration:{key}"
            if isinstance(value, str):  # a definition as a JSON string (the form of environment variables and secret stores)
                try:
                    value = json.loads(value)
                except ValueError:
                    raise ReportSourceError(self.id, "is not valid JSON", detail) from None
            try:
                out.extend(LoadedDefinition(d, detail, True) for d in definitions_of_content(value))
            except SourceContentError as e:
                raise ReportSourceError(self.id, e.message, detail, e.path) from None
        return out


def _poll_watch(signature: Callable[[], Any], on_change: Callable[[], None], poll: float, debounce: float) -> Callable[[], None]:
    """Polls ``signature()`` every ``poll`` seconds; a change that stays still for ``debounce`` seconds calls ``on_change``."""

    initial = signature()

    async def loop() -> None:
        last = initial
        while True:
            await asyncio.sleep(poll)
            try:
                now = await asyncio.to_thread(signature)
                if now == last:
                    continue
                while True:  # debounce: wait until it is still
                    await asyncio.sleep(debounce)
                    again = await asyncio.to_thread(signature)
                    if again == now:
                        break
                    now = again
                last = now
                on_change()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - keep watching
                pass

    task = asyncio.ensure_future(loop())
    return task.cancel


class _FileBased(_BaseSource):
    def __init__(self, id: str, title: str, base_dir: Optional[str], mode: str, fail_on_error: Optional[bool],  # noqa: A002
                 poll_seconds: float, debounce_seconds: float) -> None:
        super().__init__(id, title, mode, fail_on_error)
        self.base_dir = os.path.abspath(base_dir or os.getcwd())
        self.poll_seconds = poll_seconds
        self.debounce_seconds = debounce_seconds

    @property
    def _detail_base(self) -> str:
        """Origin details are file paths relative to this directory."""
        return self.base_dir

    def _paths(self) -> List[str]:  # pragma: no cover - abstract
        raise NotImplementedError

    def _signature(self) -> Any:
        sig = []
        for p in self._paths():
            try:
                st = os.stat(p)
                sig.append((p, st.st_mtime_ns, st.st_size))
            except OSError:
                sig.append((p, None, None))
        return tuple(sig)

    def watch(self, on_change: Callable[[], None]) -> Callable[[], None]:
        return _poll_watch(self._signature, on_change, self.poll_seconds, self.debounce_seconds)

    def _read(self, paths: List[str]) -> List[LoadedDefinition]:
        out: List[LoadedDefinition] = []
        for path in paths:
            rel = _relative(path, self._detail_base)
            try:
                with open(path, "rb") as f:
                    data = f.read()
            except OSError as e:
                raise ReportSourceError(self.id, f"cannot be read: {e.strerror or e}", rel) from None
            try:
                out.extend(LoadedDefinition(d, rel, True) for d in definitions_of_bytes(data))
            except SourceContentError as e:
                raise ReportSourceError(self.id, e.message, rel, e.path) from None
        return out

    async def load(self, ctx: ReportDefinitionLoadContext) -> List[LoadedDefinition]:
        return await asyncio.to_thread(lambda: self._read(self._paths()))


class FilesSource(_FileBased):
    """Paths and globs (``*``, ``**``) relative to ``base_dir`` (default: the current directory); only ``.json`` files count, a
    path without wildcards that does not exist is an error."""

    kind = "files"

    def __init__(self, patterns: Sequence[str], *, base_dir: Optional[str] = None, id: str = "files", mode: str = "code",  # noqa: A002
                 title: str = "Files", fail_on_error: Optional[bool] = None, poll_seconds: float = FILE_POLL_SECONDS,
                 debounce_seconds: float = FILE_DEBOUNCE_SECONDS) -> None:
        super().__init__(id, title, base_dir, mode, fail_on_error, poll_seconds, debounce_seconds)
        self.patterns = [patterns] if isinstance(patterns, str) else list(patterns)

    def _paths(self) -> List[str]:
        found: List[str] = []
        for pattern in self.patterns:
            full = pattern if os.path.isabs(pattern) else os.path.join(self.base_dir, pattern)
            if any(c in pattern for c in "*?["):
                matches = [m for m in globlib.glob(full, recursive=True) if os.path.isfile(m)]
            elif os.path.isfile(full):
                matches = [full]
            elif os.path.isdir(full):
                raise ReportSourceError(self.id, "is a directory (use a directory source, or a pattern like dir/*.json)", pattern)
            else:
                raise ReportSourceError(self.id, "file not found", pattern)
            found.extend(m for m in sorted(matches) if m.lower().endswith(".json"))
        return list(dict.fromkeys(os.path.normpath(p) for p in found))

    def _signature(self) -> Any:
        try:
            return super()._signature()
        except ReportSourceError:
            return ("missing",)


class DirectorySource(_FileBased):
    """Every ``*.json`` of a directory (and its subdirectories with ``recursive``)."""

    kind = "directory"

    def __init__(self, directory: str, *, recursive: bool = False, base_dir: Optional[str] = None, id: str = "directory",  # noqa: A002
                 mode: str = "code", title: str = "Directory", fail_on_error: Optional[bool] = None,
                 poll_seconds: float = FILE_POLL_SECONDS, debounce_seconds: float = FILE_DEBOUNCE_SECONDS) -> None:
        super().__init__(id, title, base_dir, mode, fail_on_error, poll_seconds, debounce_seconds)
        self.directory = directory
        self.recursive = recursive

    @property
    def _root(self) -> str:
        return self.directory if os.path.isabs(self.directory) else os.path.join(self.base_dir, self.directory)

    @property
    def _detail_base(self) -> str:
        return os.path.abspath(self._root)

    def _paths(self) -> List[str]:
        root = self._root
        if not os.path.isdir(root):
            raise ReportSourceError(self.id, "directory not found", self.directory)
        out: List[str] = []
        if self.recursive:
            for folder, dirs, files in os.walk(root):
                dirs.sort()
                out.extend(os.path.join(folder, f) for f in sorted(files) if f.lower().endswith(".json"))
        else:
            out = [os.path.join(root, f) for f in sorted(os.listdir(root)) if f.lower().endswith(".json") and os.path.isfile(os.path.join(root, f))]
        return [os.path.normpath(p) for p in out]

    def _signature(self) -> Any:
        try:
            return super()._signature()
        except ReportSourceError:
            return ("missing",)


class PackageSource(_BaseSource):
    """The ``*.json`` files of a folder of an installed package (``importlib.resources``)."""

    kind = "embedded"

    def __init__(self, package: str, folder: str = "reports", *, id: Optional[str] = None, mode: str = "code",  # noqa: A002
                 title: Optional[str] = None, fail_on_error: Optional[bool] = None) -> None:
        super().__init__(id or f"embedded.{sanitize_source_id(package)}", title or package, mode, fail_on_error)
        self.package = package
        self.folder = folder

    def _read(self) -> List[LoadedDefinition]:
        from importlib import resources

        try:
            root = resources.files(self.package).joinpath(self.folder) if self.folder else resources.files(self.package)
        except (ModuleNotFoundError, TypeError, ValueError) as e:
            raise ReportSourceError(self.id, "the package is not installed", self.package) from None
        if not root.is_dir():
            raise ReportSourceError(self.id, f'the folder "{self.folder}" does not exist', self.package)
        out: List[LoadedDefinition] = []

        def walk(node: Any, prefix: str) -> None:
            for child in sorted(node.iterdir(), key=lambda c: c.name):
                name = f"{prefix}{child.name}"
                if child.is_dir():
                    walk(child, name + "/")
                elif child.name.lower().endswith(".json"):
                    try:
                        out.extend(LoadedDefinition(d, name, True) for d in definitions_of_bytes(child.read_bytes()))
                    except SourceContentError as e:
                        raise ReportSourceError(self.id, e.message, name, e.path) from None

        walk(root, f"{self.folder}/" if self.folder else "")
        return out

    async def load(self, ctx: ReportDefinitionLoadContext) -> List[LoadedDefinition]:
        return await asyncio.to_thread(self._read)


Fetcher = Callable[[str, Dict[str, str]], Union[str, bytes]]


def _default_fetch(url: str, headers: Dict[str, str]) -> str:
    from .commands_author import fetch_url

    return fetch_url(url, headers, label="url")


class UrlSource(_BaseSource):
    """An https address answering a definition or a list of them; same address checks and limits as ``reports import --url``
    (https only, no localhost or private address, every resolved address checked, no redirects, 15 s, 1 MB). Refreshed every
    ``refresh_minutes``. The last good copy is kept in the state directory (``url-cache``) and used when the address cannot be reached
    at the start. A failure does not stop the server by default."""

    kind = "url"

    def __init__(self, url: str, *, refresh_minutes: float = URL_REFRESH_MINUTES, headers: Union[Dict[str, str], Callable[[], Dict[str, str]], None] = None,
                 token: Optional[str] = None, id: Optional[str] = None, mode: str = "code", title: Optional[str] = None,  # noqa: A002
                 fail_on_error: Optional[bool] = False, cache_dir: Optional[str] = None, fetcher: Optional[Fetcher] = None) -> None:
        host = (urllib.parse.urlsplit(url).hostname or "url").lower()
        super().__init__(id or f"url.{sanitize_source_id(host)}", title or host, mode, fail_on_error)
        self.url = url
        self.refresh_minutes = max(1.0, float(refresh_minutes if refresh_minutes else URL_REFRESH_MINUTES))
        self._headers = headers
        self.token = token
        self.cache_dir = cache_dir
        self._fetch: Fetcher = fetcher or _default_fetch
        self._loaded_once = False

    @property
    def detail(self) -> str:
        return url_without_query(self.url)

    @property
    def headers(self) -> Dict[str, str]:
        out = dict((self._headers() if callable(self._headers) else self._headers) or {})
        if self.token:
            out["Authorization"] = f"Bearer {self.token}"
        return out

    def _cache_path(self, ctx: ReportDefinitionLoadContext) -> Optional[str]:
        directory = self.cache_dir or (os.path.join(ctx.state_dir, "url-cache") if ctx.state_dir else None)
        if not directory:
            return None
        return os.path.join(directory, f"{hashlib.sha1(self.url.encode('utf-8')).hexdigest()}.json")  # noqa: S324

    def _fetch_text(self, ctx: ReportDefinitionLoadContext, cache: Optional[str]) -> str:
        try:
            data = self._fetch(self.url, self.headers)
        except Exception as e:  # noqa: BLE001 - unreachable, refused, too large
            if not self._loaded_once and cache and os.path.isfile(cache):
                ctx.logger.warning("reports: %s is unreachable (%s); using the last good copy", self.detail, e)
                with open(cache, "rb") as f:
                    return f.read().decode("utf-8")
            raise ReportSourceError(self.id, str(e), self.detail) from None
        return data.decode("utf-8") if isinstance(data, (bytes, bytearray)) else data

    @staticmethod
    def _save_cache(cache: Optional[str], text: str, logger: logging.Logger, detail: str) -> None:
        if not cache:
            return
        try:
            os.makedirs(os.path.dirname(cache), exist_ok=True)
            tmp = f"{cache}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(tmp, cache)
        except OSError as e:
            logger.warning("reports: the copy of %s could not be kept: %s", detail, e)

    def _read(self, ctx: ReportDefinitionLoadContext) -> List[LoadedDefinition]:
        cache = self._cache_path(ctx)
        text = self._fetch_text(ctx, cache)
        try:
            defs = definitions_of_text(text)
        except SourceContentError as e:
            raise ReportSourceError(self.id, e.message, self.detail, e.path) from None
        self._loaded_once = True
        self._save_cache(cache, text, ctx.logger, self.detail)
        return [LoadedDefinition(d, self.detail, True) for d in defs]

    async def load(self, ctx: ReportDefinitionLoadContext) -> List[LoadedDefinition]:
        return await asyncio.to_thread(self._read, ctx)

    def watch(self, on_change: Callable[[], None]) -> Callable[[], None]:
        async def loop() -> None:
            while True:
                await asyncio.sleep(self.refresh_minutes * 60)
                on_change()

        return asyncio.ensure_future(loop()).cancel


# ---------------------------------------------------------------------------------------------- manager


@dataclass
class _State:
    source: Any
    fail_on_error: bool
    reports: Dict[str, Tuple[Json, Optional[str]]] = field(default_factory=dict)
    last_loaded_at: Optional[str] = None
    error: Optional[str] = None
    error_at: Optional[str] = None
    unwatch: Optional[Callable[[], None]] = None
    owned_by_settings: bool = False
    skipped: int = 0


class DefinitionSourceManager:
    """The sources of one :class:`~.service.ReportsService`: loading, diffing, watching, errors and the seeded ids."""

    def __init__(self, service: Any, state_dir: Optional[str] = None) -> None:
        self.service = service
        self.state_dir = state_dir
        self.states: Dict[str, _State] = {}
        self._lock = asyncio.Lock()
        self._seeded: Dict[str, List[str]] = {}
        self._seeded_loaded = False
        self._started = False
        self._pending: set = set()
        self._tasks: List[asyncio.Task] = []
        self._settings_fn: Optional[Callable[[], Json]] = None
        self._settings_key: Any = None
        self._logged: Dict[str, str] = {}

    # -------------------------------------------------------------- registry

    @property
    def log(self) -> logging.Logger:
        return self.service.log

    def add(self, source: Any, fail_on_error: Optional[bool] = None) -> None:
        sid = getattr(source, "id", None)
        if not isinstance(sid, str) or not SOURCE_ID.fullmatch(sid):
            raise ValueError(f'the definition source id "{sid}" must match {SOURCE_ID.pattern}')
        if sid in self.states or sid in RESERVED_SOURCES:
            raise ValueError(f'the definition source id "{sid}" is already taken')
        if not callable(getattr(source, "load", None)):
            raise ValueError("a definition source needs an async load(ctx)")
        if source_mode(source) not in MODES:
            raise ValueError(f'the mode of the definition source "{sid}" is code or seed')
        if fail_on_error is None:
            fail_on_error = getattr(source, "fail_on_error", None)
        self.states[sid] = _State(source, True if fail_on_error is None else bool(fail_on_error))

    async def add_now(self, source: Any, fail_on_error: Optional[bool] = None) -> None:
        """A source added after the start (another plugin): loaded and watched now."""
        self.add(source, fail_on_error)
        if self._started:
            await self._load_one(self.states[source.id], startup=True)
            self._watch(self.states[source.id])

    def configure_settings(self, spec: Callable[[], Json]) -> None:
        """Sources made of plugin settings: ``spec()`` answers ``{files, directory, urls, token, mode, base_dir, cache_dir}``;
        rebuilt when the answer changes."""
        self._settings_fn = spec

    def _settings_sources(self) -> List[Any]:
        spec = self._settings_fn() if self._settings_fn else {}
        base = spec.get("base_dir") or os.getcwd()
        mode = spec.get("mode") if spec.get("mode") in MODES else "code"
        out: List[Any] = []
        files = [str(p).strip() for p in (spec.get("files") or []) if str(p).strip()]
        if files:
            out.append(FilesSource(files, base_dir=base, id="settings.files", mode=mode, title="definition files"))
        directory = str(spec.get("directory") or "").strip()
        if directory:
            out.append(DirectorySource(directory, base_dir=base, id="settings.directory", mode=mode, title="definition directory"))
        used: set = set()
        for url in (str(u).strip() for u in (spec.get("urls") or []) if str(u).strip()):
            host = sanitize_source_id(urllib.parse.urlsplit(url).hostname or "url")
            sid = f"settings.url.{host}"
            n = 2
            while sid in used:
                sid = f"settings.url.{host}-{n}"[:64]
                n += 1
            used.add(sid)
            out.append(UrlSource(url, id=sid, mode=mode, token=spec.get("token") or None))
        return out

    def _settings_signature(self) -> Any:
        spec = self._settings_fn() if self._settings_fn else {}
        return json.dumps(spec, sort_keys=True, default=str)

    async def _sync_settings(self, startup: bool) -> None:
        if self._settings_fn is None:
            return
        key = self._settings_signature()
        if key == self._settings_key:
            return
        self._settings_key = key
        for sid in [s for s, st in self.states.items() if st.owned_by_settings]:
            self._drop(sid)
        try:
            sources = self._settings_sources()
        except Exception as e:  # noqa: BLE001 - a bad setting
            self.service.warn("the definition source settings are not valid", e)
            return
        added = []
        for src in sources:
            if src.id in self.states:
                self.service.warn(f'the definition source "{src.id}" of the settings clashes with another source; skipped')
                continue
            self.add(src)
            self.states[src.id].owned_by_settings = True
            added.append(src.id)
        if self._started:
            for sid in added:
                await self._load_one(self.states[sid], startup=False)
                self._watch(self.states[sid])

    def _drop(self, sid: str) -> None:
        state = self.states.pop(sid, None)
        if state is None:
            return
        if state.unwatch:
            try:
                state.unwatch()
            except Exception:  # noqa: BLE001
                pass
        if source_mode(state.source) == "code":
            for rid in list(state.reports):
                self._release(rid, sid)
        else:
            for rid in list(state.reports):
                info = self.service.origins.get(rid)
                if info and info.get("source") == sid and rid not in self.service.code_reports:
                    pass  # a seeded UI report stays
        self._logged.pop(sid, None)

    # -------------------------------------------------------------- state file (seeded ids)

    def _state_file(self) -> Optional[str]:
        if not self.state_dir or getattr(self.service.store, "kind", "memory") != "database":
            return None  # a memory store forgets its reports at a restart, so the seeded ids must be forgotten too
        return os.path.join(self.state_dir, "seeded.json")

    def _read_seeded(self) -> None:
        if self._seeded_loaded:
            return
        self._seeded_loaded = True
        path = self._state_file()
        if not path or not os.path.isfile(path):
            return
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                self._seeded = {str(k).replace("seeded:", "", 1): [str(i) for i in v] for k, v in data.items() if isinstance(v, list)}
        except (OSError, ValueError) as e:
            self.service.warn("the definition sources' state cannot be read", e)

    def _write_seeded(self) -> None:
        path = self._state_file()
        if not path:
            return
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = f"{path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({f"seeded:{k}": sorted(v) for k, v in self._seeded.items()}, f, indent=2)
            os.replace(tmp, path)
        except OSError as e:
            self.service.warn("the definition sources' state cannot be saved", e)

    # -------------------------------------------------------------- loading

    @staticmethod
    def _label(owner: Tuple[str, Optional[str]]) -> str:
        sid, detail = owner
        if sid in RESERVED_SOURCES:
            return sid
        return f"source {sid}" + (f" ({detail})" if detail else "")

    def _release(self, rid: str, sid: str) -> None:
        owner = self.service.owners.get(rid)
        if owner and owner[0] == sid:
            self.service.owners.pop(rid, None)
            self.service.code_reports.pop(rid, None)
            self.service.origins.pop(rid, None)

    def _prepare(self, state: _State, loaded: Sequence[Any]) -> List[Tuple[Json, Optional[str]]]:
        sid = state.source.id
        prepared: List[Tuple[Json, Optional[str]]] = []
        seen: Dict[str, Optional[str]] = {}
        for i, item in enumerate(loaded):
            raw, detail, validated = (item.definition, item.detail, item.validated) if isinstance(item, LoadedDefinition) else (item, None, False)
            where = detail or (raw.get("id") if isinstance(raw, dict) and isinstance(raw.get("id"), str) else f"[{i}]")
            if not validated:
                try:
                    d = validate_raw(raw)
                except ReportError as e:
                    raise ReportSourceError(sid, e.message, where, e.extra.get("path")) from None
            else:
                d = raw
            if d["id"] in seen:
                raise ReportSourceError(sid, f'duplicate id "{d["id"]}"' + (f" (also in {seen[d['id']]})" if seen[d["id"]] else ""), where if detail else "", "id")
            seen[d["id"]] = detail
            prepared.append((d, detail))
        return prepared

    async def _load_one(self, state: _State, startup: bool) -> None:
        async with self._lock:
            await self._load_locked(state, startup)

    async def _load_locked(self, state: _State, startup: bool) -> None:
        source = state.source
        sid = source.id
        try:
            ctx = ReportDefinitionLoadContext(self.log, self.state_dir)
            result = source.load(ctx)
            loaded = await result if inspect.isawaitable(result) else result
            prepared = self._prepare(state, list(loaded or []))
            if source_mode(source) == "seed":
                await self._commit_seed(state, prepared)
            else:
                self._commit_code(state, prepared)
        except ReportSourceError as e:
            await self._failed(state, e, startup)
        except SourceContentError as e:
            await self._failed(state, ReportSourceError(sid, e.message, None, e.path), startup)
        except Exception as e:  # noqa: BLE001 - a source's load threw
            await self._failed(state, ReportSourceError(sid, str(e) or type(e).__name__), startup)
        else:
            state.last_loaded_at = self.service._iso()
            if state.error is not None:
                state.error = None
                state.error_at = None
                self._logged.pop(sid, None)

    def _commit_code(self, state: _State, prepared: List[Tuple[Json, Optional[str]]]) -> None:
        sid = state.source.id
        service = self.service
        for d, detail in prepared:  # conflicts first: nothing changes when one is refused
            owner = service.owners.get(d["id"])
            if owner and owner[0] != sid:
                raise ReportSourceError(sid, f'the id "{d["id"]}" is also defined by {self._label(owner)}', detail, "id")
        new_ids = {d["id"] for d, _ in prepared}
        for rid in [r for r in state.reports if r not in new_ids]:
            self._release(rid, sid)
        state.reports = {}
        for d, detail in prepared:
            service.code_reports[d["id"]] = d
            service.owners[d["id"]] = (sid, detail)
            service.origins[d["id"]] = {"source": sid, "detail": detail}
            state.reports[d["id"]] = (d, detail)

    async def _commit_seed(self, state: _State, prepared: List[Tuple[Json, Optional[str]]]) -> None:
        sid = state.source.id
        service = self.service
        self._read_seeded()
        seeded = self._seeded.setdefault(sid, [])
        state.reports = {}
        state.skipped = 0
        changed = False
        for d, detail in prepared:
            rid = d["id"]
            state.reports[rid] = (d, detail)
            if rid in service.code_reports:
                state.skipped += 1
                service.warn(f'seeded report "{rid}" of source {sid} is skipped: a code report has the id')
                continue
            existing = await service.store.get_definition(rid)
            if rid in seeded:
                if existing is not None:
                    service.origins[rid] = {"source": sid, "detail": detail}
                continue  # seeded once: deleted in the Console stays deleted, a changed definition is not applied
            if existing is not None:
                continue  # a UI report with the id exists: never touched
            now = service._iso()
            saved = {**d, "origin": "ui", "version": 1, "createdAt": now, "updatedAt": now}
            if await service.store.save_definition(saved):
                seeded.append(rid)
                service.origins[rid] = {"source": sid, "detail": detail}
                changed = True
        if changed:
            await asyncio.to_thread(self._write_seeded)

    async def _failed(self, state: _State, error: ReportSourceError, startup: bool) -> None:
        sid = state.source.id
        message = str(error)
        distinct = self._logged.get(sid) != message
        state.error = message
        state.error_at = self.service._iso()
        if startup and state.fail_on_error:
            raise error
        if distinct:
            self._logged[sid] = message
            self.service.log.warning("%s%s", message, "" if not startup else " (the source is left out)" if not state.reports else "")
            await self._publish_error(state, error, startup)

    async def _publish_error(self, state: _State, error: ReportSourceError, startup: bool) -> None:
        bus = self.service._event_bus()
        if bus is None:
            return
        try:
            await bus.publish(SOURCE_ERROR_EVENT, {"source": state.source.id, "message": str(error), "startup": startup})
        except Exception:  # noqa: BLE001
            pass

    # -------------------------------------------------------------- lifecycle

    async def start(self) -> None:
        """Loads every source (a failing source with ``fail_on_error`` raises) and starts watching them. Idempotent."""
        if self._started:
            return
        await self._sync_settings(startup=True)
        for state in list(self.states.values()):
            await self._load_one(state, startup=True)
        self._started = True
        for state in list(self.states.values()):
            self._watch(state)
        if self._settings_fn is not None:
            self._tasks.append(asyncio.ensure_future(self._settings_loop()))

    async def _settings_loop(self) -> None:
        while True:
            await asyncio.sleep(SETTINGS_POLL_SECONDS)
            try:
                await self._sync_settings(startup=False)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self.service.warn("rebuilding the definition sources failed", e)

    def _watch(self, state: _State) -> None:
        source = state.source
        if state.unwatch is not None or not callable(getattr(source, "watch", None)):
            return
        sid = source.id
        loop = asyncio.get_running_loop()

        def changed() -> None:
            def schedule() -> None:
                if sid in self._pending:
                    return
                self._pending.add(sid)

                async def run() -> None:
                    try:
                        st = self.states.get(sid)
                        if st is not None:
                            await self._load_one(st, startup=False)
                    finally:
                        self._pending.discard(sid)

                self._tasks.append(asyncio.ensure_future(run()))
                self._tasks[:] = [t for t in self._tasks if not t.done()]

            try:
                loop.call_soon_threadsafe(schedule)
            except RuntimeError:  # the loop is closed
                pass

        try:
            state.unwatch = source.watch(changed)
        except Exception as e:  # noqa: BLE001
            self.service.warn(f"watching the definition source {sid} failed", e)

    async def reload(self, sid: str) -> Json:
        if sid in RESERVED_SOURCES:
            raise ReportError.of("not_reloadable", f'the source "{sid}" has nothing to reload')
        state = self.states.get(sid)
        if state is None:
            raise ReportError.of("not_found", f'the definition source "{sid}" does not exist')
        await self._load_one(state, startup=False)
        if state.error:
            raise ReportError.of("source_error", state.error, {"source": sid})
        return self.describe(state)

    def dispose(self) -> None:
        for state in self.states.values():
            if state.unwatch:
                try:
                    state.unwatch()
                except Exception:  # noqa: BLE001
                    pass
                state.unwatch = None
        for t in self._tasks:
            t.cancel()
        self._tasks.clear()
        self._started = False

    # -------------------------------------------------------------- reading

    def describe(self, state: _State) -> Json:
        s = state.source
        out: Json = {"id": s.id, "title": getattr(s, "title", None) or s.id, "kind": source_kind(s), "mode": source_mode(s),
                     "reports": len(state.reports), "lastLoadedAt": state.last_loaded_at}
        if state.error:
            out["error"] = state.error
        return out

    def list(self) -> List[Json]:
        def builtin(sid: str) -> Json:
            return {"id": sid, "title": sid, "kind": sid, "mode": "code",
                    "reports": sum(1 for o in self.service.owners.values() if o[0] == sid)}

        return [builtin("code"), builtin("plugins"), *[self.describe(s) for s in self.states.values()]]

    def title_of(self, sid: str) -> str:
        state = self.states.get(sid)
        return (getattr(state.source, "title", None) or sid) if state else sid

    def errors(self) -> List[Tuple[str, str, str, Optional[str]]]:
        return [(sid, getattr(st.source, "title", None) or sid, st.error, st.error_at) for sid, st in self.states.items() if st.error]
