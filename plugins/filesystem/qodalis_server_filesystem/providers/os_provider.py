"""OS filesystem storage provider with path whitelisting."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import os
import secrets
import shutil
import stat as stat_mod
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import AsyncIterator

from ..errors import (
    FileStorageConflictError,
    FileStorageExistsError,
    FileStorageIsADirectoryError,
    FileStorageNameTooLongError,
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


@contextmanager
def _names_held(path: str):
    """An ``ENAMETOOLONG`` of the operating system (a name over its limit, which counts bytes on Linux; a path over ``PATH_MAX``) is
    :class:`FileStorageNameTooLongError`, the Files API's 400 ``invalid_name``, never a 500."""
    try:
        yield
    except OSError as err:
        if err.errno == errno.ENAMETOOLONG:
            raise FileStorageNameTooLongError(path) from None
        raise


def _makedirs_undoing(resolved: str) -> None:
    """``os.makedirs(exist_ok=True)``; when a folder is refused, the folders this call made are removed again."""
    missing: list[str] = []
    probe = resolved
    while probe and not os.path.isdir(probe) and probe != os.path.dirname(probe):
        missing.append(probe)
        probe = os.path.dirname(probe)
    try:
        os.makedirs(resolved, exist_ok=True)
    except OSError:
        for folder in missing:  # deepest first
            try:
                os.rmdir(folder)
            except OSError:
                pass
        raise


