"""The HTTP routes with access rules (spec 1b.4): 404 for a hidden secret, 403 for a missing right, who may edit rules, the access check and a server with no rules."""

from __future__ import annotations

import json
import urllib.parse

from .command_helpers import V1
from .secrets_helpers import rig

S = f"{V1}/secrets"
USERS = {
    "reader": ["secrets:read", "commands:execute"],
    "other": ["secrets:read", "commands:execute"],
    "outsider": ["secrets:read", "secrets:write", "secrets:reveal", "commands:execute"],
    "writer": ["secrets:read", "secrets:write", "commands:execute"],
    "ruler": ["secrets:read", "secrets:write", "commands:execute"],
    "revealer": ["secrets:read", "secrets:write", "secrets:reveal", "commands:execute"],
    "admin": ["secrets:read", "secrets:write", "secrets:reveal", "secrets:admin", "commands:execute"],
}


class Api:
    def __init__(self, cli, c, t, audit):
        self.cli, self.c, self.t, self.audit = cli, c, t, audit

    def call(self, method, url, who, body=None):
        return self.c.request(method.upper(), f"{S}{url}", headers={"Authorization": f"Bearer {self.t[who]}"}, **({} if body is None else {"json": body}))


def ruled(tmp_path):
    """The server of the tests: the folder ``prod`` has rules for the group "readers", the users writer, ruler (admin) and revealer."""
    context = rig(str(tmp_path), USERS)
    parts = context.__enter__()
    a = Api(*parts)
    assert a.call("put", "/prod/db", "admin", {"value": "prod-db-value-1"}).status_code == 201
    assert a.call("put", "/prod/api", "admin", {"value": "prod-api-value-1"}).status_code == 201
    assert a.call("put", "/public/info", "admin", {"value": "public-info-val1"}).status_code == 201
    folder = a.call("put", "/-/folders/prod", "admin", {"description": "Production", "rules": [
        {"subject": {"kind": "group", "id": "readers"}, "actions": ["read"]},
        {"subject": {"kind": "user", "id": "writer"}, "actions": ["write"]},
        {"subject": {"kind": "user", "id": "ruler"}, "actions": ["admin"]},
        {"subject": {"kind": "user", "id": "revealer"}, "actions": ["reveal"]},
    ]})
    assert folder.status_code == 200, folder.text
    return context, a


