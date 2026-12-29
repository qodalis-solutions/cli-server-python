"""Definition sources: the shared machinery that lets a plugin (flows, later jobs) get its definitions from code, files, a directory or a
package, keep them in step with the source, and report faults (contract ``2026-12-20-report-definition-sources-design.md`` sections 2 to 5
and 9, written without any knowledge of what a definition is).

- :class:`DefinitionSource`: ``load`` returns the whole set each time; ``watch`` optionally signals a change.
- :class:`DefinitionSourceSync`: loads a source atomically, resolves its items into keyed definitions, diffs them against the previous load
  (added, changed, removed by key and content hash), debounces change signals (500 ms, through an injectable timer), keeps the previous set
  when a reload fails, tracks the state of each source and enforces ``fail_on_error`` at startup.
- File helpers: :func:`files_source`, :func:`directory_source` and :func:`package_source` read text files by extension.  Like the reports
  plugin's sources they watch by polling the files' signature (no dependency on a file-watching library)."""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Generic, Optional, Protocol, Sequence, TypeVar, Union, runtime_checkable

__all__ = [
    "DefinitionDiff", "DefinitionLoadContext", "DefinitionReloadError", "DefinitionSource", "DefinitionSourceError", "DefinitionSourceNotFoundError",
    "DefinitionSourceState", "DefinitionSourceSync", "DefinitionTimer", "FileItem", "REAL_DEFINITION_TIMER", "ResolvedDefinition", "SOURCE_ID_PATTERN",
    "WATCH_DEBOUNCE_MS", "WATCH_POLL_MS", "directory_source", "files_source", "glob_regexp", "package_source", "sanitize_source_id",
]

WATCH_DEBOUNCE_MS = 500
WATCH_POLL_MS = 2000
#: ``^[a-z0-9][a-z0-9._-]{0,63}$``
SOURCE_ID_PATTERN = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z", re.ASCII)

TItem = TypeVar("TItem")
T = TypeVar("T")


class DefinitionTimer(Protocol):
    """Timers the debounce and the polling use (a test drives them with a fake clock): ``set(callback, ms)`` answers a handle."""

    def set(self, callback: Callable[[], Any], ms: float) -> Any: ...

    def clear(self, handle: Any) -> None: ...


class _RealTimer:
    def set(self, callback: Callable[[], Any], ms: float) -> Any:
        return asyncio.get_running_loop().call_later(max(ms, 0) / 1000, callback)

    def clear(self, handle: Any) -> None:
        if handle is not None:
            handle.cancel()


REAL_DEFINITION_TIMER: DefinitionTimer = _RealTimer()


@dataclass
class DefinitionLoadContext:
    logger: Any
    state_dir: Optional[str] = None


@runtime_checkable
class DefinitionSource(Protocol):
    """A source of definitions: the whole set on every ``load``.  Optional members: ``title``, ``mode`` (``code`` | ``seed``, default
    ``code``), ``kind`` (``files``, ``directory``, ``embedded``, ``custom``, ...), ``fail_on_error`` (default true) and ``watch``."""

    id: str

    async def load(self, ctx: DefinitionLoadContext) -> Sequence[Any]: ...


class DefinitionSourceError(Exception):
    """A fault in a source's content: ``detail`` names the file or key, ``path`` is inside the definition."""

    def __init__(self, detail: str, path: str, reason: str) -> None:
        super().__init__(": ".join(p for p in (detail, path, reason) if p))
        self.detail, self.path, self.reason = detail, path, reason


@dataclass
class DefinitionSourceState:
    """What a source looks like from outside."""

    id: str
    title: str
    kind: str
    mode: str
    #: Definitions of the last good load.
    count: int
    last_loaded_at: Optional[str] = None
    #: The last load's fault: a failed load, or the first faulty item (with the count of the others).
    error: Optional[str] = None
    #: The faulty items of the last load, each ``{"item", "message"}``; their other items loaded.
    faults: Optional[list[dict[str, str]]] = None
    reloadable: bool = True


@dataclass
class ResolvedDefinition(Generic[T]):
    """A definition resolved from an item: ``key`` is its identity (a flow name), ``hash`` its content."""

    key: str
    hash: str
    value: T
    detail: Optional[str] = None


