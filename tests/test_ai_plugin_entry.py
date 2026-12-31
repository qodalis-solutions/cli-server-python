"""The ai plugin from its entry point: dependencies, settings, needs-configuration, the model's capabilities in the settings, the shared service.
Ported from Node ``ai-plugin-entry.test.ts`` (the Console page and the routes come with later tasks)."""

from __future__ import annotations

import json
import os
from typing import Any

import pytest
from fastapi.testclient import TestClient

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_ai import plugin as ai_entry
from qodalis_server_ai.model import AI_SERVICE
from qodalis_server_ai.service import AiService
from qodalis_server_ai.testing import scripted_provider
from qodalis_server_abstractions import QdResolvedConnection
from qodalis_server_abstractions.config import qd_config_context

API = qd_config_context(None, "api")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def caps(**over: Any) -> dict[str, Any]:
    return {"tools": True, "parallelTools": True, "streaming": True, "images": False, "files": False, "reasoning": False, "structuredOutput": False, "promptCaching": False, "contextWindow": 8000, "maxOutput": 1000, **over}


@pytest.fixture
def started(tmp_path: Any):
    made: list[Any] = []

    def start(options: dict[str, Any] | None = None) -> Any:
        def configure(b: Any) -> None:
            b.add_connection_type({"id": "ai-test", "title": "Test model", "kind": "ai", "fields": []}) if hasattr(b, "add_connection_type") else None
            b.add_plugin(ai_entry, options or {})

        result = create_qd_server(QdServerOptions(data_dir=str(tmp_path / f"data{len(made)}"), allow_anonymous_admin=True, configure=configure))
        made.append(result)
        return result

    yield start


def states(result: Any) -> dict[str, dict[str, Any]]:
    return {s.name: s.to_dict() for s in result.server_plugins.states()}


def test_the_entry_declares_order_66_optional_databases_and_users_and_provides_ai_with_the_settings_of_the_spec() -> None:
    assert ai_entry.order == 66
    info = ai_entry.plugin
    assert (info.id, info.package, info.optional, info.provides) == ("ai", "qodalis-server-plugin-ai", {"databases": "*", "users": "*"}, ["ai"])
    assert info.requires is None
    entries = {s.key: s for s in ai_entry.settings()}
    assert [(k, s.type, s.default) for k, s in entries.items()] == [
        ("connection", "connection", None), ("model", "string", None), ("smallModel", "string", None), ("effort", "enum", "medium"), ("models", "json", []), ("database", "connection", None),
        ("instructions", "string", ""), ("tools", "string[]", []), ("exclude", "string[]", []), ("alwaysAsk", "string[]", ["plugins_install", "plugins_update"]),
        ("shell", "boolean", False), ("maxSteps", "number", 25), ("dailyTokensPerUser", "number", 2000000), ("monthlyTokens", "number", 0), ("retentionDays", "number", 90),
    ]
    manifest = json.load(open(os.path.join(ROOT, "plugins", "ai", "qodalis_server_ai", "qodalis.json"), encoding="utf-8"))
    assert manifest["order"] == 66 and manifest["config"]["needsConfiguration"] is True
    by_key = {e["key"]: e for e in manifest["config"]["entries"]}
    assert by_key["connection"]["required"] is True and by_key["connection"]["connection"]["kind"] == "ai" and by_key["connection"]["group"] == "Model"
    assert by_key["model"]["required"] is True
    assert by_key["database"]["group"] == "Storage" and by_key["database"]["connection"]["kind"] == "sql"
    for key in ("models", "instructions", "tools", "exclude", "alwaysAsk"):
        assert by_key[key]["advanced"] is True


def test_sets_the_service_ai_and_reports_needs_configuration_without_a_connection_or_a_model(started: Any) -> None:
    result = started()
    with TestClient(result.app):
        service = result.builder.plugin_services.get(AI_SERVICE)
        assert AI_SERVICE == "ai" and isinstance(service, AiService)
        state = states(result)["ai"]
        assert state["status"] == "needs-configuration"
        assert "connection" in json.dumps(state) and "model" in json.dumps(state)
        p = scripted_provider([])
        service.register_provider(p)
        assert service.providers.for_connection(QdResolvedConnection(name="x", type="ai-test", kind="ai", settings={})) is p


