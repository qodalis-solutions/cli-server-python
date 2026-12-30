"""The site commands for publishing, versions, redirects, export, flows and data (Node: site-commands-publish-data.test.ts): success, validation error,
permission refusal, not found, ``--yes``.  This server does not render: ``site publish`` says where to publish, and the live versions the version commands work
on are uploaded on the client path (the bundle, the build, the upload)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from qodalis_server_flows import QdFlowsBuilder, SYSTEM_CALLER as FLOWS_SYSTEM
from qodalis_server_site.service_base import SYSTEM_CALLER

from .site_commands_helpers import Env, make_env, env, penv  # noqa: F401


def test_publish_says_where_to_publish_and_checks_its_arguments_first(env: Env):
    res = env.run("site publish Demo")
    assert res.exit_code == 1 and "publish from the Console or with `site-engine publish`" in res.plain
    assert "usage: site publish <site>" in env.plain("site publish")
    assert "site not found" in env.plain("site publish nothing")


def test_publish_pages_all_unpublish_and_note_when_the_server_renders(tmp_path):
    with make_env(tmp_path) as e:
        e.service.options.render = "server"
        assert "page not found" in e.plain("site publish Demo --pages /missing")
        guard = e.run("site publish Demo --unpublish Demo:/about")
        assert guard.exit_code == 1 and "Would take 1 page(s) off the live site" in guard.plain
        # the render itself is the client's: a server that renders is not Python, so the service refuses with the same message
        assert e.run("site publish Demo --pages Demo:/about").exit_code == 1


def test_versions_show_activate_rm_export_by_site_number(env: Env):
    sid = env.site["id"]
    env.publish_live(sid, [env.site["homePageId"]], note="First")
    env.publish_live(sid, [env.site["homePageId"], env.about["id"]], note="Second")
    env.publish_live(sid, [env.site["homePageId"]], note="Third")
    versions = env.json("site versions list Demo --json --size 2")
    assert [len(versions["items"]), versions["total"]] == [2, 3]
    assert "live" in env.plain("site versions list Demo")
    assert "Number: 1" in env.plain("site versions show Demo:1")
    second = env.json("site versions show Demo:2 --json")
    assert second["number"] == 2 and second["note"] == "Second"
    assert "version not found: 9 of Demo" in env.plain("site versions show Demo:9")
    assert "version not found" in env.plain("site versions show nope")
    guard = env.run("site versions activate Demo:1")
    assert guard.exit_code == 1 and "Would make version 1 the live one" in guard.plain
    assert "Version 1 is live" in env.plain("site versions activate Demo:1 --yes")
    assert "active version cannot be deleted" in env.plain("site versions rm Demo:1 --yes")
    assert "Would delete version 2" in env.plain("site versions rm Demo:2")
    assert "Version 2 deleted" in env.plain("site versions rm Demo:2 --yes")
    v1 = env.json("site versions show Demo:1 --json")
    expected = f"/api/v1/qd/site/versions/{v1['id']}/export"
    assert env.plain("site versions export Demo:1").strip() == expected
    assert env.plain("site export Demo").strip() == expected


def test_export_of_a_site_without_a_live_version_is_an_error(env: Env):
    res = env.run("site export Demo")
    assert res.exit_code == 1 and "no live version" in res.plain


def test_publishing_permissions_name_site_publish_and_site_admin(penv: Env):
    penv.publish_live(penv.site["id"], [penv.site["homePageId"]])
    reader = penv.tokens["reader"]
    for line, permission in [("site publish Demo", "site:publish"), ("site versions activate Demo:1 --yes", "site:publish"), ("site versions rm Demo:1 --yes", "site:admin"),
                             ("site export Demo", "site:admin"), ("site versions export Demo:1", "site:admin"), ("site redirects add Demo /a /b", "site:publish")]:
        penv.refused(line, reader, permission)
    assert penv.run("site versions list Demo", reader).exit_code == 0


def test_redirects_add_list_paged_rm_needs_yes_validation(env: Env):
    assert "No redirects" in env.plain("site redirects list Demo")
    assert "Redirect /old -> /about added" in env.plain("site redirects add Demo /old /about")
    assert env.run("site redirects add Demo /older https://example.com/x").exit_code == 0
    listing = env.json("site redirects list Demo --json --size 1")
    assert [len(listing["items"]), listing["total"]] == [1, 2]
    again = env.plain("site redirects add Demo /old /again").lower()
    assert "redirect from this path already" in again or "exists" in again
    assert "fromPath must be a path" in env.plain("site redirects add Demo old /x")
    assert "usage: site redirects add" in env.plain("site redirects add Demo /x")
    rid = listing["items"][0]["id"]
    guard = env.run(f"site redirects rm {rid}")
    assert guard.exit_code == 1 and "Would delete the redirect" in guard.plain
    assert "Redirect deleted" in env.plain(f"site redirects rm {rid} --yes")
    assert "redirect not found" in env.plain(f"site redirects rm {rid} --yes")


def test_flows_list_the_flows_scoped_to_a_site_and_say_when_the_plugin_is_not_loaded(env: Env):
    none = env.run("site flows list Demo")
    assert none.exit_code == 1 and "flows plugin is not loaded" in none.plain


def test_flows_list_with_the_flows_plugin(tmp_path):
    flows = QdFlowsBuilder().use_memory().set_console_dir(False).build()
    with make_env(tmp_path, flows=lambda: flows.service) as e:
        e.cli.mount_plugin(flows)
        assert "No flows for this site" in e.plain("site flows list Demo")
        definition = {"schema": 1, "permissions": [], "scope": {"plugin": "site", "id": e.site["id"]},
                      "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "done", "type": "control.end", "config": {}}],
                      "edges": [{"id": "e0", "from": "trigger", "to": "done", "port": "out"}]}
        e.client.portal.call(flows.service.create, FLOWS_SYSTEM, {"name": "site-flow", "definition": definition})
        listed = e.json("site flows list Demo --json")
        assert listed["total"] == 1 and listed["items"][0]["name"] == "site-flow"
        assert "site not found" in e.plain("site flows list nothing")


# ------------------------------------------------------------------ data

class Source:
    id = "fake"
    label = "Fake"

    async def collections(self):
        return [{"id": "plain", "label": "Plain", "keyField": None, "fields": [{"name": "name", "label": "Name", "type": "text"}]}]

    async def rows(self, collection, limit):
        return [{"name": "one"}, {"name": "two"}][:limit]


class Explorer:
    def sources(self):
        return [SimpleNamespace(name="db", kind="sql", read_only=True, description="")]

    def can_query(self, caller, source):
        return True

    async def execute(self, request):
        return SimpleNamespace(success=True, error=None, columns=["name", "age", "id"], rows=[["Ann", 31, 1], ["Bob", "40", 2]])


class Services:
    def __init__(self, **items: Any) -> None:
        self.items = items

    def get(self, name: str):
        return self.items.get(name)

    def names(self, prefix: str = ""):
        return [n for n in self.items if n.startswith(prefix)]

    def has(self, name: str) -> bool:
        return name in self.items


FIELDS = '[{"name":"name","type":"text"},{"name":"age","label":"Age","type":"number"},{"name":"id","type":"number"}]'


@pytest.fixture
def denv(tmp_path):
    services = Services(**{"data-explorer": Explorer(), "site.sources:fake": Source()})
    with make_env(tmp_path, services=services) as e:
        yield e


def test_data_collections_and_rows_of_a_site(denv: Env):
    assert "fake/plain" in denv.plain("site data collections Demo")
    assert denv.json("site data collections Demo --json --size 1")["total"] >= 1
    denv.call(denv.service.update_site, denv.site["id"], {"dataCollections": ["fake/plain"]}, SYSTEM_CALLER)
    assert "one" in denv.plain("site data rows Demo fake/plain")
    assert len(denv.json("site data rows Demo fake/plain --limit 1 --json")["rows"]) == 1
    assert denv.run("site data rows Demo content/none").exit_code == 1
    assert "usage: site data rows" in denv.plain("site data rows Demo")
    assert "usage: site data collections" in denv.plain("site data collections")


def test_data_sets_create_list_show_set_round_trip_test_rm_errors(denv: Env):
    assert "No data sets" in denv.plain("site data sets")
    made = denv.plain(f'site data sets create people name=People source=db query="select name, age, id from people" key=id --json \'{FIELDS}\'')
    assert 'Data set "People" created: collection datasets/people' in made
    assert denv.json("site data sets list --json")["total"] == 1
    assert "people" in denv.plain("site data sets list")
    shown = denv.run("site data sets show people --json").text
    parsed = denv.json("site data sets show people --json")
    assert parsed["id"] == "people" and parsed["source"] == "db" and parsed["keyField"] == "id"
    assert "select name, age, id from people" in denv.plain("site data sets show people")
    assert "No change" in denv.plain("site data sets set people --json '" + shown.replace("'", "'\\''") + "'")
    assert 'Data set "Humans" saved' in denv.plain("site data sets set people name=Humans")
    assert "No change" in denv.plain("site data sets set people name=Humans")
    assert "nothing to change" in denv.plain("site data sets set people")
    assert 'unknown key "colour"; the keys are: name, source, query, key' in denv.plain("site data sets set people colour=red")
    assert "no source nope" in denv.plain("site data sets set people source=nope")
    assert "one statement" in denv.plain('site data sets set people query="a; b"')
    assert "id must be" in denv.plain('site data sets create Bad_Id name=x source=db query="select 1"')
    assert "fields must be a list" in denv.plain('site data sets create people name=x source=db query="select 1"')
    assert "data set not found" in denv.plain("site data sets show nope")
    assert "Ann" in denv.plain('site data sets test source=db query="select name from people"')
    assert "query is required" in denv.plain("site data sets test source=db")
    guard = denv.run("site data sets rm people")
    assert guard.exit_code == 1 and 'Would delete the data set "Humans"' in guard.plain
    assert 'Data set "Humans" deleted' in denv.plain("site data sets rm people --yes")
    assert "data set not found" in denv.plain("site data sets rm people --yes")


def test_data_sets_need_the_data_explorer_and_site_admin(env: Env):
    res = env.run("site data sets list")
    assert res.exit_code == 1 and "data explorer is not loaded" in res.plain


def test_data_sets_are_refused_without_site_admin(tmp_path):
    services = Services(**{"data-explorer": Explorer()})
    with make_env(tmp_path, {"reader": ["commands:execute", "site:read"]}, services=services) as e:
        e.refused("site data sets list", e.tokens["reader"], "site:admin")
