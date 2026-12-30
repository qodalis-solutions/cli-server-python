"""A real server for the tests of the API of the AI assistant: the users plugin (accounts ann, bob, cleo, dan, eve and root), the ai plugin from its entry,
a scripted model provider and the fake tools of ``ai_helpers``.  It listens on a real port (uvicorn in a thread, as the stream tests need a client that
leaves and comes back) and the tests talk to it with httpx.  Accounts: ann ``ai:use``; bob ``ai:use``, ``ai:admin``, ``ai:audit``; cleo none; dan
``ai:use``; eve ``ai:use``, ``ai:audit``.  Ported from Node ``ai-api-helpers.ts``."""

from __future__ import annotations

import asyncio
import functools
import json
import tempfile
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator, Optional

import httpx
import uvicorn

from qodalis_server import QdServerOptions, QdServerRestartOptions, create_qd_server
from qodalis_server_abstractions import register_secret_redaction
from qodalis_server_abstractions.connections import QdConnectionTypeDescriptor
from qodalis_server_abstractions.audit import AuditEntry
from qodalis_server_ai import plugin as ai_entry
from qodalis_server_ai.memory_store import MemoryAiStore
from qodalis_server_ai.model import AI_SERVICE
from qodalis_server_ai.testing import scripted_provider
from qodalis_server_audit.in_memory_audit_store import InMemoryAuditStore
from qodalis_server_users import plugin as users_entry

from .ai_helpers import SECRET_VALUE, FakeToolProvider, ToolLog, fake_tools

V1 = "/api/v1/qd"
AI = f"{V1}/ai"
PASS = "rootpass1"
ACCOUNTS = {"ann": ["ai:use"], "bob": ["ai:use", "ai:admin", "ai:audit"], "cleo": [], "dan": ["ai:use"], "eve": ["ai:use", "ai:audit"]}


def _memoize_distributions() -> None:
    """``mount_plugin`` asks ``importlib.metadata.packages_distributions()`` many times: the installed packages do not change during a test run."""
    import importlib.metadata as metadata

    if not getattr(metadata.packages_distributions, "_ai_cached", False):
        cached = functools.cache(metadata.packages_distributions)
        cached._ai_cached = True  # type: ignore[attr-defined]
        metadata.packages_distributions = cached


_memoize_distributions()


class Sse:
    """A server-sent events reader over httpx: the events (and the comment lines) as they arrive."""

    def __init__(self, client: httpx.Client, url: str, headers: dict[str, str], params: Optional[dict[str, str]] = None) -> None:
        self._cm = client.stream("GET", url, headers=headers, params=params, timeout=httpx.Timeout(10, read=5))
        self.response = self._cm.__enter__()
        self.status = self.response.status_code
        self.content_type = self.response.headers.get("content-type", "")
        self._lines = self.response.iter_lines() if self.status == 200 else iter(())

    def next(self) -> Optional[dict[str, Any]]:
        """The next item (an event or a comment); ``None`` when the stream ended; ``httpx.ReadTimeout`` when nothing comes in 5 s."""
        item: dict[str, Any] = {}
        for line in self._lines:
            if line == "":
                if item:
                    return item
                continue
            if line.startswith(":"):
                item["comment"] = line[1:].strip()
            elif line.startswith("event:"):
                item["event"] = line[6:].strip()
            elif line.startswith("id:"):
                item["id"] = line[3:].strip()
            elif line.startswith("data:"):
                item["data"] = json.loads(line[5:].strip())
        return None

    def event(self) -> Optional[dict[str, Any]]:
        """The next real event (comments skipped)."""
        while True:
            item = self.next()
            if item is None or "event" in item:
                return item

    def close(self) -> None:
        try:
            self._cm.__exit__(None, None, None)
        except Exception:  # noqa: BLE001
            pass


class ApiWorld:
    def __init__(self, cli: Any, base: str, loop: asyncio.AbstractEventLoop, store: MemoryAiStore, provider: Any, log: ToolLog, audit: InMemoryAuditStore, tokens: dict[str, str]) -> None:
        self.cli, self.base, self.loop, self.store, self.provider, self.log, self.audit, self.tokens = cli, base, loop, store, provider, log, audit, tokens
        self.http = httpx.Client(base_url=base, timeout=30)
        self.service = cli.builder.plugin_services.get(AI_SERVICE)

    @property
    def plugin(self) -> Any:
        """The built plugin (the ``expose`` knob of its entry)."""
        return self.exposed["plugin"]

    def stop(self, how: str) -> None:
        """Stops the server the way a deployment does: ``plain`` is what a signal does (uvicorn is asked to exit), ``restart`` asks for a restart (the process
        never exits: the runtime of the restart service is a fake); returns when the server thread has ended."""
        if how == "restart":
            assert self.http.post(f"{V1}/server/restart", headers=self.as_("root")).status_code == 202
        else:
            self.uvicorn.should_exit = True
        self.thread.join(30)
        assert not self.thread.is_alive(), "the server did not stop"

    def run(self, coro: Any, timeout: float = 30) -> Any:
        """Runs a coroutine on the loop of the server."""
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def as_(self, who: Optional[str]) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.tokens[who]}"} if who else {}

    def request(self, method: str, path: str, who: Optional[str] = None, body: Any = None, **kwargs: Any) -> httpx.Response:
        if body is not None:
            kwargs["json"] = body
        return self.http.request(method.upper(), f"{AI}{path}", headers=self.as_(who), **kwargs)

    def get(self, who: Optional[str], path: str, **kwargs: Any) -> httpx.Response:
        return self.request("get", path, who, **kwargs)

    def send(self, method: str, who: Optional[str], path: str, body: Any = None, **kwargs: Any) -> httpx.Response:
        return self.request(method, path, who, body, **kwargs)

    def conversation(self, who: str, title: Optional[str] = None) -> str:
        res = self.send("post", who, "/conversations", {"title": title} if title else {})
        assert res.status_code == 201, res.text
        return res.json()["id"]

    def say(self, who: str, conversation_id: str, text: str, **extra: Any) -> httpx.Response:
        """Sends a message as ``who`` and waits until the turn ended (idle or waiting)."""
        res = self.send("post", who, f"/conversations/{conversation_id}/messages", {"text": text, **extra})
        if res.status_code == 202:
            self.settled(conversation_id)
        return res

    def settled(self, conversation_id: str) -> None:
        for _ in range(600):
            c = self.run(self.store.conversations.get(conversation_id))
            if c and c["status"] not in ("running", "restarting"):
                return
            time.sleep(0.01)
        raise AssertionError("the turn did not settle")

    def usage_rows(self) -> list[dict[str, Any]]:
        return list(self.store.rows)  # type: ignore[attr-defined]

    def entries(self) -> list[Any]:
        return self.run(self.audit.get_entries())

    def wait_slow(self) -> None:
        self.run(self.log.slow_started.wait(), 10)

    def stream(self, who: str, conversation_id: str, after: Optional[int] = None, headers: Optional[dict[str, str]] = None) -> Sse:
        return Sse(self.http, f"{AI}/conversations/{conversation_id}/events", {**self.as_(who), **(headers or {})}, {"after": str(after)} if after is not None else None)


