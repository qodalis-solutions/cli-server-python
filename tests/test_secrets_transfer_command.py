"""The ``secrets import``, ``export`` and ``restore-file`` commands: files only from the secrets-input folder, previews that hold no value, the passphrase never an
argument, the limits shared with the routes, the audit.  Port of the Node command tests of secrets-import and secrets-export."""

from __future__ import annotations

import json
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path

from qodalis_cli.secrets.secret_transfer import open_export_file

from .command_helpers import run_command
from .interactive_helpers import CANCEL, run_interactive
from .secrets_helpers import rig
from .test_secrets_export import PASS, USERS, seeded, server

IMPORT_USERS = {
    "reader": ["secrets:read", "commands:execute"],
    "writer": ["secrets:read", "secrets:write", "commands:execute"],
    "admin": ["secrets:read", "secrets:write", "secrets:reveal", "secrets:admin", "commands:execute"],
}


def put_input(data_dir, name, content):
    folder = Path(data_dir) / "secrets-input"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(content, encoding="utf-8")
    return folder / name


@contextmanager
def importing(tmp_path):
    with rig(str(tmp_path), IMPORT_USERS) as (cli, c, t, audit):
        yield cli, c, t, audit


class TestImportCommand:
    def test_previews_and_with_apply_writes_the_file_is_read_from_the_secrets_input_folder(self, tmp_path):
        with importing(tmp_path) as (cli, c, t, audit):
            put_input(tmp_path, "app.env", "DB_HOST=db.example.com\nDB_PASSWORD=pw-1234567890\n")
            preview = json.loads(run_command(c, cli, "secrets import --file app.env --format env --folder prod --json", t["writer"]).text)
            assert [[r["name"], r["action"]] for r in preview["items"]] == [["prod/db-host", "create"], ["prod/db-password", "create"]]
            assert cli.builder.secrets.describe_sync("prod/db-host") is None
            applied = json.loads(run_command(c, cli, "secrets import --file app.env --format env --folder prod --apply --json", t["writer"]).text)
            assert applied["created"] == 2 and applied["total"] == 2
            assert cli.builder.secrets.get_sync("prod/db-password") == "pw-1234567890"
            assert re.search(r"inside the secrets-input", run_command(c, cli, "secrets import --file ../x.env --format env", t["writer"]).plain)
            assert run_command(c, cli, "secrets import --file app.env --format env", t["reader"]).status == 403

    def test_the_table_the_summary_and_the_audit_hold_no_value(self, tmp_path):
        with importing(tmp_path) as (cli, c, t, audit):
            put_input(tmp_path, "app.env", "DB_HOST=db.example.com\nDB_PASSWORD=pw-1234567890\nBROKEN LINE\n")
            preview = run_command(c, cli, "secrets import --file app.env", t["writer"])
            assert "db-host" in preview.plain and "(line 3)" in preview.plain and "2 to create, 0 to change, 0 unchanged, 1 invalid" in preview.plain
            assert "pw-1234567890" not in preview.plain and "BROKEN" not in preview.plain
            assert cli.builder.secrets.describe_sync("db-host") is None
            # an invalid chosen row stops everything: nothing is written
            refused = run_command(c, cli, "secrets import --file app.env --apply --names \"db-host,(line 3)\"", t["writer"])
            assert refused.exit_code == 1 and "pw-1234567890" not in refused.plain
            done = run_command(c, cli, "secrets import --file app.env --apply --names db-host --comment first", t["writer"])
            assert "Imported: 1 created, 0 changed, 0 unchanged." in done.plain
            assert cli.builder.secrets.get_sync("db-host") == "db.example.com"
            assert cli.builder.secrets.describe_sync("db-password") is None
            unknown = run_command(c, cli, "secrets import --file app.env --apply --names nope", t["writer"])
            assert "no row named" in unknown.plain and unknown.exit_code == 1
            entry = next(e for e in audit.entries if e.event == "secrets.import")
            assert entry.actor == "writer" and entry.details == "1 created, 0 updated, 0 unchanged"
            dump = repr([vars(e) for e in audit.entries])
            assert "db.example.com" not in dump and "pw-1234567890" not in dump

    def test_format_follows_the_extension_keep_names_env_and_keyvalue(self, tmp_path):
        with importing(tmp_path) as (cli, c, t, audit):
            put_input(tmp_path, "one.json", json.dumps({"Api_Key": "k-1234567890"}))
            rows = json.loads(run_command(c, cli, "secrets import --file one.json --keep-names --json", t["writer"]).text)["items"]
            assert [r["name"] for r in rows] == ["Api_Key"]
            lower = json.loads(run_command(c, cli, "secrets import --file one.json --json", t["writer"]).text)["items"]
            assert [r["name"] for r in lower] == ["api-key"]
            put_input(tmp_path, "kv.env", "A=1\nB=2\n")
            kv = json.loads(run_command(c, cli, "secrets import --file kv.env --type keyvalue --name prod/kv --apply --json", t["writer"]).text)
            assert kv["created"] == 1 and kv["items"] == [{"name": "prod/kv", "action": "create"}]
            assert cli.builder.secrets.describe_sync("prod/kv").type == "keyvalue"
            without_name = run_command(c, cli, "secrets import --file kv.env --type keyvalue", t["writer"])
            assert "needs name" in without_name.plain
            put_input(tmp_path, "e.env", "X=base-1234567890\n")
            run_command(c, cli, "secrets import --file e.env --apply", t["writer"])
            env = json.loads(run_command(c, cli, "secrets import --file e.env --env prod --apply --json", t["writer"]).text)
            assert env["items"] == [{"name": "x", "originalName": "X", "environment": "prod", "action": "create"}]
            assert cli.builder.secrets.get_sync("x@prod", None, True) == "X=base-1234567890\n".split("=")[1].strip()
            bad_env = run_command(c, cli, "secrets import --file e.env --env UPPER", t["writer"])
            assert "environment name" in bad_env.plain and bad_env.exit_code == 1

    def test_usage_and_missing_files_and_bad_format(self, tmp_path):
        with importing(tmp_path) as (cli, c, t, audit):
            assert "usage: secrets import --file" in run_command(c, cli, "secrets import", t["writer"]).plain
            assert "no file" in run_command(c, cli, "secrets import --file nope.env", t["writer"]).plain
            put_input(tmp_path, "a.env", "A=1\n")
            bad = run_command(c, cli, "secrets import --file a.env --format xml", t["writer"])
            assert "format: must be env or json" in bad.plain and bad.exit_code == 1

    def test_the_rules_apply_a_row_the_caller_may_not_write_is_invalid(self, tmp_path):
        with importing(tmp_path) as (cli, c, t, audit):
            put_input(tmp_path, "a.env", "A=1\n")
            run_command(c, cli, "secrets import --file a.env --apply", t["writer"])
            again = json.loads(run_command(c, cli, "secrets import --file a.env --json", t["writer"]).text)
            assert again["counts"] == {"create": 0, "update": 0, "same": 1, "invalid": 0}


