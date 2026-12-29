"""Clearer settings forms (spec 3b): the hints and choices each plugin declares on its settings, checked through the config service.  Nothing here
changes a key, a stored value or its meaning: a settings file written by beta.59 loads with the same values.

Ported from server-node ``src/__tests__/settings-forms.test.ts``.  ``fixtures/settings-beta59.json`` is the settings of this branch as they were
before the forms were reworked (built from the definitions, not copied from Node: this server's definitions differ in places)."""

from __future__ import annotations

import json
import os
from typing import Any

import pytest

from qodalis_server.config import QdConfigChoices, QdConfigRegistry, QdConfigService
from qodalis_server_content.plugin import settings as content_settings
from qodalis_server_data_explorer.plugin import settings as explorer_settings
from qodalis_server_docker.settings import docker_settings
from qodalis_server_events_database.plugin import settings as events_db_settings
from qodalis_server_flows.plugin import settings as flows_settings
from qodalis_server_identity.settings import identity_setting_definitions
from qodalis_server_jobs.plugin import settings as jobs_settings
from qodalis_server_messaging.plugin import settings as messaging_settings
from qodalis_server_reports.plugin import settings as reports_settings
from qodalis_server_abstractions.config import (
    QdConfigChoice,
    QdConfigError,
    QdConfigSectionDefinition,
    QdStoredConfigProvider,
    InMemoryConfigStore,
    qd_config_condition_holds,
    qd_config_context,
)
from qodalis_server_tasks.plugin import settings as tasks_settings

CTX = qd_config_context(None, "api")

with open(os.path.join(os.path.dirname(__file__), "fixtures", "settings-beta59.json"), encoding="utf-8") as _f:
    BETA59 = json.load(_f)


def by(defs: list) -> dict[str, Any]:
    return {d.key: d for d in defs}


class Rig:
    def __init__(self, provider, service) -> None:
        self.provider, self.service = provider, service

    async def update(self, changes):
        return await self.service.update("forms", "main", {"changes": changes}, CTX)

    async def errors(self, changes) -> dict[str, str]:
        with pytest.raises(QdConfigError) as err:
            await self.update(changes)
        return err.value.errors

    async def entry(self, key: str):
        return next(e for e in (await self.service.get("forms", CTX))["sections"][0]["entries"] if e["key"] == key)


async def rig(settings, lists: dict[str, list[str]] | None = None, stored: dict[str, Any] | None = None) -> Rig:
    registry = QdConfigRegistry()
    store = InMemoryConfigStore()
    if stored:
        await store.write("forms", "main", stored)
    registry.set_store(store)
    provider = QdStoredConfigProvider(id="forms", title="Forms", sections=[QdConfigSectionDefinition(id="main", settings=settings)])
    registry.add(provider)
    registry.start()
    await registry.ready()
    choices = QdConfigChoices()
    for id_, items in (lists or {}).items():
        choices.add(id_, lambda request, items=items: [QdConfigChoice(value=v) for v in items])
    return Rig(provider, QdConfigService(registry, choices=lambda: choices))


