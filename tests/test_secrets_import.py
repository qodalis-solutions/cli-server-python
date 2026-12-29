"""Import (spec 1b.7): .env and JSON files, a preview that never holds a value, the chosen rows written together, the rules of the vault respected.  Port of the
Node secrets-import tests (the grammar is in test_secrets_transfer_pure.py; the ``secrets import`` command is tested with the commands)."""

from __future__ import annotations

from contextlib import contextmanager

from .command_helpers import V1
from .secrets_helpers import rig

S = f"{V1}/secrets"
USERS = {
    "reader": ["secrets:read", "commands:execute"],
    "writer": ["secrets:read", "secrets:write", "commands:execute"],
    "admin": ["secrets:read", "secrets:write", "secrets:reveal", "secrets:admin", "commands:execute"],
}
ENV = 'DB_HOST=db.example.com\nDB_PASSWORD="s3cr3t-pass word"\nexport API_KEY=key-1234567890\nBROKEN LINE\n'


class Api:
    def __init__(self, cli, c, t, audit):
        self.cli, self.c, self.t, self.audit = cli, c, t, audit

    def call(self, method, url, who, body=None):
        return self.c.request(method.upper(), f"{S}{url}", headers={"Authorization": f"Bearer {self.t[who]}"}, **({} if body is None else {"json": body}))

    @property
    def vault(self):
        return self.cli.builder.secrets


@contextmanager
def served(tmp_path):
    with rig(str(tmp_path), USERS) as parts:
        yield Api(*parts)


