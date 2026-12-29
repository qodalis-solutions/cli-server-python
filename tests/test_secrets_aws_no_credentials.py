"""An AWS mount stored before "Use the server's credentials" existed has empty keys: it is in the state ``error`` with a plain reason, never signed with the
server's own credentials unasked, and counted in the mount list and the overview.  Port of the Node secrets-aws-no-credentials tests."""

from __future__ import annotations

import json
import os

from fastapi.testclient import TestClient

from qodalis_server import QdServerOptions, create_qd_server
import qodalis_server_secrets_aws.plugin as aws_plugin

from .command_helpers import V1, add_users, protect

NOW = "2026-12-01T00:00:00.000Z"
REASON = "no credentials: enter keys or turn on 'Use the server's credentials'"


def rig(tmp_path, monkeypatch, settings):
    with open(os.path.join(tmp_path, "secret-mounts.json"), "w", encoding="utf-8") as f:
        json.dump({"format": 1, "items": [{"id": "old-aws", "path": "aws", "backend": "aws-secrets-manager", "settings": settings, "secrets": {}, "refreshSeconds": 300,
                                           "maxStaleSeconds": 86400, "readOnly": True, "version": 1, "createdAt": NOW, "updatedAt": NOW}], "meta": {}}, f)
    # The server's credentials are in the environment: they must not be used unasked
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAFROMTHEENVIRONMENT")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "environment-secret-key-0123456789")
    cli = create_qd_server(QdServerOptions(data_dir=str(tmp_path), configure=lambda b: b.add_plugin(aws_plugin)))
    protect(cli)
    return cli


class TestAStoredAwsMountWithoutKeys:
    def test_is_in_the_state_error_with_a_plain_reason_in_the_list_and_the_overview(self, tmp_path, monkeypatch):
        cli = rig(tmp_path, monkeypatch, {"region": "eu-north-1"})
        with TestClient(cli.app) as c:
            h = {"Authorization": f"Bearer {add_users(c, {'admin': ['secrets:read', 'secrets:write', 'secrets:admin', 'commands:execute']})['admin']}"}
            listed = c.get(f"{V1}/secrets/-/mounts", headers=h)
            assert listed.status_code == 200
            assert len(listed.json()["items"]) == 1
            item = listed.json()["items"][0]
            assert (item["id"], item["state"], item["lastError"]) == ("old-aws", "error", REASON)
            overview = c.get(f"{V1}/secrets/overview", headers=h).json()
            assert [(m["id"], m["state"]) for m in overview["mounts"]] == [("old-aws", "error")]

    def test_says_so_with_use_the_servers_credentials_off_and_no_keys_too(self, tmp_path, monkeypatch):
        cli = rig(tmp_path, monkeypatch, {"region": "eu-north-1", "useServerCredentials": False, "accessKeyId": ""})
        with TestClient(cli.app) as c:
            h = {"Authorization": f"Bearer {add_users(c, {'admin': ['secrets:read', 'secrets:write', 'secrets:admin', 'commands:execute']})['admin']}"}
            info = c.get(f"{V1}/secrets/-/mounts/old-aws", headers=h).json()
            assert (info["state"], info["lastError"]) == ("error", REASON)

    def test_is_counted_by_the_health_of_the_mounts(self, tmp_path, monkeypatch):
        cli = rig(tmp_path, monkeypatch, {"region": "eu-north-1"})
        with TestClient(cli.app):
            assert [m["id"] for m in cli.builder.secret_mounts.summaries() if m["state"] == "error"] == ["old-aws"]
