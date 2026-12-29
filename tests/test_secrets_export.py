"""Export as an encrypted file and restore (spec 1b.7): the route, the rate limit, the audit, all-or-nothing restore.  Port of the Node secrets-export tests (the
fixture-vector cases of the file are in test_secrets_transfer_pure.py; the commands are tested with the commands)."""

from __future__ import annotations

import json
import os
import re
from contextlib import contextmanager
from pathlib import Path

from qodalis_server.secrets.qd_secrets import QdSecrets
from qodalis_server.secrets.secret_stores import JsonFileSecretStore
from qodalis_server.secrets.secret_transfer import open_export_file

from .command_helpers import V1
from .secrets_helpers import rig

S = f"{V1}/secrets"
PASS = "a long passphrase 123"
VECTORS = json.loads((Path(__file__).parent / "fixtures" / "2026-12-28-connections-and-secrets-vectors.json").read_text(encoding="utf-8"))
USERS = {
    "writer": ["secrets:read", "secrets:write", "commands:execute"],
    "other": ["secrets:read", "secrets:write", "secrets:reveal", "commands:execute"],
    "admin": ["secrets:read", "secrets:write", "secrets:reveal", "secrets:admin", "commands:execute"],
    "admin2": ["secrets:read", "secrets:write", "secrets:reveal", "secrets:admin", "commands:execute"],
}


class Api:
    def __init__(self, cli, c, t, audit, data_dir):
        self.cli, self.c, self.t, self.audit, self.data_dir = cli, c, t, audit, data_dir

    def call(self, method, url, who, body=None):
        return self.c.request(method.upper(), f"{S}{url}", headers={"Authorization": f"Bearer {self.t[who]}"}, **({} if body is None else {"json": body}))

    @property
    def vault(self) -> QdSecrets:
        return self.cli.builder.secrets


@contextmanager
def server(tmp_path, name, **options):
    directory = str(tmp_path / name)
    os.makedirs(directory)
    with rig(directory, USERS, **options) as parts:
        yield Api(*parts, directory)


@contextmanager
def seeded(tmp_path):
    with server(tmp_path, "a") as a:
        a.call("put", "/prod/db", "admin", {"type": "login", "fields": {"username": "ann", "password": "db-password-1"}, "description": "Main database"})
        a.call("put", "/prod/db", "admin", {"fields": {"password": "db-password-2"}})
        a.call("put", "/prod/db/-/rules", "admin", {"rules": []})
        a.call("put", "/api-key", "admin", {"value": "api-key-value-1"})
        a.call("put", "/api-key?env=prod", "admin", {"value": "api-key-prod-1"})
        a.call("put", "/docs/notes", "admin", {"value": "notes-value-123"})
        yield a


