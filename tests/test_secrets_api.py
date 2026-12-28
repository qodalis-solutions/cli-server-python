"""The secrets API (``/api/v1/qcli/secrets``): permissions, status codes, values never in a body, reveal with a reason, audit, redaction."""

from __future__ import annotations

import json
import logging
import os
import stat

import pytest

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.secrets import CliSecretCodeKeys  # noqa: F401 (the option's key type)
from qodalis_cli_server_abstractions import CliSecretSetOptions

from .command_helpers import V1
from .secrets_helpers import rig

S = f"{V1}/secrets"
SECRET = "correct-horse-battery-staple"
USERS = {
    "writer": ["secrets:read", "secrets:write", "commands:execute"],
    "revealer": ["secrets:read", "secrets:write", "secrets:reveal", "commands:execute"],
    "nobody": ["commands:execute", "admin:access"],
}


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_refuses_callers_without_secrets_read_and_answers_503_nowhere_once_the_vault_started(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        assert c.get(S, headers=bearer(t["nobody"])).status_code == 403
        assert c.get(S).status_code == 401
        assert c.get(S, headers=bearer(t["writer"])).status_code == 200


def test_put_creates_201_and_replaces_200_get_lists_without_a_value_key_anywhere_get_name_shows_metadata_and_used_by(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        put = c.put(f"{S}/db:password", headers=bearer(t["writer"]), json={"value": SECRET, "description": "the db"})
        assert put.status_code == 201
        body = put.json()
        assert (body["name"], body["owner"], body["managed"], body["version"], body["readable"], body["description"]) == ("db:password", None, False, 1, True, "the db")
        assert SECRET not in json.dumps(body)
        assert c.put(f"{S}/db:password", headers=bearer(t["writer"]), json={"value": f"{SECRET}2"}).status_code == 200
        listed = c.get(S, headers=bearer(t["writer"])).json()
        assert listed["total"] == 1
        item = listed["items"][0]
        assert item["name"] == "db:password" and item["version"] == 2 and item["usedBy"] == {"settings": 0, "connections": 0}
        assert SECRET not in json.dumps(listed)
        assert "value" not in item
        one = c.get(f"{S}/db:password", headers=bearer(t["writer"])).json()
        assert one["name"] == "db:password" and one["usedBy"] == []
        assert SECRET not in json.dumps(one)
        assert c.get(f"{S}/missing", headers=bearer(t["writer"])).json()["code"] == "not_found"
        assert c.get(f"{S}/bad%20name", headers=bearer(t["writer"])).status_code == 400


def test_list_paged_q_owner_and_managed_filters_a_bad_page_is_400_reading_needs_only_secrets_read(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        for n in ("a:one", "a:two", "b:three"):
            assert c.put(f"{S}/{n}", headers=bearer(t["writer"]), json={"value": "v"}).status_code == 201
        assert c.put(f"{S}/a:one", headers=bearer(t["writer"]), json={"owner": "plug"}).status_code == 200

        def get(q: str):
            return c.get(f"{S}?{q}", headers=bearer(t["writer"]))

        page = get("size=2&page=2").json()
        assert page["total"] == 3 and [i["name"] for i in page["items"]] == ["b:three"]
        assert [i["name"] for i in get("q=TWO").json()["items"]] == ["a:two"]
        assert [i["name"] for i in get("owner=plug").json()["items"]] == ["a:one"]
        assert get("owner=none").json()["total"] == 2
        assert get("managed=true").json()["total"] == 0
        assert get("size=101").status_code == 400


def test_put_a_body_without_a_value_changes_only_the_metadata_without_a_value_on_a_new_name_or_a_wrong_type_is_400_reserved_names_are_refused(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        def put(name, body, token="writer"):
            return c.put(f"{S}/{name}", headers=bearer(t[token]), json=body)

        assert put("k", {"value": SECRET}).status_code == 201
        before = c.get(f"{S}/k", headers=bearer(t["writer"])).json()
        meta = put("k", {"description": "now described"})
        assert meta.status_code == 200
        assert (meta.json()["description"], meta.json()["version"], meta.json()["rotatedAt"]) == ("now described", 1, before["rotatedAt"])  # a change of the metadata makes no version (second round)
        assert put("new", {"description": "x"}).status_code == 400
        assert put("k", {"value": 5}).status_code == 400
        assert put("config:x:y:z", {"value": "v"}).json()["code"] == "invalid"
        assert put("connection:c", {"value": "v"}).status_code == 400
        assert put("k", {"value": "v"}, "nobody").status_code == 403
        # the value still opens
        reveal = c.post(f"{S}/k/reveal", headers=bearer(t["revealer"]), json={"reason": "checking"})
        assert reveal.status_code == 200
        assert reveal.json()["value"] == SECRET


def test_delete_404_409_managed_409_in_use_unless_force_true_needs_secrets_write(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        assert c.put(f"{S}/gone", headers=bearer(t["writer"]), json={"value": "v"}).status_code == 201
        c.portal.call(lambda: cli.builder.secrets.set("config:p:s:k", "managed-value", CliSecretSetOptions(managed=True)))

        def delete(name, query="", token="writer"):
            return c.delete(f"{S}/{name}{query}", headers=bearer(t[token]))

        assert delete("missing").status_code == 404
        assert delete("config:p:s:k").json()["code"] == "managed"
        assert delete("config:p:s:k").status_code == 409
        assert c.put(f"{S}/config:p:s:k", headers=bearer(t["writer"]), json={"value": "x"}).status_code == 409
        assert delete("gone", "", "nobody").status_code == 403
        assert delete("gone").status_code == 200
        assert cli.builder.secrets.get_sync("gone") is None
        # in use: the lookup comes from the settings and connections
        assert c.put(f"{S}/used", headers=bearer(t["writer"]), json={"value": "v"}).status_code == 201
        assert cli.builder.plugin_services.get("secrets") is cli.builder.secrets
        cli.builder.secrets.add_usage_provider(lambda name: [{"kind": "setting", "provider": "p", "section": "s", "key": "k"}] if name == "used" else [])
        blocked = delete("used")
        assert blocked.status_code == 409 and blocked.json()["code"] == "in_use" and len(blocked.json()["usedBy"]) == 1
        assert delete("used", "?force=true").status_code == 200


def test_reveal_needs_secrets_reveal_and_a_reason_of_3_to_200_characters_answers_no_store_and_is_audited_with_the_reason(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        assert c.put(f"{S}/token", headers=bearer(t["writer"]), json={"value": SECRET}).status_code == 201

        def reveal(body, token="revealer", name="token"):
            return c.post(f"{S}/{name}/reveal", headers=bearer(t[token]), json=body)

        assert reveal({"reason": "support case 1"}, "writer").status_code == 403
        assert reveal({}).status_code == 400
        assert reveal({"reason": "ab"}).status_code == 400
        assert reveal({"reason": "x" * 201}).status_code == 400
        assert reveal({"reason": "support case 1"}, "revealer", "nope").status_code == 404
        ok = reveal({"reason": "support case 1"})
        assert ok.status_code == 200
        assert ok.json() == {"value": SECRET}
        assert ok.headers["cache-control"] == "no-store"
        entry = next(e for e in audit.entries if e.event == "secrets.reveal")
        assert (entry.actor, entry.details) == ("revealer", "token: support case 1")


def test_a_reveal_whose_audit_write_fails_answers_500_without_the_value(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        assert c.put(f"{S}/token", headers=bearer(t["writer"]), json={"value": SECRET}).status_code == 201
        audit.failing = True
        res = c.post(f"{S}/token/reveal", headers=bearer(t["revealer"]), json={"reason": "support case 2"})
        assert res.status_code == 500
        assert res.json()["code"] == "audit_failed"
        assert SECRET not in json.dumps(res.json())


def test_every_change_and_the_reveal_produce_an_audit_entry_with_the_name_and_the_actor_and_never_the_value(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        c.put(f"{S}/a", headers=bearer(t["writer"]), json={"value": SECRET})
        c.put(f"{S}/a", headers=bearer(t["writer"]), json={"value": f"{SECRET}!"})
        c.put(f"{S}/a", headers=bearer(t["writer"]), json={"description": "d"})
        c.post(f"{S}/a/reveal", headers=bearer(t["revealer"]), json={"reason": "because"})
        c.delete(f"{S}/a", headers=bearer(t["writer"]))
        ours = [e for e in audit.entries if str(e.event).startswith("secrets.")]
        assert [e.event for e in ours] == ["secrets.create", "secrets.set", "secrets.update", "secrets.reveal", "secrets.delete"]
        for e in ours:
            assert "a" in str(e.details)
            assert e.actor
            assert SECRET not in json.dumps(vars(e), default=str)
        assert [e.actor for e in ours[:3]] == ["writer", "writer", "writer"]


def test_a_log_line_with_a_stored_value_in_it_comes_out_with_the_mask(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        assert c.put(f"{S}/tok", headers=bearer(t["writer"]), json={"value": SECRET}).status_code == 201
        assert c.put(f"{S}/short", headers=bearer(t["writer"]), json={"value": "abc"}).status_code == 201
        lines: list[str] = []

        class Keep(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                lines.append(self.format(record))

        log = logging.getLogger("qcli.test.secrets-redaction")
        handler = Keep()
        log.addHandler(handler)
        log.setLevel(logging.DEBUG)
        try:
            log.warning("connecting with %s and abc", SECRET)
            log.warning("failed", exc_info=ValueError(f"failed for {SECRET}"))
        finally:
            log.removeHandler(handler)
        assert lines[0] == "connecting with •••• and abc"
        assert SECRET not in lines[1] and "failed for ••••" in lines[1]


def test_get_status_no_key_before_the_first_write_generated_and_writable_after_it(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        before = c.get(f"{S}/status", headers=bearer(t["writer"])).json()
        for key, value in {"backend": "file", "keySource": "none", "writable": True, "unreadable": 0, "needsRekey": 0, "plainTextSettings": [], "previousKids": []}.items():
            assert before[key] == value, key
        assert not os.path.exists(tmp_path / "secrets.key")
        assert not os.path.exists(tmp_path / "secrets.json")
        assert c.put(f"{S}/x", headers=bearer(t["writer"]), json={"value": "v"}).status_code == 201
        after = c.get(f"{S}/status", headers=bearer(t["writer"])).json()
        assert (after["backend"], after["keySource"], after["writable"]) == ("file", "generated", True)
        assert len(after["kid"]) == 16
        assert stat.S_IMODE(os.stat(tmp_path / "secrets.key").st_mode) == 0o600
        assert stat.S_IMODE(os.stat(tmp_path / "secrets.json").st_mode) == 0o600


def test_qcli_secrets_key_gives_key_source_env_and_no_key_file_a_malformed_one_stops_create_cli_server(tmp_path, monkeypatch):
    import base64

    monkeypatch.setenv("QCLI_SECRETS_KEY", base64.b64encode(bytes([5]) * 32).decode())
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        assert c.put(f"{S}/x", headers=bearer(t["writer"]), json={"value": "v"}).status_code == 201
        assert c.get(f"{S}/status", headers=bearer(t["writer"])).json()["keySource"] == "env"
        assert not os.path.exists(tmp_path / "secrets.key")
    monkeypatch.setenv("QCLI_SECRETS_KEY", "not a key")
    with pytest.raises(ValueError, match="QCLI_SECRETS_KEY"):
        create_cli_server(CliServerOptions(data_dir=str(tmp_path)))


def test_admin_routes_migrate_and_rekey_need_secrets_admin_root_has_it_and_answer_their_counts_audited(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        assert c.post(f"{S}/migrate", headers=bearer(t["revealer"])).status_code == 403
        assert c.post(f"{S}/rekey", headers=bearer(t["revealer"])).status_code == 403
        migrate = c.post(f"{S}/migrate", headers=bearer(t["root"]))
        assert migrate.status_code == 200 and migrate.json() == {"moved": 0, "failed": 0}
        assert c.put(f"{S}/x", headers=bearer(t["root"]), json={"value": "v"}).status_code == 201
        rekey = c.post(f"{S}/rekey", headers=bearer(t["root"]))
        assert rekey.status_code == 200 and rekey.json() == {"rewrapped": 0, "unreadable": 0}
        events = [e.event for e in audit.entries]
        assert "secrets.migrate" in events and "secrets.rekey" in events


def test_a_wrong_master_key_lists_the_secrets_as_unreadable_rejects_reveal_with_the_kid_and_the_server_runs(tmp_path):
    def make(key: int):
        return rig(str(tmp_path), {"w": ["secrets:read", "secrets:write", "secrets:reveal"]}, CliServerOptions(data_dir=str(tmp_path), secrets={"key": bytes([key]) * 32}))

    with make(1) as (one, c1, t1, a1):
        assert c1.put(f"{S}/db", headers=bearer(t1["w"]), json={"value": SECRET}).status_code == 201
        kid = c1.get(f"{S}/db", headers=bearer(t1["w"])).json()["kid"]
    with make(2) as (two, c2, t2, a2):
        listed = c2.get(S, headers=bearer(t2["w"]))
        assert listed.status_code == 200
        item = listed.json()["items"][0]
        assert (item["name"], item["readable"], item["kid"]) == ("db", False, kid)
        res = c2.post(f"{S}/db/reveal", headers=bearer(t2["w"]), json={"reason": "trying"})
        assert res.status_code == 409
        assert kid in res.json()["error"]
        assert c2.get(f"{S}/status", headers=bearer(t2["w"])).json()["unreadable"] == 1
