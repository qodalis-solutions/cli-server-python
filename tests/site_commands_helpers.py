"""Setup shared by the tests of the site terminal commands (Node: ``site/commands-helpers.ts``): a server with a site ``Demo`` (two pages) and a runner of command
lines; ``penv`` is the same server protected by the users plugin (the runner then signs in as root unless a token is given)."""

from __future__ import annotations

import json
from contextlib import contextmanager
from typing import Any, Iterator, Optional

import pytest
from fastapi.testclient import TestClient

from qodalis_server import InMemoryFileStorageProvider, QdServerOptions, create_qd_server
from qodalis_server.filesystem.file_service import FileService, WritePrecondition
from qodalis_server_site.commands import CliSiteCommandProcessor
from qodalis_server_site.memory_store import MemorySiteStore
from qodalis_server_site.service import SiteService
from qodalis_server_site.service_base import SYSTEM_CALLER, SiteServiceOptions

from .command_helpers import add_users, protect, run_command
from .site_helpers import doc, fake_build_site

__all__ = ["Env", "READER", "doc", "env", "make_env", "parse", "penv"]

READER = ["commands:execute", "site:read"]


def parse(text: str) -> Any:
    """The JSON a command printed (after any leading words)."""
    starts = [i for i in (text.find("{"), text.find("[")) if i >= 0]
    return json.loads(text[min(starts):])


class Env:
    def __init__(self, client: TestClient, cli: Any, service: SiteService, files: FileService, tokens: Optional[dict[str, str]] = None) -> None:
        self.client, self.cli, self.service, self.files, self.tokens = client, cli, service, files, tokens or {}
        self.site: dict[str, Any] = {}
        self.about: dict[str, Any] = {}

    def call(self, fn: Any, *args: Any) -> Any:
        return self.client.portal.call(fn, *args)

    def svc(self, name: str, *args: Any) -> Any:
        """A service method with the system caller as the last argument where it takes one."""
        return self.call(getattr(self.service, name), *args)

    def make_site(self, name: str = "Demo", **extra: Any) -> dict[str, Any]:
        return self.call(self.service.create_site, {"name": name, **extra}, SYSTEM_CALLER)

    def make_page(self, site_id: str, title: str = "About", **extra: Any) -> dict[str, Any]:
        return self.call(self.service.create_page, site_id, {"title": title, **extra}, SYSTEM_CALLER)

    def run(self, line: str, token: Optional[str] = None):
        return run_command(self.client, self.cli, line, token or self.tokens.get("root"))

    def plain(self, line: str, token: Optional[str] = None) -> str:
        return self.run(line, token).plain

    def json(self, line: str, token: Optional[str] = None) -> Any:
        return parse(self.run(line, token).text)

    def publish_live(self, site_id: str, pages: Optional[list] = None, unpublish: Optional[list] = None, note: Optional[str] = None) -> dict[str, Any]:
        """Publishes on the client path (the bundle, the fake engine's build, the upload): this server does not render."""
        pages, unpublish = pages or [], unpublish or []
        body = self.call(self.service.bundle, site_id, {"publish": pages, "unpublish": unpublish}, SYSTEM_CALLER)
        built = fake_build_site(body["bundle"])
        payload: dict[str, Any] = {"stamp": body["stamp"], "publish": pages, "unpublish": unpublish, "files": built["files"], "routes": built["routes"]}
        if note:
            payload["note"] = note
        return self.call(self.service.create_version, site_id, payload, SYSTEM_CALLER)

    def put_file(self, path: str, content: str | bytes) -> None:
        data = content.encode() if isinstance(content, str) else content
        self.call(self.files.mkdir, path[: path.rfind("/")] or "/")
        self.call(self.files.write, path, data, WritePrecondition(unconditional=True))

    def refused(self, line: str, token: str, permission: str) -> None:
        res = self.run(line, token)
        assert res.status == 403 or res.exit_code == 1, line
        assert permission in res.plain + res.text + json.dumps(res.body), line


@contextmanager
def make_env(tmp_path: Any, users: Optional[dict[str, list[str]]] = None, **options: Any) -> Iterator[Env]:
    files = FileService(InMemoryFileStorageProvider())
    service = SiteService(SiteServiceOptions(store=MemorySiteStore(), files=lambda: files, **options))
    cli = create_qd_server(QdServerOptions(data_dir=str(tmp_path), configure=lambda b: b.add_processor(CliSiteCommandProcessor(service))))
    if users is not None:
        protect(cli)
    with TestClient(cli.app) as client:
        tokens = add_users(client, users) if users is not None else {}
        env = Env(client, cli, service, files, tokens)
        env.site = env.make_site("Demo", pathPrefix="/demo")
        env.about = env.make_page(env.site["id"], "About", document=doc(("b1", "About us")))
        yield env


@pytest.fixture
def env(tmp_path: Any) -> Iterator[Env]:
    with make_env(tmp_path) as e:
        yield e


@pytest.fixture
def penv(tmp_path: Any) -> Iterator[Env]:
    """The server protected by the users plugin, with a reader, a designer, an editor, a publisher and one with files:read."""
    users = {
        "reader": READER,
        "designer": [*READER, "site:design"],
        "editor": [*READER, "site:edit"],
        "files": [*READER, "site:edit", "files:read"],
        "publisher": [*READER, "site:publish"],
        "forms": [*READER, "site:forms"],
    }
    with make_env(tmp_path, users) as e:
        yield e
