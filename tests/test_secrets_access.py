"""Access rules of folders and secrets (spec 1b.4): the fixture's rule table, and the service (lists, counts, scoped views, flows, settings, connections)."""

from __future__ import annotations

import pytest

from qodalis_cli.secrets.secret_access import (
    SECRET_ACTION_IMPLIES,
    SecretLevel,
    SecretMachine,
    SecretPerson,
    evaluate_secret_access,
    subject_of_consumer,
)
from qodalis_cli_server_abstractions import CliSecretFilter, CliSecretPut

from .secrets_core_helpers import code_of, fixture, make_vault

RULES = fixture()["secretRules"]


def subject_of(raw: dict):
    if raw["kind"] == "person":
        return SecretPerson(admin=raw.get("admin") is True, user_id=raw.get("userId"), user_name=raw.get("userName"), groups=raw.get("groups"), token_id=raw.get("tokenId"))
    return SecretMachine(raw["kind"], raw["id"])


class TestTheRuleTableOfTheFixture:
    def test_the_implications_are_those_of_the_fixture(self):
        assert SECRET_ACTION_IMPLIES == RULES["implies"]

    @pytest.mark.parametrize("case", RULES["cases"], ids=[c["name"] for c in RULES["cases"]])
    def test_case(self, case):
        levels = [SecretLevel(level["path"], level["rules"], level["inherit"]) for level in case["levels"]]
        got = evaluate_secret_access(levels, subject_of(case["subject"]), case["action"], case.get("owner"), case.get("managed") is True)
        assert {"allowed": got.allowed, "reason": got.reason, "effective": got.effective} == {"allowed": case["allowed"], "reason": case["reason"], "effective": case["effective"]}

    def test_a_consumer_string_stands_for_a_plugin_or_a_flow(self):
        assert subject_of_consumer("flow:f-1") == SecretMachine("flow", "f-1")
        assert subject_of_consumer("plugin:weather") == SecretMachine("plugin", "weather")
        assert subject_of_consumer("setting:weather/api/key") == SecretMachine("plugin", "weather")
        assert subject_of_consumer("connection:main") == SecretMachine("plugin", "connection:main")
        assert subject_of_consumer("flow") == SecretMachine("flow", "")


ANN = SecretPerson(user_id="u-1", user_name="ann", groups=["dev"], admin=False)
BOB = SecretPerson(user_id="u-2", user_name="bob", groups=["ops"], admin=False)
ROOT = SecretPerson(user_id="u-0", user_name="root", admin=True)


def user_rule(id_: str, *actions: str) -> dict:
    return {"subject": {"kind": "user", "id": id_}, "actions": list(actions)}


async def seeded(directory: str):
    s = make_vault(directory)
    await s.start()
    await s.set("prod/db", "prod-db-value-1")
    await s.set("prod/api", "prod-api-value-1")
    await s.set("dev/db", "dev-db-value-11")
    await s.set("top", "top-level-value1")
    await s.put_folder("prod", {"rules": [{"subject": {"kind": "group", "id": "dev"}, "actions": ["read"]}]})
    return s


