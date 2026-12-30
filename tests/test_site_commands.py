"""The site plugin's terminal commands (Node: site-commands-mcp.test.ts, the command half): output, paging, ``--json``, errors, exit codes, the
permissions of the shell user and the server that does not render."""

from __future__ import annotations

import base64
import json
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

from qodalis_server import InMemoryFileStorageProvider, QdServerOptions, create_qd_server
from qodalis_server.filesystem.file_service import FileService
from qodalis_server_site.commands import CliSiteCommandProcessor
from qodalis_server_site.memory_store import MemorySiteStore
from qodalis_server_site.service import SiteService
from qodalis_server_site.service_base import SYSTEM_CALLER, SiteServiceOptions

from .command_helpers import add_users, protect, run_command

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")
ADMIN = "/api/v1/qd/site"


def payload(text: str) -> Any:
    return json.loads(text[min(i for i in (text.find("{"), text.find("[")) if i >= 0):])


class Env:
    def __init__(self, client: TestClient, cli: Any, service: SiteService) -> None:
        self.client, self.cli, self.service = client, cli, service

    def call(self, fn: Any, *args: Any) -> Any:
        return self.client.portal.call(fn, *args)

    def site(self, name: str = "Demo", **extra: Any) -> dict[str, Any]:
        return self.call(self.service.create_site, {"name": name, **extra}, SYSTEM_CALLER)

    def page(self, site_id: str, title: str = "About") -> dict[str, Any]:
        return self.call(self.service.create_page, site_id, {"title": title}, SYSTEM_CALLER)

    def run(self, line: str, token: str | None = None):
        return run_command(self.client, self.cli, line, token)

    def plain(self, line: str) -> str:
        return self.run(line).plain


@pytest.fixture
def env(tmp_path: Any) -> Iterator[Env]:
    files = FileService(InMemoryFileStorageProvider())  # the media of a site are files of Files
    service = SiteService(SiteServiceOptions(store=MemorySiteStore(), files=lambda: files))
    cli = create_qd_server(QdServerOptions(data_dir=str(tmp_path), configure=lambda b: b.add_processor(CliSiteCommandProcessor(service))))
    with TestClient(cli.app) as client:
        yield Env(client, cli, service)


def test_sites_list_table_paging_json_and_empty_state(env: Env):
    assert "No sites" in env.plain("site sites list")
    s1 = env.site("One", pathPrefix="/one")
    env.site("Two", pathPrefix="/two")
    list_ = run_command(env.client, env.cli, "site sites list", None, 2)
    table = next(o for o in list_.body["outputs"] if o["type"] == "table")
    assert len(table["rows"]) == 2
    assert "One" in list_.plain
    assert "not published" in list_.plain
    paged = payload(env.run("site sites list --json --take 1 --skip 1").text)
    assert [len(paged["items"]), paged["total"]] == [1, 2]
    # the bare group is the list
    assert "One" in env.plain("site sites")
    assert "One" in env.plain("site")
    assert s1["id"]


def test_pages_list_with_state_json_and_errors(env: Env):
    site = env.site()
    env.page(site["id"])
    assert "/about" in env.plain(f"site pages list {site['id']}")
    assert "No pages" in env.plain(f"site pages list {site['id']} --state published")
    assert len(payload(env.run(f"site pages list {site['id']} --json --take 1").text)["items"]) == 1
    assert "name the site" in env.plain("site pages list")
    assert "Error: site not found" in env.plain("site pages list nope")
    assert env.run(f"site pages list {site['id']} --state bogus").exit_code == 1


def test_pages_rm_deletes_drafts_and_reports_errors(env: Env):
    site = env.site()
    about = env.page(site["id"])
    res = env.run(f"site pages rm {about['id']}")
    assert res.exit_code == 0
    assert "Deleted 1 page(s)." in res.plain
    assert "No pages" not in env.plain(f"site pages list {site['id']}")  # the home page is left
    res = env.run("site pages rm nope")
    assert (res.exit_code, "Error: page not found" in res.plain) == (1, True)
    assert "name the pages" in env.plain("site pages rm")


def test_versions_list_and_activate_errors(env: Env):
    site = env.site()
    assert "No versions" in env.plain(f"site versions list {site['id']}")
    assert payload(env.run(f"site versions list {site['id']} --json").text)["total"] == 0
    assert "name the site: site versions list" in env.plain("site versions list")
    res = env.run("site versions activate nope")
    assert res.exit_code == 1
    assert "Error: version not found" in res.plain
    assert "name the version" in env.plain("site versions activate")


def test_redirects_forms_media_and_export(env: Env):
    site = env.site()
    env.page(site["id"])
    sid = site["id"]
    assert "No redirects" in env.plain(f"site redirects list {sid}")
    assert "Redirect /old -> /about added" in env.plain(f"site redirects add {sid} /old /about")
    red = env.call(env.service.list_redirects, sid, {})["items"][0]
    assert "/old" in env.plain(f"site redirects list {sid}")
    assert "manual" in env.plain(f"site redirects list {sid}")
    assert "usage: site redirects add" in env.plain(f"site redirects add {sid} /x")
    assert env.run(f"site redirects add {sid} /old /again").exit_code == 1
    assert "Redirect deleted." in env.plain(f"site redirects rm {red['id']}")
    assert "name the redirect" in env.plain("site redirects rm")

    form = env.call(env.service.create_form, sid, {"name": "Contact", "fields": [{"name": "a", "label": "A", "type": "text"}]}, SYSTEM_CALLER)
    assert "Contact" in env.plain(f"site forms list {sid}")
    assert "No submissions" in env.plain(f"site forms submissions {form['id']}")
    env.call(env.service.submit_form, form["id"], {"a": "hello there"}, "10.0.0.1")
    assert "hello there" in env.plain(f"site forms submissions {form['id']}")
    assert "No submissions" in env.plain(f"site forms submissions {form['id']} --status spam")

    media, _ = env.call(env.service.upload_media, sid, {"buffer": PNG, "originalname": "pic.png"}, {"alt": "a pixel"}, SYSTEM_CALLER)
    assert "pic.png" in env.plain(f"site media list {sid}") and "ok" in env.plain(f"site media list {sid}")
    assert "No linked files" in env.plain(f"site media list {sid} --q nothing")
    assert "Unlinked 1 file(s)." in env.plain(f"site media rm {media['id']}")
    assert "name the links" in env.plain("site media rm")

    assert "has no live version" in env.plain(f"site export {sid}")
    assert env.run(f"site export {sid}").exit_code == 1


