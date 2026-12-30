"""OS filesystem storage provider with path whitelisting."""

from __future__ import annotations

import asyncio
import hashlib
import os
import secrets
import shutil
import stat as stat_mod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import AsyncIterator

from ..errors import (
    FileStorageConflictError,
    FileStorageExistsError,
    FileStorageIsADirectoryError,
    FileStorageNotADirectoryError,
    FileStorageNotFoundError,
    FileStoragePermissionError,
)
from ..i_file_storage_provider import IFileStorageProvider
from ..models import FileEntry, FileRoot, FileStat, WriteCondition
from ..provider_defaults import with_path_lock


def _etag_of(st: os.stat_result) -> str:
    """The etag of a file on disk: size and modification time in nanoseconds (the finest the file system keeps)."""
    return hashlib.sha256(f"{st.st_size}:{st.st_mtime_ns}".encode("utf-8")).hexdigest()[:32]


@dataclass
class OsProviderOptions:
    """Configuration for :class:`OsFileStorageProvider`.

    Attributes:
        allowed_paths: Absolute directory paths that clients may access.
            Each requested path is resolved and checked against this
            whitelist before any I/O is performed.
    """

    allowed_paths: list[str] = field(default_factory=list)


async def _aclose(stream: object) -> None:
    close = getattr(stream, "aclose", None)
    if close is not None:
        try:
            await close()
        except Exception:  # noqa: BLE001 - a stream that already ended
            pass


