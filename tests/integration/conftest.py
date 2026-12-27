"""Shared fixtures of the integration tests against real databases (they run only when the ``DX_IT_*`` variables are set)."""

from __future__ import annotations

import os
import re
import sys
from typing import Iterator
from urllib.parse import unquote, urlparse

import pytest

# Without any ``DX_IT_*`` variable (CI installs neither the data explorer plugins nor their drivers) the modules here are not even
# imported: they import the plugin packages and their drivers at the top.
_ENABLED = any(name.startswith("DX_IT_") and value for name, value in os.environ.items())


def pytest_ignore_collect(collection_path: object, config: object) -> bool | None:
    """Leaves out the test modules of this folder while no real database is configured."""
    return True if not _ENABLED and str(collection_path).endswith(".py") and os.path.basename(str(collection_path)).startswith("test_") else None


_PLUGINS_ROOT = os.path.join(os.path.dirname(__file__), "..", "..", "plugins")
for _plugin in sorted(os.listdir(_PLUGINS_ROOT)):
    _path = os.path.join(_PLUGINS_ROOT, _plugin)
    if _plugin.startswith("data-explorer") and _path not in sys.path:
        sys.path.insert(0, _path)


def _mssql_connect(url: str, database: str):  # type: ignore[no-untyped-def]
    import pymssql

    parsed = urlparse(url)
    return pymssql.connect(
        server=parsed.hostname, port=parsed.port or 1433, user=unquote(parsed.username or ""), password=unquote(parsed.password or ""),
        database=database, autocommit=True, login_timeout=15,
    )


@pytest.fixture(scope="session", autouse=True)
def mssql_database() -> Iterator[None]:
    """The SQL Server database of ``DX_IT_MSSQL`` (``it_py_mssql``): created when it is missing, dropped at the end when this run created it.  Only a
    database of this test run's own name is created or dropped, and no statement touches the instance."""
    url = os.environ.get("DX_IT_MSSQL")
    if not url:
        yield
        return
    name = urlparse(url).path[1:]
    if not re.fullmatch(r"it_py[A-Za-z0-9_]*", name):
        # A database the owner chose (tempdb, a shared one): not ours to create or drop
        yield
        return
    created = False
    master = _mssql_connect(url, "master")
    try:
        cursor = master.cursor()
        cursor.execute("SELECT DB_ID(%s)", (name,))
        if cursor.fetchone()[0] is None:
            cursor.execute(f"CREATE DATABASE [{name}]")
            created = True
    finally:
        master.close()
    try:
        yield
    finally:
        if created:
            master = _mssql_connect(url, "master")
            try:
                cursor = master.cursor()
                cursor.execute(f"IF DB_ID(%s) IS NOT NULL BEGIN ALTER DATABASE [{name}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; DROP DATABASE [{name}]; END", (name,))
            finally:
                master.close()