@dataclass
class DefinitionDiff(Generic[T]):
    #: Every definition of the load.
    all: list[ResolvedDefinition[T]]
    added: list[ResolvedDefinition[T]]
    changed: list[ResolvedDefinition[T]]
    #: The ones of the previous load that are no longer there.
    removed: list[ResolvedDefinition[T]]
    unchanged: int


class DefinitionReloadError(Exception):
    """A failed reload, answered by :meth:`DefinitionSourceSync.reload`."""

    def __init__(self, message: str, source: str) -> None:
        super().__init__(message)
        self.source = source


class DefinitionSourceNotFoundError(Exception):
    def __init__(self, source: str) -> None:
        super().__init__(f'the definition source "{source}" does not exist')
        self.source = source


@dataclass
class _Entry(Generic[TItem, T]):
    source: Any
    kind: str
    title: str
    mode: str
    fail_on_error: bool
    group: Optional[str] = None
    set: dict[str, ResolvedDefinition[T]] = field(default_factory=dict)
    last_loaded_at: Optional[str] = None
    error: Optional[tuple[str, str]] = None  # (message, at)
    faults: Optional[list[dict[str, str]]] = None
    unwatch: Optional[Callable[[], None]] = None
    debounce: Any = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    removed: bool = False


def _format_message(label: str, source: str, detail: str, path: str, reason: str) -> str:
    return ": ".join(p for p in (f"{label}: source {source}", detail, path, reason) if p)


ResolveResult = Union[Sequence[ResolvedDefinition[Any]], tuple]
Resolve = Callable[[dict[str, Any]], Union[ResolveResult, Awaitable[ResolveResult]]]


