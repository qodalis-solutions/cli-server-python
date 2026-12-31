"""What Files shows of where a file is used: a site's name and its Console link only to an account with ``site:read``; anyone else sees ``a site``."""

from __future__ import annotations

from starlette.testclient import TestClient

from qodalis_server import InMemoryFileStorageProvider, QdServerOptions, create_qd_server
from qodalis_server_site import QdSiteBuilder

from .command_helpers import add_users, protect
from .site_helpers import ADMIN, PNG, Clock, Harness, Notes, _Notifications

FS = "/api/qd/fs"
ROLES = {
    "filesOnly": ["commands:execute", "files:read"],
    "filesAndSites": ["commands:execute", "files:read", "site:read"],
    "builder": ["commands:execute", "files:read", "files:write", "site:read", "site:edit", "site:admin"],
}


def test_a_site_name_is_shown_in_the_usage_of_a_file_only_to_an_account_with_site_read():
    cli = create_qd_server(QdServerOptions(mcp=True))
    provider = InMemoryFileStorageProvider()
    cli.builder.set_file_storage_provider(provider)
    plugin = (QdSiteBuilder().set_clock(Clock()).set_audit(lambda e: _noop()).set_notifications(_Notifications(Notes())).background(False).set_console_dir(False)
              .use_services(cli.builder.plugin_services).build())
    protect(cli)
    cli.mount_plugin(plugin)
    client = TestClient(cli.app, base_url="http://testserver")
    client.__enter__()
    h = Harness(cli, plugin, client, Clock(), [], Notes(), [])
    try:
        tokens = add_users(client, ROLES)

        async def seed_file():
            await provider.mkdir("/pics", True)
            await provider.write_file("/pics/a.png", PNG)

        client.portal.call(seed_file)
        auth = lambda who: {"Authorization": f"Bearer {tokens[who]}"}  # noqa: E731
        site = client.post(f"{ADMIN}/sites", headers=auth("builder"), json={"name": "Secret Launch", "pathPrefix": "/demo"}).json()
        assert client.post(f"{ADMIN}/sites/{site['id']}/media", headers=auth("builder"), json={"path": "/pics/a.png", "alt": "a"}).status_code == 201

        def labels(who: str) -> list[dict]:
            res = client.post(f"{FS}/usage", headers=auth(who), json={"paths": ["/pics/a.png"]})
            assert res.status_code == 200, res.text
            return res.json()["items"][0]["usages"]

        seen = labels("filesAndSites")
        assert [u["plugin"] for u in seen] == ["site"] and "Secret Launch" in seen[0]["label"] and site["id"] in seen[0]["link"]
        hidden = labels("filesOnly")
        assert hidden == [{"plugin": "site", "label": "a site", "link": None}]
        # a folder asks for what is used below it
        under = client.post(f"{FS}/usage", headers=auth("filesOnly"), json={"paths": ["/pics"]}).json()["items"][0]["usages"]
        assert "Secret Launch" not in str(under) and site["id"] not in str(under)
    finally:
        h.dispose()


async def _noop() -> None:
    return None