class TestExportAndRestoreThroughTheApi:
    async def test_export_needs_secrets_admin_a_passphrase_of_12_characters_and_answers_the_file_with_its_type_and_name(self, tmp_path):
        with seeded(tmp_path) as a:
            assert a.call("post", "/export", "other", {"passphrase": PASS}).status_code == 403
            assert a.call("post", "/export", "admin", {"passphrase": "short"}).status_code == 400
            assert isinstance(a.call("post", "/export", "admin", {}).json()["fields"]["passphrase"], str)
            assert a.call("post", "/export", "admin", {"passphrase": PASS, "paths": "prod"}).status_code == 400
            res = a.call("post", "/export", "admin", {"passphrase": PASS})
            assert res.status_code == 200
            assert re.match(r"^application/vnd\.qd\.secrets", res.headers["content-type"])
            assert re.match(r'^attachment; filename="secrets-\d{4}-\d{2}-\d{2}\.qd"$', res.headers["content-disposition"])
            assert res.headers["cache-control"] == "no-store"
            assert res.headers["x-qd-secrets-count"] == "4"
            text = res.text
            # The file is base64 of random bytes: a short bare value ("ann", the username) is found in it by chance about once in 400 files, so the values
            # are looked for in the quoted forms a plaintext JSON would hold (quotes are not in the base64 alphabet), and the file is only its four parts
            for v in ['"db-password-2"', '"api-key-value-1"', '"api-key-prod-1"', '"notes-value-123"', '"ann"', "db-password-2", "api-key-value-1", "api-key-prod-1", "notes-value-123"]:
                assert v not in text
            assert list(json.loads(text)) == ["format", "kdf", "iv", "data"]
            plain = json.loads(await open_export_file(text, PASS))
            assert plain["format"] == 1
            assert sorted((i["name"], i.get("environment") or "") for i in plain["items"]) == [("api-key", ""), ("api-key", "prod"), ("docs/notes", ""), ("prod/db", "")]
            db = next(i for i in plain["items"] if i["name"] == "prod/db")
            assert db["type"] == "login" and db["fields"] == {"username": "ann", "password": "db-password-2"} and db["description"] == "Main database" and db["version"] == 2
            assert "history" not in db
            entry = next(e for e in a.audit.entries if e.event == "secrets.export")
            assert entry.actor == "admin"
            assert re.search(r"4 secret", entry.details)
            dump = repr(a.audit.entries)
            assert PASS not in dump and "db-password" not in dump

    async def test_paths_narrow_the_export_to_those_secrets_and_their_folders_history_is_there_only_when_asked(self, tmp_path):
        with seeded(tmp_path) as a:
            narrow = a.call("post", "/export", "admin", {"passphrase": PASS, "paths": ["prod", "api-key"], "history": True})
            plain = json.loads(await open_export_file(narrow.text, PASS))
            assert sorted(i["name"] for i in plain["items"]) == ["api-key", "api-key", "prod/db"]
            db = next(i for i in plain["items"] if i["name"] == "prod/db")
            assert len(db["history"]) == 1 and db["history"][0]["version"] == 1 and db["history"][0]["fields"] == {"username": "ann", "password": "db-password-1"}
            entry = next(e for e in a.audit.entries if e.event == "secrets.export")
            assert "paths prod api-key" in entry.details and entry.details.endswith(", with history")

    def test_a_filter_that_matches_nothing_is_a_400_and_a_bad_history_flag_too(self, tmp_path):
        with seeded(tmp_path) as a:
            none = a.call("post", "/export", "admin", {"passphrase": PASS, "paths": ["nothing-here"]})
            assert none.status_code == 400 and none.json()["fields"] == {"paths": "no secret matches"}
            assert a.call("post", "/export", "admin", {"passphrase": PASS, "history": "yes"}).json()["fields"] == {"history": "must be true or false"}
            assert a.call("post", "/export", "admin", {"passphrase": "x" * 1025}).json()["fields"] == {"passphrase": "is too long"}

    def test_the_export_is_refused_when_it_cannot_be_audited(self, tmp_path):
        with seeded(tmp_path) as a:
            a.audit.failing = True
            res = a.call("post", "/export", "admin", {"passphrase": PASS})
            assert res.status_code == 500 and res.json()["code"] == "audit_failed"
            assert PASS not in res.text

    def test_at_most_3_exports_an_hour_per_person_another_person_has_their_own(self, tmp_path):
        with seeded(tmp_path) as a:
            for _ in range(3):
                assert a.call("post", "/export", "admin", {"passphrase": PASS, "paths": ["api-key"]}).status_code == 200
            fourth = a.call("post", "/export", "admin", {"passphrase": PASS, "paths": ["api-key"]})
            assert fourth.status_code == 429
            body = fourth.json()
            assert body["code"] == "rate_limited" and isinstance(body["retryAfterSeconds"], int)
            assert fourth.headers["retry-after"] == str(body["retryAfterSeconds"])
            assert a.call("post", "/export", "admin2", {"passphrase": PASS, "paths": ["api-key"]}).status_code == 200

    async def test_restore_on_another_server_preview_rows_say_what_would_be_created_or_overwritten_the_chosen_ones_are_written_under_that_servers_key(self, tmp_path):
        with seeded(tmp_path) as a:
            file = a.call("post", "/export", "admin", {"passphrase": PASS}).text
            with server(tmp_path, "b") as b:
                b.call("put", "/api-key", "admin", {"value": "other-server-key"})
                preview = b.call("post", "/restore/preview", "admin", {"file": file, "passphrase": PASS})
                assert preview.status_code == 200
                body = preview.json()
                assert sorted((r["name"], r.get("environment") or "", r["action"]) for r in body["items"]) == [
                    ("api-key", "", "update"), ("api-key", "prod", "create"), ("docs/notes", "", "create"), ("prod/db", "", "create")]
                assert body["overwrites"] == 1 and body["counts"] == {"create": 3, "update": 1, "same": 0, "invalid": 0} and body["total"] == 4
                assert body["historyRestored"] is False and isinstance(body["exportedAt"], str)
                assert list(body)[:5] == ["items", "counts", "overwrites", "total", "historyRestored"]
                for v in ["db-password-2", "api-key-value-1", "notes-value-123"]:
                    assert v not in preview.text
                assert b.vault.get_sync("api-key") == "other-server-key"
                restored = b.call("post", "/restore", "admin", {"file": file, "passphrase": PASS, "comment": "moved"})
                assert restored.status_code == 200
                result = restored.json()
                assert result["created"] == 3 and result["updated"] == 1 and result["historyRestored"] is False
                assert list(result) == ["created", "updated", "same", "total", "items", "historyRestored"]
                s = b.vault
                assert s.get_sync("api-key") == "api-key-value-1"
                assert s.get_sync("api-key@prod", None, True) == "api-key-prod-1"
                assert s.get_sync("prod/db", "password") == "db-password-2"
                info = s.describe_sync("prod/db")
                assert info.type == "login" and info.description == "Main database"
                assert s.describe_sync("api-key").version == 2
                assert (await s.versions("api-key"))["items"][0].comment == "moved"
                restore_entry = next(e for e in b.audit.entries if e.event == "secrets.restore.file")
                assert restore_entry.details == "3 created, 1 overwritten, 0 unchanged"
                assert "api-key-value-1" not in repr(b.audit.entries)
                # the records on disk are sealed with the key of this server
                assert "api-key-value-1" not in Path(b.data_dir, "secrets.json").read_text(encoding="utf-8")

    async def test_a_file_written_by_the_node_server_restores_here(self, tmp_path):
        ex = VECTORS["export"]
        with server(tmp_path, "b") as b:
            preview = b.call("post", "/restore/preview", "admin", {"file": ex["file"], "passphrase": ex["passphrase"]})
            assert preview.status_code == 200, preview.text
            body = preview.json()
            assert body["exportedAt"] == "2026-12-29T10:00:00.000Z"
            assert body["items"] == [
                {"name": "prod/db", "action": "create", "type": "login", "fields": ["username", "password"]},
                {"name": "api-key", "action": "create", "type": "text", "fields": []},
            ]
            done = b.call("post", "/restore", "admin", {"content": ex["file"], "passphrase": ex["passphrase"]})
            assert done.status_code == 200 and done.json()["created"] == 2
            assert b.vault.get_sync("prod/db", "password") == "p4ss-w0rd"
            assert b.vault.get_sync("api-key") == "k-123"
            assert b.vault.describe_sync("prod/db").description == "Main database"
            # restoring it again changes nothing
            again = b.call("post", "/restore/preview", "admin", {"file": ex["file"], "passphrase": ex["passphrase"]}).json()
            assert again["counts"] == {"create": 0, "update": 0, "same": 2, "invalid": 0}

    def test_a_wrong_passphrase_a_damaged_file_and_a_file_that_is_not_one_all_answer_the_same_error(self, tmp_path):
        import base64

        with seeded(tmp_path) as a:
            file = a.call("post", "/export", "admin", {"passphrase": PASS, "paths": ["api-key"]}).text
            doc = json.loads(file)
            raw = bytearray(base64.b64decode(doc["data"]))
            raw[3] ^= 1
            damaged = json.dumps({**doc, "data": base64.b64encode(bytes(raw)).decode()})
            answers = []
            for f in [file, damaged, "garbage", "{}"]:
                for url in ["/restore/preview", "/restore"]:
                    res = a.call("post", url, "admin", {"file": f, "passphrase": "the wrong passphrase" if f == file else PASS})
                    assert res.status_code == 400
                    answers.append(json.dumps(res.json()))
            assert len(set(answers)) == 1
            assert json.loads(answers[0])["code"] == "invalid_export_file"
            assert a.call("post", "/restore/preview", "other", {"file": file, "passphrase": PASS}).status_code == 403

    def test_a_file_that_opens_but_holds_no_secrets_is_a_400_naming_the_file(self, tmp_path):
        import asyncio

        from qodalis_server.secrets.secret_transfer import seal_export_file

        with server(tmp_path, "a") as a:
            for plain in ["not json", json.dumps({"format": 2, "items": []}), json.dumps({"format": 1})]:
                file = asyncio.run(seal_export_file(plain, PASS))
                res = a.call("post", "/restore/preview", "admin", {"file": file, "passphrase": PASS})
                assert res.status_code == 400 and res.json()["fields"] == {"file": "does not hold secrets"}

    def test_restore_checks_its_body_before_it_opens_anything(self, tmp_path):
        with server(tmp_path, "a") as a:
            assert a.call("post", "/restore", "admin", {}).json()["fields"] == {"file": "must be the file", "passphrase": "is required"}
            assert a.call("post", "/restore", "admin", {"file": "x", "passphrase": "p", "names": "db"}).json()["fields"] == {"names": "must be a list of names"}
            assert a.call("post", "/restore", "admin", {"file": "x", "passphrase": "p", "comment": "c" * 201}).json()["fields"] == {"comment": "at most 200 characters"}
            assert a.call("post", "/restore", "admin", {"file": "x" * 2_000_001, "passphrase": "p"}).json()["fields"] == {"file": "is too large"}

    def test_opening_a_file_is_limited_to_20_tries_an_hour_per_person(self, tmp_path):
        with server(tmp_path, "a") as a:
            for _ in range(20):
                assert a.call("post", "/restore/preview", "admin", {"file": "garbage", "passphrase": "x"}).status_code == 400
            res = a.call("post", "/restore/preview", "admin", {"file": "garbage", "passphrase": "x"})
            assert res.status_code == 429 and res.json()["code"] == "rate_limited"
            assert a.call("post", "/restore/preview", "admin2", {"file": "garbage", "passphrase": "x"}).status_code == 400

    def test_restore_is_all_or_nothing_one_chosen_row_that_cannot_be_written_stops_everything(self, tmp_path):
        with seeded(tmp_path) as a:
            file = a.call("post", "/export", "admin", {"passphrase": PASS}).text
            with server(tmp_path, "b") as b:
                # a type clash: the target has prod/db as a text secret
                b.call("put", "/prod/db", "admin", {"value": "text-not-login"})
                preview = b.call("post", "/restore/preview", "admin", {"file": file, "passphrase": PASS}).json()
                assert next(r for r in preview["items"] if r["name"] == "prod/db")["action"] == "invalid"
                everything = b.call("post", "/restore", "admin", {"file": file, "passphrase": PASS})
                assert everything.status_code == 400
                assert b.vault.describe_sync("api-key") is None
                assert b.vault.describe_sync("docs/notes") is None
                # choosing only the ones that can be written works
                some = b.call("post", "/restore", "admin", {"file": file, "passphrase": PASS, "names": ["api-key", "docs/notes"]})
                assert some.json()["created"] == 3
                assert b.vault.get_sync("api-key@prod", None, True) == "api-key-prod-1"

    async def test_all_or_nothing_at_the_store_a_write_that_fails_half_way_puts_everything_back(self, tmp_path):
        with seeded(tmp_path) as a:
            file = a.call("post", "/export", "admin", {"passphrase": PASS}).text
            with server(tmp_path, "b") as b:
                b.call("put", "/api-key", "admin", {"value": "before-restore-1"})
                vault = b.vault
                store = vault._store
                original = store.put
                calls = []

                async def failing(*args, **kwargs):
                    calls.append(1)
                    if len(calls) == 3:
                        raise RuntimeError("disk full")
                    return await original(*args, **kwargs)

                store.put = failing
                try:
                    res = b.c.post(f"{S}/restore", headers={"Authorization": f"Bearer {b.t['admin']}"}, json={"file": file, "passphrase": PASS})
                finally:
                    store.put = original
                assert res.status_code == 500 and res.json() == {"error": "internal error", "code": "internal"}
                assert vault.get_sync("api-key") == "before-restore-1"
                assert vault.describe_sync("api-key").version == 1
                assert vault.describe_sync("prod/db") is None
                assert vault.describe_sync("docs/notes") is None
                again = QdSecrets(store=JsonFileSecretStore(os.path.join(b.data_dir, "secrets.json")), keys=vault._keys, logger=vault._logger)
                await again.start()
                try:
                    assert again.describe_sync("prod/db") is None
                    assert again.get_sync("api-key") == "before-restore-1"
                finally:
                    again.stop()

    def test_no_value_and_no_passphrase_in_a_log_an_audit_entry_or_an_error(self, tmp_path, caplog):
        import logging

        caplog.set_level(logging.DEBUG)
        with seeded(tmp_path) as a:
            file = a.call("post", "/export", "admin", {"passphrase": PASS}).text
            answers = [
                a.call("post", "/export", "admin", {"passphrase": "short-pass"}).text,
                a.call("post", "/restore", "admin", {"file": file, "passphrase": "wrong passphrase 12"}).text,
                a.call("post", "/restore", "admin", {"file": "garbage", "passphrase": PASS}).text,
                a.call("post", "/import", "writer", {"format": "env", "content": "NEW_ONE=leaky-value-1234\nbad line leaky-value-9", "names": ["(line 2)"]}).text,
            ]
            with server(tmp_path, "b") as b:
                b.call("put", "/prod/db", "admin", {"value": "text-not-login"})
                clash = b.call("post", "/restore", "admin", {"file": file, "passphrase": PASS})
                assert clash.status_code == 400
                answers.append(clash.text)
                answers.append(b.call("post", "/restore/preview", "admin", {"file": file, "passphrase": PASS}).text)
                dump = repr(b.audit.entries)
                assert PASS not in dump and "db-password" not in dump and "text-not-login" not in dump
            joined = "\n".join(answers) + caplog.text + repr(a.audit.entries)
            for v in [PASS, "wrong passphrase 12", "db-password-1", "db-password-2", "api-key-value-1", "api-key-prod-1", "notes-value-123", "leaky-value", "text-not-login"]:
                assert v not in joined, v
