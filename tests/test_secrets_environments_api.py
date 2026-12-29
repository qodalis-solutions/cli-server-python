"""``?env=`` on the routes of the secrets API (spec 1b.6) and the environment of a server (the option ``environment``, ``QCLI_ENVIRONMENT``)."""

from __future__ import annotations

import json

import pytest

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_server_abstractions import CliSecretPut

from .command_helpers import V1
from .secrets_helpers import rig

S = f"{V1}/secrets"
USERS = {"admin": ["secrets:read", "secrets:write", "secrets:reveal", "secrets:admin", "commands:execute"]}


class Api:
    def __init__(self, cli, c, t, audit):
        self.cli, self.c, self.t, self.audit = cli, c, t, audit

    def call(self, method, url, body=None):
        return self.c.request(method.upper(), f"{S}{url}", headers={"Authorization": f"Bearer {self.t['admin']}"}, **({} if body is None else {"json": body}))


class TestTheServer:
    def test_its_environment_comes_from_the_option_or_qcli_environment_the_option_wins_a_wrong_name_stops_the_start(self, tmp_path, monkeypatch):
        monkeypatch.delenv("QCLI_ENVIRONMENT", raising=False)
        from fastapi.testclient import TestClient

        a = create_cli_server(CliServerOptions(data_dir=str(tmp_path / "a2"), environment="prod"))
        with TestClient(a.app) as client:
            client.portal.call(lambda: a.builder.secrets.set("db", "base-value-1111"))
            client.portal.call(lambda: a.builder.secrets.put("db@prod", CliSecretPut(value="prod-value-1111")))
            assert a.builder.secrets.get_sync("db") == "prod-value-1111"
            assert a.builder.plugin_services.get("flows.secrets").get("db") == "prod-value-1111"
            assert a.builder.secrets.environment == "prod"
        monkeypatch.setenv("QCLI_ENVIRONMENT", "dev")
        b = create_cli_server(CliServerOptions(data_dir=str(tmp_path / "b")))
        with TestClient(b.app) as client:
            client.portal.call(lambda: b.builder.secrets.set("db", "base-value-1111"))
            client.portal.call(lambda: b.builder.secrets.put("db@dev", CliSecretPut(value="dev-value-11111")))
            assert b.builder.secrets.get_sync("db") == "dev-value-11111"
        c = create_cli_server(CliServerOptions(data_dir=str(tmp_path / "c"), environment="prod"))
        with TestClient(c.app):
            assert c.builder.secrets.environment == "prod"
        monkeypatch.setenv("QCLI_ENVIRONMENT", "Not Valid")
        with pytest.raises(Exception, match="QCLI_ENVIRONMENT"):
            create_cli_server(CliServerOptions(data_dir=str(tmp_path / "d")))
        with pytest.raises(Exception, match="environment"):
            create_cli_server(CliServerOptions(data_dir=str(tmp_path / "e"), environment="Bad Name"))

    def test_env_on_the_routes_put_get_versions_reveal_restore_rotate_activity_list_delete_unknown_or_malformed_environments_are_400_a_missing_base_is_409(self, tmp_path):
        with rig(str(tmp_path), USERS) as parts:
            a = Api(*parts)
            assert a.call("put", "/prod/db", {"value": "base-value-1111"}).status_code == 201
            assert a.call("put", "/prod/db?env=prod", {"value": "prod-value-1111"}).status_code == 201
            assert a.call("put", "/prod/db?env=prod", {"value": "prod-value-2222"}).status_code == 200
            unknown = a.call("put", "/prod/db?env=nope", {"value": "x-value-123456"}).json()
            assert unknown["code"] == "invalid" and isinstance(unknown["fields"]["env"], str)
            assert a.call("put", "/prod/db?env=Bad", {"value": "x-value-123456"}).status_code == 400
            no_base = a.call("put", "/other?env=prod", {"value": "x-value-123456"})
            assert no_base.status_code == 409 and no_base.json()["code"] == "no_base"
            one = a.call("get", "/prod/db?env=prod").json()
            assert (one["name"], one["environment"], one["version"]) == ("prod/db", "prod", 2)
            base = a.call("get", "/prod/db").json()
            assert (base["name"], base["version"], base["environments"]) == ("prod/db", 1, ["prod"])
            assert a.call("get", "/prod/db?env=staging").status_code == 404
            assert [v["version"] for v in a.call("get", "/prod/db/-/versions?env=prod").json()["items"]] == [2, 1]
            assert a.call("post", "/prod/db/-/reveal?env=prod", {"reason": "testing"}).json() == {"value": "prod-value-2222"}
            assert a.call("post", "/prod/db/-/reveal", {"reason": "testing"}).json() == {"value": "base-value-1111"}
            assert a.call("post", "/prod/db/-/versions/1/reveal?env=prod", {}).json() == {"value": "prod-value-1111"}
            assert a.call("post", "/prod/db/-/versions/1/restore?env=prod").status_code == 200
            assert a.call("post", "/prod/db/-/reveal?env=prod", {"reason": "testing"}).json() == {"value": "prod-value-1111"}
            rotated = a.call("post", "/prod/db/-/rotate?env=prod", {"generate": {"kind": "token"}})
            assert rotated.status_code == 200
            assert rotated.json()["environment"] == "prod" and rotated.json()["version"] == 4
            assert a.call("get", "/prod/db").json()["version"] == 1
            activity = a.call("get", "/prod/db/-/activity?env=prod&kind=audit").json()
            assert len(activity["items"]) > 0
            assert all(i["details"].startswith("prod/db@prod") for i in activity["items"])
            listed = a.call("get", "?env=prod").json()
            assert [(i["name"], i.get("environment")) for i in listed["items"]] == [("prod/db", "prod")]
            first = a.call("get", "").json()["items"][0]
            assert first["name"] == "prod/db" and first["environments"] == ["prod"]
            assert a.call("delete", "/prod/db?env=prod").status_code == 200
            assert a.call("get", "/prod/db").json()["environments"] == []
            overview = a.call("get", "/overview").json()
            assert overview["environment"] is None and overview["environments"] == ["dev", "staging", "prod"]
            assert "value-" not in json.dumps([e.details for e in a.audit.entries])

    def test_status_and_overview_say_the_environment_of_the_server_and_the_known_ones(self, tmp_path):
        with rig(str(tmp_path), USERS, environment="qa") as parts:
            a = Api(*parts)
            status = a.call("get", "/status").json()
            assert status["environment"] == "qa"
            assert list(status.keys())[:3] == ["backend", "environment", "keySource"]
            overview = a.call("get", "/overview").json()
            assert overview["environment"] == "qa" and overview["environments"] == ["dev", "staging", "prod", "qa"]
            assert a.call("get", "/environments").json() == {"current": "qa", "known": ["dev", "staging", "prod", "qa"]}
