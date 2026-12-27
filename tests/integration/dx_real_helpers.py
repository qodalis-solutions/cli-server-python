"""Shared pieces of the data explorer tests that run against real databases (``test_data_explorer_real_<kind>.py``).

Each file runs only when its environment variable holds the database's connection string, so the normal suite skips
them.  A file builds the server in process (``create_cli_server`` and a ``TestClient``, no port) with the real provider and
four sources over the same database: ``ro`` (read-only), ``rw`` (writable), ``restricted`` (read-only, allowed objects
and a masked column) and ``short`` (writable, a 500 ms timeout).  A port of the Node reference's ``dx-real-helpers.ts``.
"""

from __future__ import annotations

import asyncio
import itertools
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_server_abstractions import DataExplorerLanguage, DataExplorerProviderOptions

DE = "/api/qcli/data-explorer"

_counter = itertools.count(1)


def rid(prefix: str = "it") -> str:
    """A fresh request id."""
    return f"{prefix}-py-{os.getpid()}-{int(time.time() * 1000)}-{next(_counter)}"


def first_set(body: Any) -> Any:
    """The first result set of an execute answer (the answer itself when it has no ``results``)."""
    results = body.get("results") if isinstance(body, dict) else None
    return results[0] if results else body


def text_of(res: Any) -> str:
    """A download body as text."""
    return bytes(res.content).decode("utf-8")


def wait_until(condition: Callable[[], Any], seconds: float = 4.0, step: float = 0.1) -> bool:
    """Polls ``condition`` until it is true or ``seconds`` passed."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(step)
    return bool(condition())


def run_async(coro: Any) -> Any:
    """Runs a coroutine to its end on a loop of its own (the tests' direct database access: setup, read-back, inspection)."""
    return asyncio.run(coro)


def execute_confirming(s: "RealServer", body: dict[str, Any]) -> Any:
    """``POST /execute`` and, when the server asks to confirm a write, once more with the token of its answer (the two steps of
    a client).  ``ask=True`` in the body returns the question itself; the old ``confirmWrites`` and ``confirmed`` are never sent."""
    request = {k: v for k, v in body.items() if k not in ("ask", "confirmWrites", "confirmed")}
    res = s.post("/execute", request)
    assert res.status_code == 200, res.text
    answer = res.json()
    if body.get("ask") or not (isinstance(answer, dict) and answer.get("errorCode") == "confirmation_required"):
        return answer
    again = s.post("/execute", {**request, "confirmationToken": answer["confirmation"]["token"]})
    assert again.status_code == 200, again.text
    return again.json()


@dataclass
class RealServer:
    """A server with the four sources, and the calls a test makes."""

    client: TestClient
    pool: ThreadPoolExecutor = field(default_factory=lambda: ThreadPoolExecutor(max_workers=4))

    def get(self, url: str) -> Any:
        return self.client.get(DE + url)

    def post(self, url: str, body: dict[str, Any]) -> Any:
        return self.client.post(DE + url, json=body)

    def download(self, body: dict[str, Any]) -> Any:
        return self.client.post(DE + "/export", json=body)

    def background(self, call: Callable[[], Any]) -> Any:
        """Starts a request in another thread (the app runs it on its own loop, next to the test's other requests)."""
        return self.pool.submit(call)


def real_server(
    language: DataExplorerLanguage,
    make: Callable[[], Any],
    restricted: dict[str, Any],
    data_dir: str,
    dialect: str | None = None,
    common: dict[str, Any] | None = None,
    mcp: bool = False,
) -> Iterator[RealServer]:
    """Builds the server and yields it (use it as a fixture body: ``yield from real_server(...)``).  Each source gets its
    own provider instance, as a deployment would configure it."""

    def base(name: str, **extra: Any) -> DataExplorerProviderOptions:
        values: dict[str, Any] = {
            "name": name,
            "description": f"{name} source",
            "language": language,
            "default_output_format": "json",
            "timeout": 20000,
            "max_rows": 1000,
        }
        if dialect:
            values["dialect"] = dialect
        values.update(common or {})
        values.update(extra)
        return DataExplorerProviderOptions(**values)

    def configure(b: Any) -> None:
        b.add_data_explorer_provider(make(), base("ro"))
        b.add_data_explorer_provider(make(), base("rw", read_only=False))
        b.add_data_explorer_provider(make(), base("restricted", **restricted))
        b.add_data_explorer_provider(make(), base("short", read_only=False, timeout=500))

    result = create_cli_server(CliServerOptions(configure=configure, data_dir=data_dir, mcp=mcp))
    with TestClient(result.app) as client:
        server = RealServer(client)
        try:
            yield server
        finally:
            server.pool.shutdown(wait=True, cancel_futures=True)


def includes(actual: Any, expected: Any) -> bool:
    """Whether ``actual`` holds everything ``expected`` does (the ``toMatchObject`` of the Node tests)."""
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(k in actual and includes(actual[k], v) for k, v in expected.items())
    if isinstance(expected, list):
        return isinstance(actual, list) and len(actual) == len(expected) and all(includes(a, e) for a, e in zip(actual, expected))
    return bool(actual == expected)


def matches(pattern: str, text: str) -> bool:
    """Whether the regular expression finds ``text`` (case-sensitive, like a JavaScript ``/x/`` test)."""
    return re.search(pattern, text) is not None


def start_server_with(sources: list[tuple[Any, dict[str, Any]]], data_dir: str) -> Iterator[RealServer]:
    """A server with the given sources only (for a test that needs a source of its own, such as a restricted database
    account).  Each entry is ``(provider, options)``; ``options`` holds at least ``name`` and ``language``.  Use it as a
    fixture body: ``yield from start_server_with(...)``."""

    def configure(b: Any) -> None:
        for provider, options in sources:
            values: dict[str, Any] = {
                "description": f"{options['name']} source",
                "default_output_format": "json",
                "timeout": 20000,
                "max_rows": 1000,
            }
            values.update(options)
            b.add_data_explorer_provider(provider, DataExplorerProviderOptions(**values))

    result = create_cli_server(CliServerOptions(configure=configure, data_dir=data_dir))
    with TestClient(result.app) as client:
        server = RealServer(client)
        try:
            yield server
        finally:
            server.pool.shutdown(wait=True, cancel_futures=True)