class OsFileStorageProvider(IFileStorageProvider):
    """File storage provider backed by the operating system filesystem.

    Access is restricted to the directories listed in *options.allowed_paths*.
    """

    def __init__(self, options: OsProviderOptions) -> None:
        self._allowed_paths = [os.path.realpath(p) for p in options.allowed_paths]

    @property
    def name(self) -> str:
        return "os"

    async def list(self, path: str) -> list[FileEntry]:
        try:
            resolved = self._validate(path)
        except FileStoragePermissionError:
            above = self._folders_toward_roots(path)
            if above is None:
                raise
            return above

        if not os.path.exists(resolved):
            raise FileStorageNotFoundError(path)
        if not os.path.isdir(resolved):
            raise FileStorageNotADirectoryError(path)

        entries: list[FileEntry] = []
        for entry_name in sorted(os.listdir(resolved)):
            full = os.path.join(resolved, entry_name)
            is_link = os.path.islink(full)
            try:
                st = os.stat(full)
            except OSError:
                if not is_link:
                    continue  # removed between listing and stat
                # a broken link is still listed, as a file
                entries.append(FileEntry(name=entry_name, type="file", size=0, modified="", symlink=True))
                continue
            is_dir = stat_mod.S_ISDIR(st.st_mode)
            entries.append(
                FileEntry(
                    name=entry_name,
                    type="directory" if is_dir else "file",
                    size=st.st_size,
                    modified=datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
                    permissions=stat_mod.filemode(st.st_mode),
                    etag=None if is_dir else _etag_of(st),
                    symlink=is_link,
                )
            )
        return entries

    async def read_file(self, path: str) -> str:
        resolved = self._validate(path)

        if not os.path.exists(resolved):
            raise FileStorageNotFoundError(path)
        if os.path.isdir(resolved):
            raise FileStorageIsADirectoryError(path)

        with open(resolved, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()

    async def write_file(self, path: str, content: str | bytes) -> None:
        resolved = self._validate(path)

        if os.path.isdir(resolved):
            raise FileStorageIsADirectoryError(path)

        parent = os.path.dirname(resolved)
        if not os.path.isdir(parent):
            raise FileStorageNotFoundError(os.path.dirname(path))

        if isinstance(content, str):
            with open(resolved, "w", encoding="utf-8") as fh:
                fh.write(content)
        else:
            with open(resolved, "wb") as fh:
                fh.write(content)

    async def stat(self, path: str) -> FileStat:
        resolved = self._validate(path)

        if not os.path.exists(resolved):
            raise FileStorageNotFoundError(path)

        st = os.stat(resolved)
        entry_type = "directory" if stat_mod.S_ISDIR(st.st_mode) else "file"
        return FileStat(
            name=os.path.basename(resolved),
            type=entry_type,
            size=st.st_size,
            created=datetime.fromtimestamp(
                st.st_ctime, tz=timezone.utc
            ).isoformat(),
            modified=datetime.fromtimestamp(
                st.st_mtime, tz=timezone.utc
            ).isoformat(),
            permissions=stat_mod.filemode(st.st_mode),
            etag=None if entry_type == "directory" else _etag_of(st),
        )

    async def roots(self) -> list[FileRoot]:
        return [FileRoot(path=p, name=os.path.basename(p) or p, writable=True) for p in self._allowed_paths]

    async def etag(self, path: str) -> str:
        resolved = self._validate(path)
        try:
            st = os.stat(resolved)
        except OSError:
            raise FileStorageNotFoundError(path) from None
        if stat_mod.S_ISDIR(st.st_mode):
            raise FileStorageIsADirectoryError(path)
        return _etag_of(st)

    def read_range(self, path: str, start: int, end: int) -> AsyncIterator[bytes]:
        """The bytes ``start`` to ``end`` (both inclusive); the path is checked now, the file is read while iterating."""
        resolved = self._validate(path)
        if not os.path.exists(resolved):
            raise FileStorageNotFoundError(path)
        if os.path.isdir(resolved):
            raise FileStorageIsADirectoryError(path)
        return self._range_stream(resolved, start, end)

    @staticmethod
    async def _range_stream(resolved: str, start: int, end: int) -> AsyncIterator[bytes]:
        with open(resolved, "rb") as fh:
            fh.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = await asyncio.to_thread(fh.read, min(64 * 1024, left))
                if not chunk:
                    break
                left -= len(chunk)
                yield chunk

    async def read_bytes(self, path: str, max_bytes: int) -> bytes:
        resolved = self._validate(path)
        if not os.path.exists(resolved):
            raise FileStorageNotFoundError(path)
        if os.path.isdir(resolved):
            raise FileStorageIsADirectoryError(path)

        def _read() -> bytes:
            with open(resolved, "rb") as fh:
                return fh.read(max(max_bytes, 0))

        return await asyncio.to_thread(_read)

    async def write_file_if(self, path: str, content: bytes, condition: WriteCondition) -> str:
        resolved = self._validate(path)
        async with with_path_lock(self, resolved):
            current: str | None = None
            try:
                st = os.stat(resolved)
                if stat_mod.S_ISDIR(st.st_mode):
                    raise FileStorageIsADirectoryError(path)
                current = _etag_of(st)
            except OSError:
                current = None
            if condition.if_none_match == "*" and current is not None:
                raise FileStorageExistsError(path)
            if condition.if_match is not None and (current is None or current != condition.if_match):
                raise FileStorageConflictError(path, current)
            await self.write_file(path, content)
            return await self.etag(path)

    async def write_stream(self, path: str, content: AsyncIterator[bytes], size: int) -> None:
        """Streams into ``<name>.<random>.qdtmp`` beside the target and renames it onto the target; a failing stream leaves
        the old file and no temporary file."""
        resolved = self._validate(path)
        os.makedirs(os.path.dirname(resolved), exist_ok=True)
        if os.path.isdir(resolved):
            await _aclose(content)
            raise FileStorageIsADirectoryError(path)
        temp = f"{resolved}.{secrets.token_hex(6)}.qdtmp"
        try:
            with open(temp, "wb") as fh:
                async for chunk in content:
                    await asyncio.to_thread(fh.write, chunk)
            os.replace(temp, resolved)
        except BaseException:
            try:
                os.remove(temp)
            except OSError:
                pass
            await _aclose(content)
            raise

    async def mkdir(self, path: str, recursive: bool = False) -> None:
        resolved = self._validate(path)

        if recursive:
            os.makedirs(resolved, exist_ok=True)
        else:
            parent = os.path.dirname(resolved)
            if not os.path.isdir(parent):
                raise FileStorageNotFoundError(os.path.dirname(path))
            if os.path.exists(resolved):
                return  # already exists
            os.mkdir(resolved)

    async def remove(self, path: str, recursive: bool = False) -> None:
        resolved = self._validate(path)
        self._ensure_not_root(resolved, path)

        if not os.path.exists(resolved):
            raise FileStorageNotFoundError(path)

        if os.path.isdir(resolved):
            if recursive:
                shutil.rmtree(resolved)
            else:
                os.rmdir(resolved)
        else:
            os.remove(resolved)

    async def copy(self, src: str, dest: str) -> None:
        resolved_src = self._validate(src)
        resolved_dest = self._validate(dest)

        if not os.path.exists(resolved_src):
            raise FileStorageNotFoundError(src)

        if os.path.isdir(resolved_src):
            shutil.copytree(resolved_src, resolved_dest)
        else:
            shutil.copy2(resolved_src, resolved_dest)

    async def move(self, src: str, dest: str) -> None:
        resolved_src = self._validate(src)
        resolved_dest = self._validate(dest)
        self._ensure_not_root(resolved_src, src)
        self._ensure_not_root(resolved_dest, dest)

        if not os.path.exists(resolved_src):
            raise FileStorageNotFoundError(src)

        shutil.move(resolved_src, resolved_dest)

    async def exists(self, path: str) -> bool:
        resolved = self._validate(path)
        return os.path.exists(resolved)

    async def get_download_stream(self, path: str) -> AsyncIterator[bytes]:
        resolved = self._validate(path)

        if not os.path.exists(resolved):
            raise FileStorageNotFoundError(path)
        if os.path.isdir(resolved):
            raise FileStorageIsADirectoryError(path)

        async def _stream() -> AsyncIterator[bytes]:
            with open(resolved, "rb") as fh:
                while True:
                    chunk = fh.read(64 * 1024)
                    if not chunk:
                        break
                    yield chunk

        return _stream()

    async def upload_file(self, path: str, content: bytes) -> None:
        await self.write_file(path, content)

    def _ensure_not_root(self, resolved: str, path: str) -> None:
        """An allowed root itself cannot be removed, moved/renamed or
        replaced: ``rm /srv/files`` would wipe the whole share and leave the
        provider pointing at nothing.

        Raises:
            FileStoragePermissionError: If *resolved* is an allowed root.
        """
        if resolved in self._allowed_paths:
            raise FileStoragePermissionError(path)

    def _folders_toward_roots(self, path: str) -> list[FileEntry] | None:
        """A folder above allowed roots (``/`` with the root ``/srv/files``): only the next folders leading to them
        (``srv``), so a client opening at ``/`` finds its way; ``None`` for a path above no root."""
        resolved = os.path.realpath(path)
        prefix = resolved.rstrip(os.sep) + os.sep
        names = sorted({
            allowed[len(prefix):].split(os.sep, 1)[0]
            for allowed in self._allowed_paths
            if allowed.startswith(prefix) and len(allowed) > len(prefix)
        })
        if not names:
            return None
        entries: list[FileEntry] = []
        for name in names:
            try:
                modified = datetime.fromtimestamp(os.stat(os.path.join(resolved, name)).st_mtime, tz=timezone.utc).isoformat()
            except OSError:
                modified = ""
            entries.append(FileEntry(name=name, type="directory", size=0, modified=modified))
        return entries

    def _validate(self, path: str) -> str:
        """Resolve *path* and check it against the allowed whitelist.

        Returns the resolved absolute path.

        Raises:
            FileStoragePermissionError: If the path is outside allowed dirs.
        """
        resolved = os.path.realpath(path)

        # A symbolic link whose target does not exist cannot be checked against the allowed paths and a write would follow it out of
        # them: refused wherever a path is resolved
        probe = os.path.abspath(path)
        while probe and probe != os.path.dirname(probe):
            if os.path.islink(probe) and not os.path.exists(probe):
                raise FileStoragePermissionError(path)
            probe = os.path.dirname(probe)

        for allowed in self._allowed_paths:
            if resolved == allowed or resolved.startswith(allowed + os.sep):
                return resolved

        raise FileStoragePermissionError(path)

    async def identity_of(self, path: str) -> str | None:
        """What a path really is (device and inode), so a symbolic link or a case variant on a case-insensitive volume is the entry
        it names; ``None`` when it does not exist."""
        try:
            st = os.stat(self._validate(path))
        except (OSError, FileStoragePermissionError):
            return None
        return f"{st.st_dev}:{st.st_ino}"
