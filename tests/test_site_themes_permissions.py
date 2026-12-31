"""Themes on a protected server (Node: site-themes-permissions.test.ts): reading needs site:read; installing, checking, downloading and removing a theme
need site:themes (checked before the upload is read).  Applying, adding, previewing and exporting a theme are tested in test_site_themes_apply.py.  403 comes
before 400."""

from __future__ import annotations

from typing import Any, Iterator

import pytest
from starlette.testclient import TestClient

from qodalis_server import InMemoryFileStorageProvider, QdServerOptions, create_qd_server
from qodalis_server_site import QdSiteBuilder

from .command_helpers import add_users, protect
from .site_helpers import ADMIN, Clock, Harness, Notes, _Notifications
from .site_themes_helpers import HAS_ENGINE_THEMES, SKIP_WITHOUT_ENGINE, pack_theme

pytestmark = pytest.mark.skipif(not HAS_ENGINE_THEMES, reason=SKIP_WITHOUT_ENGINE)

ROLES: dict[str, list[str]] = {
    "none": ["commands:execute"],
    "reader": ["commands:execute", "site:read"],
    "designer": ["commands:execute", "site:read", "site:design"],
    "themes": ["commands:execute", "site:read", "site:themes"],
    "designThemes": ["commands:execute", "site:read", "site:design", "site:themes"],
    "admin": ["commands:execute", "site:read", "site:admin"],
    # the permission without the route gate (site:read) is refused by the gate
    "themesOnly": ["commands:execute", "site:themes", "site:design"],
    "everything": ["commands:execute", "site:read", "site:edit", "site:publish", "site:design", "site:forms", "site:admin", "site:themes"],
}


@pytest.fixture
def prot() -> Iterator[tuple[Harness, dict[str, str]]]:
    cli = create_qd_server(QdServerOptions())
    cli.builder.set_file_storage_provider(InMemoryFileStorageProvider())
    plugin = (QdSiteBuilder().set_clock(Clock()).set_audit(_noop).set_notifications(_Notifications(Notes())).background(False).set_console_dir(False)
              .set_bundled_themes_dir(False).use_services(cli.builder.plugin_services).build())
    protect(cli)
    cli.mount_plugin(plugin)
    client = TestClient(cli.app, base_url="http://testserver")
    client.__enter__()
    h = Harness(cli, plugin, client, Clock(), [], Notes(), [])
    try:
        yield h, add_users(client, ROLES)
    finally:
        h.dispose()


async def _noop(entry: dict) -> None:
    return None


def call(h: Harness, method: str, path: str, token: str | None = None, attach: bytes | None = None) -> Any:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    kw: dict[str, Any] = {"headers": headers}
    if attach is not None:
        kw["files"] = {"file": ("t.zip", attach, "application/zip")}
    return h.client.request(method.upper(), f"{ADMIN}{path}", **kw)


def test_the_permission_is_in_the_catalog_group_site_with_its_text():
    from .site_helpers import start_site

    h = start_site("memory")
    try:
        entry = next(p for p in h.cli.builder.permissions.all() if p.name == "site:themes")
        assert (entry.group, entry.surface) == ("Site", "cli") and "themes" in entry.description
    finally:
        h.dispose()


def test_every_theme_route_against_every_role(prot):
    h, tokens = prot
    assert call(h, "post", "/themes/upload", tokens["everything"], pack_theme("harbor")).status_code == 201
    read = ["reader", "designer", "themes", "designThemes", "admin"]
    themes = ["themes", "designThemes"]
    # (a tiny body: the server answers a denied upload before it reads the body)
    routes: list[tuple[str, str, list[str], bytes | None]] = [
        ("get", "/themes", read, None),
        ("get", "/themes/harbor", read, None),
        ("get", "/themes/harbor/sites", read, None),
        ("get", "/themes/harbor/files/screenshots/cover.png", read, None),
        ("get", "/themes/harbor/download", themes, None),
        ("post", "/themes/check", themes, b"x"),
        ("post", "/themes/upload", themes, b"x"),
        ("delete", "/themes/harbor", themes, None),
    ]
    for method, path, allowed, attach in routes:
        label = f"{method} {path}"
        assert (label, call(h, method, path, None, attach).status_code) == (label, 401)
        for role in ROLES:
            status = call(h, method, path, tokens[role], attach).status_code
            if role == "everything" or role in allowed:
                assert (label, role, status in (401, 403)) == (label, role, False)
            else:
                assert (label, role, status) == (label, role, 403)


def test_403_before_400_a_role_without_the_permission_is_refused_before_the_body_is_looked_at(prot):
    h, tokens = prot
    for path in ("/themes/check", "/themes/upload"):
        assert call(h, "post", path, tokens["reader"]).status_code == 403  # no body at all
        assert call(h, "post", path, tokens["designer"], b"not a zip").status_code == 403
        assert call(h, "post", path, tokens["themes"]).status_code == 400  # allowed: now the body is looked at
    assert call(h, "delete", "/themes/BAD", tokens["reader"]).status_code == 403
    assert call(h, "delete", "/themes/BAD", tokens["themes"]).status_code == 404
    assert call(h, "get", "/themes/BAD/download", tokens["reader"]).status_code == 403
    assert call(h, "get", "/themes/BAD/download", tokens["themes"]).status_code == 404


def test_the_installer_is_recorded_by_name_and_the_event_goes_to_holders_of_site_themes(prot):
    h, tokens = prot
    res = call(h, "post", "/themes/upload", tokens["designThemes"], pack_theme("lumen"))
    assert res.status_code == 201
    assert call(h, "get", "/themes/lumen", tokens["reader"]).json()["installedBy"] == "designThemes"
    declared = {e.type: e for e in h.plugin.events}
    assert declared["site:theme-installed"].audience == {"permission": "site:themes"}
    assert declared["site:theme-removed"].audience == {"permission": "site:themes"}