class TestImportThroughTheApi:
    def test_the_preview_has_one_row_per_entry_with_its_action_and_no_value_invalid_lines_are_rows_too(self, tmp_path):
        with served(tmp_path) as a:
            assert a.call("put", "/prod/db-host", "admin", {"value": "old.example.com"}).status_code == 201
            assert a.call("put", "/prod/api-key", "admin", {"value": "key-1234567890"}).status_code == 201
            res = a.call("post", "/import/preview", "writer", {"format": "env", "content": ENV, "folder": "prod"})
            assert res.status_code == 200
            body = res.json()
            assert body["items"] == [
                {"name": "prod/db-host", "originalName": "DB_HOST", "action": "update", "type": "text", "fields": []},
                {"name": "prod/db-password", "originalName": "DB_PASSWORD", "action": "create", "type": "text", "fields": []},
                {"name": "prod/api-key", "originalName": "API_KEY", "action": "same", "type": "text", "fields": []},
                {"name": "(line 4)", "action": "invalid", "reason": "not KEY=value", "type": "text", "fields": []},
            ]
            assert [list(r) for r in body["items"]][3] == ["name", "action", "reason", "type", "fields"]
            assert list(body) == ["items", "counts"]
            assert body["counts"] == {"create": 1, "update": 1, "same": 1, "invalid": 1}
            for v in ["db.example.com", "s3cr3t-pass word", "key-1234567890", "old.example.com", "BROKEN"]:
                assert v not in res.text
            assert res.headers["cache-control"] == "no-store"
            assert a.vault.get_sync("prod/db-host") == "old.example.com"
            assert a.vault.describe_sync("prod/db-password") is None

    def test_keep_names_env_a_json_file_a_name_that_is_not_valid_two_keys_with_one_name(self, tmp_path):
        with served(tmp_path) as a:
            kept = a.call("post", "/import/preview", "writer", {"format": "env", "content": "DB_PASSWORD=aaaaaaaaaa1", "keepNames": True}).json()
            assert kept["items"][0]["name"] == "DB_PASSWORD" and kept["items"][0]["action"] == "create"
            js = a.call("post", "/import/preview", "writer", {"format": "json", "content": '{"A_B":"x1","a-b":"x2","bad name":"x3","N":5}'}).json()
            assert [(r["name"], r["action"], r.get("reason")) for r in js["items"]] == [
                ("a-b", "create", None),
                ("a-b", "invalid", "the same name as another row"),
                ("bad name", "invalid", "not a valid secret name"),
                ("n", "create", None),
            ]
            assert a.call("post", "/import/preview", "writer", {"format": "env", "content": "A=1", "env": "Nope"}).status_code == 400
            unknown = a.call("post", "/import/preview", "writer", {"format": "env", "content": "A=1", "env": "nope"}).json()
            assert unknown["items"][0]["action"] == "invalid" and "unknown environment" in unknown["items"][0]["reason"]
            no_base = a.call("post", "/import/preview", "writer", {"format": "env", "content": "A=1", "env": "prod"}).json()
            assert (no_base["items"][0]["name"], no_base["items"][0]["action"]) == ("a", "invalid")
            assert "no secret a" in no_base["items"][0]["reason"]
            assert a.call("post", "/import/preview", "writer", {"format": "yaml", "content": "A=1"}).status_code == 400
            assert a.call("post", "/import/preview", "writer", {"format": "env"}).status_code == 400
            assert a.call("post", "/import/preview", "reader", {"format": "env", "content": "A=1"}).status_code == 403

    def test_the_body_is_checked_field_by_field(self, tmp_path):
        with served(tmp_path) as a:
            res = a.call("post", "/import/preview", "writer", {"format": "ini", "content": 5, "folder": 1, "env": 2, "type": "x", "name": 3})
            assert res.status_code == 400
            assert res.json()["fields"] == {
                "format": "must be env or json", "content": "must be the text of the file", "folder": "must be a path", "env": "must be an environment name",
                "type": "must be text or keyvalue", "name": "must be text",
            }
            assert a.call("post", "/import/preview", "writer", {"format": "env", "content": "A=1", "comment": "c" * 201}).json()["fields"] == {"comment": "at most 200 characters"}
            assert a.call("post", "/import/preview", "writer", {"format": "env", "content": "A=1", "names": "a"}).json()["fields"] == {"names": "must be a list of names"}
            assert a.call("post", "/import/preview", "writer", {}).status_code == 400

    def test_type_keyvalue_makes_the_whole_file_one_secret_named_by_name_inside_the_folder(self, tmp_path):
        with served(tmp_path) as a:
            body = {"format": "env", "content": "HOST=h.example.com\nPASS=pw-123456789", "type": "keyvalue", "name": "app-config", "folder": "prod"}
            preview = a.call("post", "/import/preview", "writer", body).json()
            assert preview["items"] == [{"name": "prod/app-config", "action": "create", "type": "keyvalue", "fields": ["HOST", "PASS"]}]
            nameless = {k: v for k, v in body.items() if k != "name"}
            assert a.call("post", "/import/preview", "writer", nameless).json()["items"][0]["action"] == "invalid"
            done = a.call("post", "/import", "writer", {**body, "names": ["prod/app-config"]})
            created = done.json()
            assert (created["created"], created["updated"], created["same"]) == (1, 0, 0)
            assert a.vault.get_sync("prod/app-config", "PASS") == "pw-123456789"

    def test_import_writes_the_chosen_rows_only_with_the_comment_update_makes_a_new_version_same_writes_nothing_the_answer_and_the_audit_hold_no_value(self, tmp_path):
        with served(tmp_path) as a:
            assert a.call("put", "/prod/db-host", "admin", {"value": "old.example.com"}).status_code == 201
            assert a.call("put", "/prod/api-key", "admin", {"value": "key-1234567890"}).status_code == 201
            res = a.call("post", "/import", "writer", {"format": "env", "content": ENV, "folder": "prod", "names": ["prod/db-host", "prod/db-password", "prod/api-key"], "comment": "from the old server"})
            assert res.status_code == 200
            body = res.json()
            assert (body["created"], body["updated"], body["same"], body["total"]) == (1, 1, 1, 3)
            assert list(body) == ["created", "updated", "same", "total", "items"]
            assert body["items"] == [
                {"name": "prod/db-host", "originalName": "DB_HOST", "action": "update"},
                {"name": "prod/db-password", "originalName": "DB_PASSWORD", "action": "create"},
                {"name": "prod/api-key", "originalName": "API_KEY", "action": "same"},
            ]
            s = a.vault
            assert s.get_sync("prod/db-host") == "db.example.com"
            assert s.get_sync("prod/db-password") == "s3cr3t-pass word"
            assert s.describe_sync("prod/api-key").version == 1
            assert s.describe_sync("prod/db-host").version == 2
            newest = a.call("get", "/prod/db-host/-/versions", "writer").json()["items"][0]
            assert newest["version"] == 2 and newest["comment"] == "from the old server"
            assert "s3cr3t" not in res.text
            entry = next(e for e in a.audit.entries if e.event == "secrets.import")
            assert entry.actor == "writer" and entry.details == "1 created, 1 updated, 1 unchanged, folder prod"
            dump = repr(a.audit.entries)
            assert "s3cr3t" not in dump and "db.example.com" not in dump
            # names left out: every create and update row
            everything = a.call("post", "/import", "writer", {"format": "json", "content": '{"ONE":"one-value-1","TWO":"two-value-2"}', "folder": "more"})
            assert everything.json()["created"] == 2
            # a chosen row that is invalid, or unknown, stops everything
            bad = a.call("post", "/import", "writer", {"format": "env", "content": "OK=ok-value-123\nBAD LINE", "names": ["ok", "(line 2)"]})
            assert bad.status_code == 400
            assert a.call("post", "/import", "writer", {"format": "env", "content": "OK=ok-value-123", "names": ["nope"]}).status_code == 400
            assert s.describe_sync("ok") is None

    def test_with_env_the_values_go_to_that_environment_of_existing_secrets(self, tmp_path):
        with served(tmp_path) as a:
            assert a.call("put", "/db", "admin", {"value": "base-value-123"}).status_code == 201
            res = a.call("post", "/import", "writer", {"format": "env", "content": "DB=prod-value-123", "env": "prod", "names": ["db"]})
            assert res.json()["created"] == 1
            assert a.vault.get_sync("db@prod", None, True) == "prod-value-123"
            assert a.vault.get_sync("db") == "base-value-123"
            assert next(e for e in a.audit.entries if e.event == "secrets.import").details.endswith(", environment prod")

    def test_the_rules_apply_where_the_caller_may_not_write_or_may_not_even_read_the_row_is_invalid_and_nothing_is_written(self, tmp_path):
        import re

        with served(tmp_path) as a:
            assert a.call("put", "/prod/db", "admin", {"value": "prod-db-value-1"}).status_code == 201
            assert a.call("put", "/-/folders/prod", "admin", {"rules": [{"subject": {"kind": "user", "id": "admin"}, "actions": ["admin"]}]}).status_code == 200
            preview = a.call("post", "/import/preview", "writer", {"format": "env", "content": "DB=new-value-12345\nOTHER=x-value-123456", "folder": "prod"})
            assert [(r["name"], r["action"]) for r in preview.json()["items"]] == [("prod/db", "invalid"), ("prod/other", "invalid")]
            assert not re.search(r"exists|already", preview.text)
            res = a.call("post", "/import", "writer", {"format": "env", "content": "DB=new-value-12345", "folder": "prod", "names": ["prod/db"]})
            assert res.status_code == 400
            assert a.vault.get_sync("prod/db") == "prod-db-value-1"
            assert a.call("post", "/import", "admin", {"format": "env", "content": "DB=new-value-12345", "folder": "prod", "names": ["prod/db"]}).json()["updated"] == 1

    def test_content_that_is_too_large_is_refused(self, tmp_path):
        with served(tmp_path) as a:
            # over the route's own limit (1,000,000 characters) but inside what the body may hold: the route says which field
            res = a.call("post", "/import/preview", "writer", {"format": "env", "content": "A=" + "x" * 1_500_000})
            assert res.status_code == 400
            assert res.json()["fields"] == {"content": "is too large"}
            # a body of 5 MB is refused before it is read in full, as Node's body parser does
            res = a.call("post", "/import/preview", "writer", {"format": "env", "content": "A=" + "x" * (5 * 1024 * 1024)})
            assert res.status_code == 413
            assert res.json() == {"error": "request body too large"}

    def test_a_row_that_fails_is_invalid_with_the_reason_of_the_vault_and_the_import_needs_write(self, tmp_path):
        with served(tmp_path) as a:
            assert a.call("put", "/typed", "admin", {"type": "login", "fields": {"password": "pw-12345678"}}).status_code == 201
            row = a.call("post", "/import/preview", "writer", {"format": "env", "content": "TYPED=text-value-1"}).json()["items"][0]
            assert row["name"] == "typed" and row["action"] == "invalid" and row["type"] == "text" and isinstance(row["reason"], str)
            assert a.call("post", "/import", "reader", {"format": "env", "content": "A=1"}).status_code == 403