class DefinitionSourceSync(Generic[TItem, T]):
    """``resolve({"source": state, "items": [...], "owner_of": fn})`` turns a source's items into keyed definitions (validate, parse, hash;
    raise :class:`DefinitionSourceError` for a fault in an item).  ``apply({"source", "diff", "startup"})`` applies a good load (raising
    makes it a failed load: the previous set stays).  ``on_error({"source", "message", "startup"})`` hears a new distinct fault,
    ``on_recovered({"source"})`` the first good load after a fault, ``on_removed({"source", "removed"})`` a removed source's definitions."""

    def __init__(self, label: str, resolve: Resolve, apply: Callable[[dict[str, Any]], Any], on_error: Optional[Callable[[dict[str, Any]], Any]] = None,
                 on_recovered: Optional[Callable[[dict[str, Any]], Any]] = None, on_removed: Optional[Callable[[dict[str, Any]], Any]] = None,
                 logger: Any = None, now: Optional[Callable[[], datetime]] = None, state_dir: Optional[str] = None, watch_debounce_ms: Optional[float] = None,
                 reserved_ids: Sequence[str] = (), timer: Optional[DefinitionTimer] = None) -> None:
        self.label = label
        self._resolve = resolve
        self._apply = apply
        self._on_error = on_error
        self._on_recovered = on_recovered
        self._on_removed = on_removed
        self.logger = logger
        self._now = now
        self.state_dir = state_dir
        self.watch_debounce_ms = WATCH_DEBOUNCE_MS if watch_debounce_ms is None else watch_debounce_ms
        self.reserved_ids = tuple(reserved_ids)
        self.timer = timer or REAL_DEFINITION_TIMER
        self._entries: dict[str, _Entry[TItem, T]] = {}
        self._started = False
        self._first_loads: Optional[asyncio.Event] = None
        self._logged: dict[str, str] = {}
        self._tasks: set["asyncio.Task[Any]"] = set()

    def _stamp(self) -> str:
        moment = (self._now() if self._now else datetime.now(timezone.utc)).astimezone(timezone.utc)
        return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"

    def _warn(self, message: str) -> None:
        if self.logger is not None:
            self.logger.warning(message)

    def _info(self, message: str) -> None:
        if self.logger is not None:
            self.logger.info(message)

    # -- registration --------------------------------------------------------------------------------------------------

    def add(self, source: Any, group: Optional[str] = None) -> None:
        sid = getattr(source, "id", None)
        if not isinstance(sid, str) or not SOURCE_ID_PATTERN.match(sid):
            raise ValueError("a definition source needs an id matching ^[a-z0-9][a-z0-9._-]{0,63}$")
        if not callable(getattr(source, "load", None)):
            raise ValueError(f'the definition source "{sid}" needs load()')
        mode = getattr(source, "mode", None)
        if mode is not None and mode not in ("code", "seed"):
            raise ValueError(f'the definition source "{sid}" has an unknown mode "{mode}"')
        if sid in self._entries or sid in self.reserved_ids:
            raise ValueError(f'the definition source id "{sid}" is already taken')
        fail = getattr(source, "fail_on_error", None)
        self._entries[sid] = _Entry(source=source, kind=getattr(source, "kind", None) or "custom", title=getattr(source, "title", None) or sid,
                                    mode=mode or "code", fail_on_error=True if fail is None else bool(fail), group=group)

    async def add_late(self, source: Any, group: Optional[str] = None) -> None:
        """Adds a source after the start: loaded at once with reload semantics (a failure is reported, it does not raise)."""
        self.add(source, group)
        entry = self._entries[source.id]
        # Armed before the first load: a change signalled during it schedules one more load after it
        self._watch(entry)
        await self._load(entry, False)

    async def remove_group(self, group: str) -> None:
        """Removes the sources of a group; ``on_removed`` hears what they held."""
        for sid, entry in list(self._entries.items()):
            if entry.group != group:
                continue
            self._stop(entry)
            entry.removed = True
            del self._entries[sid]
            self._logged.pop(sid, None)
            if self._on_removed:
                result = self._on_removed({"source": sid, "removed": list(entry.set.values())})
                if hasattr(result, "__await__"):
                    await result

    # -- lifecycle -----------------------------------------------------------------------------------------------------

    async def start(self) -> None:
        """Loads every source in the order added; raises the first fault of a source with ``fail_on_error``."""
        # The watchers are armed before the first load: a file edited between the load and a later arming would never be seen until the
        # next edit.  A signal that arrives during the load is debounced into one more load queued after it.
        for entry in self._entries.values():
            self._watch(entry)
        self._first_loads = asyncio.Event()
        try:
            for entry in list(self._entries.values()):
                await self._load(entry, True)
        except BaseException:
            self.dispose()
            raise
        finally:
            # A reload that arrived during the first loads (a watcher, a poll, a manual one) goes on now: the first source added won its names
            self._first_loads.set()
            self._first_loads = None
        self._started = True

    async def _after_first_loads(self) -> None:
        """A load that is asked for while ``start`` does the first loads waits for them (outside the source's own queue: the first loads would wait behind it)."""
        gate = self._first_loads
        if gate is not None:
            await gate.wait()

    @property
    def has_started(self) -> bool:
        return self._started

    def dispose(self) -> None:
        for entry in self._entries.values():
            self._stop(entry)

    def _stop(self, entry: _Entry[TItem, T]) -> None:
        if entry.unwatch:
            entry.unwatch()
        entry.unwatch = None
        if entry.debounce is not None:
            self.timer.clear(entry.debounce)
        entry.debounce = None

    def _watch(self, entry: _Entry[TItem, T]) -> None:
        watch = getattr(entry.source, "watch", None)
        if not callable(watch) or entry.unwatch or entry.removed:
            return

        def changed() -> None:
            if entry.debounce is not None:
                self.timer.clear(entry.debounce)

            def fire() -> None:
                entry.debounce = None
                task = asyncio.ensure_future(self._deferred_load(entry))
                self._tasks.add(task)
                task.add_done_callback(lambda t: (self._tasks.discard(t), t.exception() if not t.cancelled() else None))

            entry.debounce = self.timer.set(fire, self.watch_debounce_ms)

        try:
            entry.unwatch = watch(changed)
        except Exception as exc:  # noqa: BLE001
            self._warn(f"{self.label}: source {entry.source.id}: watching failed: {exc}")

    # -- reads ---------------------------------------------------------------------------------------------------------

    def _state(self, entry: _Entry[TItem, T]) -> DefinitionSourceState:
        return DefinitionSourceState(id=entry.source.id, title=entry.title, kind=entry.kind, mode=entry.mode, count=len(entry.set),
                                     last_loaded_at=entry.last_loaded_at, error=entry.error[0] if entry.error else None, faults=entry.faults)

    def list(self) -> list[DefinitionSourceState]:
        return [self._state(e) for e in self._entries.values()]

    def get(self, source_id: str) -> Optional[DefinitionSourceState]:
        entry = self._entries.get(source_id)
        return self._state(entry) if entry else None

    def has(self, source_id: str) -> bool:
        return source_id in self._entries

    def definitions_of(self, source_id: str) -> list[ResolvedDefinition[T]]:
        """The definitions of the last good load of a source."""
        entry = self._entries.get(source_id)
        return list(entry.set.values()) if entry else []

    def errors(self) -> list[dict[str, str]]:
        """Sources that failed their last load, with the time of the fault."""
        return [{"source": e.source.id, "title": e.title, "message": e.error[0], "at": e.error[1]} for e in self._entries.values() if e.error]

    def owner_of(self, key: str, except_: Optional[str] = None) -> Optional[dict[str, str]]:
        """Which ``code`` source holds a key, optionally ignoring one source."""
        for e in self._entries.values():
            if e.source.id == except_ or e.mode != "code":
                continue
            d = e.set.get(key)
            if d is not None:
                return {"source": e.source.id, **({"detail": d.detail} if d.detail else {})}
        return None

    # -- loading -------------------------------------------------------------------------------------------------------

    async def reload(self, source_id: str) -> DefinitionSourceState:
        """Reloads one source now.  A failing load raises :class:`DefinitionReloadError` (the previous set stays)."""
        entry = self._entries.get(source_id)
        if entry is None:
            raise DefinitionSourceNotFoundError(source_id)
        await self._after_first_loads()
        await self._load(entry, False)
        if entry.error:
            raise DefinitionReloadError(entry.error[0], source_id)
        return self._state(entry)

    async def _deferred_load(self, entry: _Entry[TItem, T]) -> None:
        await self._after_first_loads()
        await self._load(entry, False)

    async def _load(self, entry: _Entry[TItem, T], startup: bool) -> None:
        # Loads of one source never overlap: a signal during a slow load runs after it
        async with entry.lock:
            await self._load_now(entry, startup)

    async def _load_now(self, entry: _Entry[TItem, T], startup: bool) -> None:
        if entry.removed:
            return
        sid = entry.source.id
        try:
            items = await entry.source.load(DefinitionLoadContext(logger=self.logger or logging.getLogger("qodalis_server.definitions"), state_dir=self.state_dir))
            if not isinstance(items, (list, tuple)):
                raise DefinitionSourceError("", "", "load() must return a list")
            state = self._state(entry)
            outcome = self._resolve({"source": state, "items": list(items), "owner_of": lambda key: self.owner_of(key, sid)})
            if hasattr(outcome, "__await__"):
                outcome = await outcome  # type: ignore[assignment]
            # ``resolve`` answers the definitions, or ``(definitions, faults)``: a fault is its item's own, the other items load
            lenient = isinstance(outcome, tuple)
            faults: list[DefinitionSourceError] = list(outcome[1]) if lenient else []  # type: ignore[index]
            seen: dict[str, Optional[str]] = {}
            resolved: list[ResolvedDefinition[T]] = []
            for d in (outcome[0] if lenient else outcome):  # type: ignore[index]
                if d.key in seen:
                    also = f" (also in {seen[d.key]})" if seen[d.key] else ""
                    fault = DefinitionSourceError(d.detail or "", "", f'duplicate "{d.key}"{also}')
                    if not lenient:
                        raise fault
                    faults.append(fault)
                    continue
                seen[d.key] = d.detail
                resolved.append(d)
            # A faulty item keeps what it defined at the last good load
            faulty = {f.detail for f in faults if f.detail}
            for old in entry.set.values():
                if old.detail and old.detail in faulty and old.key not in seen:
                    seen[old.key] = old.detail
                    resolved.append(old)
            diff = self._diff(entry, resolved)
            result = self._apply({"source": self._state(entry), "diff": diff, "startup": startup})
            if hasattr(result, "__await__"):
                await result
            entry.set = {d.key: d for d in resolved}
            entry.last_loaded_at = self._stamp()
            had_error = entry.error is not None
            messages = [self._message_of(sid, f) for f in faults]
            entry.faults = [{"item": f.detail, "message": m} for f, m in zip(faults, messages)] or None
            if messages:
                more = len(messages) - 1
                entry.error = (messages[0] if more == 0 else f"{messages[0]} (and {more} more faulty {'item' if more == 1 else 'items'})", self._stamp())
                self._report_fault(sid, entry.error[0], startup)
            else:
                entry.error = None
                self._logged.pop(sid, None)
            if diff.added or diff.changed or diff.removed:
                self._info(f"{self.label}: source {sid}: {len(diff.added)} added, {len(diff.changed)} changed, {len(diff.removed)} removed")
            if had_error and entry.error is None and self._on_recovered:
                self._on_recovered({"source": sid})
        except Exception as err:  # noqa: BLE001
            message = self._message_of(sid, err)
            if startup and entry.fail_on_error:
                raise RuntimeError(message) from None
            entry.error = (message, self._stamp())
            entry.faults = None
            self._report_fault(sid, message, startup)

    def _report_fault(self, sid: str, message: str, startup: bool) -> None:
        """A new distinct fault is logged and announced once."""
        if self._logged.get(sid) == message:
            return
        self._logged[sid] = message
        self._warn(message)
        if self._on_error:
            self._on_error({"source": sid, "message": message, "startup": startup})

    @staticmethod
    def _diff(entry: _Entry[TItem, T], resolved: list[ResolvedDefinition[T]]) -> DefinitionDiff[T]:
        keys = {d.key for d in resolved}
        added: list[ResolvedDefinition[T]] = []
        changed: list[ResolvedDefinition[T]] = []
        unchanged = 0
        for d in resolved:
            old = entry.set.get(d.key)
            if old is None:
                added.append(d)
            elif old.hash != d.hash:
                changed.append(d)
            else:
                unchanged += 1
        removed = [d for d in entry.set.values() if d.key not in keys]
        return DefinitionDiff(all=resolved, added=added, changed=changed, removed=removed, unchanged=unchanged)

    def _message_of(self, sid: str, err: BaseException) -> str:
        if isinstance(err, DefinitionSourceError):
            return _format_message(self.label, sid, err.detail, err.path, err.reason)
        text = str(err) or type(err).__name__
        return text if text.startswith(f"{self.label}: source ") else _format_message(self.label, sid, "", "", text)


