"""The logic of the filesystem API, shared by the HTTP routes, the MCP ``fs_*`` tools and the flow steps: path rules, conditional
writes, batches, search, zip plans and the file usage registry.  ``options`` is read per call (the config provider changes it
live)."""

from __future__ import annotations

import dataclasses
import errno
import functools
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Awaitable, Callable

from qodalis_server_filesystem import (
    FileEntry,
    FileRoot,
    FileStat,
    FileStorageExistsError,
    FileStorageIsADirectoryError,
    FileStorageNotADirectoryError,
    FileStorageNotFoundError,
    FileStoragePermissionError,
    FileUsageRegistry,
    SearchOptions,
    WriteCondition,
    default_etag,
    entry_dict,
    get_file_usage_registry,
    kind_of_mime,
    mime_of,
    open_stream,
    storage_ops,
    with_path_lock,
)
from qodalis_server_filesystem.file_usage import call_hook

from .filesystem_options import FileSystemApiOptions
from .fs_errors import FsApiError, describe_error
from .paths import (
    assert_valid_name,
    base_name_of,
    is_same_or_inside,
    join_paths,
    clean_path,
    normalize_path,
    numbered_name,
    parent_of,
    split_relative_path,
)
from .zip_writer import ZipEntry, zip_stream

logger = logging.getLogger("qodalis_server.filesystem")

#: The values of ``GET /ls``'s ``sort``, ``dir`` and ``kind``.
LIST_SORTS = ("name", "size", "modified", "type")
LIST_DIRS = ("asc", "desc")
LIST_KINDS = ("all", "file", "directory", "image", "video", "audio", "font", "document")

#: The most paths one ``move``, ``copy`` or ``rm`` call takes.
MAX_BATCH_ITEMS = 1000
#: The most results of a ``GET /search`` page's source (hits kept before paging).
MAX_SEARCH_HITS = 10_000


@dataclass
class ListQuery:
    q: str | None = None
    sort: str | None = None
    dir: str | None = None
    kind: str | None = None
    #: Include names starting with ``.``.
    hidden: bool | None = None


@dataclass
class WritePrecondition:
    """The precondition of a write (values without quotes)."""

    if_match: str | None = None
    #: ``*``: only when the file does not exist.
    if_none_match: str | None = None
    #: No precondition at all (the MCP tools and flows; the HTTP route answers 428 instead).
    unconditional: bool = False


@dataclass
class BatchOutcome:
    """The answer of a batch: 200 when at least one item worked, else the status of the first error."""

    status: int
    results: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class UploadFile:
    """One file of an upload."""

    #: The file name of the part.
    name: str
    #: Bytes of the file.
    size: int
    #: A new stream of the bytes (each call reads the file from the start).
    stream: Callable[[], AsyncIterator[bytes]]
    #: The path of the file below the folder, including its name (folder uploads).
    relative_path: str | None = None


@dataclass
class ZipPlan:
    name: str
    entries: list[ZipEntry]
    total_bytes: int


def _u16(text: str) -> bytes:
    """Orders text by UTF-16 code unit, as the other servers do."""
    return text.encode("utf-16-be", "surrogatepass")


def _by_name(a: str, b: str) -> int:
    x, y = _u16(a.lower()), _u16(b.lower())
    if x != y:
        return -1 if x < y else 1
    x, y = _u16(a), _u16(b)
    return -1 if x < y else 1 if x > y else 0


def _extension_of(name: str) -> str:
    dot = name.rfind(".")
    return name[dot + 1:].lower() if dot > 0 else ""


def enrich(entry: FileEntry) -> FileEntry:
    """A file entry with ``mime`` and ``etag`` filled (the default rule) when the storage left them out."""
    if entry.type != "file":
        return entry
    return dataclasses.replace(
        entry, mime=entry.mime or mime_of(entry.name), etag=entry.etag or default_etag(entry.size, entry.modified),
    )


def read_list_query(query: Any) -> ListQuery:
    """Reads and checks the ``sort``, ``dir``, ``kind`` and ``hidden`` query values of ``GET /ls`` (400 ``invalid_request`` for an
    unknown value)."""

    def text(key: str) -> str | None:
        value = query.get(key)
        return value if isinstance(value, str) and value != "" else None

    def choose(key: str, values: tuple[str, ...]) -> str | None:
        value = text(key)
        if value is None:
            return None
        if value not in values:
            raise FsApiError(400, "invalid_request", f"{key} must be one of {', '.join(values)}", {"field": key})
        return value

    hidden = text("hidden")
    if hidden is not None and hidden not in ("0", "1"):
        raise FsApiError(400, "invalid_request", "hidden must be 0 or 1", {"field": "hidden"})
    return ListQuery(
        q=text("q"), sort=choose("sort", LIST_SORTS), dir=choose("dir", LIST_DIRS), kind=choose("kind", LIST_KINDS),
        hidden=None if hidden is None else hidden == "1",
    )


