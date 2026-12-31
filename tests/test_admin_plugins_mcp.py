"""The plugin tools of the admin plugin (``plugins_*``): the Plugin store, the plan, install, update, remove and the settings of a plugin, as tools the
assistant and the MCP endpoint share.  Each tool calls the service its ``admin plugins`` command uses; the plugin store and pip are in-memory fakes.
Ported from the Node ``admin-plugins-mcp.test.ts``."""

from __future__ import annotations

import json
from typing import Any

import pytest
from qodalis_server_abstractions import QdCaller
from qodalis_server_abstractions.config import (
    QdConfigSectionDefinition,
    QdConfigSettingDefinition,
    QdStoredConfigProvider,
    qd_config_context,
)

from qodalis_server.tools import QD_TOOLS_SERVICE

from .server_plugin_helpers import FakeServerNet, forget_fixture_modules
from .test_server_plugin_marketplace import Host

ROOT = QdCaller(user_id="root", user_name="root", permissions=["*"])
NINE = [
    "plugins_search", "plugins_info", "plugins_installed", "plugins_plan", "plugins_install", "plugins_update", "plugins_remove",
    "plugins_settings_get", "plugins_settings_set",
]
REASON = "sign-in required: protect the server (users plugin) or set allow_anonymous_admin=True"


@pytest.fixture(autouse=True)
def _clean_modules():
    forget_fixture_modules()
    yield
    forget_fixture_modules()


def seeded() -> FakeServerNet:
    net = FakeServerNet()
    net.publish("weather", versions=["1.0.0", "1.1.0"])
    net.publish("jobs", versions=["2.0.0"], server_range=">=99.0.0")
    return net


def demo_settings() -> QdStoredConfigProvider:
    return QdStoredConfigProvider(id="demo", title="Demo", sections=[QdConfigSectionDefinition(id="main", settings=[
        QdConfigSettingDefinition(key="limit", type="number", default=5),
        QdConfigSettingDefinition(key="apiKey", type="secret"),
        QdConfigSettingDefinition(key="label", type="string", default="x"),
    ])])


@pytest.fixture
def start(tmp_path: Any):
    hosts: list[Host] = []

    def make(**kwargs: Any) -> tuple[Host, Any]:
        host = Host(
            str(tmp_path / f"data{len(hosts)}"), net=seeded(), lifespan=True,
            configure=lambda builder: builder.add_config_provider(demo_settings()), **kwargs,
        )
        hosts.append(host)
        return host, host.result.builder.plugin_services.get(QD_TOOLS_SERVICE)

    yield make
    for host in hosts:
        host.close()


def data(result: Any) -> dict[str, Any]:
    return result.structured


def config_context() -> Any:
    return qd_config_context(None, "test")


async def test_lists_the_nine_tools_with_their_classes_hints_and_permissions(start):
    _, tools = start(anonymous_admin=True)
    by_name = {t.name: t for t in await tools.list(ROOT)}
    for name in NINE:
        assert name in by_name, name
    classes = {name: await tools.classify(ROOT, name, {"name": "x", "plugin": "x", "action": "install"}) for name in NINE}
    assert classes == {
        "plugins_search": "read", "plugins_info": "read", "plugins_installed": "read", "plugins_plan": "read",
        "plugins_install": "change", "plugins_update": "change", "plugins_remove": "destructive",
        "plugins_settings_get": "read", "plugins_settings_set": "change",
    }
    assert by_name["plugins_remove"].annotations["destructiveHint"] is True
    assert by_name["plugins_install"].annotations.get("readOnlyHint") is not True
    assert by_name["plugins_search"].annotations["readOnlyHint"] is True
    assert by_name["plugins_settings_set"].annotations["idempotentHint"] is True
    assert by_name["plugins_install"].required_permissions == ["admin:access", "plugins:install"]
    assert by_name["plugins_search"].required_permissions == ["admin:access"]
    assert "config:read" in by_name["plugins_settings_get"].required_permissions
    assert "config:write" in by_name["plugins_settings_set"].required_permissions
    for name in ("plugins_install", "plugins_update", "plugins_remove"):
        assert by_name[name].has_preview, name