# ---------------------------------------------------------------------------------------------------------------------------------
# File helpers


def sanitize_source_id(text: str) -> str:
    """``^[a-z0-9][a-z0-9._-]{0,63}$`` out of any text (``@scope/pkg`` is ``scope-pkg``)."""
    ident = re.sub(r"[^a-z0-9._-]+", "-", text.lower())
    ident = re.sub(r"^[^a-z0-9]+", "", ident)[:64]
    return ident if SOURCE_ID_PATTERN.match(ident) else "source"


@dataclass
class FileItem:
    """A text file read by a file source: its text (BOM removed) and its path relative to the base directory."""

    text: str
    detail: str


_GLOB = re.compile(r"[*?]")


def _posix(path: str) -> str:
    return path.replace(os.sep, "/")


def glob_regexp(pattern: str) -> "re.Pattern[str]":
    """A path pattern (``*``, ``**``, ``?``) as a regular expression over ``/``-separated paths."""
    out = []
    i = 0
    while i < len(pattern):
        c = pattern[i]
        if c == "*":
            if pattern[i + 1:i + 2] == "*":
                if pattern[i + 2:i + 3] == "/":
                    out.append("(?:.*/)?")
                    i += 2
                else:
                    out.append(".*")
                    i += 1
            else:
                out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile("".join(out) + r"\Z", re.DOTALL)


