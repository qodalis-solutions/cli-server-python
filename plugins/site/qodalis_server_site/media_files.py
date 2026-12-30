"""Where the bytes of uploads are kept (the store keeps their records): one file per media id."""

from __future__ import annotations

import asyncio
import os
import re
from typing import Optional, Protocol


class MediaFiles(Protocol):
    async def put(self, media_id: str, data: bytes) -> None: ...
    async def get(self, media_id: str) -> Optional[bytes]: ...
    async def delete(self, media_id: str) -> None: ...


class MemoryMediaFiles:
    """The in-memory store's files (lost on a restart)."""

    def __init__(self) -> None:
        self._files: dict[str, bytes] = {}

    async def put(self, media_id: str, data: bytes) -> None:
        self._files[media_id] = bytes(data)

    async def get(self, media_id: str) -> Optional[bytes]:
        return self._files.get(media_id)

    async def delete(self, media_id: str) -> None:
        self._files.pop(media_id, None)


_SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}", re.ASCII)


class DiskMediaFiles:
    """Files on local disk under ``dir``, one per media id."""

    def __init__(self, directory: str) -> None:
        self.dir = directory

    async def put(self, media_id: str, data: bytes) -> None:
        if not _SAFE_ID.fullmatch(media_id):
            raise ValueError("unsafe media id")

        def write() -> None:
            os.makedirs(self.dir, exist_ok=True)
            with open(os.path.join(self.dir, media_id), "wb") as f:
                f.write(data)

        await asyncio.to_thread(write)

    async def get(self, media_id: str) -> Optional[bytes]:
        if not _SAFE_ID.fullmatch(media_id):
            return None

        def read() -> Optional[bytes]:
            try:
                with open(os.path.join(self.dir, media_id), "rb") as f:
                    return f.read()
            except OSError:
                return None

        return await asyncio.to_thread(read)

    async def delete(self, media_id: str) -> None:
        if _SAFE_ID.fullmatch(media_id):
            try:
                await asyncio.to_thread(os.remove, os.path.join(self.dir, media_id))
            except OSError:
                pass