async def test_all_are_absent_without_admin_access_and_the_changes_need_plugins_install_too(start):
    _, tools = start(users={"viewer": ["admin:access"]}, anonymous_admin=False)
    none = QdCaller(user_id="n", user_name="n", permissions=["commands:execute"])
    names = [t.name for t in await tools.list(none)]
    for name in NINE:
        assert name not in names, name
    viewer = QdCaller(user_id="v", user_name="v", permissions=["admin:access"])
    seen = [t.name for t in await tools.list(viewer)]
    for name in ("plugins_search", "plugins_info", "plugins_installed", "plugins_plan"):
        assert name in seen, name
    for name in ("plugins_install", "plugins_update", "plugins_remove", "plugins_settings_get", "plugins_settings_set"):
        assert name not in seen, name


async def test_search_and_info_answer_what_the_service_answers(start):
    host, tools = start(anonymous_admin=True)
    search = await tools.call(ROOT, "plugins_search", {"query": "weather"})
    assert search.is_error is False
    direct = await host.admin.server_marketplace.search("weather", page_size=50)
    assert [i["name"] for i in data(search)["items"]] == [i["name"] for i in direct["items"]]
    assert data(search)["total"] == direct["total"]
    info = await tools.call(ROOT, "plugins_info", {"name": "weather"})
    assert data(info)["name"] == "weather"
    assert len(data(info)["versions"]) > 0
    assert (await tools.call(ROOT, "plugins_info", {"name": "nope"})).is_error is True


async def test_plan_answers_the_plan_of_an_install_and_of_a_blocked_one(start):
    _, tools = start(anonymous_admin=True)
    plan = await tools.call(ROOT, "plugins_plan", {"name": "weather", "action": "install"})
    assert data(plan)["ok"] is True
    assert data(plan)["plugin"]["name"] == "weather"
    blocked = await tools.call(ROOT, "plugins_plan", {"name": "jobs", "action": "install"})
    # The store refuses a version the server cannot run before there is a plan: an error result with the reason
    assert blocked.is_error is True
    assert "99" in blocked.text


async def test_the_preview_of_an_install_lists_the_plugin_and_installs_nothing(start):
    host, tools = start(anonymous_admin=True)
    preview = await tools.preview(ROOT, "plugins_install", {"name": "weather"})
    assert preview is not None
    table = next((b for b in preview["blocks"] if b["type"] == "table"), None)
    assert table is not None and any(row[0] == "weather" for row in table["rows"])
    assert any(b["type"] == "callout" and "restart" in b["value"].lower() for b in preview["blocks"])
    assert await host.admin.server_marketplace.installed() == []


async def test_the_preview_of_a_blocked_install_says_why_in_a_callout(start):
    _, tools = start(anonymous_admin=True)
    preview = await tools.preview(ROOT, "plugins_install", {"name": "jobs"})
    assert any(b["type"] == "callout" and b["tone"] == "danger" for b in preview["blocks"])


async def test_a_blocked_plan_makes_install_an_error_result_with_the_reason(start):
    host, tools = start(anonymous_admin=True)
    result = await tools.call(ROOT, "plugins_install", {"name": "jobs"})
    assert result.is_error is True
    assert "jobs" in result.text or "99" in result.text
    assert await host.admin.server_marketplace.installed() == []


async def test_installs_reports_the_restart_updates_and_removes(start):
    host, tools = start(anonymous_admin=True)
    installed = await tools.call(ROOT, "plugins_install", {"name": "weather", "version": "1.0.0"})
    assert installed.is_error is False, installed.text
    assert data(installed)["restartRequired"] is True
    assert data(installed)["version"] == "1.0.0"
    assert len((await tools.call(ROOT, "plugins_installed", {})).structured["plugins"]) == 1
    assert (await tools.call(ROOT, "plugins_install", {"name": "weather"})).is_error is True

    update_preview = await tools.preview(ROOT, "plugins_update", {"name": "weather"})
    assert any(b["type"] == "table" for b in update_preview["blocks"])
    updated = await tools.call(ROOT, "plugins_update", {"name": "weather"})
    assert data(updated)["version"] == "1.1.0"
    assert data(updated)["previousVersion"] == "1.0.0"

    remove_preview = await tools.preview(ROOT, "plugins_remove", {"name": "weather"})
    assert any(b["type"] == "table" for b in remove_preview["blocks"])
    assert len(await host.admin.server_marketplace.installed()) == 1
    removed = await tools.call(ROOT, "plugins_remove", {"name": "weather"})
    assert removed.is_error is False, removed.text
    assert await host.admin.server_marketplace.installed() == []
    assert (await tools.call(ROOT, "plugins_remove", {"name": "weather"})).is_error is True


