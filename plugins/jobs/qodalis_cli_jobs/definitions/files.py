"""Jobs from files (contract sections 17 and 12): ``*.job.yaml``, ``*.job.yml``, ``*.job.json`` by path, glob or directory.  The loading, diffing, watching
and error handling is the shared :class:`DefinitionSourceSync` of the abstractions.  A file job is read-only (``origin: file``), follows its file, and keeps the
last good version when the file breaks."""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions import (
    CliAttentionItem,
    DefinitionSourceError,
    DefinitionSourceSync,
    ResolvedDefinition,
    directory_source,
    files_source,
    package_source,
)
from qodalis_cli_server_abstractions.events import CliEventAudience

from .job_yaml import read_job_yaml
from .service import JobDefinitionsService

__all__ = ["JOB_FILE_EXTENSIONS", "JOB_SOURCE_ATTENTION_KIND", "JOB_SOURCE_ERROR_EVENT", "JOB_SOURCE_NOTIFICATION_PREFIX", "JobFileSources", "job_directory", "job_files", "package_jobs"]

JOB_FILE_EXTENSIONS = (".job.yaml", ".job.yml", ".job.json")
JOB_SOURCE_ATTENTION_KIND = "jobs.source"
JOB_SOURCE_NOTIFICATION_PREFIX = "jobs:source:"
JOB_SOURCE_ERROR_EVENT = "job:source-error"


def job_files(patterns: list[str], *, base_dir: Optional[str] = None, id: Optional[str] = None, title: Optional[str] = None,  # noqa: A002
              fail_on_error: Optional[bool] = None, **extra: Any) -> Any:
    """Job files by path or glob (``*``, ``**``): ``*.job.yaml``, ``*.job.yml`` and ``*.job.json``.  Watched."""
    return files_source(patterns, JOB_FILE_EXTENSIONS, base_dir=base_dir, id=id, title=title, fail_on_error=fail_on_error, **extra)


def job_directory(directory: str, *, recursive: bool = False, base_dir: Optional[str] = None, id: Optional[str] = None, title: Optional[str] = None,  # noqa: A002
                  fail_on_error: Optional[bool] = None, **extra: Any) -> Any:
    """Every job file of a directory (and its sub-directories with ``recursive``).  Watched."""
    return directory_source(directory, JOB_FILE_EXTENSIONS, recursive=recursive, base_dir=base_dir, id=id, title=title, fail_on_error=fail_on_error, **extra)


def package_jobs(package_or_dir: str, folder: str = "jobs", *, resolve_from: Optional[str] = None, id: Optional[str] = None, title: Optional[str] = None,  # noqa: A002
                 fail_on_error: Optional[bool] = None) -> Any:
    """The ``jobs/`` folder of an installed Python package (a package name), or of a directory."""
    return package_source(package_or_dir, folder, JOB_FILE_EXTENSIONS, resolve_from=resolve_from, id=id, title=title, fail_on_error=fail_on_error)


