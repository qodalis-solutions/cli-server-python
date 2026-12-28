"""A SQL connection whose driver pool is created when the first session is taken: a stored connection is opened by ``CliDatabases.database(name)``
without waiting for the server (the Python drivers create their pools with ``await``)."""

from __future__ import annotations

import asyncio
import inspect
from typing import Any, Awaitable, Callable, Optional


class _LazySession:
    def __init__(self, connection: "LazySqlConnection") -> None:
        self._connection = connection
        self._inner: Any = None

    async def __aenter__(self) -> Any:
        inner = await self._connection.ensure()
        self._inner = inner.session()
        return await self._inner.__aenter__()

    async def __aexit__(self, *exc: Any) -> Any:
        return await self._inner.__aexit__(*exc)


class LazySqlConnection:
    """``open()`` gives ``(connection, close)``; it runs once, at the first session (concurrent first sessions wait for the same pool)."""

    def __init__(self, dialect: str, open: Callable[[], Awaitable[tuple[Any, Callable[[], Any]]]], database: Optional[str] = None) -> None:  # noqa: A002
        self.dialect = dialect
        self.database = database
        self._open = open
        self._inner: Any = None
        self._close: Optional[Callable[[], Any]] = None
        self._lock: Optional[asyncio.Lock] = None

    @property
    def opened(self) -> bool:
        return self._inner is not None

    async def ensure(self) -> Any:
        if self._inner is None:
            if self._lock is None:
                self._lock = asyncio.Lock()
            async with self._lock:
                if self._inner is None:
                    self._inner, self._close = await self._open()
        return self._inner

    def session(self) -> Any:
        return _LazySession(self)

    async def close(self) -> None:
        close, self._close, self._inner = self._close, None, None
        if close is not None:
            result = close()
            if inspect.isawaitable(result):
                await result

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_") or self._inner is None:
            raise AttributeError(name)
        return getattr(self._inner, name)