def _remove_partial(dest: str) -> None:
    """What a failed copy or move left at a destination that did not exist before."""
    try:
        if os.path.isdir(dest) and not os.path.islink(dest):
            shutil.rmtree(dest, ignore_errors=True)
        elif os.path.lexists(dest):
            os.remove(dest)
    except OSError:
        pass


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

        fd = await asyncio.to_thread(self._open_checked, resolved, path, os.O_RDONLY)
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as fh:
            return await asyncio.to_thread(fh.read)

    async def write_file(self, path: str, content: str | bytes) -> None:
        resolved = self._validate(path)

        if os.path.isdir(resolved):
            raise FileStorageIsADirectoryError(path)

        parent = os.path.dirname(resolved)
        if not os.path.isdir(parent):
            raise FileStorageNotFoundError(os.path.dirname(path))

        data = content.encode("utf-8") if isinstance(content, str) else content

        def _write() -> None:
            fd = self._open_checked(resolved, path, os.O_WRONLY | os.O_CREAT)
            with os.fdopen(fd, "wb") as fh:
                fh.truncate(0)  # only now that the opened file is known to be inside the roots
                fh.write(data)

        with _names_held(path):
            await asyncio.to_thread(_write)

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
        return self._range_stream(resolved, path, start, end)

    async def _range_stream(self, resolved: str, path: str, start: int, end: int) -> AsyncIterator[bytes]:
        # opened once, checked on the open file, in a thread; every read is a thread too
        fd = await asyncio.to_thread(self._open_checked, resolved, path, os.O_RDONLY)
        with os.fdopen(fd, "rb") as fh:
            await asyncio.to_thread(fh.seek, start)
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
            with os.fdopen(self._open_checked(resolved, path, os.O_RDONLY), "rb") as fh:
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
        """Streams into ``.<random>.qdtmp`` beside the target and renames it onto the target; a failing stream leaves
        the old file and no temporary file."""
        resolved = self._validate(path)
        with _names_held(path):
            _makedirs_undoing(os.path.dirname(resolved))
        if os.path.isdir(resolved):
            await _aclose(content)
            raise FileStorageIsADirectoryError(path)
        # a short name of its own: ``<name>.<random>`` would push a name near the limit over it
        temp = os.path.join(os.path.dirname(resolved), f".{secrets.token_hex(8)}.qdtmp")
        try:
            fd = await asyncio.to_thread(self._open_checked, temp, path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
            with os.fdopen(fd, "wb") as fh:
                async for chunk in content:
                    await asyncio.to_thread(fh.write, chunk)
            with _names_held(path):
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
            with _names_held(path):
                _makedirs_undoing(resolved)
        else:
            parent = os.path.dirname(resolved)
            if not os.path.isdir(parent):
                raise FileStorageNotFoundError(os.path.dirname(path))
            if os.path.exists(resolved):
                return  # already exists
            with _names_held(path):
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

        existed = os.path.lexists(resolved_dest)
        try:
            if os.path.isdir(resolved_src):
                shutil.copytree(resolved_src, resolved_dest)
            else:
                shutil.copy2(resolved_src, resolved_dest)
        except OSError as err:
            if err.errno != errno.ENAMETOOLONG:
                raise
            if not existed:
                _remove_partial(resolved_dest)
            raise FileStorageNameTooLongError(dest) from None
        except shutil.Error as err:  # copytree gathers the errors of its files
            if any("File name too long" in str(why[2]) for why in err.args[0] if len(why) > 2):
                if not existed:
                    _remove_partial(resolved_dest)
                raise FileStorageNameTooLongError(dest) from None
            raise

    async def move(self, src: str, dest: str) -> None:
        resolved_src = self._validate(src)
        resolved_dest = self._validate(dest)
        self._ensure_not_root(resolved_src, src)
        self._ensure_not_root(resolved_dest, dest)

        if not os.path.exists(resolved_src):
            raise FileStorageNotFoundError(src)

        existed = os.path.lexists(resolved_dest)
        try:
            shutil.move(resolved_src, resolved_dest)
        except OSError as err:
            if err.errno != errno.ENAMETOOLONG:
                raise
            if not existed:
                _remove_partial(resolved_dest)
            raise FileStorageNameTooLongError(dest) from None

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
            fd = await asyncio.to_thread(self._open_checked, resolved, path, os.O_RDONLY)
            with os.fdopen(fd, "rb") as fh:
                while True:
                    chunk = await asyncio.to_thread(fh.read, 64 * 1024)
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

    def _path_of_fd(self, fd: int) -> str | None:
        """The path the operating system says an open file is at (``/proc/self/fd`` on Linux, ``F_GETPATH`` on macOS); ``None`` where it cannot say."""
        try:
            return os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            pass
        try:
            import fcntl

            raw = fcntl.fcntl(fd, getattr(fcntl, "F_GETPATH"), b"\0" * 1024)
            return os.fsdecode(raw.split(b"\0", 1)[0]) or None
        except (ImportError, AttributeError, OSError):
            return None

    def _is_inside_roots(self, real: str) -> bool:
        if any(real == allowed or real.startswith(allowed + os.sep) for allowed in self._allowed_paths):
            return True
        # a case-insensitive volume may spell the path of an open file in another case than the root: the same folder by device and inode
        roots = set()
        for allowed in self._allowed_paths:
            try:
                st = os.stat(allowed)
                roots.add((st.st_dev, st.st_ino))
            except OSError:
                continue
        probe = real
        while True:
            try:
                st = os.stat(probe)
                if (st.st_dev, st.st_ino) in roots:
                    return True
            except OSError:
                return False
            parent = os.path.dirname(probe)
            if parent == probe:
                return False
            probe = parent

    def _open_checked(self, resolved: str, path: str, flags: int, mode: int = 0o666) -> int:
        """Opens a validated path ONCE and checks the file that was really opened, so a folder swapped for a symbolic link after ``_validate`` cannot lead out of
        the roots: ``O_NOFOLLOW`` makes a link in the last segment fail; where the system tells the path of an open file (``/proc/self/fd``, macOS ``F_GETPATH``) that
        path must be inside a root, otherwise the path is resolved again and must be the one validated, naming the same device and inode as the open file.  Never
        truncates: a caller that overwrites does it with ``os.ftruncate`` after this check.  Blocking: call it in a thread from async code."""
        try:
            fd = os.open(resolved, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0), mode)
        except FileNotFoundError:
            raise FileStorageNotFoundError(path) from None
        except OSError as err:
            if err.errno == errno.ENAMETOOLONG:
                raise FileStorageNameTooLongError(path) from None
            if err.errno in (errno.ELOOP, errno.EACCES, errno.EPERM):
                raise FileStoragePermissionError(path) from None
            raise
        try:
            real = self._path_of_fd(fd)
            if real is not None:
                inside = self._is_inside_roots(real)
            else:
                st = os.fstat(fd)
                again = os.stat(resolved)
                inside = os.path.realpath(resolved) == resolved and (st.st_dev, st.st_ino) == (again.st_dev, again.st_ino)
            if not inside:
                raise FileStoragePermissionError(path)
        except BaseException:
            os.close(fd)
            raise
        return fd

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