def _walk(directory: str, max_depth: float, out: list[str], depth: int = 0) -> None:
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return
    for name in names:
        full = os.path.join(directory, name)
        if os.path.isdir(full):
            if depth < max_depth:
                _walk(full, max_depth, out, depth + 1)
        elif os.path.isfile(full):
            out.append(full)


def _static_root(absolute: str) -> str:
    segments = _posix(absolute).split("/")
    at = next((i for i, s in enumerate(segments) if _GLOB.search(s)), -1)
    if at < 0:
        return os.path.dirname(absolute)
    return "/".join(segments[:at]) or "/"


def _has_extension(file: str, extensions: Sequence[str]) -> bool:
    return any(file.lower().endswith(x.lower()) for x in extensions)


def _absolute(pattern: str, base_dir: str) -> str:
    return _posix(os.path.normpath(pattern if os.path.isabs(pattern) else os.path.join(base_dir, pattern)))


def _expand_pattern(pattern: str, base_dir: str, extensions: Sequence[str]) -> list[str]:
    """The files a pattern names with one of the extensions, absolute and sorted.  A path without wildcards must exist; a pattern that
    matches nothing is fine."""
    absolute = _absolute(pattern, base_dir)
    if not _GLOB.search(pattern):
        if not os.path.exists(absolute):
            raise DefinitionSourceError(pattern, "", "file not found")
        if os.path.isdir(absolute):
            raise DefinitionSourceError(pattern, "", "is a directory (use a directory source, or a pattern like dir/*)")
        return [absolute] if _has_extension(absolute, extensions) else []
    root = _static_root(absolute)
    rest = [p for p in absolute[len(root):].split("/") if p]
    files: list[str] = []
    _walk(root, float("inf") if "**" in absolute else len(rest) - 1, files)
    pattern_re = glob_regexp(absolute)
    return sorted(f for f in map(_posix, files) if pattern_re.match(f) and _has_extension(f, extensions))


