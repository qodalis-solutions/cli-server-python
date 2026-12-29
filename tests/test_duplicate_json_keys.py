"""A JSON body with a key given twice is refused with 400 ``invalid`` on the write routes of the vault, the connections and the data explorer sources."""

from __future__ import annotations

from qodalis_server.utils.duplicate_keys import find_duplicate_key

from .command_helpers import V1
from .secrets_helpers import rig

PERMS = ["secrets:read", "secrets:write", "secrets:reveal", "secrets:admin", "connections:read", "connections:write", "data:admin", "commands:execute"]


def raw(c, token, method, url, body):
    return c.request(method.upper(), url, headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"}, content=body)


class TestFindDuplicateKey:
    def test_sees_the_top_level_and_one_level_of_settings_and_fields(self):
        assert find_duplicate_key('{"value":"a","value":"b"}') == "value"
        assert find_duplicate_key('{"settings":{"host":"a","host":"b"}}') == "settings.host"
        assert find_duplicate_key('{"fields":{"a":1,"a":2}}') == "fields.a"
        assert find_duplicate_key('{"value":"a","other":{"x":1,"x":2}}') is None
        assert find_duplicate_key('{"settings":{"a":{"b":1,"b":2}}}') is None
        assert find_duplicate_key(r'{"v":"a\"v","\u0076":"b"}') == "v"
        assert find_duplicate_key('{"a":[{"x":1,"x":2}],"b":null,"c":1.5e3,"d":true}') is None
        assert find_duplicate_key("not json") is None
        assert find_duplicate_key('[{"a":1,"a":2}]') is None


class TestBodyWithAKeyGivenTwice:
    def test_is_refused_on_a_secret_put_and_nothing_is_stored(self, tmp_path):
        with rig(str(tmp_path), {"admin": PERMS}) as (cli, c, t, _a):
            res = raw(c, t["admin"], "put", f"{V1}/secrets/dup-one", '{"value":"some-value-123","value":"other-value-456"}')
            assert res.status_code == 400
            assert res.json() == {"error": "the key value is given twice", "code": "invalid", "fields": {"value": "given twice"}}
            assert cli.builder.secrets.describe_sync("dup-one") is None
            assert raw(c, t["admin"], "put", f"{V1}/secrets/dup-one", '{"value":"some-value-123"}').status_code == 201

    def test_is_refused_before_authentication(self, tmp_path):
        with rig(str(tmp_path), {"admin": PERMS}) as (_cli, c, _t, _a):
            res = c.put(f"{V1}/secrets/dup-two", headers={"Content-Type": "application/json"}, content='{"value":"a","value":"b"}')
            assert res.status_code == 400

    def test_is_refused_on_a_connection_post(self, tmp_path):
        with rig(str(tmp_path), {"admin": PERMS}) as (_cli, c, t, _a):
            res = raw(c, t["admin"], "post", f"{V1}/connections", '{"name":"a","type":"postgres","name":"b"}')
            assert res.status_code == 400
            assert res.json() == {"error": "the key name is given twice", "code": "invalid", "fields": {"name": "given twice"}}

    def test_is_refused_on_a_mount_post_also_one_level_down_in_settings(self, tmp_path):
        with rig(str(tmp_path), {"admin": PERMS}) as (_cli, c, t, _a):
            top = raw(c, t["admin"], "post", f"{V1}/secrets/-/mounts", '{"id":"m","id":"n","path":"p/v","backend":"fake","settings":{}}')
            assert top.status_code == 400
            assert top.json() == {"error": "the key id is given twice", "code": "invalid", "fields": {"id": "given twice"}}
            nested = raw(c, t["admin"], "post", f"{V1}/secrets/-/mounts", '{"id":"m","path":"p/v","backend":"fake","settings":{"address":"a","address":"b"}}')
            assert nested.status_code == 400
            assert nested.json() == {"error": "the key settings.address is given twice", "code": "invalid", "fields": {"settings.address": "given twice"}}

    def test_is_refused_on_a_data_explorer_source_post(self, tmp_path):
        with rig(str(tmp_path), {"admin": PERMS}) as (_cli, c, t, _a):
            res = raw(c, t["admin"], "post", "/api/qd/data-explorer/admin/sources", '{"name":"s","name":"t","type":"x"}')
            assert res.status_code == 400
            assert res.json()["code"] == "invalid"
            assert res.json()["fields"] == {"name": "given twice"}

    def test_is_no_problem_outside_these_routes(self, tmp_path):
        with rig(str(tmp_path), {"admin": PERMS}) as (_cli, c, t, _a):
            res = raw(c, t["admin"], "post", f"{V1}/execute", '{"command":"echo a","command":"echo b"}')
            assert (res.json() or {}).get("code") != "invalid"
