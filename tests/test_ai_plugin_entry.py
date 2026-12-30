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
