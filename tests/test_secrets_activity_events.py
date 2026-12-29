"""The activity of a secret shows what happened to it: its own writes, an import or restore that wrote it, an export that took it, and the rule changes of the
folders above it (marked inherited, only to who may read that folder).  Port of the Node secrets-activity-events tests."""

from __future__ import annotations

import time
from contextlib import contextmanager

from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server

from .command_helpers import V1, add_users, protect

PASS = "a-long-passphrase-123"
USERS = {
    "reader": ["secrets:read", "commands:execute"],
    "admin": ["secrets:read", "secrets:write", "secrets:reveal", "secrets:admin", "commands:execute"],
}


class QueryAuditStore:
    """Like the real stores: ``q`` is looked for in the event, user, actor and details, never in the properties."""

    def __init__(self) -> None:
        self.entries: list = []

    async def log(self, entry) -> None:
        self.entries.append(entry)

    async def get_entries(self, options=None) -> list:
        q = (getattr(options, "q", None) or "").lower()
        return [e for e in reversed(self.entries) if not q or any(q in str(t or "").lower() for t in (e.event, e.username, e.actor, e.details))]


class Api:
    def __init__(self, cli, client, tokens):
        self.cli, self.c, self.t = cli, client, tokens

    def call(self, method, url, who, body=None):
        return self.c.request(method.upper(), f"{V1}/secrets{url}", headers={"Authorization": f"Bearer {self.t[who]}"}, **({} if body is None else {"json": body}))

    def activity(self, name, who):
        time.sleep(0.04)
        res = self.call("get", f"/{name}/-/activity?kind=audit", who)
        assert res.status_code == 200
        return res.json()["items"]


@contextmanager
def rig(tmp_path):
    cli = create_cli_server(CliServerOptions(data_dir=str(tmp_path)))
    cli.builder.set_config_audit_store(QueryAuditStore())
    protect(cli)
    with TestClient(cli.app) as client:
        yield Api(cli, client, add_users(client, USERS))


class TestWhatTheActivityOfASecretShows:
    def test_an_import_that_wrote_the_secret_is_an_entry_of_its_own_one_that_did_not_touch_it_is_not(self, tmp_path):
        with rig(tmp_path) as a:
            a.call("put", "/imp/other", "admin", {"value": "other-value-123"})
            assert a.call("post", "/import", "admin", {"format": "env", "content": "DBPASS=abc-12345\n", "folder": "imp"}).status_code == 200
            assert [i["event"] for i in a.activity("imp/dbpass", "admin")] == ["secrets.import.item"]
            assert [i["event"] for i in a.activity("imp/other", "admin")] == ["secrets.create"]

    def test_an_export_shows_in_the_activity_of_every_secret_it_took_and_in_no_other(self, tmp_path):
        with rig(tmp_path) as a:
            a.call("put", "/ex/in", "admin", {"value": "in-value-12345"})
            a.call("put", "/ex2/out", "admin", {"value": "out-value-1234"})
            assert a.call("post", "/export", "admin", {"passphrase": PASS, "paths": ["ex"]}).status_code == 200
            assert sorted(i["event"] for i in a.activity("ex/in", "admin")) == ["secrets.create", "secrets.export.item"]
            assert [i["event"] for i in a.activity("ex2/out", "admin")] == ["secrets.create"]

    def test_a_restore_from_a_file_that_wrote_the_secret_shows_in_its_activity(self, tmp_path):
        with rig(tmp_path) as a:
            a.call("put", "/rs/one", "admin", {"value": "one-value-12345"})
            file = a.call("post", "/export", "admin", {"passphrase": PASS}).text
            a.call("delete", "/rs/one", "admin")
            assert a.call("post", "/restore", "admin", {"file": file, "passphrase": PASS}).status_code == 200
            assert "secrets.restore.file.item" in [i["event"] for i in a.activity("rs/one", "admin")]

    def test_the_item_entries_carry_the_secret_in_their_properties_and_say_what_happened(self, tmp_path):
        with rig(tmp_path) as a:
            a.call("post", "/import", "admin", {"format": "env", "content": "DBPASS=abc-12345\n", "folder": "imp"})
            [item] = a.activity("imp/dbpass", "admin")
            assert item["details"] == "imp/dbpass created"
            assert list(item) == ["kind", "at", "event", "actor", "details"]

    def test_rule_changes_of_the_folders_above_show_as_inherited_to_who_may_read_that_folder_only(self, tmp_path):
        with rig(tmp_path) as a:
            a.call("put", "/a/b/s", "admin", {"value": "secret-value-12"})
            a.call("put", "/-/folders/a", "admin", {"rules": [{"subject": {"kind": "group", "id": "ops"}, "actions": ["read"]}]})
            a.call("put", "/-/folders/a/b", "admin", {"inherit": False, "rules": [{"subject": {"kind": "group", "id": "readers"}, "actions": ["read"]}]})
            # a change of the description is no change of rules
            a.call("put", "/-/folders/a/b", "admin", {"description": "only text"})
            assert a.call("get", "/a/b/s", "reader").status_code == 200
            as_admin = a.activity("a/b/s", "admin")
            assert sorted([i["event"], i["folder"]] for i in as_admin if i.get("inherited")) == [["secrets.folder.put", "a"], ["secrets.folder.put", "a/b"]]
            as_reader = a.activity("a/b/s", "reader")
            assert [i["folder"] for i in as_reader if i.get("inherited")] == ["a/b"]
            assert not any(i["details"].startswith("a ") for i in as_reader)