def apply_list_query(entries: list[FileEntry], query: ListQuery, hidden_default: bool, order: bool) -> list[FileEntry]:
    """Applies a :class:`ListQuery`: filters, then orders (folders always first)."""
    kind = query.kind or "all"
    show_hidden = query.hidden if query.hidden is not None else hidden_default

    def keep(e: FileEntry) -> bool:
        if not show_hidden and e.name.startswith("."):
            return False
        if kind == "file":
            return e.type == "file"
        if kind == "directory":
            return e.type == "directory"
        if kind == "all" or e.type == "directory":
            return True
        return kind == kind_of_mime(e.mime or mime_of(e.name))

    result = [e for e in entries if keep(e)]
    if query.q and query.q.strip() != "":
        needle = query.q.strip().lower()
        result = [e for e in result if needle in e.name.lower()]
    if not order and query.sort is None and query.dir is None:
        return result
    sort = query.sort or "name"
    sign = -1 if query.dir == "desc" else 1

    def key(a: FileEntry, b: FileEntry) -> int:
        if sort == "size":
            return (a.size > b.size) - (a.size < b.size)
        if sort == "modified":
            return (a.modified > b.modified) - (a.modified < b.modified)
        if sort == "type":
            x, y = _u16(_extension_of(a.name)), _u16(_extension_of(b.name))
            return (x > y) - (x < y)
        return _by_name(a.name, b.name)

    def compare(a: FileEntry, b: FileEntry) -> int:
        if a.type != b.type:
            return -1 if a.type == "directory" else 1
        return sign * key(a, b) or _by_name(a.name, b.name)

    return sorted(result, key=functools.cmp_to_key(compare))


def _common_folder(folders: list[str]) -> str:
    common = folders[0].split("/")
    for folder in folders[1:]:
        parts = folder.split("/")
        i = 0
        while i < len(common) and i < len(parts) and common[i] == parts[i]:
            i += 1
        common = common[:i]
    joined = "/".join(common)
    return joined or "/"


