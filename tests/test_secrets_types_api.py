"""The second-round routes of the secrets API (spec 1b.9a): names with slashes and the ``/-/`` action prefix, typed secrets, versions, the list filters, the
answers of the errors, reveals that are audited and rate limited, and the first-round routes unchanged."""

from __future__ import annotations

import json
import re

from qodalis_cli_server_abstractions import CliSecretSetOptions

from .command_helpers import V1
from .secrets_helpers import rig

S = f"{V1}/secrets"
PW = "zx9-very-secret-password-zx9"
USERS = {
    "reader": ["secrets:read", "commands:execute"],
    "writer": ["secrets:read", "secrets:write", "commands:execute"],
    "revealer": ["secrets:read", "secrets:write", "secrets:reveal", "commands:execute"],
    "admin": ["secrets:read", "secrets:write", "secrets:reveal", "secrets:admin", "commands:execute"],
}


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


class Api:
    def __init__(self, cli, c, t, audit):
        self.cli, self.c, self.t, self.audit = cli, c, t, audit

    def call(self, method, url, who, body=None):
        return self.c.request(method.upper(), f"{S}{url}", headers=bearer(self.t[who]), **({} if body is None else {"json": body}))

    def managed(self, name, value):
        self.c.portal.call(lambda: self.cli.builder.secrets.set(name, value, CliSecretSetOptions(managed=True)))

    def shared(self, name, value):
        self.c.portal.call(lambda: self.cli.builder.secrets.set(name, value))


def with_rig(tmp_path, **options):
    return rig(str(tmp_path), USERS, **options)


class TestSecretsWithPaths:
    def test_put_creates_a_typed_secret_under_a_path_201_get_answers_metadata_with_its_fields_and_no_value(self, tmp_path):
        with with_rig(tmp_path) as parts:
            a = Api(*parts)
            put = a.call("put", "/prod/db/password", "writer", {"type": "login", "fields": {"username": "ann", "password": PW}, "description": "main db"})
            assert put.status_code == 201
            body = put.json()
            for key, value in {"name": "prod/db/password", "type": "login", "fields": ["username", "password"], "version": 1, "readable": True, "owner": None, "managed": False, "onExpiry": "warn", "status": "ok"}.items():
                assert body[key] == value, key
            assert PW not in json.dumps(body)
            one = a.call("get", "/prod/db/password", "reader").json()
            assert one["name"] == "prod/db/password" and one["type"] == "login" and one["usedBy"] == []
            assert PW not in json.dumps(one)
            assert a.call("put", "/prod/db/password", "writer", {"fields": {"password": f"{PW}2"}}).status_code == 200
            assert a.call("get", "/prod/nothing", "reader").json()["code"] == "not_found"
            assert a.call("put", "/bad%20name", "writer", {"value": "x"}).json()["code"] == "invalid_name"
            # ``-`` is the marker of an action, never a segment of a name: a PUT behind it is no route
            assert a.call("put", "/a/-/b", "writer", {"value": "x"}).status_code == 404

    def test_the_json_keys_of_an_answer_are_in_the_order_of_the_record(self, tmp_path):
        with with_rig(tmp_path) as parts:
            a = Api(*parts)
            created = a.call("put", "/k", "writer", {"value": PW, "description": "d"}).json()
            assert list(created.keys()) == [
                "onExpiry", "status", "name", "owner", "managed", "createdAt", "updatedAt", "type", "description", "version", "rotatedAt", "kid", "fields", "readable", "usedBy",
            ]
            assert list(a.call("get", "/k", "reader").json().keys())[-1] == "usedBy"

    def test_errors_invalid_with_the_fields_type_change_version_conflict_too_large_managed_unreadable(self, tmp_path):
        with with_rig(tmp_path) as parts:
            a = Api(*parts)
            assert a.call("put", "/l", "writer", {"type": "login", "fields": {"password": PW}}).status_code == 201
            bad = a.call("put", "/m", "writer", {"type": "login", "fields": {"token": "x", "password": 5}})
            assert bad.status_code == 400
            assert bad.json()["code"] == "invalid" and set(bad.json()["fields"]) == {"token", "password"}
            changed = a.call("put", "/l", "writer", {"type": "text", "value": "x"})
            assert changed.status_code == 409 and changed.json()["code"] == "type_change"
            conflict = a.call("put", "/l", "writer", {"fields": {"password": "abc-abc-abc"}, "expectedVersion": 5})
            assert conflict.status_code == 409 and conflict.json()["code"] == "version_conflict"
            big = a.call("put", "/big", "writer", {"value": "a" * 65537})
            assert big.status_code == 413 and big.json()["code"] == "too_large"
            a.managed("config:p:s:k", "managed-value-1")
            assert a.call("put", "/config:p:s:k", "writer", {"value": "x"}).json()["code"] == "managed"
            assert a.call("delete", "/config:p:s:k", "writer").json()["code"] == "managed"
            assert a.call("put", "/status", "writer", {"value": "x"}).status_code == 400

    def test_a_body_without_content_changes_only_the_metadata_and_makes_no_version(self, tmp_path):
        with with_rig(tmp_path) as parts:
            a = Api(*parts)
            assert a.call("put", "/k", "writer", {"value": PW, "description": "one"}).status_code == 201
            meta = a.call("put", "/k", "writer", {"description": ""})
            assert meta.status_code == 200 and meta.json()["version"] == 1
            assert (meta.json().get("description") or "") == ""
            assert a.call("post", "/k/reveal", "revealer", {"reason": "checking"}).json()["value"] == PW