def _read_files(files: list[str], base_dir: str) -> list[FileItem]:
    out: list[FileItem] = []
    for file in files:
        rel = _posix(os.path.relpath(file, base_dir))
        detail = file if rel.startswith("../") else rel
        try:
            with open(file, "r", encoding="utf-8") as f:
                text = f.read()
        except (OSError, UnicodeDecodeError) as err:
            raise DefinitionSourceError(detail, "", f"cannot be read: {err}") from None
        out.append(FileItem(text[1:] if text.startswith("﻿") else text, detail))
    return out


#: What a watcher looks at: a directory, how deep below it, and which files count (``None``: every file)
_WatchRoot = tuple[str, float, Optional[Callable[[str], bool]]]


def _walk_files(directory: str, max_depth: float, accept: Optional[Callable[[str], bool]], out: list[tuple[str, int, int]], depth: int = 0) -> None:
    """The (path, mtime, size) of the files that ``accept`` takes; a symlinked directory is not entered."""
    try:
        entries = sorted(os.scandir(directory), key=lambda e: e.name)
    except OSError:
        return
    for entry in entries:
        try:
            if entry.is_dir(follow_symlinks=False):
                if depth < max_depth:
                    _walk_files(entry.path, max_depth, accept, out, depth + 1)
            elif entry.is_file() and (accept is None or accept(_posix(entry.path))):
                st = entry.stat()
                out.append((entry.path, st.st_mtime_ns, st.st_size))
        except OSError:
            continue


def _signature(roots: list[_WatchRoot]) -> tuple:
    """What changes when a file the roots can match is added, removed or edited: names, sizes and modification times."""
    out: list[tuple[str, int, int]] = []
    for root, max_depth, accept in roots:
        _walk_files(root, max_depth, accept, out)
    return tuple(sorted(set(out)))