class TestTheRoutesWithRules:
    def test_lists_counts_and_folders_show_a_person_only_what_the_rules_let_them_read_the_hidden_secret_answers_404_on_every_route(self, tmp_path):
        context, a = ruled(tmp_path)
        try:
            other = a.call("get", "", "other").json()
            assert [i["name"] for i in other["items"]] == ["public/info"] and other["total"] == 1
            assert a.call("get", "/overview", "other").json()["total"] == 1
            assert [f["path"] for f in a.call("get", "/folders", "other").json() if not f["path"].startswith("$")] == ["public"]
            for method, url, body in [
                ("get", "/prod/db", None),
                ("delete", "/prod/db", None),
                ("post", "/prod/db/-/reveal", {"reason": "testing"}),
                ("get", "/prod/db/-/versions", None),
                ("get", "/prod/db/-/activity", None),
                ("get", "/prod/db/-/access", None),
                ("post", "/prod/db/-/rotate", {"generate": {"kind": "token"}}),
                ("put", "/prod/db/-/rules", {"rules": []}),
            ]:
                res = a.call(method, url, "outsider", body)
                assert res.status_code == 404, f"{method} {url}: {res.status_code} {res.text}"
            # writing a name only the folders above can judge answers as a name that is not there does (re-review finding 2)
            hidden_put = a.call("put", "/prod/db", "outsider", {"value": "x-value-123456"})
            missing_put = a.call("put", "/prod/not-there", "outsider", {"value": "x-value-123456"})
            assert (hidden_put.status_code, hidden_put.json()["code"]) == (missing_put.status_code, missing_put.json()["code"])
            reader = a.call("get", "", "reader").json()
            assert [i["name"] for i in reader["items"]] == ["prod/api", "prod/db", "public/info"]
            assert a.call("get", "/prod/db", "reader").status_code == 200
            assert a.call("get", "", "admin").json()["total"] == 3
        finally:
            context.__exit__(None, None, None)

    def test_a_visible_secret_without_the_right_answers_403_write_reveal_delete(self, tmp_path):
        context, a = ruled(tmp_path)
        try:
            denied = a.call("put", "/prod/db", "reader", {"value": "x-value-123456"})
            assert denied.status_code == 403 and denied.json()["code"] == "forbidden"
            assert a.call("post", "/prod/db/-/reveal", "reader", {"reason": "testing"}).status_code == 403
            # writer holds the global write permission and the write rule, not the admin action: no delete
            assert a.call("delete", "/prod/db", "writer").status_code == 403
            assert a.call("put", "/prod/db", "writer", {"value": "written-by-writer-1"}).status_code == 200
            assert a.call("post", "/prod/db/-/reveal", "revealer", {"reason": "testing"}).json() == {"value": "written-by-writer-1"}
            assert a.call("put", "/prod/new", "writer", {"value": "new-by-writer-1111"}).status_code == 201
            assert a.call("put", "/prod/new2", "reader", {"value": "new-by-reader-1111"}).status_code == 403
            assert a.call("delete", "/prod/db", "ruler").status_code == 200
        finally:
            context.__exit__(None, None, None)

    def test_who_may_edit_rules_secrets_admin_or_secrets_write_with_the_admin_action_the_answer_of_access_says_where_each_rule_comes_from(self, tmp_path):
        context, a = ruled(tmp_path)
        try:
            body = {"rules": [{"subject": {"kind": "user", "id": "other"}, "actions": ["read"]}], "inherit": True}
            assert a.call("put", "/prod/api/-/rules", "writer", body).status_code == 403
            assert a.call("put", "/prod/api/-/rules", "reader", body).status_code == 403
            done = a.call("put", "/prod/api/-/rules", "ruler", body)
            assert done.status_code == 200
            assert "access" in done.json() and done.json()["name"] == "prod/api"
            access = a.call("get", "/prod/api/-/access", "reader")
            assert access.status_code == 200
            assert access.json()["inherit"] is True
            rules = access.json()["rules"]
            assert {"subject": {"kind": "user", "id": "other"}, "actions": ["read"], "origin": {"kind": "secret", "path": "prod/api"}} in rules
            assert {"subject": {"kind": "group", "id": "readers", "label": "readers"}, "actions": ["read"], "origin": {"kind": "folder", "path": "prod"}} in rules
            assert a.call("put", "/prod/api/-/rules", "admin", {"rules": [{"subject": {"kind": "robot", "id": "x"}, "actions": ["read"]}]}).status_code == 400
            assert a.call("put", "/prod/api/-/rules", "admin", {}).status_code == 400
            assert a.call("put", "/prod/api/-/rules", "admin", {"rules": []}).status_code == 200
            # Folder rules: the same rule
            assert a.call("put", "/-/folders/prod", "writer", {"rules": []}).status_code == 403
            events = [(e.event, e.details) for e in a.audit.entries if e.event == "secrets.rules"]
            assert events == [("secrets.rules", "prod/api: 1 rule(s)"), ("secrets.rules", "prod/api: 0 rule(s)")]
        finally:
            context.__exit__(None, None, None)

    def test_a_managed_secret_refuses_rules_and_rules_take_no_environment(self, tmp_path):
        context, a = ruled(tmp_path)
        try:
            from qodalis_cli_server_abstractions import CliSecretSetOptions

            a.c.portal.call(lambda: a.cli.builder.secrets.set("config:p:s:k", "managed-value-11", CliSecretSetOptions(managed=True)))
            managed = a.call("put", "/config:p:s:k/-/rules", "admin", {"rules": []})
            assert managed.status_code == 409 and managed.json()["code"] == "managed"
            env = a.call("put", "/prod/api/-/rules?env=prod", "admin", {"rules": []})
            assert env.status_code == 400 and env.json()["fields"] == {"env": "rules take no environment"}
        finally:
            context.__exit__(None, None, None)

    def test_get_access_check_says_yes_or_no_with_the_reason_for_a_user_a_group_a_plugin_a_flow_a_token(self, tmp_path):
        context, a = ruled(tmp_path)
        try:
            def q(subject, action="read", name="prod/db"):
                return a.call("get", f"/-/access/check?name={urllib.parse.quote(name)}&subject={urllib.parse.quote(subject)}&action={action}", "reader")

            got = q("group:readers").json()
            assert got["allowed"] is True and got["reason"] == "rule"
            assert list(got.keys()) == ["name", "action", "allowed", "reason", "effective", "subject"]
            got = q("user:nobody").json()
            assert got["allowed"] is False and got["reason"] == "denied"
            got = q("plugin:weather", "use").json()
            assert got["allowed"] is True and got["reason"] == "baseline"
            assert q("flow:f-1", "use", "public/info").json()["allowed"] is True
            assert q("bad").status_code == 400
            assert q("user:x", "fly").status_code == 400
            assert a.call("get", "/-/access/check?name=prod/db&subject=user:x", "other").status_code == 404
            assert a.call("get", "/-/access/check?name=bad%20name&subject=user:x", "reader").status_code == 400
        finally:
            context.__exit__(None, None, None)

    def test_a_server_with_no_rules_behaves_as_before_the_reader_of_the_first_round_sees_and_changes_what_its_permissions_allow(self, tmp_path):
        with rig(str(tmp_path), {"reader": ["secrets:read", "commands:execute"], "writer": ["secrets:read", "secrets:write", "commands:execute"]}) as parts:
            a = Api(*parts)
            assert a.call("put", "/a/b", "writer", {"value": "plain-value-123"}).status_code == 201
            assert a.call("get", "", "reader").json()["total"] == 1
            assert a.call("put", "/a/b", "reader", {"value": "nope-value-1234"}).status_code == 403
            assert a.call("delete", "/a/b", "writer").status_code == 200
            assert "plain-value-123" not in json.dumps([e.details for e in a.audit.entries])