def _parse_time(text: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return datetime.now(timezone.utc)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


UsageMap = dict[str, list[Any]]


class FileService:
    """The one place of the filesystem API's rules (see CONTRACT.md); ``options`` is read per call."""

    def __init__(
        self, provider: Any, options: FileSystemApiOptions | None = None, usage: FileUsageRegistry | None = None,
    ) -> None:
        self.provider = provider
        self.options = options or FileSystemApiOptions()
        self.usage = usage or get_file_usage_registry()
        self.ops = storage_ops(provider)

    # ----- limits (live)
    @property
    def max_upload_bytes(self) -> int:
        return self.options.max_upload_bytes

    @property
    def max_text_bytes(self) -> int:
        return self.options.max_text_bytes

    @property
    def max_upload_files(self) -> int:
        return self.options.max_upload_files

    @property
    def max_upload_total_bytes(self) -> int:
        return self.options.max_upload_total_bytes

    @property
    def max_zip_entries(self) -> int:
        return self.options.max_zip_entries

    @property
    def max_zip_bytes(self) -> int:
        return self.options.max_zip_bytes

    @property
    def max_visited(self) -> int:
        return self.options.max_visited

    @property
    def search_timeout_ms(self) -> int:
        return self.options.search_timeout_ms

    # ----- reading
    async def roots(self) -> list[FileRoot]:
        return await self.ops.roots()

    async def list(
        self, path: str, query: ListQuery | None = None, hidden_default: bool = True, order: bool = False,
    ) -> list[FileEntry]:
        """The entries of a folder, with ``mime`` and ``etag``, filtered and ordered by ``query``."""
        entries = [enrich(e) for e in await self.provider.list(clean_path(path))]
        return apply_list_query(entries, query or ListQuery(), hidden_default, order)

    async def stat(self, path: str) -> FileStat:
        """The metadata of a file or folder; files get ``etag`` and ``mime``."""
        path = clean_path(path)
        stat = await self.provider.stat(path)
        if stat.type != "file":
            return stat
        return dataclasses.replace(stat, mime=stat.mime or mime_of(stat.name), etag=stat.etag or await self.ops.etag(path))

    async def stat_file(self, path: str) -> FileStat:
        """A file's stat, refusing a folder (400 ``is_a_directory``)."""
        path = clean_path(path)
        stat = await self.stat(path)
        if stat.type == "directory":
            raise FileStorageIsADirectoryError(path)
        return stat

    async def cat(self, path: str) -> tuple[str, str]:
        """A text file as ``(content, etag)``: 413 ``too_large`` over ``max_text_bytes`` (before reading it), 415 ``not_text``
        when it is not valid UTF-8."""
        path = clean_path(path)
        stat = await self.stat_file(path)
        limit = self.max_text_bytes
        if stat.size > limit:
            raise FsApiError(413, "too_large", f"The file is {stat.size} bytes: at most {limit} can be read as text", {"limit": limit})
        data = await self.ops.read_bytes(path, limit + 1)
        if len(data) > limit:
            raise FsApiError(413, "too_large", f"The file is larger than {limit} bytes", {"limit": limit})
        try:
            return data.decode("utf-8"), stat.etag or ""
        except UnicodeDecodeError:
            raise FsApiError(415, "not_text", "The file is not valid UTF-8 text") from None

    async def read_bytes(self, path: str, max_bytes: int) -> bytes:
        """The up to ``max_bytes`` first bytes of a file."""
        path = clean_path(path)
        return await self.ops.read_bytes(path, max_bytes)

    # ----- writing
    async def mkdir(self, path: str) -> None:
        """Creates folders (and missing parents); every segment follows the name rules."""
        path = clean_path(path)
        for segment in [s for s in path.split("/") if s != ""]:
            assert_valid_name(segment)
        await self.provider.mkdir(path, True)

    def _check_size(self, size: int) -> None:
        limit = self.max_upload_bytes
        if size > limit:
            raise FsApiError(413, "too_large", f"File too large: the upload limit is {limit} bytes", {"limit": limit})

    async def _ensure_parents(self, path: str) -> None:
        """A write to a path whose parent folders are missing creates them (the names were checked by ``_check_new_parents``), on every storage."""
        parent = parent_of(path)
        if parent != "/" and not await self.provider.exists(parent):
            await self.provider.mkdir(parent, True)

    async def write(self, path: str, content: bytes, precondition: WritePrecondition) -> dict[str, Any]:
        """Writes a file.  ``If-Match`` (an etag): 412 ``conflict`` (with the current ``etag``, ``None`` when the file is gone) when it
        differs; ``If-None-Match: *``: 409 ``exists`` when the file is there; neither (and not ``unconditional``): 428
        ``precondition_required``."""
        assert_valid_name(base_name_of(path))
        path = clean_path(path)
        await self._check_new_parents(path)
        self._check_size(len(content))
        existed = True
        if precondition.unconditional and precondition.if_match is None and precondition.if_none_match is None:
            await self._ensure_parents(path)
            existed = await self.provider.exists(path)
            await self.provider.write_file(path, content)
            etag = await self.ops.etag(path)
        else:
            if_match = precondition.if_match
            if if_match is None and precondition.if_none_match is None:
                raise FsApiError(428, "precondition_required", "Send If-Match with the etag you read, or If-None-Match: * to create a file")
            if if_match == "*":
                # "any existing file": the condition is the etag it has now
                try:
                    if_match = await self.ops.etag(path)
                except FileStorageNotFoundError:
                    if_match = ""
            if precondition.if_none_match is not None and precondition.if_none_match != "*":
                raise FsApiError(400, "invalid_request", "If-None-Match must be *", {"field": "If-None-Match"})
            existed = if_match is not None
            if not existed:
                await self._ensure_parents(path)
            etag = await self.ops.write_file_if(path, content, WriteCondition(if_match, precondition.if_none_match))
        if existed:
            await self._notify([path], "on_changed")
        stat = await self.provider.stat(path)
        return {"etag": etag, "size": stat.size, "modified": stat.modified}

    # ----- rename, move, copy, remove
    async def rename(self, path: str, name: Any) -> dict[str, Any]:
        """A new name in the same folder (409 ``exists``); a used file's links follow it."""
        assert_valid_name(name)
        source = clean_path(path)
        dest = join_paths(parent_of(source), name)
        if dest == source:
            return {"path": dest}
        if await self.provider.exists(dest):
            raise FsApiError(409, "exists", f"Path already exists: {dest}")
        warning = await self._relocate(source, dest)
        return {"path": dest, **({"warning": warning} if warning else {})}

    async def move(self, sources: Any, to: Any, overwrite: bool = False) -> BatchOutcome:
        """Moves each of ``sources`` into the folder ``to`` (per item results)."""
        items = self._read_sources(sources)
        folder = await self._target_folder(to)

        async def one(source: str) -> dict[str, Any]:
            src = clean_path(source)
            dest = join_paths(folder, base_name_of(src))
            if src == "/":
                raise FsApiError(400, "invalid_target", "The root cannot be moved")
            if dest == src:
                return {"path": dest}
            stat = await self.provider.stat(src)
            if stat.type == "directory" and (is_same_or_inside(src, folder) or await self._alias_inside(src, folder)):
                raise FsApiError(400, "invalid_target", "A folder cannot be moved into itself")
            overwritten: str | None = None
            if await self.provider.exists(dest):
                if not overwrite:
                    raise FsApiError(409, "exists", f"Path already exists: {dest}")
                overwritten = await self._remove_for_overwrite(src, dest)
            warning = await self._relocate(src, dest) or overwritten
            return {"path": dest, **({"warning": warning} if warning else {})}

        return await self._batch(items, one)

    async def copy(self, sources: Any, to: Any, overwrite: bool = False) -> BatchOutcome:
        """Copies each of ``sources`` into the folder ``to``; a name clash without ``overwrite`` gets `` (2)``, `` (3)`` ... before
        the extension."""
        items = self._read_sources(sources)
        folder = await self._target_folder(to)

        async def one(source: str) -> dict[str, Any]:
            src = clean_path(source)
            if src == "/":
                raise FsApiError(400, "invalid_target", "The root cannot be copied")
            stat = await self.provider.stat(src)
            if stat.type == "directory" and (is_same_or_inside(src, folder) or await self._alias_inside(src, folder)):
                raise FsApiError(400, "invalid_target", "A folder cannot be copied into itself")
            name = base_name_of(src)
            dest = join_paths(folder, name)
            warning: str | None = None
            if await self.provider.exists(dest):
                if overwrite:
                    warning = await self._remove_for_overwrite(src, dest)
                else:
                    n = 2
                    while True:
                        dest = join_paths(folder, numbered_name(name, n, stat.type == "file"))
                        if not await self.provider.exists(dest):
                            break
                        if n > 10_000:
                            raise FsApiError(409, "exists", "No free name found")
                        n += 1
            await self.provider.copy(src, dest)
            return {"path": dest, **({"warning": warning} if warning else {})}

        return await self._batch(items, one)

    async def remove(self, path: str, recursive: bool = True, force: bool = False) -> dict[str, Any]:
        """Deletes a file or folder.  A used file, or a folder with a used file inside, is refused (409 ``in_use`` with the usages)
        unless ``force``.  ``recursive`` defaults to true (what ``DELETE /rm`` always did)."""
        target = clean_path(path)
        if target == "/":
            raise FsApiError(400, "invalid_target", "The root cannot be deleted")
        stat = await self.provider.stat(target)
        warning: str | None = None
        used: list[tuple[Any, UsageMap]] = []
        if self.usage.size > 0:
            used, unknown = await self._used_under(target, stat.type == "directory")
            if unknown:
                warning = "usage_unknown"
            listed = self._list_usages(used)
            if not force and listed:
                raise FsApiError(409, "in_use", f"The file is used: {', '.join(u['path'] for u in listed)}", {"usages": listed})
        try:
            await self.provider.remove(target, recursive)
        except (FileStorageNotADirectoryError, OSError) as err:
            # A folder with content, asked to go without ``recursive``: the contract's code is ``is_a_directory``
            not_empty = isinstance(err, FileStorageNotADirectoryError) or getattr(err, "errno", None) in (errno.ENOTEMPTY, errno.EEXIST)
            if stat.type == "directory" and not recursive and not_empty:
                raise FileStorageIsADirectoryError(target) from None
            raise
        for provider, mapping in used:
            for used_path in mapping:
                try:
                    await call_hook(provider, "on_removed", used_path)
                except Exception as err:  # noqa: BLE001
                    logger.warning("File usage provider %s failed on removal of %s: %s", provider.plugin, used_path, err)
                    warning = "usage_unknown"
        return {"path": target, **({"warning": warning} if warning else {})}

    async def remove_many(self, paths: Any, recursive: bool = True, force: bool = False) -> BatchOutcome:
        """Deletes several (per item results; ``usages`` on an ``in_use`` item)."""

        async def one(path: str) -> dict[str, Any]:
            result = await self.remove(path, recursive, force)
            return {"path": result["path"], "deleted": True, **({"warning": result["warning"]} if result.get("warning") else {})}

        return await self._batch(self._read_sources(paths, "paths"), one)

    # ----- upload
    async def upload(self, folder: str, files: list[UploadFile], conflict: str) -> BatchOutcome:
        """Stores the files of a multipart upload below the folder ``path``: ``conflict`` decides what a name clash does (``fail``:
        that file is an ``exists`` error, ``replace``, ``rename``: `` (2)``...).  Each file's ``relative_path`` is checked segment by
        segment and its folders are created.  Per file results."""
        base = clean_path(folder)
        stat = await self.provider.stat(base)
        if stat.type != "directory":
            raise FileStorageNotADirectoryError(base)
        results: list[dict[str, Any]] = []
        first_error: int | None = None
        for file in files:
            source = file.relative_path if file.relative_path is not None else file.name
            try:
                results.append(await self._store_upload(base, file, conflict))
            except Exception as err:  # noqa: BLE001
                status, code, message, _ = describe_error(err)
                if first_error is None:
                    first_error = status
                if status >= 500:
                    logger.error("Upload of %s failed: %s", source, message)
                results.append({"from": source, "error": message, "code": code})
        status = (first_error or 400) if results and all("error" in r for r in results) else 200
        return BatchOutcome(status, results)

    async def _store_upload(self, base: str, file: UploadFile, conflict: str) -> dict[str, Any]:
        source = file.relative_path if file.relative_path is not None else file.name
        segments = split_relative_path(file.relative_path) if file.relative_path is not None else [file.name]
        if file.relative_path is None:
            assert_valid_name(file.name)
        name = segments[-1]
        self._check_size(file.size)
        folder = base
        for segment in segments[:-1]:
            folder = join_paths(folder, segment)
        if folder != base:
            await self.provider.mkdir(folder, True)
        dest = join_paths(folder, name)
        replaced = False
        if await self.provider.exists(dest):
            if conflict == "fail":
                raise FsApiError(409, "exists", f"Path already exists: {dest}")
            if conflict == "replace":
                replaced = True
            else:
                n = 2
                while True:
                    dest = join_paths(folder, numbered_name(name, n))
                    if not await self.provider.exists(dest):
                        break
                    if n > 10_000:
                        raise FsApiError(409, "exists", "No free name found")
                    n += 1
        await self.ops.write_stream(dest, file.stream(), file.size)
        warning = await self._notify([dest], "on_changed") if replaced else None
        return {
            "from": source, "path": dest, "size": file.size, "etag": await self.ops.etag(dest),
            **({"warning": warning} if warning else {}),
        }

    async def upload_at(self, path: str, size: int, stream: Callable[[], AsyncIterator[bytes]]) -> dict[str, Any]:
        """The upload of before: the file lands exactly at ``path``, replacing what is there."""
        assert_valid_name(base_name_of(path))
        path = clean_path(path)
        await self._check_new_parents(path)
        self._check_size(size)
        await self._ensure_parents(path)
        existed = self.usage.size > 0 and await self.provider.exists(path)
        await self.ops.write_stream(path, stream(), size)
        if existed:
            await self._notify([path], "on_changed")
        return {"path": path, "size": size}

    async def write_streamed(
        self, path: str, size: int, stream: Callable[[], AsyncIterator[bytes]], precondition: WritePrecondition,
    ) -> dict[str, Any]:
        """``write`` for a body too large to hold (a spooled file): the condition is checked under the per-path lock of this process,
        then the stream is written.  (Small bodies go through ``write``, which uses a storage's native condition, e.g. S3's.)"""
        assert_valid_name(base_name_of(path))
        path = clean_path(path)
        await self._check_new_parents(path)
        self._check_size(size)
        if precondition.if_match is None and precondition.if_none_match is None and not precondition.unconditional:
            raise FsApiError(428, "precondition_required", "Send If-Match with the etag you read, or If-None-Match: * to create a file")
        if precondition.if_none_match is not None and precondition.if_none_match != "*":
            raise FsApiError(400, "invalid_request", "If-None-Match must be *", {"field": "If-None-Match"})
        async with with_path_lock(self.provider, path):
            current: str | None = None
            try:
                current = await self.ops.etag(path)
            except FileStorageNotFoundError:
                current = None
            if precondition.if_none_match == "*" and current is not None:
                raise FsApiError(409, "exists", f"Path already exists: {path}")
            if precondition.if_match is not None and (
                current is None or (precondition.if_match != "*" and precondition.if_match != current)
            ):
                raise FsApiError(412, "conflict", "The file changed since it was read", {"etag": current})
            if current is None:
                await self._ensure_parents(path)
            await self.ops.write_stream(path, stream(), size)
            existed = current is not None
        if existed:
            await self._notify([path], "on_changed")
        stat = await self.provider.stat(path)
        return {"etag": await self.ops.etag(path), "size": stat.size, "modified": stat.modified}

    # ----- search
    async def search(self, root: str, q: Any) -> tuple[list[dict[str, Any]], bool]:
        """Entries below ``root`` whose name contains ``q`` as ``(items, truncated)``: stops at ``max_visited`` entries or
        ``search_timeout_ms``."""
        root = clean_path(root)
        if not isinstance(q, str) or q.strip() == "":
            raise FsApiError(400, "invalid_request", "Missing required query parameter: q", {"field": "q"})
        result = await self.ops.search(
            root, q, SearchOptions(limit=MAX_SEARCH_HITS, max_visited=self.max_visited, timeout_ms=self.search_timeout_ms),
        )
        items = [{**entry_dict(enrich(hit.entry)), "path": hit.path} for hit in result.items]
        items.sort(key=functools.cmp_to_key(lambda a, b: _by_name(a["path"], b["path"])))
        return items, result.truncated

    # ----- usage
    async def usages(self, paths: Any) -> dict[str, Any]:
        """Where each path is used (a folder: what is used below it)."""
        requested = [clean_path(p) for p in self._read_sources(paths, "paths")]
        items: list[dict[str, Any]] = []
        unknown = False
        for path in requested:
            merged: list[dict[str, Any]] = []
            if self.usage.size > 0:
                stat = await self.provider.stat(path)
                used, was_unknown = await self._used_under(path, stat.type == "directory")
                unknown = unknown or was_unknown
                for _, mapping in used:
                    for found in mapping.values():
                        for u in found:
                            row = _usage_dict(u)
                            if row not in merged:
                                merged.append(row)
            items.append({"path": path, "usages": merged})
        return {"items": items, **({"warning": "usage_unknown"} if unknown else {})}

    # ----- zip
    async def plan_zip(self, paths: Any, name: Any = None) -> ZipPlan:
        """The entries of a zip of ``paths``, stored relative to their common folder.  Checked here, before any byte is sent: the
        limits ``max_zip_entries`` and ``max_zip_bytes`` (413 ``too_large``).  Symbolic links are skipped, never followed."""
        selected = list(dict.fromkeys(clean_path(p) for p in self._read_sources(paths, "paths")))
        if "/" in selected:
            raise FsApiError(400, "invalid_target", "The root cannot be zipped")
        archive = "files.zip"
        if name is not None and name != "":
            assert_valid_name(name)
            archive = name if name.lower().endswith(".zip") else f"{name}.zip"
        elif len(selected) == 1:
            archive = f"{base_name_of(selected[0])}.zip"
        common = _common_folder([parent_of(p) for p in selected])
        max_entries = self.max_zip_entries
        max_bytes = self.max_zip_bytes
        entries: list[ZipEntry] = []
        seen: set[str] = set()
        total = 0

        def too_large(what: str, limit: int) -> None:
            raise FsApiError(413, "too_large", f"The zip would have too many {what}: the limit is {limit}", {"limit": limit})

        def add(zip_name: str, entry: FileEntry, path: str | None = None) -> None:
            nonlocal total
            zip_name = _safe_zip_name(zip_name)
            if not zip_name.strip("/"):
                return
            if zip_name in seen:
                return
            seen.add(zip_name)
            if len(entries) >= max_entries:
                too_large("entries", max_entries)
            if entry.type == "file":
                total += entry.size
                if total > max_bytes:
                    too_large("bytes", max_bytes)
            modified = _parse_time(entry.modified) if entry.modified else datetime.now(timezone.utc)
            opener = None
            if entry.type == "file" and path:
                opener = functools.partial(_open_lazy, self.provider, path)
            entries.append(ZipEntry(name=zip_name, modified=modified, size=entry.size, open=opener))

        def relative(path: str) -> str:
            return path[1:] if common == "/" else path[len(common) + 1:]

        for path in selected:
            siblings = await self.provider.list(parent_of(path))
            found = next((e for e in siblings if e.name == base_name_of(path)), None)
            if found is None:
                raise FileStorageNotFoundError(path)
            if found.symlink:
                raise FsApiError(400, "invalid_target", "Symbolic links are not zipped")
            if found.type == "file":
                add(relative(path), found, path)
                continue
            add(f"{relative(path)}/", found)
            queue = [path]
            while queue:
                folder = queue.pop(0)
                for child in await self.provider.list(folder):
                    if child.symlink:
                        continue
                    child_path = join_paths(folder, child.name)
                    if child.type == "directory":
                        add(f"{relative(child_path)}/", child)
                        queue.append(child_path)
                    else:
                        add(relative(child_path), child, child_path)
        return ZipPlan(archive, entries, total)

    def zip(self, plan: ZipPlan) -> AsyncIterator[bytes]:
        """The zip of a plan as a stream."""
        return zip_stream(plan.entries, plan.total_bytes + 1024)

    # ----- internals
    def _read_sources(self, value: Any, field_name: str = "from") -> list[str]:
        if (
            not isinstance(value, list) or len(value) == 0 or len(value) > MAX_BATCH_ITEMS
            or not all(isinstance(v, str) and v != "" for v in value)
        ):
            raise FsApiError(400, "invalid_request", f"{field_name} must be a list of 1 to {MAX_BATCH_ITEMS} paths", {"field": field_name})
        return value

    async def _target_folder(self, to: Any) -> str:
        if not isinstance(to, str) or to == "":
            raise FsApiError(400, "invalid_request", "Missing required field: to", {"field": "to"})
        folder = clean_path(to)
        stat = await self.provider.stat(folder)
        if stat.type != "directory":
            raise FileStorageNotADirectoryError(folder)
        return folder

    async def _batch(self, items: list[str], fn: Callable[[str], Awaitable[dict[str, Any]]]) -> BatchOutcome:
        results: list[dict[str, Any]] = []
        first_error: int | None = None
        for source in items:
            try:
                results.append({"from": source, **await fn(source)})
            except Exception as err:  # noqa: BLE001
                status, code, message, extra = describe_error(err)
                if first_error is None:
                    first_error = status
                if status >= 500:
                    logger.error("Failed on %s: %s", source, message)
                row: dict[str, Any] = {"from": source, "error": message, "code": code}
                if code == "in_use":
                    row["usages"] = extra.get("usages")
                results.append(row)
        return BatchOutcome(200 if not all("error" in r for r in results) else (first_error or 400), results)

    async def _check_new_parents(self, path: str) -> None:
        """The name rules for every parent folder a write would create (a storage that makes missing parents does it with no rule)."""
        segments = [seg for seg in parent_of(path).split("/") if seg]
        folder = "/"
        for segment in segments:
            folder = join_paths(folder, segment)
            try:
                if await self.provider.exists(folder):
                    continue
            except FileStoragePermissionError:
                continue  # above the storage's roots (the OS storage): not a folder this write creates
            for rest in segments[segments.index(segment):]:
                assert_valid_name(rest)
            return

    async def _alias_inside(self, container: str, inner: str) -> bool:
        """Whether ``inner`` is ``container`` or below it by what the storage says they are (a symbolic link, a case variant on a
        case-insensitive volume): the optional provider member ``identity_of``; ``False`` for a storage without it."""
        identity_of = getattr(self.provider, "identity_of", None)
        if identity_of is None:
            return False
        wanted = await identity_of(container)
        if wanted is None:
            return False
        current = inner
        while True:
            if await identity_of(current) == wanted:
                return True
            parent = parent_of(current)
            if parent == current:
                return False
            current = parent

    async def _remove_for_overwrite(self, src: str, dest: str) -> str | None:
        """What an overwrite takes away first.  A destination that is, or holds, the source (also by alias) would delete the source
        before the copy or move runs (400 ``invalid_target``, nothing removed).  A destination folder goes through the delete guard (409
        ``in_use``, the providers told ``on_removed``); a destination file that is used is replaced and its providers told
        ``on_changed``.  Returns the warning (``usage_unknown``)."""
        if is_same_or_inside(dest, src) or await self._alias_inside(dest, src):
            raise FsApiError(400, "invalid_target", "The destination is, or contains, the source")
        if (await self.provider.stat(dest)).type == "directory":
            return (await self.remove(dest, True, False)).get("warning")
        await self.provider.remove(dest, True)
        return await self._notify([dest], "on_changed")

    async def _relocate(self, source: str, dest: str) -> str | None:
        """Moves ``source`` to ``dest`` and tells the usage providers (the files used below ``source`` follow)."""
        stat = await self.provider.stat(source)
        used: list[tuple[Any, UsageMap]] = []
        unknown = False
        if self.usage.size > 0:
            used, unknown = await self._used_under(source, stat.type == "directory")
        await self.provider.move(source, dest)
        warning = "usage_unknown" if unknown else None
        for provider, mapping in used:
            for used_path in mapping:
                target = dest if used_path == source else dest + used_path[len(source):]
                try:
                    await call_hook(provider, "on_moved", used_path, target)
                except Exception as err:  # noqa: BLE001
                    logger.warning("File usage provider %s failed on move of %s: %s", provider.plugin, used_path, err)
                    warning = "usage_unknown"
        return warning

    async def _notify(self, paths: list[str], hook: str) -> str | None:
        """Calls ``hook`` of every provider that reports usage for the paths; returns ``usage_unknown`` when one failed."""
        if self.usage.size == 0:
            return None
        warning: str | None = None
        for provider in self.usage.list():
            try:
                mapping = await provider.usages(paths)
                for path, found in mapping.items():
                    if found:
                        await call_hook(provider, hook, path)
            except Exception as err:  # noqa: BLE001
                logger.warning("File usage provider %s failed: %s", provider.plugin, err)
                warning = "usage_unknown"
        return warning

    async def _used_under(self, path: str, is_folder: bool) -> tuple[list[tuple[Any, UsageMap]], bool]:
        """The usages at ``path`` or (a folder) below it, per provider.  A provider that raises is skipped: ``unknown``."""
        used: list[tuple[Any, UsageMap]] = []
        unknown = False
        below: list[str] | None = None
        for provider in self.usage.list():
            try:
                if not is_folder:
                    mapping = await provider.usages([path])
                elif getattr(provider, "usages_under", None) is not None:
                    mapping = await provider.usages_under(path)
                else:
                    if below is None:
                        below, truncated = await self._files_below(path)
                        # The walk stopped at ``max_visited``: files beyond it are not checked, which the answer says (``usage_unknown``)
                        unknown = unknown or truncated
                    mapping = await provider.usages(below) if below else {}
                filtered = {p: found for p, found in mapping.items() if found}
                if filtered:
                    used.append((provider, filtered))
            except Exception as err:  # noqa: BLE001
                logger.warning("File usage provider %s failed: %s", provider.plugin, err)
                unknown = True
        return used, unknown

    @staticmethod
    def _list_usages(used: list[tuple[Any, UsageMap]]) -> list[dict[str, Any]]:
        by_path: dict[str, list[dict[str, Any]]] = {}
        for _, mapping in used:
            for path, found in mapping.items():
                by_path.setdefault(path, []).extend(_usage_dict(u) for u in found)
        return [{"path": path, "usages": usages} for path, usages in by_path.items()]

    async def _files_below(self, folder: str) -> tuple[list[str], bool]:
        """Every file below a folder and whether the walk was cut short (bounded by ``max_visited``; symbolic links are not followed)."""
        files: list[str] = []
        queue = [folder]
        visited = 0
        truncated = False
        while queue and not truncated:
            current = queue.pop(0)
            try:
                entries = await self.provider.list(current)
            except (FileStoragePermissionError, FileStorageNotFoundError):
                continue
            for entry in entries:
                if visited >= self.max_visited:
                    truncated = True
                    break
                visited += 1
                if entry.symlink:
                    continue
                path = join_paths(current, entry.name)
                if entry.type == "directory":
                    queue.append(path)
                else:
                    files.append(path)
        return files, truncated


def _safe_zip_name(name: str) -> str:
    """An entry name that unpacks inside the target folder: ``\\`` becomes ``_`` (a Linux name may hold one) and ``.`` and ``..``
    segments are dropped (an S3 key made outside the API may hold them)."""
    segments = [seg for seg in name.replace("\\", "_").split("/") if seg not in ("", ".", "..")]
    return "/".join(segments) + ("/" if name.endswith("/") and segments else "")


def _usage_dict(usage: Any) -> dict[str, Any]:
    if isinstance(usage, dict):
        return usage
    row = {"plugin": usage.plugin, "label": usage.label}
    if getattr(usage, "link", None) is not None:
        row["link"] = usage.link
    return row


async def _open_lazy(provider: Any, path: str) -> AsyncIterator[bytes]:
    stream = await open_stream(provider, path)
    async for chunk in stream:
        yield chunk
