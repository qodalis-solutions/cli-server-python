"""The folders of a server over HTTP (spec 1b.4): ``/-/folders/<path>`` (put, get, delete, rename) and the list; deleting needs an empty folder; a rename moves the
secrets and rewrites the references of settings and connections."""

from __future__ import annotations

import json

from qodalis_cli import CliServerOptions  # noqa: F401
from qodalis_cli_server_abstractions import CliConnectionInput
from qodalis_cli_server_abstractions.config import (
    CliConfigSectionDefinition,
    CliConfigSettingDefinition,
    CliStoredConfigProvider,
    cli_config_context,
)

from .command_helpers import V1
from .secrets_helpers import rig

S = f"{V1}/secrets"
USERS = {
    "writer": ["secrets:read", "secrets:write", "commands:execute"],
    "admin": ["secrets:read", "secrets:write", "secrets:reveal", "secrets:admin", "commands:execute", "connections:read", "connections:write"],
}


class Api:
    def __init__(self, cli, c, t, audit):
        self.cli, self.c, self.t, self.audit = cli, c, t, audit

    def call(self, method, url, who, body=None):
        return self.c.request(method.upper(), f"{S}{url}", headers={"Authorization": f"Bearer {self.t[who]}"}, **({} if body is None else {"json": body}))


class TestTheFoldersOfAServer:
    def test_put_get_delete_folders_and_the_list_description_rules_count_deleting_needs_the_folder_to_be_empty_409_not_empty(self, tmp_path):
        with rig(str(tmp_path), USERS) as parts:
            a = Api(*parts)
            assert a.call("put", "/prod/db", "admin", {"value": "prod-db-value-1"}).status_code == 201
            assert a.call("put", "/-/folders/prod", "writer", {"description": "Production"}).status_code == 200
            assert a.call("put", "/-/folders/ops/tools", "writer", {"description": "Tools"}).status_code == 201
            one = a.call("get", "/-/folders/prod", "writer").json()
            for key, value in {"path": "prod", "description": "Production", "rules": [], "inherit": True, "count": 1, "explicit": True}.items():
                assert one[key] == value, key
            listed = {f["path"]: f for f in a.call("get", "/folders", "writer").json()}
            assert (listed["ops"]["count"], listed["ops"].get("description")) == (0, None)
            assert (listed["ops/tools"]["count"], listed["ops/tools"]["description"]) == (0, "Tools")
            assert (listed["prod"]["count"], listed["prod"]["description"]) == (1, "Production")
            assert listed["$settings"]["count"] == 0 and listed["$connections"]["count"] == 0
            assert a.call("delete", "/-/folders/prod", "writer").json()["code"] == "not_empty"
            assert a.call("delete", "/-/folders/prod", "writer").status_code == 409
            assert a.call("delete", "/-/folders/ops/tools", "writer").json() == {"deleted": True}
            assert a.call("delete", "/-/folders/ops/tools", "writer").status_code == 404
            assert a.call("put", "/-/folders/$settings", "admin", {}).status_code == 400
            assert a.call("put", "/-/folders/bad%20path", "admin", {}).status_code == 400

    def test_the_folder_edits_are_audited_without_a_value(self, tmp_path):
        with rig(str(tmp_path), USERS) as parts:
            a = Api(*parts)
            a.call("put", "/-/folders/prod", "admin", {"description": "Production"})
            a.call("put", "/-/folders/prod", "admin", {"rules": [{"subject": {"kind": "user", "id": "ann"}, "actions": ["read"]}]})
            a.call("put", "/x/y", "admin", {"value": "never-in-the-audit-1"})
            a.call("post", "/-/folders/prod/rename", "admin", {"to": "live"})
            a.call("delete", "/-/folders/live", "admin")
            events = [(e.event, e.details) for e in a.audit.entries if e.event.startswith("secrets.folder")]
            assert events[:3] == [("secrets.folder.put", "prod"), ("secrets.folder.put", "prod (rules)"), ("secrets.folder.rename", "prod -> live (0 renamed)")]
            assert events[3] == ("secrets.folder.delete", "live")
            assert "never-in-the-audit-1" not in json.dumps([e.details for e in a.audit.entries])

    def test_post_folders_path_rename_needs_secrets_admin_moves_the_secrets_and_answers_what_it_rewrote_the_connection_that_pointed_at_a_secret_now_points_at_the_new_name(self, tmp_path):
        with rig(str(tmp_path), USERS) as parts:
            a = Api(*parts)
            cli, c = a.cli, a.c
            assert a.call("put", "/prod/redis-pass", "admin", {"value": "redis-pass-value1"}).status_code == 201
            connections = cli.builder.connections
            c.portal.call(connections.create, CliConnectionInput(name="cache", type="redis", settings={"host": "localhost", "password": {"secretRef": "prod/redis-pass"}}))
            provider = CliStoredConfigProvider(id="tester", title="Tester", sections=[CliConfigSectionDefinition(id="s", settings=[CliConfigSettingDefinition(key="k", type="secret")])])
            cli.builder.add_config_provider(provider)
            registry = cli.builder.config_registry
            c.portal.call(registry.ready)
            from qodalis_cli.config import CliConfigService

            c.portal.call(CliConfigService(registry).update, "tester", "s", {"changes": {"k": {"secretRef": "prod/redis-pass"}}}, cli_config_context(None, "api"))
            assert a.call("post", "/-/folders/prod/rename", "writer", {"to": "live"}).status_code == 403
            renamed = a.call("post", "/-/folders/prod/rename", "admin", {"to": "live"})
            assert renamed.status_code == 200
            body = renamed.json()
            assert body["renamed"] == 1 and body["from"] == "prod" and body["to"] == "live"
            assert body["references"]["settings"] == 1 and body["references"]["connections"] == 1 and body["unrewritten"] == []
            assert a.call("get", "/live/redis-pass", "admin").status_code == 200
            assert a.call("get", "/prod/redis-pass", "admin").status_code == 404
            assert connections.get("cache").secrets["password"]["secretRef"] == "live/redis-pass"
            assert provider.value("s", "k") == "redis-pass-value1"
            assert a.call("post", "/-/folders/live/rename", "admin", {"to": ""}).status_code == 400
            assert a.call("post", "/-/folders/live/rename", "admin", {}).status_code == 400
            assert "redis-pass-value1" not in json.dumps(body)