def test_publishing_commands_end_with_1_and_say_where_to_publish(env: Env):
    site = env.site()
    about = env.page(site["id"])
    for line in (f"site publish {site['id']}", f"site pages publish {about['id']}", f"site pages unpublish {about['id']}"):
        res = env.run(line)
        assert (line, res.exit_code) == (line, 1)
        assert "publish from the Console or with `site-engine publish`" in res.plain
    assert "name the pages: site pages publish" in env.plain("site pages publish")
    assert "name the site: site publish" in env.plain("site publish")


def test_the_permission_of_each_command_is_declared(env: Env):
    from .command_helpers import sub_permissions

    assert sub_permissions(env.cli, "site")["publish"] == ["site:publish"]
    site = env.cli.registry.find_processor("site")
    perms = {g.command: {p.command: p.required_permissions for p in g.processors or []} for g in site.processors if g.processors}
    assert perms["sites"] == {"list": ["site:read"]}
    assert perms["pages"] == {"list": ["site:read"], "publish": ["site:publish"], "unpublish": ["site:publish"], "rm": ["site:edit"]}
    assert perms["parts"] == {"list": ["site:read"], "show": ["site:read"], "rm": ["site:edit"]}
    assert perms["versions"] == {"list": ["site:read"], "activate": ["site:publish"]}
    assert perms["redirects"] == {"list": ["site:read"], "add": ["site:publish"], "rm": ["site:publish"]}
    assert perms["forms"] == {"list": ["site:read"], "submissions": ["site:forms"]}
    assert perms["media"] == {"list": ["site:read"], "rm": ["site:edit"]}


def test_parts_list_paged_kind_q_json_show_with_the_usage_and_rm_a_part_in_use_is_refused(env: Env):
    site = env.site()
    header = env.call(env.service.create_part, site["id"], {"kind": "header", "name": "Top bar"}, SYSTEM_CALLER)
    shared = env.call(env.service.create_part, site["id"], {"kind": "shared", "name": "Signup"}, SYSTEM_CALLER)
    assert "Top bar" in env.plain(f"site parts list {site['id']}")
    assert [p["name"] for p in payload(env.run(f"site parts list {site['id']} --kind shared --json").text)["items"]] == ["Signup"]
    assert payload(env.run(f"site parts list {site['id']} --q top --json").text)["total"] == 1
    assert len(payload(env.run(f"site parts list {site['id']} --json --take 1").text)["items"]) == 1
    assert "name the site" in env.plain("site parts list")
    assert "No parts" in env.plain(f"site parts list {site['id']} --kind footer")
    env.call(env.service.update_site, site["id"], {"header": header["id"]}, SYSTEM_CALLER)
    shown = env.plain(f"site parts show {header['id']}")
    assert "Top bar (header)" in shown and "site header" in shown
    assert "name the part" in env.plain("site parts show")
    assert payload(env.run(f"site parts show {header['id']} --json").text)["usage"]["siteFields"] == ["header"]
    assert "the part is in use" in env.plain(f"site parts rm {header['id']}")
    assert env.run(f"site parts rm {header['id']}").exit_code == 1
    assert "Deleted 1" in env.plain(f"site parts rm {shared['id']}")
    assert "name the parts" in env.plain("site parts rm")
    # the bare group is the list
    assert "Top bar" in env.plain(f"site parts {site['id']}")


def test_commands_follow_the_permissions_of_the_signed_in_user(tmp_path: Any):
    service = SiteService(SiteServiceOptions(store=MemorySiteStore()))
    cli = create_qd_server(QdServerOptions(data_dir=str(tmp_path), configure=lambda b: b.add_processor(CliSiteCommandProcessor(service))))
    protect(cli)
    with TestClient(cli.app) as client:
        tokens = add_users(client, {
            "reader": ["commands:execute", "site:read"],
            "editor": ["commands:execute", "site:read", "site:edit"],
        })
        site = client.portal.call(service.create_site, {"name": "Demo"}, SYSTEM_CALLER)
        about = client.portal.call(service.create_page, site["id"], {"title": "About"}, SYSTEM_CALLER)
        assert "Demo" in run_command(client, cli, "site sites list", tokens["reader"]).plain
        refused = run_command(client, cli, f"site pages rm {about['id']}", tokens["reader"])
        assert refused.status == 403
        assert "Deleted" not in refused.plain
        assert len(client.portal.call(service.list_pages, site["id"], {})["items"]) == 2
        ok = run_command(client, cli, f"site pages rm {about['id']}", tokens["editor"])
        assert ok.exit_code == 0
        assert "Deleted 1 page(s)." in ok.plain