class TestDocker:
    def test_four_groups_with_the_stats_under_advanced(self):
        d = by(docker_settings())
        group = lambda keys: [d[k].group for k in keys]  # noqa: E731
        assert group(["endpoint", "timeoutSeconds"]) == ["Engine", "Engine"]
        assert group(["tlsCa", "tlsCert", "tlsKey", "tlsVerify"]) == ["TLS"] * 4
        assert d["hosts"].group == "Engine"
        assert group(["composeRoots", "composeCommand", "composeHosts", "composeEnv", "composeTimeoutSeconds"]) == ["Compose"] * 5
        assert group(["readOnly", "hide", "protect", "allowUnprotected", "bindMounts", "allowPrivileged"]) == ["Safety"] * 6
        assert [d["statsIntervalSeconds"].advanced, d["statsHistoryHours"].advanced] == [True, True]

    def test_the_tls_settings_show_for_tcp_and_https_endpoints_only(self):
        d = by(docker_settings())
        for key in ["tlsCa", "tlsCert", "tlsKey", "tlsVerify"]:
            when = d[key].visible_when
            assert when.key == "endpoint"
            at = lambda endpoint: qd_config_condition_holds(when, lambda _k: endpoint)  # noqa: E731, B023
            assert at("unix:///var/run/docker.sock") is False
            assert at("") is False
            assert at("tcp://host:2376") is True
            assert at("https://host:2376") is True
            assert when.to_dict() == {"key": "endpoint", "notEmpty": True, "startsWith": ["tcp://", "https://"]}

    async def test_hosts_are_rows_and_the_stored_json_of_an_existing_install_still_validates(self):
        d = by(docker_settings())
        assert d["hosts"].type == "json"
        assert d["hosts"].items.key_field == "name"
        assert [f.key for f in d["hosts"].items.fields] == ["name", "endpoint", "tlsCa", "tlsCert", "tlsKey", "tlsVerify"]
        r = await rig(docker_settings(), {"docker.hosts": ["local"]})
        old = {
            "west": {"endpoint": "tcp://10.0.0.5:2376", "tlsCa": "/certs/ca.pem", "tlsCert": "/certs/cert.pem", "tlsKey": "/certs/key.pem", "tlsVerify": True},
            "lab": {"endpoint": "tcp://10.0.0.6:2375"},
        }
        await r.update({"hosts": old})
        assert r.provider.value("main", "hosts") == old
        assert "name" in (await r.errors({"hosts": {"Bad Name": {"endpoint": "tcp://a:1"}}}))["hosts"]
        assert "endpoint" in (await r.errors({"hosts": {"ok": {}}}))["hosts"]

    async def test_compose_hosts_picks_from_docker_hosts_hide_and_protect_suggest_containers_and_accept_patterns(self):
        d = by(docker_settings())
        assert d["composeHosts"].choices.to_dict() == {"provider": "docker.hosts"}
        assert d["hide"].choices.to_dict() == {"provider": "docker.containers", "allowCustom": True}
        assert d["protect"].choices.to_dict() == {"provider": "docker.containers", "allowCustom": True}
        r = await rig(docker_settings(), {"docker.hosts": ["local", "west"], "docker.containers": ["web"]})
        assert "not one of the options" in (await r.errors({"composeHosts": ["local", "mars"]}))["composeHosts"]
        await r.update({"composeHosts": ["local", "west"], "hide": ["postgres*", "label:secret"], "protect": ["web"]})
        assert r.provider.value("main", "hide") == ["postgres*", "label:secret"]

    def test_the_path_lists_carry_placeholders(self):
        d = by(docker_settings())
        assert d["composeRoots"].placeholder == "/srv/stacks"
        assert d["bindMounts"].placeholder == "/srv/data"
        assert d["endpoint"].placeholder == "unix:///var/run/docker.sock"


