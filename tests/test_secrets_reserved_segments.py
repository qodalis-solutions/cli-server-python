"""The words of the routes (``folders``, ``environments``, ``overview``, ``import``, ``export``, ``restore``, ``generate``, ``-``) are no first segment of a new
secret's name, on every path that writes one."""

from __future__ import annotations

import json
import os
from contextlib import contextmanager

import pytest

from qodalis_cli_server_abstractions import CLI_SECRET_RESERVED_FIRST_SEGMENTS

from .command_helpers import V1, run_command
from .secrets_helpers import rig

FIXTURE = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "2026-12-28-connections-and-secrets-vectors.json"), encoding="utf-8"))
WORDS = ["folders", "environments", "overview", "import", "export", "restore", "generate", "-"]


@contextmanager
def served(tmp_path):
    with rig(str(tmp_path), {"admin": ["secrets:read", "secrets:write", "secrets:reveal", "secrets:admin", "commands:execute"]}) as (cli, c, t, _audit):
        yield cli, t["admin"], lambda method, url, body=None: c.request(method.upper(), f"{V1}/secrets{url}", headers={"Authorization": f"Bearer {t['admin']}"}, **({} if body is None else {"json": body})), c


class TestReservedFirstSegments:
    def test_are_the_ones_of_the_fixture(self):
        assert list(CLI_SECRET_RESERVED_FIRST_SEGMENTS) == FIXTURE["reservedFirstSegments"]["words"]
        assert FIXTURE["reservedFirstSegments"]["words"] == WORDS
        assert isinstance(FIXTURE["reservedFirstSegments"]["_comment"], str)

    def test_put_on_a_route_word_alone_or_as_the_first_segment_is_refused_and_creates_nothing(self, tmp_path):
        with served(tmp_path) as (cli, _t, call, _c):
            for word in WORDS:
                # PUT /folders/<path> is the route of a folder, not of a secret
                for name in ([word] if word == "folders" else [word, f"{word}/x"]):
                    res = call("put", f"/{name}", {"value": "some-value-123"})
                    assert res.status_code in (400, 403, 404), name
                    assert cli.builder.secrets.describe_sync(name) is None, name

    def test_a_secret_deeper_in_the_path_may_use_the_word(self, tmp_path):
        with served(tmp_path) as (_cli, _t, call, _c):
            assert call("put", "/prod/folders", {"value": "some-value-123"}).status_code == 201
            assert call("put", "/prod/import/x", {"value": "some-value-123"}).status_code == 201

    def test_an_import_into_such_a_folder_a_restore_file_a_folder_rename_and_the_command_refuse_it_too(self, tmp_path):
        with served(tmp_path) as (cli, t, call, c):
            imported = call("post", "/import", {"format": "env", "content": "DBPASS=abc-12345\n", "folder": "import"})
            assert imported.status_code == 400
            assert cli.builder.secrets.describe_sync("import/dbpass") is None
            assert call("put", "/a/b", {"value": "some-value-123"}).status_code == 201
            renamed = call("post", "/-/folders/a/rename", {"to": "export"})
            assert renamed.status_code == 400
            assert cli.builder.secrets.describe_sync("a/b") is not None
            with pytest.raises(Exception, match="route of the API"):
                c.portal.call(lambda: cli.builder.secrets.set("folders/x", "some-value-123"))
            cmd = run_command(c, cli, "secrets set overview/x --value some-value-123", t)
            assert cmd.exit_code == 1
            assert cli.builder.secrets.describe_sync("overview/x") is None


class TestReservedWordsIgnoreCase:
    CASED = ["Status", "STATUS", "Overview", "Folders", "Environments", "Import", "Export", "Restore", "Generate", "Migrate", "Rekey"]

    def test_put_on_a_route_word_in_any_case_creates_nothing(self, tmp_path):
        with served(tmp_path) as (cli, _t, call, _c):
            for word in self.CASED:
                as_segment = word.lower() in WORDS
                for name in ([word, f"{word}/x"] if as_segment else [word]):
                    if word == "Folders" and name == word:
                        continue  # PUT /folders/<path> is the folder route
                    res = call("put", f"/{name}", {"value": "some-value-123"})
                    assert res.status_code in (400, 403, 404), (name, res.status_code)
                    assert cli.builder.secrets.describe_sync(name) is None, name

    def test_the_vault_an_import_a_folder_create_a_folder_rename_and_the_command_refuse_it(self, tmp_path):
        with served(tmp_path) as (cli, t, call, c):
            for name in ("Status", "Overview/x"):
                with pytest.raises(Exception, match="route of the API"):
                    c.portal.call(lambda n=name: cli.builder.secrets.set(n, "some-value-123"))
            assert call("post", "/import", {"format": "env", "content": "DBPASS=abc-12345\n", "folder": "Import"}).status_code == 400
            assert call("put", "/folders/Export", {}).status_code == 400
            assert call("put", "/a/b", {"value": "some-value-123"}).status_code == 201
            assert call("post", "/-/folders/a/rename", {"to": "Export"}).status_code == 400
            assert cli.builder.secrets.describe_sync("a/b") is not None
            cmd = run_command(c, cli, "secrets set Generate/x --value some-value-123", t)
            assert cmd.exit_code == 1
            assert cli.builder.secrets.describe_sync("Generate/x") is None

    def test_a_folder_create_with_a_reserved_first_segment_is_refused_a_deeper_word_is_not(self, tmp_path):
        with served(tmp_path) as (_cli, _t, call, _c):
            res = call("put", "/folders/import", {})
            assert res.status_code == 400
            assert "route of the API" in res.json()["error"]
            assert call("put", "/folders/prod/import", {}).status_code in (200, 201)

    def test_every_vector_of_the_fixture_is_refused_or_accepted_as_listed(self, tmp_path):
        with served(tmp_path) as (cli, _t, _call, c):
            cases = FIXTURE["reservedFirstSegments"]["cases"]
            assert {"Folders/x", "Import/x", "STATUS", "Imports"} <= {x["name"] for x in cases}
            for case in cases:
                attempt = lambda n=case["name"]: c.portal.call(lambda: cli.builder.secrets.set(n, "some-value-123"))
                if case["refused"]:
                    with pytest.raises(Exception):
                        attempt()
                else:
                    attempt()


class TestRuleSubjectsOfKindGroup:
    def test_carry_the_label_of_the_group_like_users_do(self, tmp_path):
        with served(tmp_path) as (_cli, _t, call, _c):
            assert call("put", "/lab/s", {"value": "some-value-123"}).status_code == 201
            assert call("put", "/lab/s/-/rules", {"rules": [{"subject": {"kind": "group", "id": "admins"}, "actions": ["read"]}]}).status_code == 200
            assert call("get", "/lab/s/-/access").json()["rules"][0]["subject"] == {"kind": "group", "id": "admins", "label": "admins"}
