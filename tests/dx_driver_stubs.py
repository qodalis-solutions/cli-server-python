"""Stand-ins for the data explorer's database drivers, for the tests that run where the drivers are not installed (CI installs
neither the data explorer plugins nor their drivers).  A stand-in is a module whose unknown attributes are mocks; unlike a
``MagicMock`` it keeps what ``monkeypatch`` puts back (a ``MagicMock`` forgets an attribute that was deleted, so a later test
that reads it fails).  A driver that is installed is left alone."""

from __future__ import annotations

import sys
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

_DRIVERS = ("asyncpg", "aiomysql", "pymysql", "pymysql.constants", "pymssql")


class _StubModule(ModuleType):
    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        value = MagicMock()
        setattr(self, name, value)
        return value


def install_driver_stubs() -> None:
    """Puts a stand-in in ``sys.modules`` for each database driver that cannot be imported."""
    for name in _DRIVERS:
        try:
            __import__(name)
        except ImportError:
            sys.modules[name] = _StubModule(name)
    constants = sys.modules["pymysql.constants"]
    if isinstance(constants, _StubModule):
        constants.CLIENT = SimpleNamespace(MULTI_STATEMENTS=1 << 16, FOUND_ROWS=2)
    for name in ("asyncpg", "aiomysql", "pymssql"):
        module = sys.modules[name]
        if isinstance(module, _StubModule):
            module.Error = Exception  # so that ``except driver.Error`` is a valid clause
    asyncpg = sys.modules["asyncpg"]
    if isinstance(asyncpg, _StubModule):
        asyncpg.QueryCanceledError = type("QueryCanceledError", (Exception,), {})