async def test_settings_get_never_returns_a_secret_value(start):
    host, tools = start(anonymous_admin=True)
    await host.result.builder.config.update("demo", "main", {"changes": {"apiKey": "sk-LIVE-123456", "limit": 7}}, config_context())
    result = await tools.call(ROOT, "plugins_settings_get", {"plugin": "demo"})
    assert result.is_error is False, result.text
    assert "sk-LIVE-123456" not in json.dumps(result.structured) + result.text
    values = data(result)["values"]
    assert values["main.apiKey"] == {"secret": True, "set": True}
    assert values["main.limit"] == 7
    assert values["main.label"] == "x"
    assert (await tools.call(ROOT, "plugins_settings_get", {"plugin": "demo", "section": "main"})).is_error is False
    assert (await tools.call(ROOT, "plugins_settings_get", {"plugin": "nope"})).is_error is True


async def test_settings_set_refuses_a_plain_value_for_a_secret_and_stores_a_reference(start):
    host, tools = start(anonymous_admin=True)
    config = host.result.builder.config
    plain = await tools.call(ROOT, "plugins_settings_set", {"plugin": "demo", "values": {"main.apiKey": "sk-PLAIN-999999"}})
    assert plain.is_error is True
    assert "secret://" in plain.text
    assert "sk-PLAIN-999999" not in json.dumps(plain.structured) + plain.text
    view = await config.get("demo", config_context())
    assert not next(e for e in view["sections"][0]["entries"] if e["key"] == "apiKey").get("isSet")

    await host.result.builder.secrets.set("db-pass", "vault-value-1")
    ok = await tools.call(ROOT, "plugins_settings_set", {"plugin": "demo", "values": {"main.apiKey": "secret://db-pass", "main.limit": 9}})
    assert ok.is_error is False, ok.text
    after = await tools.call(ROOT, "plugins_settings_get", {"plugin": "demo"})
    assert data(after)["values"]["main.apiKey"] == {"secret": True, "set": True}
    assert data(after)["values"]["main.limit"] == 9
    assert "vault-value-1" not in json.dumps(after.structured) + after.text
    entry = next(e for e in (await config.get("demo", config_context()))["sections"][0]["entries"] if e["key"] == "apiKey")
    assert entry.get("secretRef") == "db-pass"


async def test_settings_set_refuses_an_unknown_key_and_changes_nothing(start):
    _, tools = start(anonymous_admin=True)
    result = await tools.call(ROOT, "plugins_settings_set", {"plugin": "demo", "values": {"main.limit": 3, "main.nope": 1}})
    assert result.is_error is True
    assert data(await tools.call(ROOT, "plugins_settings_get", {"plugin": "demo"}))["values"]["main.limit"] == 5


async def test_without_allow_anonymous_admin_the_four_changes_refuse_an_anonymous_caller_and_change_nothing(start):
    host, tools = start(anonymous_admin=False)
    await host.result.builder.secrets.set("db-pass", "vault-value-1")
    calls = [
        ("plugins_install", {"name": "weather"}, "plugins:install"),
        ("plugins_update", {"name": "weather"}, "plugins:install"),
        ("plugins_remove", {"name": "weather"}, "plugins:install"),
        ("plugins_settings_set", {"plugin": "demo", "values": {"main.limit": 9, "main.apiKey": "secret://db-pass"}}, "config:write"),
    ]
    for name, args, permission in calls:
        # No caller: the MCP endpoint without an auth provider and the assistant's call alike
        result = await tools.call(None, name, args)
        assert result.is_error is True, name
        assert REASON in result.text, name
        assert permission in result.text, name
        preview = await tools.preview(None, name, args)
        if name != "plugins_settings_set":
            # The preview exists and is only the refusal
            assert preview is not None, name
            assert len(preview["blocks"]) == 1, name
            assert preview["blocks"][0]["type"] == "callout" and preview["blocks"][0]["tone"] == "danger", name
            assert REASON in preview["blocks"][0]["value"], name
    assert await host.admin.server_marketplace.installed() == []
    assert [u for u in host.net.calls if u.endswith(".whl")] == []
    assert data(await tools.call(None, "plugins_settings_get", {"plugin": "demo"}))["values"]["main.limit"] == 5
    # The reads keep working
    assert (await tools.call(None, "plugins_search", {"query": "weather"})).is_error is False


async def test_with_allow_anonymous_admin_they_work(start):
    _, tools = start(anonymous_admin=True)
    result = await tools.call(None, "plugins_install", {"name": "weather"})
    assert result.is_error is False, result.text