class TestTheVaultWithRules:
    async def test_a_secret_the_caller_may_not_read_is_absent_from_lists_counts_and_folders_and_describe_answers_nothing_admin_sees_all(self, tmp_path):
        s = await seeded(str(tmp_path))
        for_bob = s.for_caller(BOB)
        listed = await for_bob.list(CliSecretFilter())
        assert [i.name for i in listed["items"]] == ["dev/db", "top"]
        assert listed["total"] == 2
        assert await for_bob.describe("prod/db") is None
        assert for_bob.overview()["total"] == 2
        assert [(f["path"], f["count"]) for f in for_bob.folders()] == [("dev", 1)]
        for_ann = s.for_caller(ANN)
        assert [i.name for i in (await for_ann.list(CliSecretFilter()))["items"]] == ["dev/db", "prod/api", "prod/db", "top"]
        assert for_ann.overview()["total"] == 4
        assert (await s.for_caller(ROOT).list(CliSecretFilter()))["total"] == 4
        assert s.for_caller(ROOT).overview()["total"] == 4
        s.stop()

    async def test_a_server_with_no_rules_shows_everyone_everything_the_view_equals_the_service(self, tmp_path):
        s = make_vault(str(tmp_path))
        await s.start()
        await s.set("a/one", "one-value-1111")
        await s.set("b", "bee-value-11111")
        assert [i.to_dict() for i in (await s.for_caller(BOB).list(CliSecretFilter()))["items"]] == [i.to_dict() for i in (await s.list(CliSecretFilter()))["items"]]
        assert s.for_caller(BOB).folders() == s.folders()
        s.stop()

    async def test_without_a_right_the_view_answers_not_found_read_or_forbidden_write_reveal_delete_and_changes_nothing(self, tmp_path):
        s = await seeded(str(tmp_path))
        for_bob, for_ann = s.for_caller(BOB), s.for_caller(ANN)
        # a secret that bob may not read is judged like a name that is not there: the folders above it refuse him, as they refuse a new name (re-review finding 2)
        assert await code_of(for_bob.put("prod/db", CliSecretPut(value="changed-by-bob-1"))) == "forbidden"
        assert await code_of(for_ann.put("prod/db", CliSecretPut(value="changed-by-ann-1"))) == "forbidden"
        assert await code_of(for_ann.delete("prod/db")) == "forbidden"
        assert await code_of(for_ann.get("prod/db")) == "forbidden"
        assert await code_of(for_ann.put("prod/new", CliSecretPut(value="created-by-ann-1"))) == "forbidden"
        assert await code_of(for_bob.delete("prod/db")) == "not_found"
        assert s.get_sync("prod/db") == "prod-db-value-1"
        # a place without rules above it is free
        assert (await for_bob.put("free/new", CliSecretPut(value="free-new-value-1"))).name == "free/new"
        s.stop()

    async def test_rules_on_a_secret_add_to_those_of_its_folders_inherit_false_cuts_the_chain_deleting_needs_the_admin_action(self, tmp_path):
        s = await seeded(str(tmp_path))
        await s.set_rules("prod/db", [user_rule("bob", "admin")], False)
        for_bob = s.for_caller(BOB)
        assert (await for_bob.describe("prod/db")).name == "prod/db"
        assert await for_bob.describe("prod/api") is None
        # the group rule of the folder no longer applies to prod/db: ann is refused there
        assert await s.for_caller(ANN).describe("prod/db") is None
        assert await for_bob.delete("prod/db") is True
        s.stop()

    async def test_a_plugin_shared_secrets_as_in_1_2_unless_a_folder_cuts_the_chain_then_only_a_use_rule_or_ownership_lets_it_in(self, tmp_path):
        s = await seeded(str(tmp_path))
        assert s.scoped("weather").get_sync("prod/db") == "prod-db-value-1"
        await s.put_folder("prod", {"rules": [{"subject": {"kind": "plugin", "id": "weather"}, "actions": ["use"]}], "inherit": False})
        assert s.scoped("weather").get_sync("prod/db") == "prod-db-value-1"
        assert s.scoped("mailer").get_sync("prod/db") is None
        assert s.scoped("mailer").resolve_sync("secret://prod/db") is None
        assert "prod/db" not in [i.name for i in (await s.scoped("mailer").list(CliSecretFilter()))["items"]]
        assert "prod/db" in [i.name for i in (await s.scoped("weather").list(CliSecretFilter()))["items"]]
        assert s.scoped("mailer").get_sync("top") == "top-level-value1"
        s.stop()

    async def test_a_flow_and_a_setting_go_through_the_same_rules_and_a_connection_counts_as_connection_name(self, tmp_path):
        s = await seeded(str(tmp_path))
        await s.put_folder("prod", {
            "rules": [
                {"subject": {"kind": "flow", "id": "f-1"}, "actions": ["use"]},
                {"subject": {"kind": "plugin", "id": "weather"}, "actions": ["use"]},
                {"subject": {"kind": "plugin", "id": "connection:main"}, "actions": ["use"]},
            ],
            "inherit": False,
        })
        assert s.use("flow:f-1").get_sync("prod/db") == "prod-db-value-1"
        assert s.use("flow:f-2").get_sync("prod/db") is None
        assert s.use("flow").resolve_sync("secret://prod/db") is None
        assert s.use("setting:weather/api/key").get_sync("prod/db") == "prod-db-value-1"
        assert s.use("setting:mailer/smtp/password").get_sync("prod/db") is None
        assert s.use("connection:main").get_sync("prod/db") == "prod-db-value-1"
        assert s.use("connection:other").get_sync("prod/db") is None
        # a denied read is not a use
        assert sorted(r["consumer"] for r in s.usage_of("prod/db")) == ["connection:main", "flow:f-1", "setting:weather/api/key"]
        s.stop()

    async def test_managed_secrets_take_no_rules_and_are_never_cut_off_from_their_setting(self, tmp_path):
        s = make_vault(str(tmp_path))
        await s.start()
        from qodalis_cli_server_abstractions import CliSecretSetOptions

        await s.set("config:p:s:k", "managed-value-11", CliSecretSetOptions(managed=True, owner=None))
        assert await code_of(s.set_rules("config:p:s:k", [user_rule("ann", "read")])) == "managed"
        await s.put_folder("x", {"rules": [], "inherit": False})
        assert s.use("setting:p/s/k").get_sync("config:p:s:k") == "managed-value-11"
        s.stop()

    async def test_rules_are_validated_kept_across_a_restart_and_a_store_of_the_first_round_no_folders_loads(self, tmp_path):
        s = await seeded(str(tmp_path))
        assert await code_of(s.set_rules("prod/db", [{"subject": {"kind": "robot", "id": "x"}, "actions": ["read"]}])) == "invalid"
        assert await code_of(s.set_rules("prod/db", [{"subject": {"kind": "user", "id": "x"}, "actions": ["fly"]}])) == "invalid"
        await s.set_rules("prod/db", [user_rule("ann", "write", "read")])
        s.stop()
        again = make_vault(str(tmp_path))
        await again.start()
        assert again.explain_access("prod/db")["rules"] == [
            {"subject": {"kind": "user", "id": "ann"}, "actions": ["read", "write"], "origin": {"kind": "secret", "path": "prod/db"}},
            {"subject": {"kind": "group", "id": "dev"}, "actions": ["read"], "origin": {"kind": "folder", "path": "prod"}},
        ]
        again.stop()