def _poll_watch(roots: list[_WatchRoot], poll_ms: float, timer: DefinitionTimer) -> Callable[[Callable[[], None]], Callable[[], None]]:
    def watch(on_change: Callable[[], None]) -> Callable[[], None]:
        # The tree is read in a thread, never on the event loop; the baseline is taken when the watch starts and the first poll waits for it
        state: dict[str, Any] = {"signature": None, "handle": None, "stopped": False, "task": None}
        baseline = asyncio.ensure_future(asyncio.to_thread(_signature, roots))

        async def poll() -> None:
            try:
                if state["signature"] is None:
                    state["signature"] = await baseline
                current = await asyncio.to_thread(_signature, roots)
                if not state["stopped"] and current != state["signature"]:
                    state["signature"] = current
                    on_change()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a failed poll is tried again at the next tick
                pass
            if not state["stopped"]:
                state["handle"] = timer.set(tick, poll_ms)

        def tick() -> None:
            if not state["stopped"]:
                state["task"] = asyncio.ensure_future(poll())

        state["handle"] = timer.set(tick, poll_ms)

        def stop() -> None:
            state["stopped"] = True
            timer.clear(state["handle"])
            baseline.cancel()
            if state["task"] is not None:
                state["task"].cancel()

        return stop

    return watch


class _FileSource:
    def __init__(self, id_: str, title: str, kind: str, mode: Optional[str], fail_on_error: Optional[bool]) -> None:
        self.id = id_
        self.title = title
        self.kind = kind
        if mode is not None:
            self.mode = mode
        if fail_on_error is not None:
            self.fail_on_error = fail_on_error


class _FilesSource(_FileSource):
    def __init__(self, patterns: Sequence[str], extensions: Sequence[str], base_dir: str, poll_ms: float, timer: DefinitionTimer, **head: Any) -> None:
        super().__init__(**head)
        self.patterns = [p.strip() for p in patterns if p.strip()]
        self.extensions = list(extensions)
        self.base_dir = base_dir
        self._poll_ms, self._timer = poll_ms, timer

    async def load(self, ctx: DefinitionLoadContext) -> list[FileItem]:
        def read() -> list[FileItem]:
            files: set[str] = set()
            for pattern in self.patterns:
                files.update(_expand_pattern(pattern, self.base_dir, self.extensions))
            return _read_files(sorted(files), self.base_dir)

        return await asyncio.to_thread(read)

    def watch(self, on_change: Callable[[], None]) -> Callable[[], None]:
        roots: list[_WatchRoot] = []
        for pattern in self.patterns:
            absolute = _absolute(pattern, self.base_dir)
            if _GLOB.search(pattern):
                root = _static_root(absolute)
                rest = [p for p in absolute[len(root):].split("/") if p]
                matcher = glob_regexp(absolute)
                extensions = self.extensions
                roots.append((root, float("inf") if "**" in absolute else len(rest) - 1,
                              lambda f, m=matcher, x=extensions: bool(m.match(f)) and _has_extension(f, x)))
            else:
                target = absolute
                roots.append((os.path.dirname(target), 0, lambda f, t=target, x=self.extensions: f == t and _has_extension(f, x)))
        return _poll_watch(roots, self._poll_ms, self._timer)(on_change)


def _head(id_: Optional[str], title: Optional[str], default_id: str, default_title: str, kind: str, mode: Optional[str], fail_on_error: Optional[bool]) -> dict[str, Any]:
    return {"id_": id_ or default_id, "title": title or default_title, "kind": kind, "mode": mode, "fail_on_error": fail_on_error}


def files_source(patterns: Sequence[str], extensions: Sequence[str], *, base_dir: Optional[str] = None, id: Optional[str] = None, title: Optional[str] = None,  # noqa: A002
                 mode: Optional[str] = None, fail_on_error: Optional[bool] = None, poll_ms: float = WATCH_POLL_MS, timer: Optional[DefinitionTimer] = None) -> Any:
    """Text files by path or glob (``*``, ``**``, ``?``) relative to ``base_dir`` (default the working directory).  Watched for changes."""
    return _FilesSource(patterns, extensions, os.path.abspath(base_dir or os.getcwd()), poll_ms, timer or REAL_DEFINITION_TIMER,
                        **_head(id, title, "files", "files", "files", mode, fail_on_error))