async def test_a_caller_with_a_name_is_not_refused(start):
    _, tools = start(anonymous_admin=False)
    result = await tools.call(ROOT, "plugins_install", {"name": "weather"})
    assert result.is_error is False, result.text


async def test_a_builder_without_the_server_rule_refuses_the_four_changes_and_their_previews_for_a_call_with_no_caller(start):
    from qodalis_server_admin.services.plugins_mcp import PluginsMcpToolProvider, anonymous_refusal_of

    host, _ = start(anonymous_admin=True)
    provider = PluginsMcpToolProvider(host.admin.server_marketplace, host.result.builder.config, anonymous_refusal_of(object()))
    by_name = {t.name: t for t in provider.get_tools(None)}
    for name, args in (
        ("plugins_install", {"name": "weather"}), ("plugins_update", {"name": "weather"}), ("plugins_remove", {"name": "weather"}),
        ("plugins_settings_set", {"plugin": "demo", "values": {"main.limit": 9}}),
    ):
        from qodalis_server.mcp import McpCallContext

        result = await by_name[name].call(args, McpCallContext())
        assert result.is_error is True, name
        assert "sign-in required" in result.text, name
        if by_name[name].preview is not None:
            preview = await by_name[name].preview(args, McpCallContext())
            assert preview["blocks"][0]["type"] == "callout" and preview["blocks"][0]["tone"] == "danger", name
    assert await host.admin.server_marketplace.installed() == []


class _Marketplace:
    def __init__(self, settings: str) -> None:
        self.settings = settings

    async def installed(self, check_updates: bool = False) -> list[dict[str, Any]]:
        return [{"name": "chat", "settings": self.settings}]


class _Config:
    def __init__(self, provider: str) -> None:
        self.provider = provider
        self.writes: list[tuple[Any, ...]] = []

    async def list(self, context: Any) -> list[dict[str, Any]]:
        return [{"id": self.provider}]

    async def get(self, provider: str, context: Any) -> dict[str, Any]:
        return {"id": provider, "sections": [{"id": "main", "entries": [{"key": "apiKey", "type": "secret"}, {"key": "url", "type": "string"}]}]}

    async def update(self, *args: Any) -> dict[str, Any]:
        self.writes.append(args)
        return {}


def settings_tool(provider: str) -> tuple[Any, _Config]:
    from qodalis_server_admin.services.plugins_mcp import PluginsMcpToolProvider

    config = _Config(provider)
    tools = PluginsMcpToolProvider(_Marketplace(provider), config, lambda permissions: None).get_tools(None)  # type: ignore[arg-type]
    return next(t for t in tools if t.name == "plugins_settings_set"), config


async def test_the_rule_of_the_server_decides_for_a_call_with_no_caller(start):
    from qodalis_server_admin.services.plugins_mcp import anonymous_refusal_of

    host, _ = start(anonymous_admin=False)
    refusal = anonymous_refusal_of(host.result.builder)
    assert REASON in refusal(["plugins:install"])
    assert "plugins:install" in refusal(["plugins:install"])
    allowed, _ = start(anonymous_admin=True)
    assert anonymous_refusal_of(allowed.result.builder)(["plugins:install"]) is None
    # A host with no rule: the strict one
    assert "sign-in required" in anonymous_refusal_of(object())(["plugins:install"])


async def test_keeps_the_field_of_a_secret_reference():
    from qodalis_server.mcp import McpCallContext

    tool, config = settings_tool("chat")
    result = await tool.call({"plugin": "chat", "values": {"main.apiKey": "secret://prod/db#password"}}, McpCallContext())
    assert result.is_error is False, result.text
    assert config.writes[0][2] == {"changes": {"apiKey": {"secretRef": "prod/db#password"}}}


async def test_refuses_a_plugin_whose_resolved_settings_provider_is_ai_or_ai_star():
    from qodalis_server.mcp import McpCallContext

    for provider in ("ai", "ai-openai", "AI-Ollama"):
        tool, config = settings_tool(provider)
        result = await tool.call({"plugin": "chat", "values": {"main.url": "http://x"}}, McpCallContext())
        assert result.is_error is True, provider
        assert result.text == "The assistant cannot change its own settings."
        assert config.writes == [], provider
    tool, config = settings_tool("chat-ai-x")
    assert (await tool.call({"plugin": "chat", "values": {"main.url": "http://x"}}, McpCallContext())).is_error is False
    assert len(config.writes) == 1


