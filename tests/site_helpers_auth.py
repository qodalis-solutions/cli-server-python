"""A protected server with the site plugin (users plugin, one user per role with chosen permissions) for the permission tests."""

from __future__ import annotations

from typing import Any, Optional

from starlette.testclient import TestClient

from qodalis_server import InMemoryFileStorageProvider, QdServerOptions, create_qd_server
from qodalis_server_site import QdSiteBuilder

from .command_helpers import add_users, protect
from .site_helpers import ADMIN, PNG, PUBLIC, Clock, Harness, Notes, _Notifications, fake_build_site

ROLES: dict[str, list[str]] = {
    "none": ["commands:execute"],
    "reader": ["commands:execute", "site:read"],
    "editor": ["commands:execute", "site:read", "site:edit"],
    "publisher": ["commands:execute", "site:read", "site:publish"],
    "designer": ["commands:execute", "site:read", "site:design"],
    "forms": ["commands:execute", "site:read", "site:forms"],
    "admin": ["commands:execute", "site:read", "site:admin"],
    # a role with the permission of the action but not site:read is refused by the route gate
    "writeOnly": ["commands:execute", "site:edit", "site:publish", "site:forms", "site:admin"],
    "everything": ["commands:execute", "site:read", "site:edit", "site:publish", "site:design", "site:forms", "site:admin"],
}


class Protected:
    """The harness, a token per role, ``call`` (the admin API with a bearer token) and the data every role is tested against."""

    def __init__(self, h: Harness, tokens: dict[str, str]) -> None:
        self.h = h
        self.tokens = tokens
        self.client: TestClient = h.client

    def call(self, method: str, path: str, token: Optional[str] = None, body: Any = None) -> Any:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        kw: dict[str, Any] = {"headers": headers}
        if body is not None:
            kw["json"] = body
        return self.client.request(method.upper(), f"{ADMIN}{path}", **kw)

    def dispose(self) -> None:
        self.h.dispose()


def start_protected(*, mcp: bool = False) -> Protected:
    """The site plugin (memory store) on a server with the users plugin; ``tokens`` holds a session per role in :data:`ROLES`."""
    cli = create_qd_server(QdServerOptions(**({"mcp": True} if mcp else {})))
    clock = Clock()
    audit: list = []
    notes = Notes()

    async def record(entry: dict) -> None:
        audit.append(entry)

    cli.builder.set_file_storage_provider(InMemoryFileStorageProvider())  # the media of a site are files of Files
    plugin = (QdSiteBuilder().set_clock(clock).set_audit(record).set_notifications(_Notifications(notes)).background(False).set_console_dir(False)
              .use_services(cli.builder.plugin_services).build())
    protect(cli)
    cli.mount_plugin(plugin)
    client = TestClient(cli.app, base_url="http://testserver")
    client.__enter__()
    h = Harness(cli, plugin, client, clock, audit, notes, [])
    tokens = add_users(client, ROLES)
    return Protected(h, tokens)


def seed(p: Protected) -> dict[str, Any]:
    """A site with a page, menu, form, upload, form submission, redirect and one published version, all made as ``everything``."""
    as_ = p.tokens["everything"]
    site = p.call("post", "/sites", as_, {"name": "Demo", "pathPrefix": "/demo"}).json()
    from .site_helpers import doc

    page = p.call("post", f"/sites/{site['id']}/pages", as_, {"title": "About", "document": doc(("b1", "Hi"))}).json()
    menu = p.call("post", f"/sites/{site['id']}/menus", as_, {"name": "Main", "items": []}).json()
    form = p.call("post", f"/sites/{site['id']}/forms", as_, {"name": "F", "fields": [{"name": "a", "label": "A", "type": "text"}]}).json()
    media = p.client.post(f"{ADMIN}/sites/{site['id']}/media", headers={"Authorization": f"Bearer {as_}"}, data={"alt": "x"},
                          files={"file": ("a.png", PNG, "application/octet-stream")}).json()
    p.client.post(f"{PUBLIC}/forms/{form['id']}", data={"a": "hello"})
    submission = p.call("get", f"/forms/{form['id']}/submissions", as_).json()["items"][0]
    redirect = p.call("post", f"/sites/{site['id']}/redirects", as_, {"fromPath": "/old", "toPath": "/about"}).json()
    return {"site": site, "page": page, "menu": menu, "form": form, "media": media, "submission": submission, "redirect": redirect}


def publish_as(p: Protected, token: str, site_id: str, pages: list) -> Any:
    """The client path of publishing as the holder of ``token`` (bundle, the fake engine, versions); the response of ``POST /versions``."""
    res = p.call("post", f"/sites/{site_id}/bundle", token, {"publish": pages, "unpublish": []})
    assert res.status_code == 200, res.text
    body = res.json()
    built = fake_build_site(body["bundle"])
    return p.call("post", f"/sites/{site_id}/versions", token, {"stamp": body["stamp"], "publish": pages, "unpublish": [], "files": built["files"], "routes": built["routes"]})