async def test_refuses_a_model_whose_capabilities_have_tools_false_naming_tools_and_accepts_one_with_tools(started: Any) -> None:
    result = started()
    with TestClient(result.app):
        manual = [{"id": "no-tools", "capabilities": caps(tools=False), "listed": "manual"}, {"id": "fine", "capabilities": caps(), "listed": "manual"}]

        async def put(**changes: Any) -> None:
            await result.builder.config.update("ai", "settings", {"changes": changes}, API)

        await put(models=manual)
        with pytest.raises(Exception) as refused:
            await put(model="no-tools")
        assert getattr(refused.value, "status", None) == 400
        assert "tools" in str(getattr(refused.value, "errors", {}).get("model", ""))
        await put(smallModel="no-tools")
        await put(model="fine")
        with pytest.raises(Exception) as bad_effort:
            await put(model="fine", effort="high")
        assert "reasoning" in str(getattr(bad_effort.value, "errors", {}).get("effort", ""))


def test_a_configured_plugin_runs_its_turns_and_lease_declares_ai_stop_internal_and_stops_in_a_stopping_hook(tmp_path: Any) -> None:
    """Ownership and restart (A6): the plugin is loaded, its lease and scan run, the events ``ai:stop`` and ``ai:decided`` are internal, and the shutdown
    hook runs the lease's shutdown, the runner's dispose and the store's close without error."""

    def configure(b: Any) -> None:
        b.add_connection_type({"id": "ai-test", "title": "Test model", "kind": "ai", "fields": []})
        b.add_connection("main", type="ai-test")
        b.add_plugin(ai_entry, {"connection": "main", "model": "test-model"})

    result = create_qd_server(QdServerOptions(data_dir=str(tmp_path / "data"), allow_anonymous_admin=True, configure=configure))
    with TestClient(result.app) as client:
        assert states(result)["ai"]["status"] == "loaded"
        for event_type in ("ai:stop", "ai:decided"):
            declared = result.event_catalog.find(event_type)
            assert declared is not None and declared.audience == "internal"
        hooks = [fn for name, fn in result.builder.restart._stopping_hooks if name == "ai"]
        assert len(hooks) == 1
        assert client.portal.call(hooks[0]) is None
        # the plugin's own drain (run by the server's lifespan on every shutdown) closes what is left, and is safe to run twice
        drains = [p.drain for p in result.mounted_plugins if getattr(p, "drain", None) and getattr(p, "prefix", "") == "/api/v1/qd/ai"]
        assert len(drains) == 1
        assert client.portal.call(drains[0]) is None
        assert client.portal.call(drains[0]) is None


def test_a_restart_without_uvicorn_closes_the_store_through_the_restart_shutdown(tmp_path: Any) -> None:
    """A restart that does not run under uvicorn goes ``shutdown()`` then the action, with no lifespan end: the plugin's cleanup is also an ``on_shutdown`` hook,
    so the lease is disposed and the store closed (once, however often it runs)."""
    from qodalis_server_ai.memory_store import MemoryAiStore

    closed: list[int] = []

    class CountingStore(MemoryAiStore):
        async def close(self) -> None:
            closed.append(1)
            await super().close()

    def configure(b: Any) -> None:
        b.add_connection_type({"id": "ai-test", "title": "Test model", "kind": "ai", "fields": []})
        b.add_connection("main", type="ai-test")
        b.add_plugin(ai_entry, {"connection": "main", "model": "test-model", "store": CountingStore()})

    result = create_qd_server(QdServerOptions(data_dir=str(tmp_path / "data"), allow_anonymous_admin=True, configure=configure))
    with TestClient(result.app) as client:
        assert states(result)["ai"]["status"] == "loaded"
        client.portal.call(lambda: result.builder.restart.shutdown(drain=False))
        assert closed == [1]
    assert closed == [1]