def seeded(tmp_path):
    """The rig of the list tests, with its secrets."""
    cm = with_rig(tmp_path)
    parts = cm.__enter__()
    a = Api(*parts)
    for name, body in (
        ("prod/db", {"type": "login", "fields": {"password": PW}}), ("prod/api/key", {"value": "k-1234567890"}), ("prod/api/token", {"value": "t-1234567890"}),
        ("dev/db", {"type": "keyvalue", "fields": {"A": "1"}}), ("root-one", {"value": "r-1234567890"}), ("db:legacy", {"value": "l-1234567890"}),
    ):
        assert a.call("put", f"/{name}", "writer", body).status_code == 201
    a.managed("config:p:s:k", "managed-value-1")
    a.managed("connection:c:password", "managed-value-2")
    return cm, a


def names(res):
    return [i["name"] for i in res.json()["items"]]


class TestTheList:
    def test_the_item_has_the_second_round_shape_and_no_value(self, tmp_path):
        cm, a = seeded(tmp_path)
        try:
            body = a.call("get", "?q=prod/db", "reader").json()
            item = body["items"][0]
            for key, value in {"name": "prod/db", "type": "login", "fields": ["password"], "owner": None, "managed": False, "version": 1, "readable": True, "onExpiry": "warn", "status": "ok", "usedBy": {"settings": 0, "connections": 0}}.items():
                assert item[key] == value, key
            assert isinstance(item["createdAt"], str) and isinstance(item["rotatedAt"], str)
            assert PW not in json.dumps(body)
            assert "value" not in item
        finally:
            cm.__exit__(None, None, None)

    def test_folder_takes_the_folder_and_everything_below_direct_only_its_own_the_root_is_folder_with_direct(self, tmp_path):
        cm, a = seeded(tmp_path)
        try:
            get = lambda q: a.call("get", f"?{q}&managed=false", "reader")  # noqa: E731
            assert names(get("folder=prod")) == ["prod/api/key", "prod/api/token", "prod/db"]
            assert names(get("folder=prod&direct=true")) == ["prod/db"]
            assert names(get("folder=prod/api")) == ["prod/api/key", "prod/api/token"]
            assert names(get("folder=&direct=true")) == ["db:legacy", "root-one"]
            assert get("folder=").json()["total"] == 6
            assert names(get("folder=nothing")) == []
            # a name that merely starts with the text is not in the folder
            assert names(get("folder=pro")) == []
        finally:
            cm.__exit__(None, None, None)

    def test_type_managed_owner_q_sort_and_dir(self, tmp_path):
        cm, a = seeded(tmp_path)
        try:
            get = lambda q: a.call("get", f"?{q}", "reader")  # noqa: E731
            assert names(get("type=login&managed=false")) == ["prod/db"]
            assert names(get("type=keyvalue")) == ["dev/db"]
            assert names(get("managed=true")) == ["config:p:s:k", "connection:c:password"]
            assert get("managed=false").json()["total"] == 6
            assert names(get("folder=%24settings&managed=true")) == ["config:p:s:k"]
            assert names(get("folder=%24connections&managed=true")) == ["connection:c:password"]
            assert names(get("managed=false&sort=name&dir=desc"))[:2] == ["root-one", "prod/db"]
            assert len(names(get("managed=false&sort=updatedAt&dir=asc&size=2"))) == 2
            assert get("sort=bogus").status_code == 400
            assert get("dir=sideways").status_code == 400
            assert get("type=bogus").status_code == 400
        finally:
            cm.__exit__(None, None, None)

    def test_readable_false_lists_only_the_unreadable_ones_never_used_true_those_with_no_use(self, tmp_path):
        cm, a = seeded(tmp_path)
        try:
            assert a.call("get", "?readable=false", "reader").json()["total"] == 0
            assert a.call("get", "?neverUsed=true&managed=false", "reader").json()["total"] == 6
        finally:
            cm.__exit__(None, None, None)

    def test_folders_the_user_folders_with_the_count_below_them_and_the_two_built_in_ones(self, tmp_path):
        cm, a = seeded(tmp_path)
        try:
            res = a.call("get", "/folders", "reader")
            assert res.status_code == 200
            assert res.json() == [
                {"path": "dev", "count": 1}, {"path": "prod", "count": 3}, {"path": "prod/api", "count": 2},
                {"path": "$settings", "count": 1, "builtin": "settings"}, {"path": "$connections", "count": 1, "builtin": "connections"},
            ]
        finally:
            cm.__exit__(None, None, None)