class _DirectorySource(_FileSource):
    def __init__(self, directory: str, extensions: Sequence[str], root: str, recursive: bool, poll_ms: float, timer: DefinitionTimer, **head: Any) -> None:
        super().__init__(**head)
        self.directory, self.extensions, self.root, self.recursive = directory, list(extensions), root, recursive
        self._poll_ms, self._timer = poll_ms, timer

    async def load(self, ctx: DefinitionLoadContext) -> list[FileItem]:
        def read() -> list[FileItem]:
            if not os.path.isdir(self.root):
                raise DefinitionSourceError(self.directory, "", "directory not found")
            files: list[str] = []
            _walk(self.root, float("inf") if self.recursive else 0, files)
            return _read_files(sorted(f for f in map(_posix, files) if _has_extension(f, self.extensions)), self.root)

        return await asyncio.to_thread(read)

    def watch(self, on_change: Callable[[], None]) -> Callable[[], None]:
        extensions = self.extensions
        return _poll_watch([(self.root, float("inf") if self.recursive else 0, lambda f: _has_extension(f, extensions))], self._poll_ms, self._timer)(on_change)


def directory_source(directory: str, extensions: Sequence[str], *, recursive: bool = False, base_dir: Optional[str] = None, id: Optional[str] = None,  # noqa: A002
                     title: Optional[str] = None, mode: Optional[str] = None, fail_on_error: Optional[bool] = None, poll_ms: float = WATCH_POLL_MS,
                     timer: Optional[DefinitionTimer] = None) -> Any:
    """Every file of a directory with one of the extensions (and its sub-directories with ``recursive``); ``detail`` is relative to the
    directory.  Watched."""
    root = os.path.abspath(os.path.join(os.path.abspath(base_dir or os.getcwd()), directory))
    return _DirectorySource(directory, extensions, root, recursive, poll_ms, timer or REAL_DEFINITION_TIMER, **_head(id, title, "directory", "directory", "directory", mode, fail_on_error))


class _PackageSource(_FileSource):
    def __init__(self, package_or_dir: str, folder: str, extensions: Sequence[str], resolve_from: Optional[str], **head: Any) -> None:
        super().__init__(**head)
        self.package_or_dir, self.folder, self.extensions, self.resolve_from = package_or_dir, folder, list(extensions), resolve_from

    def _directory(self, is_path: bool) -> str:
        if is_path:
            directory = os.path.abspath(self.package_or_dir)
            if os.path.isdir(os.path.join(directory, self.folder)):
                directory = os.path.join(directory, self.folder)
            return directory
        import sys

        name = self.package_or_dir
        saved = list(sys.path)
        if self.resolve_from:
            sys.path.insert(0, os.path.abspath(self.resolve_from))
        try:
            spec = importlib.util.find_spec(name.replace("-", "_"))
        except (ImportError, ValueError):
            spec = None
        finally:
            sys.path[:] = saved
        if spec is None:
            raise DefinitionSourceError(name, "", "the package is not installed")
        locations = list(spec.submodule_search_locations or [])
        base = locations[0] if locations else os.path.dirname(spec.origin or "")
        return os.path.join(base, self.folder)

    async def load(self, ctx: DefinitionLoadContext) -> list[FileItem]:
        is_path = os.path.isabs(self.package_or_dir) or self.package_or_dir.startswith(".")

        def read() -> list[FileItem]:
            directory = self._directory(is_path)
            if not os.path.isdir(directory):
                raise DefinitionSourceError(self.package_or_dir, "", f'the folder "{self.folder}" does not exist')
            files: list[str] = []
            _walk(directory, float("inf"), files)
            return _read_files(sorted(f for f in map(_posix, files) if _has_extension(f, self.extensions)), directory)

        return await asyncio.to_thread(read)


def package_source(package_or_dir: str, folder: str, extensions: Sequence[str], *, resolve_from: Optional[str] = None, id: Optional[str] = None,  # noqa: A002
                   title: Optional[str] = None, mode: Optional[str] = None, fail_on_error: Optional[bool] = None) -> Any:
    """The ``folder`` of an installed Python package (a package name), or a directory (its ``folder`` sub-folder when there is one, else
    itself).  Never watched."""
    is_path = os.path.isabs(package_or_dir) or package_or_dir.startswith(".")
    label = os.path.basename(os.path.abspath(package_or_dir)) if is_path else package_or_dir
    return _PackageSource(package_or_dir, folder, extensions, resolve_from, **_head(id, title, f"embedded.{sanitize_source_id(label)}", label, "embedded", mode, fail_on_error))