async def test_the_restart_callout_of_a_preview(start):
    _, tools = start(anonymous_admin=True)

    def restart(preview: dict[str, Any]) -> list[Any]:
        return [b for b in preview["blocks"] if b["type"] == "callout" and b.get("title") == "Restart required"]

    assert len(restart(await tools.preview(ROOT, "plugins_install", {"name": "weather"}))) == 1
    await tools.call(ROOT, "plugins_install", {"name": "weather"})
    # Already at the newest version: nothing to apply
    assert restart(await tools.preview(ROOT, "plugins_update", {"name": "weather", "version": "1.1.0"})) == []
    # The store refuses it: the reason, and no restart
    refused = await tools.preview(ROOT, "plugins_install", {"name": "jobs"})
    assert any(b["type"] == "callout" and b["tone"] == "danger" for b in refused["blocks"])
    assert restart(refused) == []


def _callouts(preview: Any) -> list[dict[str, Any]]:
    return [b for b in (preview or {"blocks": []})["blocks"] if b["type"] == "callout"]


def _rows(preview: Any) -> list[str]:
    table = next((b for b in preview["blocks"] if b["type"] == "table"), None)
    return [f"{r[0]}:{r[1]}" for r in (table["rows"] if table else [])]


@pytest.fixture
def shop_tools(tmp_path: Any):
    net = FakeServerNet()
    net.publish_deps("contacts", [{"version": "1.1.0"}, {"version": "1.3.0"}])
    net.publish_deps("media", [{"version": "1.0.0"}])
    net.publish_deps("store", [{"version": "1.0.0", "requires": {"contacts": ">=1.2", "media": "*"}}, {"version": "2.0.0", "requires": {"contacts": ">=1.2"}}])
    net.publish_deps("site", [{"version": "1.0.0", "requires": {"store": "^1.0"}}])
    host = Host(str(tmp_path / "data"), net=net, lifespan=True, anonymous_admin=True)
    yield host.result.builder.plugin_services.get(QD_TOOLS_SERVICE)
    host.close()


async def test_an_install_with_without_dependencies_previews_only_the_plugin_and_says_which_are_left_out(shop_tools):
    with_them = await shop_tools.preview(ROOT, "plugins_install", {"name": "store", "version": "1.0.0"})
    assert {"store:install", "contacts:install", "media:install"} <= set(_rows(with_them))
    alone = await shop_tools.preview(ROOT, "plugins_install", {"name": "store", "version": "1.0.0", "withDependencies": False})
    assert _rows(alone) == ["store:install"]
    note = next(c for c in _callouts(alone) if "withDependencies is false" in c["value"])
    assert "left out: contacts 1.3.0, media 1.0.0" in note["value"]
    assert not any(c["tone"] == "danger" for c in _callouts(alone))


async def test_an_update_that_breaks_a_dependent_is_refused_in_the_preview_and_with_force_it_names_the_plugin_it_breaks(shop_tools):
    assert (await shop_tools.call(ROOT, "plugins_install", {"name": "site"})).is_error is False
    plain = await shop_tools.preview(ROOT, "plugins_update", {"name": "store", "version": "2.0.0"})
    assert any(c["tone"] == "danger" for c in _callouts(plain))
    forced = await shop_tools.preview(ROOT, "plugins_update", {"name": "store", "version": "2.0.0", "force": True})
    assert not any(c["tone"] == "danger" for c in _callouts(forced))
    note = next(c for c in _callouts(forced) if "force is true" in c["value"])["value"]
    assert "site needs store ^1.0" in note and "updated anyway" in note and "site waits for its dependencies" in note
    assert any(c.get("title") == "Restart required" for c in _callouts(forced))


async def test_a_removal_that_dependents_require_is_refused_in_the_preview_and_with_force_it_names_them(shop_tools):
    await shop_tools.call(ROOT, "plugins_install", {"name": "store", "version": "1.0.0"})
    plain = await shop_tools.preview(ROOT, "plugins_remove", {"name": "contacts"})
    assert any(c["tone"] == "danger" for c in _callouts(plain))
    forced = await shop_tools.preview(ROOT, "plugins_remove", {"name": "contacts", "force": True})
    assert not any(c["tone"] == "danger" for c in _callouts(forced))
    note = next(c for c in _callouts(forced) if "force is true" in c["value"])["value"]
    assert "store requires contacts" in note and "removed anyway" in note