def with_history(tmp_path, **options):
    cm = with_rig(tmp_path, **options)
    a = Api(*cm.__enter__())
    assert a.call("put", "/prod/db", "writer", {"type": "login", "fields": {"username": "ann", "password": "old-old-old-1"}, "comment": "created"}).status_code == 201
    assert a.call("put", "/prod/db", "writer", {"fields": {"password": "new-new-new-2"}, "comment": "changed the password"}).status_code == 200
    return cm, a


class TestVersions:
    def test_get_versions_pages_the_history_newest_first_with_the_fields_and_what_changed_never_a_value(self, tmp_path):
        cm, a = with_history(tmp_path)
        try:
            res = a.call("get", "/prod/db/-/versions", "reader")
            assert res.status_code == 200
            body = res.json()
            assert body["total"] == 2
            first, second = body["items"]
            assert (first["version"], first["current"], first["comment"], first["fields"], first["changedFields"], first["readable"]) == (2, True, "changed the password", ["username", "password"], ["password"], True)
            assert (second["version"], second["current"], second["comment"], second["changedFields"]) == (1, False, "created", ["username", "password"])
            assert first["createdBy"]
            assert not re.search(r"old-old|new-new", json.dumps(body))
            assert [i["version"] for i in a.call("get", "/prod/db/-/versions?page=2&size=1", "reader").json()["items"]] == [1]
            assert a.call("get", "/missing/-/versions", "reader").status_code == 404
        finally:
            cm.__exit__(None, None, None)

    def test_reveal_of_a_field_and_of_a_version_need_secrets_reveal_answer_no_store_and_are_audited_without_the_value(self, tmp_path):
        cm, a = with_history(tmp_path)
        try:
            assert a.call("post", "/prod/db/-/reveal", "reader", {}).status_code == 403
            field = a.call("post", "/prod/db/-/reveal", "revealer", {"field": "username"})
            assert field.status_code == 200 and field.json() == {"value": "ann"}
            assert field.headers["cache-control"] == "no-store"
            assert a.call("post", "/prod/db/-/reveal", "revealer", {}).json() == {"value": "new-new-new-2"}
            assert a.call("post", "/prod/db/-/reveal", "revealer", {"field": "nope"}).status_code == 404
            assert a.call("post", "/prod/db/-/versions/1/reveal", "revealer", {}).json() == {"value": "old-old-old-1"}
            assert a.call("post", "/prod/db/-/versions/1/reveal", "revealer", {"field": "username"}).json() == {"value": "ann"}
            assert a.call("post", "/prod/db/-/versions/9/reveal", "revealer", {}).status_code == 404
            entries = [f"{e.event} {e.details}" for e in a.audit.entries]
            assert any(re.match(r"^secrets\.reveal prod/db", e) for e in entries)
            assert any(re.match(r"^secrets\.reveal prod/db.*v1", e) for e in entries)
            assert not re.search(r'old-old|new-new|ann"', json.dumps([vars(e) for e in a.audit.entries], default=str))
            # the first-round form still works for a one-segment name and still wants a reason
            a.call("put", "/k", "writer", {"value": PW})
            assert a.call("post", "/k/reveal", "revealer", {}).status_code == 400
            assert a.call("post", "/k/reveal", "revealer", {"reason": "checking"}).json() == {"value": PW}
        finally:
            cm.__exit__(None, None, None)

    def test_a_reveal_is_refused_the_value_withheld_when_it_cannot_be_audited(self, tmp_path):
        cm, a = with_history(tmp_path)
        try:
            a.audit.failing = True
            res = a.call("post", "/prod/db/-/reveal", "revealer", {})
            assert res.status_code == 500
            assert "new-new" not in json.dumps(res.json())
        finally:
            cm.__exit__(None, None, None)

    def test_restore_makes_a_new_version_with_the_old_value_and_a_comment_it_needs_secrets_write_and_is_audited(self, tmp_path):
        cm, a = with_history(tmp_path)
        try:
            assert a.call("post", "/prod/db/-/versions/1/restore", "reader", {}).status_code == 403
            res = a.call("post", "/prod/db/-/versions/1/restore", "writer", {})
            assert res.status_code == 200
            assert res.json()["name"] == "prod/db" and res.json()["version"] == 3
            assert "old-old" not in json.dumps(res.json())
            assert a.call("post", "/prod/db/-/reveal", "revealer", {"field": "password"}).json()["value"] == "old-old-old-1"
            top = a.call("get", "/prod/db/-/versions", "reader").json()["items"][0]
            assert (top["version"], top["comment"]) == (3, "restored from v1")
            assert any(re.match(r"^secrets\.restore prod/db", f"{e.event} {e.details}") for e in a.audit.entries)
            assert a.call("post", "/prod/db/-/versions/42/restore", "writer", {}).status_code == 404
        finally:
            cm.__exit__(None, None, None)

    def test_delete_a_version_needs_secrets_admin_and_refuses_the_current_one(self, tmp_path):
        cm, a = with_history(tmp_path)
        try:
            assert a.call("delete", "/prod/db/-/versions/1", "revealer").status_code == 403
            assert a.call("delete", "/prod/db/-/versions/2", "admin").status_code == 400
            assert a.call("delete", "/prod/db/-/versions/1", "admin").json() == {"deleted": True}
            assert a.call("get", "/prod/db/-/versions", "reader").json()["total"] == 1
            assert a.call("delete", "/prod/db/-/versions/1", "admin").status_code == 404
        finally:
            cm.__exit__(None, None, None)

    def test_reveals_are_rate_limited_per_person_429_with_retry_after_seconds_the_limit_counts_the_version_reveals_too(self, tmp_path):
        with with_rig(tmp_path, secrets={"reveal_rate_limit": {"max": 3, "window_ms": 60_000}}) as parts:
            a = Api(*parts)
            assert a.call("put", "/k", "writer", {"value": PW}).status_code == 201
            assert a.call("put", "/k", "writer", {"value": f"{PW}2"}).status_code == 200
            assert a.call("post", "/k/-/reveal", "revealer", {}).status_code == 200
            assert a.call("post", "/k/-/versions/1/reveal", "revealer", {}).status_code == 200
            assert a.call("post", "/k/reveal", "revealer", {"reason": "checking"}).status_code == 200
            limited = a.call("post", "/k/-/reveal", "revealer", {})
            assert limited.status_code == 429
            assert limited.json()["code"] == "rate_limited" and isinstance(limited.json()["retryAfterSeconds"], int)
            assert limited.json()["retryAfterSeconds"] > 0
            assert limited.headers["retry-after"] == str(limited.json()["retryAfterSeconds"])
            assert PW not in json.dumps(limited.json())


class TestNoValueLeaves:
    def test_not_in_an_error_an_audit_entry_or_a_list_after_typed_writes_and_refused_ones(self, tmp_path):
        with with_rig(tmp_path) as parts:
            a = Api(*parts)
            assert a.call("put", "/k", "writer", {"type": "login", "fields": {"username": "u-visible", "password": PW}}).status_code == 201
            refused = [
                a.call("put", "/k", "writer", {"type": "text", "value": PW}),
                a.call("put", "/k", "writer", {"fields": {"token": PW}}),
                a.call("put", "/other", "writer", {"type": "login", "fields": {"password": 5, "extra": PW}}),
                a.call("put", "/k", "writer", {"value": PW, "expectedVersion": 9}),
                a.call("post", "/k/-/versions/7/restore", "writer", {}),
            ]
            assert [r.status_code for r in refused] == [409, 400, 400, 409, 404]
            everything = "".join(r.text for r in refused) + a.call("get", "", "reader").text + a.call("get", "/k/-/versions", "reader").text
            everything += json.dumps([vars(e) for e in a.audit.entries], default=str)
            assert PW not in everything
