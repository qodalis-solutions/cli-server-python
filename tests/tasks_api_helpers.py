"""The tasks plugin mounted on a server with the users plugin: callers with the permissions of a table, an ``api`` function and the events the plugin
published (Node: tasks-api-helpers.ts)."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Optional

from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_tasks import CliTasksBuilder

from .command_helpers import add_users, protect
from .tasks_helpers import Recording, close_db, sqlite_adapter

TASKS = "/api/v1/qcli/tasks"


def _memoize_distributions() -> None:
    """``mount_plugin`` asks ``importlib.metadata.packages_distributions()`` many times (about 3 s per server): the installed packages do not change during a test run."""
    import functools
    import importlib.metadata as metadata

    if not getattr(metadata.packages_distributions, "_tasks_cached", False):
        cached = functools.cache(metadata.packages_distributions)
        cached._tasks_cached = True  # type: ignore[attr-defined]
        metadata.packages_distributions = cached


_memoize_distributions()


class World:
    def __init__(self, client: TestClient, cli: Any, tasks: Any, statements: list[str], ids: dict[str, str], tokens: dict[str, str], events: list[Any], users: Any) -> None:
        self.client, self.cli, self.tasks = client, cli, tasks
        #: The statements the SQL store ran (empty for memory).
        self.statements = statements
        self.ids, self.tokens, self.events = ids, tokens, events
        #: The users plugin (None for an anonymous server): tests count or change what it knows.
        self.users = users

    def headers(self, who: Optional[str]) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.tokens[who]}"} if who else {}

    def api(self, method: str, path: str, who: Optional[str] = None, body: Any = None, **kwargs: Any) -> Any:
        if body is not None:
            kwargs["json"] = body
        res = self.client.request(method.upper(), f"{TASKS}{path}", headers=self.headers(who), **kwargs)
        # The notifications of a write are sent after its answer: a test that reads the bell next waits for them
        self.run(self.tasks.when_notified())
        return res

    def run(self, coro: Any) -> Any:
        """Runs a coroutine on the loop of the app."""
        return self.client.portal.call(lambda: coro)

    def call(self, fn: Callable[..., Any], *args: Any) -> Any:
        return self.client.portal.call(fn, *args)

    def drain_events(self) -> None:
        """Lets the bus deliver what it was given."""
        self.call(_sleep)

    def of_type(self, type_: str) -> list[Any]:
        return [e for e in self.events if e.type == type_]


async def _sleep() -> None:
    import asyncio

    await asyncio.sleep(0.02)


@contextmanager
def world(store: str = "memory", users: Optional[dict[str, list[str]]] = None, configure: Optional[Callable[[Any], None]] = None, anonymous: bool = False, **server: Any) -> Iterator[World]:
    """``store``: ``memory`` or ``sql`` (in-memory SQLite, recording its statements); ``users``: by name with their permissions (a group of their own holds
    them; the account ``root`` always exists); ``anonymous``: the server without the users plugin, everyone is the system."""
    cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True, notifications={"file": False}, **server))
    builder = CliTasksBuilder().background(False).set_console_dir(False)
    db: Optional[sqlite3.Connection] = None
    statements: list[str] = []
    if store == "sql":
        db = sqlite3.connect(":memory:", check_same_thread=False)
        rec = Recording(sqlite_adapter(db))
        statements = rec.statements
        builder.use_connection(rec)
    else:
        builder.use_memory()
    if configure:
        configure(builder)
    tasks = builder.build()
    cli.mount_plugin(tasks)
    users_plugin = None
    if not anonymous:
        users_plugin = protect(cli)
    events: list[Any] = []
    cli.event_bus.subscribe("task:*", events.append)
    try:
        with TestClient(cli.app) as client:
            client.portal.call(tasks.ready)
            tokens: dict[str, str] = {}
            ids: dict[str, str] = {}
            if not anonymous:
                tokens = add_users(client, users or {})
                for name in tokens:
                    found = client.portal.call(users_plugin.user_store.get_user, name)
                    ids[name] = found.id
            yield World(client, cli, tasks, statements, ids, tokens, events, users_plugin)
            client.portal.call(tasks.dispose)
    finally:
        if db is not None:
            import asyncio

            asyncio.run(close_db(db))


def make_project(w: World, who: str, **body: Any) -> dict[str, Any]:
    """A project made by ``who`` with the given extra members; returns its view."""
    res = w.api("post", "/projects", who, {"key": "RB", "name": "RateBell", **body})
    if res.status_code != 201:
        raise AssertionError(f"project: {res.status_code} {res.text}")
    return res.json()


def make_task(w: World, who: str, project: str, **body: Any) -> dict[str, Any]:
    res = w.api("post", "/tasks", who, {"project": project, "title": "A task", **body})
    if res.status_code != 201:
        raise AssertionError(f"task: {res.status_code} {res.text}")
    return res.json()


def status_of(project: dict[str, Any], name: str) -> str:
    """The status of a project by name."""
    return next(s["id"] for s in project["statuses"] if s["name"] == name)


def expect(res: Any, status: int) -> Any:
    """Asserts the status of an answer (Node's supertest ``.expect(status)``) and returns it."""
    assert res.status_code == status, f"{res.status_code} {res.text}"
    return res


def match(actual: Any, expected: Any, path: str = "") -> None:
    """Node's ``toMatchObject``: every key of ``expected`` is in ``actual`` with a matching value (dicts recursively, lists element by element)."""
    if isinstance(expected, dict):
        assert isinstance(actual, dict), f"{path}: {actual!r} is not an object"
        for key, value in expected.items():
            assert key in actual, f"{path}.{key} is missing from {actual!r}"
            match(actual[key], value, f"{path}.{key}")
    elif isinstance(expected, list):
        assert isinstance(actual, list) and len(actual) == len(expected), f"{path}: {actual!r} != {expected!r}"
        for i, (a, e) in enumerate(zip(actual, expected)):
            match(a, e, f"{path}[{i}]")
    else:
        assert actual == expected, f"{path}: {actual!r} != {expected!r}"


class Calls:
    """Counts (and records the arguments of) the calls of a method of an object, which keeps working."""

    def __init__(self, target: Any, name: str) -> None:
        import inspect

        self.calls: list[tuple] = []
        original = getattr(target, name)
        calls = self.calls
        if inspect.iscoroutinefunction(original):
            async def spy(*args: Any, **kwargs: Any) -> Any:
                calls.append((args, kwargs))
                return await original(*args, **kwargs)
        else:
            def spy(*args: Any, **kwargs: Any) -> Any:  # type: ignore[misc]
                calls.append((args, kwargs))
                return original(*args, **kwargs)
        setattr(target, name, spy)

    def __len__(self) -> int:
        return len(self.calls)


def spy(target: Any, name: str) -> Calls:
    return Calls(target, name)