class TestTasks:
    async def test_default_statuses_are_rows_and_the_rules_hold(self):
        d = by(tasks_settings())
        assert [f.key for f in d["defaultStatuses"].items.fields] == ["name", "category", "color"]
        category = d["defaultStatuses"].items.fields[1]
        assert category.type == "enum" and category.validation.options == ["todo", "active", "done"]
        r = await rig(tasks_settings())
        ok = [{"name": "Open", "category": "todo"}, {"name": "Closed", "category": "done", "color": "#00aa00"}]
        await r.update({"defaultStatuses": ok})
        assert r.provider.value("main", "defaultStatuses") == ok
        assert (await r.errors({"defaultStatuses": [{"name": "Open", "category": "later"}, {"name": "X", "category": "done"}]}))["defaultStatuses"].startswith("[0].category")
        assert "done" in (await r.errors({"defaultStatuses": [{"name": "Open", "category": "todo"}]}))["defaultStatuses"]
        assert "todo" in (await r.errors({"defaultStatuses": [{"name": "Open", "category": "active"}, {"name": "X", "category": "done"}]}))["defaultStatuses"]
        many = [{"name": f"S{i}", "category": "todo" if i == 0 else "done" if i == 1 else "active"} for i in range(21)]
        assert "20" in (await r.errors({"defaultStatuses": many}))["defaultStatuses"]
        stored = await rig(tasks_settings(), {}, {"defaultStatuses": ok})
        assert stored.provider.value("main", "defaultStatuses") == ok

    async def test_time_zone_is_a_choice_refuses_mars_phobos_accepts_a_zone_and_an_alias_and_is_optional(self):
        d = by(tasks_settings())
        assert d["timeZone"].choices.provider == "time-zones"
        assert d["timeZone"].placeholder == "Europe/Chisinau"
        r = await rig(tasks_settings(), {"time-zones": ["Europe/Chisinau", "UTC"]})
        assert (await r.errors({"timeZone": "Mars/Phobos"}))["timeZone"]
        await r.update({"timeZone": "Europe/Chisinau"})
        await r.update({"timeZone": "Asia/Calcutta"})
        await r.update({"timeZone": None})

    def test_the_notify_switches_are_in_the_group_notifications_the_limits_have_units(self):
        notify = [s for s in tasks_settings() if s.type == "boolean"]
        assert len(notify) == 6
        assert all(s.group == "Notifications" for s in notify)
        assert by(tasks_settings())["deletedTaskDays"].unit == "days"


async def test_identity_sign_up_groups_pick_from_groups_and_refuse_a_group_that_does_not_exist():
    defs = identity_setting_definitions()
    r = await rig(defs, {"groups": ["admin", "users", "editors"]})
    assert by(defs)["signUpGroups"].choices.to_dict() == {"provider": "groups"}
    assert "ghosts" in (await r.errors({"signUpGroups": ["users", "ghosts"]}))["signUpGroups"]
    await r.update({"signUpGroups": ["users", "editors"]})
    assert by(defs)["allowedEmailDomains"].placeholder == "example.com"


async def test_messaging_secret_is_a_secret_dev_provider_is_an_enum_the_limits_have_units():
    d = by(messaging_settings())
    assert d["secret"].type == "secret"
    assert d["devProvider"].type == "enum" and d["devProvider"].validation.options == ["", "console", "capture"]
    assert d["retentionDays"].unit == "days"
    assert d["maxAttachmentBytes"].unit == "bytes"
    assert d["publicUrl"].placeholder == "https://api.example.com"
    r = await rig(messaging_settings())
    await r.update({"secret": "a-very-secret-value-0000"})
    entry = await r.entry("secret")
    assert entry["value"] is None
    assert "a-very-secret-value-0000" not in json.dumps(entry)
    assert (await r.errors({"devProvider": "mars"}))["devProvider"]
    await r.update({"devProvider": "capture"})
    assert (await rig(messaging_settings(), {}, {"devProvider": "console"})).provider.value("main", "devProvider") == "console"