def test_a_deleted_account_takes_its_conversations_with_it_through_the_real_event_bus(tmp_path: Any) -> None:
    from qodalis_server_ai.memory_store import MemoryAiStore

    store = MemoryAiStore()

    def configure(b: Any) -> None:
        b.add_connection_type({"id": "ai-test", "title": "Test model", "kind": "ai", "fields": []})
        b.add_connection("main", type="ai-test")
        b.add_plugin(ai_entry, {"connection": "main", "model": "test-model", "store": store})

    result = create_qd_server(QdServerOptions(data_dir=str(tmp_path / "data"), allow_anonymous_admin=True, configure=configure))
    with TestClient(result.app) as client:
        async def scenario() -> list[Any]:
            now = "2026-12-30T10:00:00.000Z"
            for cid, uid in (("c-a", "u-del"), ("c-b", "u-keep")):
                await store.conversations.create({"id": cid, "userId": uid, "userName": uid, "title": "", "status": "idle", "auth": {}, "providerType": "test", "model": "m", "grants": [], "loadedTools": [],
                                                  "lastSeq": 0, "tokens": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}, "createdAt": now, "updatedAt": now})
            await result.event_bus.publish("user:deleted", {"userId": "u-del"})
            import asyncio
            for _ in range(50):
                if await store.conversations.get("c-a") is None:
                    break
                await asyncio.sleep(0.02)
            return [await store.conversations.get("c-a"), await store.conversations.get("c-b")]

        gone, kept = client.portal.call(scenario)
        assert gone is None and kept is not None


def test_the_console_page_is_titled_assistant_activity_with_the_vector_titles() -> None:
    from qodalis_server_ai.console_page import AI_CONSOLE_MODULE

    with open(os.path.join(ROOT, "tests", "fixtures", "2026-12-30-ai-assistant-vectors.json"), encoding="utf-8") as f:
        page = json.load(f)["consolePage"]
    assert AI_CONSOLE_MODULE["title"] == page["title"] == "Assistant activity"
    assert AI_CONSOLE_MODULE["titles"] == page["titles"]


async def test_the_model_choices_need_ai_admin(tmp_path: Any) -> None:
    from qodalis_server_abstractions.config import QdConfigCaller, QdConfigChoiceRequest

    result = _with_database(tmp_path, {}, sql=False)
    with TestClient(result.app):
        assert states(result)["ai"]["status"] == "loaded"
        await result.builder.config.update("ai", "settings", {"changes": {"models": [{"id": "fine", "capabilities": caps(), "listed": "manual"}]}}, API)

        async def ask(permissions: Any) -> list[str]:
            caller = qd_config_context(None, "api") if permissions is None else qd_config_context(QdConfigCaller(user_name="t", permissions=tuple(permissions)), "api")
            items, _total = await result.builder.choices.list("ai.models", QdConfigChoiceRequest(params={}, caller=caller))
            return [i.value for i in items]

        assert await ask(["ai:admin"]) == ["fine"]
        assert await ask(["ai:use"]) == []
        assert await ask(["ai:audit", "config:read"]) == []
        assert await ask(None) == ["fine"]


def _with_database(tmp_path: Any, options: dict[str, Any], sql: bool = True) -> Any:
    def configure(b: Any) -> None:
        b.add_connection_type({"id": "ai-test", "title": "Test model", "kind": "ai", "fields": []})
        b.add_connection("main", type="ai-test")
        if sql:
            b.add_connection_type({"id": "sql-test", "title": "SQL", "kind": "sql", "fields": []})
            b.add_connection("db", type="sql-test", default=True)
        b.add_plugin(ai_entry, {"connection": "main", "model": "m", **options})

    return create_qd_server(QdServerOptions(data_dir=str(tmp_path / "data"), allow_anonymous_admin=True, configure=configure))


def test_an_unset_database_with_a_default_sql_connection_but_no_databases_plugin_loads_with_memory(tmp_path: Any) -> None:
    result = _with_database(tmp_path, {})
    with TestClient(result.app):
        assert states(result)["ai"]["status"] == "loaded"


def test_a_named_database_without_the_databases_plugin_fails_the_plugin_naming_it(tmp_path: Any) -> None:
    result = _with_database(tmp_path, {"database": "db"})
    with TestClient(result.app):
        state = states(result)["ai"]
        assert state["status"] == "failed" and "databases plugin is not loaded" in json.dumps(state)


def test_no_sql_connection_at_all_and_nothing_named_is_memory(tmp_path: Any) -> None:
    result = _with_database(tmp_path, {}, sql=False)
    with TestClient(result.app):
        assert states(result)["ai"]["status"] == "loaded"
