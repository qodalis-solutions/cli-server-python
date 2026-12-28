"""The ``secrets`` command, second round (first part): paths, ``--type``, ``--field``, ``--file``, ``versions``, ``restore``, ``reveal --field``, ``--json``."""

from __future__ import annotations

import json
import os

from qodalis_cli_server_abstractions import CliSecretPut

from .command_helpers import run_command, sub_permissions
from .interactive_helpers import run_interactive
from .secrets_helpers import rig

VALUE = "hunter2-hunter2"
USERS = {
    "reader": ["secrets:read", "commands:execute"],
    "writer": ["secrets:read", "secrets:write", "commands:execute"],
    "revealer": ["secrets:read", "secrets:reveal", "commands:execute"],
    "admin": ["secrets:read", "secrets:write", "secrets:reveal", "secrets:admin", "commands:execute"],
}


def put(c, cli, name, **kwargs):
    return c.portal.call(lambda: cli.builder.secrets.put(name, CliSecretPut(**kwargs)))


def test_declares_the_permission_of_each_new_sub_command(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        perms = sub_permissions(cli, "secrets")
        for sub, expected in {"versions": ["secrets:read"], "restore": ["secrets:write"], "reveal": ["secrets:reveal"], "set": ["secrets:write"]}.items():
            assert perms[sub] == expected


def test_set_takes_a_path_name_type_and_field_names_each_field_is_asked_without_echo_none_comes_from_an_argument(tmp_path):
    with rig(str(tmp_path / "a"), USERS) as (cli, c, t, audit):
        asked = run_interactive(cli, 'secrets set prod/db --type login --field username,password --description "main db"', ["ann", VALUE])
        assert asked.exit_code == 0
        assert [p["kind"] for p in asked.prompts] == ["password", "password"]
        assert VALUE not in asked.plain
        secrets = cli.builder.secrets
        assert secrets.get_sync("prod/db") == VALUE
        assert secrets.get_sync("prod/db", "username") == "ann"
        info = c.portal.call(lambda: secrets.describe("prod/db"))
        assert (info.type, info.fields, info.description) == ("login", ["username", "password"], "main db")
        # a field that is asked for again on an existing secret changes only that field
        again = run_interactive(cli, "secrets set prod/db --field password", [f"{VALUE}-2"])
        assert again.exit_code == 0
        assert secrets.get_sync("prod/db", "username") == "ann"
        assert secrets.get_sync("prod/db") == f"{VALUE}-2"
        # a terminal that cannot ask is told how to give the value
        no_tty = run_command(c, cli, "secrets set prod/db2 --type login --field password", t["writer"])
        assert no_tty.exit_code == 1
        assert "--field password=@" in no_tty.text
        assert secrets.get_sync("prod/db2") is None


def test_file_and_field_name_at_file_read_from_the_secrets_input_folder_nowhere_else(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        inputs = tmp_path / "secrets-input"
        inputs.mkdir()
        (inputs / "token.txt").write_text("file-token-value\n")
        (inputs / "doc.json").write_text('{"smtp":{"user":"u"}}')
        (inputs / "blob.bin").write_bytes(b"hello")
        (tmp_path / "outside.txt").write_text("outside")
        secrets = cli.builder.secrets
        run = lambda line: run_command(c, cli, line, t["writer"])  # noqa: E731
        assert run("secrets set tok --file token.txt").exit_code == 0
        assert secrets.get_sync("tok") == "file-token-value\n"
        assert run("secrets set cfg/app --type json --file doc.json").exit_code == 0
        assert secrets.resolve_sync("secret://cfg/app#smtp.user") == "u"
        assert run("secrets set blobs/b --type file --file blob.bin").exit_code == 0
        info = c.portal.call(lambda: secrets.describe("blobs/b"))
        assert info.type == "file" and info.file["fileName"] == "blob.bin" and info.file["size"] == 5
        assert run("secrets set l --type login --field password=@token.txt,username=@doc.json").exit_code == 0
        for bad in ("../outside.txt", "/etc/passwd", "sub/../../outside.txt", "missing.txt"):
            r = run(f"secrets set bad --file {bad}")
            assert r.exit_code == 1, bad
            assert "outside" not in r.text
            assert secrets.get_sync("bad") is None


def test_list_takes_folder_and_type_and_json_versions_and_restore_work_and_print_no_value(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        secrets = cli.builder.secrets
        put(c, cli, "prod/db", type="login", fields={"username": "ann", "password": VALUE}, by="seed")
        put(c, cli, "prod/db", fields={"password": f"{VALUE}-2"}, by="seed")
        c.portal.call(lambda: secrets.set("root-secret", "another-value-1"))
        listed = run_command(c, cli, "secrets list --folder prod --json", t["reader"])
        parsed = json.loads(listed.text)
        assert parsed["total"] == 1
        assert (parsed["items"][0]["name"], parsed["items"][0]["type"], parsed["items"][0]["fields"]) == ("prod/db", "login", ["username", "password"])
        assert VALUE not in listed.text
        assert "root-secret" in run_command(c, cli, "secrets list --type text --json", t["reader"]).text
        table = run_command(c, cli, "secrets list", t["reader"])
        assert "prod/db" in table.text and VALUE not in table.text
        versions = run_command(c, cli, "secrets versions prod/db --json", t["reader"])
        assert [v["version"] for v in json.loads(versions.text)["items"]] == [2, 1]
        assert VALUE not in versions.text
        assert "changed" in run_command(c, cli, "secrets versions prod/db", t["reader"]).text
        assert run_command(c, cli, "secrets versions missing", t["reader"]).exit_code == 1
        assert run_command(c, cli, "secrets restore prod/db --version 1", t["reader"]).status == 403
        restored = run_command(c, cli, "secrets restore prod/db --version 1 --json", t["writer"])
        assert restored.exit_code == 0
        body = json.loads(restored.text)
        assert (body["name"], body["version"]) == ("prod/db", 3)
        assert secrets.get_sync("prod/db") == VALUE
        assert run_command(c, cli, "secrets restore prod/db --version 99", t["writer"]).exit_code == 1
        assert run_command(c, cli, "secrets restore prod/db", t["writer"]).exit_code == 1
        assert any(e.event == "secrets.restore" and str(e.details).startswith("prod/db") for e in audit.entries)
        assert VALUE not in json.dumps([vars(e) for e in audit.entries], default=str)


def test_reveal_takes_field_needs_a_reason_prints_only_that_value_is_audited_status_json_is_metadata_only(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, c, t, audit):
        put(c, cli, "prod/db", type="login", fields={"username": "ann", "password": VALUE})
        field = run_command(c, cli, 'secrets reveal prod/db --field username --reason "support case"', t["revealer"])
        assert "ann" in field.text and VALUE not in field.text
        whole = run_command(c, cli, 'secrets reveal prod/db --reason "support case"', t["revealer"])
        assert VALUE in whole.text
        as_json = run_command(c, cli, 'secrets reveal prod/db --field password --reason "support case" --json', t["revealer"])
        assert json.loads(as_json.text) == {"value": VALUE}
        assert run_command(c, cli, 'secrets reveal prod/db --field nope --reason "support case"', t["revealer"]).exit_code == 1
        assert len([e for e in audit.entries if e.event == "secrets.reveal"]) == 3
        assert VALUE not in json.dumps([vars(e) for e in audit.entries], default=str)
        status = json.loads(run_command(c, cli, "secrets status --json", t["reader"]).text)
        assert status["backend"] == "file" and status["writable"] is True


class TestRotateGenerateActivityAndStatusFilters:
    def test_declares_the_permission_of_each(self, tmp_path):
        with rig(str(tmp_path), USERS) as (cli, c, t, audit):
            perms = sub_permissions(cli, "secrets")
            assert (perms["rotate"], perms["generate"], perms["activity"]) == (["secrets:write"], ["secrets:write"], ["secrets:read"])

    def test_generate_prints_a_value_and_its_entropy_json_value_and_entropy_bits_stores_nothing_and_refuses_a_bad_option(self, tmp_path):
        import re

        with rig(str(tmp_path), USERS) as (cli, c, t, audit):
            plain = run_command(c, cli, "secrets generate password --length 16 --symbols false", t["writer"])
            assert plain.exit_code == 0
            assert re.search(r"[A-Za-z0-9]{16}", plain.text)
            data = json.loads(run_command(c, cli, "secrets generate passphrase --words 4 --json", t["writer"]).text)
            assert len(data["value"].split("-")) == 4 and data["entropyBits"] == 44
            assert run_command(c, cli, "secrets generate password --length 2", t["writer"]).exit_code == 1
            assert run_command(c, cli, "secrets generate bogus", t["writer"]).exit_code == 1
            assert run_command(c, cli, "secrets generate hex", t["reader"]).exit_code != 0
            assert c.portal.call(lambda: cli.builder.secrets.list())["total"] == 0

    def test_rotate_generate_makes_a_new_version_without_printing_the_value_file_or_a_prompt_gives_a_value_by_hand_an_argument_never_does(self, tmp_path):
        import re

        with rig(str(tmp_path), USERS) as (cli, c, t, audit):
            s = cli.builder.secrets
            put(c, cli, "prod/db", type="login", fields={"username": "ann", "password": VALUE})
            gen = run_command(c, cli, "secrets rotate prod/db --generate token --comment quarterly --json", t["writer"])
            assert gen.exit_code == 0
            body = json.loads(gen.text)
            assert (body["name"], body["version"]) == ("prod/db", 2)
            assert s.get_sync("prod/db") not in gen.text
            assert re.fullmatch(r"[A-Za-z0-9_-]{43}", s.get_sync("prod/db"))
            os.makedirs(tmp_path / "secrets-input", exist_ok=True)
            (tmp_path / "secrets-input" / "new.txt").write_text("from-a-file-123")
            assert run_command(c, cli, "secrets rotate prod/db --file new.txt", t["writer"]).exit_code == 0
            assert s.get_sync("prod/db") == "from-a-file-123"
            asked = run_interactive(cli, "secrets rotate prod/db", ["typed-value-123"])
            assert asked.exit_code == 0
            assert all(p["kind"] == "password" for p in asked.prompts)
            assert s.get_sync("prod/db") == "typed-value-123"
            assert run_command(c, cli, "secrets rotate prod/db", t["writer"]).exit_code == 1
            assert run_command(c, cli, "secrets rotate nope --generate hex", t["writer"]).exit_code == 1
            assert run_command(c, cli, "secrets rotate prod/db --generate token", t["reader"]).exit_code != 0

    def test_activity_prints_the_audit_entries_and_the_usage_of_a_secret_list_takes_status_and_never_used(self, tmp_path):
        from datetime import datetime, timedelta, timezone

        with rig(str(tmp_path), USERS) as (cli, c, t, audit):
            s = cli.builder.secrets
            yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            c.portal.call(lambda: s.set("a/one", "one-value-1111"))
            put(c, cli, "a/two", value="two-value-1111", expires_at=yesterday)
            s.use("flow:nightly").get_sync("a/one")
            act = json.loads(run_command(c, cli, "secrets activity a/one --json", t["reader"]).text)
            assert any(i["kind"] == "usage" and i["consumer"] == "flow:nightly" for i in act["items"])
            assert "flow:nightly" in run_command(c, cli, "secrets activity a/one", t["reader"]).text
            assert run_command(c, cli, "secrets activity nope", t["reader"]).exit_code == 1
            listed = json.loads(run_command(c, cli, "secrets list --status expired --json", t["reader"]).text)
            assert [i["name"] for i in listed["items"]] == ["a/two"]
            never = json.loads(run_command(c, cli, "secrets list --never-used --json", t["reader"]).text)
            assert [i["name"] for i in never["items"]] == ["a/two"]

    def test_set_takes_expires_rotate_every_days_and_on_expiry_none_clears_the_date_and_a_bad_one_is_refused(self, tmp_path):
        from datetime import datetime, timedelta, timezone

        with rig(str(tmp_path), USERS) as (cli, c, t, audit):
            os.makedirs(tmp_path / "secrets-input", exist_ok=True)
            (tmp_path / "secrets-input" / "v.txt").write_text("value-from-file-1")
            in10 = (datetime.now(timezone.utc) + timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            res = run_command(c, cli, f"secrets set e/one --file v.txt --expires {in10} --rotate-every-days 30 --on-expiry block --json", t["writer"])
            assert res.exit_code == 0
            body = json.loads(res.text)
            assert (body["expiresAt"], body["rotateEveryDays"], body["onExpiry"], body["status"]) == (in10, 30, "block", "due_soon")
            assert run_command(c, cli, "secrets set e/one --expires none --rotate-every-days none", t["writer"]).exit_code == 0
            info = c.portal.call(lambda: cli.builder.secrets.describe("e/one"))
            assert (info.status, info.version) == ("ok", 1)
            assert run_command(c, cli, "secrets set e/one --expires yesterday", t["writer"]).exit_code == 1
            assert run_command(c, cli, "secrets set e/one --rotate-every-days 0", t["writer"]).exit_code == 1
            assert run_command(c, cli, "secrets set e/one --on-expiry maybe", t["writer"]).exit_code == 1
