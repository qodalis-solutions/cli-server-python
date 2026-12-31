"""The file usage registry: plugins tell the filesystem plugin which files they link to, so a delete, move, rename or overwrite
can warn them (CONTRACT.md section 6)."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Protocol, runtime_checkable


@dataclass
class FileUsage:
    """One place a file is used."""

    #: The plugin that uses it (``site``, ``content``, ...).
    plugin: str
    #: What it is used for, for a person (``Site Blog: 3 pages``).
    label: str
    #: Where to see it (a Console route).
    link: str | None = None


@runtime_checkable
class FileUsageProvider(Protocol):
    """What a plugin tells the filesystem plugin about the files it links to.  ``plugin`` and ``usages`` are required; the
    others are optional (``usages_under``, ``on_moved``, ``on_removed``, ``on_changed``), each may be sync or async."""

    plugin: str

    async def usages(self, paths: list[str]) -> dict[str, list[FileUsage]]:
        """Where each of the files is used (a path without usage may be left out of the map)."""
        ...


FileUsageHook = Callable[..., Any]

#: The auth context (``can(permission)``; ``None``: no sign-in, the caller may do everything) of the request whose usages are being asked.  A usage provider that
#: shows what a caller may not see (a site's name, to someone without ``site:read``) reads it; the filesystem routes and the MCP tool ``fs_usage`` set it.
usage_caller: ContextVar[Any] = ContextVar("qd_file_usage_caller", default=None)


class FileUsageRegistry:
    """The registry of :class:`FileUsageProvider` objects."""

    def __init__(self) -> None:
        self._providers: list[Any] = []

    def register(self, provider: Any) -> Callable[[], None]:
        """Adds a provider (one per plugin id: a second one replaces the first).  Returns the function that removes it."""
        self._providers = [p for p in self._providers if p.plugin != provider.plugin]
        self._providers.append(provider)

        def remove() -> None:
            if provider in self._providers:
                self._providers.remove(provider)

        return remove

    def list(self) -> list[Any]:
        return list(self._providers)

    @property
    def size(self) -> int:
        return len(self._providers)


_registry = FileUsageRegistry()


def get_file_usage_registry() -> FileUsageRegistry:
    """The registry of this process."""
    return _registry


def register_file_usage_provider(provider: Any) -> Callable[[], None]:
    """Registers a plugin's usage provider with the registry of the process.  Returns the function that removes it."""
    return _registry.register(provider)


async def call_hook(provider: Any, name: str, *args: Any) -> None:
    """Calls the optional hook ``name`` of a provider (sync or async); nothing when it has none."""
    hook = getattr(provider, name, None)
    if hook is None:
        return
    result = hook(*args)
    if hasattr(result, "__await__"):
        await result