def _stable(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


class JobFileSources:
    def __init__(self, service: JobDefinitionsService, notifications: Optional[Callable[[], Any]] = None, event_bus: Optional[Callable[[], Any]] = None,
                 logger: Any = None, clock: Optional[Callable[[], Any]] = None, watch_debounce_ms: Optional[float] = None, timer: Any = None) -> None:
        self.service = service
        self._notifications = notifications or (lambda: None)
        self._event_bus = event_bus or (lambda: None)
        self.logger = logger
        self._started = False
        self._settings_factory: Optional[Callable[[], dict[str, Any]]] = None
        self._settings_signature: Optional[str] = None
        self._tasks: set[asyncio.Task[Any]] = set()
        self.sync: DefinitionSourceSync[Any, dict[str, Any]] = DefinitionSourceSync(
            "Jobs", self._resolve, self._apply, on_error=self._raise, on_recovered=self._recovered, on_removed=self._removed, logger=logger, now=clock,
            watch_debounce_ms=watch_debounce_ms, timer=timer)

    def add(self, source: Any, group: Optional[str] = None) -> None:
        if self._started:
            raise RuntimeError("definition sources are added before the plugin starts")
        self.sync.add(source, group)

    async def add_late(self, source: Any, group: Optional[str] = None) -> None:
        if self._started:
            await self.sync.add_late(source, group)
        else:
            self.sync.add(source, group)

    async def remove_group(self, group: str) -> None:
        await self.sync.remove_group(group)

    async def start(self) -> None:
        """Loads every source; a fault of one with ``fail_on_error`` raises (the plugin then fails to start)."""
        await self.sync.start()
        self._started = True
        notifications = self._notifications()
        if notifications is not None:
            notifications.resolve_missing(JOB_SOURCE_NOTIFICATION_PREFIX, [f"{JOB_SOURCE_NOTIFICATION_PREFIX}{e['source']}" for e in self.sync.errors()])

    def dispose(self) -> None:
        self.sync.dispose()

    def use_settings_sources(self, factory: Callable[[], dict[str, Any]]) -> None:
        """The sources the plugin settings describe; rebuilt by :meth:`refresh_settings_sources` when a setting changes."""
        self._settings_factory = factory
        current = factory()
        self._settings_signature = current["signature"]
        for source in current["sources"]:
            self.sync.add(source, "settings")

    async def refresh_settings_sources(self) -> None:
        if self._settings_factory is None:
            return
        nxt = self._settings_factory()
        if nxt["signature"] == self._settings_signature:
            return
        self._settings_signature = nxt["signature"]
        await self.sync.remove_group("settings")
        for source in nxt["sources"]:
            if self._started:
                try:
                    await self.sync.add_late(source, "settings")
                except Exception as err:  # noqa: BLE001
                    if self.logger is not None:
                        self.logger.warning("jobs: definition source %s: %s", source.id, err)
            else:
                self.sync.add(source, "settings")

    def list(self) -> list[dict[str, Any]]:
        return [{"id": s.id, "title": s.title, "kind": s.kind, "jobs": s.count, **({"lastLoadedAt": s.last_loaded_at} if s.last_loaded_at else {}), **({"error": s.error} if s.error else {}), **({"faults": s.faults} if s.faults else {})}
                for s in self.sync.list()]

    async def reload(self, source_id: str) -> Any:
        """Reloads one source now (a failing load raises, the previous jobs stay)."""
        return await self.sync.reload(source_id)

    def attention(self) -> list[CliAttentionItem]:
        return [CliAttentionItem(id=f"{JOB_SOURCE_ATTENTION_KIND}:{e['source']}", level="error", title=f'Job source "{e["title"]}" failed to load', detail=e["message"], time=e["at"],
                                 source=JOB_SOURCE_ATTENTION_KIND) for e in self.sync.errors()]

    # -- errors -------------------------------------------------------------------------------------------------------------

    def _raise(self, event: dict[str, Any]) -> None:
        source, message, startup = event["source"], event["message"], event["startup"]
        state = self.sync.get(source)
        title = state.title if state else source
        try:
            notifications = self._notifications()
            if notifications is not None:
                notifications.notify({
                    "key": f"{JOB_SOURCE_NOTIFICATION_PREFIX}{source}", "kind": JOB_SOURCE_ATTENTION_KIND, "severity": "error", "title": f'Job source "{title}" failed to load'[:200],
                    "message": message[:2000], "requiredPermission": "jobs:manage", "data": {"source": source}})
        except Exception as err:  # noqa: BLE001
            if self.logger is not None:
                self.logger.warning("jobs: raising the notification of source %s: %s", source, err)
        bus = self._event_bus()
        if bus is not None:
            self._spawn(bus.publish(JOB_SOURCE_ERROR_EVENT, {"source": source, "message": message, "startup": startup}, CliEventAudience(permission="jobs:manage")))

    def _spawn(self, coro: Any) -> None:
        async def run() -> None:
            try:
                await coro
            except Exception:  # noqa: BLE001 - an event nobody hears is not a failure
                pass

        task = asyncio.ensure_future(run())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _recovered(self, event: dict[str, Any]) -> None:
        notifications = self._notifications()
        if notifications is not None:
            notifications.resolve(f"{JOB_SOURCE_NOTIFICATION_PREFIX}{event['source']}")

    async def _removed(self, event: dict[str, Any]) -> None:
        for d in event["removed"]:
            await self.service.remove_file_job(d.key)

    # -- reading and applying -----------------------------------------------------------------------------------------------

    async def _resolve(self, context: dict[str, Any]) -> tuple:
        owner_of = context["owner_of"]
        out: list[ResolvedDefinition] = []
        # A file that cannot be read or does not validate is that file's fault: the others load
        faults: list[DefinitionSourceError] = []
        for item in context["items"]:
            detail = getattr(item, "detail", None) or (item.get("detail") if isinstance(item, dict) else "") or ""
            text = getattr(item, "text", None) if not isinstance(item, dict) else item.get("text")
            mine: list[ResolvedDefinition] = []
            try:
                read = read_job_yaml(text, self.service.file_flows(), True)
                if read["errors"]:
                    first = read["errors"][0]
                    raise DefinitionSourceError(detail, f"line {first['line']}, column {first['column']}", first["message"])
                for job in read["jobs"]:
                    other = owner_of(job["name"])
                    if other:
                        where = f" ({other['detail']})" if other.get("detail") else ""
                        raise DefinitionSourceError(detail, "", f'the name "{job["name"]}" is also defined by source {other["source"]}{where}')
                    if await self.service.has_ui_job(job["name"]):
                        raise DefinitionSourceError(detail, "", f'the name "{job["name"]}" is also used by a job of the Console')
                    mine.append(ResolvedDefinition(job["name"], hashlib.sha256(_stable(job["definition"]).encode("utf-8")).hexdigest(), job["definition"], detail))
            except DefinitionSourceError as err:
                faults.append(err)
                continue
            out.extend(mine)
        return out, faults

    async def _apply(self, context: dict[str, Any]) -> None:
        source, diff = context["source"], context["diff"]
        for d in [*diff.added, *diff.changed]:
            await self.service.apply_file_job(d.value, {"id": source.id, "detail": d.detail or ""})
        for d in diff.removed:
            await self.service.remove_file_job(d.key)