class TestTheRest:
    def test_flows_groups_units_the_mode_with_a_definition_source_and_the_cache_namespaces_choice(self):
        d = by(flows_settings())
        assert [d["database"].group, d["definitionFiles"].group, d["definitionMode"].group, d["maxRunSeconds"].group, d["workerIntervalMs"].group] == ["Storage", "Definitions", "Definitions", "Limits", "Limits"]
        assert [d["maxRunSeconds"].unit, d["maxRunDays"].unit, d["runRetentionDays"].unit, d["workerIntervalMs"].unit] == ["seconds", "days", "days", "ms"]
        mode = d["definitionMode"].visible_when
        holds = lambda files, dir_: qd_config_condition_holds(mode, lambda k: files if k == "definitionFiles" else dir_)  # noqa: E731
        assert holds([], "") is False
        assert holds(["a.flow.yaml"], "") is True
        assert holds([], "flows") is True
        assert d["cacheNamespaces"].choices.to_dict() == {"provider": "cache-namespaces", "allowCustom": True}

    def test_jobs_groups_and_placeholders(self):
        d = by(jobs_settings())
        assert [d["database"].group, d["definitionFiles"].group, d["definitionDirectory"].group] == ["Storage", "Definitions", "Definitions"]
        assert d["definitionFiles"].placeholder == "jobs/*.job.yaml"
        assert "definitionMode" not in d

    def test_reports_groups_the_token_with_the_urls_the_mode_with_any_source_and_placeholders(self):
        d = by(reports_settings())
        assert [d[k].group for k in ["database", "maxRows", "filesDir", "definitionFiles", "definitionUrls", "definitionUrlToken", "linkSecret"]] == ["Storage", "Storage", "Storage", "Definitions", "Definitions", "Definitions", "Links"]
        assert d["definitionUrlToken"].visible_when.to_dict() == {"key": "definitionUrls", "notEmpty": True}
        holds = lambda files, dir_, urls: qd_config_condition_holds(d["definitionMode"].visible_when, lambda k: {"definitionFiles": files, "definitionDirectory": dir_, "definitionUrls": urls}.get(k))  # noqa: E731
        assert [holds([], "", []), holds(["a.json"], "", []), holds([], "reports", []), holds([], "", ["https://x.example/r.json"])] == [False, True, True, True]
        assert d["filesDir"].placeholder == "/var/data/reports"
        assert [d["timeoutSeconds"].unit, d["maxRows"].unit, d["runRetentionDays"].unit] == ["seconds", "rows", "days"]

    def test_data_explorer_database_only_where_saved_queries_use_one_units_on_the_limits(self):
        d = by(explorer_settings())
        assert d["database"].visible_when.to_dict() == {"key": "savedQueries", "in": ["auto", "database"]}
        assert [d["rateLimitWindowSeconds"].unit, d["maxRows"].unit] == ["seconds", "rows"]

    def test_events_database_and_content_gain_units_and_placeholders(self):
        assert by(events_db_settings())["pollMs"].unit == "ms"
        assert by(content_settings())["publicBaseUrl"].placeholder == "https://example.com/blog"


_NOW = {
    "docker": docker_settings, "tasks": tasks_settings, "flows": flows_settings, "jobs": jobs_settings, "reports": reports_settings,
    "data-explorer": explorer_settings, "messaging": messaging_settings, "events-database": events_db_settings, "content": content_settings,
    "identity": identity_setting_definitions,
}
#: The setting that changed type on purpose (the development provider is a choice); its stored values load as before.  This server's secret was a secret already.
_RETYPED = {"messaging": {"devProvider": "enum"}}


@pytest.mark.parametrize("plugin", sorted(BETA59))
def test_every_key_of_the_snapshot_is_still_there_with_its_default_restart_rule_writability_and_validation(plugin):
    current = by(_NOW[plugin]())
    old_defs = BETA59[plugin]
    assert sorted(current) == sorted(old_defs)
    for key, old in old_defs.items():
        c = current[key]
        retyped = _RETYPED.get(plugin, {}).get(key)
        assert c.type == (retyped or old["type"]), f"{plugin}.{key} type"
        assert c.default == old["default"], f"{plugin}.{key} default"
        assert bool(c.requires_restart) == old["requiresRestart"], f"{plugin}.{key} requiresRestart"
        assert bool(c.mutable) == old["mutable"], f"{plugin}.{key} mutable"
        assert bool(c.sensitive) == old["sensitive"], f"{plugin}.{key} sensitive"
        assert bool(c.required) == old["required"], f"{plugin}.{key} required"
        if not retyped:
            assert (c.validation.to_dict() if c.validation is not None else None) == (old["validation"] or None), f"{plugin}.{key} validation"
