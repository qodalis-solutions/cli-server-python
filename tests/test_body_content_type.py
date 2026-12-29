"""A write body that is not declared as JSON is not read (as in Node, whose ``express.json`` parses ``application/json`` only): the controllers of the
secrets and the connections see an empty body, so the same request answers what an empty one answers."""

from __future__ import annotations

import pytest

from .command_helpers import V1
from .secrets_helpers import rig

S = f"{V1}/secrets"
C = f"{V1}/connections"
USERS = {"writer": ["secrets:read", "secrets:write", "connections:read", "connections:write", "commands:execute"]}
TEXT = '{"value": "abc"}'
CONNECTION = '{"name": "a", "type": "sqlite", "settings": {"file": "a.db"}}'


def bearer(t):
    return {"Authorization": f"Bearer {t}"}


@pytest.mark.parametrize("content_type", ["text/plain", "application/x-www-form-urlencoded", "application/vnd.demo+json", "application/octet-stream", None])
def test_a_secret_written_with_a_body_that_is_not_application_json_is_an_empty_write(tmp_path, content_type):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        headers = {**bearer(t["writer"]), **({"Content-Type": content_type} if content_type else {})}
        empty = c.put(f"{S}/empty", headers={**bearer(t["writer"]), "Content-Type": "application/json"}, content="{}")
        res = c.put(f"{S}/x", headers=headers, content=TEXT)
        assert (res.status_code, res.json()) == (empty.status_code, empty.json()) == (400, {"error": "value is required to create a secret", "code": "invalid"})
        assert c.get(f"{S}/x", headers=bearer(t["writer"])).status_code == 404


@pytest.mark.parametrize("declared", ["application/json", "application/json; charset=utf-8", "Application/JSON"])
def test_a_body_declared_as_application_json_is_read(tmp_path, declared):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        res = c.put(f"{S}/x", headers={**bearer(t["writer"]), "Content-Type": declared}, content=TEXT)
        assert res.status_code == 201


def test_a_connection_created_with_a_body_that_is_not_application_json_is_an_empty_write(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        res = c.post(C, headers={**bearer(t["writer"]), "Content-Type": "text/plain"}, content=CONNECTION)
        assert res.status_code == 400
        assert c.get(f"{C}/a", headers=bearer(t["writer"])).status_code == 404
        assert c.post(C, headers={**bearer(t["writer"]), "Content-Type": "application/json"}, content=CONNECTION).status_code == 201