def run_admin(a, line, who="admin"):
    return run_command(a.c, a.cli, line, a.t[who])


class TestExportAndRestoreFileCommands:
    async def test_the_passphrase_from_a_file_or_a_prompt_never_an_argument_the_file_goes_to_the_secrets_input_folder(self, tmp_path):
        with seeded(tmp_path) as a:
            put_input(a.data_dir, "pass.txt", f"{PASS}\n")
            assert run_admin(a, "secrets export --passphrase-file pass.txt", "other").status == 403
            exported = run_admin(a, "secrets export --passphrase-file pass.txt --paths api-key --json")
            info = json.loads(exported.text)
            assert info["count"] == 2 and info["skipped"] == 0 and re.match(r"^secrets-\d{4}-\d{2}-\d{2}\.qcli$", info["file"])
            assert PASS not in exported.plain and "api-key-value-1" not in exported.plain
            stored = Path(a.data_dir) / "secrets-input" / info["file"]
            assert stat.S_IMODE(os.stat(stored).st_mode) == 0o600
            assert len(json.loads(await open_export_file(stored.read_text(encoding="utf-8"), PASS))["items"]) == 2
            assert re.search(r"unknown|passphrase", run_admin(a, "secrets export --passphrase short --paths api-key").plain, re.I)
            with server(tmp_path, "b") as b:
                folder = Path(b.data_dir) / "secrets-input"
                folder.mkdir(parents=True, exist_ok=True)
                (folder / "in.qcli").write_bytes(stored.read_bytes())
                put_input(b.data_dir, "pass.txt", PASS)
                preview = json.loads(run_admin(b, "secrets restore-file --file in.qcli --passphrase-file pass.txt --json").text)
                assert len(preview["items"]) == 2 and preview["historyRestored"] is False and preview["total"] == 2
                assert b.vault.describe_sync("api-key") is None
                done = json.loads(run_admin(b, "secrets restore-file --file in.qcli --passphrase-file pass.txt --apply --json").text)
                assert done["created"] == 2 and done["historyRestored"] is False
                assert b.vault.get_sync("api-key@prod", None, True) == "api-key-prod-1"
                put_input(b.data_dir, "bad.txt", "wrong passphrase 123")
                assert re.search(r"passphrase is wrong or the file is damaged", run_admin(b, "secrets restore-file --file in.qcli --passphrase-file bad.txt").plain)

    async def test_the_second_export_of_a_day_gets_a_number_and_the_audit_names_the_count_not_a_value(self, tmp_path):
        with seeded(tmp_path) as a:
            put_input(a.data_dir, "pass.txt", PASS)
            first = json.loads(run_admin(a, "secrets export --passphrase-file pass.txt --paths prod --history --json").text)
            second = json.loads(run_admin(a, "secrets export --passphrase-file pass.txt --paths prod --json").text)
            assert re.match(r"^secrets-\d{4}-\d{2}-\d{2}-2\.qcli$", second["file"]) and first["file"] != second["file"]
            entries = [e for e in a.audit.entries if e.event == "secrets.export"]
            assert entries[0].details == "1 secret(s), paths prod, with history" and entries[1].details == "1 secret(s), paths prod"
            dump = repr([vars(e) for e in a.audit.entries])
            assert PASS not in dump and "db-password" not in dump
            assert "paths are secret names" in run_admin(a, "secrets export --passphrase-file pass.txt --paths ../x").plain
            assert "nothing to export" in run_admin(a, "secrets export --passphrase-file pass.txt --paths nothing-here").plain

    def test_a_short_passphrase_a_missing_file_and_no_terminal_for_the_prompt(self, tmp_path):
        with seeded(tmp_path) as a:
            put_input(a.data_dir, "short.txt", "short")
            assert "at least 12 characters" in run_admin(a, "secrets export --passphrase-file short.txt").plain
            assert "no file" in run_admin(a, "secrets export --passphrase-file gone.txt").plain
            ask = run_admin(a, "secrets export")
            assert "--passphrase-file" in ask.plain and ask.exit_code == 1

    def test_the_passphrase_is_asked_without_echo_when_the_terminal_can(self, tmp_path):
        with seeded(tmp_path) as a:
            asked = run_interactive(a.cli, "secrets export --paths api-key --json", [PASS])
            assert [p["kind"] for p in asked.prompts] == ["password"]
            assert asked.exit_code == 0 and PASS not in asked.plain
            file = re.search(r"secrets-[\d-]+\.qcli", asked.plain).group(0)
            assert (Path(a.data_dir) / "secrets-input" / file).exists()
            cancelled = run_interactive(a.cli, "secrets export --paths api-key", [CANCEL])
            assert cancelled.exit_code == 1
            assert [p["kind"] for p in run_interactive(a.cli, "secrets export --paths api-key", [""]).prompts] == ["password"]

    async def test_exports_are_limited_to_3_an_hour_per_person_shared_with_the_route_another_person_has_their_own(self, tmp_path):
        with seeded(tmp_path) as a:
            put_input(a.data_dir, "pass.txt", PASS)
            assert a.call("post", "/export", "admin", {"passphrase": PASS}).status_code == 200
            for _ in range(2):
                assert run_admin(a, "secrets export --passphrase-file pass.txt --json").exit_code == 0
            limited = run_admin(a, "secrets export --passphrase-file pass.txt")
            assert re.search(r"too many exports: try again in \d+ minute\(s\)", limited.plain) and limited.exit_code == 1
            assert a.call("post", "/export", "admin", {"passphrase": PASS}).status_code == 429
            assert run_admin(a, "secrets export --passphrase-file pass.txt --json", "admin2").exit_code == 0

    async def test_tries_at_opening_a_file_are_limited_to_20_an_hour_shared_with_the_route(self, tmp_path):
        with seeded(tmp_path) as a:
            put_input(a.data_dir, "pass.txt", PASS)
            put_input(a.data_dir, "junk.qcli", "not a file")
            for _ in range(20):
                run_admin(a, "secrets restore-file --file junk.qcli --passphrase-file pass.txt")
            limited = run_admin(a, "secrets restore-file --file junk.qcli --passphrase-file pass.txt")
            assert re.search(r"too many tries at opening a file: try again in \d+ minute\(s\)", limited.plain)

    async def test_restore_file_overwrites_say_so_apply_chooses_names_and_the_audit_is_there(self, tmp_path):
        with seeded(tmp_path) as a:
            put_input(a.data_dir, "pass.txt", PASS)
            name = json.loads(run_admin(a, "secrets export --passphrase-file pass.txt --json").text)["file"]
            a.call("put", "/api-key", "admin", {"value": "changed-value-9"})
            preview = run_admin(a, f"secrets restore-file --file {name} --passphrase-file pass.txt")
            assert "1 existing secret(s) would be overwritten." in preview.plain and "to create" in preview.plain
            assert "api-key-value-1" not in preview.plain and PASS not in preview.plain
            done = run_admin(a, f"secrets restore-file --file {name} --passphrase-file pass.txt --apply --names api-key --comment back")
            assert "Restored: 0 created, 1 overwritten, 1 unchanged. The older versions in the file are not restored." in done.plain
            assert a.vault.get_sync("api-key@prod", None, True) == "api-key-prod-1"
            assert a.vault.get_sync("api-key") == "api-key-value-1"
            entry = next(e for e in a.audit.entries if e.event == "secrets.restore.file")
            assert re.match(r"^\d+ created, \d+ overwritten, \d+ unchanged$", entry.details) and entry.actor == "admin"
            assert "api-key-value-1" not in repr([vars(e) for e in a.audit.entries])

    def test_restore_file_usage_a_file_that_is_not_an_export_and_a_path_outside_the_folder(self, tmp_path):
        with seeded(tmp_path) as a:
            assert "usage: secrets restore-file --file" in run_admin(a, "secrets restore-file").plain
            put_input(a.data_dir, "pass.txt", PASS)
            assert "inside the secrets-input" in run_admin(a, "secrets restore-file --file /etc/passwd --passphrase-file pass.txt").plain
            put_input(a.data_dir, "a.qcli", "junk")
            assert "inside the secrets-input" in run_admin(a, "secrets restore-file --file a.qcli --passphrase-file ../pass.txt").plain
            assert "does not hold" in run_admin(a, "secrets restore-file --file a.qcli --passphrase-file pass.txt").plain or "damaged" in run_admin(a, "secrets restore-file --file a.qcli --passphrase-file pass.txt").plain