@contextmanager
def api_world(script: Optional[list[Any]] = None, *, config: Optional[dict[str, Any]] = None, sse: Optional[dict[str, int]] = None, open: bool = False,  # noqa: A002
              allow_anonymous_admin: bool = True, unprotected: bool = False, no_provider: bool = False, now: Any = None, provider: Any = None, tools: Optional[list[str]] = None) -> Iterator[ApiWorld]:
    register_secret_redaction(SECRET_VALUE)
    audit = InMemoryAuditStore()
    store = MemoryAiStore()
    log = ToolLog()
    holder: dict[str, Any] = {}
    exposed: dict[str, Any] = {}
    prov = provider or scripted_provider(script or [])

    def configure(b: Any) -> None:
        b.add_connection_type(QdConnectionTypeDescriptor(id="ai-test", title="Test model", kind="ai", fields=[]))
        b.add_connection("main", type="ai-test")
        if not open:
            b.add_plugin(users_entry, {"defaultAdminPassword": PASS, "rate_limit": 10_000, "min_password_length": 4, "audit_store": audit, **({"protectServer": False} if unprotected else {})})
        b.add_plugin(ai_entry, {"connection": "main", "model": "test-model", "tools": tools or ["t_*", "server_info", "plugins_settings_set"], "store": store, "expose": exposed,
                                **({"stream": sse} if sse else {}), **({"now": now} if now else {}), **(config or {})})

    with tempfile.TemporaryDirectory(prefix="qd-ai-api-") as data_dir:
        cli = create_qd_server(QdServerOptions(data_dir=data_dir, allow_anonymous_admin=allow_anonymous_admin, configure=configure, restart=QdServerRestartOptions(mode="exit", runtime=_fake_runtime())))

        async def audited(entry: dict[str, Any]) -> None:
            await cli.builder.audit_sink(AuditEntry(**entry))

        cli.mcp.add_provider(FakeToolProvider("fake", fake_tools(log, audited)))
        server = uvicorn.Server(uvicorn.Config(cli.app, host="127.0.0.1", port=0, log_level="warning", lifespan="on"))
        server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        ready = threading.Event()

        def serve() -> None:
            loop = asyncio.new_event_loop()
            holder["loop"] = loop
            asyncio.set_event_loop(loop)
            loop.create_task(_announce(server, ready))
            loop.run_until_complete(server.serve())

        thread = threading.Thread(target=serve, daemon=True, name="ai-api-server")
        thread.start()
        assert ready.wait(60), "the server did not start"
        port = server.servers[0].sockets[0].getsockname()[1]
        world = ApiWorld(cli, f"http://127.0.0.1:{port}", holder["loop"], store, prov, log, audit, {})
        world.exposed = exposed
        world.uvicorn, world.thread = server, thread
        cli.restart.attach_server(server)
        try:
            if not no_provider:
                world.run(_register(world.service, prov))
            if not open:
                _accounts(world)
            yield world
        finally:
            world.http.close()
            server.should_exit = True
            thread.join(30)


def _fake_runtime() -> dict[str, Any]:
    """The process never exits or execs in a test."""
    return {"env": {}, "exists": lambda _p: False, "read_file": lambda _p: None, "exit": lambda _c: None, "exec": lambda *_a: None, "find_server": lambda: None}


async def _announce(server: uvicorn.Server, ready: threading.Event) -> None:
    while not server.started:
        await asyncio.sleep(0.02)
    ready.set()


async def _register(service: Any, provider: Any) -> None:
    service.register_provider(provider)


def _accounts(w: ApiWorld) -> None:
    def login(username: str, password: str) -> str:
        res = w.http.post(f"{V1}/sessions", json={"username": username, "password": password})
        assert res.status_code == 201, res.text
        return res.json()["token"]

    w.tokens["root"] = login("root", PASS)
    root = {"Authorization": f"Bearer {w.tokens['root']}"}
    for name, permissions in ACCOUNTS.items():
        assert w.http.post(f"{V1}/groups", headers=root, json={"name": f"{name}s", "permissions": permissions}).status_code == 201
        res = w.http.post(f"{V1}/users", headers=root, json={"name": name, "email": f"{name}@x.io", "password": f"{name}pass", "groups": [f"{name}s"]})
        assert res.status_code == 201, res.text
        w.tokens[name] = login(name, f"{name}pass")
