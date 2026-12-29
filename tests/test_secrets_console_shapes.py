"""The routes as the Console writes them: folders at ``/folders/<path>``, the root at ``/folders/-/root``, environments, resolved lists and rule labels."""

from __future__ import annotations

from .command_helpers import V1
from .secrets_helpers import rig

S = f"{V1}/secrets"
USERS = {
    "writer": ["secrets:read", "secrets:write", "commands:execute"],
    "admin": ["secrets:read", "secrets:write", "secrets:reveal", "secrets:admin", "users:read", "commands:execute"],
}


class Api:
    def __init__(self, cli, c, t, audit):
        self.cli, self.c, self.t, self.audit = cli, c, t, audit

    def call(self, method, url, who, body=None, base=S):
        return self.c.request(method.upper(), f"{base}{url}", headers={"Authorization": f"Bearer {self.t[who]}"}, **({} if body is None else {"json": body}))


def served(tmp_path):
    return rig(str(tmp_path), USERS, environment="dev")


class TestTheShapesTheConsoleReads:
    def test_folders_post_creates_get_put_delete_at_folders_path_rename_after_inherited_rules_with_their_origin_the_root_at_folders_root(self, tmp_path):
        with served(tmp_path) as parts:
            a = Api(*parts)
            rule = {"subject": {"kind": "group", "id": "ops"}, "actions": ["read"]}
            assert a.call("post", "/folders", "admin", {"path": "prod", "description": "Production"}).status_code == 201
            assert a.call("put", "/folders/prod/db", "admin", {"rules": [rule]}).status_code == 201
            one = a.call("get", "/folders/prod/db", "admin").json()
            assert (one["path"], one["rules"], one["inherit"], one["inherited"]) == ("prod/db", [rule], True, [])
            a.call("put", "/folders/prod", "admin", {"rules": [{"subject": {"kind": "user", "id": "ann"}, "actions": ["write"]}]})
            child = a.call("get", "/folders/prod/db", "admin").json()
            assert child["inherited"] == [{"subject": {"kind": "user", "id": "ann"}, "actions": ["write"], "origin": {"kind": "folder", "path": "prod"}}]

            root = a.call("get", "/folders/-/root", "admin")
            assert root.status_code == 200
            assert (root.json()["path"], root.json()["rules"], root.json()["inherit"]) == ("", [], True)
            put_root = a.call("put", "/folders/-/root", "admin", {"description": "Everything", "rules": [{"subject": {"kind": "group", "id": "all"}, "actions": ["use"]}]})
            assert put_root.status_code < 300
            assert a.call("get", "/folders/prod", "admin").json()["inherited"] == [{"subject": {"kind": "group", "id": "all"}, "actions": ["use"], "origin": {"kind": "folder", "path": ""}}]
            # The root takes part in the decision and is not a folder of the list
            assert "$root" not in [f["path"] for f in a.call("get", "/folders", "admin").json()]
            a.call("put", "/prod/db/key", "admin", {"value": "a-secret-value-1"})
            assert [r["origin"]["path"] for r in a.call("get", "/prod/db/key/-/access", "admin").json()["rules"]] == ["prod/db", "prod", ""]

            a.call("put", "/prod/db/key", "admin", {"value": "a-secret-value-1"})
            assert a.call("delete", "/folders/prod/db", "admin").status_code == 409
            renamed = a.call("post", "/folders/prod/-/rename", "admin", {"to": "live"}).json()
            assert (renamed["renamed"], renamed["from"], renamed["to"]) == (1, "prod", "live")
            assert a.call("get", "/live/db/key", "admin").status_code == 200
            assert a.call("post", "/folders/live/-/unknown", "admin", {}).status_code == 404

    def test_get_environments_answers_current_and_known_the_empty_previews_answer_400(self, tmp_path):
        with served(tmp_path) as parts:
            a = Api(*parts)
            assert a.call("get", "/environments", "writer").json() == {"current": "dev", "known": ["dev", "staging", "prod"]}
            assert a.call("post", "/import/preview", "writer", {}).status_code == 400
            assert a.call("post", "/restore/preview", "admin", {}).status_code == 400

    def test_restore_takes_the_text_of_the_file_as_content(self, tmp_path):
        with served(tmp_path) as parts:
            a = Api(*parts)
            a.call("put", "/db", "admin", {"value": "db-secret-value-1"})
            exported = a.call("post", "/export", "admin", {"passphrase": "correct horse battery staple"})
            assert exported.status_code == 200
            content = exported.text
            a.call("delete", "/db", "admin")
            preview = a.call("post", "/restore/preview", "admin", {"content": content, "passphrase": "correct horse battery staple"})
            assert preview.status_code == 200
            assert [(i["name"], i["action"]) for i in preview.json()["items"]] == [("db", "create")]
            done = a.call("post", "/restore", "admin", {"content": content, "passphrase": "correct horse battery staple", "names": ["db"]})
            assert done.json()["created"] == 1

    def test_restore_says_the_history_of_a_file_is_not_restored_in_the_preview_and_the_result(self, tmp_path):
        with served(tmp_path) as parts:
            a = Api(*parts)
            a.call("put", "/db", "admin", {"value": "db-secret-value-1"})
            a.call("put", "/db", "admin", {"value": "db-secret-value-2"})
            exported = a.call("post", "/export", "admin", {"passphrase": "correct horse battery staple", "history": True})
            content = exported.text
            a.call("delete", "/db", "admin")
            body = {"content": content, "passphrase": "correct horse battery staple", "names": ["db"]}
            assert a.call("post", "/restore/preview", "admin", body).json()["historyRestored"] is False
            done = a.call("post", "/restore", "admin", body).json()
            assert done["created"] == 1 and done["historyRestored"] is False
            assert a.call("get", "/db/-/versions", "admin").json()["total"] == 1

    def test_the_choice_lists_plugins_and_tokens_exist_with_their_permissions_and_a_token_list_never_holds_the_token(self, tmp_path):
        with served(tmp_path) as parts:
            a = Api(*parts)
            assert a.call("get", "/plugins", "admin", base=f"{V1}/choices").status_code == 200
            made = a.call("post", "", "admin", {"name": "ci"}, base=f"{V1}/tokens")
            assert made.status_code < 300, made.text
            t = a.call("get", "/tokens", "admin", base=f"{V1}/choices")
            assert t.status_code == 200
            assert "qcli_pat_" not in t.text
            assert [i["label"] for i in t.json()["items"]] == ["ci"]

    def test_resolved_true_lists_what_an_environment_resolves_its_own_value_environment_or_the_base_fallback_with_paging_and_access_rules(self, tmp_path):
        with served(tmp_path) as parts:
            a = Api(*parts)
            a.call("put", "/a", "admin", {"value": "a-base-value-1"})
            a.call("put", "/b", "admin", {"value": "b-base-value-1"})
            a.call("put", "/b?env=prod", "admin", {"value": "b-prod-value-1"})
            a.call("put", "/c?env=prod", "admin", {"value": "c-prod-value-1"})  # no base: not listed as a secret
            own = a.call("get", "/?env=prod", "admin").json()
            assert [i["name"] for i in own["items"]] == ["b"]
            everything = a.call("get", "/?env=prod&resolved=true", "admin").json()
            assert everything["total"] == 2
            first, second = everything["items"]
            assert first["name"] == "a" and first["fallback"] is True
            assert second["name"] == "b" and second["environment"] == "prod" and "fallback" not in second
            paged = a.call("get", "/?env=prod&resolved=true&size=1&page=2", "admin").json()
            assert paged["total"] == 2 and [i["name"] for i in paged["items"]] == ["b"]
            assert a.call("get", "/a?env=prod", "admin").status_code == 404
            fallback = a.call("get", "/a?env=prod&resolved=true", "admin").json()
            assert fallback["name"] == "a" and fallback["fallback"] is True
            own_one = a.call("get", "/b?env=prod&resolved=true", "admin").json()
            assert own_one["name"] == "b" and own_one["environment"] == "prod"

    def test_rule_subjects_carry_a_read_only_label_where_it_can_be_resolved_in_access_folders_and_the_check_never_stored(self, tmp_path):
        with served(tmp_path) as parts:
            a = Api(*parts)
            users = a.call("get", "/users", "root", base=V1).json()
            admin = next(u for u in (users if isinstance(users, list) else users["items"]) if u["name"] == "admin")
            a.call("put", "/db", "admin", {"value": "db-secret-value-1"})
            rules = [
                {"subject": {"kind": "user", "id": admin["id"], "label": "ignored"}, "actions": ["read"]},
                {"subject": {"kind": "group", "id": "admins"}, "actions": ["use"]},
                {"subject": {"kind": "user", "id": "ghost"}, "actions": ["use"]},
            ]
            put = a.call("put", "/db/-/rules", "admin", {"rules": rules})
            assert put.status_code == 200, put.text
            subjects = [r["subject"] for r in put.json()["access"]["rules"]]
            assert subjects[0] == {"kind": "user", "id": admin["id"], "label": "admin"}
            assert subjects[2] == {"kind": "user", "id": "ghost"}
            access = a.call("get", "/db/-/access", "admin").json()
            assert [r["subject"] for r in access["rules"]] == [{"kind": "user", "id": admin["id"], "label": "admin"}, {"kind": "group", "id": "admins", "label": "admins"}, {"kind": "user", "id": "ghost"}]
            a.call("put", "/folders/prod", "admin", {"rules": [rules[0]]})
            assert a.call("get", "/folders/prod", "admin").json()["rules"][0]["subject"]["label"] == "admin"
            check = a.call("get", f"/-/access/check?name=db&subject=user:{admin['id']}&action=read", "admin").json()
            assert check["subject"] == {"kind": "user", "id": admin["id"], "label": "admin"}
            assert "label" not in str(a.cli.builder.secrets.explain_access("db"))
